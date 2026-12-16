"""Shared native log console for toolbox pages and the standalone WPS writer."""
from __future__ import annotations

import json
import re
import time
from bisect import bisect_right
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk

from toolbox_background_read import BackgroundRead
from toolbox_storage import data_path, new_run_log
from toolbox_redaction import redact
from toolbox_platform import window_scale, windows_high_contrast, windows_work_area
from toolbox_ui_palette import ERROR, SELECTED
from toolbox_version import application_version


class _LogBuffer:
    """Index complete log chunks without joining the entire run for each page."""
    def __init__(self, limit=None):
        self.chunks = []
        self.ends = []
        self.length = 0
        self.limit = limit

    def append(self, content):
        if content:
            self.chunks.append(content)
            self.length += len(content)
            self.ends.append(self.length)
            if self.limit is not None and self.length > self.limit:
                # Retain enough headroom to avoid rebuilding offsets on every line.
                tail = self.slice(self.length - self.limit * 3 // 4, self.length)
                self.chunks[:] = [tail]
                self.length = len(tail)
                self.ends[:] = [self.length]

    def slice(self, start, end):
        index = bisect_right(self.ends, start)
        parts = []
        while index < len(self.chunks) and start < end:
            offset = self.ends[index - 1] if index else 0
            part = self.chunks[index][start - offset:end - offset]
            parts.append(part)
            start += len(part)
            index += 1
        return "".join(parts)

    def find(self, query, start=0, *, ignore_case=False):
        index = bisect_right(self.ends, start)
        carry = ""
        pattern = re.compile(re.escape(query), re.IGNORECASE) if ignore_case else None
        while index < len(self.chunks):
            offset = self.ends[index - 1] if index else 0
            offset = max(start, offset)
            part = self.chunks[index][offset - (self.ends[index - 1] if index else 0):]
            block = carry + part
            match = pattern.search(block) if pattern is not None else None
            found = (match.start() if match else -1) if pattern is not None else block.find(query)
            if found >= 0:
                return offset - len(carry) + found
            carry = block[-(len(query) - 1):] if len(query) > 1 else ""
            index += 1
        return -1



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


class LogConsole(ttk.Frame):
    DISPLAY_LINE_LIMIT = 4_000
    EXPANDED_PAGE_SIZE = 16_000
    LIVE_LOG_LIMIT = 512_000

    def __init__(self, parent, *, module: str, directory: Path | None = None, compact: bool = False,
                 show_status: bool = True):
        super().__init__(parent)
        self.module = module
        self.compact = compact
        self._error_color = "SystemWindowText" if windows_high_contrast() else ERROR
        self.directory = directory or data_path(Path(__file__).resolve().parent / "logs" / "runs")
        self._initialized = False
        self.finished = False
        self.path: Path | None = None
        self.started = time.monotonic()
        self.failure = ""
        self.storage_error = ""
        self._log = _LogBuffer(self.LIVE_LOG_LIMIT)
        self._expanded = None
        self._expanded_text = None
        self._expanded_source = self._log
        self._expanded_start = 0
        self._expanded_follow = True
        self.inline_text = None
        self.columnconfigure(0, weight=1)
        self.header = ttk.Frame(self)
        self.header.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.header.columnconfigure(1, weight=1)
        ttk.Label(self.header, text="运行日志", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.status = tk.StringVar(self, "")
        self.status_label = ttk.Label(self.header, textvariable=self.status, justify="left")
        if show_status:
            if compact:
                self.status_label.grid(row=1, column=0, columnspan=4, sticky="ew")
                self.status_label.grid_remove()
                self.status.trace_add("write", lambda *_: self._show_if_nonempty(self.status_label, self.status))
            else:
                self.status_label.grid(row=0, column=1, sticky="w", padx=12)
        self.copy_button = ttk.Button(self.header, text="复制日志", command=self.copy_error, style="Quiet.TButton")
        self.copy_button.grid(row=0, column=2, padx=(0, 6))
        if compact:
            self.copy_button.grid_remove()
        self.expand_button = ttk.Button(self.header, text="完整日志", command=self.expand)
        self.expand_button.grid(row=0, column=3)

        self.summary = tk.StringVar(self, "")
        self.summary_label = ttk.Label(self, textvariable=self.summary, foreground=self._error_color,
                                       justify="left", wraplength=320)
        self.summary_label.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        self.summary_label.grid_remove()
        self.summary.trace_add("write", self._update_summary)
        self.latest_label = ttk.Label(self, justify="left", wraplength=320)
        self.latest_label.grid(row=2, column=0, sticky="ew")
        self.latest_label.grid_remove()
        self.notice = tk.StringVar(self, "")
        self.notice_label = ttk.Label(self, textvariable=self.notice, justify="left", wraplength=320)
        self.notice_label.grid(row=3, column=0, sticky="ew", pady=(4, 0))
        self.notice_label.grid_remove()
        self.notice.trace_add("write", lambda *_: self._show_if_nonempty(self.notice_label, self.notice))
        self.bind("<Configure>", self._resize_labels)
        self._handle = None
        self.bind("<Destroy>", self._on_destroy)

    def add_inline_view(self):
        self.inline_text = ttk.Label(self, justify="left", font="TkTextFont", style="Card.TLabel", wraplength=1)
        self.inline_text.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.bind("<Configure>", self._fit_inline_view, add="+")

    def _fit_inline_view(self, event=None):
        width = event.width if event is not None else self.winfo_width()
        if width <= 1:
            width = self.master.winfo_width()
        inset = round(16 * window_scale(self))
        wrap = max(1, width - inset)
        if str(self.inline_text.cget("wraplength")) != str(wrap):
            self.inline_text.configure(wraplength=wrap)

    def refresh_inline_view(self, *, first_issue=False):
        if self.inline_text is None:
            return
        end = self._log.length
        start = max(0, end - 3000)
        if first_issue:
            matches = [self._log.find(term, ignore_case=True)
                       for term in ("traceback (", "error:", "失败", "原因：", "警告", "warning")]
            first = min((offset for offset in matches if offset >= 0), default=start)
            start, end = max(0, first - 120), min(end, first + 1600)
        lines = self._log.slice(start, end).splitlines()
        if not first_issue:
            lines = lines[-12:]
        self._fit_inline_view()
        self.inline_text.configure(text="\n".join(lines))

    def _close_log_handle(self):
        handle = getattr(self, "_handle", None)
        self._handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _on_destroy(self, _event):
        self._close_log_handle()

    @staticmethod
    def _show_if_nonempty(widget, variable):
        if variable.get():
            widget.grid()
        else:
            widget.grid_remove()

    def _update_summary(self, *_args):
        self._show_if_nonempty(self.summary_label, self.summary)
        if self.compact:
            self._show_if_nonempty(self.copy_button, self.summary)

    def _resize_labels(self, event):
        width = max(180, event.width - 4)
        for label in (self.summary_label, self.latest_label, self.notice_label):
            if int(label.cget("wraplength")) != width:
                label.configure(wraplength=width)

    def begin(self, name="", *, render=True):
        self._initialized = True
        self.finished = False
        self.started = time.monotonic()
        self.failure = ""
        if render:
            self.summary.set("")
            self.notice.set("")
            self.status.set(name)
            self.latest_label.configure(text="")
            self.latest_label.grid_remove()
        self._close_log_handle()
        self.path = None
        self._log = _LogBuffer(self.LIVE_LOG_LIMIT)
        self.storage_error = ""
        try:
            self.path = new_run_log(self.directory)
            self._handle = self.path.open("a", encoding="utf-8")
        except OSError as exc:
            self.storage_error = f"日志未能保存：{exc}"
        version = application_version()
        self.append(f"模块：{self.module}  版本：{version}  开始时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
                    render=False)
        if render:
            self.notice.set(self.storage_error)
            if self.inline_text is not None and self.inline_text.winfo_ismapped():
                self.refresh_inline_view()
        if self._expanded_text is not None and self._expanded_text.winfo_exists() and getattr(self, "_view_current", True):
            self._expanded_source = self._log
            if render:
                self._refresh_expanded(follow=True)

    def append(self, content: str, *, render=True, preview=True):
        if not self._initialized:
            self.begin(render=render)
        content = redact(content.rstrip("\n")) + "\n"
        # Keep a bounded tail for live rendering even if disk storage fails.
        self._log.append(content)
        if self.path is not None:
            try:
                if self._handle is None:
                    self._handle = self.path.open("a", encoding="utf-8")
                self._handle.write(content)
                self._handle.flush()
            except OSError as exc:
                self._close_log_handle()
                self.storage_error = f"日志未能保存：{exc}"
                if render:
                    self.notice.set(self.storage_error)
        if not render:
            return
        inline = self.inline_text
        if inline is not None and inline.winfo_ismapped() and not self.failure:
            self.refresh_inline_view()
        # A queue batch can contain many lines. Keep blank separators from
        # replacing the latest message, and bound the cost of word wrapping.
        if preview and inline is None:
            latest = next((line for line in reversed(content.splitlines()) if line.strip()), "")
            if latest:
                is_error = any(x in latest.lower() for x in ("error", "失败", "超时", "traceback", "不一致"))
                if len(latest) > self.DISPLAY_LINE_LIMIT:
                    latest = latest[:self.DISPLAY_LINE_LIMIT - 1] + "…"
                self.latest_label.configure(text=latest, foreground=self._error_color if is_error else "")
                self.latest_label.grid()
        if self._expanded_text is not None and self._expanded_text.winfo_exists() and getattr(self, "_view_current", True):
            if self._expanded_follow and self._expanded_text.yview()[1] >= 0.995:
                self._refresh_expanded(follow=True)
            else:
                self._expanded_follow = False
                self._update_page_controls()

    def _refresh_expanded(self, *, follow=False):
        text = self._expanded_text
        source = self._expanded_source
        last = max(0, (source.length - 1) // self.EXPANDED_PAGE_SIZE) * self.EXPANDED_PAGE_SIZE
        self._expanded_start = last if follow else min(self._expanded_start, last)
        self._expanded_follow = follow
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("end", source.slice(self._expanded_start, self._expanded_start + self.EXPANDED_PAGE_SIZE))
        if follow:
            text.see("end")
        else:
            text.see("1.0")
        text.configure(state="disabled")
        self._update_page_controls()

    def _update_page_controls(self):
        pages = max(1, (self._expanded_source.length + self.EXPANDED_PAGE_SIZE - 1) // self.EXPANDED_PAGE_SIZE)
        page = self._expanded_start // self.EXPANDED_PAGE_SIZE + 1
        self._page_status.set(f"第 {page} / {pages} 页")
        self._previous_page.configure(state="normal" if page > 1 else "disabled")
        self._next_page.configure(state="normal" if page < pages else "disabled")

    def _move_expanded_page(self, direction):
        self._expanded_start = max(0, self._expanded_start + direction * self.EXPANDED_PAGE_SIZE)
        self._refresh_expanded()

    def contents(self):
        return "".join(self._log.chunks)

    def finish(self, state: str, summary="", advice=""):
        if not self._initialized:
            self.begin()
        already_finished = self.finished
        self.finished = True
        self.failure = redact(f"原因：{summary}\n建议：{advice}") if summary else ""
        self.summary.set(self.failure)
        self.copy_button.configure(text="复制错误" if self.failure else "复制日志")
        if self.failure:
            self.latest_label.grid_remove()
        self.status.set(f"{state} · 耗时 {time.monotonic() - self.started:.1f} 秒")
        # A later traceback may refine the diagnosis, or a callback may refine
        # the completion status. Refresh the UI without ending the run twice.
        if not already_finished:
            self.append(self.status.get() + ("\n" + self.failure if self.failure else ""), preview=False)
        self._close_log_handle()

    def copy_error(self):
        try:
            contents = self.path.read_text(encoding="utf-8", errors="replace") if self.path else self.contents()
        except OSError:
            contents = self.contents()
        text = redact(f"{self.module}\n{self.status.get()}\n{self.failure}\n\n运行日志：\n{contents}")
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.notice.set("已复制错误详情，可直接粘贴发送" if self.failure else "已复制本次日志，可直接粘贴发送")
            return True
        except tk.TclError:
            self.notice.set("复制失败，请重试。")
            return False

    @staticmethod
    def _history_records(directory, module, current):
        records = [("本次运行", None)]
        for path in sorted(directory.glob("*.log"), reverse=True):
            if path == current:
                continue
            try:
                with path.open(encoding="utf-8") as header:
                    first = header.readline()
            except (OSError, UnicodeError):
                continue
            if f"模块：{module}  " in first:
                records.append((path.stem, path))
            if len(records) >= 21:
                break
        return records

    @staticmethod
    def _read_history(path, page_size):
        source = _LogBuffer()
        with path.open(encoding="utf-8", errors="replace") as handle:
            while chunk := handle.read(page_size):
                source.append(chunk)
        return source

    def expand(self):
        if self._expanded is not None and self._expanded.winfo_exists():
            self._expanded.lift()
            return
        window = tk.Toplevel(self)
        self._expanded = window
        window.title(f"{self.module} · 完整运行日志")
        scale = window_scale(window)
        area = windows_work_area()
        width, height = area[2:] if area else (window.winfo_screenwidth(), window.winfo_screenheight())
        window.geometry(f"{min(round(960 * scale), width - 40)}x{min(round(640 * scale), height - 80)}")
        bar = ttk.Frame(window, padding=8)
        bar.pack(fill="x")
        records = [("本次运行", None)]
        reader = BackgroundRead(window)
        selected = ttk.Combobox(bar, state="readonly", values=["本次运行"], width=30)
        selected.current(0)
        selected.pack(side="left")
        self._view_current = True
        self._expanded_source = self._log
        history_status = tk.StringVar(window, "正在查找历史日志…")

        def finish_records(value, error):
            if error:
                history_status.set("加载历史日志列表失败")
                return
            records[:] = value
            selected.configure(values=[label for label, _ in records])
            history_status.set("")

        def finish_read(source, error):
            copy_button.state(["!disabled"] if not error else ["disabled"])
            if error:
                history_status.set("读取历史日志失败，请重新选择")
                return
            self._expanded_source = source
            self._refresh_expanded(follow=True)
            history_status.set("")

        def choose(_event=None):
            index = selected.current()
            if index <= 0:
                if self._view_current:
                    return
                reader.cancel()
                self._view_current = True
                finish_read(self._log, None)
                return
            self._view_current = False
            self._expanded_source = _LogBuffer()
            self._refresh_expanded()
            copy_button.state(["disabled"])
            history_status.set("正在读取历史日志…")
            path, page_size = records[index][1], self.EXPANDED_PAGE_SIZE
            read_history = self._read_history
            reader.start(lambda: read_history(path, page_size), finish_read)
        selected.bind("<<ComboboxSelected>>", choose)
        def copy():
            try:
                if self._view_current:
                    copied = self.copy_error()
                else:
                    self.clipboard_clear()
                    self.clipboard_append(redact("".join(self._expanded_source.chunks)))
                    copied = True
                feedback.set("已复制" if copied else "复制失败，请重试")
            except tk.TclError:
                feedback.set("复制失败，请重试")
            if getattr(window, "_copy_feedback_id", None) is not None:
                window.after_cancel(window._copy_feedback_id)
            window._copy_feedback_id = window.after(1800, lambda: feedback.set(""))
        feedback = tk.StringVar(window)
        copy_button = ttk.Button(bar, text="复制日志", command=copy, style="Quiet.TButton")
        copy_button.pack(side="right")
        ttk.Label(bar, textvariable=feedback, style="Muted.TLabel").pack(side="right", padx=6)
        search = ttk.Entry(bar, width=18)
        search.pack(side="left", padx=8)
        def find(_event=None):
            query = search.get()
            text.tag_remove("match", "1.0", "end")
            if not query:
                history_status.set("")
                return
            if reader.pending and not self._view_current:
                return
            start = self._expanded_start + len(text.get("1.0", "insert")) + 1
            source = self._expanded_source
            pos = source.find(query, start, ignore_case=True)
            if pos < 0:
                pos = source.find(query, ignore_case=True)
            history_status.set("找到匹配项" if pos >= 0 else "未找到匹配项")
            if pos >= 0:
                self._expanded_start = pos
                self._refresh_expanded()
                local = pos - self._expanded_start
                index = f"1.0+{local}c"
                text.tag_add("match", index, f"{index}+{len(query)}c")
                text.mark_set("insert", index)
                text.see(index)
        ttk.Button(bar, text="查找", command=find).pack(side="left")
        search.bind("<Return>", find)
        pages = ttk.Frame(window, padding=(8, 0, 8, 8))
        pages.pack(fill="x")
        ttk.Label(pages, textvariable=history_status, style="Muted.TLabel").pack(side="right")
        self._previous_page = ttk.Button(pages, text="上一页", command=lambda: self._move_expanded_page(-1))
        self._previous_page.pack(side="left")
        self._next_page = ttk.Button(pages, text="下一页", command=lambda: self._move_expanded_page(1))
        self._next_page.pack(side="left", padx=6)
        ttk.Button(pages, text="最新日志", command=lambda: self._refresh_expanded(follow=True)).pack(side="left")
        self._page_status = tk.StringVar(self)
        ttk.Label(pages, textvariable=self._page_status).pack(side="left", padx=12)
        body = ttk.Frame(window, padding=(12, 0, 12, 12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        text = self._expanded_text = tk.Text(body, wrap="none", font="TkFixedFont")
        text.grid(row=0, column=0, sticky="nsew")
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=text.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        vertical = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        text.configure(xscrollcommand=horizontal.set, yscrollcommand=vertical.set)
        if windows_high_contrast():
            text.tag_configure("match", background="SystemHighlight", foreground="SystemHighlightText")
        else:
            text.tag_configure("match", background=SELECTED)
        self._refresh_expanded(follow=True)
        def select_all(_event):
            text.tag_add("sel", "1.0", "end-1c")
            return "break"
        text.bind("<Control-a>", select_all)
        directory, module, current = self.directory, self.module, self.path
        read_records = self._history_records
        reader.start(lambda: read_records(directory, module, current), finish_records)
