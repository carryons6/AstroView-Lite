"""Reproducible benchmarks for Task B (Gemini4 Neon):
1. Single PNG startup -> first painted frame & folder-ready time (small dir vs 5,000-file dir)
2. Stretch-switch latency & peak working set while read-ahead is loading a large FITS image.

Each trial runs in a fresh child process so Astropy import state and OS PeakWorkingSetSize
are isolated per measurement.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def memory_mib() -> dict[str, float]:
    counters = PROCESS_MEMORY_COUNTERS_EX()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    handle = kernel32.GetCurrentProcess()
    if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        return {"working_set_mib": -1.0, "peak_working_set_mib": -1.0, "private_mib": -1.0}
    return {
        "working_set_mib": round(counters.WorkingSetSize / (1024 * 1024), 2),
        "peak_working_set_mib": round(counters.PeakWorkingSetSize / (1024 * 1024), 2),
        "private_mib": round(counters.PrivateUsage / (1024 * 1024), 2),
    }


def worker_png(png_path: Path, expected_count: int) -> dict:
    t_proc_start = time.perf_counter()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import QEvent, QObject, QSettings, QTimer
    from astroview_lite.app import create_application
    from astroview_lite.window import MainWindow

    app = create_application()
    with tempfile.TemporaryDirectory() as tmp:
        settings = QSettings(str(Path(tmp) / "settings.ini"), QSettings.Format.IniFormat)
        t_win_start = time.perf_counter()
        window = MainWindow(settings)
        window.resize(900, 700)
        window.show()

        state = {
            "t_open": None,
            "t_frame_changed": None,
            "t_first_paint": None,
            "t_folder_ready": None,
            "astropy_imported_at_first_paint": None,
            "files_at_first_paint": None,
        }

        class PaintProbe(QObject):
            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Paint and window.canvas.has_image():
                    if state["t_first_paint"] is None:
                        state["t_first_paint"] = time.perf_counter()
                        state["astropy_imported_at_first_paint"] = "astropy" in sys.modules
                        state["files_at_first_paint"] = len(window._files)
                return False

        probe = PaintProbe(window)
        window.canvas.installEventFilter(probe)

        def on_frame():
            if state["t_frame_changed"] is None and window.frame is not None:
                state["t_frame_changed"] = time.perf_counter()
                window.canvas.repaint()
                if state["t_first_paint"] is None and window.canvas.has_image():
                    state["t_first_paint"] = time.perf_counter()
                    state["astropy_imported_at_first_paint"] = "astropy" in sys.modules
                    state["files_at_first_paint"] = len(window._files)

        window.frameChanged.connect(on_frame)

        def check_done():
            if state["t_folder_ready"] is None and len(window._files) >= expected_count:
                state["t_folder_ready"] = time.perf_counter()
            if state["t_first_paint"] is not None and state["t_folder_ready"] is not None:
                app.quit()

        if hasattr(window, "folderReady"):
            window.folderReady.connect(check_done)

        poll = QTimer(window)
        poll.setInterval(2)
        poll.timeout.connect(check_done)
        poll.start()

        QTimer.singleShot(30_000, app.quit)

        def do_open():
            state["t_open"] = time.perf_counter()
            window.open_paths([png_path])
            if len(window._files) >= expected_count and state["t_folder_ready"] is None:
                state["t_folder_ready"] = time.perf_counter()

        QTimer.singleShot(0, do_open)
        app.exec()

        mem = memory_mib()
        final_files = len(window._files)
        window.close()

    t_open = state["t_open"] or t_win_start
    return {
        "proc_to_first_paint_ms": round((state["t_first_paint"] - t_proc_start) * 1000, 2) if state["t_first_paint"] else None,
        "open_to_first_paint_ms": round((state["t_first_paint"] - t_open) * 1000, 2) if state["t_first_paint"] else None,
        "open_to_frame_changed_ms": round((state["t_frame_changed"] - t_open) * 1000, 2) if state["t_frame_changed"] else None,
        "open_to_folder_ready_ms": round((state["t_folder_ready"] - t_open) * 1000, 2) if state["t_folder_ready"] else None,
        "proc_to_folder_ready_ms": round((state["t_folder_ready"] - t_proc_start) * 1000, 2) if state["t_folder_ready"] else None,
        "astropy_imported_at_first_paint": state["astropy_imported_at_first_paint"],
        "files_at_first_paint": state["files_at_first_paint"],
        "final_files": final_files,
        **mem,
    }


def worker_stretch_during_readahead(dir_path: Path, rapid_count: int = 1) -> dict:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    import threading
    from PySide6.QtCore import QSettings, QTimer
    from astroview_lite.app import create_application
    from astroview_lite import pipeline as pipeline_module
    from astroview_lite.window import MainWindow

    a_path = (dir_path / "f1.fits").resolve()
    b_path = (dir_path / "f2.fits").resolve()

    readahead_started = threading.Event()
    real_load = pipeline_module.load
    load_counts = {"f1.fits": 0, "f2.fits": 0}

    def wrapped_load(path, *args, **kwargs):
        name = Path(path).name
        load_counts[name] = load_counts.get(name, 0) + 1
        if Path(path).resolve() == b_path:
            readahead_started.set()
        return real_load(path, *args, **kwargs)

    pipeline_module.load = wrapped_load

    app = create_application()
    with tempfile.TemporaryDirectory() as tmp:
        settings = QSettings(str(Path(tmp) / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(settings)
        window.resize(900, 700)
        window.show()

        state = {
            "phase": "open_a",
            "t_switch": None,
            "t_painted": None,
            "final_stretch": None,
            "mem_before_switch": None,
        }

        def trigger_stretch():
            if state["phase"] != "wait_readahead":
                return
            state["phase"] = "switching"
            state["mem_before_switch"] = memory_mib()
            stretches = ["asinh"] if rapid_count == 1 else ["sqrt", "log", "asinh"]
            state["t_switch"] = time.perf_counter()
            for name in stretches:
                idx = window.stretch_combo.findData(name)
                window.stretch_combo.setCurrentIndex(idx)

        def on_frame():
            if state["phase"] == "open_a" and window.frame is not None and window.frame.path == a_path:
                window.canvas.repaint()
                state["phase"] = "wait_readahead"
                poll = QTimer(window)
                poll.setInterval(2)

                def wait_ra():
                    if readahead_started.is_set():
                        poll.stop()
                        trigger_stretch()

                poll.timeout.connect(wait_ra)
                poll.start()
            elif state["phase"] == "switching":
                window.canvas.repaint()
                state["t_painted"] = time.perf_counter()
                state["final_stretch"] = window.display_settings().stretch
                state["phase"] = "done"
                QTimer.singleShot(200, app.quit)

        window.frameChanged.connect(on_frame)
        QTimer.singleShot(60_000, app.quit)
        QTimer.singleShot(0, lambda: window.open_paths([a_path]))
        app.exec()

        mem_after = memory_mib()
        failed_count = len(window._pipeline._failed)
        window.close()

    return {
        "stretch_switch_to_paint_ms": round((state["t_painted"] - state["t_switch"]) * 1000, 2) if state["t_painted"] and state["t_switch"] else None,
        "final_stretch": state["final_stretch"],
        "load_counts": load_counts,
        "failed_count": failed_count,
        "mem_before_switch": state["mem_before_switch"],
        "mem_after": mem_after,
    }


def run_child(mode: str, *extra: str) -> dict:
    cmd = [sys.executable, __file__, "--worker", mode, *extra]
    out = subprocess.check_output(cmd, text=True)
    return json.loads(out)


def summarize(trials: list[dict], keys: list[str]) -> dict:
    summary = {}
    for k in keys:
        vals = [t[k] for t in trials if t.get(k) is not None]
        if vals:
            summary[k] = {
                "median": round(statistics.median(vals), 2),
                "min": round(min(vals), 2),
                "max": round(max(vals), 2),
                "samples": vals,
            }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=["png", "stretch"])
    parser.add_argument("args", nargs="*")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--fits-size", type=int, default=4096)
    parser.add_argument("--also-8k", action="store_true")
    parser.add_argument("--out", type=Path)
    ns = parser.parse_args()

    if ns.worker == "png":
        res = worker_png(Path(ns.args[0]), int(ns.args[1]))
        print(json.dumps(res))
        return 0
    if ns.worker == "stretch":
        res = worker_stretch_during_readahead(Path(ns.args[0]), int(ns.args[1]))
        print(json.dumps(res))
        return 0

    import numpy as np
    from astropy.io import fits
    import PySide6
    from PySide6 import QtCore
    from PySide6.QtGui import QColor, QImage

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    report = {
        "env": {
            "python": sys.version,
            "pyside6": PySide6.__version__,
            "qt": QtCore.qVersion(),
            "numpy": np.__version__,
            "astropy": __import__("astropy").__version__,
            "cpu_count": os.cpu_count(),
            "repeats": ns.repeats,
            "fs_cache_note": "Temp directories created on local SSD right before measurement (warm OS page cache); each trial runs in a fresh Python child process (cold Python/Astropy import state).",
        },
        "png_small_dir": {},
        "png_5000_dir": {},
        "stretch_during_readahead": {},
    }

    with tempfile.TemporaryDirectory(prefix="astroview_bench_") as root_str:
        root = Path(root_str)
        img = QImage(512, 512, QImage.Format.Format_RGB32)
        img.fill(QColor(30, 80, 140))

        small_dir = root / "small"
        small_dir.mkdir()
        small_png = small_dir / "target.png"
        img.save(str(small_png))

        big_dir = root / "dir_5000"
        big_dir.mkdir()
        big_png = big_dir / "target.png"
        img.save(str(big_png))
        for i in range(4999):
            (big_dir / f"frame_{i:04d}.fits").write_bytes(b"")

        small_trials = [run_child("png", str(small_png), "1") for _ in range(ns.repeats)]
        big_trials = [run_child("png", str(big_png), "5000") for _ in range(ns.repeats)]

        png_keys = [
            "proc_to_first_paint_ms",
            "open_to_first_paint_ms",
            "open_to_folder_ready_ms",
            "proc_to_folder_ready_ms",
            "peak_working_set_mib",
        ]
        report["png_small_dir"] = {
            "summary": summarize(small_trials, png_keys),
            "astropy_imported_at_first_paint": [t["astropy_imported_at_first_paint"] for t in small_trials],
            "files_at_first_paint": [t["files_at_first_paint"] for t in small_trials],
            "trials": small_trials,
        }
        report["png_5000_dir"] = {
            "summary": summarize(big_trials, png_keys),
            "astropy_imported_at_first_paint": [t["astropy_imported_at_first_paint"] for t in big_trials],
            "files_at_first_paint": [t["files_at_first_paint"] for t in big_trials],
            "trials": big_trials,
        }

        sizes = [ns.fits_size] + ([8192] if ns.also_8k and ns.fits_size != 8192 else [])
        rng = np.random.default_rng(42)
        for side in sizes:
            fdir = root / f"fits_{side}"
            fdir.mkdir()
            data1 = rng.normal(1000.0, 25.0, (side, side)).astype(np.float32)
            data2 = rng.normal(2000.0, 40.0, (side, side)).astype(np.float32)
            fits.PrimaryHDU(data1).writeto(fdir / "f1.fits")
            fits.PrimaryHDU(data2).writeto(fdir / "f2.fits")
            del data1, data2

            single_trials = [run_child("stretch", str(fdir), "1") for _ in range(ns.repeats)]
            rapid_trials = [run_child("stretch", str(fdir), "3") for _ in range(3)]
            report["stretch_during_readahead"][f"{side}x{side}_float32"] = {
                "single_switch_summary": summarize(
                    [{"ms": t["stretch_switch_to_paint_ms"], "peak_mib": t["mem_after"]["peak_working_set_mib"]} for t in single_trials],
                    ["ms", "peak_mib"],
                ),
                "rapid_3x_switch_summary": summarize(
                    [{"ms": t["stretch_switch_to_paint_ms"], "peak_mib": t["mem_after"]["peak_working_set_mib"]} for t in rapid_trials],
                    ["ms", "peak_mib"],
                ),
                "single_trials": single_trials,
                "rapid_trials": rapid_trials,
            }

    text = json.dumps(report, indent=2, ensure_ascii=False)
    if ns.out:
        ns.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
