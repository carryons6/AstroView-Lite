"""Tests for the sep_hud plugin: formatting, panel controls, focus/Esc, dependencies, and e2e."""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for, wait_until
from test_plugins import write_plugin

application()
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QAction, QKeySequence  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QSpinBox  # noqa: E402

from astroview_lite.plugin_api import FrameView, PluginContext  # noqa: E402
from astroview_lite.plugin_dialogs import PluginManagerDialog  # noqa: E402
from astroview_lite.plugins import PluginHost  # noqa: E402
from astroview_lite.window import MainWindow  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "plugin-examples" / "sep_hud"


def _load_sep_hud_module():
    spec = importlib.util.spec_from_file_location("sep_hud_under_test", PLUGIN_DIR / "sep_hud.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


if not (ROOT / "plugin-examples").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")
sep_hud = _load_sep_hud_module()


# --------------------------------------------------------------- test doubles

@dataclass(frozen=True)
class _FakeParamSpec:
    name: str
    label: str
    group: str
    kind: str
    default: object
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    decimals: int = 2
    unit: str = ""
    choices: object = ()
    tip: str = ""


@dataclass(frozen=True)
class _FakeMeasurement:
    ok: bool
    reason: str = ""
    click: tuple[float, float] | None = None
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
    elapsed_ms: float | None = None
    params: dict | None = None


def _default_specs() -> list[_FakeParamSpec]:
    return [
        _FakeParamSpec("detect_sigma", "检测阈值", "基本", "float", 3.0, 0.5, 50.0, 0.5, 1, "σ", (), "sep.extract 阈值"),
        _FakeParamSpec("minarea", "最小面积", "基本", "int", 3, 1, 100, 1, 0, "px", (), "最小连通像素数"),
        _FakeParamSpec(
            "winpos_mode", "winpos 窗口", "基本", "choice", "factor",
            choices=[("factor", "× r50"), ("fixed", "固定像素")], tip="窗口 σ 计算方式",
        ),
        _FakeParamSpec("winpos_factor", "winpos 系数", "基本", "float", round(2.0 / 2.35, 3), 0.2, 3.0, 0.05, 2, "× r50"),
        _FakeParamSpec("winpos_sigma", "winpos 固定 σ", "基本", "float", 2.0, 0.3, 30.0, 0.1, 2, "px"),
        _FakeParamSpec("max_offset", "匹配距离", "基本", "float", 8.0, 1.0, 100.0, 1.0, 1, "px"),
        _FakeParamSpec("deblend_nthresh", "去混合阈值数", "高级", "int", 32, 1, 64, 1, 0, ""),
        _FakeParamSpec("deblend_cont", "去混合最小对比度", "高级", "float", 0.005, 0.0, 1.0, 0.001, 4, ""),
        _FakeParamSpec("filter_kernel", "检测前卷积", "高级", "bool", True),
        _FakeParamSpec("small_half", "小切片半宽", "高级", "int", 16, 4, 128, 1, 0, "px"),
        _FakeParamSpec("large_half", "大切片半宽", "高级", "int", 48, 8, 256, 1, 0, "px"),
        _FakeParamSpec("radius_per_r50", "圆圈半径系数", "高级", "float", 3.0, 1.0, 10.0, 0.5, 1, "× r50"),
        _FakeParamSpec("min_radius", "最小半径", "高级", "float", 3.0, 1.0, 30.0, 0.5, 1, "px"),
    ]


class _FakeHud:
    def __init__(self):
        self.title = ""
        self.rows: list[tuple[str, str]] = []
        self._visible = False
        self._click_cb = None

    def set_title(self, title: str) -> None:
        self.title = title

    def set_rows(self, rows: list[tuple[str, str]]) -> None:
        self.rows = list(rows)

    def set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)

    def is_visible(self) -> bool:
        return self._visible

    def on_click(self, callback) -> None:
        self._click_cb = callback

    def trigger_click(self) -> None:
        if self._click_cb is not None:
            self._click_cb()


class _FakeCentroidService:
    def __init__(self, specs: list[_FakeParamSpec] | None = None):
        self._specs = specs if specs is not None else _default_specs()
        self._params = {s.name: s.default for s in self._specs}
        self._last: _FakeMeasurement | None = None
        self._has_click = False
        self._subscribers: list = []
        self.set_params_calls: list[dict] = []
        self.remeasure_calls = 0
        self.circle_count = 0

    def specs(self):
        return list(self._specs)

    def params(self):
        return dict(self._params)

    def set_params(self, changes: dict):
        self.set_params_calls.append(dict(changes))
        merged = dict(self._params)
        merged.update(changes)
        if merged.get("small_half", 16) > merged.get("large_half", 48):
            raise ValueError("小切片半宽不能大于大切片半宽")
        if merged.get("detect_sigma", 3.0) < 0.5:
            raise ValueError("检测阈值不能小于 0.5")
        self._params = merged
        self._notify("params")
        return dict(self._params)

    def reset(self):
        self._params = {s.name: s.default for s in self._specs}
        self._notify("params")
        return dict(self._params)

    def last(self):
        return self._last

    def simulate_click(self):
        self._has_click = True
        return self.remeasure()

    def clear_measurement(self):
        self._has_click = False
        self._last = None
        self.circle_count = 0
        self._notify("cleared")

    def remeasure(self):
        self.remeasure_calls += 1
        if not self._has_click:
            return None
        thresh = float(self._params["detect_sigma"])
        if thresh > 10.0:
            self._last = _FakeMeasurement(
                ok=False,
                reason=f"未检测到源（阈值 {thresh:.1f}σ）",
                click=(40.0, 20.0),
                cutout=2 * int(self._params["small_half"]) + 1,
                elapsed_ms=1.8,
                params=dict(self._params),
            )
            self.circle_count = 0
        else:
            self._last = _FakeMeasurement(
                ok=True,
                click=(40.0, 20.0),
                x=40.125,
                y=20.250,
                ra=150.0,
                dec=-2.5,
                r50=2.35,
                fwhm=4.70,
                a=2.10,
                b=1.85,
                theta=35.0,
                peak=1234.5,
                background=10.2,
                rms=1.45,
                flux=5432.1,
                flux_err=128.4,
                snr=42.3,
                npix=19,
                n_sources=1,
                winpos_converged=True,
                cutout=2 * int(self._params["small_half"]) + 1,
                elapsed_ms=2.4,
                params=dict(self._params),
            )
            self.circle_count = 1
        self._notify("result")
        return self._last

    def subscribe(self, callback):
        self._subscribers.append(callback)

        def unsubscribe():
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return unsubscribe

    def _notify(self, event: str):
        for cb in list(self._subscribers):
            cb(event)


class _FakeContext:
    def __init__(self, service, parent=None, *, settings: dict | None = None, frame=None):
        self._service = service
        self._parent = parent
        self._settings = settings if settings is not None else {}
        self._frame = frame
        self.fake_hud = _FakeHud()
        self.actions: list[QAction] = []
        self._frame_callbacks: list = []

    def hud(self):
        return self.fake_hud

    def on_frame_changed(self, callback):
        self._frame_callbacks.append(callback)

    def emit_frame_changed(self, frame=None):
        self._frame = frame
        for cb in list(self._frame_callbacks):
            cb()

    def service(self, name: str):
        if name == "sep_centroid" and self._service is not None:
            return self._service
        raise LookupError(name)

    def add_action(self, text: str, callback, *, shortcut: str = "", tip: str = "",
                   needs_image: bool = False, name: str = "") -> QAction:
        action = QAction(text, self._parent)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.setToolTip(tip or text)
        action.triggered.connect(lambda _=False: callback())
        self.actions.append(action)
        return action

    def frame(self):
        return self._frame

    def dialog_parent(self):
        return self._parent

    def setting(self, key: str, default=None):
        return self._settings.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self._settings[key] = value


# --------------------------------------------------------------- formatting tests

class FormatHudRowsTests(unittest.TestCase):
    def test_empty_and_non_fits_rows(self):
        specs = _default_specs()
        params = {s.name: s.default for s in specs}
        rows = dict(sep_hud.format_hud_rows(params, specs, None))
        self.assertEqual(rows["检测阈值"], "3.0σ")
        self.assertEqual(rows["最小面积"], "3 px")
        self.assertIn("r50", rows["winpos σ"])
        self.assertEqual(rows["匹配距离"], "8.0 px")
        self.assertEqual(rows["切片"], "33 / 97 px")
        self.assertEqual(rows["上次测量"], "按 Q 后单击目标")

        raster = FrameView(Path("a.png"), "raster", 10, 10)
        rows_raster = dict(sep_hud.format_hud_rows(params, specs, None, frame=raster))
        self.assertEqual(rows_raster["上次测量"], "仅支持 FITS 图像")

    def test_successful_measurement_with_wcs_and_fallback(self):
        specs = _default_specs()
        params = {s.name: s.default for s in specs}
        params["winpos_mode"] = "fixed"
        params["winpos_sigma"] = 2.5
        m = _FakeMeasurement(
            ok=True, click=(10.0, 20.0), x=10.125, y=20.5, ra=150.0, dec=-2.5,
            r50=2.345, fwhm=4.69, a=2.1, b=1.8, theta=35.25,
            peak=1234.56, background=10.25, rms=1.5, flux=5432.1, flux_err=100.0, snr=54.32,
            npix=18, n_sources=2, winpos_converged=False, cutout=33, elapsed_ms=3.45,
        )
        rows = sep_hud.format_hud_rows(params, specs, m)
        self.assertIn(("", ""), rows)
        mapping = dict(rows)
        self.assertEqual(mapping["winpos σ"], "2.5 px")
        self.assertEqual(mapping["切片"], "33×33 px")
        self.assertEqual(mapping["X"], "11.125")  # 1-based FITS pixel
        self.assertEqual(mapping["Y"], "21.500")
        self.assertEqual(mapping["RA"], "10:00:00.00")
        self.assertEqual(mapping["Dec"], "-02:30:00.0")
        self.assertEqual(mapping["r50 / FWHM"], "2.35 / 4.69 px")
        self.assertEqual(mapping["椭圆 a, b, θ"], "2.10, 1.80 px, 35.2°")
        self.assertIn("未收敛", mapping["winpos"])
        self.assertIn("3.5 ms", mapping["winpos"])

    def test_failed_measurement_has_reason_row_and_no_wcs(self):
        specs = _default_specs()
        params = {s.name: s.default for s in specs}
        m = _FakeMeasurement(ok=False, reason="最近的源距单击点 12.4 px，超过 8 px", cutout=33, elapsed_ms=1.2)
        rows = dict(sep_hud.format_hud_rows(params, specs, m))
        self.assertEqual(rows["上次测量"], "失败")
        self.assertEqual(rows["原因"], "最近的源距单击点 12.4 px，超过 8 px")
        self.assertNotIn("X", rows)
        self.assertNotIn("RA", rows)


# ------------------------------------------------------- panel & controller tests

class SepHudPanelTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.service = _FakeCentroidService()
        self.settings: dict = {}
        self.ctx = _FakeContext(self.service, settings=self.settings)
        self.controller = sep_hud.register(self.ctx)
        self.addCleanup(self.controller.cleanup)

    def test_actions_default_hidden_and_persist_visibility(self):
        self.assertEqual(self.ctx.fake_hud.title, "SEP 质心")
        self.assertFalse(self.ctx.fake_hud.is_visible())
        self.assertEqual([a.text() for a in self.ctx.actions], ["SEP HUD", "SEP 参数…"])
        self.assertEqual(self.ctx.actions[0].shortcut().toString(), "W")
        self.assertEqual(self.ctx.actions[1].shortcut().toString(), "Shift+Q")

        self.controller.toggle_hud()
        self.assertTrue(self.ctx.fake_hud.is_visible())
        self.assertTrue(self.settings["hud_visible"])

        # Re-registering with the same settings restores HUD visibility.
        ctx2 = _FakeContext(self.service, settings=self.settings)
        ctrl2 = sep_hud.register(ctx2)
        self.addCleanup(ctrl2.cleanup)
        self.assertTrue(ctx2.fake_hud.is_visible())
        self.assertTrue(ctrl2.toggle_action.isChecked())

    def test_panel_controls_debounce_failure_reset_and_validation(self):
        self.service.simulate_click()
        self.ctx.fake_hud.trigger_click()
        dialog = self.controller.dialog
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())

        self.assertIsInstance(dialog.controls["detect_sigma"], QDoubleSpinBox)
        self.assertIsInstance(dialog.controls["minarea"], QSpinBox)
        self.assertIsInstance(dialog.controls["winpos_mode"], QComboBox)
        self.assertIsInstance(dialog.controls["filter_kernel"], QCheckBox)
        self.assertEqual(dialog.controls["detect_sigma"].toolTip(), "sep.extract 阈值")

        # Rapid edits coalesce into a single debounced set_params + remeasure after 200 ms.
        before_remeasures = self.service.remeasure_calls
        dialog.controls["detect_sigma"].setValue(15.0)
        dialog.controls["detect_sigma"].setValue(50.0)
        self.assertEqual(len(self.service.set_params_calls), 0, "must wait for 200 ms debounce")
        self.assertTrue(wait_until(lambda: len(self.service.set_params_calls) == 1, 2000))
        self.assertEqual(self.service.set_params_calls[-1], {"detect_sigma": 50.0})
        self.assertEqual(self.service.remeasure_calls, before_remeasures + 1)
        self.assertEqual(self.service.circle_count, 0)
        hud_map = dict(self.ctx.fake_hud.rows)
        self.assertEqual(hud_map["上次测量"], "失败")
        self.assertIn("50.0σ", hud_map["原因"])

        # Invalid cross-field combination shows inline error without calling remeasure.
        before_err_remeasures = self.service.remeasure_calls
        dialog.controls["small_half"].setValue(60)
        self.assertTrue(wait_until(lambda: dialog.error_label.isVisible(), 2000))
        self.assertIn("小切片半宽", dialog.error_label.text())
        self.assertEqual(self.service.remeasure_calls, before_err_remeasures)

        # Reset defaults clears error, restores default threshold, and remeasures.
        dialog.reset_button.click()
        self.assertFalse(dialog.error_label.isVisible())
        self.assertEqual(self.service.params()["detect_sigma"], 3.0)
        self.assertEqual(self.service.circle_count, 1)
        self.assertEqual(dict(self.ctx.fake_hud.rows)["X"], "41.125")

    def test_panel_remembers_position(self):
        self.controller.open_params()
        dialog = self.controller.dialog
        dialog.move(120, 140)
        self.app.processEvents()
        dialog.close()
        self.assertEqual(self.settings.get("panel_pos"), f"{dialog.pos().x()},{dialog.pos().y()}")


# --------------------------------------------------- window focus & Esc tests

class SepHudWindowFocusTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.window.resize(900, 700)
        self.window.show()
        fits_path = self.root / "star.fits"
        fits.PrimaryHDU(np.linspace(0, 100, 100, dtype=np.float32).reshape(10, 10)).writeto(fits_path)
        self.window.open_paths([fits_path])
        self.assertTrue(wait_for(self.window.frameChanged), "FITS load timed out")
        self.service = _FakeCentroidService()
        self.ctx = _FakeContext(self.service, parent=self.window)
        self.controller = sep_hud.register(self.ctx)
        self.addCleanup(self.controller.cleanup)

    def test_typing_in_panel_does_not_trigger_viewer_shortcuts(self):
        self.window.canvas.fit()
        self.assertTrue(self.window.canvas.is_fit())
        initial_stretch = self.window.display_settings().stretch
        initial_interval = self.window.display_settings().interval

        self.controller.open_params()
        dialog = self.controller.dialog
        spin = dialog.controls["detect_sigma"]
        dialog.activateWindow()
        spin.setFocus()
        self.app.processEvents()

        for key in (Qt.Key.Key_1, Qt.Key.Key_S, Qt.Key.Key_R):
            QTest.keyClick(spin, key)
            self.app.processEvents()

        self.assertTrue(self.window.canvas.is_fit(), "1 must not switch viewer to 1:1")
        self.assertEqual(self.window.display_settings().stretch, initial_stretch, "S must not cycle stretch")
        self.assertEqual(self.window.display_settings().interval, initial_interval, "R must not cycle interval")

    def test_escape_closes_panel_returns_focus_and_preserves_window_escape_order(self):
        cancelled = []
        self.window.canvas.pickCancelled.connect(lambda: cancelled.append(True))
        self.window._set_fullscreen(True)
        self.window._set_pin(QPointF(2.5, 2.5))
        self.window.canvas.begin_pick("单击目标")
        self.window.toggle_help()
        self.app.processEvents()

        self.controller.open_params()
        dialog = self.controller.dialog
        dialog.activateWindow()
        dialog.controls["detect_sigma"].setFocus()
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())

        # Esc 1: closes parameter panel only; focus returns to MainWindow/canvas.
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertIs(QApplication.activeWindow(), self.window)
        self.assertIs(QApplication.focusWidget(), self.window.canvas)
        self.assertTrue(self.window.help_overlay.isVisible())
        self.assertTrue(self.window.canvas.is_picking())
        self.assertTrue(self.window.isFullScreen())
        self.assertIsNotNone(self.window._pin)

        # Subsequent Esc presses follow original order: help -> pick -> fullscreen -> pin.
        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.help_overlay.isVisible())
        self.assertTrue(self.window.canvas.is_picking())

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.canvas.is_picking())
        self.assertEqual(cancelled, [True])
        self.assertTrue(self.window.isFullScreen())

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.isFullScreen())
        self.assertIsNotNone(self.window._pin)

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertIsNone(self.window._pin)


# ------------------------------------------------------- missing dependency tests

class SepHudDependencyTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.host = PluginHost(self.window, self.settings)

    def _copy_sep_hud(self, plugins_dir: Path) -> Path:
        dest = plugins_dir / "sep_hud"
        dest.mkdir(parents=True)
        for name in ("plugin.json", "sep_hud.py"):
            (dest / name).write_text((PLUGIN_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        return dest

    def test_old_viewer_without_hud_api_shows_upgrade_message(self):
        plugins_dir = self.root / "plugins_old_viewer"
        write_plugin(plugins_dir, "sep_centroid", "def register(context):\n    pass\n", version="1.1.0")
        self._copy_sep_hud(plugins_dir)

        # Simulate an older 0.1.0 viewer where PluginContext has no hud() method.
        with self.assertLogs("astroview_lite.plugins", "ERROR"), \
                mock.patch.object(PluginContext, "hud", None, create=True):
            self.host.load([plugins_dir])

        info = self.host.get("sep_hud")
        self.assertIsNotNone(info)
        self.assertEqual(info.status, "failed")
        self.assertIn("需要 AstroView Lite 0.2.0 或更新", info.error)

        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        rows = {
            dialog.listing.topLevelItem(i).text(0): dialog.listing.topLevelItem(i).text(3)
            for i in range(dialog.listing.topLevelItemCount())
        }
        self.assertIn("需要 AstroView Lite 0.2.0 或更新", rows["SEP HUD 与参数"])

    def test_old_sep_centroid_1_0_shows_upgrade_message(self):
        plugins_dir = self.root / "plugins_old_centroid"
        # sep_centroid 1.0.0 loads fine, but does not provide the "sep_centroid" service.
        write_plugin(plugins_dir, "sep_centroid", "def register(context):\n    pass\n", version="1.0.0")
        self._copy_sep_hud(plugins_dir)

        fake_hud = _FakeHud()
        with self.assertLogs("astroview_lite.plugins", "ERROR"), \
                mock.patch.object(PluginContext, "hud", lambda _self: fake_hud, create=True), \
                mock.patch.object(PluginContext, "on_frame_changed", lambda _self, cb: None, create=True):
            self.host.load([plugins_dir])

        info = self.host.get("sep_hud")
        self.assertIsNotNone(info)
        self.assertEqual(info.status, "failed")
        self.assertIn("需要 sep_centroid 1.1.0 或更新", info.error)

        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        rows = {
            dialog.listing.topLevelItem(i).text(0): dialog.listing.topLevelItem(i).text(3)
            for i in range(dialog.listing.topLevelItemCount())
        }
        self.assertIn("需要 sep_centroid 1.1.0 或更新", rows["SEP HUD 与参数"])


# The core-only environment may omit SEP. In the release environment the full plugin chain is required.
@unittest.skipIf(importlib.util.find_spec("sep") is None, "optional SEP library is not installed")
class SepHudRealIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.window.resize(900, 700)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.window.set_plugin_host(self.host)
        self.host.load([ROOT / "plugin-examples"])

    def test_end_to_end_measure_hud_threshold_and_reset(self):
        self.assertIn("sep_hud", self.host.loaded())
        yy, xx = np.mgrid[0:128, 0:128]
        rng = np.random.default_rng(7)
        # A peak signal of 12.5 times the background rms is detected at 3σ and rejected at 50σ.
        data = (rng.normal(100.0, 2.0, (128, 128))
                + 25.0 * np.exp(-((xx - 64.3) ** 2 + (yy - 50.7) ** 2) / (2 * 2.2 ** 2))).astype(np.float32)
        fits_path = self.root / "synthetic.fits"
        fits.PrimaryHDU(data).writeto(fits_path)
        self.window.open_paths([fits_path])
        self.assertTrue(wait_for(self.window.frameChanged), "FITS load timed out")

        # Press Q and click on the synthetic star.
        measure_act = next(a for a in self.window.plugin_actions if a.text() == "测量质心")
        hud_act = next(a for a in self.window.plugin_actions if a.text() == "SEP HUD")
        self.assertIsNone(self.window.canvas.hud("sep_hud"))
        measure_act.trigger()
        self.assertTrue(self.window.canvas.is_picking())
        self.assertIsNotNone(self.window.canvas.hud("sep_hud"))  # before the click
        self.assertTrue(hud_act.isChecked())
        measure_act.trigger()  # cancel an armed pick; the visible HUD stays open
        self.assertFalse(self.window.canvas.is_picking())
        self.assertTrue(hud_act.isChecked())
        hud_act.trigger()
        self.assertIsNone(self.window.canvas.hud("sep_hud"))
        if "hud_manager" in self.host.loaded():
            manager = self.host.service("hud_manager")
            manager.set_visible("sep_hud", True)
            manager.set_collapsed(True, quiet=True)
            self.assertIsNone(self.window.canvas.hud("sep_hud"))
        measure_act.trigger()
        self.assertTrue(hud_act.isChecked())
        self.assertIsNotNone(self.window.canvas.hud("sep_hud"))
        star_canvas = QPointF(64.3 + 0.5, 128 - 50.7 - 0.5)
        self.window.canvas.picked.emit(star_canvas)
        self.app.processEvents()

        api = self.host.service("sep_centroid")
        first = api.last()
        self.assertIsNotNone(first)
        self.assertTrue(first.ok)
        self.assertEqual(self.host.overlay_count(self.host.get("sep_centroid")), 1)

        # Check HUD rows exposed on canvas/host match first.x+1 and first.y+1.
        hud = self.window.canvas.hud("sep_hud")
        self.assertIsNotNone(hud)
        hud_map = dict(hud.rows)
        self.assertEqual(hud_map.get("X"), f"{first.x + 1.0:.3f}")
        self.assertEqual(hud_map.get("Y"), f"{first.y + 1.0:.3f}")

        panel_act = next(a for a in self.window.plugin_actions if a.text() == "SEP 参数…")
        panel_act.trigger()
        self.app.processEvents()
        dialogs = [w for w in QApplication.topLevelWidgets()
                   if type(w).__name__ == "SepParamsDialog" and w.isVisible()]
        self.assertEqual(len(dialogs), 1)
        dialog = dialogs[0]

        # Find threshold control (first float basic spec) and raise to 50 -> failure & circle cleared.
        thresh_spec = next(s for s in api.specs() if "阈值" in s.label)
        dialog.controls[thresh_spec.name].setValue(50.0)
        self.assertTrue(wait_until(lambda: api.last() is not None and not api.last().ok, 2000))
        self.assertEqual(self.host.overlay_count(self.host.get("sep_centroid")), 0)

        # Reset defaults -> result and circle recover.
        dialog.reset_button.click()
        self.app.processEvents()
        recovered = api.last()
        self.assertIsNotNone(recovered)
        self.assertTrue(recovered.ok)
        self.assertAlmostEqual(recovered.x, first.x, places=6)
        self.assertAlmostEqual(recovered.y, first.y, places=6)
        self.assertEqual(self.host.overlay_count(self.host.get("sep_centroid")), 1)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
