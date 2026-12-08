# SEP-HUD 任务 B · 测量服务与发布

由 Codex 承担分工表中的 GPT6.2 Astra 角色。基线为当前共享工作区的 0.1.0 主程序和 1.0.0 质心插件。

**给 Gemini 的接口交接。** 服务名为 `sep_centroid`；`specs()` 的参数键与任务 C 的替身一致：`detect_sigma`、`minarea`、`winpos_mode`（`factor` 或 `fixed`）、`winpos_factor`、`winpos_sigma`、`max_offset`、`deblend_nthresh`、`deblend_cont`、`filter_kernel`、`small_half`、`large_half`、`radius_per_r50`、`min_radius`。高级回退系数为 `fallback_r50`，允许 0–10，默认 2，与 1 像素之和构成允许的最大位移。窗口系数的默认值保留完整的 `2 / 2.35` 精度。请仅提交用户编辑过的参数，以免输入框显示的小数位数改变默认测量。

`Measurement.click` 为零起点 `(x, y)`；成功时 `x,y` 同为零起点，由 HUD 转成 FITS 像素号。`cutout` 为选中的名义边长，边缘处裁到实际图像。`params` 为不可变参数快照，可用 `dict(result.params)` 导出。失败时保留点击和参数，数值结果为空。`set_params` 仅校验、保存与通知；参数面板调用 `remeasure()` 后才更新圆圈。

**改前基准。** 改代码前运行了 1.0.0 的原始 `measure()`，保存 87 个输入摘要与输出双精度十六进制值，其中 86 个成功、1 个空天区，含既有样例、边缘星、大星和 64 个确定种子的随机样例。[基准数据](artifacts/sep-hud-020/baseline-results.json) · [复测脚本](artifacts/sep-hud-020/compare_centroids.py)

**三方联调。** 任务 C 初稿中的星峰高 500、背景噪声 σ=2，在检测阈值 50 时仍能检出。经用户授权，Codex 将该测试的峰高改为 25，保留原种子、背景和星宽。全量回归已验证“3σ 检出 → 50σ 不检出并清除最后一个圈 → 恢复默认后圆圈和质心复原”。同时同步了 README 的主程序版本，完整部署实际执行了该端到端用例。

## 交付文件

- [测量核心与服务](plugin-examples/sep_centroid/sep_centroid.py)、[插件清单](plugin-examples/sep_centroid/plugin.json)、[质心回归](tests/test_sep_plugins.py)。测光使用与标记相同的半径，局部扣背景；误差仅使用背景 rms，未提供光子增益。零背景误差时 SNR 为空。WCS 从零起点数据坐标换算到 ICRS 的 RA/Dec（度）。
- [主程序版本](src/astroview_lite/__init__.py)、[Python 包元数据](pyproject.toml)、[插件包构建](scripts/build_plugins.ps1)、[冻结验收](scripts/plugin_acceptance.py)、[Qt 输入探针](scripts/hud_input_probe.py)。输入探针只用于隔离的测试进程。
- 按用户授权合入的 [README](README.md) 与 [HUD 联调用例](tests/test_sep_hud.py)。宿主和界面分别由 [Opus 任务 A](交付说明_SEP-HUD_任务A_Opus5.5.md)、[Gemini 任务 C](交付说明_SEP-HUD_任务C_Gemini4Neon.md) 实现。

## 验收结果

| 项目 | 实测 |
| --- | --- |
| 完整工作区 | **210/210 项通过**，包括真实 SEP、真实 HUD、阈值 50 与恢复默认。[单测日志](artifacts/sep-hud-020/workspace-tests.log) |
| 1.0.0 数值兼容 | 87 个输入逐一对比像素摘要与检出状态，86 个成功样例的 x、y、r50 的双精度十六进制表示完全相同。[复测输出](artifacts/sep-hud-020/regression-final.log) |
| 暗星与耗时 | 种子 45、注入峰高 2.5 倍背景 rms 的暗星：3σ 未检出，2σ 得到零起质心 (32.5583, 32.3778)。对需要 97×97 切片的亮星，预热后 101 次、单次中位 **8.07 ms**（Windows 本机，无 WCS）。[逐次耗时](artifacts/sep-hud-020/timing.json) |
| 参数、圆圈与坐标 | 已验证固定/系数 σ、回退判据、去混合与滤波参数、孔径与背景误差、原子保存、损坏设置修复、取消订阅、重测多圈保留、换图清除，以及已知 WCS 的零起点坐标。 |
| 旧版冻结主程序 | 在已发布的 0.1.0 EXE 中安装新插件，按 Q 单击成功定位，调参重测仍只有一个圈；HUD 显示所需版本，质心服务可独立运行。[旧版实测](artifacts/sep-hud-020/legacy-0.1.0.json) |
| 0.2.0 冻结主程序 | 解压最终两个 ZIP 后核对 CRC、插件文件与源码、主程序内嵌模块。正常窗口加载全部四个插件和六个动作，安全模式独立打开 FITS，普通第二实例转交成功。按 Q 单击、W 开 HUD，点击 HUD 开非模态面板，将阈值 3 改为 2 后自动重测；两次测量的全部确定性字段与源码一致。耗时单独核对为正。[冻结报告与服务结果](artifacts/sep-hud-020/frozen-acceptance.json) |

### 冻结版演示

以下 X/Y 为 FITS 一起点像素号。服务原始输出使用零起点；本图带有 TAN 天球 WCS。

| 检测阈值 | X，Y | r50（px） | 孔径流量 | 仅计背景噪声的 SNR |
| --- | --- | ---: | ---: | ---: |
| 3σ | 46.345204，37.739462 | 2.266893 | 616.8918 | 25.5329 |
| 2σ | 46.345049，37.740214 | 2.249841 | 617.6817 | 25.7469 |

[3σ HUD](artifacts/sep-hud-020/frozen-demo/hud-default.png) · [单击后打开的参数面板](artifacts/sep-hud-020/frozen-demo/parameters-3sigma.png) · [改成 2σ 的面板](artifacts/sep-hud-020/frozen-demo/parameters-2sigma.png) · [2σ 重测 HUD](artifacts/sep-hud-020/frozen-demo/hud-edited.png)

### Windows 发布与升级

| 文件 | 字节数 | SHA-256 |
| --- | ---: | --- |
| [0.2.0 便携主程序](artifacts/releases-20261208/sep-hud-0.2.0/AstroViewLite-0.2.0-win64-portable.zip) | 81,882,201 | `6054883b16e3f8b7a60b1d7f13ac11cf7fcd28befd3e4f307e6af14fd6e4c933` |
| [0.2.0 外部插件包](artifacts/releases-20261208/sep-hud-0.2.0/AstroViewLite-0.2.0-win64-plugins.zip) | 232,617 | `0cbc511816f76cc5fd0dd29a98b1db9a79df387e8e8695daf81289c165186e15` |

首次使用时解压主程序，在工具栏 **插件… → 导入 ZIP…** 里选择外部插件包。已有 `sep_centroid` 1.0.0 时，在管理页点 **打开插件目录**，关闭所有查看器窗口，将旧 `sep_centroid` 文件夹移到插件搜索目录之外，启动 0.2.0 后重新导入插件包。保留已有设置和内容相同的其他插件。移除 `sep_hud` 后，质心插件仍使用上次保存的参数。[归档校验](artifacts/sep-hud-020/release.json)

发布环境为 Windows、Python 3.12.13、PySide6/Qt 6.11.0、NumPy 2.4.3、Astropy 7.2.0、SEP 1.4.1。在项目根目录可用以下命令复测；构建时使用隔离目录保留原有便携安装及其 INI。

```powershell
$python = "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe"
$env:QT_QPA_PLATFORM = 'offscreen'
& $python -m unittest discover -s tests -v
powershell -NoProfile -File scripts\build_windows.ps1
powershell -NoProfile -File scripts\build_plugins.ps1
& $python scripts\plugin_acceptance.py --plugins-zip artifacts\AstroViewLite-0.2.0-win64-plugins.zip --evidence artifacts\hud-demo
& $python artifacts\sep-hud-020\compare_centroids.py plugin-examples\sep_centroid\sep_centroid.py check
```

冻结演示使用 Qt 离屏键鼠事件，未做实体双显示器混合 DPI 拖动或触摸屏人工测试。耗时为上述本机合成样例的结果。
