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

The module itself is offered to other plugins as the ``moving_target_model``
service (1.3.0): multi_target fits each of its targets with :func:`solve`,
:func:`predict` and the other module-level functions here. When multi_target is
installed it takes over M, Shift+M and the HUD while its mode is on (1.4.0,
:meth:`MovingTargetTracker.attach_multi`); the user can switch back to the
single track, and the positions go along.

Frames without a celestial WCS of their own take the one altaz_radec derives
from the telescope's alt-az pointing, when that plugin is installed (1.5.0):
positions then get their RA/Dec, and azimuth and elevation, and the track can
be fitted on the sky.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import heapq
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Callable
import unicodedata
import warnings

import numpy as np
from PySide6.QtCore import QAbstractTableModel, QEventLoop, QItemSelectionModel, QModelIndex, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressDialog, QPushButton, QSpinBox, QTableView,
    QVBoxLayout, QWidget,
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

# (key, label, positions needed, tip). Targets mostly move along a straight line: the straight models
# cannot be bent by jitter across the track; the curves extrapolate badly from short arcs.
MODELS = (
    ("auto", "自动（直线匀速或变速）", 2, "默认按直线匀速；位置不少于 4 个且 BIC 明显支持加速度时改用直线变速"),
    ("linear", "直线匀速", 2, "x、y 都随时间线性变化"),
    ("line_accel", "直线变速", 3, "轨迹是一条直线，沿直线匀加速；天球坐标下为大圆"),
    ("quadratic", "二次曲线", 3, "轨迹可以弯曲；短弧段外推误差很大，只适合长弧段"),
    ("cubic", "三次曲线", 4, "轨迹可以弯曲；短弧段外推误差很大，只适合长弧段"),
)
NEEDED = {key: needed for key, _, needed, _ in MODELS}
MODEL_LABEL = {key: label for key, label, _, _ in MODELS}
POLY_DEGREE = {"linear": 1, "quadratic": 2, "cubic": 3}
POLY_MODEL = {degree: key for key, degree in POLY_DEGREE.items()}
AUTO_ACCEL_MIN = 4  # positions before "auto" considers acceleration
BIC_MARGIN = 10.0  # how much lower the acceleration model's BIC must be ("very strong"; real jitter is not white)
BIC_FLOOR = 1e-8  # per-coordinate variance below which fits count as perfect (px² or ″²)
CLIP_SIGMAS = 3.5  # default: robust fitting leaves out positions further than this from the track
CLIP_RANGE = (2.5, 10.0)
CLIP_FLOOR = 1e-3  # smallest scale for clipping, so exact data is not clipped
RAYLEIGH_MEDIAN = 1.1774  # median distance / per-axis σ for 2-D Gaussian scatter
ROBUST_ROUNDS = 6
COORDS = (("pixel", "像素（各帧已对齐）"), ("sky", "天球（按各帧 WCS 或地平式指向）"))
TIME_MODES = (("auto", "自动（头信息）"), ("key", "指定关键字"), ("index", "等间隔（按帧序号）"))
MEANINGS = (("start", "曝光开始"), ("mid", "曝光中点"), ("end", "曝光结束"))
UNITS = (("auto", "自动"), ("iso", "ISO 日期"), ("mjd", "MJD"), ("jd", "JD"), ("s", "秒"))
KIND_TEXT = {"click": "单击", "manual": "手动", "auto": "自动"}

DEFAULTS = {
    "model": "auto", "robust": True, "clip": CLIP_SIGMAS, "coords": "pixel", "time_mode": "auto", "time_key": "DATE-OBS",
    "time_meaning": "start", "time_unit": "auto", "exposure_key": "EXPTIME",
    "auto": False, "winpos": True, "radius": 8.0, "hud": True, "link_sep_picks": False,
    "multi": True,  # with multi_target installed: its mode (several targets) is on
}
_CHOICES = {"model": MODELS, "coords": COORDS, "time_mode": TIME_MODES, "time_meaning": MEANINGS, "time_unit": UNITS}
TIME_KEYS = {"time_mode", "time_key", "time_meaning", "time_unit", "exposure_key"}

COLORS = {"click": "#33dd55", "auto": "#4fc3f7", "manual": "#ffd54f", "excluded": "#8c8c8c", "outlier": "#ff5252"}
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
            low, high = CLIP_RANGE if key == "clip" else (1, MAX_RADIUS)
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high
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
CLOCK_KEYS = {"DATE-OBS": ("TIME-OBS", "UT", "UTSTART"), "DATE-BEG": ("TIME-BEG", "UTSTART"),
              "DATE-AVG": ("TIME-AVG",), "DATE-END": ("TIME-END", "UTEND")}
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
    exposure: float | None = None  # duration actually used, seconds; never a disabled setting
    start: float | None = None  # independently known boundaries (also when duration is unknown)
    end: float | None = None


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
    for clock_key in CLOCK_KEYS.get(key, ()):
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
    exposure, exposure_key = _exposure(cards, EXPOSURE_KEYS)
    moment = cards.get("DATE-MOD")
    moment = moment.strip().upper() if isinstance(moment, str) else ""
    observed = _date_card(cards, "DATE-OBS") if moment in MID_WORDS | END_WORDS else None
    # DATE-OBS marked MIDDLE or END is not also a start. DATE-BEG/MJD-BEG are unambiguous.
    start = _first(cards, _STARTS[:2] if observed else _STARTS)
    end = observed if observed and moment in END_WORDS else _first(cards, _ENDS)
    if start and end and end[0] < start[0]:
        end = None
    if mid is not None or (observed and moment in MID_WORDS):
        t, label = mid or (observed[0], f"{observed[1]}（DATE-MOD={moment}）")
        if exposure is None and start and end:
            exposure = end[0] - start[0]
        return FrameTime(t, True, label, exposure=exposure, start=start[0] if start else None,
                         end=end[0] if end else None)
    if observed is not None:
        label = f"{observed[1]}（DATE-MOD={moment}）"
        if exposure is not None:
            return FrameTime(observed[0] - exposure / 2, True, f"{label} − {exposure_key}/2", exposure=exposure)
        if not start or not end:
            return FrameTime(observed[0], True, label, "缺少曝光时长，按曝光结束计", mid=False, end=observed[0])
    if start is not None and exposure is not None:
        return FrameTime(start[0] + exposure / 2, True, f"{start[1]} + {exposure_key}/2", exposure=exposure)
    if start is not None and end is not None:
        return FrameTime((start[0] + end[0]) / 2, True, f"({start[1]} + {end[1]})/2",
                         exposure=end[0] - start[0], start=start[0], end=end[0])
    if end is not None and exposure is not None:
        return FrameTime(end[0] - exposure / 2, True, f"{end[1]} − {exposure_key}/2", exposure=exposure)
    if start is not None:
        return FrameTime(start[0], True, start[1], "缺少曝光时长，按曝光开始计", mid=False, start=start[0])
    if end is not None:
        return FrameTime(end[0], True, end[1], "缺少曝光时长，按曝光结束计", mid=False, end=end[0])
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
        return FrameTime(t, absolute, key, exposure=_exposure(cards, EXPOSURE_KEYS)[0])
    exposure, used = _exposure(cards, (exposure_key,) if exposure_key else ())
    if exposure is None:
        return FrameTime(t, absolute, key, f"缺少曝光时长 {exposure_key or '（未指定）'}，未换算到曝光中点",
                         mid=False, start=t if meaning == "start" else None, end=t if meaning == "end" else None)
    if meaning == "start":
        return FrameTime(t + exposure / 2, absolute, f"{key} + {used}/2", exposure=exposure)
    return FrameTime(t - exposure / 2, absolute, f"{key} − {used}/2", exposure=exposure)


def frame_time(cards: Cards | None, settings) -> FrameTime:
    if cards is None:
        return FrameTime(note="无法读取头信息")
    if settings["time_mode"] == "key":
        found = key_time(cards, settings["time_key"], settings["time_meaning"], settings["time_unit"],
                         settings["exposure_key"])
    else:
        found = auto_time(cards)
    # auto_time and key_time return native dates: the pointing service needs the original scale.
    scale = str(cards.get("TIMESYS") or "").strip().upper()
    if found.t is None or not found.absolute or scale in ("", "UTC", "UT", "GMT"):
        return found
    from astroview_lite.plugin_api import utc_seconds
    try:
        return replace(found, t=utc_seconds(found.t, scale), start=utc_seconds(found.start, scale),
                       end=utc_seconds(found.end, scale), source=f"{found.source} ({scale} → UTC)")
    except ValueError as exc:
        return FrameTime(note=str(exc))


def format_clock(t: float, absolute: bool, *, full: bool = False) -> str:
    if not absolute:
        return f"{t:.2f} s"
    moment = MJD_EPOCH + timedelta(milliseconds=round(t * 1000))
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f" if full else "%H:%M:%S.%f")[:-3]


# ---------------------------------------------------------------- the model

@dataclass(frozen=True)
class Fit:
    """x(t), y(t) as polynomials of degree ``degree`` in normalised time, fitted by least squares
    ("linear", "quadratic" and "cubic")."""

    degree: int
    t0: float
    scale: float
    cu: np.ndarray
    cv: np.ndarray
    inverse: np.ndarray  # (AᵀA)⁻¹ of the design matrix
    sigma: float | None  # residual rms per axis; None while the points only just determine the model

    @property
    def model(self) -> str:
        return POLY_MODEL[self.degree]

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


@dataclass(frozen=True)
class LineFit:
    """A straight path travelled with constant acceleration ("line_accel").

    (x, y) = (x0, y0) + (cos θ, sin θ)·(v·τ + a·τ²) with τ the normalised time:
    five parameters instead of the six of a quadratic curve, so jitter across
    the track cannot bend it. On the sky the fit is in the tangent plane, where
    a straight line is a great circle.
    """

    t0: float
    scale: float
    p: np.ndarray  # x0, y0, θ, v, a
    covariance: np.ndarray | None  # of p; None without spare positions
    sigma: float | None
    model = "line_accel"

    def _tau(self, t: float) -> float:
        return (t - self.t0) / self.scale

    def at(self, t: float) -> tuple[float, float]:
        x0, y0, theta, v, a = self.p
        tau = self._tau(t)
        s = v * tau + a * tau * tau
        return float(x0 + math.cos(theta) * s), float(y0 + math.sin(theta) * s)

    def error(self, t: float) -> float | None:
        """1σ scatter (per axis) of a position measured at ``t`` about the prediction (see :meth:`Fit.error`)."""
        if self.sigma is None:
            return None
        gradient = _line_jacobian(self.p, np.array([self._tau(t)]))
        variance = gradient @ self.covariance @ gradient.T
        return math.sqrt(self.sigma ** 2 + max(float(np.trace(variance)) / 2, 0.0))

    def rate(self, t: float) -> tuple[float, float]:
        _, _, theta, v, a = self.p
        speed = (v + 2 * a * self._tau(t)) / self.scale
        return math.cos(theta) * speed, math.sin(theta) * speed


def _line_jacobian(p, tau: np.ndarray) -> np.ndarray:
    """Derivatives of the model positions (x of every point, then y) with respect to p."""
    _, _, theta, v, a = p
    c, s_ = math.cos(theta), math.sin(theta)
    along = v * tau + a * tau * tau
    ones, zeros = np.ones_like(tau), np.zeros_like(tau)
    dx = np.column_stack([ones, zeros, -s_ * along, c * tau, c * tau * tau])
    dy = np.column_stack([zeros, ones, c * along, s_ * tau, s_ * tau * tau])
    return np.vstack([dx, dy])


def fit_line(times, us, vs) -> LineFit | None:
    """Straight-path, constant-acceleration fit; None with fewer than three distinct times."""
    t = np.asarray(times, dtype=float)
    data = np.concatenate([np.asarray(us, dtype=float), np.asarray(vs, dtype=float)])
    n = len(t)
    if n < 3 or len(np.unique(t)) < 3:
        return None
    t0 = float(t.mean())
    half = float(np.ptp(t)) / 2
    scale = half if half > 0 else 1.0
    tau = (t - t0) / scale
    # Start from the orthogonal-regression line and the along-track polynomial on it.
    points = np.column_stack([data[:n], data[n:]])
    centre = points.mean(axis=0)
    offsets = points - centre
    direction = np.linalg.svd(offsets, full_matrices=False)[2][0] if np.any(offsets) else np.array([1.0, 0.0])
    along = np.linalg.lstsq(np.vander(tau, 3, increasing=True), offsets @ direction, rcond=None)[0]
    start = centre + direction * along[0]
    p = np.array([start[0], start[1], math.atan2(direction[1], direction[0]), along[1], along[2]])

    def model(q):
        along_track = q[3] * tau + q[4] * tau * tau
        return np.concatenate([q[0] + math.cos(q[2]) * along_track, q[1] + math.sin(q[2]) * along_track])

    for _ in range(50):  # Gauss–Newton; the problem is nearly linear, so a few steps suffice
        step = np.linalg.lstsq(_line_jacobian(p, tau), data - model(p), rcond=None)[0]
        p = p + step
        if np.max(np.abs(step)) < 1e-12 * (1.0 + np.max(np.abs(p))):
            break
    residual = data - model(p)
    free = 2 * n - 5
    sigma = covariance = None
    if free > 0:
        sigma = math.sqrt(float(residual @ residual) / free)
        jacobian = _line_jacobian(p, tau)
        covariance = sigma ** 2 * np.linalg.pinv(jacobian.T @ jacobian)
    return LineFit(t0, scale, p, covariance, sigma)


def _rss(fit, times, us, vs) -> float:
    """Sum of squared distances of the positions from the fit."""
    model = np.array([fit.at(t) for t in times])
    return float(np.sum((np.asarray(us) - model[:, 0]) ** 2 + (np.asarray(vs) - model[:, 1]) ** 2))


def fit_model(model: str, times, us, vs):
    """The fit for ``model``; "auto" takes the straight-line acceleration only when BIC clearly prefers it."""
    if model in POLY_DEGREE:
        return fit_track(times, us, vs, POLY_DEGREE[model])
    if model == "line_accel":
        return fit_line(times, us, vs)
    linear = fit_track(times, us, vs, 1)
    if linear is None or len(times) < AUTO_ACCEL_MIN:
        return linear
    accel = fit_line(times, us, vs)
    if accel is None:
        return linear
    count = 2 * len(times)

    def bic(fit, parameters):
        return count * math.log(max(_rss(fit, times, us, vs) / count, BIC_FLOOR)) + parameters * math.log(count)
    return accel if bic(accel, 5) < bic(linear, 4) - BIC_MARGIN else linear


def robust_fit(model: str, times, us, vs, needed: int, robust: bool = True, clip: float = CLIP_SIGMAS):
    """Fit ``model``; with ``robust``, repeatedly leave out positions further than ``clip`` σ from the fit.

    The scale is the median distance of all positions from the current fit. Clipping needs two positions more than the model's minimum and
    always keeps one more than it. Returns (fit, keep) with keep a mask.
    """
    times, us, vs = (np.asarray(a, dtype=float) for a in (times, us, vs))
    keep = np.ones(len(times), dtype=bool)
    fit = fit_model(model, times, us, vs)
    if fit is None or not robust or len(times) < needed + 2:
        return fit, keep
    for _ in range(ROBUST_ROUNDS):
        model_points = np.array([fit.at(t) for t in times])
        distance = np.hypot(us - model_points[:, 0], vs - model_points[:, 1])
        # The median over all positions: robust against the outliers, and it does not shrink as
        # positions are left out, which would clip ever more of an honest but jittery track.
        scale = max(float(np.median(distance)) / RAYLEIGH_MEDIAN, CLIP_FLOOR)
        new = distance <= clip * scale
        if new.sum() < needed + 1 or np.array_equal(new, keep):
            break
        refit = fit_model(model, times[new], us[new], vs[new])
        if refit is None:
            break
        fit, keep = refit, new
    return fit, keep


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


def _native_icrs(wcs) -> bool:
    # Keep the inexpensive numeric path for the many sampled points on an ICRS track.
    axes = wcs.wcs
    return (axes.radesys == "ICRS" and axes.lng >= 0 and axes.lat >= 0
            and axes.ctype[axes.lng].startswith("RA--") and axes.ctype[axes.lat].startswith("DEC-")
            and str(axes.cunit[axes.lng]) == str(axes.cunit[axes.lat]) == "deg")


def pixel_to_sky(wcs, x: float, y: float) -> tuple[float, float] | None:
    """Return ICRS RA and Dec in degrees, regardless of the native celestial axes."""
    try:
        if _native_icrs(wcs):
            world = wcs.pixel_to_world_values(x, y)
            lon, lat = float(world[wcs.wcs.lng]), float(world[wcs.wcs.lat])
        else:
            icrs = wcs.pixel_to_world(x, y).icrs
            lon, lat = float(icrs.ra.deg), float(icrs.dec.deg)
    except Exception:
        LOG.debug("无法换算天球坐标", exc_info=True)
        return None
    return (lon, lat) if math.isfinite(lon) and math.isfinite(lat) else None


def sky_to_pixel(wcs, lon: float, lat: float) -> tuple[float, float] | None:
    try:
        if _native_icrs(wcs):
            world = [0.0, 0.0]
            world[wcs.wcs.lng], world[wcs.wcs.lat] = lon, lat
            x, y = wcs.world_to_pixel_values(*world)
        else:
            from astropy.coordinates import SkyCoord
            x, y = wcs.world_to_pixel(SkyCoord(lon, lat, unit="deg", frame="icrs"))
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


def format_ra(degrees: float) -> str:
    """Right ascension as hh:mm:ss.ss."""
    centiseconds = round((degrees % 360.0) / 15.0 * 360000) % (24 * 360000)
    h, rest = divmod(centiseconds, 360000)
    m, s = divmod(rest, 6000)
    return f"{h:02d}:{m:02d}:{s // 100:02d}.{s % 100:02d}"


def format_dec(degrees: float) -> str:
    """Declination as ±dd:mm:ss.s."""
    sign = "-" if degrees < 0 else "+"
    deciseconds = round(abs(degrees) * 36000)
    d, rest = divmod(deciseconds, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}:{m:02d}:{s // 10:02d}.{s % 10}"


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
    lon: float | None = None  # ICRS RA and Dec, degrees
    lat: float | None = None
    radius: float = MANUAL_RADIUS
    snr: float | None = None
    r50: float | None = None  # half-light radius SEP measured, sizes the winpos window on other frames
    sep: dict | None = None  # SEP values (see sep_values); None for a click without a source
    az: float | None = None  # the target's azimuth and elevation (degrees), when lon/lat come from an alt-az
    el: float | None = None  # pointing (altaz_radec, 1.5.0)
    file_stamp: tuple[int, int] | None = None


def copy_position(position: Position) -> Position:
    return replace(position, sep=dict(position.sep) if position.sep else None)


def matches_plane(positions, sample) -> bool:
    """One track measures a single HDU/plane across files. An empty track has no binding."""
    first = next(iter(positions.values()), None)
    return (first is None or sample is None or
            (first.plane == sample.plane and (first.hdu is None or sample.hdu is None or first.hdu == sample.hdu)))


def discard_replaced(positions, frame=None, *, progress=None) -> int:
    """Reject stale measurements even when their files have not been revisited in the viewer."""
    removed = 0
    for path, position in list(positions.items()):
        if progress:
            progress.pulse("正在核对实测位置…")
        stamp = position.file_stamp
        if stamp is None:
            continue
        shown = getattr(frame, "file_stamp", None) if frame is not None and frame.path == path else None
        if stamp != file_stamp(path) or (shown is not None and shown != stamp):
            del positions[path]
            removed += 1
    return removed


def set_world(position: Position, wcs) -> Position:
    """Fill in the celestial position of ``position`` from its frame's ``wcs`` (None: no celestial position).

    A WCS altaz_radec derived from an alt-az pointing carries it as ``wcs.altaz``;
    the target's azimuth and elevation then come from there (1.5.0).
    """
    sky = pixel_to_sky(wcs, position.x, position.y) if wcs is not None else None
    position.lon, position.lat = sky if sky is not None else (None, None)
    pointing = getattr(wcs, "altaz", None) if sky is not None else None
    horizontal = pointing.horizontal(position.x, position.y) if pointing is not None else None
    position.az, position.el = horizontal if horizontal is not None else (None, None)
    return position


SKY_SOURCE = {"altaz": ("地平式指向", "altaz"), "wcs": ("WCS", "wcs"), "": ("", "")}


def sky_source(position: Position | None) -> str:
    """"altaz" (from the alt-az pointing), "wcs" (the frame's own WCS) or "" (no celestial position)."""
    if position is None or position.lon is None:
        return ""
    return "altaz" if position.az is not None else "wcs"


def sky_cells(position: Position | None) -> tuple[str, str]:
    """The table's RA/Dec cell and its tooltip."""
    source = sky_source(position)
    if not source:
        return "", ""
    text = f"{format_ra(position.lon)} {format_dec(position.lat)}"
    if source == "altaz":
        tip = (f"RA {position.lon:.6f}° · Dec {position.lat:+.6f}°（ICRS）\n"
               f"目标方位 {position.az:.5f}° · 高度 {position.el:.5f}°\n来源：帧头地平式指向（地平式赤经赤纬插件）")
    else:
        tip = f"RA {position.lon:.6f}° · Dec {position.lat:+.6f}°\n来源：帧头 WCS"
    return text, tip


@dataclass(frozen=True)
class Prediction:
    x: float
    y: float
    error: float | None  # 1σ per axis in pixels; None while the model has no spare positions
    t: float
    outside: bool = False  # projected centre is outside the selected image HDU

    @property
    def status(self) -> str:
        return "视场外" if self.outside else "预测"

    @property
    def export_status(self) -> tuple[str, str]:
        return self.status, "outside" if self.outside else "predicted"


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
    fit: Fit | LineFit | None = None
    outliers: tuple[Position, ...] = ()  # left out by robust fitting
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

    @property
    def model_text(self) -> str:
        """The model's name; for "auto", the one it chose."""
        if self.model == "auto" and self.fit is not None:
            return f"自动 → {MODEL_LABEL[self.fit.model]}"
        return MODEL_LABEL[self.model]

    def is_outlier(self, position: Position) -> bool:
        return any(p is position for p in self.outliers)

    def fit_flags(self) -> dict[Path, tuple[str, str]]:
        """CSV/TXT membership of the final fit, not the user's eligibility checkboxes."""
        flags = {p.path: ("是", "yes") for p in self.usable} if self.ok else {}
        flags.update({p.path: ("离群", "outlier") for p in self.outliers})
        return flags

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


def solve(positions: dict, sequence, frame_times: Callable[[Path], FrameTime], settings, *,
          index=None, progress=None) -> Solution:
    """Fit the ticked positions with the chosen model, time basis and coordinates."""
    model, coords = settings["model"], settings["coords"]
    needed = NEEDED[model]
    chosen = [p for p in positions.values() if p.use]
    notes = []
    basis, absolute = "index", False
    if settings["time_mode"] != "index":
        times = {}
        for p in chosen:
            if progress:
                progress.pulse("正在读取实测帧时间…")
            times[p.path] = frame_times(p.path)
        missing = [p.path for p in chosen if times[p.path].t is None]
        if missing:
            more = f" 等 {len(missing)} 帧" if len(missing) > 1 else ""
            notes.append(f"{missing[0].name}{more} 无曝光时刻（{times[missing[0]].note}），已改用等间隔")
        elif len({t.absolute for t in times.values()}) > 1:
            notes.append("绝对时刻和相对秒数不能混用，已改用等间隔")
        else:
            basis = "time"
            absolute = all(times[p.path].absolute for p in chosen)

            def time_of(path):
                found = times[path] if path in times else frame_times(path)
                return found.t if found.absolute == absolute else None
            if len({times[p.path].mid for p in chosen}) > 1:
                notes.append("部分帧缺少曝光时长，未换算到曝光中点")
    if basis == "index":
        if index is None:
            index = {path: i for i, path in enumerate(sequence)}
        time_of = index.get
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
    solution.fit, keep = robust_fit(model, [time_of(p.path) for p in usable], [u for u, _ in points],
                                    [v for _, v in points], needed, settings["robust"], settings["clip"])
    if solution.fit is None:
        solution.reason = "参与拟合的位置时刻重复，无法拟合"
        return solution
    solution.usable = [p for p, kept in zip(usable, keep) if kept]
    solution.outliers = tuple(p for p, kept in zip(usable, keep) if not kept)
    residuals = {}
    for position in positions.values():
        if progress:
            progress.pulse("正在计算轨迹残差…")
        t, here = time_of(position.path), solution.coordinates(position)
        if t is not None and here is not None:
            u, v = solution.fit.at(t)
            residuals[position.path] = math.hypot(here[0] - u, here[1] - v)
    solution.residuals = residuals
    return solution


def in_image(shape: tuple[int, int], x: float, y: float) -> bool:
    """Zero-based pixel centres, including the half pixel up to each image edge."""
    height, width = shape
    return -0.5 <= x < width - 0.5 and -0.5 <= y < height - 0.5


def predict(solution: Solution | None, path: Path, wcs=None, *, shape=None, t=None) -> Prediction | None:
    """Where the model puts the target on ``path`` (a frame with ``wcs`` on the sky)."""
    if solution is None or not solution.ok:
        return None
    if t is None:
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
    return Prediction(point[0], point[1], error, t, outside=shape is not None and not in_image(shape, *point))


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


def search_image(data, prediction, centroid, settings, track_r50) -> Search:
    """Search one image for a target and accept only an in-frame centroid."""
    radius = search_radius(prediction, settings["radius"])
    if prediction.outside or not in_image(data.shape, prediction.x, prediction.y):
        return Search(prediction, radius, None, "预测位置在图像之外")
    if settings["winpos"]:
        result = centroid.refine_at(data, prediction.x, prediction.y, r50=track_r50(), max_offset=radius)
    else:
        result = centroid.measure_at(data, prediction.x, prediction.y, max_offset=radius)
    if result is None:
        return Search(prediction, radius, None, "质心服务已停用")
    if not result.ok:
        return Search(prediction, radius, result, result.reason)
    if not in_image(data.shape, result.x, result.y):
        return Search(prediction, radius, result, "测得的质心在图像之外")
    offset = math.hypot(result.x - prediction.x, result.y - prediction.y)
    if offset > radius:
        return Search(prediction, radius, result, f"离预测 {offset:.1f} px，超出搜索半径 {radius:.1f} px")
    return Search(prediction, radius, result)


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
    """Read exactly the requested plane. Browsing may clamp an index; measuring must not."""
    from astropy.io import fits
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            if hdu is None:
                hdu = next(i for i, h in enumerate(hdul) if h.is_image and len(h.shape) >= 2 and all(h.shape))
            image = hdul[hdu]
            if not image.is_image or len(image.shape) < 2 or not all(image.shape):
                raise ValueError("该 HDU 没有图像")
            leading = image.shape[:-2]
            if not 0 <= plane < math.prod(leading):
                raise ValueError(f"缺少第 {plane + 1} 个平面")
            index = tuple(int(i) for i in np.unravel_index(plane, leading)) if leading else ()
            return np.asarray(image.section[index + (slice(None), slice(None))], dtype=np.float64), hdu


def file_stamp(path: Path):
    try:
        info = os.stat(path)
        return info.st_mtime_ns, info.st_size
    except OSError:
        return None


class HeaderCache:
    """Headers (and WCS) of the sequence's files, read once per file version.

    ``pointing`` (1.5.0) returns the altaz_radec service, or None while it is not
    installed: files whose header has no celestial WCS then get the one it derives
    from the telescope's alt-az pointing, kept until its ``key()`` changes.
    """

    def __init__(self, pointing: Callable[[], object] | None = None):
        self._entries: dict = {}
        self._pointing = pointing

    def _entry(self, path: Path, hdu: int | None):
        stamp = file_stamp(path)
        if stamp is None:
            return None
        key = (path, hdu)
        entry = self._entries.get(key)
        if entry is None or entry["stamp"] != stamp:
            cards = _read_cards(path, hdu)
            resolved = (path, cards[1]) if hdu is None and cards is not None else None
            existing = self._entries.get(resolved) if resolved is not None else None
            if existing is not None and existing["stamp"] == stamp:
                entry = existing
            else:
                entry = {"stamp": stamp, "cards": cards}
                if resolved is not None:
                    self._entries[resolved] = entry
            self._entries[key] = entry
        return entry

    def cards(self, path: Path, hdu: int | None) -> Cards | None:
        entry = self._entry(path, hdu)
        return entry["cards"][0] if entry is not None and entry["cards"] is not None else None

    def wcs(self, path: Path, hdu: int | None):
        """The file's celestial WCS: its header's, else one from its alt-az pointing; None without either."""
        entry = self._entry(path, hdu)
        if entry is None or entry["cards"] is None:
            return None
        if "wcs" not in entry:
            entry["wcs"] = celestial_wcs(entry["cards"][0].image)
        if entry["wcs"] is not None:
            return entry["wcs"]
        service = self.pointing_service()
        if service is None:
            return None
        key = service.key()
        if entry.get("pointing_key") != key:
            entry["pointing_wcs"], entry["pointing_key"] = service.wcs(entry["cards"][0]), key
        return entry["pointing_wcs"]

    def prefetch(self, paths, hdu: int | None) -> None:
        """Derive the alt-az WCS of many files in one go (one Astropy call), before working through them."""
        service = self.pointing_service()
        if service is None:
            return
        key, todo = service.key(), []
        for path in paths:
            entry = self._entry(path, hdu)
            if entry is None or entry["cards"] is None:
                continue
            if "wcs" not in entry:
                entry["wcs"] = celestial_wcs(entry["cards"][0].image)
            if entry["wcs"] is None and entry.get("pointing_key") != key:
                todo.append(entry)
        if todo:
            for entry, wcs in zip(todo, service.wcs_many([e["cards"][0] for e in todo])):
                entry["pointing_wcs"], entry["pointing_key"] = wcs, key

    def pointing_service(self):
        if self._pointing is None:
            return None
        try:
            return self._pointing()
        except Exception:
            LOG.debug("无法取得地平式指向服务", exc_info=True)
            return None

    def shape(self, path: Path, hdu: int | None) -> tuple[int, int] | None:
        cards = self.cards(path, hdu)
        if cards is None or cards.image is None:
            return None
        width, height = cards.image.get("NAXIS1"), cards.image.get("NAXIS2")
        if (isinstance(width, int) and not isinstance(width, bool) and width > 0
                and isinstance(height, int) and not isinstance(height, bool) and height > 0):
            return (height, width)
        return None

    def prediction(self, solution, path: Path, hdu: int | None, *, frame=None, wcs=None) -> Prediction | None:
        if solution is None or not solution.ok:
            return None
        t = solution.time_of(path)
        if t is None:
            return None
        if frame is not None and frame.path == path:
            if not frame.is_fits or frame.data is None:
                return None
            shape = frame.data.shape
            hdu = frame.hdu
            if wcs is None:
                wcs = frame.wcs
        else:
            shape = self.shape(path, hdu)
        if wcs is None and solution.coords == "sky":
            wcs = self.wcs(path, hdu)
        return predict(solution, path, wcs, shape=shape, t=t)

    def drop_outside_detections(self, positions: dict[Path, Position], *, progress=None) -> int:
        """Discard previously auto-measured coordinates that cannot lie on their own image."""
        invalid = []
        for path, position in positions.items():
            if progress:
                progress.pulse("正在核对图像范围…")
            if position.kind == "auto":
                shape = self.shape(path, position.hdu)
                if shape is not None and not in_image(shape, position.x, position.y):
                    invalid.append(path)
        for path in invalid:
            del positions[path]
        return len(invalid)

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


# ------------------------------------------------------------ SEP values

SEP_KEYS = ("flux", "flux_err", "snr", "peak", "background", "rms", "r50", "fwhm", "a", "b", "theta", "npix", "aperture_flags")
SHAPE_KEYS = ("peak", "r50", "fwhm", "a", "b", "theta", "npix")  # winpos from a prediction does not measure these
METHOD_TEXT = {"extract": "提取", "winpos": "winpos"}


def sep_values(result) -> dict:
    """What SEP measured for a position: photometry, background and shape, and how it was found.

    "extract": sep.extract, then winpos (a click, or detection with winpos
    re-detection off). "winpos": winpos straight from the prediction; its
    window size came from the track, so r50, FWHM and the shape stay empty.
    """
    winpos = result.a is None
    values = {key: getattr(result, key, None) for key in SEP_KEYS}
    if winpos:
        values.update(dict.fromkeys(SHAPE_KEYS))
    values["method"] = "winpos" if winpos else "extract"
    return values


def sep_cells(position) -> tuple[str, str, str, str]:
    """Flux, SNR and FWHM texts for a table row, and a tooltip with every SEP value."""
    sep = position.sep if position is not None else None
    if not sep:
        return "", "", "", "手动：未找到源，没有 SEP 测量" if position is not None else ""
    flux = "" if sep.get("flux") is None else f"{sep['flux']:.5g}"
    snr = "" if sep.get("snr") is None else f"{sep['snr']:.1f}"
    fwhm = "—" if sep.get("fwhm") is None else f"{sep['fwhm']:.2f}"
    lines = []
    if sep.get("flux") is not None:
        error = f" ± {sep['flux_err']:.3g}" if sep.get("flux_err") is not None else ""
        lines.append(f"流量 {sep['flux']:.6g}{error}（SNR {snr}）")
    if sep.get("peak") is not None:
        lines.append(f"峰值 {sep['peak']:.6g}")
    if sep.get("background") is not None:
        rms = f"，rms {sep['rms']:.4g}" if sep.get("rms") is not None else ""
        lines.append(f"背景 {sep['background']:.6g}{rms}")
    if sep.get("r50") is not None:
        lines.append(f"r50 {sep['r50']:.2f} px · FWHM {sep['fwhm']:.2f} px")
    if sep.get("a") is not None:
        lines.append(f"椭圆 a {sep['a']:.2f} px, b {sep['b']:.2f} px, θ {sep['theta']:.1f}°")
    if sep.get("npix") is not None:
        lines.append(f"像素数 {sep['npix']}")
    if sep.get("method") == "winpos":
        lines.append("方式：winpos，从预测位置求窗口质心；窗口取轨迹的 r50，不测形状")
    else:
        lines.append("方式：sep.extract 提取后 winpos")
    if sep.get("aperture_flags"):
        flux += " *"
        lines.append(aperture_warning(sep))
    return flux, snr, fwhm, "\n".join(lines)


def aperture_warning(sep):
    flags = sep.get("aperture_flags")
    if not flags:
        return ""
    return f"{'孔径截断' if flags & 16 else '孔径异常'}（SEP 标志 {flags}）"


def flux_text(position) -> str | None:
    sep = position.sep if position is not None else None
    if not sep or sep.get("flux") is None:
        return None
    error = f" ± {sep['flux_err']:.3g}" if sep.get("flux_err") is not None else ""
    snr = f" · SNR {sep['snr']:.1f}" if sep.get("snr") is not None else ""
    return f"{sep['flux']:.5g}{error}{snr} {aperture_warning(sep)}".rstrip()


# ---------------------------------------------------------------- export

@dataclass(frozen=True)
class Column:
    """A column of an exported table: its CSV header, its TXT name and whether its values are numbers."""

    csv: str
    txt: str
    numeric: bool = True


EXPORT_FILTER = "CSV 文件 (*.csv);;文本表格 (*.txt)"
STATUS_CODE = {"click": "click", "auto": "auto", "manual": "manual"}


def export_columns(unit: str) -> list[Column]:
    """The columns of a track table; ``unit`` ("px" or "arcsec") is the residual's."""
    return [
        Column("序号", "frame"), Column("文件", "file", False), Column("状态", "status", False),
        Column("参与拟合", "in_fit", False), Column("时刻", "time", False), Column("MJD", "mjd"),
        Column("时刻来源", "time_source", False), Column("X", "x"), Column("Y", "y"),
        Column("RA_deg", "ra_deg"), Column("Dec_deg", "dec_deg"), Column("方位角_deg", "az_deg"),
        Column("高度角_deg", "el_deg"), Column("天球坐标来源", "sky_source", False), Column("预测X", "pred_x"),
        Column("预测Y", "pred_y"), Column("预测误差_px", "pred_err_px"), Column(f"残差_{unit}", f"residual_{unit}"),
        Column("检测方式", "method", False), Column("流量", "flux"), Column("流量误差", "flux_err"),
        Column("SNR", "snr"), Column("峰值", "peak"), Column("背景", "background"), Column("背景rms", "bkg_rms"),
        Column("r50_px", "r50_px"), Column("FWHM_px", "fwhm_px"), Column("a_px", "a_px"), Column("b_px", "b_px"),
        Column("theta_deg", "theta_deg"), Column("像素数", "npix"),
        Column("HDU", "hdu"), Column("平面", "plane"), Column("孔径标志", "aperture_flags"),
    ]


def export_cells(row, status: tuple[str, str], in_fit: tuple[str, str]) -> list[tuple[str, str]]:
    """(CSV text, TXT text) for each of :func:`export_columns` of a table row."""
    position, prediction, time = row.position, row.prediction, row.time
    if prediction is not None and prediction.outside:
        prediction = None

    def same(text):
        return text, text

    def number(value, spec):
        return same("" if value is None else format(value, spec))
    has_time = time is not None and time.t is not None
    if has_time:
        clock = format_clock(time.t, time.absolute, full=True)
        moment = (clock, clock.replace(" ", "T") if time.absolute else f"{time.t:.3f}")
    else:
        moment = same("")
    if time is None:
        source = ("等间隔", "index")
    elif has_time:
        source = (time.source, _ascii(time.source).replace(" ", "") or "header")
    else:
        source = (time.note, "none")
    sep = (position.sep or {}) if position is not None else {}
    lon = lat = az = el = None
    if position is not None and position.lon is not None:
        lon, lat, az, el = position.lon, position.lat, position.az, position.el
    return [
        same("" if row.number is None else str(row.number)), same(str(row.path)), status, in_fit, moment,
        number(time.t / DAY if has_time and time.absolute else None, ".9f"), source,
        number(position.x + 1 if position else None, ".3f"), number(position.y + 1 if position else None, ".3f"),
        number(lon, ".7f"), number(lat, ".7f"), number(az, ".6f"), number(el, ".6f"), SKY_SOURCE[sky_source(position)],
        number(prediction.x + 1 if prediction else None, ".3f"), number(prediction.y + 1 if prediction else None, ".3f"),
        number(prediction.error if prediction else None, ".3f"), number(row.residual, ".3f"),
        (METHOD_TEXT.get(sep.get("method"), ""), sep.get("method", "")),
        number(sep.get("flux"), ".6g"), number(sep.get("flux_err"), ".4g"), number(sep.get("snr"), ".2f"),
        number(sep.get("peak"), ".6g"), number(sep.get("background"), ".6g"), number(sep.get("rms"), ".4g"),
        number(sep.get("r50"), ".3f"), number(sep.get("fwhm"), ".3f"), number(sep.get("a"), ".3f"),
        number(sep.get("b"), ".3f"), number(sep.get("theta"), ".2f"), number(sep.get("npix"), "d"),
        number(position.hdu if position else None, "d"), number(position.plane + 1 if position else None, "d"),
        number(sep.get("aperture_flags"), "d"),
    ]


_ASCII = {"（": "(", "）": ")", "−": "-", "→": "->", "″": " arcsec", "°": " deg", "·": ","}


def _ascii(text: str) -> str:
    """``text`` for a TXT export, whose readers may assume the system code page: the symbols spelled out,
    anything else outside ASCII dropped."""
    for symbol, plain in _ASCII.items():
        text = text.replace(symbol, plain)
    return text.encode("ascii", "ignore").decode()


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _txt_cell(text: str, numeric: bool) -> str:
    if not text:
        return "nan" if numeric else "-"
    if any(c.isspace() or c == '"' for c in text):
        return '"' + text.replace('"', "'") + '"'
    return text


def write_table(stream, columns, rows, fmt: str, notes=(), progress=None) -> int:
    """Stream CSV directly. Spool TXT cells for alignment, without recomputing measurements."""
    count = 0
    if fmt == "csv":
        stream.write(",".join(_csv_field(c.csv) for c in columns) + "\r\n")
        for count, row in enumerate(rows, 1):
            if progress:
                progress.pulse(f"正在导出第 {count} 行…")
            stream.write(",".join(_csv_field(cell[0]) for cell in row) + "\r\n")
        return count

    header = [c.txt for c in columns]
    widths = [_display_width(cell) for cell in header]

    def line(cells, prefix):
        padded = []
        for cell, width, column in zip(cells, widths, columns):
            space = " " * (width - _display_width(cell))
            padded.append(space + cell if column.numeric else cell + space)
        stream.write((prefix + "  ".join(padded)).rstrip() + "\n")

    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+t", encoding="utf-8") as spool:
        for count, row in enumerate(rows, 1):
            if progress:
                progress.pulse(f"正在整理第 {count} 行…")
            cells = [_txt_cell(cell[1], c.numeric) for cell, c in zip(row, columns)]
            for i, cell in enumerate(cells):
                widths[i] = max(widths[i], _display_width(cell))
            spool.write(json.dumps(cells, ensure_ascii=False) + "\n")
        spool.seek(0)
        line(header, "# ")
        for i, row in enumerate(spool, 1):
            if progress:
                progress.pulse(f"正在写入第 {i} / {count} 行…")
            line(json.loads(row), "  ")
    for note in notes:
        stream.write(f"# {note}\n")
    return count


def table_text(columns, rows, fmt: str, notes=()) -> str:
    stream = io.StringIO(newline="")
    write_table(stream, columns, rows, fmt, notes)
    return stream.getvalue()


def fit_note(name: str, model: str, solution) -> str:
    """One ``#`` line of a TXT export about a track's fit (ASCII)."""
    fitted = solution.fit.model if solution.ok else None
    unit = "arcsec" if solution.coords == "sky" else "px"
    text = f"{_ascii(name) or 'track'}: model {model}->{fitted}" if model == "auto" and fitted else \
        f"{_ascii(name) or 'track'}: model {model}"
    text += f", {len(solution.usable) if solution.ok else 0} positions in the fit"
    if solution.outliers:
        text += f", {len(solution.outliers)} outliers"
    if solution.ok:
        if solution.fit.sigma is not None:
            text += f", residual sigma {solution.fit.sigma:.3f} {unit} per axis"
        text += f", speed {_ascii(rate_text(solution, solution.fit.t0))}"
    else:
        text += ", no fit"
    return text


def table_notes(plugin: str, settings, extra=()) -> list[str]:
    """``#`` lines after the data of a TXT export: what the columns mean (ASCII)."""
    unit = "arcsec" if settings["coords"] == "sky" else "px"
    return [
        f"AstroView Lite {plugin} export, {datetime.now():%Y-%m-%d %H:%M:%S} local time",
        "x, y, pred_x, pred_y: FITS pixels (from 1); ra_deg, dec_deg: ICRS from each frame's own WCS (sky_source wcs) "
        "or, without one, ICRS from its alt-az pointing (sky_source altaz; az_deg, el_deg: the target's azimuth "
        f"from north through east and elevation, as the header gives the pointing); residual_{unit}: distance from "
        "the track",
        "time, mjd: exposure time in UTC (keywords in time_source); time is in seconds when "
        "the header gives no date; missing with equal spacing (time_source index)",
        "status: click / auto (detected at the prediction) / manual (no source: the click itself) / predicted / "
        "outside (predicted centre outside this image) / crossing (shared source). "
        "in_fit is yes (used in final fit), no (unticked, unavailable or no fit) or outlier",
        "method: extract (sep.extract, then winpos) / winpos (from the prediction; peak, r50, fwhm, a, b, theta "
        "and npix are not measured); flux, flux_err, snr: SEP aperture photometry; background, bkg_rms: local",
        "read: astropy.io.ascii.read(path, format='commented_header', encoding='utf-8')",
        "HDU is zero-based. Plane is one-based. aperture_flags: SEP sum_circle bitmask (16 = truncated aperture).",
        *extra,
    ]


def pointing_notes(service, positions) -> list[str]:
    """altaz_radec's ``#`` lines when some of ``positions`` were placed on the sky from an alt-az pointing."""
    if service is None or not any(p.az is not None for p in positions):
        return []
    try:
        return [str(line) for line in service.notes()]
    except Exception:
        LOG.debug("无法取得地平式指向的说明", exc_info=True)
        return []


# Batch work deliberately does not ask every file for a date to decide which file to open next.
# The file list defines adjacency. The fit and the prediction still use each visited frame's clock.
MISS_LIMIT = 16


class Stopped(Exception):
    """Cancelled by the operator, a sequence change, or plugin deactivation."""


class BatchProgress:
    """Yield to Qt on a clock, including during setup, verification, cleanup and writing."""

    def __init__(self, context, title, alive=lambda: True):
        self.context = context
        self.paths = context.files().paths
        self.index = {p: i for i, p in enumerate(self.paths)}
        self.alive = alive
        self.dialog = QProgressDialog(title, "停止", 0, 0, context.dialog_parent())
        self.dialog.setWindowTitle(title)
        self.dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.dialog.setAutoClose(False)
        self.dialog.setAutoReset(False)
        self.dialog.setMinimumDuration(250)
        self.next_update = 0.0

    def __enter__(self):
        self.dialog.setValue(0)
        return self

    def pulse(self, label, *, force=False):
        now = time.monotonic()
        if not force and now < self.next_update:
            return
        self.next_update = now + .05
        self.dialog.setLabelText(label)
        # Until the modal dialog actually appears, keep any new edits out of the current batch.
        flags = QEventLoop.ProcessEventsFlag
        QApplication.processEvents(flags.AllEvents if self.dialog.isVisible() else flags.ExcludeUserInputEvents)
        if not self.alive() or self.dialog.wasCanceled():
            raise Stopped("已停止")
        if self.paths != self.context.files().paths:
            raise Stopped("文件列表已改变，已停止")

    def protected_inputs(self):
        for path in self.paths:
            self.pulse("正在核对保存位置…")
            yield path

    def __exit__(self, *_):
        self.dialog.close()
        self.dialog.deleteLater()


class TrackRun(BatchProgress):
    """Expand independently from all usable measurements, visiting each target/file pair once."""

    def __init__(self, context, alive, bounds, exhaustive):
        super().__init__(context, "跟踪移动目标", alive)
        self.start, self.end = bounds or (1, len(self.paths))
        self.exhaustive = exhaustive or bounds is not None
        self.visited = self.stopped_sides = self.checked = self.outside = 0
        self.unanchored = 0
        self.clocks = {}
        self.pending = {}

    def contains(self, path):
        i = self.index.get(path)
        return i is not None and self.start <= i + 1 <= self.end

    def pairs(self, targets):
        # Heap entries are the next file in one direction, not a list of every remaining frame.
        heap = []
        seen = [set() for _ in targets]
        lo, hi = max(0, self.start - 1), min(self.end, len(self.paths)) - 1
        if lo > hi:
            return
        for k, target in enumerate(targets):
            seeds = {self.index[p.path] for p in target.solution.usable if p.path in self.index}
            inside = {i for i in seeds if lo <= i <= hi}
            if not inside and not self.exhaustive:
                self.unanchored += 1
                continue
            seen[k].update(inside)
            for i in inside:
                for step in (-1, 1):
                    if lo <= i + step <= hi and i + step not in inside:
                        heap.append((1, i + step, k, step, 0))
            if not inside and self.exhaustive:
                step = -1 if seeds and min(seeds) > hi else 1
                heap.append((1, lo if step == 1 else hi, k, step, 0))
        heapq.heapify(heap)
        while heap:
            distance, i, k, step, misses = heapq.heappop(heap)
            target = targets[k]
            if i in seen[k] or not target.solution.ok:
                continue
            seen[k].add(i)
            path = self.paths[i]
            self.visited += 1
            self.pulse(f"已检查 {self.visited} 个位置 · 第 {i + 1} / {len(self.paths)} 帧 · {path.name}")
            if path not in target.positions and path not in target.dismissed:
                yield target, path
            held = target.positions.get(path)
            misses = 0 if held is not None and held.use else misses + 1
            j = i + step
            if lo <= j <= hi and j not in seen[k]:
                if not self.exhaustive and misses >= MISS_LIMIT:
                    self.stopped_sides += 1
                else:
                    heapq.heappush(heap, (distance + 1, j, k, step, misses))

    def should_refit(self, target):
        # Small tracks update per hit. Amortize full least squares on a long, well-sampled arc.
        count = self.pending.get(target, 0) + 1
        if count >= min(64, max(1, len(target.positions) // 32)):
            self.pending[target] = 0
            return True
        self.pending[target] = count
        return False

    def fit(self, target, time_of, settings):
        # Only intermediate fits reuse times, keyed by the version that supplied the pixels.
        # Initial and final fits validate every measurement against disk.
        def clock(path):
            if path not in target.positions:
                return time_of(path)
            p = target.positions[path]
            key = (path, p.hdu, p.file_stamp)
            if key not in self.clocks:
                self.clocks[key] = time_of(path)
            return self.clocks[key]

        return solve(target.positions, self.paths, clock, settings, index=self.index, progress=self)

    def summary(self):
        if self.unanchored:
            return f" · {self.unanchored} 个目标在当前序列没有起点，请补点或指定帧号"
        if self.stopped_sides:
            return f" · 连续 {MISS_LIMIT} 帧未命中，已停止向外扩展。远处再入画可补点或选全序列"
        return ""


def refresh_after_stop(tracker, alive):
    """Keep partial detections consistent even if Stop interrupted a refit."""
    if alive():
        with BatchProgress(tracker.context, "正在更新已测位置", alive) as progress:
            progress.dialog.setCancelButton(None)
            try:
                tracker.refresh(progress=progress)
            except Stopped:
                # A file-list change already schedules a refresh in the viewer.
                pass


class BatchControls(QWidget):
    """One-based inclusive file numbers, shared by both track editors."""

    def __init__(self, tracker, parent):
        super().__init__(parent)
        self.tracker = tracker
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.mode = QComboBox()
        self.mode.addItem("自动扩展", "auto")
        self.mode.addItem("指定帧号", "range")
        self.mode.addItem("全序列", "all")
        self.mode.setToolTip(f"自动从各目标的已测帧向前后扩展，每个方向连续 {MISS_LIMIT} 帧未命中就停止。"
                             "可能隔很久再次入画时，补标一个位置或选择指定帧号、全序列。")
        self.first, self.last = QSpinBox(), QSpinBox()
        self.to = QLabel("至")
        self.hint = QLabel(f"连续 {MISS_LIMIT} 帧未命中即停")
        self.empty = QCheckBox("导出时包含无位置帧")
        self.empty.setToolTip("默认只导出有位置的帧。勾选后生成范围内的完整帧表，含预测、视场外和空行，耗时较长。")
        for widget in (QLabel("范围"), self.mode, self.first, self.to, self.last, self.hint):
            layout.addWidget(widget)
        layout.addStretch(1)
        layout.addWidget(self.empty)
        self.mode.currentIndexChanged.connect(self.changed)
        self.first.valueChanged.connect(lambda n: self.last.setValue(max(n, self.last.value())))
        self.last.valueChanged.connect(lambda n: self.first.setValue(min(n, self.first.value())))
        self._paths = None
        self.sync()
        self.changed()

    def sync(self):
        paths = self.tracker._fit_paths
        if self._paths == paths:
            return
        self._paths = paths
        for box in (self.first, self.last):
            box.setRange(1, max(1, len(paths)))
        self.first.setValue(1)
        self.last.setValue(max(1, len(paths)))
        self.mode.setCurrentIndex(0)
        self.empty.setChecked(False)

    def changed(self):
        mode = self.mode.currentData()
        for widget in (self.first, self.to, self.last):
            widget.setVisible(mode == "range")
        self.hint.setVisible(mode != "range")
        self.hint.setText(f"连续 {MISS_LIMIT} 帧未命中即停" if mode == "auto" else "逐帧检查，不自动停止")
        self.parent().track_button.setText("跟踪全部帧" if mode == "all" else "跟踪目标")

    def bounds(self):
        if self.mode.currentData() == "range":
            return self.first.value(), self.last.value()
        return None

    def track(self):
        self.tracker.track_all(bounds=self.bounds(), exhaustive=self.mode.currentData() == "all")

    def export(self):
        self.tracker.export_table(bounds=self.bounds(), include_empty=self.empty.isChecked())


def export_paths(positions, paths, index, bounds, include_empty):
    """Preserve original file numbers. Only the diagnostic table visits unmeasured files."""
    first, last = bounds or (1, len(paths))
    if include_empty:
        for i in range(max(0, first - 1), min(len(paths), last)):
            yield paths[i], i + 1
    else:
        for i in sorted(index[p] for p in positions if p in index):
            if first <= i + 1 <= last:
                yield paths[i], i + 1
    if bounds is None:
        for path in positions:
            if path not in index:
                yield path, None


def save_table(context, caption: str, suggested: Path, columns=(), rows=(), notes=(), *,
               prepare=None, alive=lambda: True) -> Path | None:
    """Ask for a destination before fitting, reading any rows, or opening a temporary file."""
    target = context.ask_save_path(caption, suggested, EXPORT_FILTER)
    if target is None:
        return None
    from astroview_lite.plugin_api import atomic_output
    appended = not target.suffix
    if appended:
        target = target.with_suffix(".csv")
    if target.suffix.lower() not in (".csv", ".txt"):
        context.toast("请使用 .csv 或 .txt 扩展名")
        return None
    fmt = target.suffix[1:].lower()
    try:
        with BatchProgress(context, caption, alive) as progress:
            progress.pulse("正在准备导出…")
            if prepare:
                columns, rows, notes = prepare(progress)
            with atomic_output(target, protected=progress.protected_inputs(), appended=appended) as temp:
                with temp.open("w", encoding="utf-8-sig" if fmt == "csv" else "utf-8", newline="") as stream:
                    count = write_table(stream, columns, rows, fmt, notes, progress)
                if not count:
                    raise ValueError("所选范围内没有可导出的位置")
                progress.pulse(f"已写入 {count} 行…", force=True)
    except Stopped as exc:
        context.toast(f"{exc}，未保存导出文件")
        return None
    except (OSError, ValueError) as exc:
        context.toast(f"无法写入 {target.name}：{exc}")
        return None
    context.toast(f"已导出 {count} 行到 {target.name}")
    return target


# --------------------------------------------------------------- the plugin

class MovingTargetTracker(QObject):
    """One track per window: its positions, the fitted model, overlays, HUD and panel."""

    time_rules_changed = Signal()
    pointing_rules_changed = Signal()

    def __init__(self, context, centroid):
        super().__init__(context.dialog_parent())
        self.context = context
        self.centroid = centroid
        self.settings = self._read_settings()
        self.positions: dict[Path, Position] = {}
        self.force_index = False
        self.disabled = False
        self.busy = False
        self.dismissed: set[Path] = set()  # files whose target the user removed: not detected again
        self.headers = HeaderCache(self.pointing_service)
        self.solution: Solution | None = None
        self._fit_paths: tuple[Path, ...] = ()
        self.preview: Search | None = None  # winpos re-detection on the frame shown, when not fitted
        self.panel: TrackPanel | None = None
        self.multi = None  # multi_target, which takes over M, Shift+M and the HUD while its mode is on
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
        if callable(getattr(context, "on_files_changed", None)):
            context.on_files_changed(self._files_changed)
        if callable(getattr(context, "on_plugins_changed", None)):
            context.on_plugins_changed(self._plugins_changed)
        self.refresh()
        unsubscribe = centroid.subscribe_picks(self._on_sep_pick)
        if hasattr(context, "on_disable"):
            context.on_disable(unsubscribe)
            context.on_disable(lambda: setattr(self, "disabled", True))
            context.on_disable(lambda: self.panel.close() if self.panel else None)
        parent = context.dialog_parent()
        if parent is not None:
            parent.destroyed.connect(unsubscribe)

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
        changed = {key for key in updated if updated[key] != self.settings[key]}
        if not changed:
            return
        self.settings = updated
        self.context.set_setting(SETTINGS_KEY, json.dumps(updated))
        if changed & TIME_KEYS:
            self.force_index = False
            if self.multi is not None:
                for target in self.multi.targets:
                    target.force_index = False
            self.time_rules_changed.emit()
        if self.multi_active:  # the settings are shared: multi_target applies them to its targets
            self.hud_action.setChecked(updated["hud"])
            self.multi.settings_changed(changed)
            return
        if changed == {"link_sep_picks"}:
            if self.panel is not None and self.panel.isVisible():
                self.panel.refresh()
            return
        self.hud_action.setChecked(updated["hud"])
        if changed & TIME_KEYS:  # altaz_radec converts at the exposure times these settings give
            self.update_world(self.positions.values())
        self.solution = self._solve()
        self._detect_here()  # a new prediction, method or radius: try the frame shown again (自动优化 only)
        self.refresh()

    # --------------------------------------------------------------- frames
    def _hdu_of(self, path: Path) -> int | None:
        position = self.positions.get(path) or next(iter(self.positions.values()), None)
        if position is not None:
            return position.hdu
        frame = self.context.frame()
        if frame is not None and frame.is_fits:
            return frame.hdu
        return None

    def frame_time(self, path: Path) -> FrameTime:
        return frame_time(self.headers.cards(path, self._hdu_of(path)), self.settings)

    def wcs_of(self, path: Path):
        frame = self.context.frame()
        if (frame is not None and frame.path == path and frame.is_fits and frame.wcs is not None
                and matches_plane(self.positions, frame)):
            return frame.wcs
        return self.headers.wcs(path, self._hdu_of(path))

    def pointing_service(self):
        """altaz_radec, when installed and running: WCS from the alt-az pointing of frames without one (1.5.0)."""
        try:
            service = self.context.service("altaz_radec")
        except LookupError:
            return None
        alive = getattr(service, "alive", None)
        return service if callable(getattr(service, "wcs", None)) and (alive is None or alive()) else None

    def frame_wcs(self, frame):
        """The celestial WCS of ``frame`` (a FrameView): its header's, else one from its alt-az pointing."""
        if frame is None or not frame.is_fits:
            return None
        if frame.wcs is not None:
            return frame.wcs
        return self.headers.wcs(frame.path, frame.hdu)

    def fit_wcs(self, frame):
        """What predictions on ``frame`` need: its WCS on the sky, nothing in pixels (saves deriving one)."""
        return self.frame_wcs(frame) if self.settings["coords"] == "sky" else None

    def _solve(self, progress=None) -> Solution:
        self._fit_paths = progress.paths if progress else self.context.files().paths
        removed = discard_replaced(self.positions, progress=progress)
        if removed:
            self.context.toast(f"文件已变化，移除 {removed} 个失效位置")
        settings = {**self.settings, "time_mode": "index"} if self.force_index else self.settings
        return solve(self.positions, self._fit_paths, self.frame_time, settings,
                     index=progress.index if progress else None, progress=progress)

    def prediction(self, path: Path) -> Prediction | None:
        frame = self.context.frame()
        if frame is not None and frame.path == path and not matches_plane(self.positions, frame):
            return None
        return self.headers.prediction(self.solution, path, self._hdu_of(path), frame=frame)

    def search_radius(self, prediction: Prediction) -> float:
        return search_radius(prediction, self.settings["radius"])

    def bind_measurement(self, position: Position, wcs) -> Position:
        frame = self.context.frame()
        position.file_stamp = (getattr(frame, "file_stamp", None) if frame is not None and frame.path == position.path
                               else file_stamp(position.path))
        return set_world(position, wcs)

    def update_world(self, positions) -> int:
        """Convert ``positions`` again after altaz_radec's settings (or the exposure times) changed.

        Only positions from an alt-az pointing, or without a celestial position,
        are touched; a frame's own WCS does not change. Returns how many changed.
        """
        todo = [p for p in positions if p.az is not None or p.lon is None]
        for hdu in {p.hdu for p in todo}:
            self.headers.prefetch([p.path for p in todo if p.hdu == hdu], hdu)
        changed = 0
        for position in todo:
            wcs = self.headers.wcs(position.path, position.hdu)
            if wcs is not None or position.az is not None:
                before = (position.lon, position.lat)
                set_world(position, wcs)
                changed += (position.lon, position.lat) != before
        return changed

    def pointing_changed(self) -> None:
        """altaz_radec's orientation, scale, site or refraction changed: follow it (1.5.0)."""
        if self.multi_active:
            follow = getattr(self.multi, "pointing_changed", None)
            if callable(follow):
                follow()
            return
        self.update_world(self.positions.values())
        self.solution = self._solve()
        self._detect_here()
        self.refresh()

    # ------------------------------------------------------------- marking
    def start_mark(self) -> None:
        if self.multi_active:
            self.multi.start_mark()
            return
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
        if self.disabled or frame is None or not frame.is_fits or frame.data is None:
            return None
        result = self.centroid.measure_current(x, y)
        return self._record_mark(frame, result) if result is not None else None

    def _on_sep_pick(self, frame, result) -> None:
        if not self.multi_active and self.settings["link_sep_picks"] and result is not None and result.ok:
            self._record_mark(frame, result)

    def _record_mark(self, frame, result) -> Position | None:
        if not matches_plane(self.positions, frame):
            self.context.toast("当前 HDU 或平面与轨迹不一致，请新建轨迹或目标")
            return None
        if result.ok:
            position = Position(frame.path, result.x, result.y, "click", hdu=frame.hdu, plane=frame.plane,
                                radius=result.radius(), snr=result.snr, r50=result.r50, sep=sep_values(result))
        else:
            position = Position(frame.path, *result.click, "manual", hdu=frame.hdu, plane=frame.plane)
            self.context.toast(f"未找到源，按单击位置记录（{result.reason}）")
        self.positions[frame.path] = self.bind_measurement(position, self.frame_wcs(frame))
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
        self.force_index = False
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
        return search_image(data, prediction, self.centroid, self.settings, self.track_r50)

    def _detect(self, path: Path, data: np.ndarray, wcs, hdu: int | None, plane: int,
                prediction: Prediction) -> Position | None:
        """The target near its predicted position on ``path``; None when the prediction finds nothing."""
        found = self.search(data, prediction)
        if not found.ok:
            return None
        result = found.result
        position = Position(path, result.x, result.y, "auto", hdu=hdu, plane=plane,
                            radius=result.radius(), snr=result.snr, r50=result.r50, sep=sep_values(result))
        return self.bind_measurement(position, wcs)

    def _preview(self) -> Search | None:
        """With winpos re-detection on: the search on the frame shown when it has no position.

        With 自动优化 off it is drawn and listed but not fitted; with it on, a
        successful search is already a position, so this only explains a miss.
        """
        frame = self.context.frame()
        if (not self.settings["winpos"] or frame is None or not frame.is_fits
                or frame.data is None or frame.path in self.positions or frame.path in self.dismissed):
            return None
        prediction = self.prediction(frame.path)
        return self.search(frame.data, prediction) if prediction is not None and not prediction.outside else None

    def _detect_here(self) -> Position | None:
        frame = self.context.frame()
        if (not self.settings["auto"] or frame is None or not frame.is_fits or frame.data is None
                or frame.path in self.positions or frame.path in self.dismissed
                or self.solution is None or not self.solution.ok):
            return None
        prediction = self.prediction(frame.path)
        if prediction is None or prediction.outside:
            return None
        found = self._detect(frame.path, frame.data, self.frame_wcs(frame), frame.hdu, frame.plane, prediction)
        if found is not None:
            self.positions[frame.path] = found
            self.solution = self._solve()
        return found

    def _frame_changed(self) -> None:
        discard_replaced(self.positions, self.context.frame())
        if self.multi_active:
            self._stand_down()
            return
        self.solution = self._solve()
        self._detect_here()
        self.refresh()

    def _files_changed(self) -> None:
        if not self.multi_active and self.context.files().paths != self._fit_paths:
            self.refresh()

    # ------------------------------------------------------- multi_target
    def attach_multi(self, multi) -> None:
        """Let multi_target take over marking, the panel and the HUD while its mode is on (1.4.0).

        ``multi`` provides alive(), enter(carried), leave(), settings_changed(changed),
        start_mark(), open_panel() and panel_visible(). The mode is remembered
        in the setting "multi" (on by default).
        """
        self.multi = multi
        if self.multi_active:
            self._stand_down()
            multi.enter(self._carry())
        elif self.panel is not None and self.panel.isVisible():
            self.panel.refresh()

    @property
    def multi_active(self) -> bool:
        return self.multi is not None and self.settings["multi"] and self.multi.alive()

    def _carry(self) -> tuple[dict, set]:
        return {path: copy_position(p) for path, p in self.positions.items()}, set(self.dismissed)

    def _stand_down(self) -> None:
        """Hide this plugin's marks and HUD on the frame shown (multi_target draws its own)."""
        if self.context.frame() is not None:
            self.context.overlay().clear()
        self.preview = None
        self.hud.set_visible(False)
        if self.panel is not None and self.panel.isVisible():
            self.panel.close()

    def set_multi(self, on: bool) -> bool:
        """Switch to multi_target's targets or back to the single track; the positions go along.

        On: the single track becomes one of the targets (the same one each time).
        Off: the target selected there becomes the single track. An open panel
        is replaced by the other mode's. False when multi_target is not there.
        """
        if self.multi is None or not self.multi.alive():
            return False
        if bool(on) == self.multi_active:
            return True
        self.settings = {**self.settings, "multi": bool(on)}
        self.context.set_setting(SETTINGS_KEY, json.dumps(self.settings))
        if on:
            reopen = self.panel is not None and self.panel.isVisible()
            self._stand_down()
            self.multi.enter(self._carry())
            if reopen:
                self.multi.open_panel()
        else:
            reopen = self.multi.panel_visible()
            carried = self.multi.leave()
            positions, dismissed = carried if carried is not None else ({}, set())
            self.positions = {path: copy_position(p) for path, p in positions.items()}
            self.dismissed = set(dismissed)
            self.force_index = bool(carried and self.multi.linked and self.multi.linked.force_index)
            self.refresh()
            if reopen:
                self.open_panel()
        return True

    def _plugins_changed(self) -> None:
        if self.multi is not None and not self.multi.alive() and self.settings["multi"]:
            self.refresh()  # multi_target was switched off: show the single track again

    def track_all(self, *, bounds=None, exhaustive=False) -> tuple[int, int]:
        """Follow the measured arc in both directions, or check an explicit inclusive frame range."""
        if self.disabled or self.busy:
            return 0, 0
        frame = self.context.frame()
        if frame is not None and frame.is_fits and not matches_plane(self.positions, frame):
            self.context.toast("请切回轨迹所在的 HDU 和平面再检测")
            return 0, 0
        checked = outside = unreadable = removed = 0
        original_count = len(self.positions)
        added = {}
        stopped = ""
        self.busy = True
        try:
            with TrackRun(self.context, lambda: not self.disabled, bounds, exhaustive) as run:
                run.pulse("正在检查实测帧…")
                removed = self.headers.drop_outside_detections(self.positions, progress=run)
                self.solution = self._solve(run)
                if not self.solution.ok:
                    self._display_solution()
                    self.context.toast(self.solution.reason or "还不能预测")
                    return 0, 0
                first = self.solution.usable[0]
                hdu, plane = first.hdu, first.plane
                settings = {**self.settings, "time_mode": "index"} if self.force_index else self.settings
                for _, path in run.pairs([self]):
                    stamp = file_stamp(path)
                    prediction = self.headers.prediction(self.solution, path, hdu)
                    if prediction is None:
                        continue
                    if prediction.outside:
                        outside += 1
                        continue
                    try:
                        data, used_hdu = read_plane(path, hdu, plane)
                    except Exception as exc:
                        unreadable += 1
                        LOG.info("跳过 %s：%s", path, exc)
                        continue
                    if not in_image(data.shape, prediction.x, prediction.y):
                        outside += 1
                        continue
                    wcs = self.headers.wcs(path, used_hdu) if self.settings["coords"] == "sky" else None
                    checked += 1
                    position = self._detect(path, data, wcs, used_hdu, plane, prediction)
                    if position is not None:
                        if wcs is None:
                            set_world(position, self.headers.wcs(path, used_hdu))
                        if stamp is None or file_stamp(path) != stamp:
                            unreadable += 1
                            continue
                        position.file_stamp = stamp
                        self.positions[path] = added[path] = position
                        if run.should_refit(self):
                            self.solution = run.fit(self, self.frame_time, settings)
                self.refresh(progress=run)
        except Stopped as exc:
            stopped = str(exc)
            if added or len(self.positions) != original_count:
                refresh_after_stop(self, lambda: not self.disabled)
        finally:
            self.busy = False
        found = sum(self.positions.get(p) is value for p, value in added.items())
        note = f"，视场外跳过 {outside} 帧" if outside else ""
        if unreadable:
            note += f"，缺少平面或无法读取 {unreadable} 帧"
        if removed:
            note += f"，移除 {removed} 个越界自动位置"
        suffix = f" · {stopped}" if stopped else run.summary()
        self.context.toast(f"检测到 {found} 帧（搜索了 {checked} 帧{note}）{suffix}")
        return found, checked

    # ------------------------------------------------------------- display
    def refresh(self, *, progress=None) -> None:
        if self.multi_active:
            self._stand_down()
            return
        self.solution = self._solve(progress)
        self._display_solution()

    def _display_solution(self):
        self.preview = self._preview()
        self._draw()
        self._update_hud()
        if self.panel is not None and self.panel.isVisible():
            self.panel.refresh()

    def _track_points(self, frame) -> list[tuple[float, float]]:
        solution = self.solution
        times = [solution.time_of(p.path) for p in solution.usable]
        if frame is not None:
            t = solution.time_of(frame.path)
            if t is not None:
                times.append(t)
        start, stop = min(times), max(times)
        if stop <= start:
            return []
        wcs = self.fit_wcs(frame)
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
        if not frame.is_fits or not matches_plane(self.positions, frame):
            return
        solution = self.solution
        wcs = self.fit_wcs(frame)
        if solution.ok:
            points = self._track_points(frame)
            if len(points) >= 2:
                overlay.add_line(points, TRACK_COLOR, 1.2)
        for position in self._other_marks(frame.path):
            point = self._on_frame(position, wcs)
            if point is not None:
                overlay.add_circle(*point, 1.0, OTHER_COLOR, 1.0)
        if self.preview is not None and self.preview.ok:
            found = self.preview.result
            overlay.add_circle(found.x, found.y, found.radius(), COLORS["auto"], 1.5, dashed=True)
        prediction = self.prediction(frame.path)
        if prediction is not None and not prediction.outside:
            overlay.add_circle(prediction.x, prediction.y, self.search_radius(prediction), PREDICTION_COLOR, 1.2,
                               dashed=True)
            overlay.add_cross(prediction.x, prediction.y, 7.0, PREDICTION_COLOR, 1.5)
        position = self.positions.get(frame.path)
        if position is not None:
            color = COLORS[self.status_key(position)]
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
        outliers = f"，离群 {len(solution.outliers)} 个" if solution.outliers else ""
        rows = [("模型", f"{solution.model_text} · {len(solution.usable)} 个位置（至少 {solution.needed} 个）{outliers}"),
                ("时刻", self.time_text(frame.path if frame is not None else None))]
        if not solution.ok:
            rows.append(("状态", solution.reason))
        rows.extend(("注意", note) for note in solution.notes[:2])
        rows.append(("", ""))
        if frame is None:
            rows.append(("本帧", "没有图像"))
            return rows
        if not matches_plane(self.positions, frame):
            rows.append(("本帧", "轨迹位于其他 HDU 或平面"))
            return rows
        position = self.positions.get(frame.path)
        prediction = self.prediction(frame.path)
        if position is not None:
            status = self.status_text(position)
        elif prediction is not None:
            status = prediction.status
        else:
            status = "—"
        rows.append(("本帧", status))
        if position is not None:
            rows.append(("位置", f"{position.x + 1:.2f}, {position.y + 1:.2f}"))
            if position.lon is not None:
                rows.append(("赤经赤纬", sky_cells(position)[0]))
        if prediction is not None and not prediction.outside:
            error = f" ± {prediction.error:.2f}" if prediction.error is not None else ""
            rows.append(("预测", f"{prediction.x + 1:.2f}, {prediction.y + 1:.2f}{error}"))
        if position is not None and solution.residuals and frame.path in solution.residuals:
            rows.append(("残差", f"{solution.residuals[frame.path]:.2f} {solution.unit}"))
        flux = flux_text(position)
        if flux is not None:
            rows.append(("流量", flux))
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

    def status_key(self, position: Position) -> str:
        """"excluded" (unticked by the user), "outlier" (left out by robust fitting) or the kind of mark."""
        if not position.use:
            return "excluded"
        return "outlier" if self.solution is not None and self.solution.is_outlier(position) else position.kind

    def status_text(self, position: Position) -> str:
        key = self.status_key(position)
        if key == "excluded":
            return KIND_TEXT[position.kind] + "（不参与拟合）"
        if key == "outlier":
            return KIND_TEXT[position.kind] + "（离群，未参与拟合）"
        return KIND_TEXT[position.kind]

    def _update_hud(self) -> None:
        self.hud.set_visible(self.settings["hud"] and bool(self.positions))
        if self.positions:
            self.hud.set_rows(self.hud_rows())

    def toggle_hud(self) -> None:
        self.update_settings({"hud": not self.settings["hud"]})
        self.hud_action.setChecked(self.settings["hud"])

    def open_panel(self) -> None:
        if self.multi_active:
            self.multi.open_panel()
            return
        if self.panel is None:
            self.panel = TrackPanel(self, self.context.dialog_parent())
        self.panel.refresh()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    # ---------------------------------------------------------------- table
    def table_paths(self) -> tuple[tuple[Path, ...], int]:
        sequence = self.context.files().paths
        listed = set(sequence)
        extra = tuple(path for path in self.positions if path not in listed)
        return sequence + extra, len(sequence)

    def table_row(self, path: Path, number: int | None) -> Row:
        solution = self.solution
        time = self.frame_time(path) if not self.force_index and self.settings["time_mode"] != "index" else None
        position = self.positions.get(path)
        prediction = self.prediction(path)
        residual = solution.residuals.get(path) if solution.residuals and position is not None else None
        return Row(number, path, time, position, prediction, residual)

    def rows(self) -> list[Row]:
        paths, listed = self.table_paths()
        return [self.table_row(path, i + 1 if i < listed else None) for i, path in enumerate(paths)]

    def _export(self, *, bounds=None, include_empty=False, progress=None):
        self.solution = self._solve(progress)
        index = progress.index if progress else {p: i for i, p in enumerate(self._fit_paths)}
        columns = export_columns("arcsec" if self.solution.coords == "sky" else "px")
        paths = export_paths(self.positions, self._fit_paths, index, bounds, include_empty)
        return columns, self._export_cells(paths)

    def _export_cells(self, paths):
        flags = self.solution.fit_flags()
        for path, number in paths:
            row = self.table_row(path, number)
            position = row.position
            if position is not None:
                status = (self.status_text(position), STATUS_CODE[position.kind])
                in_fit = flags.get(position.path, ("否", "no"))
            else:
                status = row.prediction.export_status if row.prediction else ("", "")
                in_fit = ("", "")
            yield export_cells(row, status, in_fit)

    def export_rows(self, **options) -> tuple[list[Column], list]:
        columns, rows = self._export(**options)
        return columns, list(rows)

    def export_notes(self) -> list[str]:
        return table_notes("moving_target 1.5.5", self.settings,
                           [fit_note("track", self.settings["model"], self.solution)]
                           + pointing_notes(self.pointing_service(), self.positions.values()))

    def csv_text(self, **options) -> str:
        return table_text(*self._export(**options), "csv")

    def txt_text(self, **options) -> str:
        return table_text(*self._export(**options), "txt", self.export_notes())

    def export_table(self, *, bounds=None, include_empty=False) -> Path | None:
        if self.disabled or self.busy:
            return None
        if not self.positions:
            self.context.toast("轨迹中还没有目标位置")
            return None
        first = next(iter(self.positions))

        def prepare(progress):
            return (*self._export(bounds=bounds, include_empty=include_empty, progress=progress), self.export_notes())

        self.busy = True
        try:
            return save_table(self.context, "导出移动目标", first.parent / "moving_target.csv",
                              prepare=prepare, alive=lambda: not self.disabled)
        finally:
            self.busy = False

    export_csv = export_table  # the name before TXT export (1.3.0)


# ------------------------------------------------------------------- panel

class TrackTableModel(QAbstractTableModel):
    """Expose the whole sequence, reading FITS headers and predicting positions only for requested rows."""

    COLUMNS = ("序号", "文件", "时刻", "状态", "X", "Y", "流量", "SNR", "FWHM", "残差", "赤经 赤纬", "拟合")
    SEP_COLUMN = 6  # flux; its tooltip lists every SEP value
    RESIDUAL_COLUMN = 9
    SKY_COLUMN = 10  # RA/Dec of the position (1.5.0); its tooltip adds degrees, azimuth and elevation
    FIT_COLUMN = 11

    def __init__(self, tracker: MovingTargetTracker, table: QTableView):
        super().__init__(table)
        self.tracker = tracker
        self.paths: tuple[Path, ...] = ()
        self.listed = 0
        self.current: Path | None = None
        self._cells = {}
        self._bold = QFont(table.font())
        self._bold.setBold(True)

    def refresh(self, paths: tuple[Path, ...], listed: int, current: Path | None) -> None:
        reset = paths != self.paths
        if reset:
            self.beginResetModel()
        self.paths, self.listed, self.current = paths, listed, current
        self._cells.clear()
        if reset:
            self.endResetModel()
        elif paths:
            self.dataChanged.emit(self.index(0, 0), self.index(len(paths) - 1, len(self.COLUMNS) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.paths)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if (role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal
                and 0 <= section < len(self.COLUMNS)):
            return self.COLUMNS[section]
        return super().headerData(section, orientation, role)

    def _row_cells(self, i):
        if i in self._cells:
            return self._cells[i]
        row = self.tracker.table_row(self.paths[i], i + 1 if i < self.listed else None)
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
            key = self.tracker.status_key(position)
            color = QColor(COLORS[key]) if key in ("excluded", "outlier") else None
            status = self.tracker.status_text(position).replace("（不参与拟合）", "").replace("（离群，未参与拟合）", "·离群")
            x, y = f"{position.x + 1:.2f}", f"{position.y + 1:.2f}"
        elif prediction is not None and prediction.outside:
            status, x, y, color = prediction.status, "", "", None
        elif prediction is not None:
            color = QColor(PREDICTION_COLOR)
            status, x, y = "预测", f"{prediction.x + 1:.2f}", f"{prediction.y + 1:.2f}"
        else:
            status, x, y, color = "", "", "", None
        residual = f"{row.residual:.2f} {self.tracker.solution.unit}" if row.residual is not None else ""
        flux, snr, fwhm, sep_tip = sep_cells(position)
        sky, sky_tip = sky_cells(position)
        cells = (time_text, status, x, y, flux, snr, fwhm, residual, sky)
        self._cells[i] = cells, tip, color, sep_tip, sky_tip
        return self._cells[i]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        i, column = index.row(), index.column()
        path = self.paths[i]
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return str(i + 1) if i < self.listed else "—"
            if column == 1:
                return path.name
            if column != self.FIT_COLUMN:
                return self._row_cells(i)[0][column - 2]
        elif role == Qt.ItemDataRole.ToolTipRole:
            if column == 1:
                return str(path)
            if column == 2:
                return self._row_cells(i)[1]
            if self.SEP_COLUMN <= column < self.RESIDUAL_COLUMN:
                return self._row_cells(i)[3] or None
            if column == self.SKY_COLUMN:
                return self._row_cells(i)[4] or None
        elif role == Qt.ItemDataRole.UserRole and column == 1:
            return str(path)
        elif role == Qt.ItemDataRole.FontRole and path == self.current:
            return self._bold
        elif role == Qt.ItemDataRole.TextAlignmentRole and column in (0, 4, 5, 6, 7, 8, 9):
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        elif role == Qt.ItemDataRole.ForegroundRole:
            if column in (3, 4, 5) or (column == self.RESIDUAL_COLUMN and path in self.tracker.positions):
                return self._row_cells(i)[2]
        elif role == Qt.ItemDataRole.CheckStateRole and column == self.FIT_COLUMN:
            position = self.tracker.positions.get(path)
            if position is not None:
                return Qt.CheckState.Checked if position.use else Qt.CheckState.Unchecked
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == self.FIT_COLUMN and self.paths[index.row()] in self.tracker.positions:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if (role != Qt.ItemDataRole.CheckStateRole or not index.isValid() or index.column() != self.FIT_COLUMN
                or self.paths[index.row()] not in self.tracker.positions):
            return False
        self.tracker.set_use(self.paths[index.row()], Qt.CheckState(value) == Qt.CheckState.Checked)
        return True


class TrackPanel(QDialog):
    """Non-modal panel: model, coordinates, exposure times, automatic refinement and the per-frame table."""

    def __init__(self, tracker: MovingTargetTracker, parent: QWidget | None = None):
        super().__init__(parent)
        self.tracker = tracker
        self._syncing = False
        # Earlier 0.3.0 portable builds expose files() but have no file-list notification.
        self._file_timer = None
        if not callable(getattr(tracker.context, "on_files_changed", None)):
            self._file_timer = QTimer(self, interval=500)
            self._file_timer.timeout.connect(tracker._files_changed)
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.resize(800, 600)
        root = QVBoxLayout(self)

        model_box = QGroupBox("轨迹模型", self)
        form = QFormLayout(model_box)
        self.model_combo = QComboBox(self)
        for index, (key, label, needed, tip) in enumerate(MODELS):
            self.model_combo.addItem(f"{label} · 至少 {needed} 个位置", key)
            self.model_combo.setItemData(index, tip, Qt.ItemDataRole.ToolTipRole)
        self.robust_check = QCheckBox("抗差拟合", self)
        self.robust_check.setToolTip("位置数比模型最少数量多 2 个起，反复剔除离轨迹超过阈值的位置"
                                     "（σ 由离轨迹距离的中位数估计），被剔除的标为“离群”、画红圈，不参与拟合；取消勾选即恢复")
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_combo, 1)
        model_row.addWidget(self.robust_check)
        self.clip_spin = QDoubleSpinBox(self)
        self.clip_spin.setRange(*CLIP_RANGE)
        self.clip_spin.setSingleStep(0.5)
        self.clip_spin.setDecimals(1)
        self.clip_spin.setSuffix(" σ")
        self.clip_spin.setToolTip("离轨迹超过该倍数 σ 的位置判为离群。实测抖动尾部较重时，"
                                  "3.5σ 偶尔会把正常位置标为离群（不影响预测），可调高到 4.5–5σ")
        model_row.addWidget(self.clip_spin)
        self.coords_combo = self._combo(COORDS)
        self.count_label = QLabel(self)
        self.count_label.setWordWrap(True)
        form.addRow("模型", model_row)
        form.addRow("坐标", self.coords_combo)
        form.addRow("位置", self.count_label)
        self.sep_picks_check = QCheckBox("SEP 测量加入轨迹", self)
        self.sep_picks_check.setToolTip("用“测量质心”（默认 Q）单击成功后，将质心坐标记为本帧的轨迹点")
        form.addRow("取点", self.sep_picks_check)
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

        self.table = QTableView(self)
        self.table_model = TrackTableModel(tracker, self.table)
        self.table.setModel(self.table_model)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setToolTip("双击跳到该帧；取消“拟合”保留位置但不参与拟合")
        header = self.table.horizontalHeader()
        header.setResizeContentsPrecision(16)  # bound width sampling even before the view is shown
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (0, *range(2, len(TrackTableModel.COLUMNS))):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        buttons = QHBoxLayout()
        self.delete_button = QPushButton("删除所选目标", self)
        self.track_button = QPushButton("跟踪目标", self)
        self.track_button.setToolTip("按文件序号从已测位置向两侧搜索。指定帧号或全序列可跨过长时间未命中的区段。")
        self.batch = BatchControls(tracker, self)
        root.addWidget(self.batch)
        self.export_button = QPushButton("导出…", self)
        self.export_button.setToolTip("保存为 CSV（Excel 等表格软件）或 TXT（空格分隔，可用 astropy、TOPCAT 读取），按扩展名区分")
        self.new_button = QPushButton("新轨迹", self)
        self.mode_button = QPushButton("切换到多目标", self)
        self.mode_button.setToolTip("改用多目标轨迹：本轨迹成为其中一个目标；M、Shift+M 和 HUD 随之改为多目标的")
        self.close_button = QPushButton("关闭", self)
        for button in (self.delete_button, self.track_button, self.export_button, self.new_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.mode_button)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

        for combo in (self.model_combo, self.coords_combo, self.time_combo, self.meaning_combo, self.unit_combo):
            combo.currentIndexChanged.connect(self._controls_changed)
        for edit in (self.key_edit, self.exposure_edit):
            edit.editingFinished.connect(self._controls_changed)
        self.auto_check.toggled.connect(self._controls_changed)
        self.sep_picks_check.toggled.connect(self._controls_changed)
        self.robust_check.toggled.connect(self._controls_changed)
        self.clip_spin.valueChanged.connect(self._controls_changed)
        self.winpos_check.toggled.connect(self._controls_changed)
        self.hud_check.toggled.connect(self._controls_changed)
        self.radius_spin.valueChanged.connect(self._controls_changed)
        self.table.doubleClicked.connect(self._double_clicked)
        self.delete_button.clicked.connect(self.delete_selected)
        self.track_button.clicked.connect(self.batch.track)
        self.export_button.clicked.connect(self.batch.export)
        self.new_button.clicked.connect(self.new_track)
        self.mode_button.clicked.connect(lambda: tracker.set_multi(True))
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
            "model": self.model_combo.currentData(), "robust": self.robust_check.isChecked(),
            "clip": self.clip_spin.value(),
            "coords": self.coords_combo.currentData(),
            "time_mode": self.time_combo.currentData(), "time_key": self.key_edit.text() or DEFAULTS["time_key"],
            "time_meaning": self.meaning_combo.currentData(), "time_unit": self.unit_combo.currentData(),
            "exposure_key": self.exposure_edit.text(), "auto": self.auto_check.isChecked(),
            "winpos": self.winpos_check.isChecked(), "radius": self.radius_spin.value(),
            "hud": self.hud_check.isChecked(), "link_sep_picks": self.sep_picks_check.isChecked(),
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
        self.sep_picks_check.setChecked(s["link_sep_picks"])
        self.robust_check.setChecked(s["robust"])
        self.clip_spin.setValue(s["clip"])
        self.clip_spin.setEnabled(s["robust"])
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
            if solution.outliers:
                text += f"（抗差剔除离群 {len(solution.outliers)} 个）"
            text += f" · {MODEL_LABEL[solution.model]}至少需要 {solution.needed} 个"
            if solution.ok and solution.model == "auto":
                text += f" · 当前{solution.model_text}"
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
            self.batch.sync()
            self.track_button.setEnabled(solution.ok)
            self.mode_button.setVisible(tracker.multi is not None and tracker.multi.alive())
            self._refresh_table()
        finally:
            self._syncing = False

    def _refresh_table(self) -> None:
        model = self.table_model
        frame = self.tracker.context.frame()
        current = frame.path if frame is not None else None
        follow_current = current != model.current
        paths, listed = self.tracker.table_paths()
        changed = model.paths != paths
        if changed and not follow_current and current in model.paths:
            index = model.index(model.paths.index(current), 0)
            follow_current = self.table.visualRect(index).intersects(self.table.viewport().rect())
        selected = set(self.selected_paths()) if changed else set()
        scroll = self.table.verticalScrollBar().value()
        model.refresh(paths, listed, current)
        if changed:
            self.table.doItemsLayout()  # apply the new scroll range before restoring the visible row
            self.table.verticalScrollBar().setValue(scroll)
        if selected:
            selection = self.table.selectionModel()
            for i, path in enumerate(paths):
                if path in selected:
                    selection.select(model.index(i, 0),
                                     QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        if follow_current and current in paths:
            self.table.scrollTo(model.index(paths.index(current), 0), QAbstractItemView.ScrollHint.EnsureVisible)

    def _double_clicked(self, index: QModelIndex) -> None:
        if index.isValid() and index.column() != self.table_model.FIT_COLUMN:
            if not self.tracker.show(self.table_model.paths[index.row()]):
                self.tracker.context.toast("该文件不在当前文件列表中")

    def selected_paths(self) -> list[Path]:
        return [self.table_model.paths[index.row()] for index in self.table.selectionModel().selectedRows()]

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
    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._file_timer is not None:
            self.tracker._files_changed()
            self._file_timer.start()

    def hideEvent(self, event) -> None:
        if self._file_timer is not None:
            self._file_timer.stop()
        super().hideEvent(event)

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
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新") from exc
    methods = ("measure_at", "refine_at", "measure_current", "subscribe_picks")
    if not all(callable(getattr(centroid, name, None)) for name in methods):
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新")
    if not hasattr(context, "on_disable"):
        raise RuntimeError("需要 AstroView Lite 0.3.9 或更新")
    tracker = MovingTargetTracker(context, centroid)
    context.provide("moving_target", tracker)
    context.provide("moving_target_model", sys.modules[__name__])  # the trajectory model, for multi_target
    return tracker
