"""Tests for the hud_manager plugin: submenu folding, batch controls, collapse, hot-import and e2e."""
from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from test_plugins import write_plugin

application()
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from astroview_lite.plugin_api import PluginContext  # noqa: E402
from astroview_lite.plugin_dialogs import PluginManagerDialog, ShortcutDialog  # noqa: E402
from astroview_lite.plugins import PluginHost  # noqa: E402
from astroview_lite.window import MainWindow  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "plugin-examples"
HUD_MANAGER_DIR = EXAMPLES / "hud_manager"

if not HUD_MANAGER_DIR.is_dir():
    raise unittest.SkipTest("Optional hud_manager plugin example is not present in this checkout")


def _copy_plugin(source: Path, destination_root: Path) -> Path:
    target = destination_root / source.name
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return target


def _menu_action(menu, text: str):
    return next((a for a in menu.actions() if a.text() == text or a.text().startswith(text + "\t")), None)


def _send_key(widget, key, modifiers=Qt.KeyboardModifier.NoModifier, text: str = "") -> None:
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(widget, QKeyEvent(kind, key, modifiers, text))
    if modifiers != Qt.KeyboardModifier.NoModifier:
        # Qt's offscreen platform keeps the last KeyPress modifiers in QApplication.keyboardModifiers().
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, Qt.Key.Key_unknown, Qt.KeyboardModifier.NoModifier))


class HudManagerTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.window.resize(800, 600)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.window.set_plugin_host(self.host)
        self.plugins = self.root / "plugins"
        self.plugins.mkdir()

    def open_fits(self, name: str = "frame.fits") -> Path:
        path = self.root / name
        fits.PrimaryHDU(np.ones((64, 64), dtype=np.float32)).writeto(path)
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "FITS load timed out")
        return path

    def test_empty_hud_list_shows_placeholder_and_disables_batch_items(self):
        _copy_plugin(HUD_MANAGER_DIR, self.plugins)
        self.host.load([self.plugins])
        manager = self.host.service("hud_manager")
        self.assertEqual(manager.entries(), [])

        top_menu = self.window.context_menu(QPoint(10, 10))
        hud_root = _menu_action(top_menu, "HUD 管理")
        self.assertIsNotNone(hud_root)
        self.assertIs(hud_root.menu(), manager.menu)
        manager.menu.aboutToShow.emit()

        placeholder = _menu_action(manager.menu, "（无已声明的 HUD 插件）")
        self.assertIsNotNone(placeholder)
        self.assertFalse(placeholder.isEnabled())
        self.assertFalse(_menu_action(manager.menu, "全部显示").isEnabled())
        self.assertFalse(_menu_action(manager.menu, "全部隐藏").isEnabled())

        # Triggering collapse with no HUDs gives a clear toast and does not stick checked.
        manager.collapse_action.trigger()
        self.assertFalse(manager.is_collapsed())
        self.assertFalse(manager.collapse_action.isChecked())
        self.assertIn("没有可收纳", self.window.canvas.toast())

    def test_collects_huds_regardless_of_load_order_and_folds_toggles(self):
        # Alphabetically BEFORE hud_manager ("a_hud") and AFTER hud_manager ("z_hud", "minimal_hud").
        write_plugin(self.plugins, "a_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("甲 HUD")
                hud.set_rows([("状态", "甲")])
                hud.set_visible(False)
                def toggle():
                    v = not hud.is_visible()
                    hud.set_visible(v)
                    act.setChecked(v)
                act = context.add_action("甲 HUD", toggle, shortcut="Ctrl+Shift+A", name="toggle_hud")
                act.setCheckable(True)
                act.setChecked(False)
                context.add_action("甲参数…", lambda: None, name="params")
        """, name="甲 HUD", hud={"label": "甲 HUD", "action": "toggle_hud"})

        write_plugin(self.plugins, "z_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("乙 HUD")
                hud.set_rows([("状态", "乙")])
                hud.set_visible(True)
                def toggle():
                    v = not hud.is_visible()
                    hud.set_visible(v)
                    act.setChecked(v)
                act = context.add_action("原始开关", toggle, shortcut="Ctrl+Shift+B", name="hud")
                act.setCheckable(True)
                act.setChecked(True)
        """, name="乙 HUD", hud={"label": "乙自定义名", "action": "hud"})

        write_plugin(self.plugins, "minimal_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("极简信息")
                hud.set_rows([("大气质量", "1.12")])
                hud.set_visible(True)
        """, name="极简 HUD", hud=True)

        write_plugin(self.plugins, "regular_tool", """
            def register(context):
                context.add_action("普通工具", lambda: None)
        """, name="普通工具")

        _copy_plugin(HUD_MANAGER_DIR, self.plugins)
        self.host.load([self.plugins])
        self.open_fits()

        manager = self.host.service("hud_manager")
        self.assertEqual([e.plugin_id for e in manager.entries()], ["a_hud", "minimal_hud", "z_hud"])

        # Top-level context menu has HUD 管理, 甲参数…, 普通工具, but NOT the folded HUD toggles or collapse action.
        top_texts = [a.text() for a in self.window.context_menu(QPoint(10, 10)).actions() if not a.isSeparator()]
        self.assertIn("HUD 管理", top_texts)
        self.assertIn("甲参数…", top_texts)
        self.assertIn("普通工具", top_texts)
        self.assertNotIn("甲 HUD", top_texts)
        self.assertNotIn("原始开关", top_texts)
        self.assertNotIn("暂收全部 HUD", top_texts)

        # Submenu lists every declared HUD with accurate initial checked state.
        manager.menu.aboutToShow.emit()
        item_a = _menu_action(manager.menu, "甲 HUD")
        item_min = _menu_action(manager.menu, "极简信息")
        item_z = _menu_action(manager.menu, "乙自定义名")
        self.assertIsNotNone(item_a)
        self.assertIsNotNone(item_min)
        self.assertIsNotNone(item_z)
        self.assertFalse(item_a.isChecked())
        self.assertTrue(item_min.isChecked())
        self.assertTrue(item_z.isChecked())
        self.assertIn("Ctrl+Shift+B", item_z.text())

        # Shortcut for folded action still works via window and appears in ShortcutDialog.
        a_toggle = next(e.toggle_action for e in manager.entries() if e.plugin_id == "a_hud")
        self.assertEqual(a_toggle.shortcut().toString(), "Ctrl+Shift+A")
        _send_key(self.window.canvas, Qt.Key.Key_A,
                  Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        self.app.processEvents()
        self.assertTrue(a_toggle.isChecked())
        self.assertIsNotNone(self.window.canvas.hud("a_hud"))

        dialog = ShortcutDialog(self.host, self.window)
        dialog_texts = [a.text() for a, _ in dialog.rows]
        dialog.close()
        self.assertNotIn("HUD 管理", dialog_texts)
        self.assertIn("甲 HUD", dialog_texts)
        self.assertIn("暂收全部 HUD", dialog_texts)

        # Collapse hides all canvas HUD panels without losing individual checked states.
        _send_key(self.window.canvas, Qt.Key.Key_W, Qt.KeyboardModifier.ShiftModifier, "W")
        self.app.processEvents()
        self.assertTrue(manager.is_collapsed())
        self.assertTrue(manager.collapse_action.isChecked())
        self.assertIsNone(self.window.canvas.hud("a_hud"))
        self.assertIsNone(self.window.canvas.hud("z_hud"))
        self.assertIsNone(self.window.canvas.hud("minimal_hud"))
        self.assertTrue(a_toggle.isChecked())

        # Frame change refreshing a HUD must NOT un-collapse.
        self.open_fits("frame2.fits")
        self.assertTrue(manager.is_collapsed())
        self.assertIsNone(self.window.canvas.hud("a_hud"))

        # Pressing Shift+W again restores all previously enabled HUD panels.
        _send_key(self.window.canvas, Qt.Key.Key_W, Qt.KeyboardModifier.ShiftModifier, "W")
        self.app.processEvents()
        self.assertFalse(manager.is_collapsed())
        self.assertIsNotNone(self.window.canvas.hud("a_hud"))
        self.assertIsNotNone(self.window.canvas.hud("z_hud"))
        self.assertIsNotNone(self.window.canvas.hud("minimal_hud"))

        # Hide all disables every declared HUD.
        manager.hide_all()
        self.assertFalse(a_toggle.isChecked())
        self.assertIsNone(self.window.canvas.hud("a_hud"))
        self.assertIsNone(self.window.canvas.hud("z_hud"))
        self.assertIsNone(self.window.canvas.hud("minimal_hud"))

        # Turning one HUD on while collapsed automatically expands so it appears immediately.
        manager.set_collapsed(True)
        a_toggle.trigger()
        self.assertFalse(manager.is_collapsed())
        self.assertIsNotNone(self.window.canvas.hud("a_hud"))

        # Show all enables every declared HUD and expands.
        manager.set_collapsed(True)
        manager.show_all()
        self.assertFalse(manager.is_collapsed())
        self.assertIsNotNone(self.window.canvas.hud("a_hud"))
        self.assertIsNotNone(self.window.canvas.hud("z_hud"))
        self.assertIsNotNone(self.window.canvas.hud("minimal_hud"))

    def test_minimalist_hud_visibility_persists_across_restarts(self):
        write_plugin(self.plugins, "minimal_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("站址气象")
                hud.set_rows([("湿度", "32%")])
                hud.set_visible(True)
        """, name="气象 HUD", hud=True)
        _copy_plugin(HUD_MANAGER_DIR, self.plugins)
        self.host.load([self.plugins])
        self.open_fits()

        manager = self.host.service("hud_manager")
        self.assertIsNotNone(self.window.canvas.hud("minimal_hud"))
        self.assertTrue(manager.set_visible("minimal_hud", False))
        self.assertIsNone(self.window.canvas.hud("minimal_hud"))

        # Start a new window with the same settings: minimal_hud stays hidden.
        window2 = MainWindow(self.settings)
        self.addCleanup(window2.close)
        host2 = PluginHost(window2, self.settings)
        window2.set_plugin_host(host2)
        host2.load([self.plugins])
        self.assertFalse(host2.hud_state("minimal_hud").visible)

    def test_hot_import_in_both_orders_updates_menu_and_folding(self):
        installed = self.root / "installed"
        src = self.root / "src_plugins"
        hud_folder = write_plugin(src, "late_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("后装 HUD")
                hud.set_rows([("k", "v")])
                hud.set_visible(False)
                act = context.add_action("后装 HUD", lambda: (hud.set_visible(not hud.is_visible()),
                                                              act.setChecked(hud.is_visible())), name="hud")
                act.setCheckable(True)
                act.setChecked(False)
        """, name="后装 HUD", hud={"label": "后装 HUD", "action": "hud"})

        # Order 1: install hud_manager first, then import late_hud.
        with mock.patch("astroview_lite.plugins.install_directory", return_value=installed):
            self.host.import_plugin(HUD_MANAGER_DIR)
            manager = self.host.service("hud_manager")
            self.assertEqual(manager.entries(), [])
            self.host.import_plugin(hud_folder)
            self.assertEqual([e.plugin_id for e in manager.entries()], ["late_hud"])
            top_texts = [a.text() for a in self.window.context_menu(QPoint(5, 5)).actions()]
            self.assertNotIn("后装 HUD", top_texts)
            manager.menu.aboutToShow.emit()
            self.assertIsNotNone(_menu_action(manager.menu, "后装 HUD"))

        # Order 2: install late_hud first, then import hud_manager.
        installed2 = self.root / "installed2"
        window2 = MainWindow(self.settings)
        self.addCleanup(window2.close)
        host2 = PluginHost(window2, self.settings)
        with mock.patch("astroview_lite.plugins.install_directory", return_value=installed2):
            host2.import_plugin(hud_folder)
            self.assertIn("后装 HUD", [a.text() for a in window2.context_menu(QPoint(5, 5)).actions()])
            host2.import_plugin(HUD_MANAGER_DIR)
            manager2 = host2.service("hud_manager")
            self.assertEqual([e.plugin_id for e in manager2.entries()], ["late_hud"])
            self.assertNotIn("后装 HUD", [a.text() for a in window2.context_menu(QPoint(5, 5)).actions()])
            manager2.menu.aboutToShow.emit()
            self.assertIsNotNone(_menu_action(manager2.menu, "后装 HUD"))

    def test_old_viewer_without_hud_management_api_reports_upgrade_message(self):
        _copy_plugin(HUD_MANAGER_DIR, self.plugins)
        with self.assertLogs("astroview_lite.plugins", "ERROR"), \
                mock.patch.object(PluginContext, "hud_plugins", None, create=True):
            self.host.load([self.plugins])
        info = self.host.get("hud_manager")
        self.assertIsNotNone(info)
        self.assertEqual(info.status, "failed")
        self.assertIn("需要 AstroView Lite 0.3.1 或更新", info.error)

        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        rows = {
            dialog.listing.topLevelItem(i).text(0): dialog.listing.topLevelItem(i).text(3)
            for i in range(dialog.listing.topLevelItemCount())
        }
        self.assertIn("需要 AstroView Lite 0.3.1 或更新", rows["HUD 管理"])


@unittest.skipIf(importlib.util.find_spec("sep") is None, "optional SEP library is not installed")
class HudManagerReleaseIntegrationTests(unittest.TestCase):
    """End-to-end check with all bundled release plugins in plugin-examples."""

    def setUp(self):
        self.app = application()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.window.resize(900, 700)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.window.set_plugin_host(self.host)
        self.host.load([EXAMPLES])

    def test_release_bundle_folds_sep_hud_and_moving_target_hud(self):
        expected = {"hud_manager", "moving_target", "multi_target", "observatory_sites", "png_export",
                    "sep_base", "sep_centroid", "sep_hud"}
        self.assertTrue(expected.issubset(set(self.host.loaded())))

        manager = self.host.service("hud_manager")
        # multi_target takes over 移动目标 HUD instead of adding its own entry; test the single track here.
        self.assertEqual({e.plugin_id for e in manager.entries()}, {"sep_hud", "moving_target", "altaz_radec"})
        self.assertTrue(self.host.service("moving_target").set_multi(False))

        # Top-level context menu keeps primary actions 1-click and groups options into 1-level submenus.
        menu = self.window.context_menu(QPoint(10, 10))
        top_actions = [a for a in menu.actions() if not a.isSeparator()]
        top_texts = [a.text() for a in top_actions]
        for expected in ("复制此处坐标", "文件", "最近打开", "拉伸", "显示范围", "反色", "锁定范围", "视图与调整",
                         "测量质心", "标记移动目标", "解算赤经赤纬", "图像叠加…", "导出显示图像…",
                         "SEP 质心", "移动目标", "赤经赤纬", "HUD 管理", "插件管理", "快捷键"):
            self.assertIn(expected, top_texts)
        for hidden in ("SEP HUD", "移动目标 HUD", "赤经赤纬 HUD", "暂收全部 HUD",
                       "SEP 参数…", "清除质心标记", "移动目标面板…", "多目标模式", "标记新目标",
                       "赤经赤纬设置…", "复制赤经赤纬", "清除赤经赤纬标记"):
            self.assertNotIn(hidden, top_texts)
        for action in top_actions:
            if action.menu() is not None:
                self.assertFalse(any(sub.menu() is not None for sub in action.menu().actions()),
                                 f"nested submenu under {action.text()}")
        sep_menu = next(a.menu() for a in top_actions if a.text() == "SEP 质心")
        self.assertEqual([a.text() for a in sep_menu.actions() if not a.isSeparator()], ["SEP 参数…", "清除质心标记"])
        mt_menu = next(a.menu() for a in top_actions if a.text() == "移动目标")
        mt_menu.aboutToShow.emit()
        self.assertEqual([a.text() for a in mt_menu.actions() if not a.isSeparator()], ["移动目标面板…", "多目标模式"])
        az_menu = next(a.menu() for a in top_actions if a.text() == "赤经赤纬")
        self.assertEqual([a.text() for a in az_menu.actions() if not a.isSeparator()],
                         ["赤经赤纬设置…", "复制赤经赤纬", "清除赤经赤纬标记"])
        menu.deleteLater()

        # Submenu contains SEP HUD (unchecked), 移动目标 HUD (checked), and 赤经赤纬 HUD (unchecked before D).
        manager.menu.aboutToShow.emit()
        sep_item = _menu_action(manager.menu, "SEP HUD")
        mt_item = _menu_action(manager.menu, "移动目标 HUD")
        az_item = _menu_action(manager.menu, "赤经赤纬 HUD")
        self.assertIsNotNone(sep_item)
        self.assertIsNotNone(mt_item)
        self.assertIsNotNone(az_item)
        self.assertFalse(sep_item.isChecked())
        self.assertTrue(mt_item.isChecked())
        self.assertFalse(az_item.isChecked())
        self.assertIsNone(_menu_action(manager.menu, "多目标 HUD"))

        # Open a synthetic star FITS, mark moving target, enable SEP HUD, then collapse & expand both.
        yy, xx = np.mgrid[0:100, 0:100]
        data = (100.0 + 30.0 * np.exp(-((xx - 50.0) ** 2 + (yy - 50.0) ** 2) / 8.0)).astype(np.float32)
        fits_path = self.root / "star.fits"
        fits.PrimaryHDU(data).writeto(fits_path)
        self.window.open_paths([fits_path])
        self.assertTrue(wait_for(self.window.frameChanged), "FITS load timed out")

        tracker = self.host.service("moving_target")
        tracker.mark(50.0, 50.0)
        self.assertIsNotNone(self.window.canvas.hud("moving_target"))
        self.assertIsNone(self.window.canvas.hud("sep_hud"))

        # Press W: SEP HUD shortcut still works even though folded into HUD 管理!
        _send_key(self.window.canvas, Qt.Key.Key_W, text="w")
        self.app.processEvents()
        self.assertTrue(sep_item.isChecked())
        self.assertIsNotNone(self.window.canvas.hud("sep_hud"))
        self.assertIsNotNone(self.window.canvas.hud("moving_target"))

        # Collapse all (Shift+W) hides both HUD panels while keeping both checked.
        _send_key(self.window.canvas, Qt.Key.Key_W, Qt.KeyboardModifier.ShiftModifier, "W")
        self.app.processEvents()
        self.assertIsNone(self.window.canvas.hud("sep_hud"))
        self.assertIsNone(self.window.canvas.hud("moving_target"))
        self.assertTrue(sep_item.isChecked())
        self.assertTrue(mt_item.isChecked())

        # Expand restores both HUD panels immediately.
        _send_key(self.window.canvas, Qt.Key.Key_W, Qt.KeyboardModifier.ShiftModifier, "W")
        self.app.processEvents()
        self.assertIsNotNone(self.window.canvas.hud("sep_hud"))
        self.assertIsNotNone(self.window.canvas.hud("moving_target"))

        # Hide all unchecks both and syncs moving_target settings.
        manager.hide_all()
        self.assertFalse(sep_item.isChecked())
        self.assertFalse(mt_item.isChecked())
        self.assertFalse(tracker.settings["hud"])
        self.assertIsNone(self.window.canvas.hud("sep_hud"))
        self.assertIsNone(self.window.canvas.hud("moving_target"))

        # Show all re-enables all three HUDs (including altaz_radec before D was pressed).
        manager.show_all()
        self.assertTrue(sep_item.isChecked())
        self.assertTrue(mt_item.isChecked())
        self.assertTrue(az_item.isChecked())
        self.assertTrue(tracker.settings["hud"])
        self.assertIsNotNone(self.window.canvas.hud("sep_hud"))
        self.assertIsNotNone(self.window.canvas.hud("moving_target"))
        self.assertIsNotNone(self.window.canvas.hud("altaz_radec"))


if __name__ == "__main__":
    unittest.main()
