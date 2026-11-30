"""Stop Windows from suspending the machine while the agent runs.

A site that generates continuously is useless if the PC goes to sleep after
twenty idle minutes and the render chain stops mid-job. ``SetThreadExecutionState``
with ``ES_SYSTEM_REQUIRED`` keeps the system awake for as long as the calling
thread lives; the display may still turn off, which does not interrupt Playwright.

No-op outside Windows, and disabled with ``KEEP_AWAKE=0``.
"""

from __future__ import annotations

import sys

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    """Keep the OS awake from ``start()`` until ``stop()`` (per calling thread)."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.platform == "win32"
        self.active = False
        self.error: str | None = None

    def start(self) -> bool:
        if not self.enabled or self.active:
            return self.active
        try:
            import ctypes

            result = ctypes.windll.kernel32.SetThreadExecutionState(  # type: ignore[attr-defined]
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
            self.active = bool(result)
            if not self.active:
                self.error = "SetThreadExecutionState returned 0"
        except Exception as exc:  # noqa: BLE001 - never break the agent over this
            self.active = False
            self.error = f"{type(exc).__name__}: {exc}"
        return self.active

    def stop(self) -> None:
        if not self.active:
            return
        try:
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.active = False
