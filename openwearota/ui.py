"""Terminal UI primitives (styled output, tables, prompts, progress bars).

No third-party dependencies: works on Linux/macOS/Windows terminals with a
graceful plain-text fallback when colour is disabled or output is redirected.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from typing import Any, Optional, Sequence

from . import __version__

BANNER = r"""
  ___                 __        __            ___  _____  _
 / _ \ _ __  ___ _ _ \ \      / /__  __ _ _ / _ \|_   _|/ \
| | | | '_ \/ _ \ '_ \ \ /\ / / _ \/ _` | | | | | | |/ _ \
| |_| | |_) \  __/ | | \ V  V /  __/ (_| | |_| | | |/ ___ \
 \___/| .__/ \___|_| |_|\_/\_/ \___|\__,_|\___/  |_/_/   \_\
      |_|
"""


def _supports_unicode(stream) -> bool:
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        "✓─╭".encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _enable_windows_ansi() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def should_color(mode: str, stream) -> bool:
    mode = (mode or "auto").lower()
    if mode in ("never", "false", "off", "0", "no"):
        return False
    if mode in ("always", "true", "on", "1", "yes", "force"):
        return True
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("FORCE_COLOR") not in (None, "", "0"):
        return True
    if os.environ.get("TERM") == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


class Console:
    def __init__(self, color: str = "auto", stream=None, plain: bool = False) -> None:
        self.stream = stream or sys.stdout
        self.plain = plain
        self.color = False if plain else should_color(color, self.stream)
        if self.color:
            _enable_windows_ansi()
        self.unicode = _supports_unicode(self.stream)
        self.width = max(40, min(80, shutil.get_terminal_size((80, 24)).columns))

    # ── styling ────────────────────────────────────────────────────────────
    def _c(self, code: str, text: str) -> str:
        if not self.color:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, t: str) -> str:
        return self._c("1", str(t))

    def dim(self, t: str) -> str:
        return self._c("2", str(t))

    def red(self, t: str) -> str:
        return self._c("31", str(t))

    def green(self, t: str) -> str:
        return self._c("32", str(t))

    def yellow(self, t: str) -> str:
        return self._c("33", str(t))

    def blue(self, t: str) -> str:
        return self._c("34", str(t))

    def magenta(self, t: str) -> str:
        return self._c("35", str(t))

    def cyan(self, t: str) -> str:
        return self._c("36", str(t))

    # ── output ─────────────────────────────────────────────────────────────
    def print(self, *args, **kwargs) -> None:
        kwargs.setdefault("file", self.stream)
        print(*args, **kwargs)

    def line(self, text: str = "") -> None:
        self.print(text)

    def rule(self, width: Optional[int] = None, char: str = "─") -> None:
        if not self.unicode:
            char = "-"
        self.print(self.dim((char * (width or (self.width - 2)))))

    def header(self, title: str) -> None:
        self.line()
        self.rule()
        self.print("  " + self.bold(title))
        self.rule()
        self.line()

    def banner(self, show: bool = True) -> None:
        if not show:
            return
        if self.unicode:
            for line in BANNER.strip("\n").splitlines():
                self.print(self.cyan(line))
        else:
            self.print(self.cyan(BANNER.strip("\n")))
        self.print(
            "  " + self.bold("OpenWearOTA") + " " + self.dim(f"v{__version__}")
            + "  " + self.dim("— re-purpose your e-waste watches via OTA firmware updates")
        )
        self.line()

    def warning_panel(self, text: str) -> None:
        self.line()
        self.print("  " + self.yellow(self.bold("⚠  " + text)))
        self.line()

    def brick_warning(self) -> None:
        self.line()
        self.print("  " + self.yellow(self.bold("⚠  WARNING: I AM NOT RESPONSIBLE IF YOU BRICK YOUR WATCH.")))
        self.print("  " + self.yellow("   You chose to flash custom firmware onto your watch."))
        self.print("  " + self.yellow("   Make sure your firmware is compiled with the SDK for YOUR watch's chipset."))
        self.print("  " + self.yellow("   OpenWearOTA identifies the chipset before flashing, but cannot validate the image."))
        self.line()

    def success(self, text: str) -> None:
        mark = "✓" if self.unicode else "OK"
        self.print("  " + self.green(f"{mark} {text}"))

    def error(self, text: str) -> None:
        mark = "✗" if self.unicode else "!"
        self.print("  " + self.red(f"{mark} {text}"))

    def warn(self, text: str) -> None:
        self.print("  " + self.yellow(f"! {text}"))

    def info(self, text: str) -> None:
        self.print("  " + self.cyan(f"* {text}"))

    def table(self, headers: Sequence[str], rows: Sequence[Sequence[Any]], *, title: Optional[str] = None) -> None:
        headers = [str(h) for h in headers]
        rows = [[str(c) for c in row] for row in rows]
        if title:
            self.print("  " + self.bold(title))
        widths = [len(h) for h in headers]
        for row in rows:
            for i, cell in enumerate(row):
                if i < len(widths):
                    widths[i] = max(widths[i], len(cell))
        sep = "  "
        if self.unicode:
            top = "  ┌" + "┬".join("─" * (w + 2) for w in widths) + "┐"
            mid = "  ├" + "┼".join("─" * (w + 2) for w in widths) + "┤"
            bot = "  └" + "┴".join("─" * (w + 2) for w in widths) + "┘"
            self.print(self.dim(top))
            self.print("  │ " + " │ ".join(self.bold(h.ljust(w)) for h, w in zip(headers, widths)) + " │")
            self.print(self.dim(mid))
            for row in rows:
                cells = [c.ljust(widths[i]) for i, c in enumerate(row)]
                self.print("  │ " + " │ ".join(cells) + " │")
            self.print(self.dim(bot))
        else:
            self.print("  " + " | ".join(h.ljust(w) for h, w in zip(headers, widths)))
            self.print("  " + "-+-".join("-" * w for w in widths))
            for row in rows:
                cells = [c.ljust(widths[i]) for i, c in enumerate(row)]
                self.print("  " + " | ".join(cells))

    def kv(self, rows: Sequence[tuple[str, Any]], indent: str = "  ") -> None:
        if not rows:
            return
        width = max(len(str(k)) for k, _ in rows)
        for key, value in rows:
            self.print(f"{indent}{self.cyan(str(key).ljust(width))}  {value}")

    def gatt_dump(self, gatt: Sequence[dict]) -> None:
        for svc in gatt:
            self.print(f"  {self.cyan('Service')} {svc['uuid']} {self.dim(svc.get('description', ''))}")
            for char in svc.get("characteristics", []):
                props = ", ".join(char.get("properties", []))
                self.print(
                    f"    {self.dim('Char')}    {char['uuid']} {self.dim('[' + props + ']')}"
                )
        self.line()

    # ── prompts ────────────────────────────────────────────────────────────
    def prompt(self, text: str, default: str = "") -> str:
        suffix = f" [{self.dim(default)}]" if default else ""
        try:
            value = input(f"  {text}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            self.line()
            return default
        return value or default

    def confirm(self, text: str, default: bool = False) -> bool:
        suffix = "[Y/n]" if default else "[y/N]"
        raw = self.prompt(f"{text} {suffix}", "y" if default else "n")
        return raw.strip().lower() in ("y", "yes", "1", "true")

    def pick(self, options: Sequence[str], title: str = "Choose", allow_back: bool = True) -> Optional[int]:
        self.print(f"  {self.bold(title)}")
        self.line()
        for i, opt in enumerate(options, 1):
            self.print(f"    {self.cyan(str(i))}.  {opt}")
        if allow_back:
            self.print(f"    {self.dim('0')}.  {self.dim('Back')}")
        self.line()
        while True:
            hint = f"Enter number (1-{len(options)}, or 0 to go back)" if allow_back else f"Enter number (1-{len(options)})"
            raw = self.prompt(hint, "0" if allow_back else "1")
            if raw == "0" and allow_back:
                return None
            try:
                idx = int(raw) - 1
                if 0 <= idx < len(options):
                    return idx
            except ValueError:
                pass
            self.error(f"Please enter a number between 1 and {len(options)}.")


class ProgressDisplay:
    """Callable progress callback that renders an in-place terminal bar."""

    def __init__(self, console: Console, label: str = "Progress", min_interval: float = 0.08) -> None:
        self.console = console
        self.label = label
        self.min_interval = min_interval
        self.interactive = bool(getattr(console.stream, "isatty", lambda: False)()) and not console.plain
        self.start = time.monotonic()
        self.last_time = 0.0
        self.last_pct = -1
        self.next_decile = 0
        self.finished = False

    def __call__(self, done: int, total: int) -> None:
        total = max(1, int(total))
        done = max(0, min(int(done), total))
        pct = int(100 * done / total)
        now = time.monotonic()
        if not self.interactive:
            if pct >= self.next_decile or done == total:
                self.console.print(f"  {self.label}: {pct:3d}% ({done}/{total})")
                self.next_decile = ((pct // 10) + 1) * 10
            return
        if now - self.last_time < self.min_interval and done < total:
            return
        self.last_time = now
        elapsed = max(1e-6, now - self.start)
        speed = done / elapsed
        bar_width = 24
        filled = int(bar_width * done / total)
        if self.console.unicode:
            bar = "█" * filled + "░" * (bar_width - filled)
        else:
            bar = "#" * filled + "-" * (bar_width - filled)
        eta = (total - done) / speed if speed > 0 else 0
        line = (
            f"\r  {self.label:<10} {self.console.cyan(bar)} {pct:3d}%  "
            f"{done}/{total}  {speed / 1024:.1f} KiB/s  ETA {eta:4.1f}s"
        )
        self.console.stream.write(line + "\033[K")
        self.console.stream.flush()
        self.last_pct = pct

    def finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        if self.interactive and self.last_pct >= 0:
            self.console.stream.write("\n")
            self.console.stream.flush()
