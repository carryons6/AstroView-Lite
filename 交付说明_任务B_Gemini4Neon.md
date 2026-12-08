# 任务 B 交付说明 · Gemini4 Neon｜单文件首屏与预读调度

**署名：Gemini4 Neon · 2026-12-07**  
**依据文档：** [三模型并行分工说明.md](三模型并行分工说明.md) · [优化方案评审报告.md](优化方案评审报告.md)

---

## 一、新增与修改文件

- 修改：[src/astroview_lite/pipeline.py](src/astroview_lite/pipeline.py)
- 修改：[src/astroview_lite/window.py](src/astroview_lite/window.py)
- 修改：[tests/test_pipeline.py](tests/test_pipeline.py)
- 修改：[tests/test_window.py](tests/test_window.py)
- 新增：[scripts/bench_task_b.py](scripts/bench_task_b.py)（任务 B 独立子进程复测脚本）
- 新增：[交付说明_任务B_Gemini4Neon.md](交付说明_任务B_Gemini4Neon.md)（本交付说明）

未改动 `display.py`、`stretch.py`（由 GPT6.2 Astra 负责）及 `app.py`、`canvas.py`（由 Opus5.5 / 协调负责）。

---

## 二、主要改动

### 1. 预读调度、取消与缓存归一化（`pipeline.py`）
- **对接 Astra 分块取消接口**：调用 `render_frame(frame, settings, cancelled=job.is_cancelled)` 并捕获 `concurrent.futures.CancelledError`（保留对无 `cancelled` 参数替身的兼容回退）。
- **读后渲染前检查与过期丢弃**：在 `load()` 返回之后、进入 `render_frame()` 之前检查 `job.is_cancelled()`；过时预读直接中止，不再浪费 CPU/内存做拉伸和金字塔构建，并在工作线程立即释放不需要的像素数组。
- **预读对象提升与像素复用**：
  - 预读任务正在读取某帧且用户恰好以**相同显示设置**请求该帧时，原地提升为当前显示任务（`read_ahead = False`），不取消、不重读。
  - 若预读（或旧显示请求）读完像素后被新设置取代、但当前仍请求同一帧，通过 `_Cancelled(frame=...)` 将已加载的 `Frame` 暂存并直接复用，避免二次读盘。
- **取消不入坏文件表**：所有被取消任务（包括取消期间触发异常的任务）均返回 `_Cancelled`，绝不写入 `self._failed`。
- **缓存键归一化**：`ResultCache` 按实际解析后的 `(path, hdu_index, plane, stamp)` 唯一存储，并通过别名映射与边界匹配让 `hdu=None`（如主 HDU 为空自动指向 HDU 1）、显式 HDU 以及短立方体越界平面请求共同命中同一份缓存条目。
- **普通图像缓存计数去重**：`Result.nbytes` 按对象身份检查 `frame.image` 是否直接复用为 `rendered.levels[0]`，复用时仅计一次，发生格式转换时分别计数。
- **空闲预热低优先级化**：`FramePipeline.warm_up()` 纳入 `_pump()` 最低优先级队列（仅在无 `_show` 且无 `_ahead` 时运行），避免抢占真实加载请求。
- **关闭清理加固**：`shutdown()` 取消在途任务并最多短暂等待 0.2s，消除 Windows 下测试目录清理时偶发 `WinError 32` 文件句柄占用问题。

### 2. 单文件首屏、异步目录扫描与同批小修（`window.py`）
- **单文件优先加载 + 后台补目录列表**：`open_paths([file])` 先立刻请求加载该单个文件，同时在独立单线程扫描器（`_scan_pool`）中后台执行 `list_images()`；若小目录扫描在首帧返回前已完成，在 `_on_shown` 中顺带合并，大目录则首帧先行绘出、目录列表就绪后发出 `folderReady` 并更新翻页控件与预读。
- **防跨目录覆盖（世代号隔离）**：每次切换目录/打开新路径递增 `_folder_generation`，目录 A 的迟到扫描结果直接丢弃，绝不覆盖目录 B。
- **空闲预热 Astropy**：移除 `__init__` 中的立即预热，改为 500ms 空闲计时器触发且仅在管线空闲、目录就绪时执行；打开普通 PNG/JPEG 时首帧完全不导入 Astropy。
- **文件监视与“跟随最新文件”兼容**：`QFileSystemWatcher` 触发的防抖刷新改走后台异步扫描 `_refresh_folder_async()`（同目录扫描去重合并），保留同步 `_refresh_folder()` 供 `reload()` 与现有单测直接调用；“跟随最新文件”状态机完整保留。
- **工具栏范围重选解锁**：`interval_combo.activated` 在锁定状态下重新点击当前项时触发解锁，与右键菜单行为一致。

---

## 三、前后实测对比

### 测试环境与条件
- **平台与依赖**：Windows 11 x64，24 逻辑核；Python `3.12.13`（conda-forge，`astroview-release`）；PySide6 `6.11.0` / Qt `6.11.0`（`QT_QPA_PLATFORM=offscreen`）；NumPy `2.4.3`；Astropy `7.2.0`。
- **隔离与缓存条件**：每次样本均在**独立子进程**中运行（冷 Python / Astropy 导入态、独立进程 `PeakWorkingSetSize`）；临时目录在测试前于本地 SSD 现场生成（OS 页缓存温热态）；每项重复 **5 次**（连续 3 次切拉伸重复 3 次），下表取中位数（附最小–最大范围）。
- **注**：基线与改后测量均基于同一份工作区中 Astra 已更新的 `display.py`/`stretch.py`（NumPy 灰度金字塔与分块取消支持），因此前后差值纯粹反映任务 B 的调度与异步目录优化收益。

### 1. 同一张 512×512 PNG 首帧与目录就绪耗时

| 场景 | 指标 | 改前基线（中位数） | 改后（中位数） | 变化 |
| --- | --- | ---: | ---: | ---: |
| **小目录（1 文件）** | 进程启动 → 首帧绘出 | 1000.74 ms (976–1040) | **325.50 ms** (319–334) | **-67.5%** (-675 ms) |
| 小目录（1 文件） | `open_paths` → 首帧绘出 | 704.33 ms (690–749) | **34.76 ms** (31–37) | **-95.1%** (-670 ms) |
| 小目录（1 文件） | `open_paths` → 目录就绪 | 13.97 ms (12–15) | **2.85 ms** (2.4–3.5) | -79.6% |
| 小目录（1 文件） | 首帧时 Astropy 已导入 | 是（5/5） | **否（0/5）** | 未阻塞 |
| 小目录（1 文件） | 进程峰值工作集 | 128.24 MiB | **79.22 MiB** | **-49.0 MiB** |
| **5,000 文件目录** | 进程启动 → 首帧绘出 | 1030.47 ms (998–1071) | **320.71 ms** (308–347) | **-68.9%** (-710 ms) |
| 5,000 文件目录 | `open_paths` → 首帧绘出 | 725.79 ms (710–775) | **37.76 ms** (23–54) | **-94.8%** (-688 ms) |
| 5,000 文件目录 | `open_paths` → 目录就绪 | 61.12 ms (59–62) | **63.80 ms** (63–65) | 后台补齐（首帧不等待） |
| 5,000 文件目录 | 首帧时已载入文件列表数 | 5000 | **1**（后台补齐至 5000） | 首帧先行 |
| 5,000 文件目录 | 进程峰值工作集 | 132.04 MiB | **84.72 MiB** | **-47.3 MiB** |

### 2. 后台预读大图期间切换拉伸延迟与进程峰值工作集

输入为两幅同尺寸 `float32` FITS（`f1.fits` 在屏，后台进入 `load("f2.fits")` 预读瞬间触发 `linear → asinh` 单次切换，以及 `sqrt → log → asinh` 连续 3 次切换）：

| 图像尺寸 | 场景 | 改前延迟 | 改后延迟 | 改前峰值工作集 | 改后峰值工作集 | 坏文件表 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| **4096² float32** | 单次切拉伸 | 163.56 ms | **103.45 ms** (-36.8%) | 376.41 MiB | **320.80 MiB** (-55.6 MiB) | 0 |
| 4096² float32 | 连续 3 次切拉伸 | 161.75 ms | **103.13 ms** (-36.2%) | 375.68 MiB | **322.36 MiB** (-53.3 MiB) | 0 |
| **8192² float32** | 单次切拉伸 | 609.19 ms | **404.25 ms** (-33.6%) | 984.24 MiB | **953.51 MiB** (-30.7 MiB) | 0 |
| 8192² float32 | 连续 3 次切拉伸 | 615.33 ms | **411.65 ms** (-33.1%) | 984.16 MiB | **953.48 MiB** (-30.7 MiB) | 0 |

### 3. 是否增加第二个工作线程的决策结论
**本轮保持单工作线程（`FramePipeline._pool` `max_workers=1`），不拆分双工作线程。** 依据实测峰值如下：
- 8192² `float32` 场景下，单线程在 `f1.fits` 驻留缓存（341 MiB）且后台 `load("f2.fits")` 读取并做字节序转换（约 512 MiB 瞬时占用）时，进程峰值工作集已达 **953.5 MiB**，贴近 1 GiB 缓存上限。
- 若再新增独立渲染线程使 `f1.fits` 重渲染（+85 MiB 金字塔与分块缓冲）与 `f2.fits` 磁盘解码并发重叠，峰值工作集将突破 **1.05 GiB**，与降低 8192² 内存峰值的首要目标冲突。
- 现有单线程配合“读后取消跳过渲染 + 分块取消 + 预读复用”，已将切拉伸延迟降低 **33%–37%**，同时使峰值工作集**低于基线 31–56 MiB**。后续如需进一步压低压缩 FITS 预读期间的等待，可优先考虑在 `loader.py` 降低大 FITS 解码瞬时拷贝，再评估小图阈值下启用双通道。

---

## 四、验证命令与结果

### 1. 全量单元测试
```powershell
$env:PATH = "$env:USERPROFILE\anaconda3\envs\astroview-release\Library\bin;" + $env:PATH
$env:PYTHONPATH = "$PWD\src"
$env:QT_QPA_PLATFORM = "offscreen"
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" -m unittest discover -s tests -v
```
结果：**109/109 全部通过**（含新增的 7 个管线/缓存/取消/复用单测与 3 个窗口异步扫描/跨目录隔离/工具栏解锁单测，以及 Astra 的 `test_render_memory` 全部用例）。

### 2. 性能复测命令
```powershell
$env:PATH = "$env:USERPROFILE\anaconda3\envs\astroview-release\Library\bin;" + $env:PATH
$env:PYTHONPATH = "$PWD\src"
$env:QT_QPA_PLATFORM = "offscreen"
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" scripts\bench_task_b.py --repeats 5 --fits-size 4096 --also-8k
```

---

## 五、未验证项与交接说明

- **Windows 打包与冻结版冒烟测试**：按分工由 Astra 在汇总性能版后统一运行 `scripts\build_windows.ps1` 并打包，本轮未单独触发打包，避免与并行构建争用 `artifacts/`。
- **Opus5.5 插件接口合入**：待 Opus 提交菜单挂接与快照接口签名和调用点后，由 Gemini4 Neon 统一合入 `window.py`。
- **冷磁盘缓存（重启清空 OS 缓存或 SMB/NAS 网络盘）**：本次 5,000 文件目录测量在本地 SSD 温页缓存下进行；在慢速网络盘上，单文件优先加载带来的首帧收益会更显著。
