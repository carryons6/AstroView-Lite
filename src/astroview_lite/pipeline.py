"""Background loading with a small cache of rendered frames and read-ahead.

All jobs run one at a time on a single worker thread; the main thread decides
what runs next. A request to show a frame always goes before read-ahead, and
only the newest show request is answered. Stale read-ahead or superseded render
jobs are cancelled before or during rendering; if a read-ahead target becomes
the active show request, its loaded pixels are reused instead of re-reading
from disk. Frames that finished loading are kept in a byte-limited cache under
their canonical (resolved HDU and plane) key.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
import threading

from PySide6.QtCore import QObject, QTimer, Signal

from .display import DisplaySettings, Rendered, render_frame
from .loader import Frame, LoadError, load, warm_up

CACHE_BYTES = 1 << 30
CACHE_ENTRIES = 4
_SHUTDOWN_WAIT_S = 0.2


def file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


@dataclass(frozen=True)
class FrameKey:
    path: Path
    hdu: int | None
    plane: int
    stamp: tuple[int, int] | None  # (mtime_ns, size): a rewritten file is a different key

    @classmethod
    def of(cls, path: Path, hdu: int | None, plane: int) -> FrameKey:
        return cls(Path(path), hdu, int(plane), file_stamp(path))


def canonical_key(requested: FrameKey, frame: Frame) -> FrameKey:
    """Resolve an automatic HDU or clamped plane to the actual frame key."""
    if frame.is_fits:
        return FrameKey(requested.path, frame.hdu_index, frame.plane, requested.stamp)
    return FrameKey(requested.path, None, 0, requested.stamp)


@dataclass
class Result:
    frame: Frame
    rendered: Rendered
    settings: DisplaySettings

    def matches(self, settings: DisplaySettings) -> bool:
        # Display settings do not affect ordinary images.
        return not self.frame.is_fits or self.settings == settings

    @property
    def nbytes(self) -> int:
        frame = self.frame
        total = sum(level.sizeInBytes() for level in self.rendered.levels)
        for array in (frame.data, frame.sample):
            if array is not None:
                total += array.nbytes
        # Ordinary images already in the target format share the base QImage directly.
        if frame.image is not None and not any(level is frame.image for level in self.rendered.levels):
            total += frame.image.sizeInBytes()
        return total


class ResultCache:
    """Least-recently-used results under a byte and entry limit.

    Entries are stored once under their canonical (resolved HDU and plane) key,
    while alias mappings let automatic (``hdu=None``) and out-of-bounds plane
    requests hit the same entry without duplicating pixels in memory.

    The frame on screen (``pinned``) and the newest entry are never evicted,
    even when either alone is over the limit: the newest one is usually about
    to be shown, and re-rendering it must not need another read from disk.
    """

    def __init__(self, max_bytes: int = CACHE_BYTES, max_entries: int = CACHE_ENTRIES):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.pinned: FrameKey | None = None
        self._items: OrderedDict[FrameKey, tuple[Result, int]] = OrderedDict()
        self._aliases: dict[FrameKey, FrameKey] = {}

    def resolve(self, key: FrameKey) -> FrameKey:
        if key in self._items:
            return key
        target = self._aliases.get(key)
        if target is not None:
            if target in self._items:
                return target
            del self._aliases[key]
        # Match an already-cached FITS frame when an automatic HDU or clamped
        # out-of-bounds plane resolves to the same actual HDU and plane.
        for candidate, (entry, _) in self._items.items():
            if candidate.path != key.path or candidate.stamp != key.stamp:
                continue
            frame = getattr(entry, "frame", None)
            if frame is None:
                continue
            if not frame.is_fits:
                self._aliases[key] = candidate
                return candidate
            hdu_matches = (
                candidate.hdu == key.hdu
                or (key.hdu is None and bool(frame.hdus) and frame.hdu_index == frame.hdus[0].index)
            )
            hdu_info = frame.hdu
            if hdu_matches and hdu_info is not None:
                clamped = min(max(0, key.plane), hdu_info.planes - 1)
                if clamped == frame.plane:
                    self._aliases[key] = candidate
                    return candidate
        return key

    def __contains__(self, key: FrameKey) -> bool:
        return self.resolve(key) in self._items

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: FrameKey) -> Result | None:
        resolved = self.resolve(key)
        item = self._items.get(resolved)
        if item is None:
            return None
        self._items.move_to_end(resolved)
        return item[0]

    def peek(self, key: FrameKey) -> Result | None:
        resolved = self.resolve(key)
        item = self._items.get(resolved)
        return item[0] if item else None

    def size_of(self, key: FrameKey | None) -> int:
        if key is None:
            return 0
        resolved = self.resolve(key)
        item = self._items.get(resolved)
        return item[1] if item else 0

    @property
    def total_bytes(self) -> int:
        return sum(size for _, size in self._items.values())

    def put(self, key: FrameKey, result: Result, *, alias: FrameKey | None = None) -> FrameKey:
        frame = getattr(result, "frame", None)
        stored_key = canonical_key(key, frame) if frame is not None else key
        self._items.pop(stored_key, None)
        self._items[stored_key] = (result, result.nbytes)
        if key != stored_key:
            self._aliases[key] = stored_key
        if alias is not None and alias != stored_key:
            self._aliases[alias] = stored_key
        pinned = self.resolve(self.pinned) if self.pinned is not None else None
        total = self.total_bytes
        evicted: set[FrameKey] = set()
        for old in list(self._items):
            if len(self._items) <= self.max_entries and total <= self.max_bytes:
                break
            if old != pinned and old != stored_key:
                total -= self._items.pop(old)[1]
                evicted.add(old)
        if evicted:
            self._aliases = {k: v for k, v in self._aliases.items() if v not in evicted}
        return stored_key

    def discard(self, path: Path | None = None) -> None:
        """Forget every frame of ``path`` (all frames when None)."""
        for key in [k for k in self._items if path is None or k.path == path]:
            del self._items[key]
        self._aliases = {
            k: v for k, v in self._aliases.items()
            if path is not None and k.path != path and v.path != path and v in self._items
        }


@dataclass
class _Job:
    key: FrameKey
    settings: DisplaySettings
    frame: Frame | None  # set: only render, the pixels are already in memory
    read_ahead: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def cancel(self) -> None:
        self.cancel_event.set()

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()


@dataclass
class _Cancelled:
    """Returned when a job was cancelled; never recorded as a broken file."""

    frame: Frame | None = None


class FramePipeline(QObject):
    shown = Signal(object, object)  # payload given to request(), Result | LoadError
    _finished = Signal(object, object)  # emitted on the worker thread, delivered queued
    _warmed = Signal()  # emitted when an idle warm-up job completes

    def __init__(self, parent=None, cache: ResultCache | None = None):
        super().__init__(parent)
        self.cache = cache if cache is not None else ResultCache()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="astroview-lite")
        self._running: _Job | None = None
        self._running_future: Future | None = None
        self._warming = False
        self._want_warmup = False
        self._warmed_up = False
        self._show: tuple[FrameKey, DisplaySettings, object] | None = None
        self._wanted_key: FrameKey | None = None  # read by worker to decide frame reuse
        self._staged_frame: tuple[FrameKey, Frame] | None = None  # reused from cancelled job
        self._ahead: list[tuple[FrameKey, DisplaySettings]] = []
        self._failed: set[FrameKey] = set()
        self._generation = 0
        self._closed = False
        self._finished.connect(self._on_finished)
        self._warmed.connect(self._on_warmed)

    # ------------------------------------------------------------ public API
    @property
    def pending(self) -> bool:
        return self._show is not None

    @property
    def busy(self) -> bool:
        return self._running is not None or self._warming or self._show is not None

    def warm_up(self) -> None:
        """Import Astropy on the worker thread once the pipeline is otherwise idle."""
        if self._closed or self._warmed_up:
            return
        self._want_warmup = True
        self._pump()

    def request(self, path: Path, hdu: int | None, plane: int, settings: DisplaySettings,
                payload=None) -> bool:
        """Show a frame. Answers through ``shown``, always on a later event-loop turn.

        Returns True when the frame is already cached (no visible wait).
        """
        self._generation += 1
        self._ahead = []
        key = FrameKey.of(path, hdu, plane)
        hit = self.cache.get(key)
        if hit is not None and hit.matches(settings):
            self._show = None
            self._wanted_key = None
            self._staged_frame = None
            if self._running is not None and self._running.read_ahead:
                self._running.cancel()
            generation = self._generation
            QTimer.singleShot(0, lambda: self._deliver_cached(generation, key, hit, payload))
            return True
        self._show = (key, settings, payload)
        self._wanted_key = key
        if self._staged_frame is not None and not self._matches_key(self._staged_frame[0], key, self._staged_frame[1]):
            self._staged_frame = None
        self._reconcile_running(key, settings)
        self._pump()
        return False

    def read_ahead(self, items: list[tuple[Path, int | None, int]], settings: DisplaySettings) -> None:
        """Prepare these frames while idle, in order. Replaces any earlier list."""
        on_screen = self.cache.size_of(self.cache.pinned)
        limit = min(len(items), self.cache.max_entries - 1)
        if on_screen > self.cache.max_bytes // 2:
            limit = 0  # huge frames: a second copy would not fit anyway
        elif on_screen > self.cache.max_bytes // 3:
            limit = min(limit, 1)
        self._ahead = [(FrameKey.of(*item), settings) for item in items[:limit]]
        if self._running is not None and self._running.read_ahead:
            keep = any(k == self._running.key and s == self._running.settings for k, s in self._ahead)
            if not keep:
                self._running.cancel()
        self._pump()

    def is_ready(self, path: Path, hdu: int | None, plane: int, settings: DisplaySettings) -> bool:
        result = self.cache.peek(FrameKey.of(path, hdu, plane))
        return result is not None and result.matches(settings)

    def forget(self, path: Path | None = None) -> None:
        self.cache.discard(path)
        if self._staged_frame is not None and (path is None or self._staged_frame[0].path == path):
            self._staged_frame = None
        self._failed = {key for key in self._failed if path is not None and key.path != path}

    def cancel_pending(self) -> None:
        """Drop outstanding display and read-ahead requests while keeping cached results."""
        self._generation += 1
        self._show = None
        self._wanted_key = None
        self._staged_frame = None
        self._ahead = []
        if self._running is not None:
            self._running.cancel()

    def shutdown(self) -> None:
        self._closed = True
        self._want_warmup = False
        self.cancel_pending()
        future = self._running_future
        if future is not None and not future.done():
            try:
                future.result(timeout=_SHUTDOWN_WAIT_S)
            except Exception:
                pass
        self._pool.shutdown(wait=False, cancel_futures=True)

    # -------------------------------------------------------------- internals
    def _matches_key(self, loaded_key: FrameKey, requested: FrameKey, frame: Frame | None = None) -> bool:
        if loaded_key == requested:
            return True
        if self.cache.resolve(loaded_key) == self.cache.resolve(requested):
            return True
        if frame is None or loaded_key.path != requested.path or loaded_key.stamp != requested.stamp:
            return False
        if not frame.is_fits:
            return True
        hdu_matches = (
            frame.hdu_index == requested.hdu
            or (requested.hdu is None and bool(frame.hdus) and frame.hdu_index == frame.hdus[0].index)
        )
        hdu_info = frame.hdu
        if hdu_matches and hdu_info is not None:
            return min(max(0, requested.plane), hdu_info.planes - 1) == frame.plane
        return False

    def _reconcile_running(self, key: FrameKey, settings: DisplaySettings) -> None:
        running = self._running
        if running is None:
            return
        same_target = self._matches_key(running.key, key, running.frame)
        if same_target and (running.settings == settings or (running.frame is not None and not running.frame.is_fits)):
            # Promote an in-flight read-ahead (or identical show) rather than cancelling it.
            running.read_ahead = False
            return
        running.cancel()

    def _deliver_cached(self, generation: int, key: FrameKey, result: Result, payload) -> None:
        if self._closed or generation != self._generation:
            return  # superseded by a newer request
        self.cache.pinned = self.cache.resolve(key)
        self.shown.emit(payload, result)

    def _pump(self) -> None:
        if self._running is not None or self._warming or self._closed:
            return
        if self._show is not None:
            key, settings, _ = self._show
            self._start(key, settings, read_ahead=False)
            return
        while self._ahead:
            key, settings = self._ahead.pop(0)
            cached = self.cache.peek(key)
            if key in self._failed or (cached is not None and cached.matches(settings)):
                continue
            self._start(key, settings, read_ahead=True)
            return
        if self._want_warmup and not self._warmed_up:
            self._want_warmup = False
            self._warming = True
            self._running_future = self._pool.submit(self._run_warmup)

    def _start(self, key: FrameKey, settings: DisplaySettings, *, read_ahead: bool) -> None:
        cached = self.cache.peek(key)
        frame = cached.frame if cached is not None else None
        if frame is None and self._staged_frame is not None:
            staged_key, staged = self._staged_frame
            if self._matches_key(staged_key, key, staged):
                frame = staged
            self._staged_frame = None
        job = _Job(key, settings, frame, read_ahead=read_ahead)
        self._running = job
        self._running_future = self._pool.submit(self._run, job)

    def _run_warmup(self) -> None:  # worker thread
        if not self._closed:
            _quietly(warm_up)
        if not self._closed:
            try:
                self._warmed.emit()
            except RuntimeError:
                pass

    def _on_warmed(self) -> None:
        self._warming = False
        self._running_future = None
        self._warmed_up = True
        if not self._closed:
            self._pump()

    def _run(self, job: _Job) -> None:  # worker thread
        if self._closed:
            return
        frame = job.frame
        try:
            if job.is_cancelled():
                result: object = _Cancelled(frame if self._wanted_key == job.key else None)
            else:
                if frame is None:
                    frame = load(job.key.path, job.key.hdu, job.key.plane)
                    # Preserve the cache key's version through read-ahead, re-rendering and plugin callbacks.
                    # A second stat at display time might already describe the next exposure.
                    frame.file_stamp = job.key.stamp
                # Checkpoint after disk load and before rendering: skip stale read-ahead
                # or superseded settings without wasting CPU/memory on render + pyramid.
                if job.is_cancelled():
                    wanted = self._wanted_key
                    kept = frame if (wanted is not None and wanted.path == job.key.path
                                     and wanted.stamp == job.key.stamp) else None
                    frame = None
                    result = _Cancelled(kept)
                else:
                    rendered = render_frame(frame, job.settings, cancelled=job.is_cancelled)
                    if job.is_cancelled():
                        wanted = self._wanted_key
                        kept = frame if (wanted is not None and wanted.path == job.key.path
                                         and wanted.stamp == job.key.stamp) else None
                        frame = None
                        rendered = None
                        result = _Cancelled(kept)
                    else:
                        result = Result(frame, rendered, job.settings)
        except CancelledError:
            wanted = self._wanted_key
            kept = frame if (frame is not None and wanted is not None
                             and wanted.path == job.key.path and wanted.stamp == job.key.stamp) else None
            frame = None
            result = _Cancelled(kept)
        except LoadError as exc:
            result = _Cancelled(None) if job.is_cancelled() else exc
        except MemoryError:
            result = _Cancelled(None) if job.is_cancelled() else LoadError("内存不足，无法显示这幅图像。")
        except Exception as exc:  # keep the viewer alive for any broken file
            result = _Cancelled(None) if job.is_cancelled() else LoadError(f"{type(exc).__name__}: {exc}")
        if not self._closed:
            try:
                self._finished.emit(job, result)
            except RuntimeError:
                pass  # window already destroyed

    def _on_finished(self, job: _Job, result) -> None:
        self._running = None
        self._running_future = None
        if self._closed:
            return
        if isinstance(result, _Cancelled):
            # Cancelled work is never marked as failed. If the loaded pixels match
            # the active show request, stage them so _pump() renders without re-reading.
            if result.frame is not None and self._show is not None:
                show_key = self._show[0]
                if self._matches_key(job.key, show_key, result.frame):
                    self._staged_frame = (canonical_key(job.key, result.frame), result.frame)
            self._pump()
            return
        if isinstance(result, Result):
            stored_key = self.cache.put(job.key, result, alias=job.key)
        else:
            stored_key = job.key
            self._failed.add(job.key)
        show = self._show
        if show is not None:
            key, settings, payload = show
            frame = result.frame if isinstance(result, Result) else None
            if self._matches_key(job.key, key, frame):
                if not isinstance(result, Result) or result.matches(settings):
                    self._show = None
                    self._wanted_key = None
                    if isinstance(result, Result):
                        self.cache.pinned = stored_key
                    self.shown.emit(payload, result)
                # else: settings changed meanwhile; _pump re-renders from the cached pixels
        self._pump()


def _quietly(function) -> None:
    try:
        function()
    except Exception:
        pass  # the real load reports any problem
