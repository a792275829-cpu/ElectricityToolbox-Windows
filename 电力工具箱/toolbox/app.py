from __future__ import annotations

import json
import os
import time
import tkinter as tk
from collections.abc import Callable, Mapping
from pathlib import Path
from tkinter import font, messagebox, ttk

from .catalog import catalog_factories, default_catalog
from .runtime import TaskRegistry, ToolPaths
from .widgets import ToolPage
from .ui import DiagnosticCenterPanel, TaskCenter, configure_theme
from .ui.credentials_panel import CredentialsPanel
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
        # 侧栏与右栏是固定像素宽度，必须跟着 Windows 的 DPI 一起放大，
        # 否则 150% 屏幕上右栏只有 280 物理像素，按钮会被挤出面板。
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
        # Lazy startup creates the shell and the initial tool page. The other
        # pages are created on first navigation.
        self._build_shell()
        if self.surface_cache is not None:
            for button in self.nav_buttons.values():
                self.surface_cache.track(button)
        initial_width = self._fit_initial_window()
        self._auto_right_rail = True
        self.right_rail_visible = self._right_rail_can_dock(initial_width)
        self._layout_right_rail(initial_width)
        self.bind("<Escape>", self._dismiss_floating_rail, add="+")
        self.bind("<ButtonPress-1>", self._dismiss_floating_rail, add="+")
        self.bind("<Configure>", self._on_window_resize, add="+")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_style(self) -> None:
        configure_theme(ttk.Style(self))

    @staticmethod
    def _default_page_factories() -> Mapping[str, PageFactory]:
        return catalog_factories()

    def _build_shell(self) -> None:
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        sidebar = ttk.Frame(self, padding=(14, 18), style="Sidebar.TFrame")
        self.sidebar = sidebar
        sidebar.grid(row=0, column=0, sticky="ns")
        ttk.Label(sidebar, text="电力工作台", style="AppTitle.TLabel").pack(anchor="w")
        self.update_area = ttk.Frame(sidebar, style="Sidebar.TFrame")
        self.update_area.pack(fill="x")
        self.update_button = ttk.Button(
            self.update_area, text="有可用更新", command=self._check_updates,
            style="NavUpdate.TButton", cursor="hand2",
        )
        nav_host = ttk.Frame(sidebar, style="Sidebar.TFrame")
        nav_host.pack(fill="both", expand=True, pady=(4, 0))
        nav_width = int(220 * self.window_scale)
        self.nav_canvas = tk.Canvas(nav_host, background=ttk.Style(self).lookup("Sidebar.TFrame", "background"),
                                    highlightthickness=0, width=nav_width, height=1)
        self.nav_canvas.pack(side="left", fill="both", expand=True)
        self.nav_scrollbar = ttk.Scrollbar(nav_host, orient="vertical", command=self.nav_canvas.yview)
        self.nav_canvas.configure(yscrollcommand=self.nav_scrollbar.set)
        self.navigation = ttk.Frame(self.nav_canvas, style="Sidebar.TFrame")
        self._nav_window = self.nav_canvas.create_window(0, 0, window=self.navigation, anchor="nw")
        self.nav_canvas.bind("<Configure>", self._resize_navigation)
        self.navigation.bind("<Configure>", self._resize_navigation)

        last_category = None
        for descriptor in default_catalog():
            name = descriptor.name
            if name not in self._factories:
                raise KeyError(f"缺少页面工厂：{name}")
            category = descriptor.category
            if category != last_category:
                label = ttk.Label(self.navigation, text=category, style="Section.TLabel")
                label.pack(anchor="w", padx=10, pady=(12, 4))
                label.bind("<MouseWheel>", self._scroll_navigation)
                last_category = category
            button = ttk.Button(self.navigation, text=name, style="Nav.TButton", command=lambda value=name: self.request_page(value), width=22)
            button.pack(fill="x", pady=1)
            self.nav_buttons[name] = button
            button.bind("<MouseWheel>", self._scroll_navigation)
            button.bind("<FocusIn>", self._reveal_navigation_focus)
            button.bind("<Up>", lambda event: self._move_navigation_focus(event, -1))
            button.bind("<Down>", lambda event: self._move_navigation_focus(event, 1))
        self._navigation_wheel = WheelAccumulator()
        self.nav_canvas.bind("<MouseWheel>", self._scroll_navigation)
        self.navigation.bind("<MouseWheel>", self._scroll_navigation)
        if os.name == "nt":
            nav_font = font.Font(root=self, font=ttk.Style(self).lookup("Nav.TButton", "font"))
            # Canvas pixels do not scale with point-size fonts on high-DPI
            # Windows displays. Keep every original Chinese module name visible.
            self.nav_canvas.configure(width=max(nav_width, max(
                nav_font.measure(f"❯ {name}") for name in self.nav_buttons) + 28))
        self.page_viewport = Viewport(self, width=int(800 * self.window_scale))
        self.page_viewport.canvas.bind("<Configure>", self._on_page_viewport_resize, add="+")
        self.page_viewport.grid(row=0, column=1, sticky="nsew")
        self.page_host = self.page_viewport.content
        self.page_host.rowconfigure(0, weight=1)
        self.page_host.columnconfigure(0, weight=1)

        self.right_rail = Viewport(self, width=int(280 * self.window_scale))
        self.rail_border = ttk.Separator(self, orient="vertical")
        right_rail = self.right_rail.content
        self.right_rail_visible = False
        right_rail.columnconfigure(0, weight=1)
        self.task_center = TaskCenter(right_rail, self.registry, open_page=self.request_page,
                                      retry_task=self.retry_task)
        self.task_center.grid(row=0, column=0, sticky="nsew")
        ttk.Separator(right_rail, orient="horizontal").grid(row=1, column=0, sticky="ew")
        self.credentials_panel = CredentialsPanel(right_rail, self.paths.workspace)
        self.credentials_panel.grid(row=2, column=0, sticky="ew")
        ttk.Separator(right_rail, orient="horizontal").grid(row=3, column=0, sticky="ew")
        self.diagnostic_center = DiagnosticCenterPanel(right_rail, self.paths)
        self.diagnostic_center.grid(row=4, column=0, sticky="ew")
        if not self._lazy_pages:
            for name in PAGE_NAMES:
                self._create_page(name)

        status = ttk.Frame(self, style="Status.TFrame", padding=(14, 3))
        status.grid(row=1, column=0, columnspan=3, sticky="ew")
        status.columnconfigure(0, weight=1)
        self.status_bar = ttk.Label(status, textvariable=self.status_var, anchor="w", style="Status.TLabel")
        self.status_bar.grid(row=0, column=0, sticky="ew")
        self.rail_toggle = ttk.Button(status, text="显示辅助面板", command=self.toggle_right_rail, style="Quiet.TButton")
        self.rail_toggle.grid(row=0, column=1, sticky="e")
        self.update_retry_button = ttk.Button(status, text="检查更新", style="Quiet.TButton", cursor="hand2")
        self.restart_button = ttk.Button(status, text="重启", style="Quiet.TButton", cursor="hand2",
                                         command=self.restart_application)
        if source_restart_available():
            self.restart_button.grid(row=0, column=3, sticky="e", padx=(14, 0))
        self.version_label = ttk.Label(status, text=application_version(), anchor="e", style="Status.TLabel")
        self.version_label.grid(row=0, column=4, sticky="e", padx=(14, 0))
        self.show_page(default_catalog()[0].name if self._lazy_pages else PAGE_NAMES[0])

    def set_update_available(self, available: bool) -> None:
        if available:
            self.update_button.pack(anchor="w", pady=(8, 0))
        else:
            self.update_button.pack_forget()

    def set_update_check_failed(self, failed: bool, *, retry=None) -> None:
        if retry is not None:
            self.update_retry_button.configure(command=retry)
        if failed:
            self.update_retry_button.configure(text="检查更新")
            self.update_retry_button.state(["!disabled"])
            self.update_retry_button.grid(row=0, column=2, sticky="e", padx=(14, 0))
        else:
            self.update_retry_button.grid_remove()

    def set_update_checking(self, checking: bool) -> None:
        """Show progress on the footer retry button while a check is running."""
        if not self.update_retry_button.winfo_manager():
            return
        if checking:
            self.update_retry_button.configure(text="检查中…")
            self.update_retry_button.state(["disabled"])
        elif self.update_retry_button.winfo_manager():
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

    def _move_navigation_focus(self, event, step: int) -> str:
        buttons = list(self.nav_buttons.values())
        index = buttons.index(event.widget) + step
        if 0 <= index < len(buttons):
            buttons[index].focus_set()
        return "break"

    def _reveal_navigation_focus(self, event) -> None:
        canvas = self.nav_canvas
        button = event.widget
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

    def toggle_right_rail(self) -> None:
        self._auto_right_rail = False
        self._cancel_rail_layout()
        self.right_rail_visible = not self.right_rail_visible
        self._layout_right_rail(self.winfo_width(), immediate=True)

    def show_right_rail(self) -> None:
        if not self.right_rail_visible:
            self.toggle_right_rail()

    def _on_window_resize(self, event) -> None:
        if event.widget is not self or event.width == self._rail_layout_width:
            return
        self._rail_layout_width = event.width
        if self._auto_right_rail:
            self.right_rail_visible = self._right_rail_can_dock(event.width)
        self._cancel_rail_layout()
        if self._right_rail_manager(event.width) != self.right_rail.winfo_manager():
            # Switching managers remaps the rail and reflows the visible page.
            self._rail_layout_after_id = self.after(RESIZE_SETTLE_MS, self._settle_rail_layout)

    def _cancel_rail_layout(self) -> None:
        if self._rail_layout_after_id is not None:
            self.after_cancel(self._rail_layout_after_id)
            self._rail_layout_after_id = None

    def _settle_rail_layout(self) -> None:
        self._rail_layout_after_id = None
        self._layout_right_rail(self.winfo_width(), immediate=True)

    def _on_page_viewport_resize(self, _event) -> None:
        fit = getattr(self._visible_page, "queue_layout_fit", None)
        if fit is not None:
            fit()

    def _dismiss_floating_rail(self, event):
        if self.right_rail.winfo_manager() != "place":
            return
        if event.type == tk.EventType.ButtonPress and (
            self.right_rail._contains(event.widget) or event.widget in (self.rail_toggle, self.rail_border)
        ):
            return
        self.toggle_right_rail()
        if event.type == tk.EventType.KeyPress:
            self.rail_toggle.focus_set()
            return "break"

    def _right_rail_can_dock(self, width: int) -> bool:
        return width >= round(DOCKED_RAIL_MIN_WIDTH * self.window_scale)

    def _right_rail_manager(self, width: int) -> str:
        if not self.right_rail_visible:
            return ""
        return "grid" if self._right_rail_can_dock(width) else "place"

    def _layout_right_rail(self, width: int, *, immediate: bool = False) -> None:
        target = self._right_rail_manager(width)
        current = self.right_rail.winfo_manager()
        if target == current:
            return
        if immediate and "grid" in (current, target):
            self.page_viewport.resize_immediately()
        if current == "grid":
            self.right_rail.grid_remove()
        elif current == "place":
            self.right_rail.place_forget()
            self.rail_border.place_forget()
        if target == "grid":
            self.right_rail.grid(row=0, column=2, sticky="nsew")
        elif target == "place":
            rail_width = round(280 * self.window_scale)
            self.right_rail.place(in_=self.page_viewport, relx=1, anchor="ne", relheight=1, width=rail_width)
            self.right_rail.lift()
            self.rail_border.place(in_=self.page_viewport, relx=1, x=-rail_width, anchor="ne",
                                   relheight=1, width=1)
            self.rail_border.lift()
        self.rail_toggle.configure(text="隐藏辅助面板" if target else "显示辅助面板")

    def _fit_initial_window(self) -> int:
        """Size the first window to its content without exceeding the display."""
        self.update_idletasks()
        # Windows 高 DPI 下 Tk 的 geometry 是物理像素，而布局常量按 96 DPI
        # 设计；不乘缩放因子时，150% 屏幕上的 1480×900 只有约 987×600 的观感。
        scale = window_scale(self)
        self.window_scale = scale
        edge = SCREEN_EDGE_MARGIN * scale
        required_height = self.sidebar.winfo_reqheight() + self.status_bar.master.winfo_reqheight()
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
            self.nav_buttons[self._selected_nav].configure(text=self._selected_nav)
            self._set_nav_style(self._selected_nav, "Nav.TButton")
        if name in self.nav_buttons:
            self.nav_buttons[name].configure(text=f"❯ {name}")
            self._set_nav_style(name, "NavSelected.TButton")
        self._selected_nav = name

    def _map_page(self, page) -> None:
        if self._visible_page is page:
            return
        if self._visible_page is not None:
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

        if not snapshot.replay:
            raise ValueError("该任务没有可重试的运行参数。")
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
        self.status_var.set(f"当前模块 · {name}")
        self._select_navigation(name)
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
