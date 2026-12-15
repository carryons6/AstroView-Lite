from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from PySide6.QtCore import QEventLoop, QSettings, QTimer
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication

from . import APP_NAME, __version__

ASSETS = Path(__file__).resolve().parent / "assets"
PORTABLE_SETTINGS = "AstroViewLite.ini"
INSTANCE_ENV = "ASTROVIEW_LITE_INSTANCE"  # overrides the single-instance name (tests)
REPORT_TIMEOUT_MS = 60_000


def portable_settings() -> QSettings | None:
    """Settings for the portable (frozen) build: an INI file beside the executable.

    None means "use the default location" (the registry on Windows): when
    running from source, or when the folder is not writable, e.g. Program Files.
    """
    if not getattr(sys, "frozen", False):
        return None
    path = Path(sys.executable).resolve().with_name(PORTABLE_SETTINGS)
    try:
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError:
        return None
    return QSettings(str(path), QSettings.Format.IniFormat)


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    text, dim = QColor(222, 222, 226), QColor(115, 115, 122)
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: QColor(38, 38, 42),
        QPalette.ColorRole.WindowText: text,
        QPalette.ColorRole.Base: QColor(28, 28, 31),
        QPalette.ColorRole.AlternateBase: QColor(38, 38, 42),
        QPalette.ColorRole.ToolTipBase: QColor(48, 48, 53),
        QPalette.ColorRole.ToolTipText: text,
        QPalette.ColorRole.Text: text,
        QPalette.ColorRole.Button: QColor(50, 50, 55),
        QPalette.ColorRole.ButtonText: text,
        QPalette.ColorRole.Highlight: QColor(58, 120, 204),
        QPalette.ColorRole.HighlightedText: QColor(255, 255, 255),
        QPalette.ColorRole.Link: QColor(100, 160, 240),
        QPalette.ColorRole.PlaceholderText: dim,
    }
    for role, color in roles.items():
        palette.setColor(role, color)
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, dim)
    app.setPalette(palette)
    app.setStyleSheet(
        "QToolBar { border: none; spacing: 2px; padding: 3px 6px; }"
        "QToolBar QToolButton { padding: 3px 8px; }"
        "QStatusBar::item { border: none; }"
    )


def create_application() -> QApplication:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("AstroView")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(QIcon(str(ASSETS / "icon.ico")))
    apply_theme(app)
    return app


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None:  # windowed executable: argparse still needs a stream
        sys.stdout = sys.stderr = open(os.devnull, "w")
    parser = argparse.ArgumentParser(prog="astroview-lite", description=f"{APP_NAME} — FITS 与图像查看器")
    parser.add_argument("paths", nargs="*", help="要打开的图像文件或文件夹")
    parser.add_argument("--new-window", action="store_true",
                        help="总是新开一个窗口（默认交给已打开的窗口）")
    parser.add_argument("--safe-mode", action="store_true",
                        help="安全模式：不加载插件，并总是新开一个窗口")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--updated", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--update-failed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--smoke-test", metavar="REPORT_JSON", help=argparse.SUPPRESS)
    # Acceptance tests: write what the first shown image was, then quit.
    parser.add_argument("--report-shown", metavar="REPORT_JSON", help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args(argv)
    if args.smoke_test:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    app = create_application()
    if args.smoke_test:
        return run_smoke_test(Path(args.smoke_test))

    server = None
    if not (args.new_window or args.safe_mode):
        from .instance import claim_or_forward
        # Checked before the heavy imports and the plugins, so a second launch exits quickly.
        forwarded, server = claim_or_forward([str(Path(p).resolve()) for p in args.paths],
                                             os.environ.get(INSTANCE_ENV) or None)
        if forwarded:
            return 0

    from .window import MainWindow  # after QApplication exists
    settings = portable_settings()
    window = MainWindow(settings)
    if server is not None:
        server.pathsReceived.connect(window.open_from_instance)
    window.show()
    if args.paths:
        QTimer.singleShot(0, lambda: window.open_paths([Path(p) for p in args.paths]))
    plugins = None
    if args.safe_mode:
        QTimer.singleShot(0, lambda: window.canvas.show_toast("安全模式：未加载插件", 4000))
    else:
        from .plugins import start_plugins
        plugins = start_plugins(window, settings)  # loads after the file request above
        window.set_plugin_host(plugins)
    if args.updated or args.update_failed:
        notice = f"已更新到 {__version__}" if args.updated else f"更新失败，已恢复 {__version__}"
        if args.safe_mode:
            notice += "（安全模式）"
        QTimer.singleShot(300, lambda: window.canvas.show_toast(notice, 5500))
    if args.report_shown:
        report_when_shown(window, plugins, Path(args.report_shown), safe_mode=args.safe_mode)
    try:
        return app.exec()
    finally:
        if server is not None:
            server.close()
        if settings is not None:
            settings.sync()  # values saved on close may not have been flushed yet


def report_when_shown(window, plugins, report: Path, *, safe_mode: bool) -> None:
    """Write the first frame shown (or a timeout) to ``report`` as JSON, then quit."""
    def finish(timed_out: bool = False) -> None:
        if report.exists():
            return
        frame = window.frame
        result = {"ok": frame is not None and not timed_out, "timedOut": timed_out,
                  "safeMode": safe_mode, "pid": os.getpid(),
                  "path": str(frame.path) if frame is not None else None,
                  "size": [frame.width, frame.height] if frame is not None else None,
                  "plugins": plugins.loaded() if plugins is not None else [],
                  "pluginActions": [a.text() for a in window.plugin_actions]}
        report.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        window.close()
        QApplication.quit()

    # Let the plugins load (they are queued behind the file request) before reporting.
    window.frameChanged.connect(lambda: QTimer.singleShot(200, finish))
    QTimer.singleShot(REPORT_TIMEOUT_MS, lambda: finish(timed_out=True))


def run_smoke_test(report: Path) -> int:
    """Open a generated FITS file headlessly; used to verify packaged builds."""
    import numpy as np
    from astropy.io import fits
    from .window import MainWindow

    result = {"ok": False, "version": __version__}
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "smoke.fits"
            yy, xx = np.mgrid[0:64, 0:96]
            data = (1000 * np.exp(-((xx - 40) ** 2 + (yy - 20) ** 2) / 20.0) + 10).astype(np.float32)
            header = fits.Header({"CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "CRVAL1": 150.0,
                                  "CRVAL2": 2.0, "CRPIX1": 48.0, "CRPIX2": 32.0,
                                  "CDELT1": -0.0003, "CDELT2": 0.0003})
            fits.HDUList([fits.PrimaryHDU(), fits.CompImageHDU(data, header),
                          fits.ImageHDU(np.stack([data, 2 * data]))]).writeto(path)
            window = MainWindow(QSettings(str(Path(folder) / "settings.ini"), QSettings.Format.IniFormat))
            window.resize(800, 600)
            window.show()
            loop = QEventLoop()
            window.frameChanged.connect(loop.quit)
            QTimer.singleShot(60_000, loop.quit)
            window.open_paths([path])
            loop.exec()
            frame = window.frame
            shot = window.canvas.grab().toImage()
            colors = {shot.pixel(x, y) for x in range(0, shot.width(), 7) for y in range(0, shot.height(), 7)}
            window.close()
            # Single-instance hand-over needs QtNetwork in the frozen build. The
            # "second launch" runs on a thread while this one serves events.
            import threading
            from .instance import InstanceServer, forward
            name = f"AstroViewLiteSmoke-{os.getpid()}"
            server = InstanceServer(name)
            received, sent = [], []
            server.pathsReceived.connect(received.append)
            if server.listen():
                client = threading.Thread(target=lambda: sent.append(forward([str(path)], name, reply_ms=500)),
                                          daemon=True)
                client.start()
                deadline = time.monotonic() + 20
                while (client.is_alive() or not received) and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.01)
            server.close()
            result.update(
                loaded=frame is not None and frame.width == 96 and frame.height == 64,
                compressedHdu=frame is not None and frame.hdu_index == 1,
                wcs=frame is not None and frame.wcs is not None,
                cubeListed=frame is not None and any(h.planes == 2 for h in frame.hdus),
                rendered=len(colors) > 3,
                singleInstance=sent == [True] and received == [[str(path)]],
            )
            checks = ["loaded", "compressedHdu", "wcs", "cubeListed", "rendered", "singleInstance"]
            if getattr(sys, "frozen", False):
                # The portable build keeps its settings beside the executable.
                ini = Path(sys.executable).resolve().with_name(PORTABLE_SETTINGS)
                existed = ini.exists()
                settings = portable_settings()
                result["portableSettings"] = (settings is not None
                                              and Path(settings.fileName()).resolve() == ini)
                del settings
                if not existed:
                    ini.unlink(missing_ok=True)  # don't ship an empty settings file
                checks.append("portableSettings")
            result["ok"] = all(result[k] for k in checks)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
