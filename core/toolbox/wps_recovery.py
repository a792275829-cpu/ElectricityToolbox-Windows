"""Local write-ahead checkpoint for the desktop WPS writer. No cell values or URLs stored."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
from uuid import uuid4
from urllib.parse import urlsplit

from shared.auth.credentials import write_private_json
from shared.common.platform import directory_lock
from shared.common.storage import data_path
from shared.wps.config import normalize_runtime_config


def _path(paths):
    return data_path(paths.workspace / ".toolbox" / "wps-pending.json")


@contextmanager
def write_lock(paths):
    if paths is None:
        yield
        return
    folder = _path(paths).parent
    folder.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(directory_lock(folder))
        except BlockingIOError as exc:
            raise ValueError("WPS 写入或核对正在进行，请等待该操作结束。") from exc
        yield


def read_pending(paths):
    if paths is None:  # In-memory callers without a workspace
        return None
    try:
        data = json.loads(_path(paths).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not data.get("revision") or not data.get("targets"):
        raise ValueError("WPS 写入记录异常，请先人工核对目标表格。")
    return data


def finish_pending(paths, revision):
    current = read_pending(paths)
    if not current or current["revision"] != revision:
        raise ValueError("写入记录已变化，请刷新后重新核对。")
    _path(paths).unlink()


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _display_name(text, url, fallback=""):
    return fallback if "://" in text or text.startswith("//") or text == url else text


def label(config, url):
    title = _display_name(config.get("document_titles", {}).get(url, ""), url)
    return " · ".join(filter(None, (title, urlsplit(url).hostname, _digest(url)[:8])))


def targets_for(config, indexes):
    targets = {}
    for index in indexes:
        if index < 0 or index >= len(config["configs"]):
            raise ValueError("配置序号超出范围")
        row = config["configs"][index]
        url = row["kdocs_url"]
        target = targets.setdefault(
            url,
            dict(
                label=label(config, url),
                state="pending",
                keys=[],
                names=[],
                ranges=[],
            ),
        )
        target["keys"].append(_digest(row))
        target["names"].append(_display_name(row["name"], url, f"配置 {index + 1}"))
        target["ranges"].extend(
            f'{r["target_sheet"]}!{r["target_start"]}:{r["target_end"]}'
            for r in row["regions"]
        )
    return targets


def describe_target(target):
    return f'{target["label"]}（配置：{"、".join(target["names"])}）'


def describe_write(p):
    if not p.get("config"):
        return ""
    config = normalize_runtime_config(json.loads(p["config"]))
    targets = targets_for(config, [int(i) - 1 for i in p["selected_indexes"].split(",")])
    return "\n".join(
        f'{describe_target(t)}：{"、".join(t["ranges"])}' for t in targets.values()
    )


def recovery_view(paths, raw):
    pending = read_pending(paths)
    if not pending:
        return None
    indexes = {}
    for index, row in enumerate(normalize_runtime_config(raw)["configs"]):
        indexes.setdefault(_digest(row), []).append(index)
    for target in pending["targets"]:
        matches = [indexes.get(key, []) for key in target.pop("keys")]
        target["indexes"] = [m[0] for m in matches] if all(len(m) == 1 for m in matches) else []
    return pending


def plan_write(paths, targets, operation):
    pending = read_pending(paths)
    if not pending:
        if "revision" in operation:
            raise ValueError("上次写入已结束，不能重复提交。")
        return dict(targets=list(targets.values()))
    if pending["revision"] != operation.get("revision"):
        raise ValueError("上次写入尚未核对，请返回 WPS 写入工具查看各目标结果。")
    for url, target in targets.items():
        matches = [t for t in pending["targets"] if sorted(t["keys"]) == sorted(target["keys"])]
        if len(matches) != 1 or matches[0]["state"] not in ("pending", "unknown"):
            raise ValueError("目标已完成或配置已变化，已阻止重复写入。")
        if matches[0]["state"] == "unknown" and operation.get("reviewed") is not True:
            raise ValueError("写入结果不明，请人工核对在线表格后再确认。")
        targets[url] = matches[0]
    return pending


def checkpoint(paths, batch, target, state):
    target["state"] = state
    save_pending(paths, batch)


def save_pending(paths, batch):
    batch["revision"] = uuid4().hex
    if paths is not None:
        write_private_json(_path(paths), batch)
