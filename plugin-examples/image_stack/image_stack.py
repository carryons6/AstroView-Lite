"""Image stacking: combine a run of frames of the sequence, taken in time order, into one image.

The panel shows where the frame on screen falls in the sequence sorted by
exposure time: how many frames come before it and after it. It takes N frames
from there (by default the frame shown and the N - 1 after it; or the N up to
it, or N around it, or any range), combines the displayed HDU and plane of
each, and opens the result in a new viewer window (PluginContext.open_window,
AstroView Lite 0.3.3). The panel then exports it as FITS under the name given.

Methods: mean (the sum divided by the number of frames, so values stay those
of one frame; NaN pixels are left out pixel by pixel), median, and the mean
after clipping values further than k standard deviations from the median
(cosmic rays, hot pixels, moving targets). Mean reads one frame at a time;
the other two read the frames in blocks of rows within a memory budget.
Frames are not aligned: the sequence must share one pointing.

Times follow moving_target's rules and settings when it is installed (its
``moving_target_model`` service): mid-exposure from DATE-AVG, DATE-OBS with
DATE-MOD, DATE-OBS + EXPTIME / 2 and so on. Without it, DATE-OBS. When a
frame has no time, the viewer's file order is used, and the panel says why.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Callable
import warnings

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QProgressDialog,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

LOG = logging.getLogger("astroview_lite.image_stack")
TITLE = "图像叠加"
VERSION = "1.0.4"
SETTINGS_KEY = "stack/v1"
PANEL_POS_KEY = "panel_pos"

MODES = (("forward", "从当前帧往后"), ("backward", "到当前帧为止往前"), ("centered", "以当前帧为中心"),
         ("custom", "自定义"))
METHODS = (("mean", "平均（总和 ÷ 帧数）"), ("median", "中值"), ("clipped", "σ 截断平均"))
METHOD_CODE = {"mean": "mean", "median": "median", "clipped": "sigma-clipped mean"}
CLIP_RANGE = (1.5, 10.0)
CLIP_ROUNDS = 5
GROSS = 5.0  # median absolute deviations (as σ) beyond which a value is left out of the spread estimate
MAX_COUNT = 100000
DEFAULTS = {"count": 50, "mode": "forward", "method": "mean", "clip": 3.0}
MEMORY_BUDGET = 512 * 2 ** 20  # working storage, excluding the full image and coverage map
# Limit the resident input and per-band results. Reduction scratch is separately tiled below.
OVERHEAD = {"median": 3, "clipped": 8}
TEMP_FOLDER = "AstroViewLite-stack"
TEMP_MAX_AGE = 86400.0  # s: stacks older than this left in the temporary folder are removed at start
SLOW_ORDER = 200  # files without a cached time before reading them shows progress
PROGRESS_EVERY = 20  # files read between progress updates (and checks for 停止)
DAY = 86400.0
MJD_EPOCH = datetime(1858, 11, 17)
EXPOSURE_KEYS = ("EXPTIME", "EXPOSURE")
# Cards of the first frame that no longer describe the stack: structure, checksums, scaling, and times.
DROPPED_KEYS = ("SIMPLE", "XTENSION", "BITPIX", "EXTEND", "PCOUNT", "GCOUNT", "BSCALE", "BZERO", "BLANK",
                "CHECKSUM", "DATASUM", "DATE-MOD", "TIME-OBS", "TIME-END", "UT", "UTSTART", "UTEND", "JD",
                "MJD-BEG", "MJD-END", "MJD-OBS", "MJD-AVG", "TIMESYS", "TIME-AVG", "TIME-BEG",
                "DATE-OBS", "DATE-AVG", "DATE-BEG", "DATE-END", "EXPTOTAL", *EXPOSURE_KEYS,
                "JD-OBS", "JD-AVG", "JD-BEG", "JD-END", "STACKSIG", "AVTYPE", "AVHDU", "AVPLANE", "ZIMAGE", "ZBITPIX", "ZCMPTYPE", "EXTNAME", "EXTVER", "INHERIT")
# WCS keywords of a third or later axis (a cube's planes), which the 2-D stack does not have.
AXIS_KEY = re.compile(r"(?:CTYPE|CRVAL|CRPIX|CDELT|CUNIT|CROTA|CNAME|CRDER|CSYER)([3-9]|\d\d+)"
                      r"|(?:PC|CD)(\d+)_(\d+)|(?:PV|PS)(\d+)_\d+")


def _third_axis(key: str) -> bool:
    match = AXIS_KEY.fullmatch(key)
    if match is None:
        return False
    return any(group is not None and int(group) >= 3 for group in match.groups())
UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def check_settings(values) -> dict:
    result = dict(DEFAULTS)
    if not isinstance(values, dict):
        return result
    count = values.get("count")
    if isinstance(count, int) and not isinstance(count, bool) and 2 <= count <= MAX_COUNT:
        result["count"] = count
    for key, choices in (("mode", MODES), ("method", METHODS)):
        if values.get(key) in {k for k, _ in choices}:
            result[key] = values[key]
    clip = values.get("clip")
    if isinstance(clip, (int, float)) and not isinstance(clip, bool) and CLIP_RANGE[0] <= clip <= CLIP_RANGE[1]:
        result["clip"] = float(clip)
    return result


def safe_name(text: str) -> str:
    """``text`` as a file name: characters Windows refuses replaced, no trailing dots or spaces."""
    return UNSAFE_NAME.sub("_", " ".join(str(text).split())).strip(" .")[:120]


def iso(seconds: float) -> str:
    return (MJD_EPOCH + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------- times

@dataclass(frozen=True)
class FrameTime:
    """When a frame was exposed: ``t`` in seconds (since MJD 0 when ``absolute``), or None with ``note``."""

    t: float | None = None
    absolute: bool = True
    source: str = ""
    note: str = ""
    exposure: float | None = None
    mid: bool = True  # False for a start or end not converted to mid-exposure
    start: float | None = None
    end: float | None = None

    stamp: tuple[int, int] | None = None
    kind: str = ""
    index_order: bool = False

    def interval(self):
        """Known (start, middle, end) only; an unknown duration is not a zero exposure."""
        start, end = self.start, self.end
        middle = self.t if self.mid else None
        if not self.mid and start is None and end is None:
            start = self.t  # DATE-OBS fallback without moving_target
        if self.exposure is not None:
            half = self.exposure / 2
            if middle is None:
                middle = start + half if start is not None else end - half
            if start is None:
                start = middle - half
            if end is None:
                end = middle + half
        return start, middle, end


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _image_headers(path: Path, hdu: int | None):
    """The image HDU's header and the primary header of ``path``."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(path, memmap=False, lazy_load_hdus=True, ignore_missing_simple=True) as hdul:
            primary = hdul[0].header.copy()
            if hdu is None:
                hdu = next((i for i, h in enumerate(hdul) if h.is_image and (h.header.get("NAXIS") or 0) >= 2), 0)
            image = primary if hdu == 0 else hdul[hdu].header.copy()
    return image, primary


def _card(headers, key):
    for header in headers:
        value = header.get(key)
        if value is not None and value != "":
            return value
    return None


def _kind(header):
    if header is None:
        return ""
    kind = str(header.get("AVTYPE", "")).strip().upper()
    return kind if kind == "DISPLAY" else ("STACK" if "STACKMTD" in header else kind)


def _excluded(kind, include_derived):
    return kind == "DISPLAY" or (not include_derived and kind in ("SCIENCE", "STACK"))


def _stamp(path):
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_size
    except OSError:
        return None


def date_obs_time(path: Path, hdu: int | None) -> FrameTime:
    """DATE-OBS with a time of day, for viewers without moving_target (the start of the exposure)."""
    try:
        headers = _image_headers(path, hdu)
    except Exception as exc:
        return FrameTime(note=f"无法读取头信息：{exc}")
    return replace(_standalone_time(headers), kind=_kind(headers[0]))


def _standalone_time(headers):
    from astroview_lite.plugin_api import utc_seconds
    exposure = next((e for e in (_number(_card(headers, k)) for k in EXPOSURE_KEYS)
                     if e is not None and e >= 0), None)
    text = _card(headers, "DATE-OBS")
    if not isinstance(text, str) or "T" not in text.upper():
        return FrameTime(note="头信息中没有带时刻的 DATE-OBS", exposure=exposure)
    try:
        moment = datetime.fromisoformat(text.strip().rstrip("Zz"))
    except ValueError:
        return FrameTime(note=f"DATE-OBS 无法解析：{text!r}", exposure=exposure)
    seconds = (moment.replace(tzinfo=None) - MJD_EPOCH).total_seconds()
    try:
        seconds = utc_seconds(seconds, str(_card(headers, "TIMESYS") or "").strip().upper())
    except ValueError as exc:
        return FrameTime(note=str(exc))
    meaning = str(_card(headers, "DATE-MOD") or "").strip().upper()
    if meaning in ("MID", "MIDDLE", "CENTRE", "CENTER"):
        return FrameTime(seconds, True, "DATE-OBS", exposure=exposure)
    if meaning in ("END", "STOP"):
        return FrameTime(seconds, True, "DATE-OBS", exposure=exposure, mid=False, end=seconds)
    end = _card(headers, "DATE-END")
    if exposure is None and isinstance(end, str) and "T" in end.upper():
        try:
            duration = (datetime.fromisoformat(end.strip().rstrip("Zz")) - moment).total_seconds()
            if duration >= 0:
                exposure = duration
        except (ValueError, TypeError):
            pass
    return FrameTime(seconds, True, "DATE-OBS", exposure=exposure, mid=False)


class TimeReader:
    """Exposure times of the sequence's files, cached per file version and per set of time rules."""

    def __init__(self, context):
        self.context = context
        self._cache: dict = {}
        self._rules_key = None
        self._headers = None  # moving_target's HeaderCache, while its rules are used

    def rules(self):
        """(moving_target's module, its settings) when it is installed, else (None, None)."""
        try:
            m = self.context.service("moving_target_model")
        except LookupError:
            return None, None
        try:
            settings = self.context.service("moving_target").settings
        except (LookupError, AttributeError):
            settings = m.DEFAULTS
        return m, settings

    def rules_text(self) -> str:
        m, settings = self.rules()
        if m is None:
            return "DATE-OBS（未安装移动目标插件）"
        mode = dict(m.TIME_MODES).get(settings["time_mode"], settings["time_mode"])
        return f"移动目标插件的“曝光时刻”设置：{mode}"

    def _key(self, m, settings):
        if m is None:
            return None
        return tuple(settings[k] for k in ("time_mode", "time_key", "time_meaning", "time_unit", "exposure_key"))

    def sync_rules(self):
        m, settings = self.rules()
        key = (m is not None, self._key(m, settings))
        if key != self._rules_key:
            self._cache.clear()
            self._rules_key = key
            self._headers = m.HeaderCache() if m is not None else None
        return m, settings

    def cached(self, path: Path, hdu) -> bool:
        self.sync_rules()
        return (path, hdu) in self._cache

    def time(self, path: Path, hdu: int | None) -> FrameTime:
        m, settings = self.sync_rules()
        stamp = _stamp(path)
        if stamp is None:
            return FrameTime(note="文件不存在")
        entry = self._cache.get((path, hdu))
        if entry is not None and entry[0] == stamp:
            return entry[1]
        cards = self._headers.cards(path, hdu) if m is not None else None
        if m is None:
            found = date_obs_time(path, hdu)
        else:
            # Equal spacing controls ordering only. Still aggregate reliable automatic exposure dates.
            given = m.frame_time(cards, settings)
            exposure = getattr(given, "exposure", None)
            if not hasattr(given, "exposure") and cards is not None:  # moving_target before 1.5.3
                custom = settings["time_mode"] == "key" and settings["time_meaning"] != "mid"
                keys = (settings["exposure_key"],) if custom else EXPOSURE_KEYS
                exposure = next((e for e in (_number(cards.get(k)) for k in keys if k)
                                 if e is not None and e >= 0), None)
            found = FrameTime(given.t, given.absolute, given.source, given.note, exposure, given.mid,
                              getattr(given, "start", None), getattr(given, "end", None),
                              index_order=settings["time_mode"] == "index")
        found = replace(found, stamp=stamp, kind=_kind(cards.image) if cards is not None else found.kind)
        self._cache[(path, hdu)] = (stamp, found)
        return found


@dataclass(frozen=True)
class Ordering:
    """The sequence in the order frames are stacked: by time, or the viewer's file order when a time is missing."""

    paths: tuple[Path, ...]
    times: dict
    by_time: bool
    note: str = ""

    def index(self, path: Path | None) -> int:
        try:
            return self.paths.index(path)
        except ValueError:
            return -1


def order_frames(paths, time_of: Callable[[Path], FrameTime]) -> Ordering:
    """Sort ``paths`` by exposure time (ties keep the file order); file order when any time is missing."""
    paths = tuple(paths)
    times = {p: time_of(p) for p in paths}
    if any(times[p].index_order for p in paths):
        return Ordering(paths, times, False, "按文件序号排列，叠加头仅汇总可确定的曝光信息")
    missing = [p for p in paths if times[p].t is None]
    if missing:
        more = f" 等 {len(missing)} 帧" if len(missing) > 1 else ""
        note = f"{missing[0].name}{more}没有曝光时刻（{times[missing[0]].note}），按文件顺序排列"
        return Ordering(paths, times, False, note)
    if len({times[p].absolute for p in paths}) > 1:
        return Ordering(paths, times, False, "部分帧的时刻只有相对秒数，无法与日期比较，按文件顺序排列")
    place = {p: i for i, p in enumerate(paths)}
    ordered = tuple(sorted(paths, key=lambda p: (times[p].t, place[p])))
    return Ordering(ordered, times, True)


def frame_range(mode: str, count: int, current: int, total: int, first: int | None = None) -> tuple[int, int, str]:
    """0-based (first, last) of the frames to stack, and why fewer than ``count`` fit.

    forward: the frame shown and the ones after it; backward: the ones up to
    it; centered: around it, shifted to stay inside the sequence; custom:
    from ``first`` on.
    """
    count = max(1, count)
    if total <= 0:
        return 0, -1, "没有可叠加的帧"
    current = min(max(current, 0), total - 1)
    note = ""
    if mode == "backward":
        start, stop = current - count + 1, current
        if start < 0:
            note = f"当前帧之前只有 {current} 帧，只能叠加 {current + 1} 帧"
    elif mode == "centered":
        start = current - (count - 1) // 2
        start = max(0, min(start, total - count))
        stop = start + count - 1
    elif mode == "custom":
        start = min(max(first if first is not None else current, 0), total - 1)
        stop = start + count - 1
        if stop > total - 1:
            note = f"第 {start + 1} 帧之后只有 {total - 1 - start} 帧，只能叠加 {total - start} 帧"
    else:
        start, stop = current, current + count - 1
        if stop > total - 1:
            note = f"当前帧之后只有 {total - 1 - current} 帧，只能叠加 {total - current} 帧"
    start, stop = max(0, start), min(total - 1, stop)
    if stop - start + 1 < count and not note:
        note = f"序列只有 {total} 帧"
    return start, stop, note


# ------------------------------------------------------------------ stacking

class Stopped(Exception):
    """The user stopped stacking."""


@dataclass
class StackResult:
    data: np.ndarray  # float32
    method: str
    clip: float | None
    used: list  # paths stacked, in order
    skipped: list  # (path, reason)
    hdu: int | None
    plane: int
    seconds: float
    header: object = None  # astropy Header of the result
    name: str = ""
    temp_path: Path | None = None
    coverage: tuple[int, int] = (0, 0)  # fewest and most frames that went into a pixel
    nan_pixels: int = 0
    source_headers: tuple | None = None
    source_stamps: dict | None = None


def _hdu_index(hdul, hdu: int | None) -> int:
    if hdu is not None:
        return hdu
    return next(i for i, h in enumerate(hdul) if h.is_image and (h.header.get("NAXIS") or 0) >= 2)


def _plane_index(shape: tuple, plane: int) -> tuple:
    """Leading indices of 2-D plane ``plane`` of an array of ``shape`` (planes counted as the viewer does)."""
    leading = shape[:-2]
    count = math.prod(leading)
    if not 0 <= plane < count:
        raise ValueError(f"缺少第 {plane + 1} 个平面（共 {count} 个）")
    return tuple(int(i) for i in np.unravel_index(plane, leading)) if leading else ()


def frame_shape(path: Path, hdu: int | None, plane: int = 0, *, include_derived=False) -> tuple[int, int]:
    """(rows, columns) of the image of ``path`` without reading its pixels."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(path, memmap=False, lazy_load_hdus=True, ignore_missing_simple=True) as hdul:
            image = hdul[_hdu_index(hdul, hdu)]
            if _excluded(_kind(image.header), include_derived):
                raise ValueError("排除显示图、导出副本或已有叠加结果")
            shape = image.shape
    if len(shape) < 2:
        raise ValueError("该 HDU 没有图像")
    _plane_index(shape, plane)
    return int(shape[-2]), int(shape[-1])


def read_rows(path: Path, hdu: int | None, plane: int, rows: slice | None = None) -> np.ndarray:
    """Rows of the displayed plane of ``path`` as float64 (all rows by default), scaled as FITS says."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            image = hdul[_hdu_index(hdul, hdu)]
            shape = image.shape
            if len(shape) < 2:
                raise ValueError("该 HDU 没有图像")
            index = _plane_index(shape, plane) + (rows if rows is not None else slice(None), slice(None))
            return np.asarray(image.section[index], dtype=np.float64)


def _pixel_tiles(block, budget):
    """Independent pixel columns, keeping all samples for a pixel together.

    Reserve at least half the working budget for the float32 input band and its reduced planes.
    Within the remainder allow 96 bytes/sample for float64 arrays, masks and nanmedian's sort
    buffers, plus 256 bytes/output pixel for moments, centres and counts (important for few frames).
    """
    n = len(block)
    pixels = block.reshape(n, -1)
    scratch = min(64 * 2**20, budget // 2)
    width = max(1, scratch // (96 * n + 256))
    for start in range(0, pixels.shape[1], width):
        part = slice(start, start + width)
        yield part, pixels[:, part]


def _median_into(block, result, count, budget):
    values, counts = result.reshape(-1), count.reshape(-1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for part, tile in _pixel_tiles(block, budget):
            finite = np.isfinite(tile)
            counts[part] = finite.sum(axis=0)
            tile[~finite] = np.nan  # private input band, no later readers
            values[part] = np.nanmedian(tile, axis=0, overwrite_input=True)


def clipped_mean(block: np.ndarray, sigma: float, rounds: int = CLIP_ROUNDS, *, budget: int = MEMORY_BUDGET):
    """Reduce a row band without promoting the whole band to float64 at once."""
    shape = block.shape[1:]
    result = np.empty(math.prod(shape), dtype=np.float64)
    count = np.empty(result.size, dtype=np.int32)
    for part, tile in _pixel_tiles(block, budget):
        result[part], count[part] = _clip_tile(tile, sigma, rounds)
    return result.reshape(shape), count.reshape(shape)


def _clip_tile(block, sigma, rounds):
    """Per-pixel mean along axis 0 after leaving out values more than ``sigma`` standard deviations from the
    centre (first the median, then the mean of the values kept, up to ``rounds`` times); also how many values
    each pixel kept.

    The standard deviation is estimated once per pixel: values beyond GROSS
    median absolute deviations (× 1.4826) are set aside, and the standard
    deviation of the rest is the spread. The outliers cannot inflate it (with
    the plain standard deviation one cosmic ray among a few frames raises the
    threshold above itself), it is as precise as the standard deviation for
    honest noise (the median absolute deviation alone is noisy and low for
    few frames and clips honest values), and it is not re-estimated from the
    values kept, which would clip ever more of them.
    """
    block = np.asarray(block, dtype=np.float64)
    finite = np.isfinite(block)
    complete = bool(finite.all())  # NaN-aware medians are several times slower; use them only when needed
    median = np.median if complete else np.nanmedian

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        values = block if complete else np.where(finite, block, np.nan)
        centre = median(values, axis=0)
        shift = np.where(np.isfinite(centre), centre, 0.0)
        shifted = block - shift

        def moments(mask):
            count = mask.sum(axis=0)
            total = np.where(mask, shifted, 0.0).sum(axis=0)
            squares = np.where(mask, shifted * shifted, 0.0).sum(axis=0)
            return count, total, squares

        deviation = np.abs(values - centre)
        mad = 1.4826 * median(deviation, axis=0)
        count, total, squares = moments(finite)
        plain = np.sqrt(np.maximum(squares - total * total / np.maximum(count, 1), 0) / np.maximum(count - 1, 1))
        mad = np.where(mad > 0, mad, plain)
        count, total, squares = moments(finite & (deviation <= GROSS * mad))
        spread = np.sqrt(np.maximum(squares - total * total / np.maximum(count, 1), 0) / np.maximum(count - 1, 1))
        spread = np.where((count > 1) & (spread > 0), spread, mad)
        keep = finite
        for iteration in range(rounds):
            new = finite & (np.abs(block - centre) <= sigma * spread)
            # The first pass is about the median, the next about the mean. Even if nothing
            # was clipped initially, compare like centres before declaring convergence.
            if iteration and np.array_equal(new, keep):
                break
            keep = new
            count, total, _ = moments(keep)
            centre = np.where(count > 0, shift + total / np.maximum(count, 1), centre)
        count, total, _ = moments(keep)
        return np.where(count > 0, shift + total / np.maximum(count, 1), np.nan), count


def _require_frames(used, skipped) -> None:
    if len(used) < 2:
        raise ValueError(f"只有 {len(used)} 帧可以叠加" + (f"（{skipped[0][1]}）" if skipped else ""))


def stack_frames(paths, hdu: int | None, plane: int, method: str = "mean", clip: float = 3.0,
                 progress: Callable[[int, int, str], bool] | None = None,
                 budget: int = MEMORY_BUDGET, *, include_derived=False, expected=None) -> StackResult:
    """Combine the displayed plane of ``paths`` pixel by pixel.

    The first readable frame sets the size; frames of another size, or that
    cannot be read, are skipped and listed. ``progress(done, total, text)``
    returning False stops with :class:`Stopped`.
    """
    started = time.perf_counter()
    paths = list(paths)
    skipped, used = [], []
    shape = None
    stamps = {p: _stamp(p) for p in paths}

    def check(path):
        planned = getattr((expected or {}).get(path), "stamp", None)
        if (planned is not None and planned != stamps[path]) or _stamp(path) != stamps[path]:
            raise ValueError(f"{path.name} 在选帧或叠加期间发生变化，请重新叠加")

    for path in paths:
        check(path)
        try:
            size = frame_shape(path, hdu, plane, include_derived=include_derived)
        except Exception as exc:
            skipped.append((path, f"无法读取：{exc}"))
            continue
        if shape is None:
            shape = size
        if size != shape:
            skipped.append((path, f"尺寸 {size[1]}×{size[0]} 与 {shape[1]}×{shape[0]} 不同"))
            continue
        used.append(path)
    _require_frames(used, skipped)
    rows, columns = shape

    def report(done, total, text):
        if progress is not None and progress(done, total, text) is False:
            raise Stopped()

    if method == "mean":
        total = np.zeros(shape, dtype=np.float64)
        count = np.zeros(shape, dtype=np.int32)
        readable = []
        for i, path in enumerate(used):
            report(i, len(used), path.name)
            check(path)
            try:
                data = read_rows(path, hdu, plane)
            except Exception as exc:
                skipped.append((path, f"无法读取：{exc}"))
                continue
            finally:
                check(path)
            finite = np.isfinite(data)
            total += np.where(finite, data, 0.0)
            count += finite
            readable.append(path)
        used = readable
        _require_frames(used, skipped)
        with np.errstate(invalid="ignore", divide="ignore"):
            result = np.where(count > 0, total / np.maximum(count, 1), np.nan)
    else:
        per_row = len(used) * columns * 4 * OVERHEAD[method]
        if per_row > MEMORY_BUDGET:
            raise ValueError("单行叠加已超过工作内存预算，请减少帧数或改用平均")
        step = max(1, min(rows, budget // max(per_row, 1)))
        bands = (rows + step - 1) // step
        result = np.empty(shape, dtype=np.float64)
        count = np.zeros(shape, dtype=np.int32)
        start = 0
        while start < rows:
            stop = min(rows, start + step)
            block = np.empty((len(used), stop - start, columns), dtype=np.float32)
            failed = {}
            for i, path in enumerate(used):
                report(start // step * len(used) + i, bands * len(used),
                       f"{path.name}（第 {start + 1}–{stop} 行）" if bands > 1 else path.name)
                check(path)
                try:
                    block[i] = read_rows(path, hdu, plane, slice(start, stop))
                except Exception as exc:
                    failed[path] = f"无法读取：{exc}"
                finally:
                    check(path)
            if failed:
                # Previously computed rows may include these frames. Recompute with the surviving inputs.
                del block
                skipped.extend(failed.items())
                used = [path for path in used if path not in failed]
                _require_frames(used, skipped)
                start = 0
                continue
            if method == "median":
                _median_into(block, result[start:stop], count[start:stop], budget)
            else:
                result[start:stop], count[start:stop] = clipped_mean(block, clip, budget=budget)
            del block  # release before allocating the next band
            start = stop
    report(1, 1, "")
    try:
        headers = _image_headers(used[0], hdu)
    except Exception as exc:
        raise ValueError(f"无法读取叠加首帧头信息：{exc}") from exc
    for path in used:
        check(path)
    data = result.astype(np.float32)
    return StackResult(data, method, clip if method == "clipped" else None, used, skipped, hdu, plane,
                       time.perf_counter() - started, coverage=(int(count.min()), int(count.max())),
                       nan_pixels=int(np.count_nonzero(~np.isfinite(data))), source_headers=headers,
                       source_stamps={path: stamps[path] for path in used})


def stack_header(result: StackResult, times: dict):
    """The first frame's header, describing the stack: frame count, method, times, exposure and history."""
    from astropy.io import fits
    first = result.used[0]
    try:
        image, primary = result.source_headers or _image_headers(first, result.hdu)
    except Exception:
        image, primary = fits.Header(), fits.Header()
    header = image.copy()
    if image is not primary:
        for card in primary.cards:  # observatories often keep the dates in the primary header
            if card.keyword and card.keyword not in header and card.keyword not in ("COMMENT", "HISTORY", ""):
                header.append(card)
    for key in DROPPED_KEYS:
        header.remove(key, ignore_missing=True, remove_all=True)
    for key in [k for k in header if k == "NAXIS" or re.fullmatch(r"NAXIS\d+", k) or _third_axis(k)]:
        header.remove(key, ignore_missing=True, remove_all=True)
    if (_number(header.get("WCSAXES")) or 0) > 2:
        header["WCSAXES"] = 2
    n = len(result.used)
    header["NCOMBINE"] = (n, "number of frames stacked")
    header["STACKMTD"] = (METHOD_CODE[result.method], "how the frames were combined")
    if result.clip is not None:
        header["STACKSIG"] = (result.clip, "clipping threshold [sigma]")
    frames = [times.get(p) for p in result.used]
    if result.source_stamps:
        for path, f in zip(result.used, frames):
            if getattr(f, "stamp", None) is not None and f.stamp != result.source_stamps[path]:
                raise ValueError(f"{path.name} 的时刻与叠加像素来自不同版本")
    if all(f is not None and f.t is not None and f.absolute for f in frames):
        header["TIMESYS"] = "UTC"
        starts, mids, ends = zip(*(f.interval() for f in frames))
        if None not in starts:
            begin = min(starts)
            header["DATE-OBS"] = (iso(begin), "start of the first exposure stacked")
            header["DATE-BEG"] = (iso(begin), "start of the first exposure stacked")
            header["MJD-OBS"] = (begin / DAY, "start of the first exposure stacked")
        if None not in ends:
            header["DATE-END"] = (iso(max(ends)), "end of the last exposure stacked")
        if None not in mids:
            average = float(np.mean(mids))
            header["DATE-AVG"] = (iso(average), "mean mid-exposure of the frames stacked")
            header["MJD-AVG"] = (average / DAY, "mean mid-exposure of the frames stacked")
        exposures = [f.exposure for f in frames]
        if None not in exposures:
            header["EXPTIME"] = (float(np.mean(exposures)), "mean exposure of the frames [s]")
            if "EXPOSURE" in image or "EXPOSURE" in primary:
                header["EXPOSURE"] = header["EXPTIME"]
            header["EXPTOTAL"] = (float(np.sum(exposures)), "total exposure of the frames stacked [s]")
    else:
        header.add_history("Frame times unknown or relative. No aggregate dates written.")
    header.add_history(f"Stacked {n} frames ({METHOD_CODE[result.method]}) with AstroView Lite image_stack {VERSION}"
                       f" on {datetime.now():%Y-%m-%d %H:%M:%S}")
    source_hdu = "first image HDU" if result.hdu is None else f"HDU {result.hdu}"
    header.add_history(f"{source_hdu}, plane {result.plane + 1} of each frame")
    # FITS commentary cards accept printable ASCII. Preserve Unicode names and
    # diagnostic text as reversible escapes, including across long HISTORY cards.
    for path in result.used:
        header.add_history("frame " + json.dumps(path.name, ensure_ascii=True)[1:-1])
    for path, reason in result.skipped:
        text = f"skipped {path.name}: {reason}"
        header.add_history(json.dumps(text, ensure_ascii=True)[1:-1])
    return header


def write_fits(path: Path, data: np.ndarray, header) -> None:
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fits.PrimaryHDU(data, header).writeto(path, overwrite=True, output_verify="silentfix")


def temp_folder() -> Path:
    folder = Path(tempfile.gettempdir()) / TEMP_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def clean_temp(now: float | None = None) -> int:
    """Remove stacks older than a day from the temporary folder; another window may still show newer ones."""
    folder = Path(tempfile.gettempdir()) / TEMP_FOLDER
    removed = 0
    now = time.time() if now is None else now
    for path in folder.glob("*.fits") if folder.is_dir() else ():
        try:
            if now - path.stat().st_mtime > TEMP_MAX_AGE:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


# ------------------------------------------------------------------ the tool

class StackTool:
    """The stacking panel of one window, its settings and the last result."""

    def __init__(self, context):
        self.context = context
        self.settings = self._read_settings()
        self.times = TimeReader(context)
        self.include_derived = False
        self.result: StackResult | None = None
        self.panel: StackPanel | None = None
        self.reading_stopped = False  # the user stopped reading times; file order until the panel is opened again
        self._stacking = False
        self._tracker = None
        self.opener = context.open_window  # replaceable in tests
        self.action = context.add_action("图像叠加…", self.open_panel, shortcut="A", name="panel",
                                         tip="按时间顺序叠加当前帧前后的多帧，在新窗口查看并导出 FITS")
        context.on_frame_changed(self._changed)
        if callable(getattr(context, "on_files_changed", None)):
            context.on_files_changed(self._changed)
        if callable(getattr(context, "on_plugins_changed", None)):
            context.on_plugins_changed(self._bind_tracker)
        clean_temp()

    def _bind_tracker(self):
        """The optional time service may load after this plugin or while the panel is open."""
        try:
            tracker = self.context.service("moving_target")
        except LookupError:
            tracker = None
        if tracker is self._tracker:
            return
        if hasattr(self._tracker, "time_rules_changed"):
            self._tracker.time_rules_changed.disconnect(self._changed)
        self._tracker = tracker
        if hasattr(tracker, "time_rules_changed"):
            tracker.time_rules_changed.connect(self._changed)
        self._changed()

    # ------------------------------------------------------------ settings
    def _read_settings(self) -> dict:
        raw = self.context.setting(SETTINGS_KEY)
        try:
            stored = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            stored = {}
        return check_settings(stored)

    def update_settings(self, changes: dict) -> None:
        updated = check_settings({**self.settings, **changes})
        if updated != self.settings:
            self.settings = updated
            self.context.set_setting(SETTINGS_KEY, json.dumps(updated))

    # ------------------------------------------------------------ sequence
    def frame(self):
        frame = self.context.frame()
        return frame if frame is not None and frame.is_fits and frame.data is not None else None

    def ordering(self) -> Ordering:
        """The sequence in stacking order.

        Reading many headers for the first time (a cold disk takes several ms
        a file) shows progress and can be stopped: the file order is used
        until the panel is opened again, which reads on from where it stopped.
        """
        frame = self.frame()
        hdu = frame.hdu if frame is not None else None
        paths = self.context.files().paths
        self.times.sync_rules()
        uncached = [p for p in paths if not self.times.cached(p, hdu)]
        if uncached and self.reading_stopped:
            return self._unread(paths)
        progress = None
        if len(uncached) > SLOW_ORDER:
            progress = QProgressDialog(f"正在读取 {len(uncached)} 帧的曝光时刻…", "停止", 0, len(uncached),
                                       self.context.dialog_parent())
            progress.setWindowTitle(TITLE)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setMinimumDuration(300)
        read = 0

        def time_of(path):
            nonlocal read
            if progress is not None and not self.times.cached(path, hdu):
                read += 1
                if read % PROGRESS_EVERY == 0:
                    progress.setValue(read)
                    QApplication.processEvents()
                    if progress.wasCanceled():
                        raise Stopped()
            return self.times.time(path, hdu)
        try:
            times = {p: time_of(p) for p in paths}
            kept = [p for p in paths if not _excluded(times[p].kind, self.include_derived)]
            order = order_frames(kept, times.__getitem__)
            count = len(paths) - len(kept)
            if count:
                note = f"已排除 {count} 帧显示图、导出副本或叠加结果"
                order = replace(order, note="。".join(filter(None, [order.note, note])))
            return order
        except Stopped:
            self.reading_stopped = True
            return self._unread(paths)
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()

    def _unread(self, paths) -> Ordering:
        times = {p: FrameTime(note="未读取") for p in paths}
        return Ordering(tuple(paths), times, False, "已停止读取曝光时刻，按文件顺序排列；再次打开面板时接着读取")

    def plan(self, ordering: Ordering | None = None, first: int | None = None):
        """(ordering, index of the frame shown, first, last, note) for the current settings."""
        ordering = ordering or self.ordering()
        frame = self.frame()
        current = ordering.index(frame.path) if frame is not None else -1
        if current < 0:
            return ordering, current, 0, -1, "当前图像不在文件列表中" if frame is not None else "没有显示 FITS 图像"
        start, stop, note = frame_range(self.settings["mode"], self.settings["count"], current, len(ordering.paths),
                                        first)
        return ordering, current, start, stop, note

    def default_name(self, paths) -> str:
        paths = list(paths)
        return safe_name(f"stack_{paths[0].stem}_{len(paths)}") if paths else "stack"

    # ------------------------------------------------------------ stacking
    def stack(self, paths, name: str = "", *, times: dict | None = None) -> StackResult | None:
        """Stack ``paths`` (in order) with the current settings and open the result in a new window."""
        if self._stacking:
            return None
        frame = self.frame()
        if frame is None:
            self.context.toast("图像叠加只适用于 FITS 图像")
            return None
        paths = list(paths)
        if len(paths) < 2:
            self.context.toast("至少需要 2 帧")
            return None
        # A modal progress callback processes events. Keep the time rules that picked these pixels,
        # even if another panel changes rules during the read. FrameTime values are immutable.
        ordering_times = ({p: self.times.time(p, frame.hdu) for p in paths} if times is None
                          else {p: times[p] for p in paths})
        self._stacking = True
        if self.panel is not None:
            self.panel.stack_button.setEnabled(False)
        progress = QProgressDialog("正在叠加…", "停止", 0, 100, self.context.dialog_parent())
        progress.setWindowTitle(TITLE)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(300)

        def report(done, total, text):
            progress.setMaximum(max(total, 1))
            progress.setValue(min(done, total))
            if text:
                progress.setLabelText(f"正在叠加 {text}")
            QApplication.processEvents()
            return not progress.wasCanceled()
        try:
            try:
                result = stack_frames(paths, frame.hdu, frame.plane, self.settings["method"], self.settings["clip"],
                                      report, expected=ordering_times, include_derived=self.include_derived)
                result.header = stack_header(result, ordering_times)
            except Stopped:
                self.context.toast("已停止叠加")
                return None
            except (ValueError, MemoryError) as exc:
                self.context.toast(f"无法叠加：{exc}")
                return None
            finally:
                progress.close()
                progress.deleteLater()
            result.name = safe_name(name) or self.default_name(result.used)
            self.result = result
            self._open(result)
            return result
        finally:
            self._stacking = False
            if self.panel is not None:
                self.panel._show_range()

    def _open(self, result: StackResult) -> None:
        folder = temp_folder()
        path = folder / f"{result.name}.fits"
        n = 2
        while path.exists():
            path = folder / f"{result.name}-{n}.fits"
            n += 1
        try:
            write_fits(path, result.data, result.header)
        except OSError as exc:
            self.context.toast(f"无法写入临时文件：{exc}")
            return
        result.temp_path = path
        if self.opener(path):
            self.context.toast(f"叠加了 {len(result.used)} 帧，正在新窗口中打开")
        else:
            self.context.toast(f"无法打开新窗口；叠加结果在 {path}")

    def export(self, name: str = "") -> Path | None:
        """Save the last stack as FITS, suggesting ``name`` in the folder of its frames."""
        result = self.result
        if result is None:
            self.context.toast("还没有叠加结果")
            return None
        name = safe_name(name) or result.name
        suggested = result.used[0].parent / f"{name}.fits"
        target = self.context.ask_save_path("导出叠加图像", suggested, "FITS 文件 (*.fits *.fit *.fts)")
        if target is None:
            return None
        from astroview_lite.plugin_api import atomic_output
        appended = target.suffix.lower() not in (".fits", ".fit", ".fts")
        if appended:
            target = target.with_name(target.name + ".fits")
        try:
            inputs = [*result.used, *(p for p, _ in result.skipped)]
            with atomic_output(target, protected=inputs, appended=appended) as temp:
                write_fits(temp, result.data, result.header)
        except (OSError, ValueError) as exc:
            self.context.toast(f"无法写入 {target.name}：{exc}")
            return None
        result.name = target.stem
        self.context.toast(f"已导出 {target.name}")
        return target

    # --------------------------------------------------------------- panel
    def open_panel(self) -> None:
        self.reading_stopped = False
        self._bind_tracker()
        if self.panel is None:
            self.panel = StackPanel(self, self.context.dialog_parent())
        self.panel.refresh()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    def _changed(self) -> None:
        if self.panel is not None and self.panel.isVisible():
            self.panel.refresh()


# ------------------------------------------------------------------- panel

def _clock(frame_time: FrameTime | None) -> str:
    if frame_time is None or frame_time.t is None:
        return "—"
    if not frame_time.absolute:
        return f"{frame_time.t:.3f} s"
    return (MJD_EPOCH + timedelta(seconds=frame_time.t)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _span(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.3f} s" if seconds < 10 else f"{seconds:.1f} s"
    if seconds < 7200:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.2f} h"


class StackPanel(QDialog):
    """Non-modal panel: where the frame shown is in time, which frames to stack, how, and the export."""

    def __init__(self, tool: StackTool, parent: QWidget | None = None):
        super().__init__(parent)
        self.tool = tool
        self._syncing = False
        self._name_edited = False
        self.ordering: Ordering | None = None
        self._shown = None
        self.current = -1
        self.selection: list = []
        self._note = ""
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.resize(560, 420)
        root = QVBoxLayout(self)

        self.where_label = QLabel(self)
        self.where_label.setWordWrap(True)
        self.where_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.where_label)

        form = QFormLayout()
        self.count_spin = QSpinBox(self)
        self.count_spin.setRange(2, MAX_COUNT)
        self.count_spin.setSuffix(" 帧")
        self.mode_combo = QComboBox(self)
        for key, label in MODES:
            self.mode_combo.addItem(label, key)
        count_row = QHBoxLayout()
        count_row.addWidget(self.count_spin)
        count_row.addWidget(self.mode_combo, 1)
        form.addRow("叠加", count_row)
        self.derived = QCheckBox("允许导出的原始像素副本和已有叠加结果", self)
        self.derived.setToolTip("可能重复计算同一次曝光。始终排除 8 位显示图。")
        self.derived.setChecked(tool.include_derived)
        self.derived.toggled.connect(self._derived_changed)
        form.addRow(self.derived)
        self.first_spin = QSpinBox(self)
        self.last_spin = QSpinBox(self)
        for spin in (self.first_spin, self.last_spin):
            spin.setRange(1, 1)
            spin.setPrefix("第 ")
            spin.setSuffix(" 帧")
        range_row = QHBoxLayout()
        range_row.addWidget(self.first_spin)
        range_row.addWidget(QLabel("至", self))
        range_row.addWidget(self.last_spin)
        range_row.addStretch(1)
        form.addRow("范围", range_row)
        self.range_label = QLabel(self)
        self.range_label.setWordWrap(True)
        form.addRow(self.range_label)
        self.method_combo = QComboBox(self)
        for key, label in METHODS:
            self.method_combo.addItem(label, key)
        self.method_combo.setItemData(1, "每个像素取各帧的中值：去掉宇宙线、热像素和移动目标，噪声比平均大约 25%",
                                      Qt.ItemDataRole.ToolTipRole)
        self.method_combo.setItemData(2, "每个像素先去掉离中值超过 k 倍标准差的值（标准差由中位绝对偏差估计，"
                                         "反复 5 轮），再取平均：去掉宇宙线等少数异常值，噪声接近平均",
                                      Qt.ItemDataRole.ToolTipRole)
        self.clip_spin = QDoubleSpinBox(self)
        self.clip_spin.setRange(*CLIP_RANGE)
        self.clip_spin.setSingleStep(0.5)
        self.clip_spin.setDecimals(1)
        self.clip_spin.setSuffix(" σ")
        method_row = QHBoxLayout()
        method_row.addWidget(self.method_combo, 1)
        method_row.addWidget(self.clip_spin)
        form.addRow("方法", method_row)
        self.name_edit = QLineEdit(self)
        self.name_edit.setMaxLength(120)
        self.name_edit.setToolTip("新窗口中的文件名，也是导出时建议的文件名（不含 .fits）")
        form.addRow("名称", self.name_edit)
        root.addLayout(form)

        self.result_label = QLabel(self)
        self.result_label.setWordWrap(True)
        self.result_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.result_label, 1)

        buttons = QHBoxLayout()
        self.stack_button = QPushButton("叠加", self)
        self.stack_button.setDefault(True)
        self.export_button = QPushButton("导出 FITS…", self)
        self.close_button = QPushButton("关闭", self)
        buttons.addWidget(self.stack_button)
        buttons.addWidget(self.export_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

        self.count_spin.valueChanged.connect(self._count_changed)
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        self.first_spin.valueChanged.connect(self._range_edited)
        self.last_spin.valueChanged.connect(self._range_edited)
        self.method_combo.currentIndexChanged.connect(self._method_changed)
        self.clip_spin.valueChanged.connect(self._method_changed)
        self.name_edit.textEdited.connect(self._name_typed)
        self.stack_button.clicked.connect(self.stack)
        self.export_button.clicked.connect(self.export)
        self.close_button.clicked.connect(self.close)
        self._restore_position()

    # ----------------------------------------------------------- refresh
    @staticmethod
    def _frame_key(frame):
        return (frame.path, frame.hdu, frame.plane, getattr(frame, "file_stamp", None)) if frame else None

    def refresh(self, ordering: Ordering | None = None) -> None:
        """Read the sequence again and lay out the range for the frame shown."""
        tool = self.tool
        self.ordering = ordering or tool.ordering()
        ordering = self.ordering
        frame = tool.frame()
        self._shown = self._frame_key(frame)
        total = len(ordering.paths)
        self.current = ordering.index(frame.path) if frame is not None else -1
        if frame is None:
            where = "没有显示 FITS 图像：打开一个 FITS 序列后再叠加。"
        elif self.current < 0:
            where = "当前图像不在可叠加的文件列表中。" + ordering.note
        else:
            order = "按曝光时刻排序" if ordering.by_time else "按文件顺序"
            where = (f"当前帧 {frame.path.name}：{order}第 {self.current + 1} / {total} 帧，"
                     f"之前 {self.current} 帧，之后 {total - 1 - self.current} 帧。")
            if ordering.note:
                where += f"\n{ordering.note}"
            else:
                where += f"\n时刻：{tool.times.rules_text()}"
            if frame.hdu or frame.plane:
                where += f"\n各帧都取 HDU {frame.hdu}、第 {frame.plane + 1} 个平面"
        self.where_label.setText(where)
        self._syncing = True
        try:
            settings = tool.settings
            self.count_spin.setValue(settings["count"])
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(settings["mode"])))
            self.method_combo.setCurrentIndex(max(0, self.method_combo.findData(settings["method"])))
            self.clip_spin.setValue(settings["clip"])
            self.clip_spin.setEnabled(settings["method"] == "clipped")
            for spin in (self.first_spin, self.last_spin):
                spin.setRange(1, max(total, 1))
            self._lay_out()  # a custom range keeps its first frame; the others follow the frame shown
        finally:
            self._syncing = False
        self._show_range()
        self._show_result()

    def _lay_out(self, first: int | None = None) -> None:
        """Put the range for the mode and count into the spin boxes."""
        total = len(self.ordering.paths) if self.ordering else 0
        if self.current < 0 or total == 0:
            self.selection, self._note = [], ""
            return
        settings = self.tool.settings
        start, stop, self._note = frame_range(settings["mode"], settings["count"], self.current, total,
                                              first if first is not None else self.first_spin.value() - 1)
        self.first_spin.setValue(start + 1)
        self.last_spin.setValue(stop + 1)
        self.selection = list(self.ordering.paths[start:stop + 1])

    def _show_range(self) -> None:
        paths = self.selection
        ready = self.current >= 0 and len(paths) >= 2
        self.stack_button.setEnabled(ready and not self.tool._stacking)
        if not paths:
            self.range_label.setText("")
            return
        times = self.ordering.times
        first, last = times.get(paths[0]), times.get(paths[-1])
        text = f"将叠加第 {self.first_spin.value()}–{self.last_spin.value()} 帧，共 {len(paths)} 帧"
        if self.ordering.by_time and first is not None and first.t is not None:
            text += f"：{_clock(first)} 至 {_clock(last)}（跨 {_span(last.t - first.t)}）"
        derived = sum(times[p].kind in ("SCIENCE", "STACK") for p in paths)
        known = [(times[p].t, times[p].absolute) for p in paths if times[p].t is not None]
        duplicates = len(known) - len(set(known))
        if derived:
            text += f"\n含 {derived} 帧导出副本或叠加结果，请核对是否重复计入曝光"
        if duplicates:
            text += f"\n有 {duplicates} 帧的时刻与其他帧相同"
        if self._note:
            text += f"\n{self._note}"
        if len(paths) < 2:
            text += "\n至少需要 2 帧"
        self.range_label.setText(text)
        self.range_label.setStyleSheet("color: #e0a040;" if self._note or derived or duplicates or len(paths) < 2 else "")
        if not self._name_edited:
            self.name_edit.setText(self.tool.default_name(paths))

    def _show_result(self) -> None:
        result = self.tool.result
        self.export_button.setEnabled(result is not None)
        if result is None:
            self.result_label.setText("")
            return
        rows, columns = result.data.shape
        method = dict(METHODS)[result.method].split("（")[0]
        clip = f"（{result.clip:g}σ）" if result.clip is not None else ""
        text = (f"上次叠加：{len(result.used)} 帧，{method}{clip}，{columns}×{rows}，用时 {result.seconds:.1f} s；"
                f"{result.used[0].name} 至 {result.used[-1].name}")
        low, high = result.coverage
        if low != high:
            why = "截断后" if result.method == "clipped" else "部分像素有 NaN，"
            text += f"\n{why}每个像素用了 {low}–{high} 帧"
        if result.nan_pixels:
            text += f"，{result.nan_pixels} 个像素没有有效值"
        if result.skipped:
            names = "、".join(f"{p.name}（{reason}）" for p, reason in result.skipped[:3])
            more = f" 等 {len(result.skipped)} 帧" if len(result.skipped) > 3 else ""
            text += f"\n跳过：{names}{more}"
        if result.temp_path is not None:
            text += f"\n新窗口中打开的是临时文件 {result.temp_path.name}；“导出 FITS…”保存到你选的位置"
        self.result_label.setText(text)

    # ---------------------------------------------------------- controls
    def _derived_changed(self, enabled):
        self.tool.include_derived = enabled
        self.refresh()

    def _count_changed(self, value: int) -> None:
        if self._syncing:
            return
        self.tool.update_settings({"count": value})
        self._syncing = True
        try:
            self._lay_out()
        finally:
            self._syncing = False
        self._show_range()

    def _mode_changed(self, *_args) -> None:
        if self._syncing:
            return
        self.tool.update_settings({"mode": self.mode_combo.currentData()})
        self._syncing = True
        try:
            self._lay_out()
        finally:
            self._syncing = False
        self._show_range()

    def _range_edited(self, *_args) -> None:
        if self._syncing:
            return
        start, stop = self.first_spin.value(), self.last_spin.value()
        if stop < start:
            self._syncing = True
            try:
                if self.sender() is self.first_spin:
                    self.last_spin.setValue(start)
                else:
                    self.first_spin.setValue(stop)
            finally:
                self._syncing = False
            start, stop = self.first_spin.value(), self.last_spin.value()
        count = stop - start + 1
        self.tool.update_settings({"mode": "custom", "count": max(count, 2)})
        self._syncing = True
        try:
            self.mode_combo.setCurrentIndex(self.mode_combo.findData("custom"))
            self.count_spin.setValue(max(count, 2))
        finally:
            self._syncing = False
        self.selection = list(self.ordering.paths[start - 1:stop])
        self._note = ""
        self._show_range()

    def _method_changed(self, *_args) -> None:
        if self._syncing:
            return
        self.tool.update_settings({"method": self.method_combo.currentData(), "clip": self.clip_spin.value()})
        self.clip_spin.setEnabled(self.tool.settings["method"] == "clipped")

    def _name_typed(self, text: str) -> None:
        self._name_edited = bool(text.strip())

    def stack(self) -> StackResult | None:
        if self.tool._stacking:
            return None
        # Catch silent file rewrites and older trackers that do not send rule changes.
        latest = self.tool.ordering()
        if latest != self.ordering or self._frame_key(self.tool.frame()) != self._shown:
            self.refresh(latest)
            self.tool.context.toast("帧或曝光时刻已变化，请确认更新后的范围再叠加")
            return None
        result = self.tool.stack(self.selection, self.name_edit.text(),
                                 times=None if self.tool.reading_stopped else latest.times)
        if result is not None:
            self._syncing = True
            try:
                self.name_edit.setText(result.name)
            finally:
                self._syncing = False
            self._name_edited = False
        self._show_result()
        return result

    def export(self) -> Path | None:
        path = self.tool.export(self.name_edit.text())
        if path is not None:
            self.name_edit.setText(path.stem)
            self._name_edited = True
        self._show_result()
        return path

    # -------------------------------------------------- geometry & focus
    def _restore_position(self) -> None:
        raw = self.tool.context.setting(PANEL_POS_KEY)
        try:
            x, y = (int(v) for v in str(raw).split(","))
        except (TypeError, ValueError):
            return
        if any(s.availableGeometry().contains(x + 20, y + 20) for s in QGuiApplication.screens()):
            self.move(x, y)

    def _save_position(self) -> None:
        if self.isVisible():
            self.tool.context.set_setting(PANEL_POS_KEY, f"{self.pos().x()},{self.pos().y()}")

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._save_position()

    def closeEvent(self, event) -> None:
        self._save_position()
        super().closeEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            parent.activateWindow()


def register(context):
    needed = ("files", "on_frame_changed", "open_window")
    if not all(callable(getattr(context, name, None)) for name in needed):
        raise RuntimeError("需要 AstroView Lite 0.3.3 或更新")
    if not hasattr(context, "on_disable"):
        raise RuntimeError("需要 AstroView Lite 0.3.9 或更新")
    tool = StackTool(context)
    context.on_disable(lambda: tool.panel.close() if tool.panel else None)
    context.provide("image_stack", tool)
    return tool
