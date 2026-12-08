"""Stage, validate and install user-selected local plugin packages."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path, PureWindowsPath
import shutil
import stat
import tempfile
import zipfile

from PySide6.QtCore import QLockFile


class PluginImportError(ValueError):
    """A package could not be installed. The message can be shown to the user."""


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


def _copy_folder(source: Path, target: Path, *, plugin_children_only: bool = False) -> None:
    target.mkdir()
    names = set()
    for item in source.iterdir():
        if plugin_children_only and not (item / "plugin.json").is_file():
            continue
        _check_name(item.name)
        name = item.name.casefold()
        if name in names:
            raise PluginImportError(f"文件名冲突：{item.name}")
        names.add(name)
        if stat.S_ISDIR(_file_type(item)):
            _copy_folder(item, target / item.name)
        else:
            shutil.copyfile(item, target / item.name)


def _unpack(source: Path, target: Path) -> None:
    target.mkdir()
    spelling: dict[tuple[str, ...], str] = {}
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if sum(item.file_size for item in entries) > shutil.disk_usage(target).free:
            raise PluginImportError("磁盘空间不足，无法解压插件")
        for item in entries:
            name = item.orig_filename.replace("\\", "/")
            directory = name.endswith("/")
            parts = (name[:-1] if directory else name).split("/")
            key: tuple[str, ...] = ()
            for part in parts:
                _check_name(part)
                key += (part.casefold(),)
                if spelling.setdefault(key, part) != part:
                    raise PluginImportError(f"压缩包内文件名冲突：{name}")
            kind = stat.S_IFMT(item.external_attr >> 16)
            expected = stat.S_IFDIR if directory else stat.S_IFREG
            if kind not in (0, expected) or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PluginImportError(f"压缩包含链接或特殊文件：{name}")
            out = target.joinpath(*parts)
            if directory:
                out.mkdir(parents=True, exist_ok=True)
            else:
                out.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as src, out.open("xb") as dst:
                    shutil.copyfileobj(src, dst)


def _plugin_roots(target: Path) -> list[Path]:
    roots = sorted(p.parent for p in target.rglob("plugin.json") if p.is_file())
    if not roots:
        raise PluginImportError("未找到 plugin.json。请选择插件文件夹、直接包含多个插件的文件夹，或导入原始插件 ZIP。")
    root_set = set(roots)
    if any(root_set.intersection(root.parents) for root in roots):
        raise PluginImportError("插件目录相互嵌套，请分别打包")
    return roots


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


def install_package(source: Path, directory: Path, check_manifest: Callable[[Path], str],
                    existing: dict[str, Path]) -> list[Path]:
    """Stage inside the destination volume and publish only complete plugin directories."""
    try:
        is_directory = stat.S_ISDIR(_file_type(source))
        if is_directory and directory.resolve().is_relative_to(source.resolve()):
            raise PluginImportError("导入源不能包含插件安装目录")
        if not is_directory and source.suffix.lower() != ".zip":
            raise PluginImportError("请选择包含 plugin.json 的文件夹或 ZIP 文件")
        directory.mkdir(parents=True, exist_ok=True)
        _file_type(directory)
        lock = QLockFile(str(directory / ".import.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise PluginImportError(f"无法锁定插件目录，请检查写入权限或等其他导入完成：{directory}")
        try:
            with tempfile.TemporaryDirectory(prefix=".import-", dir=directory, ignore_cleanup_errors=True) as scratch:
                payload = Path(scratch) / "payload"
                if is_directory:
                    _copy_folder(source, payload, plugin_children_only=not (source / "plugin.json").is_file())
                else:
                    _unpack(source, payload)
                plan = {}
                locations = {}
                for root in _plugin_roots(payload):
                    plugin_id = check_manifest(root)
                    _check_name(plugin_id)
                    dest = directory / plugin_id
                    if plugin_id in locations:
                        raise PluginImportError(f"包内插件 ID 重复：{plugin_id}")
                    known = existing.get(plugin_id)
                    if (known is not None and known.parent.resolve() == directory.resolve()
                            and _same_package(root, known)):
                        locations[plugin_id] = known
                        continue
                    if known is not None or dest.exists() or dest.is_symlink():
                        location = known if known is not None else dest
                        raise PluginImportError(
                            f"插件 {plugin_id} 已存在于“{location.absolute()}”，未覆盖。"
                            "如需更新，请关闭所有 AstroView Lite 窗口，将该项移出插件目录，重新启动后再导入。")
                    locations[plugin_id] = dest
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
                return list(locations.values())
        finally:
            lock.unlock()
    except PluginImportError:
        raise
    except Exception as exc:
        raise PluginImportError(f"无法导入插件：{exc}") from exc
