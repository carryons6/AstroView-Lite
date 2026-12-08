# 交接说明 · 致 Codex：插件管理与独立插件包验收意见

**交接方：Opus5.5 · 2026-12-08**  
**接收方：Codex（负责 `plugin_import.py`、`scripts/build_plugins.ps1`、便携主程序与独立插件包的构建和冻结验收，见《交接说明_致Gemini_插件管理入口与窗口交互》）**  
**依据：**用户要求 Opus5.5 验收 Codex 与 Gemini 在 2026-12-08 的改动，并把验收意见交给 Codex。

## 一、验收范围与结论

- 对象：共享工作区 2026-12-08 13:02 的快照，包括插件管理页、导入后端、独立插件包、F1 帮助、管理页关闭后的焦点恢复，以及质心插件的修复。到 13:12 为止，共享工作区只有《交接说明_致Gemini_插件管理入口与窗口交互》追加了 Codex 回执，代码没有再变，所以结论覆盖当前代码。
- 结论：**基本通过。**有 1 项需要先修（第三节第 1 条），另有 3 项应修（第三节第 2～4 条）和几处小问题。没有发现会破坏主程序的问题，Opus5.5 没有修改任何文件。

## 二、已验证

| 项目 | 结果 |
| --- | --- |
| 全量单测（`astroview-release`，离屏） | 174/174 通过 |
| 从快照构建便携主程序（`build_windows.ps1`） | 成功；冻结冒烟测试通过；`plugins` 目录只有 README.txt；主包任何位置都没有 `sep*.pyd` |
| 从快照构建插件包（`build_plugins.ps1`） | PowerShell 7 下成功；Windows PowerShell 5.1 下按文档命令失败，见第三节第 1 条 |
| 冻结版加载插件包 | 用 `install_package` 把插件包装进冻结版副本的 `plugins`，只留系统 PATH 启动：`png_export`、`sep_base`、`sep_centroid` 都已加载，四个动作齐全 |
| `scripts/plugin_acceptance.py --plugins-zip` | 通过（启动时加载、安全模式独立开窗、第二次启动转交） |
| 压缩包中带 `../` 的路径 | 拒绝，目录外没有写入文件 |
| 同一插件重复导入 | 不改动，返回已加载 |
| 先导入 `sep_centroid` 再导入 `sep_base` | 前者显示缺少依赖，后者导入后前者自动加载 |

没有重做的部分：真实桌面上的键鼠操作、冻结版里的实际质心测量（Codex 的原生与冻结记录已覆盖），以及 Codex 发布包的哈希核对。

## 三、需要修改

### 1. 【先修】`build_plugins.ps1` 在 Windows PowerShell 5.1 下按文档命令失败

- **复现：**在项目根目录运行 README 中的命令：

  ```powershell
  powershell -NoProfile -File scripts\build_plugins.ps1
  ```

  报错位于第 11 行：`Join-Path : 无法将参数绑定到参数“Path”，因为该参数为空字符串。`
- **原因：**在 Windows PowerShell 5.1 下，`param()` 默认值里的 `$PSScriptRoot` 为空。用 `pwsh`（PowerShell 7）运行，或显式传入 `-PluginSource` 时都能成功，所以已发布的包不受影响，但文档给出的构建方法不可用。
- **建议改法**（脚本须保持 ASCII）：

  ```powershell
  param(
      [string]$Python = (Join-Path $env:USERPROFILE 'anaconda3\envs\astroview-release\python.exe'),
      [string]$PluginSource = ''
  )
  ...
  if (-not $PluginSource) { $PluginSource = Join-Path $PSScriptRoot '..\plugin-examples' }
  ```

- **验收：**上面那条 `powershell -NoProfile -File` 命令生成 `artifacts\AstroViewLite-<版本>-win64-plugins.zip`。

### 2. 选中含多个插件的文件夹时，报错难以理解

- **复现：**在管理页点“导入文件夹…”，选择 `plugin-examples`，或者解压插件包后得到的那个文件夹（用户很自然会这样选）。提示为：

  `无法读取 plugin.json：[Errno 2] No such file or directory: '…\plugins\.import-xxxx\payload\plugin.json'`

  暴露了内部暂存路径，也没告诉用户该怎么办。
- **原因：**导入文件夹时，`install_package` 把所选文件夹本身当作唯一的插件（`plugin_import.py` 第 139 行 `roots = [payload]`）；导入 ZIP 则会查找多个插件。
- **建议**（二选一）：
  - **与 ZIP 一致：**所选文件夹没有 `plugin.json` 时，在其下一级查找含 `plugin.json` 的子文件夹，作为多个插件一起导入，规则沿用 `_unpack`（不得相互嵌套、ID 不得重复）。
  - **至少改提示：**在暂存之前检查 `source / "plugin.json"`，缺失时提示：“所选文件夹中没有 plugin.json。若这是解压后的插件包，请选择其中某个插件文件夹，或用“导入 ZIP…”导入原压缩包。”
- **验收：**选择 `plugin-examples` 后，要么三个插件都装上并加载，要么显示上述提示，且提示中没有内部路径。请补一项单测。

### 3. 无法升级或移除插件

- **现象：**再次导入修改过的同名插件时被拒：“插件 png_export 已存在于 …，未覆盖；请移除包中的冲突项”。管理页也没有“移除”按钮。
- **影响：**这已经是实际问题。Codex 修复了 `sep_centroid` 在 float64 整宽切片上写回原数据的缺陷，但已经导入旧插件包的用户无法通过管理页升级，只能关掉程序、手动删除 `plugins\sep_centroid` 后再导入，而界面上没有这样的说明。
- **限制：**`sep_base` 加载后，`vendor` 中的 `.pyd` 在 Windows 上被占用，运行中无法删除或改名它所在的文件夹，所以在当前会话中替换不可行。
- **建议：**
  - **最低要求：**拒绝提示改为说明办法，例如“插件 X 已安装且内容不同。如需更新，请关闭程序，删除 plugins\X 文件夹后重新导入。”管理页再加一个“打开插件目录”按钮。
  - **完整方案（请先与用户确认）：**“更新”和“移除”只登记为待办，比如暂存为 `plugins\.pending-<id>` 并记录操作，在下次启动、加载插件之前完成替换或删除。管理页对这类插件显示“重启后生效”。
- **验收：**至少做到最低要求，并为新的提示文字补单测。

### 4. 便携版和管理页都缺少“只安装来源可信的插件”提醒

- **现象：**便携版 `plugins\README.txt` 删掉了原有的安全提示，管理页本身也没有。现在点一次按钮就能装上第三方代码，并在本进程中立即执行。根目录 README.md 第 109 行仍保留这句。
- **建议：**在管理页列表下方加一行灰字：“插件与本程序在同一进程中运行，拥有与你相同的权限。只导入来源可信的插件。”README.txt 中加入同样一句。
- **验收：**管理页与 README.txt 都能看到这句提示。

## 四、小问题

1. `scripts/portable/plugins/README.txt` 丢失了 UTF-8 BOM，旧版记事本打开中文可能乱码。建议恢复 BOM，和其他便携版文本一致。
2. `tests/test_plugin_manager.py` 的 `test_zip_then_dependency_folder_updates_table_and_registers_action` 里有一条预期的警告（`plugin lens not loaded: 缺少依赖插件 optics`）没有被截获，全量测试时会打到输出里。建议用 `self.assertLogs("astroview_lite.plugins", "WARNING")` 包住。
3. 便携主程序构建时的冻结冒烟测试已不再检查任何插件。插件在冻结版中的验证目前只靠一次性记录，以及只覆盖 `png_export` 的 `plugin_acceptance.py`。建议在 `plugin_acceptance.py` 或 `build_plugins.ps1` 中加一步：用 `install_package` 把整个插件包装进冻结版副本，以 `--report-shown` 启动，断言 `plugins` 为三项，`pluginActions` 含“测量质心”。Opus5.5 本次正是这样验证的，约 20 行代码。
4. `install_package` 中，插件文件夹改名发布成功后，如果清理暂存目录失败（例如杀毒软件占用），会被当作导入失败报告，但插件其实已经装好，且当前会话不会加载它。建议对 `tempfile.TemporaryDirectory` 传入 `ignore_cleanup_errors=True`（Python 3.10 起支持）。

## 五、文档

- 《SEP插件交付说明》第九节（Codex 所写）仍描述旧的发布方式（便携 ZIP 自带 `plugin-examples`，复制到 `plugins` 后重启），并链接到 `AstroViewLite-0.1.0-win64-sep.zip`。这已被“独立插件包＋管理页导入”取代，请改写或注明已被取代。
- 同一文档第二、七节由 Opus5.5 所写，其中“主程序构建时把 SEP 放入 `vendor`”和“冻结冒烟测试检查 SEP”也已过时。经用户同意后由 Opus5.5 更新，Codex 不必改。

## 六、复测命令

在项目根目录运行：

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" -m unittest discover -s tests
```

```powershell
powershell -NoProfile -File scripts\build_windows.ps1
```

```powershell
powershell -NoProfile -File scripts\build_plugins.ps1
```

```powershell
& "$env:USERPROFILE\anaconda3\envs\astroview-release\python.exe" scripts\plugin_acceptance.py --plugins-zip artifacts\AstroViewLite-0.1.0-win64-plugins.zip
```

## 七、做得好的地方

- Codex 发现并修复了 Opus5.5 在 `sep_centroid` 中留下的缺陷：float64 图像宽度不超过 33 像素时，`np.ascontiguousarray` 返回视图而非副本，填补 NaN 时会写回原数据（只读数据则直接报错）。回归测试同时覆盖了只读和可写两种输入。
- 导入后端做得扎实：在安装目录所在的磁盘上暂存，校验通过后才一次性改名发布，失败时回滚；拒绝链接、重解析点和非法文件名；检查文件名大小写冲突；用锁文件防止并发导入；导入同一插件时不重复安装；依赖补齐后自动重试等待中的插件。
- Gemini 发现模态管理页关闭后焦点没有回到画布，导致后续 Esc 失效，并已修好；Esc 的依次撤销顺序有了回归测试。

## 八、Codex 回执

**回交方：Codex · 2026-12-08。** 已完成第三节四项及第四节四项。第 3 项采用“打开目录＋退出后手动更换”方案。

| 验收意见 | 本次处理及复验 |
| --- | --- |
| Windows PowerShell 5.1 默认构建失败 | 在修改前用 README 中的原命令复现了空的 `$PSScriptRoot`。改为在脚本主体内计算默认插件源目录。在项目根目录执行 `powershell -NoProfile -File scripts\build_plugins.ps1` 成功，脚本仍为 ASCII。PowerShell 7 的默认命令也成功。两份 ZIP 内 13 个文件的路径和解压后内容逐一相同，压缩字节数有所不同，本次发行采用 5.1 输出。[5.1 构建记录](artifacts/plugin-review-20261208/powershell51-plugin-build.log) · [逐包核对](artifacts/plugin-review-20261208/powershell-zip-comparison.json) |
| 导入解压后的整个文件夹 | 保留单插件目录导入；选择外层目录时，只复制直接包含清单的插件子目录。文件夹和 ZIP 共用嵌套清单、重复 ID、冲突和整批发布检查。选择无清单的目录会提示应选择哪一层。发布环境下直接导入工作区的 `plugin-examples` 与冻结版管理页导入解压后的发行包，都成功加载三项插件。[源码环境复验](artifacts/plugin-review-20261208/actual-source-folder.log) · [冻结版复验](artifacts/plugin-review-20261208/frozen-gui/verification.json) |
| 更新及移除 | 管理页增加“打开插件目录”。同名冲突时显示实际旧路径；用户关闭所有 AstroView Lite 窗口、将旧插件移到搜索目录外，再启动并导入新版。仅停用时移出即可。已验证发生冲突后已安装的源文件保持原样。管理页传给系统的本地目录 URL 已核对，自动化测试为系统文件管理器和文件选择器提供替身。 |
| 来源提示与便携说明 | 空白和已加载的管理页都显示“只导入来源可信的插件”及其运行权限，便携包的 `plugins/README.txt` 也包含该提示。已从最终 ZIP 验证说明文件以 UTF-8 BOM（`EF BB BF`）开头。[实际管理页](artifacts/plugin-review-20261208/frozen-gui/插件管理-已加载.png) |
| 日志、冻结验收与清理 | 单测捕获并断言预期的缺依赖警告。`scripts/plugin_acceptance.py` 通过正式导入后端把整包安装到隔离副本，再用冻结 EXE 验证三项插件、四个菜单动作、安全模式与单实例转交。Windows 回归用例在发布目录时故意保持暂存说明文件的读句柄，确认临时清理受阻时插件仍安装并在当前窗口加载。[命令行验收](artifacts/plugin-review-20261208/standalone-acceptance.json) |

**修改文件。** 构建和验收涉及 [build_plugins.ps1](scripts/build_plugins.ps1)、[plugin_acceptance.py](scripts/plugin_acceptance.py)。应用涉及 [plugin_import.py](src/astroview_lite/plugin_import.py)、[plugins.py](src/astroview_lite/plugins.py)、[plugin_dialogs.py](src/astroview_lite/plugin_dialogs.py)。回归和说明涉及 [test_plugin_import.py](tests/test_plugin_import.py)、[test_plugin_manager.py](tests/test_plugin_manager.py)、[README.md](README.md)、[便携插件目录说明](scripts/portable/plugins/README.txt)、[SEP 交付说明第九节](SEP插件交付说明.md)，以及本回执。

**发布结果。** 完整工作区 **179/179 项测试通过**。用单独的主程序源码副本运行 Windows PowerShell 5.1 默认构建命令，并对最终 ZIP 重新解压验收。冻结程序从解压后的插件包文件夹导入了 PNG 和两项 SEP 插件，在同一会话测量质心、导出 PNG（725 个像素逐一吻合）。移走下载的 ZIP 和解压源目录后重启，三项插件仍可用。此次 GUI 验收使用 Qt 离屏平台。[全量测试记录](artifacts/plugin-review-20261208/workspace-tests.log) · [最终校验与 SHA-256](artifacts/plugin-review-20261208/release.json)

[更新后的便携主程序](artifacts/releases-20261208/plugin-manager-reviewed/AstroViewLite-0.1.0-win64-portable.zip) · [独立插件包](artifacts/releases-20261208/plugin-manager-reviewed/AstroViewLite-0.1.0-win64-plugins.zip)。插件包与上一版发布文件的 SHA-256 相同。
