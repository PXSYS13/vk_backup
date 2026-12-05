"""Чтение архива данных ВК: ZIP-файл, как его отдал ВК, или уже распакованная папка.

Архив только читается: программа ничего в нём не меняет и не распаковывает на диск.
Страницы архива ВК бывают в кодировке windows-1251 (так их выдаёт ВК) и в UTF-8
(если архив кто-то пересохранил) — кодировка определяется по самим байтам.
"""

from __future__ import annotations

import base64
import json
import posixpath
import re
import zipfile
from pathlib import Path


class NotAnArchive(ValueError):
    """По этому пути нет архива данных ВК."""


# Файлы, по которым архив ВК узнаётся: сначала характерные страницы ВК, в крайнем случае — index.html
_VK_MARKERS = (
    "messages/index-messages.html",
    "profile/page-info.html",
    "photos/photo-albums.html",
    "wall/wall0.html",
    "wall/wall.html",
    "video/video-albums.html",
    "profile/friends0.html",
    "profile/friends.html",
    "profile/documents.html",
)
_MARKERS = (*_VK_MARKERS, "index.html")


def _clean_zip_names(raw_names: list[str]) -> list[str]:
    """Убирает каталоги и служебные файлы macOS (__MACOSX, ._*) и приводит слеши к «/»."""
    out: list[str] = []
    for raw in raw_names:
        norm = raw.replace("\\", "/")
        if norm.endswith("/"):
            continue
        parts = norm.split("/")
        if "__MACOSX" in parts or parts[-1].startswith("._"):
            continue
        out.append(norm)
    return out


def _detect_zip_prefix(names: list[str], markers: tuple[str, ...]) -> tuple[str, bool]:
    """Ищет корень архива внутри ZIP: сначала специфичные маркеры ВК, выбирая самый мелкий путь."""
    for marker in markers:
        hits = [n[:-len(marker)] for n in names if n == marker or n.endswith("/" + marker)]
        if hits:
            return min(hits, key=len), True
    return "", False


def is_vk_archive_zip(path: Path) -> bool:
    """Быстрая проверка ZIP-файла для поиска архивов в «Загрузках» (поддерживает и неполные архивы без сообщений)."""
    try:
        with zipfile.ZipFile(path) as z:
            names = _clean_zip_names(z.namelist())
    except (OSError, zipfile.BadZipFile):
        return False
    _, ok = _detect_zip_prefix(names, _VK_MARKERS)
    return ok


class Archive:
    """Файлы архива по путям вида «messages/123/messages0.html» — из ZIP или из папки."""

    def __init__(self, path: Path):
        self.path = path
        self._zip: zipfile.ZipFile | None = None
        self._prefix = ""
        if path.is_file():
            try:
                self._zip = zipfile.ZipFile(path)
            except zipfile.BadZipFile:
                raise NotAnArchive("Это не ZIP-архив. Укажите файл, который прислал ВК, или папку, куда его распаковали.") from None
            raw_map = {}
            for raw in self._zip.namelist():
                norm = raw.replace("\\", "/")
                if norm.endswith("/"):
                    continue
                parts = norm.split("/")
                if "__MACOSX" in parts or parts[-1].startswith("._"):
                    continue
                raw_map[norm] = raw
            self._prefix, _ = _detect_zip_prefix(list(raw_map), _MARKERS)
            self._names = {}
            for norm, raw in raw_map.items():
                if norm.startswith(self._prefix):
                    self._names[norm[len(self._prefix):]] = raw
        elif path.is_dir():
            root = path
            if not any((root / m).exists() for m in _MARKERS):
                inner = [d for d in root.iterdir()
                         if d.is_dir() and d.name != "__MACOSX" and any((d / m).exists() for m in _MARKERS)]
                if len(inner) == 1:
                    root = inner[0]
            self._root = root
            self._names = {}
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                parts = rel.split("/")
                if "__MACOSX" in parts or parts[-1].startswith("._"):
                    continue
                self._names[rel] = rel
        else:
            raise NotAnArchive("По этому пути ничего нет. Проверьте, где лежит архив.")
        if not any(m in self._names for m in _MARKERS):
            self.close()
            raise NotAnArchive("Это не архив данных ВКонтакте: в нём нет index.html и папок архива.")

    def close(self) -> None:
        if self._zip is not None:
            self._zip.close()
            self._zip = None

    def __enter__(self) -> Archive:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def names(self, pattern: str) -> list[str]:
        """Пути страниц, подходящие под регулярное выражение (целиком)."""
        rx = re.compile(pattern)
        return sorted(n for n in self._names if rx.fullmatch(n))

    def exists(self, name: str) -> bool:
        return name in self._names

    def read_bytes(self, name: str) -> bytes:
        """Сырые байты файла архива. Путь — только из names(): «..» и абсолютные пути не пройдут."""
        name = posixpath.normpath(name)
        if name not in self._names:
            raise FileNotFoundError(name)
        if self._zip is not None:
            return self._zip.read(self._names[name])
        return (self._root / self._names[name]).read_bytes()

    def read(self, name: str) -> str:
        """Текст страницы. Путь — только из names(): «..» и абсолютные пути не пройдут."""
        return decode(self.read_bytes(name))

    def owner_id(self) -> int | None:
        """Чей это архив: id из служебной метки jd на страницах ВК (base64 JSON с user_id)."""
        for name in ("index.html", "messages/index-messages.html", "profile/page-info.html"):
            if self.exists(name):
                m = re.search(r"""<meta\s+name=['"]jd['"]\s+content=['"]([A-Za-z0-9+/=_-]+)['"]""",
                              self.read(name))
                if m:
                    try:
                        raw = m.group(1)
                        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
                        return int(data["user_id"])
                    except (ValueError, KeyError, TypeError):
                        pass
        return None


def decode(data: bytes) -> str:
    """UTF-8, если байты им являются, иначе windows-1251 (в ней ВК выдаёт архив)."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace")
