"""freebel.log — structured console, file, and UI-stream logging & progress."""
import sys
import threading
import time
from typing import Callable, Optional
from .config import LOGS


class FreebelError(RuntimeError):
    """Recoverable launcher error surfaced cleanly to CLI and GUI."""


_LISTENER_LOCK = threading.Lock()
_LISTENER: Optional[Callable[[str], None]] = None
_PROGRESS_LISTENER: Optional[Callable[[dict], None]] = None


def set_log_listener(listener: Optional[Callable[[str], None]]) -> None:
    global _LISTENER
    with _LISTENER_LOCK:
        _LISTENER = listener


def set_progress_listener(listener: Optional[Callable[[dict], None]]) -> None:
    global _PROGRESS_LISTENER
    with _LISTENER_LOCK:
        _PROGRESS_LISTENER = listener


def emit_progress(
    percent: float,
    label: str = "",
    received: int = 0,
    total: int = 0,
    active: bool = True,
) -> None:
    with _LISTENER_LOCK:
        cb = _PROGRESS_LISTENER
    if cb is not None:
        try:
            cb({
                "active": active,
                "percent": max(0.0, min(100.0, float(percent))),
                "label": label,
                "receivedBytes": int(received),
                "totalBytes": int(total),
            })
        except Exception:
            pass


def _write_log(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, file=sys.stderr if level in ("WARN", "ERR") else sys.stdout)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with (LOGS / "freebel.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    with _LISTENER_LOCK:
        cb = _LISTENER
    if cb is not None:
        try:
            cb(msg)
        except Exception:
            pass


def file_only(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, file=sys.stderr if level in ("WARN", "ERR") else sys.stdout)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with (LOGS / "freebel.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def info(msg: str) -> None:
    _write_log("INFO", msg)


def ok(msg: str) -> None:
    _write_log("OK", msg)


def warn(msg: str) -> None:
    _write_log("WARN", msg)


def die(msg: str) -> None:
    _write_log("ERR", msg)
    raise FreebelError(msg)
