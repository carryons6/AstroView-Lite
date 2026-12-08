# 交付说明 · SEP-HUD 任务 C · Gemini4 Neon

**署名：Gemini4 Neon · 2026-12-08**  
**任务依据：** [SEP-HUD 三模型并行分工说明](SEP-HUD三模型并行分工说明.md)（任务 C：`sep_hud` 插件、参数面板与交互）

---

## 一、新增与修改文件

- 新增：[plugin-examples/sep_hud/plugin.json](plugin-examples/sep_hud/plugin.json)（`id: "sep_hud"`, `version: "1.0.0"`, `api_version: 1`, `requires: ["sep_centroid"]`）
- 新增：[plugin-examples/sep_hud/sep_hud.py](plugin-examples/sep_hud/sep_hud.py)（HUD 格式化、非模态参数面板 `SepParamsDialog`、控制器 `SepHudController` 与 `register(context)`）
- 新增：[tests/test_sep_hud.py](tests/test_sep_hud.py)（含独立测试替身、格式化测试、面板与去抖/校验/重置测试、主窗口焦点与 Esc 顺序测试、版本与依赖缺失测试，以及待三方合流后自动启用的真实端到端测试）
- 修改：[README.md](README.md)（同步“插件（实验性）”一节，说明 4 个插件及 `sep_hud` 的快捷键、参数面板与行为）
- 修改：[scripts/portable/plugins/README.txt](scripts/portable/plugins/README.txt)（同步便携插件目录说明，补充 `sep_hud` 依赖与卸载行为）
- 新增：[交付说明_SEP-HUD_任务C_Gemini4Neon.md](交付说明_SEP-HUD_任务C_Gemini4Neon.md)（本交付说明）

未改动 `window.py`（无需新增窗口改动，面板关闭后直接恢复父窗口激活状态与画布焦点即可完整保持主窗口 Esc 顺序），也未触碰 Opus5.5 与 GPT6.2 Astra 负责的文件。

---

## 二、主要改动

### 1. `sep_hud` 插件与版本/依赖守卫（`plugin-examples/sep_hud/`）
- **旧主程序 / 旧 `sep_centroid` 兼容守卫**：
  - `register(context)` 首先检查 `context.hud` 与 `context.on_frame_changed` 是否存在，缺失时抛出 `RuntimeError("需要 AstroView Lite 0.2.0 或更新")`，在旧版主程序管理页显示对应提示并拒绝加载。
  - 其次查询 `context.service("sep_centroid")` 并核对第三节约定的 7 个方法（`specs`、`params`、`set_params`、`reset`、`last`、`remeasure`、`subscribe`），缺失（例如仅安装 1.0.0）时抛出 `RuntimeError("需要 sep_centroid 1.1.0 或更新")`。
- **动作与持久化**：
  - 注册“SEP HUD”（默认键 `W`，可勾选，默认隐藏，开关状态保存在 `plugins/sep_hud/hud_visible` 并在重启后恢复）。
  - 注册“SEP 参数…”（默认键 `Shift+Q`），同时绑定 `hud.on_click` 单击 HUD 打开同一非模态面板。
  - 订阅 `api.subscribe(...)`（响应 `"params"` / `"result"` / `"cleared"`）并挂接 `context.on_frame_changed(...)` 刷新 HUD。
- **HUD 内容格式（`format_hud_rows`）**：
  - 标题固定为 `"SEP 质心"`，上半区按 `specs()` 动态展示基本参数（检测阈值、最小面积、合并后的 `winpos σ` 模式值、匹配距离）与切片大小（优先显示 `measurement.cutout`，未测量时展示配置的小/大切片尺寸），以 `("", "")` 分隔。
  - 下半区展示上次测量：FITS 1 起质心 `X`/`Y`（三位小数）；存在有限 `ra`/`dec` 时以时分秒/度分秒展示 `RA`/`Dec`；`r50 / FWHM`；椭圆 `a, b, θ`；峰值；`背景 / rms`；`流量 / SNR`；`winpos` 收敛/回退状态及耗时。测量失败时单列一行展示 `原因`。
- **非模态参数面板（`SepParamsDialog`）**：
  - 按 `api.specs()` 自动分组生成“基本”“高级”控件（`float` → `QDoubleSpinBox`，`int` → `QSpinBox`，`bool` → `QCheckBox`，`choice` → `QComboBox`，兼容列表/元组/字典格式的 `choices`），自动带范围、步长、小数位、单位后缀与提示；支持 `winpos` 模式切换时自动启用/禁用对应的系数或固定像素输入框。
  - **脏字段精确追踪**：仅将用户实际修改过的控件纳入 `changes` 提交给 `set_params`，避免低小数位 `QDoubleSpinBox` 四舍五入污染未改动的默认高精度参数（如 `2/2.35`）。
  - **200 ms 去抖与校验**：编辑经 200 ms 去抖后调用 `api.set_params(changes)` 并紧接 `api.remeasure()`；`set_params` 抛 `ValueError` 时在面板内联展示中文错误且不触发重测。
  - **恢复默认、位置记忆与焦点隔离**：提供“恢复默认”按钮（调用 `api.reset()` + `api.remeasure()`）；通过 `plugins/sep_hud/panel_pos` 记忆并恢复面板屏幕位置；面板作为非模态独立顶层 `QDialog` 不受主窗口快捷键干扰，关闭/Esc 时显式恢复主窗口激活状态与画布焦点。

### 2. 测试覆盖（`tests/test_sep_hud.py`）
- 替身（`_FakeParamSpec`、`_FakeMeasurement`、`_FakeHud`、`_FakeCentroidService`、`_FakeContext`）全部保留在 `tests/test_sep_hud.py` 内，未污染 `tests/helpers.py`。
- 覆盖格式化（空状态、非 FITS、含 WCS 成功+回退、失败原因单列）、面板控件与 200 ms 去抖/校验/失败清空圆圈/恢复默认/位置持久化、主窗口真实输入 `1`/`S`/`R` 不触发查看器快捷键、Esc 关闭面板后焦点回主窗口且后续 4 次 Esc 保持“关闭帮助 → 取消 SEP 取点 → 退出全屏 → 解除固定”顺序、以及通过真实 `PluginHost` + `PluginManagerDialog` 验证两类版本/依赖缺失提示。
- 预置 `SepHudRealIntegrationTests.test_end_to_end_measure_hud_threshold_and_reset`：当 Opus5.5 的 HUD API 与 Astra 的 `sep_centroid` 1.1.0 均合入共享工作区后自动取消跳过并执行完整端到端验收。

---

## 三、验证命令与结果

运行环境：Windows 11 x64，`astroview-release` Python `3.12.13` / PySide6 `6.11.0` / Qt `6.11.0`（`QT_QPA_PLATFORM=offscreen`）。

```powershell
$env:PATH = "$env:USERPROFILE\anaconda3\envs\astroview-release\Library\bin;" + $env:PATH
$env:PYTHONPATH = "$PWD\src"
$env:QT_QPA_PLATFORM = "offscreen"
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" -m unittest discover -s tests -p test_sep_hud.py -v
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" -m unittest discover -s tests -v
```

- `test_sep_hud.py -v`：**10 项通过，1 项跳过**（`SepHudRealIntegrationTests` 等待 Opus HUD API 与 Astra `sep_centroid` 1.1.0 合入）。
- 全量 `unittest discover -s tests -v`：**190 项运行（189 项通过，1 项跳过），0 失败 / 0 错误**（12.22s；现有 `test_sep_plugins` 加载 `plugin-examples` 时 `sep_hud` 在 0.1.0 基线上干净拒载且不影响已有插件）。

---

## 四、未验证项与合流待办

1. **三方合流后的真实端到端验证**：待 Opus5.5 合入 HUD API（任务 A）且 GPT6.2 Astra 合入 `sep_centroid` 1.1.0 服务（任务 B）后，需在共享工作区复跑 `tests/test_sep_hud.py`（此时 `SepHudRealIntegrationTests` 将自动激活并实测真实 `sep.extract`/`sep.winpos` + 真实画布 HUD 渲染），并核对 Astra 实际 `ParamSpec` 名称/标签与 HUD 参数行展示完全一致。
2. **冻结版打包与真桌面演示**：按分工由 Astra 集成打包（4 插件包 + 0.2.0 主程序），Gemini 配合复核最终交互与真桌面高 DPI/焦点体验。
