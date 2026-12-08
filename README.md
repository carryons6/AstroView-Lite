# AstroView Lite 0.2.0

只用来看图的 FITS / 图像查看器。打开、缩放、平移、翻看，不做测光、找星和项目管理。

## 启动

### 便携版（Windows，无需安装 Python）

解压 `AstroViewLite-0.2.0-win64-portable.zip`，双击 `AstroViewLite\AstroViewLite.exe`。不写安装信息，整个文件夹可以移动、拷到 U 盘或别的电脑上使用；`_internal` 文件夹必须留在 exe 旁边。

设置（最近打开、上次目录、拉伸/范围/反色、窗口位置）保存在 exe 旁的 `AstroViewLite.ini`，随文件夹一起带走；删除它即恢复默认。文件夹不可写时（例如放在 `C:\Program Files` 下）改存注册表 `HKCU\Software\AstroView`。

### 从源码运行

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

程序只开一个窗口：已经开着时再打开文件（命令行或在资源管理器里双击），文件会交给现有窗口并把它切到前台。需要第二个窗口时加 `--new-window`。

## 设为 FITS 默认打开程序

便携版：双击文件夹里的 `注册FITS关联.bat`。撤销：双击 `取消FITS关联.bat`。

源码目录：先用 `scripts\build_windows.ps1` 生成便携版，然后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_windows.ps1
```

脚本只写当前用户的注册表（`HKCU\Software\Classes`），不需要管理员权限，关联 `.fits .fit .fts .fz`。之后双击 FITS 文件即可打开，并能用 ←/→ 翻看同目录的其他图像。若 Windows 弹出“选择打开方式”，或你以前手动给这些类型指定过别的程序，选 AstroView Lite 并勾选“始终”。

- 便携版换了位置：在新位置再双击一次 `注册FITS关联.bat`（或给脚本加 `-Exe 新路径\AstroViewLite.exe`）。
- 撤销：双击 `取消FITS关联.bat`，或给脚本加 `-Unregister`，恢复原来的默认程序。

## 支持的文件

- FITS：`.fits .fit .fts .fz` 及其 `.gz` 压缩版本；扩展名不同但内容是 FITS 的文件也能识别。
  - 多扩展文件可在工具栏切换 HDU，默认显示第一个图像 HDU。
  - 三维及更高维数据立方体可逐平面查看，只读取当前平面。
  - 支持 Tile 压缩图像（CompImageHDU）。
- 普通图像：PNG、JPEG、TIFF、BMP、GIF、WebP 等 Qt 能读取的格式，按 EXIF 方向显示。

## 操作

按 `F1` 或 `?` 可在窗口里查看全部快捷键；右键单击图像弹出菜单，常用操作都在里面。

| 操作 | 方式 |
| --- | --- |
| 打开文件 / 文件夹 | `Ctrl+O` / `Ctrl+Shift+O`，或把文件、文件夹拖进窗口；“打开”按钮右侧的箭头和空窗口里列出最近打开的项目 |
| 上一张 / 下一张 | `←` `→`、`PgUp` `PgDn`、`Backspace` `Space`；`Home` `End` 跳到首尾 |
| 缩放 | 滚轮（以光标为中心）、`+` `-`；点击状态栏右下角的百分比选择比例 |
| 适应窗口 / 1:1 | `F` / `1`；双击在两者之间切换 |
| 平移 | 左键拖动、`Shift+方向键`；放大后单击右上角小地图可跳到该处 |
| 拉伸 / 显示范围 | `S` / `R` 依次切换，加 `Shift` 反向 |
| 对比度 / 亮度 | 右键上下 / 左右拖动；`Ctrl+R` 复原 |
| 锁定显示范围 | `L`：翻页时沿用当前范围，亮度差异才可比；点击状态栏的“显示 … ”可手动输入上下限 |
| 反色 | `I` |
| 立方体平面 / HDU | `[` `]` / `Ctrl+[` `Ctrl+]` |
| 固定读数 | 单击图像，读数停在该像素，翻到同尺寸的图像时显示新图在同一像素的值；再单击或 `Esc` 解除 |
| 复制 | `Ctrl+C` 复制光标处（或固定处）的坐标和值；`Ctrl+Shift+C` 复制文件路径 |
| 头信息 | `H`，面板内可按关键字筛选 |
| 重新载入 | `F5`；当前文件已被删除时显示相邻的一张 |
| 跟随最新文件 | `Ctrl+L`：文件夹里出现新文件时，等它写完后自动显示（观测时用） |
| 全屏 | `F11`，`Esc` 退出；鼠标移动时底部显示文件名和读数 |

翻看同一文件夹时，若下一幅图尺寸相同，会保留当前的缩放和位置，便于逐帧比对。程序会提前读好下一张和上一张，翻页通常不用等待；文件夹里新增或删除的文件会自动反映在列表中。显示设置（拉伸、范围、反色）在图像之间保持不变，并在下次启动时恢复；锁定范围和对比度/亮度只在本次运行中有效。

## 显示约定

- FITS 按 DS9 的习惯显示：第一行像素（y = 1）在屏幕底部。状态栏的 X、Y 是 FITS 的 1 起像素编号；普通图像使用左上角为原点的 0 起坐标。
- 状态栏显示光标处的原始像素值和单位（`BUNIT`）；有天球 WCS 时显示 RA/Dec（六十进制），银道等其他坐标系显示经纬度。
- 拉伸：线性、平方根、对数、Asinh、直方图均衡。范围：ZScale、最小–最大、99.5% / 99% / 98% / 95%。ZScale 和百分位范围由 20 万个随机抽样像素计算；最小–最大扫描全图。NaN 显示为最暗值。
- 缩放百分比按物理屏幕像素计算，Windows 开启显示缩放时 100% 仍是一个图像像素对应一个屏幕像素。放大时 FITS 按最近邻显示，保留像素边界；缩小时使用逐级面积平均，避免星点闪烁和混叠。
- 滚轮和 `+` `-` 在固定档位间切换（…33%、50%、67%、100%、200%、300%…），“适应窗口”也是一档。放大只用整数倍，每个图像像素显示得一样大。
- 对比度/亮度按 DS9 的方式作用在显示灰度上，不改数据、不重新计算，调节时没有延迟。
- 读取和渲染在后台线程完成，界面不会卡住；快速翻页时只显示最后请求的那一幅。最近的几幅结果保留在内存中（上限约 1 GB），单幅过大时不预读。

## 插件（实验性）

便携主程序和插件包分开发布。解压主程序即可看图。需要扩展功能时，在主窗口工具栏点击 **插件…**，空窗口也可以打开。

- **导入 ZIP**　选择单独下载的 `AstroViewLite-<版本>-win64-plugins.zip`，可一次安装并加载包内插件。
- **导入文件夹**　选择单个含 `plugin.json` 的插件文件夹，或选择解压后直接包含多个插件子目录的文件夹。管理页会显示每项的加载结果和缺少的依赖。
- 导入成功后即可使用。便携版将插件保存在 exe 旁的 `plugins` 目录，下次启动自动加载。手动安装仍可将插件文件夹放到这里后重启。源码工作区的安装目录为项目下的 `plugins`，也可通过 `ASTROVIEW_LITE_PLUGINS` 指定额外的搜索目录。
- 双击 `安全模式启动.bat` 或使用 `--safe-mode` 可独立开窗，跳过插件加载。
- **卸载或更新插件**　在管理页选中插件，点击“卸载…”，确认框会列出依赖它、今后也无法加载的插件。没有运行的插件（如加载失败的）立即删除。正在运行的插件显示“重启后卸载”，关闭所有 AstroView Lite 窗口后重新打开即删除；在此之前仍可使用，也可点击“撤销卸载”保留。插件的参数和快捷键设置会保留。更新插件时，先卸载旧版并重新启动，再导入新版。通过 `ASTROVIEW_LITE_PLUGINS` 加载的插件不在安装目录中，需关闭程序后手动移走；同名冲突时的提示会列出旧插件的实际路径。

单独发布的插件包包含四个插件。

- `png_export`（导出显示图像）：右键菜单“导出显示图像…”或 `Ctrl+E`，把屏幕上的图像按当前拉伸、显示范围、反色、对比度和亮度导出为全分辨率 PNG，方向与屏幕一致，不含光标、标记、HUD 等叠加。
- `sep_base`（SEP 基础库）：为其他插件提供 SEP。外部插件包将编译模块放在 `sep_base/vendor` 下，许可证与来源见 `sep_base/licenses`。
- `sep_centroid`（SEP 质心，需要 `sep_base`）：按 `Q` 后单击目标，用 SEP 的窗口质心（`sep.winpos`）重新定位，并在目标上画绿色圆圈，半径默认为 3 倍半光半径（约 1.5 FWHM）；再按 `Q` 或 `Esc` 取消。圆圈与所在的图像（文件、HDU、平面）绑定：切换到其他图像再切回，圆圈和 HUD 中的上次结果仍在，关闭程序后清空。右键菜单“清除质心标记”只删除当前图像上的圆圈。只适用于 FITS 图像。1.1.0 起支持可调参数并自动保存；移除 `sep_hud` 后质心测量照常工作并沿用已保存的参数。
- `sep_hud`（SEP HUD 与参数，需要 `sep_centroid` 1.1.0 及主程序 0.2.0 或更新）：按 `W` 开关画布右上角的半透明 HUD（默认隐藏，记住开关状态），显示当前 SEP 参数和上次测量结果（质心 FITS 坐标与 WCS RA/Dec、r50/FWHM、椭圆参数、峰值、背景与 rms、孔径流量与 SNR、winpos 收敛状态与耗时，或失败原因）；单击 HUD 或按 `Shift+Q` 打开非模态“SEP 参数”面板，修改后 200 ms 自动在上次单击位置重测并刷新圆圈与 HUD，提供“恢复默认”并记住面板位置。HUD 不进入 PNG 导出。

插件的快捷键可以在右键菜单“插件快捷键…”中更改或清除，下次启动仍然有效。

插件接口（`astroview_lite.plugin_api`，API 1）仍是实验版本，可能变化。便携版中插件可以使用程序自带的 NumPy、Astropy、PySide6（QtCore/QtGui/QtWidgets/QtNetwork）和已收录的标准库模块，其他库须由插件自带，编译模块须与程序匹配（CPython 3.12、64 位 Windows、NumPy 2）。插件可在 `plugin.json` 的 `requires` 中列出它依赖的插件，依赖缺失或加载失败时它也不加载。插件与程序同进程运行，拥有与你相同的权限，只放入来源可信的插件。

## 测试与打包

```powershell
$env:PYTHONPATH = "$PWD\src"
python -m unittest discover -s tests -v
```

生成便携版（先运行测试，打包后用冻结程序做一次无界面冒烟测试）：

```powershell
powershell -NoProfile -File scripts\build_windows.ps1
```

输出：

- `artifacts\dist\AstroViewLite\`：可直接运行的便携版文件夹（含 `AstroViewLite.exe`、`_internal`、FITS 关联脚本、README、LICENSE）。
- `artifacts\AstroViewLite-<版本>-win64-portable.zip`：同一文件夹的压缩包，用于分发。

默认使用 `astroview-release` conda 环境（需另装 PyInstaller），其他环境用 `-Python 路径\python.exe` 指定。

另行构建可供管理页面直接导入的 Windows 插件包时，在装有对应 SEP 编译模块的环境中运行以下命令，生成 `artifacts\AstroViewLite-<版本>-win64-plugins.zip`。

```powershell
powershell -NoProfile -File scripts\build_plugins.ps1
```
