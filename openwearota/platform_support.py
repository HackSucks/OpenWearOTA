"""Platform detection and environment diagnostics.

BLE behaviour differs noticeably between Linux/BlueZ, macOS/CoreBluetooth and
Windows/WinRT (address formats, permission prompts, adapter availability).
This module keeps those platform quirks in one place and powers the
``openwearota doctor`` command.
"""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .config import config_path


@dataclass
class Check:
    name: str
    status: str  # "ok" | "warn" | "fail" | "info"
    detail: str
    hint: str = ""

    @property
    def symbol(self) -> str:
        return {"ok": "✓", "warn": "!", "fail": "✗", "info": "i"}.get(self.status, "?")


def is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "")


def is_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text()
        return any(tag in cgroup for tag in ("docker", "kubepods", "podman", "lxc"))
    except OSError:
        return False


def address_kind() -> str:
    """Return how BLE device addresses are represented on this OS."""
    if sys.platform == "darwin":
        return "uuid"
    if sys.platform == "win32":
        return "mac"
    return "mac"


def address_hint() -> str:
    if sys.platform == "darwin":
        return "macOS exposes CoreBluetooth peripheral UUIDs instead of MAC addresses."
    if sys.platform == "win32":
        return "Windows uses 'AA:BB:CC:DD:EE:FF' (or 'AA-BB-...') addresses via WinRT."
    return "Linux/BlueZ uses 'AA:BB:CC:DD:EE:FF' addresses."


def platform_summary() -> dict[str, str]:
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "address_kind": address_kind(),
        "wsl": "yes" if is_wsl() else "no",
        "termux": "yes" if is_termux() else "no",
        "container": "yes" if is_container() else "no",
    }


def _linux_rfkill() -> list[tuple[str, bool, bool]]:
    out: list[tuple[str, bool, bool]] = []
    root = Path("/sys/class/rfkill")
    if not root.is_dir():
        return out
    for entry in sorted(root.iterdir()):
        try:
            typ = (entry / "type").read_text().strip()
            if typ != "bluetooth":
                continue
            name = (entry / "name").read_text().strip()
            soft = (entry / "soft").read_text().strip() == "1"
            hard = (entry / "hard").read_text().strip() == "1"
            out.append((name, soft, hard))
        except OSError:
            continue
    return out


def run_doctor() -> list[Check]:
    checks: list[Check] = []
    py_ok = sys.version_info >= (3, 10)
    checks.append(Check(
        "Python",
        "ok" if py_ok else "fail",
        f"{platform.python_version()} ({platform.machine()})",
        "" if py_ok else "OpenWearOTA requires Python 3.10 or newer.",
    ))

    checks.append(Check(
        "Platform",
        "info",
        f"{platform.system()} {platform.release()} — {address_hint()}",
    ))

    # bleak
    if importlib.util.find_spec("bleak") is None:
        checks.append(Check(
            "bleak",
            "fail",
            "not installed",
            "Install BLE support with: pip install 'openwearota[ble]' (or pip install bleak)",
        ))
    else:
        try:
            import bleak  # noqa: F401
            try:
                from importlib.metadata import version as _pkg_version
                version = _pkg_version("bleak")
            except Exception:
                version = getattr(bleak, "__version__", "unknown")
        except Exception as exc:  # pragma: no cover - defensive
            version = f"import failed: {exc}"
        checks.append(Check("bleak", "ok", f"version {version}"))

    # tkinter / GUI
    if importlib.util.find_spec("tkinter") is None:
        checks.append(Check(
            "Tkinter GUI",
            "warn",
            "tkinter not available",
            "Install your distro's python3-tk package to use 'openwearota gui'.",
        ))
    else:
        checks.append(Check("Tkinter GUI", "ok", "available (openwearota gui)"))

    # OS-specific BLE hints
    if sys.platform.startswith("linux"):
        if is_wsl():
            checks.append(Check(
                "Bluetooth backend",
                "fail",
                "WSL detected",
                "WSL has no native BLE stack. Run OpenWearOTA on native Linux or Windows.",
            ))
        elif is_termux():
            checks.append(Check(
                "Bluetooth backend",
                "warn",
                "Termux/Android detected",
                "bleak's desktop backends do not support Android; use a Linux/macOS/Windows host.",
            ))
        else:
            rfkill = _linux_rfkill()
            if not rfkill:
                checks.append(Check(
                    "Bluetooth adapter",
                    "warn",
                    "no rfkill Bluetooth entry found",
                    "Check that a BLE adapter exists (hciconfig / bluetoothctl list) and BlueZ is running.",
                ))
            else:
                blocked = [name for name, soft, hard in rfkill if soft or hard]
                names = ", ".join(name for name, _, _ in rfkill)
                if blocked:
                    checks.append(Check(
                        "Bluetooth adapter",
                        "warn",
                        f"rfkill-blocked: {', '.join(blocked)}",
                        "Unblock with: rfkill unblock bluetooth",
                    ))
                else:
                    checks.append(Check("Bluetooth adapter", "ok", names))
            if not shutil.which("bluetoothctl"):
                checks.append(Check(
                    "BlueZ tools",
                    "warn",
                    "bluetoothctl not found",
                    "Install bluez (and ensure bluetoothd is running) for reliable BLE scanning.",
                ))
            else:
                checks.append(Check("BlueZ tools", "ok", shutil.which("bluetoothctl") or "bluetoothctl"))
            if is_container():
                checks.append(Check(
                    "Container",
                    "warn",
                    "container environment detected",
                    "D-Bus/BlueZ access may require mounting /run/dbus and passing the Bluetooth socket.",
                ))
    elif sys.platform == "darwin":
        checks.append(Check(
            "Bluetooth backend",
            "ok",
            "CoreBluetooth (macOS)",
            "Grant Bluetooth permission to your terminal/Python on first scan. Addresses are UUIDs.",
        ))
    elif sys.platform == "win32":
        checks.append(Check(
            "Bluetooth backend",
            "ok",
            "WinRT (Windows)",
            "Ensure Bluetooth is enabled and the 'Bluetooth Support Service' (bthserv) is running.",
        ))
    else:
        checks.append(Check(
            "Bluetooth backend",
            "warn",
            f"unsupported platform: {sys.platform}",
            "bleak supports Linux, macOS and Windows.",
        ))

    # Terminal / display
    checks.append(Check(
        "Terminal",
        "ok" if sys.stdout.isatty() else "info",
        "interactive TTY" if sys.stdout.isatty() else "non-interactive output",
    ))
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        checks.append(Check(
            "Display",
            "info",
            "no DISPLAY/WAYLAND_DISPLAY — GUI mode unavailable in this session",
        ))
    else:
        checks.append(Check("Display", "ok", os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY") or "available"))

    checks.append(Check("Config file", "info", str(config_path())))
    return checks
