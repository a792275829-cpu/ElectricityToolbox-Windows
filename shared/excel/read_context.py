"""Headless read sessions using the tool's own saved Playwright state."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from shared.auth.requests import AuthenticatedContext
from shared.auth.credentials import prepare_browser_session


class BrowserRequired(RuntimeError):
    pass


class _RequestContext:
    """Lightweight Playwright APIRequestContext adapter that skips Chromium startup."""

    def __init__(self, playwright, *, proxy: dict[str, str] | None = None, open_browser=None) -> None:
        self._playwright = playwright
        self._proxy = proxy
        self._qingneng_headless = True
        self._request: Any = None
        self._browser = None
        self._open_browser = open_browser

    @property
    def request(self):
        if isinstance(self._browser, AuthenticatedContext):
            return self._browser._context.request
        return self._browser.request if self._browser is not None else self._request

    def _new_request(self, storage_state: dict[str, Any] | None):
        kwargs: dict[str, Any] = {}
        if storage_state is not None:
            kwargs["storage_state"] = storage_state
        if self._proxy is not None:
            kwargs["proxy"] = self._proxy
        return self._playwright.request.new_context(**kwargs)

    def init_request(self, storage_state: dict[str, Any] | None) -> None:
        self._request = self._new_request(storage_state)

    def clear_cookies(self) -> None:
        if self._browser is not None:
            self._browser.clear_cookies()
        elif self._request is not None:
            old = self._request
            self._request = self._new_request(None)
            old.dispose()

    def storage_state(self) -> dict[str, Any]:
        if self._browser is not None:
            return self._browser.storage_state()
        return self._request.storage_state()

    def new_page(self):
        if self._browser is None:
            if self._open_browser is None:
                raise BrowserRequired("登录流程需要页面会话初始化")
            browser = self._open_browser()
            try:
                cookies = self._request.storage_state()["cookies"]
                browser.clear_cookies()
                browser.add_cookies(cookies)
            except BaseException:
                browser.close()
                raise
            self._browser = browser
            request, self._request = self._request, None
            request.dispose()
        return self._browser.new_page()

    def close(self) -> None:
        if self._browser is not None:
            browser, self._browser = self._browser, None
            browser.close()
        elif self._request is not None:
            request, self._request = self._request, None
            request.dispose()


def _load_saved_storage_state(auth_state_path: Path, log: Callable[[str], None]) -> dict[str, Any] | None:
    if not auth_state_path.is_file():
        return None
    try:
        state = json.loads(auth_state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"读取 auth_state.json 失败，将忽略：{exc}")
        return None
    if not isinstance(state, dict):
        return None
    cookies = state.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return None
    origins = state.get("origins")
    return {"cookies": cookies, "origins": origins if isinstance(origins, list) else []}


def open_request_context(playwright, auth, log, *, prepare_session=prepare_browser_session):
    raw = _RequestContext(playwright, proxy=auth.playwright_proxy())
    try:
        changed = prepare_session(raw, auth.AUTH_STATE_PATH)
        state = None if changed else _load_saved_storage_state(auth.AUTH_STATE_PATH, log)
        raw.init_request(state)
    except BaseException:
        raw.close()
        raise
    return AuthenticatedContext(raw, auth)


def launch_read_context(playwright, auth, *, headless, launch=None):
    """Reuse a saved session by API and open the tool's browser if login needs a page."""
    from playwright.sync_api import Error as PlaywrightError

    launch = auth.launch_context if launch is None else launch
    state_path = getattr(auth, "AUTH_STATE_PATH", None)
    if headless and isinstance(state_path, Path):
        state = _load_saved_storage_state(state_path, auth.log)
        if state is not None:
            raw = _RequestContext(
                playwright,
                proxy=auth.playwright_proxy(),
                open_browser=lambda: launch(playwright, headless=True),
            )
            if not prepare_browser_session(raw, state_path):
                try:
                    raw.init_request(state)
                except (PlaywrightError, TypeError, ValueError):
                    auth.log("无法打开接口会话，改用浏览器读取。")
                else:
                    return AuthenticatedContext(raw, auth)
            raw.close()
    return launch(playwright, headless=headless)
