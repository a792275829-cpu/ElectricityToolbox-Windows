"""Local HTML topology editor service; all workbook/state rules stay in section_topology."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
import secrets
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import unquote, urlparse

import toolbox_section_topology as model
import toolbox_section_basemap as basemap
from toolbox_storage import WORKSPACE_ROOT

WEB = WORKSPACE_ROOT / '500kV断面分析/tools/topology_editor'


class BrowserEditor:
    def __init__(self, *, input_path=None, initial_data=None):
        self.input_path = Path(input_path) if input_path else None
        self.initial_data = deepcopy(initial_data)
        self.applied = Queue()
        self.dirty = False
        self.lock = Lock()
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
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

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
            return dict(data=data, dirty=True)
        self.initial_data = None
        self.dirty = imported_initial
        return dict(data=data, dirty=imported_initial)

    def action(self, name, body):
        if name == 'status':
            self.dirty = bool(body.get('dirty'))
            return {'ok': True}
        data = body['data']
        if name == 'import-backup':
            return dict(data=basemap.import_backup(data))
        model.validate_catalog(data)
        if name == 'auto-label':
            from toolbox_section_prelabel import prelabel
            from toolbox_section_vision_review import configured_reviewer
            return prelabel(data, limit=30, engine=body.get('engine', 'ppocrv6'),
                            reviewer=configured_reviewer(body.get('provider', 'none')))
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
            if name == 'apply':
                nodes, edges = model.analysis_selection(data)
            saved = model.save_catalog(data)
            self.dirty = False
            result = dict(data=saved)
            if name == 'apply':
                model.save_catalog(saved, model.applied_path(), check_revision=False)
                self.applied.put(model.applied_path())
                result.update(nodes=len(nodes), edges=len(edges))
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
        path = urlparse(self.path).path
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
            with self.editor.lock:
                result = self.editor.action(path.removeprefix('/api/'), body)
            self.respond(200, result)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.respond(400, {'error': str(exc)})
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
