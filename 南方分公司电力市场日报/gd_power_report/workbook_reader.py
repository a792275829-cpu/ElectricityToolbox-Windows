"""Reuse immutable workbook inputs during one report parse or pipeline run."""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import sys

from openpyxl import load_workbook as _load_workbook

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from toolbox_native_excel import backend_mode as _excel_backend_mode, load_value_workbook as _load_value_workbook

_DEFAULT_LOAD_WORKBOOK = _load_workbook
COMPARISON_SHEETS = ("分公司", "新快报", "新", "基础信息", "日报", "日前", "快报*")

_workbooks: ContextVar[dict | None] = ContextVar("report_workbooks", default=None)
_timelines: ContextVar[dict | None] = ContextVar("report_timelines", default=None)


def sheet_timeline_cache():
    """Computed per immutable worksheet, released with the outermost report scope."""
    return _timelines.get()


def _cache_key(path, kwargs):
    source = Path(path).expanduser().resolve()
    state = source.stat()
    return (source, state.st_dev, state.st_ino, state.st_mtime_ns, state.st_size,
            tuple(sorted(kwargs.items())))


def load_workbook(path, **kwargs):
    cache = _workbooks.get()
    if cache is None:
        return _load_workbook(path, **kwargs)
    key = _cache_key(path, kwargs)
    source = key[0]
    if key not in cache:
        cache[key] = _load_workbook(source, **kwargs)
    return cache[key]


def cached_workbook(path, **kwargs):
    """Return an input already loaded by the caller's scope, without loading it.

    Lets a light-weight reader reuse the full styled workbook that CLI
    validation or the pipeline has already opened, instead of opening a second
    handle for the same file. Returns ``None`` outside a reuse scope.
    """
    cache = _workbooks.get()
    if cache is None:
        return None
    return cache.get(_cache_key(path, kwargs))


def reuse_workbook_inputs(function):
    """Nested parsers share their caller's scope; all handles close on exit."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        if _workbooks.get() is not None:
            return function(*args, **kwargs)
        cache = {}
        token = _workbooks.set(cache)
        timelines = _timelines.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _timelines.reset(timelines)
            _workbooks.reset(token)
            for workbook in cache.values():
                workbook.close()
    return wrapped


def load_value_workbook(path, **kwargs):
    """Reuse an already loaded styled input, otherwise read only unit values."""
    cache = _workbooks.get()
    if cache is None:
        return _load_value_workbook(path, selected=("基础信息", "新", "汕头", "海门", "东莞"), **kwargs)
    key = _cache_key(path, kwargs)
    source = key[0]
    if key in cache:
        return cache[key]
    value_key = (*key, "values")
    if value_key not in cache:
        cache[value_key] = _load_value_workbook(source, selected=("基础信息", "新", "汕头", "海门", "东莞"), **kwargs)
    return cache[value_key]


def load_comparison_workbook(path, **kwargs):
    """Read non-styled comparison/date workbooks through Rust value reader when available."""
    if _load_workbook is not _DEFAULT_LOAD_WORKBOOK or _excel_backend_mode() == "python":
        return load_workbook(path, data_only=True, read_only=False, **kwargs)
    cache = _workbooks.get()
    if cache is None:
        return _load_value_workbook(path, data_only=True, read_only=False, selected=COMPARISON_SHEETS, **kwargs)
    styled_key = _cache_key(path, {"data_only": True, "read_only": False, **kwargs})
    source = styled_key[0]
    if styled_key in cache:
        return cache[styled_key]
    value_key = (*styled_key, "comparison_values")
    if value_key not in cache:
        cache[value_key] = _load_value_workbook(
            source, data_only=True, read_only=False, selected=COMPARISON_SHEETS, **kwargs
        )
    return cache[value_key]
