"""Full-resolution PNG, EPS and FITS export with optional, frozen canvas layers."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import zlib

import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QImageWriter, QPainter
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPushButton,
    QMessageBox, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from astroview_lite.plugin_api import APP_NAME, APP_VERSION, DisplaySnapshot, PluginContext

FILTERS = {"png": "PNG 图像 (*.png)", "eps": "EPS 图像 (*.eps)", "fits": "FITS 图像 (*.fits *.fit *.fts)"}
LAST_FOLDER = "lastFolder"
_FITS_SUFFIXES = (".fits.gz", ".fit.gz", ".fts.gz", ".fits", ".fit", ".fts", ".fz")


def suggested_name(snapshot: DisplaySnapshot, fmt="png") -> str:
    name = snapshot.path.name
    stem = next((name[: -len(s)] for s in _FITS_SUFFIXES if name.lower().endswith(s)), snapshot.path.stem)
    parts = [stem]
    if snapshot.is_fits and snapshot.hdu:
        parts.append(f"hdu{snapshot.hdu}")
    if snapshot.is_fits and snapshot.plane:
        parts.append(f"p{snapshot.plane + 1}")
    return "_".join(parts) + "_display." + fmt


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


def render(image: QImage, layers=(), *, opaque=False) -> QImage:
    """Flatten just the selected drawings. Plain PNG retains grayscale or the original alpha."""
    if not layers and not (opaque and image.hasAlphaChannel()):
        return QImage(image)
    alpha = image.hasAlphaChannel() and not opaque
    result = QImage(image.size(), QImage.Format.Format_ARGB32 if alpha else QImage.Format.Format_RGB32)
    if result.isNull():
        raise MemoryError("内存不足，无法合并图层")
    result.fill(Qt.GlobalColor.transparent if alpha else Qt.GlobalColor.black)
    painter = QPainter(result)
    try:
        painter.drawImage(0, 0, image)
        for layer in layers:
            layer.paint(painter)
    finally:
        painter.end()
    return result


def _rows(image):
    """Return tightly packed gray or RGB rows without copying Qt's alignment bytes."""
    gray = image.format() == QImage.Format.Format_Grayscale8
    source = image if gray else image.convertToFormat(QImage.Format.Format_RGB888)
    if source.isNull():
        raise MemoryError("无法转换图像颜色")
    pixels = np.frombuffer(source.constBits(), np.uint8).reshape(source.height(), source.bytesPerLine())
    # Return the owner with the view. A converted QImage otherwise dies on return.
    return source, pixels[:, :source.width() * (1 if gray else 3)]


def _write_eps(stream, image):
    """Level 3 EPS, one image pixel per PostScript point. Stream the Flate-compressed raster."""
    w, h = image.width(), image.height()
    owner, rows = _rows(image)
    gray = owner.format() == QImage.Format.Format_Grayscale8
    space = "/DeviceGray" if gray else "/DeviceRGB"
    decode = "0 1" if gray else "0 1 0 1 0 1"
    stream.write(f"""%!PS-Adobe-3.0 EPSF-3.0
%%BoundingBox: 0 0 {w} {h}
%%Creator: AstroView Lite {APP_VERSION}
%%LanguageLevel: 3
%%DocumentData: Clean7Bit
%%Pages: 1
%%EndComments
%%Page: 1 1
gsave
{w} {h} scale
{space} setcolorspace
<< /ImageType 1 /Width {w} /Height {h} /BitsPerComponent 8
   /Decode [{decode}] /ImageMatrix [{w} 0 0 -{h} 0 {h}]
   /DataSource currentfile /ASCIIHexDecode filter /FlateDecode filter
>> image
""".encode("ascii"))

    def block(chunk):
        if chunk:
            encoded = chunk.hex().encode("ascii")
            stream.write(b"\n".join(encoded[i:i+128] for i in range(0, len(encoded), 128)) + b"\n")

    compressor = zlib.compressobj()
    for i in range(0, h, 32):
        block(compressor.compress(rows[i:i + 32].tobytes()))
    block(compressor.flush())
    stream.write(b">\ngrestore\nshowpage\n%%EOF\n")


def _header(snapshot, frame):
    """Preserve observing metadata and only the two image axes, never stale scaling or checksums."""
    from astropy.io import fits
    header = fits.Header()
    if snapshot.is_fits and frame is not None:
        cards = fits.Header.fromstring(getattr(frame, "header", ""), sep="\n")
        primary = fits.Header.fromstring(getattr(frame, "primary_header", ""), sep="\n")
        for key in ("OBJECT", "OBSERVER", "TELESCOP", "INSTRUME", "FILTER", "OBSERVAT", "ORIGIN",
                    "DATE-OBS", "TIME-OBS", "DATE-MOD", "DATE-BEG", "DATE-AVG", "DATE-END", "TIMESYS",
                    "TIME-BEG", "TIME-AVG", "TIME-END", "UT", "UTSTART", "UTEND", "JD", "JD-OBS",
                    "XPIXSZ", "YPIXSZ", "FOCALLEN", "MJD-OBS", "MJD-BEG", "MJD-AVG", "MJD-END", "EXPTIME", "EXPOSURE", "AIRMASS",
                    "LONGITUD", "LATITUDE", "ALTITUDE", "AZIMUTH", "ELEVATIO", "ANGRESX", "ANGRESY"):
            for source in (cards, primary):
                if source.get(key) is not None and str(source[key]).strip():
                    header.append(source.cards[key])
                    break
        if frame.wcs is not None:
            header.update(frame.wcs.to_header(relax=True))
    if snapshot.is_fits:
        header["AVHDU"] = (snapshot.hdu, "Source HDU, zero-based")
        header["AVPLANE"] = (snapshot.plane + 1, "Source plane, one-based")
    header["CREATOR"] = f"{APP_NAME} {APP_VERSION}"
    header.add_history("Source: " + snapshot.path.name.encode("ascii", "backslashreplace").decode("ascii"))
    return header


def _write_fits(stream, snapshot, frame, image, layers, preserve):
    from astropy.io import fits
    header = _header(snapshot, frame)
    display = header.copy()
    display["AVTYPE"] = ("DISPLAY", "Rendered 8-bit image, not photometric data")
    display["AVNLAYER"] = (len(layers), "Number of drawings composited into the image")
    display.add_history(describe(snapshot))
    if layers:
        display.add_history("Drawings: " + ", ".join(layer.kind for layer in layers))
    owner, rows = _rows(image)
    # Screen top becomes the last FITS row. RGB is a cube in R, G, B plane order.
    pixels = rows[::-1]
    if owner.format() != QImage.Format.Format_Grayscale8:
        pixels = pixels.reshape(image.height(), image.width(), 3).transpose(2, 0, 1)
        display["CTYPE3"] = "RGB"
        display["COLORORD"] = "RGB"
    pixels = np.ascontiguousarray(pixels)
    if preserve:
        if frame is None or not frame.is_fits or frame.data is None:
            raise ValueError("没有可保留的 FITS 原始像素")
        header["AVTYPE"] = ("SCIENCE", "Unrendered values of the selected image plane")
        if frame.unit:
            header["BUNIT"] = frame.unit
        # FITS writers can byte-swap their input in place. Never lend them the viewer's buffer.
        hdus = [fits.PrimaryHDU(frame.data.copy(), header), fits.ImageHDU(pixels, display, name="DISPLAY")]
    else:
        hdus = [fits.PrimaryHDU(pixels, display)]
    fits.HDUList(hdus).writeto(stream, checksum=True)


def export_snapshot(snapshot: DisplaySnapshot, path: Path, *, fmt=None, layers=(), frame=None, preserve=False) -> Path:
    """Write a complete sibling temporary file before publishing it at the chosen path."""
    path = Path(path)
    suffix = path.suffix.lower().lstrip(".")
    explicit = "fits" if suffix in ("fit", "fts") else suffix
    fmt = fmt or (explicit if explicit in FILTERS else "png")
    if fmt not in FILTERS:
        raise ValueError("不支持的导出格式")
    if not suffix:
        path = path.with_name(path.name + "." + fmt)
    elif explicit != fmt:
        raise ValueError(f"请选择 .{fmt} 扩展名")
    if path.resolve() == snapshot.path.resolve() or (
            path.exists() and snapshot.path.exists() and path.samefile(snapshot.path)):
        raise ValueError("不能覆盖正在查看的源文件")
    if frame is not None and (frame.path, frame.hdu, frame.plane, frame.width, frame.height) != (
            snapshot.path, snapshot.hdu, snapshot.plane, snapshot.image.width(), snapshot.image.height()):
        raise ValueError("图像与所选帧不一致，请重新导出")
    image = render(snapshot.image, layers, opaque=fmt != "png")
    with NamedTemporaryFile(dir=path.parent, prefix=".astroview-", suffix=".tmp", delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        if fmt == "png":
            image.setText("Software", f"{APP_NAME} {APP_VERSION}")
            image.setText("Source", snapshot.path.name)
            image.setText("Comment", describe(snapshot))
            writer = QImageWriter(str(temporary), b"png")
            try:
                if not writer.write(image):
                    raise OSError(f"无法写入 PNG · {writer.errorString()}")
            finally:
                del writer  # close the Windows handle before replacement or cleanup
        else:
            with temporary.open("wb") as stream:
                if fmt == "eps":
                    _write_eps(stream, image)
                else:
                    _write_fits(stream, snapshot, frame, image, layers, preserve)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


@dataclass(frozen=True)
class Options:
    fmt: str = "png"
    layers: tuple = ()
    preserve: bool = False


class Preview(QWidget):
    """Downsample only the preview background. Paint drawings at the same scale as the image."""
    def __init__(self, image):
        super().__init__()
        self.setMinimumSize(275, 225)
        self.width_px, self.height_px = image.width(), image.height()
        self.base = image
        if max(self.width_px, self.height_px) > 1200:
            self.base = image.scaled(1200, 1200, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
        self.layers = ()

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            p.fillRect(self.rect(), QColor("#202329"))
            scale = min(self.width() / self.width_px, self.height() / self.height_px)
            p.translate((self.width() - scale * self.width_px) / 2,
                        (self.height() - scale * self.height_px) / 2)
            p.scale(scale, scale)
            bounds = QRectF(0, 0, self.width_px, self.height_px)
            p.setClipRect(bounds)
            p.fillRect(bounds, Qt.GlobalColor.black)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 1)
            p.drawImage(bounds, self.base)
            for layer in self.layers:
                layer.paint(p)
        finally:
            p.end()


class ExportDialog(QDialog):
    def __init__(self, parent, snapshot, layers):
        super().__init__(parent)
        self.setWindowTitle("导出显示图像")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(830, 485)
        self.is_fits = snapshot.is_fits
        self.gray = snapshot.image.format() == QImage.Format.Format_Grayscale8
        layout = QVBoxLayout(self)
        body = QHBoxLayout()
        body.setSpacing(16)
        layout.addLayout(body, 1)
        left = QVBoxLayout()
        body.addLayout(left, 3)
        image = snapshot.image
        left.addWidget(QLabel(f"全图预览    {image.width()} × {image.height()} px"))
        self.preview = Preview(image)
        left.addWidget(self.preview, 1)
        source = QLabel(snapshot.path.name)
        source.setTextFormat(Qt.TextFormat.PlainText)
        source.setWordWrap(True)
        source.setToolTip(str(snapshot.path))
        left.addWidget(source)

        right = QVBoxLayout()
        body.addLayout(right, 2)
        row = QHBoxLayout()
        row.addWidget(QLabel("文件格式"))
        self.format_box = QComboBox()
        for fmt, label in FILTERS.items():
            self.format_box.addItem(label, fmt)
        row.addWidget(self.format_box, 1)
        right.addLayout(row)
        self.keep = QCheckBox("在主 HDU 保留当前平面的原始像素")
        self.keep.setChecked(snapshot.is_fits)
        right.addWidget(self.keep)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setMinimumWidth(275)
        right.addWidget(self.hint)
        right.addSpacing(6)
        self.count = QLabel()
        right.addWidget(self.count)
        self.tree = QTreeWidget(self)
        self.tree.setVisible(bool(layers))
        # In the viewer's dark palette the default unchecked boxes blend into the tree.
        self.tree.setStyleSheet("QTreeWidget::indicator:unchecked {"
                                "border: 1px solid #858994; border-radius: 2px; background: palette(base); }")
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(16)
        self.items = []
        if layers:
            groups = {}
            for layer in layers:
                if layer.group not in groups:
                    group = QTreeWidgetItem(self.tree, [layer.group])
                    group.setFlags(group.flags() | Qt.ItemFlag.ItemIsAutoTristate)
                    group.setCheckState(0, Qt.CheckState.Unchecked)
                    groups[layer.group] = group
                item = QTreeWidgetItem(groups[layer.group], [layer.label])
                item.setToolTip(0, layer.label)
                item.setCheckState(0, Qt.CheckState.Unchecked)
                self.items.append((item, layer))
            self.tree.expandAll()
            right.addWidget(self.tree, 1)
            controls = QHBoxLayout()
            for text, mode in [("全选", "all"), ("仅标注", "marks"), ("全不选", "none")]:
                button = QPushButton(text)
                button.setAutoDefault(False)
                button.clicked.connect(lambda _, m=mode: self.select(m))
                controls.addWidget(button)
            right.addLayout(controls)
            self.tree.itemChanged.connect(self.refresh)
        else:
            message = "当前图像没有可选元素" if layers is not None else "勾选图上元素需要主程序 0.3.8 或更新版本"
            no_layers = QLabel(message)
            no_layers.setWordWrap(True)
            right.addWidget(no_layers)
            right.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("另存为…")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.format_box.currentIndexChanged.connect(self.refresh)
        self.keep.toggled.connect(self.refresh)
        self.refresh()

    def select(self, mode):
        self.tree.blockSignals(True)
        try:
            for item, layer in self.items:
                mark = layer.kind in {"text", "line", "circle", "cross", "marker"}
                enabled = mode == "all" or (mode == "marks" and mark)
                item.setCheckState(0, Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
        finally:
            self.tree.blockSignals(False)
        self.refresh()

    def options(self):
        fmt = self.format_box.currentData()
        selected = tuple(layer for item, layer in self.items if item.checkState(0) == Qt.CheckState.Checked)
        return Options(fmt, selected, fmt == "fits" and self.keep.isChecked())

    def refresh(self):
        opts = self.options()
        self.keep.setVisible(opts.fmt == "fits" and self.is_fits)
        if opts.fmt == "png":
            hint = "按当前拉伸与反色导出，保留透明度。"
        elif opts.fmt == "eps":
            hint = "全分辨率位图嵌入 EPS，透明区域使用黑底。"
        else:
            where = "8 位显示图与所选元素写入 DISPLAY 扩展。" if opts.preserve else "仅保存 8 位显示图与所选元素。"
            color = "灰度单平面。" if self.gray and not opts.layers else "彩色按 R、G、B 三个平面保存。"
            hint = where + color + ("" if self.is_fits else "透明区域使用黑底。")
        self.hint.setText(hint)
        self.count.setText(f"随图导出的元素    {len(opts.layers)} / {len(self.items)}")
        self.preview.layers = opts.layers
        self.preview.update()


def choose_options(parent, snapshot, layers):
    dialog = ExportDialog(parent, snapshot, layers)
    try:
        return dialog.options() if dialog.exec() else None
    finally:
        dialog.deleteLater()


def register(context: PluginContext) -> None:
    def export() -> None:
        # Capture everything before either modal event loop can advance the viewer.
        snapshot = context.snapshot()
        if snapshot is None:
            context.toast("没有可导出的图像")
            return
        frame = context.frame()
        layers = context.export_layers() if hasattr(context, "export_layers") else None
        parent = context.dialog_parent()
        opts = choose_options(parent, snapshot, layers)
        if opts is None:
            return
        folder = Path(str(context.setting(LAST_FOLDER, "") or snapshot.path.parent))
        name = suggested_name(snapshot, opts.fmt)
        chosen = context.ask_save_path("导出显示图像", folder / name, FILTERS[opts.fmt])
        if chosen is None:
            return
        if not chosen.suffix:
            chosen = chosen.with_name(chosen.name + "." + opts.fmt)
            if chosen.exists() and QMessageBox.question(
                    parent, "确认替换", f"文件 {chosen.name} 已存在，是否替换？") != QMessageBox.StandardButton.Yes:
                return
        try:
            saved = export_snapshot(snapshot, chosen, fmt=opts.fmt, layers=opts.layers,
                                    frame=frame, preserve=opts.preserve)
        except (OSError, ValueError, MemoryError) as exc:
            context.toast(f"导出失败 · {exc}")
            return
        context.set_setting(LAST_FOLDER, str(saved.parent))
        context.toast(f"已导出 {saved.name}（{snapshot.image.width()} × {snapshot.image.height()}）")

    context.add_action("导出显示图像…", export, shortcut="Ctrl+E",
                       tip="选择标注与面板，导出全分辨率 PNG、EPS 或 FITS", needs_image=True)
