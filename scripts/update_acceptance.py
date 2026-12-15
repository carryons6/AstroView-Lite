"""Run the frozen update dialog, helper and restart in a private portable copy.

Usage: python scripts/update_acceptance.py artifacts/AstroViewLite-X.Y.Z-win64-portable.zip
Only the current version and HTTPS responses are simulated. No GitHub access.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile


def register(context):
    """This file also serves as the temporary acceptance plugin."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from astroview_lite import __version__, updates
    from astroview_lite.update_dialog import UpdateDialog

    window = context.dialog_parent()
    root = Path(sys.executable).parent
    log = root.parent
    if "--updated" in sys.argv or "--update-failed" in sys.argv:
        restarted = {"version": __version__, "args": sys.argv[1:], "pid": os.getpid(),
                     "setting": window._settings.value("test/marker")}
        (log / "restarted.json").write_text(json.dumps(restarted), encoding="utf-8")
        QTimer.singleShot(500, window.close)
        return

    window._settings.setValue("test/marker", "keep")
    package = Path(os.environ["AVL_TEST_PORTABLE"])
    uri = f"{updates.RELEASES}/download/v{__version__}/{package.name}"
    release = {"tag_name": f"v{__version__}", "body": "offline acceptance",
               "assets": [{"name": package.name, "state": "uploaded", "size": package.stat().st_size,
                           "digest": "sha256:" + os.environ["AVL_TEST_SHA256"], "browser_download_url": uri}]}
    updates.__version__ = "0.0.0"
    results = {"pid": os.getpid(), "requests": [], "action": False}

    def respond(url, timeout):
        results["requests"].append(url)
        if url == updates.LATEST:
            return io.BytesIO(json.dumps(release).encode())
        if url == updates.DEFAULT_MIRROR + uri:
            response = io.BytesIO(b"<html>proxy error</html>")
        elif url == uri:
            response = package.open("rb")
        else:
            raise ValueError(url)
        response.status = 200
        return response

    updates._open = respond

    def inspect():
        dialog = QApplication.activeModalWidget()
        if not isinstance(dialog, UpdateDialog):
            return
        if dialog.job is not None:
            QTimer.singleShot(50, inspect)
        elif dialog.release and not results["action"]:
            results["action"] = True
            dialog.action.click()
            QTimer.singleShot(50, inspect)
        else:
            results["error"] = dialog.status.text()
            dialog.reject()

    def exercise():
        QTimer.singleShot(0, inspect)
        window.act_update.trigger()
        results["fallback"] = results["requests"] == [updates.LATEST, updates.DEFAULT_MIRROR + uri, uri]
        (log / "checked.json").write_text(json.dumps(results), encoding="utf-8")
        if window.isVisible():
            window.close()

    QTimer.singleShot(0, exercise)


def main(package: Path) -> int:
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="AVL 验收 ") as temp:
        log = Path(temp)
        root = log / "AstroViewLite"
        with zipfile.ZipFile(package) as archive:
            archive.extractall(log)
            expected = archive.read("AstroViewLite/README.md")
        (root / "README.md").write_bytes(b"previous version")
        (root / "_internal" / "obsolete").write_bytes(b"old")
        (root / "data.fits").write_bytes(b"keep")
        driver = root / "plugins/update_check"
        driver.mkdir()
        (driver / "plugin.json").write_text('{"id":"update_check","api_version":1}', encoding="utf-8")
        shutil.copyfile(__file__, driver / "update_check.py")
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", ASTROVIEW_LITE_INSTANCE="AVL-Test-" + log.name,
                   TEMP=temp, TMP=temp, TMPDIR=temp, AVL_TEST_PORTABLE=str(package), AVL_TEST_SHA256=digest)
        for var in ("ASTROVIEW_LITE_PLUGINS", "PYTHONPATH", "PYTHONHOME"):
            env.pop(var, None)
        windows = Path(os.environ["SystemRoot"])
        env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
        code = subprocess.run([str(root / "AstroViewLite.exe"), "--new-window"],
                              cwd=root, env=env, timeout=150).returncode
        result = json.loads((log / "checked.json").read_text(encoding="utf-8"))
        result.update(exit=code, sha256=digest)
        if "error" not in result:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if (log / "restarted.json").exists() and not list(root.glob(".avl-update*")):
                    break
                time.sleep(0.2)
            if (log / "restarted.json").is_file():
                result["restart"] = json.loads((log / "restarted.json").read_text(encoding="utf-8"))
                time.sleep(1.5)
        result.update(replaced=(root / "README.md").read_bytes() == expected,
                      clean=not list(root.glob(".avl-update*")) and not (root / "_internal/obsolete").exists(),
                      preserved=(root / "data.fits").read_bytes() == b"keep" and (driver / "plugin.json").exists())
        restart = result.get("restart", {})
        result["ok"] = (code == 0 and result["action"] and result["fallback"] and result["replaced"]
                        and result["clean"] and result["preserved"] and restart.get("setting") == "keep"
                        and "--updated" in restart.get("args", []) and "--new-window" in restart.get("args", [])
                        and restart["pid"] != result["pid"])
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve()))
