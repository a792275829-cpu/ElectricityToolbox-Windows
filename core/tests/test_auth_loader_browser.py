from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from playwright.sync_api import sync_playwright

from shared.auth.loader import load_login_module
from shared.common.platform import find_playwright_headless_browser


class FreshBrowserStateTests(unittest.TestCase):
    def test_new_tool_sessions_persist_without_profile_dirs_and_clean_legacy_profiles(self):
        root = Path(__file__).resolve().parents[2]
        tools = ("modules/collectors/market_table", "modules/collectors/spot_price", "modules/collectors/transaction_info", "modules/collectors/power_benefit")
        if find_playwright_headless_browser() is None:
            self.skipTest("当前 Python 环境缺少匹配的 Playwright 无头浏览器")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "TOOLBOX_CODE_ROOT": str(root), "TOOLBOX_DATA_ROOT": directory, "TOOLBOX_PORTABLE": "1",
        }), sync_playwright() as playwright:
            modules = [load_login_module(root, module_name=f"fresh_browser_state_{i}", state_dir=root / tool)
                for i, tool in enumerate(tools)]
            # Seed one legacy .browser-profile to verify best-effort cleanup after cookie save.
            modules[0].PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            (modules[0].PROFILE_DIR / "legacy.tmp").write_text("old", encoding="utf-8")
            with ExitStack() as locks:
                for index, auth in enumerate(modules):
                    locks.enter_context(auth.AuthStateLock(timeout_seconds=0))
                    context = auth.launch_context(playwright, headless=True)
                    try:
                        self.assertEqual(context.cookies(), [])
                        context.add_cookies([dict(name="review-session", value=str(index), domain="review.invalid", path="/")])
                        auth.save_auth_state(context)
                    finally:
                        context.close()
                for index, auth in enumerate(modules):
                    context = auth.launch_context(playwright, headless=True)
                    try:
                        cookies = context.cookies("https://review.invalid")
                        self.assertEqual([(c["name"], c["value"]) for c in cookies], [("review-session", str(index))])
                    finally:
                        context.close()
            self.assertEqual(len({auth.AUTH_STATE_PATH for auth in modules}), len(tools))
            for auth in modules:
                self.assertTrue(auth.AUTH_STATE_PATH.is_file())
                self.assertFalse(auth.PROFILE_DIR.exists())
                self.assertFalse(auth.AUTH_LOCK_PATH.exists())
