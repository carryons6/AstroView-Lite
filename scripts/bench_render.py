"""Windows render benchmarks, each sample in its own process (see --help)."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from time import perf_counter


def memory_mib():
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in
            ("peak", "current", "peak_pool", "pool", "peak_nonpaged", "nonpaged",
             "pagefile", "peak_pagefile")]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(
            wintypes.HANDLE(-1), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError()
    return tuple(round(n / 2**20, 2) for n in (counters.current, counters.peak))


def fixture(directory, size):
    return directory / str(size) / "gradient.fits"


def prepare(directory, cases):
    import numpy as np
    from astropy.io import fits

    for size in (4096, 8192):
        if str(size) not in cases:
            continue
        path = fixture(directory, size)
        if not path.exists():
            path.parent.mkdir(exist_ok=True, parents=True)
            axis = np.arange(size, dtype=np.float32)
            fits.writeto(path, axis[None, :] + (axis[:, None] % 1024))


def measure(source, directory, case):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, str(source.resolve()))
    import numpy as np
    import PySide6
    from PySide6.QtCore import QSettings, QTimer, qVersion
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication
    from astroview_lite import display

    report = dict(case=case, python=platform.python_version(), numpy=np.__version__,
                  qt=qVersion(), pyside=PySide6.__version__, platform=platform.platform())
    if case == "pyramid":
        image = QImage(8192, 8192, QImage.Format.Format_Grayscale8)
        image.fill(127)
        report["start_mib"] = memory_mib()[0]
        start = perf_counter()
        levels = display._indexed(display.build_pyramid(image))
        report["seconds"] = perf_counter() - start
        assert levels[-1].pixelColor(0, 0).red() == 127
    elif case in ("base-storage", "sparse"):
        from astroview_lite.loader import Frame

        data = np.empty((8192, 8192), np.float32)
        if case == "sparse":
            data.fill(np.nan)
            data[-1, -1] = 123
            report["start_mib"] = memory_mib()[0]
            start = perf_counter()
            sample = display.sample_pixels(data)
            report["seconds"] = perf_counter() - start
            assert sample.tolist() == [123]
        else:
            data.fill(127)
            frame = Frame(Path("memory.fits"), "fits", 8192, 8192, "float32", data=data)
            frame.sample = np.array([127.0])
            pyramid = display.build_pyramid

            def at_pyramid_entry(*args, **kwargs):
                report["base_ready_mib"] = memory_mib()[0]
                return pyramid(*args, **kwargs)

            display.build_pyramid = at_pyramid_entry
            report["start_mib"] = memory_mib()[0]
            start = perf_counter()
            rendered = display.render_frame(frame, display.DisplaySettings(limits=(0.0, 255.0)))
            report["seconds"] = perf_counter() - start
            assert rendered.levels[0].pixelColor(0, 0).red() == 127
    else:
        from astroview_lite.canvas import ImageCanvas
        from astroview_lite.window import MainWindow

        app = QApplication([])
        path = fixture(directory, int(case)).resolve()
        for name in ("render", "build_pyramid"):
            func = getattr(display, name)

            def timed(*args, _func=func, _name=name, **kwargs):
                begin = perf_counter()
                result = _func(*args, **kwargs)
                report[_name + "_seconds"] = perf_counter() - begin
                return result

            setattr(display, name, timed)

        original_paint = ImageCanvas.paintEvent

        def paint(canvas, event):
            original_paint(canvas, event)
            if canvas._levels and "seconds" not in report:
                report["seconds"] = perf_counter() - start
                QTimer.singleShot(0, app.quit)

        ImageCanvas.paintEvent = paint
        with tempfile.TemporaryDirectory() as temp:
            window = MainWindow(QSettings(str(Path(temp) / "settings.ini"),
                                          QSettings.Format.IniFormat))
            window.resize(900, 600)
            window.show()
            app.processEvents()
            report["start_mib"] = memory_mib()[0]
            start = perf_counter()
            window.open_paths([path])
            QTimer.singleShot(90_000, app.quit)
            app.exec()
            if "seconds" not in report:
                raise RuntimeError(f"No FITS paint for {path}")
            report["end_mib"], report["peak_mib"] = memory_mib()
            window.close()
        from importlib.metadata import version
        report["astropy"] = version("astropy")
    if "peak_mib" not in report:
        report["end_mib"], report["peak_mib"] = memory_mib()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("src"))
    parser.add_argument("--fixtures", type=Path,
                        default=Path("artifacts/measurements-20261207/fits"))
    parser.add_argument("--repeat", type=int, default=3)
    cases = ("pyramid", "4096", "8192", "base-storage", "sparse")
    parser.add_argument("--case", choices=cases, help="Run one worker directly")
    parser.add_argument("--cases", choices=cases, nargs="+", default=cases[:3])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.case:
        print(json.dumps(measure(args.source, args.fixtures, args.case)))
        return
    if "4096" in args.cases or "8192" in args.cases:
        prepare(args.fixtures, args.cases)
    results = []
    for case in args.cases:
        for _ in range(args.repeat):
            if case in ("4096", "8192"):
                with fixture(args.fixtures, int(case)).open("rb") as stream:
                    while stream.read(1024 * 1024):
                        pass  # Warm the filesystem cache outside the measured process.
            command = [sys.executable, __file__, "--source", str(args.source),
                       "--fixtures", str(args.fixtures), "--case", case]
            raw = subprocess.check_output(command, text=True)
            result = json.loads(raw)
            results.append(result)
            print(json.dumps(result), flush=True)
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
