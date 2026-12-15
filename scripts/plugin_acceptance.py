"""Acceptance check of the plugin pilot against the portable build (separate processes).

  python scripts/plugin_acceptance.py --plugins-zip PATH [--exe PATH] [--portable-zip PATH]

1. Creates a temporary portable deployment from the supplied executable and its
   _internal runtime. Installs the entire separate plugin ZIP in that
   deployment and starts a normal instance; it claims the single-instance name.
2. A normal launch with --new-window loads every plugin in the bundle. The
   bundle must contain the six core plugins; optional ones (hud_manager, 0.3.1+;
   multi_target, 0.3.2+; image_stack, 0.3.3+; altaz_radec, 0.3.4+; auto_detect, 0.3.7+;
   layer-aware export, 0.3.8+) add their own
   actions and checks, so older bundles can still be checked.
3. With the normal instance running, --safe-mode opens its own window, shows the
   image and loads no plugin.
4. A plain second launch still hands its file to the running instance.
With --portable-zip, start with an empty plugin directory and use the frozen
manager to reject the portable ZIP, then import the plugin ZIP in the same window.
Windows are offscreen and the single-instance name is private to this run, so
a viewer the user has open is not touched. Only the private deployment is
removed afterwards. Prints a JSON report; exit code 0 when all pass.
"""
from __future__ import annotations

import argparse
from dataclasses import fields
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import numpy as np
from astropy.io import fits

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXE = ROOT / "artifacts" / "dist" / "AstroViewLite" / "AstroViewLite.exe"
sys.path.insert(0, str(ROOT / "src"))
from astroview_lite.plugin_import import install_package
from astroview_lite.plugins import discover, validate_install_manifest

CORE_PLUGINS = {"png_export", "sep_base", "sep_centroid", "sep_hud", "moving_target", "observatory_sites"}
CORE_ACTIONS = {"导出显示图像…", "测量质心", "清除质心标记", "插件快捷键…", "SEP HUD", "SEP 参数…",
                "标记移动目标", "移动目标面板…", "移动目标 HUD"}
OPTIONAL_ACTIONS = {"hud_manager": {"HUD 管理", "暂收全部 HUD"},
                    "multi_target": {"标记新目标", "多目标模式"},
                    "image_stack": {"图像叠加…"},
                    "auto_detect": {"自动检测移动目标…"},
                    "altaz_radec": {"解算赤经赤纬", "赤经赤纬设置…", "复制赤经赤纬", "清除赤经赤纬标记", "赤经赤纬 HUD"}}
# The probe's star frame also carries a YaoAn-01 style alt-az pointing for altaz_radec.
POINTING = {"TELESCOP": "YaoAn-01", "AZIMUTH": 134.86404, "ELEVATIO": 34.61818, "DATE-OBS": "2026-12-08T06:46:24.661", "DATE-MOD": "MIDDLE",
            "EXPTIME": 0.008, "TIMESYS": "UTC", "ANGRESX": 3.6, "ANGRESY": 3.6, "FILTER": "J",
            "LONGITUD": 101.18167, "LATITUDE": 25.52694, "ALTITUDE": 2015.0}


def run(exe: Path, args: list[str], env: dict, timeout: float = 90) -> tuple[int, float]:
    start = time.monotonic()
    completed = subprocess.run([str(exe), *args], cwd=exe.parent, env=env, timeout=timeout)
    return completed.returncode, time.monotonic() - start


def read(report: Path) -> dict | None:
    return json.loads(report.read_text(encoding="utf-8")) if report.exists() else None


def verify_import(exe, folder, env, portable, bundle, expected):
    driver = folder / "import-drivers" / "import_probe"
    driver.mkdir(parents=True)
    (driver / "plugin.json").write_text('{"id":"import_probe","api_version":1}', encoding="utf-8")
    shutil.copyfile(Path(__file__).with_name("plugin_import_probe.py"), driver / "import_probe.py")
    report = folder / "import.json"
    code, _ = run(exe, ["--new-window"], dict(env, ASTROVIEW_LITE_PLUGINS=str(driver.parent),
                  ASTROVIEW_PROBE_PORTABLE=str(portable), ASTROVIEW_PROBE_BUNDLE=str(bundle),
                  ASTROVIEW_PROBE_REPORT=str(report)))
    record = read(report) or {}
    record["exit"] = code
    record["ok"] = (code == 0 and record.get("membersOpened") == 0 and record.get("pluginsUnchanged") is True
                    and record.get("canRetry") is True and "-plugins.zip" in record.get("notice", "")
                    and record.get("loaded") == sorted(expected))
    return record


def verify_hud(exe, folder, env, evidence, hud_manager=False, multi_target=False, image_stack=False,
               altaz_radec=False, auto_detect=False, display_export=False):
    """Drive the released plugins through Qt; compare their measurements to the checkout.

    With ``hud_manager`` or ``multi_target`` the bundle ships it, so the probe must also have checked it.
    """
    import sep
    from astropy.wcs import WCS

    image = folder / "hud-star.fits"
    yy, xx = np.mgrid[:80, :96]
    data = (np.random.default_rng(2026).normal(100., 2., xx.shape)
            + 25 * np.exp(-((xx - 45.25)**2 + (yy - 36.75)**2) / 8.)).astype(np.float32)
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    wcs.wcs.crval, wcs.wcs.crpix, wcs.wcs.cdelt = [130., 23.], [46., 38.], [-0.001, 0.001]
    header = wcs.to_header()
    header.update(POINTING)
    fits.writeto(image, data, header=header)
    driver = folder / "acceptance-drivers" / "hud_acceptance"
    driver.mkdir(parents=True)
    (driver / "plugin.json").write_text(json.dumps(dict(id="hud_acceptance", api_version=1,
        module="hud_input", requires=["sep_hud", "moving_target"])), encoding="utf-8")
    shutil.copyfile(Path(__file__).with_name("hud_input_probe.py"), driver / "hud_input.py")
    evidence.mkdir(parents=True, exist_ok=True)
    report_file = folder / "hud-report.json"
    code, _ = run(exe, ["--new-window", str(image)], dict(env,
        ASTROVIEW_LITE_PLUGINS=str(driver.parent), ASTROVIEW_HUD_REPORT=str(report_file),
        ASTROVIEW_HUD_EVIDENCE=str(evidence)))
    record = read(report_file) or {}
    if code != 0 or not record.get("ok"):
        return {"ok": False, "exit": code, "probe": record}
    if hud_manager and not record.get("hudManager"):
        return {"ok": False, "exit": code, "probe": record, "error": "hud_manager is bundled but was not checked"}
    if multi_target and not record.get("multiTarget"):
        return {"ok": False, "exit": code, "probe": record, "error": "multi_target is bundled but was not checked"}
    if image_stack and not record.get("imageStack"):
        return {"ok": False, "exit": code, "probe": record, "error": "image_stack is bundled but was not checked"}
    if auto_detect and not record.get("autoDetect"):
        return {"ok": False, "exit": code, "probe": record, "error": "auto_detect is bundled but was not checked"}
    if auto_detect and display_export and not record.get("displayExport"):
        return {"ok": False, "exit": code, "probe": record, "error": "PNG, EPS and FITS export were not checked"}
    if altaz_radec:
        if not record.get("altazRadec"):
            return {"ok": False, "exit": code, "probe": record, "error": "altaz_radec is bundled but was not checked"}
        verify_altaz(record["altazRadec"], fits.getheader(image))
    path = ROOT / "plugin-examples/sep_centroid/sep_centroid.py"
    spec = importlib.util.spec_from_file_location("hud_source_reference", path)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    expected_click = (47., 36.)
    for label, threshold in (("default", 3.), ("edited", 2.)):
        frozen = record[label]
        np.testing.assert_allclose(frozen["click"], expected_click, atol=1e-8, rtol=0)
        reference = core.measure(sep, data, *frozen["click"], {"detect_sigma": threshold}, wcs=wcs)
        assert reference.ok and reference.elapsed_ms > 0 and frozen["elapsed_ms"] > 0
        # Compare every deterministic field, including aperture flux/error, WCS and the parameter snapshot.
        for field in fields(reference):
            name, value = field.name, getattr(reference, field.name)
            if name == "elapsed_ms":
                continue
            if name == "params":
                value = dict(value)
            elif isinstance(value, tuple):
                value = list(value)
            if frozen[name] != value:
                raise AssertionError(f"{label}.{name}: frozen={frozen[name]!r}, source={value!r}")
    return {"ok": True, "matchesSource": True, "probe": record}


def verify_altaz(frozen: dict, header) -> None:
    """The frozen solve of the star equals the checkout's: same pointing, Astropy and bundled IERS table."""
    modules = {}
    for name in ("moving_target", "altaz_radec", "observatory_sites"):
        spec = importlib.util.spec_from_file_location(f"{name}_reference", ROOT / "plugin-examples" / name / f"{name}.py")
        modules[name] = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = modules[name]
        spec.loader.exec_module(modules[name])
    mt, az = modules["moving_target"], modules["altaz_radec"]
    sites = modules["observatory_sites"].ObservatorySites()
    pointing = az.read_pointing(mt.Cards(header), az.check_settings({}), sites=sites, frame_time=mt.auto_time)
    if pointing.profile != "yaoan-40cm":
        raise AssertionError(f"altaz_radec: the probe frame is not the 40 cm telescope's ({pointing.profile})")
    horizontal = pointing.horizontal(frozen["x"], frozen["y"])
    ra, dec, status = az.equatorial([pointing], [horizontal[0]], [horizontal[1]])
    np.testing.assert_allclose(horizontal, (frozen["az"], frozen["el"]), atol=1e-10, rtol=0)
    offset = az.separation(float(ra[0]), float(dec[0]), frozen["ra"], frozen["dec"])
    if offset > 1e-3 or int(status[0]) != frozen["status"]:
        raise AssertionError(f"altaz_radec: frozen ({frozen['ra']}, {frozen['dec']}) is {offset:.2e} arcsec from source")
    crval = az.pointing_wcs([pointing])[0].wcs.crval
    np.testing.assert_allclose(frozen["wcsCrval"], crval, atol=1e-9, rtol=0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    parser.add_argument("--plugins-zip", type=Path, required=True,
                        help="Standalone plugin ZIP produced by scripts/build_plugins.ps1")
    parser.add_argument("--portable-zip", type=Path, help="Exercise rejection and retry through the frozen manager")
    parser.add_argument("--evidence", type=Path, help="Keep the frozen HUD/panel screenshots in this folder")
    args = parser.parse_args()
    original_exe = args.exe.resolve()
    plugins_zip = args.plugins_zip.resolve()
    source = original_exe.parent
    result: dict = {"exe": str(original_exe), "pluginsZip": str(plugins_zip)}
    primary = None
    with tempfile.TemporaryDirectory(prefix="av-") as folder:
        folder = Path(folder)
        app_dir = folder / "portable"
        app_dir.mkdir()
        exe = app_dir / original_exe.name
        shutil.copy2(original_exe, exe)
        shutil.copytree(source / "_internal", app_dir / "_internal")
        reference = folder / "expected-plugins" if args.portable_zip else app_dir / "plugins"
        install_package(plugins_zip, reference, validate_install_manifest, {})
        versions = {info.id: info.version for info in discover([reference])}
        bundled = set(versions)
        result["bundledPlugins"] = sorted(bundled)
        name = f"AstroViewLiteAcceptance-{uuid.uuid4().hex}"
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", ASTROVIEW_LITE_INSTANCE=name,
                   TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder))
        env.pop("ASTROVIEW_LITE_PLUGINS", None)
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        if os.name == "nt":
            system_root = Path(os.environ["SystemRoot"])
            env["PATH"] = os.pathsep.join(map(str, (system_root / "System32", system_root)))
        lock = folder / f"{name}.lock"
        image = folder / "frame.fits"
        fits.PrimaryHDU(np.array([[0, 1], [2, 3]], dtype=np.float32)).writeto(image)
        try:
            if args.portable_zip:
                result["pluginManagerImport"] = verify_import(exe, folder, env, args.portable_zip.resolve(),
                                                             plugins_zip, bundled)
            primary = subprocess.Popen([str(exe)], cwd=app_dir, env=env)
            result["primaryPid"] = primary.pid
            deadline = time.monotonic() + 30
            while not lock.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(1.0)  # the server listens right after taking the lock
            result["primaryStarted"] = lock.exists() and primary.poll() is None

            report = folder / "normal.json"
            code, seconds = run(exe, ["--new-window", "--report-shown", str(report), str(image)], env)
            shown = read(report) or {}
            expected_actions = CORE_ACTIONS.union(*(OPTIONAL_ACTIONS.get(p, set()) for p in bundled))
            result["normalLoadsPlugin"] = (code == 0 and shown.get("ok") is True
                                           and CORE_PLUGINS <= bundled
                                           and set(shown.get("plugins", [])) == bundled
                                           and Path(shown.get("path") or "") == image
                                           and expected_actions.issubset(shown.get("pluginActions", [])))
            result["normal"] = {"exit": code, "seconds": round(seconds, 2), "report": shown}

            report = folder / "safe.json"
            code, seconds = run(exe, ["--safe-mode", "--report-shown", str(report), str(image)], env)
            shown = read(report) or {}
            result["safeModeOwnWindow"] = (code == 0 and shown.get("ok") is True and shown.get("safeMode") is True
                                           and primary.poll() is None and isinstance(shown.get("pid"), int)
                                           and shown["pid"] != primary.pid
                                           and Path(shown.get("path") or "") == image
                                           and shown.get("plugins") == [] and shown.get("pluginActions") == [])
            result["safe"] = {"exit": code, "seconds": round(seconds, 2), "report": shown}

            report = folder / "forwarded.json"
            code, seconds = run(exe, ["--report-shown", str(report), str(image)], env, timeout=30)
            result["secondLaunchForwarded"] = code == 0 and not report.exists() and primary.poll() is None
            result["forwarded"] = {"exit": code, "seconds": round(seconds, 2), "reportWritten": report.exists()}
            result["hudMeasurement"] = verify_hud(exe, folder, env, (args.evidence or (folder/"screens")).resolve(),
                                                  hud_manager="hud_manager" in bundled,
                                                  multi_target="multi_target" in bundled,
                                                  image_stack="image_stack" in bundled,
                                                  auto_detect="auto_detect" in bundled,
                                                  display_export=versions.get("png_export") in ("0.2.0", "0.2.1"),
                                                  altaz_radec="altaz_radec" in bundled)
        finally:
            if primary is not None and primary.poll() is None:
                primary.terminate()
                primary.wait(10)
    checks = ["primaryStarted", "normalLoadsPlugin", "safeModeOwnWindow", "secondLaunchForwarded"]
    result["ok"] = all(result.get(k) for k in checks) and result["hudMeasurement"]["ok"]
    if args.portable_zip:
        result["ok"] = result["ok"] and result["pluginManagerImport"]["ok"]
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
