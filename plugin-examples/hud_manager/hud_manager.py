"""HUD management plugin for AstroView Lite.

Collects every loaded plugin that declares ``hud`` in its ``plugin.json`` into
a single right-click submenu ("HUD 管理"), folds their individual HUD toggle
entries out of the top-level context menu without disabling their shortcuts,
and offers Show All / Hide All plus a temporary Collapse All toggle (Shift+W)
that hides canvas HUD panels without losing individual toggle states.

Requires AstroView Lite 0.3.1 or newer (experimental API 1 HUD management hooks).
"""
from __future__ import annotations

from typing import Any

from PySide6.QtGui import QAction, QKeySequence

MENU_TITLE = "HUD 管理"
COLLAPSE_TEXT = "暂收全部 HUD"
COLLAPSE_SHORTCUT = "Shift+W"
COLLAPSE_ACTION_NAME = "collapse_all"
VISIBILITY_PREFIX = "visibility/"

_REQUIRED_CONTEXT_METHODS = (
    "add_menu",
    "hud_plugins",
    "set_hud_visible",
    "huds_collapsed",
    "set_huds_collapsed",
    "set_action_in_context_menu",
    "on_plugins_changed",
)


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("true", "1", "yes", "on")


class HudManager:
    """Manages the right-click HUD option list, action folding and collapse state."""

    def __init__(self, context):
        self.context = context
        self._connected_actions: set[QAction] = set()
        self._initialized_minimal: set[str] = set()
        self._cleaned_up = False

        self.menu = context.add_menu(
            MENU_TITLE,
            tip="集中管理和收纳所有声明为 HUD 的插件",
        )
        self.collapse_action = context.add_action(
            COLLAPSE_TEXT,
            self.toggle_collapsed,
            shortcut=COLLAPSE_SHORTCUT,
            name=COLLAPSE_ACTION_NAME,
            tip="临时收起或展开画布上的全部 HUD，不改变各项开关状态",
            in_context_menu=False,
        )
        self.collapse_action.setCheckable(True)
        self.collapse_action.setChecked(self.is_collapsed())

        self.menu.aboutToShow.connect(self.populate_menu)
        context.on_plugins_changed(self.sync)

        parent = context.dialog_parent()
        if parent is not None and hasattr(parent, "destroyed"):
            parent.destroyed.connect(self.cleanup)

        self.sync()

    # ------------------------------------------------------------ public API
    def entries(self) -> list:
        """All loaded plugins that declared themselves as HUDs."""
        return list(self.context.hud_plugins())

    def is_collapsed(self) -> bool:
        return bool(self.context.huds_collapsed())

    def set_collapsed(self, collapsed: bool, *, quiet: bool = False) -> None:
        collapsed = bool(collapsed)
        self.context.set_huds_collapsed(collapsed)
        self.collapse_action.setChecked(collapsed)
        if not quiet:
            if collapsed:
                key = self.collapse_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                self.context.toast(f"已暂收全部 HUD（按 {key} 展开）" if key else "已暂收全部 HUD")
            else:
                self.context.toast("已展开 HUD")

    def toggle_collapsed(self) -> None:
        collapsed = self.is_collapsed()
        if not collapsed and not self.entries():
            self.collapse_action.setChecked(False)
            self.context.toast("当前没有可收纳的 HUD 插件")
            return
        self.set_collapsed(not collapsed)

    def set_visible(self, plugin_id: str, visible: bool) -> bool:
        """Turn one declared HUD plugin on or off; returns False if not loaded as a HUD."""
        entry = next((item for item in self.entries() if item.plugin_id == plugin_id), None)
        if entry is None:
            return False
        visible = bool(visible)
        if entry.toggle_action is not None:
            if not entry.toggle_action.isEnabled():
                return False
            if self._entry_enabled(entry) != visible:
                entry.toggle_action.trigger()
        else:
            self.context.set_hud_visible(plugin_id, visible)
            self.context.set_setting(self._visibility_key(plugin_id), visible)
        if visible and self.is_collapsed():
            self.set_collapsed(False, quiet=True)
        return True

    def show_all(self) -> None:
        entries = self.entries()
        if not entries:
            self.context.toast("没有已声明的 HUD 插件")
            return
        if self.is_collapsed():
            self.set_collapsed(False, quiet=True)
        for entry in entries:
            if not self._entry_enabled(entry):
                self.set_visible(entry.plugin_id, True)
        self.context.toast("已显示全部 HUD")

    def hide_all(self) -> None:
        entries = self.entries()
        if not entries:
            self.context.toast("没有已声明的 HUD 插件")
            return
        for entry in entries:
            if self._entry_enabled(entry):
                self.set_visible(entry.plugin_id, False)
        if self.is_collapsed():
            self.set_collapsed(False, quiet=True)
        self.context.toast("已隐藏全部 HUD")

    # ------------------------------------------------------------ syncing & menu
    def sync(self) -> None:
        """Fold declared HUD toggle actions into the submenu and sync initial states."""
        if self._cleaned_up:
            return
        entries = self.entries()
        for entry in entries:
            toggle = entry.toggle_action
            if toggle is not None:
                self.context.set_action_in_context_menu(toggle, False)
                if toggle not in self._connected_actions:
                    self._connected_actions.add(toggle)
                    toggle.triggered.connect(
                        lambda _checked=False, pid=entry.plugin_id, act=toggle: self._on_toggle_triggered(pid, act)
                    )
            elif entry.plugin_id not in self._initialized_minimal:
                self._initialized_minimal.add(entry.plugin_id)
                stored = self.context.setting(self._visibility_key(entry.plugin_id))
                if stored is not None:
                    self.context.set_hud_visible(entry.plugin_id, _parse_bool(stored))
        self.collapse_action.setChecked(self.is_collapsed())
        self.populate_menu()

    def populate_menu(self) -> None:
        if self._cleaned_up:
            return
        menu = self.menu
        menu.clear()
        entries = self.entries()
        collapsed = self.is_collapsed()
        self.collapse_action.setChecked(collapsed)

        if not entries:
            empty = menu.addAction("（无已声明的 HUD 插件）")
            empty.setEnabled(False)
        else:
            for entry in entries:
                toggle = entry.toggle_action
                if toggle is not None and toggle.isCheckable() and entry.label == toggle.text():
                    menu.addAction(toggle)
                elif toggle is not None:
                    key = toggle.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                    text = f"{entry.label}\t{key}" if key else entry.label
                    item = menu.addAction(text)
                    item.setCheckable(True)
                    item.setChecked(self._entry_enabled(entry))
                    item.setEnabled(toggle.isEnabled())
                    item.setToolTip(toggle.toolTip())
                    item.triggered.connect(lambda _=False, act=toggle: act.trigger())
                else:
                    item = menu.addAction(entry.label)
                    item.setCheckable(True)
                    item.setChecked(entry.visible)
                    item.setToolTip(f"显示或隐藏 {entry.plugin_name} 的 HUD")
                    item.triggered.connect(
                        lambda checked=False, pid=entry.plugin_id: self.set_visible(pid, checked)
                    )

        menu.addSeparator()
        any_enabled = any(self._entry_enabled(entry) for entry in entries)
        all_enabled = bool(entries) and all(self._entry_enabled(entry) for entry in entries)

        show_all_action = menu.addAction("全部显示", self.show_all)
        show_all_action.setToolTip("打开所有已声明 HUD 插件的显示")
        show_all_action.setEnabled(bool(entries) and (collapsed or not all_enabled))

        hide_all_action = menu.addAction("全部隐藏", self.hide_all)
        hide_all_action.setToolTip("关闭所有已声明 HUD 插件的显示")
        hide_all_action.setEnabled(bool(entries) and any_enabled)

        menu.addSeparator()
        menu.addAction(self.collapse_action)

    def cleanup(self) -> None:
        self._cleaned_up = True
        self._connected_actions.clear()

    # ------------------------------------------------------------ internals
    def _entry_enabled(self, entry) -> bool:
        if entry.toggle_action is not None and entry.toggle_action.isCheckable():
            return bool(entry.toggle_action.isChecked())
        return bool(entry.visible)

    def _on_toggle_triggered(self, plugin_id: str, action: QAction) -> None:
        if self._cleaned_up or not self.is_collapsed():
            return
        if action.isCheckable():
            now_on = bool(action.isChecked())
        else:
            entry = next((item for item in self.entries() if item.plugin_id == plugin_id), None)
            now_on = bool(entry is not None and entry.visible)
        if now_on:
            self.set_collapsed(False, quiet=True)

    @staticmethod
    def _visibility_key(plugin_id: str) -> str:
        return f"{VISIBILITY_PREFIX}{plugin_id}"


def register(context) -> HudManager:
    if not all(callable(getattr(context, name, None)) for name in _REQUIRED_CONTEXT_METHODS):
        raise RuntimeError("需要 AstroView Lite 0.3.1 或更新")
    manager = HudManager(context)
    context.provide("hud_manager", manager)
    return manager
