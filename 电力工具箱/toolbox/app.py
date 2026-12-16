from __future__ import annotations

import json
import os
import time
import tkinter as tk
from collections.abc import Callable, Mapping
from pathlib import Path
from tkinter import font, messagebox, ttk

from .catalog import catalog_factories, default_catalog
from .page_contracts import requires_qingneng
from .runtime import TaskRegistry, ToolPaths
from .widgets import ToolPage
from .ui import DiagnosticCenterPanel, SidebarStatusPill, TaskCenter, UtilityPopover, configure_theme
from .ui.task_center import can_retry_task
from .ui.tokens import SIDEBAR_COLLAPSE_W, SIDEBAR_W, SP_1, SP_2, SP_3, px
from .ui.utility_popover import TAB_ACCOUNT, TAB_DIAGNOSTICS, TAB_TASKS
from .ui.viewport import RESIZE_SETTLE_MS, Viewport, WheelAccumulator
from toolbox_redaction import redact
from toolbox_storage import data_path, new_run_log
from toolbox_platform import (
    configure_dpi,
    relaunch_source_app,
    source_restart_available,
    window_scale,
    windows_frame_metrics,
    windows_work_area,
)

PAGE_NAMES = (
    "导出上网电量",
    "风力预测截图",
    "出力受限分析",
    "500kV断面分析",
    "广东运行日报解析上传",
    "南方分公司电力市场日报",
    "出清结果汇总上传",
    "早报生成",
    "私有数据批量上传",
    "上传集团每日数据",
    "市场表更新",
    "现货价格分析表更新",
    "交易系统信息更新",
    "功率调整收益统计表更新",
    "广东电价预测",
    "WPS写入工具",
)
PageFactory = Callable[[tk.Misc, ToolPaths, TaskRegistry], tk.Frame]

DEFAULT_WINDOW_WIDTH = 1480
DEFAULT_WINDOW_HEIGHT = 900
MIN_WINDOW_WIDTH = 860
MIN_WINDOW_HEIGHT = 500
DOCKED_RAIL_MIN_WIDTH = 1140
SCREEN_EDGE_MARGIN = 80
PAGE_LOAD_DELAY_MS = 35


def default_workspace() -> Path:
    return Path(__file__).resolve().parents[2]


def application_version() -> str:
    from toolbox_version import application_version as read_version
    version = read_version()
    return "版本未知" if version == "未知" else f"版本 v{version}"


class ToolboxApp(tk.Tk):
    def __init__(
        self,
        *,
        workspace: Path | None = None,
        page_factories: Mapping[str, PageFactory] | None = None,
        lazy_pages: bool | None = None,
        render_prototype: bool = False,
        check_updates: Callable[[], None] | None = None,
        registry: TaskRegistry | None = None,
    ) -> None:
        configure_dpi()
        super().__init__()
        # 侧栏与右栏的逻辑宽度随 Windows DPI 缩放。
        self.window_scale = window_scale(self)
        self.title("电力工作工具箱")
        self.paths = ToolPaths(workspace or default_workspace())
        self._check_updates = check_updates
        # One shared asset serves the original Tk UI and both desktop targets.
        icon = Path(__file__).resolve().parents[2] / "desktop/assets/app-icon-256.png"
        if icon.is_file():
            self._application_icon = tk.PhotoImage(master=self, file=str(icon))
            self.iconphoto(True, self._application_icon)
        self.registry = registry if registry is not None else TaskRegistry()
        self.registry.configure_history(data_path(self.paths.workspace / ".toolbox" / "task_history.json"))
        self.pages: dict[str, tk.Frame] = {}
        self.nav_buttons: dict[str, ttk.Button] = {}
        self.current_page = ""
        self._visible_page = None
        self._selected_nav = ""
        self._pending_page = None
        self._page_load_after_id = None
        self._rail_layout_after_id = None
        self._rail_layout_width = None
        self._loading_frame = None
        self._navigation_generation = 0
        self._constructing_page = None
        self.navigation_timings: list[dict[str, object]] = []
        self._nav_started_at: float | None = None
        self._nav_cold = False
        self._page_loading_suspended = False
        self.status_var = tk.StringVar(master=self)
        self.recent_task_result = tk.StringVar(master=self)
        injected = page_factories is not None
        self._factories = dict(page_factories or catalog_factories())
        self._lazy_pages = (not injected) if lazy_pages is None else lazy_pages
        self._toolbox_collect_surface_specs = render_prototype
        self._configure_style()
        self.surface_cache = None
        if render_prototype:
            from .ui.surface_cache import SurfaceCache
            self.surface_cache = SurfaceCache(self)
            # Nav.TButton 是扁平按钮（布局里没有圆角贴图元素），预登记只会取不到
            # 规格表条目；只登记真正带贴图的选中态，与 mac 版一致。
            self.surface_cache.prepare_styles({"NavSelected.TButton": 2,
                                               "TLabelframe": 2, "TEntry": 3,
                                               "TButton": 6, "Primary.TButton": 2})
        self._sidebar_user_collapsed = False
        self._sidebar_collapsed = False
        self.right_rail_visible = False
        # Lazy startup creates the shell and the initial tool page. The other
        # pages are created on first navigation.
        self._build_shell()
        if self.surface_cache is not None:
            for button in self.nav_buttons.values():
                self.surface_cache.track(button)
        initial_width = self._fit_initial_window()
        self._apply_sidebar_layout(initial_width)
        self.bind("<Escape>", self._dismiss_utility_popover, add="+")
        self.bind("<Button-1>", self._on_root_click, add="+")
        self.bind("<Control-b>", self._on_toggle_sidebar_key, add="+")
        self.bind("<Control-B>", self._on_toggle_sidebar_key, add="+")
        self.bind("<Control-Return>", self._on_primary_shortcut, add="+")
        self.bind("<Control-KP_Enter>", self._on_primary_shortcut, add="+")
        self.bind("<Configure>", self._on_window_resize, add="+")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_style(self) -> None:
        configure_theme(ttk.Style(self))

    @staticmethod
    def _default_page_factories() -> Mapping[str, PageFactory]:
        return catalog_factories()

    def _build_shell(self) -> None:
        self.columnconfigure(2, weight=1)
        self.rowconfigure(0, weight=1)

        sidebar = ttk.Frame(self, padding=(px(self, SP_2), px(self, SP_2)), style="Sidebar.TFrame")
        self.sidebar = sidebar
        sidebar.grid(row=0, column=0, sticky="ns")
        self._tool_ids = {item.name: item.tool_id for item in default_catalog()}
        self._build_navigation(sidebar)

        self.sidebar_border = ttk.Separator(self, orient="vertical")
        self.sidebar_border.grid(row=0, column=1, sticky="ns")

        self.center_column = ttk.Frame(self, style="Workspace.TFrame")
        self.center_column.grid(row=0, column=2, sticky="nsew")
        self.center_column.columnconfigure(0, weight=1)
        self.center_column.rowconfigure(0, weight=1)

        self.work_area = ttk.Frame(self.center_column, style="Workspace.TFrame")
        self.work_area.grid(row=0, column=0, sticky="nsew")
        self.work_area.columnconfigure(0, weight=1)
        self.work_area.rowconfigure(0, weight=1)
        self.page_viewport = Viewport(self.work_area, width=int(800 * self.window_scale),
                                      style="Workspace.TFrame")
        self.page_viewport.canvas.bind("<Configure>", self._on_page_viewport_resize, add="+")
        self.page_viewport.grid(row=0, column=0, sticky="nsew")
        self.page_host = self.page_viewport.content
        self.page_host.fixed_actions_parent = self.work_area
        self.page_host.rowconfigure(0, weight=1)
        self.page_host.columnconfigure(0, weight=1)

        self.utility_popover = UtilityPopover(
            self,
            registry=self.registry,
            paths=self.paths,
            open_page=self._open_task_page,
            retry_task=self.retry_task,
            on_summary=self._update_task_summary,
            check_updates=self._check_updates,
            restart=self.restart_application if source_restart_available() else None,
            on_visibility_change=self._on_popover_visibility,
        )
        self.utility_popover.bind_anchor(self.status_pill)
        self.task_counts = self.utility_popover.task_counts
        self.task_center = self.utility_popover.task_center
        self.credentials_panel = self.utility_popover.credentials_panel
        self.diagnostic_center = self.utility_popover.diagnostic_center
        self.rail_toggle = self.status_pill
        self.right_rail = self.utility_popover
        self.right_rail_visible = False
        self.update_retry_button = ttk.Button(
            self.sidebar_footer, text="检查更新", command=self._check_updates, style="GhostAction.TButton",
        )
        self.credentials_panel.status_var.trace_add("write", self._update_account_badge)
        self._update_account_badge()

        if not self._lazy_pages:
            for name in PAGE_NAMES:
                self._create_page(name)

        self.show_page(default_catalog()[0].name if self._lazy_pages else PAGE_NAMES[0])

    def _current_tool_requires_qingneng(self) -> bool:
        tool_id = self._tool_ids.get(self.current_page, "")
        return bool(tool_id and requires_qingneng(tool_id))

    def _update_account_badge(self, *_args):
        relevant = self._current_tool_requires_qingneng()
        kind = self.credentials_panel.status_kind
        self.status_pill.set_account_state(kind, relevant=relevant)
        page = self._visible_page
        sync = getattr(page, "sync_account_context", None)
        if sync is not None:
            sync(relevant=relevant, kind=kind, open_account=self.show_credentials)

    def _update_task_summary(self, running, attention, recent, *, completed):
        self.status_pill.set_task_state(running, attention, completed=completed)
        popover = getattr(self, "utility_popover", None)
        if popover is not None and popover.visible:
            popover.reposition()
        if recent != self.recent_task_result.get():
            self.recent_task_result.set(recent)

    def _build_navigation(self, sidebar: ttk.Frame) -> None:
        nav_host = ttk.Frame(sidebar, style="Sidebar.TFrame")
        nav_host.pack(fill="both", expand=True)
        nav_width = px(self, SIDEBAR_W)
        self.nav_canvas = tk.Canvas(nav_host, background=ttk.Style(self).lookup("Sidebar.TFrame", "background"),
                                    highlightthickness=0, width=nav_width, height=1)
        self.nav_canvas.pack(side="left", fill="both", expand=True)
        self.nav_scrollbar = ttk.Scrollbar(nav_host, orient="vertical", command=self.nav_canvas.yview)
        self.nav_canvas.configure(yscrollcommand=self.nav_scrollbar.set)
        self.navigation = ttk.Frame(self.nav_canvas, style="Sidebar.TFrame")
        self._nav_window = self.nav_canvas.create_window(0, 0, window=self.navigation, anchor="nw")
        self.nav_canvas.bind("<Configure>", self._resize_navigation)
        self.navigation.bind("<Configure>", self._resize_navigation)

        self._nav_groups = {}
        self._nav_categories = {}
        self._nav_matches = []
        self._reveal_after_filter = False
        first_group = True
        for descriptor in default_catalog():
            name = descriptor.name
            if name not in self._factories:
                raise KeyError(f"缺少页面工厂：{name}")
            category = descriptor.category
            if category not in self._nav_groups:
                top_pad = px(self, SP_1) if first_group else px(self, SP_3)
                first_group = False
                label = ttk.Label(self.navigation, text=category, style="Section.TLabel")
                label.bind("<MouseWheel>", self._scroll_navigation)
                label.pack(anchor="w", padx=px(self, SP_2), pady=(top_pad, px(self, SP_1)))
                self._nav_groups[category] = label
            self._nav_categories[name] = category
            button = ttk.Button(self.navigation, text=name, style="Nav.TButton",
                                command=lambda value=name: self.request_page(value), width=20)
            button.pack(fill="x", pady=1)
            self.nav_buttons[name] = button
            self._nav_matches.append(name)
            button.bind("<MouseWheel>", self._scroll_navigation)
            button.bind("<FocusIn>", lambda event: self._reveal_navigation_focus(event.widget))
            button.bind("<Return>", self._open_navigation_result)
            button.bind("<Up>", lambda event: self._move_navigation_focus(event, -1))
            button.bind("<Down>", lambda event: self._move_navigation_focus(event, 1))
        self._navigation_wheel = WheelAccumulator()
        self.nav_canvas.bind("<MouseWheel>", self._scroll_navigation)
        self.navigation.bind("<MouseWheel>", self._scroll_navigation)
        if os.name == "nt":
            nav_font = font.Font(root=self, font=ttk.Style(self).lookup("Nav.TButton", "font"))
            self.nav_canvas.configure(width=max(nav_width, max(
                nav_font.measure(name) for name in self.nav_buttons) + px(self, 28)))
        nav_host.configure(width=int(self.nav_canvas.cget("width")) + self.nav_scrollbar.winfo_reqwidth())
        nav_host.pack_propagate(False)

        self.sidebar_footer = ttk.Frame(sidebar, style="Sidebar.TFrame", padding=(0, px(self, SP_2), 0, 0))
        self.sidebar_footer.pack(fill="x", side="bottom")
        self.sidebar_footer.columnconfigure(0, weight=1)
        self.update_button = ttk.Button(self.sidebar_footer, text="有可用更新", command=self._check_updates,
                                        style="NavUpdate.TButton")
        self.status_pill = SidebarStatusPill(
            self.sidebar_footer,
            version=application_version().removeprefix("版本 "),
            command=self._toggle_status_popover,
            source_mode=source_restart_available(),
        )
        self.status_pill.grid(row=1, column=0, sticky="ew")
        self.version_label = self.status_pill.version_label

    def _reveal_selected_navigation(self) -> None:
        if self._selected_nav in self.nav_buttons:
            self._reveal_navigation_focus(self.nav_buttons[self._selected_nav])

    def _open_navigation_result(self, event) -> str:
        if event.widget in self.nav_buttons.values():
            event.widget.focus_set()
            event.widget.invoke()
        return "break"

    def set_update_available(self, available: bool) -> None:
        if available:
            self.update_retry_button.grid_remove()
            self.update_button.grid(row=0, column=0, sticky="ew", pady=(0, px(self, SP_1)))
        else:
            self.update_button.grid_remove()

    def set_update_check_failed(self, failed: bool, *, retry=None) -> None:
        if retry is not None:
            self.update_retry_button.configure(command=retry)
        if failed:
            self.update_retry_button.configure(text="检查更新")
            self.update_retry_button.state(["!disabled"])
            self.update_retry_button.grid(row=0, column=0, sticky="ew", pady=(0, px(self, SP_1)))
        else:
            self.update_retry_button.grid_remove()
            self.update_retry_button.configure(text="检查更新")
            self.update_retry_button.state(["!disabled"])

    def set_update_checking(self, checking: bool) -> None:
        if checking:
            self.update_retry_button.configure(text="检查中…")
            self.update_retry_button.state(["disabled"])
        else:
            self.update_retry_button.configure(text="检查更新")
            self.update_retry_button.state(["!disabled"])

    def _resize_navigation(self, _event=None) -> None:
        width = self.nav_canvas.winfo_width()
        if int(float(self.nav_canvas.itemcget(self._nav_window, "width"))) != width:
            self.nav_canvas.itemconfigure(self._nav_window, width=width)
        region = self.nav_canvas.bbox("all")
        if region != getattr(self, "_nav_scrollregion", None):
            self.nav_canvas.configure(scrollregion=region)
            self._nav_scrollregion = region
        if self.navigation.winfo_reqheight() > self.nav_canvas.winfo_height():
            if not self.nav_scrollbar.winfo_manager():
                self.nav_scrollbar.pack(side="right", fill="y")
        else:
            if self.nav_scrollbar.winfo_manager():
                self.nav_scrollbar.pack_forget()
            if self.nav_canvas.yview()[0] != 0:
                self.nav_canvas.yview_moveto(0)
        # pack() changes button positions only after Tk resizes the list.
        if self._reveal_after_filter and _event is not None and _event.widget is self.navigation:
            self._reveal_after_filter = False
            self.after_idle(self._reveal_selected_navigation)

    def _move_navigation_focus(self, event, step: int) -> str:
        buttons = [self.nav_buttons[name] for name in self._nav_matches]
        if event.widget in buttons:
            index = buttons.index(event.widget) + step
            if 0 <= index < len(buttons):
                buttons[index].focus_set()
        return "break"

    def _reveal_navigation_focus(self, button) -> None:
        canvas = self.nav_canvas
        total = self.navigation.winfo_height()
        if total <= canvas.winfo_height():
            return
        first, last = canvas.yview()
        top, bottom = button.winfo_y(), button.winfo_y() + button.winfo_height()
        if top < total * first:
            canvas.yview_moveto(top / total)
        elif bottom > total * last:
            canvas.yview_moveto((bottom - canvas.winfo_height()) / total)

    def _scroll_navigation(self, event) -> str:
        if self.navigation.winfo_reqheight() > self.nav_canvas.winfo_height():
            units = self._navigation_wheel.units(int(event.delta))
            if units:
                self.nav_canvas.yview_scroll(units, "units")
        return "break"

    def _on_popover_visibility(self, visible: bool) -> None:
        self.right_rail_visible = visible

    def _toggle_status_popover(self) -> None:
        if self.utility_popover.visible:
            self.utility_popover.close()
        else:
            self.utility_popover.open(self.status_pill.preferred_tab())

    def toggle_right_rail(self) -> None:
        self.utility_popover.toggle(TAB_TASKS)

    def _close_rail(self) -> None:
        self.utility_popover.close()

    def show_right_rail(self) -> None:
        self.utility_popover.open(TAB_TASKS)

    def show_credentials(self, _trigger=None) -> None:
        self.utility_popover.open(TAB_ACCOUNT)

    def show_diagnostics(self, _trigger=None) -> None:
        self.utility_popover.open(TAB_DIAGNOSTICS)

    def _open_task_page(self, name: str) -> None:
        if self._page_loading_suspended or name not in self.nav_buttons:
            return
        self.request_page(name)
        visible = self.pages.get(name)
        if self._pending_page != name and (visible is None or visible is not self._visible_page):
            return
        self.utility_popover.close()
        self.nav_buttons[name].focus_set()
        self.after_idle(self._reveal_selected_navigation)

    def toggle_sidebar(self) -> None:
        self._sidebar_user_collapsed = not self._sidebar_collapsed
        self._set_sidebar_collapsed(self._sidebar_user_collapsed)

    def _on_toggle_sidebar_key(self, _event=None):
        self.toggle_sidebar()
        return "break"

    def _apply_sidebar_layout(self, width: int) -> None:
        narrow = width < round(SIDEBAR_COLLAPSE_W * self.window_scale)
        should_collapse = True if narrow else self._sidebar_user_collapsed
        self._set_sidebar_collapsed(should_collapse)

    def _set_sidebar_collapsed(self, collapsed: bool) -> None:
        if self._sidebar_collapsed == collapsed:
            self._sync_sidebar_toggle_on_page()
            return
        self._sidebar_collapsed = collapsed
        if collapsed:
            self.sidebar.grid_remove()
            self.sidebar_border.grid_remove()
        else:
            self.sidebar.grid(row=0, column=0, sticky="ns")
            self.sidebar_border.grid(row=0, column=1, sticky="ns")
        self.page_viewport.resize_immediately()
        if self.utility_popover.visible:
            self.after_idle(self.utility_popover.reposition)
        self._sync_sidebar_toggle_on_page()

    def _sync_sidebar_toggle_on_page(self) -> None:
        page = self._visible_page
        setter = getattr(page, "set_sidebar_toggle", None)
        if setter is not None:
            setter(self._sidebar_collapsed, self.toggle_sidebar)

    def _on_window_resize(self, event) -> None:
        if event.widget is not self or event.width == self._rail_layout_width:
            return
        self._rail_layout_width = event.width
        self._apply_sidebar_layout(event.width)
        if self.utility_popover.visible:
            self.utility_popover.reposition()

    def _cancel_rail_layout(self) -> None:
        if self._rail_layout_after_id is not None:
            self.after_cancel(self._rail_layout_after_id)
            self._rail_layout_after_id = None

    def _on_page_viewport_resize(self, _event) -> None:
        fit = getattr(self._visible_page, "queue_layout_fit", None)
        if fit is not None:
            fit()

    def _dismiss_utility_popover(self, _event=None):
        if self.utility_popover.visible:
            self.utility_popover.close()
            return "break"

    def _on_root_click(self, event) -> None:
        if self.utility_popover.visible and not self.utility_popover.contains_widget(event.widget):
            self.utility_popover.close()

    def _on_primary_shortcut(self, _event=None):
        if self.utility_popover.visible:
            return None
        invoker = getattr(self._visible_page, "invoke_primary", None)
        if invoker is not None and invoker():
            return "break"
        return None

    def _fit_initial_window(self) -> int:
        """Size the first window to its content without exceeding the display."""
        self.update_idletasks()
        # Windows 高 DPI 下 Tk 的 geometry 是物理像素，而布局常量按 96 DPI
        # 设计；不乘缩放因子时，150% 屏幕上的 1480×900 只有约 987×600 的观感。
        scale = window_scale(self)
        self.window_scale = scale
        edge = SCREEN_EDGE_MARGIN * scale
        required_height = self.sidebar.winfo_reqheight()
        # Windows 上按可用工作区（已排除任务栏）并扣掉标题栏与边框再定量，
        # 否则客户区尺寸刚好等于屏幕时，窗口本体仍会长出屏幕，
        # 右栏与底部状态栏被裁掉。
        work_area = windows_work_area()
        if work_area is not None:
            _left, _top, area_width, area_height = work_area
            frame_width, frame_height = windows_frame_metrics()
            available_width = max(1, area_width - frame_width - edge)
            available_height = max(1, area_height - frame_height - edge)
        else:
            available_width = max(1, self.winfo_screenwidth() - edge)
            available_height = max(1, self.winfo_screenheight() - edge)
        width = int(min(DEFAULT_WINDOW_WIDTH * scale, available_width))
        height = int(min(max(DEFAULT_WINDOW_HEIGHT * scale, required_height), available_height))
        if work_area is not None:
            # Tk 默认把新窗口摆在级联位置，可能超出屏幕；居中放进工作区。
            x = _left + max(0, (area_width - width - frame_width) // 2)
            y = _top + max(0, (area_height - height - frame_height) // 2)
            target = f"{width}x{height}+{x}+{y}"
            self.geometry(target)
            # Windows 首次映射时可能再套一次级联偏移，右栏会被推出屏幕；
            # 映射完成后只纠正位置，尺寸若已被改过则不动。
            self._pending_geometry = (width, height, x, y)
            self.bind("<Map>", self._settle_initial_geometry, add="+")
        else:
            self._pending_geometry = None
            self.geometry(f"{width}x{height}")
        self.minsize(min(int(MIN_WINDOW_WIDTH * scale), int(available_width)),
                     min(int(MIN_WINDOW_HEIGHT * scale), int(available_height)))
        return width

    def _settle_initial_geometry(self, event) -> None:
        """Re-assert the fitted position once the Windows window is mapped."""
        if event.widget is not self or self._pending_geometry is None:
            return
        target, self._pending_geometry = self._pending_geometry, None
        self.after_idle(lambda: self._correct_initial_position(target))

    def _correct_initial_position(self, target: tuple[int, int, int, int]) -> None:
        width, height, x, y = target
        if (self.winfo_width(), self.winfo_height()) != (width, height):
            return
        if (self.winfo_x(), self.winfo_y()) != (x, y):
            self.geometry(f"+{x}+{y}")

    def _create_page(self, name: str) -> tk.Frame:
        page = self.pages.get(name)
        if page is None:
            previous_children = set(self.page_host.winfo_children())
            previous_construction = self._constructing_page
            self._constructing_page = name
            try:
                page = self._factories[name](self.page_host, self.paths, self.registry)
            except Exception:
                protected = set(self.pages.values()) | {self._loading_frame}
                for child in set(self.page_host.winfo_children()) - previous_children - protected:
                    child.destroy()
                raise
            finally:
                self._constructing_page = previous_construction
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_remove()
            if isinstance(page, ToolPage):
                page.source_page = name
            self.pages[name] = page
            if self.surface_cache is not None and name == "出清结果汇总上传":
                self.surface_cache.track_tree(page)
        return page

    def _select_navigation(self, name: str) -> None:
        if self._selected_nav == name:
            return
        if self._selected_nav in self.nav_buttons:
            self._set_nav_style(self._selected_nav, "Nav.TButton")
        if name in self.nav_buttons:
            self._set_nav_style(name, "NavSelected.TButton")
        self._selected_nav = name

    def _map_page(self, page) -> None:
        if self._visible_page is page:
            return
        if self._visible_page is not None:
            if isinstance(self._visible_page, ToolPage):
                self._visible_page.map_fixed_actions(False)
            hide = getattr(self._visible_page, "on_navigation_hidden", None)
            if hide is not None:
                hide()
            self._visible_page.grid_remove()
        prepare = getattr(page, "prepare_for_display", None)
        if prepare is not None:
            # Keep the form inside the viewport by letting the log panel give up
            # lines first; otherwise every switch repaints a clipped canvas.
            prepare()
        page.grid()
        page.tkraise()
        self.page_viewport.reset()
        self._visible_page = page
        if isinstance(page, ToolPage):
            page.map_fixed_actions(True)
        show = getattr(page, "on_navigation_shown", None)
        if show is not None:
            show()

    def _cancel_page_load(self) -> None:
        self._navigation_generation += 1
        if self._page_load_after_id is not None:
            self.after_cancel(self._page_load_after_id)
            self._page_load_after_id = None
        self._pending_page = None

    def retry_task(self, snapshot) -> None:
        from .service import ToolboxService
        from .workflows import validate

        if not can_retry_task(snapshot):
            raise ValueError("请返回所属工具并核对本次目标后重新执行。")
        replay = snapshot.replay
        tool_id, action = replay["tool_id"], replay["action"]
        source = snapshot.source_page
        if any(item.source_page == source and source for item in self.registry.active_snapshots()):
            raise ValueError("该工具已有任务运行，请等待完成。")
        if not getattr(self.registry, "remote_business", False):
            if not hasattr(self, "_retry_service"):
                self._retry_service = ToolboxService(self.paths.workspace, registry=self.registry)
            self._retry_service.retry(snapshot.task_id, confirmed=True)
            return

        values = validate(self.paths, tool_id, action, replay["values"])
        log_path = new_run_log(data_path(self.paths.workspace / "logs" / "runs"))

        def worker(token, _emit):
            with log_path.open("a", encoding="utf-8", buffering=1) as stream:
                stream.write(f"模块：{source or snapshot.name}  重试\n")
                return self.registry.execute_remote(tool_id, action, values, token,
                                                    lambda line: stream.write(redact(line) + "\n"))

        self.registry.start_callable(snapshot.name, worker, source_page=source, log_path=log_path,
                                     replay=replay, cancellable=ToolboxService.cancellable(tool_id, action, values))

    def request_page(self, name: str) -> None:
        """Cancel obsolete cold loads; cached pages keep the synchronous path."""
        if name not in self._factories:
            raise KeyError(f"未知页面：{name}")
        if self._page_loading_suspended:
            return
        self._begin_navigation_timing(name)
        if name in self.pages:
            self.show_page(name)
            return
        if self._pending_page == name:
            return
        self._cancel_page_load()
        self._pending_page = name
        if self._loading_frame is None:
            self._loading_frame = ttk.Frame(self.page_host, padding=18)
            self._loading_frame.grid(row=0, column=0, sticky="nsew")
            self._loading_frame.grid_remove()
            self._loading_title = ttk.Label(self._loading_frame, style="PageTitle.TLabel")
            self._loading_title.pack(anchor="w")
            self._loading_message = ttk.Label(self._loading_frame, style="Muted.TLabel")
            self._loading_message.pack(anchor="w", pady=(10, 0))
        self._loading_title.configure(text=name)
        self._loading_message.configure(text="正在加载模块…")
        self._map_page(self._loading_frame)
        self._select_navigation(name)
        self.status_var.set(f"正在加载：{name}")
        # Give another click a cancellation point before allocating its widget
        # tree. Never defer cached pages or run Tk constructors in a worker.
        self._page_load_after_id = self.after(PAGE_LOAD_DELAY_MS, self._finish_page_load)

    def suspend_page_loading(self) -> None:
        # Update input locking must not race a timer that creates new controls.
        if self._pending_page is not None or self._constructing_page is not None:
            self.show_page(self.current_page)
        self._page_loading_suspended = True
        hide = getattr(self._visible_page, "on_navigation_hidden", None)
        if hide is not None:
            hide()

    def resume_page_loading(self) -> None:
        self._page_loading_suspended = False
        show = getattr(self._visible_page, "on_navigation_shown", None)
        if show is not None:
            show()

    def _finish_page_load(self) -> None:
        self._page_load_after_id = None
        name = self._pending_page
        if name is None:
            return
        if self._constructing_page is not None:
            self._page_load_after_id = self.after(10, self._finish_page_load)
            return
        try:
            self.show_page(name)
        except Exception as exc:
            if self._selected_nav == name and self._visible_page is self._loading_frame:
                self._loading_message.configure(text="模块加载失败，点击左侧模块可重试。")
                self.status_var.set(f"加载失败：{name}")
            self.report_callback_exception(type(exc), exc, exc.__traceback__)

    def show_page(self, name: str) -> None:
        self._cancel_page_load()
        generation = self._navigation_generation
        if name not in self._factories:
            raise KeyError(f"未知页面：{name}")
        page = self._create_page(name)
        if generation != self._navigation_generation:
            hide = getattr(page, "on_navigation_hidden", None)
            if hide is not None:
                hide()
            return
        if self.current_page == name and self._visible_page is page:
            return
        # Retain each page and its background task, but only map the visible
        # page. Stacked mapped pages can otherwise repaint together.
        self._map_page(page)
        self.current_page = name
        category = self._nav_categories.get(name, "")
        scope = " · 独立任务见本页" if name == "WPS写入工具" else ""
        prefix = f"{category} / " if category else ""
        self.status_var.set(f"{prefix}{name}{scope}")
        self._select_navigation(name)
        self._sync_sidebar_toggle_on_page()
        self._update_account_badge()
        self._finish_navigation_timing(name)

    def _begin_navigation_timing(self, name: str) -> None:
        """Record the click for navigation performance measurements."""
        self._nav_started_at = time.perf_counter()
        self._nav_cold = name not in self.pages

    def _finish_navigation_timing(self, name: str) -> None:
        started = self._nav_started_at
        if started is None:
            return
        self._nav_started_at = None
        cold = self._nav_cold

        def record() -> None:
            entry = {
                "module": name,
                "cold": cold,
                "ms": round((time.perf_counter() - started) * 1000, 1),
                "window": f"{self.winfo_width()}x{self.winfo_height()}",
            }
            self.navigation_timings.append(entry)
            del self.navigation_timings[:-20]

        # 一帧之后回调，量到的是“点击到画完”，而不是只到 Python 处理完。
        self.after(1, record)

    def navigation_summary(self) -> str:
        entries = [item for item in self.navigation_timings if isinstance(item, dict)]
        if not entries:
            return "模块切换：暂无记录"
        recent = entries[-8:]
        values = sorted(float(item["ms"]) for item in recent)
        median = values[len(values) // 2]
        slowest = max(recent, key=lambda item: float(item["ms"]))
        cold = sum(1 for item in recent if item.get("cold"))
        return (f"模块切换：最近 {len(recent)} 次中位 {median:.0f}ms · 最慢 {float(slowest['ms']):.0f}ms"
                f"（{slowest['module']}，{'首次' if slowest.get('cold') else '再次'}）"
                f" · 其中 {cold} 次为首次打开")

    def _set_nav_style(self, name: str, style: str) -> None:
        if self.surface_cache is not None:
            self.surface_cache.set_style(self.nav_buttons[name], style)
        else:
            self.nav_buttons[name].configure(style=style)

    def _confirm_shutdown(self, *, action: str = "关闭") -> bool:
        active = self.registry.active_snapshots()
        if any(not task.cancellable for task in active):
            messagebox.showwarning(f"无法立即{action}", f"仍有不可安全中断的任务。请等待任务结束后再{action}。",
                                   parent=self)
            return False
        if active or self.registry.has_running_tasks():
            names = "\n".join(f"• {task.name}" for task in active) or "• 后台任务"
            if not messagebox.askyesno("仍有任务运行", f"以下任务仍在运行：\n\n{names}\n\n{action}工具箱将取消这些任务，确定{action}吗？", parent=self):
                return False
        for page in self.pages.values():
            confirm_close = getattr(page, 'confirm_close', None)
            if confirm_close is not None and not confirm_close():
                return False
        if not self.credentials_panel.flush_autosave():
            messagebox.showwarning("账号未保存", "账号自动保存失败，请检查账号区提示后重试。", parent=self)
            return False
        remaining = self.registry.terminate_all()
        if remaining:
            messagebox.showwarning(f"无法立即{action}", f"仍有不可安全中断的写入任务。请等待任务结束后再{action}。", parent=self)
            return False
        return True

    def _on_close(self) -> bool:
        if self._confirm_shutdown():
            self.destroy()
            return True
        return False

    def restart_application(self) -> None:
        """Relaunch the same source checkout with its current environment."""
        if not source_restart_available():
            return
        if not self._confirm_shutdown(action="重启"):
            return
        launcher = Path(__file__).resolve().parents[1] / "toolbox_launcher.pyw"
        try:
            relaunch_source_app(launcher, cwd=default_workspace())
        except OSError as exc:
            messagebox.showerror("重启失败", f"无法启动新的工具箱进程：{exc}", parent=self)
            return
        self.destroy()

    def destroy(self) -> None:
        self._cancel_rail_layout()
        self._cancel_page_load()
        if self.surface_cache is not None:
            self.surface_cache.close()
        for page in self.pages.values():
            if page.winfo_exists():
                page.destroy()
        super().destroy()


def main() -> int:
    prototype = os.environ.get("TOOLBOX_RENDER_PROTOTYPE") == "1"
    app = ToolboxApp(render_prototype=prototype)
    if os.environ.get("TOOLBOX_SOURCE_DEBUG") == "1":
        app.title("电力工具箱 · 源码调试版")
        app.show_page("WPS写入工具")
    elif prototype:
        app.show_page("出清结果汇总上传")
    app.mainloop()
    return 0
