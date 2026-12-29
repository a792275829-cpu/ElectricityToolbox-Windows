"""Thin native workbook adapters; no mutation is retried through Python."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import subprocess
import threading
import warnings

from toolbox_native_domain import backend_mode, invoke
from toolbox_native_excel import native_binary

_DEFAULT_INVOKE = invoke
_TRANSACTION_CACHE: dict[tuple[str, int, int], dict] = {}
_TRANSACTION_CACHE_LOCK = threading.Lock()


def _numbers(changes):
    return {reference: format(float(value), '.15g') for reference, value in changes.items()}


def sheet_paths(path):
    result = invoke('workbook', 'sheet_paths', {'path': str(path)})
    return None if result is None else {item['name']: item['path'] for item in result['sheets']}


def inspect(path, *, columns, selected_sheets, requests=None, capture_cache=True):
    return invoke('workbook', 'inspect', {'path': str(path), 'columns': list(columns),
        'selected_sheets': list(selected_sheets), 'requests': None if requests is None else
        {name: [list(position) for position in values] for name, values in requests.items()},
        'capture_cache': capture_cache})


def read_snapshots(path, sheet_rows, *, data_only=False, max_col=None):
    payload = {
        'path': str(path),
        'sheets': {name: [int(r) for r in rows] for name, rows in sheet_rows.items()},
    }
    if data_only:
        payload['data_only'] = True
    if max_col is not None:
        payload['max_col'] = int(max_col)
    return invoke('workbook', 'read_snapshots', payload)


def scan_spot(path, sheets):
    return invoke('workbook', 'scan_spot', {
        'path': str(path),
        'sheets': list(sheets),
    })


def scan_transaction(path, sheet):
    return invoke('workbook', 'scan_transaction', {
        'path': str(path),
        'sheet': str(sheet),
    })


def resolve_formats(response):
    from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_timedelta_format
    from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900
    epoch = CALENDAR_MAC_1904 if response.get('epoch1904') else CALENDAR_WINDOWS_1900
    custom = response.get('custom_formats') or {}
    formats = [
        custom.get(str(fid), BUILTIN_FORMATS.get(fid, 'General'))
        for fid in (response.get('format_ids') or [0])
    ]
    date_flags = [is_date_format(fmt) for fmt in formats]
    td_flags = [is_timedelta_format(fmt) for fmt in formats]
    return epoch, formats, date_flags, td_flags


def decode_cell(value, kind, style, *, epoch, formats, date_flags, td_flags):
    from openpyxl.utils.datetime import from_excel, from_ISO8601
    if isinstance(value, dict) and 'number_text' in value:
        value = int(value['number_text']) if value['integer'] else float(value['number_text'])
    elif value is not None and kind == 'd':
        value = from_ISO8601(value)
    elif (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and kind in ('', 'n')
        and style < len(date_flags)
        and date_flags[style]
    ):
        try:
            value = from_excel(value, epoch, timedelta=td_flags[style])
        except (OverflowError, ValueError):
            value = '#VALUE!'
    fmt = formats[style] if style < len(formats) else 'General'
    return value, fmt


def patch_sparse_xml(data, changes):
    result = invoke('workbook', 'patch_sparse_xml', {'xml': data.decode('utf-8'), 'changes': _numbers(changes)})
    return None if result is None else result['xml'].encode('utf-8')


def append_rows_xml(data, rows):
    """Rows contain source_row, target_row and coordinate->numeric changes."""
    result = invoke('workbook', 'append_rows_xml', {'xml': data.decode('utf-8'),
        'rows': [{**row, 'changes': _numbers(row['changes'])} for row in rows]})
    return None if result is None else result['xml'].encode('utf-8')


def recalculate_xml(data):
    result = invoke('workbook', 'recalculate_xml', {'xml': data.decode('utf-8')})
    return None if result is None else result['xml'].encode('utf-8')


def extend_dates_xml(data, dates):
    """dates maps row numbers to Excel serials already using the source epoch."""
    result = invoke('workbook', 'extend_dates_xml', {'xml': data.decode('utf-8'),
        'dates': {str(row): format(float(serial), '.15g') for row, serial in dates.items()}})
    return None if result is None else result['xml'].encode('utf-8')


def patch_spot_rows(data, rows):
    result = invoke('workbook', 'patch_spot_rows', {'xml': data.decode('utf-8'),
        'rows': {str(row): [format(float(value), '.15g') for value in values] for row, values in rows.items()}})
    return None if result is None else result['xml'].encode('utf-8')


def patch_cells_xml(data, typed_changes):
    result = invoke('workbook', 'patch_sparse_xml', {'xml': data.decode('utf-8'), 'changes': typed_changes})
    return None if result is None else result['xml'].encode('utf-8')


def patch_package(original, output, changes, *, recalculate=False, append=None,
                  typed_changes=None, replace_parts=None, spot_rows=None, date_extensions=None,
                  row_heights=None):
    """Patch sparse numeric inputs and/or clone template rows in the native ZIP.

    Selection returns None only before mutation when no native helper exists or
    Python was explicitly selected. Once selected, native errors propagate.
    """
    if not transaction_available():
        return None
    cells = {name: _numbers(values) for name, values in changes.items()}
    for name, values in (typed_changes or {}).items(): cells.setdefault(name, {}).update(values)
    return invoke('workbook', 'patch_package', {'original': str(original), 'output': str(output),
        'changes': cells,
        **({'row_heights': row_heights} if row_heights else {}),
        'replace_parts': {name: value.decode('utf-8') if isinstance(value, bytes) else value for name,value in (replace_parts or {}).items()},
        'spot_rows': {name: {str(row): [format(float(value),'.15g') for value in values] for row,values in rows.items()} for name,rows in (spot_rows or {}).items()},
        'date_extensions': {name: {str(row):format(float(value),'.15g') for row,value in dates.items()} for name,dates in (date_extensions or {}).items()},
        'recalculate': recalculate, 'append': {name: [{**row, 'changes': _numbers(row['changes'])}
            for row in rows] for name, rows in (append or {}).items()}}, side_effects=True)


def verify_package(original, output, changed_parts):
    return invoke('workbook', 'verify_package', {'original': str(original), 'output': str(output),
        'changed_parts': sorted(changed_parts)})


def transaction_available(*, require_row_heights=False):
    mode = backend_mode()
    if mode == 'python':
        return False
    use_cache = invoke is _DEFAULT_INVOKE
    cache_key = None
    if use_cache:
        binary = native_binary()
        if binary is None:
            if mode == 'rust':
                raise RuntimeError("未安装 Rust 业务后端（toolbox-price-xlsx），无法在 rust 模式下执行。")
            return False
        try:
            stat = binary.stat()
            cache_key = (str(binary), stat.st_size, stat.st_mtime_ns)
        except OSError:
            cache_key = None
    capabilities = None
    if cache_key is not None:
        with _TRANSACTION_CACHE_LOCK:
            capabilities = _TRANSACTION_CACHE.get(cache_key)
    if capabilities is None:
        capabilities = invoke('workbook', 'capabilities', {}) or {}
        if cache_key is not None:
            with _TRANSACTION_CACHE_LOCK:
                _TRANSACTION_CACHE[cache_key] = capabilities
    if require_row_heights and capabilities.get('row_heights') is not True:
        if mode == 'rust':
            raise RuntimeError("当前 Rust Excel 后端不支持市场表接续行高，请重新构建或修复安装。")
        return False
    return capabilities.get('transaction') is True


class NativeTransaction:
    """One process owns locks/backups/replacements until verified or rolled back."""
    def __init__(self, prepared, create_backup, *, paths=()):
        self.prepared = tuple(prepared)
        self.create_backup = create_backup
        self.paths = tuple(paths)
        self.process = None
        self.finished = False

    def _request(self, action, **payload):
        process = self.process
        process.stdin.write(json.dumps({'action': action, **payload}, ensure_ascii=False) + '\n')
        process.stdin.flush()
        line = process.stdout.readline()
        if not line:
            process.wait(timeout=10)
            detail = process.stderr.read().strip()
            raise RuntimeError(detail or 'Rust 工作簿事务进程意外退出')
        response = json.loads(line)
        if 'error' in response:
            raise RuntimeError(response['error'])
        return response['result']

    def begin(self):
        binary = native_binary()
        if binary is None:
            raise RuntimeError('未安装 Rust 工作簿事务后端')
        self.process = subprocess.Popen([str(binary), '--workbook-transaction'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return self._request('begin', items=[{'original': str(item.original.absolute()),
            'temporary': str(item.temporary.absolute()), 'fingerprint': list(item.source_fingerprint)}
            for item in self.prepared], create_backup=self.create_backup,
            timestamp=datetime.now().strftime('%Y%m%d-%H%M%S'), paths=[str(Path(path).resolve()) for path in self.paths])

    def install(self, index):
        return self._request('install', index=index)

    def rollback(self):
        result = self._request('rollback')
        self.finished = True
        return result['notes']

    def finalize(self):
        result = self._request('finalize')
        self.finished = True
        self.cleanup_warnings = tuple(result.get('cleanup_warnings', ()))
        for warning in self.cleanup_warnings:
            warnings.warn(warning, RuntimeWarning, stacklevel=2)
        return {prepared.original: None if item['backup'] is None else Path(item['backup'])
                for prepared, item in zip(self.prepared, result['backups'])}

    def close(self):
        if self.process is None:
            return
        process, self.process = self.process, None
        if not process.stdin.closed:
            process.stdin.close()  # EOF is a native rollback, never kill during replace.
        process.stdin = None
        try:
            _, self.close_diagnostics = process.communicate(timeout=30)
        finally:
            process.stdout.close(); process.stderr.close()

    def __enter__(self):
        try:
            self.begin()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if not self.finished:
                try:
                    notes = self.rollback()
                except Exception as rollback_error:
                    if exc is None:
                        raise
                    exc.add_note(f'Rust 回滚协议失败，关闭输入后由原生事务恢复：{rollback_error}')
                    notes = []
                if exc is not None:
                    for note in notes: exc.add_note(note)
                elif notes:
                    raise RuntimeError('\n'.join(notes))
        finally:
            self.close()
