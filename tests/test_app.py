from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from helpers import application
from astroview_lite.app import PORTABLE_SETTINGS, portable_settings

application()


class PortableSettingsTests(unittest.TestCase):
    def test_source_run_uses_default_location(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(portable_settings())

    def test_frozen_build_keeps_settings_beside_executable(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / "AstroViewLite.exe"
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(executable)):
                settings = portable_settings()
            self.assertIsNotNone(settings)
            settings.setValue("stretch", "asinh")
            settings.sync()
            self.assertEqual(Path(settings.fileName()).resolve(), (Path(folder) / PORTABLE_SETTINGS).resolve())
            self.assertIn("asinh", (Path(folder) / PORTABLE_SETTINGS).read_text(encoding="utf-8"))
            del settings

    def test_unwritable_folder_falls_back_to_default_location(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / "missing" / "AstroViewLite.exe"
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(executable)):
                self.assertIsNone(portable_settings())


if __name__ == "__main__":
    unittest.main()
