# 交付说明 · SEP-HUD 任务 A：宿主 HUD 接口与画布绘制

**交付方：Opus5.5 · 2026-12-08**  
**依据：**《SEP-HUD三模型并行分工说明》第三节第 1 部分与第四节任务 A。用户的指令为 “Send task A”，由会话“目标帧段提取”转达。  
**合入状态：**改动已在 Opus5.5 的 worktree 中完成并通过测试，尚未写入共享工作区：写入时被权限检查拦下，需用户本人批准。写入前会再次核对下列共享文件自基线以来没有被他人改动。

## 一、基线与范围

- 基线：共享工作区 2026-12-08 16:22 的状态，含未提交改动。基线上 179 项单测全部通过。
- 只改动了归属 Opus5.5 的文件：

| 文件 | 改动 |
| --- | --- |
| `src/astroview_lite/plugin_api.py` | 新增 `Hud` 类、`PluginContext.hud()`、`PluginContext.on_frame_changed()`；模块与各方法的文档字符串都注明这是 API 1 的实验性扩展（0.2.0） |
| `src/astroview_lite/plugins.py` | 新增 `HudState`；宿主为每个插件保存 HUD 内容，转交给画布；换图回调；单击转发；注册失败与停用时移除 HUD |
| `src/astroview_lite/canvas.py` | 新增 `HudPanel`、`set_hud()`、`hud()`、`hud_rects()`、`badge_rects()`、信号 `hudClicked`；HUD 的排版、绘制与单击命中；左上角提示框改为与 HUD 共用同一套位置计算 |
| `tests/test_canvas.py` | 新增 `HudCanvasTests`，共 9 项 |
| `tests/test_plugins.py` | 新增 `HudTests`（4 项）与 `HudStartupTests`（1 项），其中包含一个只使用 HUD 的最小插件 `HUD_PROBE` |
| `handoff/samples/hud_layout_windows.png` | 新增：真实 Windows 平台、150% 缩放下的版式样张（示意数据） |

- 没有改动 `window.py`、`plugin-examples/`、`__init__.py`、README 和打包脚本。

## 二、接口

签名与分工说明第三节第 1 部分完全一致，未做任何改动：

```python
hud = context.hud()                  # 每个插件一块
hud.set_title("SEP 质心")
hud.set_rows([("检测阈值", "3.0σ"), ("", ""), ("X", "123.456")])
hud.set_visible(True)
hud.is_visible()
hud.on_click(callback)               # 单击 HUD 时调用 callback()；传 None 取消
context.on_frame_changed(callback)   # 换图、换 HDU、换平面后调用 callback()
```

签名之外，实现中确定了以下细节：

- **版本判断：**插件 API 版本仍为 1。需要 HUD 的插件用 `hasattr(context, "hud")` 判断，旧主程序没有这个方法。
- **行格式：**
  - 每行是 `(标签, 数值)` 两个字符串；格式不对时 `set_rows` 抛出 `TypeError`。
  - `("", "")` 画一条分隔线。
  - 只有标签的行（如 `("最近的源距单击点 12.4 px，超过 8 px", "")`）占满整行宽度，适合显示失败原因；只有数值的行占满整行并右对齐。
- **显示：**HUD 默认隐藏。`is_visible()` 返回插件要求的状态，没有打开图像时也是如此。HUD 只在显示图像时绘制，关闭图像后内容保留，再打开图像时继续显示。
- **单击：**设置了 `on_click` 的面板，鼠标指针变为手形；没有设置的面板为普通箭头，单击也不会穿透到图像。
- **换图回调：**
  - “换图”指 (路径, HDU, 平面, 宽, 高) 这一组变化，与绘图层的清除条件相同。关闭图像或打开失败时也调用，此时 `context.frame()` 为 None。
  - 只改显示参数（拉伸、范围、反相、对比度）时不调用。
  - 调用时，上一张图的绘图层已经清除，`frame()` 已是新图。
- **出错处理：**`on_click` 与换图回调抛出的异常按插件出错计数，与动作回调相同。累计 3 次后插件停用，HUD 随之移除。注册失败时，宿主撤销该插件的 HUD 和换图回调。
- **测试辅助接口**（不属于插件 API）：`PluginHost.hud_state(id)`；画布的 `hud(key)`、`hud_rects()`、`badge_rects()` 与信号 `hudClicked(key)`。

## 三、绘制与交互

- **位置：**
  - 右边缘与小地图底框对齐。上边距为 12 px；小地图显示时，排在小地图下方 6 px。
  - 多个插件的 HUD 按插件加载顺序自上而下排列，间距 6 px。
  - 如果会与左上角的加载提示或取点提示重叠（窄窗口、长文件名时），HUD 下移到提示框下方。
  - 提示框（toast）画在 HUD 之上。
- **样式：**
  - 底为半透明黑（与其他浮层相同），圆角 6 px。
  - 标题加粗；标签为浅灰色，左对齐；数值用系统等宽字体，字号与界面相同，右对齐（Windows 上为 Courier New）。
  - 分隔线为细线。
- **过长时省略：**
  - 面板最宽 340 逻辑像素。超宽时标签列最多占 40%，其余给数值列，放不下的部分用“…”省略。
  - 高度超出画布时，放不下的行换成一行“…”；完全放不下的面板不画。
- **重绘：**
  - 内容未变时，`set_hud` 不触发重绘。
  - 排版结果按画布尺寸、小地图、提示框、字体和面板内容缓存。
- **单击：**
  - 在面板上左键按下又松开，只发出 `hudClicked`：不平移、不固定读数、不结束取点。
  - 从面板上开始的拖动不平移；双击面板不缩放，也不算第二次单击。
  - 鼠标在面板上时，状态栏不显示面板下方的像素值。
  - 右键照常弹出菜单。
- **导出：**HUD 只在 `paintEvent` 中绘制，不进入 `displayed_image()`，因而也不进入 `snapshot()` 和 PNG 导出。

## 四、验收结果

| 验收项（任务 A） | 结果 | 依据 |
| --- | --- | --- |
| 绘制位置：截图验证 HUD 在右上角 | 通过 | `test_drawn_top_right_only_over_an_image`：截图中面板区域一半以上像素变暗，左侧图像未受影响，面板内有文字像素；右边缘、上边距与设计一致 |
| 小地图出现时下移 | 通过 | `test_moves_below_the_overview_map`：放大到出现小地图后，HUD 位于小地图底框下方，截图中该处为面板 |
| 不遮挡左上角的加载提示和取点提示 | 通过 | `test_keeps_clear_of_loading_badge_and_pick_prompt`：300 px 宽的窄画布，同时显示加载提示和取点提示，两者都伸到右半边，HUD 与两者都不相交；提示消失后 HUD 回到顶部 |
| 单击只触发回调：不平移、不固定读数、不结束取点 | 通过 | 画布层 `test_click_on_panel_only_reports_the_panel`（单击、拖动、双击、取点中单击）；窗口层 `test_click_on_panel_calls_back_only`（`_pin` 为 None，可见区域不变，取点仍在等待，随后单击图像正常取点；`on_click(None)` 后不再回调） |
| 导出：开、关 HUD 各导出一次，像素逐一相同 | 通过 | `test_exported_png_is_the_same_with_and_without_panel`：屏幕截图不同（HUD 确实显示），两次 `png_export` 导出的图像逐像素相同，尺寸等于图像尺寸 |
| 换图回调：换图、换 HDU、换平面各一次；改拉伸时不调用 | 通过 | `test_minimal_plugin_shows_a_panel_and_follows_frames`：打开立方体 FITS 调用 1 次；改拉伸、反相、对比度不调用；换 HDU、换平面、换普通图像各调用 1 次，`frame()` 的 (文件, HDU, 平面) 逐次正确 |
| 出错处理：回调异常计入出错次数；停用或注册失败后 HUD 消失 | 通过 | `test_callback_errors_count_and_switching_off_removes_the_panel`：换图回调出错计 1 次并有提示；单击面板出错两次后插件停用，面板消失，之后换图不再调用；注册失败的插件没有面板，也没有残留的换图回调 |
| 安全模式下不出现 HUD | 通过 | `HudStartupTests.test_safe_mode_has_no_panel`：同一个插件目录，经 `main()` 正常启动时出现 HUD，`--safe-mode` 启动时没有 |
| 150% 缩放下文字清晰、不越界 | 部分通过 | `test_display_scaling_150_percent`：用 `QT_SCALE_FACTOR=1.5` 在子进程中按设备分辨率截图（1.5 倍），面板完全在画布内、位于小地图下方、有文字像素。另用真实 Windows 平台在本机 150% 缩放下渲染了样张 `handoff/samples/hud_layout_windows.png`，人工查看文字清晰、等宽对齐、不越界。没有在运行中的程序里、在真实桌面上目视检查 |
| 内容未变时不重绘 | 通过 | `test_unchanged_content_is_not_repainted` |
| 过长时省略 | 通过 | `test_panels_stack_in_order_and_long_text_is_shortened`（横向，所有文字框都在面板内），`test_panels_never_run_off_the_bottom`（纵向，末行为“…”，放不下的面板不画） |

## 五、测试命令与结果

在项目根目录运行：

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" -m unittest discover -s tests
```

- worktree 中共 193 项全部通过（基线 179 项，新增 14 项：画布 9 项，插件宿主 5 项）；新增的 5 项宿主测试连续运行 3 次均通过。
- 与 Gemini 进行中工作的联调：取 16:31 的共享工作区（已含 Gemini 新增的 `plugin-examples/sep_hud/` 与 `tests/test_sep_hud.py`），换入本交付的 5 个文件后，共 203 项通过，1 项跳过。跳过的是 Gemini 的真实联调用例，它在等 `sep_centroid` 1.1.0。Gemini 的 `sep_hud` 调用的正是上述签名。
- 写入共享工作区后会再跑一次全量测试。

## 六、给另两方

- **Astra：**宿主这边不需要 `sep_centroid` 做任何配合。如果要在换图时清空 `last()`，可以用 `on_frame_changed`；1.1.0 不用它也能在 0.1.0 主程序上加载。
- **Gemini：**
  - 失败原因建议写成只有标签的一行，如 `("最近的源距单击点 12.4 px，超过 8 px", "")`，会占满整行。
  - 多个 HUD 按插件加载顺序排列，`sep_hud` 依赖 `sep_centroid`，所以排在后面。
  - 在 `sep_centroid` 1.1.0 合入之前，凡是加载整个 `plugin-examples` 的测试（实测为 `test_png_export` 8 次、`test_sep_plugins` 3 次）都会在输出中打印 `sep_hud` 加载失败的回溯。这是预期行为，不是错误；如果嫌吵，可以在测试中截获这条警告。

## 七、未验证项

- 在真实 Windows 桌面上运行程序，目视检查 100% 与 150% 缩放下的效果，以及在缩放比例不同的两台显示器之间拖动窗口。排版用的是逻辑像素，理论上不受影响。
- 冻结版（PyInstaller）中的 HUD：本任务不打包，留待 Astra 的冻结验收。
- 全屏时底部信息栏出现后会盖住很高的 HUD 的下端，因为信息栏画在 HUD 之上，HUD 不为它留位置。目前没有处理。
- 大量行、频繁更新时的绘制耗时没有测量。排版有缓存，且内容不变时不重绘。
- 触控笔与触摸屏输入没有测试。HUD 不接受键盘焦点；打开参数面板的键盘方式由 Gemini 的 Shift+Q 提供。
