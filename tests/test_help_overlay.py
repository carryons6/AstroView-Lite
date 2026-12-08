from pathlib import Path
import tempfile
import unittest

import numpy as np

from helpers import application
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QFont, QImage, QWheelEvent
from PySide6.QtTest import QTest
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow


def red_pixels(widget):
    image = widget.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    rows = np.frombuffer(image.constBits(), dtype=np.uint8).reshape(image.height(), image.bytesPerLine())
    pixels = rows[:, :4 * image.width()].reshape(image.height(), image.width(), 4)
    return np.count_nonzero((pixels[:, :, 0] > 200) & (pixels[:, :, 1] < 50) & (pixels[:, :, 2] < 50))


class HelpOverlayTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        settings = QSettings(str(Path(temp.name) / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(settings)
        self.addCleanup(self.window.close)
        self.host = PluginHost(self.window, settings)
        self.window.set_plugin_host(self.host)
        self.window.show()
        self.window.activateWindow()
        self.window.canvas.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.window.canvas, Qt.Key.Key_F1)
        self.app.processEvents()
        self.overlay = self.window.help_overlay
        self.assertTrue(self.overlay.isVisible())

    def assert_manager_entry_visible(self):
        label = self.overlay._label
        scroll = self.overlay._scroll
        # Mark just the last part of the actual help instruction without changing its layout.
        original = label.text()
        self.assertIn("“插件…”", original)
        label.setText(original.replace("“插件…”", '<span style="color:#ff0000">“插件…”</span>'))
        self.app.processEvents()
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        self.app.processEvents()
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
        self.assertLessEqual(label.sizeHint().width(), scroll.viewport().width())
        all_ink = red_pixels(label)
        self.assertGreater(all_ink, 0)
        self.assertGreaterEqual(red_pixels(scroll.viewport()), all_ink * 0.95)
        label.setText(original)

    def test_open_help_reflows_and_end_of_plugin_instruction_is_painted(self):
        for width, height in ((1280, 860), (1024, 768), (900, 700), (800, 600), (640, 480), (1280, 860)):
            with self.subTest(width=width, height=height):
                self.window.resize(width, height)
                self.app.processEvents()
                self.assert_manager_entry_visible()
        self.assertEqual(self.overlay._scroll.verticalScrollBar().maximum(), 0)

    def test_larger_font_wheel_and_close_return_to_canvas(self):
        self.window.resize(800, 600)
        self.app.processEvents()
        font = QFont(self.window.font())
        font.setPointSize(16)
        self.overlay.setFont(font)
        self.app.processEvents()
        self.assert_manager_entry_visible()
        scroll = self.overlay._scroll
        bar = scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.setValue(0)
        point = QPoint(12, 12)
        wheel = QWheelEvent(QPointF(point), QPointF(scroll.viewport().mapToGlobal(point)),
                            QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, False)
        self.app.sendEvent(scroll.viewport(), wheel)
        self.assertGreater(bar.value(), 0)
        self.assertIs(self.app.focusWidget(), self.window.canvas)
        QTest.keyClick(self.window.canvas, Qt.Key.Key_Escape)
        self.assertFalse(self.overlay.isVisible())
        QTest.keyClick(self.window.canvas, Qt.Key.Key_F1)
        self.assertEqual(bar.value(), 0)
        QTest.keyClick(self.window.canvas, Qt.Key.Key_F1)
        self.assertFalse(self.overlay.isVisible())
        QTest.keyClick(self.window.canvas, Qt.Key.Key_F1)
        QTest.mouseClick(self.overlay._label, Qt.MouseButton.LeftButton, pos=point)
        self.assertFalse(self.overlay.isVisible())
        self.assertIs(self.app.focusWidget(), self.window.canvas)
