"""Transient GPUI update worker. The Rust host owns the service reservation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Queue
import sys
from threading import Event, Thread
import time

# -I keeps user and ambient import paths out of the bundled worker.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_update import Cancelled, UpdateError, WindowsUpdater


def emit(kind, **fields):
    print(json.dumps(dict(kind=kind, **fields), ensure_ascii=False), flush=True)


def read_controls(commands, cancel):
    try:
        with os.fdopen(os.dup(0), 'rb', buffering=0) as stream:
            for line in stream:
                control = json.loads(line)
                if control['kind'] == 'cancel':
                    cancel.set()
                commands.put(control)
    finally:
        cancel.set()
        commands.put({'kind': 'cancel'})


def receive(commands, cancel, expected):
    control = commands.get(timeout=60)
    if cancel.is_set():
        raise Cancelled('已取消更新。')
    if control['kind'] != expected:
        raise UpdateError('更新交接状态无效。')
    return control


def install(updater, expected_version):
    if os.environ.get('TOOLBOX_INSTALLED') != '1':
        raise UpdateError('请通过正式安装的桌面应用执行更新。')
    commands, cancel = Queue(), Event()
    Thread(target=read_controls, args=(commands, cancel), daemon=True).start()
    last_progress = 0.0

    def progress(fraction):
        nonlocal last_progress
        now = time.monotonic()
        if fraction >= 1 or now - last_progress >= .25:
            last_progress = now
            emit('progress', phase=updater.phase, fraction=fraction)

    committed = False
    try:
        emit('progress', phase='正在确认发布版本', fraction=0)
        release = updater.check()
        if release is None or release.version != expected_version:
            raise UpdateError('可用更新已变化，请重新检查。')
        path = updater.download(release, cancel, progress)
        if cancel.is_set():
            raise Cancelled('已取消更新。')
        emit('reserve', mode=updater.update_mode, fallback=updater.fallback_reason)
        ping = receive(commands, cancel, 'reserved')['ping']
        updater.prepare_install(release, path, gpui_ping=ping)
        emit('ready', decision=str(updater.install_decision_path()))
        receive(commands, cancel, 'commit')
        updater.commit_install()
        committed = True
        emit('committed')
    finally:
        if not committed:
            updater.abort_update()


def main(args):
    updater = WindowsUpdater(os.environ['TOOLBOX_APP_VERSION'])
    if args == ['check']:
        release = updater.check()
        emit('release', release=None if release is None else dict(
            version=release.version, notes=release.notes, size=release.asset['size'],
        ))
    elif args == ['recover']:
        emit('recovery', error=updater.take_install_error())
        updater.cleanup_completed_download()
    elif len(args) == 2 and args[0] == 'install':
        install(updater, args[1])
    else:
        raise UpdateError('更新操作无效。')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Cancelled as exc:
        emit('cancelled', message=str(exc))
    except Exception as exc:
        emit('error', message=str(exc))
        raise SystemExit(1)
