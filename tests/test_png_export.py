"""The PNG export example plugin and the window's display snapshot."""
from pathlib import Path
import tempfile
import unittest

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.plugin_api import DisplaySnapshot
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
# FITS plane [[0, 1], [2, 3]], range 0-3, linear, inverted, contrast 2, bias 0.5,
# in screen row order (FITS row 1 at the bottom).
EXPECTED = [42, 0, 255, 212]


def setUpModule():
    if not EXAMPLES.exists():
        raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def pixels(image: QImage) -> list[int]:
    if image.format() != QImage.Format.Format_Grayscale8:
        image = image.convertToFormat(QImage.Format.Format_Grayscale8)
    rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine())
    return rows[:, :image.width()].ravel().tolist()


class PngExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(600, 400)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("png_export", self.host.loaded())
        self.plugin = self.host.get("png_export").module_object
        self.action, = self.host.get("png_export").actions
        self.chosen: list[str] = []
        self.out = self.dir / "out" / "export.png"
        self.out.parent.mkdir()

        def dialog(caption, suggested, file_filter):
            self.chosen.append(suggested)
            return str(self.out)

        self.host.save_dialog = dialog

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def fits_file(self, name, data):
        path = self.dir / name
        fits.PrimaryHDU(np.asarray(data, dtype=np.float32)).writeto(path)
        return path

    def open(self, *paths):
        self.window.open_paths(list(paths))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def show_reference(self):
        """The acceptance case: locked 0-3, linear, inverted, contrast 2, bias 0.5."""
        w = self.window
        w.stretch_combo.setCurrentIndex(w.stretch_combo.findData("linear"))
        w.act_invert.setChecked(True)
        w.lock_limits((0.0, 3.0))
        path = self.fits_file("ref.fits", [[0, 1], [2, 3]])
        self.open(path)
        w.set_adjust(2.0, 0.5)
        return path

    def test_reference_values_through_the_menu_action(self):
        source = self.show_reference()
        self.assertTrue(self.action.isEnabled())
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "ref_display.png")
        self.assertEqual(Path(self.chosen[0]).parent, source.parent)
        image = QImage(str(self.out))
        self.assertEqual(image.format(), QImage.Format.Format_Grayscale8)
        self.assertEqual(pixels(image), EXPECTED)
        self.assertEqual(image.text("Source"), "ref.fits")
        self.assertIn("stretch=linear", image.text("Comment"))
        self.assertIn("limits=0,3 (locked)", image.text("Comment"))
        self.assertIn("invert=yes", image.text("Comment"))
        self.assertIn("已导出", self.window.canvas.toast())
        # The next dialog starts in the folder used last.
        self.action.trigger()
        self.assertEqual(Path(self.chosen[1]).parent, self.out.parent)

    def test_snapshot_describes_the_visible_frame_while_the_next_one_loads(self):
        first = self.show_reference()
        second = self.fits_file("second.fits", [[3, 3], [3, 3]])
        self.window.open_paths([first.parent])  # folder: ref.fits, second.fits
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, first)
        self.window.step(1)  # request second.fits; not shown before the event loop runs
        self.action.trigger()
        snapshot = self.window.display_snapshot()
        self.assertEqual(snapshot.path, first)
        self.assertEqual(pixels(QImage(str(self.out))), EXPECTED)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.display_snapshot().path, second)
        self.assertEqual(pixels(self.window.display_snapshot().image), [0, 0, 0, 0])  # 3 inverted

    def test_snapshot_keeps_the_settings_on_screen_until_rendered(self):
        self.show_reference()
        self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("sqrt"))
        snapshot = self.window.display_snapshot()  # re-render requested, not shown yet
        self.assertEqual(snapshot.stretch, "linear")
        self.assertEqual(pixels(snapshot.image), EXPECTED)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.display_snapshot().stretch, "sqrt")

    def test_cube_plane_and_hdu_in_name(self):
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(np.zeros((3, 2, 2), np.float32))]).writeto(path)
        self.open(path)
        self.window.step_plane(1)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "cube_hdu1_p2_display.png")

    def test_ordinary_image_round_trip(self):
        image = QImage(3, 2, QImage.Format.Format_ARGB32)
        for i, colour in enumerate([0xFFFF0000, 0xFF00FF00, 0xFF0000FF, 0x80FFFFFF, 0xFF000000, 0x00000000]):
            image.setPixel(i % 3, i // 3, colour)
        path = self.dir / "photo.png"
        image.save(str(path))
        self.open(path)
        self.window.set_adjust(2.0, 0.3)  # contrast and bias do not apply to ordinary images
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "photo_display.png")
        back = QImage(str(self.out)).convertToFormat(QImage.Format.Format_ARGB32)
        self.assertEqual([back.pixel(x, y) for y in range(2) for x in range(3)],
                         [image.pixel(x, y) for y in range(2) for x in range(3)])

    def test_nothing_to_export(self):
        self.assertFalse(self.action.isEnabled())
        self.action.setEnabled(True)  # e.g. triggered just as the image went away
        self.action.trigger()
        self.assertEqual(self.window.canvas.toast(), "没有可导出的图像")
        self.assertFalse(self.out.exists())

    def test_cancelled_dialog_writes_nothing(self):
        self.show_reference()
        self.host.save_dialog = lambda *_: ""
        self.action.trigger()
        self.assertFalse(self.out.exists())

    def test_export_with_a_test_snapshot(self):
        """The save path alone, without the window: suffix added, source never overwritten."""
        gray = np.array([[10, 20, 30], [40, 50, 60]], np.uint8)
        image = QImage(gray.data, 3, 2, 3, QImage.Format.Format_Grayscale8).copy()
        source = self.dir / "src.fits"
        snapshot = DisplaySnapshot(image=image, path=source, kind="fits", hdu=0, plane=0, stretch="log",
                                   interval="zscale", limits=(1.5, 9.0))
        saved = self.plugin.export_snapshot(snapshot, self.dir / "plain")
        self.assertEqual(saved.name, "plain.png")
        self.assertEqual(pixels(QImage(str(saved))), gray.ravel().tolist())
        self.assertIn("limits=1.5,9 (zscale)", QImage(str(saved)).text("Comment"))
        png_source = self.dir / "photo.png"
        png_source.write_bytes(b"original")
        with self.assertRaises(ValueError):
            self.plugin.export_snapshot(DisplaySnapshot(image=image, path=png_source, kind="raster"), png_source)
        self.assertEqual(png_source.read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
