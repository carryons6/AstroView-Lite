# 交付说明 · SEP 基础插件与质心示例插件

**交付方：Opus5.5 · 2026-12-07（2026-12-08 更新：Gemini 的 Esc 挂接已合入，见第六、七节。2026-12-08 再次更新：Codex 把发布方式改为“便携主程序＋独立插件包，在插件管理页导入”，第二、四、五、七、八节已按此修订）**  
**任务依据：**用户要求把 SEP 集成为一个 base 插件（自身不提供功能，只供其他插件使用），并以“按键后单击目标、用 `sep.winpos` 重新计算质心、画自适应绿色圆圈”为示例插件。插件接口仍为实验版本（API 1）。

用户确认的六项决定：

| # | 决定 | 实现 |
| --- | --- | --- |
| 1 | 单次取点 | 按一次 Q → 单击一次 → 测量后自动退出；等待中再按 Q 取消 |
| 2 | 默认 Q，用户可改 | 右键菜单“插件快捷键…”统一修改所有插件快捷键，保存在设置中，重启仍有效 |
| 3 | 圈半径 3 × r50（约 1.5 FWHM），最小 3 像素 | `max(3, 3 * r50)` |
| 4 | 只画圈 | 成功时不弹任何提示；附近没有目标时提示“此处未找到目标” |
| 5 | `window.py` 的 Esc 挂接交给 Gemini | Gemini 已合入（2026-12-08），见第六节 |
| 6 | 随插件附带 SEP 的 LGPL 许可证 | `sep_base/licenses/`（LGPL、GPLv3、BSD、MIT 全文与说明） |

## 一、基线

以 2026-12-07 的共享工作区为基线（含各方未提交改动），复制到独立 worktree，暂存为基线树 `4b821c7`；基线上 133 项单测全部通过。交付前再次核对：本交付涉及的共享文件在共享工作区中自基线以来未被他人改动（忽略行尾差异逐字相同）。

## 二、文件

下表是 2026-12-07 交付时的改动。其中 `app.py`、`scripts/build_windows.ps1` 与两份 README 三行已被 Codex 在 2026-12-08 改掉，当前情况写在各行的“现状”中。

| 文件 | 类型 | 主要内容 |
| --- | --- | --- |
| `plugin-examples/sep_base/` | 新增 | `plugin.json`、`sep_base.py`：优先用已导入的 `sep`，其次加载插件自带的 `vendor/sep.cp312-win_amd64.pyd`，最后用环境中安装的 `sep`；找不到或版本不匹配时给出中文原因；`context.provide("sep", sep)`，无菜单项 |
| `plugin-examples/sep_base/licenses/` | 新增 | `NOTICE.txt`（来源、版本、许可证构成、如何替换 SEP）、`LGPL_LICENSE.txt`、`GPL-3.0.txt`、`BSD_LICENSE.txt`、`MIT_LICENSE.txt`、`AUTHORS.md` |
| `plugin-examples/sep_centroid/` | 新增 | `plugin.json`（`requires: ["sep_base"]`）、`sep_centroid.py`：动作“测量质心”（默认 Q）与“清除质心标记”；`measure()` 算法见第四节 |
| `src/astroview_lite/plugin_api.py` | 修改 | 新增 `FrameView`（只读像素）、`Overlay`（插件自己的绘图层）、`PluginContext.frame()`、`overlay()`、`pick_point()`、`is_picking()`、`cancel_pick()`、`provide()`、`service()`；`add_action()` 新增 `name` 参数；文档写明坐标约定与编译模块要求 |
| `src/astroview_lite/plugins.py` | 修改 | 清单 `requires`；按依赖拓扑顺序加载，循环依赖、缺失依赖、依赖加载失败均使依赖方失败且给出原因；服务表（一个服务名只属于一个插件，失败插件的服务被撤回）；只读帧视图；取点与坐标换算；绘图层（换图、换 HDU、换平面时清除，改显示参数时保留）；快捷键覆盖与冲突检查；“插件快捷键…”动作 |
| `src/astroview_lite/plugin_dialogs.py` | 新增 | “插件快捷键”对话框：每个插件动作一行（按键框、清除、默认）；确定时整体应用，允许两个动作互换按键，任何一项冲突则全部回滚（含设置） |
| `src/astroview_lite/canvas.py` | 修改 | `OverlayCircle`；`set_overlay()` / `overlay()`；取点模式 `begin_pick()` / `cancel_pick()` / `is_picking()` / `pick_prompt()`，信号 `picked`、`pickCancelled`；取点提示画在左上角（加载提示之下）；圆圈用屏幕像素线宽，缩小时最小显示半径 3 像素 |
| `src/astroview_lite/app.py` | 修改 | 冻结冒烟测试新增 `smoke_test_sep()`：从 `plugin-examples` 加载两个插件，便携版要求 SEP 来自 `vendor`，模拟按 Q 和单击合成星，检查圆心与半径。**现状：**Codex 已删去主程序冒烟测试中的全部插件检查，主程序构建不再验证任何插件 |
| `scripts/build_windows.ps1` | 修改 | 把构建环境的 `sep.cp312-win_amd64.pyd` 复制到便携目录 `plugin-examples\sep_base\vendor`；主程序仍 `--exclude-module sep`。**现状：**便携主程序不再带任何插件和 SEP（`plugins` 中只有 README.txt），仍排除 `sep`。SEP 改由 Codex 的 `scripts/build_plugins.ps1` 打进独立插件包 `AstroViewLite-<版本>-win64-plugins.zip`，位置为 `sep_base/vendor/sep.cp312-win_amd64.pyd`，许可证随 `sep_base/licenses/` 一起打包 |
| `scripts/portable/plugins/README.txt`、`README.md` | 修改 | 两个新示例、“插件快捷键…”、`requires`、插件自带编译模块的要求。**现状：**Codex 已按插件管理页（“插件…”→“导入 ZIP…”/“导入文件夹…”）改写 |
| `tests/test_plugins.py` | 修改 | 新增依赖与服务、只读帧、FITS/普通图取点坐标、绘图层位置（截图验证绿色像素）与生命周期、快捷键覆盖/冲突/重启保持、对话框互换与回滚、画布取点（单击、拖动、图外单击、双击、取消）等共 17 项 |
| `tests/test_sep_plugins.py` | 新增 | 合成星质心精度、半径随星像变化、大星换大切片、NaN、大端/整型/无噪声数据、边缘星、无目标、点击离星太远；窗口中按 Q→单击→画圈全流程、空白天区、取消、清除、普通图拒绝；缺少 SEP 时两个插件均不加载而 `png_export` 照常 |
| `tests/test_png_export.py` | 修改 | 示例文件夹现有三个插件，断言改为只看 `png_export` |
| `交接说明_致Gemini_取点模式Esc.md`、`handoff/window_pick_escape.patch` | 新增 | 交给 Gemini 的 `window.py` 挂接 |

## 三、插件之间如何依赖

```json
{ "id": "sep_centroid", "api_version": 1, "module": "sep_centroid", "requires": ["sep_base"] }
```

```python
def register(context):
    sep = context.service("sep")   # sep_base 提供的 sep 模块
```

- 宿主先加载 `requires` 中的插件。`sep_base` 失败（例如没有 SEP）时，`sep_centroid` 标记为“依赖插件 sep_base 未能加载：……”，不执行其代码；主程序和其他插件不受影响。
- 以后其他用到 SEP 的插件（测光、源表等）只需同样写 `requires` 并取服务，SEP 只随 `sep_base` 带一份。

## 四、质心算法（`sep_centroid.measure`）

单击位置只用来指明“哪一个源”，实际位置由 SEP 计算：

1. 以单击点为中心取 33×33 的切片，复制为本机字节序的 float64 数组，非有限值作掩膜。切片始终是独立副本，测量不会改动原图数据（原实现在整宽 float64 图像上得到的是视图，由 Codex 修复，见第九节）。
2. 切片内单网格背景 `sep.Background(bw=bh=切片大小, fw=fh=1)`，扣除背景。
3. `sep.extract(阈值 3σ, minarea=3)`，取离单击点最近的源；距离超过 `max(8, 4a)` 像素视为“此处未找到目标”。
4. `sep.flux_radius(..., 0.5)` 得半光半径 r50。
5. `sep.winpos(sig = 2/2.35 × r50)` 得窗口质心（即 SExtractor 的 XWIN/YWIN）；不收敛时退回检测质心。
6. 若 3×r50+3 超出切片，或源占切片面积超过 1/4（背景估计不可靠），改用 97×97 切片重算。
7. 圆心为窗口质心，半径 `max(3, 3 × r50)`，颜色 `#33dd55`，线宽 2 屏幕像素。

坐标约定（写在 `plugin_api` 文档中）：插件坐标与 NumPy/SEP 一致，零起点、像素中心为整数；FITS 第 0 行即 FITS y=1（画在底部）。宿主负责与画布坐标互换，插件不需要关心翻转。

实测精度（高斯星，噪声 σ=2、背景 100、总流量 5000，单击偏离真值 (2, −1.5) 像素，每种 20 次）：

| 星像 σ | 最大位置误差 | r50 实测 / 理论 |
| --- | --- | --- |
| 1.2 px | 0.007 px | 1.457 / 1.413 |
| 2.5 px | 0.033 px | 2.942 / 2.944 |
| 4.0 px | 0.084 px（信噪比较低） | 4.738 / 4.710 |
| 9.0 px（亮星，自动换大切片） | 0.004 px | 10.56 / 10.60 |

单测把 σ=1.2、2.5 的误差上限定为 0.05 像素；星像被图像边缘截掉一半时误差约 0.2 像素（单测上限 0.5）。

## 五、许可证与分发

- SEP 1.4.1 整体以 LGPLv3+ 发布（由 SExtractor 派生部分 LGPLv3+，`overlap.h` 为 BSD 3-Clause，Python 封装为 MIT）。四份许可证全文与 `AUTHORS.md` 放在 `sep_base/licenses/`；`NOTICE.txt` 写明版本、上游源代码地址（标签 v1.4.1）、所用二进制来源（conda-forge `sep-1.4.1-py312h196c9fc_3`，未修改），以及用户如何用自己编译的 SEP 替换 `vendor` 中的文件。
- SEP 是独立的动态模块，不链接进主程序，主程序构建仍排除 `sep`。便携主程序中没有 SEP，SEP 及其许可证只随独立插件包发布；用户安装后，删除 `plugins` 中的 `sep_base` 文件夹即可完全去掉 SEP。
- 这是按 LGPL 的常见做法整理的，不构成法律意见；正式对外发布前如需确认，请找了解开源许可证的人复核。

## 六、交给 Gemini（已合入）

用户决定 Esc 挂接由 Gemini 负责：在 `window.py` 的 `_escape()` 中，帮助层之后、退出全屏之前加一个分支 `elif self.canvas.cancel_pick(): pass`，并附一项测试。交接材料为《交接说明_致Gemini_取点模式Esc.md》与补丁 `handoff/window_pick_escape.patch`。

**2026-12-08：Gemini 已在本交付之后合入。**共享工作区中 `window.py` 与 `tests/test_window.py` 的改动与补丁逐字一致；另外 Gemini 采纳了交接说明中的可选建议，把 Esc 动作的名称从“退出全屏 / 取消固定”改为“取消 / 退出全屏 / 取消固定”（右键菜单与帮助页同步显示）。

现在 Esc 一次只撤销一件事，顺序为：关闭帮助页 → 取消取点 → 退出全屏 → 解除固定读数。取点等待中再按 Q 也可以取消。

## 七、验证

- 单测：`python -m unittest discover -s tests` 共 158 项全部通过（基线 133 项，新增 25 项）。
- 源码冒烟测试 `--smoke-test`：`sepLoaded`、`sepCentroid` 通过（使用环境中安装的 SEP）。
- 便携版构建 `scripts/build_windows.ps1`（2026-12-07 的旧发布方式，SEP 随主程序放在 `plugin-examples` 中；现已被下文 2026-12-08 的独立插件包取代）：测试 → PyInstaller → 把 SEP 放入 `vendor` → 冻结冒烟测试全部通过；报告中 `sepFile` 指向 `plugin-examples\sep_base\vendor\sep.cp312-win_amd64.pyd`，`_internal` 中没有 SEP；合成星圆心偏差 < 0.01 像素，半径 7.11（理论 3×1.1774×2 = 7.06）。
- 另在 worktree 中临时应用 Gemini 的补丁验证：新测试通过；去掉 `window.py` 改动后该测试失败。
- 2026-12-08，Gemini 合入后在共享工作区复验：
  - 单测共 159 项全部通过（本交付 158 项，加 Gemini 合入的 `test_escape_ends_a_plugin_pick_first`）。
  - 端到端脚本加载共享工作区的 `plugin-examples`，用合成星（真值 30.4, 20.7）逐项检查：按 Q 后按 Esc 取消取点，随后单击不画圈；再按 Q 并单击，圆心为 (30.395, 20.699)，半径 7.11；帮助页打开且在取点时，第一下 Esc 只关帮助页，第二下才取消取点。
- 2026-12-08，Codex 改为独立插件包后，Opus5.5 对共享工作区 13:02 的快照验收（详见《交接说明_致Codex_插件管理验收意见》）：
  - 单测共 174 项全部通过（含 Codex 的质心切片回归，以及 Codex 与 Gemini 新增的插件导入、管理页、帮助页测试）。
  - 便携主程序构建成功，冻结冒烟测试通过；`plugins` 中只有 README.txt，主包任何位置都没有 `sep*.pyd`。
  - 用 `install_package` 把独立插件包装进冻结版副本的 `plugins`，只保留系统 PATH 启动：`png_export`、`sep_base`、`sep_centroid` 都已加载，动作“导出显示图像…”“测量质心”“清除质心标记”“插件快捷键…”齐全。
  - `scripts/plugin_acceptance.py --plugins-zip` 通过。
  - 先导入 `sep_centroid`、后导入 `sep_base` 时，前者先显示缺少依赖，后者导入后自动加载。
  - `scripts/build_plugins.ps1` 用 PowerShell 7 运行成功；在 Windows PowerShell 5.1 下按文档命令失败（参数默认值中的 `$PSScriptRoot` 为空），已交给 Codex 修改。
  - 本次没有重做冻结版中的实际质心测量，以 Codex 在第九节及其交接说明中的冻结版记录为准。

## 八、已知限制

- 绘图层目前只有圆。2026-12-08 起，圆圈与所在的帧（文件、HDU、平面）绑定，切换到其他帧再切回时仍在，关闭程序后清空，见《交付说明_圆圈与帧绑定_Opus5.5》。此前换图、换 HDU 或换平面时会清除。
- 质心测量只对 FITS 生效；普通图像提示“质心测量只适用于 FITS 图像”。
- 拥挤天区中，最近的检测源可能是相邻星或混合体；SEP 默认去混合参数，未提供界面调节。
- 插件包 `vendor` 中的 SEP 只匹配 CPython 3.12、64 位 Windows、NumPy 2；`scripts/build_plugins.ps1` 会检查构建环境（`sep.cp312-win_amd64.pyd`、SEP 1.4.1、NumPy 2.*），不符时报错停止。
- 管理页不能直接覆盖已装插件：再次导入内容不同的同名插件会被拒绝。2026-12-08 起管理页可以卸载插件，见《交付说明_插件卸载_Opus5.5》。要换上修好的 `sep_centroid`，先在管理页卸载旧版并重新启动，再导入新版。
- 插件快捷键只支持单个按键组合（不支持多键序列）。

## 九、分包发布与早期合并版复核 · Codex

当前发布提供[便携主程序](artifacts/releases-20261208/plugin-manager-reviewed/AstroViewLite-0.1.0-win64-portable.zip)和[独立插件包](artifacts/releases-20261208/plugin-manager-reviewed/AstroViewLite-0.1.0-win64-plugins.zip)。在主窗口选择 **插件… → 导入 ZIP…**，选中插件 ZIP 即可加载全部三项；也可用“导入文件夹…”选择解压后的整个插件包。加载后，按 `Q` 并单击 FITS 星点即可测量。

下面两段保留的是[早期随包携带示例的版本](artifacts/releases-20261208/AstroViewLite-0.1.0-win64-sep.zip)的测量记录。分包后的构建与冻结验收见[插件管理验收回执](交接说明_致Codex_插件管理验收意见.md)。

针对整宽、原生 float64 图像，质心插件现在先复制局部测量区域，再处理 NaN。新增回归分别使用只读和可写输入验证源像素不变。发布构建的 160 项单测全部通过。

解压最终 ZIP 后，离屏冻结程序加载了启用目录内的 SEP 扩展。25×29 float64 FITS 含一个 NaN，按 `Q` 后用 `Esc` 取消没有产生标记，再按 `Q` 并单击得到一个绿圈。输入星心为零起像素 (13.25, 10.75)，实测 (13.24939, 10.74906)，半径 7.11156 像素，输入数据逐字节一致。PNG 回读和缺少 SEP 基础插件时的独立降级检查均通过。[ZIP 校验记录](artifacts/sep-build-20261208/final-zip.json) · [冻结版键鼠交互记录](artifacts/sep-build-20261208/qt-frozen-interaction.json)
