"""Regression cases from the December plugin audit, using synthetic images only."""
import csv
import io
import os
import unittest
from unittest.mock import patch

import numpy as np
from astropy.io import fits
from astropy.time import Time, TimeDelta

import test_auto_detect as ad
from helpers import wait_until
from test_image_stack import st
from astroview_lite.plugins import MAX_FAILURES


def rows(tracker, **options):
    return list(csv.DictReader(io.StringIO(tracker.csv_text(**options))))


def stamp(i):
    return fits.Header({"DATE-AVG": f"2026-11-01T00:00:{i:02d}.000", "EXPTIME": 1})


def replace(path, data):
    ns = path.stat().st_mtime_ns + 2_000_000_000
    fits.writeto(path, data, stamp(21), overwrite=True)
    os.utime(path, ns=(ns, ns))


class PluginRegressions(unittest.TestCase):
    setUp = ad.DetectionTests.setUp
    open_panel = ad.DetectionTests.open_panel

    def show_files(self, paths):
        self.window.open_paths(paths)
        self.assertTrue(wait_until(lambda: self.window.frame and self.window.frame.path == paths[0]
                                  and len(self.window.file_list()) == len(paths)))

    def pair(self):
        paths = [self.folder / "raw.j.fits", self.folder / "second.fits"]
        for i, path in enumerate(paths):
            fits.writeto(path, np.full((4, 4), 10 + i * 20, dtype="f4"), stamp(i))
        return paths

    def test_suffix_and_table_cannot_overwrite_fits(self):
        p, q = self.pair()
        self.show_files([p, q])
        tool = self.host.service("image_stack")
        tool.result = st.stack_frames([p, q], 0, 0)
        tool.result.header = st.stack_header(tool.result, {})
        before = [p.read_bytes(), q.read_bytes()]
        with patch.object(tool.context, "ask_save_path", return_value=p.with_suffix("")):
            self.assertIsNone(tool.export("mean"))
        ctx = self.tool.single.context
        with patch.object(ctx, "ask_save_path", return_value=q):
            self.assertIsNone(self.model.save_table(ctx, "save", self.folder / "t.csv", [], [], []))
        self.assertEqual([p.read_bytes(), q.read_bytes()], before)

    def test_save_cancel_conflicts_and_write_error_leave_no_partial_files(self):
        p, q = self.pair()
        self.show_files([p, q])
        tool = self.host.service("image_stack")
        tool.result = st.stack_frames([p, q], 0, 0)
        tool.result.header = st.stack_header(tool.result, {})
        alias = self.folder / "alias.fits"
        alias.hardlink_to(p)
        out = self.folder / "out.fits"
        out.write_bytes(b"original")
        csv_path = self.folder / "out.csv"
        csv_path.write_bytes(b"table")
        original = p.read_bytes()
        for chosen in (None, p, alias, out.with_suffix("")):
            with patch.object(tool.context, "ask_save_path", return_value=chosen):
                self.assertIsNone(tool.export("mean"))
        module = self.host.get("image_stack").module_object

        def fail(path, *_):
            path.write_bytes(b"partial")
            raise OSError("interrupted write")

        with patch.object(tool.context, "ask_save_path", return_value=out), patch.object(module, "write_fits", fail):
            self.assertIsNone(tool.export("mean"))
        with patch.object(tool.context, "ask_save_path", return_value=csv_path.with_suffix("")):
            self.assertIsNone(self.model.save_table(tool.context, "save", csv_path, [], [], []))
        self.assertEqual(out.read_bytes(), b"original")
        self.assertEqual(csv_path.read_bytes(), b"table")
        self.assertEqual(p.read_bytes(), original)
        self.assertTrue(alias.samefile(p))
        csv_alias = self.folder / "linked.csv"
        csv_alias.hardlink_to(p)
        ctx = self.tool.single.context
        with patch.object(ctx, "ask_save_path", return_value=csv_alias):
            self.assertIsNone(self.model.save_table(ctx, "save", csv_path, [], [[]], []))
        self.assertTrue(csv_alias.samefile(p))
        self.assertEqual(p.read_bytes(), original)
        self.assertFalse(list(self.folder.glob(".avl-*")))

    def test_plane_is_part_of_position(self):
        p, q = self.pair()
        replace(p, np.stack([ad.stars([(34, 40)], 1), ad.stars([(100, 60)], 2)]))
        self.show_files([p, q])
        self.tool.single.set_multi(False)
        self.tool.single.mark(34, 40)
        self.window.step_plane(1)
        self.assertTrue(wait_until(lambda: self.window.frame.plane == 1))
        self.assertFalse([t for t in self.host.export_layers() if t.kind == "circle"])
        self.assertIsNone(self.tool.single.mark(100, 60))
        row = rows(self.tool.single)[0]
        self.assertEqual((row["HDU"], row["平面"]), ("0", "1"))
        self.tool.single.set_multi(True)
        self.assertFalse([t for t in self.host.export_layers() if t.kind == "circle"])

    def test_hdus_have_independent_times_and_ownership(self):
        p, q = self.pair()
        fits.HDUList([fits.PrimaryHDU(ad.stars([(34, 40)], 1), stamp(0)),
                      fits.ImageHDU(ad.stars([(34, 40)], 2), stamp(20))]).writeto(p, overwrite=True)
        self.show_files([p, q])
        multi = self.tool.multi
        multi.mark(34, 40)
        first = multi.active
        self.window.step_hdu(1)
        self.assertTrue(wait_until(lambda: self.window.frame.hdu_index == 1))
        multi.mark(34, 40, new=True)
        self.assertIn(p, first.positions)
        points = [r for r in rows(multi) if r["X"]]
        self.assertEqual([r["HDU"] for r in points], ["0", "1"])
        self.assertIn("00:00:20", points[-1]["时刻"])
        self.assertEqual(multi.merge(multi.active, first), 0)
        self.assertEqual(len(multi.targets), 2)

    def test_changed_noncurrent_frame_invalidates_export_and_fit(self):
        paths = ad.sequence(self.folder)
        self.show_files(paths)
        multi = self.tool.multi
        multi.choose = lambda *args: multi.active
        first = multi.mark(22, 64)
        self.window.go_to(1)
        self.assertTrue(wait_until(lambda: self.window.frame.path == paths[1]))
        multi.mark(26, 63.5)
        replace(paths[0], ad.stars([(90, 50)], 7))
        self.assertEqual([r["序号"] for r in rows(multi)], ["2"])
        self.assertEqual(rows(multi, include_empty=True)[0]["X"], "")
        self.assertNotIn(first, multi.active.solution.usable)

    def test_single_replacement_is_removed_before_return_to_file(self):
        paths = ad.sequence(self.folder)
        self.show_files(paths)
        tr = self.tool.single
        tr.set_multi(False)
        first = tr.mark(22, 64)
        self.window.go_to(1)
        self.assertTrue(wait_until(lambda: self.window.frame.path == paths[1]))
        tr.mark(26, 63.5)
        replace(paths[0], ad.stars([(90, 50)], 7))
        self.assertEqual([r["序号"] for r in rows(tr)], ["2"])
        self.assertEqual(rows(tr, include_empty=True)[0]["X"], "")
        self.assertNotIn(first, tr.solution.usable)
        self.assertFalse(tr.solution.ok)

    def test_stack_checks_final_progress_and_snapshot(self):
        p, q = self.pair()
        tool = self.host.service("image_stack")
        times = {f: tool.times.time(f, 0) for f in (p, q)}
        result = st.stack_frames([p, q], 0, 0)
        for method in ("mean", "median", "clipped"):
            def progress(done, total, label):
                if done == total:
                    replace(p, np.full((4, 4), 110, dtype="f4"))
            with self.assertRaises(ValueError):
                st.stack_frames([p, q], 0, 0, method, progress=progress)
        self.assertIn("00:00:00.500", st.stack_header(result, times)["DATE-AVG"])
        with self.assertRaises(ValueError):
            st.stack_header(result, {f: tool.times.time(f, 0) for f in (p, q)})
        with self.assertRaises(ValueError):
            st.stack_frames([p, q], 0, 0, expected=times)

    def test_index_order_uses_aggregate_not_starting_header(self):
        p, q = self.pair()
        for i, f in enumerate((p, q)):
            header = fits.Header({"DATE-OBS": f"2026-11-01T00:0{1-i}:10", "DATE-MOD": "MIDDLE",
                                  "EXPTIME": 10. * (i + 1)})
            fits.writeto(f, np.full((4, 4), i, dtype="f4"), header, overwrite=True)
        self.show_files([p, q])
        self.tool.single.update_settings({"time_mode": "index"})
        order = self.host.service("image_stack").ordering()
        self.assertFalse(order.by_time)
        self.assertEqual(order.paths, (p, q))
        header = st.stack_header(st.stack_frames(order.paths, 0, 0), order.times)
        self.assertEqual(header["DATE-AVG"], "2026-11-01T00:00:40.000")
        self.assertEqual((header["EXPTIME"], header["EXPTOTAL"]), (15., 30.))
        self.assertNotIn("DATE-MOD", header)

    def test_stack_aborts_on_band_replacement(self):
        p, q = self.pair()

        def progress(done, total, label):
            if done == 2 and total == 8:
                replace(p, np.full((4, 4), 110, dtype="f4"))

        with self.assertRaisesRegex(ValueError, "变|改|替换"):
            st.stack_frames([p, q], 0, 0, "median", progress=progress, budget=96)

    def test_split_clocks_span_midnight(self):
        clock = self.model.auto_time(self.model.Cards(fits.Header({
            "DATE-OBS": "2026-12-12", "TIME-OBS": "23:59:55",
            "DATE-END": "2026-12-13", "TIME-END": "00:00:05"})))
        self.assertEqual(clock.exposure, 10)
        self.assertIn("00:00:00", self.model.format_clock(clock.t, True, full=True))

    def test_same_day_and_missing_clocks_do_not_reuse_start(self):
        cards = {"DATE-OBS": "2026-12-12", "TIME-OBS": "02:00:00", "DATE-END": "2026-12-12",
                 "DATE-AVG": "2026-12-12"}
        self.assertIsNone(self.model.auto_time(self.model.Cards(cards)).exposure)
        cards["TIME-END"] = "02:00:10"
        self.assertEqual(self.model.auto_time(self.model.Cards(cards)).exposure, 10)
        cards["TIME-AVG"] = "02:00:06"
        mid = self.model.auto_time(self.model.Cards(cards))
        self.assertIn("02:00:06", self.model.format_clock(mid.t, True, full=True))

    def test_utc_tai_tt_gps_and_unknown_scale(self):
        model = self.model
        epoch = Time("2026-11-01T00:00:00", scale="utc")
        for scale, when in (("TAI", epoch.tai), ("GPS", epoch.tai - TimeDelta(19, format="sec")),
                            ("TT", epoch.tt), ("TDB", epoch.tdb)):
            with self.subTest(scale=scale):
                when.precision = 6
                result = model.frame_time(model.Cards({"TIMESYS": scale, "DATE-AVG": when.isot}), model.DEFAULTS)
                self.assertAlmostEqual(result.t, epoch.mjd * 86400, places=4)
        unknown = model.frame_time(model.Cards({"TIMESYS": "LOCAL", "DATE-AVG": epoch.isot}), model.DEFAULTS)
        self.assertIsNone(unknown.t)
        self.assertIn("LOCAL", unknown.note)

    def test_time_and_pointing_changes_invalidate_overlays_and_candidates(self):
        paths = ad.sequence(self.folder)
        for i, p in enumerate(paths):
            with fits.open(p, mode="update") as hdus:
                hdus[0].header.update({"TELESCOP": "YaoAn-01", "AZIMUTH": 143., "ELEVATIO": 40.,
                                       "DATE-OBS": f"2026-11-01T00:00:{i:02}", "DATE-MOD": "MIDDLE",
                                       "OTHER": f"2026-11-01T00:01:{i:02}"})
        panel = self.open_panel(paths)
        az = self.host.service("altaz_radec")
        az.solve_at(22, 64)

        def labels():
            return [s.label for s in self.host.export_layers() if s.kind == "text"]

        old = labels()
        self.assertTrue(old)
        self.tool.single.update_settings({"time_mode": "key", "time_key": "OTHER",
                                          "time_meaning": "mid", "time_unit": "iso"})
        self.assertNotEqual(old, labels())
        panel.start()
        self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertIsNotNone(panel.current())
        az.update_settings({"profiles": {"yaoan-40cm": {"rotation": 10.}}})
        self.assertTrue(wait_until(lambda: panel.result is None))

    def test_mixed_scales_and_unknown_time_header(self):
        p, q = self.pair()
        utc = Time("2026-11-01T00:00:00", scale="utc")
        for f, t in ((p, utc), (q, (utc + TimeDelta(1, format="sec")).tai)):
            fits.setval(f, "DATE-AVG", value=t.isot)
            fits.setval(f, "TIMESYS", value=t.scale.upper())
        self.show_files([p, q])
        tr = self.tool.single
        self.assertAlmostEqual(tr.frame_time(q).t - tr.frame_time(p).t, 1, places=4)
        result = st.stack_frames([p, q], 0, 0)
        times = self.host.service("image_stack").times
        header = st.stack_header(result, {f: times.time(f, 0) for f in (p, q)})
        self.assertEqual(header["TIMESYS"], "UTC")
        self.assertIn("00:00:00.500", header["DATE-AVG"])
        header = st.stack_header(result, {})
        self.assertIsNone(self.model.auto_time(self.model.Cards(header)).t)
        self.assertNotIn("EXPTIME", header)

    def test_primary_metadata_in_export_and_derived_input_policy(self):
        p, q = self.pair()
        meta = stamp(1)
        meta.update({"FILTER": "J", "TELESCOP": "YaoAn-01", "CRPIX1": 101.})
        fits.HDUList([fits.PrimaryHDU(header=meta), fits.ImageHDU(
            ad.stars([(37, 29)], 1), header=fits.Header({"FILTER": "H"}))]).writeto(p, overwrite=True)
        self.show_files([p, q])
        export = self.host.get("png_export").module_object.export_snapshot
        files = [export(self.window.display_snapshot(), self.folder / f"out{i}.fits",
                        frame=self.host.frame_view(), preserve=bool(i)) for i in range(2)]
        header = fits.getheader(files[1])
        self.assertEqual(header["TELESCOP"], "YaoAn-01")
        self.assertEqual(header["FILTER"], "H")
        self.assertNotIn("CRPIX1", header)
        raw = self.folder / "third.fits"
        fits.writeto(raw, fits.getdata(p, 1))
        other = self.folder / "fourth.fits"
        fits.writeto(other, fits.getdata(p, 1))
        result = st.stack_frames([raw, other, *files], 0, 0)
        self.assertEqual(list(result.used), [raw, other])
        result = st.stack_frames([raw, *files], 0, 0, include_derived=True)
        self.assertEqual(list(result.used), [raw, files[1]])

    def test_panel_filters_derived_and_warns_on_opt_in(self):
        p, q = self.pair()
        files = [self.folder / f"z{i}.fits" for i in range(3)]
        for path, fields in zip(files, ({"AVTYPE": "DISPLAY"}, {"AVTYPE": "SCIENCE"}, {"STACKMTD": "mean"})):
            header = stamp(0)
            header.update(fields)
            fits.writeto(path, np.ones((4, 4), dtype="f4"), header)
        self.show_files([p, q, *files])
        stack = self.host.service("image_stack")
        stack.open_panel()
        panel = stack.panel
        self.addCleanup(panel.close)
        self.assertEqual(panel.selection, [p, q])
        panel.derived.setChecked(True)
        self.assertCountEqual(panel.selection, [p, q, *files[1:]])
        self.assertIn("重复", panel.range_label.text())
        self.assertIn("时刻", panel.range_label.text())

    def test_repeated_time_candidate_keeps_frame_basis(self):
        paths = ad.sequence(self.folder)
        for p in paths:
            fits.setval(p, "DATE-AVG", value="2026-11-01T00:00:00.000")
        panel = self.open_panel(paths)
        panel.start()
        self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertFalse(panel.result.seconds)
        panel.transfer()
        target = self.tool.multi.active
        self.assertTrue(target.solution.ok, target.solution.reason)
        self.assertEqual(target.solution.basis, "index")
        self.assertEqual(self.tool.single.settings["time_mode"], "auto")
        self.assertEqual(rows(self.tool.multi)[0]["时刻来源"], "等间隔")
        self.tool.single.set_multi(False)
        self.assertTrue(self.tool.single.solution.ok)
        self.tool.single.set_multi(True)
        self.assertTrue(target.solution.ok)
        self.tool.single.update_settings({"time_mode": "index"})
        self.assertFalse(target.force_index)

    def test_last_point_deletion_and_target_identity(self):
        paths = ad.sequence(self.folder)
        self.show_files(paths)
        multi = self.tool.multi
        multi.mark(22, 64)
        first = multi.active
        self.tool.single.set_multi(False)
        self.tool.single.remove([paths[0]])
        self.tool.single.set_multi(True)
        self.assertFalse(first.positions)
        self.assertIn(paths[0], first.dismissed)
        multi.rename(first, "T2")
        multi.mark(14, 20, new=True)
        self.assertNotEqual(first.name, multi.active.name)
        multi.rename(multi.active, "t2")
        self.assertNotEqual(first.name.casefold(), multi.active.name.casefold())
        self.assertEqual(len(rows(multi)), 1)
        self.assertEqual(len({r["目标编号"] for r in rows(multi, include_empty=True)}), 2)

    def test_aperture_truncation_is_recorded(self):
        mod = self.host.get("sep_centroid").module_object
        y, x = np.mgrid[0:96, 0:96]
        img = np.random.default_rng(19).normal(100, 1, x.shape) + 400 * np.exp(
            -((x - .5)**2 + (y - 45.)**2) / 8)
        r = mod.refine(ad.sep, img, .5, 45., r50=2.3548)
        self.assertTrue(r.ok)
        self.assertTrue(self.model.sep_values(r)["aperture_flags"] & ad.sep.APER_TRUNC)
        self.assertIn("孔径截断", self.model.aperture_warning(self.model.sep_values(r)))
        paths = ad.sequence(self.folder)
        replace(paths[0], img.astype("f4"))
        self.show_files(paths)
        position = self.tool.multi.mark(.5, 45.)
        self.assertIn("截断", self.model.flux_text(position))
        self.assertTrue(int(rows(self.tool.multi)[0]["孔径标志"]) & ad.sep.APER_TRUNC)

    def test_failure_disables_retained_services_and_overlays(self):
        self.show_files(ad.sequence(self.folder))
        service = self.host.service("sep_centroid")
        service.pick(22, 64)
        info = self.host.get("sep_centroid")
        with self.assertLogs(level="ERROR"):
            for _ in range(MAX_FAILURES):
                self.host._call(info, lambda: 1 / 0)
        with self.assertRaises(LookupError):
            self.host.service("sep_centroid")
        self.assertIsNone(service.measure_current(22, 64))
        self.assertIn("image_stack", self.host.loaded())
        self.assertFalse(self.window.canvas.overlay("sep_centroid"))
        self.assertFalse([s for s in self.host.export_layers() if s.group == "sep_centroid"])
        self.assertNotIn("multi_target", self.host.loaded())
        self.assertIsNone(self.tool.multi.mark(22, 64))
        self.assertEqual(self.tool.multi.track_all(), (0, 0))
        self.assertEqual(self.host.get("auto_detect").status, "disabled")
        self.window.go_to(1)
        self.assertTrue(wait_until(lambda: self.window.frame.path == self.window.file_list()[1]))
        self.window.go_to(0)
        self.assertTrue(wait_until(lambda: self.window.frame.path == self.window.file_list()[0]))
        service.pick(22, 64)
        self.assertFalse(self.window.canvas.overlay("sep_centroid"))
