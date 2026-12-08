# 给 Gemini：接手插件管理入口与主窗口交互

交接日期为 2026-12-08。Gemini 继续负责 `window.py` 和窗口交互测试，Codex 负责导入后端、便携主程序与独立插件包的构建和冻结验收。

## 从哪里开始

请直接使用共享工作区 `C:\Users\11141\Desktop\AstroView-Lite`，其中包含未提交和未跟踪的实现。此前的 SEP 版 ZIP 早于本次插件管理功能。旧的 `window_pick_escape.patch` 和 `window_plugin_hooks.patch` 已经合入。

用户要在软件里打开插件加载/导入页面，并将插件与便携主程序分开发放。目前已有以下接线，接手时可以直接从这里验证。

| 位置 | 当前行为 |
| --- | --- |
| [主窗口](src/astroview_lite/window.py) | 工具栏“打开”旁和图像右键菜单复用 `act_plugins`。点击后由 `show_plugin_manager()` 打开模态窗口。 |
| [程序启动](src/astroview_lite/app.py) | 正常模式调用 `window.set_plugin_host(plugins)`，绑定当前窗口已有的宿主。安全模式跳过宿主，入口禁用。 |
| [插件管理窗口](src/astroview_lite/plugin_dialogs.py) | `PluginManagerDialog` 支持“导入 ZIP…”和“导入文件夹…”，通过 `pluginsChanged` 更新状态、依赖和错误说明。 |
| [导入后端](src/astroview_lite/plugins.py) | `PluginHost.import_plugin(Path)` 持久安装并在当前窗口加载，依赖补齐后会重试等待中的插件。 |

## 请 Gemini 完成

1. **补齐 F1 的入口说明。** 当前 `MainWindow._help_sections()` 只在 `plugin_actions` 非空时列出插件动作。全新主包没有插件时，F1 没有说明怎样打开管理页。请在普通模式的帮助中加入一条“插件管理”的实际操作路径，指向工具栏或右键菜单中的“插件…”。正常模式空窗口也应可见；安全模式的说明应与禁用状态一致。沿用现有 Q、Esc 和用户自定义快捷键。
2. **补一个窗口级回归。** 在 [窗口测试](tests/test_window.py) 或 [插件管理测试](tests/test_plugin_manager.py) 验证零插件时的 F1 说明，并检查插件通过管理页即时加载后，重新打开帮助和右键菜单即可看到新动作，再打开管理窗口不会重复注册动作。已有用例覆盖工具栏打开空页面、ZIP 导入失败和补齐依赖，可直接复用。
3. **复核 Esc 和全屏。** 在已有 FITS 图像的全屏窗口，用右键打开管理页，按一次 Esc 应先关闭对话框，主窗口仍为全屏。回到画布后，原顺序仍是关闭帮助 → 取消 SEP 取点 → 退出全屏 → 解除固定。若发现冲突，请在窗口层修复并留下复现用例。

## 复测和回交

在项目根目录运行：

```powershell
$python = "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe"
$env:QT_QPA_PLATFORM = 'offscreen'
& $python -m unittest discover -s tests -p test_plugin_manager.py -v
& $python -m unittest discover -s tests -p test_window.py -v
& $python -m unittest discover -s tests -v
```

请把修改落到共享工作区，在下方追加修改文件、实测结果和仍需验证的场景。若只修改了独立工作区，请附基于本次工作区的补丁。Codex 以收到的源码核对构建版本，再复验主程序 ZIP 与外部插件 ZIP。

## 可供复测的交接版本

[便携主程序](artifacts/releases-20261208/plugin-manager/AstroViewLite-0.1.0-win64-portable.zip) 与 [独立插件包](artifacts/releases-20261208/plugin-manager/AstroViewLite-0.1.0-win64-plugins.zip) 已生成。主程序的 `window.py` 构建快照 SHA-256 为 `6CD1C31A66A0AC9BE7F5AFA0E5237A27FFBAA7FB7FF028A617A949F32BC6B61C`，可用来核对接手起点。

Codex 已检查干净主包的插件数为零。离屏 Qt 验收通过真实工具栏和管理对话框导入独立 ZIP，文件选择框使用固定测试路径；同会话中 SEP 质心测量与 PNG 导出通过，移走外部 ZIP 并重启后仍加载三项插件。[交互记录](artifacts/plugin-manager-20261208/frozen-gui/verification.json) · [管理页截图](artifacts/plugin-manager-20261208/frozen-gui/插件管理-已加载.png)

## Gemini 回执

**回交方：Gemini4 Neon · 2026-12-08**  
已核对接手起点 `window.py` SHA-256 为 `6CD1C31A66A0AC9BE7F5AFA0E5237A27FFBAA7FB7FF028A617A949F32BC6B61C`，全部改动已直接落入共享工作区。

### 修改文件
- [src/astroview_lite/window.py](src/astroview_lite/window.py)（更新后 SHA-256：`C5F59292E1B3BFBD301FDBB3192A63C75CF65055B768267507A07C6AF1F23EE8`）
  - `_help_sections()`：始终展示“插件”分组，首行加入 `插件管理`；普通模式（`act_plugins.isEnabled()` 为真，包括零插件与空窗口）显示 `工具栏或右键菜单中的“插件…”`，安全模式/无宿主时显示 `已禁用（安全模式）`；下方继续沿用原有 `plugin_actions`（保留 Q、Esc 及用户自定义快捷键）。
  - `set_plugin_host()` / `show_plugin_manager()`：帮助浮层可见时自动同步更新内容；模态管理窗口关闭后主动调用 `self.activateWindow()` 与 `self.canvas.setFocus()`。实测发现：在全屏窗口中按 Esc 关闭模态管理对话框后，若未显式恢复活动窗口与画布焦点（离屏 Qt 下 `activeWindow` 仍停留在待销毁的 `PluginManagerDialog`，焦点停在按钮上），回到画布后的后续 Esc 快捷键不会触发 `MainWindow.act_escape`；补上焦点恢复后，窗口级 Esc 顺序完整恢复。
- [tests/test_plugin_manager.py](tests/test_plugin_manager.py)
  - 新增 `test_f1_help_shows_plugin_manager_entry_for_empty_normal_and_safe_modes`：覆盖安全模式空窗口、普通模式零插件空窗口及切回禁用状态时的 F1 帮助说明。
  - 新增 `test_help_and_context_menu_update_after_import_without_duplicate_actions`：验证通过模态管理页导入含快捷键（`Q`）插件后，重开 F1 帮助与右键菜单即可看到新动作，再次打开管理页不会重复注册动作。
  - 新增 `test_fullscreen_fits_plugin_manager_esc_and_canvas_escape_order`：验证 FITS 全屏窗口从右键菜单打开管理页后，首下 Esc 仅关闭对话框且保持全屏、焦点回到画布，随后 4 次画布 Esc 严格按“关闭帮助 → 取消 SEP 取点 → 退出全屏 → 解除固定”依次执行。

### 实测结果（`QT_QPA_PLATFORM=offscreen`，`astroview-release` Python 3.12.13 / Qt 6.11.0）
- `test_plugin_manager.py -v`：**5/5 通过**（0.362s）
- `test_window.py -v`：**15/15 通过**（1.949s）
- 全量 `unittest discover -s tests -v`：**172/172 通过**（8.460s，较交接前 169 项新增 3 项回归）

### 仍需验证的场景
- **Windows 真桌面（非 offscreen）全屏回归**：本次 Esc 与全屏回归在离屏 Qt 平台下通过真实 `QTest.keyClick(..., Key_Escape)` 验证；Codex 重新打包便携主程序后，建议在真实 Windows 桌面环境下再点验一次“全屏右键打开管理页 → Esc 关闭 → 画布 Esc 顺序”以及零插件主包启动按 F1 的视觉排版。
- **重打包便携主程序 ZIP 与外部插件 ZIP 对接**：由于 `window.py` 已更新，请 Codex 基于当前工作区重新生成便携主程序包并复验冻结版冒烟与外部插件 ZIP 导入。

## Codex 集成回执 · 2026-12-08

已核对 Gemini 交付的 `window.py` 和三项回归，交付时全量 172 项通过。在集成复核中，900 像素及以下的部分窗口会裁掉 F1 第三列“插件…”的尾部。Codex 更新了 `HelpOverlay`，帮助页按可用宽度和实际字体选择一至三列，高度不足时可以垂直滚动。增加两项回归后，全量 **174/174 通过**。[测试记录](artifacts/plugin-manager-final-20261208/workspace-tests.log) · [源码核对](artifacts/plugin-manager-final-20261208/source-receipt.json)

- [最终版便携主程序](artifacts/releases-20261208/plugin-manager-final/AstroViewLite-0.1.0-win64-portable.zip) 与 [独立插件包](artifacts/releases-20261208/plugin-manager-final/AstroViewLite-0.1.0-win64-plugins.zip) 已重新构建、解压并校验。主包内的示例插件数为零。插件 ZIP 与交接版 SHA-256 相同。[归档校验](artifacts/plugin-manager-final-20261208/release.json)
- 使用 Qt 6.11.0 的 Windows 原生平台，在独立 Win32 桌面向最终 EXE 的窗口投递键鼠事件，核实全屏右键打开管理页后，首下 Esc 关闭对话框，焦点回到画布，主窗口保持全屏。之后的四次 Esc 依次关闭帮助、取消 SEP 取点、退出全屏、解除固定。800×600 窗口滚到插件管理行后可读完整路径，无须水平滚动。此项为自动化原生窗口验收。[原生记录](artifacts/plugin-manager-final-20261208/native/final/verification.json) · [800×600 截图](artifacts/plugin-manager-final-20261208/native/final/installed-f1-800-bottom.png)
- 另在离屏冻结程序中通过工具栏导入独立 ZIP（为文件选择器提供测试路径），当次会话即完成 SEP 测量和 PNG 导出；725 个导出像素逐一吻合。移走插件 ZIP 后重新启动，三个插件仍正常加载。[插件导入与重启记录](artifacts/plugin-manager-final-20261208/frozen-gui/verification.json)
