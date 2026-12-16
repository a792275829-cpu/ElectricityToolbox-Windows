from __future__ import annotations

from toolbox_log_console import user_error_text
from toolbox_redaction import redact

import queue
import threading
import tkinter as tk
from toolbox_background_read import BackgroundRead

from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .ui.preview import PreviewCard
from .ui.tokens import CARD_GAP, px
from .ui.form import FormCard, segmented_row, validate_rows
from .file_dialogs import FileDialogState
from .page_support import add_path_chip_row, default_review_folder_for_date, open_directory
from .runtime import TaskRegistry, ToolPaths, load_module, node_executable, utf8_environment
from .review_classification import (apply_review_plan, default_template_folder, missing_review_stations,
                                    plan_review_folder, review_upload_manifest)
from .tasks import CancellationToken, ProcessRunner
from .widgets import ToolPage


def _resolve_default_input(results: queue.Queue, today: date, review_root: Path | None) -> None:
    # Keep filesystem access and worker references to Tk objects off the UI thread.
    try:
        if review_root is None and default_template_folder().parent.is_dir():
            review_root = default_template_folder().parent
        results.put((default_review_folder_for_date(today, review_root), None))
    except OSError as exc:
        results.put((None, str(exc)))


class SummaryUploadPage(ToolPage):
    tool_id = 'summary-upload'
    MODE_LABELS = {"summary": "仅汇总", "upload": "仅上传", "both": "汇总并上传"}

    def start_login(self) -> None:
        from .commands import login

        self.run_process(login(self.paths, self.tool_id), cwd=self.paths.private_uploader_dir,
                         action="login", status="正在打开登录窗口...")

    def __init__(
        self,
        parent: tk.Misc,
        paths: ToolPaths,
        registry: TaskRegistry,
        *,
        today: date | None = None,
        review_root: Path | None = None,
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="出清结果汇总上传",
            actions_below_content=True,
        )
        self.paths = paths
        self._file_dialogs: FileDialogState | None = None
        today = today or date.today()
        target_day = today + timedelta(days=1)
        default_input = (review_root or default_template_folder().parent) / f"{target_day.month}-{target_day.day}"
        self._default_input_results: queue.Queue = queue.Queue()
        self._input_edited = False
        self.input_dir = tk.StringVar(master=self, value=str(default_input))
        self.output_file = tk.StringVar(master=self, value=str(self.default_output_for(default_input)))
        self.mode = tk.StringVar(master=self, value="summary")
        self._preview_read = BackgroundRead(self)
        self._review = None

        form = FormCard(self.content, text="数据与功能")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.mode_summary = tk.StringVar(self)
        modes = segmented_row(form, row=0, label="执行功能", variable=self.mode,
                              choices=self.MODE_LABELS.items(), hint=self.mode_summary)
        mode_buttons = modes.buttons
        self.source_button = add_path_chip_row(
            form, row=1, label="复盘文件夹", variable=self.input_dir,
            command=self.choose_input_dir, required=True, kind="dir",
            placeholder="点击选择复盘文件夹…",
        )

        self.run_button = ttk.Button(self.actions, command=self.start_selected)
        self.preview_button = ttk.Button(self.actions, text="重新预览", command=self.preview_upload)
        self.open_button = ttk.Button(self.actions, text="打开输出目录", command=self.open_output_dir)
        self._output_directory = lambda: Path(self.output_file.get().strip()).expanduser().parent
        self.register_busy_widgets(
            self.source_button, self.run_button, self.preview_button, self.open_button,
            *mode_buttons,
        )
        self.review_panel = PreviewCard(
            self.content,
            text="预览上传文件",
            headings=("文件名", "识别场站/归类", "计划动作"),
            relayout=self.refresh_viewport,
        )
        self.review_panel.grid(row=1, column=0, sticky="ew", pady=(px(self, CARD_GAP), 0))
        self.review_panel.grid_remove()
        for variable in (self.input_dir, self.output_file, self.mode):
            variable.trace_add("write", self._invalidate_preview)
        self._previous_default_output = str(self.default_output_for(default_input))
        self.input_dir.trace_add("write", self._input_changed)
        self._update_mode()
        self._defaults_thread = threading.Thread(
            target=_resolve_default_input,
            args=(self._default_input_results, today, review_root),
            name="summary-folder-default", daemon=True,
        )
        self._defaults_thread.start()

    @property
    def file_dialogs(self) -> FileDialogState:
        if self._file_dialogs is None:
            self._file_dialogs = FileDialogState(self.paths.file_dialog_settings)
        return self._file_dialogs

    def _poll_queues(self) -> None:
        self._apply_default_input()
        super()._poll_queues()

    def _has_pending_work(self) -> bool:
        return (super()._has_pending_work() or self._defaults_thread.is_alive()
                or not self._default_input_results.empty())

    def _apply_default_input(self) -> None:
        try:
            folder, error = self._default_input_results.get_nowait()
        except queue.Empty:
            pass
        else:
            if error:
                self.append_log(f"默认目录读取失败，可手动选择复盘文件夹：{error}")
            elif not self._input_edited and not self.busy:
                self.input_dir.set(str(folder))

    @staticmethod
    def default_output_for(input_dir: Path) -> Path:
        return input_dir / f"{input_dir.name}_汇总.xlsx"

    def _input_changed(self, *_args) -> None:
        self._input_edited = True
        default_output = str(self.default_output_for(Path(self.input_dir.get().strip()).expanduser()))
        if self.output_file.get() in ("", self._previous_default_output):
            self.output_file.set(default_output)
        self._previous_default_output = default_output

    def _update_mode_summary(self, *_args) -> None:
        self.mode_summary.set("" if self.mode.get() == "upload"
                              else f"汇总表  {Path(self.output_file.get()).name}")

    def _update_mode(self, *_args) -> None:
        mode = self.mode.get()
        self._update_mode_summary()
        if self.busy and self._current_cancellable:
            # The cancel button occupies the primary slot until summarization finishes.
            return
        self.preview_button.pack_forget()
        self.open_button.pack_forget()
        reviewed = mode != "summary" and self._review is not None
        secondary = [self.preview_button] if reviewed else []
        if self._fixed_bar is not None:
            self.source_button.use_footer_folder()
            self.open_button.configure(text="打开文件目录" if mode == "upload" else "打开输出目录",
                                       command=self.source_button.open_folder if mode == "upload" else self.open_output_dir)
            secondary.insert(0, self.open_button)
        self.run_button.pack_forget()
        label = {"summary": "开始汇总", "upload": "开始上传", "both": "开始汇总并上传"}[mode]
        if mode != "summary" and not reviewed:
            label = "预览上传文件"
        self.run_button.configure(text=label)
        self.place_page_actions(self.run_button, *secondary)

    def choose_input_dir(self) -> None:
        selected = filedialog.askdirectory(
            title="选择复盘文件夹",
            initialdir=str(self.file_dialogs.initial_directory("summary_upload_input", self.input_dir.get())),
            parent=self,
        )
        if selected:
            self.input_dir.set(selected)
            self.output_file.set(str(self.default_output_for(Path(selected))))
            self.file_dialogs.remember_directory("summary_upload_input", selected)

    def open_output_dir(self) -> None:
        if self.output_file.get().strip():
            open_directory(Path(self.output_file.get().strip()).expanduser().parent)

    def _validated_source(self) -> Path | None:
        if validate_rows(self.source_button):
            return Path(self.input_dir.get().strip()).expanduser().resolve()
        return None

    def build_upload_command(self, mode: str, source: Path) -> list[str]:
        return [node_executable(), str(self.paths.private_uploader), mode, "--source", str(source)]

    def preview_upload(self) -> None:
        self._read_preview()

    def _invalidate_preview(self, *_args) -> None:
        self._preview_read.cancel()
        self._review = None
        self._update_mode()
        if self.mode.get() == "summary":
            self.review_panel.grid_remove()
        else:
            self.review_panel.invalidate()
        self.ready_summary.set("")

    def _read_preview(self, *, submit=False) -> None:
        if self.busy or self._preview_read.pending:
            return
        scope = self._review_scope()
        if scope is None:
            return
        source, output, mode = scope
        self.ready_summary.set("正在检查复盘文件…")

        def finished(review, error):
            if error:
                self.ready_summary.set("需修正 · 请检查复盘目录")
                if self._fixed_bar is None or self.winfo_viewable():
                    messagebox.showerror("无法预览", redact(error), parent=self)
                return
            self._review = (scope, review)
            if mode != "summary":
                self.review_panel.show(f"已预览 · {len(review.files)} 个文件", (
                    (path.name, station, "直接上传" if path == destination else "归类后上传")
                    for path, station, destination in review.files
                ))
                self.ready_summary.set("")
                self._update_mode()
            if submit and (self._fixed_bar is None or self.winfo_viewable()):
                self._confirm_review(scope, review)

        self._preview_read.start(lambda: plan_review_folder(source, logger=lambda _line: None, excluded=(output,)),
                                 finished)

    def start_selected(self) -> None:
        if self.busy or self._preview_read.pending:
            return
        if self.mode.get() == "summary":
            self._read_preview(submit=True)
            return
        if self._review is None:
            self._read_preview()
            return
        self._confirm_review(*self._review)

    def _review_scope(self):
        source = self._validated_source()
        if source is None:
            return
        mode = self.mode.get()
        output = (Path(self.output_file.get().strip()).expanduser().resolve()
                  if self.output_file.get().strip() else self.default_output_for(source))
        if mode != "upload":
            if output.suffix.lower() != ".xlsx":
                messagebox.showerror("输出无效", "汇总输出文件必须使用 .xlsx 扩展名。", parent=self)
                return
            if mode == "both" and source in output.resolve().parents and output.resolve().parent != source:
                messagebox.showerror(
                    "输出位置无效", "汇总文件请保存在复盘目录根目录或目录之外，避免被当作原始文件上传。", parent=self,
                )
                return
        return source, output, mode

    def _confirm_review(self, scope, review) -> None:
        source, output, mode = scope
        if self.busy or self._source_task_running():
            return
        if mode != "summary" and not review.files:
            messagebox.showwarning("没有可上传文件", "请检查复盘目录，再重新预览。", parent=self)
            return
        try:
            command = self.build_upload_command("--execute", source) if mode != "summary" else None
        except FileNotFoundError as exc:
            self.log_console.append(str(exc), preview=False)
            messagebox.showerror("上传不可用", user_error_text(exc, fallback="请检查上传设置并查看日志。"), parent=self)
            return
        moves = sum(path != destination for path, _, destination in review.files)
        replaces = mode != "upload" and output.exists()
        creates_folders = any(not folder.exists() for folder in review.folders)
        if command or moves or creates_folders or replaces:
            details = [f"复盘目录：{source}", f"归类整理 {moves} 个文件，同名文件保留。"]
            if mode != "upload":
                details.append(("覆盖" if replaces else "生成") + f"汇总表：{output.name}")
            if command:
                details.append("上传至清能平台。提交后需到目标系统核对结果。")
            targets = [path for path, _, _ in review.files]
            if mode != "upload":
                targets.append(str(output))
            if not self.confirm_submission(self.MODE_LABELS[mode], f"确认{self.MODE_LABELS[mode]}",
                                           details, targets, risk_level="warning" if command or replaces else "info"):
                return
        self.clear_log()

        missing: tuple[str, ...] = ()

        def worker(token: CancellationToken) -> Path | None:
            nonlocal missing
            current = plan_review_folder(source, logger=self.append_log, token=token, excluded=(output,))
            if current.fingerprint != review.fingerprint or (mode != "upload" and output.exists() != replaces):
                raise ValueError("复盘文件或汇总目标已变化，请重新预览并确认。")
            prepared = apply_review_plan(current, logger=self.append_log, token=token)
            missing = missing_review_stations(prepared)
            result = None
            if mode != "upload":
                token.raise_if_cancelled()
                self.append_log("开始汇总日前、实时交易结果...")
                module = load_module("toolbox_summary", self.paths.summary)
                result = module.run_summary(input_dir=prepared, output_path=output, logger=self.append_log)
                self.append_log(f"汇总已完成：{result}")
            if command is not None:
                token.raise_if_cancelled()
                self.append_log("开始上传原始匹配文件...")
                with review_upload_manifest(current) as manifest:
                    ProcessRunner().run(
                        [*command, "--review-manifest", str(manifest)], cwd=self.paths.private_uploader_dir,
                        env=utf8_environment(), token=token, on_output=self.append_log, cooperative=True,
                    )
                self.append_log("出清结果上传已完成。")
            return result

        def finished(path: Path | None) -> None:
            if path is not None:
                self.output_file.set(str(path))
            detail = f"{self.MODE_LABELS[mode]}已完成。"
            completed_missing = getattr(self, "_remote_missing", missing)
            if completed_missing:
                detail += "\n缺少单元数据：" + "、".join(completed_missing)
            self.show_results(detail, (path,) if path is not None else ())

        self.run_in_thread(
            worker, action='run', status={"summary": "正在汇总...", "upload": "正在上传...", "both": "正在汇总并上传..."}[mode],
            on_success=finished, cancellable=command is None,
            request=(self.tool_id, dict(input_dir=str(source), mode=mode, output_file=str(output),
                                        review_fingerprint=review.fingerprint,
                                        output_review="existing" if replaces else "new")),
        )
        self._invalidate_preview()
