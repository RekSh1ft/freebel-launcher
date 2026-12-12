"""freebel.wine_registry — offline transactional Wine registry updates & GDK prerequisites.

Adapted from Wyze3306/BedrockOnLinux (bol/wine_registry.py & bol/auth.py).
Applies ConsoleMode=8, GamingServices IgnoreVersionMismatch=1, TLS 1.2 Schannel/WinHTTP,
Storage Pickers WinRT classes, and HKCU\\Environment WindowsAppRuntime mute vars offline
so Minecraft Bedrock does not stall at 39% loading.
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .log import FreebelError, info, ok, warn


@dataclass(frozen=True)
class RegistryChange:
    key: str
    name: str
    kind: str
    value: Optional[object] = None


def reg_sz(key: str, name: str, value: str) -> RegistryChange:
    return RegistryChange(key, name, "string", value)


def reg_dword(key: str, name: str, value: int) -> RegistryChange:
    return RegistryChange(key, name, "dword", value)


def reg_delete(key: str, name: str) -> RegistryChange:
    return RegistryChange(key, name, "delete", None)


def _escape(text: str) -> str:
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("registry text must be a NUL-free string")
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _value_line(change: RegistryChange) -> str:
    name = _escape(change.name)
    if change.kind == "string":
        if not isinstance(change.value, str):
            raise ValueError("REG_SZ values must be strings")
        value = _escape(change.value)
        return f'"{name}"="{value}"\n'
    if change.kind == "dword":
        if isinstance(change.value, bool) or not isinstance(change.value, int):
            raise ValueError("REG_DWORD values must be integers")
        if not 0 <= change.value <= 0xFFFFFFFF:
            raise ValueError("REG_DWORD value is outside uint32")
        return f'"{name}"=dword:{change.value:08x}\n'
    if change.kind == "delete":
        return ""
    raise ValueError(f"unsupported registry value kind: {change.kind}")


_SECTION = re.compile(r"^\[([^]]+)](?:\s+\d+)?\s*$")


def _value_end(lines: Sequence[str], start: int, limit: int) -> int:
    end = start + 1
    while end < limit and lines[end - 1].rstrip("\r\n").endswith("\\"):
        end += 1
    return end


def _section_key(line: str) -> Optional[str]:
    if not line.startswith("["):
        return None
    match = _SECTION.match(line.rstrip("\r\n"))
    return match.group(1) if match else None


class _Hive:
    def __init__(self, lines: list[str]):
        self.chunks: list[list[str]] = [[]]
        self.by_key: dict[str, list[str]] = {}
        for line in lines:
            key = _section_key(line)
            if key is not None:
                chunk = [line]
                self.chunks.append(chunk)
                self.by_key.setdefault(key, chunk)
            else:
                self.chunks[-1].append(line)

    def lines(self) -> list[str]:
        return [line for chunk in self.chunks for line in chunk]

    def last_line(self) -> Optional[str]:
        for chunk in reversed(self.chunks):
            if chunk:
                return chunk[-1]
        return None

    def apply(self, change: RegistryChange) -> None:
        escaped_key = _escape(change.key)
        escaped_name = _escape(change.name)
        section = self.by_key.get(escaped_key)
        if section is None:
            if change.kind == "delete":
                return
            last = self.last_line()
            if last is not None and last.strip():
                self.chunks[-1].append("\n")
            now = int(time.time())
            filetime = int((time.time() + 11644473600) * 10_000_000)
            section = [
                f"[{escaped_key}] {now}\n",
                f"#time={filetime:x}\n",
                _value_line(change),
                "\n",
            ]
            self.chunks.append(section)
            self.by_key[escaped_key] = section
            return

        prefix = f'"{escaped_name}"='
        end = len(section)
        found = next(
            (idx for idx in range(1, end) if section[idx].startswith(prefix)),
            None,
        )
        if found is not None:
            value_end = _value_end(section, found, end)
            replacement = [] if change.kind == "delete" else [_value_line(change)]
            section[found:value_end] = replacement
            return

        if change.kind == "delete":
            return

        insert = end
        while insert > 1 and not section[insert - 1].strip():
            insert -= 1
        section.insert(insert, _value_line(change))


def _render(original: bytes, changes: Iterable[RegistryChange]) -> bytes:
    text = original.decode("utf-8", errors="surrogateescape")
    lines = text.splitlines(keepends=True)
    if not lines or not lines[0].startswith("WINE REGISTRY Version"):
        raise ValueError("not a Wine registry file")
    hive = _Hive(lines)
    for change in changes:
        hive.apply(change)
    return "".join(hive.lines()).encode("utf-8", errors="surrogateescape")


def _current_control_set(original: bytes) -> int:
    text = original.decode("utf-8", errors="surrogateescape")
    target = _escape(r"System\Select").casefold()
    in_select = False
    value = re.compile(r'^"Current"=dword:([0-9a-f]{1,8})\s*$', re.I)
    for line in text.splitlines():
        section = _section_key(line)
        if section is not None:
            in_select = section.casefold() == target
            continue
        if not in_select:
            continue
        match = value.match(line)
        if match:
            current = int(match.group(1), 16)
            if current > 0:
                return current
            break
    raise ValueError("Wine registry has no valid System\\Select\\Current")


def _resolve_control_set_changes(
    original: bytes,
    changes: Sequence[RegistryChange],
) -> tuple[RegistryChange, ...]:
    aliases = []
    needs_resolution = False
    for change in changes:
        parts = change.key.split("\\")
        is_alias = (
            len(parts) >= 2
            and parts[0].casefold() == "system"
            and parts[1].casefold() == "currentcontrolset"
        )
        aliases.append((change, parts, is_alias))
        needs_resolution = needs_resolution or is_alias
    if not needs_resolution:
        return tuple(changes)
    current = _current_control_set(original)
    resolved = []
    for change, parts, is_alias in aliases:
        if is_alias:
            parts[0] = "System"
            parts[1] = f"ControlSet{current:03d}"
            change = RegistryChange("\\".join(parts), change.name, change.kind, change.value)
        resolved.append(change)
    return tuple(resolved)


def _stage(path: Path, payload: bytes, mode: int) -> Path:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.freebel-", dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, mode)
        return staged
    except Exception:
        staged.unlink(missing_ok=True)
        raise


@contextmanager
def _locked(prefix: Path):
    lock_path = prefix / ".freebel-offline-registry.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def prefix_processes(prefix: Path) -> list[int]:
    """Return live PIDs carrying this exact WINEPREFIX environment."""
    target = b"WINEPREFIX=" + os.fsencode(str(prefix))
    found = []
    for pdir in Path("/proc").glob("[0-9]*"):
        try:
            environ = pdir.joinpath("environ").read_bytes()
            if target in environ.split(b"\0"):
                pid = int(pdir.name)
                if pid != os.getpid():
                    found.append(pid)
        except Exception:
            continue
    return sorted(set(found))


def stop_prefix_procs(prefix: Path, grace: float = 5.0) -> None:
    """Wait briefly then gracefully stop any lingering processes holding WINEPREFIX."""
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        live = prefix_processes(prefix)
        if not live:
            return
        time.sleep(0.2)
    live = prefix_processes(prefix)
    for pid in live:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if live:
        time.sleep(0.5)


def force_kill_prefix_procs(prefix: Path) -> int:
    """Immediately send SIGKILL to all processes running inside WINEPREFIX."""
    live = prefix_processes(prefix)
    killed = 0
    for pid in live:
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed


def update_prefix_registry(
    prefix: Path,
    machine: Iterable[RegistryChange] = (),
    user: Iterable[RegistryChange] = (),
) -> bool:
    """Atomically apply registry changes while the Wine prefix is idle."""
    prefix = Path(prefix)
    machine_changes = tuple(machine)
    user_changes = tuple(user)
    requested = tuple(
        item
        for item in ((prefix / "system.reg", machine_changes), (prefix / "user.reg", user_changes))
        if item[1] and item[0].is_file()
    )
    if not requested:
        return False

    with _locked(prefix):
        live = prefix_processes(prefix)
        if live:
            stop_prefix_procs(prefix, grace=4.0)
            live = prefix_processes(prefix)
            if live:
                raise FreebelError(
                    f"Cannot update Wine registry while {len(live)} prefix process(es) are still running."
                )

        originals: dict[Path, bytes] = {}
        rendered: dict[Path, bytes] = {}
        for path, changes in requested:
            original = path.read_bytes()
            originals[path] = original
            if path.name == "system.reg":
                changes = _resolve_control_set_changes(original, changes)
            rendered[path] = _render(original, changes)

        changed = [path for path, _ in requested if rendered[path] != originals[path]]
        for path, _ in requested:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        if not changed:
            return False

        staged = {path: _stage(path, rendered[path], 0o600) for path in changed}
        replaced: list[Path] = []
        try:
            for path in changed:
                os.replace(staged[path], path)
                replaced.append(path)
            dir_fd = os.open(prefix, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            for path in reversed(replaced):
                restore = _stage(path, originals[path], 0o600)
                os.replace(restore, path)
            raise
        finally:
            for path in staged.values():
                path.unlink(missing_ok=True)
        return True


def wine_apply_winegdk_prereqs(prefix: Path) -> bool:
    """Apply GDKRuntime registry prerequisites:
    - ConsoleMode=8 (XSAPI / libHttpClient GDK console path)
    - GamingServices IgnoreVersionMismatch=1 (prevents startup version refusal/hang)
    - WinHttp DefaultSecureProtocols=2560 & TLS 1.3 DisabledByDefault=1 (forces TLS 1.2)
    - FileOpenPicker / FileSavePicker WinRT DllPath
    - HKCU\\Environment WindowsAppRuntime UI mute vars (preserved past pressure-vessel)
    """
    machine = [
        reg_dword(r"Software\Microsoft\Windows NT\CurrentVersion\OEM", "ConsoleMode", 8),
        reg_sz(
            r"Software\Microsoft\WindowsRuntime\ActivatableClassId"
            r"\Microsoft.Windows.Storage.Pickers.FileOpenPicker",
            "DllPath",
            r"C:\windows\system32\windows.storage.dll",
        ),
        reg_sz(
            r"Software\Microsoft\WindowsRuntime\ActivatableClassId"
            r"\Windows.Storage.Pickers.FileSavePicker",
            "DllPath",
            r"C:\windows\system32\windows.storage.dll",
        ),
        reg_dword(r"Software\Microsoft\GamingServices", "IgnoreVersionMismatch", 1),
        reg_dword(
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings\WinHttp",
            "DefaultSecureProtocols",
            2560,
        ),
        reg_dword(
            r"Software\Microsoft\SchannelTLS\Protocols\TLS 1.3\Client",
            "DisabledByDefault",
            1,
        ),
    ]
    user = [
        reg_sz("Environment", "MICROSOFT_WINDOWSAPPRUNTIME_BOOTSTRAP_INITIALIZE_SHOWUI", "0"),
        reg_sz("Environment", "MICROSOFT_WINDOWSAPPRUNTIME_BOOTSTRAP_INITIALIZE_FAILFAST", "0"),
        reg_sz("Environment", "MICROSOFT_WINDOWSAPPRUNTIME_DEPLOYMENT_INITIALIZE_ONERRORSHOWUI", "0"),
    ]
    try:
        changed = update_prefix_registry(prefix, machine=machine, user=user)
        if changed:
            ok("Applied GDKRuntime prefix registry prerequisites (ConsoleMode=8, TLS 1.2).")
        else:
            info("GDKRuntime prefix registry prerequisites already active.")
        return changed
    except Exception as exc:
        warn(f"Could not apply offline prefix prerequisites ({exc}).")
        return False
