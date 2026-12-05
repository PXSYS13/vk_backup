"""Разбор страниц архива ВК: из HTML — простые словари с текстом, датами и ссылками.

Разметку архива ВК генерирует сама: она однообразная, поэтому хватает регулярных
выражений по её классам (message__header, kludges, attachment__description, …). Всё, что
программа не узнала, не теряется: остаётся текстом с подписью ВК.

Даты в архиве — местное время без часового пояса («28 мая 2013 в 9:05:48»): так их и
храним, в секундах по часам этого компьютера.
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse

from vkbackup import firewall

MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7,
    "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATE = re.compile(
    r"(\d{1,2})\s+([а-яёa-z]{3})[а-яёa-z]*\.?\s+(\d{4})"
    r"(?:\s+(?:в|at)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(am|pm))?)?",
    re.I,
)
_TAG = re.compile(r"<[^>]+>")
_BR = re.compile(r"<br\s*/?>", re.I)
_ITEM_SPLIT = re.compile(r"""<div\s+class=['"]item['"]>""")
_KLUDGES_RE = re.compile(r"""<div\s+class=['"]kludges['"]>""")
_SELF_NAMES = frozenset({"Вы", "You"})


def parse_date(text: str) -> int | None:
    """«28 мая 2013 в 9:05:48», «7 мая 2026 в 21:15», «27 May 2008» → секунды (местное время)."""
    m = _DATE.search(text or "")
    if not m:
        return None
    month = MONTHS.get(m.group(2).lower())
    if not month:
        return None
    hour, minute, sec = (int(m.group(i) or 0) for i in (4, 5, 6))
    ampm = (m.group(7) or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    try:
        ts = int(time.mktime((int(m.group(3)), month, int(m.group(1)), hour, minute, sec, 0, 0, -1)))
    except (OverflowError, ValueError, OSError):
        return None
    return ts if ts > 0 else None


def text_of(fragment: str) -> str:
    """HTML-кусок → обычный текст: <br> — перевод строки, теги — прочь, &amp; и &#128049; — знаками."""
    text = _BR.sub("\n", fragment or "")
    text = _TAG.sub("", text)
    text = html.unescape(text)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(lines).strip()


def content(page: str) -> str:
    """Содержимое страницы без шапки: всё после wrap_page_content."""
    m = re.search(r"""class=['"]wrap_page_content['"]""", page)
    return page[m.start():] if m else page


def items(page: str) -> list[str]:
    """Записи страницы: каждая начинается с <div class="item">."""
    parts = _ITEM_SPLIT.split(content(page))
    return parts[1:]


def crumbs(page: str) -> list[str]:
    """«Хлебные крошки» шапки: ['Профиль', 'Сообщения', 'Имя собеседника']."""
    return [text_of(c) for c in re.findall(r"""class=['"]ui_crumb['"][^>]*>(.*?)</(?:a|div)>""", page, re.S)]


def owner_from_link(href: str) -> int | None:
    """vk.com/id123 → 123, vk.com/club45 / public45 / event45 → -45, иначе None."""
    raw = (href or "").strip()
    if not raw:
        return None
    if "://" in raw:
        try:
            parts = urllib.parse.urlsplit(raw)
        except ValueError:
            return None
        host = (parts.hostname or "").lower()
        if host not in ("vk.com", "vk.ru", "m.vk.com", "m.vk.ru", "new.vk.com", "new.vk.ru"):
            return None
        path = parts.path
    else:
        m0 = re.match(r"^(?:(?:m|new)\.)?vk\.(?:com|ru)(/.*)$", raw, re.I)
        if not m0:
            return None
        path = m0.group(1)
    m = re.match(r"^/(id|club|public|event)(\d+)(?:[/?#]|$)", path)
    if not m:
        return None
    return int(m.group(2)) if m.group(1) == "id" else -int(m.group(2))


_VK_PAGE_HOSTS = frozenset({
    "vk.com", "vk.ru", "m.vk.com", "m.vk.ru", "new.vk.com", "new.vk.ru",
    "vkvideo.ru", "m.vkvideo.ru", "vk.me",
})
_MEDIA_ATT_KINDS = frozenset({"photo", "voice", "file", "graffiti"})


def normalize_url(url: str) -> str:
    """Убирает пробелы по краям и превращает «//host/…» в «https://host/…»."""
    raw = (url or "").strip()
    if raw.startswith("//") and len(raw) > 2 and raw[2] != "/":
        return "https:" + raw
    return raw


def is_file_url(url: str) -> bool:
    """Прямая ссылка на файл на сервере-хранилище ВК (её можно скачать без входа в аккаунт)."""
    try:
        parts = urllib.parse.urlsplit(normalize_url(url))
    except ValueError:
        return False
    return parts.scheme in ("https", "http") and firewall.host_allowed(parts.hostname or "")


def non_cdn_media_host(url: str) -> str | None:
    """Имя сервера медиассылки, не входящего в белый список замка (страницы vk.com/vk.ru — None)."""
    raw = normalize_url(url)
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http"):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or firewall.host_allowed(host) or host in _VK_PAGE_HOSTS:
        return None
    return host


def _record_skipped(skipped: dict[str, int] | None, url: str) -> None:
    if skipped is None:
        return
    host = non_cdn_media_host(url)
    if host:
        skipped[host] = skipped.get(host, 0) + 1


# ── Вложения ──

_ATTACHMENT = re.compile(
    r"""<div\s+class=['"]attachment['"]>\s*<div\s+class=['"]attachment__description['"]>(.*?)</div>\s*"""
    r"""(?:<a\s+[^>]*class=['"]attachment__link['"][^>]*href=['"]([^'"]*)['"][^>]*>(.*?)</a>)?""",
    re.S,
)

KINDS = {
    "фотография": "photo",
    "альбом": "photo",
    "видеозапись": "video",
    "видеосообщение": "video",
    "клип": "video",
    "голосовое сообщение": "voice",
    "аудиосообщение": "voice",
    "файл": "file",
    "документ": "file",
    "ссылка": "link",
    "стикер": "sticker",
    "аудиозапись": "audio",
    "подкаст": "audio",
    "подарок": "gift",
    "звонок": "call",
    "запись на стене": "wall",
    "комментарий на стене": "wall_reply",
    "сообщение удалено": "deleted",
    "граффити": "graffiti",
    "опрос": "poll",
    "история": "story",
    "товар": "market",
    "статья": "article",
    "плейлист": "playlist",
    # Английский интерфейс ВК
    "photo": "photo",
    "album": "photo",
    "video": "video",
    "voice message": "voice",
    "file": "file",
    "document": "file",
    "link": "link",
    "sticker": "sticker",
    "audio": "audio",
    "gift": "gift",
    "call": "call",
    "wall post": "wall",
    "wall comment": "wall_reply",
    "message deleted": "deleted",
    "graffiti": "graffiti",
    "poll": "poll",
    "story": "story",
    "product": "market",
    "article": "article",
    "playlist": "playlist",
}


def attachments(kludges: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    """Вложения из блока kludges: тип, подпись ВК, прямая ссылка на файл (если есть) и ссылка на ВК."""
    out = []
    for m in _ATTACHMENT.finditer(kludges or ""):
        label = text_of(m.group(1))
        href = normalize_url(html.unescape(m.group(2) or ""))
        link_text = text_of(m.group(3) or "")
        low = label.lower()
        kind = KINDS.get(low)
        if kind is None:
            if "прикреплённ" in low or "прикрепленн" in low or "attached message" in low:
                kind = "fwd"
            else:
                kind = "other"
        att = {"kind": kind, "label": label}
        if is_file_url(href):
            att["url"] = href
            # У файлов текст ссылки — адрес на сайте ВК (vk.com/doc…): пригодится, если файл не скачается
            if re.match(r"(?:https?://)?(?:m\.)?vk\.(?:com|ru)/", link_text):
                att["link"] = link_text if link_text.startswith("http") else "https://" + link_text
        elif href:
            att["link"] = href
            if kind in _MEDIA_ATT_KINDS:
                _record_skipped(skipped, href)
        if kind == "file" and "url" in att and re.search(r"/amsg\d*/", att["url"]):
            att["kind"] = "voice"
        if kind == "fwd":
            m2 = re.match(r"(\d+)", label)
            att["count"] = int(m2.group(1)) if m2 else 1
        out.append(att)
    return out


def _strip_attachments(kludges: str) -> str:
    return _ATTACHMENT.sub("", kludges or "")


# ── Переписки ──

_MSG_START = re.compile(r"""<div\s+class=['"]message['"]\s+data-id=['"](\d+)['"]>""")
_EDITED = re.compile(r"<span class=['\"]message-edited['\"][^>]*>.*?</span>", re.S)
_LINK = re.compile(r"""<a\s+[^>]*href=['"]([^'"]*)['"][^>]*>(.*?)</a>""", re.S)


def messages_page(page: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    """Сообщения одной страницы переписки (ВК кладёт по 50 на страницу, новые — первыми)."""
    body = content(page)
    pag = re.search(r"""<div\s+class=['"]pagination""", body)
    if pag:
        body = body[:pag.start()]
    starts = list(_MSG_START.finditer(body))
    out = []
    for i, m in enumerate(starts):
        chunk = body[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(body)]
        msg = _message(int(m.group(1)), chunk, skipped=skipped)
        if msg:
            out.append(msg)
    return out


def _message(mid: int, chunk: str, *, skipped: dict[str, int] | None = None) -> dict | None:
    hm = re.search(r"""<div\s+class=['"]message__header['"]>(.*?)</div>""", chunk, re.S)
    if not hm:
        return None
    header = hm.group(1)
    edited = bool(_EDITED.search(header))
    header = _EDITED.sub("", header)
    link = _LINK.search(header)
    if link:
        name = text_of(link.group(2))
        from_id = owner_from_link(link.group(1))
        out = False
        when_text = header[link.end():]
    else:
        raw_header = text_of(header)
        if "," in raw_header:
            name, _, when_text = raw_header.rpartition(",")
        else:
            name, when_text = raw_header, ""
        name = name.strip()
        from_id = None
        out = name in _SELF_NAMES
    rest = chunk[hm.end():]
    bm = re.search(r"<div>", rest)
    body = rest[bm.end():] if bm else rest
    km = _KLUDGES_RE.search(body)
    if km:
        text_html, kludges = body[:km.start()], body[km.end():]
    else:
        end = body.find("</div>")
        text_html, kludges = body[: end if end >= 0 else len(body)], ""
    msg = {
        "id": mid,
        "date": parse_date(when_text) or 0,
        "from_id": from_id,
        "from_name": name,
        "out": out,
        "text": text_of(text_html),
    }
    if edited:
        msg["edited"] = True
    atts = attachments(kludges, skipped=skipped)
    if atts:
        msg["attachments"] = atts
    service = text_of(_strip_attachments(kludges))
    if service:
        msg["service"] = service
    return msg


def chat_list(page: str) -> list[tuple[str, str]]:
    """Список переписок: [(папка собеседника, название)] в порядке архива."""
    return [(m.group(1), text_of(m.group(2)))
            for m in re.finditer(r"""<a\s+href=['"](-?\d+)/messages\d*\.html['"]>(.*?)</a>""", page, re.S)]


# ── Профиль и друзья ──

def page_info(page: str, *, skipped: dict[str, int] | None = None) -> dict:
    """«Информация о странице»: подпись → значение, плюс адрес аватарки."""
    info: list[tuple[str, str]] = []
    avatar = None
    for item in items(page):
        label = re.search(r"""<div\s+class=['"]item__tertiary['"]>(.*?)</div>""", item, re.S)
        if not label:
            continue
        img = re.search(r"""<img[^>]+src=['"]([^'"]+)['"]""", item)
        if img and avatar is None:
            avatar = normalize_url(html.unescape(img.group(1)))
            continue
        value = re.search(r"<div>(.*?)</div>", item[label.end():], re.S)
        if value:
            info.append((text_of(label.group(1)), text_of(value.group(1))))
    name = next((v for k, v in info if k.lower() in ("полное имя", "full name")), "")
    avatar_ok = is_file_url(avatar or "")
    if avatar and not avatar_ok:
        _record_skipped(skipped, avatar)
    return {"name": " ".join(name.split()), "info": info, "avatar_url": avatar if avatar_ok else None}


def friends_page(page: str) -> list[dict]:
    out = []
    for item in items(page):
        a = _LINK.search(item)
        if not a:
            continue
        href = html.unescape(a.group(1))
        tertiary = re.search(r"""<div\s+class=['"]item__tertiary['"]>(.*?)</div>""", item, re.S)
        out.append({
            "id": owner_from_link(href),
            "name": text_of(a.group(2)),
            "link": href,
            "added": parse_date(tertiary.group(1)) if tertiary else None,
        })
    return out


# ── Фото, видео, документы, музыка ──

def album_list(page: str) -> list[dict]:
    """Альбомы: [{key: '-6' | 'tagged' | '309003426', title, page}]."""
    out = []
    for m in re.finditer(r"""<a\s+href=['"]photo-albums/([^"'/]+)(/[^"']+\.html|\.html)['"]>(.*?)</a>""", page, re.S):
        key, tail, title = m.group(1), m.group(2), text_of(m.group(3))
        out.append({"key": key, "title": title, "page": f"photos/photo-albums/{key}{tail}"})
    return out


def _img_attrs(item: str) -> tuple[str, str] | None:
    """Достаёт (src, alt) из первого тега <img>, независимо от порядка атрибутов и кавычек."""
    tag = re.search(r"<img\b([^>]+)>", item, re.I)
    if not tag:
        return None
    attrs = tag.group(1)
    src = re.search(r"""\bsrc=['"]([^'"]+)['"]""", attrs, re.I)
    if not src:
        return None
    alt = re.search(r"""\balt=['"]([^'"]*)['"]""", attrs, re.I)
    return html.unescape(src.group(1)), html.unescape(alt.group(1)) if alt else ""


def photos_page(page: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    out = []
    for item in items(page):
        img = _img_attrs(item)
        link = re.search(r"""href=['"](https?://(?:m\.)?vk\.(?:com|ru)/photo(-?\d+_\d+))['"]""", item)
        if not img and not link:
            continue
        mains = re.findall(r"""<div\s+class=['"]item__main['"]>(.*?)</div>(?=<div\s+class|\s*<div\s+class|\s*$)""",
                           item, re.S)
        caption = ""
        for main in mains[1:]:
            t = text_of(main)
            if t and not re.match(r"^(?:https?://)?(?:m\.)?vk\.(?:com|ru)/photo", t):
                caption = t
                break
        tertiary = re.findall(r"""<div\s+class=['"]item__tertiary['"]>(.*?)</div>""", item, re.S)
        url = normalize_url(img[0]) if img else ""
        url_ok = is_file_url(url)
        if url and not url_ok:
            _record_skipped(skipped, url)
        out.append({
            "key": link.group(2) if link else (img[1] if img else ""),
            "url": url if url_ok else None,
            "link": link.group(1) if link else None,
            "text": caption,
            "date": next((d for d in (parse_date(text_of(t)) for t in tertiary) if d), None),
        })
    return out


def video_albums(page: str) -> list[dict]:
    out = []
    for m in re.finditer(r"""<a\s+href=['"]video-albums/([^"'/]+)(/[^"']+\.html|\.html)['"]>(.*?)</a>""", page, re.S):
        key, tail, title = m.group(1), m.group(2), text_of(m.group(3))
        out.append({"key": key, "title": title, "page": f"video/video-albums/{key}{tail}"})
    return out


def videos_page(page: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    out = []
    for item in items(page):
        link = re.search(r"""href=['"](https?://(?:m\.)?vk\.(?:com|ru)/video(-?\d+_\d+))['"]""", item)
        if not link:
            continue
        thumb = re.search(r"background-image:\s*url\(([^)]+)\)", item)
        thumb_url = normalize_url(html.unescape(thumb.group(1).strip().strip("'\""))) if thumb else None
        mains = [text_of(x) for x in re.findall(
            r"""<div\s+class=['"]item__main['"]>(.*?)</div>(?=<div\s+class|\s*$)""", item, re.S)]
        title = next(
            (t for t in mains if t and "просмотр" not in t.lower() and "view" not in t.lower()
             and not re.match(r"^(?:https?://)?(?:m\.)?vk\.(?:com|ru)/video", t)),
            "",
        )
        dur = re.search(r"""(\d+:\d{2}(?::\d{2})?)\s*<span\s+class=['"]divider['"]>""", item)
        views = re.search(r"(\d[\d\s]*)\s*(?:просмотр|view)", item, re.I)
        tertiary = re.search(r"""<div\s+class=['"]item__tertiary['"]>(.*?)</div>\s*</div>""", item, re.S)
        thumb_ok = is_file_url(thumb_url or "")
        if thumb_url and not thumb_ok:
            _record_skipped(skipped, thumb_url)
        out.append({
            "key": link.group(2),
            "link": link.group(1),
            "title": title,
            "duration": dur.group(1) if dur else "",
            "views": int(re.sub(r"\D", "", views.group(1))) if views else None,
            "thumb_url": thumb_url if thumb_ok else None,
            "date": parse_date(text_of(tertiary.group(1))) if tertiary else None,
        })
    return out


def documents_page(page: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    out = []
    for item in items(page):
        a = _LINK.search(item)
        if not a:
            continue
        tertiary = re.search(r"""<div\s+class=['"]item__tertiary['"]>(.*?)</div>""", item, re.S)
        href = normalize_url(html.unescape(a.group(1)))
        url_ok = is_file_url(href)
        if href and not url_ok:
            _record_skipped(skipped, href)
        out.append({"title": text_of(a.group(2)), "link": href,
                    "url": href if url_ok else None,
                    "date": parse_date(tertiary.group(1)) if tertiary else None})
    return out


def _split_audio_title(full: str) -> tuple[str, str]:
    for sep in (" — ", " – ", " - "):
        if sep in full:
            artist, _, title = full.partition(sep)
            return artist, title
    return "", full


def audios_page(page: str) -> list[dict]:
    out = []
    for m in re.finditer(
            r"""audio__title['"]>(.*?)</div>(?:\s*<span\s+class=['"][^'"]*audio__duration['"]>(.*?)</span>)?""",
            page, re.S):
        artist, title = _split_audio_title(text_of(m.group(1)))
        out.append({"artist": artist, "title": title, "duration": text_of(m.group(2) or "")})
    return out


# ── Стена и комментарии ──

_POST_LINK = re.compile(
    r"""<a\s+[^>]*(?:class=['"]post__link[^'"]*['"][^>]*href=['"]([^'"]+)['"]"""
    r"""|href=['"]([^'"]+)['"][^>]*class=['"]post__link[^'"]*['"])""",
    re.S,
)
_ITEM_MAIN = re.compile(r"""<div\s+class=['"]item__main['"]>""")


def _wall_main_block(item: str, link_pos: int) -> str:
    """Извлекает тело записи из первого блока item__main до блока со ссылкой post__link.

    Не опирается на </div></div>: переживает любые вложенные <div> и пробелы между блоками.
    """
    mains = [m for m in _ITEM_MAIN.finditer(item, 0, link_pos)]
    if len(mains) < 2:
        return ""
    raw = item[mains[0].end():mains[-1].start()].strip()
    if raw.startswith("<div>"):
        raw = raw[5:]
    # Снимаем закрывающие теги обёртки <div> и item__main в конце куска
    raw = re.sub(r"\s*</div>\s*</div>\s*$", "", raw)
    return raw


def wall_page(page: str, *, skipped: dict[str, int] | None = None) -> list[dict]:
    """Записи стены или комментарии: текст, вложения, автор, дата, ссылка, число комментариев."""
    out = []
    for item in items(page):
        link = _POST_LINK.search(item)
        if not link:
            continue
        href = html.unescape(link.group(1) or link.group(2))
        pid = re.search(r"wall(-?\d+)_(\d+)(?:\?reply=(\d+))?", href)
        block = _wall_main_block(item, link.start())
        km = _KLUDGES_RE.search(block)
        text_html, kludges = (block[:km.start()], block[km.end():]) if km else (block, "")
        span = re.search(r"<span>(.*?)</span>", item[link.end():], re.S)
        author_html = span.group(1) if span else ""
        a = _LINK.search(author_html)
        if a:
            author, author_id = text_of(a.group(2)), owner_from_link(a.group(1))
        else:
            author = text_of(re.split(r"\s\d{1,2}\s", author_html, maxsplit=1)[0])
            author_id = None
        comments = re.search(r"""href=['"]([^"'/]+/comments\d*\.html)['"]>[^<]*?\((\d+)\)""", item)
        post = {
            "id": int(pid.group(3) or pid.group(2)) if pid else 0,
            "post_id": int(pid.group(2)) if pid else 0,
            "owner_id": int(pid.group(1)) if pid else 0,
            "link": href,
            "text": text_of(text_html),
            "author": author,
            "author_id": author_id,
            "out": author in _SELF_NAMES,
            "date": parse_date(text_of(author_html)) or 0,
            "comments_page": comments.group(1) if comments else None,
            "comments_count": int(comments.group(2)) if comments else 0,
        }
        atts = attachments(kludges, skipped=skipped)
        if atts:
            post["attachments"] = atts
        out.append(post)
    return out
