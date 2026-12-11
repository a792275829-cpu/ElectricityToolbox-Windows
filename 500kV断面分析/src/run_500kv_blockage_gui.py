from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk


def main() -> None:
    workspace = Path(__file__).resolve().parents[2]
    if str(workspace) not in sys.path:
        sys.path.insert(0, str(workspace))

    from toolbox_platform import configure_dpi, window_scale, windows_work_area
    from 电力工具箱.toolbox.runtime import TaskRegistry, ToolPaths
    from 电力工具箱.toolbox.section_analysis_page import SectionAnalysisPage
    from 电力工具箱.toolbox.ui.theme import configure_theme
    from 电力工具箱.toolbox.ui.viewport import Viewport

    configure_dpi()
    root = tk.Tk()
    configure_theme(ttk.Style(root))
    root.title("500kV 断面分析")
    scale = window_scale(root)
    area = windows_work_area()
    width, height = area[2:] if area else (root.winfo_screenwidth(), root.winfo_screenheight())
    client_width = min(round(900 * scale), width - 40)
    client_height = min(round(650 * scale), height - 80)
    root.geometry(f"{client_width}x{client_height}")

    registry = TaskRegistry()
    viewport = Viewport(root, width=client_width)
    viewport.pack(fill="both", expand=True)
    page = SectionAnalysisPage(viewport.content, ToolPaths(workspace), registry, open_results_automatically=False)
    page.pack(fill="both", expand=True)

    def close():
        if registry.has_running_tasks() and not messagebox.askyesno(
            "仍有分析任务", "取消任务并关闭断面分析？", default="no", parent=root,
        ):
            return
        if page.confirm_close() and not registry.terminate_all():
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    root.mainloop()


if __name__ == "__main__":
    main()
