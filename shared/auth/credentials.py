"""Workspace-wide Qingneng credentials; browser sessions remain tool-local."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
import sys
from typing import Any

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from shared.common.platform import directory_lock
from shared.common.cancellation import checkpoint
from shared.common.storage import data_path

LEGACY_CONFIGS = (
    "modules/collectors/online_energy/config.json",
    "modules/reports/daily_report/scripts/config.json",
    "modules/upload/group_upload/config.json",
    "modules/analysis/guangdong_price/config.json",
    "modules/collectors/spot_price/config.json",
    "modules/collectors/transaction_info/config.json",
    "modules/collectors/wind_forecast/config.json",
    "上网电量抓取/config.json",
    "每日生产经营情况汇报自动生成工具/scripts/config.json",
    "集团每日上传/config.json",
    "广东电价预测/config.json",
    "现货价格更新/config.json",
    "交易系统信息更新/config.json",
    "风力预测截图/config.json",
)


class CredentialDecryptionError(ValueError):
    def __init__(self) -> None:
        super().__init__("无法解密本机清能账号密码，请在右侧凭据区重新填写。")


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(value: bytes, *, protect: bool) -> bytes:
    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source, output = _DataBlob(len(value), buffer), _DataBlob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    transform.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    transform.restype = wintypes.BOOL
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise ctypes.WinError(ctypes.get_last_error())  # CRYPTPROTECT_UI_FORBIDDEN
        return ctypes.string_at(output.data, output.size)
    finally:
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            free(output.data)
        ctypes.memset(buffer, 0, len(value))


def _decoded(raw: dict[str, Any]) -> dict[str, Any]:
    if "password_dpapi" not in raw:
        return raw.copy()
    try:
        encoded = base64.b64decode(raw["password_dpapi"], validate=True)
        password = _dpapi(encoded, protect=False).decode("utf-8")
        if not password:
            raise ValueError("empty password")
    except (ValueError, OSError, TypeError):
        raise CredentialDecryptionError() from None
    return {key: value for key, value in raw.items()
            if key not in {"password_dpapi", "legacy_cleanup_pending"}} | {"password": password}


def credentials_path(workspace: Path = WORKSPACE) -> Path:
    return data_path(workspace / ".toolbox" / "qingneng" / "config.json")


def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise ValueError(f"无法读取账号配置，请检查文件：{path}") from None
    if not isinstance(raw, dict):
        raise ValueError(f"账号配置应为 JSON 对象：{path}")
    return raw


def write_private_json(path: Path, raw: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(raw, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _credential_lock(directory: Path):
    deadline = time.monotonic() + 5
    with ExitStack() as stack:
        while True:
            checkpoint()
            try:
                stack.enter_context(directory_lock(directory))
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise RuntimeError("清能账号配置正在保存，请稍后重试。") from error
                time.sleep(0.05)
        yield


def apply_credentials(raw: dict[str, Any], *, workspace: Path = WORKSPACE) -> dict[str, Any]:
    """Override only the login pair, preserving every per-tool business option."""
    saved = CredentialStore(workspace).load()
    if not saved:
        return raw
    if not saved.get("username") or not saved.get("password"):
        raise ValueError("清能网站账号配置不完整，请在任务中心下方重新填写。")
    return {**raw, "username": saved["username"], "password": saved["password"]}


def read_login_config(path: Path, fallback: Path | None = None, *, workspace: Path = WORKSPACE) -> dict[str, Any]:
    path = data_path(path)
    fallback = data_path(fallback) if fallback is not None else None
    selected = path if path.is_file() or fallback is None else fallback
    return apply_credentials(read_json(selected), workspace=workspace)


class CredentialStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.path = credentials_path(workspace)

    def load(self) -> dict[str, Any]:
        raw = read_json(self.path)
        if raw and "password" not in raw and not raw.get("legacy_cleanup_pending"):
            return _decoded(raw)
        if not raw and not self.path.exists() and not self._legacy_pair():
            if not self.path.exists():
                return {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _credential_lock(self.path.parent):
            raw = read_json(self.path)
            if not raw:
                legacy = self._legacy_pair()
                if not legacy:
                    return {}
                raw = {"username": legacy[0], "password": legacy[1], "revision": uuid.uuid4().hex}
            if "password" in raw:
                saved = _decoded(raw)
                if not saved.get("username") or not saved.get("password"):
                    if "password_dpapi" in raw:
                        raise CredentialDecryptionError()
                    return saved
                saved.setdefault("revision", uuid.uuid4().hex)
                self._write_encrypted(saved, cleanup_pending=True)
                raw = read_json(self.path)
            saved = _decoded(raw)
            if raw.get("legacy_cleanup_pending"):
                self._finish_legacy_cleanup(raw)
            return saved

    def _legacy_pair(self) -> tuple[str, str] | None:
        # The online-energy config was the original shared login default.
        for relative in LEGACY_CONFIGS:
            raw = read_json(data_path(self.workspace / relative))
            if raw.get("username") and raw.get("password"):
                return str(raw["username"]), str(raw["password"])
        return None

    def _write_encrypted(self, saved: dict[str, Any], *, cleanup_pending: bool) -> None:
        raw = {key: value for key, value in saved.items() if key != "password"}
        raw["password_dpapi"] = base64.b64encode(_dpapi(saved["password"].encode("utf-8"), protect=True)).decode("ascii")
        if cleanup_pending:
            raw["legacy_cleanup_pending"] = True
        if _decoded(raw) != saved:
            raise CredentialDecryptionError()
        write_private_json(self.path, raw)
        if _decoded(read_json(self.path)) != saved:
            raise CredentialDecryptionError()

    def _finish_legacy_cleanup(self, encrypted: dict[str, Any]) -> None:
        for relative in LEGACY_CONFIGS:
            path = data_path(self.workspace / relative)
            raw = read_json(path)
            if "password" in raw:
                del raw["password"]
                write_private_json(path, raw)
        encrypted.pop("legacy_cleanup_pending")
        write_private_json(self.path, encrypted)

    def save(self, username: str, password: str) -> dict[str, Any]:
        username = username.strip()
        if not username or not password:
            raise ValueError("账号和密码均不能为空；填写完整后自动保存。")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _credential_lock(self.path.parent):
            raw = read_json(self.path)
            try:
                previous = _decoded(raw)
            except CredentialDecryptionError:
                previous = {}
            unchanged = previous.get("username") == username and previous.get("password") == password
            saved = previous if unchanged else {"username": username, "password": password, "revision": uuid.uuid4().hex}
            cleanup_pending = "password" in raw or bool(raw.get("legacy_cleanup_pending"))
            if not unchanged or "password" in raw:
                self._write_encrypted(saved, cleanup_pending=cleanup_pending)
            if cleanup_pending:
                self._finish_legacy_cleanup(read_json(self.path))
            return saved


def session_marker_path(auth_state_path: Path) -> Path:
    return auth_state_path.parent / ".qingneng-session" / "config.json"


def prepare_browser_session(context, auth_state_path: Path) -> bool:
    """On an account edit, ignore old cookies and require login on the next run."""
    saved = CredentialStore(WORKSPACE).load()
    revision = saved.get("revision", "")
    context._qingneng_revision = revision
    context._qingneng_expected_credentials = (saved.get("username"), saved.get("password"))
    try:
        previous_revision = read_json(session_marker_path(auth_state_path)).get("revision")
    except ValueError:
        previous_revision = None
    changed = bool(revision) and previous_revision != revision
    context._qingneng_account_changed = changed
    if changed:
        context.clear_cookies()
    return changed


def mark_browser_session(context, auth_state_path: Path) -> None:
    revision = getattr(context, "_qingneng_revision", "")
    matched = getattr(context, "_qingneng_login_credentials", None) == getattr(context, "_qingneng_expected_credentials", None)
    if isinstance(revision, str) and revision and matched:
        write_private_json(session_marker_path(auth_state_path), {"revision": revision})
        context._qingneng_account_changed = False


if __name__ == "__main__":
    # The Node uploader captures this response through a private subprocess pipe.
    import sys

    try:
        sys.stdout.write(json.dumps(CredentialStore(Path(sys.argv[1])).load(), ensure_ascii=True))
    except (ValueError, OSError):
        sys.exit("清能凭据读取失败，请在右侧凭据区重新填写。")
