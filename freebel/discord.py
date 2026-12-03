"""freebel.discord — Discord Rich Presence over the local Discord IPC Unix socket.

Adapted from Wyze3306/BedrockOnLinux (bol/discord.py) for FREEBEL Launcher.
Connects directly to Discord's local IPC socket (native, Flatpak, Snap, or Vesktop)
with proper READY/ERROR handshake validation and PING/PONG keepalive.
"""

import json
import os
import select
import socket
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from .config import (
    DISCORD_APP_ID,
    DISCORD_LARGE_IMAGE,
    DISCORD_PREVIEW_APP_ID,
    DISCORD_SMALL_IMAGE,
    PRETTY,
)
from .log import file_only

_CLASSIC_MC_APP_ID = "356875570916753438"

_OP_HANDSHAKE = 0
_OP_FRAME = 1
_OP_CLOSE = 2
_OP_PING = 3
_OP_PONG = 4

_CONNECT_TIMEOUT = 2.0
_POLL_SECONDS = 1.0
_RETRY_SECONDS = 20.0

_SOCKET_NAMES = tuple(f"discord-ipc-{index}" for index in range(10))
_SOCKET_SUBDIRS = (
    "",
    "app/com.discordapp.Discord",
    "app/com.discordapp.DiscordCanary",
    "app/com.discordapp.DiscordPTB",
    "app/dev.vencord.Vesktop",
    "app/io.github.spacingbat3.webcord",
    "app/xyz.armcord.ArmCord",
    ".flatpak/com.discordapp.Discord/xdg-run",
    ".flatpak/dev.vencord.Vesktop/xdg-run",
    "snap.discord",
    "snap.discord-canary",
)

_EDITION_NAMES = {
    "release": "Minecraft Bedrock",
    "preview": "Minecraft Preview",
}


def _runtime_dirs(environ=None) -> list[str]:
    env = os.environ if environ is None else environ
    dirs = []
    for var in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP"):
        val = (env.get(var) or "").strip()
        if val and val not in dirs:
            dirs.append(val)
    try:
        uid_dir = f"/run/user/{os.getuid()}"
        if uid_dir not in dirs and os.path.isdir(uid_dir):
            dirs.append(uid_dir)
    except OSError:
        pass
    if "/tmp" not in dirs:
        dirs.append("/tmp")
    return dirs


def socket_candidates(environ=None) -> list[Path]:
    paths = []
    for base in _runtime_dirs(environ):
        for subdir in _SOCKET_SUBDIRS:
            folder = Path(base, subdir) if subdir else Path(base)
            for name in _SOCKET_NAMES:
                paths.append(folder / name)
    return paths


def discord_socket(environ=None) -> Optional[Path]:
    for path in socket_candidates(environ):
        try:
            if path.is_socket():
                return path
        except OSError:
            continue
    return None


def _read_exactly(sock: socket.socket, size: int) -> Optional[bytes]:
    chunks = b""
    while len(chunks) < size:
        block = sock.recv(size - len(chunks))
        if not block:
            return None
        chunks += block
    return chunks


def _send(sock: socket.socket, opcode: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    sock.sendall(struct.pack("<II", opcode, len(body)) + body)


def _recv(sock: socket.socket):
    header = _read_exactly(sock, 8)
    if header is None:
        return None
    opcode, length = struct.unpack("<II", header)
    body = _read_exactly(sock, length) if length else b""
    if body is None:
        return None
    try:
        payload = json.loads(body.decode("utf-8", errors="replace")) if body else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return opcode, payload


def _handshake(sock: socket.socket, app_id: str) -> bool:
    _send(sock, _OP_HANDSHAKE, {"v": 1, "client_id": str(app_id)})
    while True:
        frame = _recv(sock)
        if frame is None:
            return False
        opcode, payload = frame
        if opcode == _OP_PING:
            _send(sock, _OP_PONG, payload)
            continue
        if opcode == _OP_CLOSE:
            return False
        if opcode != _OP_FRAME:
            continue
        evt = payload.get("evt")
        if evt == "READY":
            return True
        if evt == "ERROR":
            data = payload.get("data") or {}
            msg = data.get("message") or payload
            file_only("WARN", f"Discord rejected application ID {app_id}: {msg}")
            return False


def _set_activity(sock: socket.socket, activity: Optional[dict], pid: int, nonce: str = "") -> None:
    args: dict = {"pid": int(pid)}
    if activity is not None:
        args["activity"] = activity
    _send(
        sock,
        _OP_FRAME,
        {
            "cmd": "SET_ACTIVITY",
            "nonce": nonce or str(uuid.uuid4()),
            "args": args,
        },
    )


def _await_activity_ack(sock: socket.socket, app_id: str) -> bool:
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        readable, _, _ = select.select([sock], [], [], remaining)
        if not readable:
            return True
        frame = _recv(sock)
        if frame is None:
            return False
        opcode, payload = frame
        if opcode == _OP_PING:
            _send(sock, _OP_PONG, payload)
            continue
        if opcode == _OP_CLOSE:
            return False
        if opcode == _OP_FRAME:
            if payload.get("evt") == "ERROR":
                msg = (payload.get("data") or {}).get("message") or payload
                file_only("WARN", f"Discord SET_ACTIVITY error for {app_id}: {msg}")
                return False
            if payload.get("cmd") == "SET_ACTIVITY":
                return True
    return True


def resolve_app_id(explicit_id: str = "", edition_id: str = "release") -> str:
    env_id = (os.environ.get("FREEBEL_DISCORD_APP_ID") or "").strip()
    if env_id:
        return env_id
    chosen = (explicit_id or "").strip()
    if chosen and chosen != DISCORD_APP_ID:
        return chosen
    if edition_id == "preview" and DISCORD_PREVIEW_APP_ID:
        return DISCORD_PREVIEW_APP_ID.strip()
    return (chosen or DISCORD_APP_ID or _CLASSIC_MC_APP_ID).strip()


class DiscordPresence:
    """Background Rich Presence session bound to the running game lifecycle."""

    def __init__(
        self,
        app_id: str = DISCORD_APP_ID,
        edition_id: str = "release",
        version: str = "latest",
        license_mode: str = "full",
    ):
        self.edition_id = edition_id
        self.app_id = resolve_app_id(app_id, edition_id)
        self.version = version
        self.license_mode = license_mode
        self._pid = os.getpid()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._logged_no_socket = False
        self.announced = threading.Event()

    def start(self) -> None:
        if not self.app_id or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="discord-presence", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._thread = None

    def _build_activity(self, started_at: int) -> dict:
        edition_label = _EDITION_NAMES.get(self.edition_id, "Minecraft Bedrock")
        ver = (self.version or "").strip()
        details = f"{edition_label} {ver}".strip() if ver and ver != "latest" else edition_label
        activity: dict = {
            "details": details,
            "state": f"Playing via {PRETTY}",
            "timestamps": {"start": started_at},
            "instance": False,
        }
        assets = {}
        if DISCORD_LARGE_IMAGE:
            assets["large_image"] = DISCORD_LARGE_IMAGE
            assets["large_text"] = PRETTY
        if DISCORD_SMALL_IMAGE:
            assets["small_image"] = DISCORD_SMALL_IMAGE
            assets["small_text"] = "GDKRuntime"
        if assets:
            activity["assets"] = assets
        return activity

    def _try_connect_id(self, path: Path, app_id: str, started_at: int) -> Optional[socket.socket]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(_CONNECT_TIMEOUT)
        try:
            sock.connect(str(path))
            if _handshake(sock, app_id):
                _set_activity(sock, self._build_activity(started_at), self._pid)
                if _await_activity_ack(sock, app_id):
                    self.announced.set()
                    file_only("INFO", f"Discord RPC connected: {path} (app={app_id})")
                    return sock
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        return None

    def _open(self, started_at: int) -> Optional[socket.socket]:
        candidates = [_c for _c in socket_candidates() if self._try_is_socket(_c)]
        if not candidates:
            if not self._logged_no_socket:
                self._logged_no_socket = True
                file_only("INFO", "Discord RPC: no discord-ipc socket found yet; retrying in background.")
            return None

        app_ids = [self.app_id]
        if _CLASSIC_MC_APP_ID not in app_ids and not os.environ.get("FREEBEL_DISCORD_APP_ID"):
            app_ids.append(_CLASSIC_MC_APP_ID)

        for path in candidates:
            for aid in app_ids:
                if self._stop.is_set():
                    return None
                sock = self._try_connect_id(path, aid, started_at)
                if sock is not None:
                    return sock
        return None

    @staticmethod
    def _try_is_socket(path: Path) -> bool:
        try:
            return path.is_socket()
        except OSError:
            return False

    def _serve(self, sock: socket.socket) -> bool:
        try:
            readable, _, _ = select.select([sock], [], [], _POLL_SECONDS)
            if not readable:
                return True
            frame = _recv(sock)
        except OSError:
            return False
        if frame is None:
            return False
        opcode, payload = frame
        if opcode == _OP_CLOSE:
            return False
        if opcode == _OP_PING:
            try:
                _send(sock, _OP_PONG, payload)
            except OSError:
                return False
        elif opcode == _OP_FRAME and payload.get("evt") == "ERROR":
            file_only("WARN", f"Discord Rich Presence error: {payload.get('data') or payload}")
            return False
        return True

    def _close(self, sock: socket.socket, clear: bool) -> None:
        if clear:
            try:
                _set_activity(sock, None, self._pid)
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass
        self.announced.clear()

    def _run(self) -> None:
        started_at = int(time.time())
        sock: Optional[socket.socket] = None
        try:
            while not self._stop.is_set():
                if sock is None:
                    sock = self._open(started_at)
                    if sock is None:
                        if self._stop.wait(_RETRY_SECONDS):
                            break
                    continue
                if not self._serve(sock):
                    self._close(sock, clear=False)
                    sock = None
                    self._stop.wait(5.0)
        except Exception:
            pass
        finally:
            if sock is not None:
                self._close(sock, clear=True)
