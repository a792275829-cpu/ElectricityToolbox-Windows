"""WPS 手动登录、后台会话恢复、HTTP 状态检查及旧浏览器迁移。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from toolbox.runtime import load_module

ROOT = Path(__file__).resolve().parents[2]
TOOLBOX_TEST_TAGS = ("network",)


def load_writer():
    return load_module(
        "wps_auth_state_test",
        ROOT / "modules/upload/wps_writer" / "wps_operations.py",
    )


def cookie(name, domain=".kdocs.cn", value="v", expires=4102444800.0, **extra):
    data = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": "/",
        "expires": expires,
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
    }
    data.update(extra)
    return data


class WpsAuthStateTests(unittest.TestCase):
    def setUp(self):
        self.module = load_writer()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.state_path = root / "wps-auth-state.json"
        self.profile = root / "wps-browser-profile"
        self.pid = root / "wps-chrome.pid"
        self.legacy_state = root / "wps-chrome-state.json"
        patcher = mock.patch.multiple(
            self.module, WPS_AUTH_STATE_PATH=self.state_path, PROFILE_DIR=self.profile,
            WPS_CHROME_PID_PATH=self.pid, WPS_CHROME_STATE_PATH=self.legacy_state,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.context = mock.Mock()
        self.context.pages = []

    def saved_cookies(self):
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], self.module.WPS_AUTH_STATE_SCHEMA)
        return payload["cookies"]

    def test_snapshot_keeps_only_wps_login_cookies(self):
        self.context.cookies.return_value = [
            cookie("wps_sid", value="sid-value"),
            cookie("csrf", domain=".wps.cn", expires=-1),
            cookie("sessionid", domain=".example.com"),
            cookie("invalid", domain=".notkdocs.cn"),
            cookie("invalid", domain="wps.cn.example.com"),
            {"name": "missing_value", "domain": ".wps.cn"},
        ]
        self.assertTrue(self.module.save_wps_auth_state(self.context))
        names = sorted(item["name"] for item in self.saved_cookies())
        self.assertEqual(names, ["csrf", "wps_sid"])

    def test_snapshot_is_not_rewritten_when_nothing_changed(self):
        self.context.cookies.return_value = [cookie("wps_sid")]
        self.assertTrue(self.module.save_wps_auth_state(self.context))
        self.assertFalse(self.module.save_wps_auth_state(self.context))

    def test_snapshot_ignores_contexts_without_wps_cookies(self):
        self.context.cookies.return_value = [cookie("sessionid", domain=".example.com")]
        self.assertFalse(self.module.save_wps_auth_state(self.context))
        self.assertFalse(self.state_path.exists())

    def test_snapshot_failure_is_reported_without_raising(self):
        self.context.cookies.return_value = [cookie("wps_sid")]
        messages = []
        with mock.patch.object(self.module.os, "replace", side_effect=OSError("拒绝访问")):
            self.assertFalse(self.module.save_wps_auth_state(self.context, messages.append))
        self.assertTrue(any("未能保存" in message for message in messages))
        self.assertEqual(list(self.state_path.parent.glob("*.tmp")), [])

    def manual_login(self, messages):
        browser = mock.Mock()
        browser.new_context.return_value = self.context
        self.context.pages = [self.context.new_page.return_value]
        with (
            mock.patch.object(self.module, "sync_playwright", return_value=mock.MagicMock()),
            mock.patch.object(self.module, "launch_playwright_browser", return_value=browser),
            mock.patch.object(self.module, "read_wps_login_status",
                              return_value=self.module.WpsLoginStatus("logged_in", "已登录")),
            mock.patch.object(self.module, "restore_wps_auth_state") as restore,
        ):
            status = self.module.login_wps(log=messages.append)
        restore.assert_not_called()
        browser.close.assert_called_once()
        return status

    def test_manual_login_does_not_restore_previous_account_and_accepts_unchanged_snapshot(self):
        self.context.cookies.return_value = [cookie("wps_sid", value="old")]
        self.module.save_wps_auth_state(self.context)
        self.context.cookies.return_value = [cookie("wps_sid", value="new")]
        self.assertEqual(self.manual_login([]).state, "logged_in")
        self.assertEqual(self.saved_cookies()[0]["value"], "new")
        with mock.patch.object(self.module, "write_private_json") as write:
            self.assertEqual(self.manual_login([]).state, "logged_in")
            write.assert_not_called()

    def test_failed_manual_login_never_claims_success_or_cleans_previous_session(self):
        self.context.cookies.return_value = [cookie("wps_sid", value="old")]
        self.module.save_wps_auth_state(self.context)
        self.profile.mkdir()
        for cookies, failure in (
            ([], None),
            ([cookie("wps_sid")], PermissionError("denied")),
            ([cookie("wps_sid")], None),  # write returned without publishing
        ):
            self.context.cookies.return_value = cookies
            messages = []
            with mock.patch.object(self.module, "write_private_json", side_effect=failure):
                status = self.manual_login(messages)
            self.assertEqual(status.state, "unknown")
            self.assertIn("未能保存", status.message)
            self.assertNotIn("已保存登录状态", "".join(messages))
            self.assertEqual(self.saved_cookies()[0]["value"], "old")
            self.assertTrue(self.profile.is_dir())

    def test_live_legacy_owner_preserves_profile_and_both_records(self):
        self.state_path.write_text("{}", encoding="utf-8")
        self.profile.mkdir()
        self.pid.write_text(str(os.getpid()), encoding="utf-8")
        self.legacy_state.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        for record in (self.pid, self.legacy_state):
            self.assertFalse(self.module.cleanup_legacy_wps_artifacts())
            self.assertTrue(self.profile.is_dir())
            self.assertTrue(record.is_file())
            record.unlink()

    def test_locked_profile_keeps_records_until_cleanup_can_finish(self):
        self.state_path.write_text("{}", encoding="utf-8")
        self.profile.mkdir()
        self.pid.write_text("9999", encoding="utf-8")
        self.legacy_state.write_text('{"pid": 9999}', encoding="utf-8")
        with mock.patch.object(self.module, "process_is_alive", return_value=False):
            with (self.profile / "Cookies").open("wb"):
                self.assertFalse(self.module.cleanup_legacy_wps_artifacts())
                self.assertTrue(self.pid.is_file())
                self.assertTrue(self.legacy_state.is_file())
            self.assertTrue(self.module.cleanup_legacy_wps_artifacts())
        for path in (self.profile, self.pid, self.legacy_state):
            self.assertFalse(path.exists())

    def test_restore_adds_missing_cookies_and_skips_expired_ones(self):
        self.state_path.write_text(
            json.dumps(
                {
                    "schema": self.module.WPS_AUTH_STATE_SCHEMA,
                    "version": 1,
                    "cookies": [
                        cookie("wps_sid", value="fresh"),
                        cookie("exp", value="old", expires=1.0),
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.context.cookies.return_value = []
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 1)
        added = self.context.add_cookies.call_args.args[0]
        self.assertEqual([item["name"] for item in added], ["wps_sid"])
        self.assertEqual(added[0]["value"], "fresh")

    def test_restore_keeps_the_cookie_the_browser_already_holds(self):
        self.state_path.write_text(
            json.dumps(
                {
                    "schema": self.module.WPS_AUTH_STATE_SCHEMA,
                    "version": 1,
                    "cookies": [cookie("wps_sid", value="older")],
                }
            ),
            encoding="utf-8",
        )
        self.context.cookies.return_value = [cookie("wps_sid", value="newer")]
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 0)
        self.context.add_cookies.assert_not_called()

    def test_restore_ignores_missing_or_broken_state_files(self):
        self.context.cookies.return_value = []
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 0)
        self.state_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 0)
        self.state_path.write_text(json.dumps({"schema": "other", "cookies": [cookie("a")]}), encoding="utf-8")
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 0)
        self.context.add_cookies.assert_not_called()

    def test_restore_falls_back_to_single_cookie_writes(self):
        self.state_path.write_text(
            json.dumps(
                {
                    "schema": self.module.WPS_AUTH_STATE_SCHEMA,
                    "version": 1,
                    "cookies": [cookie("wps_sid"), cookie("uid")],
                }
            ),
            encoding="utf-8",
        )
        self.context.cookies.return_value = []
        self.context.add_cookies.side_effect = [RuntimeError("批量写入失败"), None, RuntimeError("拒绝")]
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 1)

    def test_restored_cookies_reload_open_kdocs_pages(self):
        self.state_path.write_text(
            json.dumps(
                {
                    "schema": self.module.WPS_AUTH_STATE_SCHEMA,
                    "version": 1,
                    "cookies": [cookie("wps_sid")],
                }
            ),
            encoding="utf-8",
        )
        self.context.cookies.return_value = []
        kdocs_page = mock.Mock(url="https://www.kdocs.cn/l/abc")
        other_page = mock.Mock(url="chrome://newtab")
        self.context.pages = [kdocs_page, other_page]
        self.assertEqual(self.module.restore_wps_auth_state(self.context), 1)
        kdocs_page.reload.assert_called_once()
        other_page.reload.assert_not_called()

    def test_http_status_cookie_scope(self):
        url = self.module.urllib.parse.urlparse(self.module.WPS_LOGIN_STATUS_URL)
        matches = self.module._cookie_matches_url
        self.assertTrue(matches(cookie("sid", path="/api"), url))
        self.assertTrue(matches(cookie("sid", domain="account.kdocs.cn"), url))
        self.assertFalse(matches(cookie("sid", domain="kdocs.cn"), url))
        self.assertFalse(matches(cookie("sid", path="/ap"), url))
        self.assertFalse(matches(cookie("sid"), url._replace(scheme="http")))
        self.assertFalse(matches(cookie("sid"), url._replace(netloc="localhost")))

    def test_http_status_check_verifies_cookies_without_launching_browser(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        seen_cookies = []
        mode = {"logged_in": True}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_cookies.append(self.headers.get("Cookie", ""))
                if mode.get("redirect") and self.path != "/other":
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{server.server_port}/other")
                    self.end_headers()
                    return
                if mode["logged_in"]:
                    self.send_response(200)
                    body = b'{"result":"ok","userid":42}'
                else:
                    self.send_response(403)
                    body = b'{"result":"userNotLogin"}'
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))

        legacy_profile = Path(self.folder.name) / "wps-browser-profile"
        legacy_profile.mkdir()
        (legacy_profile / "Cookies").write_text("legacy", encoding="utf-8")
        legacy_pid = Path(self.folder.name) / "wps-chrome.pid"
        legacy_pid.write_text("9999", encoding="utf-8")

        url = f"http://127.0.0.1:{server.server_port}/api/v3/islogin"
        with (
            mock.patch.object(self.module, "WPS_LOGIN_STATUS_URL", url),
            mock.patch.object(self.module, "WPS_AUTH_COOKIE_DOMAINS", ("127.0.0.1",)),
            mock.patch.object(self.module, "process_is_alive", return_value=False),
            mock.patch.object(self.module, "sync_playwright", side_effect=AssertionError("must not launch browser")),
        ):
            # Missing auth file returns logged_out locally without hitting HTTP or browser.
            status = self.module.check_wps_login_status("managed_cdp", "local", mock.Mock())
            self.assertEqual(status.state, "logged_out")
            self.assertEqual(seen_cookies, [])
            self.assertTrue(legacy_profile.exists())

            # Saved cookies are checked directly via HTTP and trigger legacy cleanup.
            self.state_path.write_text(
                json.dumps({
                    "schema": self.module.WPS_AUTH_STATE_SCHEMA,
                    "version": 1,
                    "cookies": [cookie("wps_sid", domain="127.0.0.1", secure=False, value="fresh-sid")],
                }),
                encoding="utf-8",
            )
            mode["redirect"] = True
            status = self.module.check_wps_login_status("managed_cdp", "local", mock.Mock())
            self.assertEqual(status.state, "unknown")
            self.assertEqual(seen_cookies, ["wps_sid=fresh-sid"])
            self.assertTrue(legacy_profile.exists())
            mode["redirect"] = False
            status = self.module.check_wps_login_status("managed_cdp", "local", mock.Mock())
            self.assertEqual(status.state, "logged_in")
            self.assertIn("wps_sid=fresh-sid", seen_cookies[-1])
            self.assertFalse(legacy_profile.exists())
            self.assertFalse(legacy_pid.exists())

            # Expired remote session returns logged_out via HTTP without launching browser.
            mode["logged_in"] = False
            status = self.module.check_wps_login_status("managed_cdp", "local", mock.Mock())
            self.assertEqual(status.state, "logged_out")

    def test_cdp_status_check_saves_snapshot_only_when_logged_in(self):
        self.context.cookies.return_value = [cookie("wps_sid", value="fresh")]
        self.context.request.get.return_value = mock.Mock(status=200)
        self.context.request.get.return_value.json.return_value = {"result": "ok", "userid": 1}
        with (
            mock.patch.object(self.module, "sync_playwright", return_value=mock.MagicMock()),
            mock.patch.object(self.module, "open_browser_context", return_value=(None, self.context, False)),
        ):
            status = self.module.check_wps_login_status("cdp", "http://127.0.0.1:9222", mock.Mock())
        self.assertEqual(status.state, "logged_in")
        self.assertEqual([item["name"] for item in self.saved_cookies()], ["wps_sid"])

        self.state_path.unlink()
        self.context.request.get.return_value = mock.Mock(status=403)
        self.context.request.get.return_value.json.return_value = {"result": "userNotLogin"}
        with (
            mock.patch.object(self.module, "sync_playwright", return_value=mock.MagicMock()),
            mock.patch.object(self.module, "open_browser_context", return_value=(None, self.context, False)),
        ):
            status = self.module.check_wps_login_status("cdp", "http://127.0.0.1:9222", mock.Mock())
        self.assertEqual(status.state, "logged_out")
        self.assertFalse(self.state_path.exists())

    def test_open_browser_context_launches_on_demand_headless_and_restores_login(self):
        playwright = mock.Mock()
        browser = mock.Mock()
        browser.new_context.return_value = self.context
        with (
            mock.patch.object(self.module, "launch_playwright_browser", return_value=browser) as launch,
            mock.patch.object(self.module, "restore_wps_auth_state") as restore,
        ):
            out_browser, out_context, close_context = self.module.open_browser_context(
                playwright, "managed_cdp", "local", mock.Mock()
            )
        launch.assert_called_once()
        self.assertTrue(launch.call_args.kwargs["headless"])
        self.assertIs(out_browser, browser)
        self.assertIs(out_context, self.context)
        self.assertTrue(close_context)
        restore.assert_called_once_with(self.context)
        self.module.close_browser_session(out_browser, out_context, close_context)
        self.context.close.assert_called_once()
        browser.close.assert_called_once()

    def test_open_browser_context_leaves_a_user_browser_alone(self):
        playwright = mock.Mock()
        browser = playwright.chromium.connect_over_cdp.return_value
        browser.contexts = [self.context]
        with (
            mock.patch.object(self.module, "resolve_cdp_endpoint", return_value="endpoint"),
            mock.patch.object(self.module, "restore_wps_auth_state") as restore,
        ):
            _browser, _ctx, close_context = self.module.open_browser_context(
                playwright, "cdp", "local", mock.Mock()
            )
        self.assertFalse(close_context)
        restore.assert_not_called()

    def test_login_wps_polls_saves_cookies_cleans_legacy_and_closes_browser(self):
        browser = mock.Mock()
        browser.is_connected.return_value = True
        page = mock.Mock()
        self.context.new_page.return_value = page
        self.context.pages = [page]
        self.context.cookies.return_value = [cookie("wps_sid", value="qr-sid")]
        browser.new_context.return_value = self.context

        legacy_profile = Path(self.folder.name) / "wps-browser-profile"
        legacy_profile.mkdir()
        (legacy_profile / "Cache").write_text("old", encoding="utf-8")

        statuses = iter([
            self.module.WpsLoginStatus("logged_out", "未登录"),
            self.module.WpsLoginStatus("logged_in", "已登录"),
        ])
        with (
            mock.patch.object(self.module, "PROFILE_DIR", legacy_profile),
            mock.patch.object(self.module, "sync_playwright", return_value=mock.MagicMock()),
            mock.patch.object(self.module, "launch_playwright_browser", return_value=browser) as launch,
            mock.patch.object(self.module, "read_wps_login_status", side_effect=lambda _ctx: next(statuses)),
            mock.patch.object(self.module.time_module, "sleep"),
        ):
            result = self.module.login_wps(log=mock.Mock(), timeout_seconds=10, poll_interval=0.1)

        self.assertEqual(result.state, "logged_in")
        self.assertFalse(launch.call_args.kwargs["headless"])
        self.assertEqual([item["value"] for item in self.saved_cookies()], ["qr-sid"])
        self.assertFalse(legacy_profile.exists())
        self.context.close.assert_called_once()
        browser.close.assert_called_once()


class BrowserPlatformHelperTests(unittest.TestCase):
    def test_find_windows_browser_prefers_edge_over_chrome_without_playwright_fallback(self):
        from shared.common import platform as toolbox_platform

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chrome = root / "Google/Chrome/Application/chrome.exe"
            edge = root / "Microsoft/Edge/Application/msedge.exe"
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"chrome")
            env = {"PROGRAMFILES": str(root), "PROGRAMFILES(X86)": "", "LOCALAPPDATA": ""}
            with mock.patch.dict(toolbox_platform.os.environ, env, clear=False):
                self.assertEqual(toolbox_platform.find_windows_browser(), chrome)
                edge.parent.mkdir(parents=True)
                edge.write_bytes(b"edge")
                self.assertEqual(toolbox_platform.find_windows_browser(), edge)

            empty_env = {"PROGRAMFILES": str(root / "empty"), "PROGRAMFILES(X86)": "", "LOCALAPPDATA": ""}
            with mock.patch.dict(toolbox_platform.os.environ, empty_env, clear=False):
                self.assertIsNone(toolbox_platform.find_windows_browser())
                playwright = mock.Mock()
                with self.assertRaisesRegex(RuntimeError, "Microsoft Edge"):
                    toolbox_platform.launch_playwright_browser(playwright, headless=False)
                playwright.chromium.launch.assert_not_called()

    def test_cleanup_legacy_profile_dir_enforces_safety_guards(self):
        from shared.common import platform as toolbox_platform

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "auth_state.json"
            legacy = root / ".browser-profile"
            legacy.mkdir()
            (legacy / "data").write_text("x", encoding="utf-8")

            # Missing state file: never delete.
            self.assertFalse(toolbox_platform.cleanup_legacy_profile_dir(legacy, state_file=state))
            self.assertTrue(legacy.exists())

            # Non-allowlisted directory name: never delete.
            state.write_text('{"cookies":[]}', encoding="utf-8")
            other = root / "important-data"
            other.mkdir()
            self.assertFalse(toolbox_platform.cleanup_legacy_profile_dir(other, state_file=state))
            self.assertTrue(other.exists())

            # Mismatched parent directory: never delete.
            sub = root / "nested" / ".browser-profile"
            sub.mkdir(parents=True)
            self.assertFalse(toolbox_platform.cleanup_legacy_profile_dir(sub, state_file=state))
            self.assertTrue(sub.exists())

            # Valid state + allowlisted sibling profile dir: removed cleanly.
            self.assertTrue(toolbox_platform.cleanup_legacy_profile_dir(legacy, state_file=state))
            self.assertFalse(legacy.exists())


if __name__ == "__main__":
    unittest.main()
