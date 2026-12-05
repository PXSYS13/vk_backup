"""Офлайн-восстановление: экспорт списка недокачанных/ссылочных файлов и импорт свежих CDN-ссылок."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import webui
from vkbackup import media
from vkbackup.backup import Backup
from vkbackup.store import DB_NAME, Store
from webapp import api, ports

ALL = ["messages", "friends", "photos", "videos", "wall", "music", "docs"]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "backup", Backup())
    return TestClient(webui.app, base_url=f"http://127.0.0.1:{ports.PORT}")


def _ready(client, archive_zip, tmp_path, download=False):
    settings = {
        "archive": str(archive_zip),
        "folder": str(tmp_path / "out"),
        "sections": ALL,
        "download": download,
    }
    assert client.post("/api/settings", json=settings).status_code == 200
    assert client.post("/api/start", json={}).json()["ok"]
    api.backup.wait(30)
    return tmp_path / "out"


def test_export_recovery_manifest_before_and_after_backup(client, archive_zip, tmp_path):
    assert client.get("/api/export-recovery-manifest").status_code == 400
    out = _ready(client, archive_zip, tmp_path)
    store = Store(out / DB_NAME)
    try:
        store.add_media("photos/fail.jpg", "https://sun9-1.userapi.com/old_fail.jpg", "photos")
        store.media_failed("photos/fail.jpg", "sun9-1.userapi.com ответил 404", final=True)
        store.add_media("photos/wait.jpg", "https://sun9-1.userapi.com/old_wait.jpg", "photos")
        for _ in range(media.MAX_TRIES):
            store.media_failed("photos/wait.jpg", "sun9-1.userapi.com ответил 504", final=False)
    finally:
        store.close()

    resp = client.get("/api/export-recovery-manifest")
    assert resp.status_code == 200
    assert "recovery-manifest.json" in resp.headers.get("content-disposition", "")
    data = resp.json()
    assert data["version"] == 1
    assert isinstance(data["failed_or_waiting"], list)
    assert isinstance(data["link_only"], list)
    unfinished_paths = {item["path"] for item in data["failed_or_waiting"]}
    assert {"photos/fail.jpg", "photos/wait.jpg"} <= unfinished_paths
    # В тестовом архиве есть документы и/или вложения, идущие только ссылкой на vk.com
    assert len(data["link_only"]) >= 1


def test_import_urls_accepts_valid_and_rejects_unsafe(client, archive_zip, tmp_path):
    out = _ready(client, archive_zip, tmp_path)
    store = Store(out / DB_NAME)
    try:
        store.add_media("photos/fail.jpg", "https://sun9-1.userapi.com/old.jpg", "photos")
        store.media_failed("photos/fail.jpg", "sun9-1.userapi.com ответил 404", final=True)
    finally:
        store.close()

    payload = {
        "urls": {
            "photos/fail.jpg": "https://sun9-2.userapi.com/fresh.jpg",
            "docs/recovered.pdf": "https://psv4.userapi.com/fresh.pdf",
            "photos/evil.jpg": "https://evil.example/a.jpg",
            "photos/vk_site.jpg": "https://vk.com/photo1_2",
            "photos/http_only.jpg": "http://sun9-2.userapi.com/insecure.jpg",
            "../escape.jpg": "https://sun9-2.userapi.com/escape.jpg",
            "docs/index.html": "https://psv4.userapi.com/page.html",
            "docs/INDEX.HTML": "https://psv4.userapi.com/page2.html",
            "index.html": "https://psv4.userapi.com/root.html",
        },
        "refs": {
            "doc:https://vk.com/doc1001_500": "docs/recovered.pdf",
            "doc:evil": "photos/evil.jpg",
            "doc:escape": "../escape.jpg",
            "doc:index": "docs/index.html",
        },
        "sections": {
            "photos/fail.jpg": "photos",
            "docs/recovered.pdf": "docs",
        },
    }
    resp = client.post("/api/import-urls", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["queued"] == 2
    assert body["recovered_refs"] == 1
    assert body["rejected"] == 10
    assert len(body["errors"]) == 10

    store = Store(out / DB_NAME)
    try:
        rows = list(store.query(
            "SELECT url, status, tries FROM media WHERE path = ?",
            ("photos/fail.jpg",),
        ))
        assert rows == [("https://sun9-2.userapi.com/fresh.jpg", "pending", 0)]
        doc_rows = list(store.query(
            "SELECT url, status, tries FROM media WHERE path = ?",
            ("docs/recovered.pdf",),
        ))
        assert doc_rows == [("https://psv4.userapi.com/fresh.pdf", "pending", 0)]
        for bad_path in ("photos/evil.jpg", "photos/vk_site.jpg", "photos/http_only.jpg",
                         "../escape.jpg", "docs/index.html", "docs/INDEX.HTML", "index.html"):
            assert list(store.query("SELECT 1 FROM media WHERE path = ?", (bad_path,))) == []
        recovered = store.recovered_map()
        assert recovered == {"doc:https://vk.com/doc1001_500": "docs/recovered.pdf"}
    finally:
        store.close()


def test_import_urls_items_format_and_persistence_across_reimport(client, archive_zip, tmp_path):
    out = _ready(client, archive_zip, tmp_path)
    manifest = client.get("/api/export-recovery-manifest").json()
    doc_item = next(item for item in manifest["link_only"] if item["section"] == "docs")

    resp = client.post("/api/import-urls", json={
        "items": [{
            "path": doc_item["path"],
            "url": "https://psv4.userapi.com/fresh_doc.pdf",
            "section": "docs",
            "ref_key": doc_item["ref_key"],
        }],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["queued"] == 1 and body["recovered_refs"] == 1 and body["rejected"] == 0

    # Симулируем уже скачанный файл на диске и повторный офлайн-импорт того же архива
    local_file = out / doc_item["path"]
    local_file.parent.mkdir(parents=True, exist_ok=True)
    local_file.write_bytes(b"%PDF-1.4 ok")
    store = Store(out / DB_NAME)
    try:
        store.media_done(doc_item["path"], 11)
    finally:
        store.close()

    assert client.post("/api/start", json={}).json()["ok"]
    api.backup.wait(30)

    store = Store(out / DB_NAME)
    try:
        assert store.recovered_map().get(doc_item["ref_key"]) == doc_item["path"]
    finally:
        store.close()
    docs_html = (out / "docs" / "index.html").read_text(encoding="utf-8")
    assert doc_item["path"].removeprefix("docs/") in docs_html


def test_import_urls_validation_and_running_conflict(client, archive_zip, tmp_path, monkeypatch):
    _ready(client, archive_zip, tmp_path)
    assert client.post("/api/import-urls", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/import-urls", json=[1, 2, 3]).status_code == 400
    assert client.post("/api/import-urls", json={"other": {}}).status_code == 400
    assert client.post("/api/import-urls", json={"urls": ["not-a-dict"]}).status_code == 400
    assert client.post("/api/import-urls", json={"items": {"not": "a-list"}}).status_code == 400

    monkeypatch.setattr(api, "MAX_IMPORT_BYTES", 32)
    assert client.post("/api/import-urls", json={"urls": {"photos/a.jpg": "https://sun9-1.userapi.com/long.jpg"}}).status_code == 413

    monkeypatch.setattr(api.backup, "running", lambda: True)
    assert client.post("/api/import-urls", json={"urls": {}}).status_code == 409


def test_recovery_endpoints_enforce_csrf_guard(client, archive_zip, tmp_path):
    _ready(client, archive_zip, tmp_path)
    assert client.get(
        "/api/export-recovery-manifest",
        headers={"Sec-Fetch-Site": "cross-site"},
    ).status_code == 403
    assert client.get(
        "/api/export-recovery-manifest",
        headers={"Host": "evil.example:8020"},
    ).status_code == 403
    assert client.post(
        "/api/import-urls",
        json={"urls": {}},
        headers={"Sec-Fetch-Site": "cross-site"},
    ).status_code == 403
    assert client.post(
        "/api/import-urls",
        json={"urls": {}},
        headers={"Origin": "https://evil.example"},
    ).status_code == 403
