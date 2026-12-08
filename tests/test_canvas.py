import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest
from unittest import mock

import numpy as np

from helpers import application, wait_for
from astroview_lite.canvas import HUD_MAX_WIDTH, MARGIN, HudPanel, ImageCanvas
from astroview_lite.display import build_pyramid

application()
from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QImage, QMouseEvent, QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def gray_image(width, height, seed=0):
    pixels = np.random.default_rng(seed).integers(0, 256, (height, width), dtype=np.uint8)
    return QImage(pixels.data, width, height, width, QImage.Format.Format_Grayscale8).copy(), pixels


def indexed_pyramid(width, height, seed=0):
    image, pixels = gray_image(width, height, seed)
    levels = build_pyramid(image)
    for level in levels:
        level.reinterpretAsFormat(QImage.Format.Format_Indexed8)
        level.setColorTable([0xFF000000 | i * 0x010101 for i in range(256)])
    return levels, pixels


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

    # ---------------------------------------------------------------- zoom stops
    def test_zoom_steps_go_through_fixed_stops(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))  # fit = 0.3
        seen = []
        for _ in range(5):
            self.canvas.zoom_step(1)
            seen.append(round(self.canvas.zoom(), 4))
        self.assertEqual(seen, [0.3333, 0.5, 0.6667, 1.0, 2.0])
        self.canvas.zoom_step(-1)
        self.assertAlmostEqual(self.canvas.zoom(), 1.0)
        for _ in range(10):
            self.canvas.zoom_step(-1)
        self.assertTrue(self.canvas.is_fit())  # fitting the window is the lowest stop
        self.assertAlmostEqual(self.canvas.zoom(), 0.3)

    def test_magnification_stops_are_whole_numbers(self):
        image, _ = gray_image(130, 70)
        self.canvas.set_levels(build_pyramid(image))
        fit = self.canvas.zoom()  # 400 / 130: not a whole number
        stops = self.canvas.zoom_stops()
        self.assertIn(fit, stops)
        for zoom in stops:
            if zoom != fit:
                self.assertAlmostEqual(zoom, round(zoom))
        self.assertEqual(min(stops), 1.0)  # can still go down to 100 %

    def wheel(self, delta):
        position = QPointF(200, 150)
        event = QWheelEvent(position, QPointF(self.canvas.mapToGlobal(position.toPoint())), QPoint(),
                            QPoint(0, delta), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.canvas, event)

    def test_wheel_collects_small_touchpad_steps(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.wheel(60)
        self.assertTrue(self.canvas.is_fit())
        self.wheel(60)
        self.assertAlmostEqual(self.canvas.zoom(), 1 / 3)
        self.wheel(240)
        self.assertAlmostEqual(self.canvas.zoom(), 2 / 3)

    # ------------------------------------------------------------------- mouse
    def mouse(self, kind, x, y, button=Qt.MouseButton.LeftButton):
        position = QPointF(x, y)
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else button
        if kind == QEvent.Type.MouseMove:
            button = Qt.MouseButton.NoButton
        event = QMouseEvent(kind, position, QPointF(self.canvas.mapToGlobal(position.toPoint())),
                            button, buttons, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.canvas, event)

    def test_click_reports_image_position_but_drag_does_not(self):
        image, _ = gray_image(400, 300)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.actual_size()
        clicks = []
        self.canvas.clicked.connect(clicks.append)
        self.mouse(QEvent.Type.MouseButtonPress, 30, 40)
        self.mouse(QEvent.Type.MouseButtonRelease, 30, 40)
        self.assertTrue(wait_for(self.canvas.clicked, 3000))
        self.assertEqual((clicks[0].x(), clicks[0].y()), (30.0, 40.0))
        self.mouse(QEvent.Type.MouseButtonPress, 30, 40)
        self.mouse(QEvent.Type.MouseMove, 60, 40)
        self.mouse(QEvent.Type.MouseButtonRelease, 60, 40)
        self.assertFalse(wait_for(self.canvas.clicked, QApplication.doubleClickInterval() + 200))

    def test_right_click_asks_for_menu_and_right_drag_adjusts(self):
        image, _ = gray_image(400, 300)
        self.canvas.set_levels(build_pyramid(image))
        menus, moves, events = [], [], []
        self.canvas.contextMenuRequested.connect(menus.append)
        self.canvas.adjustStarted.connect(lambda: events.append("start"))
        self.canvas.adjustMoved.connect(lambda dx, dy: moves.append((dx, dy)))
        self.canvas.adjustFinished.connect(lambda: events.append("end"))
        right = Qt.MouseButton.RightButton
        self.mouse(QEvent.Type.MouseButtonPress, 100, 100, right)
        self.mouse(QEvent.Type.MouseButtonRelease, 101, 100, right)
        self.assertEqual([(p.x(), p.y()) for p in menus], [(101, 100)])
        self.mouse(QEvent.Type.MouseButtonPress, 100, 100, right)
        self.mouse(QEvent.Type.MouseMove, 140, 70, right)
        self.mouse(QEvent.Type.MouseButtonRelease, 140, 70, right)
        self.assertEqual(events, ["start", "end"])
        self.assertAlmostEqual(moves[-1][0], 40 / 400)
        self.assertAlmostEqual(moves[-1][1], -30 / 300)
        self.assertEqual(len(menus), 1)

    # ---------------------------------------------------------------- overlays
    def test_minimap_appears_when_zoomed_in_and_jumps(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.assertFalse(self.canvas.minimap_visible())
        self.canvas.actual_size()
        self.assertTrue(self.canvas.minimap_visible())
        rect = self.canvas.minimap_rect()
        self.mouse(QEvent.Type.MouseButtonPress, rect.right() - 1, rect.bottom() - 1)
        self.mouse(QEvent.Type.MouseButtonRelease, rect.right() - 1, rect.bottom() - 1)
        view = self.canvas.visible_image_rect()
        self.assertAlmostEqual(view.right(), 1000.0)  # jumped to the bottom-right corner
        self.assertAlmostEqual(view.bottom(), 1000.0)

    def test_colour_table_applies_to_current_and_next_image(self):
        levels, pixels = indexed_pyramid(400, 300)
        self.canvas.set_levels(levels)
        self.canvas.actual_size()
        inverted = [0xFF000000 | (255 - i) * 0x010101 for i in range(256)]
        self.canvas.set_color_table(inverted)
        shot = self.canvas.grab().toImage()
        self.assertEqual(shot.pixelColor(10, 20).red(), 255 - pixels[20, 10])
        other, _ = indexed_pyramid(400, 300, seed=3)
        self.canvas.set_levels(other)
        self.assertEqual(other[0].colorTable(), inverted)

    def test_pan_and_centre(self):
        image, _ = gray_image(1000, 1000)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.actual_size()
        before = self.canvas.visible_image_rect()
        self.canvas.pan_by(-100, 0)
        self.assertAlmostEqual(self.canvas.visible_image_rect().left(), before.left() + 100)
        self.canvas.center_on(QPointF(0, 0))
        self.assertEqual(self.canvas.visible_image_rect().topLeft(), QPointF(0, 0))

    def test_toast_and_busy_text(self):
        self.canvas.show_toast("hello", 50)
        self.assertEqual(self.canvas.toast(), "hello")
        self.canvas.set_busy(True, "加载中  2 / 5  x.fits")
        self.canvas.grab()  # paints without errors
        self.assertTrue(wait_for(self.canvas._toast_timer.timeout, 2000))
        self.assertEqual(self.canvas.toast(), "")

    def test_marker_and_links_paint(self):
        image, _ = gray_image(40, 30)
        self.canvas.set_levels(build_pyramid(image))
        self.canvas.set_marker(QPointF(10.5, 10.5))
        self.canvas.grab()
        self.canvas.set_message("hello", [("m42.fits", r"C:\data", r"C:\data\m42.fits")])
        links = []
        self.canvas.linkActivated.connect(links.append)
        rect = self.canvas._message_layout()[2][0][0]
        self.mouse(QEvent.Type.MouseButtonPress, rect.center().x(), rect.center().y())
        self.assertEqual(links, [r"C:\data\m42.fits"])


ROWS = (("检测阈值", "3.0σ"), ("", ""), ("X", "123.456"), ("Y", "45.678"))


def white_levels(width, height):
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(0xFFFFFFFF)
    return build_pyramid(image)


def dark_fraction(shot: QImage, rect: QRectF, dpr: float = 1.0) -> float:
    """Share of pixels inside ``rect`` (logical) that are clearly darker than the white image."""
    x0, y0 = round(rect.left() * dpr) + 3, round(rect.top() * dpr) + 3
    x1, y1 = round(rect.right() * dpr) - 3, round(rect.bottom() * dpr) - 3
    dark = total = 0
    for x in range(x0, x1, 3):
        for y in range(y0, y1, 3):
            total += 1
            dark += shot.pixelColor(x, y).red() < 160
    return dark / max(1, total)


class HudCanvasTests(unittest.TestCase):
    """Information panels (experimental plugin HUD): placement, painting, clicks."""

    mouse = CanvasTests.mouse

    def setUp(self):
        self.canvas = ImageCanvas()
        self.canvas.resize(400, 300)
        self.canvas.show()

    def tearDown(self):
        self.canvas.close()

    def show(self, key="a", title="SEP 质心", rows=ROWS, **kw):
        self.canvas.set_hud(key, HudPanel(title, tuple(rows), **kw))

    def rect(self, key="a") -> QRectF:
        return dict(self.canvas.hud_rects())[key]

    def press_release(self, point: QPointF):
        self.mouse(QEvent.Type.MouseButtonPress, point.x(), point.y())
        self.mouse(QEvent.Type.MouseButtonRelease, point.x(), point.y())

    def test_drawn_top_right_only_over_an_image(self):
        self.show()
        self.assertEqual(self.canvas.hud_rects(), [])  # nothing shown yet
        self.canvas.set_levels(white_levels(800, 600))
        rect = self.rect()
        self.assertAlmostEqual(rect.right(), self.canvas.width() - MARGIN + 3)
        self.assertAlmostEqual(rect.top(), MARGIN)
        self.assertLessEqual(rect.width(), HUD_MAX_WIDTH)
        shot = self.canvas.grab().toImage()
        self.assertGreater(dark_fraction(shot, rect), 0.5)  # translucent dark panel there
        left_of = QRectF(rect.left() - 60, rect.top(), 50, rect.height())
        self.assertEqual(dark_fraction(shot, left_of), 0.0)  # the image beside it is untouched
        # Text is drawn: some bright pixels inside the panel.
        bright = [shot.pixelColor(x, y).red() > 200
                  for x in range(round(rect.left()) + 4, round(rect.right()) - 4)
                  for y in range(round(rect.top()) + 4, round(rect.bottom()) - 4)]
        self.assertGreater(sum(bright), 30)
        self.canvas.set_message("closed")
        self.assertEqual(self.canvas.hud_rects(), [])
        self.assertIsNotNone(self.canvas.hud("a"))  # kept for the next image

    def test_moves_below_the_overview_map(self):
        self.canvas.set_levels(white_levels(1000, 1000))
        self.show()
        top_fit = self.rect().top()
        self.canvas.actual_size()
        self.assertTrue(self.canvas.minimap_visible())
        rect = self.rect()
        self.assertGreater(rect.top(), top_fit)
        self.assertGreaterEqual(rect.top(), self.canvas.minimap_rect().bottom() + 3)
        self.assertFalse(rect.intersects(self.canvas.minimap_rect().adjusted(-3, -3, 3, 3)))
        shot = self.canvas.grab().toImage()
        self.assertGreater(dark_fraction(shot, rect), 0.5)

    def test_keeps_clear_of_loading_badge_and_pick_prompt(self):
        self.canvas.resize(300, 300)  # narrow: long badges reach the right half
        self.canvas.set_levels(white_levels(600, 600))
        self.show()
        self.canvas.set_busy(True, "加载中  12 / 345  a_rather_long_file_name_for_testing.fits")
        self.canvas.begin_pick("单击目标测量质心（Esc 取消），再次单击切换下一颗星")
        badges = self.canvas.badge_rects()
        self.assertEqual(len(badges), 2)
        rect = self.rect()
        self.assertGreater(badges[0].right(), rect.left())  # same columns, so it had to move down
        self.assertGreater(rect.top(), badges[-1].bottom())
        for badge in badges:
            self.assertFalse(rect.intersects(badge), (rect, badge))
        self.canvas.set_busy(False)
        self.canvas.cancel_pick()
        self.assertAlmostEqual(self.rect().top(), MARGIN)

    def test_panels_stack_in_order_and_long_text_is_shortened(self):
        self.canvas.set_levels(white_levels(800, 600))
        self.show("late", "B", rows=(("x", "1"),), order=2)
        self.show("early", "A", rows=(("很长的标签" * 8, "数值" * 30), ("只有标签的一行，例如失败原因" * 4, "")), order=1)
        (first, upper), (second, lower) = self.canvas.hud_rects()
        self.assertEqual((first, second), ("early", "late"))
        self.assertGreaterEqual(lower.top(), upper.bottom() + 6)
        self.assertLessEqual(upper.width(), HUD_MAX_WIDTH)
        self.assertGreaterEqual(upper.left(), 0)
        _key, _rect, lines = self.canvas._hud_layout()[0]
        texts = [text for kind, _box, text in lines if kind in ("label", "value")]
        self.assertTrue(all(text.endswith("…") for text in texts), texts)
        for _kind, box, _text in lines:
            self.assertTrue(upper.contains(box), (upper, box))

    def test_panels_never_run_off_the_bottom(self):
        self.canvas.set_levels(white_levels(800, 600))
        self.show("tall", "很多行", rows=tuple((f"行 {i}", str(i)) for i in range(60)), order=1)
        self.show("below", "放不下", rows=(("x", "1"),), order=2)
        (key, rect), = self.canvas.hud_rects()  # the second panel has no room left
        self.assertEqual(key, "tall")
        self.assertLessEqual(rect.bottom(), self.canvas.height() - MARGIN)
        _key, _rect, lines = self.canvas._hud_layout()[0]
        self.assertEqual(lines[-1][2], "…")
        self.assertGreater(len(lines), 10)
        for _kind, box, _text in lines:
            self.assertTrue(rect.contains(box), (rect, box))
        self.canvas.resize(400, 1400)
        self.assertEqual([key for key, _rect in self.canvas.hud_rects()], ["tall", "below"])

    def test_unchanged_content_is_not_repainted(self):
        self.canvas.set_levels(white_levels(200, 100))
        with mock.patch.object(self.canvas, "update") as update:
            self.show()
            self.show()
            self.assertEqual(update.call_count, 1)
            self.show(rows=ROWS[:1])
            self.assertEqual(update.call_count, 2)
            self.canvas.set_hud("a", None)
            self.canvas.set_hud("a", None)
            self.assertEqual(update.call_count, 3)

    def test_click_on_panel_only_reports_the_panel(self):
        self.canvas.set_levels(white_levels(1000, 1000))
        self.canvas.zoom_to(2)
        self.show(clickable=True)
        hud_clicks, clicks, picks = [], [], []
        self.canvas.hudClicked.connect(hud_clicks.append)
        self.canvas.clicked.connect(clicks.append)
        self.canvas.picked.connect(picks.append)
        centre = self.rect().center()
        view = self.canvas.visible_image_rect()
        zoom = self.canvas.zoom()
        self.press_release(centre)
        self.assertEqual(hud_clicks, ["a"])
        # A drag that starts on the panel does not pan.
        self.mouse(QEvent.Type.MouseButtonPress, centre.x(), centre.y())
        self.mouse(QEvent.Type.MouseMove, centre.x() - 120, centre.y() + 80)
        self.mouse(QEvent.Type.MouseButtonRelease, centre.x() - 120, centre.y() + 80)
        self.assertEqual(self.canvas.visible_image_rect(), view)
        self.assertEqual(hud_clicks, ["a"])  # released elsewhere: no click
        # A double-click neither zooms nor counts twice.
        self.mouse(QEvent.Type.MouseButtonPress, centre.x(), centre.y())
        self.mouse(QEvent.Type.MouseButtonRelease, centre.x(), centre.y())
        self.mouse(QEvent.Type.MouseButtonDblClick, centre.x(), centre.y())
        self.mouse(QEvent.Type.MouseButtonRelease, centre.x(), centre.y())
        self.assertEqual(self.canvas.zoom(), zoom)
        self.assertEqual(hud_clicks, ["a", "a"])
        # While a plugin waits for a point, the panel click does not end the wait.
        self.canvas.begin_pick("单击")
        self.press_release(centre)
        self.assertTrue(self.canvas.is_picking())
        self.assertEqual(hud_clicks, ["a", "a", "a"])
        self.assertFalse(wait_for(self.canvas.clicked, QApplication.doubleClickInterval() + 200))
        self.assertEqual((clicks, picks), ([], []))
        self.press_release(QPointF(40, 200))  # the image itself still picks
        self.assertEqual(len(picks), 1)

    def test_pointer_over_panel_shows_no_pixel_and_a_hand_when_clickable(self):
        self.canvas.set_levels(white_levels(800, 600))
        self.show(clickable=True)
        hovered = []
        self.canvas.hovered.connect(hovered.append)
        centre = self.rect().center()
        self.mouse(QEvent.Type.MouseMove, centre.x(), centre.y())
        self.assertIsNone(hovered[-1])
        self.assertEqual(self.canvas.cursor().shape(), Qt.CursorShape.PointingHandCursor)
        self.show(clickable=False)
        self.mouse(QEvent.Type.MouseMove, centre.x(), centre.y())
        self.assertEqual(self.canvas.cursor().shape(), Qt.CursorShape.ArrowCursor)
        self.mouse(QEvent.Type.MouseMove, 30, 250)
        self.assertIsNotNone(hovered[-1])
        self.assertEqual(self.canvas.cursor().shape(), Qt.CursorShape.CrossCursor)

    def test_display_scaling_150_percent(self):
        """Laid out in logical pixels and painted at device resolution (separate process: QT_SCALE_FACTOR)."""
        script = textwrap.dedent("""
            import json, sys
            from astroview_lite.canvas import HudPanel, ImageCanvas
            from astroview_lite.display import build_pyramid
            from PySide6.QtGui import QImage
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
            canvas = ImageCanvas()
            canvas.resize(420, 300)
            canvas.show()
            image = QImage(900, 900, QImage.Format.Format_RGB32)
            image.fill(0xFFFFFFFF)
            canvas.set_levels(build_pyramid(image))
            canvas.actual_size()
            canvas.set_hud("a", HudPanel("SEP 质心", (("检测阈值", "3.0σ"), ("", ""), ("X", "123.456"))))
            shot = canvas.grab()
            (key, rect), = canvas.hud_rects()
            dpr = shot.devicePixelRatio()
            img = shot.toImage()
            r = [round(v * dpr) for v in (rect.left(), rect.top(), rect.right(), rect.bottom())]
            bright = sum(img.pixelColor(x, y).red() > 200 for x in range(r[0] + 4, r[2] - 4)
                         for y in range(r[1] + 4, r[3] - 4))
            print(json.dumps(dict(dpr=dpr, size=[img.width(), img.height()], widget=[canvas.width(), canvas.height()],
                                  rect=[rect.left(), rect.top(), rect.right(), rect.bottom()],
                                  minimap_bottom=canvas.minimap_rect().bottom(), bright=bright)))
        """)
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="1.5",
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        out = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertAlmostEqual(result["dpr"], 1.5)
        width, height = result["widget"]
        self.assertEqual(result["size"], [round(width * 1.5), round(height * 1.5)])
        left, top, right, bottom = result["rect"]
        self.assertTrue(0 <= left < right <= width and 0 <= top < bottom <= height, result)
        self.assertGreater(top, result["minimap_bottom"])
        self.assertGreater(result["bright"], 60)  # text painted at device resolution


if __name__ == "__main__":
    unittest.main()
