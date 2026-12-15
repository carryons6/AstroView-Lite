"""SEP HUD overlay and non-modal parameter panel for AstroView Lite.

Displays the current ``sep_centroid`` parameters and last measurement in a
translucent top-right HUD (toggled with W), and lets the user adjust parameters
from a non-modal dialog (Shift+Q or click on the HUD) with 200 ms debounced
live re-measurement.

Requires AstroView Lite 0.2.0+ (HUD API) and ``sep_centroid`` 1.1.0+ (service).
"""
from __future__ import annotations

import math
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QGroupBox, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

DEBOUNCE_MS = 200
HUD_TITLE = "SEP 质心"
SETTING_HUD_VISIBLE = "hud_visible"
SETTING_PANEL_POS = "panel_pos"
_REQUIRED_SERVICE_METHODS = ("specs", "params", "set_params", "reset", "last", "remeasure", "subscribe")


# ------------------------------------------------------------------ formatting

def _is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _sexagesimal_ra(degrees: float) -> str:
    centiseconds = round((degrees % 360.0) / 15.0 * 360000) % (24 * 360000)
    h, rest = divmod(centiseconds, 360000)
    m, s = divmod(rest, 6000)
    return f"{h:02d}:{m:02d}:{s // 100:02d}.{s % 100:02d}"


def _sexagesimal_dec(degrees: float) -> str:
    sign = "-" if degrees < 0 else "+"
    deciseconds = round(abs(degrees) * 36000)
    d, rest = divmod(deciseconds, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}:{m:02d}:{s // 10:02d}.{s % 10}"


def _fmt_fixed(value: Any, decimals: int = 2) -> str:
    if not _is_finite(value):
        return "—"
    return f"{float(value):.{decimals}f}"


def _fmt_num(value: Any) -> str:
    if not _is_finite(value):
        return "—"
    v = float(value)
    av = abs(v)
    if av == 0.0:
        return "0"
    if av >= 1e5 or av < 1e-2:
        return f"{v:.3g}"
    if av >= 100.0:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _fmt_snr(value: Any) -> str:
    if not _is_finite(value):
        return "—"
    v = float(value)
    return f"{v:.1f}" if abs(v) < 1e4 else f"{v:.3g}"


def _normalize_choices(choices: Any) -> list[tuple[Any, str]]:
    """Accept [(value, label), ...], {value: label}, or [value, ...]."""
    if not choices:
        return []
    if isinstance(choices, dict):
        return [(k, str(v)) for k, v in choices.items()]
    result: list[tuple[Any, str]] = []
    for item in choices:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            result.append((item[0], str(item[1])))
        else:
            result.append((item, str(item)))
    return result


def _format_unit_value(value: Any, kind: str, decimals: int, unit: str) -> str:
    unit = (unit or "").strip()
    if kind == "bool":
        return "开" if value else "关"
    if kind == "int":
        text = str(int(round(value))) if _is_finite(value) else "—"
    elif kind == "float":
        if not _is_finite(value):
            text = "—"
        else:
            prec = max(1, min(int(decimals) if decimals is not None else 2, 4))
            text = f"{float(value):.{prec}f}"
            if prec > 1 and "." in text:
                text = text.rstrip("0")
                if text.endswith("."):
                    text += "0"
    else:
        text = str(value)
    if not unit or text == "—":
        return text
    if unit in ("σ", "°", "%"):
        return f"{text}{unit}"
    return f"{text} {unit}"


def _find_spec(specs: list[Any], *, names: tuple[str, ...] = (), label_keys: tuple[str, ...] = ()):
    for spec in specs:
        if getattr(spec, "name", "") in names:
            return spec
    for spec in specs:
        name = str(getattr(spec, "name", "")).lower()
        label = str(getattr(spec, "label", "")).lower()
        if any(k in name or k in label for k in label_keys):
            return spec
    return None


def _is_winpos_mode_spec(spec: Any) -> bool:
    name = str(getattr(spec, "name", "")).lower()
    label = str(getattr(spec, "label", "")).lower()
    return getattr(spec, "kind", "") == "choice" and ("winpos" in name or "winpos" in label or "窗口" in label)


def _is_winpos_factor_spec(spec: Any) -> bool:
    name = str(getattr(spec, "name", "")).lower()
    label = str(getattr(spec, "label", "")).lower()
    unit = str(getattr(spec, "unit", "")).lower()
    if getattr(spec, "kind", "") != "float":
        return False
    return ("winpos" in name or "winpos" in label or "窗口" in label) and (
        "factor" in name or "r50" in name or "scale" in name or "coeff" in name
        or "系数" in label or "r50" in label or "r50" in unit
    )


def _is_winpos_fixed_spec(spec: Any) -> bool:
    name = str(getattr(spec, "name", "")).lower()
    label = str(getattr(spec, "label", "")).lower()
    unit = str(getattr(spec, "unit", "")).lower()
    if getattr(spec, "kind", "") != "float":
        return False
    return ("winpos" in name or "winpos" in label or "窗口" in label) and (
        "fixed" in name or "px" in name or "pixel" in name or "sigma" in name
        or "固定" in label or "像素" in label or "px" in unit
    ) and not _is_winpos_factor_spec(spec)


def _mode_is_fixed(mode_value: Any) -> bool:
    text = str(mode_value).lower()
    return any(tok in text for tok in ("fixed", "pixel", "px", "固定", "像素"))


def _format_winpos_param(specs: list[Any], params: dict[str, Any]) -> tuple[str, str] | None:
    mode_spec = next((s for s in specs if _is_winpos_mode_spec(s)), None)
    factor_spec = next((s for s in specs if _is_winpos_factor_spec(s)), None)
    fixed_spec = next((s for s in specs if _is_winpos_fixed_spec(s)), None)
    if mode_spec is None and factor_spec is None and fixed_spec is None:
        return None
    mode_val = params.get(mode_spec.name, mode_spec.default) if mode_spec is not None else "factor"
    if _mode_is_fixed(mode_val) and fixed_spec is not None:
        val = params.get(fixed_spec.name, fixed_spec.default)
        return "winpos σ", _format_unit_value(val, "float", getattr(fixed_spec, "decimals", 2), getattr(fixed_spec, "unit", "px") or "px")
    if factor_spec is not None:
        val = params.get(factor_spec.name, factor_spec.default)
        unit = getattr(factor_spec, "unit", "") or "× r50"
        return "winpos σ", _format_unit_value(val, "float", getattr(factor_spec, "decimals", 2), unit)
    if fixed_spec is not None:
        val = params.get(fixed_spec.name, fixed_spec.default)
        return "winpos σ", _format_unit_value(val, "float", getattr(fixed_spec, "decimals", 2), getattr(fixed_spec, "unit", "px") or "px")
    return None


def _format_cutout_row(specs: list[Any], params: dict[str, Any], measurement: Any) -> tuple[str, str]:
    cutout = getattr(measurement, "cutout", None) if measurement is not None else None
    if _is_finite(cutout) and int(cutout) > 0:
        side = int(cutout)
        return "切片", f"{side}×{side} px"
    small = _find_spec(specs, label_keys=("small", "小切片"))
    large = _find_spec(specs, label_keys=("large", "大切片"))
    if small is not None and large is not None:
        sv = params.get(small.name, small.default)
        lv = params.get(large.name, large.default)
        if _is_finite(sv) and _is_finite(lv):
            return "切片", f"{2 * int(sv) + 1} / {2 * int(lv) + 1} px"
    return "切片", "—"


def format_hud_rows(params: dict[str, Any], specs: list[Any], measurement: Any, *,
                    frame: Any = None) -> list[tuple[str, str]]:
    """Build HUD (label, value) rows for current SEP parameters and last measurement."""
    rows: list[tuple[str, str]] = []
    winpos_specs = {
        s.name for s in specs
        if _is_winpos_mode_spec(s) or _is_winpos_factor_spec(s) or _is_winpos_fixed_spec(s)
    }
    winpos_emitted = False

    basic_specs = [s for s in specs if getattr(s, "group", "基本") == "基本"]
    for spec in basic_specs:
        if spec.name in winpos_specs:
            if not winpos_emitted:
                row = _format_winpos_param(specs, params)
                if row is not None:
                    rows.append(row)
                winpos_emitted = True
            continue
        val = params.get(spec.name, getattr(spec, "default", None))
        if getattr(spec, "kind", "") == "choice":
            label_map = dict(_normalize_choices(getattr(spec, "choices", None)))
            formatted = label_map.get(val, str(val))
        else:
            formatted = _format_unit_value(
                val,
                getattr(spec, "kind", "float"),
                getattr(spec, "decimals", 2),
                getattr(spec, "unit", ""),
            )
        rows.append((getattr(spec, "label", spec.name), formatted))

    if not winpos_emitted:
        row = _format_winpos_param(specs, params)
        if row is not None:
            rows.append(row)

    rows.append(_format_cutout_row(specs, params, measurement))
    rows.append(("", ""))  # divider between parameters and last measurement

    if measurement is None:
        if frame is not None and not getattr(frame, "is_fits", True):
            rows.append(("上次测量", "仅支持 FITS 图像"))
        else:
            rows.append(("上次测量", "按 Q 后单击目标"))
        return rows

    if not getattr(measurement, "ok", False):
        rows.append(("上次测量", "失败"))
        rows.append(("原因", str(getattr(measurement, "reason", "") or "未检测到源")))
        elapsed = getattr(measurement, "elapsed_ms", None)
        if _is_finite(elapsed):
            rows.append(("耗时", f"{float(elapsed):.1f} ms"))
        return rows

    x = getattr(measurement, "x", None)
    y = getattr(measurement, "y", None)
    rows.append(("X", f"{float(x) + 1.0:.3f}" if _is_finite(x) else "—"))
    rows.append(("Y", f"{float(y) + 1.0:.3f}" if _is_finite(y) else "—"))

    ra = getattr(measurement, "ra", None)
    dec = getattr(measurement, "dec", None)
    if _is_finite(ra) and _is_finite(dec):
        rows.append(("RA", _sexagesimal_ra(float(ra))))
        rows.append(("Dec", _sexagesimal_dec(float(dec))))

    r50 = getattr(measurement, "r50", None)
    fwhm = getattr(measurement, "fwhm", None)
    rows.append(("r50 / FWHM", f"{_fmt_fixed(r50, 2)} / {_fmt_fixed(fwhm, 2)} px"))

    a = getattr(measurement, "a", None)
    b = getattr(measurement, "b", None)
    theta = getattr(measurement, "theta", None)
    rows.append(("椭圆 a, b, θ", f"{_fmt_fixed(a, 2)}, {_fmt_fixed(b, 2)} px, {_fmt_fixed(theta, 1)}°"))

    rows.append(("峰值", _fmt_num(getattr(measurement, "peak", None))))
    rows.append((
        "背景 / rms",
        f"{_fmt_num(getattr(measurement, 'background', None))} / {_fmt_num(getattr(measurement, 'rms', None))}",
    ))
    rows.append((
        "流量 / SNR",
        f"{_fmt_num(getattr(measurement, 'flux', None))} / {_fmt_snr(getattr(measurement, 'snr', None))}",
    ))

    flags = getattr(measurement, "aperture_flags", None)
    if flags:
        rows.append(("测光注意", f"{'孔径截断' if flags & 16 else '孔径异常'} · SEP 标志 {flags}"))
    converged = getattr(measurement, "winpos_converged", None)
    status = "已收敛" if converged else ("未收敛（回退）" if converged is False else "—")
    elapsed = getattr(measurement, "elapsed_ms", None)
    if _is_finite(elapsed):
        rows.append(("winpos", f"{status} · {float(elapsed):.1f} ms"))
    else:
        rows.append(("winpos", status))
    return rows


# --------------------------------------------------------------- params dialog

def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def _parse_pos(value: Any) -> tuple[int, int] | None:
    if isinstance(value, str) and "," in value:
        parts = value.split(",", 1)
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            return int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None
    return None


class SepParamsDialog(QDialog):
    """Non-modal parameter editor auto-generated from ``sep_centroid`` specs."""

    def __init__(self, context, api, parent: QWidget | None = None, *, debounce_ms: int = DEBOUNCE_MS):
        super().__init__(parent)
        self._context = context
        self._api = api
        self._specs: list[Any] = list(api.specs())
        self._syncing = False
        self._applying = False
        self._last_params: dict[str, Any] = dict(api.params())
        self._dirty: set[str] = set()
        self.controls: dict[str, QWidget] = {}

        self.setWindowTitle("SEP 参数")
        self.setModal(False)
        self.setMinimumWidth(340)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(debounce_ms)
        self._debounce.timeout.connect(self._apply_changes)

        root = QVBoxLayout(self)
        groups: dict[str, QFormLayout] = {}
        group_order: list[str] = []
        for spec in self._specs:
            group_name = getattr(spec, "group", "") or "基本"
            if group_name not in groups:
                box = QGroupBox(group_name, self)
                form = QFormLayout(box)
                form.setContentsMargins(10, 8, 10, 8)
                form.setSpacing(6)
                groups[group_name] = form
                group_order.append(group_name)
                root.addWidget(box)
            widget = self._make_control(spec)
            self.controls[spec.name] = widget
            label = QLabel(getattr(spec, "label", spec.name), self)
            tip = getattr(spec, "tip", "") or ""
            if tip:
                label.setToolTip(tip)
                widget.setToolTip(tip)
            groups[group_name].addRow(label, widget)

        self.error_label = QLabel(self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #f08080;")
        self.error_label.hide()
        root.addWidget(self.error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        self.reset_button: QPushButton = buttons.addButton("恢复默认", QDialogButtonBox.ButtonRole.ResetRole)
        self.reset_button.clicked.connect(self.reset_defaults)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.sync_from_params(self._last_params)
        self._restore_position()

    def _make_control(self, spec: Any) -> QWidget:
        kind = getattr(spec, "kind", "float")
        unit = (getattr(spec, "unit", "") or "").strip()
        suffix = f" {unit}" if unit and unit not in ("σ", "°", "%") else unit
        if kind == "float":
            box = QDoubleSpinBox(self)
            decimals = int(getattr(spec, "decimals", 2) or 2)
            box.setDecimals(decimals)
            lo = getattr(spec, "minimum", None)
            hi = getattr(spec, "maximum", None)
            box.setRange(-1e9 if lo is None else float(lo), 1e9 if hi is None else float(hi))
            step = getattr(spec, "step", None)
            if step is not None:
                box.setSingleStep(float(step))
            if suffix:
                box.setSuffix(suffix)
            box.setKeyboardTracking(True)
            box.valueChanged.connect(lambda _v=None, n=spec.name: self._on_control_changed(n))
            return box
        if kind == "int":
            box = QSpinBox(self)
            lo = getattr(spec, "minimum", None)
            hi = getattr(spec, "maximum", None)
            box.setRange(-1_000_000 if lo is None else int(lo), 1_000_000 if hi is None else int(hi))
            step = getattr(spec, "step", None)
            if step is not None:
                box.setSingleStep(int(step))
            if suffix:
                box.setSuffix(suffix)
            box.setKeyboardTracking(True)
            box.valueChanged.connect(lambda _v=None, n=spec.name: self._on_control_changed(n))
            return box
        if kind == "bool":
            box = QCheckBox(self)
            box.toggled.connect(lambda _v=None, n=spec.name: self._on_control_changed(n))
            return box
        if kind == "choice":
            box = QComboBox(self)
            for value, text in _normalize_choices(getattr(spec, "choices", None)):
                box.addItem(text, value)
            box.currentIndexChanged.connect(lambda _v=None, n=spec.name: self._on_control_changed(n))
            return box
        raise ValueError(f"不支持的参数类型：{kind}")

    def _read_control(self, spec: Any, widget: QWidget) -> Any:
        kind = getattr(spec, "kind", "float")
        if kind == "float":
            return float(widget.value())
        if kind == "int":
            return int(widget.value())
        if kind == "bool":
            return bool(widget.isChecked())
        if kind == "choice":
            return widget.currentData()
        return None

    def _write_control(self, spec: Any, widget: QWidget, value: Any) -> None:
        kind = getattr(spec, "kind", "float")
        if kind == "float" and _is_finite(value):
            widget.setValue(float(value))
        elif kind == "int" and _is_finite(value):
            widget.setValue(int(round(value)))
        elif kind == "bool":
            widget.setChecked(bool(value))
        elif kind == "choice":
            idx = widget.findData(value)
            if idx >= 0:
                widget.setCurrentIndex(idx)

    def _update_mode_enabled(self) -> None:
        mode_spec = next((s for s in self._specs if _is_winpos_mode_spec(s)), None)
        factor_spec = next((s for s in self._specs if _is_winpos_factor_spec(s)), None)
        fixed_spec = next((s for s in self._specs if _is_winpos_fixed_spec(s)), None)
        if mode_spec is None or (factor_spec is None and fixed_spec is None):
            return
        mode_val = self._read_control(mode_spec, self.controls[mode_spec.name])
        is_fixed = _mode_is_fixed(mode_val)
        if factor_spec is not None and factor_spec.name in self.controls:
            self.controls[factor_spec.name].setEnabled(not is_fixed)
        if fixed_spec is not None and fixed_spec.name in self.controls:
            self.controls[fixed_spec.name].setEnabled(is_fixed)

    def sync_from_params(self, params: dict[str, Any]) -> None:
        if self._applying:
            return
        self._syncing = True
        try:
            self._last_params = dict(params)
            self._dirty.clear()
            for spec in self._specs:
                widget = self.controls.get(spec.name)
                if widget is not None and spec.name in params:
                    self._write_control(spec, widget, params[spec.name])
            self._update_mode_enabled()
        finally:
            self._syncing = False

    def _on_control_changed(self, name: str) -> None:
        if self._syncing:
            return
        self._dirty.add(name)
        self._update_mode_enabled()
        self._debounce.start()

    def _collect_changes(self) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for spec in self._specs:
            if spec.name not in self._dirty:
                continue
            widget = self.controls.get(spec.name)
            if widget is None:
                continue
            val = self._read_control(spec, widget)
            if spec.name not in self._last_params or self._last_params[spec.name] != val:
                changes[spec.name] = val
        return changes

    def _apply_changes(self) -> None:
        changes = self._collect_changes()
        if not changes:
            self.error_label.hide()
            return
        self._applying = True
        try:
            effective = self._api.set_params(changes)
        except ValueError as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
            return
        finally:
            self._applying = False
        self.error_label.hide()
        self.sync_from_params(effective)
        self._api.remeasure()

    def reset_defaults(self) -> None:
        self._debounce.stop()
        self._applying = True
        try:
            effective = self._api.reset()
        finally:
            self._applying = False
        self.error_label.hide()
        self.sync_from_params(effective)
        self._api.remeasure()

    # ------------------------------------------------- geometry & focus
    def _restore_position(self) -> None:
        pos = _parse_pos(self._context.setting(SETTING_PANEL_POS))
        if pos is None:
            return
        x, y = pos
        screens = QGuiApplication.screens()
        if screens:
            if not any(s.availableGeometry().contains(x + 20, y + 20) for s in screens):
                return
        self.move(x, y)

    def _save_position(self) -> None:
        if self.isVisible():
            pos = self.pos()
            self._context.set_setting(SETTING_PANEL_POS, f"{pos.x()},{pos.y()}")

    def _restore_parent_focus(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        parent.activateWindow()
        central = parent.centralWidget() if hasattr(parent, "centralWidget") else None
        target = central if central is not None else parent
        target.setFocus()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._save_position()

    def done(self, result: int) -> None:
        self._debounce.stop()
        self._save_position()
        super().done(result)
        self._restore_parent_focus()

    def closeEvent(self, event) -> None:
        self._debounce.stop()
        self._save_position()
        super().closeEvent(event)
        self._restore_parent_focus()


# ------------------------------------------------------------------ controller

class SepHudController:
    """Connects the HUD, parameter panel, viewer frame changes, and ``sep_centroid``."""

    def __init__(self, context, api, hud):
        self.context = context
        self.api = api
        self.hud = hud
        self.dialog: SepParamsDialog | None = None
        self._specs = list(api.specs())
        self._unsubscribes: list[Callable[[], None]] = []

        hud.set_title(HUD_TITLE)
        hud.on_click(self.open_params)

        visible = _parse_bool(context.setting(SETTING_HUD_VISIBLE, False), default=False)
        hud.set_visible(visible)

        self.toggle_action = context.add_action(
            "SEP HUD", self.toggle_hud, shortcut="W", name="toggle_hud",
            tip="显示或隐藏画布右上角的 SEP 参数与测量结果",
        )
        self.toggle_action.setCheckable(True)
        self.toggle_action.setChecked(visible)

        clear_action = getattr(api, "clear_action", None)
        self.menu = None
        use_menu = (
            clear_action is not None
            and callable(getattr(context, "add_menu", None))
            and callable(getattr(context, "set_action_in_context_menu", None))
        )
        if use_menu:
            try:
                context.set_action_in_context_menu(clear_action, False)
            except ValueError:
                use_menu = False
        if use_menu:
            self.params_action = context.add_action(
                "SEP 参数…", self.open_params, shortcut="Shift+Q", name="params",
                tip="打开 SEP 质心测量参数面板", in_context_menu=False,
            )
            self.menu = context.add_menu("SEP 质心", tip="SEP 质心参数与标记清理")
            self.menu.addAction(self.params_action)
            self.menu.addAction(clear_action)
        else:
            self.params_action = context.add_action(
                "SEP 参数…", self.open_params, shortcut="Shift+Q", name="params",
                tip="打开 SEP 质心测量参数面板",
            )

        self._unsubscribes.append(api.subscribe(self._on_service_event))
        if callable(getattr(api, "subscribe_picks", None)):
            self._unsubscribes.append(api.subscribe_picks(self._on_pick))
        context.on_frame_changed(self.refresh_hud)
        if hasattr(context, "on_disable"):
            context.on_disable(self.cleanup)

        parent = context.dialog_parent()
        if parent is not None and hasattr(parent, "destroyed"):
            parent.destroyed.connect(lambda *_: self.cleanup(close_dialog=False))

        self.refresh_hud()

    def refresh_hud(self) -> None:
        rows = format_hud_rows(
            self.api.params(),
            self._specs,
            self.api.last(),
            frame=self.context.frame(),
        )
        self.hud.set_rows(rows)

    def _on_service_event(self, event: str) -> None:
        if event == "params" and self.dialog is not None and self.dialog.isVisible():
            self.dialog.sync_from_params(self.api.params())
        self.refresh_hud()

    def _on_pick(self, _frame, result) -> None:
        if result is not None:
            return
        if not self.hud.is_visible():
            self.toggle_action.trigger()
        collapsed = getattr(self.context, "huds_collapsed", None)
        if callable(collapsed) and collapsed():
            self.context.set_huds_collapsed(False)

    def toggle_hud(self) -> None:
        visible = not self.hud.is_visible()
        self.hud.set_visible(visible)
        self.toggle_action.setChecked(visible)
        self.context.set_setting(SETTING_HUD_VISIBLE, visible)
        if visible:
            self.refresh_hud()

    def open_params(self) -> None:
        if self.dialog is None:
            self.dialog = SepParamsDialog(self.context, self.api, self.context.dialog_parent())
        else:
            self.dialog.sync_from_params(self.api.params())
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def cleanup(self, *, close_dialog=True) -> None:
        for unsub in self._unsubscribes:
            try:
                unsub()
            except Exception:
                pass
        self._unsubscribes.clear()
        if close_dialog and self.dialog is not None:
            self.dialog.close()
        self.dialog = None


def register(context) -> SepHudController:
    if not (callable(getattr(context, "hud", None))
            and callable(getattr(context, "on_frame_changed", None))):
        raise RuntimeError("需要 AstroView Lite 0.2.0 或更新")
    try:
        api = context.service("sep_centroid")
    except LookupError as exc:
        raise RuntimeError("需要 sep_centroid 1.1.0 或更新") from exc
    if not all(callable(getattr(api, name, None)) for name in _REQUIRED_SERVICE_METHODS):
        raise RuntimeError("需要 sep_centroid 1.1.0 或更新")
    hud = context.hud()
    return SepHudController(context, api, hud)
