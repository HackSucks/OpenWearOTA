"""Tkinter graphical interface for OpenWearOTA.

The GUI is intentionally standard-library only (tkinter/ttk) and runs all
BLE/async work on a background asyncio loop.  It is organised as a guided
workflow: Flash Watch -> 1 Find -> 2 Connect & Identify -> 3 Choose Firmware
-> 4 Flash, with reactive buttons, clear status badges and device pickers
shared between the Flash, UART and Inspector pages.
"""
from __future__ import annotations

import asyncio
import codecs
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except Exception as _tk_exc:  # pragma: no cover - surfaced on launch
    tk = None  # type: ignore
    _TK_IMPORT_ERROR = _tk_exc
else:
    _TK_IMPORT_ERROR = None

from . import __version__, ble
from .config import DEFAULTS, Config
from .detect import FAMILY_NAMES, FAMILY_SHORT, SDK_NOTES
from .firmware import FirmwareInfo, describe_firmware, inspect_firmware
from .platform_support import platform_summary, run_doctor
from .session import (
    DeviceReport,
    detect_device,
    flash_device,
    handover_and_reconnect,
    list_prebuilts,
)
from .uart import (
    NUS_RX, NUS_SERVICE, NUS_TX, UartBridge, detect_uart_service, parse_hex_input,
)

PALETTES = {
    "dark": {
        "bg": "#0e1117", "panel": "#161a23", "panel2": "#1f2430", "border": "#2b3242",
        "text": "#e8edf5", "muted": "#93a0b4", "accent": "#38bdf8", "accent_fg": "#06121c",
        "accent_dim": "#16465e", "ok": "#22c55e", "ok_bg": "#123524",
        "warn": "#f59e0b", "warn_bg": "#3a2a0d", "err": "#ef4444", "err_bg": "#3b1417",
        "sidebar": "#121620", "nav_active": "#1c3a4d", "nav_hover": "#1a2130",
        "header": "#121620", "input": "#1b212d", "disabled": "#596273",
    },
    "light": {
        "bg": "#f4f7fb", "panel": "#ffffff", "panel2": "#eef2f8", "border": "#d6dee9",
        "text": "#182230", "muted": "#5f6f85", "accent": "#0284c7", "accent_fg": "#ffffff",
        "accent_dim": "#bae6fd", "ok": "#15803d", "ok_bg": "#dcfce7",
        "warn": "#b45309", "warn_bg": "#fef3c7", "err": "#b91c1c", "err_bg": "#fee2e2",
        "sidebar": "#e9eff7", "nav_active": "#cfe8fb", "nav_hover": "#dde7f3",
        "header": "#ffffff", "input": "#ffffff", "disabled": "#8b98a9",
    },
}


class AsyncRunner:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="openwearota-async", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def stop(self) -> None:
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass


class ScrollFrame(tk.Frame):
    """Vertically scrollable container used for the Flash wizard page."""

    def __init__(self, parent, bg: str, **kwargs) -> None:
        super().__init__(parent, bg=bg, **kwargs)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.inner.bind("<MouseWheel>", self._on_wheel)

    def _on_inner_configure(self, _event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._window, width=event.width)

    def _on_wheel(self, event) -> None:
        step = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(step * 2, "units")


class Tooltip:
    def __init__(self, widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self._tip = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _event=None) -> None:
        if self._tip or not self.text:
            return
        x = self.widget.winfo_rootx() + 14
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.wm_geometry(f"+{x}+{y}")
        label = tk.Label(tip, text=self.text, justify="left", bg="#111827", fg="#f9fafb",
                         padx=8, pady=5, wraplength=320, font=("TkDefaultFont", 9))
        label.pack()
        self._tip = tip

    def _hide(self, _event=None) -> None:
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


class OpenWearOTAApp:
    def __init__(self, *, config: Optional[Config] = None, smoke_test: bool = False) -> None:
        if tk is None:  # pragma: no cover
            raise RuntimeError(f"Tkinter is not available: {_TK_IMPORT_ERROR}")
        self.cfg = config or Config()
        self.theme_name = "light" if str(self.cfg.get("gui_theme")) == "light" else "dark"
        self.C = PALETTES[self.theme_name]
        self.root = tk.Tk()
        self.root.title(f"OpenWearOTA {__version__}")
        self.root.geometry("1220x860")
        self.root.minsize(1000, 700)
        self.root.configure(bg=self.C["bg"])
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.events: queue.Queue = queue.Queue()
        self.runner = AsyncRunner()
        self.smoke_test = smoke_test
        self._closing = False
        self.busy: dict[str, bool] = {
            "scan": False, "detect": False, "flash": False,
            "uart": False, "inspect": False,
        }

        self.flash_client = None
        self.flash_report: Optional[DeviceReport] = None
        self.flash_fw_info: Optional[FirmwareInfo] = None
        self.flash_fw_path: Optional[Path] = None
        self.scan_results: list = []
        self.device_option_map: dict[str, str] = {}
        self.gatt_client = None
        self.uart_client = None
        self.uart_bridge: Optional[UartBridge] = None
        self.uart_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.inspect_data: list[dict] = []
        self.active_page = "flash"
        self._last_fw_mismatch: Optional[str] = None

        self._setup_style()
        self._build_ui()
        self._show_page("flash")
        self._pump_events()
        self._update_all_ui()
        self.root.after(150, self._post_startup_log)

    # ── styling ────────────────────────────────────────────────────────────
    def _setup_style(self) -> None:
        C = self.C
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=C["bg"], foreground=C["text"], fieldbackground=C["panel2"],
                        bordercolor=C["border"], darkcolor=C["bg"], lightcolor=C["bg"])
        style.configure("TFrame", background=C["bg"])
        style.configure("Card.TFrame", background=C["panel"])
        style.configure("TLabel", background=C["bg"], foreground=C["text"])
        style.configure("Muted.TLabel", background=C["bg"], foreground=C["muted"])
        style.configure("TButton", background=C["panel2"], foreground=C["text"], padding=(10, 5),
                        borderwidth=1, focusthickness=0)
        style.map("TButton",
                  background=[("disabled", C["panel2"]), ("active", C["border"])],
                  foreground=[("disabled", C["disabled"])])
        style.configure("Accent.TButton", background=C["accent"], foreground=C["accent_fg"],
                        padding=(14, 6), font=("TkDefaultFont", 10, "bold"), borderwidth=0)
        style.map("Accent.TButton",
                  background=[("disabled", C["panel2"]), ("active", C["accent"])],
                  foreground=[("disabled", C["disabled"]), ("active", C["accent_fg"])])
        style.configure("Danger.TButton", background="#b91c1c", foreground="#ffffff",
                        padding=(16, 7), font=("TkDefaultFont", 10, "bold"), borderwidth=0)
        style.map("Danger.TButton",
                  background=[("disabled", C["panel2"]), ("active", "#dc2626")],
                  foreground=[("disabled", C["disabled"])])
        style.configure("Treeview", background=C["panel"], fieldbackground=C["panel"],
                        foreground=C["text"], rowheight=25, bordercolor=C["border"], borderwidth=0)
        style.configure("Treeview.Heading", background=C["panel2"], foreground=C["muted"],
                        relief="flat", padding=(6, 4))
        style.map("Treeview", background=[("selected", C["accent_dim"])],
                  foreground=[("selected", C["text"])])
        style.configure("TEntry", fieldbackground=C["input"], foreground=C["text"],
                        insertcolor=C["text"], bordercolor=C["border"], lightcolor=C["border"],
                        darkcolor=C["input"], padding=5)
        style.map("TEntry", fieldbackground=[("disabled", C["panel2"])])
        style.configure("TCombobox", fieldbackground=C["input"], foreground=C["text"],
                        background=C["input"], arrowcolor=C["muted"], padding=4)
        style.map("TCombobox", fieldbackground=[("readonly", C["input"])],
                  foreground=[("readonly", C["text"])])
        style.configure("TCheckbutton", background=C["panel"], foreground=C["text"],
                        indicatorcolor=C["input"], indicatormargin=(0, 0, 6, 0))
        style.map("TCheckbutton",
                  background=[("active", C["panel"])],
                  indicatorcolor=[("selected", C["accent"]), ("active", C["border"])])
        style.configure("Vertical.TScrollbar", background=C["panel2"], troughcolor=C["bg"],
                        bordercolor=C["bg"], arrowcolor=C["muted"], lightcolor=C["panel2"],
                        darkcolor=C["panel2"], gripcount=0)
        style.map("Vertical.TScrollbar", background=[("active", C["border"])])
        style.configure("Horizontal.TScrollbar", background=C["panel2"], troughcolor=C["bg"],
                        bordercolor=C["bg"], arrowcolor=C["muted"], lightcolor=C["panel2"],
                        darkcolor=C["panel2"], gripcount=0)
        style.configure("Horizontal.TProgressbar", background=C["accent"], troughcolor=C["panel2"],
                        bordercolor=C["border"], lightcolor=C["accent"], darkcolor=C["accent"])

    # ── window shell ───────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        C = self.C
        # Status bar (packed first so it always stays at the very bottom).
        self.status_bar = tk.Frame(self.root, bg=C["header"])
        self.status_bar.pack(side=tk.BOTTOM, fill=tk.X)
        self.status_dot = tk.Label(self.status_bar, text="●", bg=C["header"], fg=C["accent"])
        self.status_dot.pack(side=tk.LEFT, padx=(12, 4), pady=4)
        self.status_var = tk.StringVar(value="Ready")
        tk.Label(self.status_bar, textvariable=self.status_var, bg=C["header"], fg=C["text"],
                 anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)
        info = platform_summary()
        tk.Label(self.status_bar, text=f"{info['system']} {info['machine']} · Python {info['python']}",
                 bg=C["header"], fg=C["muted"], padx=12).pack(side=tk.RIGHT)

        # Collapsible activity log directly above the status bar.
        self.log_dock = tk.Frame(self.root, bg=C["bg"])
        self.log_dock.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(0, 4))
        log_head = tk.Frame(self.log_dock, bg=C["bg"])
        log_head.pack(fill=tk.X)
        tk.Label(log_head, text="ACTIVITY LOG", bg=C["bg"], fg=C["muted"],
                 font=("TkDefaultFont", 8, "bold")).pack(side=tk.LEFT)
        self.log_toggle_btn = ttk.Button(log_head, text="Hide", width=6, command=self._toggle_log)
        self.log_toggle_btn.pack(side=tk.RIGHT)
        ttk.Button(log_head, text="Clear", width=6, command=self._clear_log).pack(side=tk.RIGHT, padx=(0, 6))
        self.log_body = tk.Frame(self.log_dock, bg=C["border"])
        self.log_text = tk.Text(self.log_body, height=5, bg=C["panel"], fg=C["text"],
                                insertbackground=C["text"], relief="flat", wrap="word",
                                state="disabled", font=("TkFixedFont", 9), padx=8, pady=5)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll = ttk.Scrollbar(self.log_body, orient=tk.VERTICAL, command=self.log_text.yview)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.tag_configure("ok", foreground=C["ok"])
        self.log_text.tag_configure("warn", foreground=C["warn"])
        self.log_text.tag_configure("err", foreground=C["err"])
        self.log_text.tag_configure("dim", foreground=C["muted"])
        self.log_text.tag_configure("accent", foreground=C["accent"])
        self.log_visible = False
        self.log_toggle_btn.configure(text="Show")

        # Header.
        header = tk.Frame(self.root, bg=C["header"], height=60)
        header.pack(side=tk.TOP, fill=tk.X)
        header.pack_propagate(False)
        brand = tk.Frame(header, bg=C["header"])
        brand.pack(side=tk.LEFT, padx=16, pady=8)
        tk.Label(brand, text="OpenWearOTA", bg=C["header"], fg=C["text"],
                 font=("TkDefaultFont", 16, "bold")).pack(side=tk.LEFT)
        tk.Label(brand, text=f"  v{__version__}", bg=C["header"], fg=C["accent"],
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT, pady=(5, 0))
        tk.Label(header, text="Re-purpose e-waste watches via OTA firmware updates",
                 bg=C["header"], fg=C["muted"]).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(header, text="Quick Guide", command=self._show_guide).pack(side=tk.RIGHT, padx=(6, 14), pady=10)

        # Body: sidebar + content pages.
        body = tk.Frame(self.root, bg=C["bg"])
        body.pack(fill=tk.BOTH, expand=True, padx=12, pady=(8, 4))
        self.sidebar = tk.Frame(body, bg=C["sidebar"], width=194)
        self.sidebar.pack(side=tk.LEFT, fill=tk.Y)
        self.sidebar.pack_propagate(False)
        tk.Label(self.sidebar, text="WORKSPACE", bg=C["sidebar"], fg=C["muted"],
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(fill=tk.X, padx=14, pady=(14, 6))
        self.nav_buttons: dict[str, tk.Button] = {}
        nav_items = [
            ("flash", "Flash Watch", "Guided OTA flashing"),
            ("uart", "UART Terminal", "BLE serial console"),
            ("inspector", "Device Inspector", "GATT & chip browser"),
            ("firmware", "Firmware Tools", "Offline file checks"),
            ("settings", "Settings", "Preferences & diagnostics"),
        ]
        for key, label, _hint in nav_items:
            btn = tk.Button(
                self.sidebar, text=f"  {label}", anchor="w", relief="flat", bd=0,
                highlightthickness=0, overrelief="flat", bg=C["sidebar"], fg=C["text"],
                activebackground=C["nav_hover"], activeforeground=C["text"],
                cursor="hand2", padx=10, pady=10,
                font=("TkDefaultFont", 10), command=lambda k=key: self._show_page(k),
            )
            btn.pack(fill=tk.X, padx=8, pady=2)
            self.nav_buttons[key] = btn

        side_bottom = tk.Frame(self.sidebar, bg=C["sidebar"])
        side_bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=12)
        tk.Label(side_bottom, text="CONNECTION", bg=C["sidebar"], fg=C["muted"],
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(fill=tk.X, pady=(0, 4))
        self.side_conn_var = tk.StringVar(value="No watch connected")
        self.side_conn_label = tk.Label(side_bottom, textvariable=self.side_conn_var, bg=C["sidebar"],
                                        fg=C["muted"], anchor="w", justify="left", wraplength=168)
        self.side_conn_label.pack(fill=tk.X)
        tk.Label(side_bottom, text="Use Quick Guide (top right)\nfor a step-by-step walkthrough.",
                 bg=C["sidebar"], fg=C["muted"], anchor="w", justify="left",
                 font=("TkDefaultFont", 8)).pack(fill=tk.X, pady=(10, 0))

        self.content = tk.Frame(body, bg=C["bg"])
        self.content.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))
        self.pages: dict[str, tk.Frame] = {}
        self._build_flash_page()
        self._build_uart_page()
        self._build_inspector_page()
        self._build_firmware_page()
        self._build_settings_page()

    def _show_page(self, name: str) -> None:
        if name not in self.pages:
            return
        for key, page in self.pages.items():
            if key == name:
                page.pack(fill=tk.BOTH, expand=True)
            else:
                page.pack_forget()
        self.active_page = name
        C = self.C
        for key, btn in self.nav_buttons.items():
            if key == name:
                btn.configure(bg=C["nav_active"], fg=C["text"], font=("TkDefaultFont", 10, "bold"))
            else:
                btn.configure(bg=C["sidebar"], fg=C["text"], font=("TkDefaultFont", 10))
        self._update_all_ui()

    def _page_title(self, parent, title: str, subtitle: str):
        frame = tk.Frame(parent, bg=self.C["bg"])
        frame.pack(fill=tk.X, pady=(0, 6))
        tk.Label(frame, text=title, bg=self.C["bg"], fg=self.C["text"],
                 font=("TkDefaultFont", 16, "bold")).pack(anchor="w")
        tk.Label(frame, text=subtitle, bg=self.C["bg"], fg=self.C["muted"],
                 justify="left", anchor="w").pack(anchor="w", pady=(2, 0))
        return frame

    def _card(self, parent, step: Optional[str] = None, title: str = "",
              subtitle: str = "", *, expand: bool = False):
        C = self.C
        border = tk.Frame(parent, bg=C["border"])
        border.pack(fill=tk.BOTH if expand else tk.X, expand=expand, pady=(0, 8))
        inner = tk.Frame(border, bg=C["panel"])
        inner.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
        body = tk.Frame(inner, bg=C["panel"])
        body.pack(fill=tk.BOTH, expand=True, padx=13, pady=9)
        head = tk.Frame(body, bg=C["panel"])
        head.pack(fill=tk.X, pady=(0, 6))
        if step:
            badge = tk.Label(head, text=step, bg=C["accent"], fg=C["accent_fg"],
                             font=("TkDefaultFont", 9, "bold"), width=3, pady=2)
            badge.pack(side=tk.LEFT, padx=(0, 9))
        titles = tk.Frame(head, bg=C["panel"])
        titles.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(titles, text=title, bg=C["panel"], fg=C["text"],
                 font=("TkDefaultFont", 11, "bold"), anchor="w").pack(anchor="w")
        if subtitle:
            tk.Label(titles, text=subtitle, bg=C["panel"], fg=C["muted"],
                     font=("TkDefaultFont", 9), anchor="w", justify="left").pack(anchor="w")
        return body, head

    def _badge(self, parent, text="", kind="neutral"):
        C = self.C
        colors = {
            "neutral": (C["panel2"], C["muted"]),
            "accent": (C["accent_dim"], C["text"]),
            "ok": (C["ok_bg"], C["ok"]),
            "warn": (C["warn_bg"], C["warn"]),
            "err": (C["err_bg"], C["err"]),
        }
        bg, fg = colors.get(kind, colors["neutral"])
        label = tk.Label(parent, text=text, bg=bg, fg=fg, padx=8, pady=2,
                         font=("TkDefaultFont", 8, "bold"))
        label.configure_badge = lambda t, k="neutral": label.configure(
            text=t, bg=colors.get(k, colors["neutral"])[0], fg=colors.get(k, colors["neutral"])[1]
        )
        return label

    def _toggle_log(self) -> None:
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_body.pack(fill=tk.X, pady=(4, 0))
            self.log_toggle_btn.configure(text="Hide")
        else:
            self.log_body.pack_forget()
            self.log_toggle_btn.configure(text="Show")

    def _show_guide(self) -> None:
        messagebox.showinfo(
            "OpenWearOTA Quick Guide",
            "Flash a watch in four steps:\n\n"
            "1. Flash Watch → Scan for nearby BLE devices and select your watch.\n"
            "2. Click Connect & Detect to identify the chipset and mode.\n"
            "3. Choose a valid .bin, .hex or .zip firmware file.\n"
            "4. Click Flash Firmware. The button unlocks only when every step is ready.\n\n"
            "If your watch is in normal app mode, keep 'Automatic handover' enabled — "
            "OpenWearOTA will send the enter-OTA command, rescan and reconnect.\n\n"
            "UART Terminal talks to custom/MicroPython firmware using Nordic NUS "
            "(or custom UUIDs under Advanced). Device Inspector dumps GATT services for "
            "unknown watches. Firmware Tools checks images offline.\n\n"
            "⚠ Flashing the wrong firmware can brick your watch. Always verify the chipset "
            "and firmware match.",
        )

    def _post_startup_log(self) -> None:
        info = platform_summary()
        self.log(f"OpenWearOTA v{__version__} ready · {info['system']} {info['machine']} "
                 f"· {info['address_kind']} addresses", "accent")
        self.log("Tip: start on Flash Watch → Scan → select a device → Connect & Detect.", "dim")

    # ── Flash page ─────────────────────────────────────────────────────────
    def _build_flash_page(self) -> None:
        C = self.C
        scroll = ScrollFrame(self.content, bg=C["bg"])
        page = scroll.inner
        self.pages["flash"] = scroll
        self._page_title(
            page, "Flash a watch",
            "Follow the four steps below. Each step unlocks the next; the Flash button "
            "turns on only when the watch and firmware are both validated.",
        )

        # Step 1: scan.
        body, head = self._card(
            page, "1", "Find your watch",
            "Scan for nearby BLE devices, then select your watch in the list.",
        )
        self.step1_badge = self._badge(head, "Waiting", "neutral")
        self.step1_badge.pack(side=tk.RIGHT)
        controls = tk.Frame(body, bg=C["panel"])
        controls.pack(fill=tk.X)
        self.scan_btn = ttk.Button(controls, text="Scan for watches", style="Accent.TButton",
                                   command=self._on_scan)
        self.scan_btn.pack(side=tk.LEFT)
        Tooltip(self.scan_btn, "Scan for nearby BLE devices. Keep your watch awake and close by.")
        tk.Label(controls, text="Duration (s)", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(16, 4))
        self.scan_timeout_var = tk.StringVar(value=str(self.cfg.get("scan_timeout")))
        self.scan_timeout_entry = ttk.Entry(controls, textvariable=self.scan_timeout_var, width=5)
        self.scan_timeout_entry.pack(side=tk.LEFT)
        tk.Label(controls, text="Name filter", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(14, 4))
        self.scan_filter_var = tk.StringVar()
        self.scan_filter_entry = ttk.Entry(controls, textvariable=self.scan_filter_var, width=15)
        self.scan_filter_entry.pack(side=tk.LEFT)
        self.scan_filter_entry.bind("<Return>", lambda _e: self._on_scan())

        self.device_empty_label = tk.Label(
            body, text="No devices scanned yet — click 'Scan for watches' to start.",
            bg=C["panel"], fg=C["muted"], anchor="w", pady=10,
        )
        self.device_empty_label.pack(fill=tk.X)
        tree_frame = tk.Frame(body, bg=C["border"])
        self.device_tree = ttk.Treeview(
            tree_frame, columns=("name", "address", "rssi"), show="headings",
            height=5, selectmode="browse",
        )
        for col, title, width in (("name", "Name", 310), ("address", "Address / UUID", 360),
                                  ("rssi", "Signal", 110)):
            self.device_tree.heading(col, text=title)
            self.device_tree.column(col, width=width, anchor="w" if col != "rssi" else "center")
        self.device_tree.pack(fill=tk.X, padx=1, pady=1)
        self.device_tree.bind("<<TreeviewSelect>>", self._on_device_selected)
        self.device_tree.bind("<Double-1>", lambda _e: self._on_detect())
        self.device_tree.bind("<Return>", lambda _e: self._on_detect())
        self._device_tree_frame = tree_frame

        # Step 2: connect & identify.
        body, head = self._card(
            page, "2", "Connect and identify the chipset",
            "Select a device above or paste its address / macOS UUID, then click Connect & Detect.",
        )
        self.step2_badge = self._badge(head, "Not connected", "neutral")
        self.step2_badge.pack(side=tk.RIGHT)
        conn_row = tk.Frame(body, bg=C["panel"])
        conn_row.pack(fill=tk.X)
        tk.Label(conn_row, text="Address", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        self.addr_var = tk.StringVar()
        self.addr_var.trace_add("write", lambda *_a: self._on_addr_var_changed())
        self.addr_entry = ttk.Entry(conn_row, textvariable=self.addr_var, width=32)
        self.addr_entry.pack(side=tk.LEFT)
        self.detect_btn = ttk.Button(conn_row, text="Connect & Detect", style="Accent.TButton",
                                     command=self._on_detect)
        self.detect_btn.pack(side=tk.LEFT, padx=(8, 0))
        Tooltip(self.detect_btn, "Connect to the watch and identify its chipset, mode and model ID.")
        self.disconnect_btn = ttk.Button(conn_row, text="Disconnect", command=self._on_disconnect)
        self.disconnect_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.selected_summary_var = tk.StringVar(value="No device selected yet.")
        tk.Label(body, textvariable=self.selected_summary_var, bg=C["panel"], fg=C["muted"],
                 anchor="w").pack(fill=tk.X, pady=(5, 0))

        info_panel = tk.Frame(body, bg=C["panel2"], padx=12, pady=9)
        info_panel.pack(fill=tk.X, pady=(8, 0))
        info_panel.columnconfigure(1, weight=1)
        self.chip_var = tk.StringVar(value="Not connected")
        self.mode_var = tk.StringVar(value="—")
        self.model_var = tk.StringVar(value="—")
        self.sdk_var = tk.StringVar(
            value="Chipset details will appear here after a successful connection."
        )
        for row, (label, var) in enumerate((
            ("Chipset", self.chip_var), ("Mode", self.mode_var), ("Model ID", self.model_var),
        )):
            tk.Label(info_panel, text=label, bg=C["panel2"], fg=C["muted"], anchor="w").grid(
                row=row, column=0, sticky="w", padx=(0, 14), pady=1)
            tk.Label(info_panel, textvariable=var, bg=C["panel2"], fg=C["text"], anchor="w",
                     font=("TkDefaultFont", 10, "bold" if row == 0 else "normal")).grid(
                row=row, column=1, sticky="w", pady=1)
        tk.Label(info_panel, textvariable=self.sdk_var, bg=C["panel2"], fg=C["muted"],
                 anchor="w", justify="left", wraplength=760).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(5, 0))

        # Step 3: firmware.
        body, head = self._card(
            page, "3", "Choose firmware",
            "Pick a .bin, .hex or .zip firmware image. It is checked offline for the detected chipset.",
        )
        self.step3_badge = self._badge(head, "No file", "neutral")
        self.step3_badge.pack(side=tk.RIGHT)
        fw_row = tk.Frame(body, bg=C["panel"])
        fw_row.pack(fill=tk.X)
        self.fw_browse_btn = ttk.Button(fw_row, text="Browse Firmware…", style="Accent.TButton",
                                        command=self._on_browse_firmware)
        self.fw_browse_btn.pack(side=tk.LEFT)
        self.fw_var = tk.StringVar()
        self.fw_entry = ttk.Entry(fw_row, textvariable=self.fw_var)
        self.fw_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 6))
        self.fw_entry.bind("<Return>", lambda _e: self._on_flash_fw_entry())
        self.fw_entry.bind("<FocusOut>", lambda _e: self._on_flash_fw_entry())
        self.fw_prebuilt_btn = ttk.Button(fw_row, text="Prebuilts", command=self._on_prebuilts)
        self.fw_prebuilt_btn.pack(side=tk.LEFT)
        self.fw_status_var = tk.StringVar(value="No firmware selected yet.")
        self.fw_status_label = tk.Label(body, textvariable=self.fw_status_var, bg=C["panel"],
                                        fg=C["muted"], anchor="w", justify="left",
                                        wraplength=820, font=("TkDefaultFont", 10, "bold"))
        self.fw_status_label.pack(fill=tk.X, pady=(7, 0))
        self.fw_detail_var = tk.StringVar(
            value="Click Browse Firmware to choose a file. Warnings and model-match details will appear here."
        )
        tk.Label(body, textvariable=self.fw_detail_var, bg=C["panel"], fg=C["muted"], anchor="w",
                 justify="left", wraplength=820).pack(fill=tk.X, pady=(3, 0))

        # Step 4: flash.
        body, head = self._card(
            page, "4", "Flash firmware",
            "Review the options, then start the OTA transfer. Keep the watch close and powered on.",
        )
        self.step4_badge = self._badge(head, "Locked", "neutral")
        self.step4_badge.pack(side=tk.RIGHT)
        opts = tk.Frame(body, bg=C["panel"])
        opts.pack(fill=tk.X)
        self.auto_handover_var = tk.BooleanVar(value=True)
        self.auto_handover_var.trace_add("write", lambda *_a: self._update_flash_ui())
        chk = ttk.Checkbutton(
            opts, text="Automatically hand over + reconnect if the watch is in app mode",
            variable=self.auto_handover_var,
        )
        chk.pack(side=tk.LEFT)
        self.verbose_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Verbose protocol log", variable=self.verbose_var).pack(
            side=tk.LEFT, padx=(18, 0))
        prog_row = tk.Frame(body, bg=C["panel"])
        prog_row.pack(fill=tk.X, pady=(10, 6))
        self.flash_progress = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.flash_progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.flash_progress_var = tk.StringVar(value="Idle")
        tk.Label(prog_row, textvariable=self.flash_progress_var, width=26, anchor="e",
                 bg=C["panel"], fg=C["muted"]).pack(side=tk.RIGHT, padx=(10, 0))
        action_row = tk.Frame(body, bg=C["panel"])
        action_row.pack(fill=tk.X, pady=(2, 0))
        self.flash_hint_var = tk.StringVar(value="Connect a watch and choose firmware to unlock flashing.")
        self.flash_hint_label = tk.Label(action_row, textvariable=self.flash_hint_var, bg=C["panel"],
                                         fg=C["muted"], anchor="w", justify="left", wraplength=650)
        self.flash_hint_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.flash_btn = ttk.Button(action_row, text="Flash Firmware", style="Danger.TButton",
                                    command=self._on_flash)
        self.flash_btn.pack(side=tk.RIGHT)
        Tooltip(self.flash_btn, "Write the selected firmware to the watch over BLE OTA. "
                                "Only enabled when all four steps are complete.")
        self.flash_result_var = tk.StringVar(value="")
        self.flash_result_label = tk.Label(body, textvariable=self.flash_result_var, bg=C["panel"],
                                           fg=C["muted"], anchor="w", justify="left",
                                           wraplength=820, font=("TkDefaultFont", 10, "bold"))
        self.flash_result_label.pack(fill=tk.X, pady=(7, 0))
        tk.Label(body, text="⚠ Wrong firmware can brick the watch. OpenWearOTA validates what it "
                            "can, but you are responsible for choosing an image built for this chipset.",
                 bg=C["panel"], fg=C["warn"], anchor="w", justify="left",
                 wraplength=820, font=("TkDefaultFont", 9)).pack(fill=tk.X, pady=(4, 0))

    def _on_addr_var_changed(self) -> None:
        self._update_flash_ui()

    def _on_device_selected(self, _event=None) -> None:
        sel = self.device_tree.selection()
        if not sel:
            return
        try:
            idx = int(sel[0])
        except ValueError:
            return
        if 0 <= idx < len(self.scan_results):
            dev = self.scan_results[idx]
            self.addr_var.set(dev.address)
            self.flash_selected_name = dev.label
        self._update_flash_ui()

    def _on_flash_fw_entry(self) -> None:
        raw = self.fw_var.get().strip()
        if not raw:
            self.flash_fw_path = None
            self.flash_fw_info = None
            self.fw_status_var.set("No firmware selected yet.")
            self.fw_status_label.configure(fg=self.C["muted"])
            self.fw_detail_var.set(
                "Click Browse Firmware to choose a file. Warnings and model-match details will appear here."
            )
            self._update_flash_ui()
            return
        p = Path(raw).expanduser()
        if not p.is_file():
            self.flash_fw_path = None
            self.flash_fw_info = None
            self.fw_status_var.set(f"✗ File not found: {p}")
            self.fw_status_label.configure(fg=self.C["err"])
            self.fw_detail_var.set("Check the path or use Browse Firmware.")
            self._update_flash_ui()
            return
        if self.flash_fw_path != p or self.flash_fw_info is None:
            self._validate_flash_firmware(p)

    def _validate_flash_firmware(self, path: Optional[Path] = None) -> None:
        C = self.C
        raw = str(path) if path is not None else self.fw_var.get().strip()
        if not raw:
            self.flash_fw_path = None
            self.flash_fw_info = None
            self._last_fw_mismatch = None
            self.fw_status_var.set("No firmware selected yet.")
            self.fw_status_label.configure(fg=C["muted"])
            self.fw_detail_var.set(
                "Click Browse Firmware to choose a file. Warnings and model-match details will appear here."
            )
            self._update_flash_ui()
            return
        p = Path(raw).expanduser()
        if not p.is_file():
            self.flash_fw_path = None
            self.flash_fw_info = None
            self._last_fw_mismatch = None
            self.fw_status_var.set(f"✗ File not found: {p}")
            self.fw_status_label.configure(fg=C["err"])
            self.fw_detail_var.set("Check the path or click Browse Firmware.")
            self._update_flash_ui()
            return
        family = self.flash_report.family if self.flash_report else None
        info = inspect_firmware(p, family)
        self.flash_fw_path = p
        self.flash_fw_info = info
        self.fw_var.set(str(p))
        mismatch = None
        if (
            family == "telink" and self.flash_report and self.flash_report.chip_id
            and info.metadata.get("telink_version")
            and info.metadata["telink_version"].upper() != self.flash_report.chip_id.upper()
        ):
            mismatch = (
                f"MODEL MISMATCH: watch reports {self.flash_report.chip_id}, firmware reports "
                f"{info.metadata['telink_version']} — flashing may brick the device!"
            )
        self._last_fw_mismatch = mismatch
        if info.errors:
            self.fw_status_var.set("✗ " + "; ".join(info.errors))
            self.fw_status_label.configure(fg=C["err"])
            self.fw_detail_var.set("Fix the firmware file or choose another image before flashing.")
        else:
            extras = []
            md = info.metadata
            if md.get("telink_version"):
                extras.append(f"Telink version {md['telink_version']}")
            if md.get("slb_res_addr"):
                extras.append(f"SLB resource address {md['slb_res_addr']:#010x}")
            if md.get("slots"):
                extras.append("slots: " + ", ".join(f"{k}={v}B" for k, v in md["slots"].items()))
            if md.get("realsil_header"):
                extras.append(f"Realsil signature {md['realsil_header']['signature']:#06x}")
            self.fw_status_var.set(
                f"✓ {p.name} — {info.size} bytes ({info.size / 1024:.1f} KiB), {info.kind}"
            )
            if mismatch:
                self.fw_status_label.configure(fg=C["err"])
            elif info.warnings:
                self.fw_status_label.configure(fg=C["warn"])
            else:
                self.fw_status_label.configure(fg=C["ok"])
            notes = list(extras)
            notes.extend(info.warnings)
            if mismatch:
                notes.insert(0, mismatch)
            self.fw_detail_var.set(" · ".join(notes) if notes else "No warnings — image looks valid.")
        self._update_flash_ui()

    def _set_step_badge(self, badge, text: str, kind: str) -> None:
        try:
            badge.configure_badge(text, kind)
        except Exception:
            pass

    def _apply_report(self, report: Optional[DeviceReport]) -> None:
        C = self.C
        if report is None:
            self.flash_report = None
            self.chip_var.set("Not connected")
            self.mode_var.set("—")
            self.model_var.set("—")
            self.sdk_var.set("Chipset details will appear here after a successful connection.")
            self._set_step_badge(self.step2_badge, "Not connected", "neutral")
            self.side_conn_var.set("No watch connected")
            self.side_conn_label.configure(fg=C["muted"])
            if self.fw_var.get().strip():
                self._validate_flash_firmware()
            else:
                self._update_flash_ui()
            return

        self.flash_report = report
        needs_handover = (
            (report.family == "shb_slb" and report.mode == "SHB_APP")
            or (report.family == "realsil" and report.mode == "APP")
        )
        if report.family is None:
            badge_text, badge_kind = "Unsupported", "err"
        elif needs_handover:
            badge_text, badge_kind = "Handover needed", "warn"
        elif report.family == "onmicro":
            badge_text, badge_kind = "Partial support", "warn"
        else:
            badge_text, badge_kind = "Supported", "ok"
        self.chip_var.set(report.family_name)
        self.mode_var.set(report.mode or "—")
        self.model_var.set(report.chip_id or "—")
        note = SDK_NOTES.get(report.family, "")
        extra = " ".join(report.notes)
        self.sdk_var.set((note + (" " if note and extra else "") + extra).strip())
        self._set_step_badge(self.step2_badge, badge_text, badge_kind)
        label = report.name or report.address or "Watch"
        self.side_conn_var.set(f"{label}\n{report.short_family} · {report.mode or '?'}")
        self.side_conn_label.configure(fg=C["ok"] if report.family else C["warn"])
        self.post("log", f"[*] Connected & detected: {report.family_name} "
                        f"(mode: {report.mode or '?'})", "accent")
        if report.chip_id:
            self.post("log", f"[*] Model ID: {report.chip_id}")
        for n in report.notes:
            self.post("log", f"[!] {n}", "warn")
        if report.family is None:
            for svc in report.gatt:
                self.post("log", f"    Service {svc['uuid']}")
                for char in svc.get("characteristics", []):
                    self.post("log", f"      Char    {char['uuid']} "
                                     f"[{', '.join(char.get('properties', []))}]")
        # Re-validate firmware now that the chipset is known.
        if self.fw_var.get().strip():
            self._validate_flash_firmware()
        else:
            self._update_flash_ui()

    def _update_flash_ui(self) -> None:
        if not hasattr(self, "flash_btn"):
            return
        C = self.C
        busy_any = any(self.busy.values())
        scan_busy = self.busy["scan"]
        detect_busy = self.busy["detect"]
        flash_busy = self.busy["flash"]
        addr = self.addr_var.get().strip()
        connected = self.flash_client is not None
        report = self.flash_report
        info = self.flash_fw_info
        needs_handover = bool(report and (
            (report.family == "shb_slb" and report.mode == "SHB_APP")
            or (report.family == "realsil" and report.mode == "APP")
        ))
        auto_handover = bool(self.auto_handover_var.get())

        # Step 1 badge.
        if scan_busy:
            self._set_step_badge(self.step1_badge, "Scanning…", "accent")
        elif self.scan_results:
            self._set_step_badge(self.step1_badge, f"{len(self.scan_results)} found", "ok")
        else:
            self._set_step_badge(self.step1_badge, "Waiting", "neutral")

        # Step 2 badge + selected summary.
        if detect_busy:
            self._set_step_badge(self.step2_badge, "Connecting…", "accent")
        elif connected and report:
            if report.family is None:
                self._set_step_badge(self.step2_badge, "Unsupported", "err")
            elif needs_handover:
                self._set_step_badge(self.step2_badge, "Handover needed", "warn")
            elif report.family == "onmicro":
                self._set_step_badge(self.step2_badge, "Partial support", "warn")
            else:
                self._set_step_badge(self.step2_badge, "Identified", "ok")
        elif connected:
            self._set_step_badge(self.step2_badge, "Connected", "accent")
        else:
            self._set_step_badge(self.step2_badge, "Not connected", "neutral")
        if connected and report:
            self.selected_summary_var.set(
                f"Connected to {report.name or report.address or addr or 'watch'} — "
                f"{report.short_family} · mode {report.mode or '?'}"
            )
        elif addr:
            self.selected_summary_var.set(f"Selected address: {addr} — click Connect & Detect.")
        else:
            self.selected_summary_var.set("No device selected yet — pick one from the list above.")

        # Step 3 badge.
        if info is not None and info.errors:
            self._set_step_badge(self.step3_badge, "Invalid file", "err")
        elif info is not None and info.ok:
            if self._last_fw_mismatch:
                self._set_step_badge(self.step3_badge, "Model mismatch", "err")
            elif info.warnings:
                self._set_step_badge(self.step3_badge, "Check warnings", "warn")
            else:
                self._set_step_badge(self.step3_badge, "Valid", "ok")
        elif self.fw_var.get().strip():
            self._set_step_badge(self.step3_badge, "Not checked", "warn")
        else:
            self._set_step_badge(self.step3_badge, "No file", "neutral")

        # Readiness of step 4.
        ready = bool(
            connected and report and report.family and info and info.ok
            and not busy_any and (not needs_handover or auto_handover)
        )
        if flash_busy:
            self._set_step_badge(self.step4_badge, "Flashing…", "accent")
        elif needs_handover and not auto_handover:
            self._set_step_badge(self.step4_badge, "Handover off", "warn")
        elif ready:
            self._set_step_badge(self.step4_badge, "Ready", "ok")
        else:
            self._set_step_badge(self.step4_badge, "Locked", "neutral")

        # Button states.
        def state(enabled: bool) -> str:
            return tk.NORMAL if enabled else tk.DISABLED

        self.scan_btn.configure(state=state(not (scan_busy or detect_busy or flash_busy)))
        self.scan_timeout_entry.configure(state=state(not scan_busy))
        self.scan_filter_entry.configure(state=state(not scan_busy))
        self.detect_btn.configure(
            state=state(bool(addr) and not busy_any),
            text="Connecting…" if detect_busy else "Connect & Detect",
        )
        self.addr_entry.configure(state=state(not (detect_busy or flash_busy)))
        self.disconnect_btn.configure(state=state(connected and not busy_any))
        self.fw_browse_btn.configure(state=state(not (detect_busy or flash_busy)))
        self.fw_prebuilt_btn.configure(state=state(not (detect_busy or flash_busy)))
        self.fw_entry.configure(state=state(not (detect_busy or flash_busy)))
        self.flash_btn.configure(state=state(ready), text="Flashing…" if flash_busy else "Flash Firmware")

        if not connected:
            hint = "Connect and detect a watch first (step 2)."
        elif not report or report.family is None:
            hint = "This watch's chipset is not supported — try another device."
        elif flash_busy:
            hint = "Flashing in progress — do not move the watch away from the adapter."
        elif not info or not info.ok:
            hint = "Choose a valid firmware file in step 3."
        elif needs_handover and not auto_handover:
            hint = "This watch is in app mode — enable automatic handover above to continue."
        elif self._last_fw_mismatch:
            hint = "Ready, but the firmware model does not match the watch — check the warning above."
        else:
            hint = f"Ready to flash {info.path.name} to the {report.short_family} watch."
        self.flash_hint_var.set(hint)
        self.flash_hint_label.configure(fg=C["warn"] if (ready and self._last_fw_mismatch) else C["muted"])

    def _set_flash_result(self, text: str, kind: str = "muted") -> None:
        self.flash_result_var.set(text)
        self.flash_result_label.configure(fg=self.C.get(kind, self.C["muted"]))

    def _update_all_ui(self) -> None:
        self._update_flash_ui()
        for name in ("_update_uart_ui", "_update_inspector_ui", "_update_fwtab_ui"):
            fn = getattr(self, name, None)
            if fn is not None:
                fn()

    # ── task helpers ───────────────────────────────────────────────────────
    def _launch(self, kind: str, coro) -> None:
        self.busy[kind] = True
        self._update_all_ui()
        fut = asyncio.run_coroutine_threadsafe(coro, self.runner.loop)

        def _done(f):
            try:
                exc = f.exception()
            except Exception as e:  # cancelled etc.
                exc = e
            self.post("task_finished", kind, str(exc) if exc is not None else None)

        fut.add_done_callback(_done)

    def _selected_tree_address(self) -> str:
        sel = self.device_tree.selection()
        if sel:
            try:
                idx = int(sel[0])
                if 0 <= idx < len(self.scan_results):
                    return self.scan_results[idx].address
            except ValueError:
                pass
        return self.addr_var.get().strip()

    def _device_label_to_address(self, value: str) -> str:
        value = value.strip()
        if value in self.device_option_map:
            return self.device_option_map[value]
        if " — " in value:
            return value.rsplit(" — ", 1)[1].strip()
        return value

    # ── Flash actions ──────────────────────────────────────────────────────
    def _on_scan(self) -> None:
        if self.busy["scan"]:
            return
        try:
            timeout = max(1.0, float(self.scan_timeout_var.get()))
        except ValueError:
            timeout = float(self.cfg.get("scan_timeout"))
            self.scan_timeout_var.set(str(timeout))
        name_filter = self.scan_filter_var.get().strip() or None
        self.post("status", f"Scanning for BLE devices ({timeout:g}s)…", "accent")
        self.post("log", f"[*] Scanning BLE devices for {timeout:g}s…", "accent")
        self.device_empty_label.configure(text="Scanning for nearby watches…")

        async def work():
            try:
                results = await ble.scan_devices(timeout=timeout, name_filter=name_filter)
            except Exception as exc:
                self.post("error", f"Scan failed: {exc}")
                self.post("scan_done", [])
                return
            self.post("scan_done", results)

        self._launch("scan", work())

    def _populate_device_combos(self) -> None:
        values = [f"{d.label} — {d.address}" for d in self.scan_results]
        self.device_option_map = {
            f"{d.label} — {d.address}": d.address for d in self.scan_results
        }
        if hasattr(self, "uart_device_combo"):
            self.uart_device_combo.configure(values=values)
            if values and not self.uart_device_var.get().strip():
                self.uart_device_var.set(values[0])
        if hasattr(self, "inspect_device_combo"):
            self.inspect_device_combo.configure(values=values)
            if values and not self.inspect_device_var.get().strip():
                self.inspect_device_var.set(values[0])

    def _on_scan_done(self, results: list) -> None:
        self.scan_results = list(results)
        for item in self.device_tree.get_children():
            self.device_tree.delete(item)
        if results:
            self.device_empty_label.pack_forget()
            if not self._device_tree_frame.winfo_ismapped():
                self._device_tree_frame.pack(fill=tk.X, pady=(6, 0))
            for idx, dev in enumerate(self.scan_results):
                self.device_tree.insert(
                    "", "end", iid=str(idx),
                    values=(dev.label, dev.address, f"{dev.rssi} dBm"),
                )
            self.device_tree.selection_set("0")
            self.device_tree.focus("0")
            self._on_device_selected()
            self.post("log", f"[✓] Scan finished: {len(results)} device(s) found.", "ok")
            self.post("status", f"Found {len(results)} device(s) — select one and click Connect & Detect.", "ok")
        else:
            self._device_tree_frame.pack_forget()
            self.device_empty_label.configure(
                text="No devices found. Keep the watch awake and nearby, then scan again."
            )
            self.device_empty_label.pack(fill=tk.X, pady=(10, 0))
            self.post("log", "[!] No BLE devices found.", "warn")
            self.post("status", "No devices found", "warn")
        self._populate_device_combos()
        self._update_all_ui()

    def _on_detect(self) -> None:
        if any(self.busy.values()):
            return
        address = self._selected_tree_address()
        if not address:
            messagebox.showwarning(
                "OpenWearOTA", "Select a watch from the list or enter its address in step 2 first."
            )
            return
        self.addr_var.set(address)
        name = getattr(self, "flash_selected_name", "")
        if not name:
            for dev in self.scan_results:
                if dev.address == address:
                    name = dev.label
                    break
        self.post("status", f"Connecting to {address}…", "accent")

        async def work():
            log_fn = lambda m: self.post("log", f"  {m}")
            if self.flash_client is not None:
                await ble.safe_disconnect(self.flash_client)
                self.flash_client = None
                self.flash_report = None
            self.post("log", f"[*] Connecting to {address}…", "accent")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                self.post("detect_done", None)
                self.post("status", "Connection failed", "err")
                return
            self.flash_client = client
            try:
                report = await detect_device(client, address=address, name=name, log=log_fn)
            except Exception as exc:
                self.post("error", f"Detection failed: {exc}")
                await ble.safe_disconnect(client)
                self.flash_client = None
                self.flash_report = None
                self.post("detect_done", None)
                self.post("status", "Detection failed", "err")
                return
            self.flash_report = report
            self.post("detect_done", report)
            if report.family is None:
                self.post("status", "Unsupported device — see GATT dump in the log", "warn")
            else:
                self.post("status", f"Detected {report.short_family} ({report.mode or '?'})", "ok")

        self._launch("detect", work())

    def _on_disconnect(self) -> None:
        if self.flash_client is None or any(self.busy.values()):
            return
        self.post("status", "Disconnecting…", "accent")

        async def work():
            if self.flash_client is not None:
                await ble.safe_disconnect(self.flash_client)
                self.flash_client = None
            self.flash_report = None
            self.post("detect_done", None)
            self.post("log", "[*] Disconnected from watch.", "dim")
            self.post("status", "Disconnected", "muted")

        self._launch("detect", work())

    def _on_browse_firmware(self) -> None:
        path = filedialog.askopenfilename(
            title="Select firmware file",
            filetypes=[("Firmware images", "*.bin *.hex *.hex4 *.hex16 *.zip"),
                       ("All files", "*.*")],
        )
        if path:
            self.fw_var.set(path)
            self._validate_flash_firmware(Path(path))

    def _on_prebuilts(self) -> None:
        family = self.flash_report.family if self.flash_report else None
        items = list_prebuilts(family)
        if not items:
            messagebox.showinfo(
                "OpenWearOTA",
                "No prebuilt firmware files found.\n\nAdd .bin/.hex/.zip files under a "
                "'prebuilts/' folder or set OPENWEAROTA_PREBUILTS.",
            )
            self.log("[*] No prebuilt firmware files found.", "dim")
            return
        self._pick_file_from_list(items, title="Prebuilt firmware")

    def _pick_file_from_list(self, items: list[Path], *, title: str = "Choose firmware",
                             on_pick: Optional[Callable[[Path], None]] = None) -> None:
        C = self.C
        picker = tk.Toplevel(self.root)
        picker.title(title)
        picker.configure(bg=C["bg"])
        picker.geometry("760x400")
        picker.transient(self.root)
        tk.Label(picker, text=f"{len(items)} firmware file(s) available — double-click or select one.",
                 bg=C["bg"], fg=C["muted"], anchor="w").pack(fill=tk.X, padx=12, pady=(10, 4))
        frame = tk.Frame(picker, bg=C["border"])
        frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=4)
        tree = ttk.Treeview(frame, columns=("name", "folder"), show="headings", selectmode="browse")
        tree.heading("name", text="File")
        tree.heading("folder", text="Location")
        tree.column("name", width=300, anchor="w")
        tree.column("folder", width=430, anchor="w")
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=1, pady=1)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        tree.configure(yscrollcommand=scroll.set)
        for idx, p in enumerate(items):
            tree.insert("", "end", iid=str(idx), values=(p.name, str(p.parent)))
        if items:
            tree.selection_set("0")
            tree.focus("0")

        def choose(_event=None):
            sel = tree.selection()
            if not sel:
                return
            p = items[int(sel[0])]
            picker.destroy()
            if on_pick is not None:
                on_pick(p)
            else:
                self.fw_var.set(str(p))
                self._validate_flash_firmware(p)

        tree.bind("<Double-1>", choose)
        btns = tk.Frame(picker, bg=C["bg"])
        btns.pack(fill=tk.X, padx=12, pady=10)
        ttk.Button(btns, text="Cancel", command=picker.destroy).pack(side=tk.RIGHT)
        ttk.Button(btns, text="Use Selected", style="Accent.TButton", command=choose).pack(
            side=tk.RIGHT, padx=(0, 8))

    def _on_flash(self) -> None:
        report = self.flash_report
        info = self.flash_fw_info
        fw_path = self.flash_fw_path
        if self.flash_client is None or report is None:
            messagebox.showwarning("OpenWearOTA", "Connect and detect a watch first (step 2).")
            return
        if report.family is None:
            messagebox.showerror("OpenWearOTA", "This chipset is not supported; refusing to flash.")
            return
        if info is None or not info.ok or fw_path is None:
            messagebox.showerror("OpenWearOTA", "Choose a valid firmware file in step 3 first.")
            return
        needs_handover = (
            (report.family == "shb_slb" and report.mode == "SHB_APP")
            or (report.family == "realsil" and report.mode == "APP")
        )
        auto_handover = bool(self.auto_handover_var.get())
        if needs_handover and not auto_handover:
            messagebox.showwarning(
                "OpenWearOTA",
                "The watch is in app mode. Enable automatic handover in step 4 or reconnect "
                "after entering OTA mode.",
            )
            return
        warnings = []
        if self._last_fw_mismatch:
            warnings.append("• " + self._last_fw_mismatch)
        for w in info.warnings:
            warnings.append("• " + w)
        warn_text = ("\n\nWarnings:\n" + "\n".join(warnings)) if warnings else ""
        summary = (
            f"Flash this firmware?\n\n"
            f"Watch:     {report.name or report.address or 'Unknown'}\n"
            f"Chipset:   {report.family_name}\n"
            f"Mode:      {report.mode or '?'}\n"
            f"Firmware:  {fw_path.name} ({fw_path.stat().st_size} bytes)\n"
            f"Handover:  {'automatic if needed' if auto_handover else 'not enabled'}\n"
            f"{warn_text}\n\n"
            "Wrong firmware can brick your watch. Continue?"
        )
        if bool(self.cfg.get("flash_confirm", True)):
            if not messagebox.askyesno("Confirm flash", summary, icon="warning"):
                return
        self.flash_progress["value"] = 0
        self.flash_progress_var.set("Preparing…")
        self._set_flash_result("", "muted")
        self.post("log", f"[*] Starting flash: {fw_path.name} → {report.family_name}", "accent")
        verbose = bool(self.verbose_var.get())
        slot = "app"

        async def work():
            client = self.flash_client
            current_report = report
            log_fn = lambda m: self.post("log", f"  {m}")
            progress = lambda done, total: self.post("progress", done, total)
            ok = False
            try:
                current_needs_handover = (
                    (current_report.family == "shb_slb" and current_report.mode == "SHB_APP")
                    or (current_report.family == "realsil" and current_report.mode == "APP")
                )
                if current_needs_handover:
                    self.post("log", "[*] Performing app-mode handover and reconnect…", "accent")
                    new_client, new_report = await handover_and_reconnect(
                        client, current_report,
                        scan_timeout=float(self.cfg.get("scan_timeout")),
                        connect_timeout=float(self.cfg.get("connect_timeout")),
                        mtu=int(self.cfg.get("mtu")), log=log_fn,
                    )
                    self.flash_client = new_client
                    self.flash_report = new_report
                    if new_client is None or new_report is None:
                        self.post("error", "Handover did not find the OTA-mode device. "
                                           "Wait a few seconds, scan again and reconnect.")
                        return
                    client = new_client
                    current_report = new_report
                    self.post("detect_done", new_report)
                    info2 = inspect_firmware(fw_path, current_report.family)
                    if info2.errors:
                        self.post("error", "Firmware invalid for the OTA-mode chipset: "
                                           + "; ".join(info2.errors))
                        return
                ok = await flash_device(
                    client, current_report, fw_path,
                    verbose=verbose, progress=progress, log=log_fn,
                    limit_function=True if (
                        current_report.family == "realsil" and current_report.mode == "DFU"
                    ) else None,
                    onmicro_slot=slot,
                    realsil_encrypt=True,
                    telink_pace_ms=int(self.cfg.get("telink_pace_ms")),
                )
            except Exception as exc:
                self.post("error", f"Flash error: {exc}")
            finally:
                if self.flash_client is not None:
                    await ble.safe_disconnect(self.flash_client)
                    self.flash_client = None
                self.flash_report = None
                self.post("flash_finished", ok)

        self._launch("flash", work())

    # ── UART page ──────────────────────────────────────────────────────────
    def _build_uart_page(self) -> None:
        C = self.C
        page = tk.Frame(self.content, bg=C["bg"])
        self.pages["uart"] = page
        self._page_title(
            page, "UART terminal",
            "Talk to custom or MicroPython firmware over BLE serial (Nordic UART Service by default).",
        )

        body, head = self._card(
            page, title="Connect to a device",
            subtitle="Scan from here or pick a device discovered on the Flash Watch page.",
        )
        self.uart_badge = self._badge(head, "Disconnected", "neutral")
        self.uart_badge.pack(side=tk.RIGHT)
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill=tk.X)
        tk.Label(row, text="Device", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        self.uart_device_var = tk.StringVar()
        self.uart_device_var.trace_add("write", lambda *_a: self._update_uart_ui())
        self.uart_device_combo = ttk.Combobox(row, textvariable=self.uart_device_var, state="normal")
        self.uart_device_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.uart_scan_btn = ttk.Button(row, text="Scan", command=self._on_scan)
        self.uart_scan_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.uart_connect_btn = ttk.Button(row, text="Connect", style="Accent.TButton",
                                           command=self._on_uart_connect)
        self.uart_connect_btn.pack(side=tk.LEFT, padx=(6, 0))
        Tooltip(self.uart_connect_btn, "Open the BLE-UART bridge to the selected device.")
        self.uart_disconnect_btn = ttk.Button(row, text="Disconnect", command=self._on_uart_disconnect)
        self.uart_disconnect_btn.pack(side=tk.LEFT, padx=(6, 0))

        opts = tk.Frame(body, bg=C["panel"])
        opts.pack(fill=tk.X, pady=(9, 0))
        self.uart_adv_var = tk.BooleanVar(value=False)
        self.uart_adv_var.trace_add("write", lambda *_a: self._toggle_uart_advanced())
        ttk.Checkbutton(opts, text="Show advanced UUID options", variable=self.uart_adv_var).pack(side=tk.LEFT)
        self.uart_hex_var = tk.BooleanVar(value=bool(self.cfg.get("uart_hex")))
        self.uart_hex_var.trace_add("write", lambda *_a: self._update_uart_ui())
        ttk.Checkbutton(opts, text="Hex mode (send/display bytes as hex)", variable=self.uart_hex_var).pack(
            side=tk.LEFT, padx=(18, 0))
        self.uart_force_var = tk.BooleanVar(value=False)

        self.uart_adv_frame = tk.Frame(body, bg=C["panel2"], padx=10, pady=8)
        self.uart_adv_frame.columnconfigure(1, weight=1)
        self.uart_svc_var = tk.StringVar(value=NUS_SERVICE)
        self.uart_tx_var = tk.StringVar(value=NUS_TX)
        self.uart_rx_var = tk.StringVar(value=NUS_RX)
        for i, (label, var) in enumerate((
            ("Service UUID", self.uart_svc_var),
            ("TX UUID (app → device)", self.uart_tx_var),
            ("RX UUID (device → app)", self.uart_rx_var),
        )):
            tk.Label(self.uart_adv_frame, text=label, bg=C["panel2"], fg=C["muted"],
                     anchor="w").grid(row=i, column=0, sticky="w", padx=(0, 10), pady=3)
            ttk.Entry(self.uart_adv_frame, textvariable=var, font=("TkFixedFont", 8)).grid(
                row=i, column=1, sticky="ew", pady=3)
        ttk.Checkbutton(self.uart_adv_frame, text="Force connection even if Nordic UART Service is not advertised",
                        variable=self.uart_force_var).grid(row=3, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.uart_status_var = tk.StringVar(
            value="Disconnected — choose a device above and click Connect."
        )
        tk.Label(body, textvariable=self.uart_status_var, bg=C["panel"], fg=C["muted"],
                 anchor="w", justify="left", wraplength=820).pack(fill=tk.X, pady=(7, 0))

        body, head = self._card(
            page, title="Transcript",
            subtitle="Device output appears here. Tap Ctrl-C to interrupt a MicroPython REPL.",
            expand=True,
        )
        self.uart_clear_btn = ttk.Button(head, text="Clear", command=self._clear_uart_out)
        self.uart_clear_btn.pack(side=tk.RIGHT)
        out_frame = tk.Frame(body, bg=C["border"])
        out_frame.pack(fill=tk.BOTH, expand=True)
        self.uart_out = tk.Text(out_frame, bg=C["panel2"], fg=C["text"], insertbackground=C["text"],
                                relief="flat", wrap="word", state="disabled",
                                font=("TkFixedFont", 10), padx=8, pady=6, height=12)
        self.uart_out.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=1, pady=1)
        u_scroll = ttk.Scrollbar(out_frame, orient=tk.VERTICAL, command=self.uart_out.yview)
        u_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.uart_out.configure(yscrollcommand=u_scroll.set)
        self.uart_out.tag_configure("tx", foreground=C["accent"])
        self.uart_out.tag_configure("rx", foreground=C["text"])
        self.uart_out.tag_configure("err", foreground=C["err"])

        send_body, _send_head = self._card(
            page, title="Send",
            subtitle="Text mode appends a newline. Hex mode accepts e.g. '48 65 6c 6c 6f'.",
        )
        send_row = tk.Frame(send_body, bg=C["panel"])
        send_row.pack(fill=tk.X)
        self.uart_send_var = tk.StringVar()
        self.uart_send_entry = ttk.Entry(send_row, textvariable=self.uart_send_var,
                                         font=("TkFixedFont", 10))
        self.uart_send_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.uart_send_entry.bind("<Return>", lambda _e: self._on_uart_send())
        self.uart_send_btn = ttk.Button(send_row, text="Send", style="Accent.TButton",
                                        command=self._on_uart_send)
        self.uart_send_btn.pack(side=tk.LEFT, padx=(6, 0))
        Tooltip(self.uart_send_btn, "Transmit the text/hex line to the connected watch.")
        self.uart_ctrlc_btn = ttk.Button(send_row, text="Send Ctrl-C", command=self._on_uart_ctrlc)
        self.uart_ctrlc_btn.pack(side=tk.LEFT, padx=(6, 0))

    def _toggle_uart_advanced(self) -> None:
        if not hasattr(self, "uart_adv_frame"):
            return
        if self.uart_adv_var.get():
            self.uart_adv_frame.pack(fill=tk.X, pady=(8, 0))
        else:
            self.uart_adv_frame.pack_forget()

    def _append_uart(self, text: str, tag: str = "rx") -> None:
        self.uart_out.configure(state="normal")
        self.uart_out.insert("end", text, (tag,))
        self.uart_out.see("end")
        self.uart_out.configure(state="disabled")

    def _clear_uart_out(self) -> None:
        self.uart_out.configure(state="normal")
        self.uart_out.delete("1.0", "end")
        self.uart_out.configure(state="disabled")

    def _update_uart_ui(self) -> None:
        if not hasattr(self, "uart_connect_btn"):
            return
        connected = self.uart_bridge is not None
        busy = self.busy["uart"]
        addr = self._device_label_to_address(self.uart_device_var.get())
        other_busy = self.busy["scan"] or self.busy["detect"] or self.busy["flash"]

        def state(enabled: bool) -> str:
            return tk.NORMAL if enabled else tk.DISABLED

        self.uart_connect_btn.configure(
            state=state(bool(addr) and not busy and not connected and not other_busy),
            text="Connecting…" if busy and not connected else "Connect",
        )
        self.uart_disconnect_btn.configure(state=state(connected and not busy))
        self.uart_scan_btn.configure(state=state(not (self.busy["scan"] or self.busy["detect"] or self.busy["flash"])))
        self.uart_send_btn.configure(state=state(connected and not busy))
        self.uart_ctrlc_btn.configure(state=state(connected and not busy))
        self.uart_send_entry.configure(state=state(connected and not busy))
        if busy:
            self.uart_badge.configure_badge("Connecting…", "accent")
        elif connected:
            self.uart_badge.configure_badge("Connected", "ok")
            self.uart_status_var.set("Connected — output appears in the transcript below. "
                                     "Use hex mode for binary protocols.")
        else:
            self.uart_badge.configure_badge("Disconnected", "neutral")
            if not addr:
                self.uart_status_var.set("No device selected — click Scan or type an address above.")
            else:
                self.uart_status_var.set("Disconnected — click Connect to open the BLE-UART bridge.")

    def _on_uart_connect(self) -> None:
        if self.busy["uart"]:
            return
        address = self._device_label_to_address(self.uart_device_var.get())
        if not address:
            messagebox.showwarning("OpenWearOTA", "Choose or enter a device address first.")
            return
        svc = self.uart_svc_var.get().strip() or NUS_SERVICE
        tx = self.uart_tx_var.get().strip() or NUS_TX
        rx = self.uart_rx_var.get().strip() or NUS_RX
        force = bool(self.uart_force_var.get())
        pace = float(self.cfg.get("uart_pace_s"))
        self.post("status", f"Connecting UART to {address}…", "accent")

        async def work():
            log_fn = lambda m: self.post("log", f"  {m}")
            if self.uart_bridge is not None:
                await self.uart_bridge.close()
                self.uart_bridge = None
            if self.uart_client is not None:
                await ble.safe_disconnect(self.uart_client)
                self.uart_client = None
            self.post("log", f"[*] UART: connecting to {address}…", "accent")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                self.post("uart_state", False, address)
                return
            self.uart_client = client
            services = ble.service_uuids(client)
            if svc == NUS_SERVICE and not detect_uart_service(services) and not force:
                self.post("error", "Nordic UART Service not advertised. "
                                   "Enable 'Show advanced UUID options' to set custom UUIDs or Force.")
                await ble.safe_disconnect(client)
                self.uart_client = None
                self.post("uart_state", False, address)
                return
            if len(services) and NUS_SERVICE in services:
                self.post("log", "[*] Nordic UART Service found.")
            bridge = UartBridge(
                client, service_uuid=svc, tx_uuid=tx, rx_uuid=rx, pace_s=pace,
                on_data=lambda raw: self.post("uart_data", raw), log=log_fn,
            )
            try:
                await bridge.start()
            except Exception as exc:
                self.post("error", f"Could not subscribe to UART notifications: {exc}")
                await ble.safe_disconnect(client)
                self.uart_client = None
                self.post("uart_state", False, address)
                return
            self.uart_bridge = bridge
            self.uart_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            self.post("uart_state", True, address)
            self.post("log", f"[✓] UART bridge connected to {address}.", "ok")
            self.post("status", "UART connected", "ok")

        self._launch("uart", work())

    def _on_uart_disconnect(self) -> None:
        if self.uart_client is None and self.uart_bridge is None:
            return
        self.post("status", "Disconnecting UART…", "accent")

        async def work():
            if self.uart_bridge is not None:
                await self.uart_bridge.close()
                self.uart_bridge = None
            if self.uart_client is not None:
                await ble.safe_disconnect(self.uart_client)
                self.uart_client = None
            self.post("uart_state", False, "")
            self.post("log", "[*] UART bridge closed.", "dim")
            self.post("status", "UART disconnected", "muted")

        self._launch("uart", work())

    def _send_uart_bytes(self, payload: bytes, echo: str) -> None:
        if self.uart_bridge is None:
            messagebox.showwarning("OpenWearOTA", "Connect the UART bridge first.")
            return
        if echo:
            self._append_uart(echo, "tx")
        bridge = self.uart_bridge

        async def work():
            await bridge.send(payload)

        fut = asyncio.run_coroutine_threadsafe(work(), self.runner.loop)

        def _done(f):
            try:
                exc = f.exception()
            except Exception as e:
                exc = e
            if exc is not None:
                self.post("error", f"UART send failed: {exc}")
                self.post("uart_data_error", str(exc))

        fut.add_done_callback(_done)

    def _on_uart_send(self) -> None:
        if self.uart_bridge is None:
            messagebox.showwarning("OpenWearOTA", "Connect the UART bridge first.")
            return
        raw = self.uart_send_var.get()
        if not raw:
            return
        if bool(self.uart_hex_var.get()):
            try:
                payload = parse_hex_input(raw)
            except ValueError as exc:
                self.post("error", str(exc))
                self._append_uart(f"[!] {exc}\n", "err")
                return
            echo = f"> [hex] {raw}\n"
        else:
            payload = (raw + "\n").encode("utf-8")
            echo = f"> {raw}\n"
        self.uart_send_var.set("")
        self._send_uart_bytes(payload, echo)

    def _on_uart_ctrlc(self) -> None:
        if self.uart_bridge is None:
            return
        self._send_uart_bytes(b"\x03", "\n> [Ctrl-C]\n")

    # ── Inspector page ─────────────────────────────────────────────────────
    def _build_inspector_page(self) -> None:
        C = self.C
        page = tk.Frame(self.content, bg=C["bg"])
        self.pages["inspector"] = page
        self._page_title(
            page, "Device inspector",
            "Connect to a watch and list every GATT service and characteristic — useful for "
            "identifying unknown hardware before adding support.",
        )
        body, head = self._card(
            page, title="Inspect a device",
            subtitle="Pick a scanned device or type an address / macOS UUID.",
        )
        self.inspect_badge = self._badge(head, "Not inspected", "neutral")
        self.inspect_badge.pack(side=tk.RIGHT)
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill=tk.X)
        tk.Label(row, text="Device", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        self.inspect_device_var = tk.StringVar()
        self.inspect_device_var.trace_add("write", lambda *_a: self._update_inspector_ui())
        self.inspect_device_combo = ttk.Combobox(row, textvariable=self.inspect_device_var, state="normal")
        self.inspect_device_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.inspect_scan_btn = ttk.Button(row, text="Scan", command=self._on_scan)
        self.inspect_scan_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.inspect_use_flash_btn = ttk.Button(row, text="Use Flash Selection",
                                                command=self._on_inspect_use_flash)
        self.inspect_use_flash_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.inspect_btn = ttk.Button(row, text="Inspect", style="Accent.TButton",
                                      command=self._on_inspect)
        self.inspect_btn.pack(side=tk.LEFT, padx=(6, 0))
        Tooltip(self.inspect_btn, "Connect, detect the chipset and dump the full GATT tree.")

        summary = tk.Frame(body, bg=C["panel2"], padx=12, pady=9)
        summary.pack(fill=tk.X, pady=(8, 0))
        summary.columnconfigure(1, weight=1)
        self.inspect_chip_var = tk.StringVar(value="Not inspected yet")
        self.inspect_mode_var = tk.StringVar(value="—")
        self.inspect_model_var = tk.StringVar(value="—")
        self.inspect_notes_var = tk.StringVar(
            value="Connect to a device above to see its chipset, mode and GATT database."
        )
        for r, (label, var) in enumerate((
            ("Chipset", self.inspect_chip_var),
            ("Mode", self.inspect_mode_var),
            ("Model ID", self.inspect_model_var),
        )):
            tk.Label(summary, text=label, bg=C["panel2"], fg=C["muted"]).grid(
                row=r, column=0, sticky="w", padx=(0, 12), pady=1)
            tk.Label(summary, textvariable=var, bg=C["panel2"], fg=C["text"], anchor="w",
                     font=("TkDefaultFont", 10, "bold" if r == 0 else "normal")).grid(
                row=r, column=1, sticky="w", pady=1)
        tk.Label(summary, textvariable=self.inspect_notes_var, bg=C["panel2"], fg=C["muted"],
                 anchor="w", justify="left", wraplength=780).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(5, 0))

        body, head = self._card(
            page, title="GATT services & characteristics",
            subtitle="Services are parent rows; characteristics are nested beneath them.",
            expand=True,
        )
        self.inspect_count_label = tk.Label(head, text="", bg=C["panel"], fg=C["muted"])
        self.inspect_count_label.pack(side=tk.RIGHT)
        filter_row = tk.Frame(body, bg=C["panel"])
        filter_row.pack(fill=tk.X, pady=(0, 7))
        tk.Label(filter_row, text="Filter", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        self.inspect_filter_var = tk.StringVar()
        self.inspect_filter_var.trace_add("write", lambda *_a: self._render_gatt())
        ttk.Entry(filter_row, textvariable=self.inspect_filter_var, width=34).pack(side=tk.LEFT)
        self.inspect_copy_btn = ttk.Button(filter_row, text="Copy Selected UUID",
                                          command=self._on_copy_uuid)
        self.inspect_copy_btn.pack(side=tk.RIGHT)
        tree_frame = tk.Frame(body, bg=C["border"])
        tree_frame.pack(fill=tk.BOTH, expand=True)
        self.gatt_tree = ttk.Treeview(
            tree_frame, columns=("uuid", "details"), show="tree headings", selectmode="browse")
        self.gatt_tree.heading("#0", text="Type")
        self.gatt_tree.heading("uuid", text="UUID")
        self.gatt_tree.heading("details", text="Description / Properties")
        self.gatt_tree.column("#0", width=130, stretch=False)
        self.gatt_tree.column("uuid", width=390, anchor="w")
        self.gatt_tree.column("details", width=330, anchor="w")
        self.gatt_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=1, pady=1)
        g_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.gatt_tree.yview)
        g_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.gatt_tree.configure(yscrollcommand=g_scroll.set)
        self.inspect_report: Optional[DeviceReport] = None

    def _on_inspect_use_flash(self) -> None:
        addr = self._selected_tree_address()
        if not addr:
            messagebox.showinfo("OpenWearOTA", "Select a device on the Flash Watch page first.")
            return
        self.inspect_device_var.set(addr)

    def _update_inspector_ui(self) -> None:
        if not hasattr(self, "inspect_btn"):
            return
        busy = self.busy["inspect"]
        addr = self._device_label_to_address(self.inspect_device_var.get())
        other_busy = self.busy["scan"] or self.busy["detect"] or self.busy["flash"]
        state = lambda ok: tk.NORMAL if ok else tk.DISABLED
        self.inspect_btn.configure(
            state=state(bool(addr) and not busy and not other_busy),
            text="Inspecting…" if busy else "Inspect",
        )
        self.inspect_scan_btn.configure(state=state(not other_busy and not busy))
        self.inspect_use_flash_btn.configure(state=state(not other_busy and not busy))
        if busy:
            self.inspect_badge.configure_badge("Inspecting…", "accent")
        elif self.inspect_report is not None:
            pass  # badge set by _apply_inspect
        elif not addr:
            self.inspect_badge.configure_badge("No device", "neutral")

    def _on_inspect(self) -> None:
        if self.busy["inspect"]:
            return
        address = self._device_label_to_address(self.inspect_device_var.get())
        if not address:
            messagebox.showwarning("OpenWearOTA", "Choose or enter a device address first.")
            return
        self.post("status", f"Inspecting {address}…", "accent")
        self.post("log", f"[*] Inspector: connecting to {address}…", "accent")

        async def work():
            log_fn = lambda m: self.post("log", f"  {m}")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                self.post("inspect_failed")
                return
            try:
                report = await detect_device(client, address=address, log=log_fn)
            except Exception as exc:
                self.post("error", f"Inspection failed: {exc}")
                self.post("inspect_failed")
                return
            finally:
                await ble.safe_disconnect(client)
            self.post("inspect_done", report)

        self._launch("inspect", work())

    def _apply_inspect(self, report: DeviceReport) -> None:
        self.inspect_report = report
        self.inspect_chip_var.set(report.family_name)
        self.inspect_mode_var.set(report.mode or "—")
        self.inspect_model_var.set(report.chip_id or "—")
        notes = SDK_NOTES.get(report.family, "")
        if report.notes:
            notes = (notes + " " if notes else "") + " ".join(report.notes)
        self.inspect_notes_var.set(notes.strip() or "No extra notes.")
        needs_handover = (
            (report.family == "shb_slb" and report.mode == "SHB_APP")
            or (report.family == "realsil" and report.mode == "APP")
        )
        if report.family is None:
            self.inspect_badge.configure_badge("Unsupported", "err")
        elif needs_handover:
            self.inspect_badge.configure_badge("Handover needed", "warn")
        elif report.family == "onmicro":
            self.inspect_badge.configure_badge("Partial support", "warn")
        else:
            self.inspect_badge.configure_badge("Supported", "ok")
        self.inspect_data = report.gatt
        self._render_gatt()
        self.post("log", f"[✓] Inspection complete: {report.family_name} · "
                        f"{len(report.gatt)} service(s).", "ok")
        self.post("status", "Inspection complete", "ok")

    def _render_gatt(self) -> None:
        if not hasattr(self, "gatt_tree"):
            return
        for item in self.gatt_tree.get_children():
            self.gatt_tree.delete(item)
        needle = self.inspect_filter_var.get().strip().lower() if hasattr(self, "inspect_filter_var") else ""
        services = 0
        chars = 0
        for svc in self.inspect_data:
            svc_match = (not needle or needle in svc["uuid"].lower()
                         or needle in svc.get("description", "").lower())
            char_rows = svc.get("characteristics", [])
            matching_chars = [
                c for c in char_rows
                if not needle or svc_match or needle in c["uuid"].lower()
                or needle in " ".join(c.get("properties", [])).lower()
                or needle in c.get("description", "").lower()
            ]
            if needle and not svc_match and not matching_chars:
                continue
            services += 1
            parent = self.gatt_tree.insert(
                "", "end", text="Service", open=True,
                values=(svc["uuid"], svc.get("description", "")),
            )
            for char in matching_chars:
                chars += 1
                props = ", ".join(char.get("properties", []))
                desc = char.get("description", "")
                details = props + (f" — {desc}" if desc else "")
                self.gatt_tree.insert(parent, "end", text="Characteristic",
                                      values=(char["uuid"], details))
        self.inspect_count_label.configure(
            text=f"{services} service(s) · {chars} characteristic(s)" if self.inspect_data else ""
        )

    def _on_copy_uuid(self) -> None:
        sel = self.gatt_tree.selection()
        if not sel:
            return
        values = self.gatt_tree.item(sel[0], "values")
        if values:
            self.root.clipboard_clear()
            self.root.clipboard_append(values[0])
            self.post("status", f"Copied UUID {values[0]} to clipboard", "ok")

    # ── Firmware tools page ────────────────────────────────────────────────
    def _build_firmware_page(self) -> None:
        C = self.C
        page = tk.Frame(self.content, bg=C["bg"])
        self.pages["firmware"] = page
        self._page_title(
            page, "Firmware tools",
            "Inspect firmware files offline, check their format/headers and send a file straight "
            "to the Flash Watch workflow.",
        )
        body, head = self._card(
            page, title="Open a firmware file",
            subtitle="Supports raw .bin images, Intel HEX (.hex/.hex4/.hex16) and OnMicro .zip packages.",
        )
        self.fwtab_badge = self._badge(head, "No file", "neutral")
        self.fwtab_badge.pack(side=tk.RIGHT)
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill=tk.X)
        self.fwinspect_path_var = tk.StringVar()
        self.fwinspect_path_var.trace_add("write", lambda *_a: self._update_fwtab_ui())
        self.fwtab_entry = ttk.Entry(row, textvariable=self.fwinspect_path_var)
        self.fwtab_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.fwtab_entry.bind("<Return>", lambda _e: self._on_fwtab_inspect())
        self.fwtab_browse_btn = ttk.Button(row, text="Browse…", style="Accent.TButton",
                                           command=self._on_fwtab_browse)
        self.fwtab_browse_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.fwtab_prebuilts_btn = ttk.Button(row, text="Prebuilts", command=self._on_fwtab_prebuilts)
        self.fwtab_prebuilts_btn.pack(side=tk.LEFT, padx=(6, 0))
        row2 = tk.Frame(body, bg=C["panel"])
        row2.pack(fill=tk.X, pady=(8, 0))
        tk.Label(row2, text="Chipset hint", bg=C["panel"], fg=C["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        self.fwinspect_family_var = tk.StringVar(value="Auto")
        self._family_label_to_key = {FAMILY_NAMES[k]: k for k in FAMILY_NAMES}
        self.fwtab_family_combo = ttk.Combobox(
            row2, textvariable=self.fwinspect_family_var, state="readonly", width=42,
            values=["Auto"] + list(FAMILY_NAMES.keys()),
        )
        # Show friendly names in the dropdown while keeping keys internally.
        friendly_values = ["Auto"] + [FAMILY_NAMES[k] for k in FAMILY_NAMES]
        self.fwtab_family_combo.configure(values=friendly_values)
        self.fwtab_family_combo.pack(side=tk.LEFT)
        self.fwtab_inspect_btn = ttk.Button(row2, text="Inspect", style="Accent.TButton",
                                            command=self._on_fwtab_inspect)
        self.fwtab_inspect_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.fwtab_use_btn = ttk.Button(row2, text="Use in Flash Watch →",
                                        command=self._on_fwtab_use_flash)
        self.fwtab_use_btn.pack(side=tk.LEFT, padx=(6, 0))

        body, head = self._card(
            page, title="Inspection result", subtitle="Headers, metadata, warnings and errors.",
            expand=True,
        )
        out_frame = tk.Frame(body, bg=C["border"])
        out_frame.pack(fill=tk.BOTH, expand=True)
        self.fw_out = tk.Text(out_frame, bg=C["panel2"], fg=C["text"], relief="flat", wrap="word",
                              state="disabled", font=("TkFixedFont", 10), padx=8, pady=6)
        self.fw_out.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=1, pady=1)
        f_scroll = ttk.Scrollbar(out_frame, orient=tk.VERTICAL, command=self.fw_out.yview)
        f_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.fw_out.configure(yscrollcommand=f_scroll.set)
        self.fw_out.tag_configure("warn", foreground=C["warn"])
        self.fw_out.tag_configure("err", foreground=C["err"])
        self.fw_out.tag_configure("ok", foreground=C["ok"])
        self.fw_out.tag_configure("head", foreground=C["accent"], font=("TkFixedFont", 10, "bold"))
        self.fwtab_info: Optional[FirmwareInfo] = None

    def _selected_fwtab_family(self) -> Optional[str]:
        value = self.fwinspect_family_var.get().strip()
        if not value or value == "Auto":
            return None
        if value in self._family_label_to_key:
            return self._family_label_to_key[value]
        if value in FAMILY_NAMES:
            return value
        return None

    def _update_fwtab_ui(self) -> None:
        if not hasattr(self, "fwtab_inspect_btn"):
            return
        raw = self.fwinspect_path_var.get().strip()
        self.fwtab_inspect_btn.configure(state=tk.NORMAL if raw else tk.DISABLED)
        self.fwtab_use_btn.configure(state=tk.NORMAL if raw else tk.DISABLED)
        if not raw:
            self.fwtab_badge.configure_badge("No file", "neutral")

    def _on_fwtab_browse(self) -> None:
        path = filedialog.askopenfilename(
            title="Select firmware file",
            filetypes=[("Firmware images", "*.bin *.hex *.hex4 *.hex16 *.zip"),
                       ("All files", "*.*")],
        )
        if path:
            self.fwinspect_path_var.set(path)
            self._on_fwtab_inspect()

    def _on_fwtab_prebuilts(self) -> None:
        items = list_prebuilts()
        if not items:
            messagebox.showinfo("OpenWearOTA", "No prebuilt firmware files found.")
            return
        self._pick_file_from_list(
            items, title="Prebuilt firmware",
            on_pick=lambda p: (self.fwinspect_path_var.set(str(p)), self._on_fwtab_inspect()),
        )

    def _on_fwtab_inspect(self) -> None:
        raw = self.fwinspect_path_var.get().strip()
        if not raw:
            return
        p = Path(raw).expanduser()
        family = self._selected_fwtab_family()
        if not p.is_file():
            self.fwtab_info = None
            self.fwtab_badge.configure_badge("Missing", "err")
            self._write_fw_out([("File not found\n", "err"), (str(p) + "\n", "err")])
            return
        info = inspect_firmware(p, family)
        self.fwtab_info = info
        if info.errors:
            self.fwtab_badge.configure_badge("Invalid", "err")
        elif info.warnings:
            self.fwtab_badge.configure_badge("Warnings", "warn")
        else:
            self.fwtab_badge.configure_badge("Valid", "ok")
        lines: list[tuple[str, str]] = [("Firmware report\n", "head")]
        for key, value in describe_firmware(info):
            lines.append((f"{key:<22} {value}\n", ""))
        if info.warnings:
            lines.append(("\nWarnings\n", "warn"))
            for w in info.warnings:
                lines.append((f"  ! {w}\n", "warn"))
        if info.errors:
            lines.append(("\nErrors\n", "err"))
            for e in info.errors:
                lines.append((f"  ✗ {e}\n", "err"))
        if info.ok:
            lines.append(("\n✓ Firmware parsed successfully.", "ok"))
        self._write_fw_out(lines)
        self.post("log", f"[*] Inspected {p.name}: "
                        f"{'OK' if info.ok else 'errors'} ({len(info.warnings)} warning(s)).")

    def _write_fw_out(self, lines: list[tuple[str, str]]) -> None:
        self.fw_out.configure(state="normal")
        self.fw_out.delete("1.0", "end")
        for text, tag in lines:
            self.fw_out.insert("end", text, (tag,) if tag else ())
        self.fw_out.configure(state="disabled")

    def _on_fwtab_use_flash(self) -> None:
        raw = self.fwinspect_path_var.get().strip()
        if not raw:
            return
        p = Path(raw).expanduser()
        if not p.is_file():
            messagebox.showerror("OpenWearOTA", f"File not found:\n{p}")
            return
        self.fw_var.set(str(p))
        self._validate_flash_firmware(p)
        self._show_page("flash")
        self.post("status", "Firmware loaded into Flash Watch — continue there.", "ok")

    # ── Settings page ──────────────────────────────────────────────────────
    SETTINGS_ROWS = [
        ("scan_timeout", "Scan duration (seconds)", "How long the GUI listens for BLE advertisements.", "float", None),
        ("connect_timeout", "Connect timeout (seconds)", "Maximum time to wait for a BLE connection.", "float", None),
        ("mtu", "Requested BLE MTU", "Larger MTU speeds up OTA transfers (517 is a safe default).", "int", None),
        ("telink_pace_ms", "Telink packet delay (ms)", "Pause between Telink OTA packets; raise it if transfers fail.", "int", None),
        ("flash_confirm", "Confirm before flashing", "Show the summary/warning dialog before writing firmware.", "bool", None),
        ("verify_firmware", "Validate firmware offline", "Parse and check firmware files before flashing.", "bool", None),
        ("color", "CLI colour mode", "Colour behaviour for the terminal interface.", "choice", ["auto", "always", "never"]),
        ("gui_theme", "GUI theme (applies after restart)", "Dark or light desktop colour palette.", "choice", ["dark", "light"]),
        ("log_file", "Flash log file (optional)", "Append the flash log to this file as well as the activity log.", "str", None),
        ("uart_pace_s", "UART write delay (seconds)", "Pause between BLE writes in the UART terminal.", "float", None),
        ("uart_hex", "UART hex mode by default", "Start the UART terminal in hex send/display mode.", "bool", None),
    ]

    def _build_settings_page(self) -> None:
        C = self.C
        scroll = ScrollFrame(self.content, bg=C["bg"])
        page = scroll.inner
        self.pages["settings"] = scroll
        self._page_title(
            page, "Settings",
            "Preferences are stored in a JSON file. Changes apply immediately except the GUI theme, "
            "which is applied after restarting the app.",
        )
        body, _head = self._card(
            page, title="Preferences",
            subtitle=f"Config file: {self.cfg.path}",
        )
        form = tk.Frame(body, bg=C["panel"])
        form.pack(fill=tk.X)
        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=0)
        self.setting_vars: dict[str, tk.Variable] = {}
        self._setting_meta: dict[str, tuple[str, Any]] = {}
        for row, (key, label, desc, kind, choices) in enumerate(self.SETTINGS_ROWS):
            text_col = tk.Frame(form, bg=C["panel"])
            text_col.grid(row=row, column=0, sticky="w", pady=5, padx=(0, 18))
            tk.Label(text_col, text=label, bg=C["panel"], fg=C["text"], anchor="w",
                     font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
            tk.Label(text_col, text=desc, bg=C["panel"], fg=C["muted"], anchor="w",
                     justify="left", wraplength=560, font=("TkDefaultFont", 9)).pack(anchor="w")
            value = self.cfg.get(key)
            if kind == "bool":
                var: tk.Variable = tk.BooleanVar(value=bool(value))
                widget = ttk.Checkbutton(form, variable=var)
            elif kind == "choice":
                var = tk.StringVar(value=str(value))
                widget = ttk.Combobox(form, textvariable=var, values=choices or [],
                                      state="readonly", width=18)
            else:
                var = tk.StringVar(value=str(value))
                widget = ttk.Entry(form, textvariable=var, width=30)
            widget.grid(row=row, column=1, sticky="e" if kind != "str" else "ew", pady=5)
            self.setting_vars[key] = var
            self._setting_meta[key] = (kind, choices)

        actions = tk.Frame(body, bg=C["panel"])
        actions.pack(fill=tk.X, pady=(12, 0))
        self.settings_status_var = tk.StringVar(value="No unsaved changes.")
        tk.Label(actions, textvariable=self.settings_status_var, bg=C["panel"], fg=C["muted"],
                 anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(actions, text="Save Settings", style="Accent.TButton",
                   command=self._on_save_settings).pack(side=tk.RIGHT)
        ttk.Button(actions, text="Reset Defaults", command=self._on_reset_settings).pack(
            side=tk.RIGHT, padx=(0, 8))
        ttk.Button(actions, text="Run Diagnostics", command=self._on_diagnostics).pack(
            side=tk.RIGHT, padx=(0, 8))

        body, head = self._card(
            page, title="Environment diagnostics",
            subtitle="Checks Python, bleak, Tkinter, Bluetooth adapter/rfkill/BlueZ and display access.",
        )
        self.diag_badge = self._badge(head, "Not run", "neutral")
        self.diag_badge.pack(side=tk.RIGHT)
        diag_frame = tk.Frame(body, bg=C["border"])
        diag_frame.pack(fill=tk.BOTH, expand=True)
        self.diag_text = tk.Text(diag_frame, bg=C["panel2"], fg=C["text"], relief="flat",
                                 wrap="word", height=10, state="disabled",
                                 font=("TkFixedFont", 9), padx=8, pady=6)
        self.diag_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=1, pady=1)
        d_scroll = ttk.Scrollbar(diag_frame, orient=tk.VERTICAL, command=self.diag_text.yview)
        d_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.diag_text.configure(yscrollcommand=d_scroll.set)
        self.diag_text.tag_configure("ok", foreground=C["ok"])
        self.diag_text.tag_configure("warn", foreground=C["warn"])
        self.diag_text.tag_configure("err", foreground=C["err"])

    def _on_save_settings(self) -> None:
        errors = []
        old_theme = self.theme_name
        for key, (kind, _choices) in self._setting_meta.items():
            var = self.setting_vars[key]
            raw: Any = bool(var.get()) if kind == "bool" else str(var.get()).strip()
            try:
                self.cfg.set(key, raw)
            except (ValueError, KeyError) as exc:
                errors.append(f"{key}: {exc}")
        if errors:
            messagebox.showerror("OpenWearOTA", "Could not save settings:\n\n" + "\n".join(errors))
            return
        self.cfg.save()
        self.scan_timeout_var.set(str(self.cfg.get("scan_timeout")))
        self.uart_hex_var.set(bool(self.cfg.get("uart_hex")))
        new_theme = "light" if str(self.cfg.get("gui_theme")) == "light" else "dark"
        msg = f"Saved to {self.cfg.path}"
        if new_theme != old_theme:
            msg += " — restart OpenWearOTA to apply the new GUI theme."
        self.settings_status_var.set(msg)
        self.post("log", f"[✓] Settings saved to {self.cfg.path}.", "ok")
        self.post("status", "Settings saved", "ok")

    def _on_reset_settings(self) -> None:
        if not messagebox.askyesno("OpenWearOTA", "Reset all settings to their defaults?"):
            return
        self.cfg.reset()
        self.cfg.save()
        for key, (kind, _choices) in self._setting_meta.items():
            value = self.cfg.get(key)
            self.setting_vars[key].set(bool(value) if kind == "bool" else str(value))
        self.scan_timeout_var.set(str(self.cfg.get("scan_timeout")))
        self.uart_hex_var.set(bool(self.cfg.get("uart_hex")))
        self.settings_status_var.set("Defaults restored.")
        self.post("log", "[*] Settings reset to defaults.", "accent")
        self.post("status", "Settings reset", "accent")

    def _on_diagnostics(self) -> None:
        checks = run_doctor()
        self.diag_text.configure(state="normal")
        self.diag_text.delete("1.0", "end")
        failed = 0
        warned = 0
        for c in checks:
            if c.status == "fail":
                failed += 1
            elif c.status == "warn":
                warned += 1
            tag = {"ok": "ok", "warn": "warn", "fail": "err"}.get(c.status, "")
            mark = {"ok": "✓", "warn": "!", "fail": "✗", "info": "i"}.get(c.status, "?")
            self.diag_text.insert("end", f"{mark}  {c.name}: {c.detail}\n", (tag,) if tag else ())
            if c.hint and c.status in ("warn", "fail"):
                self.diag_text.insert("end", f"     hint: {c.hint}\n", ("warn",))
        self.diag_text.configure(state="disabled")
        if failed:
            self.diag_badge.configure_badge(f"{failed} problem(s)", "err")
        elif warned:
            self.diag_badge.configure_badge(f"{warned} warning(s)", "warn")
        else:
            self.diag_badge.configure_badge("All good", "ok")
        self.post("log", f"[*] Diagnostics finished: {failed} failure(s), {warned} warning(s).", "accent")

    # ── event pump / logging ───────────────────────────────────────────────
    def post(self, kind: str, *payload: Any) -> None:
        self.events.put((kind, payload))

    def log(self, message: str, tag: str = "") -> None:
        C = self.C
        stamp = time.strftime("%H:%M:%S")
        if not tag:
            stripped = message.lstrip()
            if stripped.startswith("[✓]"):
                tag = "ok"
            elif stripped.startswith("[!]"):
                tag = "warn"
            elif stripped.startswith("Traceback") or " failed:" in stripped.lower():
                tag = "err"
        if tag == "err" and not self.log_visible:
            self._toggle_log()
        self.log_text.configure(state="normal")
        prefix = f"[{stamp}] "
        self.log_text.insert("end", prefix, ("dim",))
        self.log_text.insert("end", f"{message}\n", (tag,) if tag else ())
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _pump_events(self) -> None:
        try:
            for _ in range(300):
                kind, payload = self.events.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(40, self._pump_events)

    def _handle_event(self, kind: str, payload: tuple) -> None:
        C = self.C
        if kind == "log":
            msg = payload[0] if payload else ""
            tag = payload[1] if len(payload) > 1 else ""
            self.log(str(msg), tag or "")
        elif kind == "status":
            text = str(payload[0]) if payload else ""
            tone = str(payload[1]) if len(payload) > 1 else "muted"
            self.status_var.set(text)
            color = {"ok": C["ok"], "warn": C["warn"], "err": C["err"],
                     "accent": C["accent"]}.get(tone, C["muted"])
            self.status_dot.configure(fg=color)
        elif kind == "error":
            msg = str(payload[0]) if payload else "Unknown error"
            self.log(f"[!] {msg}", "err")
            self.status_var.set(msg[:110])
            self.status_dot.configure(fg=C["err"])
        elif kind == "progress":
            done, total = payload[0], payload[1]
            pct = 100.0 * done / max(1, total)
            self.flash_progress["value"] = pct
            self.flash_progress_var.set(f"{pct:5.1f}%  ({done}/{total})")
        elif kind == "scan_done":
            self._on_scan_done(payload[0] if payload else [])
        elif kind == "detect_done":
            report = payload[0] if payload else None
            self._apply_report(report)
            self._update_all_ui()
        elif kind == "flash_finished":
            ok = bool(payload[0]) if payload else False
            self._apply_report(None)
            self.flash_progress["value"] = 100 if ok else 0
            self.flash_progress_var.set("Complete" if ok else "Failed")
            if ok:
                self._set_flash_result(
                    "✓ Flash complete! The watch should reboot into the new firmware.", "ok")
                self.post("log", "[✓] Flash completed successfully.", "ok")
                self.post("status", "Flash complete", "ok")
            else:
                self._set_flash_result(
                    "✗ Flash did not complete. Check the activity log for details; the watch "
                    "should keep its old firmware.", "err")
                self.post("status", "Flash failed", "err")
            self._update_all_ui()
        elif kind == "task_finished":
            task_kind = payload[0]
            err = payload[1] if len(payload) > 1 else None
            self.busy[task_kind] = False
            if err:
                self.log(f"[!] Task '{task_kind}' failed: {err}", "err")
                self.status_var.set(f"{task_kind} failed: {err}"[:110])
                self.status_dot.configure(fg=C["err"])
            self._update_all_ui()
        elif kind == "uart_state":
            connected = bool(payload[0]) if payload else False
            address = payload[1] if len(payload) > 1 else ""
            if connected:
                self.post("status", f"UART connected to {address}", "ok")
            self._update_uart_ui()
        elif kind == "uart_data":
            raw = payload[0] if payload else b""
            if not isinstance(raw, (bytes, bytearray)):
                raw = str(raw).encode()
            if self.uart_hex_var.get():
                self._append_uart(bytes(raw).hex(" ") + " ", "rx")
            else:
                text = self.uart_decoder.decode(bytes(raw))
                if text:
                    self._append_uart(text, "rx")
        elif kind == "inspect_done":
            self._apply_inspect(payload[0])
            self._update_inspector_ui()
        elif kind == "inspect_failed":
            self.inspect_badge.configure_badge("Failed", "err")
            self.post("status", "Inspection failed", "err")
            self._update_inspector_ui()
        elif kind == "call":
            fn = payload[0]
            try:
                fn()
            except Exception:
                pass

    # ── shutdown ───────────────────────────────────────────────────────────
    async def _cleanup_async(self) -> None:
        if self.uart_bridge is not None:
            try:
                await self.uart_bridge.close()
            except Exception:
                pass
            self.uart_bridge = None
        for attr in ("uart_client", "flash_client", "gatt_client"):
            client = getattr(self, attr, None)
            if client is not None:
                try:
                    await ble.safe_disconnect(client)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            fut = asyncio.run_coroutine_threadsafe(self._cleanup_async(), self.runner.loop)
            fut.result(timeout=1.5)
        except Exception:
            pass
        self.runner.stop()
        try:
            self.root.destroy()
        except Exception:
            pass


def launch_gui(config: Optional[Config] = None) -> int:
    if tk is None:
        print(f"Tkinter GUI is not available: {_TK_IMPORT_ERROR}", file=sys.stderr)
        print("Install python3-tk (Linux) or use Python from python.org (Windows/macOS).",
              file=sys.stderr)
        return 1
    try:
        app = OpenWearOTAApp(config=config)
    except Exception as exc:
        print(f"Could not start GUI: {exc}", file=sys.stderr)
        print("If this is a headless session, ensure DISPLAY/WAYLAND_DISPLAY is set, "
              "or use the terminal menu instead.", file=sys.stderr)
        return 1
    app.root.mainloop()
    return 0


def smoke_test(config: Optional[Config] = None) -> int:
    """Create the window briefly and tear it down (used by automated checks)."""
    if tk is None:
        print(f"Tkinter unavailable: {_TK_IMPORT_ERROR}", file=sys.stderr)
        return 1
    try:
        app = OpenWearOTAApp(config=config, smoke_test=True)
    except Exception as exc:
        print(f"GUI smoke test could not create window: {exc}", file=sys.stderr)
        return 1
    app.root.after(300, app._on_close)
    app.root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_gui())
