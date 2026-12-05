"""Офлайн-восстановление ссылок: экспорт списка проблемных файлов и импорт свежих CDN-адресов.

Модуль не ходит в сеть и не работает с паролями или куками ВК. Он лишь читает локальную базу
vk_backup.db, собирает JSON-манифест файлов, которые не скачались или для которых ВК дал только
ссылку на vk.com, и принимает обратно JSON со свежими прямыми CDN-ссылками. Все входящие адреса
проверяются через белый список сетевого замка, а пути — на выход за пределы папки архива.
"""

from __future__ import annotations

import time
import urllib.parse
from pathlib import Path

from vkbackup import firewall
from vkbackup.files import inside, is_program_page, safe_name
from vkbackup.importer import _unique_doc_file
from vkbackup.store import DB_NAME, Store

MANIFEST_VERSION = 1
MAX_ERRORS = 50
_RECOVERABLE_KINDS = frozenset({"photo", "voice", "file", "graffiti"})
_VALID_SECTIONS = frozenset({"messages", "photos", "videos", "wall", "docs", "profile", "recovery"})
_FOLDER_TO_SECTION = {
    "messages": "messages",
    "photos": "photos",
    "videos": "videos",
    "wall": "wall",
    "docs": "docs",
    "profile": "profile",
}


def _photo_key_from_link(link: str | None) -> str | None:
    if not link or "/photo" not in link:
        return None
    tail = link.rsplit("/photo", 1)[-1].split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return tail or None


def _att_target_path(folder: str, prefix: str, index: int, att: dict) -> str:
    kind = att.get("kind")
    if kind in ("photo", "graffiti"):
        return f"{folder}/photos/{prefix}_{index}.jpg"
    if kind == "voice":
        return f"{folder}/voice_messages/{prefix}_{index}.ogg"
    return f"{folder}/files/{prefix}_{index}.bin"


def _done_media_paths(store: Store) -> set[str]:
    return {row[0] for row in store.query("SELECT path FROM media WHERE status='done'")}


def export_manifest(store: Store) -> dict:
    """Собирает офлайн-манифест недокачанных и ссылочных файлов из локальной базы архива."""
    me = store.get("profile", "me") or {}
    owner_id = me.get("id")
    recovered = store.recovered_map()
    rev_recovered = {rel_path: ref_key for ref_key, rel_path in recovered.items()}
    done_paths = _done_media_paths(store)

    by_path: dict[str, dict] = {}
    link_only: list[dict] = []

    if me.get("avatar_file"):
        by_path[me["avatar_file"]] = {
            "kind": "avatar",
            "vk_link": None,
            "ref_key": "profile:avatar",
        }

    album_dirs = {str(a["key"]): a.get("dir") or safe_name(str(a["key"]), 40) for a in store.all("album")}
    known_photo_keys: set[str] = set()
    for photo in store.all("photo"):
        pkey = str(photo.get("key") or "")
        ref_key = f"photo:{pkey}" if pkey else None
        if photo.get("file"):
            by_path[photo["file"]] = {
                "kind": "photo",
                "vk_link": photo.get("link"),
                "ref_key": ref_key,
                "photo_key": pkey or None,
            }
            if pkey:
                known_photo_keys.add(pkey)
        elif photo.get("link") and pkey:
            mapped = recovered.get(ref_key) if ref_key else None
            if mapped and mapped in done_paths:
                known_photo_keys.add(pkey)
                continue
            folder = album_dirs.get(str(photo.get("album")), "без альбома")
            stamp = time.strftime("%Y-%m-%d", time.localtime(photo["date"])) if photo.get("date") else "без даты"
            target = mapped or f"photos/{folder}/{stamp}_{safe_name(pkey, 40)}.jpg"
            link_only.append({
                "path": target,
                "section": "photos",
                "kind": "photo",
                "vk_link": photo["link"],
                "ref_key": ref_key,
                "title": photo.get("text") or None,
                "peer_id": None,
                "msg_id": None,
                "att_index": None,
                "post_key": None,
            })

    for video in store.all("video"):
        if video.get("thumb_file"):
            vkey = str(video.get("key") or "")
            by_path[video["thumb_file"]] = {
                "kind": "video_thumb",
                "vk_link": video.get("link"),
                "ref_key": f"video_thumb:{vkey}" if vkey else None,
            }

    used_docs: set[str] = {p.lower() for p in recovered.values() if p.lower().startswith("docs/")}
    docs = store.all("doc")
    for doc in docs:
        if doc.get("file"):
            used_docs.add(doc["file"].lower())
    for doc in docs:
        dlink = doc.get("link")
        ref_key = f"doc:{dlink}" if dlink else None
        if doc.get("file"):
            by_path[doc["file"]] = {
                "kind": "file",
                "vk_link": dlink,
                "ref_key": ref_key,
            }
        elif dlink:
            mapped = recovered.get(ref_key) if ref_key else None
            if mapped and mapped in done_paths:
                continue
            target = mapped or _unique_doc_file(doc.get("title") or "file", used_docs)
            link_only.append({
                "path": target,
                "section": "docs",
                "kind": "file",
                "vk_link": dlink,
                "ref_key": ref_key,
                "title": doc.get("title") or None,
                "peer_id": None,
                "msg_id": None,
                "att_index": None,
                "post_key": None,
            })

    for i, post in enumerate(store.all("post"), 1):
        post_key = f"{post['owner_id']}_{post['id']}" if post.get("id") else f"idx_{i}"
        post_tag = f"post{post['id']}" if post.get("id") else f"post_idx{i}"
        for n, att in enumerate(post.get("attachments") or [], 1):
            ref_key = f"wall:{post_key}:{n}"
            if att.get("file"):
                by_path[att["file"]] = {
                    "kind": att.get("kind"),
                    "vk_link": att.get("link"),
                    "ref_key": ref_key,
                    "att_index": n,
                    "post_key": post_key,
                }
            elif att.get("kind") in _RECOVERABLE_KINDS and att.get("link"):
                if att["kind"] == "photo":
                    pkey = _photo_key_from_link(att["link"])
                    if pkey and pkey in known_photo_keys:
                        continue
                mapped = recovered.get(ref_key)
                if mapped and mapped in done_paths:
                    continue
                target = mapped or _att_target_path("wall", post_tag, n, att)
                link_only.append({
                    "path": target,
                    "section": "wall",
                    "kind": att["kind"],
                    "vk_link": att["link"],
                    "ref_key": ref_key,
                    "title": att.get("label") or None,
                    "peer_id": None,
                    "msg_id": None,
                    "att_index": n,
                    "post_key": post_key,
                })
        for ci, comment in enumerate(post.get("comments") or [], 1):
            c_id = comment.get("id") or f"c{ci}"
            c_tag = f"comment{comment['id']}" if comment.get("id") else f"{post_tag}_c{ci}"
            for n, att in enumerate(comment.get("attachments") or [], 1):
                ref_key = f"wall_comment:{post_key}:{c_id}:{n}"
                if att.get("file"):
                    by_path[att["file"]] = {
                        "kind": att.get("kind"),
                        "vk_link": att.get("link"),
                        "ref_key": ref_key,
                        "att_index": n,
                        "post_key": post_key,
                    }
                elif att.get("kind") in _RECOVERABLE_KINDS and att.get("link"):
                    if att["kind"] == "photo":
                        pkey = _photo_key_from_link(att["link"])
                        if pkey and pkey in known_photo_keys:
                            continue
                    mapped = recovered.get(ref_key)
                    if mapped and mapped in done_paths:
                        continue
                    target = mapped or _att_target_path("wall", c_tag, n, att)
                    link_only.append({
                        "path": target,
                        "section": "wall",
                        "kind": att["kind"],
                        "vk_link": att["link"],
                        "ref_key": ref_key,
                        "title": att.get("label") or None,
                        "peer_id": None,
                        "msg_id": None,
                        "att_index": n,
                        "post_key": post_key,
                    })

    for conv in store.all("conversation"):
        peer_id = int(conv["peer_id"])
        folder = conv["dir"]
        for msg in store.messages(peer_id):
            mid = int(msg["id"])
            for n, att in enumerate(msg.get("attachments") or [], 1):
                ref_key = f"msg:{peer_id}:{mid}:{n}"
                if att.get("file"):
                    by_path[att["file"]] = {
                        "kind": att.get("kind"),
                        "vk_link": att.get("link"),
                        "ref_key": ref_key,
                        "peer_id": peer_id,
                        "msg_id": mid,
                        "att_index": n,
                    }
                elif att.get("kind") in _RECOVERABLE_KINDS and att.get("link"):
                    mapped = recovered.get(ref_key)
                    if mapped and mapped in done_paths:
                        continue
                    target = mapped or _att_target_path(folder, str(mid), n, att)
                    link_only.append({
                        "path": target,
                        "section": "messages",
                        "kind": att["kind"],
                        "vk_link": att["link"],
                        "ref_key": ref_key,
                        "title": att.get("label") or None,
                        "peer_id": peer_id,
                        "msg_id": mid,
                        "att_index": n,
                        "post_key": None,
                    })

    failed_or_waiting: list[dict] = []
    for row in store.unfinished_media():
        path = row["path"]
        meta = by_path.get(path, {})
        ref_key = meta.get("ref_key") or rev_recovered.get(path)
        failed_or_waiting.append({
            "path": path,
            "section": row["section"],
            "status": row["status"],
            "error": row["error"],
            "old_url": row["url"],
            "kind": meta.get("kind"),
            "vk_link": meta.get("vk_link"),
            "ref_key": ref_key,
            "peer_id": meta.get("peer_id"),
            "msg_id": meta.get("msg_id"),
            "att_index": meta.get("att_index"),
            "photo_key": meta.get("photo_key"),
            "post_key": meta.get("post_key"),
        })

    return {
        "version": MANIFEST_VERSION,
        "generated_at": int(time.time()),
        "owner_id": owner_id,
        "failed_or_waiting": failed_or_waiting,
        "link_only": link_only,
    }


def _validate_rel_path(root: Path, raw_path: object) -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "пустой путь файла"
    cleaned = raw_path.strip()
    if any(ord(ch) < 32 for ch in cleaned):
        return None, f"{cleaned!r}: недопустимые символы в пути"
    norm = cleaned.replace("\\", "/")
    if norm.startswith("/") or norm.endswith("/") or Path(cleaned).is_absolute():
        return None, f"{norm}: абсолютный путь запрещён"
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
        return None, f"{norm}: путь вне папки архива"
    if not inside(str(root), str(root / norm)):
        return None, f"{norm}: путь вне папки архива"
    if is_program_page(norm, any_case=True):
        return None, f"{norm}: имя занято страницей архива"
    name_low = parts[-1].lower()
    if name_low.startswith(DB_NAME.lower()) or name_low.endswith((".part", ".tmp")):
        return None, f"{norm}: служебный файл архива"
    return norm, None


def _validate_cdn_url(raw_url: object) -> tuple[str | None, str | None]:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, "пустая ссылка"
    url = raw_url.strip()
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None, "некорректный адрес"
    if parts.scheme != "https":
        return None, "разрешены только https-ссылки"
    if parts.username or parts.password:
        return None, "ссылка с учётными данными запрещена"
    host = (parts.hostname or "").lower()
    if not host:
        return None, "в ссылке нет имени сервера"
    if parts.port not in (None, 443):
        return None, f"{host}: нестандартный порт"
    if not firewall.host_allowed(host):
        return None, f"{host}: сервер не в белом списке замка"
    return url, None


def _resolve_section(raw_section: object, rel_path: str, existing_sections: dict[str, str]) -> str:
    if isinstance(raw_section, str) and raw_section in _VALID_SECTIONS:
        return raw_section
    if rel_path in existing_sections:
        return existing_sections[rel_path]
    top = rel_path.split("/", 1)[0].lower()
    return _FOLDER_TO_SECTION.get(top, "recovery")


def import_urls(store: Store, root: Path, payload: dict) -> dict:
    """Принимает JSON со свежими CDN-ссылками, проверяет их и ставит файлы в очередь скачивания."""
    if not isinstance(payload, dict):
        return {"queued": 0, "recovered_refs": 0, "rejected": 1, "errors": ["ожидается JSON-объект"]}

    existing_sections = {p: s for p, s in store.query("SELECT path, section FROM media")}
    errors: list[str] = []
    rejected = 0

    def fail(msg: str) -> None:
        nonlocal rejected
        rejected += 1
        if len(errors) < MAX_ERRORS:
            errors.append(msg)

    candidates: list[tuple[object, object, object, object]] = []

    raw_urls = payload.get("urls")
    raw_sections = payload.get("sections") if isinstance(payload.get("sections"), dict) else {}
    if raw_urls is not None:
        if not isinstance(raw_urls, dict):
            fail("поле urls должно быть словарём")
        else:
            for rel_path, url in raw_urls.items():
                candidates.append((rel_path, url, raw_sections.get(rel_path), None))

    raw_items = payload.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list):
            fail("поле items должно быть списком")
        else:
            for item in raw_items:
                if not isinstance(item, dict):
                    fail("элемент items должен быть объектом")
                    continue
                candidates.append((item.get("path"), item.get("url"), item.get("section"), item.get("ref_key")))

    valid_media: dict[str, tuple[str, str]] = {}
    valid_refs: dict[str, str] = {}

    for raw_path, raw_url, raw_sec, raw_ref in candidates:
        norm_path, perr = _validate_rel_path(root, raw_path)
        if perr:
            fail(perr)
            continue
        assert norm_path is not None
        url, uerr = _validate_cdn_url(raw_url)
        if uerr:
            fail(f"{norm_path}: {uerr}")
            continue
        assert url is not None
        sec = _resolve_section(raw_sec, norm_path, existing_sections)
        valid_media[norm_path] = (url, sec)
        if raw_ref is not None:
            if isinstance(raw_ref, str) and raw_ref.strip():
                valid_refs[raw_ref.strip()] = norm_path
            else:
                fail(f"{norm_path}: некорректный ref_key")

    raw_refs = payload.get("refs")
    if raw_refs is not None:
        if not isinstance(raw_refs, dict):
            fail("поле refs должно быть словарём")
        else:
            for ref_key, raw_path in raw_refs.items():
                if not isinstance(ref_key, str) or not ref_key.strip():
                    fail("пустой ref_key в refs")
                    continue
                norm_path, perr = _validate_rel_path(root, raw_path)
                if perr:
                    fail(perr)
                    continue
                assert norm_path is not None
                if norm_path not in valid_media and norm_path not in existing_sections:
                    fail(f"{norm_path}: ссылка в refs без файла в очереди")
                    continue
                valid_refs[ref_key.strip()] = norm_path

    queued = store.add_media_many((path, url, sec) for path, (url, sec) in valid_media.items())
    recovered_refs = store.put_recovered_many(valid_refs.items())
    return {
        "queued": queued,
        "recovered_refs": recovered_refs,
        "rejected": rejected,
        "errors": errors,
    }
