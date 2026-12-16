from __future__ import annotations

import json
import queue
import sys
import threading
import traceback
import time as time_module
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
from wps自动.wps_operations import (
    DATA_DIR,
    DocumentConfig,
    MappingRow,
    PreparedMapping,
    RegionRow,
    WpsConfigError,
    WpsLoginStatus,
    check_wps_login_status,
    ensure_wps_dedicated_chrome,
    load_config,
    prepare_mappings,
    range_from_cells,
    read_excel_sheet_names,
    read_online_document_info,
    read_online_sheet_names,
    run_prepared_writes,
    save_config,
    select_managed_cdp_url,
    update_recent_urls,
)
from 电力工具箱.toolbox.ui.form import FormRow
from 电力工具箱.toolbox.ui.tokens import CARD_PAD, SP_1, SP_2, SP_3, px
from toolbox_file_button import FileSelectButton
from toolbox_file_dialogs import FileDialogState
from toolbox_background_read import BackgroundRead
from toolbox_cancellation import CancellationToken, TaskCancelled, run_with_checkpoint
from toolbox_storage import data_path
from toolbox_platform import window_scale, windows_work_area
from toolbox_wps_config import (
    build_config_export,
    load_config_export,
    normalize_runtime_config,
    runtime_config_from_export_payload,
    save_config_export,
)
from toolbox_log_console import LogConsole, explain_error, redact, user_error_text
from toolbox_choices import SegmentedGroup
from toolbox_wps_urls import url_choices

FILE_DIALOG_SETTINGS = data_path(BASE_DIR.parent / "电力工具箱" / "file_dialog_settings.json")
LOG_DIR = DATA_DIR / "logs"
DOCUMENT_CONFIGS_MIN_HEIGHT = 156
LOGIN_STATUS_POLL_MS = 15000
CONFIG_EXPORT_SCHEMA = "wps_excel_to_kdocs_config_export"
CONFIG_EXPORT_VERSION = 1


def configure_wps_tree_style(widget: tk.Misc) -> str:
    style = ttk.Style(widget)
    tree_font = font.Font(widget, font=style.lookup("Treeview", "font") or "TkDefaultFont")
    style.configure("Wps.Treeview", rowheight=max(36, tree_font.metrics("linespace") + 14))
    return "Wps.Treeview"


def center_window(window: tk.Toplevel | tk.Tk, width: int | None = None, height: int | None = None,
                  *, natural_size: bool = False) -> None:
    window.update_idletasks()
    actual_width = width or max(window.winfo_width(), window.winfo_reqwidth())
    actual_height = height or max(window.winfo_height(), window.winfo_reqheight())
    work_area = windows_work_area()
    left, top, screen_width, screen_height = work_area or (
        0, 0, window.winfo_screenwidth(), window.winfo_screenheight()
    )
    actual_width = min(actual_width, max(640, screen_width - 80))
    actual_height = min(actual_height, max(480, screen_height - 80))
    x = left + max(0, (screen_width - actual_width) // 2)
    y = top + max(0, (screen_height - actual_height) // 2)
    size = "" if natural_size else f"{actual_width}x{actual_height}"
    window.geometry(f"{size}{x:+d}{y:+d}")


class RegionDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Toplevel,
        title: str,
        initial: RegionRow | None = None,
        local_sheets: list[str] | None = None,
        online_sheets: list[str] | None = None,
        sheet_provider=None,
    ):
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self.resizable(False, False)
        self.result: RegionRow | None = None
        self.fields = {}
        self.form_rows = {}

        self.vars = {
            "source_sheet": tk.StringVar(value=initial.source_sheet if initial else ""),
            "source_start": tk.StringVar(value=initial.source_start if initial else ""),
            "source_end": tk.StringVar(value=initial.source_end if initial else ""),
            "target_sheet": tk.StringVar(value=initial.target_sheet if initial else ""),
            "target_start": tk.StringVar(value=initial.target_start if initial else ""),
            "target_end": tk.StringVar(value=initial.target_end if initial else ""),
        }

        labels = [
            ("来源工作表", "source_sheet"),
            ("来源起始单元格", "source_start"),
            ("来源结束单元格", "source_end"),
            ("目标工作表", "target_sheet"),
            ("目标起始单元格", "target_start"),
            ("目标结束单元格", "target_end"),
        ]
        body = ttk.Frame(self, padding=px(self, CARD_PAD), style="Panel.TFrame")
        body.pack(fill="both", expand=True)
        for row, (label, key) in enumerate(labels):
            form = self.form_rows[key] = FormRow(body, row, label, required=True)
            if key == "source_sheet":
                entry = ttk.Combobox(form.body, textvariable=self.vars[key], values=local_sheets or [], width=30)
            elif key == "target_sheet":
                entry = ttk.Combobox(form.body, textvariable=self.vars[key], values=online_sheets or [], width=30)
            else:
                entry = ttk.Entry(form.body, textvariable=self.vars[key], width=44)
            if sheet_provider is not None and key in {"source_sheet", "target_sheet"}:
                entry.configure(postcommand=lambda widget=entry, field=key:
                                widget.configure(values=sheet_provider(field)))
            entry.grid(row=0, column=0, sticky="ew")
            self.fields[key] = entry

            def validate(field=entry, variable=self.vars[key], name=label):
                return (None, None) if variable.get().strip() else (field, f"请填写{name}。")

            form.bind_fields((entry,), (self.vars[key],), validate)

        if not initial:
            if local_sheets:
                self.vars["source_sheet"].set(local_sheets[0])
            if online_sheets:
                self.vars["target_sheet"].set(online_sheets[0])

        button_frame = ttk.Frame(body, style="Panel.TFrame")
        button_frame.grid(row=len(labels), column=0, columnspan=2, pady=(px(self, SP_3), 0), sticky="e")
        ttk.Button(button_frame, text="确定", command=self.on_ok, style="WorkspacePrimary.TButton").pack(side="left", padx=px(self, SP_1))
        ttk.Button(button_frame, text="取消", command=self.destroy).pack(side="left", padx=px(self, SP_1))

        self.bind("<Return>", lambda _event: self.on_ok())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.transient(parent.winfo_toplevel())
        center_window(self, natural_size=True)
        self.deiconify()
        if not self.winfo_viewable():
            self.wait_visibility()
        self.grab_set()
        self.fields["source_sheet"].focus_set()
        self.wait_window(self)

    def on_ok(self) -> None:
        row = RegionRow(
            source_sheet=self.vars["source_sheet"].get().strip(),
            source_start=self.vars["source_start"].get().strip(),
            source_end=self.vars["source_end"].get().strip(),
            target_sheet=self.vars["target_sheet"].get().strip(),
            target_start=self.vars["target_start"].get().strip(),
            target_end=self.vars["target_end"].get().strip(),
        )
        if not all([row.source_sheet, row.source_start, row.source_end, row.target_sheet, row.target_start, row.target_end]):
            key = next(key for key in self.fields if not getattr(row, key))
            self.form_rows[key].validate()
            self.form_rows[key].focus(self.fields[key])
            return
        self.result = row
        self.destroy()


class DocumentConfigDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Tk,
        title: str,
        initial: DocumentConfig | None = None,
        recent_urls: list[str] | None = None,
        browser_mode: str = "managed_cdp",
        cdp_url: str = "http://127.0.0.1:9222",
        log=None,
        document_titles: dict[str, str] | None = None,
        on_document_title=None,
        read_document=None,
        on_save=None,
    ):
        super().__init__(parent)
        self._local_reader = BackgroundRead(self)
        self.file_dialogs = FileDialogState(FILE_DIALOG_SETTINGS)
        self.title(title)
        scale = window_scale(self)
        dialog_width, dialog_height = int(960 * scale), int(700 * scale)
        work_area = windows_work_area()
        available_width, available_height = (
            work_area[2:] if work_area else (self.winfo_screenwidth(), self.winfo_screenheight())
        )
        dialog_width = min(dialog_width, available_width - 40)
        dialog_height = min(dialog_height, available_height - 60)
        self.geometry(f"{dialog_width}x{dialog_height}")
        self.minsize(min(int(650 * scale), dialog_width), min(int(430 * scale), dialog_height))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.result: DocumentConfig | None = None
        self.recent_urls = recent_urls or []
        self.browser_mode = browser_mode
        self.cdp_url = cdp_url
        self.log = log or (lambda _message: None)
        self.document_titles = dict(document_titles or {})
        self.on_document_title = on_document_title
        self.on_save = on_save
        self.read_document = read_document
        self._updating_target_url = False
        self._updating_source_url = False
        self.local_sheets: list[str] = list(
            dict.fromkeys(
                region.source_sheet
                for region in (initial.regions if initial else [])
                if region.source_sheet
            )
        )
        self.online_sheets: list[str] = list(
            dict.fromkeys(
                region.target_sheet
                for region in (initial.regions if initial else [])
                if region.target_sheet
            )
        )
        self.last_online_sheet_url = ""
        self.regions: list[RegionRow] = list(initial.regions) if initial else []
        self._browser_read_lock = threading.Lock()
        self._online_results: queue.Queue[
            tuple[str, int, str, bool, dict[str, Any] | None, str | None]
        ] = queue.Queue()
        self._request_ids = {"source": 0, "target": 0}
        self._pending_online_reads: dict[str, tuple[int, str]] = {}
        self._online_poll_after_id: str | None = None
        self._online_workers: set[threading.Thread] = set()
        self._online_workers_lock = threading.Lock()

        default_url = initial.kdocs_url if initial else (self.recent_urls[0] if self.recent_urls else "")
        default_source_url = initial.source_url if initial else ""
        self.config_name = tk.StringVar(value=initial.name if initial else "")
        self.source_type = tk.StringVar(value=initial.source_type if initial else "excel")
        self.source_url = tk.StringVar(value=default_source_url)
        self.source_url_display = tk.StringVar(value=default_source_url)
        self.kdocs_url = tk.StringVar(value=default_url)
        self.target_url_display = tk.StringVar(value=default_url)
        self.local_file = tk.StringVar(value=initial.local_file if initial else self.file_dialogs.last_file("wps_local_file"))
        self.source_doc_title = tk.StringVar(value=self.document_titles.get(default_source_url, ""))
        self.target_doc_title = tk.StringVar(value=self.document_titles.get(default_url, ""))
        cached_sheet_count = len(self.online_sheets)
        cached_status = (
            f"已载入配置中保存的 {cached_sheet_count} 个工作表名称；"
            "如表格有变动，请刷新工作表。"
            if cached_sheet_count
            else ""
        )
        self.read_status = tk.StringVar(value=cached_status)

        self.create_widgets()
        self._refresh_target_url_choices()
        self._refresh_url_choices("source")
        self.source_url_display.trace_add("write", lambda *_: self._url_edited("source"))
        self.source_url.trace_add("write", lambda *_: self._raw_url_changed("source"))
        self.source_type.trace_add("write", self._source_type_changed)
        self.target_url_display.trace_add("write", self._target_url_edited)
        self.kdocs_url.trace_add("write", self._target_raw_url_changed)
        # Editing an existing configuration should immediately restore the
        # target document title and current sheet list. The read is asynchronous
        # and managed mode uses the saved profile in headless Chrome, so the
        # dialog remains responsive and no browser window is shown.
        if initial is not None and default_url:
            self.refresh_online_sheets(auto=True)
        if self.source_type.get() == "excel":
            self.refresh_local_sheets(show_errors=False)
        elif default_source_url:
            self.refresh_source_sheets(auto=True)

        self.transient(parent)
        self.grab_set()
        center_window(self, dialog_width, dialog_height)
        self.wait_visibility()
        self.name_entry.focus_set()
        self.wait_window(self)

    def create_widgets(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        docs = ttk.LabelFrame(root, text="来源与目标", padding=px(self, CARD_PAD))
        docs.grid(row=0, column=0, sticky="ew")
        ttk.Label(docs, text="配置名称（可选）").grid(row=0, column=0, padx=8, pady=6, sticky="w")
        self.name_entry = ttk.Entry(docs, textvariable=self.config_name)
        self.name_entry.grid(row=0, column=1, columnspan=2, padx=8, pady=6, sticky="ew")

        ttk.Label(docs, text="数据来源").grid(row=1, column=0, padx=8, pady=6, sticky="w")
        source_frame = SegmentedGroup(docs, variable=self.source_type,
                                      choices=(("excel", "本地表格"), ("kdocs", "金山文档")))
        source_frame.grid(row=1, column=1, columnspan=2, padx=8, pady=6, sticky="w")

        ttk.Label(docs, text="来源表格链接").grid(row=2, column=0, padx=8, pady=6, sticky="w")
        self.source_url_combo = ttk.Combobox(
            docs, textvariable=self.source_url_display,
            postcommand=lambda: self._refresh_url_choices("source"),
        )
        self.source_url_combo.grid(row=2, column=1, padx=8, pady=6, sticky="ew")
        self.source_url_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh_source_sheets(auto=True))
        self.source_url_combo.bind("<FocusOut>", lambda _event: self._refresh_url_choices("source"))
        self.refresh_source_button = ttk.Button(
            docs, text="刷新来源工作表", command=self.refresh_source_sheets
        )
        self.refresh_source_button.grid(row=2, column=2, padx=8, pady=6)

        ttk.Label(docs, text="目标表格链接").grid(row=3, column=0, padx=8, pady=6, sticky="w")
        self.target_url_combo = ttk.Combobox(
            docs, textvariable=self.target_url_display, postcommand=self._refresh_target_url_choices
        )
        self.target_url_combo.grid(row=3, column=1, padx=8, pady=6, sticky="ew")
        self.target_url_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh_online_sheets(auto=True))
        self.target_url_combo.bind("<FocusOut>", lambda _event: self._refresh_target_url_choices())
        self.refresh_target_button = ttk.Button(
            docs, text="刷新目标工作表", command=self.refresh_online_sheets
        )
        self.refresh_target_button.grid(row=3, column=2, padx=8, pady=6)

        ttk.Label(docs, text="来源表格名称").grid(row=4, column=0, padx=8, pady=6, sticky="w")
        ttk.Entry(docs, textvariable=self.source_doc_title, state="readonly").grid(row=4, column=1, columnspan=2, padx=8, pady=6, sticky="ew")

        ttk.Label(docs, text="本地文件").grid(row=5, column=0, padx=8, pady=6, sticky="w")
        self.local_file_entry = ttk.Entry(docs, textvariable=self.local_file)
        self.local_file_entry.grid(row=5, column=1, padx=8, pady=6, sticky="ew")
        file_buttons = ttk.Frame(docs)
        file_buttons.grid(row=5, column=2, padx=8, pady=6)
        FileSelectButton(file_buttons, text="选择文件", command=self.browse_local_file).pack(side="left")
        ttk.Button(file_buttons, text="刷新工作表", command=self.refresh_local_sheets).pack(side="left", padx=(6, 0))
        ttk.Label(docs, textvariable=self.read_status, style="Muted.TLabel").grid(
            row=6, column=0, columnspan=3, padx=8, pady=(0, 6), sticky="w"
        )
        docs.columnconfigure(1, weight=1)
        self._source_fields = {
            "excel": tuple(docs.grid_slaves(row=5)),
            "kdocs": tuple(docs.grid_slaves(row=2)),
        }
        self._show_source_fields()

        regions_frame = ttk.LabelFrame(root, text="写入区域", padding=px(self, CARD_PAD))
        regions_frame.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        toolbar = ttk.Frame(regions_frame)
        toolbar.pack(fill="x", padx=8, pady=(8, 0))
        ttk.Button(toolbar, text="添加区域", command=self.add_region).pack(side="left")
        self.region_actions = []
        for text, action in (("编辑", self.edit_region), ("复制", self.copy_region), ("删除", self.remove_region)):
            button = ttk.Button(toolbar, text=text, command=action, state="disabled")
            button.pack(side="left", padx=(8, 0))
            self.region_actions.append(button)

        tree_frame = ttk.Frame(regions_frame)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=8)
        columns = ("source_sheet", "source_start", "source_end", "target_sheet", "target_start", "target_end")
        self.region_tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=8,
            style=configure_wps_tree_style(self),
        )
        heading_font = font.Font(
            self, font=ttk.Style(self).lookup("Treeview.Heading", "font") or "TkDefaultFont"
        )
        for key, label, width in [
            ("source_sheet", "来源工作表", 150),
            ("source_start", "来源起始单元格", 150),
            ("source_end", "来源结束单元格", 150),
            ("target_sheet", "目标工作表", 150),
            ("target_start", "目标起始单元格", 150),
            ("target_end", "目标结束单元格", 150),
        ]:
            self.region_tree.heading(key, text=label)
            width = max(width, heading_font.measure(label) + 32)
            self.region_tree.column(key, width=width, minwidth=width)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.region_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.region_tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.region_tree.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.region_tree.configure(xscrollcommand=horizontal_scrollbar.set)
        self.region_tree.configure(yscrollcommand=scrollbar.set)
        self.region_tree.bind("<Double-1>", lambda _event: self.edit_region())
        self.region_tree.bind("<Delete>", lambda _event: self.remove_region())
        self.region_tree.bind("<<TreeviewSelect>>", self._update_region_actions)

        button_frame = ttk.Frame(root)
        button_frame.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(button_frame, text="保存配置", command=self.on_ok, style="Primary.TButton").pack(side="right", padx=4)
        ttk.Button(button_frame, text="取消", command=self.destroy).pack(side="right", padx=4)
        self.refresh_regions()

    def _update_region_actions(self, _event=None):
        count = len(self.region_tree.selection())
        for button, enabled in zip(self.region_actions, (count == 1, count == 1, count > 0)):
            button.state(["!disabled" if enabled else "disabled"])

    def _show_source_fields(self):
        for kind, widgets in self._source_fields.items():
            for widget in widgets:
                if kind == self.source_type.get():
                    widget.grid()
                else:
                    widget.grid_remove()

    def _source_type_changed(self, *_args) -> None:
        self._show_source_fields()
        self._local_reader.cancel()
        self._request_ids["source"] += 1
        self._pending_online_reads.pop("source", None)
        self.refresh_source_button.configure(state="normal")
        self.local_sheets = []
        self.source_doc_title.set(self.document_titles.get(self.source_url.get().strip(), "") if self.source_type.get() == "kdocs" else "")
        self.read_status.set("来源已切换，请刷新来源工作表。")

    def browse_local_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="选择来源表格文件",
            filetypes=[("表格文件", "*.xlsx"), ("所有文件", "*.*")],
        )
        if path:
            self.local_file.set(path)
            self.file_dialogs.remember_file("wps_local_file", path)
            self.refresh_local_sheets(show_errors=True)

    def refresh_local_sheets(self, show_errors: bool = True) -> None:
        self._local_reader.cancel()
        if self.source_type.get() == "kdocs":
            url = self.source_url.get().strip()
            if not url:
                self.local_sheets = []
                self.source_doc_title.set("")
                if show_errors:
                    messagebox.showerror("请填写表格链接", "请填写来源表格链接。", parent=self)
                return
            self._start_online_read("source", url, show_errors)
            return

        self._request_ids["source"] += 1
        self._pending_online_reads.pop("source", None)
        self.refresh_source_button.configure(state="normal")
        path_text = self.local_file.get().strip()
        if not path_text:
            self.local_sheets = []
            self.source_doc_title.set("")
            return
        path = Path(path_text).expanduser()
        self.source_doc_title.set("正在读取…")
        self.read_status.set("正在后台读取本地工作表，您可以继续编辑配置…")

        def finish(names, error):
            if self.source_type.get() != "excel" or path_text != self.local_file.get().strip():
                return
            if error:
                self.source_doc_title.set("读取失败")
                self.read_status.set("读取失败，已保留原有工作表配置。请检查文件或刷新重试。")
                self.log(f"读取来源工作表失败：{error}")
                if show_errors:
                    messagebox.showerror("读取来源工作表失败", user_error_text(error), parent=self)
                return
            self.local_sheets = names
            self.source_doc_title.set(path.name)
            self.read_status.set(f"已读取 {len(names)} 个本地工作表。")

        self._local_reader.start(lambda: read_excel_sheet_names(path), finish)

    def _url_controls(self, kind: str):
        if kind == "source":
            return self.source_url, self.source_url_display, self.source_url_combo, self.source_doc_title
        return self.kdocs_url, self.target_url_display, self.target_url_combo, self.target_doc_title

    def _refresh_url_choices(self, kind: str) -> None:
        raw, display, combo, _title = self._url_controls(kind)
        url = raw.get().strip()
        choices = url_choices(self.recent_urls + ([url] if url else []), self.document_titles, url)
        combo.configure(values=[option["label"] for option in choices["options"]])
        guard = f"_updating_{kind}_url"
        setattr(self, guard, True)
        try:
            display.set(choices["label"])
        finally:
            setattr(self, guard, False)

    def _url_edited(self, kind: str) -> None:
        guard = f"_updating_{kind}_url"
        if getattr(self, guard):
            return
        raw, display, _combo, title = self._url_controls(kind)
        choices = url_choices(self.recent_urls + ([raw.get()] if raw.get() else []),
                              self.document_titles, display.get())
        url = choices["url"]
        if url != raw.get():
            # Preserve typed input while storing only raw addresses.
            setattr(self, guard, True)
            try:
                raw.set(url)
            finally:
                setattr(self, guard, False)
            self._raw_url_changed(kind, decorate=False)

    def _raw_url_changed(self, kind: str, decorate: bool = True) -> None:
        if getattr(self, f"_updating_{kind}_url"):
            return
        raw, _display, _combo, title = self._url_controls(kind)
        title.set(self.document_titles.get(raw.get().strip(), ""))
        if kind == "source":
            self._request_ids["source"] += 1
            self._pending_online_reads.pop("source", None)
            self.refresh_source_button.configure(state="normal")
            if self.source_type.get() == "kdocs":
                self.local_sheets = []
        if decorate:
            self._refresh_url_choices(kind)

    def _refresh_target_url_choices(self) -> None:
        self._refresh_url_choices("target")

    def _target_url_edited(self, *_args) -> None:
        self._url_edited("target")

    def _target_raw_url_changed(self, *_args) -> None:
        self._raw_url_changed("target")

    def refresh_source_sheets(self, auto: bool = False) -> None:
        if not self.source_url.get().strip():
            if not auto:
                messagebox.showerror("请填写表格链接", "请填写来源表格链接。", parent=self)
            return
        if self.source_type.get() != "kdocs":
            self.source_type.set("kdocs")
        self.refresh_local_sheets(show_errors=not auto)

    def refresh_online_sheets(self, auto: bool = False) -> None:
        url = self.kdocs_url.get().strip()
        if not url:
            if auto:
                return
            messagebox.showerror("请填写表格链接", "请先填写目标表格链接，再刷新工作表。", parent=self)
            return
        if auto and url == self.last_online_sheet_url:
            return
        self._start_online_read("target", url, not auto)

    def _start_online_read(self, kind: str, url: str, show_errors: bool) -> None:
        pending = self._pending_online_reads.get(kind)
        if pending is not None and pending[1] == url:
            return

        self._request_ids[kind] += 1
        request_id = self._request_ids[kind]
        self._pending_online_reads[kind] = (request_id, url)
        button = self.refresh_source_button if kind == "source" else self.refresh_target_button
        button.configure(state="disabled")
        if kind == "source":
            self.source_doc_title.set("正在读取…")
        else:
            self.target_doc_title.set("正在读取…")
        self.read_status.set("正在后台读取表格，您可以继续编辑配置…")

        # Keep the worker independent from this Toplevel. A browser read can outlive
        # the dialog, and retaining ``self`` from that thread lets Tk variables be
        # finalized off the main thread when the window has already been closed.
        browser_read_lock = self._browser_read_lock
        browser_mode = self.browser_mode
        cdp_url = self.cdp_url
        log = self.log
        read_document = self.read_document or read_online_document_info
        online_results = self._online_results
        online_workers = self._online_workers
        online_workers_lock = self._online_workers_lock

        def worker() -> None:
            info: dict[str, Any] | None = None
            error: str | None = None
            try:
                # One browser profile serves one connection at a time.
                with browser_read_lock:
                    info = read_document(
                        url, browser_mode, cdp_url, log
                    )
            except Exception as exc:
                error = str(exc)
            finally:
                online_results.put(
                    (kind, request_id, url, show_errors, info, error)
                )
                with online_workers_lock:
                    online_workers.discard(threading.current_thread())

        thread = threading.Thread(target=worker, daemon=True)
        with self._online_workers_lock:
            self._online_workers.add(thread)
        try:
            thread.start()
        except Exception:
            with self._online_workers_lock:
                self._online_workers.discard(thread)
            raise
        if self._online_poll_after_id is None:
            self._online_poll_after_id = self.after(50, self._drain_online_results)

    def destroy(self) -> None:
        self._local_reader.cancel()
        if self._online_poll_after_id is not None:
            try:
                self.after_cancel(self._online_poll_after_id)
            except tk.TclError:
                pass
            self._online_poll_after_id = None
        self._pending_online_reads.clear()
        super().destroy()

    def _drain_online_results(self) -> None:
        self._online_poll_after_id = None
        while True:
            try:
                kind, request_id, url, show_errors, info, error = self._online_results.get_nowait()
            except queue.Empty:
                break
            if request_id != self._request_ids[kind]:
                continue

            self._pending_online_reads.pop(kind, None)
            button = self.refresh_source_button if kind == "source" else self.refresh_target_button
            button.configure(state="normal")
            if kind == "target" and url != self.kdocs_url.get().strip():
                continue
            if kind == "source" and (self.source_type.get() != "kdocs" or url != self.source_url.get().strip()):
                continue
            if error is not None:
                if kind == "source":
                    self.source_doc_title.set("读取失败")
                    title = "读取来源工作表失败"
                else:
                    self.target_doc_title.set("读取失败")
                    self.last_online_sheet_url = ""
                    title = "读取目标工作表失败"
                self.read_status.set("读取失败，已保留原有工作表配置。请刷新重试或检查浏览器登录状态。")
                self.log(f"{title}：{error}")
                if show_errors:
                    messagebox.showerror(title, user_error_text(error), parent=self)
                continue

            sheets = list((info or {}).get("sheets") or [])
            document_title = str((info or {}).get("title") or "")
            if document_title:
                self.document_titles[url] = document_title
                if self.on_document_title is not None:
                    self.on_document_title(url, document_title)
            if kind == "source":
                self.local_sheets = sheets
                self.source_doc_title.set(document_title)
            else:
                self.online_sheets = sheets
                self.target_doc_title.set(document_title)
                self.last_online_sheet_url = url
            self._refresh_target_url_choices()
            self._refresh_url_choices("source")
            self.read_status.set(f"已读取 {len(sheets)} 个工作表。")

        if self._pending_online_reads:
            self._online_poll_after_id = self.after(50, self._drain_online_results)

    def _region_sheet_choices(self, key: str) -> list[str]:
        return self.local_sheets if key == "source_sheet" else self.online_sheets

    def add_region(self) -> None:
        dialog = RegionDialog(self, "添加区域", local_sheets=self.local_sheets, online_sheets=self.online_sheets,
                              sheet_provider=self._region_sheet_choices)
        if dialog.result:
            self.regions.append(dialog.result)
            self.refresh_regions()

    def edit_region(self) -> None:
        selected = self.region_tree.selection()
        if not selected:
            return
        index = self.region_tree.index(selected[0])
        dialog = RegionDialog(
            self,
            "编辑写入区域",
            self.regions[index],
            local_sheets=self.local_sheets,
            online_sheets=self.online_sheets,
            sheet_provider=self._region_sheet_choices,
        )
        if dialog.result:
            self.regions[index] = dialog.result
            self.refresh_regions()

    def copy_region(self) -> None:
        selected = self.region_tree.selection()
        if not selected:
            messagebox.showinfo("复制写入区域", "请先选择要复制的写入区域。", parent=self)
            return
        index = self.region_tree.index(selected[0])
        source = self.regions[index]
        copied = RegionRow(
            source_sheet=source.source_sheet,
            source_start=source.source_start,
            source_end=source.source_end,
            target_sheet=source.target_sheet,
            target_start=source.target_start,
            target_end=source.target_end,
        )
        self.regions.insert(index + 1, copied)
        self.refresh_regions()
        new_item = self.region_tree.get_children()[index + 1]
        self.region_tree.selection_set(new_item)
        self.region_tree.focus(new_item)
        self.region_tree.see(new_item)

    def remove_region(self) -> None:
        selected = self.region_tree.selection()
        if not selected:
            return
        count = len(selected)
        if not messagebox.askyesno(
            "确认删除",
            f"确定删除选中的 {count} 个写入区域吗？",
            parent=self,
        ):
            return
        for item in reversed(selected):
            del self.regions[self.region_tree.index(item)]
        self.refresh_regions()

    def build_current_config(self) -> DocumentConfig | None:
        kdocs_url = self.kdocs_url.get().strip()
        local_file = self.local_file.get().strip()
        source_type = self.source_type.get()
        source_url = self.source_url.get().strip()
        if not kdocs_url or not self.regions:
            return None
        if source_type == "excel" and not local_file:
            return None
        if source_type == "kdocs" and not source_url:
            return None
        name = self.config_name.get().strip() or Path(local_file).stem or "未命名配置"
        return DocumentConfig(
            name=name,
            kdocs_url=kdocs_url,
            local_file=local_file,
            regions=list(self.regions),
            source_type=source_type,
            source_url=source_url,
        )

    def refresh_regions(self) -> None:
        for item in self.region_tree.get_children():
            self.region_tree.delete(item)
        for region in self.regions:
            self.region_tree.insert(
                "",
                "end",
                values=(
                    region.source_sheet,
                    region.source_start,
                    region.source_end,
                    region.target_sheet,
                    region.target_start,
                    region.target_end,
                ),
            )

    def on_ok(self) -> None:
        kdocs_url = self.kdocs_url.get().strip()
        local_file = self.local_file.get().strip()
        source_type = self.source_type.get()
        source_url = self.source_url.get().strip()
        if not kdocs_url:
            messagebox.showerror("配置未填完整", "请填写目标表格链接。", parent=self)
            self.target_url_combo.focus_set()
            return
        if source_type == "excel" and not local_file:
            messagebox.showerror("配置未填完整", "请选择本地表格文件。", parent=self)
            self.local_file_entry.focus_set()
            return
        if source_type == "kdocs" and not source_url:
            messagebox.showerror("配置未填完整", "请填写来源表格链接。", parent=self)
            self.source_url_combo.focus_set()
            return
        if not self.regions:
            messagebox.showerror("配置未填完整", "请至少添加一个写入区域。", parent=self)
            return
        config = self.build_current_config()
        if config is None:
            return
        if self.on_save is not None and not self.on_save(config, self.document_titles):
            messagebox.showerror("保存配置失败", "请检查配置文件和目录权限，然后重试。", parent=self)
            return
        self.result = config
        self.destroy()


class WpsWriterFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc, task_registry: Any | None = None) -> None:
        super().__init__(parent)
        self.task_registry = task_registry
        self._remote_messages = queue.Queue()
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.browser_event_queue: queue.Queue[tuple[bool, str, bool]] = queue.Queue()
        self.login_event_queue: queue.Queue[tuple[str, str, WpsLoginStatus]] = queue.Queue()
        self.browser_endpoint_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.worker: threading.Thread | None = None
        self._operation_token: CancellationToken | None = None
        self._operation_cancellable = False
        self.overwrite_selected = tk.BooleanVar(master=self, value=False)
        self.browser_worker: threading.Thread | None = None
        self.configs: list[DocumentConfig] = []
        self._config_load_error: WpsConfigError | None = None
        self._drain_after_id: str | None = None
        self._viewport_width_binding = None
        self._fixed_execution_parent = getattr(parent, "fixed_execution_parent", None)
        self._login_poll_after_id: str | None = None
        self._pending_login = False
        self._pending_login_url: str | None = None
        self._browser_worker_starts_login = False

        self.recent_urls: list[str] = []
        self.document_titles: dict[str, str] = {}
        self.browser_mode = tk.StringVar(master=self, value="managed_cdp")
        self.cdp_url = tk.StringVar(master=self, value="http://127.0.0.1:9222")
        self.browser_status = tk.StringVar(master=self, value="尚未检查浏览器连接")
        self.login_status = tk.StringVar(master=self, value="尚未检查")

        self.create_widgets()
        self.load_initial_config()
        self.schedule_drain_logs()
        self.bind("<Map>", self._schedule_login_check, add="+")
        self.bind("<Unmap>", self._pause_hidden_page, add="+")
        self.browser_mode.trace_add("write", self._invalidate_login_status)
        self.cdp_url.trace_add("write", self._invalidate_login_status)

    def create_widgets(self) -> None:
        root = ttk.Frame(self)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1, minsize=DOCUMENT_CONFIGS_MIN_HEIGHT)

        card_padding = px(self, CARD_PAD)
        file_frame = ttk.LabelFrame(root, text="浏览器连接", padding=card_padding)
        file_frame.grid(row=0, column=0, sticky="ew")

        browser_actions = ttk.Frame(file_frame)
        browser_actions.grid(row=0, column=0, padx=8, pady=6, sticky="ew")
        settings = ttk.Frame(file_frame)
        settings.columnconfigure(0, weight=1)
        settings.grid(row=2, column=0, padx=8, pady=(0, 8), sticky="ew")
        settings.grid_remove()

        mode_frame = SegmentedGroup(settings, variable=self.browser_mode, choices=(
            ("managed_cdp", "WPS 专用浏览器（推荐）"),
            ("cdp", "连接已打开的浏览器"),
        ))
        mode_frame.grid(row=0, column=0, columnspan=2, pady=(0, 6), sticky="w")
        ttk.Label(settings, text="浏览器连接地址").grid(row=1, column=0, sticky="w")
        ttk.Entry(settings, textvariable=self.cdp_url, width=16).grid(row=2, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(settings, textvariable=self.browser_status, style="Muted.TLabel").grid(row=3, column=0, sticky="w")
        self.start_browser_button = ttk.Button(
            browser_actions,
            text="登录 WPS",
            command=self.start_wps_browser,
        )
        self.start_browser_button.pack(side="left")
        self.check_browser_button = ttk.Button(
            browser_actions,
            text="刷新登录状态",
            command=self.check_wps_browser,
        )
        self.check_browser_button.pack(side="left", padx=(8, 0))
        def toggle_connection_settings() -> None:
            if settings.winfo_manager():
                settings.grid_remove()
                connection_button.configure(text="连接设置")
            else:
                settings.grid()
                connection_button.configure(text="收起连接设置")

        connection_button = ttk.Button(browser_actions, text="连接设置", command=toggle_connection_settings)
        connection_button.pack(side="left", padx=(8, 0))
        self.login_status_label = ttk.Label(
            file_frame, textvariable=self.login_status, wraplength=600
        )
        self.login_status_label.grid(row=1, column=0, padx=8, pady=(0, 6), sticky="w")
        browser_width = None

        def resize_browser_labels(event) -> None:
            nonlocal browser_width
            if event.width == browser_width:
                return
            browser_width = event.width
            self.login_status_label.configure(wraplength=max(160, event.width - 24))

        file_frame.bind("<Configure>", resize_browser_labels)
        file_frame.columnconfigure(0, weight=1)

        mapping_frame = ttk.LabelFrame(root, text="写入配置", padding=card_padding)
        mapping_frame.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        mapping_frame.columnconfigure(0, weight=1)
        mapping_frame.rowconfigure(1, weight=1)

        self.mapping_toolbar = ttk.Frame(mapping_frame)
        self.mapping_toolbar.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 0))
        self.mapping_toolbar.columnconfigure(2, weight=1)

        self.mapping_primary_toolbar = ttk.Frame(self.mapping_toolbar)
        self.mapping_primary_toolbar.grid(row=0, column=0, sticky="w")
        primary_actions = [
            ("添加配置", self.add_config),
            ("编辑", self.edit_config),
            ("删除", self.remove_config),
        ]
        for column, (text, command) in enumerate(primary_actions):
            ttk.Button(
                self.mapping_primary_toolbar,
                text=text,
                command=command,
                width=0,
            ).grid(row=0, column=column, padx=(0 if column == 0 else 4, 0))

        self.mapping_sort_toolbar = ttk.Frame(self.mapping_toolbar)
        self.mapping_sort_toolbar.grid(
            row=0, column=3, sticky="e", padx=(12, 0)
        )
        ttk.Button(
            self.mapping_sort_toolbar, text="上移", command=self.move_config_up, width=0
        ).pack(side="left")
        ttk.Button(
            self.mapping_sort_toolbar, text="下移", command=self.move_config_down, width=0
        ).pack(side="left", padx=(4, 0))

        self.more_config_button = ttk.Button(
            self.mapping_toolbar, text="更多配置操作  ▾", width=0, command=self.show_config_actions,
        )
        self.more_config_button.grid(row=0, column=1, sticky="w", padx=(4, 0))
        self.more_config_button.bind("<Down>", lambda _event: self.more_config_button.invoke())
        viewport = getattr(self.winfo_toplevel(), "page_viewport", None)
        sort_on_first_row = None

        def fit_mapping_toolbar(event):
            nonlocal sort_on_first_row
            width = event.width
            if viewport is not None:
                width = viewport.canvas.winfo_width() - 2 * (self.master.winfo_x() + card_padding + 8)
            required = sum(widget.winfo_reqwidth() for widget in (
                self.mapping_primary_toolbar, self.more_config_button, self.mapping_sort_toolbar)) + 16
            fits = width >= required
            if fits != sort_on_first_row:
                sort_on_first_row = fits
                self.mapping_sort_toolbar.grid_configure(row=0 if fits else 1, column=3 if fits else 0,
                                                         columnspan=1 if fits else 4, pady=(0, 0) if fits else (4, 0))

        self.mapping_toolbar.bind("<Configure>", fit_mapping_toolbar)

        # The table owns horizontal scrolling. Its column widths must not
        # propagate into the tool page and widen the toolbox's outer viewport.
        tree_frame = ttk.Frame(mapping_frame, width=1)
        tree_frame.grid_propagate(False)
        tree_frame.grid(row=1, column=0, sticky="nsew", padx=8, pady=8)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        columns = ("name", "source_type", "source", "kdocs_url", "region_count", "summary")
        self.tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=3,
            style=configure_wps_tree_style(self),
        )
        self.tree.heading("name", text="配置名称")
        self.tree.heading("source_type", text="数据来源")
        self.tree.heading("source", text="来源文件或链接")
        self.tree.heading("kdocs_url", text="目标表格链接")
        self.tree.heading("region_count", text="区域数量")
        self.tree.heading("summary", text="首个写入区域")
        column_widths = (180, 100, 260, 230, 90, 320)
        for column, width in zip(columns, column_widths):
            self.tree.heading(column, anchor="center")
            self.tree.column(
                column, width=width, minwidth=width,
                anchor="center" if column in {"source_type", "region_count"} else "w", stretch=False,
            )

        configured_width = None

        def resize_config_columns(event) -> None:
            nonlocal configured_width
            # Keep readable minimum widths and distribute extra table space;
            # narrow pages scroll inside the table rather than growing wider.
            available = max(sum(column_widths), event.width - 2)
            if available == configured_width:
                return
            configured_width = available
            remaining = available
            for index, (column, width) in enumerate(zip(columns, column_widths)):
                actual_width = (
                    remaining if index == len(columns) - 1
                    else round(available * width / sum(column_widths))
                )
                self.tree.column(column, width=actual_width)
                remaining -= actual_width

        self.tree.bind("<Configure>", resize_config_columns)
        self.tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.tree.configure(xscrollcommand=horizontal_scrollbar.set)
        self.tree.configure(yscrollcommand=scrollbar.set)
        tree_frame.configure(height=self.tree.winfo_reqheight() + horizontal_scrollbar.winfo_reqheight())
        self.tree.bind("<Double-1>", lambda _event: not self._operation_token and self.edit_config())
        self.tree.bind("<Delete>", lambda _event: not self._operation_token and self.remove_config())
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self.update_selection_status())

        self.execution_toolbar = ttk.Frame(self._fixed_execution_parent or root, style="ActionStrip.TFrame",
                                          padding=(px(self, SP_2), px(self, SP_1)))
        if self._fixed_execution_parent is None:
            self.execution_toolbar.grid(row=2, column=0, sticky="ew", pady=(px(self, SP_3), 0))
        else:
            self.bind("<Map>", self._map_fixed_execution, add="+")
            self.bind("<Unmap>", self._map_fixed_execution, add="+")
        self.execution_toolbar.columnconfigure(0, weight=1)
        self.selection_status = tk.StringVar(master=self, value="选择要预览或写入的配置。")
        selection_label = ttk.Label(
            self.execution_toolbar,
            textvariable=self.selection_status,
            style="Muted.TLabel", wraplength=px(self, 360),
        )
        selection_label.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, px(self, SP_1)))
        self.overwrite_check = ttk.Checkbutton(
            self.execution_toolbar, text="覆盖目标已有值与公式", variable=self.overwrite_selected,
        )
        self.overwrite_check.grid(row=3, column=0, columnspan=4, sticky="w", pady=(px(self, SP_1), 0))
        preview_button = self.preview_button = ttk.Button(self.execution_toolbar, text="预览", command=self.preview)
        preview_button.grid(row=1, column=2, sticky="e", padx=(0, px(self, SP_2)))
        write_button = self.write_button = ttk.Button(
            self.execution_toolbar, text="开始写入", command=self.write, style="WorkspacePrimary.TButton"
        )
        write_button.grid(row=1, column=3, sticky="e")
        self.cancel_button = ttk.Button(
            self.execution_toolbar, text="取消任务", command=self.cancel_operation,
            state="disabled", style="Danger.TButton"
        )
        self.cancel_button.grid(row=1, column=1, sticky="e", padx=(0, px(self, SP_2)))
        self.cancel_button.grid_remove()
        self.operation_progress = ttk.Progressbar(self.execution_toolbar, mode="indeterminate")
        self.operation_progress.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(px(self, SP_1), 0))
        self.operation_progress.grid_remove()

        self.log_console = LogConsole(
            root, module="WPS写入工具", directory=LOG_DIR / "runs", compact=True, show_status=False
        )
        self.execution_status = ttk.Label(
            self.execution_toolbar, textvariable=self.log_console.status, wraplength=px(self, 160),
        )
        self.execution_status.grid(row=1, column=0, sticky="w", padx=(0, px(self, SP_2)))

        def fit_execution_labels(event):
            width = event.width
            if viewport is not None and self._fixed_execution_parent is None:
                if not self.winfo_ismapped():
                    return
                # The toolbar can stay wider than the viewport when its own
                # wrapped label is the control keeping the form from shrinking.
                width = viewport.canvas.winfo_width() - 2 * self.master.winfo_x()
            if width <= 1:
                return
            selection_wrap = max(1, width - px(self, SP_3 * 2))
            buttons_width = preview_button.winfo_reqwidth() + write_button.winfo_reqwidth()
            buttons_width += self.cancel_button.winfo_reqwidth() + px(self, SP_3 * 2)
            status_wrap = max(1, width - buttons_width - px(self, SP_3 * 2))
            if int(selection_label.cget("wraplength")) != selection_wrap:
                selection_label.configure(wraplength=selection_wrap)
            if int(self.execution_status.cget("wraplength")) != status_wrap:
                self.execution_status.configure(wraplength=status_wrap)

        self.execution_toolbar.bind("<Configure>", fit_execution_labels)
        if viewport is not None:
            def fit_viewport(event):
                if self.winfo_ismapped():
                    fit_mapping_toolbar(event)
                    if self._fixed_execution_parent is None:
                        fit_execution_labels(event)

            canvas = viewport.canvas
            binding = canvas.bind("<Configure>", fit_viewport, add="+")
            self._viewport_width_binding = (canvas, binding)
        self.module_log_frame = self.log_console
        self.module_log_frame.grid(row=3, column=0, sticky="ew", pady=(12, 0))

    def _map_fixed_execution(self, event):
        if event.widget is self:
            if event.type == tk.EventType.Map:
                self.execution_toolbar.grid(row=1, column=0, sticky="ew")
            else:
                self.execution_toolbar.grid_remove()

    def show_config_actions(self) -> None:
        anchor = self.more_config_button
        owner = self.winfo_toplevel()
        popup = tk.Toplevel(anchor)
        popup.withdraw()
        popup.transient(owner)
        popup.overrideredirect(True)
        panel = ttk.Frame(popup, style="Card.TFrame", padding=5, borderwidth=1, relief="solid")
        panel.pack(fill="both", expand=True)

        def close(event=None):
            popup.destroy()
            if anchor.winfo_ismapped():
                anchor.focus_force()
            return "break"

        def run(command):
            close()
            command()

        def dismiss_on_click(event):
            if event.widget is popup:
                return close()

        def dismiss_on_blur():
            if popup.winfo_exists():
                focused = popup.focus_displayof()
                if focused is None or focused.winfo_toplevel() is not popup:
                    popup.destroy()

        items = []
        for label, command in (
            ("复制所选配置", self.copy_config),
            ("导入配置", self.import_config),
            ("导出配置", self.export_config),
        ):
            item = ttk.Button(panel, text=label, style="MenuItem.TButton",
                              command=lambda action=command: run(action))
            item.pack(fill="x")
            items.append(item)

        def focus_item(index):
            items[index % len(items)].focus_set()
            return "break"

        for index, item in enumerate(items):
            item.bind("<Up>", lambda _event, current=index: focus_item(current - 1))
            item.bind("<Down>", lambda _event, current=index: focus_item(current + 1))
            item.bind("<Return>", lambda _event, selected=item: selected.invoke())

        popup.bind("<Escape>", close)
        popup.bind("<ButtonPress-1>", dismiss_on_click)
        popup.bind("<FocusOut>", lambda _event: owner.after_idle(dismiss_on_blur))
        popup.update_idletasks()
        width = max(anchor.winfo_width(), popup.winfo_reqwidth())
        height = popup.winfo_reqheight()
        x = min(anchor.winfo_rootx(), owner.winfo_rootx() + owner.winfo_width() - width)
        y = anchor.winfo_rooty() + anchor.winfo_height() + 4
        if y + height > owner.winfo_rooty() + owner.winfo_height():
            y = max(owner.winfo_rooty(), anchor.winfo_rooty() - height - 4)
        popup.geometry(f"{width}x{height}+{x}+{y}")
        popup.deiconify()
        popup.grab_set()
        items[0].focus_set()

    def remote_document_reader(self):
        registry = self.task_registry
        if getattr(registry, "remote_business", False) is not True:
            return None

        def read(url, browser_mode, cdp_url, log):
            return registry.wps_read(
                "read_online_document_info", dict(url=url, browser_mode=browser_mode, cdp_url=cdp_url), log
            )

        return read

    def _save_document_config(self, config, titles, *, index=None) -> bool:
        previous = self.configs, self.document_titles, self.recent_urls
        self.configs = list(self.configs)
        self.document_titles = {**self.document_titles, **titles}
        if index is None:
            self.configs.append(config)
        else:
            self.configs[index] = config
        if not self.save_current_config():
            self.configs, self.document_titles, self.recent_urls = previous
            return False
        self.refresh_tree()
        return True

    def _open_config_dialog(self, index=None) -> None:
        initial = self.configs[index] if index is not None else None
        DocumentConfigDialog(
            self,
            "编辑配置" if initial else "添加配置",
            initial,
            recent_urls=self.recent_urls,
            browser_mode=self.browser_mode.get(),
            cdp_url=self.cdp_url.get().strip(),
            log=self.log,
            document_titles=self.document_titles,
            read_document=self.remote_document_reader(),
            on_save=lambda config, titles: self._save_document_config(config, titles, index=index),
        )

    def add_config(self) -> None:
        self._open_config_dialog()

    def edit_config(self) -> None:
        selected = self.tree.selection()
        if selected:
            self._open_config_dialog(self.tree.index(selected[0]))

    def copy_config(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("复制配置", "请先选择要复制的配置。", parent=self)
            return
        index = self.tree.index(selected[0])
        source = self.configs[index]
        copied = DocumentConfig(
            name=f"{source.name}（副本）",
            kdocs_url=source.kdocs_url,
            local_file=source.local_file,
            source_type=source.source_type,
            source_url=source.source_url,
            regions=[
                RegionRow(
                    source_sheet=region.source_sheet,
                    source_start=region.source_start,
                    source_end=region.source_end,
                    target_sheet=region.target_sheet,
                    target_start=region.target_start,
                    target_end=region.target_end,
                )
                for region in source.regions
            ],
        )
        self.configs.insert(index + 1, copied)
        self.refresh_tree()
        new_item = self.tree.get_children()[index + 1]
        self.tree.selection_set(new_item)
        self.tree.focus(new_item)
        self.tree.see(new_item)
        self.save_current_config()

    def remove_config(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        count = len(selected)
        if not messagebox.askyesno(
            "确认删除",
            f"确定删除选中的 {count} 项配置吗？",
            parent=self,
        ):
            return
        for item in reversed(selected):
            del self.configs[self.tree.index(item)]
        self.refresh_tree()
        self.save_current_config()

    def move_config_up(self) -> None:
        indexes = self.selected_config_indexes()
        if not indexes:
            return
        indexes = sorted(indexes)
        for index in indexes:
            if index == 0:
                continue
            self.configs[index - 1], self.configs[index] = self.configs[index], self.configs[index - 1]
        new_indexes = [max(0, index - 1) for index in indexes]
        self.refresh_tree()
        self.select_config_indexes(new_indexes)
        self.save_current_config()

    def move_config_down(self) -> None:
        indexes = self.selected_config_indexes()
        if not indexes:
            return
        indexes = sorted(indexes, reverse=True)
        last = len(self.configs) - 1
        for index in indexes:
            if index >= last:
                continue
            self.configs[index + 1], self.configs[index] = self.configs[index], self.configs[index + 1]
        new_indexes = [min(last, index + 1) for index in indexes]
        self.refresh_tree()
        self.select_config_indexes(new_indexes)
        self.save_current_config()

    def select_config_indexes(self, indexes: list[int]) -> None:
        children = self.tree.get_children()
        items = [children[index] for index in sorted(set(indexes)) if 0 <= index < len(children)]
        if not items:
            self.update_selection_status()
            return
        self.tree.selection_set(items)
        self.tree.focus(items[0])
        self.tree.see(items[0])
        self.update_selection_status()

    def update_selection_status(self) -> None:
        indexes = self.selected_config_indexes()
        if not self._operation_token:
            _add, edit, remove = self.mapping_primary_toolbar.winfo_children()
            up, down = self.mapping_sort_toolbar.winfo_children()
            for widget, enabled in (
                (edit, len(indexes) == 1), (remove, bool(indexes)),
                (up, any(index > 0 and index - 1 not in indexes for index in indexes)),
                (down, any(index < len(self.configs) - 1 and index + 1 not in indexes for index in indexes)),
                (self.preview_button, bool(indexes)), (self.write_button, bool(indexes)),
            ):
                widget.state(["!disabled" if enabled else "disabled"])
        if not indexes:
            self.selection_status.set("选择要预览或写入的配置。")
        elif len(indexes) == 1:
            config = self.configs[indexes[0]]
            target = self.document_titles.get(config.kdocs_url, "")
            first = next(iter(config.regions), None)
            if first:
                target_range = f"{first.target_sheet}!{first.target_start}:{first.target_end}"
                target = " / ".join(filter(None, (target, target_range)))
            more = len(config.regions) - 1
            suffix = f"等 {len(config.regions)} 个区域" if more > 0 else ""
            self.selection_status.set(f"{config.name} → {target}{suffix}" if target else f"已选择 {config.name}")
        else:
            self.selection_status.set(f"已选择 {len(indexes)} 项配置。")

    def refresh_tree(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for config in self.configs:
            first = config.regions[0] if config.regions else None
            summary = ""
            if first:
                try:
                    summary = (
                        f"{first.source_sheet}!{range_from_cells(first.source_start, first.source_end)} -> "
                        f"{first.target_sheet}!{range_from_cells(first.target_start, first.target_end)}"
                    )
                except Exception:
                    summary = (
                        f"{first.source_sheet}!{first.source_start}:{first.source_end} -> "
                        f"{first.target_sheet}!{first.target_start}:{first.target_end}"
                    )
            self.tree.insert(
                "",
                "end",
                values=(
                    config.name,
                    "金山文档" if config.source_type == "kdocs" else "本地表格",
                    config.source_url if config.source_type == "kdocs" else config.local_file,
                    config.kdocs_url,
                    len(config.regions),
                    summary,
                ),
            )
        self.update_selection_status()

    def log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{timestamp}] {message}" if message.strip() else message)

    def start_wps_browser(self, initial_url: str | None = None) -> None:
        self.browser_mode.set("managed_cdp")
        self.save_current_config()
        self._run_browser_action(start=True, initial_url=initial_url)

    def check_wps_browser(self, *, quiet: bool = False) -> None:
        self._run_browser_action(start=False, quiet=quiet)

    def _invalidate_login_status(self, *_args) -> None:
        self.login_status.set("尚未检查")
        self.login_status_label.configure(style="Muted.TLabel")

    def _schedule_login_check(self, event) -> None:
        if event.widget is not self:
            return
        self.schedule_drain_logs()
        if self._login_poll_after_id is None:
            # The toolbox also constructs this page during hidden warmup.
            # Check only once it is visible, without delaying page creation.
            self._login_poll_after_id = self.after(750, self._poll_login_status)

    def _has_pending_work(self) -> bool:
        return self._pending_login or any(
            thread is not None and thread.is_alive()
            for thread in (self.worker, self.browser_worker)) or any(
            not pending.empty() for pending in (
                self.log_queue, self.login_event_queue,
                self.browser_event_queue, self._remote_messages,
                self.browser_endpoint_queue,
            )
        )

    def _pause_hidden_page(self, event) -> None:
        if event.widget is not self:
            return
        if self._login_poll_after_id is not None:
            self.after_cancel(self._login_poll_after_id)
            self._login_poll_after_id = None
        if not self._has_pending_work() and self._drain_after_id is not None:
            self.after_cancel(self._drain_after_id)
            self._drain_after_id = None

    def _poll_login_status(self) -> None:
        self._login_poll_after_id = None
        if not self.winfo_ismapped():
            return
        # 登录请求（排队中或正在打开浏览器）优先：此时再起一次状态轮询只会
        # 抢走浏览器进程，让登录窗口迟迟不出现。
        if not self._login_in_progress() and not (self.worker and self.worker.is_alive()):
            self.check_wps_browser(quiet=True)
        self._login_poll_after_id = self.after(LOGIN_STATUS_POLL_MS, self._poll_login_status)

    def _login_in_progress(self) -> bool:
        if self._pending_login:
            return True
        return bool(
            self._browser_worker_starts_login
            and self.browser_worker is not None
            and self.browser_worker.is_alive()
        )

    def _queue_login(self, initial_url: str | None) -> None:
        """Remember a click that arrived while a background check was running."""
        if self._pending_login:
            # 重复点击只更新目标地址，不重复排队，也不重复写日志。
            if initial_url:
                self._pending_login_url = initial_url
            return
        self._pending_login = True
        self._pending_login_url = initial_url
        self.browser_status.set("等待登录状态检查完成…")
        self.login_status.set("即将打开登录浏览器，请稍候…")
        self.login_status_label.configure(style="Muted.TLabel")
        self.log("登录请求已排队：正在等待本次登录状态检查结束，随后立即打开浏览器。")
        self.schedule_drain_logs()

    def _run_queued_login(self) -> None:
        """Start a queued login once the earlier browser probe has finished."""
        if not self._pending_login:
            return
        if self.browser_worker is not None and self.browser_worker.is_alive():
            return
        initial_url = self._pending_login_url
        self._pending_login = False
        self._pending_login_url = None
        self.log("登录状态检查已结束，正在打开登录浏览器…")
        self._run_browser_action(start=True, initial_url=initial_url)

    def _run_browser_action(
        self, *, start: bool, initial_url: str | None = None, quiet: bool = False
    ) -> None:
        if self.browser_worker and self.browser_worker.is_alive():
            if not start:
                return
            # 后台登录状态轮询（每 15 秒一次，单次可能持续数秒到十几秒）与
            # 用户点击共用同一个 worker。此前这里直接 return，点击「登录 WPS」
            # 会被静默丢弃：既不打开浏览器，也没有任何提示。改为排队执行。
            self._queue_login(initial_url)
            return
        self.start_browser_button.configure(state="disabled")
        self.check_browser_button.configure(state="disabled")
        self._browser_worker_starts_login = start
        if not quiet:
            self.browser_status.set("正在打开登录窗口…" if start else "正在检查…")
        if not quiet or self.login_status.get() == "尚未检查":
            self.login_status.set("正在打开登录浏览器…" if start else "正在检查…")
        cdp_url = self.cdp_url.get().strip()
        browser_mode = self.browser_mode.get()
        remote_config = self.current_runtime_config() if getattr(getattr(self, "task_registry", None), "remote_business", False) is True else None

        def worker() -> None:
            nonlocal cdp_url
            try:
                if browser_mode == "managed_cdp":
                    selected_url = select_managed_cdp_url(cdp_url)
                    if selected_url != cdp_url:
                        self.browser_endpoint_queue.put((cdp_url, selected_url))
                        cdp_url = selected_url
                        if remote_config is not None:
                            remote_config["cdp_url"] = cdp_url
                        self.log("原浏览器端口正由其他工作区使用，已为本工作区选择独立端口。")
                if remote_config is not None:
                    result = self.task_registry.wps_action("login" if start else "status", remote_config, [],
                        (lambda _message: None) if quiet else self.log, operation={"initial_url": initial_url})
                    self.login_event_queue.put((browser_mode, cdp_url, WpsLoginStatus(result["state"], result["message"])))
                    self.browser_event_queue.put((True, "专用浏览器已启动" if start else "登录状态检查完成", quiet))
                    return
                if start:
                    result = ensure_wps_dedicated_chrome(
                        cdp_url,
                        self.log,
                        initial_url=initial_url or "https://www.kdocs.cn/latest",
                        preload_url=True,
                    )
                    action = "已启动" if result.get("started") else "已连接"
                    message = f"专用浏览器{action}"
                else:
                    message = "登录状态检查完成"
                login = check_wps_login_status(
                    browser_mode, cdp_url, (lambda _message: None) if quiet else self.log
                )
                self.login_event_queue.put((browser_mode, cdp_url, login))
                self.browser_event_queue.put((True, message, quiet))
            except Exception as exc:
                self.login_event_queue.put((browser_mode, cdp_url, WpsLoginStatus(
                    "unknown", "暂时无法确认，请检查网络或浏览器后刷新登录状态。"
                )))
                self.browser_event_queue.put((False, getattr(exc, "log_details", str(exc)), quiet))

        self.browser_worker = self._start_tracked_thread(
            worker,
            name="wps-browser-start" if start else "wps-browser-check",
            blocks_shutdown=start,
        )

    def _start_tracked_thread(
        self,
        target,
        *,
        args: tuple[Any, ...] = (),
        name: str,
        blocks_shutdown: bool = True,
    ) -> threading.Thread:
        thread: threading.Thread
        # Automatic status probes only read browser state. They must not keep an
        # idle toolbox open; writes and explicit login launches remain protected.
        registry = self.task_registry if blocks_shutdown else None

        def tracked_target() -> None:
            try:
                target(*args)
            finally:
                if registry is not None:
                    registry.unregister_thread(thread)

        thread = threading.Thread(target=tracked_target, name=name, daemon=True)
        if registry is not None:
            registry.register_thread(thread)
        try:
            thread.start()
        except BaseException:
            if registry is not None:
                registry.unregister_thread(thread)
            raise
        self.schedule_drain_logs()
        return thread

    def detail_log(self, message: str, *, show_traceback: bool = True) -> None:
        if show_traceback and "Traceback (most recent call last)" in message:
            self.log_queue.put(message)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            now = datetime.now()
            log_path = LOG_DIR / f"wps_write_{now.strftime('%Y-%m-%d')}.log"
            line = redact(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as exc:
            self.log_queue.put(f"详细日志未能保存：{exc}；仍可复制本次运行日志。")

    def detail_log_prepared(self, action: str, prepared: list[PreparedMapping]) -> None:
        self.detail_log(f"{action}: {len(prepared)} region(s)")
        for item in prepared:
            sample = item.values[:3]
            self.detail_log(
                "REGION "
                f"index={item.index}; source={item.workbook_path}; "
                f"source_range={item.source_sheet}!{item.source_range}; "
                f"target={item.kdocs_url}; target_range={item.target_sheet}!{item.target_range}; "
                f"shape={item.rows}x{item.cols}; sample_first3={sample!r}"
            )

    def drain_logs(self) -> None:
        if self._drain_after_id is not None:
            self.after_cancel(self._drain_after_id)
        self._drain_after_id = None
        while True:
            try:
                previous_url, selected_url = self.browser_endpoint_queue.get_nowait()
            except queue.Empty:
                break
            if self.browser_mode.get() == "managed_cdp" and self.cdp_url.get().strip() == previous_url:
                self.cdp_url.set(selected_url)
                self.save_current_config()
        while True:
            try:
                title, error = self._remote_messages.get_nowait()
            except queue.Empty:
                break
            messagebox.showerror(title, user_error_text(error), parent=self)
        while True:
            try:
                browser_mode, cdp_url, login = self.login_event_queue.get_nowait()
            except queue.Empty:
                break
            if (browser_mode, cdp_url) != (self.browser_mode.get(), self.cdp_url.get().strip()):
                continue
            if self.login_status.get() != login.message:
                self.log("WPS 登录状态：" + login.message)
            self.login_status.set(login.message)
            self.login_status_label.configure(style={
                "logged_in": "Success.DiagnosticStatus.TLabel",
                "logged_out": "Warning.DiagnosticStatus.TLabel", "unknown": "Muted.TLabel",
            }[login.state])
        while True:
            try:
                success, status, quiet = self.browser_event_queue.get_nowait()
            except queue.Empty:
                break
            self.start_browser_button.configure(state="normal")
            self.check_browser_button.configure(state="normal")
            self.browser_status.set(status if success else "检查失败，请重试")
            if not quiet:
                self.log(status if success else "检查失败：" + status)
        chunks = []
        size = 0
        for _ in range(200):
            try:
                message = self.log_queue.get_nowait()
            except queue.Empty:
                break
            chunks.append(message.rstrip("\n") + "\n")
            size += len(message)
            terminal = any(marker in message for marker in (
                "操作失败：", "预览失败：", "暂时无法写入：", "检查失败：", "回读数据与来源不一致",
                "Traceback (most recent call last)", "写入完成：", "预览通过：",
                "任务已取消。已完成的写入请查看日志。",
            ))
            if terminal:
                is_success = "写入完成：" in message or "预览通过：" in message
                self.log_console.append("".join(chunks), preview=is_success)
                chunks.clear()
            if any(marker in message for marker in ("操作失败：", "预览失败：", "暂时无法写入：", "检查失败：", "回读数据与来源不一致")):
                diagnosis = explain_error(message) or ("任务执行失败", "点击“复制错误”提供完整日志；重试前核对是否已有部分写入。")
                self.log_console.finish("执行失败", *diagnosis)
            elif "Traceback (most recent call last)" in message:
                diagnosis = explain_error(message)
                if diagnosis:
                    self.log_console.finish("执行失败", *diagnosis)
            elif "写入完成：" in message or "预览通过：" in message:
                self.log_console.finish("已完成")
            elif "任务已取消。已完成的写入请查看日志。" in message:
                self.log_console.finish("已取消")
            if size >= 64_000:
                break
        if chunks:
            self.log_console.append("".join(chunks))
        if self._operation_token is not None and not (self.worker and self.worker.is_alive()):
            self._operation_token = None
            self._set_operation_controls(False)
            self.cancel_button.configure(state="disabled")
            self.cancel_button.grid_remove()
        # 排队中的登录必须在前一个浏览器探测线程结束后立刻执行；这里运行在
        # Tk 主线程，才能安全地再起线程并刷新按钮状态。
        self._run_queued_login()
        if self.winfo_ismapped() or self._has_pending_work():
            self.schedule_drain_logs()

    def schedule_drain_logs(self) -> None:
        if self._drain_after_id is not None:
            return
        try:
            self._drain_after_id = self.after(100, self.drain_logs)
        except tk.TclError:
            self._drain_after_id = None

    def destroy(self) -> None:
        if self._viewport_width_binding is not None:
            canvas, binding = self._viewport_width_binding
            canvas.unbind("<Configure>", binding)
            self._viewport_width_binding = None
        if self._login_poll_after_id is not None:
            try:
                self.after_cancel(self._login_poll_after_id)
            except tk.TclError:
                pass
            self._login_poll_after_id = None
        if self._drain_after_id is not None:
            try:
                self.after_cancel(self._drain_after_id)
            except tk.TclError:
                pass
            self._drain_after_id = None
        self._flush_pending_logs()
        if self._fixed_execution_parent is not None:
            self.execution_toolbar.destroy()
        super().destroy()

    def _flush_pending_logs(self) -> None:
        while not self.log_queue.empty():
            chunks = []
            for _ in range(200):
                try:
                    chunks.append(self.log_queue.get_nowait().rstrip("\n") + "\n")
                except queue.Empty:
                    break
            if chunks:
                self.log_console.append("".join(chunks), render=False)

    def clear_log(self) -> None:
        # Persist pending messages without drawing a run that is being closed.
        self._flush_pending_logs()
        self.log_console.begin()

    def save_log(self) -> None:
        # Compatibility for older callers: logs are now copied, never exported.
        self.log_console.copy_error()

    def load_initial_config(self) -> None:
        try:
            config = load_config()
        except WpsConfigError as exc:
            self._config_load_error = exc
            self.log(f"配置加载失败：{self.config_recovery_message()}")
            self.refresh_tree()
            return
        self._config_load_error = None
        runtime_config = normalize_runtime_config(config)
        if isinstance(config.get("kdocs_url"), str):
            runtime_config["recent_urls"] = update_recent_urls(runtime_config["recent_urls"], config["kdocs_url"])
        self._set_runtime_config(runtime_config)

    def config_recovery_message(self) -> str:
        return f"{self._config_load_error}。请备份并修复原文件，或将损坏文件移出配置目录，然后重新启动工具箱。"

    def document_config_from_config(self, row: dict[str, Any]) -> DocumentConfig:
        regions = []
        for region in row.get("regions", []):
            if not isinstance(region, dict):
                continue
            regions.append(
                RegionRow(
                    source_sheet=region.get("source_sheet", ""),
                    source_start=region.get("source_start", ""),
                    source_end=region.get("source_end", ""),
                    target_sheet=region.get("target_sheet", ""),
                    target_start=region.get("target_start", ""),
                    target_end=region.get("target_end", ""),
                )
            )
        return DocumentConfig(
            name=row.get("name", "") or Path(row.get("local_file", "")).stem or "未命名配置",
            kdocs_url=row.get("kdocs_url", ""),
            local_file=row.get("local_file", ""),
            regions=regions,
            source_type=row.get("source_type", "excel"),
            source_url=row.get("source_url", ""),
        )

    def remember_mapping_urls(self) -> None:
        urls = self.recent_urls
        for config in self.configs:
            urls = update_recent_urls(urls, config.kdocs_url)
            if config.source_type == "kdocs":
                urls = update_recent_urls(urls, config.source_url)
        self.recent_urls = urls

    def save_current_config(self) -> bool:
        self.remember_mapping_urls()
        try:
            self._persist_config(self.current_runtime_config())
        except WpsConfigError as exc:
            self.log(f"配置保存失败：{exc}")
            return False
        return True

    def _persist_config(self, config: dict[str, Any]) -> None:
        if self._config_load_error is not None:
            raise WpsConfigError(self.config_recovery_message())
        save_config(config)

    def remember_document_title(self, url: str, title: str) -> None:
        self.document_titles[url] = title
        self.save_current_config()

    def current_runtime_config(self) -> dict[str, Any]:
        return normalize_runtime_config(
            {
                "recent_urls": self.recent_urls,
                "document_titles": self.document_titles,
                "browser_mode": self.browser_mode.get(),
                "cdp_url": self.cdp_url.get(),
                "configs": [
                    {
                        "name": config.name,
                        "source_type": config.source_type,
                        "source_url": config.source_url,
                        "kdocs_url": config.kdocs_url,
                        "local_file": config.local_file,
                        "regions": [region.__dict__ for region in config.regions],
                    }
                    for config in self.configs
                ],
            }
        )

    def apply_runtime_config(self, config: dict[str, Any]) -> None:
        runtime_config = normalize_runtime_config(config)
        self._persist_config(runtime_config)
        self._set_runtime_config(runtime_config)

    def _set_runtime_config(self, config: dict[str, Any]) -> None:
        self.recent_urls = config["recent_urls"]
        self.document_titles = config.get("document_titles", {})
        self.browser_mode.set(config["browser_mode"])
        self.cdp_url.set(config["cdp_url"])
        self.configs = [self.document_config_from_config(row) for row in config["configs"]]
        self.remember_mapping_urls()
        self.refresh_tree()

    def import_config(self) -> None:
        path_text = filedialog.askopenfilename(
            parent=self,
            title="导入写入配置",
            filetypes=[("配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path_text:
            return
        try:
            runtime_config = load_config_export(Path(path_text))
            self.apply_runtime_config(runtime_config)
        except Exception as exc:
            messagebox.showerror("导入配置失败", user_error_text(exc, fallback="无法读取配置文件，请检查文件内容和访问权限。"), parent=self)
            self.log(f"导入配置失败：{exc}")
            return
        self.log(f"已导入配置：{Path(path_text).name}")
        messagebox.showinfo(
            "导入配置",
            "配置已导入并保存。使用前请选择本地源文件或填写来源链接，并填写目标表格链接。",
            parent=self,
        )

    def export_config(self) -> None:
        default_name = f"写入配置_{datetime.now().strftime('%Y%m%d')}.json"
        path_text = filedialog.asksaveasfilename(
            parent=self,
            title="导出写入配置",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path_text:
            return
        try:
            save_config_export(Path(path_text), self.current_runtime_config())
        except Exception as exc:
            messagebox.showerror("导出配置失败", user_error_text(exc, fallback="无法保存配置文件，请检查目录权限。"), parent=self)
            self.log(f"导出配置失败：{exc}")
            return
        self.log(f"配置已导出至：{path_text}")
        messagebox.showinfo("导出配置", "配置已导出。", parent=self)

    def selected_config_indexes(self) -> list[int]:
        selected = self.tree.selection()
        return sorted(self.tree.index(item) for item in selected)

    def flatten_configs(self, configs: list[DocumentConfig] | None = None) -> list[MappingRow]:
        mappings: list[MappingRow] = []
        for config in (configs if configs is not None else self.configs):
            for region in config.regions:
                mappings.append(
                    MappingRow(
                        kdocs_url=config.kdocs_url,
                        local_file=config.local_file,
                        source_sheet=region.source_sheet,
                        source_start=region.source_start,
                        source_end=region.source_end,
                        target_sheet=region.target_sheet,
                        target_start=region.target_start,
                        target_end=region.target_end,
                        source_type=config.source_type,
                        source_url=config.source_url,
                    )
                )
        return mappings

    def _set_operation_controls(self, running: bool):
        state = "disabled" if running else "normal"
        for widget in (self.preview_button, self.write_button, self.overwrite_check, self.more_config_button,
                       *self.mapping_primary_toolbar.winfo_children(), *self.mapping_sort_toolbar.winfo_children()):
            widget.configure(state=state)
        if running:
            self.operation_progress.grid()
            self.operation_progress.start(80)
        else:
            self.operation_progress.stop()
            self.operation_progress.grid_remove()
            self.update_selection_status()

    def cancel_operation(self) -> None:
        if self._operation_cancellable and self._operation_token is not None and self.worker and self.worker.is_alive():
            self._operation_token.cancel()
            self.cancel_button.configure(state="disabled")
            self.log_console.status.set("正在取消…")

    def write_in_progress(self) -> bool:
        return bool(self.worker and self.worker.is_alive() and not self._operation_cancellable)

    def _start_operation(self, run, *, preview: bool) -> None:
        token = CancellationToken()
        self._operation_token = token
        self._operation_cancellable = preview
        if preview:
            self.cancel_button.configure(state="normal")
            self.cancel_button.grid()
        self._set_operation_controls(True)

        def worker():
            try:
                run_with_checkpoint(token.raise_if_cancelled, lambda: run(token))
            except TaskCancelled:
                self.log("任务已取消。已完成的写入请查看日志。")

        self.worker = self._start_tracked_thread(worker, name="wps-preview" if preview else "wps-write")

    def _begin_operation(self, *, preview: bool) -> bool:
        self.clear_log()
        if not preview and not self.save_current_config():
            self.log("暂时无法写入：请先处理配置保存失败。")
            return False
        self.log_console.status.set("正在预览…" if preview else "正在检查写入配置…")
        return True

    def _local_operation(self, indexes: list[int], *, preview: bool, overwrite: bool = False) -> None:
        failure_title = "预览失败" if preview else "暂时无法写入"
        mappings = self.flatten_configs([self.configs[index] for index in indexes])
        mode, cdp = self.browser_mode.get(), self.cdp_url.get().strip()
        if not self._begin_operation(preview=preview):
            return

        def run(token):
            try:
                token.raise_if_cancelled()
                prepared = prepare_mappings(mappings, browser_mode=mode, cdp_url=cdp, log=self.log)
                token.raise_if_cancelled()
                if preview:
                    urls = len({item.kdocs_url for item in prepared})
                    self.detail_log_prepared("PREVIEW OK", prepared)
                    self.log(f"预览通过：共 {len(prepared)} 个写入区域，涉及 {urls} 份目标表格。")
                else:
                    self.detail_log_prepared("WRITE PREPARED", prepared)
                    self.write_worker(prepared, mode, cdp, overwrite=overwrite)
            except TaskCancelled:
                raise
            except Exception as exc:
                self.log(f"{failure_title}：{exc}")
                self.detail_log(traceback.format_exc())

        self._start_operation(run, preview=preview)

    def preview(self) -> None:
        self._run_selected_operation(preview=True)

    def write(self) -> None:
        self._run_selected_operation(preview=False)

    def _run_selected_operation(self, *, preview: bool) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在写入", "写入任务正在进行，请等待完成。", parent=self)
            return
        indexes = self.selected_config_indexes()
        if not indexes:
            messagebox.showerror("预览失败" if preview else "暂时无法写入", "请先选择至少一项配置，再预览或写入。", parent=self)
            return
        overwrite = self.overwrite_selected.get()
        targets = []
        if not preview:
            for index in indexes:
                config = self.configs[index]
                source = Path(config.local_file).name if config.source_type == "excel" else "在线表格"
                targets.extend(
                    (config.name, f"{source} / {region.source_sheet}!{region.source_start}:{region.source_end}"
                                  f" → {region.target_sheet}!{region.target_start}:{region.target_end}")
                    for region in config.regions
                )
        if not preview:
            from 电力工具箱.toolbox.page_support import confirm_submission

            effect = ("将覆盖已有数据和公式，来源空白会清空目标单元格。"
                      if overwrite else "仅填写空白单元格，保留已有值和公式。")
            if not confirm_submission(self, "核对 WPS 写入", "确认写入",
                                       (), targets, risk_level="warning" if overwrite else "info",
                                       summary_rows=(("核对范围", f"{len(indexes)} 项配置 · {len(targets)} 个区域"),
                                                     ("写入策略", effect))):
                return
        if getattr(getattr(self, "task_registry", None), "remote_business", False) is True:
            self._remote_write(indexes, preview=preview, overwrite=overwrite)
        else:
            self._local_operation(indexes, preview=preview, overwrite=overwrite)

    def _remote_write(self, indexes: list[int], *, preview: bool, overwrite: bool = False) -> None:
        config = self.current_runtime_config()
        if not self._begin_operation(preview=preview):
            return
        def worker(token):
            try:
                result = self.task_registry.wps_action("preview" if preview else "run", config, indexes, self.log,
                                                       operation={"overwrite": overwrite}, token=token)
                self.log(("预览通过：" if preview else "写入完成：") + result.get("message", "已完成"))
            except TaskCancelled:
                raise
            except Exception as exc:
                failure = getattr(exc, "log_details", str(exc))
                diagnosis = explain_error(str(exc))
                if hasattr(exc, "log_details") and diagnosis:
                    failure = diagnosis[0] + "\n" + failure
                self.log(("预览失败：" if preview else "操作失败：") + failure)
                if hasattr(exc, "log_details"):
                    # The business traceback already arrived through self.log.
                    # Keep it in the daily diagnostic file without replaying it.
                    self.detail_log(str(exc), show_traceback=False)
                else:
                    self.detail_log(traceback.format_exc())
        self._start_operation(worker, preview=preview)

    def write_worker(self, prepared: list[PreparedMapping], browser_mode: str, cdp_url: str, *, overwrite: bool) -> None:
        self.log(f"开始写入，共 {len(prepared)} 个区域。")
        run_prepared_writes(prepared, self.log, browser_mode=browser_mode, cdp_url=cdp_url, overwrite=overwrite)
        self.log(f"写入完成：{len(prepared)} 个区域已保存，回读核对一致。")


class App(tk.Tk):
    def __init__(self) -> None:
        from 电力工具箱.toolbox.ui.theme import configure_theme

        super().__init__()
        configure_theme(ttk.Style(self))
        self.title("WPS 写入工具")
        self.geometry("1120x760")
        self.minsize(980, 640)
        self.writer_frame = WpsWriterFrame(self)
        self.writer_frame.pack(fill="both", expand=True, padx=10, pady=10)
        center_window(self, 1120, 760)
        self.protocol("WM_DELETE_WINDOW", self._close_after_write)

    def _close_after_write(self) -> None:
        if self.writer_frame.write_in_progress():
            messagebox.showwarning("WPS 正在写入", "请等待保存与回读完成后再关闭窗口。", parent=self)
        else:
            self.destroy()


if __name__ == "__main__":
    if "--launch-browser" in sys.argv:
        launch_result = ensure_wps_dedicated_chrome(
            "http://127.0.0.1:9222", print
        )
        print(
            "WPS 专用浏览器已就绪"
            f"（{'已启动' if launch_result.get('started') else '已连接'}）。"
        )
    else:
        app = App()
        app.mainloop()
