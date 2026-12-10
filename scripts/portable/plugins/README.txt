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
同时跟踪多个移动目标须安装 multi_target（需要 moving_target 1.3.0 及 sep_centroid 1.5.0；
图上的目标名称需要 AstroView Lite 0.3.2 或更新）。按 T 后单击目标，按 Shift+T 打开多目标面板。
安装 hud_manager（需要 AstroView Lite 0.3.1 或更新）可将所有声明为
HUD 的插件集中收纳到右键“HUD 管理”子菜单，并按 Shift+W 暂收或展开画布上的全部 HUD。需要移除时，
在管理页选中插件并点击“卸载…”；正在运行的插件在关闭所有 AstroView Lite 窗口、重新打开
程序时删除，在此之前可点击“撤销卸载”保留。需要更新时，先卸载旧版并重新打开程序，再导入新版。

需要临时跳过全部插件时，可双击上一级的“安全模式启动.bat”。
