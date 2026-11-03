from pathlib import Path
import tempfile
import unittest

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.window import MainWindow, format_value

application()
from PySide6.QtCore import QPointF, QSettings  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402


class WindowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(settings)
        self.window.resize(900, 700)
        self.window.show()

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open(self, *paths):
        self.window.open_paths(list(paths))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def change(self, action):
        action()
        self.assertTrue(wait_for(self.window.frameChanged), "update timed out")

    def fits_file(self, name, data, **header):
        path = self.dir / name
        fits.PrimaryHDU(data, fits.Header(header)).writeto(path)
        return path

    def test_browse_folder(self):
        for i in (10, 2, 1):
            self.fits_file(f"img{i}.fits", np.full((4, 6), float(i), dtype=np.float32))
        image = QImage(3, 3, QImage.Format.Format_RGB32)
        image.fill(QColor(1, 2, 3))
        image.save(str(self.dir / "zz.png"))
        (self.dir / "readme.txt").write_text("x")

        self.open(self.dir / "img2.fits")
        self.assertEqual([p.name for p in self.window._files], ["img1.fits", "img2.fits", "img10.fits", "zz.png"])
        self.assertEqual(self.window.frame.data[0, 0], 2.0)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.path.name, "img10.fits")
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.kind, "raster")
        self.assertFalse(self.window.stretch_combo.isEnabled())
        self.change(lambda: self.window.step(1))  # wraps around
        self.assertEqual(self.window.frame.path.name, "img1.fits")

    def test_fits_orientation_and_readout(self):
        data = np.arange(12, dtype=np.int16).reshape(3, 4)  # data[0] is FITS row y = 1
        self.open(self.fits_file("o.fits", data, BUNIT="ADU"))
        self.window.canvas.hovered.emit(QPointF(0.2, 2.9))  # bottom-left on screen
        self.assertEqual(self.window._cursor_label.text(), "X 1    Y 1    值 0 ADU")
        self.window.canvas.hovered.emit(QPointF(3.5, 0.1))  # top-right on screen
        self.assertEqual(self.window._cursor_label.text(), "X 4    Y 3    值 11 ADU")
        top_right = self.window.canvas._levels[0].pixelColor(3, 0).red()
        self.assertEqual(top_right, 255)  # brightest pixel is drawn at the top
        self.window.canvas.hovered.emit(QPointF(4.5, 1.0))
        self.assertEqual(self.window._cursor_label.text(), "")

    def test_stretch_change_rerenders_same_frame(self):
        self.open(self.fits_file("s.fits", np.random.default_rng(0).normal(0, 1, (50, 60))))
        frame = self.window.frame
        before = self.window.canvas._levels[0]
        self.change(lambda: self.window.act_invert.trigger())
        self.assertIs(self.window.frame, frame)
        self.assertNotEqual(self.window.canvas._levels[0], before)
        self.change(lambda: self.window.interval_combo.setCurrentIndex(
            self.window.interval_combo.findData("minmax")))
        self.assertEqual(self.window._limits, (float(frame.data.min()), float(frame.data.max())))

    def test_hdu_and_plane_controls(self):
        cube = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(np.zeros((2, 2))), fits.ImageHDU(cube, name="CUBE")]).writeto(path)
        self.open(path)
        self.assertTrue(self.window._hdu_action.isVisible())
        self.assertFalse(self.window._plane_action.isVisible())
        self.change(lambda: self.window._choose_hdu(1))
        self.assertEqual(self.window.frame.hdu_index, 1)
        self.assertTrue(self.window._plane_action.isVisible())
        self.change(lambda: self.window.plane_spin.setValue(3))
        np.testing.assert_array_equal(self.window.frame.data, cube[2])

    def test_broken_file_shows_message_and_browsing_continues(self):
        (self.dir / "a.fits").write_bytes(b"garbage" * 100)
        self.fits_file("b.fits", np.ones((3, 3)))
        self.open(self.dir / "a.fits")
        self.assertIsNone(self.window.frame)
        self.assertFalse(self.window.canvas.has_image())
        self.assertIn("a.fits", self.window.canvas._message)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.path.name, "b.fits")

    def test_empty_folder(self):
        self.window.open_paths([self.dir])
        self.assertIsNone(self.window.frame)
        self.assertIn("没有可打开的图像", self.window.canvas._message)

    def test_settings_persist(self):
        self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("asinh"))
        self.window.close()
        restored = MainWindow(QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat))
        self.assertEqual(restored.display_settings().stretch, "asinh")
        restored.close()

    def test_format_value(self):
        self.assertEqual(format_value(np.int16(-3)), "-3")
        self.assertEqual(format_value(np.float32(1234567.0)), "1.23457e+06")
        self.assertEqual(format_value(float("nan")), "NaN")
        self.assertEqual(format_value(float("-inf")), "-Inf")


if __name__ == "__main__":
    unittest.main()
