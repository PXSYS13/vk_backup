"""Весь путь: архив ВК → база → файлы → страницы. Сеть подменена: тесты в интернет не ходят."""

import csv
import re
import time
from pathlib import Path

import fake_archive
import pytest

from vkbackup import media, net
from vkbackup.backup import Backup, render_archive
from vkbackup.store import DB_NAME, Store

ALL = ["messages", "friends", "photos", "videos", "wall", "music", "docs"]


@pytest.fixture
def fake_net(monkeypatch):
    """net.download пишет в файл адрес вместо содержимого; 404 — для адресов с «missing»."""
    calls = []

    def download(url, dest: Path):
        calls.append(url)
        if "missing" in url:
            raise net.NetError("sun9-1.userapi.com ответил 404", 404, "sun9-1.userapi.com")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(url.encode())
        return len(url)

    monkeypatch.setattr(net, "download", download)
    monkeypatch.setattr("vkbackup.firewall.installed", lambda: True)
    return calls


def run(archive, out, download=True, sections=ALL):
    b = Backup()
    assert b.start(archive, out, sections, download)
    b.wait(30)
    return b.snapshot()


def test_offline_run_builds_pages_without_network(archive_zip, tmp_path, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("без галочки «Скачать файлы» сети быть не должно")
    monkeypatch.setattr(net, "download", no_network)
    out = tmp_path / "out"
    snap = run(archive_zip, out, download=False)
    assert snap["state"] == "done", snap
    assert snap["counts"] == {"friends": 2, "photos": 2, "videos": 1, "wall": 2, "music": 2, "docs": 1,
                              "messages": 8}
    for page in ("index.html", "messages/index.html", "friends/index.html", "photos/index.html",
                 "videos/index.html", "wall/index.html", "music/index.html", "docs/index.html", "assets/style.css"):
        assert (out / page).exists(), page
    store = Store(out / DB_NAME)
    try:
        assert store.media_stats() == {}
    finally:
        store.close()


def test_full_run_downloads_and_links_files(archive_zip, tmp_path, fake_net):
    out = tmp_path / "out"
    snap = run(archive_zip, out)
    assert snap["state"] == "done", snap
    # Фото альбомов, фото и голосовое из переписки, документ, обложка видео, аватарка
    assert fake_archive.VOICE_URL in fake_net and fake_archive.DOC_URL in fake_net
    assert fake_archive.THUMB_URL in fake_net and fake_archive.AVATAR_URL in fake_net
    assert not any("vk.com" in u.split("/")[2] for u in fake_net)  # сайт ВК — никогда
    chat = out / "messages" / "Пётр Тестов (2002)"
    page = (chat / "messages.html").read_text(encoding="utf-8")
    assert 'src="photos/105_1.jpg"' in page.replace("../../messages/Пётр Тестов (2002)/", "")
    assert "voice_messages/103_1.ogg" in page and "<audio" in page
    assert "ВК не кладёт пересланные сообщения в архив" in page
    assert "изменено" in page
    # Порядок — от старых к новым, разбивка по дням
    assert page.index("Привет &amp; пока") < page.index("исправленное")
    assert page.count('class="day"') == 4
    txt = (chat / "messages.txt").read_text(encoding="utf-8")
    assert "Иван Проверкин: Привет & пока <b>" in txt
    # Фото со стены нашлось в альбоме «Фото на стене» по ссылке vk.com/photo…
    wall = (out / "wall" / "index.html").read_text(encoding="utf-8")
    assert "photos/Фото на стене/2014-05-07_1001_9002.jpg" in wall
    assert "Классное фото" in wall


def test_rerun_does_not_download_again(archive_zip, tmp_path, fake_net):
    out = tmp_path / "out"
    run(archive_zip, out)
    first = len(fake_net)
    snap = run(archive_zip, out)
    assert snap["state"] == "done"
    assert len(fake_net) == first


def test_failed_files_are_reported_and_retryable(archive_zip, tmp_path, fake_net, monkeypatch):
    monkeypatch.setattr(fake_archive, "PHOTO_URL", fake_archive.PHOTO_URL + "&missing=1")
    z = fake_archive.build(tmp_path / "broken.zip")
    out = tmp_path / "out"
    assert run(z, out)["state"] == "done"
    store = Store(out / DB_NAME)
    try:
        failed = store.failed_media()
        assert failed and all("404" in f["error"] for f in failed)
        assert store.retry_failed_media() == len(failed)
    finally:
        store.close()
    page = (out / "photos" / "Море_ 2014_ (555)" / "index.html").read_text(encoding="utf-8")
    assert "не скачалось" in page


def test_pages_never_load_anything_from_internet(archive_zip, tmp_path, fake_net):
    out = tmp_path / "out"
    run(archive_zip, out)
    pages = list(out.rglob("*.html"))
    assert len(pages) > 8
    for p in pages:
        text = p.read_text(encoding="utf-8")
        assert 'http-equiv="Content-Security-Policy"' in text, p
        assert "script-src 'none'" in text and "connect-src 'none'" in text
        assert "<script" not in text.lower(), p
        # Всё, что страница загружает сама (src, stylesheet), — только из папки архива
        for attr in re.findall(r'(?:src|href)="([^"]+)"', text):
            if attr.startswith("http"):
                assert re.search(rf'<a [^>]*href="{re.escape(attr)}"', text), (p, attr)


def test_friends_and_music_tables(archive_zip, tmp_path, fake_net):
    out = tmp_path / "out"
    run(archive_zip, out)
    rows = list(csv.reader((out / "friends" / "friends.csv").read_text(encoding="utf-8-sig").splitlines()))
    assert rows[0][:3] == ["id", "Имя", "Ссылка"]
    assert ["2002", "Пётр Тестов", "https://vk.com/id2002"] == rows[2][:3] or \
        ["2002", "Пётр Тестов", "https://vk.com/id2002"] == rows[1][:3]
    assert "Кино — Группа крови" in (out / "music" / "music.txt").read_text(encoding="utf-8")
    assert "https://vk.com/video1001_5" in (out / "videos" / "videos.txt").read_text(encoding="utf-8")
    assert (out / "videos" / "video_urls.txt").read_text(encoding="utf-8").splitlines() == [
        "https://vk.com/video1001_5"
    ]


def test_render_again_from_db_only(archive_zip, tmp_path, fake_net):
    out = tmp_path / "out"
    run(archive_zip, out)
    (out / "index.html").unlink()
    store = Store(out / DB_NAME)
    try:
        sections = render_archive(store, out)
    finally:
        store.close()
    assert (out / "index.html").exists()
    assert set(sections) == set(ALL)


def test_downloader_refuses_paths_outside_archive(tmp_path, fake_net):
    store = Store(tmp_path / DB_NAME)
    try:
        store.add_media("../evil.jpg", fake_archive.PHOTO_URL, "photos")
        store.add_media("photos/ok.jpg", fake_archive.PHOTO_URL, "photos")
        d = media.Downloader(store, tmp_path / "root", workers=2)
        d.start()
        d.finish()
        d.join(10)
        assert not (tmp_path / "evil.jpg").exists()
        assert (tmp_path / "root" / "photos" / "ok.jpg").exists()
        assert store.failed_media()[0]["error"] == "путь вне папки архива"
    finally:
        store.close()


def test_disk_error_stops_backup(archive_zip, tmp_path, monkeypatch):
    monkeypatch.setattr("vkbackup.firewall.installed", lambda: True)

    def full_disk(url, dest):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(net, "download", full_disk)
    snap = run(archive_zip, tmp_path / "out")
    assert snap["state"] == "error" and snap["problem"] == "disk"


def test_not_an_archive_is_explained(tmp_path):
    (tmp_path / "x.zip").write_bytes(b"nope")
    snap = run(tmp_path / "x.zip", tmp_path / "out", download=False)
    assert snap["state"] == "error" and snap["problem"] == "archive"


@pytest.fixture
def flaky_voice(monkeypatch, fake_net):
    """Голосовое лежит на сервере ВК, который не отвечает (504) первые `fails` попыток."""
    monkeypatch.setattr(media, "BACKOFF_BASE", 0.01)
    state = {"fails": 4, "calls": 0}
    good = net.download

    def download(url, dest):
        if url == fake_archive.VOICE_URL:
            state["calls"] += 1
            if state["calls"] <= state["fails"]:
                raise net.NetError("psv4.userapi.com ответил 504", 504, "psv4.userapi.com")
        return good(url, dest)

    monkeypatch.setattr(net, "download", download)
    return state


def _until(b, check, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end and not check(b.snapshot()):
        time.sleep(0.02)
    return b.snapshot()


def test_vk_outage_files_are_retried_until_they_come(archive_zip, tmp_path, flaky_voice, monkeypatch):
    monkeypatch.setattr("vkbackup.backup.RETRY_EVERY", 0.05)
    out = tmp_path / "out"
    snap = run(archive_zip, out)
    assert snap["state"] == "done", snap
    # 3 попытки в первом проходе, потом по одной на круг: 4-я — неудача, 5-я — скачалось
    assert flaky_voice["calls"] == 5
    assert [(r["tried"], r["got"]) for r in snap["rounds"]] == [(1, 0), (1, 1)]
    page = (out / "messages" / "Пётр Тестов (2002)" / "messages.html").read_text(encoding="utf-8")
    assert "voice_messages/103_1.ogg" in page and "<audio" in page
    store = Store(out / DB_NAME)
    try:
        assert store.waiting_media() == 0 and store.failed_media() == []
    finally:
        store.close()


def test_waiting_for_vk_can_be_stopped_and_pages_are_ready(archive_zip, tmp_path, flaky_voice, monkeypatch):
    monkeypatch.setattr("vkbackup.backup.RETRY_EVERY", 600)
    flaky_voice["fails"] = 10**6
    out = tmp_path / "out"
    b = Backup()
    assert b.start(archive_zip, out, ALL, True)
    snap = _until(b, lambda s: s["step"] == "waiting")
    assert snap["step"] == "waiting" and snap["next_retry"] > time.time()
    assert "ждёт серверов ВК" in snap["text"]
    assert (out / "index.html").exists()  # архив уже можно смотреть
    store = Store(out / DB_NAME)
    try:
        assert store.waiting_media() == 1
        assert store.media_stats()["messages"]["waiting"] == 1
    finally:
        store.close()
    b.stop()
    b.wait(10)
    assert b.snapshot()["state"] == "stopped"


def test_retry_now_skips_the_wait(archive_zip, tmp_path, flaky_voice, monkeypatch):
    monkeypatch.setattr("vkbackup.backup.RETRY_EVERY", 600)
    flaky_voice["fails"] = 3
    b = Backup()
    assert not b.retry_now()  # ещё ничего не ждём
    assert b.start(archive_zip, tmp_path / "out", ALL, True)
    _until(b, lambda s: s["step"] == "waiting")
    assert b.retry_now()
    b.wait(10)
    assert b.snapshot()["state"] == "done"
    assert flaky_voice["calls"] == 4


def test_fresh_link_gets_fresh_tries(tmp_path):
    store = Store(tmp_path / DB_NAME)
    try:
        store.add_media("a.jpg", "https://sun9-1.userapi.com/old", "photos")
        for _ in range(3):
            store.media_failed("a.jpg", "504", final=False)
        assert store.waiting_media() == 1 and store.pending_media() == []
        store.add_media("a.jpg", "https://sun9-1.userapi.com/old", "photos")  # тот же адрес — ничего
        assert store.waiting_media() == 1
        store.media_failed("a.jpg", "403", final=True)
        store.add_media("a.jpg", "https://sun9-1.userapi.com/new", "photos")  # свежий архив
        assert store.pending_media() == [("a.jpg", "https://sun9-1.userapi.com/new")]
    finally:
        store.close()


def test_net_split_url_and_user_agent():
    from vkbackup import APP_VERSION
    assert APP_VERSION in net.USER_AGENT
    assert net.split_url("http://sun9-1.userapi.com:80/a.jpg") == ("sun9-1.userapi.com", 443, "/a.jpg")
    with pytest.raises(net.NetError):
        net.split_url("https://sun9-1.userapi.com:8080/a.jpg")


def test_render_fixes_links_percent_and_zero_dates(tmp_path):
    from vkbackup.render import base, messages, sections

    # rel() экранирует % и #, но сохраняет явный якорь fragment
    assert base.rel("photos/100% #1/a.jpg", 1) == "../photos/100%25 %231/a.jpg"
    assert base.rel("messages/Чат/messages.html", 1, fragment="m42") == "../messages/Чат/messages.html#m42"
    # ext_link не пропускает javascript:
    assert "javascript:" not in base.ext_link("javascript:alert(1)", "клик")
    # day(0) не рисует 1970 год
    assert base.day(0) == ""

    store = Store(tmp_path / DB_NAME)
    try:
        store.put("profile", "me", {"id": 1, "name": "Тест"})
        store.put("conversation", 5, {"peer_id": 5, "title": "Чат", "dir": "messages/Чат (5)"})
        store.put_messages(5, [{"id": 1, "date": 0, "from_name": "А", "out": False, "text": "Без даты"}])
        store.put("track", "1:000000", {"artist": "", "title": "Сольный трек", "duration": "1:00", "album": "А"})
        messages.render_all(store, tmp_path, "Тест")
        sections.render_music(store, tmp_path)
    finally:
        store.close()
    chat_html = (tmp_path / "messages" / "Чат (5)" / "messages.html").read_text(encoding="utf-8")
    assert "1970" not in chat_html and "Без даты" in chat_html
    music_txt = (tmp_path / "music" / "music.txt").read_text(encoding="utf-8")
    assert music_txt.strip() == "Сольный трек"


def test_importer_sorts_music_pages_numerically_and_deduplicates_docs(tmp_path):
    import zipfile
    from vkbackup import importer
    from vkbackup.archive import Archive

    zpath = tmp_path / "num.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("index.html", fake_archive.files()["index.html"].encode("cp1251"))
        for num in (0, 50, 100):
            page = fake_archive.page(["Профиль", "Музыка", "Плейлист"],
                                     f'<div class="audio__title">Исп — Трек {num}</div>'
                                     f'<span class="fl_r audio__duration">1:00</span>', 4)
            z.writestr(f"audio/audio-albums/1/audios{num}.html", page.encode("cp1251"))
        docs_page = fake_archive.page(["Профиль", "Файлы"], f"""
          <div class="item"><div class='item__main'><a href="{fake_archive.DOC_URL}">Скан.pdf</a></div></div>
          <div class="item"><div class='item__main'><a href="{fake_archive.DOC_URL}?v=2">Скан.pdf</a></div></div>
        """, 1)
        z.writestr("profile/documents.html", docs_page.encode("cp1251"))

    store = Store(tmp_path / DB_NAME)
    try:
        with Archive(zpath) as a:
            ctx = importer.Ctx(archive=a, store=store, sections=("music", "docs"), download=True)
            importer.import_archive(ctx)
        tracks = store.all("track")
        assert [t["title"] for t in tracks] == ["Трек 0", "Трек 50", "Трек 100"]
        docs = store.all("doc")
        assert len({d["file"] for d in docs}) == 2
    finally:
        store.close()


def test_importer_paginated_docs_and_archive_diagnostics(tmp_path):
    import zipfile
    from vkbackup import importer
    from vkbackup.archive import Archive

    zpath = tmp_path / "diag.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("index.html", fake_archive.files()["index.html"].encode("cp1251"))
        z.writestr("profile/documents0.html", fake_archive.page(["Файлы"], """
          <div class="item"><div class='item__main'><a href="https://vk.com/doc1_1">first.pdf</a></div></div>
        """, 1).encode("cp1251"))
        z.writestr("profile/documents50.html", fake_archive.page(["Файлы"], """
          <div class="item"><div class='item__main'><a href="https://vk.com/doc1_2">second.pdf</a></div></div>
          <div class="item"><div class='item__main'><a href="https://pp.vk.me/c1/doc.pdf">legacy.pdf</a></div></div>
        """, 1).encode("cp1251"))
        z.writestr("stories/stories0.html", b"<html></html>")
        z.writestr("faves/faves0.html", b"<html></html>")

    store = Store(tmp_path / DB_NAME)
    try:
        with Archive(zpath) as a:
            ctx = importer.Ctx(archive=a, store=store, sections=("docs",), download=False)
            n = importer.import_archive(ctx)
        assert n == {"docs": 3}
        assert [d["title"] for d in store.all("doc")] == ["first.pdf", "second.pdf", "legacy.pdf"]
        assert store.get_progress("skipped_hosts") == {"pp.vk.me": 1}
        assert store.get_progress("extra_folders") == ["faves", "stories"]
    finally:
        store.close()


def test_store_waiting_diagnostics_and_recovery_roundtrip(tmp_path, fake_net, monkeypatch):
    from vkbackup import recovery

    monkeypatch.setattr(fake_archive, "PHOTO_URL", fake_archive.PHOTO_URL + "&missing=1")
    z = fake_archive.build(tmp_path / "rec.zip")
    out = tmp_path / "out"
    assert run(z, out)["state"] == "done"

    store = Store(out / DB_NAME)
    try:
        # Имитируем файл в статусе waiting (status='pending', tries >= MAX_TRIES)
        store.add_media("wall/photos/wait_1.jpg", "https://sun9-1.userapi.com/wait.jpg", "wall")
        for _ in range(media.MAX_TRIES):
            store.media_failed("wall/photos/wait_1.jpg", "sun9-1.userapi.com ответил 504", final=False)
        assert store.waiting_errors(media.MAX_TRIES) == [("sun9-1.userapi.com ответил 504", 1)]
        assert store.waiting_media_items(10, media.MAX_TRIES) == [
            {"path": "wall/photos/wait_1.jpg", "section": "wall", "error": "sun9-1.userapi.com ответил 504"}
        ]

        manifest = recovery.export_manifest(store)
        assert manifest["version"] == 1
        assert manifest["owner_id"] == fake_archive.OWNER_ID
        failed_paths = {item["path"]: item for item in manifest["failed_or_waiting"]}
        assert "wall/photos/wait_1.jpg" in failed_paths
        assert failed_paths["wall/photos/wait_1.jpg"]["status"] == "waiting"
        dm_photo = next(i for i in manifest["failed_or_waiting"] if i["peer_id"] == 2002 and i["msg_id"] == 105)
        assert dm_photo["att_index"] == 1 and dm_photo["ref_key"] == "msg:2002:105:1"
        album_photo = next(i for i in manifest["failed_or_waiting"] if i["photo_key"] == "1001_9001")
        assert album_photo["vk_link"] == "https://vk.com/photo1001_9001"

        link_by_ref = {item["ref_key"]: item for item in manifest["link_only"]}
        assert "doc:https://vk.com/doc1001_7" in link_by_ref
        assert "msg:2002:102:2" in link_by_ref
        doc_item = link_by_ref["doc:https://vk.com/doc1001_7"]
        dm_doc_item = link_by_ref["msg:2002:102:2"]

        # Импортируем смесь валидных и опасных/запрещённых ссылок
        res = recovery.import_urls(store, out, {
            "items": [
                {"path": doc_item["path"], "url": "https://psv4.userapi.com/fresh/report.pdf",
                 "section": "docs", "ref_key": doc_item["ref_key"]},
                {"path": dm_doc_item["path"], "url": "https://psv4.userapi.com/fresh/dm_doc.pdf",
                 "section": "messages", "ref_key": dm_doc_item["ref_key"]},
                {"path": album_photo["path"], "url": "https://sun9-11.userapi.com/fresh/p1.jpg",
                 "section": "photos", "ref_key": album_photo["ref_key"]},
                # Отклоняемые случаи
                {"path": "docs/http.pdf", "url": "http://psv4.userapi.com/insecure.pdf"},
                {"path": "docs/evil.pdf", "url": "https://vk.com/doc1_2"},
                {"path": "../escape.jpg", "url": "https://sun9-1.userapi.com/ok.jpg"},
                {"path": "index.html", "url": "https://sun9-1.userapi.com/ok.jpg"},
                {"path": "WALL/INDEX.HTML", "url": "https://sun9-1.userapi.com/ok.jpg"},
                {"path": "vk_backup.db", "url": "https://sun9-1.userapi.com/ok.jpg"},
            ],
        })
        assert res["queued"] == 3
        assert res["recovered_refs"] == 3
        assert res["rejected"] == 6
        assert len(res["errors"]) == 6
        assert store.recovered_map()[doc_item["ref_key"]] == doc_item["path"]

        # Проверяем также формат {"urls", "refs", "sections"} на вложении стены
        wall_res = recovery.import_urls(store, out, {
            "urls": {"wall/files/post10_99.pdf": "https://psv4.userapi.com/fresh/wall_doc.pdf"},
            "refs": {"wall:1001_10:99": "wall/files/post10_99.pdf", "bad": "../escape.bin"},
            "sections": {"wall/files/post10_99.pdf": "wall"},
        })
        assert wall_res["queued"] == 1 and wall_res["recovered_refs"] == 1 and wall_res["rejected"] == 1

        # Скачиваем восстановленные файлы через обычный Downloader
        dl = media.Downloader(store, out, workers=2)
        dl.start()
        dl.finish()
        dl.join(10)
        assert (out / doc_item["path"]).exists()
        assert (out / dm_doc_item["path"]).exists()
        assert (out / album_photo["path"]).exists()
        assert (out / "wall/files/post10_99.pdf").exists()
    finally:
        store.close()

    # Повторный импорт того же архива не должен затирать ссылки на восстановленные файлы в HTML
    assert run(z, out, download=False)["state"] == "done"
    docs_html = (out / "docs" / "index.html").read_text(encoding="utf-8")
    assert 'href="../docs/report.pdf"' in docs_html
    chat_html = (out / "messages" / "Пётр Тестов (2002)" / "messages.html").read_text(encoding="utf-8")
    assert "files/102_2.bin" in chat_html
    chat_txt = (out / "messages" / "Пётр Тестов (2002)" / "messages.txt").read_text(encoding="utf-8")
    assert "files/102_2.bin" in chat_txt
    photo_html = (out / "photos" / "Море_ 2014_ (555)" / "index.html").read_text(encoding="utf-8")
    assert "1001_9001.jpg" in photo_html and "не скачалось" not in photo_html
