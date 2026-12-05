"""Весь бэкап по шагам: архив ВК → база → файлы по ссылкам → страницы архива.

1. Импорт: страницы архива ВК разбираются и складываются в базу (без сети).
2. Скачивание: фото, голосовые и документы по прямым ссылкам из архива — несколько
   потоков. Это единственный шаг, где программа ходит в интернет, и только на файловые
   серверы ВК (см. firewall.py). Шаг можно выключить: тогда сети нет вовсе.
3. Страницы: HTML-архив из базы, тоже без сети.
4. Ожидание ВК: файлы, которые серверы ВК не отдали из-за сбоя (таймаут, 5xx), программа
   пробует снова каждые RETRY_EVERY секунд, пока открыта. Страницы уже собраны — архив
   можно смотреть, а докачанное появляется в нём после каждого круга.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from vkbackup import firewall, importer, media
from vkbackup.archive import Archive, NotAnArchive
from vkbackup.files import keep_awake
from vkbackup.render import messages as render_messages
from vkbackup.render import sections as render_sections
from vkbackup.render import stats as render_stats
from vkbackup.render.base import plural
from vkbackup.store import DB_NAME, Store

log = logging.getLogger("vkbackup")

SECTIONS = importer.SECTIONS
SECTION_TITLES = render_sections.TITLES
# Сбой ВК 18 октября 2026 длился часы: повторять чаще бессмысленно, реже — долго ждать
RETRY_EVERY = 10 * 60


@dataclass
class Status:
    """Что сейчас происходит — для экрана программы."""
    state: str = "idle"          # idle / running / stopping / done / stopped / error
    step: str = ""               # import / download / render / waiting
    text: str = ""               # строка для человека
    done: int = 0
    total: int | None = None
    started_at: float | None = None
    finished_at: float | None = None
    problem: str | None = None   # archive / disk / error
    problem_text: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    next_retry: float | None = None          # когда следующий круг повтора
    rounds: list[dict] = field(default_factory=list)  # последние круги: время, пробовали, скачали


class Backup:
    """Один бэкап в фоне. start() — запустить, stop() — остановить, snapshot() — что происходит."""

    def __init__(self) -> None:
        self.status = Status()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._retry_now = threading.Event()
        self._lock = threading.Lock()
        self.downloader: media.Downloader | None = None

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, archive_path: Path, root: Path, sections: list[str], download: bool) -> bool:
        with self._lock:
            if self.running():
                return False
            self._cancel = threading.Event()
            self._retry_now = threading.Event()
            self.downloader = None
            self.status = Status(state="running", started_at=time.time(), text="Начинаю…")
            self._thread = threading.Thread(target=self._run, args=(archive_path, root, tuple(sections), download),
                                            name="backup", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        # Только идущий бэкап: закончившийся ещё дописывает историю, и «Останавливаю» на нём бы застряло
        with self._lock:
            if not (self.running() and self.status.state == "running"):
                return
            self.status.state = "stopping"
            self.status.text = "Останавливаю: дописываю текущее…"
            self._cancel.set()
            self._retry_now.set()
            dl = self.downloader
        if dl is not None:
            dl.abort()

    def retry_now(self) -> bool:
        """«Попробовать сейчас»: не ждать следующего круга повтора."""
        with self._lock:
            if self.running() and self.status.step == "waiting":
                self._retry_now.set()
                return True
            return False

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def snapshot(self) -> dict:
        with self._lock:
            data = asdict(self.status)
            dl = self.downloader
        if dl is not None:
            done_now, bytes_now = dl.counters()
            data["downloaded_now"] = done_now
            data["bytes_now"] = bytes_now
        return data

    def _set_status(self, **fields: object) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self.status, k, v)

    def _report(self, step: str, done: int, total: int | None, text: str) -> None:
        self._set_status(done=done, total=total, text=text)

    def _download(self, store: Store, root: Path, label: str) -> int:
        """Один проход по очереди файлов. Возвращает, сколько файлов закрыто (скачано или уже было на диске)."""
        dl = media.Downloader(store, root)
        with self._lock:
            self.status.step = "download"
            self.downloader = dl
        dl.start()
        dl.finish()
        while dl.alive():
            if self._cancel.is_set():
                raise importer.Cancelled()
            stats = store.media_stats(media.MAX_TRIES)
            left = sum(s["pending"] for s in stats.values())
            total = sum(s["pending"] + s["waiting"] + s["done"] + s["failed"] for s in stats.values())
            self._report("download", total - left, total, f"{label}: осталось {left}")
            time.sleep(0.5)
        if dl.disk_error:
            raise media.DiskProblem(dl.disk_error)
        return dl.total_completed()

    def _wait_for_vk(self, store: Store, root: Path, remember: Callable[[], None]) -> None:
        """Файлы, которые ВК не отдал из-за сбоя, — снова и снова, пока не скачаются или не нажмут «Остановить»."""
        while waiting := store.waiting_media(media.MAX_TRIES):
            next_retry = time.time() + RETRY_EVERY
            self._set_status(
                step="waiting",
                next_retry=next_retry,
                done=0,
                total=None,
                text=(f"{plural(waiting, 'файл ждёт', 'файла ждут', 'файлов ждут')} серверов ВК — "
                      f"следующая попытка в {time.strftime('%H:%M', time.localtime(next_retry))}"),
            )
            self._retry_now.clear()
            while not self._retry_now.is_set() and time.time() < next_retry:
                self._retry_now.wait(1)
            if self._cancel.is_set():
                raise importer.Cancelled()
            self._set_status(next_retry=None)
            tried = store.requeue_waiting(media.MAX_TRIES)
            got = self._download(store, root, f"Повтор: пробую {plural(tried, 'файл', 'файла', 'файлов')}, ждавших ВК")
            with self._lock:
                self.status.rounds = (self.status.rounds + [{"time": time.time(), "tried": tried, "got": got}])[-5:]
            log.info("повтор: из %s файлов, ждавших ВК, скачано %s", tried, got)
            remember()  # закроют программу посреди ожидания — в истории останется скачанное
            if got:
                self._set_status(step="render", done=0, total=None, text="Добавляю докачанное в страницы архива…")
                render_archive(store, root)

    def _run(self, archive_path: Path, root: Path, sections: tuple[str, ...], download: bool) -> None:
        store = None
        before = (0, 0)
        needs_render = False
        try:
            if download and not firewall.installed():
                raise RuntimeError("сетевой замок должен стоять до любого запроса в сеть")
            root.mkdir(parents=True, exist_ok=True)
            store = Store(root / DB_NAME)
            before = _downloaded(store)

            def remember() -> None:
                with self._lock:
                    snap = asdict(self.status)
                _record_run(store, snap, sections, download, before)

            remember()  # в истории сразу: «идёт» — и останется, если программу закроют на ходу
            with keep_awake():
                with Archive(archive_path) as archive:
                    self._set_status(step="import")
                    needs_render = True
                    ctx = importer.Ctx(archive=archive, store=store, sections=sections, download=download,
                                       cancel=self._cancel, report=lambda *a: self._report("import", *a[1:]))
                    counts = importer.import_archive(ctx)
                    self._set_status(counts=counts)
                if download:
                    store.requeue_waiting(media.MAX_TRIES)  # новый запуск — новые попытки
                    self._download(store, root, "Скачиваю файлы по ссылкам из архива")
                self._set_status(step="render", done=0, total=None, text="Собираю страницы архива…")
                render_archive(store, root)
                needs_render = False
                if download:
                    remember()  # фиксируем уже скачанное до входа в длинное ожидание ВК
                    self._wait_for_vk(store, root, remember)
            self._set_status(state="done", next_retry=None, text="Готово: архив собран")
        except importer.Cancelled:
            self._set_status(
                state="stopped",
                next_retry=None,
                text="Остановлено. Нажмите «Продолжить» — уже скачанное второй раз не качается.",
            )
        except NotAnArchive as e:
            self._set_status(state="error", problem="archive", problem_text=str(e), next_retry=None)
        except media.DiskProblem as e:
            self._set_status(state="error", problem="disk", problem_text=str(e), next_retry=None)
        except Exception as e:  # noqa: BLE001 — показать человеку, а не уронить программу
            log.exception("бэкап упал")
            self._set_status(
                state="error",
                problem="error",
                problem_text=f"Непредвиденная ошибка: {type(e).__name__}: {e}",
                next_retry=None,
            )
        finally:
            with self._lock:
                dl = self.downloader
            if dl is not None:
                dl.abort()
                dl.join(10)
            self._set_status(finished_at=time.time())
            if store is not None:
                try:
                    with self._lock:
                        state = self.status.state
                    if state != "done" and needs_render and store.count("profile"):
                        render_archive(store, root)  # что успели — уже можно посмотреть
                except Exception:  # noqa: BLE001
                    log.exception("страницы архива не собрались")
                try:
                    with self._lock:
                        snap = asdict(self.status)
                    _record_run(store, snap, sections, download, before)
                except Exception:  # noqa: BLE001 — история запусков не важнее самого архива
                    log.exception("запуск не записался в историю")
                store.close()


def _downloaded(store: Store) -> tuple[int, int]:
    """Сколько файлов и байт уже скачано — чтобы посчитать, сколько добавил этот запуск."""
    stats = store.media_stats(media.MAX_TRIES).values()
    return sum(s["done"] for s in stats), sum(s["bytes"] for s in stats)


def _record_run(store: Store, st: dict, sections: tuple[str, ...], download: bool,
                before: tuple[int, int]) -> None:
    """Запуск — в историю для «Панели»: когда, сколько длился, чем кончился, что добавил."""
    files, size = _downloaded(store)
    store.save_run({
        "started_at": st["started_at"],
        "finished_at": st["finished_at"],
        "state": st["state"],
        "problem_text": str(st.get("problem_text") or "")[:300],
        "sections": list(sections),
        "download": download,
        "files": max(0, files - before[0]),
        "bytes": max(0, size - before[1]),
        "messages": store.message_count(),
    })


def render_archive(store: Store, root: Path) -> dict[str, str]:
    """Все страницы архива из базы. Возвращает подписи разделов для главной."""
    render_sections.copy_style(root)
    sections: dict[str, str] = {}
    if store.count("conversation"):
        n = render_messages.render_all(store, root, render_sections.me_name(store))
        sections["messages"] = (f"{plural(n, 'беседа', 'беседы', 'бесед')}, "
                                f"{plural(store.message_count(), 'сообщение', 'сообщения', 'сообщений')}")
    if store.count("friend"):
        sections["friends"] = render_sections.render_friends(store, root)
    if store.count("photo"):
        sections["photos"] = render_sections.render_photos(store, root)
    if store.count("video"):
        sections["videos"] = render_sections.render_videos(store, root)
    if store.count("post"):
        sections["wall"] = render_sections.render_wall(store, root)
    if store.count("track"):
        sections["music"] = render_sections.render_music(store, root)
    if store.count("doc"):
        sections["docs"] = render_sections.render_docs(store, root)
    stats = render_stats.render_stats(store, root) if store.message_count() else None
    render_sections.render_index(store, root, sections, stats)
    return sections
