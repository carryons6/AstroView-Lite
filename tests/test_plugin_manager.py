import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from test_plugins import write_plugin

from PySide6.QtCore import QPoint, QPointF, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel

from astroview_lite.plugin_dialogs import PluginManagerDialog
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow


class PluginManagerTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.window.show()
        self.app.processEvents()
        self.host = PluginHost(self.window, self.settings)

    def test_manager_opens_from_empty_window_and_is_disabled_without_host(self):
        action = self.window.act_plugins
        self.assertIn(action, self.window.toolbar.actions())
        self.assertIn(action, self.window.context_menu(QPoint(2, 2)).actions())
        self.assertFalse(action.isEnabled())
        self.window.set_plugin_host(self.host)
        self.assertTrue(action.isEnabled())
        observed = []

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                if isinstance(dialog, PluginManagerDialog):
                    observed.append((dialog.host is self.host, dialog.empty.isVisible(),
                                     dialog.import_zip.isEnabled(), dialog.import_folder.isEnabled()))
            finally:
                if dialog is not None:
                    dialog.close()

        QTimer.singleShot(0, inspect_dialog)
        self.window.toolbar.widgetForAction(action).click()
        self.assertEqual(observed, [(True, True, True, True)])
        self.window.set_plugin_host(None)
        self.assertFalse(action.isEnabled())

    def test_zip_then_dependency_folder_updates_table_and_registers_action(self):
        external = self.root / "external"
        dependent = write_plugin(external, "lens", "def register(context):\n"
                                  "    context.add_action('Lens action', lambda: None)\n",
                                  name="Lens", requires=["optics"])
        base = write_plugin(external, "optics", name="Optics")
        archive = self.root / "lens.zip"
        with zipfile.ZipFile(archive, "w") as stream:
            for entry in dependent.iterdir():
                stream.write(entry, entry.relative_to(external))
        target = self.root / "installed"
        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        dialog.show()

        def rows():
            items = [dialog.listing.topLevelItem(i) for i in range(dialog.listing.topLevelItemCount())]
            return {row.text(0): [row.text(i) for i in range(1, 4)] for row in items}

        with mock.patch("astroview_lite.plugins.install_directory", return_value=target):
            with mock.patch.object(QFileDialog, "getOpenFileName", return_value=(str(archive), "")):
                with self.assertLogs("astroview_lite.plugins", "WARNING") as logged:
                    dialog.import_zip.click()
                self.assertIn("缺少依赖插件 optics", logged.output[0])
            self.assertTrue(dialog.listing.isVisible())
            self.assertFalse(dialog.empty.isVisible())
            state, requires, reason = rows()["Lens"]
            self.assertEqual((state, requires), ("加载失败", "optics"))
            self.assertIn("optics", reason)
            with mock.patch.object(QFileDialog, "getExistingDirectory", return_value=str(base)):
                dialog.import_folder.click()
            self.assertEqual({name: row[0] for name, row in rows().items()}, {"Lens": "已加载", "Optics": "已加载"})
            self.assertIn("Lens action", [a.text() for a in self.window.plugin_actions])
            self.assertTrue((target / "lens" / "plugin.json").is_file())
            broken = self.root / "broken.zip"
            broken.write_bytes(b"not a zip")
            with mock.patch.object(QFileDialog, "getOpenFileName", return_value=(str(broken), "")):
                dialog.import_zip.click()
            self.assertTrue(dialog.notice.isVisible())
            self.assertTrue(dialog.notice.text())
            self.assertEqual(set(rows()), {"Lens", "Optics"})

    def test_same_import_button_recovers_after_selecting_portable(self):
        portable = self.root / "download.zip"
        with zipfile.ZipFile(portable, "w") as archive:
            archive.writestr("app/AstroViewLite.exe", "app")
            archive.writestr("app/_internal/runtime.dll", "runtime")
        plugin = write_plugin(self.root / "source", "lens", name="Lens")
        bundle = self.root / "bundle.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            for entry in plugin.iterdir():
                archive.write(entry, entry.name)
        target = self.root / "installed"
        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        dialog.show()
        with mock.patch("astroview_lite.plugins.install_directory", return_value=target), mock.patch.object(
                QFileDialog, "getOpenFileName", side_effect=[(str(portable), ""), (str(bundle), "")]):
            dialog.import_zip.click()
            self.assertTrue(dialog.notice.isVisible())
            self.assertIn("-plugins.zip", dialog.notice.text())
            self.assertTrue(dialog.import_zip.isEnabled())
            self.assertFalse(target.exists())
            dialog.import_zip.click()
            self.assertEqual(dialog.listing.topLevelItem(0).text(1), "已加载")
            self.assertEqual(self.host.loaded(), ["lens"])

    def test_manager_shows_trust_note_and_opens_install_directory(self):
        target = self.root / "应用" / "plugins"
        dialog = PluginManagerDialog(self.host, self.window)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertTrue(any(label.isVisible() and "只导入来源可信的插件" in label.text()
                            for label in dialog.findChildren(QLabel)))
        with mock.patch("astroview_lite.plugin_dialogs.install_directory", return_value=target), \
                mock.patch("astroview_lite.plugin_dialogs.QDesktopServices.openUrl", return_value=True) as open_url:
            dialog.open_folder.click()
            self.assertTrue(target.is_dir())
            url, = open_url.call_args.args
            self.assertTrue(url.isLocalFile())
            self.assertEqual(Path(url.toLocalFile()), target)
            open_url.return_value = False
            dialog.open_folder.click()
            self.assertTrue(dialog.notice.isVisible())
            self.assertIn(str(target), dialog.notice.text())

    def test_f1_help_shows_plugin_manager_entry_for_empty_normal_and_safe_modes(self):
        # Safe mode / no plugin host: disabled state matches F1 help even on an empty window.
        self.assertFalse(self.window.canvas.has_image())
        self.window.toggle_help()
        self.assertTrue(self.window.help_overlay.isVisible())
        sections = dict(self.window._help_sections())
        self.assertIn("插件", sections)
        self.assertIn(("插件管理", "已禁用（安全模式）"), sections["插件"])
        self.assertIn("已禁用（安全模式）", self.window.help_overlay.text())
        self.assertNotIn("工具栏或右键菜单", self.window.help_overlay.text())

        # Normal mode with zero plugins: F1 help points to toolbar or context menu "插件…".
        self.window.set_plugin_host(self.host)
        sections = dict(self.window._help_sections())
        self.assertEqual(sections["插件"], [("插件管理", "工具栏或右键菜单中的“插件…”")])
        self.assertIn("插件管理", self.window.help_overlay.text())
        self.assertIn("插件…", self.window.help_overlay.text())
        self.window.toggle_help()
        self.assertFalse(self.window.help_overlay.isVisible())

        # Disabling the host again restores the disabled notice on next F1 open.
        self.window.set_plugin_host(None)
        self.window.toggle_help()
        self.assertIn("已禁用（安全模式）", self.window.help_overlay.text())

    def test_help_and_context_menu_update_after_import_without_duplicate_actions(self):
        self.window.set_plugin_host(self.host)
        external = self.root / "external"
        plugin_dir = write_plugin(
            external,
            "quick_mark",
            "def register(context):\n"
            "    context.add_action('快速标记', lambda: None, shortcut='Q')\n",
            name="Quick Mark",
        )
        target = self.root / "installed"

        def import_and_close():
            dialog = QApplication.activeModalWidget()
            try:
                if isinstance(dialog, PluginManagerDialog):
                    dialog.import_folder.click()
            finally:
                if dialog is not None:
                    dialog.close()

        with mock.patch("astroview_lite.plugins.install_directory", return_value=target), \
                mock.patch.object(QFileDialog, "getExistingDirectory", return_value=str(plugin_dir)):
            QTimer.singleShot(0, import_and_close)
            self.window.act_plugins.trigger()

        # Re-opening F1 help and right-click menu reflects the newly loaded plugin action and key.
        self.window.toggle_help()
        sections = dict(self.window._help_sections())
        self.assertEqual(sections["插件"][0], ("插件管理", "工具栏或右键菜单中的“插件…”"))
        self.assertIn(("快速标记", "Q"), sections["插件"])
        self.assertIn("快速标记", self.window.help_overlay.text())
        self.window.toggle_help()

        menu = self.window.context_menu(QPoint(10, 10))
        actions = menu.actions()
        menu_texts = [a.text() for a in actions]
        self.assertIn("插件管理", menu_texts)
        manage_menu = next(a.menu() for a in actions if a.text() == "插件管理")
        self.assertEqual([a.text() for a in manage_menu.actions()], ["插件…", "插件快捷键…"])
        self.assertEqual(menu_texts.count("快速标记"), 1)
        menu.deleteLater()

        actions_before = list(self.window.plugin_actions)
        reopened_rows = []

        def inspect_and_close():
            dialog = QApplication.activeModalWidget()
            try:
                if isinstance(dialog, PluginManagerDialog):
                    reopened_rows.append(dialog.listing.topLevelItemCount())
            finally:
                if dialog is not None:
                    dialog.close()

        QTimer.singleShot(0, inspect_and_close)
        self.window.act_plugins.trigger()
        self.assertEqual(reopened_rows, [1])
        self.assertEqual(self.window.plugin_actions, actions_before)
        menu2 = self.window.context_menu(QPoint(10, 10))
        self.assertEqual([a.text() for a in menu2.actions()].count("快速标记"), 1)
        menu2.deleteLater()

    def test_fullscreen_fits_plugin_manager_esc_and_canvas_escape_order(self):
        self.window.set_plugin_host(self.host)
        fits_path = self.root / "frame.fits"
        fits.PrimaryHDU(np.zeros((8, 10), dtype=np.float32)).writeto(fits_path)
        self.window.open_paths([fits_path])
        self.assertTrue(wait_for(self.window.frameChanged), "FITS load timed out")

        self.window._set_fullscreen(True)
        self.app.processEvents()
        self.assertTrue(self.window.isFullScreen())

        menu = self.window.context_menu(QPoint(12, 12))
        self.addCleanup(menu.deleteLater)
        manager_action = next(a for a in menu.actions() if a is self.window.act_plugins)
        self.assertTrue(manager_action.isEnabled())

        modal_state = []

        def press_escape_in_dialog():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, PluginManagerDialog):
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
                self.app.processEvents()
                modal_state.append((dialog.isVisible(), self.window.isFullScreen()))

        QTimer.singleShot(0, press_escape_in_dialog)
        manager_action.trigger()
        self.app.processEvents()

        # First Esc closes only the plugin manager dialog; fullscreen stays intact and focus returns.
        self.assertEqual(modal_state, [(False, True)])
        self.assertTrue(self.window.isFullScreen())
        self.assertIs(QApplication.activeWindow(), self.window)
        self.assertIs(QApplication.focusWidget(), self.window.canvas)

        # Back on canvas, Esc undoes one thing at a time: help -> SEP pick -> fullscreen -> pin.
        cancelled = []
        self.window.canvas.pickCancelled.connect(lambda: cancelled.append(True))
        self.window._set_pin(QPointF(2.5, 2.5))
        self.window.canvas.begin_pick("单击目标")
        self.window.toggle_help()
        self.app.processEvents()

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.help_overlay.isVisible())
        self.assertTrue(self.window.canvas.is_picking())
        self.assertTrue(self.window.isFullScreen())
        self.assertIsNotNone(self.window._pin)

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.canvas.is_picking())
        self.assertEqual(cancelled, [True])
        self.assertTrue(self.window.isFullScreen())
        self.assertIsNotNone(self.window._pin)

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(self.window.isFullScreen())
        self.assertIsNotNone(self.window._pin)

        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertIsNone(self.window._pin)
        self.assertEqual(cancelled, [True])
