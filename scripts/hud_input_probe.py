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
