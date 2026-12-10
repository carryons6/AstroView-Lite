"""Stage, validate and install user-selected local plugin packages."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
import shutil
import stat
import tempfile
from typing import BinaryIO, Protocol
import zipfile

from PySide6.QtCore import QLockFile


MANIFEST = "plugin.json"
_MISSING_MANIFEST = "未找到 plugin.json。请选择插件文件夹、直接包含多个插件的文件夹，或选择 -plugins.zip 插件包。"
_PORTABLE_PACKAGE = "这是 AstroView Lite 主程序便携包。请解压后运行 AstroViewLite.exe。导入插件请选择 -plugins.zip。"


class PluginImportError(ValueError):
    """A package could not be installed. The message can be shown to the user."""


class ManifestCheck(Protocol):
    def __call__(self, folder: Path, raw: bytes | None = None,
                 is_file: Callable[[Path], bool] = Path.is_file) -> str: ...


def read_manifest_bytes(stream: BinaryIO) -> bytes:
    limit = 1024 * 1024
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise PluginImportError("plugin.json 超过 1 MiB")
    return data


def _check_name(name: str) -> None:
    if (not name or name in (".", "..") or name[-1] in ". "
            or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
            or PureWindowsPath(name).is_reserved()):
        raise PluginImportError(f"插件含无效文件名：{name!r}")


def _file_type(path: Path) -> int:
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if (reparse or stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
        raise PluginImportError(f"插件含链接或特殊文件：{path.name}")
    return info.st_mode


def _validate_roots(roots: set[Path], check: Callable[[Path], str]) -> dict[Path, str]:
    if not roots:
        raise PluginImportError(_MISSING_MANIFEST)
    if any(not roots.isdisjoint(root.parents) for root in roots):
        raise PluginImportError("插件目录相互嵌套，请分别打包")
    ids = set()
    result = {}
    for root in sorted(roots):
        plugin_id = check(root)
        _check_name(plugin_id)
        if plugin_id in ids:
            raise PluginImportError(f"包内插件 ID 重复：{plugin_id}")
        ids.add(plugin_id)
        result[root] = plugin_id
    return result


def _zip_payload(archive: zipfile.ZipFile, check_manifest: ManifestCheck) -> tuple[dict[Path, zipfile.ZipInfo], set[Path]]:
    """Inspect the directory and manifests without opening any plugin payload files."""
    files: dict[Path, zipfile.ZipInfo] = {}
    directories: set[Path] = set()
    spelling: dict[tuple[str, ...], tuple[str, bool]] = {}
    for item in archive.infolist():
        name = item.orig_filename.replace("\\", "/")
        directory = name.endswith("/")
        parts = (name[:-1] if directory else name).split("/")
        key: tuple[str, ...] = ()
        for i, part in enumerate(parts):
            _check_name(part)
            key += (part.casefold(),)
            node = (part, directory or i < len(parts) - 1)
            if spelling.setdefault(key, node) != node:
                raise PluginImportError(f"压缩包内文件名冲突：{name}")
        kind = stat.S_IFMT(item.external_attr >> 16)
        expected = stat.S_IFDIR if directory else stat.S_IFREG
        if kind not in (0, expected) or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PluginImportError(f"压缩包含链接或特殊文件：{name}")
        path = Path(*parts)
        directories.update(path.parents)
        if directory:
            directories.add(path)
        elif path in files:
            raise PluginImportError(f"压缩包内文件重复：{name}")
        else:
            files[path] = item

    roots = {p.parent for p in files if p.match(MANIFEST)}
    if any(p.name.casefold() == "astroviewlite.exe" and p.parent / "_internal" in directories
           and roots.isdisjoint(p.parent.parents) for p in files):
        raise PluginImportError(_PORTABLE_PACKAGE)

    def check(root: Path) -> str:
        with archive.open(files[root / MANIFEST]) as stream:
            return check_manifest(root, read_manifest_bytes(stream), files.__contains__)

    _validate_roots(roots, check)
    selected = {p: item for p, item in files.items() if not roots.isdisjoint(p.parents)}
    folders = {p for p in directories if p in roots or not roots.isdisjoint(p.parents)}
    return selected, folders


def _unpack(archive: zipfile.ZipFile, files: dict[Path, zipfile.ZipInfo], folders: set[Path], target: Path) -> None:
    if sum(item.file_size for item in files.values()) > shutil.disk_usage(target.parent).free:
        raise PluginImportError("磁盘空间不足，无法解压插件")
    for folder in folders:
        (target / folder).mkdir(parents=True, exist_ok=True)
    for path, item in files.items():
        with archive.open(item) as src, (target / path).open("xb") as dst:
            shutil.copyfileobj(src, dst)


def _folder_payload(source: Path, check_manifest: ManifestCheck) -> tuple[list[Path], set[Path]]:
    roots = {source} if (source / MANIFEST).is_file() else {
        child for child in source.iterdir() if (child / MANIFEST).is_file()}
    for root in roots:
        if root != source:
            _check_name(root.name)
        _file_type(root)
        _file_type(root / MANIFEST)
    _validate_roots(roots, check_manifest)
    if len({root.name.casefold() for root in roots}) != len(roots):
        raise PluginImportError("插件目录名冲突")
    pending = list(roots)
    files = []
    folders = set()
    while pending:
        folder = pending.pop()
        folders.add(folder.relative_to(source))
        names = set()
        for item in folder.iterdir():
            _check_name(item.name)
            name = item.name.casefold()
            if name in names:
                raise PluginImportError(f"文件名冲突：{item.name}")
            names.add(name)
            if stat.S_ISDIR(_file_type(item)):
                pending.append(item)
            elif item.match(MANIFEST) and folder not in roots:
                raise PluginImportError("插件目录相互嵌套，请分别打包")
            else:
                files.append(item.relative_to(source))
    return files, folders


def _plugin_files(folder: Path) -> dict[Path, Path]:
    files = {}
    pending = [folder]
    while pending:
        for item in pending.pop().iterdir():
            if stat.S_ISDIR(_file_type(item)):
                if item.name != "__pycache__":
                    pending.append(item)
            else:
                files[item.relative_to(folder)] = item
    return files


def _same_package(source: Path, installed: Path) -> bool:
    if not stat.S_ISDIR(_file_type(installed)):
        return False
    left, right = _plugin_files(source), _plugin_files(installed)
    if left.keys() != right.keys():
        return False
    for name in left:
        # Source checkouts and portable releases can use different line endings.
        # Latin-1 maps bytes one-to-one; text mode only normalizes line endings.
        options = {"mode": "r", "encoding": "latin-1"} if name.suffix in (".py", ".json") else {"mode": "rb"}
        with left[name].open(**options) as a, right[name].open(**options) as b:
            while True:
                chunk = a.read(1 << 20)
                if chunk != b.read(1 << 20):
                    return False
                if not chunk:
                    break
    return True


def _publish(payload: Path, directory: Path, check_manifest: ManifestCheck, existing: dict[str, Path]) -> list[Path]:
    # Check the staged bytes too: an imported folder can change while it is being copied.
    roots = _validate_roots({p.parent for p in payload.rglob(MANIFEST) if p.is_file()}, check_manifest)
    plan = {}
    locations = []
    for root, plugin_id in roots.items():
        dest = directory / plugin_id
        known = existing.get(plugin_id)
        if known is not None and known.parent.resolve() == directory.resolve() and _same_package(root, known):
            locations.append(known)
            continue
        if known is not None or dest.exists() or dest.is_symlink():
            location = known if known is not None else dest
            raise PluginImportError(
                f"插件 {plugin_id} 已存在于“{location.absolute()}”，未覆盖。"
                "如需更新，请关闭所有 AstroView Lite 窗口，将该项移出插件目录，重新启动后再导入。")
        locations.append(dest)
        plan[dest] = root
    installed = []
    try:
        for dest, root in plan.items():
            root.rename(dest)
            installed.append(dest)
    except Exception:
        for dest in reversed(installed):
            shutil.rmtree(dest)
        raise
    return locations


def install_package(source: Path, directory: Path, check_manifest: ManifestCheck,
                    existing: dict[str, Path]) -> list[Path]:
    """Validate the source before taking the install lock, then publish complete plugins together."""
    try:
        with ExitStack() as stack:
            is_directory = stat.S_ISDIR(_file_type(source))
            if is_directory:
                if (source / "AstroViewLite.exe").is_file() and (source / "_internal").is_dir():
                    raise PluginImportError(_PORTABLE_PACKAGE)
                if directory.resolve().is_relative_to(source.resolve()):
                    raise PluginImportError("导入源不能包含插件安装目录")
                disk_files, folders = _folder_payload(source, check_manifest)
            else:
                if source.suffix.lower() != ".zip":
                    raise PluginImportError("请选择包含 plugin.json 的文件夹或 ZIP 文件")
                archive = stack.enter_context(zipfile.ZipFile(source))
                files, folders = _zip_payload(archive, check_manifest)

            directory.mkdir(parents=True, exist_ok=True)
            _file_type(directory)
            lock = QLockFile(str(directory / ".import.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise PluginImportError(f"无法锁定插件目录，请检查写入权限或等其他导入完成：{directory}")
            stack.callback(lock.unlock)
            scratch = stack.enter_context(tempfile.TemporaryDirectory(
                prefix=".import-", dir=directory, ignore_cleanup_errors=True))
            payload = Path(scratch) / "payload"
            if is_directory:
                for folder in folders:
                    (payload / folder).mkdir(parents=True, exist_ok=True)
                for path in disk_files:
                    _file_type(source / path)
                    shutil.copyfile(source / path, payload / path)
            else:
                _unpack(archive, files, folders, payload)
            return _publish(payload, directory, check_manifest, existing)
    except PluginImportError:
        raise
    except zipfile.BadZipFile as exc:
        raise PluginImportError("插件 ZIP 无效或已损坏，请重新选择或下载插件包。") from exc
    except Exception as exc:
        raise PluginImportError(f"无法导入插件：{exc}") from exc
