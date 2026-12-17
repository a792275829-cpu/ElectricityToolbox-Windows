from __future__ import annotations

import sys
import tkinter as tk
import queue
import threading
import time

from pathlib import Path
from tkinter import ttk

WORKSPACE = Path(__file__).resolve().parents[3]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from toolbox_credentials import CredentialDecryptionError, CredentialStore
from toolbox_choices import SettingCheckbutton
from toolbox_qingneng_login import LoginError, verify_credentials


class CredentialsPanel(ttk.Frame):
    """Debounce local saving and check accounts independently of text entry."""

    def __init__(self, parent: tk.Misc, workspace: Path, *, auto_verify: bool = True, show_title: bool = True) -> None:
        super().__init__(parent, padding=(12, 10), style="Panel.TFrame")
        self.store = CredentialStore(workspace)
        self.dirty = False
        self._closed = False
        self._startup_id = None
        self._autosave_id = None
        self._focus_id = None
        self._deferred_check = False
        self._edit_generation = 0
        self._verification_generation = None
        self._auto_verify = auto_verify
        self._paused = False
        self._job_id = 0
        self._worker_thread = None
        self._cancel_event = None
        self._deadline = 0.0
        self._last_attempt = None
        self._known_revision = None
        self._verified_pair = None
        self._verified_revision = None
        self.status_kind = "neutral"
        self._verification_queue = queue.Queue()
        self._verification_id = None
        self.username_var = tk.StringVar(self)
        self.password_var = tk.StringVar(self)
        self.show_password_var = tk.BooleanVar(self, False)
        self.status_var = tk.StringVar(self)
        if show_title:
            ttk.Label(self, text="清能网站账号", style="PanelTitle.TLabel").pack(anchor="w")
        fields = ttk.Frame(self, style="Panel.TFrame")
        fields.pack(fill="x", pady=(8 if show_title else 2, 4))
        fields.columnconfigure(1, weight=1)
        ttk.Label(fields, text="账号", style="FormLabel.TLabel").grid(row=0, column=0, padx=(0, 8), pady=(0, 5))
        self.username_entry = ttk.Entry(fields, textvariable=self.username_var, width=22)
        self.username_entry.grid(row=0, column=1, sticky="ew", pady=(0, 5))
        ttk.Label(fields, text="密码", style="FormLabel.TLabel").grid(row=1, column=0, padx=(0, 8))
        self.password_entry = ttk.Entry(fields, textvariable=self.password_var, width=22, show="•")
        self.password_entry.grid(row=1, column=1, sticky="ew")
        actions = ttk.Frame(self, style="Panel.TFrame")
        actions.pack(fill="x", pady=(2, 0))
        SettingCheckbutton(actions, text="显示密码", variable=self.show_password_var,
                           command=self._toggle_password).pack(side="left")
        # 状态行固定在单行槽位里：验证中／账号有效／密码错误／操作过于频繁等所有
        # 文案与状态色都在同一槽位内切换，右侧任务中心和下方诊断面板就不会跟着上下跳动。
        self.status_holder = ttk.Frame(self, style="Panel.TFrame")
        self.status_holder.pack(fill="x", pady=(4, 0))
        self.status_label = ttk.Label(self.status_holder, textvariable=self.status_var,
                                      style="Muted.TLabel", anchor="w")
        self.status_label.pack(fill="both", expand=True)
        self.status_holder.configure(height=self.status_label.winfo_reqheight())
        self.status_holder.pack_propagate(False)
        # 停止/重试/手动登录共用一个固定单行槽位：按钮的显隐不改变面板请求高度。
        self.action_holder = ttk.Frame(self, style="Panel.TFrame")
        self.action_holder.pack(fill="x", pady=(4, 0))
        self.stop_button = ttk.Button(self.action_holder, text="停止验证", command=self.stop_verification)
        self.retry_button = ttk.Button(self.action_holder, text="重试验证", command=self.retry_saved)
        self.manual_login_button = ttk.Button(self.action_holder, text="打开登录窗口")
        self.action_holder.configure(height=self.retry_button.winfo_reqheight())
        self.action_holder.pack_propagate(False)
        self._status_trace = self.status_var.trace_add("write", self._update_status_style)
        saved = {}
        try:
            saved = self.store.load()
            self._known_revision = saved.get("revision", "")
            self.username_var.set(saved.get("username", ""))
            self.password_var.set(saved.get("password", ""))
            self.status_var.set(self._saved_status(saved) if saved else "")
        except CredentialDecryptionError as error:
            self._set_status(str(error), "error")
        except (ValueError, OSError):
            self._set_status("读取失败，请检查本机账号配置文件", "error")
        self._traces = [
            (variable, variable.trace_add("write", self._edited))
            for variable in (self.username_var, self.password_var)
        ]
        for entry in (self.username_entry, self.password_entry):
            entry.bind("<Return>", lambda _event: self.save())
            entry.bind("<FocusOut>", self._focus_out)
        if auto_verify and saved.get("username") and saved.get("password"):
            self._schedule_verification(300)

    AUTOSAVE_DELAY_MS = 1000
    RETRY_COOLDOWN_SECONDS = 10
    VERIFICATION_TIMEOUT_SECONDS = 20

    STATUS_STYLES = {
        "neutral": "Muted.TLabel", "pending": "Muted.TLabel",
        "valid": "Success.DiagnosticStatus.TLabel", "error": "Alert.TLabel",
        "manual": "Warning.DiagnosticStatus.TLabel",
    }

    def _set_status(self, text: str, kind: str = "neutral", *, retry: bool = False) -> None:
        self.status_kind = kind
        self.status_var.set(text)
        if retry or kind == "valid":
            self.retry_button.configure(text="重新验证" if kind == "valid" else "重试验证")
            self._show_action_button(self.retry_button)
        else:
            self._hide_action_buttons()

    def _update_status_style(self, *_args) -> None:
        self.status_label.configure(style=self.STATUS_STYLES[self.status_kind])

    def _hide_action_buttons(self) -> None:
        for button in (self.stop_button, self.retry_button, self.manual_login_button):
            button.pack_forget()

    def _show_action_button(self, button: ttk.Button) -> None:
        self._hide_action_buttons()
        button.pack(fill="x")

    def _toggle_password(self) -> None:
        self.password_entry.configure(show="" if self.show_password_var.get() else "•")

    def _edited(self, *_args) -> None:
        self.stop_verification(notify=False)
        self.dirty = True
        self._edit_generation += 1
        self._verified_pair = None
        self._verified_revision = None
        self._cancel_save_timers()
        if self._complete():
            self._set_status("等待自动保存…")
            self._autosave_id = self.after(self.AUTOSAVE_DELAY_MS, self._autosave)
        else:
            self._set_status("账号或密码未填完整")

    def _complete(self) -> bool:
        return bool(self.username_var.get().strip() and self.password_var.get())

    def _cancel_save_timers(self) -> None:
        for name in ("_autosave_id", "_focus_id"):
            timer = getattr(self, name)
            if timer is not None:
                self.after_cancel(timer)
                setattr(self, name, None)

    def _autosave(self) -> None:
        self._autosave_id = None
        self.save(defer_while_editing=True)

    def _focus_out(self, _event=None) -> None:
        if self._focus_id is not None:
            self.after_cancel(self._focus_id)
        self._focus_id = self.after_idle(self._finish_editing)

    def _editing(self) -> bool:
        return self.focus_get() in (self.username_entry, self.password_entry)

    def _finish_editing(self) -> None:
        self._focus_id = None
        if self._closed or self._paused or self._editing():
            return
        if self.dirty and self._complete():
            self.save()
        elif self._deferred_check:
            self._schedule_verification(500)

    def flush_autosave(self) -> bool:
        """Persist complete input before closing; incomplete input preserves disk state."""
        self._cancel_save_timers()
        return self.save(verify=False) if self.dirty and self._complete() else True

    def _is_verified(self, saved) -> bool:
        return self._verified_pair == (saved.get("username"), saved.get("password")) and self._verified_revision == saved.get("revision", "")

    def _saved_status(self, saved) -> str:
        if self._is_verified(saved):
            return "✓ 账号有效"
        return "已保存到本机 · 未验证"

    def _cancel_startup_check(self) -> None:
        if self._startup_id is not None:
            self.after_cancel(self._startup_id)
            self._startup_id = None

    def _schedule_verification(self, delay_ms: int, *, wait_for_focus: bool = False) -> None:
        self._cancel_startup_check()
        if self._closed or self._paused:
            return
        self._deferred_check = False
        self._set_status("等待验证账号…")

        def check():
            self._startup_id = None
            if wait_for_focus and self._editing():
                self._deferred_check = True
                self._set_status("已自动保存 · 待验证")
                return
            self.retry_saved()

        self._startup_id = self.after(delay_ms, check)

    def stop_verification(self, *, notify: bool = True) -> None:
        pending = self._startup_id is not None or self._verification_id is not None or self._deferred_check
        self._deferred_check = False
        self._cancel_startup_check()
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._job_id += 1
        if self._verification_id is not None:
            self.after_cancel(self._verification_id)
            self._verification_id = None
        self._verification_generation = None
        self._hide_action_buttons()
        if notify and pending and not self._closed:
            self._set_status("验证已停止，可手动重试", retry=True)

    def pause_verification(self) -> None:
        self._paused = True
        self._cancel_save_timers()
        self.stop_verification()

    def resume_verification(self) -> None:
        self._paused = False

    def save_if_dirty(self) -> bool:
        # The business task performs its own login; do not launch a duplicate check.
        waiting = self._startup_id is not None or self._deferred_check
        self._cancel_startup_check()
        self._deferred_check = False
        if self.dirty:
            return self.save(verify=False)
        if waiting and self._verification_id is None:
            self._set_status("已保存到本机 · 未验证", retry=True)
        return True

    def save(self, *, verify: bool = True, defer_while_editing: bool = False) -> bool:
        self._cancel_save_timers()
        if not self._complete():
            self._set_status("账号和密码需填写完整，尚未保存", "error")
            return False
        try:
            saved = self.store.save(self.username_var.get(), self.password_var.get())
        except ValueError:
            self._set_status("账号配置异常，请检查本机配置文件", "error")
            return False
        except OSError:
            self._set_status("保存失败，请检查本机文件写入权限", "error")
            return False
        changed = self._known_revision != saved.get("revision", "")
        self._known_revision = saved.get("revision", "")
        self.dirty = False
        if changed:
            self.stop_verification(notify=False)
        valid = self._is_verified(saved)
        if self._verification_id is None:
            self._set_status(self._saved_status(saved), "valid" if valid else "neutral", retry=not valid)
        if (changed or self._deferred_check or self._startup_id is not None) and verify and self._auto_verify:
            self._schedule_verification(500, wait_for_focus=defer_while_editing)
        return True

    def retry_saved(self) -> None:
        """One check for the saved pair, with no periodic retry or config writes."""
        self._cancel_startup_check()
        if self._closed or self._paused or self._verification_id is not None:
            return
        if self.dirty:
            self._set_status("账号尚未保存，请完成输入后重试")
            return
        try:
            saved = self.store.load()
        except (ValueError, OSError):
            self._set_status("读取账号配置失败", "error", retry=True)
            return
        candidate = (saved.get("username", ""), saved.get("password", ""))
        revision = saved.get("revision", "")
        if not all(candidate):
            self._set_status("填写账号密码后自动保存")
            return
        # A cancelled worker may still be finishing its bounded HTTP request.
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._startup_id = self.after(100, self.retry_saved)
            return
        if self._last_attempt is not None:
            previous_revision, started = self._last_attempt
            if previous_revision == revision and time.monotonic() - started < self.RETRY_COOLDOWN_SECONDS:
                self._set_status("操作过于频繁，请间隔10秒后重试", self.status_kind, retry=True)
                return
        self._begin_verification(candidate, revision)

    def _begin_verification(self, candidate, revision) -> None:
        self._job_id += 1
        job_id = self._job_id
        self._verification_generation = self._edit_generation
        self._verified_pair = None
        self._verified_revision = None
        self._last_attempt = (revision, time.monotonic())
        self._deadline = time.monotonic() + self.VERIFICATION_TIMEOUT_SECONDS
        self._cancel_event = cancel_event = threading.Event()
        self._set_status("正在验证账号…", "pending")
        self._show_action_button(self.stop_button)
        result_queue = self._verification_queue
        timeout = self.VERIFICATION_TIMEOUT_SECONDS

        def worker():
            try:
                verify_credentials(*candidate, cancel_event=cancel_event, timeout_seconds=timeout)
            except LoginError as exc:
                result = (str(exc), exc.kind)
            except Exception:
                result = ("验证失败", "unknown")
            else:
                result = None
            result_queue.put((candidate, revision, result, job_id))

        self._verification_id = self.after(100, self._poll_verification)
        self._worker_thread = threading.Thread(target=worker, daemon=True, name="qingneng-account-verify")
        self._worker_thread.start()

    def _poll_verification(self) -> None:
        self._verification_id = None
        if self._closed or self._paused:
            return
        while True:
            try:
                candidate, revision, error, job_id = self._verification_queue.get_nowait()
            except queue.Empty:
                if time.monotonic() >= self._deadline:
                    self.stop_verification(notify=False)
                    self._set_status("✗ 验证超时，请重试", "error", retry=True)
                    return
                self._verification_id = self.after(100, self._poll_verification)
                return
            if job_id == self._job_id:
                break
        self._hide_action_buttons()
        try:
            saved = self.store.load()
            changed = saved.get("revision", "") != revision or (saved.get("username"), saved.get("password")) != candidate
            edited = self._edit_generation != self._verification_generation
            if edited or changed or self.dirty:
                self._set_status("账号已修改，等待自动保存")
            elif error:
                kind = error[1]
                messages = {"credentials": "✗ 账号或密码错误", "network": "✗ 连接失败，请重试",
                            "server": "✗ 登录服务暂不可用，请重试", "verification": "⚠ 需要人工验证",
                            "timeout": "✗ 验证超时，请重试"}
                self._set_status(messages.get(kind, "✗ 暂未确认账号有效，请重试"),
                                 "manual" if kind == "verification" else "error", retry=kind != "verification")
                if kind == "verification":
                    self.offer_manual_login()
            else:
                self._verified_pair = candidate
                self._verified_revision = revision
                self._set_status("✓ 账号有效", "valid")
        except (ValueError, OSError):
            self._set_status("读取验证结果失败，请重试", "error", retry=True)
        finally:
            self._verification_generation = None

    def _login_current_tool(self) -> None:
        page = getattr(self.winfo_toplevel(), "_visible_page", None)
        from toolbox_login_tools import STATE_DIRS
        if getattr(page, "tool_id", None) in {*STATE_DIRS, "summary-upload", "group-upload", "private-batch-upload"}:
            callback = getattr(page, "start_login", None)
            if callback is not None:
                callback()
                return
        self._set_status("请先切换到需要登录的清能工具，再打开登录窗口", "manual")

    def offer_manual_login(self, callback=None) -> None:
        self.manual_login_button.configure(command=callback or self._login_current_tool)
        self._show_action_button(self.manual_login_button)

    def destroy(self) -> None:
        self._closed = True
        self._cancel_save_timers()
        self.stop_verification(notify=False)
        self.status_var.trace_remove("write", self._status_trace)
        for variable, trace in self._traces:
            variable.trace_remove("write", trace)
        super().destroy()
