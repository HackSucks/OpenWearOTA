"""Small logging/progress abstraction shared by drivers and front-ends.

Drivers never write to ``sys.stdout`` directly; they emit through a
:class:`Reporter`.  The CLI prints styled lines, the GUI forwards them to its
log pane, and tests can collect them in a list.
"""
from __future__ import annotations

from typing import Callable, Optional

LogFn = Callable[[str], None]
ProgressFn = Callable[[int, int], None]


class Reporter:
    """Collects log lines and progress updates for one flash session."""

    def __init__(
        self,
        log: Optional[LogFn] = None,
        progress: Optional[ProgressFn] = None,
        verbose: bool = False,
    ) -> None:
        self._log = log or print
        self._progress = progress
        self.verbose = verbose

    # ── logging ────────────────────────────────────────────────────────────
    def raw(self, message: str) -> None:
        self._log(message)

    def info(self, message: str) -> None:
        self._log(f"[*] {message}")

    def detail(self, message: str) -> None:
        if self.verbose:
            self._log(f"    {message}")

    def warn(self, message: str) -> None:
        self._log(f"[!] {message}")

    def error(self, message: str) -> None:
        self._log(f"[!] {message}")

    def success(self, message: str) -> None:
        self._log(f"[✓] {message}")

    # ── progress ───────────────────────────────────────────────────────────
    def progress(self, done: int, total: int) -> None:
        if self._progress is not None:
            try:
                self._progress(done, total)
            except Exception:
                # A broken UI callback must never abort a flash.
                pass
