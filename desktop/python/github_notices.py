"""GitHub-backed startup announcements for the Python compatibility service."""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
import json
import ssl
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

from github_update import REPOSITORY, version_parts

BRANCH = "notices"
FILE = "notices.json"
MAX_NOTICES_BYTES = 64 * 1024
MAX_NOTICES_COUNT = 10
MAX_ID_CHARS = 80
MAX_TITLE_CHARS = 120
MAX_CONTENT_CHARS = 2000
MAX_LABEL_CHARS = 32
MAX_URL_CHARS = 2048
CHECK_TIMEOUT = 8
BEIJING_TZ = timezone(timedelta(hours=8))
TRUSTED_FETCH_HOSTS = frozenset({
    "raw.githubusercontent.com",
    "api.github.com",
    "github.com",
})


class NoticeError(ValueError):
    pass


def _sanitize_single_line(raw: str, max_chars: int) -> str:
    collapsed = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    return collapsed[:max_chars]


def _sanitize_multiline(raw: str, max_chars: int) -> str:
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    return normalized[:max_chars]


def parse_timestamp(raw: str, *, end_of_day: bool = False) -> datetime | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    # RFC3339 with explicit Z or offset
    iso_candidate = trimmed[:-1] + "+00:00" if trimmed.endswith(("Z", "z")) else trimmed
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ):
        try:
            naive = datetime.strptime(trimmed, fmt)
            return naive.replace(tzinfo=BEIJING_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        date_only = datetime.strptime(trimmed, "%Y-%m-%d").date()
        clock = dt_time(23, 59, 59) if end_of_day else dt_time(0, 0, 0)
        return datetime.combine(date_only, clock, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    except ValueError:
        return None


def validate_action_url(raw: str) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if (
        not trimmed
        or len(trimmed) > MAX_URL_CHARS
        or "\\" in trimmed
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in trimmed)
    ):
        return None
    try:
        parts = urlsplit(trimmed)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return None
    host = (parts.hostname or "").strip()
    if not host or any(ch.isspace() or ord(ch) < 32 for ch in host):
        return None
    return trimmed, host


def _parse_action(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    kind = value.get("type")
    if not isinstance(kind, str):
        return None
    kind_norm = kind.strip().lower()
    raw_label = value.get("label")
    label = (
        _sanitize_single_line(raw_label, MAX_LABEL_CHARS)
        if isinstance(raw_label, str)
        else ""
    )
    if kind_norm == "check_update":
        return {"type": "check_update", "label": label or "检查更新"}
    if kind_norm == "url":
        validated = validate_action_url(value.get("url", ""))
        if validated is None:
            return None
        url, host = validated
        return {
            "type": "url",
            "label": label or "查看详情",
            "url": url,
            "host": host,
        }
    return None


def parse_notices(
    raw: bytes,
    current_version: str,
    now: datetime | None = None,
) -> list[dict]:
    current = version_parts(current_version)
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NoticeError("通知配置不是有效的 JSON") from exc
    if not isinstance(data, dict):
        raise NoticeError("通知配置格式无效")
    if "schema_version" in data:
        schema = data["schema_version"]
        if isinstance(schema, bool) or schema != 1:
            return []
    items = data.get("notices")
    if not isinstance(items, list):
        raise NoticeError("通知列表格式无效")

    active: list[dict] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool) or not enabled:
            continue

        min_raw = item.get("min_version")
        if min_raw is not None:
            if not isinstance(min_raw, str):
                continue
            min_str = min_raw.strip()
            if min_str:
                try:
                    if current < version_parts(min_str):
                        continue
                except ValueError:
                    continue

        max_raw = item.get("max_version")
        if max_raw is not None:
            if not isinstance(max_raw, str):
                continue
            max_str = max_raw.strip()
            if max_str:
                try:
                    if current > version_parts(max_str):
                        continue
                except ValueError:
                    continue

        starts_raw = item.get("starts_at")
        if starts_raw is not None:
            if not isinstance(starts_raw, str):
                continue
            if starts_raw.strip():
                starts_at = parse_timestamp(starts_raw, end_of_day=False)
                if starts_at is None or now_utc < starts_at:
                    continue

        expires_raw = item.get("expires_at")
        if expires_raw is not None:
            if not isinstance(expires_raw, str):
                continue
            if expires_raw.strip():
                expires_at = parse_timestamp(expires_raw, end_of_day=True)
                if expires_at is None or now_utc > expires_at:
                    continue

        title_raw = item.get("title")
        content_raw = item.get("content")
        if not isinstance(title_raw, str) or not isinstance(content_raw, str):
            continue
        title = _sanitize_single_line(title_raw, MAX_TITLE_CHARS)
        content = _sanitize_multiline(content_raw, MAX_CONTENT_CHARS)
        if not title or not content:
            continue

        id_raw = item.get("id")
        notice_id = (
            _sanitize_single_line(id_raw, MAX_ID_CHARS)
            if isinstance(id_raw, str)
            else ""
        ) or f"notice-{idx + 1}"

        level_raw = item.get("level")
        level_norm = level_raw.strip().lower() if isinstance(level_raw, str) else "info"
        level = level_norm if level_norm in {"info", "warning", "danger"} else "info"

        entry: dict = {
            "id": notice_id,
            "level": level,
            "title": title,
            "content": content,
        }
        action = _parse_action(item.get("action"))
        if action is not None:
            entry["action"] = action
        active.append(entry)
        if len(active) >= MAX_NOTICES_COUNT:
            break

    return active


def _trusted_fetch_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and not parts.username
        and not parts.password
        and parts.port is None
        and not parts.fragment
        and (parts.hostname or "").lower() in TRUSTED_FETCH_HOSTS
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_limited(response, limit: int) -> bytes:
    chunks = []
    total = 0
    while True:
        block = response.read(8192)
        if not block:
            break
        total += len(block)
        if total > limit:
            raise NoticeError("网络响应超过大小限制")
        chunks.append(block)
    return b"".join(chunks)


def _fetch_url(
    url: str,
    current_version: str,
    *,
    api_raw: bool = False,
    opener=None,
) -> tuple[int, bytes]:
    if opener is None:
        opener = urllib.request.build_opener(
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )
    target = url
    for _ in range(5):
        if not _trusted_fetch_url(target):
            raise NoticeError("通知服务重定向地址不受信任")
        headers = {
            "User-Agent": f"ElectricityToolbox/{current_version}",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        }
        if api_raw or urlsplit(target).hostname == "api.github.com":
            headers["Accept"] = "application/vnd.github.raw+json"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        request = urllib.request.Request(target, headers=headers, method="GET")
        try:
            with opener.open(request, timeout=CHECK_TIMEOUT) as response:
                status = getattr(response, "status", 200)
                body = _read_limited(response, MAX_NOTICES_BYTES) if status == 200 else b""
                return status, body
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308}:
                location = exc.headers.get("Location")
                if not location:
                    raise NoticeError("通知服务重定向地址无效") from exc
                target = urljoin(target, location)
                continue
            return exc.code, b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NoticeError("无法连接通知服务") from exc
    raise NoticeError("通知服务重定向次数过多")


def fetch_notices(
    current_version: str,
    *,
    opener=None,
    now: datetime | None = None,
) -> list[dict]:
    version_parts(current_version)
    primary = f"https://raw.githubusercontent.com/{REPOSITORY}/{BRANCH}/{FILE}"
    fallback = f"https://api.github.com/repos/{REPOSITORY}/contents/{FILE}?ref={BRANCH}"

    primary_error: str | None = None
    try:
        status, body = _fetch_url(primary, current_version, api_raw=False, opener=opener)
        if status == 200:
            return parse_notices(body, current_version, now=now)
        if status == 404:
            return []
        primary_error = f"通知服务返回状态 {status}"
    except NoticeError as exc:
        primary_error = str(exc)

    try:
        status, body = _fetch_url(fallback, current_version, api_raw=True, opener=opener)
        if status == 200:
            return parse_notices(body, current_version, now=now)
        if status == 404:
            return []
        raise NoticeError(f"{primary_error}；备用地址返回状态 {status}")
    except NoticeError as exc:
        raise NoticeError(f"{primary_error}；{exc}") from exc
