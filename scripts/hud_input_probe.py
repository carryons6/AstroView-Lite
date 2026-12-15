"""Temporary Qt input driver for plugin_acceptance.py; excluded from both release ZIPs."""
from dataclasses import fields
import json
import os
from pathlib import Path
import time
import traceback

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QFont, QFontDatabase, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication


def register(context):
    app = QApplication.instance()
    window = context.dialog_parent()
    canvas = window.canvas
    api = context.service("sep_centroid")
    report_file = Path(os.environ["ASTROVIEW_HUD_REPORT"])
    evidence = Path(os.environ["ASTROVIEW_HUD_EVIDENCE"])
    result = {"ok": False}
    deadline = time.monotonic() + 40
    panel = None

    def finish():
        report_file.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        if panel is not None:
            panel.close()
        window.close()
        app.quit()

    def later(func, ms=25):
        def guarded():
            try:
                if time.monotonic() > deadline:
                    raise TimeoutError("Timed out waiting for the viewer")
                func()
            except Exception:
                result["error"] = traceback.format_exc()
                finish()
        QTimer.singleShot(ms, guarded)

    def key(code, text, modifiers=Qt.KeyboardModifier.NoModifier):
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            app.sendEvent(canvas, QKeyEvent(kind, code, modifiers, text))

    def click(position):
        left = Qt.MouseButton.LeftButton
        for kind, buttons in ((QEvent.Type.MouseButtonPress, left), (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
            app.sendEvent(canvas, QMouseEvent(kind, position, canvas.mapToGlobal(position), left, buttons,
                                              Qt.KeyboardModifier.NoModifier))

    def record(label):
        m = api.last()
        assert m is not None and m.ok, m
        result[label] = {f.name: dict(m.params) if f.name == "params" else getattr(m, f.name) for f in fields(m)}
        rows = list(canvas.hud("sep_hud").rows)
        assert dict(rows)["X"] == f"{m.x+1:.3f}" and dict(rows)["Y"] == f"{m.y+1:.3f}"
        result[label + "_hud_rows"] = rows
        assert canvas.grab().save(str(evidence / f"hud-{label}.png"))

    def verify_track_link():
        tracker = context.service("moving_target")
        if tracker.multi is not None:  # multi_target took over M: check the single track in its own mode
            assert tracker.multi_active and tracker.set_multi(False)
        assert not tracker.positions and not tracker.settings["link_sep_picks"]
        panel.close()
        tracker.panel_action.trigger()
        tracker.panel.sep_picks_check.click()
        tracker.panel.close()
        window.activateWindow()
        canvas.setFocus()
        app.processEvents()

        key(Qt.Key.Key_Q, "q")
        assert canvas.is_picking() and "sep_hud" in dict(canvas.hud_rects())
        click(canvas.image_to_widget(QPointF(47.5, window.frame.height - 36.5)))
        measured = api.last()
        point = tracker.positions[window.frame.path]
        assert measured.ok and (point.x, point.y, point.snr) == (measured.x, measured.y, measured.snr)
        sep_marks = list(canvas.overlay("sep_centroid"))
        tracker.new_track()

        key(Qt.Key.Key_M, "m")
        assert canvas.is_picking()
        click(canvas.image_to_widget(QPointF(44.5, window.frame.height - 36.5)))
        marked = api.last()
        point = tracker.positions[window.frame.path]
        assert marked.ok and marked is not measured
        assert (point.x, point.y, point.snr) == (marked.x, marked.y, marked.snr)
        assert dict(canvas.hud("sep_hud").rows)["X"] == f"{point.x + 1:.3f}"
        assert canvas.overlay("sep_centroid") == sep_marks
        result["sepTrackLink"] = {"qRecorded": True, "mUpdatedHud": True}
        tracker.update_settings({"link_sep_picks": False})
        tracker.new_track()

    def verify_multi_target(tracker):
        """In the multi-target mode M and a click start target T1 with its name drawn; Shift+M opens its panel."""
        assert not tracker.targets and not tracker.on
        tracker.mode_action.trigger()  # 多目标模式, as from the context menu
        assert tracker.on and tracker.single.multi_active
        window.activateWindow()
        canvas.setFocus()
        app.processEvents()
        key(Qt.Key.Key_M, "m")
        assert canvas.is_picking()
        click(canvas.image_to_widget(QPointF(46.5, window.frame.height - 37.5)))
        target, = tracker.targets
        point = target.positions[window.frame.path]
        assert target.name == "T1" and point.kind == "click", (target.name, point)
        assert abs(point.x - 45.25) < 0.3 and abs(point.y - 36.75) < 0.3, (point.x, point.y)
        labels = [s.text for s in canvas.overlay("multi_target") if hasattr(s, "text")]
        assert labels == (["T1"] if tracker.labels_supported else []), labels
        rects = dict(canvas.hud_rects())
        assert "multi_target" in rects and "moving_target" not in rects, list(rects)
        assert point.sep["method"] == "extract" and point.sep["flux"] > 0, point.sep
        assert canvas.grab().save(str(evidence / "multi-target.png"))
        key(Qt.Key.Key_M, "M", Qt.KeyboardModifier.ShiftModifier)
        assert tracker.panel is not None and tracker.panel.isVisible()
        assert tracker.panel.target_table.rowCount() == 1
        assert tracker.panel.table_model.COLUMNS[6] == "流量"
        assert tracker.panel.grab().save(str(evidence / "multi-target-panel.png"))
        tracker.panel.close()
        result["multiTarget"] = {"x": point.x, "y": point.y, "flux": point.sep["flux"], "labels": labels,
                                 "mKey": True, "panel": True}

    def verify_image_stack(tool):
        """A opens the panel; stacking the image with itself gives the image back by every method, written to a
        temporary FITS that the frozen viewer would open with itself and --new-window."""
        import sys
        import numpy as np
        from astropy.io import fits
        from astroview_lite.plugins import launch_command
        window.activateWindow()
        canvas.setFocus()
        app.processEvents()
        key(Qt.Key.Key_A, "a")
        panel = tool.panel
        assert panel is not None and panel.isVisible()
        assert "hud-star.fits" in panel.where_label.text(), panel.where_label.text()
        assert panel.grab().save(str(evidence / "image-stack-panel.png"))
        panel.close()
        path, opened = window.frame.path, []
        tool.opener = lambda target: opened.append(target) or True
        image = fits.getdata(path).astype(np.float32)
        methods = {}
        for method in ("mean", "median", "clipped"):
            tool.update_settings({"method": method})
            stacked = tool.stack([path, path], f"acceptance-{method}")
            assert stacked is not None and np.allclose(stacked.data, image), method
            with fits.open(opened[-1]) as hdul:
                assert hdul[0].header["NCOMBINE"] == 2 and np.allclose(hdul[0].data, image)
            methods[method] = opened[-1].name
            opened[-1].unlink()
        program, arguments = launch_command(path)
        assert program == sys.executable and arguments == ["--new-window", str(path)], (program, arguments)
        result["imageStack"] = {"methods": methods, "panel": True, "launch": arguments[0]}

    def verify_altaz_radec(plugin):
        """D and a click solve the star from the header's alt-az pointing; Shift+D opens the settings."""
        window.activateWindow()
        canvas.setFocus()
        app.processEvents()
        key(Qt.Key.Key_D, "d")
        assert canvas.is_picking() and "altaz_radec" in dict(canvas.hud_rects())
        click(canvas.image_to_widget(QPointF(47.5, window.frame.height - 36.5)))
        solved = plugin.current()
        assert solved is not None and solved.how == "SEP 质心", solved
        rows = dict(canvas.hud("altaz_radec").rows)
        assert rows["RA"].startswith(plugin.m.format_ra(solved.ra)), rows
        assert solved.pointing.calibrated and rows["望远镜"].startswith("40CM多波段望远镜"), rows
        shown = context.frame()
        wcs = plugin.wcs(plugin.headers.cards(shown.path, shown.hdu))
        assert wcs is not None and wcs.altaz == solved.pointing, (wcs, solved.pointing)
        assert canvas.grab().save(str(evidence / "altaz-radec.png"))
        key(Qt.Key.Key_D, "D", Qt.KeyboardModifier.ShiftModifier)
        assert plugin.panel is not None and plugin.panel.isVisible()
        assert plugin.panel.grab().save(str(evidence / "altaz-radec-panel.png"))
        plugin.panel.close()
        result["altazRadec"] = {"x": solved.x, "y": solved.y, "ra": solved.ra, "dec": solved.dec, "az": solved.az,
                                "el": solved.el, "status": solved.status, "hudRows": list(rows.items()),
                                "wcsCrval": [float(v) for v in wcs.wcs.crval], "dKey": True, "panel": True}

    def verify_export():
        """Exercise Ctrl+E with real plugin drawings, replacing only the native save chooser."""
        import numpy as np
        from astropy.io import fits
        from PySide6.QtGui import QImage

        host = window._plugin_host
        module = host.get("png_export").module_object
        if not hasattr(module, "ExportDialog"):  # legacy bundle
            return
        saved_dialog = host.save_dialog
        saved = []
        errors = []
        accepted = []

        def choose():
            dialog = app.activeModalWidget()
            try:
                assert isinstance(dialog, module.ExportDialog), dialog
                dialog.format_box.setCurrentIndex(dialog.format_box.findData(fmt))
                dialog.select("marks")
                choices = dialog.options()
                assert choices.fmt == fmt and choices.preserve == (fmt == "fits")
                assert len(choices.layers) >= 3 and all(layer.kind != "hud" for layer in choices.layers)
                if fmt == "fits":
                    assert dialog.grab().save(str(evidence / "export-dialog.png"))
                accepted.append(fmt)
                dialog.accept()
            except Exception:
                errors.append(traceback.format_exc())
                if dialog is not None:
                    dialog.reject()

        try:
            for fmt in ("png", "eps", "fits"):
                # A modal dialog returns focus to the detector panel on the offscreen backend.
                window.activateWindow()
                canvas.setFocus()
                app.processEvents()
                dest = evidence / ("export-marks." + fmt)
                host.save_dialog = lambda *_: str(dest)
                QTimer.singleShot(20, choose)
                key(Qt.Key.Key_E, "e", Qt.KeyboardModifier.ControlModifier)
                assert not errors and fmt in accepted and dest.is_file(), (fmt, errors, canvas.toast())
                saved.append(fmt)
        finally:
            host.save_dialog = saved_dialog
        png = QImage(str(evidence / "export-marks.png")).convertToFormat(QImage.Format.Format_RGB888)
        assert not png.isNull()
        rows = np.frombuffer(png.constBits(), np.uint8).reshape(png.height(), png.bytesPerLine())
        rgb = rows[:, :png.width() * 3].reshape(png.height(), png.width(), 3)
        assert np.any(rgb[:, :, 0] != rgb[:, :, 2])
        assert (evidence / "export-marks.eps").read_bytes().startswith(b"%!PS-Adobe-3.0 EPSF-3.0")
        with fits.open(evidence / "export-marks.fits", checksum=True) as hdus:
            assert hdus[0].verify_checksum() == hdus[1].verify_checksum() == 1
            np.testing.assert_array_equal(hdus[0].data, context.frame().data)
            np.testing.assert_array_equal(hdus["DISPLAY"].data, rgb[::-1].transpose(2, 0, 1))
            result["displayExport"] = dict(formats=saved, layers=hdus["DISPLAY"].header["AVNLAYER"],
                                           matchesPng=True, matchesOriginal=True)

    def verify_auto_detect(tool):
        """Run the real worker and Qt callbacks in the frozen process, including the SEP extension."""
        import numpy as np
        from astropy.io import fits
        folder = report_file.parent / "blind"
        folder.mkdir()
        yy, xx = np.mgrid[:100, :140]
        paths = []
        for i in range(8):
            data = np.random.default_rng(42 + i).normal(100, 2, xx.shape)
            for x, y in ((100, 30), (20 + 6 * i, 20 + 3 * i), (110 - 4 * i, 82 - 2 * i)):
                data += 140 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / 4)
            paths.append(folder / f"scan-{i}.fits")
            header = fits.Header({"DATE-AVG": f"2026-12-01T00:00:0{i}",
                                  "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN",
                                  "CRVAL1": 359.999, "CRVAL2": 45.0, "CRPIX1": 70.0, "CRPIX2": 50.0,
                                  "CDELT1": -0.001, "CDELT2": 0.001})
            fits.writeto(paths[-1], data.astype("f4"), header)

        def start():
            if window.frame is None or window.frame.path != paths[0]:
                later(start)
                return
            window.activateWindow()
            canvas.setFocus()
            app.processEvents()
            key(Qt.Key.Key_M, "m", Qt.KeyboardModifier.ControlModifier)
            p = tool.panel
            assert p is not None and p.isVisible() and p.start_button.isEnabled()
            p.start_button.click()
            later(check)

        def check():
            p = tool.panel
            if p.future is not None:
                later(check)
                return
            assert p.result and p.tracks.rowCount() == 2 and p.points.rowCount() == 8, p.status.text()
            assert "WCS" in p.result.method and all(t.sky_note == "有偏移" for t in p.result.tracks)
            speeds = sorted(t.speed for t in p.result.tracks)
            np.testing.assert_allclose(speeds, np.sqrt([20., 45.]), atol=0.05, rtol=0)
            assert len(canvas.overlay("auto_detect")) == 3
            assert p.grab().save(str(evidence / "auto-detect.png"))
            assert canvas.grab().save(str(evidence / "auto-detect-frame.png"))
            verify_export()
            path = folder / "candidates.csv"
            p.context.ask_save_path = lambda *_: path
            p.export.click()
            assert len(path.read_text(encoding="utf-8-sig").splitlines()) == 17
            before = len(tool.multi.targets)
            p.add.click()
            assert len(tool.multi.targets) == before + 1 and len(tool.multi.active.positions) == 8
            tool.multi.panel.close()
            p.close()
            assert not canvas.overlay("auto_detect")
            result["autoDetect"] = dict(speeds=speeds, frames=8, candidates=2, exported=16, transferred=8)
            result["ok"] = True
            finish()

        window.open_paths(paths)
        later(start)

    def after_edit():
        if api.last().params["detect_sigma"] != 2:
            later(after_edit)
            return
        assert len(canvas.overlay("sep_centroid")) == 1
        record("edited")
        assert panel.grab().save(str(evidence / "parameters-2sigma.png"))
        panel.close()
        window.activateWindow()
        canvas.setFocus()
        app.processEvents()
        try:  # only bundles that ship hud_manager; plugin_acceptance.py then requires this check
            manager = context.service("hud_manager")
        except LookupError:
            manager = None
        try:  # likewise multi_target (0.3.2 bundles)
            multi = context.service("multi_target")
        except LookupError:
            multi = None
        try:  # and image_stack (0.3.3 bundles)
            stacker = context.service("image_stack")
        except LookupError:
            stacker = None
        try:  # and altaz_radec (0.3.4 bundles from moving_target 1.5.0)
            altaz = context.service("altaz_radec")
        except LookupError:
            altaz = None
        if manager is not None:
            ctx_menu = window.context_menu(QPoint(10, 10))
            top_actions = [a for a in ctx_menu.actions() if not a.isSeparator()]
            top_texts = [a.text() for a in top_actions]
            assert "HUD 管理" in top_texts and "SEP HUD" not in top_texts and "移动目标 HUD" not in top_texts, top_texts
            assert "赤经赤纬 HUD" not in top_texts, top_texts
            assert "文件" in top_texts and "视图与调整" in top_texts and "插件管理" in top_texts, top_texts
            for action in top_actions:
                if action.menu() is not None:
                    assert not any(sub.menu() is not None for sub in action.menu().actions()), action.text()
            ctx_menu.deleteLater()
            huds = {"sep_hud", "moving_target"} | ({"altaz_radec"} if altaz is not None else set())
            assert {e.plugin_id for e in manager.entries()} == huds  # multi_target shares moving_target's
            key(Qt.Key.Key_W, "W", Qt.KeyboardModifier.ShiftModifier)
            assert manager.is_collapsed() and "sep_hud" not in dict(canvas.hud_rects())
            key(Qt.Key.Key_W, "W", Qt.KeyboardModifier.ShiftModifier)
            assert (not manager.is_collapsed()) and "sep_hud" in dict(canvas.hud_rects())
            key(Qt.Key.Key_W, "W", Qt.KeyboardModifier.ShiftModifier)
            assert manager.is_collapsed()
            key(Qt.Key.Key_Q, "q")
            assert (not manager.is_collapsed()) and "sep_hud" in dict(canvas.hud_rects()) and canvas.is_picking()
            key(Qt.Key.Key_Escape, "")
            result["hudManager"] = {"entries": [e.plugin_id for e in manager.entries()], "folded": True,
                                    "collapseRestored": True, "qRestored": True}
        verify_track_link()
        if multi is not None:
            verify_multi_target(multi)
        if stacker is not None:
            verify_image_stack(stacker)
        if altaz is not None:
            verify_altaz_radec(altaz)
        try:
            detector = context.service("auto_detect")
        except LookupError:
            pass
        else:
            verify_auto_detect(detector)
            return
        result["ok"] = True
        finish()

    def show_parameters():
        nonlocal panel
        hud = dict(canvas.hud_rects())["sep_hud"]
        click(hud.center())
        panels = [w for w in app.topLevelWidgets() if w.windowTitle() == "SEP 参数" and w.isVisible()]
        assert len(panels) == 1, [w.windowTitle() for w in app.topLevelWidgets()]
        panel = panels[0]
        assert not panel.isModal()
        control = panel.controls["detect_sigma"]
        assert control.value() == 3
        assert panel.grab().save(str(evidence / "parameters-3sigma.png"))
        control.setValue(2.)
        later(after_edit)

    def measure_star():
        if window.frame is None or not window.isActiveWindow():
            window.activateWindow()
            later(measure_star)
            return
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc"
        if font.exists():
            families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(font)))
            if families:
                app.setFont(QFont(families[0], 10))
        window.resize(1100, 800)
        canvas.setFocus()
        assert not dict(canvas.hud_rects()).get("sep_hud")
        key(Qt.Key.Key_Q, "q")
        assert canvas.is_picking()
        assert "sep_hud" in dict(canvas.hud_rects())
        click(canvas.image_to_widget(QPointF(47.5, window.frame.height - 36.5)))
        assert api.last().ok and len(canvas.overlay("sep_centroid")) == 1
        record("default")
        later(show_parameters)

    later(measure_star, 100)
