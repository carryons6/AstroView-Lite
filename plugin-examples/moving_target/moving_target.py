"""Moving-target tracking: mark a target on a few frames of a sequence, fit a trajectory
against the exposure mid-times, and predict (or detect) it on the other frames.

Pixel positions are zero-based pixel centres, as in the plugin API; FITS pixel
numbers add 1. Times are seconds. Absolute times are MJD × 86400 in the time
scale the header uses; a header value in plain seconds keeps its own zero; with
equal spacing, t is the frame's place in the viewer's file list.

The model is fitted to the mid-exposure time of each frame: the centroid of a
target that moves during an exposure is its position at mid-exposure. With
equal exposure times, start or mid only shifts every frame by the same amount
and the predictions are the same; with different exposure times it matters.

Only positions found in the image (clicked, or detected near a prediction)
enter the fit. A prediction lies on the model already, so adding it would not
change the trajectory and would only make the uncertainty look smaller.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Callable
import warnings

import numpy as np
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressDialog, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

LOG = logging.getLogger("astroview_lite.moving_target")
TITLE = "移动目标"
SETTINGS_KEY = "track/v1"
PANEL_POS_KEY = "panel_pos"

DAY = 86400.0
JD_MJD = 2400000.5
MJD_EPOCH = datetime(1858, 11, 17)
MAX_RADIUS = 100.0  # px, the largest search radius sep_centroid accepts
GATE_FLOOR = 1.5  # px, the smallest search radius once the model has spare positions
GATE_SIGMAS = 4.0  # search radius in units of the expected scatter of a new position
TRACK_SAMPLES = 96
OTHER_MARKS = 20  # at most this many rings for the positions on other frames

# (key, label, polynomial degree); a model needs degree + 1 positions.
MODELS = (("linear", "线性（匀速）", 1), ("quadratic", "二次（匀加速）", 2), ("cubic", "三次", 3))
DEGREE = {key: degree for key, _, degree in MODELS}
MODEL_LABEL = {key: label for key, label, _ in MODELS}
COORDS = (("pixel", "像素（各帧已对齐）"), ("sky", "天球（按各帧 WCS）"))
TIME_MODES = (("auto", "自动（头信息）"), ("key", "指定关键字"), ("index", "等间隔（按帧序号）"))
MEANINGS = (("start", "曝光开始"), ("mid", "曝光中点"), ("end", "曝光结束"))
UNITS = (("auto", "自动"), ("iso", "ISO 日期"), ("mjd", "MJD"), ("jd", "JD"), ("s", "秒"))
KIND_TEXT = {"click": "单击", "manual": "手动", "auto": "自动"}

DEFAULTS = {
    "model": "linear", "coords": "pixel", "time_mode": "auto", "time_key": "DATE-OBS",
    "time_meaning": "start", "time_unit": "auto", "exposure_key": "EXPTIME",
    "auto": False, "winpos": True, "radius": 8.0, "hud": True,
}
_CHOICES = {"model": MODELS, "coords": COORDS, "time_mode": TIME_MODES, "time_meaning": MEANINGS, "time_unit": UNITS}

COLORS = {"click": "#33dd55", "auto": "#4fc3f7", "manual": "#ffd54f", "excluded": "#8c8c8c"}
PREDICTION_COLOR = "#ffaa28"
TRACK_COLOR = "#a0ffaa28"
OTHER_COLOR = "#b4ffffff"
MANUAL_RADIUS = 6.0


# ------------------------------------------------------------------ settings

def check_settings(values) -> dict:
    """Valid settings from ``values``; unknown keys are dropped, bad values replaced by defaults."""
    result = dict(DEFAULTS)
    if not isinstance(values, dict):
        return result
    for key, value in values.items():
        if key not in DEFAULTS:
            continue
        default = DEFAULTS[key]
        if key in _CHOICES:
            ok = isinstance(value, str) and value in {choice[0] for choice in _CHOICES[key]}
        elif isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 1 <= value <= MAX_RADIUS
            value = float(value) if ok else value
        else:
            ok = isinstance(value, str) and len(value) <= 70
            value = value.strip().upper() if ok else value
        if ok:
            result[key] = value
    return result


# --------------------------------------------------------------------- times

_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{1,2})(?::(\d{1,2}(?:\.\d*)?))?)?\s*(?:Z|UTC)?",
                   re.IGNORECASE)
_OLD_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2})")  # DD/MM/YY, used before 2000
_CLOCK = re.compile(r"(\d{1,2}):(\d{1,2})(?::(\d{1,2}(?:\.\d*)?))?")
CLOCK_KEYS = ("TIME-OBS", "UT", "UTSTART")
# DATE-MOD (written by e.g. the YaoAn-01 cameras) says which moment of the exposure DATE-OBS gives.
MID_WORDS = {"MIDDLE", "MID", "CENTER", "CENTRE"}
END_WORDS = {"END", "STOP"}
FAST = 10.0  # units per second from which speeds are shown per second instead of per minute
EXPOSURE_KEYS = ("EXPTIME", "EXPOSURE")


def _clock_seconds(hours, minutes, seconds) -> float | None:
    if hours < 24 and minutes < 60 and seconds < 61:
        return hours * 3600 + minutes * 60 + seconds
    return None


def parse_date(text) -> tuple[float, bool] | None:
    """Seconds since MJD 0 for an ISO (or old DD/MM/YY) date, and whether it had a time of day."""
    text = str(text).strip()
    match = _DATE.fullmatch(text)
    if match:
        year, month, day = int(match[1]), int(match[2]), int(match[3])
        clock = (int(match[4]), int(match[5]), float(match[6] or 0)) if match[4] else None
    else:
        match = _OLD_DATE.fullmatch(text)
        if not match:
            return None
        day, month, year = int(match[1]), int(match[2]), 1900 + int(match[3])
        clock = None
    try:
        days = date(year, month, day).toordinal() - MJD_EPOCH.toordinal()
    except ValueError:
        return None
    seconds = days * DAY
    if clock is not None:
        of_day = _clock_seconds(*clock)
        if of_day is None:
            return None
        seconds += of_day
    return seconds, clock is not None


def parse_clock(text) -> float | None:
    match = _CLOCK.fullmatch(str(text).strip())
    return _clock_seconds(int(match[1]), int(match[2]), float(match[3] or 0)) if match else None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


class Cards:
    """Header keywords of an image HDU, then of the primary HDU (where observatories often keep the dates)."""

    def __init__(self, *headers):
        self._headers = [h for h in headers if h is not None]

    @property
    def image(self):
        return self._headers[0] if self._headers else None

    def get(self, key: str):
        for header in self._headers:
            try:
                value = header.get(key)
            except Exception:
                value = None
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
        return None


@dataclass(frozen=True)
class FrameTime:
    """When a frame was exposed. ``t`` is None when the header does not say (``note`` tells why)."""

    t: float | None = None
    absolute: bool = True
    source: str = ""
    note: str = ""
    mid: bool = True  # given as, or converted to, mid-exposure


def _exposure(cards: Cards, keys) -> tuple[float | None, str]:
    for key in keys:
        value = _number(cards.get(key))
        if value is not None and value >= 0:
            return value, key
    return None, ""


def _date_card(cards: Cards, key: str) -> tuple[float, str] | None:
    """An ISO date keyword with a time of day; DATE-OBS holding only the date takes TIME-OBS or UT."""
    value = cards.get(key)
    parsed = parse_date(value) if isinstance(value, str) else None
    if parsed is None:
        return None
    seconds, has_clock = parsed
    if has_clock:
        return seconds, key
    for clock_key in CLOCK_KEYS:
        clock = cards.get(clock_key)
        of_day = parse_clock(clock) if isinstance(clock, str) else None
        if of_day is not None:
            return seconds + of_day, f"{key}+{clock_key}"
    return None


def _day_card(cards: Cards, key: str, offset: float = 0.0) -> tuple[float, str] | None:
    value = _number(cards.get(key))
    return ((value - offset) * DAY, key) if value is not None else None


def _first(cards: Cards, readers) -> tuple[float, str] | None:
    for reader in readers:
        found = reader(cards)
        if found is not None:
            return found
    return None


_STARTS = (lambda c: _date_card(c, "DATE-BEG"), lambda c: _day_card(c, "MJD-BEG"),
           lambda c: _date_card(c, "DATE-OBS"), lambda c: _day_card(c, "MJD-OBS"),
           lambda c: _day_card(c, "JD", JD_MJD))
_ENDS = (lambda c: _date_card(c, "DATE-END"), lambda c: _day_card(c, "MJD-END"))


def auto_time(cards: Cards) -> FrameTime:
    """Mid-exposure from the usual keywords: DATE-AVG, MJD-AVG; DATE-OBS when DATE-MOD calls it the middle
    (or end); then start + exposure / 2, then (start + end) / 2."""
    mid = _date_card(cards, "DATE-AVG") or _day_card(cards, "MJD-AVG")
    if mid is not None:
        return FrameTime(mid[0], True, mid[1])
    exposure, exposure_key = _exposure(cards, EXPOSURE_KEYS)
    moment = cards.get("DATE-MOD")
    moment = moment.strip().upper() if isinstance(moment, str) else ""
    observed = _date_card(cards, "DATE-OBS") if moment in MID_WORDS | END_WORDS else None
    if observed is not None:
        label = f"{observed[1]}（DATE-MOD={moment}）"
        if moment in MID_WORDS:
            return FrameTime(observed[0], True, label)
        if exposure is not None:
            return FrameTime(observed[0] - exposure / 2, True, f"{label} − {exposure_key}/2")
        return FrameTime(observed[0], True, label, "缺少曝光时长，按曝光结束计", mid=False)
    start, end = _first(cards, _STARTS), _first(cards, _ENDS)
    if start is not None and exposure is not None:
        return FrameTime(start[0] + exposure / 2, True, f"{start[1]} + {exposure_key}/2")
    if start is not None and end is not None and end[0] >= start[0]:
        return FrameTime((start[0] + end[0]) / 2, True, f"({start[1]} + {end[1]})/2")
    if end is not None and exposure is not None:
        return FrameTime(end[0] - exposure / 2, True, f"{end[1]} − {exposure_key}/2")
    if start is not None:
        return FrameTime(start[0], True, start[1], "缺少曝光时长，按曝光开始计", mid=False)
    if end is not None:
        return FrameTime(end[0], True, end[1], "缺少曝光时长，按曝光结束计", mid=False)
    return FrameTime(note="头信息中没有曝光时刻")


def _key_value(value, key: str, unit: str) -> tuple[float, bool] | None:
    """(seconds, absolute) for a header value in ``unit``."""
    if isinstance(value, str) and unit in ("auto", "iso"):
        parsed = parse_date(value)
        if parsed is not None:
            return (parsed[0], True) if parsed[1] else None  # a date alone is not a time
        if unit == "iso":
            return None
    if unit == "iso":
        return None
    number = _number(value)
    if number is None:
        return None
    if unit == "auto":
        unit = "mjd" if "MJD" in key else "jd" if ("JD" in key or number > 2.4e6) else "s"
    if unit == "mjd":
        return number * DAY, True
    if unit == "jd":
        return (number - JD_MJD) * DAY, True
    return number, False


def key_time(cards: Cards, key: str, meaning: str, unit: str, exposure_key: str) -> FrameTime:
    """The time the user named: ``key`` marks the exposure's start, middle or end."""
    key, exposure_key = key.strip().upper(), exposure_key.strip().upper()
    if not key:
        return FrameTime(note="未指定时刻关键字")
    value = cards.get(key)
    if value is None:
        return FrameTime(note=f"缺少 {key}")
    found = _key_value(value, key, unit)
    if found is None:
        return FrameTime(note=f"{key} 的值无法解析为时刻：{value!r}")
    t, absolute = found
    if meaning == "mid":
        return FrameTime(t, absolute, key)
    exposure, used = _exposure(cards, (exposure_key,) if exposure_key else ())
    if exposure is None:
        return FrameTime(t, absolute, key, f"缺少曝光时长 {exposure_key or '（未指定）'}，未换算到曝光中点", mid=False)
    if meaning == "start":
        return FrameTime(t + exposure / 2, absolute, f"{key} + {used}/2")
    return FrameTime(t - exposure / 2, absolute, f"{key} − {used}/2")


def frame_time(cards: Cards | None, settings) -> FrameTime:
    if cards is None:
        return FrameTime(note="无法读取头信息")
    if settings["time_mode"] == "key":
        return key_time(cards, settings["time_key"], settings["time_meaning"], settings["time_unit"],
                        settings["exposure_key"])
    return auto_time(cards)


def format_clock(t: float, absolute: bool, *, full: bool = False) -> str:
    if not absolute:
        return f"{t:.2f} s"
    moment = MJD_EPOCH + timedelta(milliseconds=round(t * 1000))
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f" if full else "%H:%M:%S.%f")[:-3]


# ---------------------------------------------------------------- the model

@dataclass(frozen=True)
class Fit:
    """x(t), y(t) as polynomials of degree ``degree`` in normalised time, fitted by least squares."""

    degree: int
    t0: float
    scale: float
    cu: np.ndarray
    cv: np.ndarray
    inverse: np.ndarray  # (AᵀA)⁻¹ of the design matrix
    sigma: float | None  # residual rms per axis; None while the points only just determine the model

    def _row(self, t: float) -> np.ndarray:
        return ((t - self.t0) / self.scale) ** np.arange(self.degree + 1)

    def at(self, t: float) -> tuple[float, float]:
        row = self._row(t)
        return float(row @ self.cu), float(row @ self.cv)

    def error(self, t: float) -> float | None:
        """1σ scatter (per axis) of a position measured at ``t`` about the prediction.

        Includes the measurement scatter seen in the residuals as well as the
        uncertainty of the model itself, which grows away from the positions.
        """
        if self.sigma is None:
            return None
        row = self._row(t)
        return self.sigma * math.sqrt(1.0 + max(float(row @ self.inverse @ row), 0.0))

    def rate(self, t: float) -> tuple[float, float]:
        """Velocity at ``t`` per unit of t."""
        tau = (t - self.t0) / self.scale
        powers = np.array([k * tau ** (k - 1) if k else 0.0 for k in range(self.degree + 1)])
        return float(powers @ self.cu) / self.scale, float(powers @ self.cv) / self.scale


def fit_track(times, us, vs, degree: int) -> Fit | None:
    """Least-squares fit; None with too few points or repeated times."""
    t = np.asarray(times, dtype=float)
    us, vs = np.asarray(us, dtype=float), np.asarray(vs, dtype=float)
    terms = degree + 1
    if len(t) < terms:
        return None
    t0 = float(t.mean())
    half = float(np.ptp(t)) / 2
    scale = half if half > 0 else 1.0
    design = np.vander((t - t0) / scale, terms, increasing=True)
    if np.linalg.matrix_rank(design) < terms:
        return None
    cu = np.linalg.lstsq(design, us, rcond=None)[0]
    cv = np.linalg.lstsq(design, vs, rcond=None)[0]
    inverse = np.linalg.inv(design.T @ design)
    free = len(t) - terms
    sigma = None
    if free > 0:
        squares = (us - design @ cu) ** 2 + (vs - design @ cv) ** 2
        sigma = math.sqrt(float(squares.sum()) / (2 * free))
    return Fit(degree, t0, scale, cu, cv, inverse, sigma)


ARCSEC = 180 / math.pi * 3600


def to_plane(lon: float, lat: float, lon0: float, lat0: float) -> tuple[float, float]:
    """Gnomonic (tangent-plane) projection about (lon0, lat0); arcseconds, ξ to the east, η to the north."""
    a, d, a0, d0 = map(math.radians, (lon, lat, lon0, lat0))
    cos_c = math.sin(d) * math.sin(d0) + math.cos(d) * math.cos(d0) * math.cos(a - a0)
    xi = math.cos(d) * math.sin(a - a0) / cos_c
    eta = (math.sin(d) * math.cos(d0) - math.cos(d) * math.sin(d0) * math.cos(a - a0)) / cos_c
    return xi * ARCSEC, eta * ARCSEC


def from_plane(xi: float, eta: float, lon0: float, lat0: float) -> tuple[float, float]:
    x, y = xi / ARCSEC, eta / ARCSEC
    a0, d0 = math.radians(lon0), math.radians(lat0)
    denominator = math.cos(d0) - y * math.sin(d0)
    a = a0 + math.atan2(x, denominator)
    d = math.atan2(math.sin(d0) + y * math.cos(d0), math.hypot(x, denominator))
    return math.degrees(a) % 360.0, math.degrees(d)


def pixel_to_sky(wcs, x: float, y: float) -> tuple[float, float] | None:
    try:
        world = wcs.pixel_to_world_values(x, y)
        lon, lat = float(world[wcs.wcs.lng]), float(world[wcs.wcs.lat])
    except Exception:
        LOG.debug("无法换算天球坐标", exc_info=True)
        return None
    return (lon, lat) if math.isfinite(lon) and math.isfinite(lat) else None


def sky_to_pixel(wcs, lon: float, lat: float) -> tuple[float, float] | None:
    try:
        world = [0.0, 0.0]
        world[wcs.wcs.lng], world[wcs.wcs.lat] = lon, lat
        x, y = wcs.world_to_pixel_values(*world)
        x, y = float(x), float(y)
    except Exception:
        LOG.debug("无法换算像素坐标", exc_info=True)
        return None
    return (x, y) if math.isfinite(x) and math.isfinite(y) else None


def pixel_scale(wcs) -> float | None:
    """Arcseconds per pixel (geometric mean of the two axes)."""
    try:
        scale = math.sqrt(abs(float(np.linalg.det(wcs.pixel_scale_matrix)))) * 3600
    except Exception:
        return None
    return scale if math.isfinite(scale) and scale > 0 else None


@dataclass
class Position:
    """The target on one file. ``kind``: "click" (SEP centroid of a click), "manual" (the click itself,
    no source found) or "auto" (detected near the prediction)."""

    path: Path
    x: float
    y: float
    kind: str
    use: bool = True
    hdu: int | None = None
    plane: int = 0
    lon: float | None = None  # world position on that frame's WCS, degrees
    lat: float | None = None
    radius: float = MANUAL_RADIUS
    snr: float | None = None
    r50: float | None = None  # half-light radius SEP measured, sizes the winpos window on other frames


@dataclass(frozen=True)
class Prediction:
    x: float
    y: float
    error: float | None  # 1σ per axis in pixels; None while the model has no spare positions
    t: float


@dataclass(frozen=True)
class Search:
    """Looking for the target near a prediction: ``result`` is sep_centroid's measurement, ``reason`` why it
    does not count (empty when it does)."""

    prediction: Prediction
    radius: float
    result: object = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.reason and self.result is not None


@dataclass
class Solution:
    model: str
    coords: str
    needed: int
    basis: str  # "time" (from headers) or "index" (equal spacing)
    absolute: bool
    time_of: Callable[[Path], float | None]
    chosen: int  # positions ticked for the fit
    usable: list[Position]  # positions in the fit, in time order
    fit: Fit | None = None
    reference: tuple[float, float] | None = None  # tangent point of the sky model
    reason: str = ""  # why there is no fit
    notes: tuple[str, ...] = ()
    residuals: dict | None = None  # path -> distance from the model (px, or ″ on the sky)

    @property
    def ok(self) -> bool:
        return self.fit is not None

    @property
    def unit(self) -> str:
        return "″" if self.coords == "sky" else "px"

    def coordinates(self, position: Position) -> tuple[float, float] | None:
        if self.coords == "pixel":
            return position.x, position.y
        if position.lon is None or self.reference is None:
            return None
        return to_plane(position.lon, position.lat, *self.reference)

    def point(self, t: float, wcs=None) -> tuple[float, float] | None:
        """Pixel position of the model at ``t`` on a frame with ``wcs`` (only needed on the sky)."""
        u, v = self.fit.at(t)
        if self.coords == "pixel":
            return u, v
        return sky_to_pixel(wcs, *from_plane(u, v, *self.reference)) if wcs is not None else None


def solve(positions: dict, sequence, frame_times: Callable[[Path], FrameTime], settings) -> Solution:
    """Fit the ticked positions with the chosen model, time basis and coordinates."""
    model, coords = settings["model"], settings["coords"]
    needed = DEGREE[model] + 1
    chosen = [p for p in positions.values() if p.use]
    notes = []
    index = {path: float(i) for i, path in enumerate(sequence)}
    basis, absolute = "index", False
    time_of: Callable[[Path], float | None] = index.get
    if settings["time_mode"] != "index":
        times = {p.path: frame_times(p.path) for p in chosen}
        missing = [p.path for p in chosen if times[p.path].t is None]
        if missing:
            more = f" 等 {len(missing)} 帧" if len(missing) > 1 else ""
            notes.append(f"{missing[0].name}{more} 无曝光时刻（{times[missing[0]].note}），已改用等间隔")
        else:
            basis = "time"
            absolute = all(times[p.path].absolute for p in chosen)

            def time_of(path):
                return frame_times(path).t
            if len({times[p.path].mid for p in chosen}) > 1:
                notes.append("部分帧缺少曝光时长，未换算到曝光中点")
    if basis == "index":
        outside = sum(p.path not in index for p in chosen)
        if outside:
            notes.append(f"{outside} 个位置不在当前文件列表中，等间隔时不参与拟合")
    if coords == "sky":
        no_wcs = sum(p.lon is None for p in chosen)
        if no_wcs:
            notes.append(f"{no_wcs} 个位置所在帧没有天球 WCS，不参与拟合")
    usable = [p for p in chosen if time_of(p.path) is not None and (coords == "pixel" or p.lon is not None)]
    usable.sort(key=lambda p: time_of(p.path))
    solution = Solution(model, coords, needed, basis, absolute, time_of, len(chosen), usable, notes=tuple(notes))
    if len(usable) < needed:
        solution.reason = f"已有 {len(usable)} 个可用位置，{MODEL_LABEL[model]}至少需要 {needed} 个"
        return solution
    if coords == "sky":
        middle = usable[len(usable) // 2]
        solution.reference = (middle.lon, middle.lat)
    points = [solution.coordinates(p) for p in usable]
    solution.fit = fit_track([time_of(p.path) for p in usable], [u for u, _ in points], [v for _, v in points],
                             DEGREE[model])
    if solution.fit is None:
        solution.reason = "参与拟合的位置时刻重复，无法拟合"
        return solution
    residuals = {}
    for position in positions.values():
        t, here = time_of(position.path), solution.coordinates(position)
        if t is not None and here is not None:
            u, v = solution.fit.at(t)
            residuals[position.path] = math.hypot(here[0] - u, here[1] - v)
    solution.residuals = residuals
    return solution


def predict(solution: Solution | None, path: Path, wcs=None) -> Prediction | None:
    """Where the model puts the target on ``path`` (a frame with ``wcs`` on the sky)."""
    if solution is None or not solution.ok:
        return None
    t = solution.time_of(path)
    if t is None:
        return None
    point = solution.point(t, wcs)
    if point is None:
        return None
    error = solution.fit.error(t)
    if error is not None and solution.coords == "sky":
        scale = pixel_scale(wcs)
        error = error / scale if scale else None
    return Prediction(point[0], point[1], error, t)


def search_radius(prediction: Prediction, limit: float) -> float:
    """How far from ``prediction`` a detection may lie to count as the target.

    While the positions only just determine the model, its error is unknown and
    ``limit`` (the user's radius) is used. With spare positions, GATE_SIGMAS ×
    the expected scatter of a new position, at least GATE_FLOOR, at most
    ``limit``: a well-constrained track then ignores a neighbouring star (or a
    centroid pulled onto one) yet keeps the frame-to-frame jitter of real data.
    """
    if prediction.error is None:
        return limit
    return min(limit, max(GATE_SIGMAS * prediction.error, GATE_FLOOR))


def rate_text(solution: Solution, t: float) -> str:
    du, dv = solution.fit.rate(t)
    if solution.basis != "time":
        per = "/帧"
    elif math.hypot(du, dv) >= FAST:  # satellites: per second
        per = "/s"
    else:
        du, dv, per = du * 60, dv * 60, "/min"
    speed = math.hypot(du, dv)
    if solution.coords == "sky":
        angle = math.degrees(math.atan2(du, dv)) % 360  # east of north
        return f"{speed:.3g}″{per} · PA {angle:.0f}°"
    return f"{speed:.3g} px{per}"


# --------------------------------------------------------------- reading files

def _read_cards(path: Path, hdu: int | None) -> tuple[Cards, int] | None:
    """Image and primary headers of ``path``; ``hdu`` None picks the first image HDU."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            with fits.open(path, memmap=False, lazy_load_hdus=True, ignore_missing_simple=True) as hdul:
                primary = hdul[0].header.copy()
                if hdu is None:
                    hdu = next((i for i, h in enumerate(hdul) if h.is_image and (h.header.get("NAXIS") or 0) >= 2), 0)
                image = primary if hdu == 0 else hdul[hdu].header.copy()
        except Exception:
            LOG.debug("无法读取 %s 的头信息", path, exc_info=True)
            return None
    return Cards(image, primary if hdu else None), hdu


def celestial_wcs(header):
    if header is None or not any(str(key).startswith("CTYPE") for key in header):
        return None
    from astropy.wcs import WCS
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            wcs = WCS(header, naxis=2)
            wcs.wcs.set()
            return wcs if wcs.has_celestial else None
        except Exception:
            return None


def read_plane(path: Path, hdu: int | None, plane: int = 0) -> tuple[np.ndarray, int]:
    """The 2-D pixel array of ``path`` in file row order, as the viewer shows it."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            if hdu is None:
                hdu = next(i for i, h in enumerate(hdul) if h.is_image and h.data is not None and h.data.ndim >= 2)
            data = hdul[hdu].data
            if data is None or data.ndim < 2:
                raise ValueError("该 HDU 没有图像")
            if data.ndim > 2:
                planes = data.reshape(-1, *data.shape[-2:])
                data = planes[min(max(plane, 0), len(planes) - 1)]
            return np.array(data, dtype=np.float64), hdu


class HeaderCache:
    """Headers (and WCS) of the sequence's files, read once per file version."""

    def __init__(self):
        self._entries: dict = {}

    def _entry(self, path: Path, hdu: int | None):
        try:
            info = os.stat(path)
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            return None
        key = (path, hdu)
        entry = self._entries.get(key)
        if entry is None or entry["stamp"] != stamp:
            entry = {"stamp": stamp, "cards": _read_cards(path, hdu)}
            self._entries[key] = entry
        return entry

    def cards(self, path: Path, hdu: int | None) -> Cards | None:
        entry = self._entry(path, hdu)
        return entry["cards"][0] if entry is not None and entry["cards"] is not None else None

    def wcs(self, path: Path, hdu: int | None):
        entry = self._entry(path, hdu)
        if entry is None or entry["cards"] is None:
            return None
        if "wcs" not in entry:
            entry["wcs"] = celestial_wcs(entry["cards"][0].image)
        return entry["wcs"]

    def clear(self):
        self._entries.clear()


# -------------------------------------------------------------------- rows

@dataclass(frozen=True)
class Row:
    """One file of the track table: the file list, then marked files no longer in it."""

    number: int | None  # 1-based place in the file list
    path: Path
    time: FrameTime | None  # from the header; None with equal spacing
    position: Position | None
    prediction: Prediction | None
    residual: float | None


def _csv_field(value) -> str:
    text = "" if value is None else str(value)
    if any(c in text for c in ',"\r\n'):
        text = '"' + text.replace('"', '""') + '"'
    return text


def _fixed(value, decimals) -> str:
    return "" if value is None else f"{value:.{decimals}f}"


# --------------------------------------------------------------- the plugin

class MovingTargetTracker:
    """One track per window: its positions, the fitted model, overlays, HUD and panel."""

    def __init__(self, context, centroid):
        self.context = context
        self.centroid = centroid
        self.settings = self._read_settings()
        self.positions: dict[Path, Position] = {}
        self.dismissed: set[Path] = set()  # files whose target the user removed: not detected again
        self.headers = HeaderCache()
        self.solution: Solution | None = None
        self.preview: Search | None = None  # winpos re-detection on the frame shown, when not fitted
        self.panel: TrackPanel | None = None
        self.hud = context.hud()
        self.hud.set_title(TITLE)
        self.hud.on_click(self.open_panel)
        self.mark_action = context.add_action("标记移动目标", self.start_mark, shortcut="M", name="mark",
                                              needs_image=True, tip="单击移动目标，记录它在本帧的位置")
        self.panel_action = context.add_action("移动目标面板…", self.open_panel, shortcut="Shift+M", name="panel",
                                               tip="轨迹模型、曝光时刻和各帧位置")
        self.hud_action = context.add_action("移动目标 HUD", self.toggle_hud, name="hud",
                                             tip="在图像上显示移动目标的模型与本帧位置")
        self.hud_action.setCheckable(True)
        self.hud_action.setChecked(self.settings["hud"])
        context.on_frame_changed(self._frame_changed)
        self.refresh()

    # ------------------------------------------------------------ settings
    def _read_settings(self) -> dict:
        raw = self.context.setting(SETTINGS_KEY)
        try:
            stored = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            LOG.warning("移动目标设置损坏，恢复默认值")
            stored = {}
        return check_settings(stored)

    def update_settings(self, changes: dict) -> None:
        updated = check_settings({**self.settings, **changes})
        if updated == self.settings:
            return
        self.settings = updated
        self.context.set_setting(SETTINGS_KEY, json.dumps(updated))
        self.hud_action.setChecked(updated["hud"])
        self.solution = self._solve()
        self._detect_here()  # a new prediction, method or radius: try the frame shown again (自动优化 only)
        self.refresh()

    # --------------------------------------------------------------- frames
    def _hdu_of(self, path: Path) -> int | None:
        position = self.positions.get(path)
        if position is not None:
            return position.hdu
        frame = self.context.frame()
        if frame is not None and frame.is_fits:
            return frame.hdu
        return next((p.hdu for p in self.positions.values()), None)

    def frame_time(self, path: Path) -> FrameTime:
        return frame_time(self.headers.cards(path, self._hdu_of(path)), self.settings)

    def wcs_of(self, path: Path):
        frame = self.context.frame()
        if frame is not None and frame.path == path and frame.is_fits:
            return frame.wcs
        return self.headers.wcs(path, self._hdu_of(path))

    def _solve(self) -> Solution:
        return solve(self.positions, self.context.files().paths, self.frame_time, self.settings)

    def search_radius(self, prediction: Prediction) -> float:
        return search_radius(prediction, self.settings["radius"])

    def _set_world(self, position: Position, wcs) -> Position:
        sky = pixel_to_sky(wcs, position.x, position.y) if wcs is not None else None
        position.lon, position.lat = sky if sky is not None else (None, None)
        return position

    # ------------------------------------------------------------- marking
    def start_mark(self) -> None:
        if self.context.is_picking():
            self.context.cancel_pick()
            return
        frame = self.context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            self.context.toast("移动目标只适用于 FITS 图像")
            return
        key = self.mark_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        cancel = f"再按 {key} 或 Esc 取消" if key else "按 Esc 取消"
        self.context.pick_point(self.mark, f"单击移动目标（{cancel}）")

    def mark(self, x: float, y: float) -> Position | None:
        """Record the target near pixel (x, y) of the frame shown."""
        frame = self.context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            return None
        result = self.centroid.measure_at(frame.data, x, y)
        if result.ok:
            position = Position(frame.path, result.x, result.y, "click", hdu=frame.hdu, plane=frame.plane,
                                radius=result.radius(), snr=result.snr, r50=result.r50)
        else:
            position = Position(frame.path, float(x), float(y), "manual", hdu=frame.hdu, plane=frame.plane)
            self.context.toast(f"未找到源，按单击位置记录（{result.reason}）")
        self.positions[frame.path] = self._set_world(position, frame.wcs)
        self.dismissed.discard(frame.path)
        self.refresh()
        return position

    def set_use(self, path: Path, use: bool) -> None:
        position = self.positions.get(path)
        if position is not None and position.use != use:
            position.use = use
            self.refresh()

    def remove(self, paths) -> int:
        removed = 0
        for path in paths:
            if self.positions.pop(path, None) is not None:
                self.dismissed.add(path)
                removed += 1
        if removed:
            self.refresh()
        return removed

    def new_track(self) -> None:
        self.positions.clear()
        self.dismissed.clear()
        self.refresh()

    def show(self, path: Path) -> bool:
        return self.context.show_file(path)

    # ------------------------------------------------------------ detection
    def track_r50(self) -> float | None:
        """The target's half-light radius: the median of the positions SEP measured."""
        sizes = [p.r50 for p in self.positions.values() if p.r50 is not None]
        return float(np.median(sizes)) if sizes else None

    def search(self, data: np.ndarray, prediction: Prediction) -> Search:
        """Look for the target near ``prediction`` on ``data``, by winpos from the prediction or by extraction."""
        radius = self.search_radius(prediction)
        height, width = data.shape
        if not (-0.5 <= prediction.x < width - 0.5 and -0.5 <= prediction.y < height - 0.5):
            return Search(prediction, radius, None, "预测位置在图像之外")
        if self.settings["winpos"]:
            result = self.centroid.refine_at(data, prediction.x, prediction.y, r50=self.track_r50(),
                                             max_offset=radius)
        else:
            result = self.centroid.measure_at(data, prediction.x, prediction.y, max_offset=radius)
        if not result.ok:
            return Search(prediction, radius, result, result.reason)
        offset = math.hypot(result.x - prediction.x, result.y - prediction.y)
        if offset > radius:
            return Search(prediction, radius, result, f"离预测 {offset:.1f} px，超出搜索半径 {radius:.1f} px")
        return Search(prediction, radius, result)

    def _detect(self, path: Path, data: np.ndarray, wcs, hdu: int | None, plane: int) -> Position | None:
        """The target near its predicted position on ``path``; None when the prediction finds nothing."""
        prediction = predict(self.solution, path, wcs)
        if prediction is None:
            return None
        found = self.search(data, prediction)
        if not found.ok:
            return None
        result = found.result
        position = Position(path, result.x, result.y, "auto", hdu=hdu, plane=plane,
                            radius=result.radius(), snr=result.snr, r50=result.r50)
        return self._set_world(position, wcs)

    def _preview(self) -> Search | None:
        """With winpos re-detection on: the search on the frame shown when it has no position.

        With 自动优化 off it is drawn and listed but not fitted; with it on, a
        successful search is already a position, so this only explains a miss.
        """
        frame = self.context.frame()
        if (not self.settings["winpos"] or frame is None or not frame.is_fits
                or frame.data is None or frame.path in self.positions or frame.path in self.dismissed):
            return None
        prediction = predict(self.solution, frame.path, frame.wcs)
        return self.search(frame.data, prediction) if prediction is not None else None

    def _detect_here(self) -> Position | None:
        frame = self.context.frame()
        if (not self.settings["auto"] or frame is None or not frame.is_fits or frame.data is None
                or frame.path in self.positions or frame.path in self.dismissed
                or self.solution is None or not self.solution.ok):
            return None
        found = self._detect(frame.path, frame.data, frame.wcs, frame.hdu, frame.plane)
        if found is not None:
            self.positions[frame.path] = found
            self.solution = self._solve()
        return found

    def _frame_changed(self) -> None:
        self.solution = self._solve()
        self._detect_here()
        self.refresh()

    def track_all(self) -> tuple[int, int]:
        """Detect the target on every file without one, nearest in time to the positions first."""
        self.solution = self._solve()
        if not self.solution.ok:
            self.context.toast(self.solution.reason or "还不能预测")
            return 0, 0
        frame = self.context.frame()
        if frame is not None and frame.is_fits:
            hdu, plane = frame.hdu, frame.plane
        else:
            hdu, plane = next((p.hdu for p in self.positions.values()), None), 0
        todo = [p for p in self.context.files().paths if p not in self.positions and p not in self.dismissed]
        if not todo:
            self.context.toast("所有帧都已有目标位置")
            return 0, 0
        progress = QProgressDialog("正在逐帧检测移动目标…", "停止", 0, len(todo), self.context.dialog_parent())
        progress.setWindowTitle(TITLE)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(400)
        found = checked = 0
        total = len(todo)
        try:
            while todo and self.solution.ok:
                anchors = [self.solution.time_of(p.path) for p in self.solution.usable]

                def gap(path):
                    t = self.solution.time_of(path)
                    return min(abs(t - a) for a in anchors) if t is not None else math.inf

                path = min(todo, key=gap)
                todo.remove(path)
                progress.setLabelText(f"正在检测 {path.name}（已找到 {found} 帧）")
                progress.setValue(checked)
                QApplication.processEvents()
                if progress.wasCanceled():
                    break
                checked += 1
                if gap(path) == math.inf:
                    continue
                try:
                    data, used_hdu = read_plane(path, hdu, plane)
                except Exception as exc:
                    LOG.info("跳过 %s：%s", path, exc)
                    continue
                wcs = self.headers.wcs(path, used_hdu) if self.settings["coords"] == "sky" else None
                position = self._detect(path, data, wcs, used_hdu, plane)
                if position is not None:
                    if wcs is None:
                        self._set_world(position, self.headers.wcs(path, used_hdu))
                    self.positions[path] = position
                    found += 1
                    self.solution = self._solve()
        finally:
            progress.setValue(total)
            progress.close()
            progress.deleteLater()
        self.refresh()
        self.context.toast(f"检测到 {found} 帧（检查了 {checked} 帧）")
        return found, checked

    # ------------------------------------------------------------- display
    def refresh(self) -> None:
        self.solution = self._solve()
        self.preview = self._preview()
        self._draw()
        self._update_hud()
        if self.panel is not None and self.panel.isVisible():
            self.panel.refresh()

    def _track_points(self, frame) -> list[tuple[float, float]]:
        solution = self.solution
        sequence = self.context.files().paths
        times = [solution.time_of(p.path) for p in solution.usable]
        for path in (sequence[:1] + sequence[-1:]) + ((frame.path,) if frame is not None else ()):
            t = solution.time_of(path)
            if t is not None:
                times.append(t)
        start, stop = min(times), max(times)
        if stop <= start:
            return []
        wcs = frame.wcs
        points = []
        for t in np.linspace(start, stop, TRACK_SAMPLES):
            point = solution.point(float(t), wcs)
            if point is not None and abs(point[0]) < 1e6 and abs(point[1]) < 1e6:
                points.append(point)
        return points

    def _other_marks(self, shown: Path) -> list[Position]:
        """Positions on the other frames, thinned evenly in time so a long pass does not hide the track."""
        others = [p for p in self.positions.values() if p.path != shown]
        if len(others) <= OTHER_MARKS:
            return others
        time_of = self.solution.time_of
        others.sort(key=lambda p: (time_of(p.path) is None, time_of(p.path) or 0.0))
        picks = sorted(set(np.linspace(0, len(others) - 1, OTHER_MARKS).round().astype(int)))
        return [others[i] for i in picks]

    def _on_frame(self, position: Position, wcs) -> tuple[float, float] | None:
        """Where ``position`` (marked on another file) falls on the frame shown."""
        if self.settings["coords"] == "pixel":
            return position.x, position.y
        if position.lon is None or wcs is None:
            return None
        return sky_to_pixel(wcs, position.lon, position.lat)

    def _draw(self) -> None:
        frame = self.context.frame()
        if frame is None:
            return
        overlay = self.context.overlay()
        overlay.clear()
        if not frame.is_fits:
            return
        solution = self.solution
        if solution.ok:
            points = self._track_points(frame)
            if len(points) >= 2:
                overlay.add_line(points, TRACK_COLOR, 1.2)
        for position in self._other_marks(frame.path):
            point = self._on_frame(position, frame.wcs)
            if point is not None:
                overlay.add_circle(*point, 1.0, OTHER_COLOR, 1.0)
        if self.preview is not None and self.preview.ok:
            found = self.preview.result
            overlay.add_circle(found.x, found.y, found.radius(), COLORS["auto"], 1.5, dashed=True)
        prediction = predict(solution, frame.path, frame.wcs)
        if prediction is not None:
            overlay.add_circle(prediction.x, prediction.y, self.search_radius(prediction), PREDICTION_COLOR, 1.2,
                               dashed=True)
            overlay.add_cross(prediction.x, prediction.y, 7.0, PREDICTION_COLOR, 1.5)
        position = self.positions.get(frame.path)
        if position is not None:
            color = COLORS[position.kind] if position.use else COLORS["excluded"]
            overlay.add_circle(position.x, position.y, position.radius, color, 2.0)

    def time_text(self, path: Path | None = None) -> str:
        solution = self.solution
        if solution.basis == "index":
            return "等间隔（按帧序号）"
        if path is not None:
            found = self.frame_time(path)
            if found.t is not None:
                return found.source
        return "指定关键字" if self.settings["time_mode"] == "key" else "自动（头信息）"

    def hud_rows(self) -> list[tuple[str, str]]:
        solution = self.solution
        frame = self.context.frame()
        rows = [("模型", f"{MODEL_LABEL[solution.model]} · {len(solution.usable)} 个位置（至少 {solution.needed} 个）"),
                ("时刻", self.time_text(frame.path if frame is not None else None))]
        if not solution.ok:
            rows.append(("状态", solution.reason))
        rows.extend(("注意", note) for note in solution.notes[:2])
        rows.append(("", ""))
        if frame is None:
            rows.append(("本帧", "没有图像"))
            return rows
        position = self.positions.get(frame.path)
        prediction = predict(solution, frame.path, frame.wcs)
        if position is not None:
            status = KIND_TEXT[position.kind] + ("（不参与拟合）" if not position.use else "")
        elif prediction is not None:
            status = "预测"
        else:
            status = "—"
        rows.append(("本帧", status))
        if position is not None:
            rows.append(("位置", f"{position.x + 1:.2f}, {position.y + 1:.2f}"))
        if prediction is not None:
            error = f" ± {prediction.error:.2f}" if prediction.error is not None else ""
            rows.append(("预测", f"{prediction.x + 1:.2f}, {prediction.y + 1:.2f}{error}"))
        if position is not None and solution.residuals and frame.path in solution.residuals:
            rows.append(("残差", f"{solution.residuals[frame.path]:.2f} {solution.unit}"))
        if self.preview is not None:
            if self.preview.ok:
                found = self.preview.result
                offset = math.hypot(found.x - self.preview.prediction.x, found.y - self.preview.prediction.y)
                rows.append(("重新检测", f"{found.x + 1:.2f}, {found.y + 1:.2f}（离预测 {offset:.2f} px）"))
            else:
                rows.append(("重新检测", f"未找到：{self.preview.reason}"))
        if prediction is not None:
            rows.append(("速度", rate_text(solution, prediction.t)))
        return rows

    def _update_hud(self) -> None:
        self.hud.set_visible(self.settings["hud"] and bool(self.positions))
        if self.positions:
            self.hud.set_rows(self.hud_rows())

    def toggle_hud(self) -> None:
        self.update_settings({"hud": not self.settings["hud"]})
        self.hud_action.setChecked(self.settings["hud"])

    def open_panel(self) -> None:
        if self.panel is None:
            self.panel = TrackPanel(self, self.context.dialog_parent())
        self.panel.refresh()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    # ---------------------------------------------------------------- table
    def rows(self) -> list[Row]:
        solution = self.solution
        sequence = self.context.files().paths
        listed = set(sequence)
        paths = list(sequence) + [p for p in self.positions if p not in listed]
        rows = []
        for i, path in enumerate(paths):
            time = self.frame_time(path) if self.settings["time_mode"] != "index" else None
            position = self.positions.get(path)
            wcs = self.wcs_of(path) if solution.ok and solution.coords == "sky" else None
            prediction = predict(solution, path, wcs)
            residual = solution.residuals.get(path) if solution.residuals and position is not None else None
            rows.append(Row(i + 1 if path in listed else None, path, time, position, prediction, residual))
        return rows

    def csv_text(self) -> str:
        solution = self.solution
        header = ["序号", "文件", "状态", "参与拟合", "时刻", "MJD", "时刻来源", "X", "Y", "RA_deg", "Dec_deg",
                  "预测X", "预测Y", "预测误差_px", f"残差_{'arcsec' if solution.coords == 'sky' else 'px'}"]
        lines = [",".join(header)]
        for row in self.rows():
            position, prediction, time = row.position, row.prediction, row.time
            status = KIND_TEXT[position.kind] if position else ("预测" if prediction else "")
            has_time = time is not None and time.t is not None
            mjd = _fixed(time.t / DAY, 9) if has_time and time.absolute else ""
            lon = lat = None
            if position is not None and position.lon is not None:
                lon, lat = position.lon, position.lat
            fields = [
                row.number, str(row.path), status, ("是" if position.use else "否") if position else "",
                format_clock(time.t, time.absolute, full=True) if has_time else "",
                mjd, (time.source if has_time else time.note) if time is not None else "等间隔",
                _fixed(position.x + 1, 3) if position else "", _fixed(position.y + 1, 3) if position else "",
                _fixed(lon, 7), _fixed(lat, 7),
                _fixed(prediction.x + 1, 3) if prediction else "", _fixed(prediction.y + 1, 3) if prediction else "",
                _fixed(prediction.error, 3) if prediction and prediction.error is not None else "",
                _fixed(row.residual, 3),
            ]
            lines.append(",".join(_csv_field(f) for f in fields))
        return "\r\n".join(lines) + "\r\n"

    def export_csv(self) -> Path | None:
        if not self.positions:
            self.context.toast("轨迹中还没有目标位置")
            return None
        first = next(iter(self.positions))
        target = self.context.ask_save_path("导出移动目标", first.parent / "moving_target.csv", "CSV 文件 (*.csv)")
        if target is None:
            return None
        if not target.suffix:
            target = target.with_suffix(".csv")
        try:
            target.write_text(self.csv_text(), encoding="utf-8-sig", newline="")
        except OSError as exc:
            self.context.toast(f"无法写入 {target.name}：{exc}")
            return None
        self.context.toast(f"已导出 {target.name}")
        return target


# ------------------------------------------------------------------- panel

class TrackPanel(QDialog):
    """Non-modal panel: model, coordinates, exposure times, automatic refinement and the per-frame table."""

    COLUMNS = ("序号", "文件", "时刻", "状态", "X", "Y", "残差", "拟合")
    FIT_COLUMN = 7

    def __init__(self, tracker: MovingTargetTracker, parent: QWidget | None = None):
        super().__init__(parent)
        self.tracker = tracker
        self._syncing = False
        self._shown_path = None
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.resize(640, 600)
        root = QVBoxLayout(self)

        model_box = QGroupBox("轨迹模型", self)
        form = QFormLayout(model_box)
        self.model_combo = QComboBox(self)
        for key, label, degree in MODELS:
            self.model_combo.addItem(f"{label} · 至少 {degree + 1} 个位置", key)
        self.coords_combo = self._combo(COORDS)
        self.count_label = QLabel(self)
        self.count_label.setWordWrap(True)
        form.addRow("模型", self.model_combo)
        form.addRow("坐标", self.coords_combo)
        form.addRow("位置", self.count_label)
        root.addWidget(model_box)

        time_box = QGroupBox("曝光时刻", self)
        time_form = QFormLayout(time_box)
        self.time_combo = self._combo(TIME_MODES)
        self.key_edit = QLineEdit(self)
        self.key_edit.setPlaceholderText("DATE-OBS")
        self.key_edit.setMaxLength(70)
        self.meaning_combo = self._combo(MEANINGS)
        self.unit_combo = self._combo(UNITS)
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_edit, 2)
        key_row.addWidget(self.meaning_combo, 1)
        key_row.addWidget(self.unit_combo, 1)
        self.exposure_edit = QLineEdit(self)
        self.exposure_edit.setPlaceholderText("EXPTIME")
        self.exposure_edit.setMaxLength(70)
        self.exposure_edit.setToolTip("曝光时长（秒）的关键字，用于把开始或结束时刻换算到曝光中点")
        self.note_label = QLabel(self)
        self.note_label.setWordWrap(True)
        time_form.addRow("来源", self.time_combo)
        time_form.addRow("关键字", key_row)
        time_form.addRow("曝光时长", self.exposure_edit)
        time_form.addRow(self.note_label)
        root.addWidget(time_box)

        options = QHBoxLayout()
        self.winpos_check = QCheckBox("winpos 重新检测", self)
        self.winpos_check.setToolTip("在预测位置直接用 sep.winpos 迭代求窗口质心，不先做源提取：低于提取阈值的暗目标也能定位，"
                                     "窗口大小取已测位置的半光半径。关闭时先用 sep.extract 找源再定质心。\n"
                                     "勾选“自动优化”时，检测到的位置加入拟合；不勾选时只在图上用蓝色虚线圈和 HUD 显示，不加入拟合。")
        self.auto_check = QCheckBox("自动优化", self)
        self.auto_check.setToolTip("位置数达到模型最少数量后，翻到没有位置的帧时在预测处用 SEP 检测；"
                                   "在搜索半径内检测到的位置加入拟合。预测位置本身不参与拟合。")
        self.radius_spin = QDoubleSpinBox(self)
        self.radius_spin.setRange(1, MAX_RADIUS)
        self.radius_spin.setDecimals(1)
        self.radius_spin.setSuffix(" px")
        self.radius_spin.setToolTip("在预测位置周围检测的半径。位置数多于模型最少数量后，改用 4 倍预测误差"
                                    f"（至少 {GATE_FLOOR:g} px），但不超过此值")
        self.hud_check = QCheckBox("在图像上显示 HUD", self)
        options.addWidget(self.winpos_check)
        options.addWidget(self.auto_check)
        options.addWidget(QLabel("搜索半径", self))
        options.addWidget(self.radius_spin)
        options.addStretch(1)
        options.addWidget(self.hud_check)
        root.addLayout(options)

        self.table = QTableWidget(0, len(self.COLUMNS), self)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setToolTip("双击跳到该帧；取消“拟合”保留位置但不参与拟合")
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (0, 2, 3, 4, 5, 6, 7):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        buttons = QHBoxLayout()
        self.delete_button = QPushButton("删除所选目标", self)
        self.track_button = QPushButton("跟踪全部帧", self)
        self.track_button.setToolTip("不翻页，按时间由近及远逐帧在预测处检测，检测到的位置加入拟合")
        self.export_button = QPushButton("导出 CSV…", self)
        self.new_button = QPushButton("新轨迹", self)
        self.close_button = QPushButton("关闭", self)
        for button in (self.delete_button, self.track_button, self.export_button, self.new_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

        for combo in (self.model_combo, self.coords_combo, self.time_combo, self.meaning_combo, self.unit_combo):
            combo.currentIndexChanged.connect(self._controls_changed)
        for edit in (self.key_edit, self.exposure_edit):
            edit.editingFinished.connect(self._controls_changed)
        self.auto_check.toggled.connect(self._controls_changed)
        self.winpos_check.toggled.connect(self._controls_changed)
        self.hud_check.toggled.connect(self._controls_changed)
        self.radius_spin.valueChanged.connect(self._controls_changed)
        self.table.itemChanged.connect(self._item_changed)
        self.table.cellDoubleClicked.connect(self._double_clicked)
        self.delete_button.clicked.connect(self.delete_selected)
        self.track_button.clicked.connect(tracker.track_all)
        self.export_button.clicked.connect(tracker.export_csv)
        self.new_button.clicked.connect(self.new_track)
        self.close_button.clicked.connect(self.close)
        self._restore_position()

    def _combo(self, choices) -> QComboBox:
        combo = QComboBox(self)
        for key, label in choices:
            combo.addItem(label, key)
        return combo

    # ---------------------------------------------------------- controls
    def _controls_changed(self, *_args) -> None:
        if self._syncing:
            return
        self.tracker.update_settings({
            "model": self.model_combo.currentData(), "coords": self.coords_combo.currentData(),
            "time_mode": self.time_combo.currentData(), "time_key": self.key_edit.text() or DEFAULTS["time_key"],
            "time_meaning": self.meaning_combo.currentData(), "time_unit": self.unit_combo.currentData(),
            "exposure_key": self.exposure_edit.text(), "auto": self.auto_check.isChecked(),
            "winpos": self.winpos_check.isChecked(), "radius": self.radius_spin.value(),
            "hud": self.hud_check.isChecked(),
        })

    def _sync_controls(self) -> None:
        s = self.tracker.settings
        for combo, key in ((self.model_combo, "model"), (self.coords_combo, "coords"),
                           (self.time_combo, "time_mode"), (self.meaning_combo, "time_meaning"),
                           (self.unit_combo, "time_unit")):
            combo.setCurrentIndex(max(0, combo.findData(s[key])))
        for edit, key in ((self.key_edit, "time_key"), (self.exposure_edit, "exposure_key")):
            if not edit.hasFocus():  # keep what the user is typing
                edit.setText(s[key])
        self.auto_check.setChecked(s["auto"])
        self.winpos_check.setChecked(s["winpos"])
        self.radius_spin.setValue(s["radius"])
        self.hud_check.setChecked(s["hud"])
        by_key = s["time_mode"] == "key"
        for widget in (self.key_edit, self.meaning_combo, self.unit_combo):
            widget.setEnabled(by_key)
        self.exposure_edit.setEnabled(by_key and s["time_meaning"] != "mid")

    # ------------------------------------------------------------- table
    def refresh(self) -> None:
        tracker, solution = self.tracker, self.tracker.solution
        self._syncing = True
        try:
            self._sync_controls()
            total, used = len(tracker.positions), len(solution.usable)
            text = f"已选 {total} 个位置" + (f"，参与拟合 {used} 个" if used != total else "")
            text += f" · {MODEL_LABEL[solution.model]}至少需要 {solution.needed} 个"
            if used >= solution.needed and not solution.ok:
                text += f" · {solution.reason}"
            self.count_label.setText(text)
            self.count_label.setStyleSheet("color: #5cc46a;" if solution.ok else "color: #e06060;")
            notes = list(solution.notes)
            if not notes and solution.basis == "time":
                notes = ["时间轴：头信息中的曝光中点（悬停在“时刻”列上查看来源）"]
            self.note_label.setText("\n".join(notes))
            self.note_label.setVisible(bool(notes))
            self.note_label.setStyleSheet("color: #e0a040;" if solution.notes else "color: #888888;")
            self.track_button.setEnabled(solution.ok)
            self._fill(tracker.rows())
        finally:
            self._syncing = False

    def _fill(self, rows: list[Row]) -> None:
        frame = self.tracker.context.frame()
        current = frame.path if frame is not None else None
        selected = set(self.selected_paths())
        scroll = self.table.verticalScrollBar().value()
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        unit = self.tracker.solution.unit
        current_row = None
        bold = QFont(self.table.font())
        bold.setBold(True)
        for r, row in enumerate(rows):
            position, prediction, time = row.position, row.prediction, row.time
            if time is None:
                time_text, tip = (f"#{row.number}" if row.number else "—"), "等间隔：按文件列表中的序号"
            elif time.t is None:
                time_text, tip = "无", time.note
            else:
                time_text = format_clock(time.t, time.absolute)
                mjd = f" · MJD {time.t / DAY:.6f}" if time.absolute else ""
                tip = f"{format_clock(time.t, time.absolute, full=True)}{mjd}\n来源：{time.source}"
                if time.note:
                    tip += f"\n{time.note}"
            if position is not None:
                status = KIND_TEXT[position.kind]
                x, y = f"{position.x + 1:.2f}", f"{position.y + 1:.2f}"
            elif prediction is not None:
                status, x, y = "预测", f"{prediction.x + 1:.2f}", f"{prediction.y + 1:.2f}"
            else:
                status, x, y = "", "", ""
            residual = f"{row.residual:.2f} {unit}" if row.residual is not None else ""
            cells = (str(row.number) if row.number else "—", row.path.name, time_text, status, x, y, residual, "")
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                if c in (0, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if c == 2:
                    item.setToolTip(tip)
                if c == 1:
                    item.setToolTip(str(row.path))
                    item.setData(Qt.ItemDataRole.UserRole, str(row.path))
                if position is None and prediction is not None and c in (3, 4, 5):
                    item.setForeground(QColor(PREDICTION_COLOR))
                if position is not None and not position.use and c in (3, 4, 5, 6):
                    item.setForeground(QColor(COLORS["excluded"]))
                if c == self.FIT_COLUMN and position is not None:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked if position.use else Qt.CheckState.Unchecked)
                if row.path == current:
                    item.setFont(bold)
                self.table.setItem(r, c, item)
            if row.path == current:
                current_row = r
            if row.path in selected:
                self.table.selectionModel().select(
                    self.table.model().index(r, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        self.table.verticalScrollBar().setValue(scroll)
        if current != self._shown_path and current_row is not None:
            self.table.scrollToItem(self.table.item(current_row, 0), QAbstractItemView.ScrollHint.EnsureVisible)
        self._shown_path = current

    def _path(self, row: int) -> Path | None:
        item = self.table.item(row, 1)
        value = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return Path(value) if value else None

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if self._syncing or item.column() != self.FIT_COLUMN:
            return
        path = self._path(item.row())
        if path is not None:
            self.tracker.set_use(path, item.checkState() == Qt.CheckState.Checked)

    def _double_clicked(self, row: int, column: int) -> None:
        if column == self.FIT_COLUMN:
            return
        path = self._path(row)
        if path is not None and not self.tracker.show(path):
            self.tracker.context.toast("该文件不在当前文件列表中")

    def selected_paths(self) -> list[Path]:
        return [p for p in (self._path(i.row()) for i in self.table.selectionModel().selectedRows()) if p]

    def delete_selected(self) -> None:
        if not self.tracker.remove(self.selected_paths()):
            self.tracker.context.toast("所选行没有目标位置")

    def new_track(self) -> None:
        if self.tracker.positions:
            answer = QMessageBox.question(self, TITLE, f"清除当前轨迹的 {len(self.tracker.positions)} 个位置？")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.tracker.new_track()

    # -------------------------------------------------- geometry & focus
    def _restore_position(self) -> None:
        raw = self.tracker.context.setting(PANEL_POS_KEY)
        try:
            x, y = (int(v) for v in str(raw).split(","))
        except (TypeError, ValueError):
            return
        if any(s.availableGeometry().contains(x + 20, y + 20) for s in QGuiApplication.screens()):
            self.move(x, y)

    def _save_position(self) -> None:
        if self.isVisible():
            self.tracker.context.set_setting(PANEL_POS_KEY, f"{self.pos().x()},{self.pos().y()}")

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
    needed = ("hud", "on_frame_changed", "files", "show_file")
    if not all(callable(getattr(context, name, None)) for name in needed):
        raise RuntimeError("需要 AstroView Lite 0.3.0 或更新")
    try:
        centroid = context.service("sep_centroid")
    except LookupError as exc:
        raise RuntimeError("需要 sep_centroid 1.4.0 或更新") from exc
    if not all(callable(getattr(centroid, name, None)) for name in ("measure_at", "refine_at")):
        raise RuntimeError("需要 sep_centroid 1.4.0 或更新")
    tracker = MovingTargetTracker(context, centroid)
    context.provide("moving_target", tracker)
    return tracker
