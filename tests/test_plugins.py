"""Plugin host: discovery, dependencies, loading, guarding, menu hooks, picking, overlays,
shortcuts, safe mode (experimental API)."""
import json
from pathlib import Path
import shutil
import tempfile
import sys
import textwrap
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for, wait_until
from astroview_lite import app as app_module
from astroview_lite import plugins as plugins_module
from astroview_lite.plugin_api import API_VERSION
from astroview_lite.plugins import MAX_FAILURES, SHORTCUTS_TEXT, PluginHost, discover
from astroview_lite.window import MainWindow

LOGGER = "astroview_lite.plugins"
application()
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QImage, QKeySequence, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

PRESS, MOVE, RELEASE = QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease


def mouse(widget, kind, point: QPointF) -> None:
    left = Qt.MouseButton.LeftButton
    button = Qt.MouseButton.NoButton if kind == MOVE else left
    buttons = Qt.MouseButton.NoButton if kind == RELEASE else left
    event = QMouseEvent(kind, QPointF(point), QPointF(widget.mapToGlobal(QPointF(point).toPoint())),
                        button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def click(widget, point: QPointF) -> None:
    mouse(widget, PRESS, point)
    mouse(widget, RELEASE, point)


def write_plugin(root: Path, folder: str, code: str = "def register(context):\n    pass\n",
                 **manifest) -> Path:
    path = root / folder
    path.mkdir(parents=True)
    data = {"id": folder, "name": folder, "version": "1", "api_version": API_VERSION, "module": folder}
    data.update(manifest)
    (path / "plugin.json").write_text(json.dumps(data), encoding="utf-8")
    (path / f"{data['module']}.py").write_text(textwrap.dedent(code), encoding="utf-8")
    return path


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_manifest_problems_are_reported_not_raised(self):
        write_plugin(self.root / "a", "good")
        write_plugin(self.root / "a", "old", api_version=API_VERSION + 1)
        write_plugin(self.root / "a", "noapi", api_version=None)
        write_plugin(self.root / "a", "Bad-Name")
        broken = self.root / "a" / "broken"
        broken.mkdir()
        (broken / "plugin.json").write_text("{not json", encoding="utf-8")
        (self.root / "a" / "no_manifest").mkdir()
        write_plugin(self.root / "b", "good")  # same id in a later folder
        status = {(p.folder.parent.name, p.folder.name): p.status
                  for p in discover([self.root / "a", self.root / "missing", self.root / "b"])}
        self.assertEqual(status, {
            ("a", "Bad-Name"): "invalid", ("a", "broken"): "invalid", ("a", "good"): "found",
            ("a", "noapi"): "invalid", ("a", "old"): "incompatible", ("b", "good"): "duplicate",
        })

    def test_environment_folders_come_first(self):
        with mock.patch.dict("os.environ", {plugins_module.ENV_DIRS: str(self.root)}):
            self.assertEqual(plugins_module.default_dirs()[0], self.root)

    def test_hud_manifest_declarations_and_validation(self):
        write_plugin(self.root / "p", "plain")
        write_plugin(self.root / "p", "bool_hud", hud=True)
        write_plugin(self.root / "p", "off_hud", hud=False)
        write_plugin(self.root / "p", "obj_hud", hud={"label": " 自定义 HUD ", "action": "toggle"})
        write_plugin(self.root / "p", "bad_hud_type", hud=123)
        write_plugin(self.root / "p", "bad_hud_label", hud={"label": 42})
        by_id = {p.id: p for p in discover([self.root / "p"])}
        self.assertIsNone(by_id["plain"].hud)
        self.assertIsNone(by_id["off_hud"].hud)
        self.assertEqual((by_id["bool_hud"].hud.label, by_id["bool_hud"].hud.action), ("", ""))
        self.assertEqual((by_id["obj_hud"].hud.label, by_id["obj_hud"].hud.action), ("自定义 HUD", "toggle"))
        self.assertEqual(by_id["bad_hud_type"].status, "invalid")
        self.assertEqual(by_id["bad_hud_label"].status, "invalid")


class HostTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(600, 400)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.plugins = self.dir / "plugins"

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open_image(self):
        image = QImage(4, 3, QImage.Format.Format_RGB32)
        image.fill(0xFF102030)
        path = self.dir / "img.png"
        image.save(str(path))
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def test_actions_join_menu_help_and_shortcuts(self):
        write_plugin(self.plugins, "hello", """
            calls = []
            def register(context):
                context.add_action("打招呼", lambda: calls.append(context.plugin_id), shortcut="Ctrl+Shift+J")
                context.add_action("抢快捷键", lambda: None, shortcut="S")
        """)
        with self.assertLogs(LOGGER, "WARNING") as logs:
            self.host.load([self.plugins])
        self.assertTrue(any("占用" in line for line in logs.output))
        info = self.host.get("hello")
        self.assertEqual(info.status, "loaded")
        hello, grabber = info.actions
        self.assertEqual([a.text() for a in self.window.plugin_actions], ["打招呼", "抢快捷键", SHORTCUTS_TEXT])
        self.assertEqual(hello.shortcut().toString(), "Ctrl+Shift+J")
        self.assertTrue(grabber.shortcut().isEmpty())  # S belongs to the stretch
        self.assertEqual(len(info.warnings), 1)
        menu = self.window.context_menu(QPoint(10, 10))
        self.assertIn("打招呼", [a.text() for a in menu.actions()])
        self.assertIn("插件", [title for title, _rows in self.window._help_sections()])
        hello.trigger()
        self.assertEqual(info.module_object.calls, ["hello"])

    def test_register_failure_leaves_no_actions(self):
        write_plugin(self.plugins, "crash", """
            def register(context):
                context.add_action("半途", lambda: None)
                raise RuntimeError("boom")
        """)
        write_plugin(self.plugins, "syntax", "def register(context) pass\n")
        write_plugin(self.plugins, "fine")
        with self.assertLogs(LOGGER, "ERROR") as logs:
            self.host.load([self.plugins])
        self.assertEqual(len(logs.records), 2)
        self.assertEqual([(p.id, p.status) for p in self.host.plugins],
                         [("crash", "failed"), ("fine", "loaded"), ("syntax", "failed")])
        self.assertIn("boom", self.host.get("crash").error)
        self.assertEqual(self.window.plugin_actions, [])
        self.assertNotIn("半途", [a.text() for a in self.window.actions()])

    def test_failing_callback_is_reported_then_switched_off(self):
        write_plugin(self.plugins, "flaky", """
            def register(context):
                context.add_action("会出错", lambda: 1 / 0)
        """)
        self.host.load([self.plugins])
        action = self.window.plugin_actions[0]
        with self.assertLogs(LOGGER, "ERROR") as logs:
            action.trigger()
            self.assertIn("出错", self.window.canvas.toast())
            for _ in range(MAX_FAILURES - 1):
                action.trigger()
        self.assertEqual(len(logs.records), MAX_FAILURES)
        info = self.host.get("flaky")
        self.assertEqual(info.status, "disabled")
        self.assertFalse(action.isEnabled())
        self.window.canvas.set_message("x")
        self.window.frameChanged.emit()  # a later refresh keeps it off
        self.assertFalse(action.isEnabled())

    def test_needs_image_follows_the_canvas(self):
        write_plugin(self.plugins, "needy", """
            def register(context):
                context.add_action("要图", lambda: None, needs_image=True)
                context.add_action("不要图", lambda: None)
        """)
        self.host.load([self.plugins])
        needy, plain = self.host.get("needy").actions
        self.assertFalse(needy.isEnabled())
        self.assertTrue(plain.isEnabled())
        self.open_image()
        self.assertTrue(needy.isEnabled())

    def test_settings_are_kept_per_plugin(self):
        write_plugin(self.plugins, "memo", """
            def register(context):
                context.set_setting("folder", "C:/x")
                context.add_action(context.setting("folder"), lambda: None)
        """)
        self.host.load([self.plugins])
        self.assertEqual(self.settings.value("plugins/memo/folder"), "C:/x")
        self.assertEqual(self.window.plugin_actions[0].text(), "C:/x")

    def test_no_shortcut_entry_without_plugin_actions(self):
        write_plugin(self.plugins, "quiet")
        self.host.load([self.plugins])
        self.assertEqual(self.window.plugin_actions, [])
        self.assertIsNone(self.host.shortcuts_action)


class DependencyTests(unittest.TestCase):
    """requires: load order, services, and what happens when a dependency is missing or fails."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.host = PluginHost(self.window, self.settings)
        self.plugins = self.dir / "plugins"

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def test_base_loads_first_and_provides_a_service(self):
        # "app" sorts before "zbase" but needs it.
        write_plugin(self.plugins, "app", """
            got = []
            def register(context):
                got.append(context.service("lib")["answer"])
        """, requires=["zbase"])
        write_plugin(self.plugins, "zbase", """
            def register(context):
                context.provide("lib", {"answer": 42})
        """)
        self.host.load([self.plugins])
        self.assertEqual(self.host.loaded(), ["app", "zbase"])
        self.assertEqual(self.host.get("app").module_object.got, [42])
        self.assertEqual(self.host.get("zbase").actions, [])

    def test_missing_failed_and_circular_dependencies(self):
        write_plugin(self.plugins, "lonely", requires=["absent"])
        write_plugin(self.plugins, "ping", requires=["pong"])
        write_plugin(self.plugins, "pong", requires=["ping"])
        write_plugin(self.plugins, "shaky", """
            def register(context):
                context.provide("lib", object())
                raise ImportError("no library")
        """)
        write_plugin(self.plugins, "user", """
            def register(context):
                context.service("lib")
        """, requires=["shaky"])
        write_plugin(self.plugins, "guesser", """
            def register(context):
                context.service("lib")
        """)
        write_plugin(self.plugins, "bad_requires", requires="shaky")
        with self.assertLogs(LOGGER, "WARNING"):
            self.host.load([self.plugins])
        status = {p.id: (p.status, p.error) for p in self.host.plugins}
        self.assertEqual(status["lonely"], ("failed", "缺少依赖插件 absent"))
        self.assertEqual(status["ping"][0], "failed")
        self.assertIn("循环依赖", status["ping"][1])
        self.assertEqual(status["pong"][0], "failed")
        self.assertEqual(status["shaky"][0], "failed")
        self.assertEqual(status["user"][0], "failed")
        self.assertIn("依赖插件 shaky 未能加载", status["user"][1])
        self.assertEqual(status["guesser"][0], "failed")  # no requires: nothing to rely on
        self.assertIn("LookupError", status["guesser"][1])
        self.assertEqual(status["bad_requires"][0], "invalid")
        self.assertEqual(self.host.services, {})  # the failed plugin's service was withdrawn

    def test_a_service_name_belongs_to_one_plugin(self):
        write_plugin(self.plugins, "first", """
            def register(context):
                context.provide("lib", 1)
                context.provide("lib", 2)  # its own: replaced
        """)
        write_plugin(self.plugins, "second", """
            def register(context):
                context.provide("lib", 3)
        """)
        with self.assertLogs(LOGGER, "ERROR"):
            self.host.load([self.plugins])
        self.assertEqual(self.host.service("lib"), 2)
        self.assertIn("已由插件 first 提供", self.host.get("second").error)


class ImageAccessTests(unittest.TestCase):
    """frame(), pick_point() and overlays, through the window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(600, 400)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.canvas = self.window.canvas
        write_plugin(self.dir / "plugins", "probe", """
            got = []
            frames = []
            def register(context):
                global ctx
                ctx = context
                context.add_action("看图", lambda: frames.append(context.frame()))
                context.add_action("取点", lambda: context.pick_point(lambda x, y: got.append((x, y)), "单击"))
        """)
        self.host.load([self.dir / "plugins"])
        self.probe = self.host.get("probe").module_object
        self.look, self.pick = self.host.get("probe").actions

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open(self, path):
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def open_fits(self, data, name="img.fits"):
        path = self.dir / name
        fits.PrimaryHDU(np.asarray(data)).writeto(path)
        self.open(path)
        return path

    def open_png(self, width=4, height=3):
        image = QImage(width, height, QImage.Format.Format_RGB32)
        image.fill(0xFF000000)
        path = self.dir / "img.png"
        image.save(str(path))
        self.open(path)
        return path

    def at(self, u, v):
        """Widget position of canvas image position (u, v)."""
        return self.canvas.image_to_widget(QPointF(u, v))

    def test_frame_is_a_read_only_view_in_file_row_order(self):
        data = np.arange(12, dtype=np.float32).reshape(3, 4)
        path = self.open_fits(data)
        self.look.trigger()
        frame = self.probe.frames[-1]
        self.assertEqual((frame.path, frame.kind, frame.width, frame.height, frame.hdu, frame.plane),
                         (path, "fits", 4, 3, 0, 0))
        np.testing.assert_array_equal(frame.data, data)
        with self.assertRaises(ValueError):
            frame.data[0, 0] = 99
        self.assertTrue(self.window.frame.data.flags.writeable)  # only the plugin's view is locked
        self.open_png()
        self.look.trigger()
        frame = self.probe.frames[-1]
        self.assertEqual((frame.kind, frame.data, frame.hdu), ("raster", None, None))

    def test_pick_reports_fits_pixel_coordinates_once(self):
        self.open_fits(np.arange(12, dtype=np.float32).reshape(3, 4))
        self.pick.trigger()
        self.assertTrue(self.probe.ctx.is_picking())
        self.assertEqual(self.canvas.pick_prompt(), "单击")
        click(self.canvas, self.at(1.3, 0.6))  # top row on screen = last FITS row
        self.assertEqual(len(self.probe.got), 1)
        x, y = self.probe.got[0]
        self.assertAlmostEqual(x, 0.8, places=6)
        self.assertAlmostEqual(y, 1.9, places=6)
        self.assertEqual(self.window.frame.data[round(y), round(x)], 9)
        self.assertFalse(self.probe.ctx.is_picking())
        self.assertFalse(self.canvas._click_timer.isActive())  # the click does not pin the read-out
        click(self.canvas, self.at(2.5, 1.5))  # a later click is an ordinary click
        self.assertEqual(len(self.probe.got), 1)

    def test_pick_on_ordinary_image_and_cancel(self):
        self.open_png()
        self.pick.trigger()
        self.probe.ctx.cancel_pick()
        self.assertFalse(self.canvas.is_picking())
        click(self.canvas, self.at(1.5, 1.5))
        self.assertEqual(self.probe.got, [])
        self.pick.trigger()
        self.canvas.cancel_pick()  # what Esc does
        self.assertFalse(self.probe.ctx.is_picking())
        self.pick.trigger()
        click(self.canvas, self.at(3.9, 0.2))
        self.assertEqual(len(self.probe.got), 1)
        self.assertAlmostEqual(self.probe.got[0][0], 3.4, places=6)
        self.assertAlmostEqual(self.probe.got[0][1], -0.3, places=6)

    def test_overlay_follows_the_image(self):
        self.open_fits(np.zeros((30, 40), np.float32))
        overlay = self.probe.ctx.overlay()
        overlay.add_circle(10, 5, 4)
        circle, = self.canvas.overlay("probe")
        self.assertEqual((circle.x, circle.y, circle.radius), (10.5, 24.5, 4.0))
        self.assertEqual(circle.color.name(), "#33dd55")
        # Drawn there: a green pixel on the circle, none at its centre.
        image = self.canvas.grab().toImage()
        scale = self.canvas.zoom() / self.canvas.devicePixelRatioF()
        centre = self.at(10.5, 24.5)

        def green_near(px, py):
            for dx in range(-2, 3):
                for dy in range(-2, 3):
                    c = image.pixelColor(round(px) + dx, round(py) + dy)
                    if c.green() > 150 and c.red() < 120:
                        return True
            return False

        self.assertTrue(green_near(centre.x() + 4 * scale, centre.y()))
        self.assertFalse(green_near(centre.x(), centre.y()))
        # Kept while the display settings change; hidden while another image is shown.
        self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("sqrt"))
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(overlay.count(), 1)
        self.assertEqual(len(self.canvas.overlay("probe")), 1)
        png = self.open_png()
        self.assertEqual(overlay.count(), 0)
        self.assertEqual(self.canvas.overlay("probe"), [])
        overlay.add_circle(1, 2, 1)
        on_png, = self.canvas.overlay("probe")
        self.assertEqual((on_png.x, on_png.y), (1.5, 2.5))
        # Back to the FITS image: its circle returns, the PNG's is not shown.
        self.open(self.dir / "img.fits")
        self.assertEqual(self.canvas.overlay("probe"), [circle])
        self.assertEqual(overlay.count(), 1)
        overlay.clear()  # only the image shown
        self.assertEqual((self.canvas.overlay("probe"), overlay.count()), ([], 0))
        self.open(png)  # revisit the same file, without saving another version of it
        self.assertEqual(self.canvas.overlay("probe"), [on_png])
        self.open(self.dir / "img.fits")
        self.assertEqual(self.canvas.overlay("probe"), [])

    def test_overlay_belongs_to_hdu_and_plane(self):
        cube = np.zeros((3, 20, 30), np.float32)
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(np.zeros((10, 12), np.float32)), fits.ImageHDU(cube)]).writeto(path)
        self.open(path)
        overlay = self.probe.ctx.overlay()
        overlay.add_circle(2, 3, 2)  # primary HDU
        self.change(lambda: self.window._choose_hdu(1))
        self.assertEqual(self.canvas.overlay("probe"), [])
        overlay.add_circle(5, 6, 2)  # first plane of the cube
        first_plane = self.canvas.overlay("probe")
        self.change(lambda: self.window.plane_spin.setValue(2))
        self.assertEqual(self.canvas.overlay("probe"), [])
        self.change(lambda: self.window.plane_spin.setValue(1))
        self.assertEqual(self.canvas.overlay("probe"), first_plane)
        self.change(lambda: self.window._choose_hdu(0))
        circle, = self.canvas.overlay("probe")
        self.assertEqual((circle.x, circle.y), (2.5, 10 - 3 - 0.5))

    def test_failed_registration_leaves_no_circles(self):
        self.open_fits(np.zeros((10, 12), np.float32))
        write_plugin(self.dir / "more", "drawer", """
            def register(context):
                context.overlay().add_circle(3, 3, 2)
                raise RuntimeError("注册失败")
        """)
        with self.assertLogs(LOGGER, "ERROR"):
            self.host.load([self.dir / "more"])
        self.assertEqual(self.host.get("drawer").status, "failed")
        self.assertEqual(self.canvas.overlay("drawer"), [])
        self.assertFalse(any("drawer" in layers for layers in self.host._overlays.values()))

    def change(self, step):
        step()
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def test_overlay_needs_an_image(self):
        with self.assertRaises(RuntimeError):
            self.probe.ctx.overlay().add_circle(1, 1, 1)
        with self.assertRaises(RuntimeError):
            self.probe.ctx.overlay().add_cross(1, 1)
        with self.assertRaises(RuntimeError):
            self.probe.ctx.overlay().add_line([(0, 0), (1, 1)])

    def test_crosses_lines_and_dashed_circles(self):
        from astroview_lite.canvas import OverlayCircle, OverlayCross, OverlayLine
        self.open_fits(np.zeros((30, 40), np.float32))
        overlay = self.probe.ctx.overlay()
        overlay.add_circle(10, 5, 4, "#ff0000", 1.5, dashed=True)
        overlay.add_cross(3, 4, 6, "#00ff00", 2)
        overlay.add_line([(0, 0), (39, 29), (20, 10)], dashed=True)
        circle, cross, line = self.canvas.overlay("probe")
        self.assertEqual(circle, OverlayCircle(10.5, 24.5, 4.0, circle.color, 1.5, True))
        self.assertEqual(circle.color.name(), "#ff0000")
        self.assertEqual((type(cross), cross.x, cross.y, cross.size, cross.width), (OverlayCross, 3.5, 25.5, 6.0, 2.0))
        self.assertIsInstance(line, OverlayLine)
        self.assertEqual(line.points, ((0.5, 29.5), (39.5, 0.5), (20.5, 19.5)))  # FITS row 0 at the bottom
        self.assertTrue(line.dashed)
        self.assertEqual(overlay.count(), 3)
        image = self.canvas.grab().toImage()  # all three paint
        centre = self.at(3.5, 25.5)
        arm = self.at(3.5, 25.5) + QPointF(4, 0)
        self.assertGreater(image.pixelColor(round(arm.x()), round(arm.y())).green(), 150)
        self.assertLess(image.pixelColor(round(centre.x()) + 1, round(centre.y()) + 3).green(), 150)
        with self.assertRaises(ValueError):
            overlay.add_line([(1, 1)])
        with self.assertRaises(TypeError):
            overlay.add_line([(1, 1), (2, 2, 2)])
        self.assertEqual(overlay.count(), 3)
        self.open_png()  # shapes stay with their frame, as circles do
        self.assertEqual(self.canvas.overlay("probe"), [])
        self.open(self.dir / "img.fits")
        self.assertEqual(self.canvas.overlay("probe"), [circle, cross, line])

    def test_text_labels(self):
        from astroview_lite.canvas import OverlayText
        with self.assertRaises(RuntimeError):
            self.probe.ctx.overlay().add_text(1, 1, "T1")
        self.open_fits(np.zeros((30, 40), np.float32))
        overlay = self.probe.ctx.overlay()
        overlay.add_text(10, 5, "T1\nlong", "#00ff00", size=14, offset=(4, 0))
        overlay.add_text(3, 4, "B")
        first, second = self.canvas.overlay("probe")
        self.assertEqual(first, OverlayText(10.5, 24.5, "T1 long", first.color, 14.0, 4.0, 0.0))
        self.assertEqual(first.color.name(), "#00ff00")
        self.assertEqual((second.text, second.size, second.dx, second.dy), ("B", 0.0, 6.0, -6.0))
        for bad, error in (("", ValueError), (" \n", ValueError)):
            with self.assertRaises(error):
                overlay.add_text(1, 1, bad)
        with self.assertRaises(TypeError):
            overlay.add_text(1, 1, "x", offset=(1, 2, 3))
        self.assertEqual(overlay.count(), 2)
        self.canvas.set_overlay("probe", [first])
        image = self.canvas.grab().toImage()
        anchor = self.at(10.5, 24.5)
        greens = [image.pixelColor(round(anchor.x()) + dx, round(anchor.y()) + dy)
                  for dx in range(4, 40) for dy in range(-8, 9)]
        self.assertTrue(any(c.green() > 200 and c.red() < 80 for c in greens))  # the text, in its colour
        self.assertTrue(any(c.green() < 30 and c.red() < 30 for c in greens))  # and its outline
        left = [image.pixelColor(round(anchor.x()) - dx, round(anchor.y())) for dx in range(3, 12)]
        self.assertFalse(any(c.green() > 200 for c in left))  # nothing before the offset

    def test_open_window_starts_another_viewer_with_the_image(self):
        import subprocess
        from unittest import mock
        from astroview_lite import plugins as plugins_module
        path = self.open_fits(np.zeros((4, 5), np.float32))
        started = []
        self.host.launcher = lambda program, arguments: started.append((program, arguments)) or True
        self.assertTrue(self.probe.ctx.open_window(path))
        (program, arguments), = started
        self.assertEqual(arguments[-2:], ["--new-window", str(path)])
        # A source run: the same Python runs the package from this checkout and hands it the arguments.
        self.assertEqual(Path(program).parent, Path(sys.executable).parent)
        script = arguments[0:2]
        self.assertEqual(script[0], "-c")
        probe = subprocess.run([sys.executable, "-c", script[1].replace("sys.exit(main())", "print(main.__module__)")],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(probe.stdout.strip(), "astroview_lite.app", probe.stderr)
        # The portable build runs its executable again.
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", r"C:\app\AstroViewLite.exe"):
            self.assertEqual(plugins_module.launch_command(path),
                             (r"C:\app\AstroViewLite.exe", ["--new-window", str(path)]))
        self.assertFalse(self.probe.ctx.open_window(self.dir / "missing.fits"))
        self.host.launcher = lambda program, arguments: False
        self.assertFalse(self.probe.ctx.open_window(path))
        self.assertEqual(len(started), 1)

    def test_file_list_and_showing_a_file(self):
        folder = self.dir / "seq"
        folder.mkdir()
        paths = []
        for i in (10, 2, 1):
            path = folder / f"f{i}.fits"
            fits.PrimaryHDU(np.full((4, 5), i, np.float32)).writeto(path)
            paths.append(path)
        ctx = self.probe.ctx
        self.assertEqual((ctx.files().paths, ctx.files().index, ctx.files().current), ((), -1, None))
        self.open(folder)
        files = ctx.files()
        self.assertEqual(files.paths, (folder / "f1.fits", folder / "f2.fits", folder / "f10.fits"))
        self.assertEqual((files.index, files.current), (0, folder / "f1.fits"))
        self.assertTrue(ctx.show_file(folder / "f10.fits"))
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, folder / "f10.fits")
        self.assertEqual(ctx.files().index, 2)
        self.assertFalse(ctx.show_file(self.dir / "elsewhere.fits"))
        self.window.step(-1)  # ←/→ carry on from the file shown
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(ctx.files().current, folder / "f2.fits")


class ShortcutTests(unittest.TestCase):
    """Default shortcuts, the user's changes and the “插件快捷键…” dialog."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.windows = []
        write_plugin(self.dir / "plugins", "keys", """
            def register(context):
                context.add_action("甲", lambda: None, shortcut="Ctrl+Shift+J", name="a")
                context.add_action("乙", lambda: None, shortcut="Ctrl+Shift+K", name="b")
        """)
        self.host, self.a, self.b = self.start()

    def tearDown(self):
        for window in self.windows:
            window.close()
        self._tmp.cleanup()

    def start(self):
        window = MainWindow(self.settings)
        self.windows.append(window)
        host = PluginHost(window, self.settings)
        host.load([self.dir / "plugins"])
        return (host, *host.get("keys").actions)

    @staticmethod
    def key(action):
        return action.shortcut().toString()

    def test_change_is_remembered_and_reset(self):
        self.assertEqual(self.host.set_shortcut(self.a, "Ctrl+Alt+M"), "")
        self.assertEqual(self.key(self.a), "Ctrl+Alt+M")
        self.assertEqual(self.settings.value("plugins/keys/shortcuts/a"), "Ctrl+Alt+M")
        self.assertEqual(self.host.set_shortcut(self.b, ""), "")  # no shortcut at all
        _host, a, b = self.start()  # next start
        self.assertEqual((self.key(a), self.key(b)), ("Ctrl+Alt+M", ""))
        self.assertEqual(self.host.reset_shortcut(self.a), "")
        self.assertEqual(self.key(self.a), "Ctrl+Shift+J")
        self.assertIsNone(self.settings.value("plugins/keys/shortcuts/a"))

    def test_taken_keys_are_refused(self):
        error = self.host.set_shortcut(self.a, "S")  # the stretch
        self.assertIn("占用", error)
        self.assertEqual(self.key(self.a), "Ctrl+Shift+J")
        self.assertIn("“乙”", self.host.set_shortcut(self.a, "Ctrl+Shift+K"))
        self.assertIsNone(self.settings.value("plugins/keys/shortcuts/a"))
        # A remembered key that is taken by now is dropped with a warning.
        self.settings.setValue("plugins/keys/shortcuts/a", "S")
        with self.assertLogs(LOGGER, "WARNING"):
            _host, a, _b = self.start()
        self.assertEqual(self.key(a), "")

    def test_dialog_swaps_and_rolls_back(self):
        from astroview_lite.plugin_dialogs import ShortcutDialog
        dialog = ShortcutDialog(self.host, self.host.window)
        (_, edit_a), (_, edit_b) = dialog.rows[:2]
        edit_a.setKeySequence(QKeySequence("Ctrl+Shift+K"))
        edit_b.setKeySequence(QKeySequence("Ctrl+Shift+J"))
        self.assertEqual(dialog.apply(), "")
        self.assertEqual((self.key(self.a), self.key(self.b)), ("Ctrl+Shift+K", "Ctrl+Shift+J"))
        self.assertEqual(self.settings.value("plugins/keys/shortcuts/b"), "Ctrl+Shift+J")
        dialog = ShortcutDialog(self.host, self.host.window)
        (_, edit_a), (_, edit_b) = dialog.rows[:2]
        edit_a.setKeySequence(QKeySequence("F9"))
        edit_b.setKeySequence(QKeySequence("F9"))
        self.assertIn("同时用于", dialog.apply())
        edit_a.setKeySequence(QKeySequence("F9"))
        edit_b.setKeySequence(QKeySequence("S"))
        self.assertIn("占用", dialog.apply())
        # Nothing changed, not even half of it.
        self.assertEqual((self.key(self.a), self.key(self.b)), ("Ctrl+Shift+K", "Ctrl+Shift+J"))
        self.assertEqual(self.settings.value("plugins/keys/shortcuts/a"), "Ctrl+Shift+K")
        dialog.close()

    def test_dialog_lists_every_plugin_action(self):
        from astroview_lite.plugin_dialogs import ShortcutDialog
        self.assertEqual(self.host.shortcuts_action.text(), SHORTCUTS_TEXT)
        self.assertIn(self.host.shortcuts_action, self.host.window.plugin_actions)
        dialog = ShortcutDialog(self.host, self.host.window)
        self.assertEqual([action for action, _edit in dialog.rows], [self.a, self.b])
        dialog.close()


class CanvasPickTests(unittest.TestCase):
    """ImageCanvas pick mode on its own."""

    def setUp(self):
        from astroview_lite.canvas import ImageCanvas
        self.canvas = ImageCanvas()
        self.canvas.resize(300, 300)
        self.canvas.show()
        image = QImage(30, 20, QImage.Format.Format_RGB32)
        image.fill(0xFF000000)
        self.canvas.set_levels([image])  # 10 logical pixels per image pixel, 50 px bands above and below
        self.picked, self.clicked, self.cancelled = [], [], []
        self.canvas.picked.connect(self.picked.append)
        self.canvas.clicked.connect(self.clicked.append)
        self.canvas.pickCancelled.connect(lambda: self.cancelled.append(True))

    def tearDown(self):
        self.canvas.close()

    def test_one_click_is_picked(self):
        self.canvas.begin_pick("单击目标")
        click(self.canvas, QPointF(55, 125))
        self.assertEqual(len(self.picked), 1)
        self.assertAlmostEqual(self.picked[0].x(), 5.5)
        self.assertAlmostEqual(self.picked[0].y(), 7.5)
        self.assertFalse(self.canvas.is_picking())
        self.assertEqual(self.cancelled, [])
        self.assertFalse(self.canvas._click_timer.isActive())  # no ordinary click follows
        self.assertEqual(self.clicked, [])

    def test_double_click_after_pick_keeps_the_zoom(self):
        self.canvas.begin_pick("单击目标")
        point = QPointF(55, 125)
        click(self.canvas, point)
        event = QMouseEvent(QEvent.Type.MouseButtonDblClick, point,
                            QPointF(self.canvas.mapToGlobal(point.toPoint())), Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.canvas, event)
        mouse(self.canvas, RELEASE, point)
        self.assertTrue(self.canvas.is_fit())
        self.assertEqual(len(self.picked), 1)

    def test_drag_and_clicks_beside_the_image_keep_waiting(self):
        self.canvas.begin_pick("单击目标")
        mouse(self.canvas, PRESS, QPointF(100, 150))
        mouse(self.canvas, MOVE, QPointF(130, 150))
        mouse(self.canvas, RELEASE, QPointF(130, 150))
        click(self.canvas, QPointF(150, 20))  # in the band above the image
        self.assertEqual(self.picked, [])
        self.assertTrue(self.canvas.is_picking())

    def test_cancel(self):
        self.canvas.begin_pick("一")
        self.canvas.begin_pick("二")  # replaces the first wait
        self.assertEqual((self.cancelled, self.canvas.pick_prompt()), ([True], "二"))
        self.assertTrue(self.canvas.cancel_pick())
        self.assertFalse(self.canvas.cancel_pick())
        self.canvas.begin_pick("三")
        self.canvas.set_message("没有图像")
        self.assertFalse(self.canvas.is_picking())
        self.assertEqual(len(self.cancelled), 3)


class StartupTests(unittest.TestCase):
    """main(): --safe-mode opens its own window and loads no plugins."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.windows = []
        windows = self.windows

        class Recorded(MainWindow):
            def __init__(self, settings=None):
                super().__init__(settings)
                windows.append(self)

        settings = QSettings(str(self.dir / "s.ini"), QSettings.Format.IniFormat)
        fake_app = mock.Mock(exec=mock.Mock(return_value=0))
        self.patches = [
            mock.patch("astroview_lite.window.MainWindow", Recorded),
            mock.patch.object(app_module, "create_application", return_value=fake_app),
            mock.patch.object(app_module, "portable_settings", return_value=settings),
            mock.patch("astroview_lite.instance.claim_or_forward", return_value=(False, None)),
            mock.patch("astroview_lite.plugins.start_plugins"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        for window in self.windows:
            window.close()
        self._tmp.cleanup()

    def test_safe_mode_skips_hand_over_and_plugins(self):
        from astroview_lite import instance, plugins
        self.assertEqual(app_module.main(["--safe-mode"]), 0)
        instance.claim_or_forward.assert_not_called()
        plugins.start_plugins.assert_not_called()
        self.assertEqual(len(self.windows), 1)

    def test_normal_start_hands_over_then_loads_plugins(self):
        from astroview_lite import instance, plugins
        self.assertEqual(app_module.main([]), 0)
        instance.claim_or_forward.assert_called_once()
        plugins.start_plugins.assert_called_once()


class CanvasImageTests(unittest.TestCase):
    """ImageCanvas.displayed_image(): what is on screen, owning its pixels."""

    def setUp(self):
        from astroview_lite.canvas import ImageCanvas
        from astroview_lite.display import build_pyramid
        self.canvas = ImageCanvas()
        self.canvas.resize(300, 200)
        self.build_pyramid = build_pyramid

    def tearDown(self):
        self.canvas.close()

    def indexed(self, pixels):
        height, width = pixels.shape
        image = QImage(pixels.data, width, height, width, QImage.Format.Format_Grayscale8).copy()
        levels = self.build_pyramid(image)
        for level in levels:
            level.reinterpretAsFormat(QImage.Format.Format_Indexed8)
            level.setColorTable([0xFF000000 | i * 0x010101 for i in range(256)])
        return levels

    @staticmethod
    def gray(image):
        rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine())
        return rows[:, :image.width()].copy()

    def test_nothing_shown(self):
        self.assertIsNone(self.canvas.displayed_image())

    def test_grey_table_is_applied_at_full_resolution(self):
        from astroview_lite.stretch import color_table
        pixels = np.random.default_rng(1).integers(0, 256, (517, 1031), dtype=np.uint8)  # odd sizes, padded rows
        levels = self.indexed(pixels)
        self.canvas.set_levels(levels)
        self.canvas.set_color_table(color_table(2.0, 0.4))
        image = self.canvas.displayed_image()
        self.assertEqual(image.format(), QImage.Format.Format_Grayscale8)
        self.assertEqual((image.width(), image.height()), (1031, 517))
        table = np.array([c & 0xFF for c in color_table(2.0, 0.4)], np.uint8)
        np.testing.assert_array_equal(self.gray(image), table[pixels])
        # The copy is independent of the canvas' levels.
        levels[0].fill(0)
        np.testing.assert_array_equal(self.gray(image), table[pixels])

    def test_coloured_table_gives_rgb(self):
        pixels = np.array([[0, 255]], dtype=np.uint8)
        self.canvas.set_levels(self.indexed(pixels))
        self.canvas.set_color_table([0xFF000000 | (i << 16) for i in range(256)])  # red ramp
        image = self.canvas.displayed_image()
        self.assertEqual(image.format(), QImage.Format.Format_RGB32)
        self.assertEqual([image.pixel(0, 0), image.pixel(1, 0)], [0xFF000000, 0xFFFF0000])

    def test_ordinary_image_keeps_alpha(self):
        image = QImage(2, 1, QImage.Format.Format_ARGB32)
        image.setPixel(0, 0, 0x80FF0000)
        image.setPixel(1, 0, 0xFF00FF00)
        level = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        self.canvas.set_levels([level])
        shown = self.canvas.displayed_image()
        self.assertEqual(shown.format(), QImage.Format.Format_ARGB32)
        self.assertEqual(shown.pixel(1, 0), 0xFF00FF00)
        self.assertEqual(shown.pixel(0, 0) >> 24, 0x80)


# A plugin that uses nothing but the HUD and the frame callback (experimental extension of API 1).
HUD_PROBE = """
    calls = []
    frames = []
    def register(context):
        global ctx, hud
        ctx = context
        hud = context.hud()
        hud.set_title("探针")
        hud.set_rows([("帧", "无"), ("", ""), ("X", "1.000")])
        hud.on_click(lambda: calls.append("click"))
        context.on_frame_changed(on_frame)
        context.add_action("取点", lambda: context.pick_point(lambda x, y: calls.append(("pick", x, y)), "单击"))
    def on_frame():
        frame = ctx.frame()
        frames.append(None if frame is None else (frame.path.name, frame.hdu, frame.plane))
        hud.set_rows([("帧", "无" if frame is None else frame.path.name)])
"""


class HudTests(unittest.TestCase):
    """context.hud() and context.on_frame_changed() through the window (experimental)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(700, 500)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.canvas = self.window.canvas
        self.plugins = self.dir / "plugins"
        write_plugin(self.plugins, "hudprobe", HUD_PROBE)

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def load(self):
        self.host.load([self.plugins])

    def change(self, step):
        step()
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def fits_file(self, name, data):
        path = self.dir / name
        fits.PrimaryHDU(np.asarray(data, dtype=np.float32)).writeto(path)
        return path

    def hud_centre(self, key="hudprobe") -> QPointF:
        return dict(self.canvas.hud_rects())[key].center()

    def test_minimal_plugin_shows_a_panel_and_follows_frames(self):
        self.load()
        probe = self.host.get("hudprobe").module_object
        self.assertFalse(probe.hud.is_visible())
        self.assertIsNone(self.canvas.hud("hudprobe"))  # hidden until asked
        probe.hud.set_visible(True)
        self.assertTrue(probe.hud.is_visible())
        panel = self.canvas.hud("hudprobe")
        self.assertEqual((panel.title, panel.rows, panel.clickable),
                         ("探针", (("帧", "无"), ("", ""), ("X", "1.000")), True))
        with self.assertRaises(TypeError):
            probe.hud.set_rows([("only one",)])
        cube = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(np.zeros((6, 8), np.float32)), fits.ImageHDU(cube)]).writeto(path)
        self.change(lambda: self.window.open_paths([path]))
        self.assertEqual(probe.frames, [("cube.fits", 0, 0)])
        self.assertEqual(self.canvas.hud("hudprobe").rows, (("帧", "cube.fits"),))
        self.assertEqual(len(self.canvas.hud_rects()), 1)
        # Display settings: no call, the panel stays.
        self.change(lambda: self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("sqrt")))
        self.change(lambda: self.window.act_invert.trigger())
        self.window.set_adjust(2.0, 0.4)
        self.assertEqual(len(probe.frames), 1)
        self.change(lambda: self.window._choose_hdu(1))
        self.change(lambda: self.window.plane_spin.setValue(3))
        self.assertEqual(probe.frames[1:], [("cube.fits", 1, 0), ("cube.fits", 1, 2)])
        png = self.dir / "img.png"
        image = QImage(4, 3, QImage.Format.Format_RGB32)
        image.fill(0xFF000000)
        image.save(str(png))
        self.change(lambda: self.window.open_paths([png]))
        self.assertEqual(probe.frames[-1], ("img.png", None, 0))
        self.assertEqual(len(probe.frames), 4)
        self.assertIsNotNone(self.canvas.hud("hudprobe"))  # not cleared with the image
        probe.hud.set_visible(False)
        self.assertIsNone(self.canvas.hud("hudprobe"))

    def test_click_on_panel_calls_back_only(self):
        self.load()
        probe = self.host.get("hudprobe").module_object
        probe.hud.set_visible(True)
        self.change(lambda: self.window.open_paths([self.fits_file("a.fits", np.ones((300, 400)))]))
        self.canvas.zoom_to(2)
        wait_until(lambda: False, 300)  # let the window finish laying out
        view = self.canvas.visible_image_rect()
        click(self.canvas, self.hud_centre())
        self.assertEqual(probe.calls, ["click"])
        self.assertFalse(wait_for(self.canvas.clicked, QApplication.doubleClickInterval() + 200))
        self.assertIsNone(self.window._pin)  # the read-out is not pinned
        self.assertEqual(self.canvas.visible_image_rect(), view)  # and nothing moved
        pick, = self.host.get("hudprobe").actions
        pick.trigger()
        click(self.canvas, self.hud_centre())
        self.assertTrue(probe.ctx.is_picking())  # still waiting for the image
        self.assertEqual(probe.calls, ["click", "click"])
        click(self.canvas, QPointF(40, 300))
        self.assertEqual(probe.calls[-1][0], "pick")
        probe.hud.on_click(None)
        self.assertFalse(self.canvas.hud("hudprobe").clickable)
        click(self.canvas, self.hud_centre())
        self.assertEqual(len(probe.calls), 3)

    def test_exported_png_is_the_same_with_and_without_panel(self):
        examples = Path(__file__).resolve().parents[1] / "plugin-examples" / "png_export"
        if not examples.is_dir():
            self.skipTest("png_export example not present")
        shutil.copytree(examples, self.plugins / "png_export")
        self.load()
        out = self.dir / "out.png"
        self.host.save_dialog = lambda caption, suggested, file_filter: str(out)
        probe = self.host.get("hudprobe").module_object
        export = next(a for a in self.host.get("png_export").actions)
        plugin = self.host.get("png_export").module_object
        rng = np.random.default_rng(1)
        self.change(lambda: self.window.open_paths([self.fits_file("s.fits", rng.normal(100, 5, (80, 120)))]))
        shots, files = [], []
        for visible in (True, False):
            probe.hud.set_visible(visible)
            shots.append(self.canvas.grab().toImage())
            with mock.patch.object(plugin, "choose_options", return_value=plugin.Options()):
                export.trigger()
            files.append(QImage(str(out)))
            out.unlink()
        self.assertNotEqual(shots[0], shots[1])  # the panel is on screen...
        self.assertEqual((files[0].width(), files[0].height()), (self.window.frame.width, self.window.frame.height))
        self.assertEqual(files[0].convertToFormat(QImage.Format.Format_ARGB32),
                         files[1].convertToFormat(QImage.Format.Format_ARGB32))  # ...but not in the file

    def test_callback_errors_count_and_switching_off_removes_the_panel(self):
        write_plugin(self.plugins, "hudbad", """
            def register(context):
                global hud
                hud = context.hud()
                hud.set_rows([("a", "1")])
                hud.set_visible(True)
                hud.on_click(boom)
                context.on_frame_changed(boom)
            def boom():
                raise RuntimeError("坏了")
        """)
        write_plugin(self.plugins, "hudfail", """
            def register(context):
                context.hud().set_rows([("b", "2")])
                context.hud().set_visible(True)
                context.on_frame_changed(lambda: None)
                context.on_files_changed(lambda: None)
                raise RuntimeError("注册失败")
        """)
        with self.assertLogs(LOGGER, "ERROR"):
            self.load()
        self.assertEqual(self.host.get("hudfail").status, "failed")
        self.assertIsNone(self.canvas.hud("hudfail"))
        self.assertIsNone(self.host.hud_state("hudfail"))
        self.assertFalse(any(info.id == "hudfail" for info, _cb in self.host._frame_callbacks))
        self.assertFalse(any(info.id == "hudfail" for info, _cb in self.host._files_callbacks))
        bad = self.host.get("hudbad")
        with self.assertLogs(LOGGER, "ERROR"):
            self.change(lambda: self.window.open_paths([self.fits_file("a.fits", np.ones((30, 40)))]))
        self.assertEqual(bad.failures, 1)
        self.assertIn("出错", self.canvas.toast())
        self.assertIsNotNone(self.canvas.hud("hudbad"))
        with self.assertLogs(LOGGER, "ERROR"):
            for _ in range(MAX_FAILURES - 1):
                click(self.canvas, self.hud_centre("hudbad"))
        self.assertEqual((bad.failures, bad.status), (MAX_FAILURES, "disabled"))
        self.assertIsNone(self.canvas.hud("hudbad"))
        self.assertEqual(self.canvas.hud_rects(), [])
        self.change(lambda: self.window.open_paths([self.fits_file("b.fits", np.ones((30, 40)))]))
        self.assertEqual(bad.failures, MAX_FAILURES)  # no more calls once switched off


class HudManagementHostTests(unittest.TestCase):
    """Host hooks for HUD declarations, submenus, context-menu folding and collapse (0.3.1)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(700, 500)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.window.set_plugin_host(self.host)
        self.plugins = self.dir / "plugins"

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open_fits(self):
        path = self.dir / "img.fits"
        fits.PrimaryHDU(np.ones((40, 50), np.float32)).writeto(path)
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def test_submenu_folding_shortcuts_help_and_collapse(self):
        write_plugin(self.plugins, "alpha_hud", """
            hits = []
            def register(context):
                hud = context.hud()
                hud.set_title("甲面板")
                hud.set_rows([("项", "1")])
                hud.set_visible(True)
                def toggle():
                    visible = not hud.is_visible()
                    hud.set_visible(visible)
                    act.setChecked(visible)
                    hits.append(visible)
                act = context.add_action("甲 HUD", toggle, shortcut="Ctrl+Shift+Y", name="toggle")
                act.setCheckable(True)
                act.setChecked(True)
                context.add_action("甲设置…", lambda: None, name="settings")
        """, name="甲 HUD 插件", hud={"label": "甲 HUD", "action": "toggle"})
        write_plugin(self.plugins, "plain_hud", """
            def register(context):
                hud = context.hud()
                hud.set_title("极简面板")
                hud.set_rows([("值", "ok")])
                hud.set_visible(False)
        """, name="极简 HUD", hud=True)
        write_plugin(self.plugins, "non_hud", """
            def register(context):
                context.hud().set_rows([("无声明", "1")])
                context.hud().set_visible(True)
        """)
        write_plugin(self.plugins, "organizer", """
            events = []
            def register(context):
                global ctx, sub, hidden_act
                ctx = context
                sub = context.add_menu("收纳菜单", tip="测试子菜单")
                hidden_act = context.add_action("隐藏快捷项", lambda: events.append("hidden"),
                                                shortcut="Ctrl+Shift+U", name="hidden", in_context_menu=False)
                context.on_plugins_changed(lambda: events.append("changed"))
        """)
        self.host.load([self.plugins])
        self.open_fits()

        org = self.host.get("organizer").module_object
        self.assertIn("changed", org.events)
        entries = org.ctx.hud_plugins()
        self.assertEqual([e.plugin_id for e in entries], ["alpha_hud", "plain_hud"])
        self.assertEqual([e.label for e in entries], ["甲 HUD", "极简面板"])
        self.assertIsNotNone(entries[0].toggle_action)
        self.assertIsNone(entries[1].toggle_action)

        # Fold alpha_hud's toggle action out of top-level context menu.
        org.ctx.set_action_in_context_menu(entries[0].toggle_action, False)
        top_texts = [a.text() for a in self.window.context_menu(QPoint(10, 10)).actions() if not a.isSeparator()]
        self.assertIn("收纳菜单", top_texts)
        self.assertIn("甲设置…", top_texts)
        self.assertNotIn("甲 HUD", top_texts)
        self.assertNotIn("隐藏快捷项", top_texts)

        # Submenu is excluded from ShortcutDialog and F1 help, while folded and hidden actions stay listed.
        from astroview_lite.plugin_dialogs import ShortcutDialog
        dialog = ShortcutDialog(self.host, self.window)
        shortcut_texts = [a.text() for a, _ in dialog.rows]
        dialog.close()
        self.assertNotIn("收纳菜单", shortcut_texts)
        self.assertIn("甲 HUD", shortcut_texts)
        self.assertIn("隐藏快捷项", shortcut_texts)

        help_plugin_rows = dict(self.window._help_sections())["插件"]
        help_labels = [label for label, _key in help_plugin_rows]
        self.assertNotIn("收纳菜单", help_labels)
        self.assertIn("甲 HUD", help_labels)
        self.assertIn("隐藏快捷项", help_labels)

        # Direct HUD visibility toggle works only for declared HUD plugins.
        self.assertTrue(org.ctx.set_hud_visible("plain_hud", True))
        self.assertFalse(org.ctx.set_hud_visible("non_hud", False))
        self.assertIsNotNone(self.window.canvas.hud("plain_hud"))

        # Collapse hides all canvas HUD panels without altering each plugin's visible state.
        self.assertTrue(self.window.canvas.hud("alpha_hud") is not None)
        org.ctx.set_huds_collapsed(True)
        self.assertTrue(org.ctx.huds_collapsed())
        self.assertIsNone(self.window.canvas.hud("alpha_hud"))
        self.assertIsNone(self.window.canvas.hud("plain_hud"))
        self.assertIsNone(self.window.canvas.hud("non_hud"))
        self.assertTrue(self.host.hud_state("alpha_hud").visible)
        org.ctx.set_huds_collapsed(False)
        self.assertIsNotNone(self.window.canvas.hud("alpha_hud"))
        self.assertIsNotNone(self.window.canvas.hud("plain_hud"))

    def test_disabling_organizer_restores_folded_actions_and_collapsed_huds(self):
        write_plugin(self.plugins, "a_hud", """
            def register(context):
                hud = context.hud()
                hud.set_rows([("x", "1")])
                hud.set_visible(True)
                act = context.add_action("A HUD", lambda: None, name="hud")
                act.setCheckable(True)
        """, hud={"action": "hud"})
        write_plugin(self.plugins, "bad_org", """
            def register(context):
                menu = context.add_menu("坏收纳")
                entry = context.hud_plugins()[0]
                context.set_action_in_context_menu(entry.toggle_action, False)
                context.set_huds_collapsed(True)
                context.add_action("触发失败", boom, name="boom")
            def boom():
                raise RuntimeError("崩溃")
        """)
        self.host.load([self.plugins])
        self.open_fits()
        self.assertIsNone(self.window.canvas.hud("a_hud"))
        top_before = [a.text() for a in self.window.context_menu(QPoint(5, 5)).actions()]
        self.assertNotIn("A HUD", top_before)

        boom_act = next(a for a in self.host.get("bad_org").actions if a.text() == "触发失败")
        with self.assertLogs(LOGGER, "ERROR"):
            for _ in range(MAX_FAILURES):
                boom_act.trigger()
        self.assertEqual(self.host.get("bad_org").status, "disabled")
        self.assertFalse(self.host.huds_collapsed())
        self.assertIsNotNone(self.window.canvas.hud("a_hud"))
        top_after = [a.text() for a in self.window.context_menu(QPoint(5, 5)).actions()]
        self.assertIn("A HUD", top_after)

    def test_failed_registration_unloads_submenu_and_restores_controls(self):
        write_plugin(self.plugins, "a_hud", """
            def register(context):
                act = context.add_action("A HUD", lambda: None, name="hud")
                act.setCheckable(True)
        """, hud={"action": "hud"})
        write_plugin(self.plugins, "broken_org", """
            def register(context):
                context.add_menu("未完成菜单")
                entry = context.hud_plugins()[0]
                context.set_action_in_context_menu(entry.toggle_action, False)
                context.set_huds_collapsed(True)
                context.on_plugins_changed(lambda: None)
                raise RuntimeError("注册失败")
        """)
        with self.assertLogs(LOGGER, "ERROR"):
            self.host.load([self.plugins])
        self.assertEqual(self.host.get("broken_org").status, "failed")
        self.assertFalse(self.host.huds_collapsed())
        self.assertFalse(any(info.id == "broken_org" for info, _cb in self.host._plugins_callbacks))
        top_texts = [a.text() for a in self.window.context_menu(QPoint(5, 5)).actions()]
        self.assertNotIn("未完成菜单", top_texts)
        self.assertIn("A HUD", top_texts)


class HudStartupTests(unittest.TestCase):
    """main(): plugin panels appear in a normal window, never in safe mode."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        write_plugin(self.dir / "plugins", "hudprobe", """
            def register(context):
                context.hud().set_rows([("状态", "已加载")])
                context.hud().set_visible(True)
        """)
        self.image = self.dir / "a.fits"
        fits.PrimaryHDU(np.ones((40, 50), np.float32)).writeto(self.image)
        self.windows = []
        windows = self.windows

        class Recorded(MainWindow):
            def __init__(self, settings=None):
                super().__init__(settings)
                windows.append(self)

        settings = QSettings(str(self.dir / "s.ini"), QSettings.Format.IniFormat)
        self.patches = [
            mock.patch("astroview_lite.window.MainWindow", Recorded),
            mock.patch.object(app_module, "create_application",
                              return_value=mock.Mock(exec=mock.Mock(return_value=0))),
            mock.patch.object(app_module, "portable_settings", return_value=settings),
            mock.patch.object(plugins_module, "install_directory", return_value=self.dir / "installed"),
            mock.patch.dict("os.environ", {plugins_module.ENV_DIRS: str(self.dir / "plugins")}),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        for window in self.windows:
            window.close()
        self._tmp.cleanup()

    def start(self, *flags):
        self.assertEqual(app_module.main([*flags, "--new-window", str(self.image)]), 0)
        window = self.windows[-1]
        self.assertTrue(wait_until(lambda: window.frame is not None), "load timed out")
        return window

    def test_safe_mode_has_no_panel(self):
        normal = self.start()
        self.assertTrue(wait_until(lambda: normal.canvas.hud_rects()), "plugin panel not shown")
        safe = self.start("--safe-mode")
        wait_until(lambda: False, 300)  # give a (wrongly) scheduled plugin load the chance to run
        self.assertEqual(safe.canvas.hud_rects(), [])
        self.assertIsNone(safe.canvas.hud("hudprobe"))


if __name__ == "__main__":
    unittest.main()
