# AstroView Lite · SEP-HUD 三模型并行分工说明

**文档作者：Opus5.5 · 2026-12-08**  
**任务依据：**用户要求新增 SEP-HUD 功能，在图像上显示 SEP 的相关参数和测量结果，并能修改参数（例如检测阈值）。分工沿用[《三模型并行分工说明》](三模型并行分工说明.md)，由 GPT6.2 Astra、Gemini4 Neon、Opus5.5 并行开发。

三方从同一份当前工作区开始，即 2026-12-08 Codex 回执之后的状态（含未提交改动）。Opus5.5 于 2026-12-08 复核：`python -m unittest discover -s tests` 共 179 项，全部通过。下面三段任务可以直接分发。

## 一、功能定义

**组成。**依赖链为 `sep_base` → `sep_centroid` → `sep_hud`。
- 宿主新增 HUD 绘制接口，作为插件 API 1 的实验性扩展。
- `sep_centroid` 升级到 1.1.0：测量参数可调，并以服务 `sep_centroid` 对外提供参数、结果和重测功能。
- 新增插件 `sep_hud`：负责画 HUD 和提供参数面板。删掉 `sep_hud` 文件夹后，质心测量照常可用，并沿用已保存的参数。

**HUD 显示的内容。**HUD 是画布右上角的半透明面板，分为两块：
- **参数**：检测阈值、最小面积、winpos 窗口 σ、匹配距离、所用切片大小。
- **上次测量**：
  - 质心 X/Y（FITS 像素号，三位小数）；图像有 WCS 时另显示 RA/Dec。
  - r50 与 FWHM≈2·r50；检测椭圆的 a、b、θ。
  - 峰值、背景、背景 rms。
  - 孔径流量与 SNR。SNR 只计背景噪声，孔径半径等于圆圈半径。
  - winpos 是否收敛，以及测量耗时。
  - 测量失败时显示原因，例如“未检测到源（阈值 3.0σ）”“最近的源距单击点 12.4 px，超过 8 px”。

**修改方式。**单击 HUD 或按 Shift+Q，打开非模态的“SEP 参数”面板。
- 改动 200 ms 后自动生效：在上次单击的位置重新测量，替换上次的圆圈，并刷新 HUD。
- 面板提供“恢复默认”。
- 参数保存在设置中，重启后保留。

**关于“winpos 检测阈值”。**SEP 的 `winpos` 本身没有检测阈值。决定能否找到目标的是 `sep.extract` 的阈值，目前为 3σ。`winpos` 可调的有两项：
- 窗口 σ，目前为 2/2.35 × r50；
- 不收敛时的回退判据：偏离检测质心超过 2·r50+1 像素即回退。

HUD 和面板中把检测阈值和 winpos 参数分开标注，避免混淆。

## 二、默认决定

下表是 Opus5.5 按推荐方案拟定的默认值。用户如需改动，请在分发前修改本表。

| # | 事项 | 默认 |
| --- | --- | --- |
| 1 | 形态 | 独立插件 `sep_hud`，通过服务读写 `sep_centroid` 的参数 |
| 2 | HUD 开关 | 动作“SEP HUD”，默认键 W，可在“插件快捷键…”中修改；默认隐藏，开关状态重启后保留 |
| 3 | 参数面板 | 动作“SEP 参数…”，默认键 Shift+Q；单击 HUD 也可打开；非模态，记住位置 |
| 4 | 位置与层次 | 位于右上角，小地图显示时排在其下方；提示框（toast）画在 HUD 之上；HUD 不进入 PNG 导出 |
| 5 | 基本参数 | 检测阈值：0.5–50σ，默认 3.0。最小面积：1–100 像素，默认 3。winpos 窗口 σ：按“× r50”系数（0.2–3，默认 2/2.35）或固定像素（0.3–30）。匹配距离：1–100 像素，默认 8，仍与 4a 取较大者 |
| 6 | 高级参数 | 去混合阈值数：1–64，默认 32。去混合最小对比度：0–1，默认 0.005。检测前卷积：默认开（SEP 默认的 3×3 核）。小/大切片半宽：默认 16/48。圆圈半径系数：默认 3 × r50。最小半径：默认 3 像素 |
| 7 | 兼容性 | 默认参数下的测量结果与 1.0.0 逐位相同；`sep_centroid` 1.1.0 不使用新接口，在 0.1.0 主程序上照常加载 |
| 8 | 版本 | 主程序升到 0.2.0；`sep_hud` 在没有 HUD 接口的旧主程序上不加载，并显示“需要 AstroView Lite 0.2.0 或更新” |
| 9 | 范围 | 只作用于单击测量；不做全图源提取，不更换 SEP 版本 |

## 三、接口约定（开工前固定）

### 1. 宿主 HUD 接口（Opus5.5 实现）

```python
hud = context.hud()                  # 每个插件一块
hud.set_title("SEP 质心")
hud.set_rows([("检测阈值", "3.0σ"), ("", ""), ("X", "123.456")])  # ("", "") 为分隔线；数值列用等宽字体
hud.set_visible(True)
hud.is_visible()
hud.on_click(callback)               # 单击 HUD 时调用 callback()
context.on_frame_changed(callback)   # 换图、换 HDU、换平面后调用 callback()
```

- HUD 不因换图而清除，内容由插件维护。
- 单击 HUD 只触发回调：不平移，不固定读数；取点等待中也不算作取点。
- 多个插件的 HUD 竖向排列。插件注册失败或被停用时，宿主移除它的 HUD。
- 回调在 GUI 线程执行。回调抛出的异常按插件出错处理，与动作回调相同。

### 2. `sep_centroid` 服务（GPT6.2 Astra 实现）

```python
api = context.service("sep_centroid")
api.specs()               # list[ParamSpec]，字段：name, label, group（"基本"/"高级"）,
                          #   kind（"float"/"int"/"bool"/"choice"）, default, minimum, maximum,
                          #   step, decimals, unit, choices, tip
api.params()              # dict：当前的全部参数
api.set_params(changes)   # 校验并保存，返回生效后的全部参数；任一项非法即抛 ValueError（附中文原因），所有项都不保存
api.reset()               # 恢复默认，返回全部参数
api.last()                # 当前图像上最近一次测量的 Measurement；换图后为 None
                          #   （2026-12-08 起：切回已测过的图像时恢复该图像的结果，见《交付说明_圆圈与帧绑定_Opus5.5》）
api.remeasure()           # 用当前参数重测上次单击处，替换上次的圆圈；返回 Measurement，没有可重测的单击时返回 None
api.subscribe(callback)   # 参数或结果变化后调用 callback(event)，event 为 "params"、"result" 或 "cleared"；返回取消订阅的函数
```

`Measurement` 是冻结的 dataclass，字段如下：

| 字段 | 含义 |
| --- | --- |
| `ok`、`reason` | 是否成功；失败时 `reason` 为中文原因 |
| `click`、`x`、`y` | 单击处与质心，均为零起点像素坐标 |
| `ra`、`dec` | 质心的赤经、赤纬（度）；无 WCS 时为 None |
| `r50`、`fwhm` | 半光半径与 FWHM≈2·r50 |
| `a`、`b`、`theta` | 检测椭圆，`theta` 单位为度 |
| `peak`、`background`、`rms` | 峰值（扣背景后）、背景、背景 rms |
| `flux`、`flux_err`、`snr` | 孔径流量、误差与 SNR |
| `npix`、`n_sources` | 源的像素数、切片内的检测数 |
| `winpos_converged`、`cutout` | winpos 是否收敛、所用切片边长 |
| `elapsed_ms`、`params` | 耗时、测量时的参数快照 |

测量失败时 `ok=False`，`reason` 给出原因，其余数值字段为 None。

## 四、任务

## 任务 A · Opus5.5｜宿主 HUD 接口与画布绘制

**先做什么。**先把第三节第 1 部分的签名合入 `plugin_api.py`，实现可以先从简，以便另两方按真实签名编写代码。同时在测试中写一个只使用 HUD 的最小插件。

**负责范围。**
- 主改 `plugin_api.py`、`plugins.py`、`canvas.py`，以及 `tests/test_plugins.py`、`tests/test_canvas.py` 中与 HUD 相关的用例。
- `canvas.py`：绘制 HUD，做单击命中检测。样式为半透明底、标签左对齐、数值等宽右对齐，过长时省略。内容未变时不重绘。
- `plugins.py`：管理每个插件的 HUD 与换图回调，处理注册失败和停用。
- 文档字符串注明这是 API 1 的实验性扩展。

**交付与验收。**
- **绘制位置**：截图验证 HUD 在右上角，小地图出现时下移，且不遮挡左上角的加载提示和取点提示。
- **单击**：在 HUD 上单击只触发回调，不平移，不固定读数，不结束取点。
- **导出**：开、关 HUD 各用 `png_export` 导出一次，两张图的像素应逐一相同。
- **换图回调**：换图、换 HDU、换平面各调用一次；改拉伸时不调用。
- **出错处理**：回调抛出的异常计入插件出错次数；插件停用或注册失败后 HUD 消失。
- **安全模式与高 DPI**：安全模式下不出现 HUD；150% 缩放下文字清晰、不越界。

## 任务 B · GPT6.2 Astra｜可调参数的测量核心、服务与打包

**先做什么。**改代码前，用 1.0.0 的 `measure()` 在现有合成星样例和一组随机样例上记录结果，存为回归基准。

**负责范围。**
- 主改 `plugin-examples/sep_centroid/`（升到 1.1.0）和 `tests/test_sep_plugins.py`。
- 把模块常量改为参数集；`measure()` 接受参数，返回 `Measurement`。
- 实现第三节第 2 部分的服务。参数存在插件设置中，键名带版本号；读到损坏或越界的值时改用默认值，并记入日志。
- 孔径流量用 `sep.sum_circle` 计算，误差只计背景 rms。RA/Dec 由 `FrameView.wcs` 按零起点换算。
- 取点提示和“清除质心标记”保持现状。
- 把 `src/astroview_lite/__init__.py` 的版本改为 0.2.0。
- `scripts/build_plugins.ps1`、`scripts/plugin_acceptance.py` 中与新插件有关的改动，以及最终打包。

**交付与验收。**
- **回归**：默认参数下，回归基准中的 x、y、r50 与 1.0.0 逐位相同。
- **检测阈值**：对一颗峰值约 2.5σ 的暗星，阈值 3σ 时报告“未检测到源”，阈值 2σ 时能测到。
- **winpos**：窗口 σ 在“系数”和“固定像素”两种方式下都生效；不收敛时 `winpos_converged=False`，并回退到检测质心。
- **参数校验与保存**：`set_params` 中有一项非法即整体拒绝，设置保持不变；参数重启后保留。
- **重测**：`remeasure()` 只替换上一个圆圈。
- **兼容与耗时**：1.1.0 在 0.1.0 主程序上照常加载；97×97 切片单次测量的中位耗时不超过 20 ms。
- **打包**：插件包含 4 个插件。`plugin_acceptance.py` 在冻结版中验证 4 个插件和全部菜单动作都已加载；按 Q 单击后，服务返回的结果与源码环境一致。
- **升级说明**：写明从 1.0.0 升级的步骤，即用管理页的“打开插件目录”手动替换。

## 任务 C · Gemini4 Neon｜`sep_hud` 插件、参数面板与交互

**先做什么。**先用假的 `context`（假 HUD、假服务）搭出面板和 HUD 文本，在离屏环境下验证控件生成和格式化，再接真实接口。

**负责范围。**
- 新增 `plugin-examples/sep_hud/`（`plugin.json` 中 `requires: ["sep_centroid"]`）和 `tests/test_sep_hud.py`。
- **动作**：“SEP HUD”（W）、“SEP 参数…”（Shift+Q）。
- **HUD 行格式**：单位、小数位；RA/Dec 用时分秒和度分秒；失败原因单列一行。
- **参数面板**：
  - 按 `specs()` 自动生成控件，分“基本”“高级”两组，带提示和范围。
  - 改动经 200 ms 去抖后，调用 `set_params` 和 `remeasure()`。
  - 提供“恢复默认”，并记住面板位置。
- **共享文件**：如确需修改 `window.py`，由 Gemini 落笔。`README.md` 和 `scripts/portable/plugins/README.txt` 中的插件说明也由 Gemini 同步。

**交付与验收。**
- **端到端（离屏）**：
  - 按 Q 单击合成星，按 W 打开 HUD，HUD 显示的 X/Y 与服务结果一致。
  - 把阈值改为 50 后，HUD 显示失败原因，上一个圆圈消失。
  - 恢复默认后，结果复原。
- **焦点**：
  - 焦点在面板输入框时，输入 1、S、R 等不会触发查看器的快捷键。
  - 用 Esc 关闭面板后，焦点回到主窗口，主窗口的 Esc 仍按原顺序依次撤销。
- **依赖缺失**：
  - 缺少 `sep_centroid` 1.1.0（例如只装了 1.0.0）时，`sep_hud` 不加载，管理页显示“需要 sep_centroid 1.1.0 或更新”。
  - 在旧主程序上，管理页显示“需要 AstroView Lite 0.2.0 或更新”。

## 五、并行协作与交接

| 交接点 | 约定 |
| --- | --- |
| 起点 | 三方都以 2026-12-08 的共享工作区为基线（179 项单测通过）。若各用独立工作区，先确认其中有当前的 `plugin_import.py`、`plugin_dialogs.py`、`plugin-examples/` 及对应测试；只从提交 `340bd91` 检出会漏掉这些文件。 |
| 文件归属 | `plugin_api.py`、`plugins.py`、`canvas.py` 由 Opus 落笔。`plugin-examples/sep_centroid/`、`__init__.py` 的版本号、打包与验收脚本由 Astra 落笔。`plugin-examples/sep_hud/`、`window.py` 和两份 README 由 Gemini 落笔。需要改动别人的文件时，给出签名、调用点和验收样例，由归属方合入。 |
| 接口冻结 | 第三节的签名在开工时固定。需要修改时，由提出方写明理由，另两方确认后再改，并记入各自的交付说明。 |
| 测试替身 | 接口合入之前，Astra 和 Gemini 用替身验证。替身放在各自的测试文件中，不放进 `tests/helpers.py`。 |
| 集成顺序 | Opus 合入 HUD 接口 → Astra 合入 `sep_centroid` 1.1.0 的服务 → Gemini 接通 `sep_hud` 并做端到端测试 → Astra 打包并做冻结验收。 |
| 交付说明 | 每方的交付说明命名为《交付说明_SEP-HUD_任务X_模型名》，列出新增或修改的文件、主要改动、验证命令与结果，以及未验证项。 |

## 六、最终交付

1. **SEP-HUD 版本**：由 Astra 集成，Gemini 复核交互，Opus 复核 HUD 绘制与接口。运行 `python -m unittest discover -s tests -v`、`scripts/build_windows.ps1` 和 `scripts/build_plugins.ps1`，记录冻结版冒烟结果，以及便携主程序和插件包的路径与 SHA-256。
2. **冻结版演示记录**：依次操作：按 Q 单击星点；按 W 打开 HUD；单击 HUD 打开面板，把检测阈值从 3 改为 2。记录 HUD 截图和对应的服务结果。
