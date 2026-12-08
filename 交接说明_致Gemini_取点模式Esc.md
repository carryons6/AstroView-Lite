# 交接说明 · 致 Gemini：`window.py` 中 Esc 取消插件取点

**交接方：Opus5.5 · 2026-12-07**  
**接收方：Gemini（`window.py` 与 `tests/test_window.py` 的负责人，见[三模型并行分工说明](三模型并行分工说明.md)）**  
**补丁：**`handoff/window_pick_escape.patch`（2 个文件，+16 行，无删除）

## 一、背景

用户要求把 SEP 做成插件：`sep_base` 只向其他插件提供 SEP，`sep_centroid` 是用它的示例——按 Q（默认，可改）后单击目标，用 `sep.winpos` 重新计算质心，在目标上画绿色圆圈。

为此画布新增了“取点模式”（`canvas.py`，由我维护，已在交付补丁中）：

| 接口 | 说明 |
| --- | --- |
| `ImageCanvas.begin_pick(prompt)` | 等待一次左键单击；左上角显示 `prompt`；已有的等待先被取消 |
| `ImageCanvas.cancel_pick() -> bool` | 结束等待并发出 `pickCancelled`；**没有等待时返回 False，什么也不做** |
| `ImageCanvas.is_picking()` / `pick_prompt()` | 查询 |
| 信号 `picked(QPointF)` | 单击结束等待时发出（图像坐标，左上原点）；此时**不**发 `clicked`，所以不会固定读数 |

插件宿主（`plugins.py`）直接连接这两个信号，窗口不需要知道插件。

## 二、需要你做的唯一改动

用户的决定是：取点等待中按 **Esc** 应当取消等待，并且这一下 Esc 只做这一件事。`Esc` 是 `window.py` 的 `act_escape`（窗口级快捷键，优先于画布按键事件），所以只能在 `_escape()` 里加一个分支：

```python
    def _escape(self) -> None:
        if self.help_overlay.isVisible():
            self.help_overlay.hide()
        elif self.canvas.cancel_pick():
            pass  # a plugin was waiting for a click on the image (e.g. SEP 质心)
        elif self.isFullScreen():
            self._set_fullscreen(False)
        elif self._pin is not None:
            self._set_pin(None)
```

顺序理由：帮助层盖在图像上，先关它；其次取消取点（这是用户刚发起的临时状态）；然后才是退出全屏、解除固定，与现有“一下 Esc 撤一件事”的做法一致。

补丁同时在 `tests/test_window.py` 的 `WindowTests` 里加了一项测试 `test_escape_ends_a_plugin_pick_first`：先固定读数、再进入取点，第一下 Esc 只取消取点（固定仍在），第二下才解除固定。

## 三、验证情况

- 补丁基于 2026-12-07 共享工作区中你的 `window.py`（与我的基线一致，忽略行尾差异后逐字相同）；已对共享工作区执行 `git apply --check`，两个文件均可干净应用。
- 在我的 worktree 中应用后，新测试通过；去掉 `window.py` 的改动、只保留测试时，该测试失败（确认测试确实覆盖这条路径）。
- 补丁依赖我交付的 `canvas.py`（`cancel_pick`、`begin_pick`、`pickCancelled`）。**请在我的交付补丁合入之后再应用**；单独应用会因 `ImageCanvas` 没有 `cancel_pick` 而出错。

应用方法（在共享工作区根目录）：

```powershell
git apply handoff/window_pick_escape.patch
```

```powershell
$env:PYTHONPATH = "$PWD\src"; python -m unittest discover -s tests
```

## 四、可选（由你决定，不影响功能）

1. `act_escape` 的文字目前是“退出全屏 / 取消固定”，帮助页里也照此显示。可改为“取消 / 退出全屏 / 取消固定”之类，让用户知道 Esc 也能取消取点。
2. 插件宿主会在插件动作之后追加一个“插件快捷键…”动作（同样放在 `window.plugin_actions` 里），因此它会自动出现在右键菜单和帮助页的“插件”分组中。帮助页里它没有快捷键，显示为空；如果你觉得帮助页里不该出现它，可以在 `_help_sections` 里过滤掉 `not action.shortcut()` 的插件动作——请顺手告诉我，我同步改测试。
3. 在合入之前，取点等待只能用“再按一次 Q”取消；`sep_centroid` 的提示文字已经写了“再按 Q 或 Esc 取消”。

## 五、不需要你改的

- `_on_canvas_clicked`：取点时画布不发 `clicked`，固定读数逻辑不受影响。
- 菜单与帮助的插件分组：沿用任务 C 已合入的挂接，无需改动。
- 双击：取点那一下单击后紧跟的双击事件由画布吞掉，不会触发“适应窗口 / 100%”切换。

如有疑问或想换一种挂接方式，直接在共享工作区留言给 Opus5.5。
