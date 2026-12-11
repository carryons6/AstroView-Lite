import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock
import zipfile

from helpers import application
from PySide6.QtCore import QSettings
from astroview_lite.plugins import ENV_DIRS, PluginHost, PluginImportError, default_dirs
from astroview_lite.window import MainWindow

application()


def files(plugin_id, code="def register(context): pass", requires=()):
    return {"plugin.json": json.dumps({"id": plugin_id, "api_version": 1, "requires": list(requires)}),
            f"{plugin_id}.py": code}


class PluginImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.installed = self.root / "installed"
        self.override = self.root / "external"
        override = mock.patch.dict(os.environ, {ENV_DIRS: str(self.override)})
        directory = mock.patch("astroview_lite.plugins.install_directory", return_value=self.installed)
        override.start()
        directory.start()
        self.addCleanup(override.stop)
        self.addCleanup(directory.stop)
        self.settings = QSettings(str(self.root / "test.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.addCleanup(self.window.close)
        self.host = PluginHost(self.window, self.settings)

    def folder(self, entries, name="source"):
        folder = self.root / name
        folder.mkdir(parents=True)
        for path, data in entries.items():
            dest = folder / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(data, encoding="utf-8")
        return folder

    def archive(self, entries):
        path = self.root / "package.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return path

    def test_import_with_missing_dependency_then_install_service(self):
        client = self.folder(files("client", "def register(c):\n"
                                   "    assert c.service('shared') == 42\n"
                                   "    c.add_action('测量', lambda: None, shortcut='Ctrl+Shift+K')\n", ["base"]))
        with self.assertLogs("astroview_lite.plugins", "WARNING"):
            waiting, = self.host.import_plugin(client)
        self.assertEqual(waiting.status, "failed")
        self.assertIn("base", waiting.error)
        service = self.archive(files("base", "def register(c): c.provide('shared', 42)"))
        changes = self.host.import_plugin(service)
        self.assertEqual([p.id for p in changes], ["base", "client"])
        self.assertIs(changes[1], waiting)
        self.assertEqual(waiting.status, "loaded")
        self.assertEqual(self.host.service("shared"), 42)
        actions = list(self.window.plugin_actions)
        self.assertEqual([a.text() for a in actions], ["测量", "插件快捷键…"])
        self.assertEqual(actions[0].shortcut().toString(), "Ctrl+Shift+K")
        self.host.load()
        self.assertIs(self.host.import_plugin(service)[0], changes[0])
        self.assertEqual(self.window.plugin_actions, actions)
        self.assertEqual(len(self.host.plugins), 2)
        other_window = MainWindow(self.settings)
        self.addCleanup(other_window.close)
        other = PluginHost(other_window, self.settings)
        other.load()
        self.assertEqual(set(other.loaded()), {"base", "client"})
        self.assertEqual(other.service("shared"), 42)

    def test_zip_installs_packages_with_bundled_resources(self):
        entries = {"release/README.txt": "bundle"}
        for plugin_id in ("one", "two"):
            for name, data in files(plugin_id).items():
                entries[f"release/{plugin_id}/{name}"] = data
        entries["release/one/vendor/resource.bin"] = b"\x00\xff"
        entries["release/one/empty/"] = b""
        package = self.archive(entries)
        with mock.patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=zipfile.ZipFile.open) as opened:
            result = self.host.import_plugin(package)
        self.assertNotIn("release/README.txt", [call.args[1].filename for call in opened.call_args_list])
        self.assertEqual({(p.id, p.status) for p in result}, {("one", "loaded"), ("two", "loaded")})
        self.assertEqual((self.installed / "one/vendor/resource.bin").read_bytes(), b"\x00\xff")
        self.assertTrue((self.installed / "one/empty").is_dir())
        self.assertEqual({p.name for p in self.installed.iterdir()}, {"one", "two"})
        self.assertEqual(default_dirs(), [self.override, self.installed])

    def test_wrong_zips_are_rejected_without_opening_members_or_creating_install_directory(self):
        portable = {"viewer/AstroViewLite.exe": "application", "viewer/_internal/base_library.zip": "runtime"}
        bundled = {"viewer/plugins/one/" + k: v for k, v in files("one").items()}
        for entries, message in (({"data/image.fits": "data"}, "plugin.json"),
                                 (portable, "主程序便携包"), (portable | bundled, "主程序便携包")):
            package = self.archive(entries)  # arbitrary filename throughout
            with self.subTest(message=message), mock.patch.object(zipfile.ZipFile, "open") as opened:
                with self.assertRaisesRegex(PluginImportError, message):
                    self.host.import_plugin(package)
                opened.assert_not_called()
                self.assertFalse(self.installed.exists())
                self.assertEqual(self.host.plugins, [])

    def test_all_manifests_and_entry_modules_are_checked_before_payload_reads(self):
        first = {"a/" + k: v for k, v in files("one").items()}
        for manifest, reason in (("{", "plugin.json"), ('{"id":"two","api_version":2}', "API"),
                                 ('{"id":"two","api_version":1}', "缺少模块"), (" " * (1024**2 + 1), "1 MiB"),
                                 ('{"id":"one","api_version":1}', "ID 重复")):
            entries = first | {"z/plugin.json": manifest, "z/one.py": "def register(context): pass"}
            package = self.archive(entries)
            with self.subTest(reason=reason), mock.patch.object(
                    zipfile.ZipFile, "open", autospec=True, side_effect=zipfile.ZipFile.open) as opened:
                with self.assertRaisesRegex(PluginImportError, reason):
                    self.host.import_plugin(package)
                self.assertEqual([call.args[1].filename for call in opened.call_args_list],
                                 ["a/plugin.json", "z/plugin.json"])
                self.assertFalse(self.installed.exists())

    def test_folder_checks_manifest_before_copying_resources(self):
        plugin = self.folder({"plugin.json": '{"id":"one","api_version":1}', "resource.bin": "contents"})
        with mock.patch("shutil.copyfile") as copy_payload, self.assertRaisesRegex(PluginImportError, "缺少模块"):
            self.host.import_plugin(plugin)
        copy_payload.assert_not_called()
        self.assertFalse(self.installed.exists())

    def test_observatory_sites_provides_yaoan_fits_coordinates(self):
        examples = Path(__file__).resolve().parents[1] / "plugin-examples"
        if not examples.exists():
            self.skipTest("Optional plugin examples are not present in this checkout")
        info, = self.host.import_plugin(examples / "observatory_sites")
        self.assertEqual((info.id, info.status), ("observatory_sites", "loaded"))
        self.assertEqual(info.actions, [])

        catalog = self.host.service("observatory_sites")
        site = catalog.get("yaoan")
        self.assertEqual((site.longitude_deg, site.latitude_deg, site.altitude_m),
                         (101.18167, 25.52694, 2015.0))
        self.assertIn(site, catalog.list_sites())
        for name in (" YAOAN ", "YaoAn-01", "姚安", "姚安测站"):
            with self.subTest(name=name):
                self.assertIs(catalog.get(name), site)
        with self.assertRaises(KeyError):
            catalog.get("unknown-site")
        telescope = catalog.get_telescope("YaoAn-01")
        self.assertEqual((telescope.id, telescope.name, telescope.aperture_mm), ("yaoan-40cm", "40CM多波段望远镜", 400.0))
        self.assertIs(catalog.site_of(telescope), site)
        self.assertIn(telescope, catalog.list_telescopes())
        honghe = catalog.get_telescope("HongHe-01")
        self.assertEqual((honghe.id, catalog.site_of(honghe).name), ("honghe-40cm", "洪河测站"))
        self.assertEqual((catalog.get("洪河测站").longitude_deg, catalog.get("HongHe").latitude_deg), (133.50417, 47.58472))

    def test_import_unpacked_bundle_with_dependencies(self):
        source = self.root / "download"
        self.folder(files("client", requires=["library"]), "download/a-client")
        self.folder(files("library"), "download/z-library")
        (source / "说明.txt").write_text("插件包", encoding="utf-8")
        (source / "docs").mkdir()
        changes = self.host.import_plugin(source)
        self.assertEqual({(info.id, info.status) for info in changes},
                         {("client", "loaded"), ("library", "loaded")})
        self.assertEqual({p.name for p in self.installed.iterdir()}, {"client", "library"})

    def test_folder_without_manifest_explains_what_to_select(self):
        source = self.folder({"readme.txt": "not a plugin"})
        with self.assertRaises(PluginImportError) as caught:
            self.host.import_plugin(source)
        self.assertIn("plugin.json", str(caught.exception))
        self.assertIn("文件夹", str(caught.exception))
        self.assertNotIn(".import-", str(caught.exception))

    def test_folder_bundle_rejects_nested_manifests_and_duplicate_ids_atomically(self):
        self.folder(files("alpha"), "nested/one")
        self.folder(files("inner"), "nested/one/inside")
        self.folder(files("alpha"), "duplicate/one")
        self.folder(files("alpha"), "duplicate/two")
        for folder, reason in (("nested", "嵌套"), ("duplicate", "ID 重复")):
            with self.subTest(folder=folder), self.assertRaisesRegex(PluginImportError, reason):
                self.host.import_plugin(self.root / folder)
            self.assertEqual(list(self.installed.glob("*")), [])

    @unittest.skipUnless(os.name == "nt", "Windows file sharing semantics")
    def test_locked_staging_note_does_not_hide_a_published_plugin(self):
        archive = self.archive({"note.txt": "bundle", **{"one/" + k: v for k, v in files("one").items()}})
        opened = []
        rename = Path.rename

        def publish(path, destination):
            opened.append((path.parent / "locked-staging-note.txt").open("xb"))
            return rename(path, destination)

        try:
            with mock.patch.object(Path, "rename", publish):
                info, = self.host.import_plugin(archive)
            self.assertEqual((info.id, info.status), ("one", "loaded"))
            self.assertTrue((self.installed / "one" / "plugin.json").is_file())
        finally:
            for handle in opened:
                handle.close()

    def test_bundle_reuses_earlier_png_export_and_install_new_plugins(self):
        examples = Path(__file__).resolve().parents[1] / "plugin-examples"
        if not examples.exists():
            self.skipTest("Optional plugin examples are not present in this checkout")
        entries = {}
        for plugin_id in ("png_export", "sep_base", "sep_centroid"):
            for name in ("plugin.json", f"{plugin_id}.py"):
                data = (examples / plugin_id / name).read_bytes().replace(b"\r\n", b"\n")
                entries[f"{plugin_id}/{name}"] = data.replace(b"\n", b"\r\n")
                if plugin_id == "png_export":
                    dest = self.installed / plugin_id / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
        self.host.load()
        original_action = self.host.get("png_export").actions[0]
        old = self.installed / "png_export/png_export.py"
        content, stamp = old.read_bytes(), old.stat().st_mtime_ns
        cache = old.parent / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "png_export.cpython-312.pyc").write_bytes(b"runtime cache")
        # The test checks installation and menu identity even when SEP is unavailable.
        changes = self.host.import_plugin(self.archive(entries))
        self.assertEqual({i.id for i in changes}, {"png_export", "sep_base", "sep_centroid"})
        self.assertIs(original_action, self.host.get("png_export").actions[0])
        self.assertEqual(old.read_bytes(), content)
        self.assertEqual(old.stat().st_mtime_ns, stamp)
        self.assertTrue((self.installed / "sep_centroid/sep_centroid.py").is_file())
        self.assertTrue((self.installed / "sep_base/sep_base.py").is_file())
        entries["png_export/png_export.py"] += b"\n# local changes\n"
        with self.assertRaisesRegex(PluginImportError, "png_export.*未覆盖") as caught:
            self.host.import_plugin(self.archive(entries))
        message = str(caught.exception)
        for instruction in (str(old.parent), "关闭", "移出", "重新启动", "导入"):
            self.assertIn(instruction, message)
        self.assertEqual(old.read_bytes(), content)

    def test_rejects_conflicts_and_invalid_manifests_before_writing_plugins(self):
        self.folder(files("known"), "external/alias")
        entries = {"alpha/" + k: v for k, v in files("alpha").items()}
        for bad in (files("known"), files("alpha"), {"plugin.json": "{"},
                    {"plugin.json": '{"id":"missing","api_version":1}'},
                    {"plugin.json": '{"id":"different","api_version":2}'}):
            with self.subTest(bad=bad), self.assertRaises(PluginImportError):
                self.host.import_plugin(self.archive(entries | {"second/" + k: v for k, v in bad.items()}))
            self.assertEqual(list(self.installed.glob("*")), [])
        self.assertTrue((self.override / "alias/known.py").is_file())

    def test_handles_directory_conflict_and_rejects_invalid_archive_paths(self):
        original = self.installed / "known"
        original.mkdir(parents=True)
        note = original / "existing.txt"
        note.write_text("unchanged", encoding="utf-8")
        with self.assertRaisesRegex(PluginImportError, "已存在"):
            self.host.import_plugin(self.archive(files("known")))
        for name in ("../outside", "/absolute", "D:/outside", "AUX.txt", "a:stream",
                     "trailing.", "folder\\..\\name"):
            with self.subTest(name=name), self.assertRaises(PluginImportError):
                self.host.import_plugin(self.archive(files("valid") | {name: "data"}))
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaisesRegex(PluginImportError, "链接"):
            self.host.import_plugin(self.archive(files("valid") | {link: "target"}))
        self.assertEqual(note.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(list(self.installed.iterdir()), [original])

    def test_rejects_linked_files_in_source_directory(self):
        folder = self.folder(files("regular"))
        try:
            os.link(folder / "regular.py", folder / "linked.py")
        except OSError as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        with self.assertRaisesRegex(PluginImportError, "链接"):
            self.host.import_plugin(folder)
        self.assertFalse(self.installed.exists())

    def test_mid_publication_failure_rolls_back_only_new_plugins(self):
        entries = {f"{p}/{k}": v for p in ("alpha", "beta") for k, v in files(p).items()}
        package = self.archive(entries)
        original_rename = Path.rename

        def fail_second(source, target):
            if target == self.installed / "beta":
                raise OSError("write failed")
            return original_rename(source, target)

        with mock.patch.object(Path, "rename", fail_second), self.assertRaisesRegex(PluginImportError, "write failed"):
            self.host.import_plugin(package)
        self.assertEqual(list(self.installed.iterdir()), [])
        self.assertEqual(self.host.loaded(), [])


if __name__ == "__main__":
    unittest.main()
