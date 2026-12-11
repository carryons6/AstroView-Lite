AstroView Lite 插件目录

点击主窗口工具栏的“插件…”打开插件管理页。选择“导入 ZIP…”后选中单独下载的插件包，
或使用“导入文件夹…”选择单个插件目录或解压后的整个插件包。导入成功后立即生效，下次启动自动加载。
插件与本程序在同一进程中运行，拥有与你相同的权限。只导入来源可信的插件。
如需手动安装，目录结构为 plugins\插件名\plugin.json。使用 SEP 质心时须同时安装
sep_base 和 sep_centroid；使用 SEP HUD 与参数面板时还须安装 sep_hud（需要
sep_centroid 1.1.0 及 AstroView Lite 0.2.0 或更新，按 W 开关 HUD，按 Shift+Q 或单击
HUD 打开参数面板；移除 sep_hud 后质心测量照常工作并沿用已保存的参数）。跟踪移动目标须安装
moving_target（需要 sep_centroid 1.5.0 及 AstroView Lite 0.3.0 或更新）。按 Q 会先展开右侧
SEP HUD。按 Shift+M 打开移动目标面板，勾选“SEP 测量加入轨迹”后，Q 单击成功会记录本帧的轨迹点。
按 M 后单击目标也会同步 SEP HUD 的测量结果。
同时跟踪多个移动目标须安装 multi_target（需要 moving_target 1.5.1 及 sep_centroid 1.5.0；
图上的目标名称需要 AstroView Lite 0.3.2 或更新）。安装后 M、Shift+M 和移动目标 HUD 默认作用于多个目标，
在右键菜单“移动目标”中取消“多目标模式”或在面板中点“切换到单目标”即回到单目标，当前目标随之带过去。
叠加序列中的多帧须安装 image_stack（需要 AstroView Lite 0.3.3 或更新）：按 A 打开面板，选择帧数和范围后叠加，
结果在新窗口打开，可导出为 FITS。
由地平式望远镜帧头的方位角、高度角解算目标赤经赤纬须安装 altaz_radec（需要 moving_target 1.5.0、
sep_centroid 1.5.0 和 observatory_sites 1.2.0）：按 D 后单击目标，HUD 显示赤经赤纬；按 Shift+D 设置图像方向、
像素比例和大气折射。装有它时，移动目标和多目标轨迹为没有 WCS 的帧记录各位置的赤经赤纬。
安装 hud_manager（需要 AstroView Lite 0.3.1 或更新）可将所有声明为
HUD 的插件集中收纳到右键“HUD 管理”子菜单，并按 Shift+W 暂收或展开画布上的全部 HUD。需要移除时，
在管理页选中插件并点击“卸载…”；正在运行的插件在关闭所有 AstroView Lite 窗口、重新打开
程序时删除，在此之前可点击“撤销卸载”保留。需要更新时，先卸载旧版并重新打开程序，再导入新版。

需要临时跳过全部插件时，可双击上一级的“安全模式启动.bat”。
