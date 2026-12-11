import os
from pathlib import Path
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def write_field_exit_sequence(folder: Path) -> list[Path]:
    """Two sources in eight FITS frames. A leaves, re-enters, then both are outside the final frame."""
    from astropy.io import fits
    import numpy as np

    folder.mkdir()
    paths = []
    for i, width in enumerate((80, 80, 80, 43, 43, 96, 55, 12)):
        yy, xx = np.mgrid[:48, :width]
        data = np.random.default_rng(i).normal(100, 1, (48, width))
        for x, y in ((20 + 8 * i, 16), (12 + i, 32)):
            if x < width:
                data += 500 * np.exp(-((xx - x)**2 + (yy - y)**2) / 4.5)
        if 20 + 8 * i >= width:
            data += 1200 * np.exp(-((xx - (width - 3))**2 + (yy - 16)**2) / 4.5)
        path = folder / f"field_{i}.fits"
        fits.writeto(path, data.astype(np.float32))
        paths.append(path)
    return paths


def wait_for(signal, timeout_ms: int = 20_000) -> bool:
    """Run the event loop until ``signal`` fires; False on timeout."""
    loop = QEventLoop()
    fired = []

    def handler(*args):
        fired.append(True)
        loop.quit()

    signal.connect(handler)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    signal.disconnect(handler)
    return bool(fired)


def wait_until(predicate, timeout_ms: int = 20_000) -> bool:
    """Process events until ``predicate()`` is true; False on timeout."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if predicate():
            return True
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.005)
    return bool(predicate())
