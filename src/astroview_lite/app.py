from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication

from . import APP_NAME, __version__

ASSETS = Path(__file__).resolve().parent / "assets"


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
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--smoke-test", metavar="REPORT_JSON", help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args(argv)
    if args.smoke_test:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    app = create_application()
    from .window import MainWindow  # after QApplication exists

    if args.smoke_test:
        return run_smoke_test(Path(args.smoke_test))
    window = MainWindow()
    window.show()
    if args.paths:
        QTimer.singleShot(0, lambda: window.open_paths([Path(p) for p in args.paths]))
    return app.exec()


def run_smoke_test(report: Path) -> int:
    """Open a generated FITS file headlessly; used to verify packaged builds."""
    import numpy as np
    from astropy.io import fits
    from PySide6.QtCore import QSettings
    from .window import MainWindow

    result = {"ok": False}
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
            result.update(
                loaded=frame is not None and frame.width == 96 and frame.height == 64,
                compressedHdu=frame is not None and frame.hdu_index == 1,
                wcs=frame is not None and frame.wcs is not None,
                cubeListed=frame is not None and any(h.planes == 2 for h in frame.hdus),
                rendered=len(colors) > 3,
            )
            result["ok"] = all(result[k] for k in ("loaded", "compressedHdu", "wcs", "cubeListed", "rendered"))
            window.close()
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
