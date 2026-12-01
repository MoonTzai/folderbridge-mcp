"""Focused headless Tcl/layout checks; no launcher, services, or MCP calls."""
from __future__ import annotations

import ast
from collections import Counter
import ctypes
import importlib.util
from pathlib import Path
import re
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
SOURCE = HERE / "gui.py" if (HERE / "gui.py").is_file() else HERE.parent / "folderbridge_mcp" / "gui.py"
DPI_SOURCE = HERE / "dpi.py" if (HERE / "dpi.py").is_file() else HERE.parent / "folderbridge_mcp" / "dpi.py"


def _load_layout_methods():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    launcher = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "FolderBridgeLauncher")
    names = {
        "_schedule_window_fit", "_schedule_page_scrollbar_update",
        "_on_page_content_configure", "_resize_page_canvas",
        "_update_page_scrollbar", "_fit_window_to_content", "_apply_responsive_width",
    }
    methods = [n for n in launcher.body if isinstance(n, ast.FunctionDef) and n.name in names]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)] + methods, type_ignores=[])
    namespace = {"tk": tk, "window_work_area": lambda root: root.work_area, "EXTENSION_SIDEBAR_WIDTH": 380}
    exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)
    return {name: namespace[name] for name in names}


class _Root:
    def __init__(self):
        self.interpreter = tk.Tcl()
        self.calls = Counter()
        self.errors = []
        self.interpreter.report_callback_exception = lambda *args: self.errors.append(args)
        self.depth = 0
        self.max_depth = 0
        self.rect = (800, 600, 0, 0)
        self.minimum = (1, 1)
        self.work_area = (0, 0, 1920, 1080)

    def after_idle(self, callback):
        self.calls["after_idle"] += 1
        return self.interpreter.after_idle(callback)

    def after(self, milliseconds, callback):
        self.calls["after"] += 1
        return self.interpreter.after(milliseconds, callback)

    def update_idletasks(self):
        self.calls["update_idletasks"] += 1
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        try:
            self.interpreter.update_idletasks()
        finally:
            self.depth -= 1

    def settle(self):
        deadline = time.monotonic() + 0.5
        while self.interpreter.tk.call("after", "info"):
            self.interpreter.update()
            if time.monotonic() >= deadline:
                raise AssertionError("layout callbacks did not settle")
            time.sleep(0.001)
        if self.errors:
            raise AssertionError(self.errors)

    def geometry(self, value):
        self.calls["geometry"] += 1
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", value)
        assert match is not None, value
        self.rect = tuple(map(int, match.groups()))

    def minsize(self, *values):
        if values:
            self.calls["minsize"] += 1
            self.minimum = values
        return self.minimum

    def state(self): return "normal"
    def winfo_width(self): return self.rect[0]
    def winfo_height(self): return self.rect[1]
    def winfo_x(self): return self.rect[2]
    def winfo_y(self): return self.rect[3]


class _Widget:
    def __init__(self, root):
        self.root = root
        self.requested_width = 940
        self.requested_height = 500
        self.viewport_height = 600
        self.manager = "grid"
        self.scroll_fraction = 0.2

    def winfo_reqheight(self): return self.requested_height
    def winfo_reqwidth(self): return self.requested_width
    def winfo_height(self): return self.viewport_height
    def winfo_manager(self): return self.manager
    def bbox(self, name): return (0, 0, self.requested_width, self.requested_height)
    def yview(self): return (self.scroll_fraction, 1.0)

    def configure(self, **kwargs):
        self.root.calls["scrollregion"] += 1

    def itemconfigure(self, *args, **kwargs):
        self.root.calls["canvas_window_width"] += 1

    def yview_moveto(self, fraction):
        self.root.calls["scroll_reset"] += 1
        self.scroll_fraction = fraction

    def grid_remove(self):
        self.root.calls["scrollbar_hide"] += 1
        self.manager = ""

    def grid(self):
        self.root.calls["scrollbar_show"] += 1
        self.manager = "grid"


class _HarnessBase:
    def __init__(self):
        self.root = _Root()
        self.page = _Widget(self.root)
        self.page_canvas = _Widget(self.root)
        self.page_scrollbar = _Widget(self.root)
        self.extension_sidebar = _Widget(self.root)
        self._closing = False
        self._sidebar_visible = False
        self._window_fit_id = None
        self._page_scrollbar_update_id = None
        self._page_window_id = 1
        self._responsive_width = None
        self._responsive_labels = []
        self._capability_columns = 0
        self.scale = 1

    def _px(self, value):
        return round(value * self.scale)


_Harness = type("_Harness", (_HarnessBase,), _load_layout_methods())


class GuiLayoutCoalescingTests(unittest.TestCase):
    def test_configure_burst_coalesces_without_nested_event_pumps(self):
        app = _Harness()
        for _ in range(20):
            app._on_page_content_configure(None)
        self.assertEqual(app.root.calls["after_idle"], 1)
        app.root.settle()
        self.assertEqual(app.root.calls["update_idletasks"], 0)
        self.assertEqual(app.root.calls["scrollregion"], 1)
        self.assertEqual(app.root.calls["scrollbar_hide"], 1)
        self.assertEqual(app.root.calls["scroll_reset"], 1)
        app._on_page_content_configure(None)
        app.root.settle()
        self.assertEqual(app.root.calls["scrollregion"], 1)
        self.assertEqual(app.root.calls["scrollbar_hide"], 1)
        self.assertEqual(app.root.calls["scroll_reset"], 1)

    def test_fit_burst_runs_once_without_growing_or_rewriting_window(self):
        app = _Harness()
        for _ in range(20):
            app._schedule_window_fit()
        self.assertEqual(app.root.calls["after_idle"], 1)
        self.assertEqual(app.root.calls["after"], 0)
        app.root.settle()
        self.assertEqual(app.root.calls["after"], 1)
        self.assertEqual(app.root.calls["geometry"], 0)
        self.assertEqual(app.root.calls["minsize"], 1)
        self.assertEqual(app.root.calls["update_idletasks"], 0)
        self.assertEqual(app.root.rect, (800, 600, 0, 0))
        app._schedule_window_fit()
        app.root.settle()
        self.assertEqual(app.root.calls["geometry"], 0)
        self.assertEqual(app.root.calls["minsize"], 1)

    def test_canvas_height_only_configures_do_not_reapply_window_width(self):
        app = _Harness()
        for height in range(500, 520):
            app._resize_page_canvas(SimpleNamespace(width=940, height=height))
        app.root.settle()
        self.assertEqual(app.root.calls["canvas_window_width"], 1)
        self.assertEqual(app.root.calls["after_idle"], 1)

    def test_fit_keeps_dpi_and_negative_monitor_bounds(self):
        app = _Harness()
        app.scale = 1.5
        app._sidebar_visible = True
        app.root.work_area = (-1600, -200, 0, 900)
        app.root.rect = (1700, 1300, -2000, -400)
        app.page.requested_width = 2200
        app.page.requested_height = 1500
        app._schedule_window_fit()
        app.root.settle()
        self.assertEqual(app.root.rect, (1536, 1012, -1600, -200))
        self.assertEqual(app.root.minimum, (960, 630))

    def test_first_fit_does_not_resize_for_late_content_geometry(self):
        app = _Harness()
        app.page.requested_width = 1
        app.page.requested_height = 1
        app._schedule_window_fit()

        def propagate_geometry():
            app.page.requested_width = 1100
            app.page.requested_height = 900

        app.root.after_idle(lambda: app.root.after_idle(propagate_geometry))
        app.root.settle()
        self.assertEqual(app.root.rect, (800, 600, 0, 0))
        self.assertEqual(app.root.calls["geometry"], 0)
        self.assertEqual(app.root.calls["update_idletasks"], 0)

    def test_responsive_capabilities_reflow_only_on_breakpoint(self):
        app = _Harness()
        positions = {}
        app.capability_checks = [
            SimpleNamespace(grid=lambda i=i, **kw: positions.__setitem__(i, (kw["row"], kw["column"])))
            for i in range(6)
        ]
        app._apply_responsive_width(850)
        self.assertEqual(positions[5], (1, 2))
        app._apply_responsive_width(650)
        self.assertEqual(positions[5], (2, 1))
        positions.clear()
        app._apply_responsive_width(660)
        self.assertEqual(positions, {})
        app.scale = 1.5
        app._apply_responsive_width(1100)
        self.assertEqual(positions[5], (1, 2))

    def test_initial_empty_scrollregion_is_refreshed_after_content_configure(self):
        app = _Harness()
        app.page_canvas.bbox = lambda name: None
        app._schedule_page_scrollbar_update()
        app.root.settle()
        self.assertEqual(app.root.calls["scrollregion"], 0)
        app.page.requested_height = 900
        app.page_canvas.bbox = lambda name: (0, 0, 940, 900)
        app._on_page_content_configure(None)
        app.root.settle()
        self.assertEqual(app.root.calls["scrollregion"], 1)
        self.assertEqual(app.root.calls["scrollbar_show"], 1)

    def test_scrollbar_changes_only_on_overflow_transition(self):
        app = _Harness()
        app._schedule_page_scrollbar_update()
        app.root.settle()
        app.page.requested_height = 900
        for _ in range(20):
            app._schedule_page_scrollbar_update()
        app.root.settle()
        self.assertEqual(app.root.calls["scrollbar_hide"], 1)
        self.assertEqual(app.root.calls["scrollbar_show"], 1)


class DpiQueryEventPumpTests(unittest.TestCase):
    @staticmethod
    def _module():
        spec = importlib.util.spec_from_file_location("dpi_under_layout_audit", DPI_SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.os = SimpleNamespace(name="nt")
        return module

    def test_native_queries_and_existing_failure_fallbacks_do_not_pump_idle(self):
        module = self._module()

        class Window:
            updates = 0
            fail_id = False
            def update_idletasks(self): self.updates += 1
            def winfo_screenwidth(self): return 1920
            def winfo_screenheight(self): return 1080
            def winfo_fpixels(self, value): return 120
            def winfo_id(self):
                if self.fail_id:
                    raise ValueError("fixture native handle unavailable")
                return 123

        class Function:
            def __init__(self, callback): self.callback = callback
            def __call__(self, *args): return self.callback(*args)

        def monitor_info(handle, pointer):
            info = pointer._obj
            info.rcWork.left, info.rcWork.top = -1600, -200
            info.rcWork.right, info.rcWork.bottom = 0, 900
            return True

        user32 = SimpleNamespace(
            GetDpiForWindow=Function(lambda handle: 144),
            MonitorFromWindow=Function(lambda handle, flags: 1),
            GetMonitorInfoW=Function(monitor_info),
        )
        window = Window()
        with patch.object(ctypes, "windll", SimpleNamespace(user32=user32), create=True):
            self.assertEqual(module.window_dpi(window), 144)
            self.assertEqual(module.window_work_area(window), (-1600, -200, 0, 900))
            user32.GetDpiForWindow.callback = lambda handle: 0
            self.assertEqual(module.window_dpi(window), 120)
            user32.MonitorFromWindow.callback = lambda handle, flags: 0
            self.assertEqual(module.window_work_area(window), (0, 0, 1920, 1080))
            window.fail_id = True
            self.assertEqual(module.window_dpi(window), 120)
            self.assertEqual(module.window_work_area(window), (0, 0, 1920, 1080))
        self.assertEqual(window.updates, 0)


if __name__ == "__main__":
    unittest.main()
