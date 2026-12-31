from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from shared.common.redaction import redact

from .models import TaskCancelled
from .process import ProcessExecutionError


class ErrorCategory(str, Enum):
    INPUT = "input"
    DEPENDENCY = "dependency"
    AUTHENTICATION = "authentication"
    NETWORK = "network"
    PERMISSION = "permission"
    EXTERNAL_PROCESS = "external_process"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    VERIFICATION_PENDING = "verification_pending"
    UNKNOWN = "unknown"


class RemoteTaskError(RuntimeError):
    """Keep the original diagnosis while avoiding replay of streamed details."""

    def __init__(self, message: str, streamed_trace: str = "", *, details=None):
        super().__init__(message)
        self.error_detail = dict(details or {})
        prefix, marker, trace = message.partition("\nTraceback (most recent call last)")
        original_trace = (marker.lstrip("\n") + trace).strip()
        self.log_details = (prefix if marker and original_trace in streamed_trace
                            else message)


def normalize_detail(detail, *, tool_id="", action="", stage="execute"):
    """Only these fields may cross the worker boundary or enter task history."""
    try:
        code = ErrorCategory(detail.get("code")).value
    except ValueError:
        code = ErrorCategory.UNKNOWN.value
    result = {"code": code}
    for key, fallback in (("tool_id", tool_id), ("action", action), ("stage", stage),
                          ("exception_type", ""), ("login_kind", ""), ("message", "")):
        value = detail.get(key)
        if not isinstance(value, str) or not value:
            value = fallback
        if value:
            result[key] = redact(value)[:500 if key == "message" else 100]
    exit_code = detail.get("exit_code")
    result["exit_code"] = exit_code if type(exit_code) is int else None
    return result


def error_detail(exc, *, tool_id="", action="", stage="execute"):
    """Transport stable metadata alongside the unchanged human-readable error."""
    existing = getattr(exc, "error_detail", None)
    if isinstance(existing, dict) and existing:
        return normalize_detail(existing, tool_id=tool_id, action=action, stage=stage)
    from shared.auth.qingneng_login import LoginError
    if isinstance(exc, LoginError):
        return dict(code="network" if exc.kind in {"network", "server"} else "authentication",
                    tool_id=tool_id, action=action, stage="login", login_kind=exc.kind,
                    message=redact(str(exc))[:500],
                    exception_type=type(exc).__name__, exit_code=getattr(exc, "returncode", None))
    code = next((value for kind, value in (
        (TaskCancelled, "cancelled"), (PermissionError, "permission"),
        (FileNotFoundError, "input"), (ImportError, "dependency"),
        (TimeoutError, "network"), (ConnectionError, "network"),
        (ValueError, "input"), (ProcessExecutionError, "external_process"))
        if isinstance(exc, kind)), "unknown")
    return dict(code=code, tool_id=tool_id, action=action, stage=stage,
                exception_type=type(exc).__name__,
                exit_code=getattr(exc, "returncode", None))


@dataclass(frozen=True, slots=True)
class UserFacingError:
    category: ErrorCategory
    summary: str
    advice: str
    cause: BaseException


def classify_error(exc: BaseException, output: str = "") -> UserFacingError:
    import re
    from shared.common.errors import explain_error, redact
    from shared.auth.qingneng_login import LoginError

    detail = getattr(exc, "error_detail", {})
    kind = exc.kind if isinstance(exc, LoginError) else detail.get("login_kind")
    if kind:
        network = kind in {"network", "server"}
        advice = ("检查内网、VPN 或代理后重试；无需修改已保存的密码。" if network else
                  "请检查账号、密码及账户状态后重试。" if kind == "credentials" else
                  "请打开对应工具的登录窗口完成人工验证后重试。" if kind == "verification" else
                  "请检查网站登录服务及账号权限后重试。")
        summary = detail.get("message") or str(exc).strip().splitlines()[0]
        return UserFacingError(ErrorCategory.NETWORK if network else ErrorCategory.AUTHENTICATION,
                               redact(summary), advice, exc)

    if isinstance(exc, TaskCancelled):
        return UserFacingError(ErrorCategory.CANCELLED, "任务已取消", "可以调整参数后重新运行。", exc)
    if isinstance(exc, FileNotFoundError):
        return UserFacingError(ErrorCategory.INPUT, "找不到输入文件或程序文件", "请重新选择文件，并确认项目目录完整。", exc)
    if isinstance(exc, PermissionError):
        return UserFacingError(ErrorCategory.PERMISSION, "文件无权访问或正被占用", "请关闭占用该文件的 Excel/WPS，并检查目录访问权限后重试。", exc)
    diagnosis = None
    # Remote task errors may contain the complete multiline subprocess output.
    # Diagnose its final concrete cause, just as for separately captured logs.
    for line in reversed((exc.__class__.__name__ + ": " + str(exc)).splitlines()):
        diagnosis = explain_error(line)
        if diagnosis:
            break
    if diagnosis is None:
        # Prefer the final concrete exception over earlier recovered failures.
        for line in reversed(output.splitlines()):
            diagnosis = explain_error(line)
            if diagnosis:
                break
    if diagnosis:
        summary, advice = diagnosis
        category = ErrorCategory.UNKNOWN
        for word, candidate in (("依赖", ErrorCategory.DEPENDENCY), ("登录", ErrorCategory.AUTHENTICATION),
                                ("超时", ErrorCategory.NETWORK), ("网络", ErrorCategory.NETWORK),
                                ("代理", ErrorCategory.NETWORK),
                                ("权限", ErrorCategory.PERMISSION), ("文件", ErrorCategory.INPUT)):
            if word in summary:
                category = candidate
                break
        return UserFacingError(category, summary, advice, exc)
    if isinstance(exc, ProcessExecutionError):
        for line in reversed(output.splitlines()):
            if re.search(r"(?:[A-Za-z_]+(?:Error|Exception)|失败|错误)[:：]\s*\S", line):
                return UserFacingError(ErrorCategory.EXTERNAL_PROCESS, redact(line.strip())[:300],
                                       "请根据上述原始错误检查参数或输入文件；点击“复制错误”可提供完整排查信息。", exc)
        return UserFacingError(ErrorCategory.EXTERNAL_PROCESS, "任务执行失败，暂未识别具体原因", "点击“复制错误”获取完整日志用于排查；上传或写入任务请先核对是否已有部分成功。", exc)
    summary = str(exc) or exc.__class__.__name__
    if isinstance(exc, RemoteTaskError):
        summary = summary.strip().splitlines()[-1][:300]
    return UserFacingError(ErrorCategory.UNKNOWN, summary, "请点击“复制错误”，提供完整日志以便排查。", exc)
