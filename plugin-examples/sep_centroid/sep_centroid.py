"""Single-click FITS measurements with SEP. All positions are zero-based pixel centres."""
from collections.abc import Mapping
from dataclasses import dataclass, replace
import json
import logging
import math
from numbers import Integral, Real
from time import perf_counter
from types import MappingProxyType

import numpy as np
from PySide6.QtGui import QKeySequence


LOG = logging.getLogger("astroview_lite.sep_centroid")
SETTINGS_KEY = "measurement/v1"
MAX_FOOTPRINT = 0.25
DEFAULT_R50 = 1.5  # px, refine()'s half-light radius when the caller knows none
COLOR = "#33dd55"
LINE_WIDTH = 2.0


@dataclass(frozen=True)
class ParamSpec:
    name: str
    label: str
    group: str
    kind: str
    default: object
    minimum: float | None = None
    maximum: float | None = None
    step: float = 1
    decimals: int = 0
    unit: str = ""
    choices: tuple = ()
    tip: str = ""


SPECS = (
    ParamSpec("detect_sigma", "检测阈值", "基本", "float", 3.0, 0.5, 50, 0.1, 1, "σ",
              tip="sep.extract 相对于局部背景噪声的阈值"),
    ParamSpec("minarea", "最小面积", "基本", "int", 3, 1, 100, unit="px", tip="检测所需的最小连通像素数"),
    ParamSpec("winpos_mode", "winpos 窗口", "基本", "choice", "factor",
              choices=(("factor", "× r50"), ("fixed", "固定像素")), tip="选择窗口高斯 σ 的计算方式"),
    ParamSpec("winpos_factor", "winpos 系数", "基本", "float", 2 / 2.35, 0.2, 3, 0.05, 6, "× r50",
              tip="窗口 σ 与半光半径的比值"),
    ParamSpec("winpos_sigma", "winpos 固定 σ", "基本", "float", 2.0, 0.3, 30, 0.1, 2, "px",
              tip="固定模式下的窗口高斯 σ"),
    ParamSpec("max_offset", "匹配距离", "基本", "float", 8.0, 1, 100, 1, 1, "px",
              tip="允许的点击偏差取本值与检测椭圆长轴 4a 中的较大者"),
    ParamSpec("deblend_nthresh", "去混合阈值数", "高级", "int", 32, 1, 64, tip="sep.extract 的去混合层数"),
    ParamSpec("deblend_cont", "去混合最小对比度", "高级", "float", 0.005, 0, 1, 0.001, 4,
              tip="分离相邻源所需的最小对比度"),
    ParamSpec("filter_kernel", "检测前卷积", "高级", "bool", True, tip="开启时使用 SEP 默认 3×3 检测核"),
    ParamSpec("small_half", "小切片半宽", "高级", "int", 16, 4, 128, unit="px", tip="首次测量切片的半宽"),
    ParamSpec("large_half", "大切片半宽", "高级", "int", 48, 8, 256, unit="px", tip="扩展测量切片的半宽"),
    ParamSpec("radius_per_r50", "圆圈半径系数", "高级", "float", 3.0, 1, 10, 0.1, 2, "× r50",
              tip="绘图和孔径测光共用的半径系数"),
    ParamSpec("min_radius", "最小半径", "高级", "float", 3.0, 1, 30, 0.5, 1, "px", tip="绘图和测光的最小半径"),
    ParamSpec("fallback_r50", "回退距离系数", "高级", "float", 2.0, 0, 10, 0.1, 2, "× r50",
              tip="窗口质心与检测质心的距离超过本系数 × r50 + 1 像素时回退"),
)
BY_NAME = {s.name: s for s in SPECS}
DEFAULTS = MappingProxyType({s.name: s.default for s in SPECS})


def _value(name, value):
    spec = BY_NAME.get(name)
    if spec is None:
        raise ValueError(f"未知测量参数：{name}")
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{spec.label}需要开或关")
        return value
    if spec.kind == "choice":
        if not isinstance(value, str) or value not in dict(spec.choices):
            raise ValueError(f"{spec.label}的选项无效")
        return value
    number_type = Integral if spec.kind == "int" else Real
    if isinstance(value, bool) or not isinstance(value, number_type) or not spec.minimum <= value <= spec.maximum:
        raise ValueError(f"{spec.label}应为 {spec.minimum:g} 至 {spec.maximum:g} 范围内的"
                         + ("整数" if spec.kind == "int" else "数值"))
    return int(value) if spec.kind == "int" else float(value)


def _changed(current, changes):
    if not isinstance(changes, Mapping):
        raise ValueError("测量参数须为键值表")
    values = dict(current)
    values.update((key, _value(key, value)) for key, value in changes.items())
    if values["small_half"] > values["large_half"]:
        raise ValueError("小切片半宽不能超过大切片半宽")
    return values


@dataclass(frozen=True)
class Measurement:
    ok: bool
    reason: str
    click: tuple[float, float]
    params: Mapping
    x: float | None = None
    y: float | None = None
    ra: float | None = None
    dec: float | None = None
    r50: float | None = None
    fwhm: float | None = None
    a: float | None = None
    b: float | None = None
    theta: float | None = None
    peak: float | None = None
    background: float | None = None
    rms: float | None = None
    flux: float | None = None
    flux_err: float | None = None
    snr: float | None = None
    npix: int | None = None
    n_sources: int | None = None
    winpos_converged: bool | None = None
    cutout: int | None = None
    cutout_shape: tuple[int, int] | None = None  # actual (height, width) after edge clipping
    elapsed_ms: float | None = None
    aperture_flags: int | None = None

    def radius(self):
        return max(self.params["min_radius"], self.params["radius_per_r50"] * self.r50)


@dataclass(frozen=True)
class _Cutout:
    """A background-subtracted square around a position: offsets, pixels, mask and background."""

    x0: int
    y0: int
    sub: np.ndarray
    mask: np.ndarray
    background: object


def _cutout(sep, data, x, y, half) -> _Cutout | str:
    """The cutout of half-width ``half`` around (x, y), or why there is none."""
    h, w = data.shape
    cx, cy = int(round(x)), int(round(y))
    x0, y0 = max(0, cx - half), max(0, cy - half)
    cut = np.array(data[y0:min(h, cy + half + 1), x0:min(w, cx + half + 1)],
                   dtype=np.float64, order="C", copy=True)
    if min(cut.shape) < 5:
        return "切片过小，无法测量背景"
    bad = ~np.isfinite(cut)
    if bad.all():
        return "切片中没有有限像素"
    mask = bad.astype(np.uint8)
    cut[bad] = 0.0
    background = sep.Background(cut, mask=mask, bw=cut.shape[1], bh=cut.shape[0], fw=1, fh=1)
    sub = cut - background.back()
    sub[bad] = 0.0
    return _Cutout(x0, y0, sub, mask, background)


def _detect(sep, data, attempt, half):
    p = attempt.params
    x, y = attempt.click
    found = _cutout(sep, data, x, y, half)
    if isinstance(found, str):
        return replace(attempt, reason=found)
    x0, y0, sub, mask, background = found.x0, found.y0, found.sub, found.mask, found.background
    rms = noise = float(background.globalrms)
    no_source = f"未检测到源（阈值 {p['detect_sigma']:.1f}σ）"
    if not (math.isfinite(noise) and noise > 0):
        peak = float(np.abs(sub).max())
        if peak == 0:
            return replace(attempt, reason=no_source)
        noise = peak * 1e-3  # keep the v1.0 detection convention for noiseless images
    filtering = {} if p["filter_kernel"] else {"filter_kernel": None}
    sources = sep.extract(sub, p["detect_sigma"], err=noise, mask=mask, minarea=p["minarea"],
                          deblend_nthresh=p["deblend_nthresh"], deblend_cont=p["deblend_cont"], **filtering)
    if not len(sources):
        return replace(attempt, reason=no_source)
    distances = np.hypot(sources["x"] - (x - x0), sources["y"] - (y - y0))
    nearest = int(np.argmin(distances))
    source = sources[nearest]
    a, b = float(source["a"]), float(source["b"])
    limit = max(p["max_offset"], 4.0 * a)
    if distances[nearest] > limit:
        return replace(attempt, reason=f"最近的源距单击点 {distances[nearest]:.1f} px，超过 {limit:g} px")
    ox, oy = np.array([source["x"]]), np.array([source["y"]])
    radii, _ = sep.flux_radius(sub, ox, oy, np.array([max(6.0 * a, 3.0)]), 0.5, mask=mask, subpix=5)
    r50 = float(radii[0])
    if not (math.isfinite(r50) and r50 > 0):
        r50 = 1.1774 * math.sqrt(max(a * b, 0.25))
    factor_mode = p["winpos_mode"] == "factor"
    sigma = p["winpos_factor"] * r50 if factor_mode else p["winpos_sigma"]
    # Keep SEP's historical floor with the default recipe. Honour shorter custom windows.
    options = {} if factor_mode and p["winpos_factor"] == DEFAULTS["winpos_factor"] else {"minsig": 0.0}
    try:
        wx, wy, flags = sep.winpos(sub, ox, oy, np.array([sigma]), mask=mask, **options)
        wx, wy = float(wx[0]), float(wy[0])
        rejected = int(flags[0]) & (int(sep.APER_ALLMASKED) | int(sep.APER_NONPOSITIVE))
        converged = (not rejected and math.isfinite(wx) and math.isfinite(wy)
                     and math.hypot(wx - ox[0], wy - oy[0]) <= p["fallback_r50"] * r50 + 1)
    except (ValueError, RuntimeError, FloatingPointError):
        converged = False
    if not converged:
        wx, wy = float(ox[0]), float(oy[0])
    return replace(attempt, ok=True, x=wx + x0, y=wy + y0, r50=r50, fwhm=2 * r50, a=a, b=b,
                   theta=math.degrees(source["theta"]), peak=float(source["peak"]),
                   background=float(background.globalback), rms=rms, npix=int(source["npix"]),
                   n_sources=len(sources), winpos_converged=bool(converged), cutout=2 * half + 1,
                   cutout_shape=sub.shape)


def _photometry(sep, data, m):
    # An enlarged aperture can extend beyond the detection cutout. Clip to the actual frame.
    r = m.radius()
    x0, y0 = max(0, math.floor(m.x - r - 1)), max(0, math.floor(m.y - r - 1))
    stamp = np.array(data[y0:math.ceil(m.y + r + 2), x0:math.ceil(m.x + r + 2)],
                     dtype=np.float64, order="C", copy=True)
    mask = ~np.isfinite(stamp)
    stamp -= m.background
    stamp[mask] = 0
    flux, error, flags = sep.sum_circle(stamp, [m.x - x0], [m.y - y0], [r], err=m.rms,
                                    mask=mask, gain=None, subpix=5)
    flux, error = float(flux[0]), float(error[0])
    if not (math.isfinite(flux) and math.isfinite(error)):
        return None, None, None, int(flags[0])
    return flux, error, (flux / error if error > 0 else None), int(flags[0])


def _radec(wcs, x, y):
    if wcs is not None:
        try:
            position = wcs.pixel_to_world(x, y).icrs
            ra, dec = float(position.ra.deg), float(position.dec.deg)
            if math.isfinite(ra) and math.isfinite(dec):
                return ra, dec
        except Exception:
            LOG.debug("无法换算质心天球坐标", exc_info=True)
    return None, None


def measure(sep, data: np.ndarray, x: float, y: float, params=None, *, wcs=None) -> Measurement:
    """Measure the nearest detected source. Coordinates refer to the unflipped FITS array."""
    start = perf_counter()
    p = DEFAULTS if params is None else MappingProxyType(_changed(DEFAULTS, params))
    attempt = Measurement(False, "", (float(x), float(y)), p)
    if (data.ndim != 2 or not (math.isfinite(x) and math.isfinite(y))
            or not (-0.5 <= x < data.shape[1] - 0.5 and -0.5 <= y < data.shape[0] - 0.5)):
        return replace(attempt, reason="单击点在图像范围之外")
    best = None
    for half in dict.fromkeys((p["small_half"], p["large_half"])):
        try:
            candidate = _detect(sep, data, attempt, half)
        except (ValueError, RuntimeError, OverflowError) as exc:
            candidate = replace(attempt, reason=f"SEP 测量失败：{exc}")
        if candidate.ok:
            best = candidate
            height, width = candidate.cutout_shape
            if candidate.radius() + 3 <= half and candidate.npix / (height * width) <= MAX_FOOTPRINT:
                break
    if best is None:
        return candidate
    try:
        flux, error, snr, flags = _photometry(sep, data, best)
    except (ValueError, RuntimeError, OverflowError) as exc:
        return replace(attempt, reason=f"孔径测光失败：{exc}")
    ra, dec = _radec(wcs, best.x, best.y)
    return replace(best, ra=ra, dec=dec, flux=flux, flux_err=error, snr=snr, aperture_flags=flags,
                   elapsed_ms=(perf_counter() - start) * 1000)


def refine(sep, data: np.ndarray, x: float, y: float, params=None, *, r50=None, max_offset=None,
           wcs=None) -> Measurement:
    """Windowed centroid (``sep.winpos``) started at (x, y), without source extraction (1.4.0).

    For a position already known to within a few pixels, such as a moving
    target's predicted place: no detection threshold has to be crossed first,
    and a bright neighbour that extraction would merge with the target only
    pulls the small window a little. The window follows the winpos parameters,
    with ``r50`` (the target's half-light radius from earlier measurements,
    default DEFAULT_R50) in place of a measured one. Fails when winpos rejects
    the solution, moves further than ``max_offset`` (default: the matching
    distance), or the aperture signal-to-noise ratio is below the detection
    threshold.
    """
    start = perf_counter()
    p = DEFAULTS if params is None else MappingProxyType(_changed(DEFAULTS, params))
    attempt = Measurement(False, "", (float(x), float(y)), p)
    if (data.ndim != 2 or not (math.isfinite(x) and math.isfinite(y))
            or not (-0.5 <= x < data.shape[1] - 0.5 and -0.5 <= y < data.shape[0] - 0.5)):
        return replace(attempt, reason="起点在图像范围之外")
    r50 = float(r50) if r50 is not None and math.isfinite(r50) and r50 > 0 else DEFAULT_R50
    limit = p["max_offset"] if max_offset is None else float(max_offset)
    try:
        found = _cutout(sep, data, x, y, p["small_half"])
        if isinstance(found, str):
            return replace(attempt, reason=found)
        factor_mode = p["winpos_mode"] == "factor"
        sigma = p["winpos_factor"] * r50 if factor_mode else p["winpos_sigma"]
        options = {} if factor_mode and p["winpos_factor"] == DEFAULTS["winpos_factor"] else {"minsig": 0.0}
        wx, wy, flags = sep.winpos(found.sub, np.array([x - found.x0]), np.array([y - found.y0]),
                                   np.array([sigma]), mask=found.mask, **options)
        wx, wy = float(wx[0]) + found.x0, float(wy[0]) + found.y0
        rejected = int(flags[0]) & (int(sep.APER_ALLMASKED) | int(sep.APER_NONPOSITIVE))
        if rejected or not (math.isfinite(wx) and math.isfinite(wy)):
            return replace(attempt, reason="winpos 未能收敛")
        moved = math.hypot(wx - x, wy - y)
        if moved > limit:
            return replace(attempt, reason=f"winpos 质心离起点 {moved:.1f} px，超过 {limit:g} px")
        found_at = replace(attempt, ok=True, x=wx, y=wy, r50=r50, fwhm=2 * r50,
                           background=float(found.background.globalback), rms=float(found.background.globalrms),
                           winpos_converged=True, cutout=2 * p["small_half"] + 1, cutout_shape=found.sub.shape)
        flux, error, snr, flags = _photometry(sep, data, found_at)
    except (ValueError, RuntimeError, OverflowError, FloatingPointError) as exc:
        return replace(attempt, reason=f"SEP 测量失败：{exc}")
    if flux is None or flux <= 0:
        return replace(attempt, reason="窗口内没有高于背景的信号")
    if snr is not None and snr < p["detect_sigma"]:
        return replace(attempt, reason=f"信噪比 {snr:.1f} 低于检测阈值 {p['detect_sigma']:.1f}")
    ra, dec = _radec(wcs, wx, wy)
    return replace(found_at, ra=ra, dec=dec, flux=flux, flux_err=error, snr=snr, aperture_flags=flags,
                   elapsed_ms=(perf_counter() - start) * 1000)


class _Listeners:
    def __init__(self):
        self._callbacks = {}

    def subscribe(self, callback):
        if not callable(callback):
            raise TypeError("订阅者须为可调用对象")
        key = object()
        self._callbacks[key] = callback

        def unsubscribe():
            self._callbacks.pop(key, None)
        return unsubscribe

    def emit(self, *args):
        for callback in tuple(self._callbacks.values()):
            try:
                callback(*args)
            except Exception:
                LOG.exception("质心测量订阅回调失败")


class CentroidService:
    def __init__(self, context):
        self._context = context
        self._disabled = False
        self._sep = context.service("sep")
        self._overlay = context.overlay()
        self._params = self._read_settings()
        self._changes = _Listeners()
        self._picks = _Listeners()
        self._frame_key = None
        self._last = None
        self._draw_last = False  # Q owns a SEP circle; a moving-target mark owns its own overlay.
        self._marks = []  # successful circles on the frame shown, in click order
        # (marks, last, draw_last) of the other frames measured in this session: the viewer
        # keeps each frame's circles, so switching back restores the result too.
        self._frames = {}
        # Host API 1 in 0.1.0 has no frame-change hook. The viewer's window has
        # this signal in both releases; attachment is optional for other hosts.
        parent = getattr(context, "dialog_parent", None)
        changed = getattr(parent(), "frameChanged", None) if callable(parent) else None
        if changed is not None:
            changed.connect(self._sync_frame)
        if hasattr(context, "on_disable"):
            context.on_disable(self._disable)

    def _disable(self):
        self._disabled = True
        self._marks.clear()
        self._frames.clear()
        self._last = None
        self._picks = _Listeners()
        self._changes = _Listeners()

    def _read_settings(self):
        raw = self._context.setting(SETTINGS_KEY)
        values = dict(DEFAULTS)
        if raw is None:
            return values
        repaired = False
        try:
            stored = json.loads(raw)
            if not isinstance(stored, dict):
                raise ValueError("设置须为键值表")
        except (TypeError, ValueError) as exc:
            LOG.warning("质心参数设置损坏，恢复默认值：%s", exc)
            stored, repaired = {}, True
        for key, value in stored.items():
            try:
                values[key] = _value(key, value)
            except ValueError as exc:
                LOG.warning("忽略无效质心参数 %s：%s", key, exc)
                repaired = True
        if values["small_half"] > values["large_half"]:
            LOG.warning("切片大小设置冲突，恢复默认半宽")
            for key in ("small_half", "large_half"):
                values[key] = DEFAULTS[key]
            repaired = True
        if repaired:
            self._save(values)
        return values

    def _save(self, values):
        self._context.set_setting(SETTINGS_KEY, json.dumps(values, allow_nan=False))

    def specs(self):
        return list(SPECS)

    def params(self):
        return self._params.copy()

    def set_params(self, changes):
        updated = _changed(self._params, changes)
        if updated != self._params:
            self._save(updated)
            self._params = updated
            self._changes.emit("params")
        return self.params()

    def reset(self):
        return self.set_params(DEFAULTS)

    def subscribe(self, callback):
        return self._changes.subscribe(callback)

    def subscribe_picks(self, callback):
        """Call callback(frame, None) on the Q action and callback(frame, measurement) on its click.

        Frame restores, parameter edits and measurements requested by other plugins do not emit picks.
        Returns an unsubscribe function (1.5.0).
        """
        return self._picks.subscribe(callback)

    def clear(self):
        """Remove the circles and the result of the frame shown; other frames keep theirs."""
        self._sync_frame()
        self._overlay.clear()
        self._marks = []
        self._last = None
        self._draw_last = False
        self._changes.emit("cleared")

    def _sync_frame(self):
        if self._disabled:
            return None
        frame = self._context.frame()
        key = (frame.path, frame.hdu, frame.plane, frame.width, frame.height,
               getattr(frame, "file_stamp", None)) if frame else None
        if key != self._frame_key:
            had_result = self._last is not None
            replaced = (key is not None and self._frame_key is not None and key[0] == self._frame_key[0]
                        and key[-1] != self._frame_key[-1])
            if not replaced and self._frame_key is not None and (self._marks or self._last is not None):
                self._frames[self._frame_key] = (self._marks, self._last, self._draw_last)
            self._frame_key = key
            self._marks, self._last, self._draw_last = self._frames.pop(key, ([], None, False))
            if self._last is not None:
                self._changes.emit("result")
            elif had_result:
                self._changes.emit("cleared")
        return frame

    def last(self):
        self._sync_frame()
        return self._last

    def measure_at(self, data, x, y, *, wcs=None, max_offset=None):
        """Measure with the current parameters without drawing or changing the last result (1.3.0).

        ``data`` is a 2-D FITS array (any frame, not only the one shown) and
        (x, y) a zero-based pixel position on it. ``max_offset`` replaces the
        matching distance in pixels (clipped to its allowed range); the
        result may still lie up to four semi-major axes away, so callers that
        need a strict radius check the distance themselves.
        """
        if self._disabled:
            return None
        params = dict(self._params)
        if max_offset is not None:
            spec = BY_NAME["max_offset"]
            params["max_offset"] = float(min(spec.maximum, max(spec.minimum, max_offset)))
        return measure(self._sep, np.asarray(data), x, y, params, wcs=wcs)

    def refine_at(self, data, x, y, *, r50=None, wcs=None, max_offset=None):
        """:func:`refine` (winpos from a known position) with the current parameters; draws nothing (1.4.0)."""
        if self._disabled:
            return None
        return refine(self._sep, np.asarray(data), x, y, self._params, r50=r50, max_offset=max_offset, wcs=wcs)

    def measure_current(self, x, y):
        """Measure on the displayed frame and update its HUD result; the caller draws its own mark (1.5.0)."""
        frame = self._sync_frame()
        if frame is None or frame.data is None:
            return None
        return self._run(frame, x, y, draw=False)

    def _run(self, frame, x, y, *, draw=True, replace_last=False):
        result = self.measure_at(frame.data, x, y, wcs=frame.wcs)
        if replace_last and self._draw_last and self._last.ok:
            self._marks.pop()
            self._overlay.clear()
            for circle in self._marks:
                self._overlay.add_circle(*circle, COLOR, LINE_WIDTH)
        if draw and result.ok:
            circle = (result.x, result.y, result.radius())
            self._marks.append(circle)
            self._overlay.add_circle(*circle, COLOR, LINE_WIDTH)
        self._last = result
        self._draw_last = draw
        self._changes.emit("result")
        return result

    def pick(self, x, y):
        frame = self._sync_frame()
        if frame is not None and frame.data is not None:
            result = self._run(frame, x, y)
            self._picks.emit(frame, result)
            if not result.ok:
                self._context.toast("此处未找到目标")

    def remeasure(self):
        frame = self._sync_frame()
        if self._last is None or frame is None or frame.data is None:
            return None
        return self._run(frame, *self._last.click, draw=self._draw_last, replace_last=True)


def register(context):
    api = CentroidService(context)
    context.provide("sep_centroid", api)

    def start():
        frame = context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            context.cancel_pick()
            context.toast("质心测量只适用于 FITS 图像")
            return
        api._picks.emit(frame, None)
        if context.is_picking():
            context.cancel_pick()
            return
        key = measure_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        cancel = f"再按 {key} 或 Esc 取消" if key else "按 Esc 取消"
        context.pick_point(api.pick, f"单击目标测量质心（{cancel}）")

    measure_action = context.add_action("测量质心", start, shortcut="Q", name="measure", needs_image=True,
                                        tip="单击目标，用 SEP 窗口质心定位并画圈")
    api.clear_action = context.add_action("清除质心标记", api.clear, name="clear", needs_image=True)
