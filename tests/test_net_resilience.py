"""Устойчивость сетевого слоя: кодирование URL, Retry-After, HTML-защита, Range, пул, IPv4 и паузы."""

from __future__ import annotations

import datetime
import email.utils
import http.client
import logging
import socket
import time
from pathlib import Path

import pytest

from vkbackup import firewall, media, net
from vkbackup.store import DB_NAME, Store


class _FakeResp:
    """Минимальная заглушка http.client.HTTPResponse для офлайн-проверок net.py."""

    def __init__(self, status: int, body: bytes | list[bytes | Exception] = b"",
                 headers: dict[str, str] | None = None, will_close: bool = False):
        self.status = status
        self._chunks = [body] if isinstance(body, bytes) else list(body)
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.will_close = will_close

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name.lower(), default)

    def read(self, amt: int | None = None) -> bytes:
        if not self._chunks:
            return b""
        head = self._chunks.pop(0)
        if isinstance(head, BaseException):
            raise head
        if amt is not None and amt > 0 and len(head) > amt:
            self._chunks.insert(0, head[amt:])
            return head[:amt]
        return head


# ── split_url ──


def test_split_url_encodes_spaces_and_non_ascii_preserving_signatures():
    host, port, path = net.split_url(
        "https://psv4.userapi.com/s/v1/d/abc/Мой файл (1).pdf?name=Отчёт 2026&sign=ab%2Bc+d==&dl=1"
    )
    assert host == "psv4.userapi.com"
    assert port == 443
    assert path == (
        "/s/v1/d/abc/%D0%9C%D0%BE%D0%B9%20%D1%84%D0%B0%D0%B9%D0%BB%20(1).pdf"
        "?name=%D0%9E%D1%82%D1%87%D1%91%D1%82%202026&sign=ab%2Bc+d==&dl=1"
    )
    # Результат должен быть чистым ASCII без пробелов — http.client не кинет InvalidURL
    assert path.isascii() and " " not in path


def test_split_url_keeps_already_signed_url_unchanged():
    raw = "https://sun9-11.userapi.com/impg/AAA/photo.jpg?size=800x600&quality=95&sign=abc%201&type=album"
    host, port, path = net.split_url(raw)
    assert (host, port) == ("sun9-11.userapi.com", 443)
    assert path == "/impg/AAA/photo.jpg?size=800x600&quality=95&sign=abc%201&type=album"


# ── Retry-After ──


def test_parse_retry_after_seconds_and_http_date():
    now = 1_700_000_000.0
    assert net._parse_retry_after("15", now=now) == 15.0
    assert net._parse_retry_after("2.5", now=now) == 2.5
    assert net._parse_retry_after("-5", now=now) == 0.0
    assert net._parse_retry_after("nan", now=now) is None
    assert net._parse_retry_after("inf", now=now) is None
    assert net._parse_retry_after("not-a-date", now=now) is None
    assert net._parse_retry_after(None, now=now) is None

    future = email.utils.format_datetime(
        datetime.datetime.fromtimestamp(now + 42, tz=datetime.timezone.utc), usegmt=True
    )
    assert net._parse_retry_after(future, now=now) == pytest.approx(42.0, abs=1.0)

    past = email.utils.format_datetime(
        datetime.datetime.fromtimestamp(now - 30, tz=datetime.timezone.utc), usegmt=True
    )
    assert net._parse_retry_after(past, now=now) == 0.0


@pytest.mark.parametrize(("status", "expect_ra"), [(429, 17.0), (503, 17.0), (500, None), (404, None)])
def test_download_attaches_retry_after_on_429_and_503(tmp_path, monkeypatch, status, expect_ra):
    resp = _FakeResp(status, b"busy", headers={"Retry-After": "17"}, will_close=True)
    monkeypatch.setattr(net, "_get", lambda url, extra_headers=None: (resp, "sun9-1.userapi.com", 443))
    with pytest.raises(net.NetError) as ei:
        net.download("https://sun9-1.userapi.com/a.jpg", tmp_path / "a.jpg")
    assert ei.value.status == status
    assert ei.value.retry_after == expect_ra


# ── Content-Type: text/html guard ──


@pytest.mark.parametrize("name", ["photo.jpg", "voice.ogg", "track.mp3", "clip.mp4"])
def test_download_rejects_html_for_binary_media(tmp_path, monkeypatch, name):
    body = b"<html><body>Error</body></html>"
    resp = _FakeResp(200, body, headers={"Content-Type": "text/html; charset=utf-8",
                                         "Content-Length": str(len(body))}, will_close=True)
    monkeypatch.setattr(net, "_get", lambda url, extra_headers=None: (resp, "sun9-1.userapi.com", 443))
    dest = tmp_path / name
    with pytest.raises(net.NetError) as ei:
        net.download(f"https://sun9-1.userapi.com/{name}", dest)
    assert "HTML" in str(ei.value) and "страниц" in str(ei.value)
    assert not dest.exists()
    assert not (tmp_path / f"{name}.part").exists()


@pytest.mark.parametrize("name", ["doc.html", "note.txt"])
def test_download_allows_html_for_non_binary_docs(tmp_path, monkeypatch, name):
    body = b"<html><body>Doc</body></html>"
    resp = _FakeResp(200, body, headers={"Content-Type": "text/html; charset=utf-8",
                                         "Content-Length": str(len(body))}, will_close=True)
    monkeypatch.setattr(net, "_get", lambda url, extra_headers=None: (resp, "psv4.userapi.com", 443))
    dest = tmp_path / name
    size = net.download(f"https://psv4.userapi.com/{name}", dest)
    assert size == len(body)
    assert dest.read_bytes() == body


# ── Range resume (206 / 200 / 416 / mid-stream drop) ──


def test_download_resumes_with_range_206(tmp_path, monkeypatch):
    dest = tmp_path / "big.jpg"
    part = tmp_path / "big.jpg.part"
    part.write_bytes(b"ABCD")
    seen_headers: list[dict | None] = []

    def fake_get(url, extra_headers=None):
        seen_headers.append(extra_headers)
        resp = _FakeResp(
            206,
            b"EFGHIJ",
            headers={"Content-Range": "bytes 4-9/10", "Content-Length": "6", "Content-Type": "image/jpeg"},
            will_close=True,
        )
        return resp, "sun9-1.userapi.com", 443

    monkeypatch.setattr(net, "_get", fake_get)
    size = net.download("https://sun9-1.userapi.com/big.jpg", dest)
    assert seen_headers == [{"Range": "bytes=4-"}]
    assert size == 10
    assert dest.read_bytes() == b"ABCDEFGHIJ"
    assert not part.exists()


def test_download_rewrites_from_zero_when_server_replies_200_to_range(tmp_path, monkeypatch):
    dest = tmp_path / "pic.jpg"
    part = tmp_path / "pic.jpg.part"
    part.write_bytes(b"OLD_PART")

    def fake_get(url, extra_headers=None):
        assert extra_headers == {"Range": "bytes=8-"}
        resp = _FakeResp(200, b"FRESH_DATA", headers={"Content-Length": "10", "Content-Type": "image/jpeg"},
                         will_close=True)
        return resp, "sun9-1.userapi.com", 443

    monkeypatch.setattr(net, "_get", fake_get)
    size = net.download("https://sun9-1.userapi.com/pic.jpg", dest)
    assert size == 10
    assert dest.read_bytes() == b"FRESH_DATA"
    assert not part.exists()


def test_download_retries_full_get_once_on_416(tmp_path, monkeypatch):
    dest = tmp_path / "pic.jpg"
    part = tmp_path / "pic.jpg.part"
    part.write_bytes(b"STALE_LONGER_PART")
    calls: list[dict | None] = []

    def fake_get(url, extra_headers=None):
        calls.append(extra_headers)
        if len(calls) == 1:
            return _FakeResp(416, b"", will_close=True), "sun9-1.userapi.com", 443
        return _FakeResp(200, b"FULL", headers={"Content-Length": "4", "Content-Type": "image/jpeg"},
                         will_close=True), "sun9-1.userapi.com", 443

    monkeypatch.setattr(net, "_get", fake_get)
    size = net.download("https://sun9-1.userapi.com/pic.jpg", dest)
    assert calls == [{"Range": "bytes=17-"}, None]
    assert size == 4
    assert dest.read_bytes() == b"FULL"
    assert not part.exists()


def test_download_keeps_part_on_midstream_drop_then_resumes(tmp_path, monkeypatch):
    dest = tmp_path / "voice.ogg"
    part = tmp_path / "voice.ogg.part"
    step = {"n": 0}

    def fake_get(url, extra_headers=None):
        step["n"] += 1
        if step["n"] == 1:
            assert extra_headers is None
            resp = _FakeResp(200, [b"12345", ConnectionResetError("reset")],
                             headers={"Content-Length": "10", "Content-Type": "audio/ogg"}, will_close=True)
            return resp, "psv4.userapi.com", 443
        assert extra_headers == {"Range": "bytes=5-"}
        resp = _FakeResp(206, b"67890",
                         headers={"Content-Range": "bytes 5-9/10", "Content-Length": "5", "Content-Type": "audio/ogg"},
                         will_close=True)
        return resp, "psv4.userapi.com", 443

    monkeypatch.setattr(net, "_get", fake_get)
    with pytest.raises(net.NetError):
        net.download("https://psv4.userapi.com/s/v1/amsg2/v.ogg", dest)
    assert part.exists() and part.read_bytes() == b"12345"

    size = net.download("https://psv4.userapi.com/s/v1/amsg2/v.ogg", dest)
    assert size == 10
    assert dest.read_bytes() == b"1234567890"
    assert not part.exists()


# ── Connection pool bounds & _get() reconnect policy ──


def test_pool_evicts_lru_and_expired_idle_connections(monkeypatch):
    net.close_all()
    closed: list[str] = []
    now = {"t": 100.0}

    class FakeConn:
        def __init__(self, host, port, timeout=None):
            self.host = host
            self.port = port
            self.sock = object()

        def close(self):
            closed.append(self.host)
            self.sock = None

    monkeypatch.setattr(net, "_Connection", FakeConn)
    monkeypatch.setattr(net, "_POOL_MAX", 3)
    monkeypatch.setattr(net, "_POOL_IDLE_TTL", 10.0)
    monkeypatch.setattr(net.time, "monotonic", lambda: now["t"])

    try:
        c1, reused1 = net._conn("h1.userapi.com", 443)
        assert not reused1
        now["t"] += 1
        net._conn("h2.userapi.com", 443)
        now["t"] += 1
        net._conn("h3.userapi.com", 443)
        now["t"] += 1
        # Повторное обращение к h1 делает его самым свежим — вытеснить должно h2
        c1_again, reused_again = net._conn("h1.userapi.com", 443)
        assert c1_again is c1 and reused_again is True
        now["t"] += 1
        net._conn("h4.userapi.com", 443)
        assert closed == ["h2.userapi.com"]

        # После истечения TTL все простаивавшие закрываются
        now["t"] += 20.0
        net._conn("h5.userapi.com", 443)
        assert set(closed) == {"h2.userapi.com", "h3.userapi.com", "h1.userapi.com", "h4.userapi.com"}
    finally:
        net.close_all()


def test_get_only_retries_silently_on_reused_pooled_connection(monkeypatch):
    net.close_all()
    attempts: list[str] = []

    class FreshFailConn:
        def __init__(self, host, port, timeout=None):
            self.sock = None

        def request(self, method, path, headers=None):
            attempts.append("fresh")
            raise TimeoutError("connect timed out")

        def close(self):
            self.sock = None

    monkeypatch.setattr(net, "_Connection", FreshFailConn)
    try:
        with pytest.raises(net.NetError):
            net._get("https://sun9-1.userapi.com/x.jpg")
        # Свежее соединение упало — повторной молчаливой попытки быть не должно
        assert attempts == ["fresh"]
    finally:
        net.close_all()

    # Теперь проверяем переиспользованное соединение: при обрыве оно один раз переоткрывается
    reused_calls: list[str] = []

    class StaleOnceConn:
        def __init__(self, host, port, timeout=None):
            self.sock = None

        def request(self, method, path, headers=None):
            if self.sock is not None:
                reused_calls.append("stale")
                raise http.client.RemoteDisconnected("closed")
            reused_calls.append("reconnect")
            self.sock = object()

        def getresponse(self):
            return _FakeResp(200, b"ok", will_close=False)

        def close(self):
            self.sock = None

    monkeypatch.setattr(net, "_Connection", StaleOnceConn)
    try:
        # Кладём «уже открытое» соединение в пул
        stale = StaleOnceConn("sun9-1.userapi.com", 443)
        stale.sock = object()
        net._pool()[("sun9-1.userapi.com", 443)] = (stale, time.monotonic())
        resp, host, _port = net._get("https://sun9-1.userapi.com/x.jpg")
        assert resp.status == 200 and host == "sun9-1.userapi.com"
        assert reused_calls == ["stale", "reconnect"]
    finally:
        net.close_all()


# ── firewall.connect(): CONNECT_TIMEOUT & IPv4-first fallback ──


def test_firewall_connect_uses_short_connect_timeout_and_remembers_ipv6_failure(monkeypatch):
    host = "sun9-ipv6test.userapi.com"
    firewall._ipv6_failed_hosts.discard(host)
    infos = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2a00:1450::1", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("87.240.137.164", 443)),
    ]
    events: list[tuple] = []

    class FakeSocket:
        def __init__(self, family, type_, proto):
            self.family = family
            self.timeouts: list[float] = []
            self.closed = False

        def settimeout(self, t):
            self.timeouts.append(t)

        def connect(self, addr):
            events.append((self.family, addr, list(self.timeouts)))
            if self.family == socket.AF_INET6:
                raise TimeoutError("ipv6 blackhole")

        def close(self):
            self.closed = True

    monkeypatch.setattr(firewall, "resolve", lambda h, p: list(infos))
    monkeypatch.setattr(firewall.socket, "socket", FakeSocket)
    try:
        sock1 = firewall.connect(host, 443, timeout=60)
        assert sock1.family == socket.AF_INET
        # Сначала пытался IPv6 с CONNECT_TIMEOUT (10), затем IPv4 с CONNECT_TIMEOUT, потом поднял до 60
        assert events[0][0] == socket.AF_INET6 and events[0][2] == [firewall.CONNECT_TIMEOUT]
        assert events[1][0] == socket.AF_INET and events[1][2] == [firewall.CONNECT_TIMEOUT]
        assert sock1.timeouts == [firewall.CONNECT_TIMEOUT, 60]

        # Второй вызов для того же хоста сразу идёт на IPv4 первым — без потери времени на IPv6
        events.clear()
        sock2 = firewall.connect(host, 443, timeout=60)
        assert sock2.family == socket.AF_INET
        assert len(events) == 1 and events[0][0] == socket.AF_INET
    finally:
        firewall._ipv6_failed_hosts.discard(host)


# ── media.Downloader: 403 retryable, per-host cooldown, Retry-After, abort, safe logging ──


def test_backoff_delay_exponential_cap_and_retry_after(monkeypatch):
    monkeypatch.setattr(media, "BACKOFF_BASE", 2.0)
    monkeypatch.setattr(media, "BACKOFF_FACTOR", 2.5)
    monkeypatch.setattr(media, "BACKOFF_MAX", 60.0)
    monkeypatch.setattr(media.random, "uniform", lambda a, b: 1.0)
    assert media._backoff_delay(1) == pytest.approx(2.0)
    assert media._backoff_delay(2) == pytest.approx(5.0)
    assert media._backoff_delay(3) == pytest.approx(12.5)
    assert media._backoff_delay(10) == pytest.approx(60.0)
    # Retry-After перебивает меньшую паузу и ограничивается RETRY_AFTER_MAX
    assert media._backoff_delay(1, retry_after=25.0) == pytest.approx(25.0)
    assert media._backoff_delay(1, retry_after=9999.0) == pytest.approx(media.RETRY_AFTER_MAX)


def test_media_403_is_retried_while_404_is_immediate_final(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(media, "BACKOFF_BASE", 0.01)
    store = Store(tmp_path / DB_NAME)
    secret_url = "https://sun9-1.userapi.com/impg/x.jpg?sign=TOP_SECRET_TOKEN"
    gone_url = "https://sun9-2.userapi.com/impg/gone.jpg?sign=ANOTHER_SECRET"
    calls = {"403": 0, "404": 0}

    def fake_download(url: str, dest: Path) -> int:
        if "gone.jpg" in url:
            calls["404"] += 1
            raise net.NetError("sun9-2.userapi.com ответил 404", 404, "sun9-2.userapi.com")
        calls["403"] += 1
        if calls["403"] < 3:
            raise net.NetError("sun9-1.userapi.com ответил 403", 403, "sun9-1.userapi.com")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"ok")
        return 2

    monkeypatch.setattr(net, "download", fake_download)
    try:
        store.add_media("photos/retry403.jpg", secret_url, "photos")
        store.add_media("photos/gone404.jpg", gone_url, "photos")
        with caplog.at_level(logging.WARNING, logger="vkbackup"):
            dl = media.Downloader(store, tmp_path / "out", workers=2)
            dl.start()
            dl.finish()
            dl.join(10)
        assert calls == {"403": 3, "404": 1}
        assert store.media_status("photos/retry403.jpg") == "done"
        assert store.media_status("photos/gone404.jpg") == "failed"
        # В журнале есть предупреждения с хостами, но ни одного сырого URL или токена
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "sun9-1.userapi.com" in joined and "sun9-2.userapi.com" in joined
        assert "TOP_SECRET_TOKEN" not in joined and "ANOTHER_SECRET" not in joined
        assert "impg/" not in joined
    finally:
        store.close()


def test_media_403_moves_to_waiting_after_max_tries(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "BACKOFF_BASE", 0.005)
    store = Store(tmp_path / DB_NAME)
    calls = {"n": 0}

    def always_403(url: str, dest: Path) -> int:
        calls["n"] += 1
        raise net.NetError("sun9-9.userapi.com ответил 403", 403, "sun9-9.userapi.com")

    monkeypatch.setattr(net, "download", always_403)
    try:
        store.add_media("photos/waf.jpg", "https://sun9-9.userapi.com/waf.jpg", "photos")
        dl = media.Downloader(store, tmp_path / "out", workers=1)
        dl.start()
        dl.finish()
        dl.join(10)
        assert calls["n"] == media.MAX_TRIES
        assert store.waiting_media(media.MAX_TRIES) == 1
        assert store.failed_media() == []
    finally:
        store.close()


def test_media_skips_cooling_host_and_downloads_ready_host_first(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "BACKOFF_BASE", 0.0)
    store = Store(tmp_path / DB_NAME)
    order: list[str] = []
    a_calls = {"n": 0}

    def fake_download(url: str, dest: Path) -> int:
        if "slow.userapi.com" in url:
            a_calls["n"] += 1
            order.append(f"slow-{a_calls['n']}")
            if a_calls["n"] == 1:
                raise net.NetError("slow.userapi.com ответил 429", 429, "slow.userapi.com", retry_after=0.15)
        else:
            order.append("fast")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"data")
        return 4

    monkeypatch.setattr(net, "download", fake_download)
    try:
        store.add_media("photos/a.jpg", "https://slow.userapi.com/a.jpg", "photos")
        store.add_media("photos/b.jpg", "https://fast.userapi.com/b.jpg", "photos")
        # Один поток: после 429 с Retry-After на slow он обязан сразу забрать fast, не дожидаясь паузы
        dl = media.Downloader(store, tmp_path / "out", workers=1)
        dl.start()
        dl.finish()
        dl.join(10)
        assert order == ["slow-1", "fast", "slow-2"]
        assert store.media_status("photos/a.jpg") == "done"
        assert store.media_status("photos/b.jpg") == "done"
    finally:
        store.close()


def test_media_abort_interrupts_cooldown_wait_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "BACKOFF_BASE", 0.0)
    store = Store(tmp_path / DB_NAME)
    hit = {"n": 0}

    def fake_download(url: str, dest: Path) -> int:
        hit["n"] += 1
        raise net.NetError("sun9-5.userapi.com ответил 429", 429, "sun9-5.userapi.com", retry_after=30.0)

    monkeypatch.setattr(net, "download", fake_download)
    try:
        store.add_media("photos/a.jpg", "https://sun9-5.userapi.com/a.jpg", "photos")
        dl = media.Downloader(store, tmp_path / "out", workers=1)
        dl.start()
        dl.finish()
        deadline = time.monotonic() + 5.0
        while hit["n"] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        t0 = time.monotonic()
        dl.abort()
        dl.join(5)
        assert not dl.alive()
        assert time.monotonic() - t0 < 1.0
    finally:
        store.close()
