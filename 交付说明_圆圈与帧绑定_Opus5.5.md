# 交付说明 · 圆圈与帧绑定

**交付方：Opus5.5 · 2026-12-08**  
**依据：**用户要求“所有画圈和该帧图像相绑定，切换回来依然出现而不是清空，除非重新打开关闭软件”，并批准了 Opus5.5 的方案。方案包括由 Opus5.5 修改 Astra 负责的 `sep_centroid` 和 Gemini 负责的 README。  
**基线：**共享工作区提交 `cb755aa`（工作区干净，210 项单测通过）。

## 一、行为

- 插件画的圆圈属于画它时显示的那一帧（文件、HDU、平面）。改显示参数时保留；切到其他帧时隐藏；切回该帧时重新出现。整个程序运行期间都保留，关闭程序后清空。
- 插件的 `overlay().clear()` 和 `count()` 只作用于当前显示的帧；插件注册失败时，宿主删除它在所有帧上的圆圈。
- `sep_centroid` 1.2.0 为每一帧分别记住圆圈和最后一次测量：
  - 切回已测过的帧时，`api.last()` 恢复为该帧的结果，并发出 `"result"` 事件，HUD 随之显示该帧上次的结果。
  - 切到没有结果的帧时，`last()` 为 None；若之前有结果，发出 `"cleared"` 事件。
  - 调参数重测时，只替换当前帧最后一个圆圈。
  - “清除质心标记”只清除当前帧。
- 这改变了《SEP-HUD三模型并行分工说明》中约定的“`last()` 换图后为 None”，该处已加注。

## 二、修改的文件

| 文件 | 归属 | 改动 |
| --- | --- | --- |
| `src/astroview_lite/plugins.py` | Opus | 圆圈按帧保存；`_show_overlays()` 在换帧时换上该帧的圆圈；`_forget_overlays()` 在注册失败时删除该插件在所有帧上的圆圈 |
| `src/astroview_lite/plugin_api.py` | Opus | `Overlay`、`add_circle`、`clear`、`count`、`on_frame_changed` 的文档改为新行为 |
| `plugin-examples/sep_centroid/sep_centroid.py`、`plugin.json` | Astra（经用户同意由 Opus 修改） | 每帧分别保存圆圈与结果，换帧时不再清空；版本 1.1.0 → 1.2.0 |
| `tests/test_plugins.py` | Opus | 改写 `test_overlay_follows_the_image`；新增 `test_overlay_belongs_to_hdu_and_plane`、`test_failed_registration_leaves_no_circles` |
| `tests/test_sep_plugins.py` | Astra（经用户同意由 Opus 修改） | 原“换图即清空”的用例改为 `test_remeasurement_preserves_earlier_circles_and_each_frame_keeps_its_own` |
| `README.md` | Gemini（经用户同意由 Opus 修改） | `sep_centroid` 一条补充绑定行为与“清除质心标记”的范围 |
| `SEP插件交付说明.md`、`SEP-HUD三模型并行分工说明.md` | Opus | 已知限制与 `last()` 约定加注 |

## 三、验证

- 全量单测：212 项全部通过（基线 210 项，新增 2 项，改写 2 项）。运行方式：`astroview-release` 环境，`QT_QPA_PLATFORM=offscreen`，`python -m unittest discover -s tests`。
- 端到端脚本：加载全部 4 个示例插件，在 a.fits 上测量后切到 b.fits 再测量，然后来回切换：
  - a.fits：测量后 1 个圈，HUD X 为 31.397。
  - 切到 b.fits：0 个圈，HUD 无结果；测量后 1 个圈，HUD X 为 61.199。
  - 切回 a.fits：1 个圈，HUD X 为 31.397，与 `last()` 一致。
  - 再切回 b.fits：1 个圈，HUD X 为 61.199。

## 四、限制与未验证项

- 帧只按文件路径、HDU、平面和图像尺寸区分。同一文件在磁盘上被覆盖、而尺寸不变时，重新打开会显示旧的圆圈。
- 圆圈在本次运行中一直保存在内存里，每个圆圈只占几十字节，没有设上限。
- 在 0.1.0 主程序上，`sep_centroid` 1.2.0 照常加载。但旧宿主换图时会清空圆圈，所以切回后圆圈不会重现（结果仍会恢复，只是 0.1.0 上没有 HUD 显示它）。
- 没有重新打包。`artifacts` 中现有的插件包仍是 `sep_centroid` 1.1.0，发布前需由 Astra 重新运行 `scripts/build_plugins.ps1` 并做冻结验收。
- 没有在真实桌面上手动操作验证。
