"""SEP base plugin: offers the SEP library to other plugins and does nothing else.

SEP (Source Extraction and Photometry, https://github.com/sep-developers/sep)
is SExtractor's core as a library. It is a compiled module, so it is not part
of the viewer: the portable build ships it here, in ``vendor``, as
``sep.cp312-win_amd64.pyd`` (CPython 3.12, 64-bit Windows, NumPy 2). From a
source checkout the ``sep`` package installed in the environment is used.

Plugins that use SEP list ``"sep_base"`` in the ``requires`` of their
``plugin.json`` and call ``context.service("sep")``, which returns the
``sep`` module. They load only after this plugin loaded; when SEP cannot be
loaded they are not loaded either, and the viewer itself is not affected.

SEP is licensed under the LGPL v3 or later; see ``licenses``.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
import sys

VENDOR = Path(__file__).resolve().parent / "vendor"
SERVICE = "sep"


def load_sep():
    """The ``sep`` module: the one already imported, the one in ``vendor``, or the installed one."""
    module = sys.modules.get("sep")
    if module is not None:
        return module
    for suffix in importlib.machinery.EXTENSION_SUFFIXES:  # ".cp312-win_amd64.pyd", ".pyd" on Windows
        path = VENDOR / f"sep{suffix}"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("sep", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules["sep"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop("sep", None)
                raise
            return module
    wanted = f"sep{importlib.machinery.EXTENSION_SUFFIXES[0]}"
    others = sorted(p.name for p in VENDOR.glob("sep*")) if VENDOR.is_dir() else []
    if others:
        raise ImportError(f"vendor 中的 SEP（{', '.join(others)}）与本程序的 Python 不匹配，需要 {wanted}")
    try:
        import sep
    except ImportError as exc:
        raise ImportError(f"找不到 SEP：请把 {wanted} 放入 {VENDOR}，或在源码环境中安装 sep") from exc
    return sep


def register(context):
    sep = load_sep()
    context.provide(SERVICE, sep)
