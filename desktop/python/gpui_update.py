"""Transient GPUI update worker. The Rust host owns the service reservation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time

# -I keeps user and ambient import paths out of the bundled worker.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from delta_update import digest
from github_update import Release
from windows_delta import patch_name, prepare_update
from windows_update import Cancelled, UpdateError, WindowsUpdater, installer_name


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


def native_download(version, directory, mode, cancel):
    """Only the bundled Rust service resolves releases and fetches assets."""
    service = Path(__file__).resolve().parents[2] / '电力工具箱/bin/toolbox-service.exe'
    if cancel.is_set():
        raise Cancelled('已取消更新。')
    with subprocess.Popen([service, '--windows-update-download', version, directory, mode],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW) as child:
        done = Event()

        def stop_if_cancelled():
            while not done.wait(.1):
                if cancel.is_set():
                    try:
                        child.stdin.write(b'cancel\n')
                        child.stdin.flush()
                    except OSError:
                        pass
                    return

        watcher = Thread(target=stop_if_cancelled, daemon=True)
        watcher.start()
        result = None
        try:
            for line in child.stdout:
                message = json.loads(line)
                if message['kind'] == 'progress':
                    emit('progress', phase=message['phase'], fraction=message['fraction'])
                else:
                    result = message
        finally:
            done.set()
            watcher.join()
            child.stdin.close()
        code = child.wait()
        if cancel.is_set():
            raise Cancelled('已取消更新。')
        if not result or code or result['kind'] != 'downloaded':
            raise UpdateError((result or {}).get('message', 'Rust 更新下载器未正常完成。'))
        return result


def fetch(updater, version, cancel, progress):
    """Stage verified patches. Local stage failure requires a new full download."""
    updater._clear_fallback()
    for mode in ('auto', 'full'):
        directory = Path(tempfile.mkdtemp(prefix='ElectricityToolboxWindowsUpdate-'))
        try:
            result = native_download(version, directory, mode, cancel)
            release = Release(**result['release'])
            if release.version != version:
                raise UpdateError('可用更新已变化，请重新检查。')
            if result['fallback']:
                updater.fallback_reason = result['fallback']
                updater._record_fallback(release, updater.fallback_reason)
            if not result['patches']:
                path = directory / installer_name(version)
                # prepare_install checks the actual file against the release digest.
                updater.downloaded = (version, path, release.asset['digest'][7:].lower())
                updater.update_mode = 'full'
                return release, path
            if mode == 'full':
                raise UpdateError('完整安装包请求返回了增量补丁。')
            updater.phase = '复用运行环境并校验新版本'
            root = Path(os.environ['TOOLBOX_INSTALL_ROOT'])
            try:
                patches = []
                for edge in result['patches']:
                    path = directory / patch_name(edge['base'], edge['target'])
                    if digest(path, cancel) != edge['digest'][7:]:
                        raise UpdateError('下载后的增量补丁已变化。')
                    patches.append((path, edge['base'], edge['target']))
                prepared = prepare_update(root, patches, version.removeprefix('v'), directory,
                                          cancel, lambda fraction: progress(.7 + .3 * fraction))
            except Cancelled:
                raise
            except Exception as exc:
                updater.fallback_reason = str(exc)
                updater._record_fallback(release, exc)
                shutil.rmtree(directory, ignore_errors=True)
                continue
            updater._prepared = prepared
            updater._prepared_root = root
            updater.update_mode = 'delta'
            return release, updater.remember_download(release, prepared.manifest)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise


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
        release, path = fetch(updater, expected_version, cancel, progress)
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
    if len(args) == 2 and args[0] == 'install':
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
