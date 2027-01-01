"""Manage GitHub-backed startup notices on the orphan `notices` branch.

Provides both a CLI (`list`, `init`, `add`, `toggle`, `remove`, `clear`,
`preview`, `cdn-status`, `serve`) and a local-only web management console
bound to 127.0.0.1 with per-session token protection.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import threading
from typing import Mapping
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "tools", ROOT / "desktop" / "python"):
    extra_str = str(extra)
    if extra_str not in sys.path:
        sys.path.insert(0, extra_str)

import github_notices as client_notices  # noqa: E402
from github_update import version_parts  # noqa: E402
from release_github import GitHub, REPOSITORY, ReleaseError, credential as git_credential  # noqa: E402

BRANCH = client_notices.BRANCH
FILE = client_notices.FILE
SCHEMA_VERSION = 1
MAX_NOTICES_BYTES = client_notices.MAX_NOTICES_BYTES
MAX_CLIENT_ACTIVE = client_notices.MAX_NOTICES_COUNT
MAX_STORED_NOTICES = 50
BEIJING_TZ = client_notices.BEIJING_TZ
VALID_LEVELS = ("info", "warning", "danger")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_.-]+")
UI_HTML_PATH = Path(__file__).with_name("notices_ui.html")


class NoticeToolError(ValueError):
    """Domain or transport error raised by the notices maintainer tool."""


@dataclass
class FeedState:
    initialized: bool
    branch_exists: bool
    file_sha: str | None
    payload: dict
    raw_bytes: bytes

    def to_dict(self) -> dict:
        return {
            "initialized": self.initialized,
            "branch_exists": self.branch_exists,
            "file_sha": self.file_sha,
            "payload": self.payload,
            "byte_size": len(self.raw_bytes),
        }


def current_app_version() -> str:
    cargo_toml = ROOT / "desktop" / "gpui" / "Cargo.toml"
    try:
        text = cargo_toml.read_text(encoding="utf-8")
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if match:
            version = match.group(1).strip()
            version_parts(version)
            return version
    except (OSError, ValueError):
        pass
    return "1.0.4"


def resolve_token() -> str:
    for env_name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = (os.getenv(env_name) or "").strip()
        if value and TOKEN_PATTERN.fullmatch(value):
            return value
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=15,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
        if proc.returncode == 0:
            candidate = proc.stdout.strip()
            if candidate and TOKEN_PATTERN.fullmatch(candidate):
                return candidate
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return git_credential()
    except ReleaseError as exc:
        raise NoticeToolError(
            "无法获取 GitHub 凭据：请确认已运行 `gh auth login`、配置 Git 凭据，或设置 GH_TOKEN。"
        ) from exc


def _clean_single_line(raw: object, field_name: str, max_chars: int, *, required: bool = False) -> str:
    if raw is None:
        if required:
            raise NoticeToolError(f"{field_name} 不能为空")
        return ""
    if not isinstance(raw, str):
        raise NoticeToolError(f"{field_name} 必须是文本")
    cleaned = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    if required and not cleaned:
        raise NoticeToolError(f"{field_name} 不能为空")
    if len(cleaned) > max_chars:
        raise NoticeToolError(f"{field_name} 超过最大长度（{max_chars} 字）")
    return cleaned


def _clean_multiline(raw: object, field_name: str, max_chars: int, *, required: bool = False) -> str:
    if raw is None:
        if required:
            raise NoticeToolError(f"{field_name} 不能为空")
        return ""
    if not isinstance(raw, str):
        raise NoticeToolError(f"{field_name} 必须是文本")
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if required and not cleaned:
        raise NoticeToolError(f"{field_name} 不能为空")
    if len(cleaned) > max_chars:
        raise NoticeToolError(f"{field_name} 超过最大长度（{max_chars} 字）")
    return cleaned


def _default_notice_id(index: int, now_utc: datetime | None = None) -> str:
    beijing_now = (now_utc or datetime.now(timezone.utc)).astimezone(BEIJING_TZ)
    return f"{beijing_now.strftime('%Y-%m-%d')}-notice-{index + 1}"


def normalize_notice_entry(item: object, index: int, now_utc: datetime | None = None) -> dict:
    if not isinstance(item, dict):
        raise NoticeToolError(f"第 {index + 1} 条通知格式无效（必须是对象）")
    title = _clean_single_line(item.get("title"), f"第 {index + 1} 条通知的标题", client_notices.MAX_TITLE_CHARS, required=True)
    content = _clean_multiline(item.get("content"), f"第 {index + 1} 条通知的正文", client_notices.MAX_CONTENT_CHARS, required=True)
    notice_id = _clean_single_line(item.get("id"), f"第 {index + 1} 条通知的 ID", client_notices.MAX_ID_CHARS)
    if not notice_id:
        notice_id = _default_notice_id(index, now_utc)

    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise NoticeToolError(f"通知 {notice_id} 的 enabled 必须是布尔值")

    level_raw = item.get("level", "info")
    if not isinstance(level_raw, str):
        raise NoticeToolError(f"通知 {notice_id} 的 level 无效")
    level = level_raw.strip().lower() or "info"
    if level not in VALID_LEVELS:
        raise NoticeToolError(f"通知 {notice_id} 的级别必须是 info、warning 或 danger")

    entry: dict = {
        "id": notice_id,
        "enabled": enabled,
        "level": level,
        "title": title,
        "content": content,
    }

    min_ver = _clean_single_line(item.get("min_version"), f"通知 {notice_id} 的最低版本", 32)
    max_ver = _clean_single_line(item.get("max_version"), f"通知 {notice_id} 的最高版本", 32)
    min_parsed = None
    max_parsed = None
    if min_ver:
        try:
            min_parsed = version_parts(min_ver)
        except ValueError as exc:
            raise NoticeToolError(f"通知 {notice_id} 的最低版本格式无效：{min_ver}") from exc
        entry["min_version"] = min_ver
    if max_ver:
        try:
            max_parsed = version_parts(max_ver)
        except ValueError as exc:
            raise NoticeToolError(f"通知 {notice_id} 的最高版本格式无效：{max_ver}") from exc
        entry["max_version"] = max_ver
    if min_parsed is not None and max_parsed is not None and min_parsed > max_parsed:
        raise NoticeToolError(f"通知 {notice_id} 的最低版本（{min_ver}）不能高于最高版本（{max_ver}）")

    starts_at = _clean_single_line(item.get("starts_at"), f"通知 {notice_id} 的开始时间", 64)
    expires_at = _clean_single_line(item.get("expires_at"), f"通知 {notice_id} 的截止时间", 64)
    starts_dt = None
    expires_dt = None
    if starts_at:
        starts_dt = client_notices.parse_timestamp(starts_at, end_of_day=False)
        if starts_dt is None:
            raise NoticeToolError(
                f"通知 {notice_id} 的开始时间格式无效（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 RFC3339）：{starts_at}"
            )
        entry["starts_at"] = starts_at
    if expires_at:
        expires_dt = client_notices.parse_timestamp(expires_at, end_of_day=True)
        if expires_dt is None:
            raise NoticeToolError(
                f"通知 {notice_id} 的截止时间格式无效（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 RFC3339）：{expires_at}"
            )
        entry["expires_at"] = expires_at
    if starts_dt is not None and expires_dt is not None and starts_dt > expires_dt:
        raise NoticeToolError(f"通知 {notice_id} 的开始时间不能晚于截止时间")

    action_raw = item.get("action")
    if action_raw is not None:
        if not isinstance(action_raw, dict):
            raise NoticeToolError(f"通知 {notice_id} 的 action 格式无效")
        kind = _clean_single_line(action_raw.get("type"), f"通知 {notice_id} 的按钮类型", 32).lower()
        if kind and kind != "none":
            label = _clean_single_line(
                action_raw.get("label"),
                f"通知 {notice_id} 的按钮文字",
                client_notices.MAX_LABEL_CHARS,
            )
            if kind == "check_update":
                entry["action"] = {
                    "type": "check_update",
                    "label": label or "检查更新",
                }
            elif kind == "url":
                raw_url = action_raw.get("url")
                if not isinstance(raw_url, str) or not raw_url.strip():
                    raise NoticeToolError(f"通知 {notice_id} 的外链地址不能为空")
                validated = client_notices.validate_action_url(raw_url)
                if validated is None:
                    raise NoticeToolError(
                        f"通知 {notice_id} 的外链地址无效：仅支持标准 https:// 链接，且不能包含账号密码或空白字符"
                    )
                entry["action"] = {
                    "type": "url",
                    "label": label or "查看详情",
                    "url": validated[0],
                }
            else:
                raise NoticeToolError(f"通知 {notice_id} 的按钮类型仅支持 check_update 或 url")

    return entry


def normalize_payload(payload: object, now_utc: datetime | None = None) -> tuple[dict, bytes]:
    if not isinstance(payload, dict):
        raise NoticeToolError("notices.json 根节点必须是 JSON 对象")
    schema = payload.get("schema_version", SCHEMA_VERSION)
    if isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise NoticeToolError(f"schema_version 必须为 {SCHEMA_VERSION}")
    items = payload.get("notices")
    if not isinstance(items, list):
        raise NoticeToolError("notices 字段必须是数组")
    if len(items) > MAX_STORED_NOTICES:
        raise NoticeToolError(f"通知条目总数不能超过 {MAX_STORED_NOTICES} 条")

    normalized_items = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        entry = normalize_notice_entry(item, idx, now_utc)
        if entry["id"] in seen_ids:
            raise NoticeToolError(f"存在重复的通知 ID：{entry['id']}")
        seen_ids.add(entry["id"])
        normalized_items.append(entry)

    clean = {
        "schema_version": SCHEMA_VERSION,
        "notices": normalized_items,
    }
    encoded = (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_NOTICES_BYTES:
        raise NoticeToolError(
            f"notices.json 体积（{len(encoded)} 字节）超过客户端上限（{MAX_NOTICES_BYTES} 字节）"
        )
    return clean, encoded


def compute_notice_status(item: dict, now_utc: datetime | None = None) -> dict:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not item.get("enabled", True):
        return {"code": "disabled", "label": "已停用"}
    starts_raw = item.get("starts_at")
    if isinstance(starts_raw, str) and starts_raw.strip():
        starts_dt = client_notices.parse_timestamp(starts_raw, end_of_day=False)
        if starts_dt is not None and now < starts_dt:
            return {"code": "scheduled", "label": "待生效"}
    expires_raw = item.get("expires_at")
    if isinstance(expires_raw, str) and expires_raw.strip():
        expires_dt = client_notices.parse_timestamp(expires_raw, end_of_day=True)
        if expires_dt is not None and now > expires_dt:
            return {"code": "expired", "label": "已过期"}
    return {"code": "active", "label": "生效中"}


def build_dialog_preview(payload: dict, version: str, now_utc: datetime | None = None) -> dict:
    try:
        version_parts(version)
    except ValueError as exc:
        raise NoticeToolError(f"模拟版本号格式无效：{version}") from exc
    clean, encoded = normalize_payload(payload, now_utc)
    active = client_notices.parse_notices(encoded, version, now_utc)
    if not active:
        return {
            "version": version,
            "matched_count": 0,
            "matched_ids": [],
            "dialog": None,
            "truncated": False,
        }

    tone_rank = {"info": 0, "warning": 1, "danger": 2}
    tone_label = {"info": "公告", "warning": "提醒", "danger": "紧急"}
    tone = max((item["level"] for item in active), key=lambda lvl: tone_rank.get(lvl, 0))
    action = next((item["action"] for item in active if item.get("action")), None)

    if len(active) == 1:
        title = active[0]["title"]
        message = active[0]["content"]
    else:
        title = f"系统通知（共 {len(active)} 条）"
        blocks = [
            f"{idx + 1}. [{tone_label.get(item['level'], '公告')}] {item['title']}\n{item['content']}"
            for idx, item in enumerate(active)
        ]
        message = "\n\n".join(blocks)

    buttons = []
    if action and action.get("type") == "check_update":
        buttons = [
            {"label": action["label"], "primary": False, "kind": "check_update"},
            {"label": "知道了", "primary": True, "kind": "dismiss"},
        ]
    elif action and action.get("type") == "url":
        message = f"{message}\n\n外部链接域名：{action['host']}"
        buttons = [
            {"label": action["label"], "primary": False, "kind": "url", "url": action["url"], "host": action["host"]},
            {"label": "知道了", "primary": True, "kind": "dismiss"},
        ]
    else:
        buttons = [{"label": "知道了", "primary": True, "kind": "dismiss"}]

    wide = len(active) > 1 or len(message) > 120 or len(message.splitlines()) > 4
    enabled_count = sum(1 for item in clean["notices"] if compute_notice_status(item, now_utc)["code"] == "active")
    return {
        "version": version,
        "matched_count": len(active),
        "matched_ids": [item["id"] for item in active],
        "truncated": enabled_count > MAX_CLIENT_ACTIVE and len(active) == MAX_CLIENT_ACTIVE,
        "dialog": {
            "tone": tone,
            "tone_label": tone_label.get(tone, "公告"),
            "title": title,
            "message": message,
            "buttons": buttons,
            "action": action,
            "wide": wide,
        },
    }


def _fetch_raw_cdn(repository: str, opener=None) -> tuple[int, bytes]:
    url = f"https://raw.githubusercontent.com/{repository}/{BRANCH}/{FILE}"
    open_fn = opener or urllib.request.build_opener(
        client_notices._NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    ).open
    for _ in range(5):
        if not client_notices._trusted_fetch_url(url):
            raise NoticeToolError("CDN 重定向地址不受信任")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "User-Agent": "ElectricityToolbox-notices-tool",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            },
        )
        try:
            with open_fn(req, timeout=12) as resp:
                status = getattr(resp, "status", 200)
                body = client_notices._read_limited(resp, MAX_NOTICES_BYTES) if status == 200 else b""
                return status, body
        except urllib.error.HTTPError as exc:
            with exc:
                code = exc.code
                location = exc.headers.get("Location")
            if code in {301, 302, 303, 307, 308} and location:
                url = urljoin(url, location)
                continue
            return code, b""
        except (OSError, ValueError) as exc:
            raise NoticeToolError(f"无法连接 raw.githubusercontent.com：{exc}") from exc
    raise NoticeToolError("CDN 请求重定向过多")


class NoticeStore:
    """Reads and writes `notices.json` directly on GitHub's `notices` branch."""

    def __init__(self, api: GitHub, repository: str = REPOSITORY, raw_opener=None):
        self.api = api
        self.repository = repository
        self.raw_opener = raw_opener

    @classmethod
    def from_env(cls, repository: str = REPOSITORY) -> "NoticeStore":
        token = resolve_token()
        return cls(GitHub(token, repository=repository), repository=repository)

    def _branch_exists(self) -> bool:
        try:
            ref = self.api.json(f"/git/ref/heads/{BRANCH}", missing=True)
            return ref is not None
        except ReleaseError as exc:
            raise NoticeToolError(str(exc)) from exc

    def load(self) -> FeedState:
        try:
            entry = self.api.json(f"/contents/{FILE}?ref={BRANCH}", missing=True)
        except ReleaseError as exc:
            raise NoticeToolError(f"读取远端通知配置失败：{exc}") from exc

        if entry is None:
            branch_exists = self._branch_exists()
            empty_payload, empty_bytes = normalize_payload({"schema_version": SCHEMA_VERSION, "notices": []})
            return FeedState(
                initialized=False,
                branch_exists=branch_exists,
                file_sha=None,
                payload=empty_payload,
                raw_bytes=empty_bytes,
            )

        if entry.get("encoding") != "base64" or not isinstance(entry.get("content"), str):
            raise NoticeToolError("GitHub 返回的 notices.json 内容格式不受支持")
        try:
            raw_bytes = base64.b64decode(entry["content"].encode("ascii"))
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NoticeToolError(f"远端 notices.json 解析失败：{exc}") from exc

        if not isinstance(parsed, dict) or not isinstance(parsed.get("notices"), list):
            raise NoticeToolError("远端 notices.json 结构无效")

        return FeedState(
            initialized=True,
            branch_exists=True,
            file_sha=entry.get("sha"),
            payload=parsed,
            raw_bytes=raw_bytes,
        )

    def _create_orphan_branch(self, encoded: bytes, message: str) -> None:
        text = encoded.decode("utf-8")
        try:
            blob = self.api.json("/git/blobs", "POST", {"content": text, "encoding": "utf-8"})
            tree = self.api.json(
                "/git/trees",
                "POST",
                {
                    "tree": [
                        {
                            "path": FILE,
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob["sha"],
                        }
                    ]
                },
            )
            commit = self.api.json(
                "/git/commits",
                "POST",
                {
                    "message": message,
                    "tree": tree["sha"],
                    "parents": [],
                },
            )
            self.api.json(
                "/git/refs",
                "POST",
                {
                    "ref": f"refs/heads/{BRANCH}",
                    "sha": commit["sha"],
                },
            )
        except ReleaseError as exc:
            raise NoticeToolError(f"初始化远端 {BRANCH} 分支失败：{exc}") from exc

    def save(
        self,
        payload: dict,
        *,
        expected_sha: str | None = None,
        message: str | None = None,
    ) -> FeedState:
        clean, encoded = normalize_payload(payload)
        current = self.load()

        if not current.branch_exists:
            commit_msg = (message or "").strip() or "chore: initialize notices feed"
            self._create_orphan_branch(encoded, commit_msg)
            return self.load()

        if expected_sha is not None and current.file_sha is not None and expected_sha != current.file_sha:
            raise NoticeToolError("远端 notices.json 已被其他操作修改，请先刷新再发布")

        sha_to_use = expected_sha if expected_sha is not None else current.file_sha
        commit_msg = (message or "").strip() or (
            "chore(notices): update notices.json" if sha_to_use else "chore: initialize notices feed"
        )
        body: dict = {
            "message": commit_msg,
            "branch": BRANCH,
            "content": base64.b64encode(encoded).decode("ascii"),
        }
        if sha_to_use:
            body["sha"] = sha_to_use

        try:
            result = self.api.json(f"/contents/{FILE}", "PUT", body)
        except ReleaseError as exc:
            if "HTTP 409" in str(exc):
                raise NoticeToolError("远端 notices.json 版本冲突（HTTP 409），请先刷新再试") from exc
            raise NoticeToolError(f"发布 notices.json 失败：{exc}") from exc

        new_sha = (result or {}).get("content", {}).get("sha")
        return FeedState(
            initialized=True,
            branch_exists=True,
            file_sha=new_sha,
            payload=clean,
            raw_bytes=encoded,
        )

    def check_cdn_sync(self, state: FeedState | None = None) -> dict:
        latest = state or self.load()
        if not latest.initialized:
            return {
                "status": "uninitialized",
                "synced": False,
                "raw_http_status": None,
                "api_count": 0,
                "raw_count": None,
                "detail": "远端 notices 分支尚未初始化，客户端当前保持完全静默。",
            }

        try:
            status_code, raw_bytes = _fetch_raw_cdn(self.repository, opener=self.raw_opener)
        except NoticeToolError as exc:
            return {
                "status": "error",
                "synced": False,
                "raw_http_status": None,
                "api_count": len(latest.payload.get("notices", [])),
                "raw_count": None,
                "detail": str(exc),
            }

        api_notices = latest.payload.get("notices", [])
        if status_code == 404:
            return {
                "status": "pending",
                "synced": False,
                "raw_http_status": 404,
                "api_count": len(api_notices),
                "raw_count": 0,
                "detail": "raw.githubusercontent.com 暂返回 404，CDN 正在同步新分支（通常 1~5 分钟内生效）。",
            }
        if status_code != 200:
            return {
                "status": "error",
                "synced": False,
                "raw_http_status": status_code,
                "api_count": len(api_notices),
                "raw_count": None,
                "detail": f"raw.githubusercontent.com 返回 HTTP {status_code}。",
            }

        try:
            raw_parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {
                "status": "pending",
                "synced": False,
                "raw_http_status": 200,
                "api_count": len(api_notices),
                "raw_count": None,
                "detail": "CDN 返回内容暂不可解析，请稍后再检测。",
            }

        raw_notices = raw_parsed.get("notices") if isinstance(raw_parsed, dict) else None
        synced = raw_parsed == latest.payload
        if synced:
            return {
                "status": "synced",
                "synced": True,
                "raw_http_status": 200,
                "api_count": len(api_notices),
                "raw_count": len(raw_notices) if isinstance(raw_notices, list) else 0,
                "detail": "CDN 已同步到最新版本，现在启动源码版客户端即可看到最新通知效果。",
            }
        return {
            "status": "pending",
            "synced": False,
            "raw_http_status": 200,
            "api_count": len(api_notices),
            "raw_count": len(raw_notices) if isinstance(raw_notices, list) else None,
            "detail": "GitHub API 已保存成功，但 raw.githubusercontent.com CDN 仍为旧缓存（通常 1~5 分钟内刷新）。",
        }


def build_presets(version: str, now_utc: datetime | None = None) -> list[dict]:
    beijing_now = (now_utc or datetime.now(timezone.utc)).astimezone(BEIJING_TZ)
    today = beijing_now.strftime("%Y-%m-%d")
    in_7_days = (beijing_now + timedelta(days=7)).strftime("%Y-%m-%d")
    in_14_days = (beijing_now + timedelta(days=14)).strftime("%Y-%m-%d")
    return [
        {
            "key": "upgrade",
            "name": "升级提醒",
            "notice": {
                "id": f"{today}-upgrade-notice",
                "enabled": True,
                "level": "warning",
                "title": "版本升级提醒",
                "content": f"当前版本（{version} 及之前）部分功能受外部页面调整影响，建议尽快升级到最新版本。",
                "max_version": version,
                "starts_at": today,
                "expires_at": in_14_days,
                "action": {"type": "check_update", "label": "检查更新"},
            },
        },
        {
            "key": "urgent",
            "name": "紧急停用提醒",
            "notice": {
                "id": f"{today}-urgent-notice",
                "enabled": True,
                "level": "danger",
                "title": "紧急异常通知",
                "content": "外部交易平台接口临时变动，相关采集/上报功能暂停使用，请等待修复版本发布后再操作。",
                "max_version": version,
                "starts_at": today,
                "expires_at": in_7_days,
                "action": {"type": "check_update", "label": "检查修复版"},
            },
        },
        {
            "key": "info",
            "name": "常规公告",
            "notice": {
                "id": f"{today}-announcement",
                "enabled": True,
                "level": "info",
                "title": "使用说明公告",
                "content": "这里填写要通知使用者的说明内容，支持多行分段展示。",
                "starts_at": today,
                "expires_at": in_7_days,
            },
        },
    ]


def _render_ui_html(session_token: str, default_version: str, repository: str) -> bytes:
    template = UI_HTML_PATH.read_text(encoding="utf-8")
    bootstrap = {
        "token": session_token,
        "defaultVersion": default_version,
        "repository": repository,
        "branch": BRANCH,
        "file": FILE,
        "maxBytes": MAX_NOTICES_BYTES,
        "maxClientActive": MAX_CLIENT_ACTIVE,
        "presets": build_presets(default_version),
    }
    encoded_bootstrap = json.dumps(bootstrap, ensure_ascii=False).replace("</", "<\\/")
    rendered = template.replace("__NOTICES_BOOTSTRAP_JSON__", encoded_bootstrap)
    return rendered.encode("utf-8")


class NoticeWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, store: NoticeStore, host: str = "127.0.0.1", port: int = 0):
        self.store = store
        self.session_token = secrets.token_urlsafe(24)
        self.default_version = current_app_version()
        self.store_lock = threading.Lock()
        super().__init__((host, port), _NoticeRequestHandler)


class _NoticeRequestHandler(BaseHTTPRequestHandler):
    server: NoticeWebServer

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", data)

    def _verify_api_request(self) -> bool:
        expected_host = f"127.0.0.1:{self.server.server_port}"
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in {expected_host, f"localhost:{self.server.server_port}"}:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "非法 Host 请求头"})
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://{expected_host}", f"http://localhost:{self.server.server_port}"}:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "禁止跨站访问管理台 API"})
            return False
        token = (self.headers.get("X-Notices-Token") or "").strip()
        if not token or not secrets.compare_digest(token, self.server.session_token):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "会话令牌无效，请刷新页面"})
            return False
        return True

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise NoticeToolError("请求体长度无效") from exc
        if length < 0 or length > 256 * 1024:
            raise NoticeToolError("请求体过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NoticeToolError("请求体不是有效的 JSON") from exc
        if not isinstance(data, dict):
            raise NoticeToolError("请求体必须是 JSON 对象")
        return data

    def _enrich_state(self, state: FeedState) -> dict:
        now = datetime.now(timezone.utc)
        out = state.to_dict()
        out["statuses"] = [
            compute_notice_status(item, now) for item in state.payload.get("notices", [])
        ]
        out["server_time_beijing"] = now.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return out

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path in {"/", "/index.html"}:
            html = _render_ui_html(
                self.server.session_token,
                self.server.default_version,
                self.server.store.repository,
            )
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html)
            return

        if not self._verify_api_request():
            return

        try:
            if path == "/api/state":
                with self.server.store_lock:
                    state = self.server.store.load()
                self._send_json(HTTPStatus.OK, {"ok": True, "state": self._enrich_state(state)})
                return
            if path == "/api/cdn-status":
                with self.server.store_lock:
                    cdn = self.server.store.check_cdn_sync()
                self._send_json(HTTPStatus.OK, {"ok": True, "cdn": cdn})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
        except NoticeToolError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"内部错误：{exc}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_api_request():
            return
        path = urlsplit(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/preview":
                payload = body.get("payload")
                version = str(body.get("version") or self.server.default_version).strip()
                clean, encoded = normalize_payload(payload)
                preview = build_dialog_preview(clean, version)
                now = datetime.now(timezone.utc)
                statuses = [compute_notice_status(item, now) for item in clean["notices"]]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "preview": preview,
                        "statuses": statuses,
                        "byte_size": len(encoded),
                        "formatted_json": encoded.decode("utf-8"),
                    },
                )
                return

            if path == "/api/init":
                with self.server.store_lock:
                    current = self.server.store.load()
                    if current.initialized:
                        state = current
                    else:
                        empty_payload = {"schema_version": SCHEMA_VERSION, "notices": []}
                        state = self.server.store.save(
                            empty_payload,
                            expected_sha=current.file_sha,
                            message="chore: initialize notices feed",
                        )
                self._send_json(HTTPStatus.OK, {"ok": True, "state": self._enrich_state(state)})
                return

            if path == "/api/save":
                payload = body.get("payload")
                expected_sha = body.get("expected_sha")
                message = body.get("message")
                with self.server.store_lock:
                    state = self.server.store.save(
                        payload,
                        expected_sha=expected_sha if isinstance(expected_sha, str) else None,
                        message=message if isinstance(message, str) else None,
                    )
                    cdn = self.server.store.check_cdn_sync(state)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "state": self._enrich_state(state), "cdn": cdn},
                )
                return

            if path == "/api/shutdown":
                self._send_json(HTTPStatus.OK, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
        except NoticeToolError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"内部错误：{exc}"})


def _cmd_serve(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    server = NoticeWebServer(store, host="127.0.0.1", port=args.port)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"紧急通知管理台已启动：{url}")
    print(f"目标仓库：{args.repo}（分支：{BRANCH}，文件：{FILE}）")
    print("按 Ctrl+C 或在网页右上角点击「关闭服务」即可退出。")
    if not args.no_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n管理台已停止。")
    finally:
        server.server_close()
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    if args.json:
        print(json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
        return 0
    if not state.initialized:
        print(f"远端 {BRANCH} 分支尚未初始化（branch_exists={state.branch_exists}）。")
        print("可运行 `python tools/notices.py init` 或通过网页管理台一键初始化。")
        return 0
    notices = state.payload.get("notices", [])
    print(f"仓库：{args.repo} @ {BRANCH}（共 {len(notices)} 条，{len(state.raw_bytes)} 字节）")
    if not notices:
        print("当前没有任何通知（客户端静默）。")
        return 0
    for idx, item in enumerate(notices, start=1):
        status = compute_notice_status(item)["label"]
        ver = f"{item.get('min_version', '*')}..{item.get('max_version', '*')}"
        window = f"{item.get('starts_at', '*')} ~ {item.get('expires_at', '*')}"
        print(f"{idx}. [{status}][{item.get('level', 'info')}] {item.get('id')} — {item.get('title')}")
        print(f"   版本: {ver} | 时间: {window}")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    if state.initialized:
        print(f"远端 {BRANCH} 分支已存在且包含 {FILE}（共 {len(state.payload.get('notices', []))} 条）。")
        return 0
    saved = store.save({"schema_version": SCHEMA_VERSION, "notices": []}, message="chore: initialize notices feed")
    print(f"已初始化远端 {BRANCH} 分支并写入空 {FILE}（SHA: {saved.file_sha}）。")
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    notices = list(state.payload.get("notices", []))
    entry: dict = {
        "enabled": not args.disabled,
        "level": args.level,
        "title": args.title,
        "content": args.content,
    }
    if args.id:
        entry["id"] = args.id
    if args.min_version:
        entry["min_version"] = args.min_version
    if args.max_version:
        entry["max_version"] = args.max_version
    if args.starts_at:
        entry["starts_at"] = args.starts_at
    if args.expires_at:
        entry["expires_at"] = args.expires_at
    if args.action_type:
        action: dict = {"type": args.action_type}
        if args.action_label:
            action["label"] = args.action_label
        if args.action_url:
            action["url"] = args.action_url
        entry["action"] = action

    notices.append(entry)
    payload = {"schema_version": SCHEMA_VERSION, "notices": notices}
    saved = store.save(
        payload,
        expected_sha=state.file_sha,
        message=args.message or f"chore(notices): add {entry.get('id') or entry['title'][:32]}",
    )
    created_id = saved.payload["notices"][-1]["id"]
    print(f"已发布通知 {created_id}（当前共 {len(saved.payload['notices'])} 条）。")
    return 0


def _cmd_toggle(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    if not state.initialized:
        raise NoticeToolError(f"远端 {BRANCH} 分支尚未初始化")
    notices = [dict(item) for item in state.payload.get("notices", [])]
    matched = False
    for item in notices:
        if item.get("id") == args.id:
            item["enabled"] = bool(args.enable)
            matched = True
            break
    if not matched:
        raise NoticeToolError(f"未找到 ID 为 {args.id} 的通知")
    action_word = "enable" if args.enable else "disable"
    store.save(
        {"schema_version": SCHEMA_VERSION, "notices": notices},
        expected_sha=state.file_sha,
        message=f"chore(notices): {action_word} {args.id}",
    )
    print(f"已{'启用' if args.enable else '停用'}通知 {args.id}。")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    if not state.initialized:
        raise NoticeToolError(f"远端 {BRANCH} 分支尚未初始化")
    notices = [item for item in state.payload.get("notices", []) if item.get("id") != args.id]
    if len(notices) == len(state.payload.get("notices", [])):
        raise NoticeToolError(f"未找到 ID 为 {args.id} 的通知")
    store.save(
        {"schema_version": SCHEMA_VERSION, "notices": notices},
        expected_sha=state.file_sha,
        message=f"chore(notices): remove {args.id}",
    )
    print(f"已删除通知 {args.id}（剩余 {len(notices)} 条）。")
    return 0


def _cmd_clear(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    if not state.initialized:
        print(f"远端 {BRANCH} 分支尚未初始化，无需清空。")
        return 0
    store.save(
        {"schema_version": SCHEMA_VERSION, "notices": []},
        expected_sha=state.file_sha,
        message="chore(notices): clear all notices",
    )
    print("已清空全部通知。")
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    state = store.load()
    version = args.version or current_app_version()
    result = build_dialog_preview(state.payload, version)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    dialog = result["dialog"]
    if not dialog:
        print(f"版本 {version} 当前无命中通知（启动时静默）。")
        return 0
    print(f"版本 {version} 命中 {result['matched_count']} 条通知（级别：{dialog['tone']}）：")
    print(f"标题：{dialog['title']}")
    print("正文：")
    print(dialog["message"])
    print("按钮：" + " / ".join(btn["label"] for btn in dialog["buttons"]))
    return 0


def parse_version_range(raw: str | None) -> tuple[str | None, str | None]:
    """Parse concise version range expressions for workflow_dispatch forms.

    Supported forms:
      - "" -> (None, None)
      - "<=1.0.4" -> (None, "1.0.4")
      - ">=1.0.0" -> ("1.0.0", None)
      - "1.0.0..1.0.4" / "1.0.0~1.0.4" / "1.0.0-1.0.4" -> ("1.0.0", "1.0.4")
      - "1.0.4" -> ("1.0.4", "1.0.4")
    """
    text = (raw or "").strip()
    if not text:
        return None, None
    if text.startswith("<="):
        ver = text[2:].strip()
        try:
            version_parts(ver)
        except ValueError as exc:
            raise NoticeToolError(f"版本范围格式无效：{text}") from exc
        return None, ver
    if text.startswith(">="):
        ver = text[2:].strip()
        try:
            version_parts(ver)
        except ValueError as exc:
            raise NoticeToolError(f"版本范围格式无效：{text}") from exc
        return ver, None
    for sep in ("..", "~", "-"):
        if sep in text:
            left, right = (part.strip() for part in text.split(sep, 1))
            if not left and not right:
                raise NoticeToolError(f"版本范围格式无效：{text}")
            if left:
                try:
                    version_parts(left)
                except ValueError as exc:
                    raise NoticeToolError(f"最低版本格式无效：{left}") from exc
            if right:
                try:
                    version_parts(right)
                except ValueError as exc:
                    raise NoticeToolError(f"最高版本格式无效：{right}") from exc
            return (left or None), (right or None)
    try:
        version_parts(text)
    except ValueError as exc:
        raise NoticeToolError(
            f"版本范围格式无效：{text}（示例：<=1.0.4、>=1.0.0、1.0.0..1.0.4 或 1.0.4）"
        ) from exc
    return text, text


def unescape_dispatch_content(raw: str | None) -> str:
    """Convert literal `\\n` entered in single-line GitHub form inputs to newlines."""
    text = raw or ""
    if "\\n" not in text:
        return text
    placeholder = "\x00LITERAL_BACKSLASH_N\x00"
    return text.replace("\\\\n", placeholder).replace("\\n", "\n").replace(placeholder, "\\n")


def _format_dispatch_summary(
    operation: str,
    headline: str,
    state: FeedState,
    preview: dict,
    cdn: dict,
) -> str:
    lines = [
        "## 紧急通知操作结果",
        "",
        f"- **执行动作**：`{operation}`",
        f"- **结果**：{headline}",
        f"- **分支状态**：{'已初始化' if state.initialized else '未初始化'}（`{BRANCH}/{FILE}`，{len(state.raw_bytes)} 字节）",
        f"- **CDN 状态**：`{cdn['status']}` — {cdn['detail']}",
        "",
    ]
    notices = state.payload.get("notices", [])
    if notices:
        lines.extend([
            "### 当前远端通知列表",
            "",
            "| ID | 状态 | 级别 | 标题 | 版本范围 | 时间窗口 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for item in notices:
            st = compute_notice_status(item)["label"]
            ver = f"{item.get('min_version', '*')} ~ {item.get('max_version', '*')}"
            win = f"{item.get('starts_at', '*')} ~ {item.get('expires_at', '*')}"
            safe_title = str(item.get("title", "")).replace("|", "\\|")
            safe_id = str(item.get("id", "")).replace("|", "\\|")
            lines.append(f"| `{safe_id}` | {st} | `{item.get('level', 'info')}` | {safe_title} | {ver} | {win} |")
        lines.append("")
    else:
        lines.append("当前没有任何通知（客户端启动将保持静默）。\n")

    dialog = preview.get("dialog")
    lines.append(f"### 客户端弹窗预览（模拟版本 `{preview['version']}`）")
    lines.append("")
    if dialog:
        lines.append(f"- **合并级别**：`{dialog['tone']}`（共命中 {preview['matched_count']} 条）")
        lines.append(f"- **标题**：{dialog['title']}")
        lines.append(f"- **按钮**：{' / '.join(b['label'] for b in dialog['buttons'])}")
        lines.append("")
        lines.append("```text")
        lines.append(dialog["message"])
        lines.append("```")
    else:
        lines.append(f"版本 `{preview['version']}` 当前无命中通知（启动静默）。")
    lines.append("")
    return "\n".join(lines)


def run_dispatch(
    store: NoticeStore,
    env: Mapping[str, str],
    *,
    summary_path: Path | None = None,
    preview_version: str | None = None,
) -> dict:
    op = (env.get("NOTICE_OPERATION") or "list").strip().lower()
    valid_ops = {"add", "replace_all", "disable", "enable", "remove", "clear", "list", "init"}
    if op not in valid_ops:
        raise NoticeToolError(f"不支持的操作类型：{op}")

    state = store.load()
    headline = ""

    if op == "list":
        headline = f"共读取到 {len(state.payload.get('notices', []))} 条通知。"
    elif op == "init":
        if state.initialized:
            headline = f"远端 {BRANCH} 分支已存在，保留现有 {len(state.payload.get('notices', []))} 条通知。"
        else:
            state = store.save(
                {"schema_version": SCHEMA_VERSION, "notices": []},
                message="chore: initialize notices feed",
            )
            headline = f"已初始化远端 {BRANCH} 分支并写入空 {FILE}。"
    elif op in {"add", "replace_all"}:
        title = (env.get("NOTICE_TITLE") or "").strip()
        content = unescape_dispatch_content(env.get("NOTICE_CONTENT"))
        if not title:
            raise NoticeToolError("新增或覆盖通知时必须填写标题（title）")
        if not content.strip():
            raise NoticeToolError("新增或覆盖通知时必须填写正文（content）")

        entry: dict = {
            "enabled": True,
            "level": (env.get("NOTICE_LEVEL") or "warning").strip().lower() or "warning",
            "title": title,
            "content": content,
        }
        notice_id = (env.get("NOTICE_ID") or "").strip()
        if notice_id:
            entry["id"] = notice_id
        min_ver, max_ver = parse_version_range(env.get("NOTICE_VERSION_RANGE"))
        if min_ver:
            entry["min_version"] = min_ver
        if max_ver:
            entry["max_version"] = max_ver
        expires_at = (env.get("NOTICE_EXPIRES_AT") or "").strip()
        if expires_at:
            entry["expires_at"] = expires_at
        action_type = (env.get("NOTICE_ACTION_TYPE") or "none").strip().lower()
        if action_type and action_type != "none":
            action: dict = {"type": action_type}
            action_label = (env.get("NOTICE_ACTION_LABEL") or "").strip()
            if action_label:
                action["label"] = action_label
            action_url = (env.get("NOTICE_ACTION_URL") or "").strip()
            if action_type == "url":
                action["url"] = action_url
            entry["action"] = action

        existing = [] if op == "replace_all" else list(state.payload.get("notices", []))
        existing.append(entry)
        commit_msg = (
            f"chore(notices): replace notices via workflow ({entry.get('id') or title[:32]})"
            if op == "replace_all"
            else f"chore(notices): add notice via workflow ({entry.get('id') or title[:32]})"
        )
        state = store.save(
            {"schema_version": SCHEMA_VERSION, "notices": existing},
            expected_sha=state.file_sha,
            message=commit_msg,
        )
        created_id = state.payload["notices"][-1]["id"]
        verb = "已覆盖为单条通知" if op == "replace_all" else "已新增并发布通知"
        headline = f"{verb} `{created_id}`（当前共 {len(state.payload['notices'])} 条）。"
    elif op in {"disable", "enable"}:
        target_id = (env.get("NOTICE_ID") or "").strip()
        if not target_id:
            raise NoticeToolError(f"{op} 操作必须填写通知 ID（notice_id）")
        if not state.initialized:
            raise NoticeToolError(f"远端 {BRANCH} 分支尚未初始化")
        notices = [dict(item) for item in state.payload.get("notices", [])]
        matched = False
        for item in notices:
            if item.get("id") == target_id:
                item["enabled"] = op == "enable"
                matched = True
                break
        if not matched:
            raise NoticeToolError(f"未找到 ID 为 {target_id} 的通知")
        state = store.save(
            {"schema_version": SCHEMA_VERSION, "notices": notices},
            expected_sha=state.file_sha,
            message=f"chore(notices): {op} {target_id} via workflow",
        )
        headline = f"已{'启用' if op == 'enable' else '停用'}通知 `{target_id}`。"
    elif op == "remove":
        target_id = (env.get("NOTICE_ID") or "").strip()
        if not target_id:
            raise NoticeToolError("remove 操作必须填写通知 ID（notice_id）")
        if not state.initialized:
            raise NoticeToolError(f"远端 {BRANCH} 分支尚未初始化")
        old_items = state.payload.get("notices", [])
        notices = [item for item in old_items if item.get("id") != target_id]
        if len(notices) == len(old_items):
            raise NoticeToolError(f"未找到 ID 为 {target_id} 的通知")
        state = store.save(
            {"schema_version": SCHEMA_VERSION, "notices": notices},
            expected_sha=state.file_sha,
            message=f"chore(notices): remove {target_id} via workflow",
        )
        headline = f"已删除通知 `{target_id}`（剩余 {len(notices)} 条）。"
    elif op == "clear":
        if not state.initialized:
            headline = f"远端 {BRANCH} 分支尚未初始化，无需清空。"
        else:
            state = store.save(
                {"schema_version": SCHEMA_VERSION, "notices": []},
                expected_sha=state.file_sha,
                message="chore(notices): clear all notices via workflow",
            )
            headline = "已清空全部通知。"

    version = (preview_version or current_app_version()).strip()
    preview = build_dialog_preview(state.payload, version)
    cdn = store.check_cdn_sync(state)
    summary_md = _format_dispatch_summary(op, headline, state, preview, cdn)
    if summary_path is not None:
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write(summary_md)

    return {
        "operation": op,
        "headline": headline,
        "state": state.to_dict(),
        "preview": preview,
        "cdn": cdn,
        "summary_markdown": summary_md,
    }


def _cmd_dispatch(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    summary_env = (os.getenv("GITHUB_STEP_SUMMARY") or "").strip()
    summary_path = Path(summary_env) if summary_env else None
    result = run_dispatch(store, os.environ, summary_path=summary_path, preview_version=args.version)
    print(result["headline"])
    print(f"CDN 状态：{result['cdn']['status']} | {result['cdn']['detail']}")
    return 0


def _cmd_cdn_status(args: argparse.Namespace) -> int:
    store = NoticeStore.from_env(repository=args.repo)
    cdn = store.check_cdn_sync()
    if args.json:
        print(json.dumps(cdn, ensure_ascii=False, indent=2))
        return 0
    print(f"CDN 状态：{cdn['status']} | {cdn['detail']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="管理 GitHub `notices` 分支的客户端启动通知（命令行 + 本地可视化管理台）。"
    )
    parser.add_argument("--repo", default=REPOSITORY, help=f"GitHub 仓库（默认 {REPOSITORY}）")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地可视化网页管理台")
    p_serve.add_argument("--port", type=int, default=0, help="本地监听端口（默认自动分配）")
    p_serve.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    p_serve.set_defaults(func=_cmd_serve)

    p_list = sub.add_parser("list", help="列出远端 notices.json 里的通知")
    p_list.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_list.set_defaults(func=_cmd_list)

    p_init = sub.add_parser("init", help="初始化远端 notices 孤儿分支并写入空配置")
    p_init.set_defaults(func=_cmd_init)

    p_add = sub.add_parser("add", help="新增一条通知并发布到远端 notices 分支")
    p_add.add_argument("--title", required=True, help="通知标题（单行，最多 120 字）")
    p_add.add_argument("--content", required=True, help="通知正文（支持换行，最多 2000 字）")
    p_add.add_argument("--id", help="通知 ID（可选，不填自动生成）")
    p_add.add_argument("--level", choices=VALID_LEVELS, default="info", help="通知级别")
    p_add.add_argument("--disabled", action="store_true", help="创建为停用状态")
    p_add.add_argument("--min-version", help="最低生效版本（闭区间，如 1.0.0）")
    p_add.add_argument("--max-version", help="最高生效版本（闭区间，如 1.0.4）")
    p_add.add_argument("--starts-at", help="生效开始时间（北京时间，如 2027-01-01 或 2027-01-01 09:00）")
    p_add.add_argument("--expires-at", help="生效截止时间（北京时间，如 2027-01-15）")
    p_add.add_argument("--action-type", choices=("check_update", "url"), help="可选动作按钮类型")
    p_add.add_argument("--action-label", help="可选动作按钮文字")
    p_add.add_argument("--action-url", help="当 action-type=url 时必填的 https:// 链接")
    p_add.add_argument("--message", help="自定义提交说明")
    p_add.set_defaults(func=_cmd_add)

    p_toggle = sub.add_parser("toggle", help="启用或停用指定 ID 的通知")
    p_toggle.add_argument("--id", required=True, help="通知 ID")
    mode = p_toggle.add_mutually_exclusive_group(required=True)
    mode.add_argument("--enable", action="store_true", help="启用通知")
    mode.add_argument("--disable", action="store_true", help="停用通知")
    p_toggle.set_defaults(func=_cmd_toggle)

    p_remove = sub.add_parser("remove", help="删除指定 ID 的通知")
    p_remove.add_argument("--id", required=True, help="通知 ID")
    p_remove.set_defaults(func=_cmd_remove)

    p_clear = sub.add_parser("clear", help="清空全部通知")
    p_clear.set_defaults(func=_cmd_clear)

    p_preview = sub.add_parser("preview", help="模拟指定版本号启动时看到的客户端弹窗")
    p_preview.add_argument("--version", help="模拟客户端版本号（默认读取当前源码版本）")
    p_preview.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_preview.set_defaults(func=_cmd_preview)

    p_cdn = sub.add_parser("cdn-status", help="检测 raw.githubusercontent.com CDN 是否已同步到最新配置")
    p_cdn.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_cdn.set_defaults(func=_cmd_cdn_status)

    p_dispatch = sub.add_parser("dispatch", help="从 GitHub Actions workflow_dispatch 环境变量执行通知管理")
    p_dispatch.add_argument("--version", help="摘要预览使用的模拟版本号（默认当前源码版本）")
    p_dispatch.set_defaults(func=_cmd_dispatch)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except NoticeToolError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
