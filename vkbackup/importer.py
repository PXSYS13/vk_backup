"""Перенос архива ВК в базу программы и очередь файлов на скачивание.

Каждый раздел архива разбирается parse.py и складывается в базу как есть. Прямые ссылки
на файлы (фото, голосовые, документы, обложки видео) ставятся в очередь: путь, куда лягут
файлы, записывается прямо в объект (поле file), и страницы архива потом берут его оттуда.

Повторный импорт того же или более нового архива ничего не дублирует: записи заменяются
по своим id, а уже скачанные файлы второй раз не качаются.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field

from vkbackup import parse
from vkbackup.archive import Archive
from vkbackup.files import ext_from_url, safe_name
from vkbackup.store import Store

log = logging.getLogger("vkbackup")

SECTIONS = ("messages", "friends", "photos", "videos", "wall", "music", "docs")
_KNOWN_FOLDERS = frozenset({
    "profile", "messages", "photos", "video", "wall", "audio", "assets", "css", "js",
})


class Cancelled(Exception):
    """Пользователь нажал «Остановить»."""


def _page_sort_key(name: str) -> tuple[str, int, str]:
    """Сортирует страницы вида audios0.html, audios50.html, audios100.html по числу, а не по строке."""
    folder, _, base = name.rpartition("/")
    m = re.search(r"(\d+)\.html$", base)
    return folder, int(m.group(1)) if m else -1, base


@dataclass
class Ctx:
    archive: Archive
    store: Store
    sections: tuple[str, ...] = SECTIONS
    download: bool = True   # ставить ли файлы в очередь (без этого — архив без сети вообще)
    cancel: threading.Event = field(default_factory=threading.Event)
    # (раздел, сделано, всего, текст) — строка прогресса в интерфейсе
    report: Callable[[str, int, int | None, str], None] = lambda *a: None
    _media_buf: list[tuple[str, str, str]] = field(default_factory=list, repr=False)
    skipped_hosts: dict[str, int] = field(default_factory=dict, repr=False)

    def check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    def media(self, path: str, url: str | None, section: str) -> str | None:
        """Файл в очередь (пачкой). Возвращает путь в архиве — его записывают в объект как file."""
        if not url or not self.download:
            return None
        self._media_buf.append((path, url, section))
        if len(self._media_buf) >= 1000:
            self.flush_media()
        return path

    def flush_media(self) -> None:
        if self._media_buf:
            self.store.add_media_many(self._media_buf)
            self._media_buf.clear()


def _extra_folders(archive: Archive) -> list[str]:
    """Папки верхнего уровня в архиве ВК, которые программа пока не разбирает (например, stories)."""
    folders = {name.split("/", 1)[0] for name in archive.names(r"[\s\S]+") if "/" in name}
    return sorted(f for f in folders if f.lower() not in _KNOWN_FOLDERS)


def import_archive(ctx: Ctx) -> dict[str, int]:
    """Весь архив по разделам. Возвращает, сколько чего нашлось."""
    counts: dict[str, int] = {}
    try:
        import_profile(ctx)
        steps = {
            "friends": import_friends, "photos": import_photos, "videos": import_videos,
            "wall": import_wall, "music": import_music, "docs": import_docs, "messages": import_messages,
        }
        for name in ("friends", "photos", "videos", "wall", "music", "docs", "messages"):
            if name in ctx.sections:
                ctx.check()
                counts[name] = steps[name](ctx)
        ctx.flush_media()
    except BaseException:
        ctx.flush_media()
        raise
    ctx.store.set_progress("imported_at", int(time.time()))
    ctx.store.set_progress("imported_sections", list(ctx.sections))
    ctx.store.set_progress("skipped_hosts", dict(sorted(ctx.skipped_hosts.items())))
    ctx.store.set_progress("extra_folders", _extra_folders(ctx.archive))
    return counts


# ── Профиль ──

def import_profile(ctx: Ctx) -> dict:
    a = ctx.archive
    profile = {"id": a.owner_id(), "name": "", "info": []}
    if a.exists("profile/page-info.html"):
        profile.update(parse.page_info(a.read("profile/page-info.html"), skipped=ctx.skipped_hosts))
    if profile.get("avatar_url"):
        profile["avatar_file"] = ctx.media("profile/avatar" + ext_from_url(profile["avatar_url"], ".jpg"),
                                           profile["avatar_url"], "profile")
    ctx.flush_media()
    ctx.store.put("profile", "me", profile)
    return profile


# ── Друзья ──

def import_friends(ctx: Ctx) -> int:
    friends = []
    for name in sorted(ctx.archive.names(r"profile/friends\d*\.html"), key=_page_sort_key):
        friends += parse.friends_page(ctx.archive.read(name))
    ctx.store.put_many("friend", ((f["id"] or f["link"], f) for f in friends))
    ctx.report("friends", len(friends), len(friends), f"Друзья: {len(friends)}")
    return len(friends)


# ── Фото ──

def album_dir(album: dict) -> str:
    key = str(album["key"])
    title = safe_name(album.get("title") or "Альбом", 60)
    return title if key.startswith("-") or key == "tagged" else f"{title} ({key})"


def import_photos(ctx: Ctx) -> int:
    a = ctx.archive
    if not a.exists("photos/photo-albums.html"):
        return 0
    albums = parse.album_list(a.read("photos/photo-albums.html"))
    total = 0
    for i, album in enumerate(albums, 1):
        ctx.check()
        folder = album_dir(album)
        photos = []
        # Большие альбомы ВК делит на страницы: -6.html, -6/… — берём все без дублей и по порядку
        extra = sorted(a.names(rf"photos/photo-albums/{re.escape(album['key'])}/[^/]+\.html"), key=_page_sort_key)
        pages = list(dict.fromkeys([album["page"], *extra]))
        for page in pages:
            if a.exists(page):
                photos += parse.photos_page(a.read(page), skipped=ctx.skipped_hosts)
        valid = []
        for photo in photos:
            if not photo.get("key"):
                continue
            photo["album"] = album["key"]
            if photo.get("url"):
                stamp = time.strftime("%Y-%m-%d", time.localtime(photo["date"])) if photo.get("date") else "без даты"
                key_part = safe_name(str(photo["key"]), 40)
                photo["file"] = ctx.media(
                    f"photos/{folder}/{stamp}_{key_part}{ext_from_url(photo['url'], '.jpg')}",
                    photo["url"], "photos")
            valid.append(photo)
        ctx.flush_media()
        ctx.store.put_many("photo", ((p["key"], p) for p in valid))
        ctx.store.put("album", album["key"], {**album, "dir": folder, "count": len(valid), "order": i})
        total += len(valid)
        ctx.report("photos", i, len(albums), f"Фото: альбом {i} из {len(albums)}, всего {total}")
    return total


# ── Видео ──

def import_videos(ctx: Ctx) -> int:
    a = ctx.archive
    if not a.exists("video/video-albums.html"):
        return 0
    total = 0
    for i, album in enumerate(parse.video_albums(a.read("video/video-albums.html")), 1):
        ctx.check()
        videos = []
        extra = sorted(a.names(rf"video/video-albums/{re.escape(album['key'])}/[^/]+\.html"), key=_page_sort_key)
        pages = list(dict.fromkeys([album["page"], *extra]))
        for page in pages:
            if a.exists(page):
                videos += parse.videos_page(a.read(page), skipped=ctx.skipped_hosts)
        for v in videos:
            v["album"] = album["title"]
            if v.get("thumb_url"):
                key_part = safe_name(str(v["key"]), 40)
                v["thumb_file"] = ctx.media(f"videos/обложки/{key_part}.jpg", v["thumb_url"], "videos")
        ctx.flush_media()
        ctx.store.put_many("video", ((v["key"], v) for v in videos))
        ctx.store.put("video_album", album["key"], {**album, "order": i, "count": len(videos)})
        total += len(videos)
    ctx.report("videos", total, total, f"Видео: {total}")
    return total


# ── Стена ──

def _queue_atts(ctx: Ctx, atts: list | None, folder: str, prefix: str, section: str) -> None:
    """Вложения с прямой ссылкой на файл — в очередь, путь — в само вложение."""
    for n, att in enumerate(atts or [], 1):
        url = att.get("url")
        if not url:
            continue
        kind = att["kind"]
        if kind == "photo":
            path = f"{folder}/photos/{prefix}_{n}{ext_from_url(url, '.jpg')}"
        elif kind == "voice":
            path = f"{folder}/voice_messages/{prefix}_{n}{ext_from_url(url, '.ogg')}"
        else:
            raw_name = urllib.parse.unquote(url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1])
            ext = ext_from_url(url, "")
            path = f"{folder}/files/{prefix}_{n}{ext}" if len(raw_name) > 60 or not ext else \
                f"{folder}/files/{prefix}_{n}_{safe_name(raw_name, 60)}"
        att["file"] = ctx.media(path, url, section)


def import_wall(ctx: Ctx) -> int:
    a = ctx.archive
    posts = []
    for name in sorted(a.names(r"wall/wall\d*\.html"), key=_page_sort_key):
        posts += parse.wall_page(a.read(name), skipped=ctx.skipped_hosts)
    for i, post in enumerate(posts, 1):
        ctx.check()
        post_tag = f"post{post['id']}" if post.get("id") else f"post_idx{i}"
        _queue_atts(ctx, post.get("attachments"), "wall", post_tag, "wall")
        comments = []
        if post.get("comments_page"):
            folder = post["comments_page"].split("/", 1)[0]
            for name in sorted(a.names(rf"wall/{re.escape(folder)}/comments\d*\.html"), key=_page_sort_key):
                comments += parse.wall_page(a.read(name), skipped=ctx.skipped_hosts)
            for ci, c in enumerate(comments, 1):
                c_tag = f"comment{c['id']}" if c.get("id") else f"{post_tag}_c{ci}"
                _queue_atts(ctx, c.get("attachments"), "wall", c_tag, "wall")
        post["comments"] = comments
        if i % 50 == 0:
            ctx.report("wall", i, len(posts), f"Стена: {i} из {len(posts)}")
    ctx.flush_media()
    ctx.store.put_many(
        "post",
        ((f"{p['owner_id']}_{p['id']}" if p.get("id") else f"idx_{i}", p) for i, p in enumerate(posts, 1)),
    )
    ctx.report("wall", len(posts), len(posts), f"Стена: {len(posts)}")
    return len(posts)


# ── Музыка и документы ──

def import_music(ctx: Ctx) -> int:
    a = ctx.archive
    pages = sorted(
        a.names(r"audio/audio-albums/[^/]+/audios\d*\.html") + a.names(r"audio/audios\d*\.html"),
        key=_page_sort_key,
    )
    rows: list[tuple[str, dict]] = []
    per_album: dict[str, int] = {}
    for name in pages:
        page = a.read(name)
        trail = parse.crumbs(page)
        album = trail[-1] if len(trail) >= 3 else "Моя музыка"
        parts = name.split("/")
        album_key = parts[2] if len(parts) >= 4 else "main"
        for t in parse.audios_page(page):
            idx = per_album.get(album_key, 0)
            per_album[album_key] = idx + 1
            t["album"] = album
            t["album_key"] = album_key
            rows.append((f"{album_key}:{idx:06d}", t))
    # Ключ — порядок внутри плейлиста: правка одного плейлиста не сдвигает ключи остальных
    ctx.store.put_many("track", rows)
    ctx.report("music", len(rows), len(rows), f"Музыка: {len(rows)}")
    return len(rows)


def doc_file(title: str) -> str:
    """Куда скачать документ. Имя «index.html» занято страницей раздела, которую собирает
    программа: документ с таким именем лёг бы на её место и открылся бы как её страница."""
    name = safe_name(title, 80)
    return f"docs/{'_' + name if name.lower() == 'index.html' else name}"


def _unique_doc_file(title: str, used: set[str]) -> str:
    """Избегает перезаписи документов с одинаковыми названиями (частая ситуация в «Файлах» ВК)."""
    candidate = doc_file(title)
    if candidate.lower() not in used:
        used.add(candidate.lower())
        return candidate
    stem, ext = os.path.splitext(candidate)
    n = 2
    while f"{stem}_{n}{ext}".lower() in used:
        n += 1
    out = f"{stem}_{n}{ext}"
    used.add(out.lower())
    return out


def import_docs(ctx: Ctx) -> int:
    a = ctx.archive
    pages = sorted(a.names(r"profile/documents\d*\.html"), key=_page_sort_key)
    if not pages:
        return 0
    docs = []
    for name in pages:
        ctx.check()
        docs += parse.documents_page(a.read(name), skipped=ctx.skipped_hosts)
    used: set[str] = set()
    for d in docs:
        if d.get("url"):
            d["file"] = ctx.media(_unique_doc_file(d["title"], used), d["url"], "docs")
    ctx.flush_media()
    ctx.store.put_many("doc", ((d["link"] or str(i), d) for i, d in enumerate(docs)))
    return len(docs)


# ── Переписки ──

def chat_dir(store: Store, peer_id: int, title: str) -> str:
    """Папка переписки. Запоминается при первом импорте: новое название беседы не плодит папок."""
    key = f"chatdir:{peer_id}"
    folder = store.get_progress(key)
    if not folder:
        folder = f"messages/{safe_name(title or str(peer_id), 60)} ({peer_id})"
        store.set_progress(key, folder)
    return folder


def import_messages(ctx: Ctx) -> int:
    a = ctx.archive
    titles = dict(parse.chat_list(a.read("messages/index-messages.html"))) \
        if a.exists("messages/index-messages.html") else {}
    title_order = {p: i for i, p in enumerate(titles)}
    peers = sorted({n.split("/")[1] for n in a.names(r"messages/-?\d+/messages\d*\.html")},
                   key=lambda p: title_order.get(p, len(title_order)))
    total = 0
    for i, peer in enumerate(peers, 1):
        ctx.check()
        peer_id = int(peer)
        pages = sorted(a.names(rf"messages/{re.escape(peer)}/messages\d*\.html"), key=_page_sort_key)
        msgs: list[dict] = []
        title = titles.get(peer, "")
        for name in pages:
            page = a.read(name)
            if not title:
                trail = parse.crumbs(page)
                title = trail[-1] if trail else peer
            msgs += parse.messages_page(page, skipped=ctx.skipped_hosts)
        folder = chat_dir(ctx.store, peer_id, title)
        for m in msgs:
            _queue_atts(ctx, m.get("attachments"), folder, str(m["id"]), "messages")
        ctx.flush_media()
        ctx.store.put_messages(peer_id, msgs)
        ctx.store.put("conversation", peer_id, {"peer_id": peer_id, "title": title, "dir": folder,
                                                "count": len(msgs)})
        total += len(msgs)
        ctx.report("messages", i, len(peers), f"Переписки: {i} из {len(peers)} — «{title}», сообщений всего {total}")
    return total
