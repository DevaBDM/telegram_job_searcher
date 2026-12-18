"""Console helpers.

Windows consoles and redirected stdout often default to a legacy code page
(cp1252, cp437…), and writing "🎯" or "✓" to them raises UnicodeEncodeError.
Every user-facing line goes through here so output can never crash the run.
"""

from __future__ import annotations

import sys
import threading
from typing import Any

# Optional per-thread capture sink.  Web runs bind a sink on their own worker
# thread so that several agents (for example a cloud tailor run and a local
# note run) can stream output at the same time without overwriting a global
# ``safe_print`` hook.  Other threads keep printing to the console as before.
_THREAD_STATE = threading.local()


def current_sink() -> Any:
    return getattr(_THREAD_STATE, "sink", None)


def set_sink(sink: Any) -> Any:
    """Bind ``sink`` for the current thread and return the previous sink."""
    previous = getattr(_THREAD_STATE, "sink", None)
    _THREAD_STATE.sink = sink
    return previous


def reset_sink(previous: Any) -> None:
    """Restore the sink returned by :func:`set_sink`."""
    _THREAD_STATE.sink = previous


def configure_output() -> None:
    """Force UTF-8 on stdout/stderr, with replacement instead of exceptions."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - some streams refuse reconfiguration
            pass


def safe_print(*args, **kwargs) -> None:
    """``print`` that degrades to ASCII instead of raising on odd consoles.

    When the current thread has a capture sink bound (see :func:`set_sink`),
    the line is handed to it first.  That keeps concurrent agent runs' output
    separate without a process-wide monkey-patch.
    """
    sink = getattr(_THREAD_STATE, "sink", None)
    if sink is not None:
        try:
            sink(*args, **kwargs)
        except Exception:  # noqa: BLE001 - a broken sink must not kill the run
            pass
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        separator = kwargs.get("sep")
        separator = " " if separator is None else separator
        text = separator.join(str(arg) for arg in args)
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            sys.stdout.write(text.encode(encoding, "replace").decode(encoding, "replace") + "\n")
        except Exception:  # noqa: BLE001 - last resort, never crash the app
            pass
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
