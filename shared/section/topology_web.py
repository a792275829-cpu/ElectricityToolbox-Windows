"""Local HTML topology editor service; all workbook/state rules stay in section_topology."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
import secrets
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

from shared.section import topology as model
from shared.section import basemap as basemap
from shared.common.storage import WORKSPACE_ROOT

WEB = WORKSPACE_ROOT / 'modules/analysis/section_analysis/tools/topology_editor'


def _recovery_dir() -> Path:
    return model.catalog_path().parent / 'recovery'


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, allow_nan=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _load_baseline() -> dict | None:
    path = model.applied_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        model.validate_catalog(data)
        return data
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _catalog_summary_counts(data: dict) -> dict:
    has_base_map = bool(data.get('base_map'))
    nodes = data.get('nodes', [])
    edges = data.get('edges', [])
    marked = sum(1 for n in nodes if n.get('present') and (n.get('map_anchor') if has_base_map else n.get('anchor')))
    reviewed = sum(1 for e in edges if e.get('reviewed'))
    return dict(
        node_count=len(nodes),
        edge_count=len(edges),
        marked_count=marked,
        reviewed_count=reviewed,
        revision=data.get('revision', 0),
    )


class BrowserEditor:
    def __init__(self, *, input_path=None, initial_data=None):
        self.input_path = Path(input_path) if input_path else None
        self.initial_data = deepcopy(initial_data)
        self.applied = Queue()
        self.dirty = False
        self.lock = Lock()
        self.tasks_lock = Lock()
        self.tasks = {}
        self.session_id = uuid4().hex[:16]
        self.token = secrets.token_urlsafe(32)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.editor = self
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.url = f'{self.origin}/#{self.token}'
        self.thread = Thread(target=lambda: self.server.serve_forever(poll_interval=.05), name='topology-html', daemon=True)
        self.thread.start()
        self.closed = False

    def close(self):
        if self.closed:
            return
        self.closed = True
        with self.tasks_lock:
            for task in self.tasks.values():
                task['cancel_event'].set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _recovery_file(self, session_id: str | None = None) -> Path:
        sid = session_id or self.session_id
        if not isinstance(sid, str) or not sid.isalnum():
            raise ValueError('恢复会话标识无效')
        return _recovery_dir() / f'{sid}.json'

    def save_recovery(self, data: dict, context: dict | None = None, *, session_id: str | None = None) -> dict:
        model.validate_catalog(data)
        saved_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        ctx = context if isinstance(context, dict) else {}
        safe_context = {
            k: ctx[k] for k in ('step', 'selected', 'edge', 'view', 'filter', 'voltage_filter', 'review_filter')
            if k in ctx
        }
        payload = dict(
            version=1,
            session_id=session_id or self.session_id,
            saved_at=saved_at,
            source_revision=data['revision'],
            base_map_id=data['base_map']['id'] if data.get('base_map') else None,
            context=safe_context,
            data=data,
        )
        _write_json_atomic(self._recovery_file(session_id), payload)
        return dict(ok=True, saved_at=saved_at, session_id=payload['session_id'])

    def latest_recovery(self, current_data: dict | None = None) -> dict | None:
        folder = _recovery_dir()
        if not folder.exists():
            return None
        candidates = []
        for path in folder.glob('*.json'):
            try:
                raw = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(raw, dict) or not isinstance(raw.get('data'), dict):
                    continue
                model.validate_catalog(raw['data'])
                candidates.append((raw.get('saved_at', ''), path, raw))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, _, latest = candidates[0]
        rec_data = latest['data']
        current = current_data if current_data is not None else model.load_catalog()
        if rec_data == current:
            return None
        rec_counts = _catalog_summary_counts(rec_data)
        cur_counts = _catalog_summary_counts(current)
        return dict(
            session_id=latest.get('session_id'),
            saved_at=latest.get('saved_at'),
            source_revision=latest.get('source_revision', rec_data.get('revision', 0)),
            current_revision=current.get('revision', 0),
            revision_conflict=latest.get('source_revision', rec_data.get('revision', 0)) != current.get('revision', 0),
            base_map_id=latest.get('base_map_id'),
            context=latest.get('context', {}),
            counts=rec_counts,
            current_counts=cur_counts,
        )

    def load_recovery(self, session_id: str | None = None) -> dict:
        if session_id:
            path = self._recovery_file(session_id)
            if not path.exists():
                raise ValueError('未找到指定的恢复副本')
            raw = json.loads(path.read_text(encoding='utf-8'))
        else:
            meta = self.latest_recovery()
            if not meta:
                raise ValueError('当前没有可恢复的草稿副本')
            raw = json.loads(self._recovery_file(meta['session_id']).read_text(encoding='utf-8'))
        model.validate_catalog(raw['data'])
        current = model.load_catalog()
        return dict(
            data=raw['data'],
            context=raw.get('context', {}),
            saved_at=raw.get('saved_at'),
            source_revision=raw.get('source_revision', raw['data'].get('revision', 0)),
            current_revision=current.get('revision', 0),
            revision_conflict=raw.get('source_revision', raw['data'].get('revision', 0)) != current.get('revision', 0),
        )

    def discard_recovery(self, session_id: str | None = None) -> dict:
        folder = _recovery_dir()
        removed = 0
        if session_id:
            path = self._recovery_file(session_id)
            if path.exists():
                path.unlink(missing_ok=True)
                removed = 1
        elif folder.exists():
            for path in folder.glob('*.json'):
                path.unlink(missing_ok=True)
                removed += 1
        return dict(ok=True, removed=removed)

    def start_prelabel_task(self, body: dict) -> dict:
        from shared.section.prelabel import prelabel, validate_prelabel_limit
        from shared.section.vision_review import configured_reviewer

        data = deepcopy(body['data'])
        model.validate_catalog(data)
        if not data.get('base_map'):
            raise ValueError('请先导入底图')
        limit = validate_prelabel_limit(body.get('limit', 30) if 'limit' in body else 30)
        engine = body.get('engine', 'ppocrv6')
        provider = body.get('provider', 'none')
        include_candidates = bool(body.get('include_candidates', False))
        reviewer = configured_reviewer(provider)

        protected = {
            (n['station'], n['voltage']) for n in data['nodes']
            if n.get('map_anchor') or (not include_candidates and n.get('map_candidate'))
        }
        eligible_groups = {
            (n['station'], n['voltage']) for n in data['nodes']
            if n['present'] and n['voltage'] in (500, 220) and (n['station'], n['voltage']) not in protected
        }
        planned_total = len(eligible_groups) if limit is None else min(limit, len(eligible_groups))
        task_id = uuid4().hex[:16]
        cancel_event = Event()
        task = dict(
            task_id=task_id,
            status='running',
            phase='ocr',
            message='正在启动自动初标任务…',
            processed=0,
            total=planned_total,
            total_eligible=len(eligible_groups),
            engine=engine,
            provider=provider,
            base_revision=data['revision'],
            base_map_id=data['base_map']['id'],
            counts=dict(high_confidence=0, review_required=0, conflict=0, unmatched=0),
            cancel_event=cancel_event,
            result=None,
            error=None,
            failed_phase=None,
            created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
        )
        with self.tasks_lock:
            self.tasks[task_id] = task

        def on_progress(info: dict):
            with self.tasks_lock:
                task['phase'] = info.get('phase', task['phase'])
                task['processed'] = info.get('processed', task['processed'])
                task['total'] = info.get('total', task['total'])
                if 'counts' in info:
                    task['counts'] = dict(info['counts'])
                if 'message' in info:
                    task['message'] = info['message']

        def run():
            try:
                output = prelabel(
                    data,
                    limit=limit,
                    engine=engine,
                    reviewer=reviewer,
                    include_candidates=include_candidates,
                    cancel_event=cancel_event,
                    progress_callback=on_progress,
                )
                with self.tasks_lock:
                    task['result'] = output
                    task['counts'] = dict(output['report'].get('counts', task['counts']))
                    task['processed'] = output['report'].get('processed', task['processed'])
                    task['status'] = 'cancelled' if output['report'].get('cancelled') else 'completed'
                    task['phase'] = 'done'
                    task['message'] = '任务已取消，已保留已完成候选' if task['status'] == 'cancelled' else '自动初标已完成'
            except Exception as exc:
                with self.tasks_lock:
                    task['failed_phase'] = task['phase']
                    task['status'] = 'failed'
                    task['error'] = str(exc)
                    task['message'] = f'自动初标失败（{task["failed_phase"]}）：{exc}'

        Thread(target=run, name=f'prelabel-{task_id}', daemon=True).start()
        return dict(
            task_id=task_id,
            status='running',
            total=planned_total,
            total_eligible=len(eligible_groups),
            engine=engine,
            provider=provider,
        )

    def get_prelabel_status(self, task_id: str) -> dict:
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise ValueError('未找到指定的初标任务')
            return dict(
                task_id=task['task_id'],
                status=task['status'],
                phase=task['phase'],
                message=task['message'],
                processed=task['processed'],
                total=task['total'],
                total_eligible=task['total_eligible'],
                counts=dict(task['counts']),
                error=task['error'],
                failed_phase=task['failed_phase'],
                result_ready=task['result'] is not None,
                report=deepcopy(task['result']['report']) if task['result'] is not None else None,
            )

    def cancel_prelabel_task(self, task_id: str) -> dict:
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise ValueError('未找到指定的初标任务')
            task['cancel_event'].set()
            if task['status'] == 'running':
                task['message'] = '正在停止派发新任务，等待当前步骤结束…'
            return dict(task_id=task_id, cancelling=True, status=task['status'])

    def merge_prelabel_task(self, task_id: str, current_data: dict) -> dict:
        model.validate_catalog(current_data)
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise ValueError('未找到指定的初标任务')
            if task['result'] is None:
                raise ValueError('该初标任务尚无可合并结果')
            output = deepcopy(task['result'])
            base_map_id = task['base_map_id']
        if not current_data.get('base_map') or current_data['base_map']['id'] != base_map_id:
            raise ValueError('底图已更换，过期初标任务结果已忽略，不得覆盖当前会话')
        result = deepcopy(current_data)
        produced = {n['id']: n.get('map_candidate') for n in output['data']['nodes'] if n.get('map_candidate')}
        merged = 0
        skipped_modified = 0
        for n in result['nodes']:
            cand = produced.get(n['id'])
            if cand is None:
                continue
            if not n['present'] or n.get('map_anchor') is not None:
                skipped_modified += 1
                continue
            n['map_candidate'] = deepcopy(cand)
            merged += 1
        model.validate_catalog(result)
        return dict(
            data=result,
            merged=merged,
            skipped_modified=skipped_modified,
            report=output['report'],
        )

    def state(self):
        imported_initial = self.initial_data is not None
        data = self.initial_data if imported_initial else model.load_catalog()
        if not data.get('base_map'):
            default = basemap.default_map()
            if default:
                data = deepcopy(data)
                data['base_map'] = default
                data['schematic_generated'] = False
                imported_initial = True
        model.validate_catalog(data)
        if self.input_path:
            imported = model.read_catalog(self.input_path)
            data = model.synchronize(data, imported)
            self.input_path = None
            self.dirty = True
            self.initial_data = None
            return dict(data=data, dirty=True, recovery=None)
        self.initial_data = None
        self.dirty = imported_initial
        recovery = None if imported_initial else self.latest_recovery(data)
        return dict(data=data, dirty=imported_initial, recovery=recovery)

    def action(self, name, body):
        if name == 'status':
            self.dirty = bool(body.get('dirty'))
            return {'ok': True}
        if name == 'recovery/save':
            return self.save_recovery(body['data'], body.get('context'))
        if name == 'recovery/check':
            return dict(recovery=self.latest_recovery(body.get('data')))
        if name == 'recovery/load':
            return self.load_recovery(body.get('session_id'))
        if name == 'recovery/discard':
            return self.discard_recovery(body.get('session_id'))
        if name == 'auto-label/cancel':
            return self.cancel_prelabel_task(body['task_id'])
        if name == 'auto-label/merge':
            return self.merge_prelabel_task(body['task_id'], body['data'])

        data = body['data']
        if name == 'import-backup':
            return dict(data=basemap.import_backup(data))
        if name == 'preflight':
            return model.preflight_check(data, baseline=_load_baseline())
        model.validate_catalog(data)
        if name == 'add-manual-station':
            return model.add_manual_station(
                data,
                name=body.get('name', ''),
                voltage=body.get('voltage'),
                city=body.get('city', ''),
            )
        if name == 'check-connection':
            ignore = tuple(sorted(body['ignore_edge'])) if body.get('ignore_edge') else None
            return model.validate_edge_connection(
                data,
                body['a'],
                body['b'],
                body.get('kind'),
                confirmed_same_station=bool(body.get('confirmed_same_station', False)),
                ignore_edge_key=ignore,
            )
        if name == 'auto-label':
            from shared.section.prelabel import prelabel
            from shared.section.vision_review import configured_reviewer
            limit = body['limit'] if 'limit' in body else 30
            return prelabel(
                data,
                limit=limit,
                engine=body.get('engine', 'ppocrv6'),
                reviewer=configured_reviewer(body.get('provider', 'none')),
                include_candidates=bool(body.get('include_candidates', False)),
            )
        if name == 'auto-label/start':
            return self.start_prelabel_task(body)
        if name == 'batch-confirm-candidates':
            from shared.section.prelabel import batch_confirm_high_confidence
            self.save_recovery(data, {'step': 'map'})
            return batch_confirm_high_confidence(data, group_keys=body.get('groups'))
        if name == 'backup':
            return dict(data=basemap.export_backup(data))
        if name == 'generate':
            return dict(data=model.generate_schematic(data, reset_layout=bool(body.get('reset_layout'))))
        if name == 'sync':
            data = model.synchronize(data, body['imported'])
            model.validate_catalog(data)
            return dict(data=data)
        if name == 'resolve':
            selected = model.resolve_variant(data, body['candidate'], body.get('old'))
            return dict(data=data, selected=selected)
        if name == 'validate':
            return {'ok': True}
        if name in ('save', 'apply'):
            preflight = None
            if name == 'apply':
                preflight = model.preflight_check(data, baseline=_load_baseline())
                if not preflight['can_apply']:
                    first = preflight['blockers'][0]
                    raise ValueError(f'{first["title"]}：{first["detail"]}')
                nodes, edges = model.analysis_selection(data)
            saved = model.save_catalog(data)
            self.dirty = False
            self.discard_recovery(self.session_id)
            result = dict(data=saved)
            if name == 'apply':
                model.save_catalog(saved, model.applied_path(), check_revision=False)
                self.applied.put(model.applied_path())
                result.update(
                    nodes=len(nodes),
                    edges=len(edges),
                    calculable_edges=preflight['info']['calculable_edges'],
                    skipped_edges=preflight['info']['skipped_edges'],
                    preflight=preflight,
                )
            return result
        raise ValueError('未知编辑操作')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # Do not log session tokens, filenames or workbook contents.

    @property
    def editor(self):
        return self.server.editor

    def respond(self, status, data, mime='application/json; charset=utf-8'):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorize(self, *, writing=False):
        if self.headers.get('Host') != self.editor.origin.removeprefix('http://'):
            raise PermissionError('请求地址无效')
        if not secrets.compare_digest(self.headers.get('X-Editor-Token', ''), self.editor.token):
            raise PermissionError('编辑会话已失效，请从工具箱重新打开')
        origin = self.headers.get('Origin')
        if (writing and origin != self.editor.origin) or (origin and origin != self.editor.origin):
            raise PermissionError('请求来源无效')

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        assets = {'/': ('index.html', 'text/html; charset=utf-8'),
                  '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                  '/style.css': ('style.css', 'text/css; charset=utf-8'),
                  '/editor_theme.css': ('../editor_theme.css', 'text/css; charset=utf-8'),
                  '/editor_dialog.js': ('../editor_dialog.js', 'text/javascript; charset=utf-8')}
        if path in assets:
            name, mime = assets[path]
            self.respond(200, (WEB / name).read_bytes(), mime)
            return
        try:
            self.authorize()
            if path.startswith('/api/base-map/'):
                raw = basemap.asset_path(path.removeprefix('/api/base-map/')).read_bytes()
                self.respond(200, raw, basemap.media_type(path.removeprefix('/api/base-map/')))
                return
            if path == '/api/auto-label/status':
                params = parse_qs(parsed.query)
                task_id = (params.get('task_id') or [''])[0]
                self.respond(200, self.editor.get_prelabel_status(task_id))
                return
            if path != '/api/state':
                self.respond(404, {'error': '页面不存在'})
                return
            with self.editor.lock:
                self.respond(200, self.editor.state())
        except PermissionError as exc:
            self.respond(403, {'error': str(exc)})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.respond(400, {'error': str(exc)})

    def do_POST(self):
        try:
            self.authorize(writing=True)
        except PermissionError as exc:
            self.respond(403, {'error': str(exc)})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            path = urlparse(self.path).path
            limit = 100 * 1024 * 1024 if path in ('/api/read-prices', '/api/read-map', '/api/import-backup') else 30 * 1024 * 1024
            if not 0 < length <= limit:
                raise ValueError('文件或请求大小无效')
            raw = self.rfile.read(length)
            if path == '/api/read-map':
                filename = Path(unquote(self.headers.get('X-File-Name', '底图.png'))).name
                metadata = basemap.store_image(raw, filename)
                self.respond(200, metadata)
                return
            if path == '/api/read-prices':
                filename = Path(unquote(self.headers.get('X-File-Name', '节点电价.xlsx'))).name
                if Path(filename).suffix.lower() != '.xlsx':
                    raise ValueError('请选择.xlsx节点电价表')
                with TemporaryDirectory() as directory:
                    temporary = Path(directory) / 'prices.xlsx'
                    temporary.write_bytes(raw)
                    imported = model.read_catalog(temporary)
                    imported['source'] = filename
                self.respond(200, imported)
                return
            body = json.loads(raw)
            action_name = path.removeprefix('/api/')
            # Task cancellation must never wait on the main editor lock.
            if action_name == 'auto-label/cancel':
                self.respond(200, self.editor.cancel_prelabel_task(body['task_id']))
                return
            with self.editor.lock:
                result = self.editor.action(action_name, body)
            self.respond(200, result)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            message = str(exc)
            payload = {'error': message}
            if '已在其他窗口更新' in message:
                payload['conflict'] = True
            self.respond(400, payload)
        except Exception:
            self.respond(400, {'error': '无法读取文件，请确认底图PDF／图片、节点电价.xlsx或拓扑JSON有效'})


def serve_desktop_editor(input_path=None):
    """Keep the local editor alive until the desktop host closes its pipe."""
    from importlib import import_module
    import sys

    def emit(**event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    closed = Event()

    def watch_parent():
        with os.fdopen(os.dup(sys.stdin.fileno()), 'rb', buffering=0) as stream:
            stream.read(1)
        closed.set()

    # Initialize native workbook dependencies before starting request threads.
    import_module('openpyxl')
    editor = BrowserEditor(input_path=input_path)
    try:
        emit(url=editor.url)
        Thread(target=watch_parent, daemon=True).start()
        dirty = None
        while not closed.is_set():
            try:
                applied = editor.applied.get(timeout=.1)
            except Empty:
                pass
            else:
                emit(applied=str(applied))
            if editor.dirty != dirty:
                dirty = editor.dirty
                emit(dirty=dirty)
    finally:
        editor.close()
