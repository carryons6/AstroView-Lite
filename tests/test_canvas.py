import unittest

import numpy as np

from helpers import application
from astroview_lite.canvas import ImageCanvas
from astroview_lite.display import build_pyramid

application()
from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402


def gray_image(width, height, seed=0):
    pixels = np.random.default_rng(seed).integers(0, 256, (height, width), dtype=np.uint8)
    return QImage(pixels.data, width, height, width, QImage.Format.Format_Grayscale8).copy(), pixels


class CanvasTests(unittest.TestCase):
    def setUp(self):
        self.canvas = ImageCanvas()
        self.canvas.resize(400, 300)
        self.canvas.show()

    def tearDown(self):
        self.canvas.close()

    def test_fit_centres_image(self):
        image, _ = gray_image(800, 200)
        self.canvas.set_levels(build_pyramid(image))
        self.assertAlmostEqual(self.canvas.zoom(), 0.5)
        self.assertAlmostEqual(self.canvas._offset.x(), 0.0)
        self.assertAlmostEqual(self.canvas._offset.y(), 100.0)  # (300 - 100) / 2

    def test_zoom_keeps_anchor_fixed(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        anchor = QPointF(220, 140)
        before = self.canvas.widget_to_image(anchor)
        self.canvas.zoom_by(3.0, anchor)
        after = self.canvas.widget_to_image(anchor)
        self.assertAlmostEqual(before.x(), after.x(), places=6)
        self.assertAlmostEqual(before.y(), after.y(), places=6)
        self.assertFalse(self.canvas.is_fit())

    def test_zoom_limits_and_toggle(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.zoom_by(1e-6)
        self.assertTrue(self.canvas.is_fit())  # cannot zoom below fit
        self.canvas.zoom_by(1e6)
        self.assertAlmostEqual(self.canvas.zoom(), 64.0)
        self.canvas.toggle_fit_actual()
        self.assertAlmostEqual(self.canvas.zoom(), 1.0)
        self.canvas.toggle_fit_actual()
        self.assertTrue(self.canvas.is_fit())

    def test_pan_is_clamped_to_image(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.actual_size()
        self.canvas._offset = QPointF(500, 500)
        self.canvas._clamp()
        self.assertEqual((self.canvas._offset.x(), self.canvas._offset.y()), (0.0, 0.0))
        self.canvas._offset = QPointF(-5000, -5000)
        self.canvas._clamp()
        self.assertEqual((self.canvas._offset.x(), self.canvas._offset.y()), (-600.0, -700.0))

    def test_keep_view_only_for_same_size(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.zoom_by(4.0, QPointF(100, 100))
        scale, offset = self.canvas._scale, QPointF(self.canvas._offset)
        self.canvas.set_levels(build_pyramid(gray_image(1000, 1000, seed=1)[0]), keep_view=True)
        self.assertEqual((self.canvas._scale, self.canvas._offset), (scale, offset))
        self.canvas.set_levels(build_pyramid(gray_image(500, 1000)[0]), keep_view=True)
        self.assertTrue(self.canvas.is_fit())

    def test_actual_size_paints_exact_pixels(self):
        image, pixels = gray_image(400, 300, seed=5)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.actual_size()
        shot = self.canvas.grab().toImage().convertToFormat(QImage.Format.Format_Grayscale8)
        painted = np.frombuffer(shot.constBits(), np.uint8).reshape(shot.height(), shot.bytesPerLine())
        np.testing.assert_array_equal(painted[:, :400], pixels)

    def test_zoomed_out_uses_area_average(self):
        # Alternating columns: aliasing would show pure black or white.
        pixels = np.tile(np.array([0, 255], dtype=np.uint8), (2000, 2000))
        image = QImage(pixels.data, 4000, 2000, 4000, QImage.Format.Format_Grayscale8).copy()
        self.canvas.set_levels(build_pyramid(image))
        shot = self.canvas.grab().toImage().convertToFormat(QImage.Format.Format_Grayscale8)
        middle = shot.pixelColor(200, 150).red()
        self.assertTrue(100 < middle < 160, middle)


if __name__ == "__main__":
    unittest.main()
