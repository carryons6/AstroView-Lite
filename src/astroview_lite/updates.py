"""Check public GitHub releases and prepare a verified Windows portable update."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from . import __version__

REPO = "carryons6/AstroView-Lite"
RELEASES = f"https://github.com/{REPO}/releases"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
DEFAULT_MIRROR = "https://gh-proxy.com/"
APP = "AstroViewLite"
EXE = APP + ".exe"
MAX_ZIP = 512 * 1024**2
MAX_UNPACKED = 1536 * 1024**2
Progress = Callable[[str, int], None]
Cancel = Callable[[], bool]


class UpdateError(Exception):
    """A failure that can be shown in the update dialog."""


class Cancelled(Exception):
    pass


def _check_cancel(cancelled: Cancel) -> None:
    if cancelled():
        raise Cancelled()


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    url: str = ""
    size: int = 0
    sha256: str = ""

    @property
    def newer(self) -> bool:
        return tuple(map(int, self.version.split("."))) > tuple(map(int, __version__.split(".")))


def parse_release(data: dict) -> Release:
    tag = data.get("tag_name")
    if (data.get("draft") or data.get("prerelease") or not isinstance(tag, str)
            or not re.fullmatch(r"v?[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", tag)):
        raise UpdateError("GitHub 未返回有效的正式版本，请查看发布页。")
    version = tag.removeprefix("v")
    notes = str(data.get("body") or "").strip()[:8000]
    filename = f"{APP}-{version}-win64-portable.zip"
    assets = data.get("assets")
    if isinstance(assets, list):
        for item in assets:
            if not isinstance(item, dict) or item.get("name") != filename:
                continue
            digest = item.get("digest")
            size = item.get("size")
            url = f"{RELEASES}/download/{tag}/{filename}"
            if (item.get("state") == "uploaded" and item.get("browser_download_url") == url
                    and type(size) is int and 0 < size <= MAX_ZIP and isinstance(digest, str)
                    and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
                return Release(version, notes, url, size, digest[7:].lower())
    # A release may be published before its portable ZIP has finished uploading.
    return Release(version, notes)


def mirror_prefix(value: str) -> str:
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and parsed.port != 0 and not any(c in value for c in "\\?#")
                and value.isascii() and all(32 < ord(c) < 127 for c in value)):
            return value.rstrip("/") + "/"
    except ValueError:
        pass
    raise UpdateError("请输入 HTTPS 镜像前缀，不要包含账号、密码、查询参数或片段。")


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never take release metadata (especially the hash) from a third party.
        if req.full_url == LATEST or urlsplit(newurl).scheme != "https":
            raise UpdateError("已拒绝不安全的重定向。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, timeout: int):
    headers = {"User-Agent": f"AstroViewLite/{__version__}",
               "Accept": "application/vnd.github+json" if url == LATEST else "application/octet-stream"}
    return build_opener(_Redirects()).open(Request(url, headers=headers), timeout=timeout)


def check_release() -> Release:
    try:
        with _open(LATEST, 12) as response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError()
            data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        return parse_release(data)
    except HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("暂时找不到公开的正式版。仓库可能仍为私有，或尚未发布 Release。") from exc
        if exc.code in (403, 429):
            raise UpdateError("GitHub 暂时限制了请求，请稍后重试或查看发布页。") from exc
        raise UpdateError(f"检查更新失败（GitHub HTTP {exc.code}）。") from exc
    except (OSError, HTTPException) as exc:
        raise UpdateError("无法连接 GitHub，请检查网络或系统代理后重试。") from exc
    except ValueError as exc:
        raise UpdateError("GitHub 返回的版本信息无法解析。") from exc


def _download(release: Release, path: Path, mirror: str, progress: Progress, cancelled: Cancel) -> None:
    if not release.url or not release.sha256:
        raise UpdateError("缺少可校验的便携包。")
    sources = [("", "GitHub 直连")]
    if mirror:
        sources.insert(0, (mirror_prefix(mirror), "镜像下载"))
    for prefix, label in sources:
        _check_cancel(cancelled)
        progress("正在连接镜像…" if prefix else "正在连接 GitHub…", 0)
        digest = hashlib.sha256()
        received = 0
        try:
            with _open(prefix + release.url, 10 if prefix else 25) as response, path.open("wb") as out:
                if response.status != 200:
                    raise UpdateError(f"下载返回 HTTP {response.status}。")
                start = time.monotonic()
                while True:
                    _check_cancel(cancelled)
                    if prefix and time.monotonic() - start > 20 and received < 1024 * 1024:
                        raise UpdateError("镜像响应过慢。")
                    chunk = response.read1(256 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > release.size:
                        raise UpdateError("下载大小超过 GitHub 公布的大小。")
                    digest.update(chunk)
                    out.write(chunk)
                    progress(f"{label}　{received / 2**20:.1f} / {release.size / 2**20:.1f} MiB",
                             received * 100 // release.size)
            if received != release.size or digest.hexdigest() != release.sha256:
                raise UpdateError("下载大小或 SHA-256 与 GitHub 不一致，已丢弃更新包。")
            return
        except (OSError, HTTPException, UpdateError, ValueError) as exc:
            if not prefix:
                if isinstance(exc, UpdateError):
                    raise
                raise UpdateError("从 GitHub 下载失败，请检查网络和可用磁盘空间。") from exc
            progress("镜像不可用或校验失败，正在切换到 GitHub 直连…", 0)


def _extract(archive: Path, destination: Path, cancelled: Cancel) -> None:
    """Accept only our onedir layout, never settings or executable plugin payloads."""
    root_files = {EXE, "README.md", "LICENSE", "register_windows.ps1",
                  "安全模式启动.bat", "注册FITS关联.bat", "取消FITS关联.bat"}
    seen = set()
    with zipfile.ZipFile(archive) as package:
        members = package.infolist()
        total = sum(m.file_size for m in members)
        if len(members) > 20000 or total > MAX_UNPACKED or total > shutil.disk_usage(destination).free:
            raise UpdateError("便携包过大或解压空间不足。")
        for member in members:
            _check_cancel(cancelled)
            parts = member.orig_filename.replace("\\", "/").split("/")
            if parts[-1] == "":
                parts.pop()
            kind = stat.S_IFMT(member.external_attr >> 16)
            if (not parts or parts[0] != APP or member.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or any(p in ("", ".", "..") or p[-1] in ". " or PureWindowsPath(p).is_reserved()
                           or re.search(r'[\x00-\x1f<>:"|?*]', p) for p in parts)):
                raise UpdateError("便携包内有不安全的路径或链接。")
            if member.is_dir():
                continue
            name = "/".join(parts[1:])
            if name == "plugins/README.txt":
                continue
            if (name not in root_files and not name.startswith("_internal/")) or name.casefold() in seen:
                raise UpdateError("便携包包含非程序文件或重复路径。")
            seen.add(name.casefold())
            target = destination.joinpath(*parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(member) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    if not (destination / EXE).is_file() or not (destination / "_internal/base_library.zip").is_file():
        raise UpdateError("便携包缺少主程序或运行库。")


def portable_directory() -> Path | None:
    path = Path(sys.executable).resolve()
    if (sys.platform == "win32" and getattr(sys, "frozen", False)
            and path.name.lower() == EXE.lower() and (path.parent / "_internal").is_dir()):
        return path.parent
    return None


def _probe(folder: Path, version: str, cancelled: Cancel) -> None:
    # Run independently of the old PyInstaller runtime, without loading plugins.
    report = folder.parent / "smoke.json"
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1", QT_QPA_PLATFORM="offscreen")
    with subprocess.Popen([str(folder / EXE), "--smoke-test", str(report)], cwd=folder, env=env) as proc:
        deadline = time.monotonic() + 90
        while proc.poll() is None:
            if cancelled() or time.monotonic() >= deadline:
                proc.kill()  # only the isolated smoke-test child
                _check_cancel(cancelled)
                raise UpdateError("新版启动自检超时，当前版本未改动。")
            time.sleep(0.1)
    if proc.returncode == 0 and report.is_file():
        result = json.loads(report.read_text(encoding="utf-8"))
        if result.get("ok") is True and result.get("version") == version:
            return
    raise UpdateError("新版启动自检失败或版本不符，当前版本未改动。")


def prepare_update(release: Release, mirror: str, directory: Path, progress: Progress,
                   cancelled: Cancel) -> Path:
    """Return a complete, tested staging directory. The caller owns it until handoff."""
    stage = Path(tempfile.mkdtemp(prefix=".avl-update-", dir=directory))
    try:
        package = stage / "update.zip"
        _download(release, package, mirror, progress, cancelled)
        _check_cancel(cancelled)
        progress("SHA-256 校验通过，正在解压…", -1)
        payload = stage / APP
        payload.mkdir()
        _extract(package, payload, cancelled)
        package.unlink()
        _check_cancel(cancelled)
        progress("正在验证新版能否启动…", -1)
        _probe(payload, release.version, cancelled)
        # Windows PowerShell 5.1 needs the BOM for non-ASCII messages and file names.
        script = Path(__file__).with_name("assets") / "apply_update.ps1"
        (stage / script.name).write_text(script.read_text(encoding="utf-8"), encoding="utf-8-sig")
        return stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def start_installer(stage: Path, cancelled: Cancel) -> subprocess.Popen:
    """Wait until the helper owns the install lock before allowing the viewer to exit."""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    args = [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
            "-File", str(stage / "apply_update.ps1"), "-ParentId", str(os.getpid())]
    if "--safe-mode" in sys.argv:
        args.append("-SafeMode")
    elif "--new-window" in sys.argv:
        args.append("-NewWindow")
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    proc = subprocess.Popen(args, cwd=stage.parent, creationflags=subprocess.CREATE_NO_WINDOW, env=env)
    deadline = time.monotonic() + 20
    try:
        while proc.poll() is None and time.monotonic() < deadline:
            _check_cancel(cancelled)
            if (stage / "ready").exists():
                return proc
            time.sleep(0.1)
        error = stage / "error.txt"
        message = error.read_text(encoding="utf-8-sig") if error.is_file() else "请检查 PowerShell 和目录写入权限。"
        raise UpdateError("无法启动更新程序。" + message)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        raise
