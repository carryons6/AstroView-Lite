"""The multi_target example plugin: several moving targets in one sequence."""
from datetime import datetime, timedelta
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QSettings, Qt  # noqa: E402

from astroview_lite.canvas import OverlayCircle, OverlayLine, OverlayText  # noqa: E402

try:
    import sep
except ImportError:  # the core viewer does not need it
    sep = None

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "multi_target").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")

BASE = datetime(2026, 3, 1, 20, 0, 0)
SHAPE = (160, 200)  # rows, columns
STEP = 300.0  # s between frame starts
EXPOSURE = 60.0


def motion(name, t):
    """Position of target A, B or C at ``t`` seconds after BASE. A and C meet at frame 5 (index 4)."""
    if name == "A":
        return 30 + 0.05 * t, 30 + 0.02 * t
    if name == "B":
        return 170 - 0.04 * t, 40 + 0.03 * t
    meet = 4 * STEP + EXPOSURE / 2
    ax, ay = motion("A", meet)
    return ax - 0.02 * (t - meet), ay + 0.03 * (t - meet)


def gaussian(x, y, sigma=1.5, flux=6000.0):
    yy, xx = np.mgrid[:SHAPE[0], :SHAPE[1]]
    return flux / (2 * np.pi * sigma ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))


def write_sequence(folder: Path, count=8, names="ABC"):
    """FITS frames with a static star and moving targets; returns {name: {path: (x, y)}} at mid-exposure."""
    folder.mkdir(parents=True, exist_ok=True)
    truth = {name: {} for name in names}
    for i in range(count):
        mid = STEP * i + EXPOSURE / 2
        data = 100 + gaussian(130, 95) + np.random.default_rng(10 + i).normal(0, 2.0, SHAPE)
        path = folder / f"frame_{i + 1:02d}.fits"
        for name in names:
            x, y = motion(name, mid)
            data += gaussian(x, y)
            truth[name][path] = (x, y)
        header = fits.Header()
        header["DATE-OBS"] = (BASE + timedelta(seconds=STEP * i)).isoformat(timespec="milliseconds")
        header["EXPTIME"] = EXPOSURE
        fits.PrimaryHDU((data - 100).astype(np.float32), header).writeto(path)
    return truth


class Chooser:
    """Stands in for the menu that asks which target a click belongs to."""

    def __init__(self):
        self.calls = []
        self.answers = []

    def __call__(self, title, choices, default):
        self.calls.append((title, choices, default))
        return self.answers.pop(0) if self.answers else default


@unittest.skipIf(sep is None, "sep is not installed")
class MultiTargetTests(unittest.TestCase):
    """The plugin loaded with moving_target, sep_base and sep_centroid into a window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(800, 600)
        self.window.show()
        self.canvas = self.window.canvas
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("multi_target", self.host.loaded(), self.host.get("multi_target").error)
        self.tracker = self.host.service("multi_target")
        self.module = sys.modules["astroview_lite_plugin_multi_target"]
        self.chooser = self.tracker.choose = Chooser()

    def tearDown(self):
        if self.tracker.panel is not None:
            self.tracker.panel.close()
        self.window.close()
        self._tmp.cleanup()

    def open(self, folder):
        self.window.open_paths([folder])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def go(self, path):
        if self.window.frame.path != path:
            self.assertTrue(self.tracker.show(path))
            self.assertTrue(wait_for(self.window.frameChanged), "load timed out")
        self.assertEqual(self.window.frame.path, path)

    def mark(self, truth, name, path, *, dx=1.0, dy=-0.8, **options):
        self.go(path)
        x, y = truth[name][path]
        return self.tracker.mark(x + dx, y + dy, **options)

    def shapes(self, kind):
        return [s for s in self.canvas.overlay("multi_target") if isinstance(s, kind)]

    def start_three(self, truth, frames, marked=(0, 2)):
        """T1 = A, T2 = C, T3 = B, each marked on ``marked`` frames."""
        for i in marked:
            for name in "ACB":
                self.mark(truth, name, frames[i])
        return [self.tracker.target(n) for n in ("T1", "T2", "T3")]

    def assert_near(self, position, xy, limit=0.15):
        self.assertLess(math.hypot(position.x - xy[0], position.y - xy[1]), limit)

    def test_actions_shortcuts_and_model_service(self):
        info = self.host.get("multi_target")
        self.assertEqual([a.text() for a in info.actions], ["标记目标", "标记新目标", "多目标面板…", "多目标 HUD"])
        self.assertEqual([a.shortcut().toString() for a in info.actions], ["T", "", "Shift+T", ""])
        self.assertEqual(info.warnings, [])
        model = self.host.service("moving_target_model")
        self.assertIs(model, sys.modules["astroview_lite_plugin_moving_target"])
        self.assertIs(self.tracker.m, model)
        self.assertTrue(self.tracker.labels_supported)
        huds = {e.plugin_id: e for e in self.host.hud_plugins()}
        self.assertEqual(huds["multi_target"].label, "多目标 HUD")
        self.assertIs(huds["multi_target"].toggle_action, info.actions[3])

    def test_clicks_go_to_the_predicted_target_or_the_chosen_one(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        new = self.module.NEW
        # The first click starts T1; another source on that frame defaults to a new target.
        self.mark(truth, "A", frames[0])
        self.assertEqual([t.name for t in self.tracker.targets], ["T1"])
        self.assertEqual(self.chooser.calls, [])
        self.mark(truth, "C", frames[0])
        (_, choices, default), = self.chooser.calls
        self.assertEqual(default, new)
        self.assertIn("替换本帧位置", choices[0][0])
        self.mark(truth, "B", frames[0], new=True)  # 标记新目标 does not ask
        self.assertEqual(len(self.chooser.calls), 1)
        t1, t2, t3 = self.tracker.targets
        self.assertEqual((t1.color, t2.color, t3.color), self.module.PALETTE[:3])
        self.assertIs(self.tracker.active, t3)
        # Without predictions the nearest target is offered first and preselected.
        for name, target in (("A", t1), ("C", t2), ("B", t3)):
            self.mark(truth, name, frames[2])
            _, choices, default = self.chooser.calls[-1]
            self.assertIs(default, target, name)
            self.assertIs(choices[0][1], target)
            self.assertEqual(choices[-1], ("新目标 T4", new))
            self.assertIn(frames[2], target.positions)
        self.assertEqual(len(self.chooser.calls), 4)
        self.assertTrue(all(t.solution.ok for t in self.tracker.targets))
        # With predictions a click inside one target's search radius goes straight to it.
        for name, target in (("A", t1), ("B", t3)):
            position = self.mark(truth, name, frames[5])
            self.assertIs(target.positions[frames[5]], position)
            self.assert_near(position, truth[name][frames[5]])
        self.assertEqual(len(self.chooser.calls), 4)
        # Cancelling the menu records nothing.
        self.chooser.answers = [None]
        self.go(frames[6])
        self.assertIsNone(self.tracker.mark(20, 140))
        self.assertFalse(any(frames[6] in t.positions for t in self.tracker.targets))
        # A source another target holds moves to the target the user names, and stays off the first one.
        moved = self.mark(truth, "A", frames[5], new=True)
        t4 = self.tracker.targets[-1]
        self.assertIs(t4.positions[frames[5]], moved)
        self.assertNotIn(frames[5], t1.positions)
        self.assertIn(frames[5], t1.dismissed)
        self.tracker.delete_target(t4)
        self.assertIs(self.tracker.active, t3)
        self.tracker.track_all()
        self.assertNotIn(frames[5], t1.positions)  # still removed

    def test_track_all_finds_each_target_and_leaves_crossings_out(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1, t2, t3 = self.start_three(truth, frames)
        reads = mock.patch.object(self.tracker, "_read", wraps=self.tracker._read)
        with reads as read:
            found, checked = self.tracker.track_all()
        self.assertEqual(checked, 18)  # three targets, six frames each
        self.assertEqual(read.call_count, 6)  # every frame read once
        self.assertEqual(found, 16)
        crossing = frames[4]
        for target, name in ((t1, "A"), (t2, "C"), (t3, "B")):
            for path, position in target.positions.items():
                self.assert_near(position, truth[name][path])
            expected = set(frames) - ({crossing} if name != "B" else set())
            self.assertEqual(set(target.positions), expected, name)
        self.assertEqual(t1.crossings, {crossing: (t2,)})
        self.assertEqual(t2.crossings, {crossing: (t1,)})
        self.assertEqual(t3.crossings, {})
        # The crossing is reported where the targets are listed, and the two names do not overlap.
        self.go(crossing)
        labels = {label.text: label.dy for label in self.shapes(OverlayText)}
        self.assertEqual(labels, {"T1": -6.0, "T2": -6.0 + self.module.LABEL_STEP, "T3": -6.0})
        rows = self.tracker.hud_rows()
        self.assertIn(("· T1", f"{len(t1.solution.usable)} 点 · 交会 · " + self.tracker.speed_text(
            t1, self.tracker.prediction(t1, crossing)).split(" · ")[0]), rows)
        self.tracker.set_active(t1)
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "交会（与 T2），未加入")
        row = self.tracker.table_row(t1, crossing, 5)
        self.assertEqual(row.crossing, "T2")
        self.assertIn("交会（与 T2）", self.tracker.csv_text())
        self.assertEqual(self.tracker.track_all(), (0, 2))  # only the crossing is left, and it is still one
        # The well-constrained fits predict the crossing frame within the centroid noise.
        for target, name in ((t1, "A"), (t2, "C")):
            prediction = self.tracker.prediction(target, crossing)
            self.assertLess(math.hypot(prediction.x - truth[name][crossing][0],
                                       prediction.y - truth[name][crossing][1]), 0.15)

    def test_auto_refinement_detects_every_target_on_the_frame_shown(self):
        truth = write_sequence(self.dir / "seq", names="AB")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        self.go(frames[3])
        self.assertEqual(len(self.tracker.previews), 2)  # winpos re-detection, drawn but not fitted
        self.assertTrue(all(s.ok for s in self.tracker.previews.values()))
        self.assertNotIn(frames[3], t1.positions)
        self.tracker.update_settings({"auto": True})
        for target, name in ((t1, "A"), (t2, "B")):
            self.assertEqual(target.positions[frames[3]].kind, "auto")
            self.assert_near(target.positions[frames[3]], truth[name][frames[3]])
        self.go(frames[6])
        self.assertEqual({frames[6]} & set(t1.positions) & set(t2.positions), {frames[6]})
        self.assertEqual(dict(self.tracker.hud_rows())["目标"], "2 个 · 本帧已定位 2 个")

    def test_drawing_labels_and_visibility(self):
        truth = write_sequence(self.dir / "seq", names="AB")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        self.go(frames[2])
        labels = self.shapes(OverlayText)
        self.assertEqual(sorted(label.text for label in labels), ["T1", "T2"])
        self.assertEqual({label.color.name() for label in labels}, {t1.color, t2.color})
        self.assertEqual(len(self.shapes(OverlayLine)), 2)
        rings = [s for s in self.shapes(OverlayCircle) if not s.dashed and s.width >= 2]
        self.assertEqual({ring.color.name() for ring in rings}, {t1.color, t2.color})
        self.assertEqual(max(r.width for r in rings if r.color.name() == t2.color), 2.6)  # the active target
        self.canvas.grab()
        self.tracker.update_settings({"labels": False})
        self.assertEqual(self.shapes(OverlayText), [])
        self.tracker.update_settings({"labels": True})
        self.tracker.set_visible(t1, False)
        self.assertEqual([label.text for label in self.shapes(OverlayText)], ["T2"])
        self.assertEqual(len(self.shapes(OverlayLine)), 1)
        self.tracker.set_visible(t1, True)
        self.tracker.labels_supported = False  # as on AstroView Lite 0.3.1
        self.tracker.refresh()
        self.assertEqual(self.shapes(OverlayText), [])
        self.assertEqual(len(self.shapes(OverlayLine)), 2)
        self.tracker.open_panel()
        self.assertFalse(self.tracker.panel.labels_check.isEnabled())
        self.tracker.panel.auto_check.click()  # another setting does not switch the labels off
        self.assertTrue(self.tracker.settings["labels"])

    def test_panel_models_names_merge_and_csv(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1, t2, t3 = self.start_three(truth, frames)
        self.tracker.open_panel()
        panel = self.tracker.panel
        self.assertEqual(panel.target_table.rowCount(), 3)
        self.assertEqual([panel.target_table.item(r, 0).text() for r in range(3)], ["T1", "T2", "T3"])
        self.assertEqual(panel.target_table.item(0, 2).text(), "2/2")
        # Selecting a row makes that target active and lists its frames.
        panel.target_table.selectRow(0)
        self.assertIs(self.tracker.active, t1)
        self.assertIs(panel.table_model.target, t1)
        self.assertEqual(panel.table_model.rowCount(), len(frames))
        self.assertEqual(panel.frames_box.title(), "T1 的各帧")
        # Models are per target; new targets take the one chosen last.
        panel.model_combo.setCurrentIndex(panel.model_combo.findData("quadratic"))
        self.assertEqual((t1.model, t2.model), ("quadratic", "auto"))
        self.assertFalse(t1.solution.ok)
        self.assertEqual(self.tracker.settings["model"], "quadratic")
        panel.model_combo.setCurrentIndex(panel.model_combo.findData("linear"))
        self.assertTrue(t1.solution.ok)
        # Renaming and hiding from the target table.
        panel.target_table.item(0, 0).setText("  Ceres  ")
        self.assertEqual(t1.name, "Ceres")
        panel.target_table.item(0, 0).setText("")
        self.assertEqual(panel.target_table.item(0, 0).text(), "Ceres")
        panel.target_table.item(1, panel.SHOW_COLUMN).setCheckState(Qt.CheckState.Unchecked)
        self.assertFalse(t2.visible)
        # Unticking a frame keeps the position out of the fit.
        index = panel.table_model.index(0, panel.table_model.FIT_COLUMN)
        self.assertTrue(panel.table_model.setData(index, Qt.CheckState.Unchecked.value, Qt.ItemDataRole.CheckStateRole))
        self.assertFalse(t1.positions[frames[0]].use)
        self.assertFalse(t1.solution.ok)  # one position left in the fit
        self.tracker.set_use(t1, frames[0], True)
        # CSV: one row per target and file.
        lines = self.tracker.csv_text().splitlines()
        self.assertEqual(lines[0].split(",")[:4], ["目标", "模型", "序号", "文件"])
        self.assertEqual(len(lines), 1 + 3 * len(frames))
        self.assertTrue(lines[1].startswith("Ceres,直线匀速,1,"))
        # Merging moves the positions the other target lacks, then deletes the merged one.
        extra = self.tracker.new_target()
        extra.positions[frames[7]] = self.tracker.m.Position(frames[7], 1.0, 2.0, "manual")
        extra.positions[frames[0]] = self.tracker.m.Position(frames[0], 9.0, 9.0, "manual")
        self.assertEqual(self.tracker.merge(extra, t1), 1)
        self.assertNotIn(extra, self.tracker.targets)
        self.assertEqual((t1.positions[frames[7]].x, t1.positions[frames[0]].kind), (1.0, "click"))
        self.assertIs(self.tracker.active, t1)
        self.assertEqual(panel.target_table.rowCount(), 3)
        # Deleting the active target selects its neighbour; clearing starts the names again.
        self.tracker.delete_target(t1)
        self.assertIs(self.tracker.active, t2)
        self.tracker.clear_all()
        self.assertEqual(panel.target_table.rowCount(), 0)
        self.assertIsNone(panel.table_model.target)
        self.assertFalse(self.canvas.hud("multi_target") if self.canvas.hud("multi_target") else None)
        self.mark(truth, "A", frames[1])
        self.assertEqual([t.name for t in self.tracker.targets], ["T1"])

    def test_sep_picks_join_targets_when_enabled(self):
        truth = write_sequence(self.dir / "seq", names="AB", count=4)
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        api = self.tracker.centroid
        self.tracker.update_settings({"link_sep_picks": True})
        x, y = truth["A"][frames[0]]
        api.pick(x + 1, y)
        self.assertEqual([t.name for t in self.tracker.targets], ["T1"])
        self.assertEqual(self.tracker.targets[0].positions[frames[0]].kind, "click")
        api.pick(5, 5)  # no source there: not added
        self.assertEqual(len(self.tracker.targets[0].positions), 1)

    def test_register_needs_the_model_service(self):
        class Context:
            def __init__(self, services):
                self.services = services

            def service(self, name):
                if name not in self.services:
                    raise LookupError(name)
                return self.services[name]

            hud = on_frame_changed = files = show_file = staticmethod(lambda *a: None)

        with self.assertRaisesRegex(RuntimeError, "moving_target 1.3.0"):
            self.module.register(Context({"sep_centroid": object()}))
        with self.assertRaisesRegex(RuntimeError, "sep_centroid 1.5.0"):
            self.module.register(Context({"moving_target_model": object(), "sep_centroid": object()}))

    def test_nearest_gaps_and_frame_cache(self):
        gaps = self.module.nearest_gaps(np.array([0.0, 4.0, np.nan, 11.0]), np.array([1.0, 5.0, 10.0]))
        self.assertEqual(gaps.tolist(), [1.0, 1.0, math.inf, 1.0])
        self.assertTrue(np.isinf(self.module.nearest_gaps(np.array([1.0]), np.array([]))).all())
        reads = []

        def read(path):
            reads.append(path)
            if path == "bad":
                raise OSError("unreadable")
            return np.zeros((10, 10)), 0, None

        cache = self.module.FrameCache(read, budget=1500)  # room for one 800-byte frame
        for path in ("a", "a", "b", "a", "bad", "bad"):
            cache.get(path)
        self.assertEqual(reads, ["a", "b", "a", "bad"])
        self.assertIsNone(cache.get("bad"))


if __name__ == "__main__":
    unittest.main()
