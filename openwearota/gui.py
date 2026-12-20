"""Tkinter graphical interface for OpenWearOTA.

Uses only the Python standard library (tkinter/ttk), so it works without
extra GUI dependencies.  All BLE/async work runs on a background asyncio
event loop; UI updates are marshalled through a thread-safe queue.
"""
from __future__ import annotations

import asyncio
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except Exception as _tk_exc:  # pragma: no cover - import error surfaced on launch
    tk = None  # type: ignore
    _TK_IMPORT_ERROR = _tk_exc
else:
    _TK_IMPORT_ERROR = None

from . import __version__, ble
from .config import DEFAULTS, Config
from .detect import FAMILY_NAMES, FAMILY_SHORT, SDK_NOTES, display_family
from .firmware import FirmwareError, describe_firmware, inspect_firmware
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

BG = "#0f1117"
PANEL = "#171a23"
PANEL_2 = "#1e2130"
BORDER = "#2a2f3d"
TEXT = "#e5e7eb"
MUTED = "#94a3b8"
ACCENT = "#38bdf8"
OK = "#22c55e"
WARN = "#f59e0b"
ERR = "#ef4444"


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


class OpenWearOTAApp:
    def __init__(self, *, config: Optional[Config] = None, smoke_test: bool = False) -> None:
        if tk is None:  # pragma: no cover
            raise RuntimeError(f"Tkinter is not available: {_TK_IMPORT_ERROR}")
        self.cfg = config or Config()
        self.root = tk.Tk()
        self.root.title(f"OpenWearOTA {__version__}")
        self.root.geometry("1120x780")
        self.root.minsize(940, 640)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.events: queue.Queue = queue.Queue()
        self.runner = AsyncRunner()
        self.smoke_test = smoke_test

        self.flash_client = None
        self.flash_report: Optional[DeviceReport] = None
        self.flash_address: str = ""
        self.flash_name: str = ""
        self.gatt_client = None
        self.uart_client = None
        self.uart_bridge: Optional[UartBridge] = None
        self.uart_hex_active = False
        self._closing = False

        self._setup_style()
        self._build_ui()
        self._pump_events()
        self.root.after(150, self._post_startup_log)

    # ── styling ────────────────────────────────────────────────────────────
    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL_2,
                        bordercolor=BORDER, darkcolor=BG, lightcolor=BG)
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=PANEL, relief="flat")
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Panel.TLabel", background=PANEL, foreground=TEXT)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED)
        style.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED)
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("TkDefaultFont", 16, "bold"))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED)
        style.configure("Section.TLabel", background=BG, foreground=ACCENT, font=("TkDefaultFont", 10, "bold"))
        style.configure("Status.TLabel", background=PANEL, foreground=MUTED)
        style.configure("TButton", background=PANEL_2, foreground=TEXT, padding=(10, 5),
                        borderwidth=1, focusthickness=0)
        style.map("TButton",
                  background=[("active", "#2b3142"), ("disabled", "#141722")],
                  foreground=[("disabled", "#5b6475")])
        style.configure("Accent.TButton", background=ACCENT, foreground="#07111a", padding=(14, 6),
                        font=("TkDefaultFont", 10, "bold"))
        style.map("Accent.TButton", background=[("active", "#7dd3fc"), ("disabled", "#24485a")])
        style.configure("Danger.TButton", background="#7f1d1d", foreground="#fee2e2", padding=(14, 6))
        style.map("Danger.TButton", background=[("active", "#b91c1c"), ("disabled", "#3a2020")])
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(14, 8))
        style.map("TNotebook.Tab",
                  background=[("selected", PANEL_2), ("active", "#232838")],
                  foreground=[("selected", TEXT)])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                        rowheight=24, bordercolor=BORDER, borderwidth=0)
        style.configure("Treeview.Heading", background=PANEL_2, foreground=MUTED,
                        relief="flat", padding=(6, 4))
        style.map("Treeview", background=[("selected", "#1f3b52")], foreground=[("selected", TEXT)])
        style.configure("TEntry", fieldbackground=PANEL_2, foreground=TEXT, insertcolor=TEXT,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=PANEL_2, padding=5)
        style.configure("TCombobox", fieldbackground=PANEL_2, foreground=TEXT,
                        background=PANEL_2, arrowcolor=MUTED, padding=4)
        style.configure("TCheckbutton", background=BG, foreground=TEXT)
        style.configure("Panel.TCheckbutton", background=PANEL, foreground=TEXT)
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL_2,
                        bordercolor=BORDER, lightcolor=ACCENT, darkcolor=ACCENT)

    # ── UI construction ────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        header = tk.Frame(self.root, bg=PANEL, height=64)
        header.pack(fill=tk.X, side=tk.TOP)
        header.pack_propagate(False)
        left = tk.Frame(header, bg=PANEL)
        left.pack(side=tk.LEFT, padx=16, pady=8)
        tk.Label(left, text="OpenWearOTA", bg=PANEL, fg=TEXT,
                 font=("TkDefaultFont", 17, "bold")).pack(side=tk.LEFT)
        tk.Label(left, text=f"  v{__version__}", bg=PANEL, fg=ACCENT,
                 font=("TkDefaultFont", 10)).pack(side=tk.LEFT, pady=(6, 0))
        tk.Label(header, text="Re-purpose e-waste watches via OTA firmware updates",
                 bg=PANEL, fg=MUTED).pack(side=tk.RIGHT, padx=16)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 4))

        self._build_flash_tab()
        self._build_uart_tab()
        self._build_inspector_tab()
        self._build_firmware_tab()
        self._build_settings_tab()

        # Shared activity log.
        log_frame = tk.Frame(self.root, bg=BG)
        log_frame.pack(fill=tk.BOTH, padx=10, pady=(0, 4))
        log_header = tk.Frame(log_frame, bg=BG)
        log_header.pack(fill=tk.X)
        tk.Label(log_header, text="Activity Log", bg=BG, fg=ACCENT,
                 font=("TkDefaultFont", 9, "bold")).pack(side=tk.LEFT)
        ttk.Button(log_header, text="Clear", command=self._clear_log).pack(side=tk.RIGHT)
        text_frame = tk.Frame(log_frame, bg=BORDER, bd=0)
        text_frame.pack(fill=tk.BOTH, expand=False, pady=(4, 0))
        self.log_text = tk.Text(text_frame, height=8, bg=PANEL, fg=TEXT, insertbackground=TEXT,
                                relief="flat", wrap="word", state="disabled",
                                font=("TkFixedFont", 9), padx=8, pady=6)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(text_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.tag_configure("ok", foreground=OK)
        self.log_text.tag_configure("warn", foreground=WARN)
        self.log_text.tag_configure("err", foreground=ERR)
        self.log_text.tag_configure("dim", foreground=MUTED)
        self.log_text.tag_configure("accent", foreground=ACCENT)

        status_bar = tk.Frame(self.root, bg=PANEL)
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)
        self.status_var = tk.StringVar(value="Ready")
        tk.Label(status_bar, textvariable=self.status_var, bg=PANEL, fg=MUTED,
                 anchor="w", padx=12, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)
        info = platform_summary()
        tk.Label(status_bar, text=f"{info['system']} {info['machine']} · Python {info['python']}",
                 bg=PANEL, fg=MUTED, padx=12, pady=4).pack(side=tk.RIGHT)

    def _tab(self, title: str) -> ttk.Frame:
        frame = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(frame, text=title)
        return frame

    def _build_flash_tab(self) -> None:
        tab = self._tab("  Flash  ")
        scan_row = ttk.Frame(tab)
        scan_row.pack(fill=tk.X)
        ttk.Label(scan_row, text="Device scan", style="Section.TLabel").pack(side=tk.LEFT)
        self.scan_timeout_var = tk.StringVar(value=str(self.cfg.get("scan_timeout")))
        ttk.Label(scan_row, text="Timeout (s)").pack(side=tk.LEFT, padx=(16, 4))
        ttk.Entry(scan_row, textvariable=self.scan_timeout_var, width=6).pack(side=tk.LEFT)
        self.scan_filter_var = tk.StringVar()
        ttk.Label(scan_row, text="Filter").pack(side=tk.LEFT, padx=(12, 4))
        ttk.Entry(scan_row, textvariable=self.scan_filter_var, width=16).pack(side=tk.LEFT)
        self.scan_btn = ttk.Button(scan_row, text="Scan", command=self._on_scan)
        self.scan_btn.pack(side=tk.RIGHT)
        self.addr_var = tk.StringVar()
        ttk.Label(scan_row, text="Address").pack(side=tk.LEFT, padx=(12, 4))
        ttk.Entry(scan_row, textvariable=self.addr_var, width=22).pack(side=tk.LEFT)

        cols = ("name", "address", "rssi")
        self.device_tree = ttk.Treeview(tab, columns=cols, show="headings", height=6, selectmode="browse")
        for col, title, width in (("name", "Name", 300), ("address", "Address / UUID", 330), ("rssi", "RSSI", 110)):
            self.device_tree.heading(col, text=title)
            self.device_tree.column(col, width=width, anchor="w" if col != "rssi" else "center")
        self.device_tree.pack(fill=tk.X, pady=(8, 0))
        self.device_tree.bind("<<TreeviewSelect>>", self._on_device_selected)
        self.device_tree.bind("<Double-1>", lambda _e: self._on_detect())

        actions = ttk.Frame(tab, padding=(0, 10, 0, 6))
        actions.pack(fill=tk.X)
        self.detect_btn = ttk.Button(actions, text="Connect && Detect", command=self._on_detect)
        self.detect_btn.pack(side=tk.LEFT)
        self.disconnect_btn = ttk.Button(actions, text="Disconnect", command=self._on_disconnect)
        self.disconnect_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.chip_var = tk.StringVar(value="Not connected")
        ttk.Label(actions, textvariable=self.chip_var, style="Section.TLabel").pack(side=tk.RIGHT)

        info_frame = ttk.Frame(tab, style="Panel.TFrame", padding=10)
        info_frame.pack(fill=tk.X)
        self.mode_var = tk.StringVar(value="Mode: —")
        self.model_var = tk.StringVar(value="Model ID: —")
        self.sdk_var = tk.StringVar(value="")
        ttk.Label(info_frame, textvariable=self.mode_var, style="Panel.TLabel").pack(anchor="w")
        ttk.Label(info_frame, textvariable=self.model_var, style="Panel.TLabel").pack(anchor="w", pady=(2, 0))
        ttk.Label(info_frame, textvariable=self.sdk_var, style="PanelMuted.TLabel",
                  wraplength=980, justify="left").pack(anchor="w", pady=(4, 0))

        fw_row = ttk.Frame(tab, padding=(0, 10, 0, 0))
        fw_row.pack(fill=tk.X)
        ttk.Label(fw_row, text="Firmware", style="Section.TLabel").pack(side=tk.LEFT)
        self.fw_var = tk.StringVar()
        ttk.Entry(fw_row, textvariable=self.fw_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(12, 6))
        ttk.Button(fw_row, text="Browse…", command=self._on_browse_firmware).pack(side=tk.LEFT)
        ttk.Button(fw_row, text="Prebuilts", command=self._on_prebuilts).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(fw_row, text="Inspect", command=self._on_inspect_flash_firmware).pack(side=tk.LEFT, padx=(6, 0))
        self.fw_info_var = tk.StringVar(value="Select a firmware file (.bin / .hex / .zip)")
        ttk.Label(tab, textvariable=self.fw_info_var, style="Muted.TLabel",
                  wraplength=980, justify="left").pack(anchor="w", pady=(5, 0))

        opts = ttk.Frame(tab, padding=(0, 10, 0, 4))
        opts.pack(fill=tk.X)
        self.auto_handover_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Automatically perform app-mode handover and reconnect",
                        variable=self.auto_handover_var).pack(side=tk.LEFT)
        self.verbose_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Verbose protocol log", variable=self.verbose_var).pack(side=tk.LEFT, padx=(18, 0))

        prog_frame = ttk.Frame(tab)
        prog_frame.pack(fill=tk.X, pady=(8, 4))
        self.flash_progress = ttk.Progressbar(prog_frame, mode="determinate", maximum=100)
        self.flash_progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.flash_progress_var = tk.StringVar(value="Idle")
        ttk.Label(prog_frame, textvariable=self.flash_progress_var, width=28,
                  anchor="e").pack(side=tk.RIGHT, padx=(10, 0))

        btn_row = ttk.Frame(tab)
        btn_row.pack(fill=tk.X, pady=(8, 0))
        self.flash_btn = ttk.Button(btn_row, text="Flash Firmware", style="Danger.TButton", command=self._on_flash)
        self.flash_btn.pack(side=tk.RIGHT)
        ttk.Label(btn_row, text="⚠ Flashing wrong firmware can brick your watch.",
                  style="Muted.TLabel").pack(side=tk.LEFT)

    def _build_uart_tab(self) -> None:
        tab = self._tab("  UART  ")
        top = ttk.Frame(tab)
        top.pack(fill=tk.X)
        self.uart_addr_var = tk.StringVar()
        ttk.Label(top, text="Address", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.uart_addr_var, width=26).pack(side=tk.LEFT, padx=(8, 6))
        ttk.Button(top, text="Use Flash Selection", command=self._on_uart_use_flash).pack(side=tk.LEFT)
        self.uart_force_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Force (skip NUS check)", variable=self.uart_force_var).pack(side=tk.LEFT, padx=(10, 0))
        self.uart_hex_var = tk.BooleanVar(value=bool(self.cfg.get("uart_hex")))
        ttk.Checkbutton(top, text="Hex mode", variable=self.uart_hex_var).pack(side=tk.LEFT, padx=(8, 0))
        self.uart_connect_btn = ttk.Button(top, text="Connect", style="Accent.TButton", command=self._on_uart_connect)
        self.uart_connect_btn.pack(side=tk.RIGHT)
        self.uart_disconnect_btn = ttk.Button(top, text="Disconnect", command=self._on_uart_disconnect)
        self.uart_disconnect_btn.pack(side=tk.RIGHT, padx=(0, 6))

        uuid_row = ttk.Frame(tab, padding=(0, 8, 0, 8))
        uuid_row.pack(fill=tk.X)
        self.uart_svc_var = tk.StringVar(value=NUS_SERVICE)
        self.uart_tx_var = tk.StringVar(value=NUS_TX)
        self.uart_rx_var = tk.StringVar(value=NUS_RX)
        for label, var, width in (("Service", self.uart_svc_var, 38), ("TX", self.uart_tx_var, 38), ("RX", self.uart_rx_var, 38)):
            ttk.Label(uuid_row, text=label).pack(side=tk.LEFT)
            ttk.Entry(uuid_row, textvariable=var, width=width, font=("TkFixedFont", 8)).pack(side=tk.LEFT, padx=(4, 8))

        out_frame = tk.Frame(tab, bg=BORDER)
        out_frame.pack(fill=tk.BOTH, expand=True)
        self.uart_out = tk.Text(out_frame, bg=PANEL, fg=TEXT, insertbackground=TEXT,
                                relief="flat", wrap="word", state="disabled",
                                font=("TkFixedFont", 10), padx=8, pady=6)
        self.uart_out.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ustroll = ttk.Scrollbar(out_frame, orient=tk.VERTICAL, command=self.uart_out.yview)
        ustroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.uart_out.configure(yscrollcommand=ustroll.set)
        ttk.Button(tab, text="Clear Output", command=self._clear_uart_out).pack(anchor="e", pady=(4, 0))

        send_row = ttk.Frame(tab, padding=(0, 8, 0, 0))
        send_row.pack(fill=tk.X)
        self.uart_send_var = tk.StringVar()
        self.uart_send_entry = ttk.Entry(send_row, textvariable=self.uart_send_var, font=("TkFixedFont", 10))
        self.uart_send_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.uart_send_entry.bind("<Return>", lambda _e: self._on_uart_send())
        self.uart_send_btn = ttk.Button(send_row, text="Send", style="Accent.TButton", command=self._on_uart_send)
        self.uart_send_btn.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Label(tab, text="Text mode appends a newline. Hex mode accepts e.g. '48 65 6c 6c 6f'.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))

    def _build_inspector_tab(self) -> None:
        tab = self._tab("  Inspector  ")
        top = ttk.Frame(tab)
        top.pack(fill=tk.X)
        self.inspect_addr_var = tk.StringVar()
        ttk.Label(top, text="Address / UUID", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.inspect_addr_var, width=34).pack(side=tk.LEFT, padx=(8, 6))
        ttk.Button(top, text="Use Flash Selection", command=self._on_inspect_use_flash).pack(side=tk.LEFT)
        self.inspect_btn = ttk.Button(top, text="Connect & Dump GATT", style="Accent.TButton",
                                      command=self._on_inspect)
        self.inspect_btn.pack(side=tk.RIGHT)
        self.inspect_summary_var = tk.StringVar(value="Connect to a device to inspect its GATT database.")
        ttk.Label(tab, textvariable=self.inspect_summary_var, style="Muted.TLabel",
                  wraplength=980, justify="left").pack(anchor="w", pady=(8, 6))
        cols = ("uuid", "kind", "details")
        self.gatt_tree = ttk.Treeview(tab, columns=cols, show="headings")
        for col, title, width in (("uuid", "UUID", 390), ("kind", "Type", 100), ("details", "Description / Properties", 430)):
            self.gatt_tree.heading(col, text=title)
            self.gatt_tree.column(col, width=width, anchor="w")
        self.gatt_tree.pack(fill=tk.BOTH, expand=True)

    def _build_firmware_tab(self) -> None:
        tab = self._tab("  Firmware  ")
        top = ttk.Frame(tab)
        top.pack(fill=tk.X)
        ttk.Label(top, text="Inspect firmware offline", style="Section.TLabel").pack(side=tk.LEFT)
        self.fwinspect_path_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.fwinspect_path_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(10, 6))
        ttk.Button(top, text="Browse…", command=self._on_fwtab_browse).pack(side=tk.LEFT)
        self.fwinspect_family_var = tk.StringVar(value="Auto")
        family_box = ttk.Combobox(top, textvariable=self.fwinspect_family_var, width=17, state="readonly",
                                  values=["Auto"] + [FAMILY_SHORT[f] for f in FAMILY_NAMES])
        family_box.pack(side=tk.LEFT, padx=(6, 6))
        ttk.Button(top, text="Inspect", style="Accent.TButton", command=self._on_fwtab_inspect).pack(side=tk.LEFT)
        ttk.Button(top, text="Prebuilts", command=self._on_fwtab_prebuilts).pack(side=tk.LEFT, padx=(6, 0))
        out_frame = tk.Frame(tab, bg=BORDER)
        out_frame.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        self.fw_out = tk.Text(out_frame, bg=PANEL, fg=TEXT, relief="flat", wrap="word",
                              state="disabled", font=("TkFixedFont", 10), padx=8, pady=6)
        self.fw_out.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        fscroll = ttk.Scrollbar(out_frame, orient=tk.VERTICAL, command=self.fw_out.yview)
        fscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.fw_out.configure(yscrollcommand=fscroll.set)
        self.fw_out.tag_configure("warn", foreground=WARN)
        self.fw_out.tag_configure("err", foreground=ERR)
        self.fw_out.tag_configure("ok", foreground=OK)

    def _build_settings_tab(self) -> None:
        tab = self._tab("  Settings  ")
        grid = ttk.Frame(tab, style="Panel.TFrame", padding=14)
        grid.pack(fill=tk.X)
        self.setting_vars: dict[str, tk.StringVar] = {}
        keys = list(DEFAULTS.keys())
        for i, key in enumerate(keys):
            r, c = divmod(i, 2)
            ttk.Label(grid, text=key, style="Panel.TLabel").grid(row=r, column=c * 2, sticky="w", padx=(0, 8), pady=4)
            var = tk.StringVar(value=str(self.cfg.get(key)))
            self.setting_vars[key] = var
            ttk.Entry(grid, textvariable=var, width=26).grid(row=r, column=c * 2 + 1, sticky="w", padx=(0, 24), pady=4)
        btns = ttk.Frame(tab, padding=(0, 10, 0, 0))
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="Save Settings", style="Accent.TButton", command=self._on_save_settings).pack(side=tk.LEFT)
        ttk.Button(btns, text="Reset Defaults", command=self._on_reset_settings).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btns, text="Run Diagnostics", command=self._on_diagnostics).pack(side=tk.RIGHT)
        ttk.Label(tab, text=f"Config file: {self.cfg.path}", style="Muted.TLabel").pack(anchor="w", pady=(10, 0))
        diag_frame = tk.Frame(tab, bg=BORDER)
        diag_frame.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        self.diag_text = tk.Text(diag_frame, bg=PANEL, fg=TEXT, relief="flat", wrap="word",
                                 height=8, state="disabled", font=("TkFixedFont", 9), padx=8, pady=6)
        self.diag_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dscroll = ttk.Scrollbar(diag_frame, orient=tk.VERTICAL, command=self.diag_text.yview)
        dscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.diag_text.configure(yscrollcommand=dscroll.set)

    # ── event pump / logging ───────────────────────────────────────────────
    def _post_startup_log(self) -> None:
        self.log(f"OpenWearOTA v{__version__} ready. Platform: {platform_summary()['system']} "
                 f"({platform_summary()['address_kind']} addresses).", "accent")

    def post(self, kind: str, *payload: Any) -> None:
        self.events.put((kind, payload))

    def log(self, message: str, tag: str = "") -> None:
        stamp = time.strftime("%H:%M:%S")
        if tag == "":
            upper = message.lstrip().lower()
            if upper.startswith("[!]") or "error" in upper[:12] or "fail" in upper[:12]:
                tag = "warn" if upper.startswith("[!]") else "err"
            elif upper.startswith("[✓]"):
                tag = "ok"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n", (tag,) if tag else ())
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _pump_events(self) -> None:
        try:
            for _ in range(200):
                kind, payload = self.events.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(40, self._pump_events)

    def _handle_event(self, kind: str, payload: tuple) -> None:
        if kind == "log":
            msg = payload[0] if payload else ""
            tag = payload[1] if len(payload) > 1 else ""
            self.log(str(msg), tag or "")
        elif kind == "progress":
            done, total = payload
            pct = 100.0 * done / max(1, total)
            self.flash_progress["value"] = pct
            self.flash_progress_var.set(f"{pct:5.1f}%  ({done}/{total})")
        elif kind == "progress_reset":
            self.flash_progress["value"] = 0
        elif kind == "status":
            self.status_var.set(str(payload[0]))
        elif kind == "scan_done":
            results = payload[0]
            self._populate_devices(results)
        elif kind == "detect_done":
            report = payload[0]
            self._apply_report(report)
        elif kind == "flash_done":
            ok, report = payload
            self.flash_progress_var.set("Complete" if ok else "Failed")
            if ok:
                self.log("[✓] Flash completed! Watch should reboot into new firmware.", "ok")
            else:
                self.log("[!] Flash did not complete successfully.", "err")
            self.status_var.set("Flash complete" if ok else "Flash failed")
        elif kind == "firmware_info":
            info = payload[0]
            self._apply_flash_firmware_info(info)
        elif kind == "uart_data":
            self._append_uart(str(payload[0]))
        elif kind == "uart_state":
            connected = bool(payload[0])
            self.status_var.set("UART connected" if connected else "UART disconnected")
            if not connected and self.uart_bridge is not None:
                self.uart_bridge = None
        elif kind == "inspect_done":
            self._apply_inspect(payload[0], payload[1])
        elif kind == "call":
            fn = payload[0]
            try:
                fn()
            except Exception:
                pass
        elif kind == "error":
            msg = str(payload[0])
            self.log(f"[!] {msg}", "err")
            self.status_var.set(msg[:100])

    def _run_task(self, coro, buttons: tuple = ()) -> None:
        for btn in buttons:
            try:
                btn.configure(state=tk.DISABLED)
            except Exception:
                pass
        fut = asyncio.run_coroutine_threadsafe(coro, self.runner.loop)

        def _done(f):
            try:
                exc = f.exception()
            except Exception as e:  # cancelled etc.
                exc = e
            if exc is not None:
                self.post("error", f"{type(exc).__name__}: {exc}")
            self.post("call", lambda: [b.configure(state=tk.NORMAL) for b in buttons if b.winfo_exists()])
        fut.add_done_callback(_done)

    # ── Flash tab actions ──────────────────────────────────────────────────
    def _populate_devices(self, results) -> None:
        for item in self.device_tree.get_children():
            self.device_tree.delete(item)
        self.scan_results = list(results)
        for idx, dev in enumerate(self.scan_results):
            self.device_tree.insert("", "end", iid=str(idx), values=(dev.label, dev.address, f"{dev.rssi} dBm"))

    def _on_device_selected(self, _event=None) -> None:
        sel = self.device_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(getattr(self, "scan_results", [])):
            dev = self.scan_results[idx]
            self.addr_var.set(dev.address)
            self.flash_name = dev.label
            if not self.uart_addr_var.get():
                self.uart_addr_var.set(dev.address)
            if not self.inspect_addr_var.get():
                self.inspect_addr_var.set(dev.address)

    def _on_scan(self) -> None:
        try:
            timeout = max(1.0, float(self.scan_timeout_var.get()))
        except ValueError:
            timeout = 10.0
        name_filter = self.scan_filter_var.get().strip() or None
        self.status_var.set(f"Scanning for {timeout:g}s…")

        async def work():
            self.post("log", f"[*] Scanning BLE devices for {timeout:g}s…")
            try:
                results = await ble.scan_devices(timeout=timeout, name_filter=name_filter)
            except Exception as exc:
                self.post("error", f"Scan failed: {exc}")
                self.post("call", lambda: self.status_var.set("Scan failed"))
                return
            self.post("scan_done", results)
            self.post("log", f"[*] Scan finished: {len(results)} device(s) found.")
            self.post("status", f"Scan finished: {len(results)} device(s)")

        self._run_task(work(), (self.scan_btn,))

    def _selected_address(self) -> str:
        sel = self.device_tree.selection()
        if sel:
            idx = int(sel[0])
            if 0 <= idx < len(getattr(self, "scan_results", [])):
                dev = self.scan_results[idx]
                return dev.address, dev.label
        addr = self.addr_var.get().strip()
        return addr, self.flash_name or ""

    def _on_detect(self) -> None:
        address, name = self._selected_address()
        if not address:
            messagebox.showwarning("OpenWearOTA", "Scan/select a device or enter an address first.")
            return
        self.flash_address = address
        self.flash_name = name
        self.chip_var.set("Connecting…")
        self.status_var.set(f"Connecting to {address}…")

        async def work():
            # Drop any previous flash-tab connection first.
            if self.flash_client is not None:
                await ble.safe_disconnect(self.flash_client)
                self.flash_client = None
                self.flash_report = None
            log_fn = lambda m: self.post("log", f"  {m}")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                self.post("call", lambda: self.chip_var.set("Not connected"))
                return
            self.flash_client = client
            try:
                report = await detect_device(client, address=address, name=name, log=log_fn)
            except Exception as exc:
                self.post("error", f"Detection failed: {exc}")
                await ble.safe_disconnect(client)
                self.flash_client = None
                return
            self.flash_report = report
            self.post("detect_done", report)

        self._run_task(work(), (self.detect_btn,))

    def _apply_report(self, report: Optional[DeviceReport]) -> None:
        if report is None:
            self.chip_var.set("Not connected")
            self.mode_var.set("Mode: —")
            self.model_var.set("Model ID: —")
            self.sdk_var.set("")
            return
        self.chip_var.set(report.family_name)
        self.mode_var.set(f"Mode: {report.mode or '—'}")
        self.model_var.set(f"Model ID: {report.chip_id or '—'}")
        notes = " ".join(report.notes)
        if report.family in SDK_NOTES:
            sdk = SDK_NOTES[report.family]
            self.sdk_var.set(f"{sdk} {notes}".strip())
        else:
            self.sdk_var.set(notes)
        self.post("log", f"[*] Detected: {report.family_name} (mode: {report.mode or '?'})")
        if report.chip_id:
            self.post("log", f"[*] Model ID: {report.chip_id}")
        for note in report.notes:
            self.post("log", f"[!] {note}", "warn")
        # Auto-inspect firmware if a path is already chosen and family known.
        fw = self.fw_var.get().strip()
        if fw and report.family:
            info = inspect_firmware(Path(fw).expanduser(), report.family)
            self.post("firmware_info", info)
        if report.family is None:
            for svc in report.gatt:
                self.post("log", f"    Service {svc['uuid']}")
                for char in svc.get("characteristics", []):
                    self.post("log", f"      Char    {char['uuid']} [{', '.join(char.get('properties', []))}]")

    def _on_disconnect(self) -> None:
        async def work():
            if self.flash_client is not None:
                await ble.safe_disconnect(self.flash_client)
                self.flash_client = None
            self.flash_report = None
            self.post("detect_done", None)
            self.post("log", "[*] Disconnected.")
            self.post("status", "Disconnected")

        self._run_task(work(), (self.disconnect_btn,))

    def _on_browse_firmware(self) -> None:
        path = filedialog.askopenfilename(
            title="Select firmware file",
            filetypes=[("Firmware", "*.bin *.hex *.hex4 *.hex16 *.zip"), ("All files", "*.*")],
        )
        if path:
            self.fw_var.set(path)
            self._on_inspect_flash_firmware()

    def _on_prebuilts(self) -> None:
        fam = self.flash_report.family if self.flash_report else None
        items = list_prebuilts(fam)
        if not items:
            messagebox.showinfo("OpenWearOTA", "No prebuilt firmware files found for this chipset.")
            self.log("[*] No prebuilt firmware files found.", "dim")
            return
        picker = tk.Toplevel(self.root)
        picker.title("Prebuilt firmware")
        picker.configure(bg=BG)
        picker.geometry("720x380")
        tree = ttk.Treeview(picker, columns=("path",), show="headings")
        tree.heading("path", text="Firmware file")
        tree.column("path", width=680, anchor="w")
        tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        for idx, p in enumerate(items):
            tree.insert("", "end", iid=str(idx), values=(str(p),))

        def choose():
            sel = tree.selection()
            if sel:
                p = items[int(sel[0])]
                self.fw_var.set(str(p))
                picker.destroy()
                self._on_inspect_flash_firmware()

        ttk.Button(picker, text="Use Selected", style="Accent.TButton", command=choose).pack(pady=(0, 10))

    def _on_inspect_flash_firmware(self) -> None:
        raw = self.fw_var.get().strip()
        if not raw:
            return
        fam = self.flash_report.family if self.flash_report else None
        info = inspect_firmware(Path(raw).expanduser(), fam)
        self._apply_flash_firmware_info(info)

    def _apply_flash_firmware_info(self, info) -> None:
        if info.errors:
            self.fw_info_var.set("✗ " + "; ".join(info.errors))
            self.post("log", f"[!] Firmware errors: {'; '.join(info.errors)}", "err")
        else:
            summary = f"{info.size} bytes · {info.kind}"
            if info.metadata.get("telink_version"):
                summary += f" · version {info.metadata['telink_version']}"
            if info.metadata.get("slots"):
                summary += " · slots: " + ", ".join(f"{k}={v}B" for k, v in info.metadata["slots"].items())
            self.fw_info_var.set(summary)
        for warning in info.warnings:
            self.post("log", f"[!] {warning}", "warn")

    def _on_flash(self) -> None:
        raw = self.fw_var.get().strip()
        if not raw:
            messagebox.showwarning("OpenWearOTA", "Choose a firmware file first.")
            return
        if self.flash_client is None or self.flash_report is None:
            messagebox.showwarning("OpenWearOTA", "Connect and detect the watch first.")
            return
        report = self.flash_report
        if report.family is None:
            messagebox.showerror("OpenWearOTA", "Unsupported/unknown chipset; refusing to flash.")
            return
        fw_path = Path(raw).expanduser()
        if not fw_path.is_file():
            messagebox.showerror("OpenWearOTA", f"Firmware file not found:\n{fw_path}")
            return
        info = inspect_firmware(fw_path, report.family)
        if info.errors:
            messagebox.showerror("OpenWearOTA", "Firmware failed validation:\n" + "\n".join(info.errors))
            return
        if not messagebox.askyesno(
            "Confirm flash",
            f"Flash this firmware?\n\n"
            f"Device: {report.name or self.flash_address}\n"
            f"Chipset: {report.family_name}\n"
            f"Mode: {report.mode or '?'}\n"
            f"Firmware: {fw_path.name} ({fw_path.stat().st_size} bytes)\n\n"
            "Wrong firmware can brick your watch. Continue?",
            icon="warning",
        ):
            return
        address = self.flash_address or report.address
        name = self.flash_name or report.name
        auto_handover = bool(self.auto_handover_var.get())
        verbose = bool(self.verbose_var.get())
        self.flash_progress["value"] = 0
        self.flash_progress_var.set("Starting…")
        self.status_var.set("Flashing…")

        async def work():
            client = self.flash_client
            current_report = self.flash_report
            log_fn = lambda m: self.post("log", f"  {m}")
            progress = lambda done, total: self.post("progress", done, total)
            try:
                needs_handover = (
                    current_report.family == "shb_slb" and current_report.mode == "SHB_APP"
                ) or (current_report.family == "realsil" and current_report.mode == "APP")
                if needs_handover:
                    if not auto_handover:
                        self.post("error", "Watch needs app-mode handover; enable automatic handover.")
                        return
                    self.post("log", "[*] Performing app-mode handover…")
                    new_client, new_report = await handover_and_reconnect(
                        client, current_report,
                        scan_timeout=float(self.cfg.get("scan_timeout")),
                        connect_timeout=float(self.cfg.get("connect_timeout")),
                        mtu=int(self.cfg.get("mtu")), log=log_fn,
                    )
                    self.flash_client = new_client
                    self.flash_report = new_report
                    if new_client is None or new_report is None:
                        self.post("error", "Handover did not find the OTA-mode device.")
                        return
                    client = new_client
                    current_report = new_report
                    self.post("detect_done", new_report)
                    info2 = inspect_firmware(fw_path, current_report.family)
                    if info2.errors:
                        self.post("error", "Firmware invalid for OTA-mode chipset: " + "; ".join(info2.errors))
                        return
                ok = await flash_device(
                    client, current_report, fw_path,
                    verbose=verbose, progress=progress, log=log_fn,
                    limit_function=True if (current_report.family == "realsil" and current_report.mode == "DFU") else None,
                    realsil_encrypt=True,
                    telink_pace_ms=int(self.cfg.get("telink_pace_ms")),
                )
                self.post("flash_done", ok, current_report)
            finally:
                # Device reboots / connection drops after a flash; clean up.
                if self.flash_client is not None:
                    await ble.safe_disconnect(self.flash_client)
                    self.flash_client = None
                self.flash_report = None
                self.post("progress_reset")
                self.post("call", lambda: self._apply_report(None))
                self.post("call", lambda: self._on_after_flash())

        self._run_task(work(), (self.flash_btn,))

    def _on_after_flash(self) -> None:
        self.mode_var.set("Mode: —")
        self.model_var.set("Model ID: —")
        self.chip_var.set("Not connected")

    # ── UART tab actions ───────────────────────────────────────────────────
    def _on_uart_use_flash(self) -> None:
        addr, _name = self._selected_address()
        if addr:
            self.uart_addr_var.set(addr)

    def _on_inspect_use_flash(self) -> None:
        addr, _name = self._selected_address()
        if addr:
            self.inspect_addr_var.set(addr)

    def _append_uart(self, text: str) -> None:
        self.uart_out.configure(state="normal")
        self.uart_out.insert("end", text)
        self.uart_out.see("end")
        self.uart_out.configure(state="disabled")

    def _clear_uart_out(self) -> None:
        self.uart_out.configure(state="normal")
        self.uart_out.delete("1.0", "end")
        self.uart_out.configure(state="disabled")

    def _on_uart_connect(self) -> None:
        address = self.uart_addr_var.get().strip()
        if not address:
            messagebox.showwarning("OpenWearOTA", "Enter or select a device address first.")
            return
        svc = self.uart_svc_var.get().strip() or NUS_SERVICE
        tx = self.uart_tx_var.get().strip() or NUS_TX
        rx = self.uart_rx_var.get().strip() or NUS_RX
        force = bool(self.uart_force_var.get())
        hex_mode = bool(self.uart_hex_var.get())
        self.status_var.set("Connecting UART…")

        async def work():
            if self.uart_bridge is not None:
                await self.uart_bridge.close()
                self.uart_bridge = None
            if self.uart_client is not None:
                await ble.safe_disconnect(self.uart_client)
                self.uart_client = None
            log_fn = lambda m: self.post("log", f"  {m}")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                self.post("status", "UART disconnected")
                return
            self.uart_client = client
            services = ble.service_uuids(client)
            if svc == NUS_SERVICE and not detect_uart_service(services) and not force:
                self.post("error", "Nordic UART Service not advertised. Use custom UUIDs or enable Force.")
                await ble.safe_disconnect(client)
                self.uart_client = None
                self.post("uart_state", False)
                return
            if hex_mode:
                on_data = lambda raw: self.post("uart_data", raw.hex(" ") + " ")
                on_text = None
            else:
                on_data = None
                on_text = lambda text: self.post("uart_data", text)
            bridge = UartBridge(
                client, service_uuid=svc, tx_uuid=tx, rx_uuid=rx,
                pace_s=float(self.cfg.get("uart_pace_s")),
                on_data=on_data, on_text=on_text, log=log_fn,
            )
            try:
                await bridge.start()
            except Exception as exc:
                self.post("error", f"UART subscribe failed: {exc}")
                await ble.safe_disconnect(client)
                self.uart_client = None
                self.post("uart_state", False)
                return
            self.uart_bridge = bridge
            self.uart_hex_active = hex_mode
            self.post("uart_state", True)
            self.post("log", f"[*] UART bridge connected ({'hex' if hex_mode else 'text'} mode).")

        self._run_task(work(), (self.uart_connect_btn,))

    def _on_uart_disconnect(self) -> None:
        async def work():
            if self.uart_bridge is not None:
                await self.uart_bridge.close()
                self.uart_bridge = None
            if self.uart_client is not None:
                await ble.safe_disconnect(self.uart_client)
                self.uart_client = None
            self.post("uart_state", False)
            self.post("log", "[*] UART bridge closed.")

        self._run_task(work(), (self.uart_disconnect_btn,))

    def _on_uart_send(self) -> None:
        raw = self.uart_send_var.get()
        if not raw:
            return
        if self.uart_bridge is None:
            messagebox.showwarning("OpenWearOTA", "Connect the UART bridge first.")
            return
        try:
            if self.uart_hex_active:
                payload = parse_hex_input(raw)
            else:
                payload = (raw + "\n").encode("utf-8")
        except ValueError as exc:
            self.post("error", str(exc))
            return
        self.uart_send_var.set("")

        async def work():
            try:
                await self.uart_bridge.send(payload)
            except Exception as exc:
                self.post("error", f"Send failed: {exc}")

        fut = asyncio.run_coroutine_threadsafe(work(), self.runner.loop)
        fut.add_done_callback(lambda f: None)

    # ── Inspector tab actions ──────────────────────────────────────────────
    def _on_inspect(self) -> None:
        address = self.inspect_addr_var.get().strip()
        if not address:
            messagebox.showwarning("OpenWearOTA", "Enter or select a device address first.")
            return
        self.status_var.set(f"Inspecting {address}…")

        async def work():
            log_fn = lambda m: self.post("log", f"  {m}")
            try:
                client = await ble.connect_device(
                    address, timeout=float(self.cfg.get("connect_timeout")),
                    mtu=int(self.cfg.get("mtu")), log=log_fn,
                )
            except Exception as exc:
                self.post("error", f"Connection failed: {exc}")
                return
            try:
                report = await detect_device(client, address=address, log=log_fn)
            finally:
                await ble.safe_disconnect(client)
            self.post("inspect_done", report, report.gatt)

        self._run_task(work(), (self.inspect_btn,))

    def _apply_inspect(self, report: DeviceReport, gatt: list[dict]) -> None:
        self.inspect_summary_var.set(
            f"{report.family_name} · mode: {report.mode or '—'} · model: {report.chip_id or '—'}"
            + (" · " + " ".join(report.notes) if report.notes else "")
        )
        for item in self.gatt_tree.get_children():
            self.gatt_tree.delete(item)
        for svc in gatt:
            self.gatt_tree.insert("", "end", values=(svc["uuid"], "Service", svc.get("description", "")))
            for char in svc.get("characteristics", []):
                props = ", ".join(char.get("properties", []))
                self.gatt_tree.insert("", "end", values=(char["uuid"], "Characteristic", props))
        self.post("log", f"[*] GATT dump complete: {len(gatt)} service(s).")
        self.post("status", "Inspection complete")

    # ── Firmware tab actions ───────────────────────────────────────────────
    def _on_fwtab_browse(self) -> None:
        path = filedialog.askopenfilename(
            title="Select firmware file",
            filetypes=[("Firmware", "*.bin *.hex *.hex4 *.hex16 *.zip"), ("All files", "*.*")],
        )
        if path:
            self.fwinspect_path_var.set(path)
            self._on_fwtab_inspect()

    def _on_fwtab_prebuilts(self) -> None:
        items = list_prebuilts()
        if not items:
            messagebox.showinfo("OpenWearOTA", "No prebuilt firmware files found.")
            return
        picker = tk.Toplevel(self.root)
        picker.title("Prebuilt firmware")
        picker.configure(bg=BG)
        picker.geometry("720x380")
        tree = ttk.Treeview(picker, columns=("path",), show="headings")
        tree.heading("path", text="Firmware file")
        tree.column("path", width=680, anchor="w")
        tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        for idx, p in enumerate(items):
            tree.insert("", "end", iid=str(idx), values=(str(p),))

        def choose():
            sel = tree.selection()
            if sel:
                self.fwinspect_path_var.set(str(items[int(sel[0])]))
                picker.destroy()
                self._on_fwtab_inspect()

        ttk.Button(picker, text="Use Selected", style="Accent.TButton", command=choose).pack(pady=(0, 10))

    def _on_fwtab_inspect(self) -> None:
        raw = self.fwinspect_path_var.get().strip()
        if not raw:
            return
        fam_label = self.fwinspect_family_var.get()
        family = None
        if fam_label and fam_label != "Auto":
            for key, short in FAMILY_SHORT.items():
                if short == fam_label:
                    family = key
                    break
        info = inspect_firmware(Path(raw).expanduser(), family)
        self.fw_out.configure(state="normal")
        self.fw_out.delete("1.0", "end")
        for key, value in describe_firmware(info):
            self.fw_out.insert("end", f"{key:<24} {value}\n")
        if info.warnings:
            self.fw_out.insert("end", "\nWarnings:\n")
            for w in info.warnings:
                self.fw_out.insert("end", f"  ! {w}\n", ("warn",))
        if info.errors:
            self.fw_out.insert("end", "\nErrors:\n")
            for e in info.errors:
                self.fw_out.insert("end", f"  ✗ {e}\n", ("err",))
        if info.ok:
            self.fw_out.insert("end", "\n✓ Firmware parsed successfully.\n", ("ok",))
        self.fw_out.configure(state="disabled")

    # ── Settings tab actions ───────────────────────────────────────────────
    def _on_save_settings(self) -> None:
        changed = []
        for key, var in self.setting_vars.items():
            raw = var.get().strip()
            try:
                value = self.cfg.set(key, raw)
            except (ValueError, KeyError) as exc:
                messagebox.showerror("OpenWearOTA", f"{key}: {exc}")
                return
            if isinstance(value, bool):
                var.set(str(value))
            changed.append(key)
        self.cfg.save()
        self.scan_timeout_var.set(str(self.cfg.get("scan_timeout")))
        self.log(f"[*] Settings saved ({len(changed)} keys) to {self.cfg.path}.", "ok")
        self.status_var.set("Settings saved")

    def _on_reset_settings(self) -> None:
        if not messagebox.askyesno("OpenWearOTA", "Reset all settings to defaults?"):
            return
        self.cfg.reset()
        self.cfg.save()
        for key, var in self.setting_vars.items():
            var.set(str(self.cfg.get(key)))
        self.scan_timeout_var.set(str(self.cfg.get("scan_timeout")))
        self.log("[*] Settings reset to defaults.", "accent")

    def _on_diagnostics(self) -> None:
        checks = run_doctor()
        self.diag_text.configure(state="normal")
        self.diag_text.delete("1.0", "end")
        for c in checks:
            self.diag_text.insert("end", f"{c.symbol}  {c.name}: {c.detail}\n")
            if c.hint and c.status in ("warn", "fail"):
                self.diag_text.insert("end", f"     hint: {c.hint}\n")
        self.diag_text.configure(state="disabled")
        self.log("[*] Diagnostics updated.", "accent")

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
        print("Install python3-tk (Linux) or use Python from python.org (Windows/macOS).", file=sys.stderr)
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
