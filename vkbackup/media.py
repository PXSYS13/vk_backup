"""Скачивание файлов из очереди: несколько потоков, пока идёт сбор, и до конца очереди после.

Файл скачивается во временный «имя.part» и переименовывается, только если пришёл целиком.
Уже лежащий на месте файл второй раз не качается. Если адрес устарел (ВК выдаёт адреса
файлов с подписью, и они живут не вечно), файл отмечается не скачанным: следующий запуск
бэкапа получит свежий адрес и докачает его.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
import urllib.parse
from pathlib import Path

from vkbackup import firewall, net
from vkbackup.files import inside, is_program_page, long_path
from vkbackup.store import Store

log = logging.getLogger("vkbackup")

WORKERS = 4
MAX_TRIES = 3
# Ответы, после которых повторять бесполезно: файла точно нет.
# 403 сюда не входит: временный отказ WAF/VPN/CDN пробуем снова с паузой до исчерпания MAX_TRIES.
GONE = frozenset({404, 410})
BACKOFF_BASE = 2.0
BACKOFF_FACTOR = 2.5
BACKOFF_MAX = 60.0
RETRY_AFTER_MAX = 300.0


def _url_host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _backoff_delay(strikes: int, retry_after: float | None = None) -> float:
    """Пауза перед следующей попыткой на сервере: экспонента с джиттером, не меньше Retry-After."""
    delay = 0.0
    if BACKOFF_BASE > 0:
        nominal = min(BACKOFF_MAX, BACKOFF_BASE * (BACKOFF_FACTOR ** max(0, strikes - 1)))
        delay = nominal * random.uniform(0.5, 1.0)
    if retry_after is not None and retry_after > 0:
        delay = max(delay, min(retry_after, RETRY_AFTER_MAX))
    return delay


class DiskProblem(Exception):
    """Не удалось записать файл на диск: нет места или нет доступа к папке."""


class Downloader:
    """Потоки скачивания над одной базой. stop() — дождаться конца очереди и выйти."""

    def __init__(self, store: Store, root: Path, workers: int = WORKERS):
        self.store = store
        self.root = root
        self.workers = workers
        self._threads: list[threading.Thread] = []
        self._finish = threading.Event()   # сбор закончен: докачать очередь и выйти
        self._abort = threading.Event()    # «Остановить»: выйти сразу
        self._claim = threading.Lock()
        self._busy: set[str] = set()
        self._host_until: dict[str, float] = {}
        self._host_strikes: dict[str, int] = {}
        self.done_count = 0
        self.skipped_count = 0
        self.failed_count = 0
        self.bytes = 0
        self.disk_error: str | None = None

    def counters(self) -> tuple[int, int]:
        """Снимок (скачано по сети, байт) под замком — для расчёта скорости без гонок."""
        with self._claim:
            return self.done_count, self.bytes

    def total_completed(self) -> int:
        """Сколько файлов закрыто этим проходом: скачанные + уже лежавшие на диске."""
        with self._claim:
            return self.done_count + self.skipped_count

    def start(self) -> None:
        for i in range(self.workers):
            t = threading.Thread(target=self._run, name=f"media-{i + 1}", daemon=True)
            t.start()
            self._threads.append(t)

    def finish(self) -> None:
        """Сбор закончен: потоки докачивают очередь и выходят."""
        self._finish.set()

    def abort(self) -> None:
        self._abort.set()
        self._finish.set()

    def join(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        for t in self._threads:
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            t.join(left)

    def alive(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def _next(self) -> tuple[tuple[str, str] | None, float]:
        """Следующий готовый файл и пауза в секундах, если оставшиеся серверы сейчас отдыхают."""
        now = time.monotonic()
        earliest: float | None = None
        with self._claim:
            rows = self.store.pending_media(limit=max(self.workers * 4 + 8, 200), max_tries=MAX_TRIES)
            for path, url in rows:
                if path in self._busy:
                    continue
                until = self._host_until.get(_url_host(url), 0.0)
                if until > now:
                    if earliest is None or until < earliest:
                        earliest = until
                    continue
                self._busy.add(path)
                return (path, url), 0.0
        if earliest is not None:
            return None, max(0.0, earliest - now)
        return None, 0.0

    def _note_host_ok(self, host: str) -> None:
        if not host:
            return
        with self._claim:
            self._host_strikes.pop(host, None)
            self._host_until.pop(host, None)

    def _note_host_error(self, host: str, retry_after: float | None = None) -> float:
        if not host:
            return 0.0
        with self._claim:
            strikes = self._host_strikes.get(host, 0) + 1
            self._host_strikes[host] = strikes
            delay = _backoff_delay(strikes, retry_after)
            if delay > 0:
                until = time.monotonic() + delay
                if until > self._host_until.get(host, 0.0):
                    self._host_until[host] = until
            return delay

    def _run(self) -> None:
        net.set_cancel_event(self._abort)
        try:
            while not self._abort.is_set():
                job, wait_s = self._next()
                if job is None:
                    if wait_s > 0:
                        self._abort.wait(min(wait_s, 0.5))
                        continue
                    if self._finish.is_set():
                        return
                    self._abort.wait(0.5)
                    continue
                try:
                    self._one(*job)
                finally:
                    with self._claim:
                        self._busy.discard(job[0])
        except DiskProblem as e:
            with self._claim:
                self.disk_error = str(e)
            self._abort.set()
        finally:
            net.close_all()

    def _one(self, rel_path: str, url: str) -> None:
        dest = self.root / rel_path
        if not inside(str(self.root), str(dest)):
            self.store.media_failed(rel_path, "путь вне папки архива", final=True)
            return
        if is_program_page(rel_path, any_case=True):
            self.store.media_failed(rel_path, "имя занято страницей архива", final=True)
            return
        target = Path(long_path(str(dest)))
        try:
            st = target.stat()
            existing_size = st.st_size if target.is_file() else 0
        except OSError:
            existing_size = 0
        if existing_size > 0:
            self.store.media_done(rel_path, existing_size)
            with self._claim:
                self.skipped_count += 1
            return
        host = _url_host(url)
        try:
            size = net.download(url, target)
        except net.DownloadAborted:
            return
        except firewall.BlockedConnection as e:
            log.warning("замок (%s): %s", host or "?", e)
            self.store.media_failed(rel_path, f"замок: {e}", final=True)
            with self._claim:
                self.failed_count += 1
            return
        except net.NetError as e:
            err_host = (e.host or host).lower()
            final = e.status in GONE
            retry_after = getattr(e, "retry_after", None)
            delay = 0.0
            if not final:
                delay = self._note_host_error(host or err_host, retry_after)
                if err_host and host and err_host != host:
                    delay = max(delay, self._note_host_error(err_host, retry_after))
            if delay > 0:
                log.warning("скачивание (%s): %s — пауза %.1f с", err_host or "?", e, delay)
            else:
                log.warning("скачивание (%s): %s", err_host or "?", e)
            self.store.media_failed(rel_path, str(e), final=final)
            if final:
                with self._claim:
                    self.failed_count += 1
            return
        except OSError as e:
            raise DiskProblem(f"Не удалось записать {rel_path}: {e.strerror or e}") from None
        self._note_host_ok(host)
        self.store.media_done(rel_path, size)
        with self._claim:
            self.done_count += 1
            self.bytes += size


def exists(root: Path, rel_path: str) -> bool:
    """Файл архива на месте — страницы показывают его, а не пометку «не скачано»."""
    return os.path.isfile(long_path(str(root / rel_path)))
