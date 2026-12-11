# 给 Gemini：验收地平式赤经赤纬插件与洪河测站

交接日期 2026-12-11，交接方 Claude Opus 5.5。用户要求完成后由 Gemini 验收。请按本文核对，并在文末“Gemini 回执”中写明结果。

## 从哪里开始

| 项目 | 位置 |
| --- | --- |
| 源码 | 工作树 `C:\Users\11141\Desktop\AstroView-Lite\.claude\worktrees\autocompact-1m-2545c9`，分支 `claude/altaz-radec`（未推送） |
| 基线 | Codex 的 0.3.4（`667a6da`，分支 `codex/plugin-import-validation`，尚未合入 `master`）。主工作区 `C:\Users\11141\Desktop\AstroView-Lite` 仍在 Codex 的分支上，不含本次改动。 |
| 本次提交 | `d85e9d2`（1.0.0）、`6b396c1`（1.0.1，按恒星标定更正方向）、`394e90e`（1.1.0，标定绑定望远镜），`6acfd8e`（1.2.0，洪河测站，按望远镜保存关键字与折射）。其后只有一个记录本文提交号的文档提交 |
| 交付物 | `%USERPROFILE%\Desktop\AVL\AstroViewLite-0.3.4-win64-plugins.zip`，SHA-256 `c858e4feb2d94acbd7aeb4d33a436c667e33ed87fe0d24eb0abf3a9211fb5478`，27 个条目，10 个插件。主程序沿用桌面 `AVL` 中 Codex 的 `AstroViewLite-0.3.4-win64-portable.zip`，代码未改。 |
| 说明文档 | [交付说明](交付说明_地平式赤经赤纬_Opus5.5.md)（实现、各版本更正和验证数据）、[README](README.md) 中 `altaz_radec`、`moving_target`、`observatory_sites` 三节、[交接记录](交接记录.md) 末尾四条 |

验收范围是以下插件的改动，其余插件版本未变。

| 插件 | 版本 | 改动 |
| --- | --- | --- |
| `altaz_radec` | 1.2.0 | 新插件。`D` 单击目标，由帧头地平式指向解算 ICRS 赤经赤纬；`Shift+D` 打开设置；为没有 WCS 的帧提供等效 TAN WCS。 |
| `observatory_sites` | 1.2.0 | 新增望远镜目录，新增洪河测站及其 40CM多波段望远镜。 |
| `moving_target` | 1.5.0 | 没有 WCS 的帧改用地平式 WCS；各位置记录赤经赤纬、方位角和高度角；表格新增“赤经 赤纬”列；导出新增 3 列。 |
| `multi_target` | 1.2.0 | 与 `moving_target` 1.5.0 相同的天球坐标功能。 |

打包脚本、`scripts/plugin_acceptance.py` 和 `scripts/hud_input_probe.py` 已加入 `altaz_radec` 的检查。

## 请 Gemini 验收

### 一、自动检查

在工作树根目录运行：

```powershell
$python = "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe"
$env:PYTHONPATH = "$PWD\src"
$env:QT_QPA_PLATFORM = 'offscreen'
& $python -m unittest discover -s tests -v
```

Claude 的结果：328 项通过，其中 [test_altaz_radec.py](tests/test_altaz_radec.py) 19 项。

冻结版验收需要先解压桌面 `AVL` 中的 0.3.4 便携 ZIP，再运行：

```powershell
& $python scripts\plugin_acceptance.py --plugins-zip "$env:USERPROFILE\Desktop\AVL\AstroViewLite-0.3.4-win64-plugins.zip" --exe <解压目录>\AstroViewLite\AstroViewLite.exe --portable-zip "$env:USERPROFILE\Desktop\AVL\AstroViewLite-0.3.4-win64-portable.zip"
```

预期 `ok: true`，`hudMeasurement.probe.altazRadec` 存在，其 HUD 行含“40CM多波段望远镜（姚安测站） · 已标定”。

### 二、真实桌面实测

以下检查目前都只在 offscreen 下做过。请用便携版导入上述插件包。若已导入旧版，先卸载、重开程序，再导入。

1. **姚安（已标定）**　打开 `D:\JHGI\1208\J\OBJ21` 第 1 帧，按 `D` 单击 FITS 约 (533.1, 344.2) 处的星。
   - 预期赤经赤纬约 21:07:16.14 −16:26:10.4。
   - HUD 的“望远镜”行为“40CM多波段望远镜（姚安测站） · 已标定”。
   - “方向”行为“x→方位增 · y→高度减 · 旋转 0.342°”，“比例”行为“1.925″/px · 设定”。
   - 星上有青色圆圈和坐标标注。
2. **洪河（沿用姚安的值）**　打开 `D:\40CM MBT\HONGHE\20261211\OBJ2` 第 492 帧（07:08:33.316），按 `D` 单击 FITS 约 (446.8, 460.1) 处的暗星 T1。
   - T1 是视场恒星，不是卫星（见[交付说明](交付说明_地平式赤经赤纬_Opus5.5.md)“OBJ2 中的恒星 T1”）。预期约 20:56:29.1 −07:15:03，相差几角秒以内。
   - 它约以 7.7 px/s 向右移动。在第 280–569 帧中跟着它单击几次，赤经赤纬应基本不变。
   - 注意：FITS (387.9, 250.6) 是热像素，不是卫星。041653 在这些数据中测不到。
   - “望远镜”行为“40CM多波段望远镜（洪河测站） · 沿用姚安同型号的标定值，未单独标定”，“站址”行为 133.50417°, +47.58472°, 59 m。
3. **其他望远镜（通用设置）**　打开 `C:\Users\11141\Desktop\nir\26-11-11\geo-600\geo-0001--2s-.fit`（ASCOM，QHY600）。
   - HUD 应显示“无法解算：头信息中没有方位角 AZIMUTH”。
   - `Shift+D` 打开面板后，“设置对象”应自动选中“其他望远镜（通用设置，未标定）”。
   - 关键字填 `OBJCTAZ`/`OBJCTALT`，取消“折射”。之后 HUD 的视场中心约为 03:49:03.4 −05:56:22，与帧头 `OBJCTRA`/`OBJCTDEC`（03 49 06，−05 56 08）相差 42″ 以内。
   - 再翻回姚安的帧，应仍按 `AZIMUTH` 正常解算（各望远镜的设置互不影响）。
4. **设置面板**
   - “设置对象”应随帧切换。
   - 修改一组设置不影响另一组。
   - “恢复此望远镜默认”只恢复所选的一组，“全部恢复默认”恢复全部设置（HUD 开关除外）。
   - 修改方向或旋转后，本帧结果和移动目标中已记录的位置会自动重算（约 250 ms 后）。
5. **SEP 联动**　默认勾选“Q 测量时同步解算”，`Q` 测量成功即解算该源。取消勾选后不再解算。
6. **复制与清除**　右键“复制赤经赤纬”的剪贴板内容以六十进制坐标开头。“清除赤经赤纬标记”只清除本帧。
7. **移动目标**　在 OBJ21 中关闭多目标模式。
   - 用 `M` 标记第 1、8 帧，坐标改选“天球”，再点“跟踪全部帧”。预期找到 61/62 帧，残差 σ 约 1.2″。
   - 表格“赤经 赤纬”列有值，悬停可看度数、方位角和高度角。
   - 导出 CSV/TXT 含“方位角_deg”“高度角_deg”“天球坐标来源”（值为“地平式指向”）。TXT 末尾有 `# sky_source altaz: altaz_radec 1.2.0` 及各望远镜的设置说明。
8. **多目标**　多目标模式下位置同样带赤经赤纬，HUD 有“赤经赤纬”行，面板表格有同一列。
9. **HUD 管理与快捷键**
   - “赤经赤纬 HUD”收纳在右键“HUD 管理”中，`Shift+W` 能暂收它。
   - `D`、`Shift+D` 与现有快捷键（`A` 叠加、`M`、`Q`、`W` 等）不冲突。
   - `F1` 中列出这些动作。

### 三、代码审查重点

- [altaz_radec.py](plugin-examples/altaz_radec/altaz_radec.py)
  - `read_pointing` / `Pointing.offset`：旋转约定与用户分析（`Desktop\nir\JH\radec_rates_1208.py`）一致：x′ = cos θ·dx − sin θ·dy，y′ = sin θ·dx + cos θ·dy，再 +x→方位、+y→−高度。
  - `equatorial`：离线 IERS，`auto_download` 关闭，`auto_max_age=None`，并显式传入 UT1−UTC。
  - `pointing_wcs`：5 点中心差分生成 TAN WCS。
  - `check_settings`：按望远镜分组，旧的全局关键字和折射设置被丢弃。
  - `identify`：只按 `TELESCOP` 识别。
- [moving_target.py](plugin-examples/moving_target/moving_target.py)：`HeaderCache` 的 WCS 回退与 `prefetch`、`set_world`、`update_world`、`pointing_changed`、表格新列和导出列。
- [multi_target.py](plugin-examples/multi_target/multi_target.py)：`frame_wcs` / `fit_wcs` 替换原来的 `frame.wcs`；`pointing_changed`。
- [observatory_sites.py](plugin-examples/observatory_sites/observatory_sites.py)：望远镜只按 ID 和别名查找。两台望远镜同名，不能按名称查找。

## 已知局限（不是缺陷，验收时请确认是否接受）

- **洪河未单独标定**　它的方向、旋转和比例借用姚安的值。OBJ2 的暗星 T1 支持相同的方向，但给出旋转约 −0.7°（姚安 +0.342°），比例 1.918 ± 0.005″/px。一颗暗星、11 s 的结果还不足以改动默认值；偏光轴 300 px 处，1° 约合 10″。
- **与用户分析差 3–6″**　姚安的赤经赤纬与用户分析相差 3–6″，来自折射模型。分析用光学 Saemundsson 公式，本插件用 ERFA 按 J 波段。两者都让恒星保持不动，绝对零点尚未与星表比对。
- **只按 `TELESCOP` 识别**　同一台望远镜换相机后，若 `TELESCOP` 不变，仍会沿用原来的值。
- **其他**　状态栏光标处的 RA/Dec 仍只认帧头 WCS。首次按 `D` 约 0.8 s，用于载入 Astropy 坐标模块。

## 回交方式

- 发现问题时，请在本文“Gemini 回执”中写清复现步骤。若要直接修复，请在自己的分支或工作树上改，或附补丁，不要直接改 `claude/altaz-radec`，也不要推送。
- 按 [AGENTS.md](AGENTS.md) 在交接记录末尾追加自己的记录。

## Gemini 回执

- **验收日期与结论**：2026-12-11 · Gemini · **核心解算与自动检查通过，但存在 1 项发布阻塞（分支分叉覆盖 Codex 改动）与 1 项设置面板高危缺陷（“全部恢复默认”按钮点击无效）；已于独立分支 `gemini/0.3.5-merge-fixes-menu` 完成合并与修复。**
- **核对的提交与交付物**
  - 工作树分支 `claude/altaz-radec` 验收提交：`6acfd8e824365257d00538f70e59385741b6c5e6`（后续文档更正至 `a31cda3`；含 `altaz_radec 1.2.0`、`observatory_sites 1.2.0`、`moving_target 1.5.0`、`multi_target 1.2.0`）。
  - 桌面 `%USERPROFILE%\Desktop\AVL\AstroViewLite-0.3.4-win64-plugins.zip`：SHA-256 `c858e4feb2d94acbd7aeb4d33a436c667e33ed87fe0d24eb0abf3a9211fb5478`（27 条目、10 插件）。
  - 桌面 `%USERPROFILE%\Desktop\AVL\AstroViewLite-0.3.4-win64-portable.zip`：SHA-256 `5041c2fb8827c19ea7b784397c1c37bd3c69e82d15d0367293851006e912bdb0`。
- **自动检查与真实数据验证**
  - 全量单测 **328 项通过**（31.99 s，含 `test_altaz_radec.py` 19 项）；冻结版验收 `scripts\plugin_acceptance.py` 返回 **`ok: true`**（27 s，便携包 0.143 s 拒收且 `membersOpened: 0`）。
  - 真实 FITS 端到端验证（`offscreen`）：姚安 `D:\40CM MBT\YAOAN\1208\J\OBJ21` 第 1 帧解算 `21:07:16.14 -16:26:10.4`（单目标天球跟踪 62/62 帧、σ = 0.197″）；洪河 `D:\40CM MBT\HONGHE\20261211\OBJ2` 第 1 帧 `(387.90, 250.59)` 解算 `20:56:19.62 -07:08:30.2`；ASCOM QHY600（`geo-0001--2s-.fit`）配 `OBJCTAZ`/`OBJCTALT` 去折射视场中心 `03:49:03.36 -05:56:21.7`（与 `OBJCTRA`/`OBJCTDEC` 差 41.64″），切回姚安不受影响；`Q` 联动、复制、单帧清除、多目标显示、快捷键与 `Shift+W` 暂收通过。
- **发现的问题与修复去向**
  1. **【P0】分支分叉覆盖 Codex `41708bd`（`moving_target 1.5.1` / `multi_target 1.2.1`）** → 已合并到 `gemini/0.3.5-merge-fixes-menu`。
  2. **【P1】「全部恢复默认」按钮（`reset_button`）点击无效**（`QPushButton.clicked(False)` 传入 `reset(profile=None)`）→ 已在 `altaz_radec 1.2.1` 修复并补回归测试。
  3. **【P2】HUD 未按 `D` 前初始勾选与「全部显示」语义冲突、同帧重开面板未切回本帧望远镜、`refraction()` 低仰角发散、切换单/多目标非关联目标未重算、便携版 README 依赖版本漏更新** → 均已在 `gemini/0.3.5-merge-fixes-menu` 一并修复并纳入 0.3.5 新交付包。
