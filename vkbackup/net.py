"""Единственный HTTP-клиент программы — на стандартной библиотеке Python, без сторонних.

Программа делает в интернете ровно одно: скачивает файл по прямой ссылке из архива ВК
(download). Других запросов нет, и всё, что уходит на сервер, видно в этом файле:
- только GET, только HTTPS с проверкой сертификата: http:// превращается в https://;
- соединение открывает сетевой замок (firewall.connect): имя не из белого списка
  не ищется и не соединяется, даже если на него ведёт перенаправление;
- заголовки — только User-Agent, Accept-Encoding (и Range при докачке оборванного файла):
  ни cookies, ни данных аккаунта, ни содержимого архива на сервер не уходит. Прокси из настроек
  системы не используются;
- в тексте ошибок — только имя сервера, без пути и параметров ссылки.
"""

from __future__ import annotations

import contextlib
import datetime
import email.utils
import http.client
import math
import os
import re
import ssl
import threading
import time
import urllib.parse
from pathlib import Path

from vkbackup import APP_VERSION, firewall
from vkbackup.files import long_path

TIMEOUT = 60
MAX_REDIRECTS = 5
USER_AGENT = f"VKBackup/{APP_VERSION}"
_CHUNK = 256 * 1024
_MAX_DRAIN = 64 * 1024
_POOL_MAX = 12
_POOL_IDLE_TTL = 45.0

_PATH_SAFE = "/:@!$&'()*+,;=~-._%[]"
_QUERY_SAFE = "/:@!$&'()*+,;=~-._%[]?"
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)
# Бинарные медиаформаты: если сервер вернул для них HTML-страницу с кодом 200, файл битый
_BINARY_MEDIA_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".webp",
    ".ogg", ".oga", ".opus", ".mp3", ".m4a",
    ".mp4", ".webm",
})
_HTML_MIME = frozenset({"text/html", "application/xhtml+xml"})

_SSL = ssl.create_default_context()
_tls = threading.local()


class DownloadAborted(Exception):
    """Скачивание прервано кнопкой «Остановить»."""


def set_cancel_event(event: threading.Event | None) -> None:
    """Флаг остановки для текущего потока: обрывает чтение больших файлов между кусками."""
    _tls.cancel = event


class NetError(OSError):
    """Сеть или сервер не ответили как надо. Текст — без пути и параметров адреса."""

    def __init__(self, message: str, status: int | None = None, host: str = "",
                 retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.host = host
        self.retry_after = retry_after


class _Connection(http.client.HTTPSConnection):
    """HTTPS-соединение, адрес для которого выдаёт только сетевой замок."""

    def connect(self) -> None:
        sock = firewall.connect(self.host, self.port, self.timeout)
        try:
            self.sock = _SSL.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Разбирает заголовок Retry-After: секунды или HTTP-дату -> секунды ожидания (>= 0)."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
    except ValueError:
        secs = None
    if secs is not None:
        return max(0.0, secs) if math.isfinite(secs) else None
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    cur = time.time() if now is None else now
    return max(0.0, dt.timestamp() - cur)


def split_url(url: str) -> tuple[str, int, str]:
    """(имя, порт, путь с параметрами). http:// → https://, порт — только стандартный; иначе — отказ."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        raise NetError("некорректный адрес") from None
    if parts.scheme not in ("https", "http"):
        raise NetError("адрес не https")
    host = (parts.hostname or "").lower()
    if not host:
        raise NetError("в адресе нет сервера")
    allowed_ports = (None, 443, 80) if parts.scheme == "http" else (None, 443)
    if parts.port not in allowed_ports:
        raise NetError(f"{host}: нестандартный порт")
    port = 443
    # Пробелы и кириллица в пути/параметрах без кодирования вызывают InvalidURL в http.client;
    # знак «%» оставляем нетронутым, чтобы не перекодировать уже подписанные параметры ВК.
    path = urllib.parse.quote(parts.path or "/", safe=_PATH_SAFE)
    if parts.query:
        path += "?" + urllib.parse.quote(parts.query, safe=_QUERY_SAFE)
    return host, port, path


def _pool() -> dict[tuple[str, int], tuple[_Connection, float]]:
    pool = getattr(_tls, "pool", None)
    if pool is None:
        pool = _tls.pool = {}
    return pool


def _evict_expired(pool: dict[tuple[str, int], tuple[_Connection, float]], now: float) -> None:
    expired = [key for key, (_conn_obj, ts) in pool.items() if now - ts > _POOL_IDLE_TTL]
    for key in expired:
        entry = pool.pop(key, None)
        if entry is not None:
            entry[0].close()


def _conn(host: str, port: int) -> tuple[_Connection, bool]:
    """Берёт соединение из ограниченного пула потока. Возвращает (соединение, взято_повторно)."""
    pool = _pool()
    now = time.monotonic()
    _evict_expired(pool, now)
    key = (host, port)
    entry = pool.pop(key, None)
    if entry is not None:
        conn = entry[0]
        pool[key] = (conn, now)
        return conn, conn.sock is not None
    while len(pool) >= _POOL_MAX:
        old_key = next(iter(pool))
        old_entry = pool.pop(old_key)
        old_entry[0].close()
    conn = _Connection(host, port, timeout=TIMEOUT)
    pool[key] = (conn, now)
    return conn, False


def _touch(host: str, port: int) -> None:
    pool = getattr(_tls, "pool", None)
    if not pool:
        return
    key = (host, port)
    entry = pool.pop(key, None)
    if entry is not None:
        pool[key] = (entry[0], time.monotonic())


def _drop(host: str, port: int) -> None:
    entry = getattr(_tls, "pool", {}).pop((host, port), None)
    if entry is not None:
        entry[0].close()


def close_all() -> None:
    """Закрыть соединения этого потока (в конце работы потока)."""
    _tls.cancel = None
    for key in list(getattr(_tls, "pool", {})):
        _drop(*key)


def _drain_or_drop(resp: http.client.HTTPResponse, host: str, port: int) -> None:
    """Дочитывает небольшой ответ (ошибка/редирект), чтобы переиспользовать сокет, иначе закрывает его."""
    if resp.will_close:
        _drop(host, port)
        return
    try:
        resp.read(_MAX_DRAIN)
        if resp.read(1):
            _drop(host, port)
        else:
            _touch(host, port)
    except (OSError, http.client.HTTPException):
        _drop(host, port)


def _get(url: str, extra_headers: dict[str, str] | None = None):
    """GET с переходами по перенаправлениям. Возвращает (ответ, имя сервера, порт)."""
    hdrs = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if extra_headers:
        hdrs.update(extra_headers)
    cancel = getattr(_tls, "cancel", None)
    for _ in range(MAX_REDIRECTS + 1):
        if cancel is not None and cancel.is_set():
            raise DownloadAborted()
        host, port, path = split_url(url)
        for attempt in (1, 2):
            conn, reused = _conn(host, port)
            try:
                conn.request("GET", path, headers=hdrs)
                resp = conn.getresponse()
                break
            except firewall.BlockedConnection:
                _drop(host, port)
                raise
            except (OSError, http.client.HTTPException) as e:
                _drop(host, port)
                # Повторяем молча один раз только если сервер закрыл уже открытое соединение из пула
                if not reused or attempt == 2:
                    raise NetError(f"нет связи с {host}: {type(e).__name__}", host=host) from None
        if resp.status in (301, 302, 303, 307, 308):
            location = resp.getheader("Location") or ""
            _drain_or_drop(resp, host, port)
            if not location:
                raise NetError(f"{host}: перенаправление без адреса", resp.status, host)
            url = urllib.parse.urljoin(f"https://{host}{path}", location)
            continue
        return resp, host, port
    raise NetError("слишком много перенаправлений")


def _part_size(part: Path) -> int:
    try:
        st = part.stat()
        return st.st_size if part.is_file() else 0
    except OSError:
        return 0


def _parse_content_range(header: str | None) -> tuple[int, int, int | None] | None:
    if not header:
        return None
    m = _CONTENT_RANGE_RE.match(header.strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    if end < start:
        return None
    total = int(m.group(3)) if m.group(3).isdigit() else None
    if total is not None and end >= total:
        return None
    return start, end, total


def _is_unexpected_html(dest: Path, resp: http.client.HTTPResponse) -> bool:
    if dest.suffix.lower() not in _BINARY_MEDIA_EXTS:
        return False
    ctype = (resp.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
    return ctype in _HTML_MIME


def download(url: str, dest: Path) -> int:
    """Файл по адресу — в dest. Пишет во временный dest.part и переименовывает: обрыв не оставит
    половину файла под настоящим именем. Если dest.part уже есть, пробует докачать через Range.
    Возвращает размер в байтах."""
    target = Path(long_path(str(dest)))
    part = Path(long_path(str(dest.with_name(dest.name + ".part"))))
    resume_from = _part_size(part)
    extra = {"Range": f"bytes={resume_from}-"} if resume_from > 0 else None
    resp, host, port = _get(url, extra_headers=extra)

    if resp.status == 416 and resume_from > 0:
        _drain_or_drop(resp, host, port)
        with contextlib.suppress(OSError):
            part.unlink()
        resume_from = 0
        resp, host, port = _get(url)

    append_mode = False
    expected_total: int | None = None
    expected_range_len: int | None = None
    if resp.status == 206 and resume_from > 0:
        cr = _parse_content_range(resp.getheader("Content-Range"))
        if cr is None or cr[0] != resume_from:
            _drain_or_drop(resp, host, port)
            with contextlib.suppress(OSError):
                part.unlink()
            resume_from = 0
            resp, host, port = _get(url)
        else:
            append_mode = True
            expected_range_len = cr[1] - cr[0] + 1
            expected_total = cr[2]

    if not append_mode:
        if resp.status != 200:
            retry_after = _parse_retry_after(resp.getheader("Retry-After")) if resp.status in (429, 503) else None
            _drain_or_drop(resp, host, port)
            if resp.status in (404, 410):
                with contextlib.suppress(OSError):
                    part.unlink()
            raise NetError(f"{host} ответил {resp.status}", resp.status, host, retry_after=retry_after)
        resume_from = 0
        cl = resp.getheader("Content-Length")
        if cl and cl.isdigit():
            expected_total = int(cl)

    if _is_unexpected_html(dest, resp):
        _drain_or_drop(resp, host, port)
        with contextlib.suppress(OSError):
            part.unlink()
        raise NetError(f"{host} прислал HTML-страницу вместо файла", resp.status, host)

    cancel = getattr(_tls, "cancel", None)
    written = 0
    keep_part = False
    try:
        # Ошибки записи (нет места, нет доступа к папке) — это OSError с диска, не NetError:
        # их видно отдельно и с ними не помогут повторы
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(part, "ab" if append_mode else "wb") as f:
            while True:
                if cancel is not None and cancel.is_set():
                    keep_part = (resume_from + written) > 0
                    raise DownloadAborted()
                try:
                    chunk = resp.read(_CHUNK)
                except (OSError, http.client.HTTPException) as e:
                    keep_part = (resume_from + written) > 0
                    raise NetError(f"{host}: обрыв при скачивании ({type(e).__name__})",
                                   host=host) from None
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        size = resume_from + written
        expected_part = resp.getheader("Content-Length")
        if expected_part and expected_part.isdigit() and int(expected_part) != written:
            keep_part = written < int(expected_part) and size > 0
            raise NetError(f"{host} прислал файл не целиком", host=host)
        if expected_range_len is not None and written != expected_range_len:
            keep_part = written < expected_range_len and size > 0
            raise NetError(f"{host} прислал файл не целиком", host=host)
        if expected_total is not None and size != expected_total:
            keep_part = 0 < size < expected_total
            raise NetError(f"{host} прислал файл не целиком", host=host)
        os.replace(part, target)
    except BaseException:
        _drop(host, port)
        if not keep_part:
            with contextlib.suppress(OSError):
                part.unlink()
        raise
    if resp.will_close:
        _drop(host, port)
    else:
        _touch(host, port)
    return size
