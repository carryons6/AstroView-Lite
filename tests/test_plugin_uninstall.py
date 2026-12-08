import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from helpers import application
from test_plugins import write_plugin

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from astroview_lite import plugins
from astroview_lite.plugin_api import API_VERSION
from astroview_lite.plugin_dialogs import PluginManagerDialog
from astroview_lite.plugins import PENDING_FILE, TRASH_FOLDER, PluginHost, PluginUninstallError
from astroview_lite.window import MainWindow

WITH_ACTION = ("def register(context):\n"
               "    context.set_setting('radius', 7)\n"
               "    context.add_action('Lens action', lambda: None)\n")


class UninstallTestCase(unittest.TestCase):
    def setUp(self):
        self.app = application()
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install = self.root / "plugins"
        self.install.mkdir()
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()
        for patcher in (mock.patch("astroview_lite.plugins.install_directory", return_value=self.install),
                        mock.patch.dict(os.environ, {plugins.ENV_DIRS: str(self.elsewhere)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)

    def start(self) -> PluginHost:
        """What the viewer does at start: a window, a host, then the default load."""
        window = MainWindow(self.settings)
        self.addCleanup(window.close)
        host = PluginHost(window, self.settings)
        host.load()
        return host

    def quiet_start(self) -> PluginHost:
        with self.assertLogs("astroview_lite.plugins", "INFO"):
            return self.start()

    def pending(self) -> list[str]:
        path = self.install / PENDING_FILE
        return json.loads(path.read_text(encoding="utf-8"))["folders"] if path.exists() else []


class HostUninstallTests(UninstallTestCase):
    def test_plugin_that_is_not_running_is_deleted_at_once_and_can_be_imported_again(self):
        write_plugin(self.install, "lens", WITH_ACTION, api_version=API_VERSION + 1)
        host = self.quiet_start()
        info = host.get("lens")
        self.assertEqual(info.status, "incompatible")
        self.assertEqual(host.uninstall_blocker(info), "")
        self.assertTrue(host.uninstall(info))
        self.assertIsNone(host.get("lens"))
        self.assertEqual(list(self.install.iterdir()), [])  # no trash, list or lock left behind
        fixed = write_plugin(self.root / "download", "lens", WITH_ACTION)
        imported = host.import_plugin(fixed)
        self.assertEqual([(i.id, i.status) for i in imported], [("lens", "loaded")])

    def test_running_plugin_is_deleted_at_the_next_start_and_its_settings_stay(self):
        write_plugin(self.install, "lens", WITH_ACTION)
        host = self.start()
        info = host.get("lens")
        self.assertEqual(info.status, "loaded")
        self.assertFalse(host.uninstall(info))
        self.assertFalse(host.uninstall(info))  # asking twice lists it once
        self.assertEqual(self.pending(), ["lens"])
        self.assertTrue(host.uninstall_pending(info))
        self.assertTrue((self.install / "lens" / "plugin.json").is_file())
        self.assertEqual(info.status, "loaded")  # still usable until the viewer closes
        self.assertTrue(info.actions[0].isEnabled())

        host = self.start()
        self.assertIsNone(host.get("lens"))
        self.assertEqual(sorted(p.name for p in self.install.iterdir()), [])
        self.assertNotIn("Lens action", [a.text() for a in host.window.plugin_actions])
        self.assertEqual(self.settings.value("plugins/lens/radius"), 7)

    def test_uninstall_can_be_undone_before_the_restart(self):
        write_plugin(self.install, "lens", WITH_ACTION)
        host = self.start()
        info = host.get("lens")
        host.uninstall(info)
        changed = []
        host.pluginsChanged.connect(lambda: changed.append(True))
        host.cancel_uninstall(info)
        self.assertEqual(changed, [True])
        self.assertFalse(host.uninstall_pending(info))
        self.assertFalse((self.install / PENDING_FILE).exists())
        host = self.start()
        self.assertEqual(host.get("lens").status, "loaded")

    def test_dependants_are_named_and_stop_loading_after_the_restart(self):
        write_plugin(self.install, "optics")
        write_plugin(self.install, "lens", requires=["optics"])
        write_plugin(self.install, "scope", requires=["lens"])
        write_plugin(self.install, "other")
        host = self.start()
        optics = host.get("optics")
        self.assertEqual([p.id for p in host.dependants(optics)], ["lens", "scope"])
        self.assertEqual(host.dependants(host.get("other")), [])
        host.uninstall(optics)
        with self.assertLogs("astroview_lite.plugins", "WARNING") as logged:
            host = self.start()
        self.assertIn("缺少依赖插件 optics", "\n".join(logged.output))
        self.assertEqual({i.id: i.status for i in host.plugins},
                         {"lens": "failed", "scope": "failed", "other": "loaded"})

    def test_folder_still_in_use_at_start_is_not_loaded_and_loads_when_kept(self):
        write_plugin(self.install, "lens", WITH_ACTION)
        write_plugin(self.install, "eyepiece", requires=["lens"])
        first = self.start()
        first.uninstall(first.get("lens"))
        with mock.patch("astroview_lite.plugins._remove_folder", return_value=False), \
                self.assertLogs("astroview_lite.plugins", "WARNING"):
            host = self.start()
        info = host.get("lens")
        self.assertEqual(info.status, "uninstalling")
        self.assertIn("下次启动时再删除", info.error)
        self.assertTrue(host.uninstall_pending(info))
        self.assertEqual(self.pending(), ["lens"])
        self.assertEqual(host.get("eyepiece").status, "failed")
        self.assertNotIn("Lens action", [a.text() for a in host.window.plugin_actions])
        self.assertFalse(host.uninstall(info))  # already pending
        host.cancel_uninstall(info)
        self.assertEqual((info.status, host.get("eyepiece").status), ("loaded", "loaded"))
        self.assertIn("Lens action", [a.text() for a in host.window.plugin_actions])
        self.assertEqual(self.pending(), [])

    def test_plugin_that_cannot_be_moved_now_waits_for_the_restart(self):
        write_plugin(self.install, "lens", "def register(context):\n    raise RuntimeError('broken')\n")
        host = self.quiet_start()
        info = host.get("lens")
        self.assertEqual(info.status, "failed")
        with mock.patch("astroview_lite.plugins._remove_folder", return_value=False):
            self.assertFalse(host.uninstall(info))
        self.assertEqual(self.pending(), ["lens"])
        self.assertIs(host.get("lens"), info)
        self.assertTrue(host.uninstall_pending(info))

    def test_plugins_outside_the_install_directory_are_left_alone(self):
        far = write_plugin(self.elsewhere, "far")
        host = self.start()
        info = host.get("far")
        self.assertEqual(info.status, "loaded")
        self.assertIn(str(far), host.uninstall_blocker(info))
        self.assertFalse(host.uninstall_pending(info))
        with self.assertRaises(PluginUninstallError) as caught:
            host.uninstall(info)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertTrue((far / "plugin.json").is_file())
        self.assertFalse((self.install / PENDING_FILE).exists())

    def test_pending_list_cannot_reach_outside_the_install_directory(self):
        write_plugin(self.install, "lens")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        names = ["../outside", "..", ".", "", str(outside), "C:", 3, "lens"]
        (self.install / PENDING_FILE).write_text(json.dumps({"folders": names}), encoding="utf-8")
        host = self.start()
        self.assertIsNone(host.get("lens"))
        self.assertTrue((outside / "keep.txt").is_file())
        self.assertFalse((self.install / PENDING_FILE).exists())

    def test_unreadable_pending_list_deletes_nothing(self):
        write_plugin(self.install, "lens")
        (self.install / PENDING_FILE).write_text("not json", encoding="utf-8")
        with self.assertLogs("astroview_lite.plugins", "WARNING"):
            host = self.start()
        self.assertEqual(host.get("lens").status, "loaded")

    def test_trash_left_from_an_earlier_run_is_emptied_at_start(self):
        leftover = self.install / TRASH_FOLDER / "lens-0123abcd"
        leftover.mkdir(parents=True)
        (leftover / "old.dll").write_bytes(b"x")
        os.chmod(leftover / "old.dll", 0o444)
        self.start()
        self.assertFalse((self.install / TRASH_FOLDER).exists())

    def test_files_that_cannot_be_deleted_yet_wait_in_the_trash(self):
        # As when another window still has the plugin's DLL loaded: the folder moves, the delete fails.
        write_plugin(self.install, "lens", api_version=API_VERSION + 1)
        host = self.quiet_start()
        with mock.patch("astroview_lite.plugins.shutil.rmtree", side_effect=PermissionError("in use")), \
                self.assertLogs("astroview_lite.plugins", "WARNING") as logged:
            self.assertTrue(host.uninstall(host.get("lens")))
        self.assertEqual(len(logged.output), 1)
        self.assertIsNone(host.get("lens"))
        self.assertEqual([p.name for p in self.install.iterdir()], [TRASH_FOLDER])
        host = self.start()
        self.assertEqual(host.plugins, [])
        self.assertEqual(list(self.install.iterdir()), [])

    def test_explicit_load_does_not_delete(self):
        write_plugin(self.install, "lens")
        (self.install / PENDING_FILE).write_text(json.dumps({"folders": ["lens"]}), encoding="utf-8")
        window = MainWindow(self.settings)
        self.addCleanup(window.close)
        host = PluginHost(window, self.settings)
        with self.assertLogs("astroview_lite.plugins", "WARNING"):
            host.load([self.install])
        self.assertEqual(host.get("lens").status, "uninstalling")
        self.assertTrue((self.install / "lens").is_dir())


@unittest.skipUnless(sys.platform == "win32", "Windows file locking and junctions")
class WindowsFolderTests(UninstallTestCase):
    def test_open_file_keeps_the_folder_until_it_is_closed(self):
        folder = write_plugin(self.install, "lens")
        with open(folder / "plugin.json", encoding="utf-8"):
            with self.assertLogs("astroview_lite.plugins", "INFO"):
                self.assertFalse(plugins._remove_folder(folder))
            self.assertTrue((folder / "lens.py").is_file())  # nothing deleted half way
        self.assertTrue(plugins._remove_folder(folder))
        self.assertEqual(list(self.install.iterdir()), [])

    def test_junction_is_removed_without_touching_its_target(self):
        import _winapi
        target = write_plugin(self.root / "real", "linked", api_version=API_VERSION + 1)
        _winapi.CreateJunction(str(target), str(self.install / "linked"))
        host = self.quiet_start()
        self.assertTrue(host.uninstall(host.get("linked")))
        self.assertFalse(os.path.lexists(self.install / "linked"))
        self.assertTrue((target / "plugin.json").is_file())
        self.assertTrue((target / "linked.py").is_file())


class ManagerUninstallTests(UninstallTestCase):
    def setUp(self):
        super().setUp()
        write_plugin(self.install, "optics", name="Optics")
        write_plugin(self.install, "lens", WITH_ACTION, name="Lens", requires=["optics"])
        write_plugin(self.install, "broken", name="Broken", api_version=API_VERSION + 1)
        self.far = write_plugin(self.elsewhere, "far", name="Far")
        self.host = self.quiet_start()
        self.host.window.show()
        self.dialog = PluginManagerDialog(self.host, self.host.window)
        self.addCleanup(self.dialog.close)
        self.dialog.show()

    def rows(self) -> dict[str, str]:
        items = [self.dialog.listing.topLevelItem(i) for i in range(self.dialog.listing.topLevelItemCount())]
        return {item.text(0): item.text(1) for item in items}

    def select(self, name: str) -> None:
        listing = self.dialog.listing
        item = next(listing.topLevelItem(i) for i in range(listing.topLevelItemCount())
                    if listing.topLevelItem(i).text(0) == name)
        listing.setCurrentItem(item)

    def test_button_follows_the_selection(self):
        button = self.dialog.uninstall
        self.assertEqual((button.text(), button.isEnabled()), ("卸载…", False))
        self.select("Far")
        self.assertFalse(button.isEnabled())
        self.assertIn(str(self.far), button.toolTip())
        self.select("Broken")
        self.assertTrue(button.isEnabled())

    def test_plugin_that_is_not_running_disappears_after_confirmation(self):
        self.select("Broken")
        with mock.patch.object(self.dialog, "confirm_uninstall", return_value=False):
            self.dialog.uninstall.click()
        self.assertIn("Broken", self.rows())
        self.assertTrue((self.install / "broken").is_dir())
        with mock.patch.object(self.dialog, "confirm_uninstall", return_value=True):
            self.dialog.uninstall.click()
        self.assertNotIn("Broken", self.rows())
        self.assertFalse((self.install / "broken").exists())
        self.assertEqual(self.dialog.notice.text(), "已卸载“Broken”。")
        self.assertTrue(self.dialog.notice.isVisible())
        self.assertFalse(self.dialog.uninstall.isEnabled())

    def test_running_plugin_shows_restart_and_can_be_undone(self):
        self.select("Lens")
        with mock.patch.object(self.dialog, "confirm_uninstall", return_value=True):
            self.dialog.uninstall.click()
        self.assertEqual(self.rows()["Lens"], "重启后卸载")
        self.assertIn("下次启动", self.dialog.notice.text())
        self.assertEqual(self.dialog.uninstall.text(), "撤销卸载")
        self.dialog.uninstall.click()
        self.assertEqual(self.rows()["Lens"], "已加载")
        self.assertEqual(self.dialog.uninstall.text(), "卸载…")
        self.assertIn("已撤销卸载", self.dialog.notice.text())
        self.assertEqual(self.pending(), [])

    def test_question_names_folder_dependants_and_restart(self):
        question = self.dialog.uninstall_question(self.host.get("optics"))
        self.assertIn(str(self.install / "optics"), question)
        self.assertIn("下次启动", question)
        self.assertIn("依赖它的插件今后也将无法加载：Lens", question)
        self.assertIn("设置会保留", question)
        question = self.dialog.uninstall_question(self.host.get("broken"))
        self.assertNotIn("下次启动", question)
        self.assertNotIn("依赖它的插件", question)

    def test_confirmation_box_defaults_to_cancel(self):
        answers = []

        def answer(text):
            box = QApplication.activeModalWidget()
            if isinstance(box, QMessageBox):
                answers.append(box.defaultButton().text())
                next(b for b in box.buttons() if b.text() == text).click()

        info = self.host.get("broken")
        QTimer.singleShot(0, lambda: answer("取消"))
        self.assertFalse(self.dialog.confirm_uninstall(info))
        QTimer.singleShot(0, lambda: answer("卸载"))
        self.assertTrue(self.dialog.confirm_uninstall(info))
        self.assertEqual(answers, ["取消", "取消"])

    def test_import_result_shows_a_pending_uninstall(self):
        self.select("Lens")
        with mock.patch.object(self.dialog, "confirm_uninstall", return_value=True):
            self.dialog.uninstall.click()
        copy = write_plugin(self.root / "download", "lens", WITH_ACTION, name="Lens", requires=["optics"])
        self.dialog._import(str(copy))
        self.assertEqual(self.dialog.notice.text(), "Lens（重启后卸载）")


if __name__ == "__main__":
    unittest.main()
