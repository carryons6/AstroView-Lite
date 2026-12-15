"""Find, load and guard plugins (experimental; see ``plugin_api``).

Plugins are folders with a ``plugin.json`` manifest, looked up in:
  * the folders listed in the ASTROVIEW_LITE_PLUGINS environment variable;
  * the persistent installation directory (beside the portable executable,
    in a source checkout, or in the installed application's user data).
A folder there means the plugin is on; deleting it turns it off. Starting
with ``--safe-mode`` loads none. Plugins listed in a manifest's ``requires``
load first; when one of them is missing or fails, the dependent plugin is not
loaded either.

Uninstalling (from the plugin manager) only touches the installation
directory. A plugin that is not running is deleted at once; a running one is
listed in ``.pending-uninstall.json`` there and deleted at the next start,
before plugins load. Folders are first moved into ``.trash``, so a delete that
stops half way never leaves half a plugin behind.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import importlib.util
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
from typing import Any, Callable, Iterator
import uuid

from PySide6.QtCore import QLockFile, QObject, QPointF, QProcess, QSettings, QStandardPaths, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QKeySequence
from PySide6.QtWidgets import QMenu

from .canvas import HudPanel, OverlayCircle, OverlayCross, OverlayLine, OverlayShape, OverlayText
from .plugin_api import API_VERSION, DisplaySnapshot, FileSequence, FrameView, HudEntry, PluginContext
from .plugin_import import MANIFEST, PluginImportError, install_package, read_manifest_bytes

PLUGINS_FOLDER = "plugins"
ENV_DIRS = "ASTROVIEW_LITE_PLUGINS"
MAX_FAILURES = 3  # failed callbacks before a plugin is switched off for the session
MODULE_PREFIX = "astroview_lite_plugin_"
SHORTCUTS_TEXT = "插件快捷键…"
PENDING_FILE = ".pending-uninstall.json"  # install-directory folders to delete at the next start
TRASH_FOLDER = ".trash"  # where folders go just before they are deleted
LOCK_FILE = ".import.lock"  # the lock plugin_import.install_package takes as well
RUNNING = ("loaded", "disabled")  # the plugin's code is in this process
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_PORTABLE = QKeySequence.SequenceFormat.PortableText
_NATIVE = QKeySequence.SequenceFormat.NativeText

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HudDeclaration:
    """Optional ``hud`` declaration parsed from ``plugin.json``."""

    label: str = ""
    action: str = ""


@dataclass
class PluginInfo:
    id: str
    folder: Path
    name: str = ""
    version: str = ""
    module: str = ""
    api_version: int | None = None
    requires: list[str] = field(default_factory=list)
    hud: HudDeclaration | None = None
    # found, loaded, failed, incompatible, invalid, duplicate, disabled,
    # uninstalling (its uninstall is pending and its folder could not be deleted at start)
    status: str = "found"
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    failures: int = 0
    actions: list[QAction] = field(default_factory=list, repr=False)
    module_object: object = field(default=None, repr=False)
    disable_callbacks: list[Callable[[], None]] = field(default_factory=list, repr=False)
    waiting_for_dependencies: bool = field(default=False, repr=False)


@dataclass
class HudState:
    """What a plugin asked its information panel to show (see ``plugin_api.Hud``)."""

    title: str = ""
    rows: tuple[tuple[str, str], ...] = ()
    visible: bool = False
    on_click: Callable[[], None] | None = field(default=None, repr=False)


def install_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / PLUGINS_FOLDER
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file() and (root / "src" / "astroview_lite").is_dir():
        return root / PLUGINS_FOLDER
    app_data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(app_data) / PLUGINS_FOLDER


def default_dirs() -> list[Path]:
    dirs = [Path(p) for p in os.environ.get(ENV_DIRS, "").split(os.pathsep) if p.strip()]
    return [*dirs, install_directory()]


def _parse_hud_declaration(raw: Any) -> tuple[HudDeclaration | None, str]:
    if raw is None or raw is False:
        return None, ""
    if raw is True:
        return HudDeclaration(), ""
    if isinstance(raw, dict):
        label = raw.get("label", "")
        action = raw.get("action", "")
        if not isinstance(label, str) or not isinstance(action, str):
            return None, "hud 中的 label 和 action 须为字符串"
        return HudDeclaration(label=label.strip(), action=action.strip()), ""
    return None, "hud 须为布尔值或包含 label / action 的对象"


def read_manifest(folder: Path, raw: bytes | None = None) -> PluginInfo:
    info = PluginInfo(id=folder.name, folder=folder)
    try:
        if raw is None:
            with (folder / MANIFEST).open("rb") as stream:
                raw = read_manifest_bytes(stream)
        data = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        info.status, info.error = "invalid", f"无法读取 {MANIFEST}：{exc}"
        return info
    if not isinstance(data, dict):
        info.status, info.error = "invalid", f"{MANIFEST} 不是 JSON 对象"
        return info
    info.id = str(data.get("id", ""))
    info.name = str(data.get("name") or info.id)
    info.version = str(data.get("version", ""))
    info.module = str(data.get("module") or info.id)
    api = data.get("api_version")
    info.api_version = api if isinstance(api, int) and not isinstance(api, bool) else None
    requires = data.get("requires", [])
    hud_decl, hud_error = _parse_hud_declaration(data.get("hud"))
    if not _NAME.fullmatch(info.id) or not _NAME.fullmatch(info.module):
        info.status = "invalid"
        info.error = "id 和 module 须为小写字母开头，只含小写字母、数字和下划线"
    elif info.api_version is None:
        info.status, info.error = "invalid", "缺少整数 api_version"
    elif info.api_version != API_VERSION:
        info.status = "incompatible"
        info.error = f"需要插件 API {info.api_version}，本程序提供 {API_VERSION}"
    elif not (isinstance(requires, list) and all(isinstance(r, str) and _NAME.fullmatch(r) for r in requires)):
        info.status, info.error = "invalid", "requires 须为插件 id 列表"
    elif hud_error:
        info.status, info.error = "invalid", hud_error
    else:
        info.requires = list(dict.fromkeys(requires))
        info.hud = hud_decl
    return info


def validate_install_manifest(folder: Path, raw: bytes | None = None,
                              is_file: Callable[[Path], bool] = Path.is_file) -> str:
    """Apply the same manifest and module checks to a ZIP index or a folder."""
    info = read_manifest(folder, raw)
    if info.status != "found":
        raise PluginImportError(info.error)
    if not (is_file(folder / f"{info.module}.py") or is_file(folder / info.module / "__init__.py")):
        raise PluginImportError(f"插件 {info.id} 缺少模块 {info.module}")
    return info.id


def discover(dirs: list[Path]) -> list[PluginInfo]:
    """Every plugin folder in ``dirs``, in order; the first of two with the same id wins."""
    found: list[PluginInfo] = []
    seen: set[str] = set()
    for directory in dirs:
        try:
            folders = sorted(p for p in directory.iterdir() if (p / MANIFEST).is_file())
        except OSError:
            continue
        for folder in folders:
            info = read_manifest(folder)
            if info.status == "found" and info.id in seen:
                info.status, info.error = "duplicate", "已有同名插件"
            if info.status == "found":
                seen.add(info.id)
            found.append(info)
    return found


class PluginUninstallError(ValueError):
    """A plugin could not be uninstalled. The message can be shown to the user."""


def _plain_name(name: object) -> bool:
    return (isinstance(name, str) and name not in ("", ".", "..")
            and PureWindowsPath(name).name == name and PurePosixPath(name).name == name)


def pending_uninstalls(directory: Path) -> list[str]:
    """Names of the folders in ``directory`` that are to be deleted at the next start."""
    try:
        data = json.loads((directory / PENDING_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("cannot read %s: %s", directory / PENDING_FILE, exc)
        return []
    names = data.get("folders") if isinstance(data, dict) else None
    return [name for name in names if _plain_name(name)] if isinstance(names, list) else []


def _write_pending(directory: Path, names: list[str]) -> None:
    path = directory / PENDING_FILE
    if not names:
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"folders": sorted(set(names))}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, path)


@contextmanager
def _locked(directory: Path, wait_ms: int) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(directory / LOCK_FILE))
    lock.setStaleLockTime(0)
    if not lock.tryLock(wait_ms):
        raise PluginUninstallError(f"插件目录正被另一个窗口使用，请稍后再试：{directory}")
    try:
        yield
    finally:
        lock.unlock()


def _delete_tree(path: Path) -> None:
    def writable_then_retry(function, name, _error):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    handler = {"onexc": writable_then_retry} if sys.version_info >= (3, 12) else {"onerror": writable_then_retry}
    try:
        shutil.rmtree(path, **handler)
    except OSError as exc:  # e.g. a DLL another process still has loaded; tried again at the next start
        log.warning("could not delete %s: %s", path, exc)


def _empty_trash(trash: Path) -> None:
    try:
        children = list(trash.iterdir())
    except OSError:
        return
    for child in children:
        _delete_tree(child)
    try:
        trash.rmdir()
    except OSError:
        pass


def _remove_folder(folder: Path) -> bool:
    """Delete a plugin folder, or return False when it cannot be moved because a file in it is open.

    A link (or junction) is removed itself; what it points to is left alone.
    """
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    link = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    trash = folder.parent / TRASH_FOLDER
    target = trash / f"{folder.name}-{uuid.uuid4().hex[:8]}"
    try:
        if link:
            os.unlink(folder)
            return True
        trash.mkdir(exist_ok=True)
        os.rename(folder, target)
    except OSError as exc:
        log.info("cannot remove %s now: %s", folder, exc)
        return False
    _delete_tree(target)  # what stays (a DLL another window has loaded) goes at a later start
    try:
        trash.rmdir()
    except OSError:
        pass
    return True


def finish_uninstalls(directory: Path) -> None:
    """At start, before discovery: delete the folders listed for uninstall; keep the ones still in use listed."""
    if not ((directory / PENDING_FILE).exists() or (directory / TRASH_FOLDER).exists()):
        return
    try:
        with _locked(directory, 0):
            _empty_trash(directory / TRASH_FOLDER)  # what an earlier start could not delete
            names = pending_uninstalls(directory)
            left = [name for name in names if not _remove_folder(directory / name)]
            if left != names:
                _write_pending(directory, left)
    except (OSError, PluginUninstallError) as exc:
        log.warning("could not finish plugin uninstalls in %s: %s", directory, exc)


def launch_command(path: Path) -> tuple[str, list[str]]:
    """The program and arguments that open ``path`` in a new window of this viewer, with its plugins.

    The portable build runs its executable again; a source run starts the
    package with the same Python (pythonw on Windows, so no console appears).
    """
    if getattr(sys, "frozen", False):
        return sys.executable, ["--new-window", str(path)]
    python = Path(sys.executable)
    windowed = python.with_name("pythonw.exe")
    if os.name == "nt" and windowed.is_file():
        python = windowed
    source = Path(__file__).resolve().parents[1]
    code = f"import sys; sys.path.insert(0, {str(source)!r}); from astroview_lite.app import main; sys.exit(main())"
    return str(python), ["-c", code, "--new-window", str(path)]


def _start_detached(program: str, arguments: list[str]) -> bool:
    started, _pid = QProcess.startDetached(program, arguments)
    return bool(started)


def _import(info: PluginInfo):
    name = MODULE_PREFIX + info.id
    package = info.folder / info.module / "__init__.py"
    if package.is_file():
        spec = importlib.util.spec_from_file_location(
            name, package, submodule_search_locations=[str(package.parent)])
    else:
        spec = importlib.util.spec_from_file_location(name, info.folder / f"{info.module}.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"找不到模块 {info.module}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _frame_identity(frame) -> tuple | None:
    if frame is None:
        return None
    return frame.path, frame.hdu_index, frame.plane, frame.width, frame.height, frame.file_stamp


def to_data(frame, u: float, v: float) -> tuple[float, float]:
    """Canvas image position (top-left origin, pixel i spans [i, i + 1)) to plugin pixel coordinates."""
    return (u - 0.5, frame.height - v - 0.5) if frame.is_fits else (u - 0.5, v - 0.5)


def to_canvas(frame, x: float, y: float) -> tuple[float, float]:
    return (x + 0.5, frame.height - y - 0.5) if frame.is_fits else (x + 0.5, y + 0.5)


class PluginHost(QObject):
    """Loads plugins into one window and keeps their failures away from it."""

    pluginsChanged = Signal()

    def __init__(self, window, settings: QSettings | None = None):
        super().__init__(window)
        self.window = window
        self.settings = settings if settings is not None else QSettings()
        self.plugins: list[PluginInfo] = []
        self.services: dict[str, tuple[str, Any]] = {}  # name -> (plugin id, object)
        self.shortcuts_action: QAction | None = None
        # Replaceable for tests and the packaged smoke test.
        self.save_dialog: Callable[[str, str, str], str] = self._file_dialog
        self.launcher: Callable[[str, list[str]], bool] = _start_detached  # replaceable in tests
        self._pick: tuple[PluginInfo, Callable[[float, float], None]] | None = None
        # Shapes per frame (path, HDU, plane, size, file version), then per plugin.
        self._overlays: dict[tuple, dict[str, list[OverlayShape]]] = {}
        self._overlay_frame: tuple | None = _frame_identity(window.frame)  # the frame whose shapes are shown
        self._huds: dict[str, HudState] = {}
        self._huds_collapsed = False
        self._huds_collapsed_by: str | None = None
        self._hidden_menu_actions: dict[str, set[QAction]] = {}
        self._frame_callbacks: list[tuple[PluginInfo, Callable[[], None]]] = []
        self._files_callbacks: list[tuple[PluginInfo, Callable[[], None]]] = []
        self._plugins_callbacks: list[tuple[PluginInfo, Callable[[], None]]] = []
        self._shown_frame: tuple | None = _frame_identity(window.frame)
        self._started = False  # the first default load finishes pending uninstalls
        window.frameChanged.connect(self._on_frame_changed)
        window.folderReady.connect(self._on_files_changed)
        window.canvas.picked.connect(self._on_picked)
        window.canvas.pickCancelled.connect(self._on_pick_cancelled)
        window.canvas.hudClicked.connect(self._on_hud_clicked)
        self.pluginsChanged.connect(self._on_plugins_changed)

    # ------------------------------------------------------------ loading
    def load(self, dirs: list[Path] | None = None) -> list[PluginInfo]:
        if dirs is None and not self._started:
            self._started = True
            finish_uninstalls(install_directory())
        directory = install_directory()
        pending = {(directory / name).resolve() for name in pending_uninstalls(directory)}
        known = {info.folder.resolve() for info in self.plugins}
        claimed = {info.id for info in self.plugins if info.status not in ("invalid", "incompatible", "duplicate")}
        found = []
        for info in discover(default_dirs() if dirs is None else dirs):
            folder = info.folder.resolve()
            if folder in known:
                continue
            known.add(folder)
            if info.status == "found" and info.id in claimed:
                info.status, info.error = "duplicate", "已有同名插件"
            if info.status == "found":
                claimed.add(info.id)
            if folder in pending and info.status == "found":  # others do not load anyway
                info.status = "uninstalling"
                info.error = "已登记卸载，但文件夹仍被占用（可能是另一个 AstroView Lite 窗口），下次启动时再删除"
            found.append(info)
        self.plugins.extend(found)
        for info in found:
            if info.status not in ("found",):
                log.warning("plugin %s not loaded: %s", info.folder, info.error)
        self._start(found)
        return self.plugins

    def _start(self, found: list[PluginInfo]) -> None:
        """Load the new plugins in ``found``, then retry the plugins that waited for a dependency."""
        waiting = [info for info in self.plugins if info.waiting_for_dependencies] if found else []
        for info in waiting:
            info.status, info.error, info.waiting_for_dependencies = "found", "", False
        for info in self._load_order([i for i in [*found, *waiting] if i.status == "found"]):
            self._load_one(info)
        self._add_shortcuts_action()
        self._refresh_enabled()
        self.pluginsChanged.emit()

    def import_plugin(self, source: Path) -> list[PluginInfo]:
        """Install a directory or ZIP, then return its plugins and newly loadable dependants."""
        dirs = default_dirs()
        existing = {}
        for info in [*self.plugins, *discover(dirs)]:
            existing.setdefault(info.id, info.folder)
        waiting = [info for info in self.plugins if info.waiting_for_dependencies]
        installed = install_package(Path(source), install_directory(), validate_install_manifest, existing)
        self.load(dirs)
        paths = {path.resolve() for path in installed}
        return ([info for info in self.plugins if info.folder.resolve() in paths]
                + [info for info in waiting if info.status == "loaded"])

    def _load_order(self, candidates: list[PluginInfo]) -> list[PluginInfo]:
        """Dependencies before dependants; plugins in a cycle are marked failed."""
        by_id = {info.id: info for info in candidates}
        order: list[PluginInfo] = []
        state: dict[str, str] = {}  # visiting, done

        def visit(info: PluginInfo, chain: list[str]) -> None:
            if state.get(info.id) == "done":
                return
            if state.get(info.id) == "visiting":
                cycle = chain[chain.index(info.id):] + [info.id]
                for plugin_id in cycle[:-1]:
                    by_id[plugin_id].status = "failed"
                    by_id[plugin_id].error = "循环依赖：" + " → ".join(cycle)
                    log.warning("plugin %s not loaded: %s", plugin_id, by_id[plugin_id].error)
                return
            state[info.id] = "visiting"
            for dependency in info.requires:
                if dependency in by_id:
                    visit(by_id[dependency], chain + [info.id])
            state[info.id] = "done"
            order.append(info)

        for info in candidates:
            visit(info, [])
        return order

    def _load_one(self, info: PluginInfo) -> None:
        if info.status != "found":
            return
        for dependency in info.requires:
            other = self.get(dependency)
            if other is None:
                info.status, info.error = "failed", f"缺少依赖插件 {dependency}"
            elif other.status != "loaded":
                info.status, info.error = "failed", f"依赖插件 {dependency} 未能加载：{other.error}"
            if info.status == "failed":
                info.waiting_for_dependencies = True
                log.warning("plugin %s not loaded: %s", info.id, info.error)
                return
        try:
            info.module_object = _import(info)
            register = getattr(info.module_object, "register", None)
            if not callable(register):
                raise AttributeError("模块没有 register(context) 函数")
            register(PluginContext(self, info))
        except Exception as exc:
            self._unload(info)
            info.status, info.error = "failed", _describe(exc)
            log.exception("plugin %s failed to load", info.id)
            return
        info.status = "loaded"
        for warning in info.warnings:
            log.warning("plugin %s: %s", info.id, warning)

    def loaded(self) -> list[str]:
        return [info.id for info in self.plugins if info.status == "loaded"]

    def get(self, plugin_id: str) -> PluginInfo | None:
        matches = [info for info in self.plugins if info.id == plugin_id and info.status != "duplicate"]
        return next((info for info in matches if info.status not in ("invalid", "incompatible")),
                    matches[0] if matches else None)

    # -------------------------------------------------------- uninstalling
    def uninstall_blocker(self, info: PluginInfo) -> str:
        """Why the manager cannot uninstall ``info``, or "" when it can."""
        directory = install_directory()
        try:
            inside = info.folder.parent.resolve() == directory.resolve()
        except OSError:
            inside = False
        if not inside:
            return f"该插件不在插件目录 {directory} 中，请关闭程序后手动移除：{info.folder}"
        return ""

    def uninstall_pending(self, info: PluginInfo) -> bool:
        """Whether ``info``'s folder is to be deleted at the next start."""
        directory = install_directory()
        return (info.status == "uninstalling"
                or (not self.uninstall_blocker(info) and info.folder.name in pending_uninstalls(directory)))

    def dependants(self, info: PluginInfo) -> list[PluginInfo]:
        """The plugins that need ``info``, directly or through others."""
        if self.get(info.id) is not info:
            return []
        needed, result = {info.id}, []
        candidates = [p for p in self.plugins if p is not info and p.status not in ("invalid", "incompatible", "duplicate")]
        changed = True
        while changed:
            changed = False
            for other in candidates:
                if other not in result and needed.intersection(other.requires):
                    result.append(other)
                    needed.add(other.id)
                    changed = True
        return [p for p in candidates if p in result]

    def uninstall(self, info: PluginInfo) -> bool:
        """Delete ``info``'s folder now, or at the next start when its code is running or a file is in use.

        Returns True when the folder is gone now. Settings (parameters, shortcuts) stay.
        """
        blocker = self.uninstall_blocker(info)
        if blocker:
            raise PluginUninstallError(blocker)
        if self.uninstall_pending(info):
            return False
        directory = install_directory()
        try:
            with _locked(directory, 2000):
                if info.status not in RUNNING and _remove_folder(info.folder):
                    self.plugins.remove(info)
                    removed = True
                else:
                    _write_pending(directory, [*pending_uninstalls(directory), info.folder.name])
                    removed = False
        except OSError as exc:
            raise PluginUninstallError(f"无法卸载插件 {info.name or info.id}：{exc}") from exc
        log.info("plugin %s %s", info.folder, "uninstalled" if removed else "will be uninstalled at the next start")
        self.pluginsChanged.emit()
        return removed

    def cancel_uninstall(self, info: PluginInfo) -> None:
        """Keep ``info`` after all. One whose folder survived a pending uninstall loads now."""
        directory = install_directory()
        try:
            with _locked(directory, 2000):
                _write_pending(directory, [n for n in pending_uninstalls(directory) if n != info.folder.name])
        except OSError as exc:
            raise PluginUninstallError(f"无法撤销卸载：{exc}") from exc
        if info.status != "uninstalling":
            self.pluginsChanged.emit()
        elif self.get(info.id) is info:
            info.status, info.error = "found", ""
            self._start([info])
        else:
            info.status, info.error = "duplicate", "已有同名插件"
            self.pluginsChanged.emit()

    # ------------------------------------------------------ for PluginContext
    def add_action(self, info: PluginInfo, text: str, callback: Callable[[], None], *,
                   shortcut: str = "", tip: str = "", needs_image: bool = False, name: str = "",
                   in_context_menu: bool = True) -> QAction:
        action = QAction(text, self.window)
        hidden = not bool(in_context_menu)
        action.setProperty("needsImage", bool(needs_image))
        action.setProperty("pluginId", info.id)
        action.setProperty("actionName", name or text)
        action.setProperty("defaultShortcut", QKeySequence(shortcut).toString(_PORTABLE) if shortcut else "")
        action.setProperty("tip", tip or text)
        action.setProperty("defaultContextMenuHidden", hidden)
        action.setProperty("contextMenuHidden", hidden)
        stored = self.settings.value(self.shortcut_key(action))
        wanted = shortcut if stored is None else str(stored)
        error = self.apply_shortcut(action, wanted)
        if error:
            info.warnings.append(error)
        action.triggered.connect(lambda _=False: self._call(info, callback))
        self.window.addAction(action)  # the shortcut works anywhere in the window
        self.window.plugin_actions.append(action)
        info.actions.append(action)
        return action

    def add_menu(self, info: PluginInfo, title: str, *, tip: str = "") -> QMenu:
        menu = QMenu(str(title), self.window)
        menu.setToolTipsVisible(True)
        action = menu.menuAction()
        action.setProperty("pluginId", info.id)
        action.setProperty("needsImage", False)
        action.setProperty("tip", tip or str(title))
        action.setProperty("defaultContextMenuHidden", False)
        action.setProperty("contextMenuHidden", False)
        action.setToolTip(tip or str(title))
        self.window.plugin_actions.append(action)
        info.actions.append(action)
        return menu

    def set_action_in_context_menu(self, info: PluginInfo, action: QAction, visible: bool) -> None:
        if action not in self.window.plugin_actions or action is self.shortcuts_action:
            raise ValueError("只能控制已注册的插件菜单项")
        hidden = self._hidden_menu_actions.setdefault(info.id, set())
        if visible:
            hidden.discard(action)
            if not hidden:
                self._hidden_menu_actions.pop(info.id, None)
        else:
            hidden.add(action)
        self._sync_action_menu_visibility(action)

    def _sync_action_menu_visibility(self, action: QAction) -> None:
        default_hidden = bool(action.property("defaultContextMenuHidden"))
        hidden_by_plugin = any(action in actions for actions in self._hidden_menu_actions.values())
        action.setProperty("contextMenuHidden", default_hidden or hidden_by_plugin)

    def _release_menu_controls(self, info: PluginInfo) -> None:
        released = self._hidden_menu_actions.pop(info.id, set())
        for action in released:
            self._sync_action_menu_visibility(action)
        if self._huds_collapsed_by == info.id:
            self._huds_collapsed = False
            self._huds_collapsed_by = None
            self._refresh_all_huds()

    def snapshot(self) -> DisplaySnapshot | None:
        return self.window.display_snapshot()

    def export_layers(self):
        names = {info.id: info.name for info in self.plugins if info.status == "loaded"}
        frame = self.window.frame
        return self.window.canvas.export_layers(names, fits=frame.is_fits) if frame else ()

    def frame_view(self) -> FrameView | None:
        frame = self.window.frame
        if frame is None:
            return None
        data = None
        if frame.is_fits and frame.data is not None:
            data = frame.data.view()
            data.flags.writeable = False
        return FrameView(path=frame.path, kind=frame.kind, width=frame.width, height=frame.height,
                         data=data, hdu=frame.hdu_index if frame.is_fits else None, plane=frame.plane,
                         unit=frame.unit, wcs=frame.wcs, file_stamp=frame.file_stamp,
                         header=frame.header if frame.is_fits else "",
                         primary_header=getattr(frame, "primary_header", ""))

    def file_sequence(self) -> FileSequence:
        paths = tuple(self.window.file_list())
        frame = self.window.frame
        index = paths.index(frame.path) if frame is not None and frame.path in paths else -1
        return FileSequence(paths, index)

    def show_file(self, path: Path) -> bool:
        return self.window.show_file(path)

    def open_window(self, path: Path) -> bool:
        if not path.exists():
            return False
        program, arguments = launch_command(path)
        return bool(self.launcher(program, arguments))

    def ask_save_path(self, caption: str, suggested: Path, file_filter: str) -> Path | None:
        chosen = self.save_dialog(caption, str(suggested), file_filter)
        return Path(chosen) if chosen else None

    def toast(self, text: str) -> None:
        self.window.canvas.show_toast(text, 2500)

    def provide(self, info: PluginInfo, name: str, service: Any) -> None:
        if info.status not in ("found", "loaded"):
            raise LookupError("已停用插件不能提供服务")
        owner = self.services.get(name)
        if owner is not None and owner[0] != info.id:
            raise ValueError(f"服务“{name}”已由插件 {owner[0]} 提供")
        self.services[name] = (info.id, service)

    def service(self, name: str) -> Any:
        if name not in self.services:
            raise LookupError(f"没有名为“{name}”的服务；提供它的插件须已启用，并写在 requires 中")
        return self.services[name][1]

    # ------------------------------------------------------------ picking
    def pick_point(self, info: PluginInfo, callback: Callable[[float, float], None], prompt: str) -> None:
        if info.status not in ("found", "loaded"):
            return
        self.window.canvas.begin_pick(prompt)  # cancels a running pick, which clears self._pick
        self._pick = (info, callback)

    def is_picking(self, info: PluginInfo) -> bool:
        return self._pick is not None and self._pick[0] is info

    def cancel_pick(self, info: PluginInfo) -> None:
        if self.is_picking(info):
            self.window.canvas.cancel_pick()

    def _on_picked(self, point: QPointF) -> None:
        pick, self._pick = self._pick, None
        frame = self.window.frame
        if pick is None or frame is None or not (0 <= point.x() < frame.width and 0 <= point.y() < frame.height):
            return
        info, callback = pick
        x, y = to_data(frame, point.x(), point.y())
        self._call(info, lambda: callback(x, y))

    def _on_pick_cancelled(self) -> None:
        self._pick = None

    # ----------------------------------------------------------- overlays
    def overlay_add_circle(self, info: PluginInfo, x: float, y: float, radius: float,
                           color: QColor, width: float, *, dashed: bool = False) -> None:
        frame = self._overlay_target()
        u, v = to_canvas(frame, x, y)
        self._add_shape(info, OverlayCircle(u, v, float(radius), QColor(color), float(width), bool(dashed)))

    def overlay_add_cross(self, info: PluginInfo, x: float, y: float, size: float,
                          color: QColor, width: float) -> None:
        frame = self._overlay_target()
        u, v = to_canvas(frame, x, y)
        self._add_shape(info, OverlayCross(u, v, float(size), QColor(color), float(width)))

    def overlay_add_line(self, info: PluginInfo, points: tuple[tuple[float, float], ...],
                         color: QColor, width: float, *, dashed: bool = False) -> None:
        frame = self._overlay_target()
        canvas_points = tuple(to_canvas(frame, x, y) for x, y in points)
        self._add_shape(info, OverlayLine(canvas_points, QColor(color), float(width), bool(dashed)))

    def overlay_add_text(self, info: PluginInfo, x: float, y: float, text: str, color: QColor,
                         size: float, dx: float, dy: float) -> None:
        frame = self._overlay_target()
        u, v = to_canvas(frame, x, y)
        self._add_shape(info, OverlayText(u, v, str(text), QColor(color), float(size), float(dx), float(dy)))

    def _overlay_target(self):
        frame = self.window.frame
        if frame is None:
            raise RuntimeError("没有显示中的图像")
        self._show_overlays(_frame_identity(frame))
        return frame

    def _add_shape(self, info: PluginInfo, shape: OverlayShape) -> None:
        if info.status not in ("found", "loaded"):
            return
        shapes = self._overlays.setdefault(self._overlay_frame, {}).setdefault(info.id, [])
        shapes.append(shape)
        self.window.canvas.set_overlay(info.id, shapes)

    def overlay_clear(self, info: PluginInfo) -> None:
        """Remove the plugin's shapes from the frame shown; other frames keep theirs."""
        layers = self._overlays.get(self._overlay_frame, {})
        layers.pop(info.id, None)
        if not layers:
            self._overlays.pop(self._overlay_frame, None)
        self.window.canvas.set_overlay(info.id, [])

    def overlay_count(self, info: PluginInfo) -> int:
        return len(self._overlays.get(self._overlay_frame, {}).get(info.id, []))

    def _show_overlays(self, identity: tuple | None) -> None:
        """Put the shapes drawn on frame ``identity`` on the canvas, in place of the previous frame's."""
        if identity == self._overlay_frame:
            return
        for plugin_id in self._overlays.get(self._overlay_frame, {}):
            self.window.canvas.set_overlay(plugin_id, [])
        if (identity is not None and self._overlay_frame is not None
                and identity[0] == self._overlay_frame[0] and identity[-1] != self._overlay_frame[-1]):
            self._overlays.pop(self._overlay_frame, None)  # a repeatedly overwritten live file
        self._overlay_frame = identity
        for plugin_id, shapes in self._overlays.get(identity, {}).items():
            self.window.canvas.set_overlay(plugin_id, shapes)

    def _forget_overlays(self, info: PluginInfo) -> None:
        """Remove the plugin's shapes from every frame."""
        for identity in list(self._overlays):
            self._overlays[identity].pop(info.id, None)
            if not self._overlays[identity]:
                del self._overlays[identity]
        self.window.canvas.set_overlay(info.id, [])

    # ------------------------------------------- HUD panels (experimental)
    def hud_update(self, info: PluginInfo, **changes) -> None:
        if info.status not in ("found", "loaded"):
            return
        state = self._huds.setdefault(info.id, HudState())
        for name, value in changes.items():
            setattr(state, name, value)
        self._show_hud(info)

    def hud_visible(self, info: PluginInfo) -> bool:
        state = self._huds.get(info.id)
        return state is not None and state.visible

    def hud_on_click(self, info: PluginInfo, callback: Callable[[], None] | None) -> None:
        self.hud_update(info, on_click=callback)

    def hud_state(self, plugin_id: str) -> HudState | None:
        return self._huds.get(plugin_id)

    def _hud_toggle_action(self, info: PluginInfo) -> QAction | None:
        actions = [a for a in info.actions if a.menu() is None]
        if info.hud is not None and info.hud.action:
            for action in actions:
                if action.property("actionName") == info.hud.action:
                    return action
            return None
        checkable = [a for a in actions if a.isCheckable()]
        for action in checkable:
            name = str(action.property("actionName") or "").lower()
            if name in ("hud", "toggle_hud") or "hud" in name or "hud" in action.text().lower():
                return action
        if len(checkable) == 1:
            return checkable[0]
        return None

    def hud_plugins(self) -> list[HudEntry]:
        entries: list[HudEntry] = []
        for info in self.plugins:
            if info.status != "loaded" or info.hud is None:
                continue
            toggle = self._hud_toggle_action(info)
            state = self._huds.get(info.id)
            label = (info.hud.label
                     or (toggle.text() if toggle is not None else "")
                     or (state.title if state is not None and state.title else "")
                     or info.name or info.id)
            entries.append(HudEntry(
                plugin_id=info.id,
                plugin_name=info.name or info.id,
                label=label,
                toggle_action=toggle,
                visible=bool(state is not None and state.visible),
            ))
        return entries

    def set_hud_visible(self, plugin_id: str, visible: bool) -> bool:
        info = self.get(plugin_id)
        if info is None or info.status != "loaded" or info.hud is None:
            return False
        self.hud_update(info, visible=bool(visible))
        return True

    def huds_collapsed(self) -> bool:
        return self._huds_collapsed

    def set_huds_collapsed(self, info: PluginInfo, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        if self._huds_collapsed == collapsed:
            if collapsed:
                self._huds_collapsed_by = info.id
            return
        self._huds_collapsed = collapsed
        self._huds_collapsed_by = info.id if collapsed else None
        self._refresh_all_huds()

    def _refresh_all_huds(self) -> None:
        for info in self.plugins:
            if info.id in self._huds:
                self._show_hud(info)

    def on_frame_changed(self, info: PluginInfo, callback: Callable[[], None]) -> None:
        self._frame_callbacks.append((info, callback))

    def on_files_changed(self, info: PluginInfo, callback: Callable[[], None]) -> None:
        self._files_callbacks.append((info, callback))

    def on_plugins_changed(self, info: PluginInfo, callback: Callable[[], None]) -> None:
        self._plugins_callbacks.append((info, callback))

    def _show_hud(self, info: PluginInfo) -> None:
        """Put the plugin's panel on the canvas, or take it off when hidden, collapsed or not running."""
        state = self._huds.get(info.id)
        panel = None
        # "found": still registering; a failure there removes the panel again (_unload).
        if not self._huds_collapsed and state is not None and state.visible and info.status in ("found", "loaded"):
            order = next((i for i, other in enumerate(self.plugins) if other is info), len(self.plugins))
            panel = HudPanel(state.title, state.rows, order, state.on_click is not None)
        self.window.canvas.set_hud(info.id, panel)

    def _on_hud_clicked(self, plugin_id: str) -> None:
        info, state = self.get(plugin_id), self._huds.get(plugin_id)
        if info is not None and state is not None and state.on_click is not None:
            self._call(info, state.on_click)

    # ---------------------------------------------------------- shortcuts
    def shortcut_key(self, action: QAction) -> str:
        return f"plugins/{action.property('pluginId')}/shortcuts/{action.property('actionName')}"

    def plugin_shortcut_actions(self) -> list[QAction]:
        """Plugin actions whose shortcut the user may change."""
        return [action for info in self.plugins if info.status in ("loaded", "disabled")
                for action in info.actions if action.menu() is None]

    def shortcut_owner(self, sequence: QKeySequence, exclude: QAction | None = None) -> str:
        """The name of the action using ``sequence`` in this window, or ""."""
        text = sequence.toString(_PORTABLE)
        for action in self.window.actions():
            if action is exclude:
                continue
            if any(s.toString(_PORTABLE) == text for s in action.shortcuts()):
                return action.text().strip("‹› ") or action.toolTip()
        return ""

    def apply_shortcut(self, action: QAction, text: str) -> str:
        """Put ``text`` ("" for none) on ``action``; an error message instead when it cannot be used."""
        sequence = QKeySequence(text) if text else QKeySequence()
        if text and sequence.isEmpty():
            return f"无法识别的快捷键 {text!r}，已忽略"
        if not sequence.isEmpty():
            owner = self.shortcut_owner(sequence, exclude=action)
            if owner:
                return f"快捷键 {sequence.toString(_NATIVE)} 已被“{owner}”占用，已忽略"
        action.setShortcut(sequence)
        tip = action.property("tip") or action.text()
        action.setToolTip(f"{tip}  ({sequence.toString(_NATIVE)})" if not sequence.isEmpty() else tip)
        return ""

    def set_shortcut(self, action: QAction, text: str) -> str:
        """Change a plugin action's shortcut and remember it; returns an error message or ""."""
        portable = QKeySequence(text).toString(_PORTABLE) if text else ""
        error = self.apply_shortcut(action, portable)
        if error:
            return error
        if portable == (action.property("defaultShortcut") or ""):
            self.settings.remove(self.shortcut_key(action))
        else:
            self.settings.setValue(self.shortcut_key(action), portable)
        return ""

    def reset_shortcut(self, action: QAction) -> str:
        return self.set_shortcut(action, action.property("defaultShortcut") or "")

    def _add_shortcuts_action(self) -> None:
        if self.shortcuts_action is not None or not self.plugin_shortcut_actions():
            return
        action = QAction(SHORTCUTS_TEXT, self.window)
        action.setToolTip("更改插件功能的快捷键")
        action.setProperty("pluginManagement", True)
        action.triggered.connect(self.edit_shortcuts)
        self.window.addAction(action)
        self.window.plugin_actions.append(action)
        self.shortcuts_action = action

    def edit_shortcuts(self) -> None:
        from .plugin_dialogs import ShortcutDialog
        ShortcutDialog(self, self.window).exec()

    # ------------------------------------------------------------ guarding
    def _call(self, info: PluginInfo, callback: Callable[[], None]) -> None:
        if info.status != "loaded":
            return
        try:
            callback()
        except Exception as exc:
            info.failures += 1
            info.error = _describe(exc)
            log.exception("plugin %s failed", info.id)
            if info.failures >= MAX_FAILURES:
                self._disable(info)
            else:
                self.toast(f"插件“{info.name}”出错：{exc}")

    def _disable(self, info: PluginInfo) -> None:
        """Make the whole affected group unavailable before any cleanup can re-enter the GUI."""
        group = [info] + [p for p in self.dependants(info) if p.status == "loaded"]
        owners = {p.id for p in group}
        for plugin in group:
            plugin.status = "disabled"
            if plugin is not info:
                plugin.error = f"依赖插件 {info.id} 已停用"
            for action in plugin.actions:
                action.setEnabled(False)
        for name, (owner, _) in list(self.services.items()):
            if owner in owners:
                del self.services[name]
        for plugin in reversed(group):
            self._cleanup(plugin)
        self.pluginsChanged.emit()
        extra = f"，同时停用 {len(group) - 1} 个依赖插件" if len(group) > 1 else ""
        self.toast(f"插件“{info.name}”多次出错，本次运行中已停用{extra}")

    def _unload(self, info: PluginInfo) -> None:
        """Undo what a plugin did before its registration failed."""
        self._cleanup(info)
        for action in info.actions:
            for hidden in self._hidden_menu_actions.values():
                hidden.discard(action)
            menu = action.menu()
            if menu is not None:
                menu.deleteLater()
            else:
                self.window.removeAction(action)
                action.deleteLater()
            if action in self.window.plugin_actions:
                self.window.plugin_actions.remove(action)
        info.actions.clear()

    def _cleanup(self, info: PluginInfo) -> None:
        for callback in reversed(info.disable_callbacks):
            try:
                callback()
            except Exception:
                log.exception("plugin %s cleanup failed", info.id)
        info.disable_callbacks.clear()
        self._release_menu_controls(info)
        for name in [n for n, (owner, _) in self.services.items() if owner == info.id]:
            del self.services[name]
        if self._pick is not None and self._pick[0] is info:
            self.window.canvas.cancel_pick()
        self._forget_overlays(info)
        self._huds.pop(info.id, None)
        self.window.canvas.set_hud(info.id, None)
        self._frame_callbacks = [(owner, cb) for owner, cb in self._frame_callbacks if owner is not info]
        self._files_callbacks = [(owner, cb) for owner, cb in self._files_callbacks if owner is not info]
        self._plugins_callbacks = [(owner, cb) for owner, cb in self._plugins_callbacks if owner is not info]

    def _on_plugins_changed(self) -> None:
        for info, callback in list(self._plugins_callbacks):
            self._call(info, callback)

    def _on_files_changed(self) -> None:
        for info, callback in list(self._files_callbacks):
            self._call(info, callback)

    def _on_frame_changed(self) -> None:
        identity = _frame_identity(self.window.frame)
        self._show_overlays(identity)  # the shapes drawn on this frame earlier, if any
        if identity != self._shown_frame:  # another image, HDU or plane; not new display settings
            self._shown_frame = identity
            for info, callback in list(self._frame_callbacks):
                self._call(info, callback)
        self._refresh_enabled()

    def _refresh_enabled(self) -> None:
        has_image = self.window.canvas.has_image()
        for info in self.plugins:
            for action in info.actions:
                action.setEnabled(info.status == "loaded"
                                  and (has_image or not action.property("needsImage")))

    def _file_dialog(self, caption: str, suggested: str, file_filter: str) -> str:
        from PySide6.QtWidgets import QFileDialog
        chosen, _ = QFileDialog.getSaveFileName(self.window, caption, suggested, file_filter)
        return chosen


def start_plugins(window, settings: QSettings | None = None) -> PluginHost:
    """Create the host now and load plugins once the event loop runs, after the first file request."""
    host = PluginHost(window, settings)
    QTimer.singleShot(0, host.load)
    return host
