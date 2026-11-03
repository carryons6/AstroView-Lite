import os
from pathlib import Path
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def application() -> QApplication:
    return QApplication.instance() or QApplication([])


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
