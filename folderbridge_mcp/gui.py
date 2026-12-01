from __future__ import annotations

import os
import queue
import threading
import time
import webbrowser
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from . import __version__
from .capabilities import CAPABILITY_LABELS, CAPABILITY_NAMES
from .config import MAX_WORKSPACES, approve_config, canonical_workspaces, workspace_id
from .node_task_registration import NodeTaskRegistrationError, install_node_task, plan_node_task
from .extensions import ExtensionRegistry, extension_root_path, install_external_extension_zip
from .extension_spec import EXTENSION_FORMAT_SUMMARY, EXTENSION_LLM_PROMPT
from .dpi import (
    enable_windows_dpi_awareness,
    fitted_window_size,
    font_pixel_size,
    scale_for_dpi,
    scaled_pixels,
    tk_scaling_for_dpi,
    window_dpi,
    window_work_area,
)
from .launcher_backend import (
    LauncherError,
    LauncherSettings,
    LauncherSettingsStore,
    TunnelSupervisor,
    build_doctor_argv,
    build_init_argv,
    control_plane_environment,
    prepare_tunnel_run,
    find_tunnel_client,
    mcp_command,
    redact_text,
    render_client_config,
    run_short_command,
)
from .flight_recorder import FlightRecorder, classify_tunnel_output
from .i18n import contains_cjk, normalize_language, translate_text
from .managed_services import ManagedServiceError, default_managed_service_manager
from .security import ToolError
from .skills import SkillEngine, skill_pack_root_path
from .sidebar_catalog import SidebarCatalog
from .update_check import LATEST_RELEASES_URL, UpdateCheckResult, check_for_updates
from .setup_guide import (
    CHATGPT_INVOCATION_EXAMPLE,
    WINDOWS_X64_ASSET_PATTERN,
    looks_like_tunnel_id,
    recommended_client_directory,
)


DOCS_URL = "https://developers.openai.com/api/docs/guides/secure-mcp-tunnels"
TUNNEL_SETTINGS_URL = "https://platform.openai.com/settings/organization/tunnels"
TUNNEL_RELEASE_URL = "https://github.com/openai/tunnel-client/releases/latest"
RUNTIME_KEYS_URL = "https://platform.openai.com/settings/organization/api-keys"
CHATGPT_PLUGINS_URL = "https://chatgpt.com/plugins"
HELP_URL = "https://help.openai.com/en/articles/12584461-developer-mode-and-full-mcp-connectors-in-chatgpt"
PYTHON_WINDOWS_URL = "https://www.python.org/downloads/windows/"
NODE_DOWNLOAD_URL = "https://nodejs.org/en/download"
MAX_LOG_CHARS = 180_000
EVENT_DRAIN_SECONDS = 0.008
EVENT_DRAIN_MAX_EVENTS = 100
EVENT_DRAIN_MAX_LOG_CHARS = 32_768
MANAGED_SERVICE_STATUS_POLL_MS = 2_000
SIDEBAR_CATALOG_POLL_MS = 30_000
EXTENSION_SIDEBAR_WIDTH = 380
EXTENSION_SIDEBAR_CONTENT_WIDTH = 345
EXTENSION_SIDEBAR_WRAP_WIDTH = 330


def extension_sidebar_status(item: dict[str, object]) -> str:
    if item.get("approval_stale"):
        return "⚠ 文件/权限已变化 · 需重新批准"
    if item.get("loaded"):
        return "✓ 已批准 · 已加载"
    workspace_adapter = item.get("workspace_adapter")
    adapter_mode = workspace_adapter.get("mode") if isinstance(workspace_adapter, dict) else None
    if item.get("trusted") and item.get("enabled") and adapter_mode == "dynamic":
        return "✓ 已批准 · 已启用 · 工作区匹配时加载"
    if item.get("trusted"):
        return "已批准 · 未加载"
    if item.get("bundled"):
        return "随 FolderBridge 提供 · 执行动作待批准"
    return "未批准"


def extension_sidebar_sections(
    items: list[dict[str, object]],
) -> list[tuple[str, str, list[dict[str, object]]]]:
    bundled = sorted((item for item in items if item.get("bundled")), key=lambda item: str(item.get("id", "")))
    external = sorted((item for item in items if not item.get("bundled")), key=lambda item: str(item.get("id", "")))
    return [
        ("内置插件", "随 FolderBridge 发布；版本随主程序更新，不从用户插件目录热替换。", bundled),
        (
            "外源插件 · 可热加载",
            "从插件目录热扫描；新增或修改后无需重启 FolderBridge，精确 hash 变化需重新批准。",
            external,
        ),
    ]


def bounded_dialog_geometry(
    work_area: tuple[int, int, int, int],
    requested_size: tuple[int, int],
    parent_rect: tuple[int, int, int, int],
    *,
    min_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    left, top, right, bottom = work_area
    work_width = max(1, right - left)
    work_height = max(1, bottom - top)
    max_width = max(1, round(work_width * 0.92))
    max_height = max(1, round(work_height * 0.90))
    requested_width, requested_height = requested_size
    min_width, min_height = min_size
    width = min(max(requested_width, min_width), max_width)
    height = min(max(requested_height, min_height), max_height)
    parent_x, parent_y, parent_width, parent_height = parent_rect
    desired_x = parent_x + (parent_width - width) // 2
    desired_y = parent_y + (parent_height - height) // 2
    x = min(max(desired_x, left), max(left, right - width))
    y = min(max(desired_y, top), max(top, bottom - height))
    return x, y, width, height


DPI_FONT_SPECS: dict[str, tuple[str, int, str]] = {
    "title": ("Segoe UI", 19, "bold"),
    "subtitle": ("Segoe UI", 10, "normal"),
    "card_title": ("Segoe UI", 11, "bold"),
    "body": ("Segoe UI", 9, "normal"),
    "field": ("Segoe UI", 9, "bold"),
    "status": ("Segoe UI", 10, "bold"),
    "muted": ("Segoe UI", 8, "normal"),
    "service": ("Segoe UI", 8, "bold"),
    "guide_title": ("Segoe UI", 14, "bold"),
    "guide_step": ("Segoe UI", 9, "normal"),
    "guide_warning": ("Segoe UI", 9, "bold"),
    "tab": ("Segoe UI", 9, "bold"),
    "button": ("Segoe UI", 9, "normal"),
    "compact_button": ("Segoe UI", 8, "normal"),
    "tree": ("Segoe UI", 9, "normal"),
    "tree_heading": ("Segoe UI", 9, "bold"),
    "log": ("Cascadia Mono", 8, "normal"),
    "primary_button": ("Segoe UI", 11, "bold"),
}


class _LocalizedStringVar(tk.StringVar):
    def __init__(self, master: tk.Misc, *, value: str = "", language_getter) -> None:
        self._language_getter = language_getter
        self._source_text = str(value)
        super().__init__(master=master, value=translate_text(self._source_text, self._language_getter()))

    def set(self, value: object) -> None:
        self._source_text = str(value)
        super().set(translate_text(self._source_text, self._language_getter()))

    def relocalize(self) -> None:
        super().set(translate_text(self._source_text, self._language_getter()))


class FolderBridgeLauncher:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.store = LauncherSettingsStore()
        self.settings = self.store.load()
        self._language = normalize_language(self.settings.language)
        self._widget_source_text: dict[str, str] = {}
        self._localized_vars: list[_LocalizedStringVar] = []
        self._connection_state = "stopped"
        self._connection_pid: int | None = None
        self._connection_render_key: tuple[object, ...] | None = None
        self._ui_thread_id = threading.get_ident()
        # Lifecycle acknowledgements must not compete with raw output for slots.
        self.events: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1_000)
        self._log_events: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1_000)
        self._log_batch: list[str] | None = None
        self._log_batch_chars = 0
        self._process_poll_inflight = False
        self._process_poll_epoch = 0
        self._process_poll_error_reported = False
        self.flight_recorder = FlightRecorder("launcher")
        self.supervisor = TunnelSupervisor(self._queue_tunnel_output, flight_recorder=self.flight_recorder)
        self.flight_recorder.record("launcher.start")
        self.extension_registry = ExtensionRegistry()
        self.skill_engine = SkillEngine()
        self.managed_services = default_managed_service_manager(self.extension_registry)
        self._managed_service_states: dict[str, dict[str, object]] = {}
        self._managed_service_busy: set[str] = set()
        self._managed_service_prompted: set[str] = set()
        self._managed_service_startup_logged: set[str] = set()
        self._sidebar_visible = False
        self._active_page = ""
        self._last_settings_page = "local"
        self._responsive_width: int | None = None
        self._responsive_labels: list[tuple[ttk.Label, int]] = []
        self._capability_columns = 0
        self._extension_canvas_width: int | None = None
        self.extension_vars: dict[str, tk.BooleanVar] = {}
        self.skill_vars: dict[str, tk.BooleanVar] = {}
        self.managed_service_auto_vars: dict[str, tk.BooleanVar] = {}
        self.managed_service_parallel_vars: dict[str, tk.IntVar] = {}
        self.managed_service_status_labels: dict[str, ttk.Label] = {}
        self._managed_service_status_pending: set[str] = set()
        self._extension_wrapped_labels: list[ttk.Label] = []
        self._fonts: dict[str, tkfont.Font] = {}
        self._guide_text_widgets: list[tk.Text] = []
        self._dpi_entries: list[tk.Entry] = []
        self._busy = False
        self._closing = False
        self._shutdown_in_progress = False
        self._active_secret = ""
        self._last_exit_reported: int | None = None
        self._log_drop_reported = False
        self._dpi = 96
        self._ui_scale = 1.0
        self._dpi_refresh_id: str | None = None
        self._window_fit_id: str | None = None
        self._page_scrollbar_update_id: str | None = None
        self._update_check_inflight = False
        self._known_update_version: str | None = None
        self._initialize_sidebar_catalog()

        self._create_variables()
        self._configure_window()
        self._configure_styles()
        self._build_ui()
        self._apply_language()
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-5>", self._on_mousewheel, add="+")
        self._schedule_window_fit()
        self._refresh_status_cards()
        self._set_connection_state("stopped")
        self._log("启动器已就绪。默认只读，不会保存 Runtime API Key。")

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Configure>", self._schedule_dpi_refresh, add="+")
        self.root.after(120, self._drain_events)
        self.root.after(900, lambda: self._check_for_updates(automatic=True))
        self.root.after(300, lambda: self._initialize_managed_services(final_pass=False))
        self.root.after(1800, lambda: self._initialize_managed_services(final_pass=True))
        self.root.after(400, self._poll_dpi)
        self.root.after(500, self._poll_process)
        self.root.after(MANAGED_SERVICE_STATUS_POLL_MS, self._poll_managed_service_statuses)
        self.root.after_idle(self._request_sidebar_catalog)
        self.root.after(SIDEBAR_CATALOG_POLL_MS, self._poll_sidebar_catalog)

    def _create_variables(self) -> None:
        self.workspace_paths = list(self.settings.workspaces)
        self.access_var = tk.StringVar(value=self.settings.access_mode)
        self.profile_var = tk.StringVar(value=self.settings.profile)
        self.tunnel_id_var = tk.StringVar(value=self.settings.tunnel_id)
        self.tunnel_client_var = tk.StringVar(value=self.settings.tunnel_client_path)
        self.allow_tasks_var = tk.BooleanVar(value=self.settings.allow_tasks)
        enabled_capabilities = set(self.settings.capabilities)
        self.capability_vars = {
            name: tk.BooleanVar(value=name in enabled_capabilities)
            for name in CAPABILITY_NAMES
        }
        self.api_key_var = tk.StringVar()
        self.api_key_var.trace_add("write", self._on_runtime_api_key_changed)
        self.show_key_var = tk.BooleanVar()

        make_display_var = lambda value="": _LocalizedStringVar(
            self.root,
            value=value,
            language_getter=lambda: self._language,
        )
        self.connection_text = make_display_var("已停止")
        self.connection_detail = make_display_var("点击启动后建立出站连接")
        self.workspace_status = make_display_var()
        self.access_status = make_display_var()
        self.client_status = make_display_var()
        self.config_status = make_display_var()
        self.key_hint = make_display_var()
        self._localized_vars = [
            self.connection_text,
            self.connection_detail,
            self.workspace_status,
            self.access_status,
            self.client_status,
            self.config_status,
            self.key_hint,
        ]

        for variable in (
            self.access_var,
            self.profile_var,
            self.tunnel_id_var,
            self.tunnel_client_var,
            self.allow_tasks_var,
            *self.capability_vars.values(),
        ):
            variable.trace_add("write", self._on_form_changed)

    def _t(self, text: object) -> str:
        return translate_text(str(text), getattr(self, "_language", "zh"))

    def _ask_yesno(self, title: object, message: object) -> bool:
        return bool(messagebox.askyesno(self._t(title), self._t(message), parent=self.root))

    def _show_info(self, title: object, message: object) -> None:
        messagebox.showinfo(self._t(title), self._t(message), parent=self.root)

    def _set_widget_text(self, widget: tk.Misc, source: str) -> None:
        self._widget_source_text[str(widget)] = source
        try:
            translated = self._t(source)
            if str(widget.cget("text")) != translated:
                widget.configure(text=translated)
        except tk.TclError:
            pass

    def _localize_widget_tree(self, widget: tk.Misc) -> None:
        try:
            current = str(widget.cget("text"))
        except (tk.TclError, AttributeError):
            current = ""
        if current:
            key = str(widget)
            source = self._widget_source_text.get(key)
            if source is None or contains_cjk(current):
                source = current
                self._widget_source_text[key] = source
            try:
                widget.configure(text=self._t(source))
            except tk.TclError:
                pass
        for child in widget.winfo_children():
            self._localize_widget_tree(child)

    def _apply_language(self) -> None:
        self._language = normalize_language(self.settings.language)
        self.root.title(self._t("FolderBridge MCP · 本地工作区连接器"))
        for variable in self._localized_vars:
            variable.relocalize()
        self._localize_widget_tree(self.root)
        if hasattr(self, "workspace_tree"):
            self.workspace_tree.heading(
                "path",
                text=self._t(f"已允许的本地目录（最多 {MAX_WORKSPACES} 个）"),
                anchor="w",
            )
        self._schedule_window_fit()

    def _toggle_language(self) -> None:
        self.settings.language = "en" if self._language == "zh" else "zh"
        self._language = self.settings.language
        self.store.save(self.settings)
        self._apply_language()
        if hasattr(self, "extension_list_frame"):
            self._refresh_extension_sidebar()
        self._set_connection_state(self._connection_state, self._connection_pid)

    def _configure_window(self) -> None:
        self.root.title(self._t("FolderBridge MCP · 本地工作区连接器"))
        self.root.configure(bg="#f4f6fa")
        self._dpi = window_dpi(self.root)
        self._ui_scale = scale_for_dpi(self._dpi)
        try:
            self.root.tk.call("tk", "scaling", tk_scaling_for_dpi(self._dpi))
        except tk.TclError:
            pass
        work_left, work_top, work_right, work_bottom = window_work_area(self.root)
        work_width = max(1, work_right - work_left)
        work_height = max(1, work_bottom - work_top)
        width, height = fitted_window_size(self._dpi, work_width, work_height, base_width=1000, base_height=640)
        x = work_left + max(0, (work_width - width) // 2)
        y = work_top + max(0, (work_height - height) // 2)
        self.root.geometry(f"{width}x{height}{x:+d}{y:+d}")
        self.root.minsize(
            min(self._px(640), width),
            min(self._px(420), height),
        )

    def _px(self, value: int | float) -> int:
        return scaled_pixels(value, self._ui_scale)

    def _font(self, name: str) -> tkfont.Font:
        return self._fonts[name]

    def _refresh_fonts(self) -> None:
        for name, (family, point_size, weight) in DPI_FONT_SPECS.items():
            pixel_size = font_pixel_size(point_size, self._dpi)
            managed = self._fonts.get(name)
            if managed is None:
                self._fonts[name] = tkfont.Font(
                    root=self.root,
                    family=family,
                    size=pixel_size,
                    weight=weight,
                )
            else:
                managed.configure(family=family, size=pixel_size, weight=weight)

    def _schedule_dpi_refresh(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is not self.root or self._closing:
            return
        if self._dpi_refresh_id is not None:
            self.root.after_cancel(self._dpi_refresh_id)
        self._dpi_refresh_id = self.root.after(150, self._refresh_dpi)

    def _refresh_dpi(self) -> None:
        self._dpi_refresh_id = None
        if self._closing:
            return
        current_dpi = window_dpi(self.root)
        if current_dpi != self._dpi:
            self._apply_dpi(current_dpi)

    def _poll_dpi(self) -> None:
        if self._closing:
            return
        current_dpi = window_dpi(self.root)
        if current_dpi != self._dpi:
            self._apply_dpi(current_dpi)
        self.root.after(400, self._poll_dpi)

    def _apply_dpi(self, current_dpi: int) -> None:
        self._dpi = current_dpi
        self._ui_scale = scale_for_dpi(current_dpi)
        try:
            self.root.tk.call("tk", "scaling", tk_scaling_for_dpi(current_dpi))
        except tk.TclError:
            pass
        self._configure_styles()
        work_left, work_top, work_right, work_bottom = window_work_area(self.root)
        width, height = fitted_window_size(
            current_dpi,
            max(1, work_right - work_left),
            max(1, work_bottom - work_top),
            base_width=1000,
            base_height=640,
        )
        self.root.minsize(
            min(self._px(640), width),
            min(self._px(420), height),
        )
        self._refresh_dpi_metrics()
        self._schedule_window_fit()

    def _refresh_dpi_metrics(self) -> None:
        if hasattr(self, "shell"):
            self.shell.configure(padding=self._px(12))
        if hasattr(self, "page"):
            self.page.configure(padding=0)
        for card in getattr(self, "_settings_cards", {}).values():
            card.configure(padding=self._px(12))
        if hasattr(self, "page_canvas"):
            self._responsive_width = None
            self._capability_columns = 0
            self._apply_responsive_width(self.page_canvas.winfo_width())
            self._schedule_page_scrollbar_update()
        if hasattr(self, "extension_sidebar"):
            self.extension_sidebar.configure(padding=self._px(12))
            self._apply_extension_wrap(self.extension_canvas.winfo_width())
        if hasattr(self, "_overview_card"):
            self._resize_overview()
        if hasattr(self, "_page_buttons"):
            for button in self._page_buttons.values():
                button.configure(pady=self._px(6), padx=self._px(6))
        if hasattr(self, "workspace_tree"):
            self.workspace_tree.column("workspace_id", width=self._px(115))
        if hasattr(self, "status_dot"):
            dot_size = self._px(18)
            inset = self._px(2)
            self.status_dot.configure(width=dot_size, height=dot_size)
            self.status_dot.coords(self.status_dot_id, inset, inset, dot_size - inset, dot_size - inset)
            self.status_dot.grid_configure(padx=(0, self._px(9)), pady=(self._px(2), 0))
        if hasattr(self, "log"):
            self.log.configure(padx=self._px(10), pady=self._px(9))
        if hasattr(self, "start_button"):
            self.start_button.configure(padx=self._px(24), pady=self._px(9))
        for entry in getattr(self, "_dpi_entries", []):
            try:
                entry.configure(
                    font=self._font("body"),
                    highlightthickness=self._px(1),
                    insertwidth=self._px(1),
                )
                entry.grid_configure(ipadx=self._px(6), ipady=self._px(5))
            except tk.TclError:
                pass
        for guide_text in getattr(self, "_guide_text_widgets", []):
            try:
                guide_text.tag_configure("title", spacing3=self._px(12))
                guide_text.tag_configure("step", spacing3=self._px(9))
                guide_text.tag_configure(
                    "warning",
                    lmargin1=self._px(10),
                    lmargin2=self._px(10),
                    rmargin=self._px(10),
                    spacing1=self._px(4),
                    spacing3=self._px(8),
                )
            except tk.TclError:
                pass

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista" if os.name == "nt" else "clam")
        except tk.TclError:
            pass
        self._refresh_fonts()
        style.configure("Page.TFrame", background="#f4f6fa")
        style.configure("Card.TFrame", background="#ffffff", relief="flat")
        style.configure("Title.TLabel", background="#f4f6fa", foreground="#172033", font=self._font("title"))
        style.configure("Subtitle.TLabel", background="#f4f6fa", foreground="#62708a", font=self._font("subtitle"))
        style.configure("CardTitle.TLabel", background="#ffffff", foreground="#172033", font=self._font("card_title"))
        style.configure("Body.TLabel", background="#ffffff", foreground="#4d5a72", font=self._font("body"))
        style.configure("Field.TLabel", background="#ffffff", foreground="#364157", font=self._font("field"))
        style.configure("Status.TLabel", background="#ffffff", foreground="#172033", font=self._font("status"))
        style.configure("Muted.TLabel", background="#ffffff", foreground="#7a869c", font=self._font("muted"))
        style.configure("ServiceOnline.TLabel", background="#ffffff", foreground="#16803c", font=self._font("service"))
        style.configure("ServiceOffline.TLabel", background="#ffffff", foreground="#c62828", font=self._font("service"))
        style.configure("ServicePending.TLabel", background="#ffffff", foreground="#7a869c", font=self._font("service"))
        style.configure("Guide.TFrame", background="#ffffff")
        style.configure("GuideTitle.TLabel", background="#ffffff", foreground="#172033", font=self._font("guide_title"))
        style.configure("GuideStep.TLabel", background="#ffffff", foreground="#364157", font=self._font("guide_step"))
        style.configure("GuideWarn.TLabel", background="#fff1f2", foreground="#b42318", font=self._font("guide_warning"))
        style.configure("TNotebook", background="#ffffff", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(self._px(12), self._px(8)), font=self._font("tab"))
        style.configure("TEntry", padding=self._px(6), font=self._font("body"))
        style.configure("TButton", padding=(self._px(9), self._px(5)), font=self._font("button"))
        style.configure("Compact.TButton", padding=(self._px(6), self._px(2)), font=self._font("compact_button"))
        style.configure("TRadiobutton", background="#ffffff", font=self._font("body"))
        style.configure("TCheckbutton", background="#ffffff", font=self._font("body"))
        style.configure("Workspace.Treeview", font=self._font("tree"), rowheight=self._px(25))
        style.configure("Workspace.Treeview.Heading", font=self._font("tree_heading"))

    def _build_ui(self) -> None:
        # The outer shell owns the viewport. Only the selected content page
        # can scroll; status, navigation and the main actions stay visible.
        shell = self.shell = ttk.Frame(self.root, style="Page.TFrame", padding=self._px(12))
        shell.pack(fill="both", expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(3, weight=1)

        header = ttk.Frame(shell, style="Page.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, self._px(8)))
        header.columnconfigure(0, weight=1)
        title = ttk.Frame(header, style="Page.TFrame")
        title.grid(row=0, column=0, sticky="w")
        ttk.Label(title, text="FolderBridge MCP", style="Title.TLabel").pack(side="left")
        ttk.Label(title, text=f"  v{__version__}", style="Subtitle.TLabel").pack(side="left", anchor="s", pady=(0, 3))
        self.language_button = ttk.Button(header, text="中文 / EN", command=self._toggle_language)
        self.language_button.grid(row=0, column=1, sticky="e")
        self.update_button = ttk.Button(header, text="检查更新", command=lambda: self._check_for_updates(automatic=False))
        self.update_button.grid(row=0, column=2, sticky="e", padx=(6, 0))
        self.guide_button = ttk.Button(header, text="连接向导", command=self._open_web_setup)
        self.guide_button.grid(row=0, column=3, sticky="e", padx=(6, 0))

        self._build_overview(shell).grid(row=1, column=0, sticky="ew", pady=(0, self._px(8)))

        nav = ttk.Frame(shell, style="Page.TFrame")
        nav.grid(row=2, column=0, sticky="ew", pady=(0, self._px(8)))
        self._page_buttons = {}
        for column, (key, title_text) in enumerate((
            ("local", "工作区与权限"), ("tunnel", "连接设置"),
            ("log", "运行日志"), ("extensions", "扩展与 Skills"),
        )):
            nav.columnconfigure(column, weight=1, uniform="page-tab")
            button = tk.Button(nav, text=title_text, command=lambda page=key: self._show_main_page(page),
                               font=self._font("tab"), relief="flat", borderwidth=0,
                               highlightthickness=1, highlightbackground="#dce3ed", highlightcolor="#2563eb",
                               padx=self._px(6), pady=self._px(6), cursor="hand2")
            button.grid(row=0, column=column, sticky="ew", padx=(0, 3 if column < 3 else 0))
            self._page_buttons[key] = button

        content = ttk.Frame(shell, style="Page.TFrame")
        content.grid(row=3, column=0, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self._settings_view = main = ttk.Frame(content, style="Page.TFrame")
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)
        self.page_canvas = tk.Canvas(main, bg="#f4f6fa", highlightthickness=0, borderwidth=0)
        self.page_scrollbar = ttk.Scrollbar(main, orient="vertical", command=self.page_canvas.yview)
        self.page_canvas.configure(yscrollcommand=self.page_scrollbar.set)
        self.page_canvas.grid(row=0, column=0, sticky="nsew")
        self.page_scrollbar.grid(row=0, column=1, sticky="ns")

        self.page = ttk.Frame(self.page_canvas, style="Page.TFrame", padding=0)
        self._page_window_id = self.page_canvas.create_window((0, 0), window=self.page, anchor="nw")
        self.page.bind("<Configure>", self._on_page_content_configure, add="+")
        self.page_canvas.bind("<Configure>", self._resize_page_canvas, add="+")
        self.page.columnconfigure(0, weight=1)
        self._settings_cards = {
            "local": self._build_local_settings(self.page),
            "tunnel": self._build_tunnel_settings(self.page),
        }
        for card in self._settings_cards.values():
            card.grid(row=0, column=0, sticky="ew")
            card.grid_remove()

        self._log_card = self._build_log(content)
        self._log_card.grid(row=0, column=0, sticky="nsew")
        self._log_card.grid_remove()
        self.extension_sidebar = self._build_extension_sidebar(content)
        self.extension_sidebar.grid(row=0, column=0, sticky="nsew")
        self.extension_sidebar.grid_remove()

        self._build_actions(shell).grid(row=4, column=0, sticky="ew", pady=(self._px(8), 0))
        # Returning users usually need to enter their ephemeral Runtime key.
        self._show_main_page("tunnel" if self.workspace_paths else "local")

    def _show_main_page(self, key: str) -> None:
        if key == self._active_page or key not in self._page_buttons:
            return
        previous = self._active_page
        self._active_page = key
        self._sidebar_visible = key == "extensions"
        self._settings_view.grid_remove()
        self._log_card.grid_remove()
        self.extension_sidebar.grid_remove()
        for card in self._settings_cards.values():
            card.grid_remove()
        if key in self._settings_cards:
            self._last_settings_page = key
            self._settings_view.grid()
            self._settings_cards[key].grid()
            self.page_canvas.yview_moveto(0.0)
            self._schedule_page_scrollbar_update()
        elif key == "log":
            self._log_card.grid()
        else:
            self.extension_sidebar.grid()
            self._refresh_extension_sidebar()
            self._request_sidebar_catalog()
            self._refresh_managed_service_statuses_async()
        for name, button in self._page_buttons.items():
            active = name == key
            button.configure(bg="#dce8fc" if active else "#ffffff",
                             fg="#17459b" if active else "#4d5a72",
                             activebackground="#dce8fc", activeforeground="#17459b")
        # No root.geometry or disk scans here. Changing pages does not resize
        # the outer window or discard values in the hidden forms.

    def _wrap_label(self, label: ttk.Label, reserve: int = 36) -> ttk.Label:
        self._responsive_labels.append((label, reserve))
        return label

    def _apply_responsive_width(self, width: int) -> None:
        if width <= 1 or width == self._responsive_width:
            return
        self._responsive_width = width
        for label, reserve in self._responsive_labels:
            label.configure(wraplength=max(self._px(120), width - self._px(reserve)))
        if not hasattr(self, "capability_checks"):
            return
        columns = 3 if width >= self._px(700) else 2
        if self._capability_columns != columns:
            self._capability_columns = columns
            for index, check in enumerate(self.capability_checks):
                check.grid(row=index // columns, column=index % columns,
                           sticky="w", padx=(0, self._px(12)), pady=(0, 2))

    def _on_page_content_configure(self, _event: tk.Event[tk.Misc]) -> None:
        if not hasattr(self, "page_canvas"):
            return
        self._schedule_page_scrollbar_update()

    def _resize_page_canvas(self, event: tk.Event[tk.Misc]) -> None:
        if not hasattr(self, "_page_window_id"):
            return
        width = max(1, event.width)
        if width != getattr(self, "_page_canvas_width", None):
            self.page_canvas.itemconfigure(self._page_window_id, width=width)
            self._page_canvas_width = width
        self._apply_responsive_width(width)
        self._schedule_page_scrollbar_update()

    def _schedule_window_fit(self) -> None:
        if self._closing or self._window_fit_id is not None:
            return
        # Let normal Tk geometry propagation settle without re-entering its
        # event loop from a layout callback. Start the delay from idle, so a
        # slow constructor cannot expire it before the first geometry pass.
        def defer_fit() -> None:
            if self._closing:
                self._window_fit_id = None
                return
            self._window_fit_id = self.root.after(16, self._fit_window_to_content)

        self._window_fit_id = self.root.after_idle(defer_fit)

    def _schedule_page_scrollbar_update(self) -> None:
        if self._closing or self._page_scrollbar_update_id is not None:
            return
        self._page_scrollbar_update_id = self.root.after_idle(self._update_page_scrollbar)

    @staticmethod
    def _is_descendant_of(widget: tk.Misc, ancestor: tk.Misc) -> bool:
        current: tk.Misc | None = widget
        while current is not None:
            if current is ancestor:
                return True
            current = current.master
        return False

    def _has_independent_wheel_scroll(self, widget: tk.Misc) -> bool:
        current: tk.Misc | None = widget
        native_scrollers = (tk.Text, tk.Listbox, tk.Spinbox, ttk.Treeview, ttk.Combobox, ttk.Scrollbar)
        while current is not None and current is not self.page_canvas:
            if isinstance(current, native_scrollers):
                return True
            if isinstance(current, tk.Canvas):
                try:
                    if str(current.cget("yscrollcommand")):
                        return True
                except tk.TclError:
                    return True
            current = current.master
        return False

    @staticmethod
    def _mousewheel_units(event: tk.Event[tk.Misc]) -> int:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta > 0:
            return -3
        if delta < 0:
            return 3
        button = getattr(event, "num", None)
        if button == 4:
            return -3
        if button == 5:
            return 3
        return 0

    def _on_mousewheel(self, event: tk.Event[tk.Misc]) -> str | None:
        if self._closing:
            return None
        units = self._mousewheel_units(event)
        if units == 0 or not isinstance(event.widget, tk.Misc):
            return None
        widget = event.widget
        if hasattr(self, "extension_canvas") and self._is_descendant_of(widget, self.extension_canvas):
            self.extension_canvas.yview_scroll(units, "units")
            return "break"
        if not hasattr(self, "page_canvas") or not self._is_descendant_of(widget, self.page_canvas):
            return None
        if self._has_independent_wheel_scroll(widget):
            return None
        self.page_canvas.yview_scroll(units, "units")
        return "break"

    def _update_page_scrollbar(self) -> None:
        self._page_scrollbar_update_id = None
        if self._closing or not hasattr(self, "page_scrollbar") or not hasattr(self, "page"):
            return
        try:
            region = self.page_canvas.bbox("all")
            if region is not None and region != getattr(self, "_page_scrollregion", None):
                self.page_canvas.configure(scrollregion=region)
                self._page_scrollregion = region
            content_height = self.page.winfo_reqheight()
            viewport_height = self.page_canvas.winfo_height()
            needed = content_height > viewport_height + self._px(2)
            visible = bool(self.page_scrollbar.winfo_manager())
            if needed != visible:
                if needed:
                    self.page_scrollbar.grid()
                else:
                    self.page_scrollbar.grid_remove()
            if not needed and self.page_canvas.yview()[0] != 0.0:
                self.page_canvas.yview_moveto(0.0)
        except tk.TclError:
            return

    def _fit_window_to_content(self) -> None:
        """Clamp the existing viewport to the monitor, never grow it for content."""
        self._window_fit_id = None
        if self._closing or not hasattr(self, "page"):
            return
        try:
            if self.root.state() == "zoomed":
                return
            left, top, right, bottom = window_work_area(self.root)
            max_width = max(1, round((right - left) * 0.96))
            max_height = max(1, round((bottom - top) * 0.92))
            current_x, current_y = self.root.winfo_x(), self.root.winfo_y()
            current_width, current_height = self.root.winfo_width(), self.root.winfo_height()
            if current_width <= 1 or current_height <= 1:
                return
            width, height = min(current_width, max_width), min(current_height, max_height)
            x = min(max(current_x, left), max(left, right - width))
            y = min(max(current_y, top), max(top, bottom - height))
            minimum = (min(self._px(640), width), min(self._px(420), height))
            if self.root.minsize() != minimum:
                self.root.minsize(*minimum)
            if (current_width, current_height, current_x, current_y) != (width, height, x, y):
                self.root.geometry(f"{width}x{height}{x:+d}{y:+d}")
            self._schedule_page_scrollbar_update()
        except tk.TclError:
            return

    def _build_extension_sidebar(self, parent: ttk.Frame) -> ttk.Frame:
        frame = ttk.Frame(
            parent,
            style="Card.TFrame",
            padding=self._px(12),
        )
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)

        header = ttk.Frame(frame, style="Card.TFrame")
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Extensions & Skills", style="CardTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(header, text="重新扫描", command=self._rescan_extensions).grid(row=0, column=1, padx=(6, 0))

        extension_tools = ttk.Frame(frame, style="Card.TFrame")
        extension_tools.grid(row=1, column=0, sticky="ew", pady=(self._px(5), 0))
        self.extension_install_button = ttk.Button(
            extension_tools,
            text="安装/更新插件 ZIP…",
            command=self._install_extension_zip,
        )
        self.extension_install_button.pack(side="left")
        ttk.Button(extension_tools, text="插件目录", command=self._open_extension_folder).pack(side="left", padx=(6, 0))
        ttk.Button(extension_tools, text="Skill 目录", command=self._open_skill_folder).pack(side="left", padx=(6, 0))

        self.extension_sidebar_hint = ttk.Label(
            frame,
            text="插件和 Skill Packs 分开授权，支持热加载。文件变更后需重新批准。",
            style="Muted.TLabel",
            wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
        )
        self.extension_sidebar_hint.grid(row=2, column=0, sticky="w", pady=(self._px(5), self._px(9)))

        container = ttk.Frame(frame, style="Card.TFrame")
        container.grid(row=3, column=0, sticky="nsew")
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)
        canvas = tk.Canvas(
            container,
            bg="#ffffff",
            highlightthickness=0,
            width=self._px(EXTENSION_SIDEBAR_CONTENT_WIDTH),
        )
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        inner = ttk.Frame(canvas, style="Card.TFrame")
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        self.extension_canvas = canvas
        self._extension_window_id = window_id
        self.extension_list_frame = inner
        canvas.bind("<Configure>", self._resize_extension_canvas, add="+")
        return frame

    def _resize_extension_canvas(self, event: tk.Event[tk.Misc]) -> None:
        width = max(1, event.width)
        if width != self._extension_canvas_width:
            self._extension_canvas_width = width
            self.extension_canvas.itemconfigure(self._extension_window_id, width=width)
            self._apply_extension_wrap(width)

    def _apply_extension_wrap(self, width: int) -> None:
        if width <= 1:
            return
        wrap = max(self._px(180), width - self._px(64))
        self.extension_sidebar_hint.configure(wraplength=wrap)
        for label in self._extension_wrapped_labels:
            try:
                label.configure(wraplength=wrap)
            except tk.TclError:
                pass

    def _initialize_sidebar_catalog(self) -> None:
        self._sidebar_snapshot: dict[str, object] | None = None
        self._sidebar_needs_render = True
        self._sidebar_loading_shown = False
        self._managed_service_widgets: dict[str, dict[str, object]] = {}
        self._managed_service_startup_attempted: set[str] = set()
        self._managed_service_startup_pending: bool | None = None
        self._sidebar_catalog = SidebarCatalog(self._scan_sidebar_catalog)

    def _scan_sidebar_catalog(self) -> dict[str, object]:
        # This method runs only in the catalogue worker, never in Tk callbacks.
        extensions = self.extension_registry.describe(include_action_schemas=False)
        skills = self.skill_engine.describe(include_untrusted=True)
        service_metadata: dict[str, dict[str, object]] = {}
        for item in extensions.get("extensions", []):
            extension_id = str(item.get("id", ""))
            controller = self.managed_services.controller(extension_id)
            if controller is not None:
                service_metadata[extension_id] = {
                    "config": controller.config(),
                    "ui_spec": controller.ui_spec() if hasattr(controller, "ui_spec") else {},
                }
        return {"extensions": extensions, "skills": skills, "services": service_metadata}

    def _request_sidebar_catalog(self, *, invalidate: bool = False) -> None:
        if self._closing or self._shutdown_in_progress:
            return
        self._sidebar_catalog.request(invalidate=invalidate)

    def _consume_sidebar_catalog(self) -> None:
        result = self._sidebar_catalog.take_ready()
        if result is None or self._closing:
            return
        if result.error:
            self._log(f"Extensions / Skills 后台扫描失败：{result.error}")
            return
        if result.snapshot != self._sidebar_snapshot:
            self._sidebar_snapshot = result.snapshot
            self._sidebar_needs_render = True
        self._refresh_extension_sidebar()
        pending = self._managed_service_startup_pending
        if pending is not None:
            self._managed_service_startup_pending = None
            self._initialize_managed_services(final_pass=pending)
        if self._sidebar_visible:
            self._refresh_managed_service_statuses_async()

    def _poll_sidebar_catalog(self) -> None:
        if self._closing:
            return
        if self._sidebar_visible:
            self._request_sidebar_catalog()
        self.root.after(SIDEBAR_CATALOG_POLL_MS, self._poll_sidebar_catalog)

    def _rescan_extensions(self) -> None:
        self._request_sidebar_catalog(invalidate=True)

    def _toggle_extension_sidebar(self) -> None:
        # Kept for the existing managed-service first-run route.
        self._show_main_page(self._last_settings_page if self._sidebar_visible else "extensions")

    def _refresh_extension_sidebar(self) -> None:
        if not hasattr(self, "extension_list_frame") or not self._sidebar_visible:
            return
        if self._sidebar_snapshot is None:
            if not self._sidebar_loading_shown:
                ttk.Label(
                    self.extension_list_frame, text=self._t("正在后台扫描 Extensions 与 Skill Packs…"),
                    style="Muted.TLabel", wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                ).pack(fill="x", pady=(3, 6))
                self._sidebar_loading_shown = True
            return
        if not self._sidebar_needs_render:
            for extension_id in tuple(self.managed_service_status_labels):
                self._update_managed_service_status_label(extension_id)
            return
        for child in self.extension_list_frame.winfo_children():
            child.destroy()
        self.extension_vars = {}
        self.skill_vars = {}
        self.managed_service_auto_vars = {}
        self.managed_service_parallel_vars = {}
        self.managed_service_status_labels = {}
        self._managed_service_widgets = {}
        self._extension_wrapped_labels = []
        description = self._sidebar_snapshot["extensions"]
        extensions = description.get("extensions", [])
        render_items: list[dict[str, object]] = []
        for section_index, (section_title, section_hint, section_items) in enumerate(extension_sidebar_sections(extensions)):
            render_items.append(
                {
                    "_folderbridge_section": True,
                    "_section_index": section_index,
                    "_section_title": section_title,
                    "_section_hint": section_hint,
                    "_section_empty": not section_items,
                }
            )
            render_items.extend(section_items)
        for item in render_items:
            if item.get("_folderbridge_section"):
                if item.get("_section_index"):
                    ttk.Separator(self.extension_list_frame, orient="horizontal").pack(fill="x", pady=(7, 7))
                ttk.Label(
                    self.extension_list_frame,
                    text=str(item["_section_title"]),
                    style="CardTitle.TLabel",
                ).pack(anchor="w", pady=(0, 2))
                section_hint_label = ttk.Label(
                    self.extension_list_frame,
                    text=str(item["_section_hint"]),
                    style="Muted.TLabel",
                    wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                )
                section_hint_label.pack(fill="x", pady=(0, 5))
                self._extension_wrapped_labels.append(section_hint_label)
                if item.get("_section_empty"):
                    empty_text = (
                        "当前无内置插件。"
                        if item.get("_section_index") == 0
                        else "当前未安装外源插件。复制到插件目录后点“重新扫描”即可热加载。"
                    )
                    empty_label = ttk.Label(
                        self.extension_list_frame,
                        text=empty_text,
                        style="Body.TLabel",
                        wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                    )
                    empty_label.pack(fill="x", pady=(1, 5))
                    self._extension_wrapped_labels.append(empty_label)
                continue
            extension_id = str(item["id"])
            card = ttk.Frame(self.extension_list_frame, style="Card.TFrame", padding=(0, 4, 0, 8))
            card.pack(fill="x")
            var = tk.BooleanVar(value=bool(item.get("enabled")))
            self.extension_vars[extension_id] = var
            check = ttk.Checkbutton(
                card,
                text=f"{item['name']}  {item['version']}",
                variable=var,
                command=lambda eid=extension_id: self._toggle_extension_enabled(eid),
            )
            check.pack(anchor="w")
            source_label = ttk.Label(
                card,
                text=f"来源：{'内置' if item.get('bundled') else '外源 · 热加载'}",
                style="Muted.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            source_label.pack(anchor="w", padx=(22, 0))
            self._extension_wrapped_labels.append(source_label)
            status = extension_sidebar_status(item)
            status_label = ttk.Label(
                card,
                text=status,
                style="Muted.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            status_label.pack(anchor="w", padx=(22, 0))
            self._extension_wrapped_labels.append(status_label)
            permissions = item.get("permissions", [])
            if permissions:
                permissions_label = ttk.Label(
                    card,
                    text="权限：" + " · ".join(str(value) for value in permissions),
                    style="Muted.TLabel",
                    wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                )
                permissions_label.pack(anchor="w", padx=(22, 0), pady=(2, 0))
                self._extension_wrapped_labels.append(permissions_label)

            controller = self.managed_services.controller(extension_id)
            extension_action_buttons: ttk.Frame | None = None
            if controller is not None:
                cached = self._managed_service_states.get(extension_id)
                metadata = self._sidebar_snapshot["services"].get(extension_id, {})
                config = metadata.get("config")
                ui_spec = metadata.get("ui_spec", {})
                widgets = {"item": item, "config": config, "ui_spec": ui_spec}
                self._managed_service_widgets[extension_id] = widgets
                requires_install_root = bool(ui_spec.get("requires_install_root"))
                install_root = str(getattr(config, "install_root", "") or "")
                service_state = cached or {
                    "online": False,
                    "owned": False,
                    "external": False,
                    "install_root": install_root,
                    "auto_start": bool(getattr(config, "auto_start", False)),
                    "detail": "尚未检测",
                }
                online = bool(service_state.get("online"))
                owned = bool(service_state.get("owned"))
                external = bool(service_state.get("external"))
                busy = extension_id in self._managed_service_busy
                install_root = str(service_state.get("install_root") or install_root)
                service_text, service_style = self._managed_service_status_presentation(
                    extension_id,
                    service_state,
                    config,
                    cached=cached is not None,
                )
                service_label = ttk.Label(
                    card,
                    text=service_text,
                    style=service_style,
                    wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                )
                self.managed_service_status_labels[extension_id] = service_label
                service_label.pack(anchor="w", padx=(22, 0), pady=(4, 0))
                self._extension_wrapped_labels.append(service_label)

                if bool(ui_spec.get("select_directory")):
                    path_text = f"{ui_spec.get('service_name', '服务')}：{install_root or '未选择（首次需配置）'}"
                else:
                    installed_version = str(service_state.get("installed_version") or item.get("version") or "unknown")
                    live_version = str(service_state.get("live_version") or "offline")
                    short_hash = str(service_state.get("installed_sha256") or item.get("sha256") or "")[:12]
                    path_text = f"版本：installed {installed_version} · live {live_version} · SHA {short_hash or 'unknown'}"
                path_label = ttk.Label(
                    card,
                    text=path_text,
                    style="Muted.TLabel",
                    wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                )
                path_label.pack(anchor="w", padx=(22, 0), pady=(2, 0))
                widgets["path"] = path_label
                self._extension_wrapped_labels.append(path_label)

                detail = str(service_state.get("detail") or "")
                detail_label = ttk.Label(
                    card,
                    text=detail,
                    style="Muted.TLabel",
                    wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
                )
                widgets["detail"] = detail_label
                widgets["detail_visible"] = bool(detail)
                if detail:
                    detail_label.pack(anchor="w", padx=(22, 0), pady=(2, 0))
                self._extension_wrapped_labels.append(detail_label)

                service_controls = ttk.Frame(card, style="Card.TFrame")
                service_controls.pack(fill="x", padx=(22, 0), pady=(4, 0))
                service_options = ttk.Frame(service_controls, style="Card.TFrame")
                service_options.pack(fill="x")
                if bool(ui_spec.get("show_auto_start", True)):
                    auto_var = tk.BooleanVar(value=bool(service_state.get("auto_start", getattr(config, "auto_start", False))))
                    self.managed_service_auto_vars[extension_id] = auto_var
                    ttk.Checkbutton(
                        service_options,
                        text="自动启动",
                        variable=auto_var,
                        command=lambda eid=extension_id: self._toggle_managed_service_auto_start(eid),
                    ).pack(side="left")
                if bool(ui_spec.get("select_directory")):
                    choose_button = ttk.Button(
                        service_options,
                        text="选择目录…",
                        command=lambda eid=extension_id: self._select_managed_service_directory(eid),
                    )
                    choose_button.pack(side="left", padx=(6, 0))

                if bool(ui_spec.get("show_connection_fields")):
                    fields = (
                        ("base_url", "Base URL", "Base URL 已复制。"),
                        ("model", "Model Name", "Model Name 已复制。"),
                        ("api_key", "本次临时 API Key", "本次临时 API Key 已复制。"),
                    )
                    connection_labels = {}
                    widgets["connection_labels"] = connection_labels
                    for field_key, field_name, field_notice in fields:
                        field_value = str(service_state.get(field_key) or "")
                        row = ttk.Frame(service_controls, style="Card.TFrame")
                        row.pack(fill="x", pady=(4, 0))
                        value_label = ttk.Label(
                            row,
                            text=f"{field_name}：{field_value or '—'}",
                            style="Muted.TLabel",
                            wraplength=self._px(255),
                        )
                        value_label.pack(side="left", fill="x", expand=True)
                        ttk.Button(
                            row,
                            text="复制",
                            command=lambda eid=extension_id, key=field_key, notice=field_notice: self._copy_managed_service_field(eid, key, notice),
                        ).pack(side="right", padx=(6, 0))
                        connection_labels[field_key] = (field_name, value_label)
                        self._extension_wrapped_labels.append(value_label)

                if bool(ui_spec.get("show_parallel_control")):
                    parallel_value = int(service_state.get("max_parallel") or getattr(config, "max_parallel", 2))
                    parallel_var = tk.IntVar(value=max(1, min(4, parallel_value)))
                    self.managed_service_parallel_vars[extension_id] = parallel_var
                    parallel_row = ttk.Frame(service_controls, style="Card.TFrame")
                    parallel_row.pack(fill="x", pady=(6, 0))
                    parallel_label = ttk.Label(
                        parallel_row,
                        text=f"并发：{int(service_state.get('active_requests') or 0)} / {parallel_value} active",
                        style="Muted.TLabel",
                    )
                    parallel_label.pack(anchor="w")
                    widgets["parallel_label"] = parallel_label
                    widgets["parallel_value"] = parallel_value
                    slider = tk.Scale(
                        parallel_row,
                        from_=1,
                        to=4,
                        resolution=1,
                        orient="horizontal",
                        showvalue=True,
                        variable=parallel_var,
                        highlightthickness=0,
                        bd=0,
                        length=self._px(250),
                    )
                    slider.pack(fill="x")
                    slider.bind(
                        "<ButtonRelease-1>",
                        lambda _event, eid=extension_id: self._set_managed_service_parallel_from_ui(eid),
                        add="+",
                    )
                    slider.bind(
                        "<KeyRelease>",
                        lambda _event, eid=extension_id: self._set_managed_service_parallel_from_ui(eid),
                        add="+",
                    )

                service_primary_actions = ttk.Frame(service_controls, style="Card.TFrame")
                service_primary_actions.pack(anchor="e", pady=(4, 0))
                start_button = ttk.Button(
                    service_primary_actions,
                    text="启动",
                    command=lambda eid=extension_id: self._start_managed_service(eid),
                )
                start_button.pack(side="left")
                widgets["start"] = start_button
                restart_button: ttk.Button | None = None
                if bool(ui_spec.get("supports_restart")):
                    restart_button = ttk.Button(
                        service_primary_actions,
                        text="重启",
                        command=lambda eid=extension_id: self._restart_managed_service(eid),
                    )
                    restart_button.pack(side="left", padx=(6, 0))
                    widgets["restart"] = restart_button
                stop_button = ttk.Button(
                    service_primary_actions,
                    text="停止",
                    command=lambda eid=extension_id: self._stop_managed_service(eid),
                )
                stop_button.pack(side="left", padx=(6, 0))
                widgets["stop"] = stop_button
                service_bridge_actions = ttk.Frame(service_controls, style="Card.TFrame")
                service_bridge_actions.pack(anchor="e", pady=(4, 0))
                if bool(ui_spec.get("supports_open_status")):
                    open_status_button = ttk.Button(
                        service_bridge_actions,
                        text="打开状态页",
                        command=lambda eid=extension_id: self._open_managed_service_status(eid),
                    )
                    open_status_button.pack(side="left")
                    widgets["open_status"] = open_status_button
                    if busy or not online or not bool(service_state.get("version_match")):
                        open_status_button.configure(state="disabled")
                if bool(ui_spec.get("supports_open_login")):
                    open_login_button = ttk.Button(
                        service_bridge_actions,
                        text="登录 / 验证页",
                        command=lambda eid=extension_id: self._open_managed_service_login(eid),
                    )
                    open_login_button.pack(side="left", padx=(6, 0))
                    widgets["open_login"] = open_login_button
                    if busy or not online or not bool(service_state.get("api_key")):
                        open_login_button.configure(state="disabled")
                if bool(ui_spec.get("supports_probe")):
                    probe_button = ttk.Button(
                        service_bridge_actions,
                        text="验证调用",
                        command=lambda eid=extension_id: self._probe_managed_service(eid),
                    )
                    probe_button.pack(side="left", padx=(6, 0))
                    widgets["probe"] = probe_button
                    if (
                        busy
                        or not bool(service_state.get("ready"))
                        or not bool(service_state.get("version_match"))
                        or not bool(service_state.get("api_key"))
                    ):
                        probe_button.configure(state="disabled")

                service_secondary_actions = ttk.Frame(service_controls, style="Card.TFrame")
                service_secondary_actions.pack(anchor="e", pady=(4, 0))
                extension_action_buttons = service_secondary_actions
                missing_required_root = requires_install_root and not install_root
                if busy or online or owned or missing_required_root or not item.get("loaded"):
                    start_button.configure(state="disabled")
                if restart_button is not None and (busy or external or not item.get("loaded")):
                    restart_button.configure(state="disabled")
                if busy or not owned:
                    stop_button.configure(state="disabled")

            if extension_action_buttons is None:
                extension_action_buttons = ttk.Frame(card, style="Card.TFrame")
                extension_action_buttons.pack(anchor="e", pady=(3, 0))
            ttk.Button(
                extension_action_buttons,
                text="详情",
                command=lambda eid=extension_id: self._show_extension_details(eid),
            ).pack(side="left", padx=(6, 0) if controller is not None else 0)
            if item.get("trusted") or item.get("approval_stale"):
                ttk.Button(
                    extension_action_buttons,
                    text="撤销批准",
                    command=lambda eid=extension_id: self._revoke_extension(eid),
                ).pack(side="left", padx=(6, 0))
            ttk.Separator(self.extension_list_frame, orient="horizontal").pack(fill="x", pady=(0, 5))
        for error in description.get("errors", []):
            error_label = ttk.Label(
                self.extension_list_frame,
                text=f"加载失败：{error.get('path', '')}\n{error.get('error', '')}",
                style="GuideWarn.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            error_label.pack(fill="x", pady=(3, 6))
            self._extension_wrapped_labels.append(error_label)
        self._render_skill_pack_section()
        self._localize_widget_tree(self.extension_list_frame)
        self._sidebar_needs_render = False
        self._sidebar_loading_shown = False
        self._apply_extension_wrap(self.extension_canvas.winfo_width())
        self.root.after_idle(lambda: self.extension_canvas.configure(scrollregion=self.extension_canvas.bbox("all")))

    def _render_skill_pack_section(self) -> None:
        ttk.Separator(self.extension_list_frame, orient="horizontal").pack(fill="x", pady=(8, 8))
        ttk.Label(self.extension_list_frame, text="Skill Packs", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 4))
        skill_hint = ttk.Label(
            self.extension_list_frame,
            text="Skill 是按需加载的方法文本，不执行本地代码；外部 Pack 需核对精确 hash 后批准。",
            style="Muted.TLabel",
            wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
        )
        skill_hint.pack(fill="x", pady=(0, 6))
        self._extension_wrapped_labels.append(skill_hint)
        description = self._sidebar_snapshot["skills"]
        packs = description.get("packs", [])
        if not packs:
            empty = ttk.Label(
                self.extension_list_frame,
                text="未发现 Skill Pack。可把符合格式的 Pack 放入 Skill 目录后重新扫描。",
                style="Body.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            empty.pack(fill="x", pady=(2, 8))
            self._extension_wrapped_labels.append(empty)
        for item in packs:
            pack_id = str(item["id"])
            card = ttk.Frame(self.extension_list_frame, style="Card.TFrame", padding=(0, 4, 0, 8))
            card.pack(fill="x")
            var = tk.BooleanVar(value=bool(item.get("enabled")))
            self.skill_vars[pack_id] = var
            ttk.Checkbutton(
                card,
                text=f"{item['name']}  {item['version']}",
                variable=var,
                command=lambda pid=pack_id, current=item: self._toggle_skill_enabled(pid, current),
            ).pack(anchor="w")
            if item.get("approval_stale"):
                status = "⚠ 内容已变化 · 需重新核对 hash"
            elif item.get("bundled") and item.get("enabled"):
                status = "✓ 内置 · 已启用"
            elif item.get("bundled"):
                status = "内置 · 已停用"
            elif item.get("trusted") and item.get("enabled"):
                status = "✓ 已批准 · 已启用"
            elif item.get("trusted"):
                status = "已批准 · 已停用"
            else:
                status = "未批准"
            status_label = ttk.Label(
                card,
                text=status,
                style="Muted.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            status_label.pack(anchor="w", padx=(22, 0))
            self._extension_wrapped_labels.append(status_label)
            meta_label = ttk.Label(
                card,
                text=f"{item.get('skill_count', 0)} Skills · SHA-256 {str(item['sha256'])[:12]}…",
                style="Muted.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            meta_label.pack(anchor="w", padx=(22, 0), pady=(2, 0))
            self._extension_wrapped_labels.append(meta_label)
            buttons = ttk.Frame(card, style="Card.TFrame")
            buttons.pack(anchor="e", pady=(3, 0))
            ttk.Button(
                buttons,
                text="详情",
                command=lambda current=item: self._show_skill_pack_details(current),
            ).pack(side="left")
            if not item.get("bundled") and (item.get("trusted") or item.get("approval_stale")):
                ttk.Button(
                    buttons,
                    text="撤销批准",
                    command=lambda pid=pack_id: self._revoke_skill_pack(pid),
                ).pack(side="left", padx=(6, 0))
        for error in description.get("errors", []):
            error_label = ttk.Label(
                self.extension_list_frame,
                text=f"Skill Pack 加载失败：{error.get('path', '')}\n{error.get('error', '')}",
                style="GuideWarn.TLabel",
                wraplength=self._px(EXTENSION_SIDEBAR_WRAP_WIDTH),
            )
            error_label.pack(fill="x", pady=(3, 6))
            self._extension_wrapped_labels.append(error_label)

    def _toggle_skill_enabled(self, pack_id: str, item: dict[str, object]) -> None:
        var = self.skill_vars.get(pack_id)
        if var is None:
            return
        try:
            if var.get():
                if not bool(item.get("trusted")):
                    source = item.get("source") if isinstance(item.get("source"), dict) else {}
                    source = source if isinstance(source, dict) else {}
                    source_lines = [
                        value
                        for value in (
                            str(source.get("repository") or ""),
                            str(source.get("ref") or ""),
                            str(source.get("license") or ""),
                        )
                        if value
                    ]
                    source_summary = " · ".join(source_lines) or "未声明"
                    skills = item.get("skills", [])
                    skill_names = "\n".join(
                        f"• {entry.get('name', entry.get('id', ''))}"
                        for entry in skills
                        if isinstance(entry, dict)
                    ) or "• 未声明 Skill"
                    warning = (
                        f"批准并启用 Skill Pack：{item.get('name', pack_id)} {item.get('version', '')}\n\n"
                        f"SHA-256：{item['sha256']}\n"
                        f"来源：{source_summary}\n\n包含：\n{skill_names}\n\n"
                        "Skill 文本不会执行本地代码，但会影响模型的方法选择和行为。\n"
                        "任何 Pack 文件发生变化后，本批准会自动失效。"
                    )
                    if not self._ask_yesno("批准 FolderBridge Skill Pack", warning):
                        var.set(False)
                        return
                    self.skill_engine.approve_pack(pack_id, item["sha256"])
                self.skill_engine.set_enabled(pack_id, True)
                self._log(f"Skill Pack 已启用：{item.get('name', pack_id)}")
            else:
                self.skill_engine.set_enabled(pack_id, False)
                self._log(f"Skill Pack 已停用：{item.get('name', pack_id)}")
        except (ToolError, OSError, ValueError) as exc:
            var.set(bool(item.get("enabled")))
            self._show_error(f"无法更新 Skill Pack：{exc}")
        finally:
            self._request_sidebar_catalog(invalidate=True)

    def _revoke_skill_pack(self, pack_id: str) -> None:
        if not self._ask_yesno(
            "撤销 Skill Pack 批准",
            "撤销该外部 Skill Pack 的本机批准记录并立即停用？之后再次启用时需要重新核对精确 hash。",
        ):
            return
        try:
            self.skill_engine.revoke_pack(pack_id)
            self._log(f"已撤销 Skill Pack 批准：{pack_id}")
        except (ToolError, OSError, ValueError) as exc:
            self._show_error(f"无法撤销 Skill Pack 批准：{exc}")
        finally:
            self._request_sidebar_catalog(invalidate=True)

    def _show_skill_pack_details(self, item: dict[str, object]) -> None:
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        source = source if isinstance(source, dict) else {}
        skills = item.get("skills", [])
        skill_lines = "\n".join(
            f"• {entry.get('name', entry.get('id', ''))}"
            for entry in skills
            if isinstance(entry, dict)
        ) or "• 无"
        source_lines = [
            value
            for value in (
                str(source.get("repository") or ""),
                str(source.get("ref") or ""),
                str(source.get("license") or ""),
            )
            if value
        ]
        self._show_info(
            "Skill Pack 详情",
            f"{item.get('name', '')} {item.get('version', '')}\n"
            f"ID: {item.get('id', '')}\n"
            f"Bundled: {item.get('bundled', False)}\n"
            f"Trusted: {item.get('trusted', False)} · Enabled: {item.get('enabled', False)}\n"
            f"SHA-256: {item.get('sha256', '')}\n"
            f"来源：{' · '.join(source_lines) or '未声明'}\n\n"
            f"Skills：\n{skill_lines}\n\n{item.get('description', '')}",
        )

    def _open_skill_folder(self) -> None:
        folder = skill_pack_root_path()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                webbrowser.open(folder.as_uri())
            self._log(f"已打开 Skill Pack 目录：{folder}")
        except OSError as exc:
            self._show_error(f"无法打开 Skill Pack 目录：{exc}")

    def _managed_service_status_presentation(
        self,
        extension_id: str,
        service_state: dict[str, object],
        config: object,
        *,
        cached: bool = True,
    ) -> tuple[str, str]:
        online = bool(service_state.get("online"))
        owned = bool(service_state.get("owned"))
        external = bool(service_state.get("external"))
        busy = extension_id in self._managed_service_busy
        install_root = str(service_state.get("install_root") or getattr(config, "install_root", "") or "")
        auto_start = bool(service_state.get("auto_start", getattr(config, "auto_start", True)))
        display_state = str(service_state.get("display_state") or "")
        if display_state:
            owner = " · FolderBridge 托管" if owned else " · 外部实例（不会被 FolderBridge 终止）" if external else ""
            if display_state == "READY":
                return f"服务：READY{owner}", "ServiceOnline.TLabel"
            if display_state == "WAITING_LOGIN":
                return f"服务：WAITING_LOGIN{owner}", "ServicePending.TLabel"
            if display_state == "STARTING":
                return "服务：STARTING · 正在启动 / 检测…", "ServicePending.TLabel"
            if display_state == "ERROR":
                return f"服务：ERROR{owner}", "ServiceOffline.TLabel"
            if display_state == "OFFLINE":
                return "服务：OFFLINE" + (" · 自动启动已关闭" if not auto_start else ""), "ServiceOffline.TLabel"
        if busy and not online:
            return "服务：正在启动 / 检测…", "ServicePending.TLabel"
        if not cached:
            return "服务：检测中…", "ServicePending.TLabel"
        if online and owned:
            return "服务：在线 · FolderBridge 托管", "ServiceOnline.TLabel"
        if online and external:
            return "服务：在线 · 外部服务（不会被 FolderBridge 终止）", "ServiceOnline.TLabel"
        if not install_root:
            return "服务：等待配置安装目录 · 自动启动尚未执行", "ServiceOffline.TLabel"
        if not auto_start:
            return "服务：离线 · 自动启动已关闭", "ServiceOffline.TLabel"
        return "服务：离线", "ServiceOffline.TLabel"

    def _update_managed_service_status_label(self, extension_id: str) -> None:
        if not self._sidebar_visible:
            return
        label = self.managed_service_status_labels.get(extension_id)
        widgets = self._managed_service_widgets.get(extension_id)
        if label is None or widgets is None:
            return
        config = widgets["config"]
        ui_spec = widgets["ui_spec"]
        item = widgets["item"]
        cached = self._managed_service_states.get(extension_id)
        state = cached or {}
        render_key = (
            self._language, cached is not None, extension_id in self._managed_service_busy,
            *(state.get(key) for key in (
                "online", "owned", "external", "install_root", "auto_start", "display_state",
                "ready", "active_requests", "max_parallel", "api_key", "installed_version",
                "live_version", "installed_sha256", "version_match", "detail", "base_url", "model",
            )),
        )
        if widgets.get("render_key") == render_key:
            return
        text, style = self._managed_service_status_presentation(extension_id, state, config, cached=cached is not None)
        try:
            self._set_widget_text(label, text)
            label.configure(style=style)
            install_root = str(state.get("install_root") or getattr(config, "install_root", "") or "")
            if ui_spec.get("select_directory"):
                path_text = f"{ui_spec.get('service_name', '服务')}：{install_root or '未选择（首次需配置）'}"
            else:
                installed = str(state.get("installed_version") or item.get("version") or "unknown")
                live = str(state.get("live_version") or "offline")
                short_hash = str(state.get("installed_sha256") or item.get("sha256") or "")[:12]
                path_text = f"版本：installed {installed} · live {live} · SHA {short_hash or 'unknown'}"
            self._set_widget_text(widgets["path"], path_text)
            detail = str(state.get("detail") or "")
            self._set_widget_text(widgets["detail"], detail)
            if bool(detail) != widgets["detail_visible"]:
                if detail:
                    widgets["detail"].pack(after=widgets["path"], anchor="w", padx=(22, 0), pady=(2, 0))
                else:
                    widgets["detail"].pack_forget()
                widgets["detail_visible"] = bool(detail)
            for key, (field_name, value_label) in widgets.get("connection_labels", {}).items():
                self._set_widget_text(value_label, f"{field_name}：{state.get(key) or '—'}")
            auto_var = self.managed_service_auto_vars.get(extension_id)
            if auto_var is not None:
                auto_var.set(bool(state.get("auto_start", getattr(config, "auto_start", False))))
            if "parallel_label" in widgets:
                parallel = int(state.get("max_parallel") or getattr(config, "max_parallel", 2))
                self._set_widget_text(widgets["parallel_label"], f"并发：{int(state.get('active_requests') or 0)} / {parallel} active")
                if parallel != widgets["parallel_value"]:
                    self.managed_service_parallel_vars[extension_id].set(max(1, min(4, parallel)))
                    widgets["parallel_value"] = parallel
            busy = extension_id in self._managed_service_busy
            online = bool(state.get("online"))
            owned = bool(state.get("owned"))
            disabled = {
                "start": busy or online or owned or (bool(ui_spec.get("requires_install_root")) and not install_root) or not item.get("loaded"),
                "restart": busy or bool(state.get("external")) or not item.get("loaded"),
                "stop": busy or not owned,
                "open_status": busy or not online or not state.get("version_match"),
                "open_login": busy or not online or not state.get("api_key"),
                "probe": busy or not state.get("ready") or not state.get("version_match") or not state.get("api_key"),
            }
            for action, inactive in disabled.items():
                button = widgets.get(action)
                if button is not None:
                    button.configure(state="disabled" if inactive else "normal")
            widgets["render_key"] = render_key
        except tk.TclError:
            self.managed_service_status_labels.pop(extension_id, None)
            self._managed_service_widgets.pop(extension_id, None)

    def _copy_managed_service_field(self, extension_id: str, key: str, notice: str) -> None:
        value = str(self._managed_service_states.get(extension_id, {}).get(key) or "")
        if value:
            self._copy_text(value, notice)

    def _toggle_extension_enabled(self, extension_id: str) -> None:
        var = self.extension_vars.get(extension_id)
        if var is None:
            return
        try:
            record = self.extension_registry.get(extension_id)
            status = self.extension_registry.trust_store.status(record)
            if var.get():
                if not status["trusted"]:
                    permissions = "\n".join(f"• {permission}" for permission in record.manifest.permissions) or "• 无额外权限声明"
                    warning = (
                        f"批准并全局加载扩展：{record.manifest.name} {record.manifest.version}\n\n"
                        f"SHA-256：{record.sha256}\n\n请求权限：\n{permissions}\n\n"
                        "插件代码会在独立子进程运行，但这不是完整 OS 沙箱。来源不可信的插件应放入 VM/容器。\n"
                        "任一插件文件或权限发生变化后，本批准会自动失效。"
                    )
                    if not self._ask_yesno("批准 FolderBridge Extension", warning):
                        var.set(False)
                        return
                    self.extension_registry.trust_store.approve(record, enabled=True)
                else:
                    self.extension_registry.trust_store.set_enabled(record, True)
                self._log(f"扩展已全局加载：{record.manifest.name}")
                self._ensure_managed_service_async(extension_id)
            else:
                if self.managed_services.controller(extension_id) is not None:
                    var.set(True)
                    self._disable_or_revoke_extension_async(extension_id, revoke=False)
                    return
                self.extension_registry.trust_store.set_enabled(record, False)
                self._log(f"扩展已停用：{record.manifest.name}（批准记录保留）")
        except (OSError, ValueError) as exc:
            var.set(False)
            self._show_error(f"无法更新扩展授权：{exc}")
        finally:
            self._request_sidebar_catalog(invalidate=True)

    def _revoke_extension(self, extension_id: str) -> None:
        try:
            record = self.extension_registry.get(extension_id)
        except (OSError, ValueError) as exc:
            self._show_error(f"无法读取扩展：{exc}")
            return
        if not self._ask_yesno(
            "撤销 Extension 批准",
            f"撤销 {record.manifest.name} 的本机批准记录并立即停用？\n\n之后再次启用时需要重新核对 hash 与权限。",
        ):
            return
        if self.managed_services.controller(extension_id) is not None:
            self._disable_or_revoke_extension_async(extension_id, revoke=True)
            return
        try:
            self.extension_registry.trust_store.revoke(extension_id)
            self._log(f"已撤销扩展批准：{record.manifest.name}")
        except OSError as exc:
            self._show_error(f"无法撤销扩展批准：{exc}")
        finally:
            self._request_sidebar_catalog(invalidate=True)

    def _show_extension_details(self, extension_id: str) -> None:
        try:
            record = self.extension_registry.get(extension_id)
            status = self.extension_registry.trust_store.status(record)
        except (OSError, ValueError) as exc:
            self._show_error(f"无法读取扩展：{exc}")
            return
        actions = "\n".join(
            f"• {action.name} · auth={action.authorization} · workspace={action.requires_workspace}"
            for action in record.manifest.actions.values()
        )
        permissions = "\n".join(f"• {value}" for value in record.manifest.permissions) or "• 无"
        self._show_info(
            "Extension 详情",
            f"{record.manifest.name} {record.manifest.version}\n"
            f"ID: {record.manifest.extension_id}\n"
            f"Bundled: {record.bundled}\n"
            f"Trusted: {status['trusted']} · Enabled: {status['enabled']}\n"
            f"SHA-256: {record.sha256}\n\n权限：\n{permissions}\n\n动作：\n{actions}\n\n"
            f"{record.manifest.description}",
        )

    def _install_extension_zip(self) -> None:
        if getattr(self, "_extension_install_busy", False) or self._closing:
            return
        selected = filedialog.askopenfilename(
            title=self._t("安装/更新外源 Extension ZIP"),
            filetypes=((self._t("Extension ZIP"), "*.zip"), (self._t("所有文件"), "*.*")),
            parent=self.root,
        )
        if not selected:
            return
        self._extension_install_busy = True
        if hasattr(self, "extension_install_button"):
            self.extension_install_button.configure(state="disabled")
        self._log("正在校验并安装/更新外源 Extension ZIP…")

        def before_replace(record: object) -> None:
            manifest = getattr(record, "manifest", None)
            extension_id = str(getattr(manifest, "extension_id", "") or "")
            controller = self.managed_services.controller(extension_id) if extension_id else None
            if controller is None:
                return
            state = controller.stop()
            if state.get("online") and not state.get("stopped"):
                self._queue_event(
                    "log",
                    f"{extension_id} 当前在线实例不是 FolderBridge 托管进程；安装文件会更新，但该外部实例不会被终止。",
                )

        def work() -> None:
            try:
                record = install_external_extension_zip(selected, before_replace=before_replace)
                trust = self.extension_registry.trust_store.status(record)
                self._queue_event(
                    "extension-install-complete",
                    (
                        record.manifest.extension_id,
                        record.manifest.name,
                        record.manifest.version,
                        record.sha256,
                        dict(trust),
                    ),
                )
            except (OSError, ValueError, ManagedServiceError) as exc:
                self._queue_event("extension-install-error", str(exc))
            except Exception as exc:
                self._queue_event("extension-install-error", f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, name="folderbridge-extension-zip-install", daemon=True).start()

    def _open_extension_folder(self) -> None:
        folder = extension_root_path()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                webbrowser.open(folder.as_uri())
            self._log(f"已打开 Extension 目录：{folder}")
        except OSError as exc:
            self._show_error(f"无法打开 Extension 目录：{exc}")

    def _loaded_extension_ids(self) -> tuple[str, ...]:
        # Display / polling membership only; service starts revalidate on disk.
        description = (self._sidebar_snapshot or {}).get("extensions", {})
        return tuple(str(item["id"]) for item in description.get("extensions", []) if item.get("loaded"))

    def _initialize_managed_services(self, *, final_pass: bool = True) -> None:
        if self._closing or self._shutdown_in_progress:
            return
        if self._sidebar_snapshot is None:
            self._managed_service_startup_pending = bool(self._managed_service_startup_pending or final_pass)
            self._request_sidebar_catalog()
            return
        description = self._sidebar_snapshot["extensions"]
        managed_items = [
            item
            for item in description.get("extensions", [])
            if self.managed_services.controller(str(item.get("id", ""))) is not None
        ]
        for item in managed_items:
            extension_id = str(item["id"])
            controller = self.managed_services.controller(extension_id)
            if controller is None:
                continue
            if not item.get("loaded"):
                if final_pass and extension_id not in self._managed_service_startup_logged:
                    self._managed_service_startup_logged.add(extension_id)
                    self._log(
                        f"托管服务自动启动未执行：{extension_id} Extension 当前未加载；"
                        "请确认已批准并启用该 Extension。"
                    )
                continue
            metadata = self._sidebar_snapshot["services"].get(extension_id, {})
            config = metadata.get("config")
            ui_spec = metadata.get("ui_spec", {})
            install_root = str(getattr(config, "install_root", "") or "")
            requires_install_root = bool(ui_spec.get("requires_install_root"))
            if extension_id not in self._managed_service_startup_logged:
                self._managed_service_startup_logged.add(extension_id)
                if requires_install_root and not install_root:
                    self._log(f"托管服务自动启动检查：{extension_id} 尚未配置安装目录。")
                elif not bool(getattr(config, "auto_start", False)):
                    self._log(f"托管服务自动启动检查：{extension_id} 自动启动已关闭。")
                else:
                    resource = f" · {install_root}" if install_root else ""
                    self._log(f"托管服务自动启动检查：{extension_id}{resource} · 正在检查/启动…")
            self._managed_service_startup_attempted.add(extension_id)
            self._ensure_managed_service_async(extension_id)

    def _refresh_managed_service_statuses_async(self) -> None:
        if self._closing:
            return
        for extension_id in self._loaded_extension_ids():
            if self.managed_services.controller(extension_id) is not None:
                self._run_managed_service_action(extension_id, "status")

    def _poll_managed_service_statuses(self) -> None:
        if self._closing:
            return
        if self._sidebar_visible:
            self._refresh_managed_service_statuses_async()
        self.root.after(MANAGED_SERVICE_STATUS_POLL_MS, self._poll_managed_service_statuses)

    def _ensure_managed_service_async(self, extension_id: str) -> None:
        if self.managed_services.controller(extension_id) is not None:
            self._run_managed_service_action(extension_id, "ensure")

    def _start_managed_service(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "start")

    def _restart_managed_service(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "restart")

    def _stop_managed_service(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "stop")

    def _open_managed_service_status(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "open-status")

    def _open_managed_service_login(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "open-login")

    def _probe_managed_service(self, extension_id: str) -> None:
        self._run_managed_service_action(extension_id, "probe")

    def _run_managed_service_action(self, extension_id: str, action: str) -> None:
        controller = self.managed_services.controller(extension_id)
        if controller is None or self._closing or self._shutdown_in_progress:
            return
        if extension_id in self._managed_service_busy:
            return
        is_probe = action == "status"
        if is_probe:
            if extension_id in self._managed_service_status_pending:
                return
            self._managed_service_status_pending.add(extension_id)
        else:
            self._managed_service_busy.add(extension_id)
            self._refresh_extension_sidebar()

        def work() -> None:
            try:
                if action in {"ensure", "start", "restart"}:
                    # UI snapshots may be stale. A fresh exact-tree hash and
                    # approval check remains mandatory before any service launch.
                    record = self.extension_registry.get(extension_id)
                    trust = self.extension_registry.trust_store.status(record)
                    if not trust["trusted"] or not trust["enabled"]:
                        raise ManagedServiceError("Extension 当前文件尚未批准或已停用；请重新扫描并核对 exact hash。")
                    if self._shutdown_in_progress or self._closing:
                        return
                if action == "ensure":
                    state = controller.ensure_auto_started()
                elif action == "status":
                    state = controller.status()
                elif action == "start":
                    state = controller.start()
                elif action == "restart":
                    state = controller.restart()
                elif action == "stop":
                    state = controller.stop()
                elif action == "open-status":
                    state = controller.open_status_page()
                elif action == "open-login":
                    state = controller.open_login_page()
                elif action == "probe":
                    state = controller.probe()
                else:
                    raise ValueError(f"unknown managed service action: {action}")
                self._queue_event("managed-service-state", (extension_id, action, state))
                if action == "ensure" and state.get("reason") == "path-required":
                    self._queue_event("managed-service-path-required", extension_id)
            except (ManagedServiceError, ToolError, OSError, ValueError) as exc:
                self._queue_event("managed-service-error", (extension_id, str(exc)))
            finally:
                self._queue_event("managed-service-probe-idle" if is_probe else "managed-service-idle", extension_id)

        threading.Thread(
            target=work,
            name=f"folderbridge-service-{extension_id}-{action}",
            daemon=True,
        ).start()

    def _select_managed_service_directory(self, extension_id: str) -> None:
        controller = self.managed_services.controller(extension_id)
        if controller is None:
            return
        ui_spec = controller.ui_spec() if hasattr(controller, "ui_spec") else {}
        if not bool(ui_spec.get("select_directory")) or not hasattr(controller, "configure_install"):
            return
        current = str(getattr(controller.config(), "install_root", "") or "")
        service_name = str(ui_spec.get("service_name") or extension_id)
        selected = filedialog.askdirectory(
            title=self._t(f"选择 {service_name} 安装目录"),
            initialdir=current or str(Path.home()),
            parent=self.root,
        )
        if not selected:
            return
        try:
            install = controller.configure_install(selected, auto_start=True)
        except (ManagedServiceError, OSError, ValueError) as exc:
            self._show_error(str(exc))
            return
        self._managed_service_states[extension_id] = {
            **self._managed_service_states.get(extension_id, {}),
            "online": False,
            "owned": False,
            "external": False,
            "install_root": str(install.install_root),
            "auto_start": True,
        }
        self._log(f"已保存 ComfyUI 安装目录：{install.install_root}")
        self._refresh_extension_sidebar()
        self._start_managed_service(extension_id)

    def _prompt_managed_service_path(self, extension_id: str) -> None:
        if extension_id in self._managed_service_prompted or self._closing:
            return
        self._managed_service_prompted.add(extension_id)
        self._select_managed_service_directory(extension_id)

    def _toggle_managed_service_auto_start(self, extension_id: str) -> None:
        controller = self.managed_services.controller(extension_id)
        variable = self.managed_service_auto_vars.get(extension_id)
        if controller is None or variable is None:
            return
        try:
            config = controller.set_auto_start(variable.get())
        except (ManagedServiceError, OSError, ValueError) as exc:
            self._show_error(f"无法保存自动启动设置：{exc}")
            return
        state = dict(self._managed_service_states.get(extension_id, {}))
        state["install_root"] = str(getattr(config, "install_root", "") or "")
        state["auto_start"] = bool(getattr(config, "auto_start", False))
        self._managed_service_states[extension_id] = state
        ui_spec = controller.ui_spec() if hasattr(controller, "ui_spec") else {}
        service_name = str(ui_spec.get("service_name") or extension_id)
        self._log(f"{service_name} 自动启动已{'开启' if state['auto_start'] else '关闭'}。")
        self._refresh_extension_sidebar()

    def _set_managed_service_parallel_from_ui(self, extension_id: str) -> None:
        controller = self.managed_services.controller(extension_id)
        variable = self.managed_service_parallel_vars.get(extension_id)
        if controller is None or variable is None or not hasattr(controller, "set_max_parallel"):
            return
        if extension_id in self._managed_service_busy:
            return
        value = int(variable.get())
        self._managed_service_busy.add(extension_id)
        self._refresh_extension_sidebar()

        def work() -> None:
            try:
                state = controller.set_max_parallel(value)
                self._queue_event("managed-service-state", (extension_id, "set-parallel", state))
                self._queue_event("log", f"{extension_id} 并发上限已更新为 {value}。")
            except (ManagedServiceError, OSError, ValueError) as exc:
                self._queue_event("managed-service-error", (extension_id, str(exc)))
            finally:
                self._queue_event("managed-service-idle", extension_id)

        threading.Thread(
            target=work,
            name=f"folderbridge-service-{extension_id}-parallel",
            daemon=True,
        ).start()

    def _disable_or_revoke_extension_async(self, extension_id: str, *, revoke: bool) -> None:
        if extension_id in self._managed_service_busy:
            return
        controller = self.managed_services.controller(extension_id)
        if controller is None:
            return
        self._managed_service_busy.add(extension_id)
        self._log("正在先安全停止 FolderBridge 托管的插件服务…")
        self._refresh_extension_sidebar()

        def work() -> None:
            try:
                state = controller.stop()
                self._queue_event("managed-service-state", (extension_id, "stop", state))
                record = self.extension_registry.get(extension_id)
                if revoke:
                    self.extension_registry.trust_store.revoke(extension_id)
                    notice = f"已撤销扩展批准：{record.manifest.name}"
                else:
                    self.extension_registry.trust_store.set_enabled(record, False)
                    notice = f"扩展已停用：{record.manifest.name}（批准记录保留）"
                self._queue_event("log", notice)
                self._queue_event("extension-refresh", extension_id)
            except (ManagedServiceError, OSError, ValueError) as exc:
                self._queue_event("managed-service-error", (extension_id, str(exc)))
            finally:
                self._queue_event("managed-service-idle", extension_id)

        threading.Thread(
            target=work,
            name=f"folderbridge-extension-stop-{extension_id}",
            daemon=True,
        ).start()

    def _build_overview(self, parent: ttk.Frame) -> ttk.Frame:
        card = self._overview_card = ttk.Frame(parent, style="Card.TFrame", padding=self._px(10))
        card.columnconfigure(1, weight=2)
        card.columnconfigure(2, weight=1)
        card.columnconfigure(3, weight=1)
        dot_size = self._px(18)
        self.status_dot = tk.Canvas(card, width=dot_size, height=dot_size, bg="#ffffff", highlightthickness=0)
        self.status_dot.grid(row=0, column=0, sticky="w", padx=(0, self._px(9)), pady=(self._px(2), 0))
        inset = self._px(2)
        self.status_dot_id = self.status_dot.create_oval(
            inset, inset, dot_size - inset, dot_size - inset, fill="#98a2b3", outline="")
        self._overview_connection = ttk.Label(card, textvariable=self.connection_text, style="CardTitle.TLabel")
        self._overview_connection.grid(row=0, column=1, sticky="w")
        self._overview_access = ttk.Label(card, textvariable=self.access_status, style="Status.TLabel")
        self._overview_access.grid(row=0, column=2, sticky="w", padx=(8, 8))
        self._overview_workspace = ttk.Label(card, textvariable=self.workspace_status, style="Status.TLabel")
        self._overview_workspace.grid(row=0, column=3, sticky="e")
        self._overview_detail = ttk.Label(card, textvariable=self.connection_detail, style="Muted.TLabel")
        self._overview_detail.grid(row=1, column=1, columnspan=3, sticky="w", pady=(3, 0))
        card.bind("<Configure>", self._resize_overview, add="+")
        return card

    def _resize_overview(self, _event=None) -> None:
        width = self._overview_card.winfo_width()
        if width <= 1:
            return
        logical_width = max(1, width - self._px(52))
        values = (max(self._px(120), int(logical_width * 0.44)),
                  max(self._px(95), int(logical_width * 0.27)),
                  max(self._px(90), int(logical_width * 0.25)),
                  logical_width)
        for label, value in zip((self._overview_connection, self._overview_access,
                                 self._overview_workspace, self._overview_detail), values):
            if str(label.cget("wraplength")) != str(value):
                label.configure(wraplength=value)

    def _build_local_settings(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=self._px(12))
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="允许访问的工作区", style="CardTitle.TLabel").grid(row=0, column=0, sticky="w")
        self._wrap_label(ttk.Label(card, text="每个目录保持独立安全边界；链接、凭据、常见依赖目录和重叠目录均受限制。",
                                  style="Muted.TLabel")).grid(row=1, column=0, sticky="w", pady=(3, 6))
        workspace_buttons = ttk.Frame(card, style="Card.TFrame")
        workspace_buttons.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        self.add_workspace_button = ttk.Button(workspace_buttons, text="添加文件夹…", command=self._add_workspace)
        self.add_workspace_button.pack(side="left")
        self.remove_workspace_button = ttk.Button(workspace_buttons, text="移除选中", command=self._remove_workspaces)
        self.remove_workspace_button.pack(side="left", padx=(6, 0))
        self.node_task_register_button = ttk.Button(workspace_buttons, text="注册 Node 任务…", command=self._register_node_task)
        self.node_task_register_button.pack(side="right")

        workspace_list = ttk.Frame(card, style="Card.TFrame")
        workspace_list.grid(row=3, column=0, sticky="ew")
        workspace_list.columnconfigure(0, weight=1)
        self.workspace_tree = ttk.Treeview(workspace_list, columns=("path", "workspace_id"),
            show="headings", height=5, selectmode="extended", style="Workspace.Treeview")
        self.workspace_tree.heading("path", text=f"已允许的本地目录（最多 {MAX_WORKSPACES} 个）", anchor="w")
        self.workspace_tree.heading("workspace_id", text="Workspace ID", anchor="w")
        self.workspace_tree.column("path", anchor="w", stretch=True, width=self._px(420), minwidth=self._px(180))
        self.workspace_tree.column("workspace_id", anchor="w", stretch=False, width=self._px(115))
        self.workspace_tree.grid(row=0, column=0, sticky="ew")
        workspace_scroll = ttk.Scrollbar(workspace_list, orient="vertical", command=self.workspace_tree.yview)
        workspace_scroll.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(workspace_list, orient="horizontal", command=self.workspace_tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.workspace_tree.configure(yscrollcommand=workspace_scroll.set, xscrollcommand=horizontal.set)
        self._render_workspace_tree()

        mode_frame = ttk.Frame(card, style="Card.TFrame")
        mode_frame.grid(row=4, column=0, sticky="ew", pady=(9, 3))
        ttk.Label(mode_frame, text="权限", style="Field.TLabel").pack(side="left", padx=(0, 12))
        self.read_only_radio = ttk.Radiobutton(mode_frame, text="只读（推荐）", value="read_only", variable=self.access_var)
        self.read_only_radio.pack(side="left")
        self.read_write_radio = ttk.Radiobutton(mode_frame, text="读写（全部工作区）", value="read_write", variable=self.access_var)
        self.read_write_radio.pack(side="left", padx=(12, 0))
        ttk.Separator(card, orient="horizontal").grid(row=5, column=0, sticky="ew", pady=(5, 7))

        capability_toolbar = ttk.Frame(card, style="Card.TFrame")
        capability_toolbar.grid(row=6, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(capability_toolbar, text="全局预授权", style="Field.TLabel").pack(side="left")
        self.capability_select_all_button = ttk.Button(capability_toolbar, text="全选", style="Compact.TButton",
            command=lambda: self._set_all_capabilities(True))
        self.capability_select_all_button.pack(side="left", padx=(12, 0))
        self.capability_clear_button = ttk.Button(capability_toolbar, text="清空", style="Compact.TButton",
            command=lambda: self._set_all_capabilities(False))
        self.capability_clear_button.pack(side="left", padx=(6, 0))
        capability_frame = ttk.Frame(card, style="Card.TFrame")
        capability_frame.grid(row=7, column=0, sticky="ew")
        self.capability_checks: list[ttk.Checkbutton] = []
        for index, name in enumerate(CAPABILITY_NAMES):
            check = ttk.Checkbutton(capability_frame, text=CAPABILITY_LABELS[name], variable=self.capability_vars[name])
            check.grid(row=index // 3, column=index % 3, sticky="w", padx=(0, 12), pady=(0, 2))
            self.capability_checks.append(check)
        self._wrap_label(ttk.Label(card, text="授权适用于当前及以后添加的工作区。构建/封装会执行项目代码；GitHub 只允许 HTTPS origin 当前分支且禁止 force。插件权限在扩展页管理。",
                                  style="Muted.TLabel")).grid(row=8, column=0, sticky="w", pady=(3, 7))
        self.tasks_check = ttk.Checkbutton(card, text="允许已单独批准的自定义任务（高级）", variable=self.allow_tasks_var)
        self.tasks_check.grid(row=9, column=0, sticky="w")
        return card

    def _build_dpi_entry(
        self,
        parent: tk.Misc,
        *,
        textvariable: tk.Variable,
        width: int | None = None,
        show: str | None = None,
    ) -> tk.Entry:
        options: dict[str, object] = {
            "textvariable": textvariable,
            "font": self._font("body"),
            "background": "#ffffff",
            "foreground": "#172033",
            "disabledbackground": "#f3f4f6",
            "disabledforeground": "#98a2b3",
            "insertbackground": "#172033",
            "selectbackground": "#c7d7fe",
            "selectforeground": "#172033",
            "relief": "flat",
            "borderwidth": 0,
            "highlightthickness": self._px(1),
            "highlightbackground": "#c5cbd6",
            "highlightcolor": "#2563eb",
            "insertwidth": self._px(1),
        }
        if width is not None:
            options["width"] = width
        if show is not None:
            options["show"] = show
        entry = tk.Entry(parent, **options)
        self._dpi_entries.append(entry)
        return entry

    def _build_tunnel_settings(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=self._px(12))
        card.columnconfigure(1, weight=1)
        ttk.Label(card, text="OpenAI Secure MCP Tunnel", style="CardTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        self.copy_button = ttk.Button(card, text="复制本地 MCP 命令", command=self._copy_mcp_command)
        self.copy_button.grid(row=0, column=2, sticky="e")
        self._wrap_label(ttk.Label(card, text="只建立到 OpenAI 的出站 HTTPS 连接，本机不开放公网端口。API Key 只存在于本次内存。",
                                  style="Muted.TLabel")).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 13))

        ttk.Label(card, text="tunnel-client", style="Field.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10))
        self.client_entry = self._build_dpi_entry(card, textvariable=self.tunnel_client_var, width=1)
        self.client_entry.grid(row=2, column=1, sticky="ew", ipadx=self._px(6), ipady=self._px(5))
        self.browse_client_button = ttk.Button(card, text="选择…", command=self._browse_tunnel_client)
        self.browse_client_button.grid(row=2, column=2, sticky="e", padx=(8, 0))
        self._wrap_label(ttk.Label(card, textvariable=self.client_status, style="Muted.TLabel"), 150).grid(
            row=3, column=1, columnspan=2, sticky="w", pady=(3, 0))

        ttk.Label(card, text="Profile", style="Field.TLabel").grid(row=4, column=0, sticky="w", pady=(10, 0))
        self.profile_entry = self._build_dpi_entry(card, textvariable=self.profile_var, width=22)
        self.profile_entry.grid(row=4, column=1, sticky="w", pady=(10, 0), ipadx=self._px(6), ipady=self._px(5))
        ttk.Label(card, text="Tunnel ID", style="Field.TLabel").grid(row=5, column=0, sticky="w", pady=(10, 0))
        self.tunnel_entry = self._build_dpi_entry(card, textvariable=self.tunnel_id_var, width=1)
        self.tunnel_entry.grid(row=5, column=1, columnspan=2, sticky="ew", pady=(10, 0), ipadx=self._px(6), ipady=self._px(5))

        ttk.Label(card, text="Runtime API Key", style="Field.TLabel").grid(row=6, column=0, sticky="w", pady=(10, 0))
        key_frame = ttk.Frame(card, style="Card.TFrame")
        key_frame.grid(row=6, column=1, columnspan=2, sticky="ew", pady=(10, 0))
        key_frame.columnconfigure(0, weight=1)
        self.key_entry = self._build_dpi_entry(key_frame, textvariable=self.api_key_var, width=1, show="●")
        self.key_entry.bind("<FocusOut>", lambda _event: self._normalize_runtime_api_key_field(), add="+")
        self.key_entry.grid(row=0, column=0, sticky="ew", ipadx=self._px(6), ipady=self._px(5))
        self.show_key_check = ttk.Checkbutton(key_frame, text="显示", variable=self.show_key_var, command=self._toggle_key_visibility)
        self.show_key_check.grid(row=0, column=1, padx=(8, 0))
        self._wrap_label(ttk.Label(card, textvariable=self.key_hint, style="Muted.TLabel"), 150).grid(
            row=7, column=1, columnspan=2, sticky="w", pady=(3, 0))
        ttk.Separator(card, orient="horizontal").grid(row=8, column=0, columnspan=3, sticky="ew", pady=(14, 10))
        ttk.Label(card, text="配置状态", style="Field.TLabel").grid(row=9, column=0, sticky="w")
        self._wrap_label(ttk.Label(card, textvariable=self.config_status, style="Body.TLabel"), 150).grid(
            row=9, column=1, columnspan=2, sticky="w")
        ttk.Button(card, text="官方文档", command=lambda: webbrowser.open(DOCS_URL)).grid(
            row=10, column=0, sticky="w", pady=(10, 0))
        return card

    def _build_log(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=16)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)
        bar = ttk.Frame(card, style="Card.TFrame")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        bar.columnconfigure(0, weight=1)
        self.log_header_bar = bar
        ttk.Label(bar, text="运行日志", style="CardTitle.TLabel").grid(row=0, column=0, sticky="w")
        self.export_flight_button = ttk.Button(bar, text="导出最近15min飞行日志", command=self._export_recent_flight_log)
        self.export_flight_button.grid(row=0, column=1, sticky="e", padx=(0, 6))
        ttk.Button(bar, text="清空", command=self._clear_log).grid(row=0, column=2, sticky="e")
        self.log = scrolledtext.ScrolledText(
            card,
            height=4,
            wrap="word",
            borderwidth=0,
            background="#101827",
            foreground="#d8e2f0",
            insertbackground="#ffffff",
            font=self._font("log"),
            padx=self._px(10),
            pady=self._px(9),
            state="disabled",
        )
        self.log.grid(row=1, column=0, sticky="nsew")
        return card

    def _export_recent_flight_log(self) -> None:
        try:
            exported = self.flight_recorder.export_recent_jsonl(minutes=15)
        except (OSError, ValueError) as exc:
            self._show_error(f"无法导出飞行日志：{exc}")
            return
        selected = filedialog.asksaveasfilename(
            title=self._t("导出最近 15 分钟飞行日志"),
            initialfile=f"FolderBridge-flight-15min-{time.strftime('%Y%m%d-%H%M%S')}.jsonl",
            defaultextension=".jsonl",
            filetypes=((self._t("JSONL 飞行日志"), "*.jsonl"), (self._t("所有文件"), "*.*")),
            parent=self.root,
        )
        if not selected:
            return
        try:
            data = exported.get("data")
            if not isinstance(data, bytes):
                raise OSError("invalid flight export payload")
            Path(selected).write_bytes(data)
        except OSError as exc:
            self._show_error(f"无法导出飞行日志：{exc}")
            return
        detail = f"{self._t('飞行日志导出完成。')} {exported.get('event_count', 0)} {self._t('条记录')}"
        if exported.get("truncated"):
            detail += f" {self._t('（已按 20 MiB 上限保留最新记录）')}"
        detail += f"\n{self._t('已保存到：')}{selected}"
        self._log(detail)
        self._show_info("飞行日志已导出", detail)

    def _build_actions(self, parent: ttk.Frame) -> ttk.Frame:
        frame = ttk.Frame(parent, style="Page.TFrame")
        frame.columnconfigure(2, weight=1)
        self.apply_button = ttk.Button(frame, text="应用配置", command=self._apply_config)
        self.apply_button.grid(row=0, column=0, padx=(0, 6))
        self.doctor_button = ttk.Button(frame, text="诊断", command=self._diagnose)
        self.doctor_button.grid(row=0, column=1, padx=(0, 6))
        self.exit_button = ttk.Button(frame, text="退出", command=self._exit_application)
        self.exit_button.grid(row=0, column=3, sticky="e", padx=(0, 8))
        self.start_button = tk.Button(
            frame, text="启动连接", command=self._toggle_connection,
            bg="#2563eb", fg="#ffffff", activebackground="#1d4ed8",
            activeforeground="#ffffff", disabledforeground="#dbe6ff",
            relief="flat", cursor="hand2", font=self._font("primary_button"),
            padx=self._px(24), pady=self._px(9),
        )
        self.start_button.grid(row=0, column=4, sticky="e")
        return frame

    def _set_all_capabilities(self, enabled: bool) -> None:
        for variable in self.capability_vars.values():
            variable.set(bool(enabled))
        self._refresh_status_cards()

    def _on_form_changed(self, *_args: object) -> None:
        if hasattr(self, "workspace_status"):
            self._refresh_status_cards()

    def _refresh_status_cards(self) -> None:
        if not self.workspace_paths:
            self.workspace_status.set("未选择")
        elif len(self.workspace_paths) == 1:
            self.workspace_status.set(Path(self.workspace_paths[0]).name or "1 个目录")
        else:
            self.workspace_status.set(f"{len(self.workspace_paths)} 个独立目录")
        mode = self.access_var.get()
        if mode == "read_only":
            self.access_status.set("只读 · 安全")
        elif mode == "read_write":
            self.access_status.set("读写 · 需确认")
        else:
            self.access_status.set("未选择")

        raw_client = self.tunnel_client_var.get()
        executable = find_tunnel_client(raw_client)
        if self._is_runtime_client_path(raw_client):
            self.client_status.set("选错了 Runtime 内部组件；请下载完整 Windows amd64 包并选择 tunnel-client.exe。")
        elif executable:
            self.client_status.set(f"已找到：{executable}")
        else:
            self.client_status.set("未找到。ChatGPT 网页端可在“连接设置向导”中下载；本地 stdio 客户端不需要它。")

        try:
            current = self._settings_from_form().fingerprint()
        except (LauncherError, OSError):
            current = ""
        if current and current == self.settings.configured_fingerprint:
            self.config_status.set("已应用；配置未发生变化")
        else:
            self.config_status.set("尚未应用，首次启动时会自动配置")

        if self.api_key_var.get().strip():
            self.key_hint.set("仅保留在当前进程内存，关闭窗口后消失")
        elif os.environ.get("CONTROL_PLANE_API_KEY"):
            self.key_hint.set("已检测到 CONTROL_PLANE_API_KEY 环境变量")
        else:
            self.key_hint.set("不会写入配置、日志或命令行参数")

    def _settings_from_form(self) -> LauncherSettings:
        return LauncherSettings(
            workspaces=list(self.workspace_paths),
            access_mode=self.access_var.get(),
            profile=self.profile_var.get().strip(),
            tunnel_id=self.tunnel_id_var.get().strip(),
            tunnel_client_path=self.tunnel_client_var.get().strip(),
            allow_tasks=bool(self.allow_tasks_var.get()),
            capabilities=[
                name for name in CAPABILITY_NAMES
                if self.capability_vars[name].get()
            ],
            language=self._language,
            configured_fingerprint=self.settings.configured_fingerprint,
        )

    def _save_form(self, settings: LauncherSettings) -> None:
        self.settings = settings
        self.store.save(settings)

    def _render_workspace_tree(self) -> None:
        if not hasattr(self, "workspace_tree"):
            return
        self.workspace_tree.delete(*self.workspace_tree.get_children())
        for index, path in enumerate(self.workspace_paths):
            identifier = workspace_id(Path(path).expanduser().resolve(strict=False))
            self.workspace_tree.insert("", "end", iid=str(index), values=(path, identifier))

    def _add_workspace(self) -> None:
        initial = self.workspace_paths[-1] if self.workspace_paths else str(Path.cwd())
        selected = filedialog.askdirectory(title=self._t("添加允许 AI 访问的工作区"), initialdir=initial)
        if not selected:
            return
        try:
            roots = canonical_workspaces([*self.workspace_paths, selected])
        except (OSError, ValueError) as exc:
            self._show_error(str(exc))
            return
        self.workspace_paths = [str(root) for root in roots]
        self._render_workspace_tree()
        self._refresh_status_cards()

    def _select_node_task_workspace(self) -> Path | None:
        """Pick one of the existing local roots, even while the main form is locked."""
        if not self.workspace_paths:
            self._show_info("Node 任务注册", "当前没有允许的工作区。")
            return None
        dialog = tk.Toplevel(self.root)
        dialog.title(self._t("选择 Node 任务工作区"))
        dialog.transient(self.root)
        dialog.resizable(True, True)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame, text=self._t("选择已允许的工作区（不添加、删除或扩大访问权限）："),
        ).pack(anchor="w", pady=(0, 9))
        middle = ttk.Frame(frame)
        middle.pack(fill="both", expand=True)
        options = tk.Listbox(
            middle, selectmode=tk.SINGLE, exportselection=False,
            height=min(12, max(4, len(self.workspace_paths))), width=96,
        )
        options.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(middle, orient="vertical", command=options.yview)
        scroll.pack(side="right", fill="y")
        options.configure(yscrollcommand=scroll.set)
        for index, value in enumerate(self.workspace_paths):
            options.insert("end", f"{index + 1:02d} | {value}")
        current = list(self.workspace_tree.selection())
        if len(current) == 1:
            try:
                selected_index = int(current[0])
                if 0 <= selected_index < len(self.workspace_paths):
                    options.selection_set(selected_index)
                    options.see(selected_index)
            except ValueError:
                pass
        selection: list[int] = []
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(12, 0))
        def accept(_event: object = None) -> None:
            rows = options.curselection()
            if not rows:
                return
            selection.append(int(rows[0]))
            dialog.destroy()
        def cancel(_event: object = None) -> None:
            dialog.destroy()
        ttk.Button(buttons, text=self._t("确定"), command=accept).pack(side="right")
        ttk.Button(buttons, text=self._t("取消"), command=cancel).pack(side="right", padx=(0, 8))
        options.bind("<Double-Button-1>", accept)
        dialog.bind("<Return>", accept)
        dialog.bind("<Escape>", cancel)
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        options.focus_set()
        dialog.wait_visibility()
        dialog.grab_set()
        self.root.wait_window(dialog)
        if not selection:
            return None
        try:
            return Path(self.workspace_paths[selection[0]]).expanduser().resolve(strict=True)
        except (IndexError, ValueError, OSError) as exc:
            self._show_error(f"选择的工作区无效：{exc}")
            return None

    def _register_node_task(self) -> None:
        """Local human-only task creation; no remote MCP execution or approval."""
        workspace = self._select_node_task_workspace()
        if workspace is None:
            return
        script = filedialog.askopenfilename(
            title=self._t("选择当前工作区内的 Node.js 脚本"),
            initialdir=str(workspace),
            filetypes=(("Node.js JavaScript", "*.js *.cjs *.mjs"), ("All files", "*.*")),
            parent=self.root,
        )
        if not script:
            return
        name = simpledialog.askstring(
            self._t("注册 Node 任务"), self._t("输入唯一任务名（字母开头，可使用数字、下划线和短横线）："),
            parent=self.root,
        )
        if name is None:
            return
        timeout = simpledialog.askinteger(
            self._t("Node 任务超时"), self._t("超时时间（秒，1–7200，最高两小时）："),
            initialvalue=7200, minvalue=1, maxvalue=7200, parent=self.root,
        )
        if timeout is None:
            return
        try:
            plan = plan_node_task(workspace, name, script, timeout)
        except (NodeTaskRegistrationError, OSError) as exc:
            self._show_error(f"Node 任务注册预检失败：{exc}")
            return
        preview = (
            f"工作区：{plan.workspace}\n脚本：{plan.script_path}\n"
            f"任务名：{plan.task.name}\n固定命令：node {plan.script_path}\n"
            f"超时：{plan.task.timeout_seconds} 秒\n"
            f"原配置 SHA-256：{plan.old_config_sha256 or '(无旧配置)'}\n"
            f"新配置 SHA-256：{plan.new_config_sha256}\n\n"
            "本机批准任务后，Node 脚本及其依赖会以当前操作系统用户权限执行；"
            "批准的是固定任务配置，不是不可更改的 JS 源码。"
            "不会开放任意 Shell，不会现在执行 Node。\n\n是否写入新任务配置？"
        )
        if not self._ask_yesno("注册 Node 任务 · 写入前确认", preview):
            return
        try:
            installed = install_node_task(plan)
        except (NodeTaskRegistrationError, OSError) as exc:
            self._show_error(f"配置发生变化或写入失败，未批准任务：{exc}")
            return
        trusted = self._ask_yesno(
            "单独批准 Node 任务配置",
            f"新配置已写入，但仍未获批准。\n配置 SHA-256：{installed.sha256}\n\n"
            "是否由你在本机明确批准当前配置？批准后该工作区所有已列明任务"
            "均可以当前用户权限执行；脚本文件和依赖将继续可被项目更新。",
        )
        if trusted:
            try:
                approve_config(workspace, installed)
            except (OSError, ValueError) as exc:
                self._show_error(f"任务配置已写入，但本机批准失败：{exc}")
                return
        self._show_info(
            "Node 任务注册",
            ("Node 任务已写入且完成本机配置批准。" if trusted else
             "Node 任务已写入但尚未批准；可稍后在本机使用 approve 命令批准。") +
            "\n当前连接会在下一次 server_info / run_task 时重新核验本机配置及批准 SHA，"
            "无需重连即可发现已批准的任务；若启动时未启用“允许自定义任务”，仍需先启用并重连。",
        )

    def _remove_workspaces(self) -> None:
        selected = {int(item) for item in self.workspace_tree.selection()}
        if not selected:
            return
        self.workspace_paths = [path for index, path in enumerate(self.workspace_paths) if index not in selected]
        self._render_workspace_tree()
        self._refresh_status_cards()

    def _browse_tunnel_client(self) -> None:
        selected = filedialog.askopenfilename(
            title=self._t("只选择完整包中的 tunnel-client.exe（不要选 Runtime）"),
            filetypes=((self._t("正确的 tunnel-client.exe"), "tunnel-client.exe"), (self._t("可执行文件"), "*.exe"), (self._t("所有文件"), "*.*")),
        )
        if selected:
            self.tunnel_client_var.set(selected)
            if self._is_runtime_client_path(selected):
                self._show_error(
                    "选错了 Runtime 内部组件。不要下载或选择 tunnel-client-runtime-*；"
                    "请下载完整的 tunnel-client-v<版本>-windows-amd64.zip，并选择其中准确名为 tunnel-client.exe 的文件。"
                )

    @staticmethod
    def _is_runtime_client_path(value: str) -> bool:
        name = Path(value.strip().strip('"')).name.lower()
        return name.startswith("tunnel-client-runtime-")

    def _require_tunnel_client(self, value: str) -> Path:
        if self._is_runtime_client_path(value):
            raise LauncherError(
                "选错了 Runtime 内部组件。请选择完整 Windows amd64 包中的 tunnel-client.exe；"
                "tunnel-client-runtime-* 不支持配置所需的 init 命令。"
            )
        executable = find_tunnel_client(value)
        if not executable:
            raise LauncherError(
                "没有找到官方 tunnel-client.exe。请下载完整的 tunnel-client-v<版本>-windows-amd64.zip；"
                "不要下载 tunnel-client-runtime-*。"
            )
        return executable

    def _toggle_key_visibility(self) -> None:
        self.key_entry.configure(show="" if self.show_key_var.get() else "●")

    def _normalize_runtime_api_key_field(self) -> str:
        current = self.api_key_var.get()
        normalized = current.strip()
        if normalized != current:
            self.api_key_var.set(normalized)
        return normalized

    def _on_runtime_api_key_changed(self, *_args: object) -> None:
        self._normalize_runtime_api_key_field()

    def _toggle_connection(self) -> None:
        if self.supervisor.desired_running():
            self._stop_connection()
        else:
            self._start_connection()

    def _start_connection(self) -> None:
        try:
            settings = self._settings_from_form()
            workspaces = settings.validate(require_tunnel_id=True)
            executable = self._require_tunnel_client(settings.tunnel_client_path)
            env = control_plane_environment(self._normalize_runtime_api_key_field())
            fingerprint = settings.fingerprint()
            self._save_form(settings)
        except (LauncherError, OSError) as exc:
            self._show_error(str(exc))
            return

        self._active_secret = env.get("CONTROL_PLANE_API_KEY", "")
        self._process_poll_epoch += 1
        needs_init = fingerprint != settings.configured_fingerprint
        self._set_busy(True)
        self._set_connection_state("starting")
        self._log("开始连接：检查配置与官方 Tunnel…")

        def work() -> None:
            try:
                if needs_init:
                    self._queue_event("log", "检测到首次使用或配置变化，正在生成 Tunnel profile…")
                    result = run_short_command(build_init_argv(executable, settings, workspaces), env=env, timeout_seconds=45)
                    self._queue_command_result("init", result)
                    if result.timed_out or result.exit_code != 0:
                        raise LauncherError("Tunnel profile 配置失败，请查看日志")
                    self._queue_event("configured", fingerprint)
                self._run_doctor(executable, settings.profile, env)
                run_plan = prepare_tunnel_run(executable, settings.profile, env=env)
                pid = self.supervisor.start(run_plan.argv, env=env)
                if run_plan.health_url_file is not None:
                    self.supervisor.start_admin_monitor(run_plan.health_url_file)
                self._queue_event("started", pid)
            except Exception as exc:  # Keep failures inside the worker boundary.
                self._queue_event("error", str(exc))
            finally:
                self._queue_event("busy", False)

        threading.Thread(target=work, name="folderbridge-start", daemon=True).start()

    def _stop_connection(self) -> None:
        self._process_poll_epoch += 1
        self._set_busy(True, allow_stop=False)
        self.connection_detail.set("正在安全停止本地进程…")
        self._log("正在停止 Tunnel 连接…")

        def work() -> None:
            try:
                code = self.supervisor.stop()
                self._queue_event("stopped", code)
            except Exception as exc:
                self._queue_event("error", str(exc))
            finally:
                self._queue_event("busy", False)

        threading.Thread(target=work, name="folderbridge-stop", daemon=True).start()

    def _apply_config(self) -> None:
        try:
            settings = self._settings_from_form()
            workspaces = settings.validate(require_tunnel_id=True)
            executable = self._require_tunnel_client(settings.tunnel_client_path)
            env = control_plane_environment(self._normalize_runtime_api_key_field())
            fingerprint = settings.fingerprint()
            self._save_form(settings)
        except (LauncherError, OSError) as exc:
            self._show_error(str(exc))
            return
        self._active_secret = env.get("CONTROL_PLANE_API_KEY", "")
        self._set_busy(True)
        self._log("正在应用 Tunnel profile…")

        def work() -> None:
            try:
                result = run_short_command(build_init_argv(executable, settings, workspaces), env=env, timeout_seconds=45)
                self._queue_command_result("init", result)
                if result.timed_out or result.exit_code != 0:
                    raise LauncherError("配置失败，请查看日志")
                self._run_doctor(executable, settings.profile, env)
                self._queue_event("configured", fingerprint)
                self._queue_event("notice", "配置和诊断均已通过。")
            except Exception as exc:
                self._queue_event("error", str(exc))
            finally:
                self._queue_event("busy", False)

        threading.Thread(target=work, name="folderbridge-configure", daemon=True).start()

    def _diagnose(self) -> None:
        try:
            settings = self._settings_from_form()
            settings.validate(require_tunnel_id=False)
            executable = self._require_tunnel_client(settings.tunnel_client_path)
            env = control_plane_environment(self._normalize_runtime_api_key_field())
            self._save_form(settings)
        except (LauncherError, OSError) as exc:
            self._show_error(str(exc))
            return
        self._active_secret = env.get("CONTROL_PLANE_API_KEY", "")
        self._set_busy(True)
        self._log("正在运行官方 doctor 诊断…")

        def work() -> None:
            try:
                self._run_doctor(executable, settings.profile, env)
                self._queue_event("notice", "诊断通过。")
            except Exception as exc:
                self._queue_event("error", str(exc))
            finally:
                self._queue_event("busy", False)

        threading.Thread(target=work, name="folderbridge-doctor", daemon=True).start()

    def _run_doctor(self, executable: Path, profile: str, env: dict[str, str]) -> None:
        result = run_short_command(build_doctor_argv(executable, profile), env=env, timeout_seconds=45)
        self._queue_command_result("doctor", result)
        if result.timed_out:
            raise LauncherError("官方 doctor 诊断超时")
        if result.exit_code != 0:
            raise LauncherError("官方 doctor 诊断未通过，请查看日志")

    def _queue_command_result(self, name: str, result: object) -> None:
        output = getattr(result, "output", "")
        code = getattr(result, "exit_code", "?")
        timed_out = getattr(result, "timed_out", False)
        truncated = getattr(result, "truncated", False)
        if output:
            self._queue_event("log", output)
        suffix = "；超时" if timed_out else ""
        if truncated:
            suffix += "；输出已截断"
        self._queue_event("log", f"[{name}] 退出码 {code}{suffix}")

    def _copy_mcp_command(self) -> None:
        try:
            settings = self._settings_from_form()
            workspaces = settings.validate(require_tunnel_id=False)
            command = mcp_command(workspaces, settings.access_mode, settings.allow_tasks, settings.capabilities)
        except LauncherError as exc:
            self._show_error(str(exc))
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        self._log("本地 MCP 命令已复制到剪贴板。")

    def _open_web_setup(self) -> None:
        tunnel_id = self.tunnel_id_var.get().strip()
        executable = find_tunnel_client(self.tunnel_client_var.get())

        dialog = tk.Toplevel(self.root)
        dialog.title(self._t("FolderBridge · MCP 连接向导"))
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(True, True)
        dialog.configure(bg="#ffffff")
        work_left, work_top, work_right, work_bottom = window_work_area(self.root)
        width, height = fitted_window_size(
            self._dpi,
            max(1, work_right - work_left),
            max(1, work_bottom - work_top),
            base_width=900,
            base_height=700,
        )
        x, y, width, height = bounded_dialog_geometry(
            (work_left, work_top, work_right, work_bottom),
            (width, height),
            (
                self.root.winfo_rootx(),
                self.root.winfo_rooty(),
                self.root.winfo_width(),
                self.root.winfo_height(),
            ),
            min_size=(self._px(720), self._px(560)),
        )
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.minsize(min(self._px(720), width), min(self._px(560), height))

        body = ttk.Frame(dialog, style="Guide.TFrame", padding=(22, 18, 22, 18))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        header = ttk.Frame(body, style="Guide.TFrame")
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="MCP 连接向导", style="GuideTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(
            header,
            text="一键打开配置页面",
            command=lambda: self._open_required_pages(
                find_tunnel_client(self.tunnel_client_var.get()) is not None
            ),
        ).grid(row=0, column=1, padx=(12, 0))
        ttk.Button(header, text="关闭", command=dialog.destroy).grid(row=0, column=2, padx=(8, 0))
        wrap = max(self._px(420), min(self._px(760), width - self._px(140)))
        ttk.Label(
            body,
            text="ChatGPT 网页端按 1 → 4 完成；其他支持本地 stdio 的客户端看第 5 页；Python/Node 与插件开发见附录。向导文字可拖选并用 Ctrl+C 复制。",
            style="Body.TLabel",
            wraplength=wrap,
        ).grid(row=1, column=0, sticky="w", pady=(3, 14))

        notebook = ttk.Notebook(body)
        notebook.grid(row=2, column=0, sticky="nsew")

        raw_client = self.tunnel_client_var.get()
        if self._is_runtime_client_path(raw_client):
            initial_client_status = "✗ 选错了 Runtime 内部组件；请重新下载完整包。"
        else:
            initial_client_status = f"✓ 已找到：{executable}" if executable else "尚未找到 tunnel-client.exe"
        client_status = _LocalizedStringVar(dialog, value=initial_client_status, language_getter=lambda: self._language)
        client_tab = self._guide_tab(
            notebook,
            "下载并解压官方客户端",
            (
                f"1. 点击“打开官方 Release”，展开 Assets，下载 {WINDOWS_X64_ASSET_PATTERN}。",
                "2. x64 在 Release 文件名中写作 amd64；绝大多数 Intel/AMD Windows 电脑都选它。",
                "3. 可同时下载 SHA256SUMS.txt 校验；把 ZIP 全部解压到固定目录，不要在压缩包里直接运行。",
                "4. 点击“选择已解压的 EXE”，只选准确名为 tunnel-client.exe 的主程序。",
            ),
            wrap,
            warnings_after_steps={
                1: "不要下载或选择 tunnel-client-runtime-*：它只是内部组件，不支持 init，必然配置失败。只下载完整的 tunnel-client-v<版本>-windows-amd64.zip。",
            },
        )
        notebook.add(client_tab, text=self._t("1  Windows x64 客户端"))
        ttk.Label(client_tab, textvariable=client_status, style="Body.TLabel", wraplength=wrap).pack(anchor="w", pady=(8, 6))
        client_buttons = ttk.Frame(client_tab, style="Guide.TFrame")
        client_buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(client_buttons, text="打开官方 Release", command=lambda: webbrowser.open(TUNNEL_RELEASE_URL)).pack(side="left")
        ttk.Button(client_buttons, text="打开推荐解压目录", command=self._open_recommended_client_dir).pack(side="left", padx=(8, 0))
        ttk.Button(
            client_buttons,
            text="选择已解压的 EXE",
            command=lambda: self._choose_client_from_guide(client_status),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            client_buttons,
            text="复制应下载的文件名",
            command=lambda: self._copy_text(WINDOWS_X64_ASSET_PATTERN, "Windows x64 文件名已复制。"),
        ).pack(side="left", padx=(8, 0))

        platform_tab = self._guide_tab(
            notebook,
            "Platform Tunnel 各项这样填",
            (
                "1. 点击 Create tunnel。Name：FolderBridge；Description：Local FolderBridge MCP for private workspace access。",
                "2. Organizations：个人账号保持 Personal；团队账号选实际管理此 Tunnel 的 Platform organization。",
                "3. ChatGPT workspaces：必须选将要创建 App 的目标工作区；个人账号通常选择列表中的唯一 workspace ID。",
                "4. 创建后复制 tunnel_ 开头的 Tunnel ID。运行账号至少需 Tunnels Read + Use；创建/修改还需 Manage。",
                "5. 打开 Runtime API Keys，在同一 Platform organization 创建 Key；创建者需 Tunnels Read + Use。它只填在 FolderBridge。",
            ),
            wrap,
            warnings_after_steps={
                3: "只关联需要访问此本地工作区的 Organization / ChatGPT workspace，不要无范围地多选。",
            },
        )
        notebook.add(platform_tab, text=self._t("2  Platform Tunnel"))
        platform_buttons = ttk.Frame(platform_tab, style="Guide.TFrame")
        platform_buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(platform_buttons, text="打开 Tunnel 设置", command=lambda: webbrowser.open(TUNNEL_SETTINGS_URL)).pack(side="left")
        ttk.Button(platform_buttons, text="创建 Runtime API Key", command=lambda: webbrowser.open(RUNTIME_KEYS_URL)).pack(side="left", padx=(8, 0))
        ttk.Button(platform_buttons, text="打开官方说明", command=lambda: webbrowser.open(DOCS_URL)).pack(side="left", padx=(8, 0))

        local_tab = self._guide_tab(
            notebook,
            "FolderBridge 主界面这样填",
            (
                f"1. 文件夹列表：逐个添加明确的工作区，最多 {MAX_WORKSPACES} 个；重复或父子重叠目录会被拒绝。全局权限首次使用保持“只读（推荐）”。",
                "2. tunnel-client：只选择完整包中准确名为 tunnel-client.exe 的主程序；不要选 tunnel-client-runtime-*。Profile 保持 folderbridge 即可。",
                "3. Tunnel ID：粘贴 Platform 中 tunnel_ 开头的 ID；Runtime API Key：粘贴控制面 Key（仅留内存，不保存）。",
                "4. 按需勾选一次“全局预授权”（测试/构建/EXE/APK/发布同步/GitHub），以后所有工作区继承；插件授权与本地 ComfyUI 在扩展与 Skills 页单独管理。“高级：自定义任务”通常保持关闭。点击“启动连接”，等待顶部状态变成“运行中”。",
                "5. 使用期间必须保持 FolderBridge 运行；若失败，点“诊断”并查看脱敏日志。",
            ),
            wrap,
        )
        notebook.add(local_tab, text=self._t("3  启动 FolderBridge"))
        local_buttons = ttk.Frame(local_tab, style="Guide.TFrame")
        local_buttons.pack(fill="x", pady=(10, 0))
        if looks_like_tunnel_id(tunnel_id):
            ttk.Button(
                local_buttons,
                text="复制当前 Tunnel ID",
                command=lambda: self._copy_text(tunnel_id, "Tunnel ID 已复制。"),
            ).pack(side="left")
        ttk.Label(
            local_buttons,
            text="当前已填写 Tunnel ID" if looks_like_tunnel_id(tunnel_id) else "当前还没有有效的 tunnel_ ID",
            style="Body.TLabel",
        ).pack(side="left", padx=(8, 0))

        chatgpt_tab = self._guide_tab(
            notebook,
            "ChatGPT 开发态 App：创建并在 Chat 中调用",
            (
                "1. 先在 ChatGPT 设置中启用开发者模式；团队工作区可能需要管理员授权。",
                "2. 打开 Plugins，点击 + 创建 App。Connection（连接方式）选择“隧道 / Tunnel”。",
                "3. Available Tunnel 选择同一个 Tunnel；若列表没有，粘贴 tunnel_ 开头的 ID，并回查 workspace 关联。",
                "4. Authentication（身份验证）选择“无身份验证 / No authentication”。确认风险提示后再创建。",
                "5. 创建后新建一个 Chat；点击输入框旁的 +，进入“更多 / More”，选择刚创建的 App。",
                f"6. 发送任务请求，例如：“{CHATGPT_INVOCATION_EXAMPLE}”。如 ChatGPT 显示工具确认，核对后再确认。FolderBridge 顶部必须保持“运行中”。",
            ),
            wrap,
            warnings_after_steps={
                4: "不要保留默认 OAuth，也不要把 https://tunnel-service... 地址当“服务器 URL”填写，否则会报 does not implement OAuth。",
            },
        )
        notebook.add(chatgpt_tab, text=self._t("4  ChatGPT 创建与调用"))
        chatgpt_buttons = ttk.Frame(chatgpt_tab, style="Guide.TFrame")
        chatgpt_buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(chatgpt_buttons, text="打开 ChatGPT Plugins", command=lambda: webbrowser.open(CHATGPT_PLUGINS_URL)).pack(side="left")
        ttk.Button(chatgpt_buttons, text="开发者模式说明", command=lambda: webbrowser.open(HELP_URL)).pack(side="left", padx=(8, 0))
        ttk.Button(
            chatgpt_buttons,
            text="复制 Chat 调用示例",
            command=lambda: self._copy_text(CHATGPT_INVOCATION_EXAMPLE, "ChatGPT 调用示例已复制。"),
        ).pack(side="left", padx=(8, 0))

        other_tab = self._guide_tab(
            notebook,
            "其他 MCP 客户端：优先直接连接 stdio",
            (
                "1. 兼容条件：客户端能启动本地程序，分别配置 command 与 args，并通过 stdin/stdout 使用 MCP 工具。",
                "2. 接入命令：FolderBridge.exe serve --workspace <路径1> --workspace <路径2> --read-only；每增加一个目录就重复一次 --workspace。通常由客户端自动启停，无需打开 GUI。",
                "3. 客户端使用 mcpServers 风格时复制 JSON；使用 mcp_servers 风格时复制 TOML；字段名仍以该客户端文档为准。",
                "4. 只支持远程 HTTP/SSE、网页或移动端且不能启动本地进程时，不能直接连接；需要该厂商的官方网关、Tunnel 或显式代理。",
                "5. 客户端是否弹出工具确认属于客户端行为。FolderBridge 仍强制文件夹边界、只读开关、哈希防冲突、全局能力白名单和逐工作区自定义任务批准。",
            ),
            wrap,
            warnings_after_steps={
                2: "首次接入保持只读。",
                5: "不要因为客户端显示了确认弹窗，就把它当成 FolderBridge 的唯一安全边界。",
            },
        )
        notebook.add(other_tab, text=self._t("5  其他 MCP 客户端"))
        other_buttons = ttk.Frame(other_tab, style="Guide.TFrame")
        other_buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(
            other_buttons,
            text="复制 JSON 配置",
            command=lambda: self._copy_client_config("json"),
        ).pack(side="left")
        ttk.Button(
            other_buttons,
            text="复制 TOML 配置",
            command=lambda: self._copy_client_config("toml"),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            other_buttons,
            text="复制 stdio 命令",
            command=lambda: self._copy_client_config("tunnel"),
        ).pack(side="left", padx=(8, 0))

        dependencies_tab = self._guide_tab(
            notebook,
            "可选开发 / 能力依赖：普通 EXE 用户无需安装",
            (
                "1. 只使用 FolderBridge.exe：无需另外安装 Python 或 Node.js。FolderBridge Windows 版是单文件应用并自带 Python runtime；连接 ChatGPT 网页版时只需另外准备 OpenAI 官方 tunnel-client.exe。",
                "2. 从源码运行、开发 FolderBridge 或重新封装 Windows EXE：推荐安装 Python 3.11 x64，并确保命令行可以执行 python --version。FolderBridge 当前 Windows Release 构建以 Python 3.11 为可复现基线。",
                "3. 重新封装 EXE 时使用独立虚拟环境：python -m venv .build-venv，然后用 .build-venv\\Scripts\\python.exe -m pip install -r packaging\\requirements-build.txt 安装构建依赖；普通 EXE 用户不需要这些步骤。",
                "4. 只有当某个工作区本身是 Node/npm 项目，且你希望调用它的 test/build 能力时，才安装 Node.js LTS；安装后用 node --version 与 npm --version 验证。不要为单纯运行 FolderBridge 安装 Node。",
                "5. FolderBridge 的 test/build/package capability 是授权和受限入口，不是包管理器：勾选 capability 不会自动安装 Python、Node、Gradle、编译器或项目依赖。缺少工具链时应按目标项目自己的文档安装。",
            ),
            wrap,
            warnings_after_steps={
                2: "不要把“Python 3.11”写成 FolderBridge.exe 的运行前置条件；它只适用于源码/开发/重打包等场景。",
                5: "只给可信项目开启会执行项目代码的 test/build/package 能力。",
            },
        )
        notebook.add(dependencies_tab, text=self._t("附录  Python / Node"))
        dependency_buttons = ttk.Frame(dependencies_tab, style="Guide.TFrame")
        dependency_buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(
            dependency_buttons,
            text="Python 官方 Windows 下载",
            command=lambda: webbrowser.open(PYTHON_WINDOWS_URL),
        ).pack(side="left")
        ttk.Button(
            dependency_buttons,
            text="Node.js 官方 LTS 下载",
            command=lambda: webbrowser.open(NODE_DOWNLOAD_URL),
        ).pack(side="left", padx=(8, 0))

        extension_tab = self._guide_tab(
            notebook,
            "FolderBridge Extension ABI v1",
            (
                "1. 每个插件是一个独立文件夹，至少包含 folderbridge-extension.json 与 plugin.py；插件安装后仍统一通过 extension(list/info/run) 调用，不会新增 MCP tool。",
                "2. manifest 必须声明精确权限、动作 input_schema、execution 和 workspace_adapter。外部插件按完整目录 SHA-256 + permissions 批准；文件或权限变化会自动失效。",
                "3. 需要适配项目时使用 workspace_adapter.mode=dynamic + detect.any_of/all_of。FolderBridge 每次调用都会重新检测，禁止靠安装时向每个工作区注入 .folderbridge.json task。",
                "4. 插件代码在独立子进程中运行，环境清理、超时和输出都有边界；这能隔离崩溃，但不是完整 OS 沙箱。不可信插件请放 VM/容器。",
                "5. 公开 action 要保持小而固定：不要把几十个测试、多阶段流水线或 run-all / verification-suite 之类总入口塞进一次前台调用。需要编排时拆成固定语义动作，由客户端按顺序调用；可额外提供只返回顺序的 verification-plan。",
                "6. 打开“扩展与 Skills”页；把插件放入用户插件目录后点“重新扫描”，勾选时会显示 hash 与权限并请求一次批准。之后可热加载/停用，无需重建 Connector。",
                "7. 下方“复制给 LLM 的插件开发指令”包含完整 ABI 速查，并要求 LLM 在资料不足时主动向用户索取/要求上传必要的 API 文档、脚本、workflow、示例文件或项目结构。",
            ),
            wrap,
            warnings_after_steps={
                4: "独立子进程不是安全容器。权限声明是 FolderBridge 的授权契约，不应被描述成能阻止恶意 Python 绕过操作系统权限。",
            },
        )
        notebook.add(extension_tab, text=self._t("附录  插件标准"))
        extension_buttons = ttk.Frame(extension_tab, style="Guide.TFrame")
        extension_buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(extension_buttons, text="打开插件目录", command=self._open_extension_folder).pack(side="left")
        ttk.Button(
            extension_buttons,
            text="复制标准格式",
            command=lambda: self._copy_text(EXTENSION_FORMAT_SUMMARY, "Extension ABI v1 标准格式已复制。"),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            extension_buttons,
            text="复制给 LLM 的插件开发指令",
            command=lambda: self._copy_text(EXTENSION_LLM_PROMPT, "LLM 插件开发指令已复制。"),
        ).pack(side="left", padx=(8, 0))

        self._localize_widget_tree(dialog)
        self._fit_guide_dialog(dialog, body)

    def _fit_guide_dialog(self, dialog: tk.Toplevel, body: ttk.Frame) -> None:
        dialog.update_idletasks()
        work_area = window_work_area(dialog)
        requested_size = (
            max(self._px(760), body.winfo_reqwidth() + self._px(8)),
            max(self._px(600), body.winfo_reqheight() + self._px(8)),
        )
        parent_rect = (
            self.root.winfo_rootx(),
            self.root.winfo_rooty(),
            self.root.winfo_width(),
            self.root.winfo_height(),
        )
        x, y, width, height = bounded_dialog_geometry(
            work_area,
            requested_size,
            parent_rect,
            min_size=(self._px(720), self._px(560)),
        )
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.minsize(min(self._px(720), width), min(self._px(560), height))

    def _guide_tab(
        self,
        notebook: ttk.Notebook,
        title: str,
        steps: tuple[str, ...],
        wrap: int,
        *,
        warnings_after_steps: dict[int, str] | None = None,
    ) -> ttk.Frame:
        warnings = warnings_after_steps or {}
        invalid_steps = sorted(step_number for step_number in warnings if not 1 <= step_number <= len(steps))
        if invalid_steps:
            raise ValueError(f"警告对应的步骤号不存在：{invalid_steps}")

        tab = ttk.Frame(notebook, style="Guide.TFrame", padding=(20, 18, 20, 18))
        guide_text = scrolledtext.ScrolledText(
            tab,
            wrap="word",
            width=max(40, wrap // max(1, self._px(8))),
            height=14,
            borderwidth=0,
            relief="flat",
            highlightthickness=0,
            background="#ffffff",
            foreground="#364157",
            insertbackground="#172033",
            selectbackground="#c7d7fe",
            selectforeground="#172033",
            cursor="xterm",
            exportselection=True,
            padx=0,
            pady=0,
        )
        guide_text.tag_configure(
            "title",
            foreground="#172033",
            font=self._font("card_title"),
            spacing3=self._px(12),
        )
        guide_text.tag_configure(
            "step",
            foreground="#364157",
            font=self._font("guide_step"),
            spacing3=self._px(9),
        )
        guide_text.tag_configure(
            "warning",
            background="#fff1f2",
            foreground="#b42318",
            font=self._font("guide_warning"),
            lmargin1=self._px(10),
            lmargin2=self._px(10),
            rmargin=self._px(10),
            spacing1=self._px(4),
            spacing3=self._px(8),
        )
        guide_text.insert("end", f"{self._t(title)}\n", "title")
        for step_number, step in enumerate(steps, start=1):
            guide_text.insert("end", f"{self._t(step)}\n", "step")
            warning = warnings.get(step_number, "").strip()
            if warning:
                guide_text.insert("end", f"{self._t(f'注意：{warning}')}\n", "warning")
        guide_text.configure(state="disabled")
        guide_text.bind("<Control-a>", self._select_all_guide_text)
        guide_text.bind("<Control-A>", self._select_all_guide_text)
        guide_text.pack(fill="both", expand=True)
        self._guide_text_widgets.append(guide_text)
        tab.guide_text = guide_text  # type: ignore[attr-defined]
        return tab

    @staticmethod
    def _select_all_guide_text(event: tk.Event[tk.Misc]) -> str:
        widget = event.widget
        if isinstance(widget, tk.Text):
            widget.tag_add("sel", "1.0", "end-1c")
            widget.mark_set("insert", "1.0")
            widget.see("insert")
        return "break"

    def _choose_client_from_guide(self, status: tk.StringVar) -> None:
        self._browse_tunnel_client()
        raw_client = self.tunnel_client_var.get()
        executable = find_tunnel_client(raw_client)
        if self._is_runtime_client_path(raw_client):
            status.set("✗ 选错了 Runtime 内部组件；请选择完整包中的 tunnel-client.exe。")
        else:
            status.set(f"✓ 已找到：{executable}" if executable else "尚未找到 tunnel-client.exe")

    def _open_recommended_client_dir(self) -> None:
        folder = recommended_client_directory()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                webbrowser.open(folder.as_uri())
            self._log(f"已打开推荐的官方客户端解压目录：{folder}")
        except OSError as exc:
            self._show_error(f"无法打开推荐目录：{exc}")

    def _copy_text(self, value: str, notice: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self._log(notice)

    def _copy_client_config(self, output_format: str) -> None:
        try:
            settings = self._settings_from_form()
            workspaces = settings.validate(require_tunnel_id=False)
            rendered = render_client_config(
                workspaces,
                settings.access_mode,
                settings.allow_tasks,
                output_format,
                settings.capabilities,
            )
        except LauncherError as exc:
            self._show_error(str(exc))
            return
        self._copy_text(rendered, f"已复制 {output_format.upper()} 本地 stdio 客户端配置。")

    def _open_required_pages(self, client_ready: bool) -> None:
        webbrowser.open(TUNNEL_SETTINGS_URL)
        if not client_ready:
            webbrowser.open(TUNNEL_RELEASE_URL)
        webbrowser.open(RUNTIME_KEYS_URL)
        webbrowser.open(CHATGPT_PLUGINS_URL)
        self._log("已打开 OpenAI Tunnel 设置、Runtime API Keys、官方客户端下载页（如需要）和 ChatGPT Plugins。")

    def _check_for_updates(self, *, automatic: bool) -> None:
        if self._closing or self._update_check_inflight:
            return
        self._update_check_inflight = True
        if hasattr(self, "update_button"):
            self.update_button.configure(state="disabled")
            self._set_widget_text(self.update_button, "检查中…")

        def worker() -> None:
            result = check_for_updates(__version__)
            self._queue_event("update-check", (result, bool(automatic)))

        threading.Thread(target=worker, name="folderbridge-update-check", daemon=True).start()

    def _show_release_link_dialog(self, title: str, message: str, url: str) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title(self._t(title))
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=(18, 16, 18, 16), style="Card.TFrame")
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text=self._t(message),
            style="Body.TLabel",
            justify="left",
            wraplength=self._px(560),
        ).pack(anchor="w")
        link_var = tk.StringVar(value=url)
        link_entry = tk.Entry(
            body,
            textvariable=link_var,
            state="readonly",
            readonlybackground="#ffffff",
            foreground="#2563eb",
            selectbackground="#c7d7fe",
            selectforeground="#172033",
            relief="flat",
            borderwidth=0,
            highlightthickness=self._px(1),
            highlightbackground="#c5cbd6",
            cursor="hand2",
            font=self._font("body"),
        )
        link_entry.pack(fill="x", pady=(10, 4), ipady=self._px(5))
        link_entry.bind("<Double-Button-1>", lambda _event: (webbrowser.open(url), "break")[1])
        link_entry.bind("<Return>", lambda _event: (webbrowser.open(url), "break")[1])
        ttk.Label(
            body,
            text=self._t("链接可选中并 Ctrl+C 复制；双击或按 Enter 可直接打开。"),
            style="Muted.TLabel",
        ).pack(anchor="w")
        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text=self._t("打开发布页"), command=lambda: webbrowser.open(url)).pack(side="left")
        ttk.Button(
            buttons,
            text=self._t("复制链接"),
            command=lambda: self._copy_text(url, "Release 链接已复制。"),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text=self._t("关闭"), command=dialog.destroy).pack(side="right")
        dialog.update_idletasks()
        width = max(self._px(620), dialog.winfo_reqwidth())
        height = max(self._px(180), dialog.winfo_reqheight())
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - width) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.grab_set()
        link_entry.focus_set()

    def _handle_update_check_result(self, result: UpdateCheckResult, *, automatic: bool) -> None:
        self._update_check_inflight = False
        if result.update_available and result.latest_version:
            self._known_update_version = result.latest_version
            if hasattr(self, "update_button"):
                self.update_button.configure(state="normal")
                self._set_widget_text(self.update_button, f"有更新 v{result.latest_version}")
            self._log(
                f"发现 FolderBridge 新版本 {result.latest_version}（当前 {result.current_version}）。Latest Release：{result.releases_url}"
            )
            self._show_release_link_dialog(
                "FolderBridge 有更新",
                f"发现新版本 {result.latest_version}，当前版本 {result.current_version}。",
                result.releases_url,
            )
            return

        self._known_update_version = None
        if hasattr(self, "update_button"):
            self.update_button.configure(state="normal")
            self._set_widget_text(self.update_button, "检查更新")
        if result.status == "current":
            if not automatic:
                self._show_release_link_dialog(
                    "FolderBridge 更新检查",
                    f"当前已是最新版本 {result.current_version}。",
                    result.releases_url,
                )
            return
        if not automatic:
            self._show_release_link_dialog(
                "FolderBridge 更新检查",
                "暂时无法检查更新。你仍可直接查看 Latest Release。",
                LATEST_RELEASES_URL,
            )

    def _queue_tunnel_output(self, text: str) -> None:
        safe = redact_text(str(text), (self._active_secret,))
        severity = classify_tunnel_output(safe)
        if severity is not None:
            self.flight_recorder.record("tunnel.output", severity=severity, text=safe)
        self._queue_event("log", safe)

    def _queue_event(self, kind: str, payload: object) -> None:
        if self._closing:
            return
        if kind == "log":
            payload = redact_text(str(payload), (self._active_secret,))
            try:
                self._log_events.put_nowait((kind, payload))
            except queue.Full:
                if not self._log_drop_reported:
                    self._log_drop_reported = True
                    self._queue_event("log-overflow", None)
            return
        if threading.get_ident() == self._ui_thread_id:
            # Current producers are workers. Keep any future UI caller nonblocking;
            # retry the same acknowledgement after the normal drain gets a turn.
            try:
                self.events.put_nowait((kind, payload))
            except queue.Full:
                self.root.after(10, lambda: self._queue_event(kind, payload))
            return
        while not self._closing:
            try:
                self.events.put((kind, payload), timeout=0.1)
                return
            except queue.Full:
                # Only background producers wait; shutdown can always release them.
                continue

    def _drain_events(self) -> None:
        if self._closing:
            return
        deadline = time.monotonic() + EVENT_DRAIN_SECONDS
        self._log_batch = []
        self._log_batch_chars = 0
        try:
            self._consume_sidebar_catalog()
            for _ in range(EVENT_DRAIN_MAX_EVENTS):
                if time.monotonic() >= deadline or self._log_batch_chars >= EVENT_DRAIN_MAX_LOG_CHARS:
                    break
                try:
                    kind, payload = self.events.get_nowait()
                except queue.Empty:
                    try:
                        kind, payload = self._log_events.get_nowait()
                    except queue.Empty:
                        break
                self._handle_event(kind, payload)
                if self._closing:
                    break
        finally:
            pending = self._log_batch
            self._log_batch = None
            self._log_batch_chars = 0
            try:
                if pending and not self._closing:
                    self._append_log_text("".join(pending))
            finally:
                if not self._closing:
                    backlogged = not self.events.empty() or not self._log_events.empty()
                    self.root.after(10 if backlogged else 120, self._drain_events)

    def _handle_event(self, kind: str, payload: object) -> None:
        if kind == "process-poll-result":
            self._handle_process_poll_result(payload)
        elif kind == "log-overflow":
            self._log("日志过多，已丢弃部分原始输出；连接与服务控制回执仍保留。")
        elif kind == "log":
            self._log(str(payload))
        elif kind == "configured":
            self.settings.configured_fingerprint = str(payload)
            self.store.save(self.settings)
            self._refresh_status_cards()
        elif kind == "started":
            self._last_exit_reported = None
            self._set_connection_state("unknown", int(payload))
            self._log(f"Tunnel 已启动（PID {payload}）。进程存活不等于端到端健康；正在等待结构化健康证据。")
        elif kind == "stopped":
            self._active_secret = ""
            self.api_key_var.set("")
            self._set_connection_state("stopped")
            self._log(f"连接已停止（退出码 {payload}）。")
        elif kind == "error":
            self._set_connection_state("error")
            self._show_error(redact_text(str(payload), (self._active_secret,)))
        elif kind == "notice":
            self._log(str(payload))
            self._show_info("FolderBridge MCP", str(payload))
        elif kind == "busy":
            self._set_busy(bool(payload))
        elif kind == "update-check":
            result, automatic = payload  # type: ignore[misc]
            if isinstance(result, UpdateCheckResult):
                self._handle_update_check_result(result, automatic=bool(automatic))
        elif kind == "managed-service-state":
            extension_id, service_action, raw_state = payload  # type: ignore[misc]
            extension_id = str(extension_id)
            previous = self._managed_service_states.get(extension_id)
            state = dict(raw_state)
            if service_action == "probe" and previous is not None:
                state = {**previous, **state}
            self._managed_service_states[extension_id] = state
            warning = str(state.get("warning") or "")
            if warning:
                self._log(warning)
            if state.get("started"):
                self._log(f"托管服务已启动：{extension_id}")
            elif state.get("stopped"):
                self._log(f"托管服务已停止：{extension_id}")
            if service_action == "probe" and state.get("probe_passed"):
                self._log("LLM Bridge 真实 JSON completion 验证通过（LIVE_PROBE_PASS）。")
                self._show_info(
                    "LLM Bridge 验证",
                    "LIVE_PROBE_PASS\n\n真实 /v1/chat/completions JSON probe 已通过。",
                )
            status_shape = (
                "online",
                "owned",
                "external",
                "install_root",
                "auto_start",
                "display_state",
                "ready",
                "active_requests",
                "max_parallel",
                "api_key",
                "installed_version",
                "live_version",
                "installed_sha256",
                "version_match",
                "detail",
            )
            state_changed = previous is None or any(previous.get(key) != state.get(key) for key in status_shape)
            if service_action == "status" and not state_changed:
                self._update_managed_service_status_label(extension_id)
            else:
                self._refresh_extension_sidebar()
        elif kind == "managed-service-idle":
            self._managed_service_busy.discard(str(payload))
            self._refresh_extension_sidebar()
        elif kind == "managed-service-probe-idle":
            self._managed_service_status_pending.discard(str(payload))
        elif kind == "managed-service-path-required":
            extension_id = str(payload)
            self._log("ComfyUI 尚未配置安装目录；自动启动会等待首次选择。请在“扩展与 Skills”页选择 Portable 或源码安装根目录。")
            if not self._sidebar_visible:
                self._toggle_extension_sidebar()
            self.root.after_idle(lambda eid=extension_id: self._prompt_managed_service_path(eid))
        elif kind == "managed-service-error":
            extension_id, message = payload  # type: ignore[misc]
            self._log(f"托管服务 {extension_id}：{message}（Tunnel 不受影响）")
            self._refresh_extension_sidebar()
        elif kind == "extension-install-complete":
            extension_id, name, version, sha256, raw_trust = payload  # type: ignore[misc]
            self._extension_install_busy = False
            if hasattr(self, "extension_install_button"):
                self.extension_install_button.configure(state="normal")
            extension_id = str(extension_id)
            trust = dict(raw_trust)
            self._managed_service_states.pop(extension_id, None)
            self._request_sidebar_catalog(invalidate=True)
            if trust.get("trusted"):
                approval = "当前 exact hash 与已有批准一致；原批准仍有效。"
            elif trust.get("approval_stale"):
                approval = "文件已更新，旧批准已失效；请在扩展页勾选该 Extension，核对新 exact hash 与权限后重新批准。"
            else:
                approval = "该 Extension 尚未批准；请在扩展页勾选并核对 exact hash 与权限后批准。"
            self._log(f"外源 Extension ZIP 已安装/更新：{name} {version} · SHA-256 {sha256}")
            self._show_info(
                "Extension 安装完成",
                f"{name} {version}\nID: {extension_id}\nSHA-256: {sha256}\n\n{approval}\n\n安装动作不会自动批准新代码，也不会按端口终止外部进程。",
            )
        elif kind == "extension-install-error":
            self._extension_install_busy = False
            if hasattr(self, "extension_install_button"):
                self.extension_install_button.configure(state="normal")
            self._show_error(f"Extension ZIP 安装/更新失败：{payload}")
        elif kind == "extension-refresh":
            self._request_sidebar_catalog(invalidate=True)
        elif kind == "shutdown-error":
            self._shutdown_in_progress = False
            self.exit_button.configure(state="normal")
            if not self.supervisor.desired_running():
                self.start_button.configure(state="normal")
            self._show_error(str(payload))
        elif kind == "shutdown-complete":
            self._finish_shutdown()
            return

    def _poll_process(self) -> None:
        if self._closing:
            return
        if (
            not self._process_poll_inflight
            and not self._busy
            and not self._shutdown_in_progress
            and self.supervisor.desired_running()
        ):
            self._process_poll_inflight = True
            epoch = self._process_poll_epoch

            def work() -> None:
                result: dict[str, object] = {"epoch": epoch}
                try:
                    result["generation_id"] = self.supervisor.current_generation_id()
                    # Reconciliation may write flight records. Health discovery
                    # scans JSONL files; neither belongs on the Tk event loop.
                    recovery = self.supervisor.reconcile()
                    generation = self.supervisor.current_generation_id()
                    result["generation_id"] = generation
                    health = None
                    if recovery is None and self.supervisor.desired_running():
                        health = self.supervisor.health_snapshot()
                    if recovery is not None and recovery.get("state") == "scheduled":
                        self.flight_recorder.record(
                            "tunnel.unexpected_exit", severity="error",
                            exit_code=recovery.get("exit_code"), pid=recovery.get("previous_pid"),
                        )
                    result.update(
                        generation_id=generation, recovery=recovery, health=health,
                        stale=generation != self.supervisor.current_generation_id(),
                    )
                except Exception as exc:
                    result["error"] = type(exc).__name__
                self._queue_event("process-poll-result", result)

            try:
                threading.Thread(target=work, name="folderbridge-process-poll", daemon=True).start()
            except RuntimeError:
                self._process_poll_inflight = False
                self._set_connection_state("unknown", self._connection_pid)
                if not self._process_poll_error_reported:
                    self._process_poll_error_reported = True
                    self._log("后台连接状态检查暂不可用；健康显示已退回未知，稍后继续检查。")
        self.root.after(500, self._poll_process)

    def _handle_process_poll_result(self, payload: object) -> None:
        self._process_poll_inflight = False
        if (
            not isinstance(payload, dict)
            or self._closing
            or self._shutdown_in_progress
            or payload.get("epoch") != self._process_poll_epoch
        ):
            return
        if payload.get("stale") or payload.get("generation_id") != self.supervisor.current_generation_id():
            return
        if payload.get("error"):
            if self.supervisor.desired_running() and self.supervisor.running():
                self._set_connection_state("unknown", self._connection_pid)
            else:
                self._set_connection_state("error")
            if not self._process_poll_error_reported:
                self._process_poll_error_reported = True
                self._log("后台连接状态检查失败；暂不显示为健康，稍后继续检查。")
            return
        self._process_poll_error_reported = False
        # The core still owns nonce/successful-call proof. The GUI only accepts
        # that snapshot for the same generation and unchanged user intent.
        recovery = payload.get("recovery")
        if recovery is not None:
            state = str(recovery.get("state") or "")
            if state == "scheduled":
                code = recovery.get("exit_code")
                previous_pid = recovery.get("previous_pid")
                attempt = recovery.get("attempt")
                delay = recovery.get("delay_seconds")
                self._last_exit_reported = int(code) if isinstance(code, int) else 0
                self._set_connection_state("recovering")
                self._log(
                    f"Tunnel 进程已退出（退出码 {code}）；将在 {delay} 秒后自动恢复"
                    f"（第 {attempt}/5 次）。"
                )
            elif state == "blocked":
                code = recovery.get("exit_code")
                proof = recovery.get("quiescence_proof")
                block_reason = recovery.get("block_reason")
                self._set_connection_state("error")
                if block_reason == "automatic-recovery-disabled":
                    self._log(
                        f"Tunnel 进程已退出（退出码 {code}）。当前安全策略不启用自动恢复；"
                        "为避免双 MCP 代际或重复执行，已转为人工诊断/重连。"
                        "上一代进行中请求的完成状态可能不确定。"
                    )
                else:
                    self._log(
                        f"Tunnel 进程已退出（退出码 {code}），但上一 MCP 代际无法证明已完全结束"
                        f"（{proof}）；为避免双代际或重复执行，已阻止自动恢复。"
                        "上一代进行中请求的完成状态可能不确定；请运行诊断后手动重连。"
                    )
            elif state == "restart_failed":
                attempt = recovery.get("attempt")
                delay = recovery.get("delay_seconds")
                self._set_connection_state("recovering")
                self._log(f"Tunnel 自动恢复启动失败；{delay} 秒后继续尝试（已尝试 {attempt}/5 次）。")
            elif state == "restarted":
                pid = recovery.get("pid")
                attempt = recovery.get("attempt")
                self._last_exit_reported = None
                self._set_connection_state("unknown", int(pid) if isinstance(pid, int) else None)
                self._log(
                    f"Tunnel 已自动恢复（PID {pid}，第 {attempt}/5 次）；新代际健康状态重新从未知开始。FolderBridge 未主动重放请求，"
                    "但上一 MCP 代际进行中请求的远端完成状态可能不确定；旧代际本地 Jobs 不会自动恢复。"
                )
            elif state == "stable":
                self._log("Tunnel 自动恢复后已稳定运行 60 秒；恢复预算已复位。")
            elif state == "exhausted":
                code = recovery.get("exit_code")
                self._active_secret = ""
                self.api_key_var.set("")
                self._set_connection_state("error")
                self._log(f"Tunnel 连续自动恢复已耗尽（最后退出码 {code}）。请运行诊断后手动重连。")
        if recovery is None and self.supervisor.desired_running() and self.supervisor.running():
            health = payload.get("health")
            if health is None:
                return
            health_state = {
                "healthy": "running",
                "ready_not_exercised": "ready_not_exercised",
                "degraded": "degraded",
                "unknown": "unknown",
            }.get(getattr(health, "summary", "unknown"), "unknown")
            self._set_connection_state(health_state, self._connection_pid)

    def _set_connection_state(self, state: str, pid: int | None = None) -> None:
        render_key = (state, pid, self._language, self._busy)
        if self._connection_render_key == render_key:
            return
        self._connection_render_key = render_key
        self._connection_state = state
        self._connection_pid = pid
        colors = {
            "stopped": "#98a2b3",
            "starting": "#f59e0b",
            "unknown": "#f59e0b",
            "ready_not_exercised": "#f59e0b",
            "running": "#16a34a",
            "recovering": "#f59e0b",
            "degraded": "#dc2626",
            "error": "#dc2626",
        }
        labels = {
            "stopped": "已停止",
            "starting": "启动中",
            "unknown": "运行中 · 健康未知",
            "ready_not_exercised": "就绪 · 未验证端到端",
            "running": "端到端健康",
            "recovering": "恢复中",
            "degraded": "运行中 · 健康降级",
            "error": "异常",
        }
        details = {
            "stopped": "点击启动后建立出站连接",
            "starting": "正在配置并执行官方诊断…",
            "unknown": f"Tunnel 进程 PID {pid} · 尚无端到端健康证明" if pid else "Tunnel 进程正在运行 · 尚无端到端健康证明",
            "ready_not_exercised": f"MCP 子进程已就绪 · PID {pid} · 端到端数据面尚未验证" if pid else "MCP 子进程已就绪 · 端到端数据面尚未验证",
            "running": f"端到端健康已由权威信号验证 · PID {pid}" if pid else "端到端健康已由权威信号验证",
            "recovering": "Tunnel 进程已退出 · 正在有界自动恢复",
            "degraded": "结构化健康信号异常 · 请查看日志并运行诊断",
            "error": "请查看日志并运行诊断",
        }
        self.status_dot.itemconfigure(self.status_dot_id, fill=colors[state])
        self.connection_text.set(labels[state])
        self.connection_detail.set(details[state])
        if state in {"unknown", "ready_not_exercised", "running", "recovering", "degraded"}:
            self._set_widget_text(self.start_button, "停止连接")
            self.start_button.configure(bg="#dc2626", activebackground="#b91c1c", state="normal")
            self._set_form_state(False)
        else:
            self._set_widget_text(self.start_button, "启动连接")
            self.start_button.configure(bg="#2563eb", activebackground="#1d4ed8")
            if not self._busy:
                self.start_button.configure(state="normal")
                self._set_form_state(True)

    def _set_busy(self, busy: bool, *, allow_stop: bool = True) -> None:
        self._busy = busy
        enabled = not busy and not self.supervisor.desired_running()
        for widget in (self.apply_button, self.doctor_button, self.copy_button):
            widget.configure(state="normal" if enabled else "disabled")
        self.guide_button.configure(state="normal")
        if busy:
            can_stop = allow_stop and self.supervisor.desired_running()
            self.start_button.configure(state="normal" if can_stop else "disabled")
            self._set_form_state(False)
        elif self.supervisor.desired_running():
            self.start_button.configure(state="normal")
            self._set_form_state(False)
        else:
            self.start_button.configure(state="normal")
            self._set_form_state(True)

    def _set_form_state(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (
            self.add_workspace_button,
            self.remove_workspace_button,
            self.client_entry,
            self.browse_client_button,
            self.profile_entry,
            self.tunnel_entry,
            self.key_entry,
            self.show_key_check,
            self.read_only_radio,
            self.read_write_radio,
            self.capability_select_all_button,
            self.capability_clear_button,
            *self.capability_checks,
            self.tasks_check,
        ):
            widget.configure(state=state)
        # Selecting an already-authorized workspace is read-only and must stay
        # possible while the Tunnel is running. Add/remove buttons remain
        # disabled above, but task registration can now select its target.
        self.workspace_tree.state(("!disabled",))

    def _log(self, text: str) -> None:
        clean = redact_text(self._t(text.rstrip()), (self._active_secret,))
        if not clean:
            return
        timestamp = time.strftime("%H:%M:%S")
        lines = clean.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        rendered = "\n".join(f"[{timestamp}] {line}" for line in lines) + "\n"
        if self._log_batch is not None:
            self._log_batch.append(rendered)
            self._log_batch_chars += len(rendered)
            return
        self._append_log_text(rendered)

    def _append_log_text(self, rendered: str) -> None:
        self.log.configure(state="normal")
        try:
            self.log.insert("end", rendered)
            current = int(self.log.index("end-1c").split(".")[0])
            if current > 2_000:
                self.log.delete("1.0", f"{current - 2_000 + 1}.0")
            current_chars = int((self.log.count("1.0", "end-1c", "chars") or (0,))[0])
            if current_chars > MAX_LOG_CHARS:
                # A line-count-only trim can leave a huge last line untouched.
                self.log.delete("1.0", f"1.0+{current_chars - MAX_LOG_CHARS}c")
            self.log.see("end")
        finally:
            self.log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self._log_drop_reported = False

    def _show_error(self, message: str) -> None:
        safe = redact_text(message, (self._active_secret,))
        self._log(f"错误：{safe}")
        messagebox.showerror("FolderBridge MCP", self._t(safe), parent=self.root)

    def _exit_application(self) -> None:
        self._shutdown_application()

    def _on_close(self) -> None:
        if not self._ask_yesno(
            "退出 FolderBridge MCP",
            "将先停止 FolderBridge 托管的插件服务和 Tunnel，然后退出。外部启动的软件不会被终止。",
        ):
            return
        self._shutdown_application()

    def _shutdown_application(self) -> None:
        if self._closing or self._shutdown_in_progress:
            return
        self._process_poll_epoch += 1
        try:
            settings = self._settings_from_form()
            self._save_form(settings)
        except (OSError, tk.TclError):
            pass

        # Also stop services this launcher has touched if a later display scan
        # finds their plugin disabled, changed, or removed.
        loaded_extension_ids = tuple(dict.fromkeys((
            *self._loaded_extension_ids(), *self._managed_service_states,
            *self._managed_service_busy, *self._managed_service_startup_attempted,
        )))
        self._shutdown_in_progress = True
        self.exit_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self._log("正在按已加载 Extension 顺序停止 FolderBridge 托管服务…")

        def work() -> None:
            service_results = self.managed_services.shutdown(loaded_extension_ids)
            failures = [result for result in service_results if result.get("error")]
            for result in service_results:
                warning = str(result.get("warning") or "")
                if warning:
                    self._queue_event("log", warning)
            if failures:
                rendered = "; ".join(
                    f"{item.get('service_id')}: {item.get('error')}" for item in failures
                )
                self._queue_event(
                    "shutdown-error",
                    f"托管插件服务未能可靠停止，FolderBridge 将保持打开：{rendered}",
                )
                return
            try:
                if self.supervisor.desired_running():
                    self._queue_event("log", "托管插件服务已处理完毕，正在关闭 Tunnel/MCP 进程树并取消自动恢复…")
                    self.supervisor.stop()
                if self.supervisor.running() or self.supervisor.desired_running():
                    raise RuntimeError("Tunnel/MCP 连接或自动恢复仍在运行")
            except Exception as exc:
                self._queue_event(
                    "shutdown-error",
                    f"连接进程未能可靠关闭，FolderBridge 将保持打开：{exc}",
                )
                return
            self._queue_event("shutdown-complete", None)

        threading.Thread(target=work, name="folderbridge-shutdown", daemon=True).start()

    def _finish_shutdown(self) -> None:
        self._log("FolderBridge 托管服务与 Tunnel/MCP 已安全关闭；外部启动的软件未被终止。")
        self._active_secret = ""
        self.api_key_var.set("")
        self._closing = True
        self._sidebar_catalog.close()
        self.root.destroy()


def main() -> int:
    enable_windows_dpi_awareness()
    root = tk.Tk()
    FolderBridgeLauncher(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
