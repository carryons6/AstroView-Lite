# AstroView Lite 0.1.0

只用来看图的 FITS / 图像查看器。打开、缩放、平移、翻看，不做测光、找星和项目管理。

## 启动

双击 `launch.bat`，或在本目录运行：

```powershell
.\launch.ps1                       # 空窗口
.\launch.ps1 C:\data\m42.fits      # 打开文件，并可翻看同目录的其他图像
.\launch.ps1 C:\data\night1        # 打开文件夹
```

脚本优先使用 `astroview-release` conda 环境。其他 Python 3.10+ 环境：

```powershell
python -m pip install .
astroview-lite C:\data\m42.fits
```

依赖只有 PySide6、NumPy、Astropy。

## 支持的文件

- FITS：`.fits .fit .fts .fz` 及其 `.gz` 压缩版本；扩展名不同但内容是 FITS 的文件也能识别。
  - 多扩展文件可在工具栏切换 HDU，默认显示第一个图像 HDU。
  - 三维及更高维数据立方体可逐平面查看，只读取当前平面。
  - 支持 Tile 压缩图像（CompImageHDU）。
- 普通图像：PNG、JPEG、TIFF、BMP、GIF、WebP 等 Qt 能读取的格式，按 EXIF 方向显示。

## 操作

| 操作 | 方式 |
| --- | --- |
| 打开文件 / 文件夹 | `Ctrl+O` / `Ctrl+Shift+O`，或把文件、文件夹拖进窗口 |
| 上一张 / 下一张 | `←` `→`、`PgUp` `PgDn`、`Backspace` `Space`；`Home` `End` 跳到首尾 |
| 缩放 | 滚轮（以光标为中心）、`+` `-` |
| 适应窗口 / 1:1 | `F` / `1`；双击在两者之间切换 |
| 平移 | 左键拖动 |
| 反色 | `I` |
| 头信息 | `H`，面板内可按关键字筛选 |
| 重新载入 | `F5`（同时刷新文件夹列表，适合观测时查看新写入的文件） |
| 全屏 | `F11`，`Esc` 退出 |

翻看同一文件夹时，若下一幅图尺寸相同，会保留当前的缩放和位置，便于逐帧比对。显示设置（拉伸、范围、反色）在图像之间保持不变，并在下次启动时恢复。

## 显示约定

- FITS 按 DS9 的习惯显示：第一行像素（y = 1）在屏幕底部。状态栏的 X、Y 是 FITS 的 1 起像素编号；普通图像使用左上角为原点的 0 起坐标。
- 状态栏显示光标处的原始像素值和单位（`BUNIT`）；有天球 WCS 时显示 RA/Dec（六十进制），银道等其他坐标系显示经纬度。
- 拉伸：线性、平方根、对数、Asinh、直方图均衡。范围：ZScale、最小–最大、99.5% / 99% / 98% / 95%。ZScale 和百分位范围由 20 万个随机抽样像素计算；最小–最大扫描全图。NaN 显示为最暗值。
- 缩放百分比按物理屏幕像素计算，Windows 开启显示缩放时 100% 仍是一个图像像素对应一个屏幕像素。放大时 FITS 按最近邻显示，保留像素边界；缩小时使用逐级面积平均，避免星点闪烁和混叠。
- 读取和渲染在后台线程完成，界面不会卡住；快速翻页时只显示最后请求的那一幅。

## 测试与打包

```powershell
$env:PYTHONPATH = "$PWD\src"
python -m unittest discover -s tests -v
```

生成便携版（先运行测试，打包后用冻结程序做一次无界面冒烟测试）：

```powershell
powershell -NoProfile -File scripts\build_windows.ps1
```

输出位于 `artifacts\dist\AstroViewLite\AstroViewLite.exe`，复制时需保留旁边的 `_internal` 文件夹。
