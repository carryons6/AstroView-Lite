import hashlib
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request
import zipfile

from helpers import application, wait_until
from PySide6.QtCore import QPoint, QSettings, QTimer
from PySide6.QtWidgets import QApplication

from astroview_lite import __version__, updates as u
from astroview_lite.update_dialog import UpdateDialog
from astroview_lite.window import MainWindow


def metadata(blob=b"test zip", tag="v10.1.2"):
    name = f"AstroViewLite-{tag.lstrip('v')}-win64-portable.zip"
    return {"tag_name": tag, "draft": False, "prerelease": False, "body": "更新说明",
            "assets": [{"name": "plugins.zip"},
                       {"name": name, "state": "uploaded", "size": len(blob),
                        "browser_download_url": f"{u.RELEASES}/download/{tag}/{name}",
                        "digest": "sha256:" + hashlib.sha256(blob).hexdigest()}]}


class Response(io.BytesIO):
    status = 200


def portable(extra=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("AstroViewLite/AstroViewLite.exe", b"app")
        z.writestr("AstroViewLite/_internal/base_library.zip", b"runtime")
        z.writestr("AstroViewLite/plugins/README.txt", b"not installed")
        if extra is not None:
            z.writestr(extra, b"extra")
    return data.getvalue()


def ignore_progress(*args):
    pass


def running():
    return False


class UpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    @mock.patch.object(u, "__version__", "0.9.12")
    def test_official_api_only_and_compare_numeric_versions(self):
        for tag, expected in (("v0.10.0", True), ("10.2.0", True), ("v0.9.9", False), ("0.9.12", False)):
            with self.subTest(tag), mock.patch.object(u, "_open", return_value=Response(
                    json.dumps(metadata(tag=tag)).encode())) as request:
                release = u.check_release()
                self.assertEqual(release.newer, expected)
                self.assertTrue(release.url.endswith(f"{tag.lstrip('v')}-win64-portable.zip"))
                self.assertEqual(request.call_args.args[0], u.LATEST)

    def test_invalid_metadata_and_preview_do_not_offer_updates(self):
        for changes in ({"draft": True}, {"prerelease": True}, {"tag_name": "v2.0.0-rc1"},
                        {"tag_name": "../10.0.0"}, {"tag_name": "v1.0"}):
            with self.assertRaises(u.UpdateError):
                u.parse_release(dict(metadata(), **changes))
        with mock.patch.object(u, "_open", return_value=Response(b"<html>")):
            with self.assertRaisesRegex(u.UpdateError, "解析"):
                u.check_release()

    def test_untrusted_or_missing_assets_never_install(self):
        for changes in ({"state": "open"}, {"size": -1}, {"size": u.MAX_ZIP + 1},
                        {"digest": None}, {"digest": "sha256:abc"}, {"name": "other.exe"},
                        {"browser_download_url": "https://other.example.org/up.zip"}):
            data = metadata()
            data["assets"][-1].update(changes)
            self.assertFalse(u.parse_release(data).url)
        self.assertFalse(u.parse_release(dict(metadata(), assets=[])).url)

    def test_unpublished_rate_limit_and_network_failure(self):
        for code, message in ((404, "尚未发布"), (429, "限制"), (500, "500")):
            with mock.patch.object(u, "_open", side_effect=HTTPError(u.LATEST, code, "", {}, None)):
                with self.assertRaisesRegex(u.UpdateError, message):
                    u.check_release()
        with mock.patch.object(u, "_open", side_effect=TimeoutError()):
            with self.assertRaisesRegex(u.UpdateError, "连接"):
                u.check_release()

    def test_no_downgrade_or_redirected_metadata(self):
        for origin, target in ((u.LATEST, "https://other.example/api"),
                               (u.RELEASES, "http://other.example/download")):
            with self.assertRaises(u.UpdateError):
                u._Redirects().redirect_request(Request(origin), None, 302, "", {}, target)

    def test_mirror_prefix_is_https_without_credentials(self):
        self.assertEqual(u.mirror_prefix(" https://host.example:123/p// "), "https://host.example:123/p/")
        for value in ("", "file:///C:/zip", "http://host", "https://a:b@host/", "https://host?a=b",
                      "https://host/#", "https://host:70000/", "https://host\\unsafe", "https://[", "https:///"):
            with self.subTest(value), self.assertRaises(u.UpdateError):
                u.mirror_prefix(value)

    def test_mirror_failure_restarts_from_zero_using_official_asset(self):
        release = u.parse_release(metadata())
        for failure in (Response(b"not a zip"), Response(b"bad hash"), Response(b"x"), TimeoutError()):
            path = self.folder / "update.zip"
            with mock.patch.object(u, "_open", side_effect=[failure, Response(b"test zip")]) as request:
                u._download(release, path, "https://mirror.example", ignore_progress, running)
                self.assertEqual([c.args[0] for c in request.call_args_list],
                                 ["https://mirror.example/" + release.url, release.url])
                self.assertEqual(path.read_bytes(), b"test zip")

    def test_invalid_official_hash_or_cancellation_leaves_no_files(self):
        release = u.parse_release(metadata())
        with mock.patch.object(u, "_open", return_value=Response(b"tampered")) as request:
            with self.assertRaisesRegex(u.UpdateError, "SHA-256"):
                u.prepare_update(release, "", self.folder, ignore_progress, running)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[0], release.url)
        with mock.patch.object(u, "_open") as request:
            with self.assertRaises(u.Cancelled):
                u.prepare_update(release, u.DEFAULT_MIRROR, self.folder, ignore_progress, lambda: True)
            request.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_reject_unsafe_zip_names_links_and_settings(self):
        link = zipfile.ZipInfo("AstroViewLite/_internal/link")
        link.external_attr = stat.S_IFLNK << 16
        for name in ("AstroViewLite/../outside.txt", r"AstroViewLite\_internal\..\..\outside.txt",
                     "C:/file.txt", "/root", "AstroViewLite/plugins/unwanted/plugin.json",
                     "AstroViewLite/AstroViewLite.ini", "AstroViewLite/_internal/NUL",
                     "AstroViewLite/_internal/a:b", "AstroViewLite/_internal/BASE_LIBRARY.ZIP", link):
            blob = portable(name)
            with self.subTest(name), mock.patch.object(u, "_open", return_value=Response(blob)):
                with self.assertRaises(u.UpdateError):
                    u.prepare_update(u.parse_release(metadata(blob)), "", self.folder, ignore_progress, running)
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_success_only_prepares_isolated_payload_and_tests_the_right_version(self):
        blob = portable("AstroViewLite/安全模式启动.bat")
        release = u.parse_release(metadata(blob))
        ini = self.folder / "AstroViewLite.ini"
        ini.write_bytes(b"keep")
        with mock.patch.object(u, "_open", return_value=Response(blob)) as request, \
                mock.patch.object(u, "_probe") as probe:
            stage = u.prepare_update(release, u.DEFAULT_MIRROR, self.folder, ignore_progress, running)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[0], u.DEFAULT_MIRROR + release.url)
            probe.assert_called_once_with(stage / u.APP, "10.1.2", running)
        self.assertEqual(ini.read_bytes(), b"keep")
        self.assertTrue((stage / u.APP / "安全模式启动.bat").exists())
        self.assertFalse((stage / u.APP / "plugins").exists())
        self.assertFalse((stage / "commit").exists())
        self.assertTrue((stage / "apply_update.ps1").read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_preflight_rejects_wrong_version(self):
        (self.folder / "smoke.json").write_text('{"ok":true,"version":"1.2.3"}')
        with mock.patch.object(u.subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.poll.return_value = proc.returncode = 0
            with self.assertRaisesRegex(u.UpdateError, "版本不符"):
                u._probe(self.folder / u.APP, "10.1.2", running)


class UpdateDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.settings = QSettings(str(self.folder / "viewer.ini"), QSettings.Format.IniFormat)
        self.latest = u.parse_release(metadata())
        patch = mock.patch.object(u, "check_release", return_value=self.latest)
        self.check = patch.start()
        self.addCleanup(patch.stop)

    def open_dialog(self):
        dialog = UpdateDialog(self.settings)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertTrue(wait_until(lambda: dialog.job is None))
        return dialog

    def test_button_is_available_and_does_not_check_on_startup(self):
        window = MainWindow(self.settings)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        self.check.assert_not_called()
        action = window.act_update
        self.assertIn(action, window.toolbar.actions())
        self.assertIn(action, window.context_menu(QPoint(2, 2)).actions())
        observed = []

        def inspect():
            dlg = QApplication.activeModalWidget()
            if isinstance(dlg, UpdateDialog):
                observed.append(dlg.windowTitle())
                dlg.reject()

        QTimer.singleShot(0, inspect)
        window.toolbar.widgetForAction(action).click()
        self.assertEqual(observed, ["检查更新"])
        self.assertTrue(window.isVisible())

    def test_no_install_from_source_and_mirror_choice_persists(self):
        dlg = self.open_dialog()
        self.assertIn("源码", dlg.status.text())
        self.assertIsNone(dlg.release)
        self.assertIn("重新检查", dlg.action.text())
        dlg.route.setCurrentIndex(dlg.route.findData("custom"))
        dlg.prefix.setText("https://mirror.example/prefix")
        dlg.close()
        again = self.open_dialog()
        self.assertEqual(again.route.currentData(), "custom")
        self.assertEqual(again.prefix.text(), "https://mirror.example/prefix/")

    def test_retry_from_error_then_already_latest(self):
        self.check.side_effect = [u.UpdateError("网络中断"), u.Release(__version__, "")]
        dialog = self.open_dialog()
        self.assertIn("网络中断", dialog.status.text())
        dialog.action.click()
        self.assertTrue(wait_until(lambda: dialog.job is None))
        self.assertIn("无需更新", dialog.status.text())
        self.assertFalse(dialog.committed)

    def test_install_requires_explicit_click_and_ready_helper(self):
        stage = self.folder / "stage"
        stage.mkdir()
        with mock.patch.object(u, "portable_directory", return_value=self.folder), \
                mock.patch.object(u, "prepare_update", return_value=stage) as prepare, \
                mock.patch.object(u, "start_installer") as start:
            start.return_value.poll.return_value = None
            dialog = self.open_dialog()
            prepare.assert_not_called()
            self.assertIn("自动更新", dialog.action.text())
            dialog.route.setCurrentIndex(dialog.route.findData("direct"))
            dialog.action.click()
            self.assertTrue(wait_until(lambda: dialog.job is None))
            self.assertEqual(prepare.call_args.args[:3], (self.latest, "", self.folder))
            self.assertTrue(dialog.committed)
            self.assertTrue((stage / "commit").is_file())

    def test_helper_refusal_does_not_quit_or_leave_a_pending_install(self):
        stage = self.folder / "pending"
        stage.mkdir()
        with mock.patch.object(u, "portable_directory", return_value=self.folder), \
                mock.patch.object(u, "prepare_update", return_value=stage), \
                mock.patch.object(u, "start_installer", side_effect=u.UpdateError("请关闭其他窗口")):
            dlg = self.open_dialog()
            dlg.action.click()
            self.assertTrue(wait_until(lambda: dlg.job is None))
            self.assertIn("其他窗口", dlg.status.text())
            self.assertTrue(dlg.isVisible() and dlg.action.isEnabled())
            self.assertFalse(dlg.committed)
            self.assertFalse(stage.exists())

    def test_missing_artifact_never_enables_automatic_update(self):
        self.check.return_value = u.Release("10.1.2", "<b>纯文本</b>")
        with mock.patch.object(u, "portable_directory", return_value=self.folder):
            dlg = self.open_dialog()
            self.assertIn("尚无可校验", dlg.status.text())
            self.assertIsNone(dlg.release)
            self.assertEqual(dlg.notes.toPlainText(), "<b>纯文本</b>")
            self.assertEqual(dlg.action.text(), "重新检查")

    def test_cancel_during_download_cannot_commit(self):
        started = threading.Event()

        def download(release, mirror, directory, progress, cancelled):
            started.set()
            while not cancelled():
                threading.Event().wait(0.01)
            raise u.Cancelled()

        with mock.patch.object(u, "portable_directory", return_value=self.folder), \
                mock.patch.object(u, "prepare_update", side_effect=download), \
                mock.patch.object(u, "start_installer") as start:
            dlg = self.open_dialog()
            dlg.action.click()
            self.assertTrue(started.wait(4))
            dlg.reject()
            self.assertTrue(wait_until(lambda: not dlg.isVisible()))
            self.assertFalse(dlg.committed)
            start.assert_not_called()
