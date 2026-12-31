"""Shared pure-Python error classification and user-facing message helpers."""
from __future__ import annotations

import re

from shared.common.redaction import redact


def explain_error(text: str) -> tuple[str, str] | None:
    """Use specific failure signals, never ordinary mentions of login/network."""
    lower = text.lower()
    rules = (
        (("modulenotfounderror", "importerror", "no module named", "缺少运行依赖"), "缺少运行依赖", "开发版请运行初始化脚本 setup_windows.ps1；安装版请更新或重新安装工具箱。"),
        (("executable doesn't exist", "playwright install", "找不到浏览器"), "浏览器组件缺失", "开发版请重新初始化环境；安装版请更新或重新安装工具箱。"),
        (("permissionerror", "permission denied", "operation not permitted", "只读", "文件被占用"), "文件访问权限不足或被占用", "关闭占用文件的 Excel/WPS，检查文件和输出目录的访问权限后重试。"),
        (("filenotfounderror", "no such file or directory", "文件不存在", "找不到文件"), "找不到输入文件或程序", "重新选择输入文件，确认文件未移动且安装目录完整。"),
        (("err_proxy_connection_failed", "err_tunnel_connection_failed", "econnrefused", "proxy connection failed"), "代理或网络连接失败", "日志中的代理或目标地址拒绝连接。请检查代理软件是否运行、代理地址和端口是否正确；恢复连接后重试，当前无法确认登录是否失效。"),
        (("登录状态已过期", "登录状态不可用", "登录失败", "登录过期", "登录已过期", "未登录", "请先登录", "unauthorized", "status 401", "认证失败"), "需要重新登录", "登录状态已失效或认证未通过，请在本模块重新登录；若仍失败，请检查账号密码。各模块登录状态独立。"),
        (("status 403", "forbidden", "无访问权限"), "没有访问权限", "确认账号有目标网页或文档的访问、编辑权限。"),
        (("等待登录态锁超时", "profile is already in use", "processsingleton", "浏览器配置被占用"), "浏览器或登录状态正在被占用", "等待本模块其他任务退出，再关闭其专用浏览器后重试。"),
        (("name_not_resolved", "getaddrinfo failed", "connection refused", "connection reset", "网络连接失败"), "网络连接失败", "检查网络、代理和目标网站是否能正常访问，再重试。"),
        (("timeout", "timed out", "超时"), "请求或等待超时", "检查网络及目标网站；若需登录，完成登录后重试。上传或写入前先确认是否已有部分成功。"),
        (("no space left on device", "磁盘空间不足"), "磁盘空间不足", "释放输出目录所在磁盘的空间后重试，先核对是否已有部分输出。"),
        (("jsondecodeerror", "expecting value: line 1 column 1", "接口返回非json"), "接口返回了无法解析的内容", "检查网站是否正常、登录是否失效；若网站已改版，请复制错误详情以便适配。"),
        (("certificate_verify_failed", "err_cert_"), "安全连接证书校验失败", "检查系统日期、网络代理及目标网站证书，勿关闭证书校验。"),
        (("badzipfile", "not a zip file", "invalidfileexception", "文件损坏"), "工作簿格式不正确或文件损坏", "用 Excel/WPS 打开文件并另存为有效的 .xlsx 文件，再重新选择。"),
        (("worksheet does not exist", "worksheet named", "工作表不存在", "未找到工作表", "找不到工作表"), "工作表或模板不匹配", "核对所选文件、工作表名称和模板版本，保留原始文件后重试。"),
        (("回读不一致", "回读数据与来源不一致"), "写入结果与来源不一致", "核对目标文档、工作表和写入区域；检查已写入内容后再决定是否重试。"),
    )
    for markers, summary, advice in rules:
        if any(marker in lower for marker in markers):
            return summary, advice
    return None


def plain_error_summary(error, *, fallback: str) -> str:
    message = redact(str(error)).strip()
    if "\n" not in message and re.match(r"^[㐀-鿿]", message):
        return message
    return fallback


def user_error_text(error, *, fallback="操作失败，请查看日志后重试。") -> str:
    details = redact(str(error)).strip()
    for line in reversed(f"{type(error).__name__}: {details}".splitlines()):
        diagnosis = explain_error(line)
        if diagnosis:
            return "\n\n".join(diagnosis)
    return plain_error_summary(details, fallback=fallback)


__all__ = ["explain_error", "plain_error_summary", "redact", "user_error_text"]
