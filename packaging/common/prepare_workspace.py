"""Install managed application sources, preserving local data and edited files."""

from __future__ import annotations
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation_time", ctypes.c_longlong),
            ("access_time", ctypes.c_longlong),
            ("write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    get_file_info = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    get_file_info.restype = wintypes.BOOL


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe(root: Path, relative: str, checked_parents: set[Path] | None = None) -> Path:
    name = PurePosixPath(relative)
    if (
        name.is_absolute()
        or not name.parts
        or any(p in ("..", ".") or p.endswith((".", " ")) or "\\" in p or ":" in p for p in name.parts)
    ):
        raise ValueError(f"非法更新路径：{relative}")
    target = root.joinpath(*name.parts)
    # MSIX can redirect ordinary AppData files into its cache while resolving
    # the containing directory to the original path. Only actual filesystem
    # links/reparse points can turn these validated relative components into
    # an escape; checking every existing component also covers parent junctions.
    current = root
    ordinary = True
    for index, part in enumerate(name.parts):
        current = current / part
        if checked_parents is not None and current in checked_parents:
            continue
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400):
            ordinary = False
            if not current.resolve().is_relative_to(root.resolve()):
                raise ValueError("更新路径超出工作目录")
        if (checked_parents is not None and ordinary and index < len(name.parts) - 1
                and stat.S_ISDIR(info.st_mode)):
            checked_parents.add(current)
    return target


def file_signature(stream) -> list[int] | None:
    info = os.fstat(stream.fileno())
    if not info.st_ino:
        return None
    change_time = info.st_ctime_ns
    if sys.platform == "win32":
        # st_ctime on the bundled Python is creation time. NTFS ChangeTime
        # still detects an edit if the writer restores the last-write time.
        basic = FileBasicInfo()
        if not get_file_info(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            return None
        change_time = basic.change_time
    if not change_time:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change_time]


def inspect_local(path: Path, known_hash: str | None, known_signature) -> tuple[str | None, list[int] | None]:
    if not path.is_file():
        return None, None
    with path.open("rb") as stream:
        signature = file_signature(stream)
        if known_hash is not None and signature is not None and signature == known_signature:
            return known_hash, signature
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        return checksum, signature if signature == file_signature(stream) else None


def install(payload: Path, root: Path, *, data_root: Path | None = None,
            state_root: Path | None = None, backup_root: Path | None = None,
            recover_local_edits: bool = False):
    manifest = json.loads((payload / "manifest.json").read_text(encoding="utf-8"))
    state = (state_root / "installed.json") if state_root else root / ".toolbox/desktop/installed.json"
    sources = payload / ("app" if (payload / "app").is_dir() else "workspace")
    data_root = data_root or root
    previous = (
        json.loads(state.read_text(encoding="utf-8"))
        if state.exists()
        else {"files": {}}
    )
    files = manifest["files"]
    old = previous["files"]
    # A content hash also distinguishes two development builds of one version.
    if previous.get("build") == manifest["build"]:
        return
    for name, expected in manifest.get("default_hashes", {}).items():
        source = safe(payload / "defaults", name)
        if not source.is_file() or digest(source) != expected:
            raise ValueError(f"首次安装资源损坏：{name}")
    conflicts = []
    changes = []
    previous_signatures = previous.get("file_signatures")
    if not isinstance(previous_signatures, dict):
        previous_signatures = {}
    validated_signatures = {}
    checked_parents: set[Path] = set()
    for name in sorted(set(old) | set(files)):
        target = safe(root, name, checked_parents)
        expected = files.get(name)
        previous_hash = old.get(name)
        known_signature = previous_signatures.get(name) if expected == previous_hash else None
        current, signature = inspect_local(target, previous_hash, known_signature)
        if current == expected:
            if signature is not None:
                validated_signatures[name] = signature
            continue
        # A verified local copy already provides the expected content. Check
        # the payload copy only when it will actually supply a replacement.
        if expected is not None:
            source = safe(sources, name, checked_parents)
            if not source.is_file() or digest(source) != expected:
                raise ValueError(f"发行文件损坏：{name}")
        if current is not None and current != previous_hash:
            conflicts.append(name)
            if recover_local_edits:
                changes.append(name)
        else:
            changes.append(name)
    if conflicts and not recover_local_edits:
        raise RuntimeError(
            "检测到本地源码修改，已保留原文件。请备份并移走以下文件后重启：\n"
            + "\n".join(conflicts[:20])
        )
    root.mkdir(parents=True, exist_ok=True)
    backup = (backup_root or root / ".toolbox/desktop/backups") / manifest["build"][:16]
    if conflicts:
        # Never overwrite an earlier recovery snapshot on a retry. All changed
        # originals must be saved before replacing any managed source below.
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix=backup.name + "-local-edits-", dir=backup.parent))
    originals = []
    completed = []
    try:
        for name in changes:
            target = safe(root, name)
            if target.exists():
                copy = safe(backup, name)
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, copy)
                originals.append(name)
        for name in changes:
            target = safe(root, name)
            if name in files:
                target.parent.mkdir(parents=True, exist_ok=True)
                handle, temporary = tempfile.mkstemp(
                    prefix=".toolbox-update-", dir=target.parent
                )
                os.close(handle)
                try:
                    shutil.copy2(safe(sources, name), temporary)
                    os.replace(temporary, target)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            else:
                target.unlink(missing_ok=True)
            completed.append(name)
            if name in files:
                checksum, signature = inspect_local(target, None, None)
                if checksum != files[name]:
                    raise ValueError(f"同步后的文件校验失败：{name}")
                if signature is not None:
                    validated_signatures[name] = signature
        # Local configs are initialized once and never managed by application updates.
        for name in manifest.get("defaults", []):
            source = safe(payload / "defaults", name)
            target = safe(data_root, name)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        state.parent.mkdir(parents=True, exist_ok=True)
        temporary = state.with_suffix(".tmp")
        installed = dict(manifest, file_signatures=validated_signatures)
        temporary.write_text(json.dumps(installed, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, state)
    except BaseException:
        for name in reversed(completed):
            target = safe(root, name)
            if name in originals:
                shutil.copy2(safe(backup, name), target)
            else:
                target.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    payload, root = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    if "--managed" in sys.argv[3:]:
        # Python -I omits the script directory; load only our bundled sibling.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from workspace_layout import initialize
        initialize(root)
        install(payload, root / "app", data_root=root / "data", state_root=root / "state",
                backup_root=root / "backups/source-updates", recover_local_edits=True)
    else:
        install(payload, root)
