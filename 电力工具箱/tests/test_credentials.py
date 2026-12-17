from __future__ import annotations

import gc
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import toolbox_credentials as accounts
from toolbox.runtime import load_module


class CredentialStoreTests(unittest.TestCase):
    def test_empty_desktop_data_root_has_independent_working_locks(self):
        from toolbox_auth_loader import load_login_module

        tools = ("市场表更新", "现货价格更新", "交易系统信息更新", "功率调整收益统计表更新",
                 "风力预测截图", "广东运行日报PDF解析", "每日生产经营情况汇报自动生成工具/scripts")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "TOOLBOX_CODE_ROOT": str(ROOT), "TOOLBOX_DATA_ROOT": directory,
        }):
            modules = [load_login_module(ROOT, module_name=f"fresh_desktop_auth_{index}",
                state_dir=ROOT / tool) for index, tool in enumerate(tools)]
            # Direct users of the two lock implementations must also work on a new Mac.
            modules.extend(load_module(f"fresh_direct_auth_{index}", ROOT / script) for index, script in enumerate((
                "上网电量抓取/export_online_energy.py", "集团每日上传/upload_daily_report.py")))
            paths = [(m.AUTH_STATE_PATH, m.AUTH_LOCK_PATH, m.PROFILE_DIR) for m in modules]
            self.assertEqual(len(set(paths)), len(modules))
            with ExitStack() as locks:
                for module in modules:
                    locks.enter_context(module.AuthStateLock(timeout_seconds=0))
                    self.assertTrue(module.AUTH_LOCK_PATH.is_file())
                    self.assertTrue(module.AUTH_LOCK_PATH.resolve().is_relative_to(Path(directory).resolve()))
            for module in modules:
                self.assertFalse(module.AUTH_LOCK_PATH.exists())
                with module.AuthStateLock(timeout_seconds=0):
                    self.assertTrue(module.AUTH_LOCK_PATH.exists())
                self.assertFalse(module.AUTH_LOCK_PATH.exists())

    def test_migrate_defaults_and_save_without_changing_legacy_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "上网电量抓取/config.json"
            legacy.parent.mkdir()
            raw = {"username": "original", "password": " original secret ", "outputDir": "输出", "headless": False}
            legacy.write_text(json.dumps(raw), encoding="utf-8")
            store = accounts.CredentialStore(root)
            initial = store.load()
            self.assertEqual(initial["password"], raw["password"])
            self.assertEqual(accounts.read_json(legacy), {key: value for key, value in raw.items() if key != "password"})
            disk = accounts.read_json(store.path)
            self.assertIn("password_dpapi", disk)
            self.assertNotIn("password", disk)
            self.assertNotIn(raw["password"], store.path.read_text(encoding="utf-8"))
            saved = store.save(" new-account ", " new secret ")
            self.assertEqual(accounts.CredentialStore(root).load(), saved)
            self.assertEqual(saved["username"], "new-account")
            self.assertEqual(saved["password"], " new secret ")
            self.assertNotEqual(initial["revision"], saved["revision"])
            self.assertEqual(store.save("new-account", " new secret ")["revision"], saved["revision"])
            result = accounts.read_login_config(legacy, workspace=root)
            self.assertEqual(result["username"], "new-account")
            self.assertEqual(result["outputDir"], "输出")
            self.assertFalse(result["headless"])
            if os.name != "nt":  # NTFS permissions are ACLs, not POSIX mode bits.
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(store.path.parent.glob("*.tmp")), [])

    def test_legacy_cleanup_waits_for_encrypted_file_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = {root / relative: {"username": "fixture", "password": "测试口令", "business": index}
                        for index, relative in enumerate(accounts.LEGACY_CONFIGS)}
            for path, contents in fixtures.items():
                accounts.write_private_json(path, contents)
            store = accounts.CredentialStore(root)
            read_json = accounts.read_json

            def damaged_readback(path):
                raw = read_json(path)
                if path == store.path and "password_dpapi" in raw:
                    raw["password_dpapi"] = "!"
                return raw

            with mock.patch.object(accounts, "read_json", side_effect=damaged_readback):
                with self.assertRaisesRegex(ValueError, "右侧凭据区"):
                    store.load()
            self.assertEqual({path: read_json(path) for path in fixtures}, fixtures)
            self.assertEqual(store.load()["password"], "测试口令")
            for path, contents in fixtures.items():
                self.assertEqual(read_json(path), {key: value for key, value in contents.items() if key != "password"})

    def test_shared_plaintext_is_upgraded_and_invalid_ciphertext_can_be_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            store = accounts.CredentialStore(Path(directory))
            old = {"username": "fixture", "password": "旧口令", "revision": "existing"}
            accounts.write_private_json(store.path, old)
            self.assertEqual(store.load(), old)
            disk = accounts.read_json(store.path)
            self.assertNotIn("password", disk)
            disk["password_dpapi"] = "!"
            accounts.write_private_json(store.path, disk)
            with self.assertRaisesRegex(ValueError, "右侧凭据区"):
                store.load()
            self.assertEqual(store.save("fixture", "新口令")["password"], "新口令")
            self.assertEqual(store.load()["password"], "新口令")

    def test_incomplete_edits_and_failed_replace_preserve_saved_account(self):
        with tempfile.TemporaryDirectory() as directory:
            store = accounts.CredentialStore(Path(directory))
            before = store.save("original", "secret")
            with self.assertRaises(ValueError):
                store.save("new", "")
            with mock.patch.object(Path, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    store.save("new", "new secret")
            self.assertEqual(store.load(), before)
            self.assertEqual(list(store.path.parent.glob("*.tmp")), [])

    def test_invalid_json_error_does_not_echo_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"password":"sensitive-value"', encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                accounts.read_json(path)
            self.assertNotIn("sensitive-value", str(caught.exception))


class ConsumerTests(unittest.TestCase):
    def test_python_consumers_reload_account_and_preserve_separate_state(self):
        scripts = (
            "上网电量抓取/export_online_energy.py",
            "每日生产经营情况汇报自动生成工具/scripts/export_online_energy.py",
            "集团每日上传/upload_daily_report.py",
            "市场表更新/update_market_table.py",
            "现货价格更新/update_spot_prices.py",
            "交易系统信息更新/update_transaction_info.py",
            "风力预测截图/wind_forecast_screenshot.py",
            "广东电价预测/update_gdfire_data.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = accounts.CredentialStore(root)
            store.save("first-account", "first-secret")
            with mock.patch.object(accounts, "credentials_path", return_value=store.path):
                modules = [load_module(f"credentials_consumer_{index}", ROOT / script) for index, script in enumerate(scripts)]
                snapshots = []
                for module in modules:
                    auth = getattr(module, "online_export_module", getattr(module, "_export", module))
                    snapshots.append(tuple(getattr(auth, name, None) for name in ("AUTH_STATE_PATH", "AUTH_LOCK_PATH", "PROFILE_DIR")))
                for username, password in (("first-account", "first-secret"), ("second-account", "second-secret")):
                    store.save(username, password)
                    for index, module in enumerate(modules):
                        with self.subTest(script=scripts[index], account=username):
                            config = module.load_config()
                            actual = config if isinstance(config, dict) else asdict(config)
                            self.assertEqual((actual["username"], actual["password"]), (username, password))
                            auth = getattr(module, "online_export_module", getattr(module, "_export", module))
                            self.assertEqual(snapshots[index], tuple(getattr(auth, name, None) for name in ("AUTH_STATE_PATH", "AUTH_LOCK_PATH", "PROFILE_DIR")))

    def test_browser_session_revision_and_lock_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = accounts.CredentialStore(root)
            store.save("account", "secret")
            auth = load_module("credentials_browser_auth", ROOT / "上网电量抓取/export_online_energy.py")
            state = root / "tool/auth_state.json"
            state.parent.mkdir()
            auth.AUTH_STATE_PATH = state
            auth.AUTH_LOCK_PATH = Path(str(state) + ".lock")
            context = SimpleNamespace(clear_cookies=mock.Mock(), storage_state=lambda: {"cookies": []})
            with mock.patch.object(accounts, "credentials_path", return_value=store.path):
                with auth.AuthStateLock():
                    self.assertTrue(accounts.prepare_browser_session(context, state))
                    context.clear_cookies.assert_called_once()
                    # Even a stale session reported as valid must log in again.
                    with mock.patch.object(auth, "is_logged_in", return_value=True) as check, mock.patch.object(auth, "try_auto_login", return_value=True) as login:
                        auth.ensure_login(context, auth.Config(username="account", password="secret"))
                        check.assert_not_called()
                        login.assert_called_once_with(context, "account", "secret")
                    context._qingneng_login_credentials = ("account", "secret")
                    auth.save_auth_state(context)
                    self.assertFalse(accounts.prepare_browser_session(context, state))
                    accounts.session_marker_path(state).write_text("broken metadata", encoding="utf-8")
                    self.assertTrue(accounts.prepare_browser_session(context, state))
                    store.save("new-account", "new-secret")
                    self.assertTrue(accounts.prepare_browser_session(context, state))
                    # A task holding old credentials must not mark the new account as logged in.
                    context._qingneng_login_credentials = ("account", "secret")
                    auth.save_auth_state(context)
                    self.assertTrue(accounts.prepare_browser_session(context, state))
                    context._qingneng_login_credentials = ("new-account", "new-secret")
                    auth.save_auth_state(context)
                    self.assertFalse(accounts.prepare_browser_session(context, state))
                self.assertFalse(auth.AUTH_LOCK_PATH.exists())


class CredentialsPanelTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.update_idletasks()
        self.root.destroy()
        gc.collect()

    def test_delayed_poll_uses_completed_verification_but_skips_stale_jobs(self):
        from toolbox.ui.credentials_panel import CredentialsPanel

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts.CredentialStore(root).save("sample", "test")
            panel = CredentialsPanel(self.root, root, auto_verify=False)
            revision = panel.store.load()["revision"]
            panel._deadline = 0
            panel._verification_generation = panel._edit_generation
            result = (("sample", "test"), revision, None, panel._job_id)
            panel._verification_queue.put(result)
            panel._poll_verification()
            self.assertEqual(panel.status_kind, "valid")
            panel._job_id += 1
            panel._verification_queue.put(result)
            with mock.patch.object(panel, "_set_status") as status:
                panel._poll_verification()
                status.assert_called_with("✗ 验证超时，请重试", "error", retry=True)

    def test_prefill_auto_save_visibility_and_reopen(self):
        from toolbox.ui.credentials_panel import CredentialsPanel

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = accounts.CredentialStore(root)
            store.save("original", "old-secret")
            panel = CredentialsPanel(self.root, root, auto_verify=False)
            panel.pack()
            self.assertEqual(panel.username_var.get(), "original")
            self.assertEqual(panel.password_var.get(), "old-secret")
            # 密码默认掩码显示，勾选「显示密码」后明文。
            self.assertNotEqual(panel.password_entry.cget("show"), "")
            panel.show_password_var.set(True)
            panel._toggle_password()
            self.assertEqual(panel.password_entry.cget("show"), "")
            panel.username_var.set("edited")
            panel.password_var.set("new-secret")
            self.root.after(CredentialsPanel.AUTOSAVE_DELAY_MS + 300, self.root.quit)
            self.root.mainloop()
            self.assertEqual(store.load()["username"], "edited")
            self.assertEqual(store.load()["password"], "new-secret")
            self.assertEqual(panel.status_var.get(), "已保存到本机 · 未验证")
            self.assertFalse(panel.dirty)
            panel.destroy()
            reopened = CredentialsPanel(self.root, root, auto_verify=False)
            self.assertEqual(reopened.password_var.get(), "new-secret")
            reopened.destroy()

    def test_status_messages_keep_panel_height_stable(self):
        # 输入账号密码时状态文案在“等待自动保存／未填完整／已保存”之间切换。
        # 状态行必须固定占一行，否则右侧任务中心会随每次按键上下跳动。
        from toolbox.ui.credentials_panel import CredentialsPanel

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts.CredentialStore(root).save("original", "old-secret")
            panel = CredentialsPanel(self.root, root, auto_verify=False)
            panel.pack(fill="x")
            self.root.update()
            baseline = panel.winfo_reqheight()
            # 窗口在测试中处于 withdraw 状态，实际高度只有 1px，改看固定槽位设定值。
            slot_height = int(panel.status_holder.cget("height"))
            self.assertGreater(slot_height, 0)
            for message in ("等待自动保存…", "账号和密码需填写完整，尚未保存", "已保存到本机",
                            "读取失败，请检查本机账号配置文件"):
                panel.status_var.set(message)
                if panel._autosave_id is not None:  # 只看文案切换，不等自动保存改写
                    panel.after_cancel(panel._autosave_id)
                    panel._autosave_id = None
                self.root.update()
                self.assertEqual(panel.winfo_reqheight(), baseline, message)
                self.assertEqual(int(panel.status_holder.cget("height")), slot_height, message)
                self.assertEqual(panel.status_label.winfo_manager(), "pack", message)
                # 文案保持单行，槽位不需要为它增高。
                self.assertLessEqual(panel.status_label.winfo_reqheight(), slot_height, message)
            # 未填完整是需要注意的失败态：换醒目颜色，而不是撑高面板。
            panel.username_var.set("only-user")
            panel.password_var.set("")
            self.assertFalse(panel.save())
            self.root.update()
            self.assertEqual(str(panel.status_label.cget("style")), "Alert.TLabel")
            self.assertEqual(panel.winfo_reqheight(), baseline)
            panel.destroy()

    def test_app_switches_from_tasks_to_account_without_clipping(self):
        from toolbox.app import PAGE_NAMES, ToolboxApp

        self.root.update_idletasks()
        self.root.destroy()
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch("toolbox.app.windows_work_area", return_value=(0, 0, 1280, 720)):
                app = ToolboxApp(workspace=Path(directory), page_factories={name: lambda parent, _paths, _registry: tk.Frame(parent) for name in PAGE_NAMES}, lazy_pages=True)
            self.root = app
            app.update()
            app.show_right_rail()
            app.update()
            panel = app.credentials_panel
            self.assertEqual(panel.master, app.task_center.master)
            self.assertTrue(app.task_center._compact_empty_label.winfo_viewable())
            completed = threading.Event()
            app.registry.start_callable("布局测试", lambda _token, _emit: None,
                                        on_done=lambda _snapshot: completed.set())
            self.assertTrue(completed.wait(timeout=2))
            app.task_center._refresh()
            app.update()
            self.assertGreater(app.task_center.table.winfo_height(), 20)
            app.show_credentials()
            app.update()
            self.assertFalse(app.task_center.winfo_manager())
            self.assertTrue(panel.winfo_viewable())
            popover = app.utility_popover
            bottom = popover.winfo_rooty() + popover.winfo_height()
            self.assertLessEqual(bottom, app.winfo_rooty() + app.winfo_height())
            self.assertLessEqual(panel.winfo_rooty() + panel.winfo_height(), bottom)
            popover.tabs["诊断"].invoke()
            app.update()
            self.assertFalse(panel.winfo_manager())
            viewport = popover._diagnostics_viewport
            canvas = viewport.canvas
            bottom = canvas.winfo_rooty() + canvas.winfo_height()
            if app.diagnostic_center.winfo_rooty() + app.diagnostic_center.winfo_height() > bottom:
                self.assertTrue(viewport.vertical.winfo_ismapped())
                canvas.yview_moveto(1)
                app.update_idletasks()
            self.assertLessEqual(app.diagnostic_center.winfo_rooty() + app.diagnostic_center.winfo_height(), bottom + 1)
            app.show_credentials()
            panel.username_var.set("last-edit")
            panel.password_var.set("secret")
            # Close before the debounce fires still persists a complete edit.
            app._on_close()
            self.assertEqual(accounts.CredentialStore(Path(directory)).load()["username"], "last-edit")
            self.root = tk.Tk()
            self.root.withdraw()


if __name__ == "__main__":
    unittest.main()
