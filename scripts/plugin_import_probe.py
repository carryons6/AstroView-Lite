"""Private acceptance plugin. Drive the frozen viewer's real plugin manager."""
import json
import os
from pathlib import Path
import time
import traceback
import zipfile

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog


def register(context):
    window = context.dialog_parent()
    app = QApplication.instance()
    portable = os.environ["ASTROVIEW_PROBE_PORTABLE"]
    bundle = os.environ["ASTROVIEW_PROBE_BUNDLE"]
    report = Path(os.environ["ASTROVIEW_PROBE_REPORT"])
    result = {}

    def exercise():
        dialog = app.activeModalWidget()
        choose = QFileDialog.getOpenFileName
        open_member = zipfile.ZipFile.open
        choices = iter((portable, bundle))
        opened = []

        def record(archive, member, *args, **kwargs):
            opened.append(member.file_size)
            return open_member(archive, member, *args, **kwargs)

        try:
            QFileDialog.getOpenFileName = staticmethod(lambda *_a, **_kw: (next(choices), ""))
            before = set(dialog.host.loaded())
            zipfile.ZipFile.open = record
            start = time.perf_counter()
            dialog.import_zip.click()
            result.update(seconds=time.perf_counter() - start, membersOpened=len(opened),
                          uncompressedBytes=sum(opened), notice=dialog.notice.text(),
                          pluginsUnchanged=set(dialog.host.loaded()) == before,
                          canRetry=dialog.isVisible() and dialog.import_zip.isEnabled())
            zipfile.ZipFile.open = open_member
            dialog.import_zip.click()
            result["loaded"] = sorted(set(dialog.host.loaded()) - before)
        except Exception:
            result["error"] = traceback.format_exc()
        finally:
            zipfile.ZipFile.open = open_member
            QFileDialog.getOpenFileName = staticmethod(choose)
            if dialog is not None:
                dialog.close()

    def start():
        QTimer.singleShot(0, exercise)
        window.act_plugins.trigger()
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        app.quit()

    QTimer.singleShot(0, start)
