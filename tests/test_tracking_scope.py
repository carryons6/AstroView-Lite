"""Regression checks for sparse moving targets in long image sequences."""
import csv
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_auto_detect as ad
from helpers import wait_until
from astroview_lite.plugin_api import FileSequence


class TrackingScopeTests(unittest.TestCase):
    setUp = ad.DetectionTests.setUp

    def mark_pair(self, multi):
        paths = ad.sequence(self.folder)
        single = self.tool.single
        single.set_multi(multi)
        single.update_settings(dict(time_mode="key", time_unit="s", time_key="TICK",
                                    time_meaning="start", exposure_key="EXP"))
        self.tool.multi.choose = lambda *args: self.tool.multi.active
        tracker = self.tool.multi if multi else single
        self.window.open_paths(paths)
        self.assertTrue(wait_until(lambda: self.window.frame and self.window.frame.path == paths[0]))
        self.assertTrue(tracker.mark(22, 64))
        self.window.go_to(1)
        self.assertTrue(wait_until(lambda: self.window.frame and self.window.frame.path == paths[1]))
        self.assertTrue(tracker.mark(26, 63.5))
        owner = tracker.active if multi else tracker
        self.assertEqual(owner.solution.basis, "time")
        return tracker, owner, paths

    def check_long_list(self, multi):
        tracker, owner, paths = self.mark_pair(multi)
        missing = [self.folder / f"absent-{i}.fits" for i in range(10000)]
        sequence = FileSequence(tuple(missing[:5000] + paths + missing[5000:]), 5001)
        self.tool.single.headers.clear()
        self.tool.multi._times.clear()
        with (patch.object(self.host, "file_sequence", return_value=sequence),
              patch.object(self.model, "_read_cards", wraps=self.model._read_cards) as read,
              patch.object(self.model, "read_plane", wraps=self.model.read_plane) as pixels,
              patch.object(self.tool.single.headers, "prefetch", side_effect=AssertionError("eager load"))):
            rows = list(csv.DictReader(io.StringIO(tracker.csv_text())))
            self.assertEqual([r["序号"] for r in rows], ["5001", "5002"])
            self.assertLessEqual({c.args[0] for c in read.call_args_list}, set(paths[:2]))
            self.assertEqual(tracker.track_all(), (6, 6))
            self.assertEqual(set(owner.positions), set(paths))
            self.assertEqual({c.args[0] for c in pixels.call_args_list}, set(paths[2:]))
            self.assertLessEqual(read.call_count, len(paths) + 2 * self.model.MISS_LIMIT)
            rows = list(csv.DictReader(io.StringIO(tracker.csv_text())))
            self.assertEqual([int(r["序号"]) for r in rows], list(range(5001, 5009)))
            self.assertTrue(all(r["X"] and r["Y"] for r in rows))

    def test_multi_long_list_is_local_to_the_measured_arc(self):
        self.check_long_list(True)

    def test_single_long_list_is_local_to_the_measured_arc(self):
        self.check_long_list(False)

    def check_range(self, multi):
        tracker, owner, paths = self.mark_pair(multi)
        tracker.open_panel()
        panel = tracker.panel
        self.addCleanup(panel.close)
        controls = panel.batch
        self.assertFalse(controls.empty.isChecked())
        controls.mode.setCurrentIndex(controls.mode.findData("range"))
        controls.first.setValue(3)
        controls.last.setValue(5)
        self.assertEqual(controls.bounds(), (3, 5))
        with patch.object(self.model, "read_plane", wraps=self.model.read_plane) as read:
            panel.track_button.click()
        self.assertEqual({c.args[0] for c in read.call_args_list}, set(paths[2:5]))
        self.assertEqual(set(owner.positions), set(paths[:5]))
        self.assertEqual(controls.bounds(), (3, 5))
        controls.last.setValue(7)
        dest = self.folder / "track.csv"
        self.host.save_dialog = lambda *_: str(dest)

        def export_numbers():
            panel.export_button.click()
            with dest.open(encoding="utf-8-sig", newline="") as f:
                return [int(r["序号"]) for r in csv.DictReader(f)]

        self.assertEqual(export_numbers(), [3, 4, 5])
        controls.empty.setChecked(True)
        self.assertEqual(export_numbers(), [3, 4, 5, 6, 7])
        controls.mode.setCurrentIndex(controls.mode.findData("all"))
        self.assertEqual(panel.track_button.text(), "跟踪全部帧")
        panel.track_button.click()
        self.assertEqual(set(owner.positions), set(paths))

    def test_multi_range_applies_to_tracking_and_export(self):
        self.check_range(True)

    def test_single_range_applies_to_tracking_and_export(self):
        self.check_range(False)

    def test_independent_directions_multiple_arcs_and_long_gap(self):
        # No hits. Each arc must still be checked on both sides without walking the entire gap.
        paths = tuple(self.folder / f"{i}.fits" for i in range(240))
        ctx = self.tool.single.context
        m = self.model
        limit = m.MISS_LIMIT
        a = SimpleNamespace(solution=SimpleNamespace(ok=True, usable=[SimpleNamespace(path=paths[i])
                                                                     for i in (40, 130)]),
                            positions={}, dismissed=set())
        b = SimpleNamespace(solution=SimpleNamespace(ok=True, usable=[SimpleNamespace(path=paths[90])]),
                            positions={}, dismissed={paths[89]})

        def visit(bounds=None, exhaustive=False):
            with patch.object(ctx, "files", return_value=FileSequence(paths, 0)):
                with m.TrackRun(ctx, lambda: True, bounds, exhaustive) as run:
                    pairs = list(run.pairs([a, b]))
                    unique = {(id(target), p) for target, p in pairs}
                    self.assertEqual(len(pairs), len(unique))
                    return [{p for owner, p in pairs if owner is target} for target in (a, b)]

        local_a, local_b = visit()
        self.assertEqual(len(local_a), 4 * limit)
        self.assertEqual(len(local_b), 2 * limit - 1)
        self.assertIn(paths[130 + limit], local_a)
        self.assertNotIn(paths[89], local_b)
        self.assertNotIn(paths[-1], local_a)
        self.assertEqual(visit((201, 240)), [set(paths[200:])] * 2)
        full_a, full_b = visit(exhaustive=True)
        self.assertEqual(full_a, set(paths) - {paths[40], paths[130]})
        self.assertEqual(full_b, set(paths) - {paths[89], paths[90]})

    def test_cancel_and_empty_range_preserve_existing_destination(self):
        tracker, owner, paths = self.mark_pair(True)
        with (patch.object(tracker.context, "ask_save_path", return_value=None),
              patch.object(tracker, "_solve_all", side_effect=AssertionError("fit before dialog"))):
            self.assertIsNone(tracker.export_table())
        dest = self.folder / "existing.csv"
        dest.write_bytes(b"keep me")
        self.host.save_dialog = lambda *_: str(dest)
        self.assertIsNone(tracker.export_table(bounds=(4, 8)))
        pulse = self.model.BatchProgress.pulse
        stopped = []

        def cancel(progress, label, **kwargs):
            if label.startswith("已写入"):
                stopped.append(True)
                progress.dialog.cancel()
            return pulse(progress, label, **kwargs)

        with patch.object(self.model.BatchProgress, "pulse", cancel):
            self.assertIsNone(tracker.export_table())
        self.assertTrue(stopped)
        self.assertFalse(self.tool.single.busy)
        self.assertEqual(dest.read_bytes(), b"keep me")
        self.assertFalse(list(self.folder.glob(".avl-*")))
        self.assertEqual(set(owner.positions), set(paths[:2]))

    def test_stop_during_refit_preserves_new_point_and_releases_busy_flag(self):
        tracker, owner, paths = self.mark_pair(True)

        def stop_now(run, *args):
            run.dialog.cancel()
            run.pulse("停止", force=True)

        with patch.object(self.model.TrackRun, "fit", stop_now):
            self.assertEqual(tracker.track_all(), (1, 1))
        self.assertFalse(self.tool.single.busy)
        self.assertEqual(set(owner.positions), set(paths[:3]))
        self.assertEqual({p.path for p in owner.solution.usable}, set(paths[:3]))
        self.assertEqual(tracker.track_all(), (5, 5))
        self.assertEqual(set(owner.positions), set(paths))

    def test_sequence_change_aborts_before_search(self):
        tracker, owner, paths = self.mark_pair(False)
        actual = tracker.context.files()
        changed = FileSequence(tuple(reversed(paths)), 6)
        with (patch.object(tracker.context, "files", side_effect=[actual, changed] + [actual] * 20),
              patch.object(self.model, "read_plane", side_effect=AssertionError("stale sequence"))):
            self.assertEqual(tracker.track_all(), (0, 0))
        self.assertFalse(tracker.busy)
        self.assertEqual(set(owner.positions), set(paths[:2]))
