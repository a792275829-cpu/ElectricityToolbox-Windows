"""Headless adapters for desktop hosts; business execution stays in ToolboxService."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import webbrowser

from shared.auth.credentials import CredentialStore, write_private_json
from shared.common.dates import clearing_file_date, normalize_date_input, parse_date_input
from shared.common.file_dialogs import FileDialogState
from shared.common.platform import BrowserAppWindow
from shared.auth.qingneng_login import LoginError, verify_credentials
from shared.common.redaction import redact
from shared.common.storage import data_path
from shared.common.version import application_version
from .file_rules import (
    default_output_for_pdf, find_workbook_for_day, read_market_report_date, read_pdf_date,
)
from .runtime import load_module

WINDOWS_RELEASES_PREFIXES = (
    "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases",
    "https://github.com/a792275829-cpu/electricity_toolbox-Windows/releases",
)


def _valid_releases_url(url: str) -> bool:
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    if "\\" in url or "?" in url or "#" in url:
        return False
    rest = None
    for prefix in WINDOWS_RELEASES_PREFIXES:
        if url.startswith(prefix):
            rest = url[len(prefix):]
            break
    if rest is None or (rest and not rest.startswith("/")):
        return False
    lower = rest.lower()
    if "%2e" in lower or "%2f" in lower or "%5c" in lower:
        return False
    return not any(seg in {".", ".."} for seg in rest.split("/"))


def review_folder_for_day(day: date) -> Path:
    review = day + timedelta(days=1)
    return Path.home() / "Desktop/复盘" / f"{review.month}-{review.day}"


def daily_clearing_context(value, files, downloads_dir=None):
    day = parse_date_input(str(value))
    if not isinstance(files, dict) or any(key not in {"d", "d1", "d2"} for key in files):
        raise ValueError("清分文件须对应 D、D-1 或 D-2")
    dates = {key: day - timedelta(days=offset) for offset, key in enumerate(("d", "d1", "d2"))}
    matched = {}
    for key, target in dates.items():
        explicit = files.get(key)
        if explicit:
            path = Path(explicit).expanduser().resolve()
            if path.name.startswith("~$") or path.suffix.lower() != ".xlsx" or not path.is_file():
                raise ValueError(f"{target}：请选择有效的清分 Excel")
            if clearing_file_date(path) != target:
                raise ValueError(f"{path.name}：文件名日期应为 {target}")
        else:
            path = find_workbook_for_day(target, downloads_dir)
        matched[key] = str(path) if path else ""
    return dict(
        dates={key: target.isoformat() for key, target in dates.items()},
        files=matched,
        review_dir=str(review_folder_for_day(day)),
    )


class AccountVerifier:
    """Non-GUI account verification state using the shared Qingneng verifier."""

    def __init__(self, store: CredentialStore):
        self.store = store
        self.lock = threading.RLock()
        self.cancel_event = None
        self.thread = None
        self.generation = 0
        self.last_attempt = None
        self.state = dict(text="填写账号密码后自动保存", kind="neutral", running=False, retry=False)

    def cancel(self):
        with self.lock:
            self.generation += 1
            if self.cancel_event:
                self.cancel_event.set()
            self.state = dict(text="验证已停止，可重试", kind="neutral", running=False, retry=True)
        return self.status()

    def status(self):
        with self.lock:
            return dict(self.state)

    def start(self):
        with self.lock:
            saved = self.store.load()
            pair = saved.get("username", ""), saved.get("password", "")
            revision = saved.get("revision", "")
            if not all(pair):
                return self.status()
            if self.thread and self.thread.is_alive() and not self.cancel_event.is_set():
                return self.status()
            if self.last_attempt and self.last_attempt[0] == revision and time.monotonic() - self.last_attempt[1] < 10:
                self.state.update(text="操作过于频繁，请间隔10秒后重试", retry=True)
                return self.status()
            self.generation += 1
            generation = self.generation
            cancel = self.cancel_event = threading.Event()
            self.last_attempt = revision, time.monotonic()
            self.state = dict(text="正在验证账号…", kind="pending", running=True, retry=False)

            def run():
                try:
                    verify_credentials(*pair, cancel_event=cancel, timeout_seconds=20)
                    result = dict(text="✓ 账号有效", kind="valid", running=False, retry=False)
                except LoginError as exc:
                    messages = {
                        "credentials": "✗ 账号或密码错误",
                        "network": "✗ 连接失败，请重试",
                        "server": "✗ 登录服务暂不可用，请重试",
                        "verification": "⚠ 需要人工验证",
                        "timeout": "✗ 验证超时，请重试",
                    }
                    result = dict(
                        text=messages.get(exc.kind, "✗ 暂未确认账号有效，请重试"),
                        kind="manual" if exc.kind == "verification" else "error",
                        running=False,
                        retry=exc.kind != "verification",
                    )
                except Exception:
                    result = dict(text="✗ 暂未确认账号有效，请重试", kind="error", running=False, retry=True)
                with self.lock:
                    if generation != self.generation or cancel.is_set():
                        return
                    try:
                        current_revision = self.store.load().get("revision", "")
                    except Exception:
                        self.state = dict(text="无法读取账号配置，请重新保存", kind="error", running=False, retry=True)
                        return
                    if current_revision == revision:
                        self.state = result
                    else:
                        self.state = dict(text="账号已变更，待验证", kind="neutral", running=False, retry=True)

            self.thread = threading.Thread(target=run, name="desktop-account-verify", daemon=True)
            self.thread.start()
            return self.status()


class MarketPreviewFetcher:
    """Thread-safe background fetcher for market-report preview dialog."""

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).resolve()
        self.lock = threading.RLock()
        self.cancel_event: threading.Event | None = None
        self.thread: threading.Thread | None = None
        self.generation = 0
        self.state = dict(
            running=False,
            done=False,
            cancelled=False,
            generation=0,
            message="",
            data=None,
            warnings=[],
            error="",
        )

    def _snapshot(self):
        return dict(self.state, warnings=list(self.state.get("warnings") or []))

    def status(self):
        with self.lock:
            return self._snapshot()

    def cancel(self):
        with self.lock:
            self.generation += 1
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.state = dict(
                running=False,
                done=False,
                cancelled=True,
                generation=self.generation,
                message="已取消抓取",
                data=None,
                warnings=[],
                error="",
            )
            return self._snapshot()

    def start(self, params: dict):
        analysis_date = parse_date_input(str(params.get("date", "")))
        day_report = str(params.get("day_report") or "").strip() or None
        previous_report = str(params.get("previous_report") or "").strip() or None
        d2_report = str(params.get("d2_report") or "").strip() or None

        with self.lock:
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.generation += 1
            generation = self.generation
            cancel = self.cancel_event = threading.Event()
            self.state = dict(
                running=True,
                done=False,
                cancelled=False,
                generation=generation,
                message="正在准备抓取…",
                data=None,
                warnings=[],
                error="",
            )

            def on_progress(text: str):
                with self.lock:
                    if generation == self.generation and not cancel.is_set():
                        self.state["message"] = redact(str(text))

            def run():
                try:
                    code_market_dir = Path(__file__).resolve().parents[2] / "modules" / "reports" / "market_report"
                    market_dir = str(
                        code_market_dir
                        if code_market_dir.is_dir()
                        else self.workspace / "modules" / "reports" / "market_report"
                    )
                    if market_dir not in sys.path:
                        sys.path.insert(0, market_dir)
                    from gd_power_report.config import AppConfig
                    from gd_power_report.preview_fetch import fetch_market_preview

                    result = fetch_market_preview(
                        AppConfig.from_workspace(self.workspace),
                        analysis_date,
                        day_report=day_report,
                        previous_report=previous_report,
                        d2_report=d2_report,
                        progress=on_progress,
                        cancel_event=cancel,
                    )
                except Exception as exc:
                    is_cancelled = exc.__class__.__name__ == "MarketFetchCancelled" or cancel.is_set()
                    with self.lock:
                        if generation != self.generation:
                            return
                        if is_cancelled:
                            self.state = dict(
                                running=False,
                                done=False,
                                cancelled=True,
                                generation=generation,
                                message="已取消抓取",
                                data=None,
                                warnings=[],
                                error="",
                            )
                        else:
                            self.state = dict(
                                running=False,
                                done=True,
                                cancelled=False,
                                generation=generation,
                                message="",
                                data=None,
                                warnings=[],
                                error=redact(str(exc)),
                            )
                    return

                with self.lock:
                    if generation != self.generation or cancel.is_set():
                        return
                    self.state = dict(
                        running=False,
                        done=True,
                        cancelled=False,
                        generation=generation,
                        message="抓取完成",
                        data=result.get("data"),
                        warnings=[redact(str(item)) for item in (result.get("warnings") or [])],
                        error="",
                    )

            self.thread = threading.Thread(target=run, name="desktop-market-preview-fetch", daemon=True)
            self.thread.start()
            return self._snapshot()


class DesktopUI:
    def __init__(self, service):
        self.service = service
        self.paths = service.paths
        self.store = CredentialStore(self.paths.workspace)
        self.verifier = AccountVerifier(self.store)
        self.market_fetcher = MarketPreviewFetcher(self.paths.workspace)
        self.dialogs = FileDialogState(self.paths.file_dialog_settings)
        self.view_settings = self.paths.file_dialog_settings.with_name("desktop_view.json")
        self.editor_window = BrowserAppWindow(
            self.paths.file_dialog_settings.with_name("topology-editor-profile"),
        )

    def _last_tool(self):
        try:
            data = json.loads(self.view_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if isinstance(data, dict) and isinstance(data.get("last_tool"), str):
            return data["last_tool"]
        return ""

    def source_version(self):
        import tomllib

        manifest = self.paths.workspace / "desktop/gpui/Cargo.toml"
        try:
            value = tomllib.loads(manifest.read_text(encoding="utf-8"))["package"]["version"]
            if isinstance(value, str) and value.strip():
                return value.strip().removeprefix("v")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return application_version()

    def call(self, method, params):
        if method == "ui.bootstrap":
            catalog = self.service.call("catalog", {})
            overrides = {
                "report": {
                    "online_workbook": "",
                    "day_ahead_workbook": "",
                    "daily_workbook": "",
                    "template_report": "",
                },
                "summary-upload": {
                    "mode": "summary",
                    "input_dir": str(review_folder_for_day(date.today())),
                },
                "guangdong-price": {
                    "master_workbook": str(self.paths.guangdong_price_master_workbook),
                    "prediction_output_dir": str(self.paths.guangdong_prediction_output_dir),
                },
            }
            initial = {}
            for tool in catalog:
                tool_id = tool["id"]
                values = initial.setdefault(tool_id, {})
                for field in tool["fields"]:
                    key = field["key"]
                    if key in overrides.get(tool_id, {}):
                        field["default"] = overrides[tool_id][key]
                    if tool_id == "private-batch-upload":
                        continue
                    preference = f"{tool_id}.{key}"
                    if field["kind"] == "file":
                        values[key] = self.dialogs.last_file(preference, field["default"])
                    elif field["kind"] == "files":
                        values[key] = [str(item) for item in self.dialogs.last_files(preference)]
                    elif field["kind"] == "save":
                        values[key] = self.dialogs.last_file(preference, field["default"])
            daily = initial.get("daily-pdf-parser", {})
            if daily.get("pdf_path") and not daily.get("output_path"):
                daily["output_path"] = str(default_output_for_pdf(daily["pdf_path"]))
            group = initial.get("group-upload", {"files": []})
            if group.get("files"):
                initial["group-upload"] = self.call("ui.group.inspect", group)
            else:
                try:
                    matched = self.service.call("auto_match", {"tool_id": "group-upload"})
                except Exception:
                    matched = {"files": []}
                initial["group-upload"] = self.call("ui.group.inspect", matched)
            directories = {
                "online-energy": self.service.call("online_energy.settings", {})["output_dir"],
                "wind-forecast": self.paths.wind_forecast_output_dir,
                "market-report": self.paths.market_report_output_dir,
                "report": data_path(self.paths.report_root / "输出"),
            }
            return dict(
                catalog=catalog,
                initial=initial,
                last_tool=self._last_tool(),
                directories={key: str(value) for key, value in directories.items()},
                version=os.environ.get("TOOLBOX_APP_VERSION") or self.source_version(),
            )

        if method == "ui.navigation.save":
            tool_id = str(params.get("tool_id", ""))
            if tool_id not in {item["id"] for item in self.service.call("catalog", {})}:
                raise ValueError("未知工具")
            write_private_json(self.view_settings, {"last_tool": tool_id})
            return True

        if method == "ui.credentials.load":
            saved = self.store.load()
            return dict(username=saved.get("username", ""), password=saved.get("password", ""))

        if method == "ui.credentials.save":
            previous = self.store.load()
            saved = self.store.save(str(params.get("username", "")), str(params.get("password", "")))
            if previous.get("revision") != saved.get("revision"):
                self.verifier.cancel()
            return dict(text="账号已保存，待验证", kind="neutral", running=False, retry=True)

        if method == "ui.credentials.verify":
            return self.verifier.start()

        if method == "ui.credentials.status":
            return self.verifier.status()

        if method == "ui.credentials.cancel":
            return self.verifier.cancel()

        if method == "ui.date.normalize":
            return normalize_date_input(str(params["value"]))

        if method == "ui.wps.login_status":
            from .workflows import execute_wps
            return execute_wps("status", {"config": params["config"]}, lambda _: None)

        if method == "ui.wps.region.validate":
            from shared.wps.config import parse_start_cell, range_from_cells
            errors = {}
            for side in ("source", "target"):
                sheet, start, end = (f"{side}_{part}" for part in ("sheet", "start", "end"))
                if not str(params.get(sheet, "")).strip():
                    errors[sheet] = "请填写工作表名称。"
                for key in (start, end):
                    try:
                        row, column = parse_start_cell(str(params.get(key, "")))
                        if row > 1_048_576 or column > 16_384:
                            errors[key] = "单元格超出 Excel 的 XFD1048576 范围。"
                    except ValueError:
                        errors[key] = "请输入 A1 格式的单元格，例如 B2。"
                if start not in errors and end not in errors:
                    try:
                        range_from_cells(str(params[start]), str(params[end]))
                    except ValueError:
                        errors[end] = "结束单元格的行号和列都不能小于起始单元格。"
            return errors

        if method == "ui.requires_credentials":
            from .page_contracts import requires_qingneng
            return requires_qingneng(
                params["tool_id"],
                params.get("action", "run"),
                params.get("values", {}),
            )

        if method == "ui.dialog.directory":
            return str(self.dialogs.initial_directory(str(params["key"]), params.get("current")))

        if method == "ui.dialog.remember":
            key = str(params["key"])
            path = params.get("path")
            if params.get("directory"):
                if path:
                    self.dialogs.remember_directory(key, path)
            elif params.get("directory_only") or key.startswith("private-batch-upload."):
                if path:
                    self.dialogs.remember_directory(key, Path(path).expanduser().parent)
            elif "paths" in params:
                valid = [p for p in (params.get("paths") or []) if p]
                self.dialogs.remember_files(key, valid)
            else:
                if path:
                    self.dialogs.remember_file(key, path)
                else:
                    self.dialogs.remember_files(key, [])
                if key == "daily-pdf-parser.pdf_path":
                    self.dialogs.remember_files("daily-pdf-parser.output_path", [])
            return True

        if method == "ui.diagnostics":
            from .diagnostics import diagnose_environment, diagnose_path
            report = (
                diagnose_path(Path(params["path"]), require_write=True)
                if params.get("path")
                else diagnose_environment(self.paths)
            )
            return dict(
                summary=report.summary(),
                time=report.generated_at.strftime("%H:%M"),
                errors=len(report.errors),
                warnings=len(report.warnings),
                issues=[
                    dict(
                        name=item.name,
                        detail=item.recommendation or item.detail,
                        status=item.status.value,
                    )
                    for item in (*report.errors, *report.warnings)
                ],
            )

        if method == "ui.group.inspect":
            paths = [Path(path) for path in params.get("files", [])]
            if not paths:
                return dict(files=[])
            try:
                module = load_module("toolbox_group_upload", self.paths.group_upload)
                target_date, uploads = module.prepare_upload_files(paths)
                return dict(
                    files=[str(item.path) for item in uploads if item.kind == "能销"],
                    _summary=f"已识别日期：{target_date}；目标省份：广东省",
                    _selection="\n".join(
                        f"{module.UPLOAD_TYPES[item.kind]['name']}：{item.path.name}"
                        for item in uploads
                    ),
                )
            except Exception as exc:
                return dict(
                    files=[str(path) for path in paths],
                    _selection="",
                    _summary=f"文件校验失败：{exc}",
                )

        if method == "ui.trade.match":
            matched = self.service.call("auto_match", {"tool_id": "trade-analysis"})
            by_date = {clearing_file_date(Path(path)): path for path in matched["files"]}
            today = date.today()
            return dict(
                matched,
                _match_rows=[
                    dict(date=day.isoformat(), path=by_date.get(day, ""))
                    for day in (today, today - timedelta(days=2))
                ],
            )

        if method == "ui.report.match":
            day = normalize_date_input(str(params.get("report_date", "")))
            matched = self.service.call("auto_match", {"tool_id": "report", "report_date": day})
            paths = params.get("paths") if isinstance(params.get("paths"), dict) else {}
            existing = {
                field: dict(path=path, date=parsed.isoformat())
                for field in ("online_workbook", "day_ahead_workbook", "daily_workbook")
                if isinstance((path := paths.get(field)), str)
                and path.strip()
                and (parsed := clearing_file_date(Path(path)))
            }
            return dict(day=day, matched=matched, existing=existing)

        if method == "ui.daily.context":
            return daily_clearing_context(params.get("date", ""), params.get("files", {}))

        if method == "ui.daily.date":
            return read_pdf_date(params["path"], self.paths.daily_pdf_parser_dir)

        if method == "ui.daily.output":
            return str(default_output_for_pdf(params["path"]))

        if method == "ui.business.directory":
            text = str(params["path"]).strip()
            if not text:
                raise ValueError("路径不能为空")
            path = Path(text).expanduser()
            if not path.is_absolute():
                path = self.paths.guangdong_price_dir / path
            path = path.resolve()
            return str(path.parent if params.get("workbook") else path)

        if method == "ui.output.directory":
            tool = params["tool_id"]
            values = params.get("values", {})
            directories = {
                "online-energy": lambda: self.service.call("online_energy.settings", {})["output_dir"],
                "wind-forecast": lambda: self.paths.wind_forecast_output_dir,
                "report": lambda: data_path(self.paths.report_root / "输出"),
                "market-report": lambda: self.paths.market_report_output_dir,
                "power-adjust": lambda: data_path(self.paths.power_adjust_dir),
            }
            if tool in directories:
                return str(Path(directories[tool]()).expanduser().resolve())
            key = {
                "guangdong-price": "prediction_output_dir",
                "summary-upload": "input_dir",
                "trade-analysis": "output_dir",
                "section-analysis": "output_root",
            }.get(tool)
            if key:
                text = str(values.get(key, "")).strip()
                if not text:
                    raise ValueError("请先选择输出目录")
                return str(Path(text).expanduser().resolve())
            if tool == "daily-pdf-parser":
                text = values.get("output_path") or (
                    default_output_for_pdf(values["pdf_path"]) if values.get("pdf_path") else ""
                )
            elif tool in {"transaction-info", "market-table"}:
                text = values.get("workbook", "")
            elif tool in {"power-benefit", "spot-price"}:
                keys = [k for k in ("guihu", "tuolian", "haifeng") if values.get(k + "_selected")]
                keys = keys or ["guihu", "tuolian", "haifeng"]
                text = next(
                    (values[k + "_workbook"] for k in keys if values.get(k + "_workbook")),
                    "",
                )
            else:
                raise ValueError("该工具没有独立输出目录")
            if not str(text).strip():
                raise ValueError("请先选择工作簿或输出位置")
            return str(Path(text).expanduser().resolve().parent)

        if method == "ui.local.sheets":
            import openpyxl
            book = openpyxl.load_workbook(
                Path(params["path"]).expanduser(), read_only=True, data_only=True
            )
            try:
                return book.sheetnames
            finally:
                book.close()

        if method in {"ui.market.fields", "ui.market.preview", "ui.market.report_date"}:
            if method == "ui.market.report_date":
                return read_market_report_date(params.get("path"))
            from .market_manual_data import market_module
            module = market_module()
            if method == "ui.market.fields":
                return [asdict(field) for field in module.MARKET_FIELDS]
            return module.preview_manual_market(params["data"], parse_date_input(params["date"]))

        if method == "ui.market.fetch.start":
            return self.market_fetcher.start(params)

        if method == "ui.market.fetch.status":
            return self.market_fetcher.status()

        if method == "ui.market.fetch.cancel":
            return self.market_fetcher.cancel()

        if method == "ui.section.editor":
            from shared.section.topology_web import BrowserEditor
            if not hasattr(self, "browser") or self.browser.closed:
                self.browser = BrowserEditor(input_path=params.get("input_path") or None)
            self.editor_window.open_or_focus(self.browser.url)
            return True

        if method == "ui.section.status":
            if not hasattr(self, "browser"):
                return dict(dirty=False, closed=True)
            applied = None
            while True:
                try:
                    applied = str(self.browser.applied.get_nowait())
                except queue.Empty:
                    break
            if applied:
                self.dialogs.remember_file("section-analysis.topology_path", applied)
            return dict(dirty=self.browser.dirty, closed=self.browser.closed, applied=applied)

        if method == "ui.logs.read":
            task_id = str(params.get("task_id", "")).strip()
            if not task_id:
                return dict(lines=[])
            log_path = self.service.registry.task_log_path(task_id)
            if not log_path:
                return dict(lines=[])
            allowed_root = data_path(self.paths.workspace / "logs").resolve()
            target = Path(log_path).expanduser().resolve()
            if not target.is_relative_to(allowed_root):
                raise ValueError("日志文件路径不在工作区日志目录内")
            if not target.is_file():
                return dict(lines=[])
            with target.open("r", encoding="utf-8", errors="replace") as stream:
                tail = deque(stream, maxlen=2000)
            return dict(lines=[redact(line.rstrip("\r\n")) for line in tail])

        if method == "ui.logs.save":
            tool_id = str(params.get("tool_id", "")).strip()
            if not re.fullmatch(r"[a-z0-9-]+", tool_id):
                raise ValueError("日志工具标识无效")
            base = data_path(self.paths.workspace / "core/logs").resolve()
            output = (base / tool_id).resolve()
            if not output.is_relative_to(base):
                raise ValueError("日志保存路径不在工作区日志目录内")
            output.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = output / f"{stamp}.log"
            index = 1
            while path.exists():
                path = output / f"{stamp}-{index}.log"
                index += 1
            path.write_text(redact(str(params["text"])), encoding="utf-8")
            return str(path)

        if method == "ui.updates.page":
            url = str(params.get("url", ""))
            if not _valid_releases_url(url):
                raise ValueError("发布页面地址无效")
            return webbrowser.open_new_tab(url)

        raise ValueError("不支持的界面操作")

    def close(self):
        self.verifier.cancel()
        self.market_fetcher.cancel()
        if hasattr(self, "editor_window"):
            self.editor_window.close()
        if hasattr(self, "browser"):
            self.browser.close()
