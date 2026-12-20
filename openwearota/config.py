"""Persistent user configuration (JSON)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "scan_timeout": 10.0,
    "connect_timeout": 15.0,
    "mtu": 517,
    "telink_pace_ms": 8,
    "flash_confirm": True,
    "verify_firmware": True,
    "color": "auto",
    "gui_theme": "dark",
    "log_file": "",
    "uart_pace_s": 0.02,
    "uart_hex": False,
}

_TYPE_HINTS = {
    "scan_timeout": float,
    "connect_timeout": float,
    "mtu": int,
    "telink_pace_ms": int,
    "flash_confirm": bool,
    "verify_firmware": bool,
    "color": str,
    "gui_theme": str,
    "log_file": str,
    "uart_pace_s": float,
    "uart_hex": bool,
}


def config_dir() -> Path:
    override = os.environ.get("OPENWEAROTA_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "OpenWearOTA"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "OpenWearOTA"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "openwearota"


def config_path() -> Path:
    override = os.environ.get("OPENWEAROTA_CONFIG")
    if override:
        return Path(override).expanduser()
    return config_dir() / "config.json"


def _coerce(key: str, value: Any) -> Any:
    hint = _TYPE_HINTS.get(key)
    if hint is None:
        return value
    if hint is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{key}: expected a boolean (true/false)")
    if hint is int:
        return int(value)
    if hint is float:
        return float(value)
    return str(value)


class Config:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else config_path()
        self.data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        self.data = dict(DEFAULTS)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key, value in raw.items():
            if key in DEFAULTS:
                try:
                    self.data[key] = _coerce(key, value)
                except (TypeError, ValueError):
                    pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, DEFAULTS.get(key, default))

    def set(self, key: str, value: Any) -> Any:
        if key not in DEFAULTS:
            raise KeyError(f"Unknown setting: {key}")
        coerced = _coerce(key, value)
        self.data[key] = coerced
        return coerced

    def reset(self) -> None:
        self.data = dict(DEFAULTS)
