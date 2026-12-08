"""Example plugin: save the displayed image as a full-resolution PNG.

Uses only the experimental plugin API (``astroview_lite.plugin_api``) and Qt.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QIODevice, QSaveFile
from PySide6.QtGui import QImageWriter

from astroview_lite.plugin_api import APP_NAME, APP_VERSION, DisplaySnapshot, PluginContext

FILE_FILTER = "PNG 图像 (*.png)"
LAST_FOLDER = "lastFolder"
_FITS_SUFFIXES = (".fits.gz", ".fit.gz", ".fts.gz", ".fits", ".fit", ".fts", ".fz")


def suggested_name(snapshot: DisplaySnapshot) -> str:
    name = snapshot.path.name
    stem = next((name[: -len(s)] for s in _FITS_SUFFIXES if name.lower().endswith(s)), snapshot.path.stem)
    parts = [stem]
    if snapshot.is_fits and snapshot.hdu:
        parts.append(f"hdu{snapshot.hdu}")
    if snapshot.is_fits and snapshot.plane:
        parts.append(f"p{snapshot.plane + 1}")
    return "_".join(parts) + "_display.png"


def describe(snapshot: DisplaySnapshot) -> str:
    """How the pixels were produced, stored in the PNG as text (ASCII)."""
    if not snapshot.is_fits:
        return "ordinary image as displayed"
    items = [f"hdu={snapshot.hdu}", f"plane={snapshot.plane + 1}", f"stretch={snapshot.stretch}"]
    if snapshot.limits is not None:
        low, high = snapshot.limits
        items.append(f"limits={low:.10g},{high:.10g}" + (" (locked)" if snapshot.locked else
                                                         f" ({snapshot.interval})"))
    items += [f"invert={'yes' if snapshot.invert else 'no'}",
              f"contrast={snapshot.contrast:.4g}", f"bias={snapshot.bias:.4g}",
              "orientation=FITS row 1 at bottom"]
    return "; ".join(items)


def export_snapshot(snapshot: DisplaySnapshot, path: Path) -> Path:
    """Write ``snapshot`` to ``path`` (.png added if missing); the file is replaced atomically."""
    path = Path(path)
    if path.suffix.lower() != ".png":
        path = path.with_name(path.name + ".png")
    try:
        same = path.resolve() == snapshot.path.resolve()
    except OSError:
        same = False
    if same:
        raise ValueError("不能覆盖正在查看的源文件")
    image = snapshot.image.copy()
    image.setText("Software", f"{APP_NAME} {APP_VERSION}")
    image.setText("Source", snapshot.path.name)
    image.setText("Comment", describe(snapshot))
    target = QSaveFile(str(path))
    if not target.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"无法写入 {path}：{target.errorString()}")
    writer = QImageWriter(target, b"png")
    if not writer.write(image):
        target.cancelWriting()
        raise OSError(f"无法写入 PNG：{writer.errorString()}")
    if not target.commit():
        raise OSError(f"无法保存 {path}：{target.errorString()}")
    return path


def register(context: PluginContext) -> None:
    def export() -> None:
        # Take the snapshot first: what is visible now, even if another image
        # arrives while the dialog is open.
        snapshot = context.snapshot()
        if snapshot is None:
            context.toast("没有可导出的图像")
            return
        folder = Path(str(context.setting(LAST_FOLDER, "") or snapshot.path.parent))
        chosen = context.ask_save_path("导出显示图像", folder / suggested_name(snapshot), FILE_FILTER)
        if chosen is None:
            return
        saved = export_snapshot(snapshot, chosen)
        context.set_setting(LAST_FOLDER, str(saved.parent))
        context.toast(f"已导出 {saved.name}（{snapshot.image.width()} × {snapshot.image.height()}）")

    context.add_action("导出显示图像…", export, shortcut="Ctrl+E",
                       tip="按当前显示效果导出全分辨率 PNG", needs_image=True)
