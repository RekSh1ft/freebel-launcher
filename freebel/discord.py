"""freebel.discord — Discord Rich Presence over local Discord IPC sockets and localhost RPC WebSocket.

Supports native Discord, Flatpak, Snap, Vesktop, Equibop, Legcord, ArmCord, WebCord,
and arRPC WebSocket bridges with automatic App ID fallback, live diagnostics, and test command.
"""

import base64
import glob
import hashlib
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
from .log import file_only, info, warn

_PRIMARY_RELEASE_APP_ID = "1402418491272986635"
_PRIMARY_PREVIEW_APP_ID = "1439435363859828908"
_CLASSIC_MC_APP_ID = "356875570916753438"

_OP_HANDSHAKE = 0
_OP_FRAME = 1
_OP_CLOSE = 2
_OP_PING = 3
_OP_PONG = 4

_CONNECT_TIMEOUT = 2.0
_HANDSHAKE_TIMEOUT = 8.0
_POLL_SECONDS = 1.0
_RETRY_SECONDS = 5.0
_REFRESH_SECONDS = 90.0

_STATUS_LOCK = threading.Lock()
_LAST_STATUS = "Idle (starts when Minecraft launches)"
_TEST_TIMER_LOCK = threading.Lock()
_ACTIVE_TEST_CONN: Optional[object] = None


def _set_last_status(text: str) -> None:
    global _LAST_STATUS
    with _STATUS_LOCK:
        _LAST_STATUS = text


def get_last_status() -> str:
    with _STATUS_LOCK:
        return _LAST_STATUS


_SOCKET_NAMES = tuple(f"discord-ipc-{index}" for index in range(10))
_SOCKET_SUBDIRS = (
    "",
    "app/com.discordapp.Discord",
    "app/com.discordapp.DiscordCanary",
    "app/com.discordapp.DiscordPTB",
    "app/dev.vencord.Vesktop",
    "app/io.github.Vencord.Vesktop",
    "app/org.equicord.equibop",
    "app/io.github.equicord.equibop",
    "app/io.github.spacingbat3.webcord",
    "app/xyz.armcord.ArmCord",
    "app/app.legcord.Legcord",
    "app/com.spikehd.Dorion",
    ".flatpak/com.discordapp.Discord/xdg-run",
    ".flatpak/com.discordapp.DiscordCanary/xdg-run",
    ".flatpak/com.discordapp.DiscordPTB/xdg-run",
    ".flatpak/dev.vencord.Vesktop/xdg-run",
    "snap.discord",
    "snap.discord-canary",
    "snap.discord-ptb",
    "snap.vesktop",
)

_EDITION_NAMES = {
    "release": "Minecraft Bedrock",
    "preview": "Minecraft Preview",
}


def _runtime_dirs(environ=None) -> list[str]:
    env = os.environ if environ is None else environ
    dirs: list[str] = []
    for var in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP", "SNAP_USER_COMMON"):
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
    paths: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = str(p)
        if key not in seen:
            seen.add(key)
            paths.append(p)

    for base in _runtime_dirs(environ):
        for subdir in _SOCKET_SUBDIRS:
            folder = Path(base, subdir) if subdir else Path(base)
            for name in _SOCKET_NAMES:
                _add(folder / name)

        for pattern in (
            f"{base}/discord-ipc-*",
            f"{base}/app/*/discord-ipc-*",
            f"{base}/.flatpak/*/xdg-run/discord-ipc-*",
            f"{base}/snap.*/discord-ipc-*",
            f"{base}/snap-private-tmp/snap.*/tmp/discord-ipc-*",
        ):
            for match in sorted(glob.glob(pattern)):
                _add(Path(match))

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


def _is_app_id_rejection(msg: str) -> bool:
    low = (msg or "").lower()
    return any(tok in low for tok in ("invalid", "client", "4000", "4004", "unauthorized", "not found"))


def _handshake(sock: socket.socket, app_id: str) -> tuple[bool, str, bool]:
    """Return (ok, error_message, app_id_rejected)."""
    _send(sock, _OP_HANDSHAKE, {"v": 1, "client_id": str(app_id)})
    while True:
        frame = _recv(sock)
        if frame is None:
            return False, "Discord closed IPC socket during handshake", False
        opcode, payload = frame
        if opcode == _OP_PING:
            _send(sock, _OP_PONG, payload)
            continue
        if opcode == _OP_CLOSE:
            msg = str(payload.get("message") or payload)
            file_only("WARN", f"Discord closed IPC handshake for {app_id}: {msg}")
            return False, msg, _is_app_id_rejection(msg)
        if opcode != _OP_FRAME:
            continue
        evt = payload.get("evt")
        if evt == "READY":
            return True, "", False
        if evt == "ERROR":
            data = payload.get("data") or {}
            msg = str(data.get("message") or payload)
            file_only("WARN", f"Discord rejected application ID {app_id}: {msg}")
            return False, msg, True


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


def _await_activity_ack(sock: socket.socket, app_id: str) -> tuple[bool, str]:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        readable, _, _ = select.select([sock], [], [], remaining)
        if not readable:
            return True, ""
        frame = _recv(sock)
        if frame is None:
            return False, "Discord closed IPC socket after SET_ACTIVITY"
        opcode, payload = frame
        if opcode == _OP_PING:
            _send(sock, _OP_PONG, payload)
            continue
        if opcode == _OP_CLOSE:
            return False, str(payload.get("message") or "IPC closed")
        if opcode == _OP_FRAME:
            if payload.get("evt") == "ERROR":
                msg = str((payload.get("data") or {}).get("message") or payload)
                file_only("WARN", f"Discord SET_ACTIVITY error for {app_id}: {msg}")
                return False, msg
            if payload.get("cmd") == "SET_ACTIVITY":
                return True, ""
    return True, ""


# ---------------------------------------------------------------------------
# Pure-stdlib RFC 6455 WebSocket client fallback (127.0.0.1:6463..6472)
# Supports Vesktop / arRPC / desktop WebSocket RPC listeners.
# ---------------------------------------------------------------------------

class _WsRpcConn:
    def __init__(self, sock: socket.socket):
        self.sock = sock

    def fileno(self) -> int:
        return self.sock.fileno()

    def send_json(self, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(raw)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
        self.sock.sendall(bytes(header) + masked)

    def send_pong(self, data: bytes = b"") -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | min(125, len(data))])
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data[:125]))
        self.sock.sendall(bytes(header) + masked)

    def recv_frame(self) -> Optional[tuple[int, bytes]]:
        hdr = _read_exactly(self.sock, 2)
        if hdr is None:
            return None
        b1, b2 = hdr[0], hdr[1]
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            ext = _read_exactly(self.sock, 2)
            if ext is None:
                return None
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = _read_exactly(self.sock, 8)
            if ext is None:
                return None
            length = struct.unpack("!Q", ext)[0]
        mask = _read_exactly(self.sock, 4) if masked else b""
        if masked and mask is None:
            return None
        body = _read_exactly(self.sock, length) if length else b""
        if body is None:
            return None
        if masked and mask:
            body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
        return opcode, body

    def recv_json(self) -> Optional[tuple[str, dict]]:
        while True:
            frame = self.recv_frame()
            if frame is None:
                return None
            opcode, body = frame
            if opcode == 0x8:
                return ("CLOSE", {})
            if opcode == 0x9:
                self.send_pong(body)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                try:
                    data = json.loads(body.decode("utf-8", errors="replace"))
                except ValueError:
                    data = {}
                return ("TEXT", data if isinstance(data, dict) else {})

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _ws_connect(port: int, app_id: str, origin: Optional[str] = "https://discord.com") -> tuple[Optional[_WsRpcConn], str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(_CONNECT_TIMEOUT)
    try:
        sock.connect(("127.0.0.1", port))
        sock.settimeout(_HANDSHAKE_TIMEOUT)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        origin_hdr = f"Origin: {origin}\r\n" if origin else ""
        req = (
            f"GET /?v=1&client_id={app_id}&encoding=json HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"{origin_hdr}\r\n"
        ).encode("ascii")
        sock.sendall(req)

        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            chunk = sock.recv(1024)
            if not chunk:
                sock.close()
                return None, "WebSocket handshake closed"
            buf += chunk

        header_text = buf.split(b"\r\n\r\n", 1)[0].decode("latin1", errors="ignore")
        first_line = header_text.splitlines()[0] if header_text else ""
        if "101" not in first_line:
            sock.close()
            return None, first_line or "WebSocket upgrade rejected"

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept.lower() not in header_text.lower():
            sock.close()
            return None, "Invalid Sec-WebSocket-Accept"

        conn = _WsRpcConn(sock)
        frame = conn.recv_json()
        if frame is None or frame[0] == "CLOSE":
            conn.close()
            return None, "WebSocket RPC closed during READY"
        payload = frame[1]
        if payload.get("evt") == "READY":
            return conn, ""
        err_msg = str((payload.get("data") or {}).get("message") or payload.get("evt") or "WebSocket not READY")
        conn.close()
        return None, err_msg
    except OSError as exc:
        try:
            sock.close()
        except OSError:
            pass
        return None, str(exc)


def resolve_app_id(explicit_id: str = "", edition_id: str = "release", custom_id: str = "") -> str:
    env_id = (os.environ.get("FREEBEL_DISCORD_APP_ID") or "").strip()
    if env_id:
        return env_id
    custom = (custom_id or "").strip()
    if custom and custom.isdigit():
        return custom
    chosen = (explicit_id or "").strip()
    if chosen and chosen not in (DISCORD_APP_ID, DISCORD_PREVIEW_APP_ID):
        return chosen
    if edition_id == "preview" and DISCORD_PREVIEW_APP_ID:
        return DISCORD_PREVIEW_APP_ID.strip()
    return (chosen or DISCORD_APP_ID or _PRIMARY_RELEASE_APP_ID).strip()


class DiscordPresence:
    """Background Rich Presence session bound to the running game lifecycle."""

    def __init__(
        self,
        app_id: str = DISCORD_APP_ID,
        edition_id: str = "release",
        version: str = "latest",
        license_mode: str = "full",
        custom_app_id: str = "",
        state_override: str = "",
    ):
        self.edition_id = edition_id
        self._custom_app_id = (custom_app_id or "").strip()
        self.app_id = resolve_app_id(app_id, edition_id, self._custom_app_id)
        self.version = version
        self.license_mode = license_mode
        self.state_override = state_override
        self._pid = os.getpid()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._logged_no_socket = False
        self._logged_err = False
        self._rejected_app_ids: set[str] = set()
        self._active_app_id: str = self.app_id
        self._include_type: bool = False
        self.announced = threading.Event()

    def start(self) -> None:
        if not self.app_id or self._thread is not None:
            return
        _set_last_status("Connecting to Discord...")
        self._thread = threading.Thread(
            target=self._run, name="discord-presence", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._thread = None
        _set_last_status("Idle (starts when Minecraft launches)")

    def _build_activity(self, started_at: int, include_type: Optional[bool] = None) -> dict:
        edition_label = _EDITION_NAMES.get(self.edition_id, "Minecraft Bedrock")
        ver = (self.version or "").strip()
        details = f"{edition_label} {ver}".strip() if ver and ver != "latest" else edition_label
        activity: dict = {
            "details": details,
            "state": self.state_override or f"Playing via {PRETTY}",
            "timestamps": {"start": started_at},
        }
        use_type = self._include_type if include_type is None else include_type
        if use_type:
            activity["type"] = 0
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

    def _candidate_app_ids(self) -> list[str]:
        if os.environ.get("FREEBEL_DISCORD_APP_ID") or (self._custom_app_id and self._custom_app_id.isdigit()):
            app_ids = [self.app_id]
        else:
            raw = [
                self.app_id,
                _PRIMARY_PREVIEW_APP_ID if self.edition_id == "preview" else _PRIMARY_RELEASE_APP_ID,
                _PRIMARY_RELEASE_APP_ID,
                _PRIMARY_PREVIEW_APP_ID,
                _CLASSIC_MC_APP_ID,
            ]
            app_ids = []
            for aid in raw:
                if aid and aid not in app_ids:
                    app_ids.append(aid)

        remaining = [aid for aid in app_ids if aid not in self._rejected_app_ids]
        if not remaining:
            self._rejected_app_ids.clear()
            return app_ids
        return remaining

    def _try_connect_id(self, path: Path, app_id: str, started_at: int) -> tuple[Optional[socket.socket], str]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(_CONNECT_TIMEOUT)
        last_err = ""
        try:
            sock.connect(str(path))
            sock.settimeout(_HANDSHAKE_TIMEOUT)
            ok_hs, hs_err, rejected = _handshake(sock, app_id)
            if ok_hs:
                self._include_type = False
                _set_activity(sock, self._build_activity(started_at, include_type=False), self._pid)
                ok_ack, ack_err = _await_activity_ack(sock, app_id)
                if not ok_ack and "type" in ack_err.lower():
                    self._include_type = True
                    _set_activity(sock, self._build_activity(started_at, include_type=True), self._pid)
                    ok_ack, ack_err = _await_activity_ack(sock, app_id)
                if ok_ack:
                    self.announced.set()
                    self._active_app_id = app_id
                    status = f"Active ({path.name} · app {app_id})"
                    _set_last_status(status)
                    info(f"Discord Rich Presence active ({path.name}, app {app_id}).")
                    return sock, ""
                last_err = ack_err
                if _is_app_id_rejection(ack_err):
                    self._rejected_app_ids.add(app_id)
            else:
                last_err = hs_err
                if rejected:
                    self._rejected_app_ids.add(app_id)
        except OSError as exc:
            last_err = str(exc)
        try:
            sock.close()
        except OSError:
            pass
        return None, last_err

    def _try_ws_connect_id(self, app_id: str, started_at: int) -> tuple[Optional[_WsRpcConn], str]:
        last_err = ""
        for port in range(6463, 6473):
            for origin in ("https://discord.com", "https://localhost", "http://localhost", None):
                if self._stop.is_set():
                    return None, last_err
                conn, ws_err = _ws_connect(port, app_id, origin=origin)
                if conn is None:
                    if ws_err and "Connection refused" not in ws_err:
                        last_err = ws_err
                    continue
                try:
                    self._include_type = False
                    conn.send_json(
                        {
                            "cmd": "SET_ACTIVITY",
                            "nonce": str(uuid.uuid4()),
                            "args": {
                                "pid": int(self._pid),
                                "activity": self._build_activity(started_at, include_type=False),
                            },
                        }
                    )
                    readable, _, _ = select.select([conn], [], [], 2.0)
                    if readable:
                        frame = conn.recv_json()
                        if frame and frame[1].get("evt") == "ERROR":
                            err_msg = str((frame[1].get("data") or {}).get("message") or frame[1])
                            if "type" in err_msg.lower():
                                self._include_type = True
                                conn.send_json(
                                    {
                                        "cmd": "SET_ACTIVITY",
                                        "nonce": str(uuid.uuid4()),
                                        "args": {
                                            "pid": int(self._pid),
                                            "activity": self._build_activity(started_at, include_type=True),
                                        },
                                    }
                                )
                                readable2, _, _ = select.select([conn], [], [], 2.0)
                                if readable2:
                                    frame2 = conn.recv_json()
                                    if frame2 and frame2[1].get("evt") == "ERROR":
                                        last_err = str((frame2[1].get("data") or {}).get("message") or frame2[1])
                                        if _is_app_id_rejection(last_err):
                                            self._rejected_app_ids.add(app_id)
                                        conn.close()
                                        continue
                            else:
                                last_err = err_msg
                                if _is_app_id_rejection(err_msg):
                                    self._rejected_app_ids.add(app_id)
                                conn.close()
                                continue
                    self.announced.set()
                    self._active_app_id = app_id
                    status = f"Active (ws://127.0.0.1:{port} · app {app_id})"
                    _set_last_status(status)
                    info(f"Discord Rich Presence active (RPC ws://127.0.0.1:{port}, app {app_id}).")
                    return conn, ""
                except OSError as exc:
                    last_err = str(exc)
                    conn.close()
        return None, last_err

    def _open_with_diag(self, started_at: int) -> tuple[Optional[object], list[Path], str]:
        app_ids = self._candidate_app_ids()
        candidates = [_c for _c in socket_candidates() if self._try_is_socket(_c)]
        last_err = ""

        for path in candidates:
            for aid in app_ids:
                if self._stop.is_set():
                    return None, candidates, last_err
                sock, err = self._try_connect_id(path, aid, started_at)
                if sock is not None:
                    return sock, candidates, ""
                if err:
                    last_err = err

        for aid in app_ids:
            if self._stop.is_set():
                return None, candidates, last_err
            ws_conn, err = self._try_ws_connect_id(aid, started_at)
            if ws_conn is not None:
                return ws_conn, candidates, ""
            if err:
                last_err = err

        if last_err:
            _set_last_status(f"Retrying ({last_err})")
            if not self._logged_err:
                self._logged_err = True
                warn(f"Discord Rich Presence notice: {last_err}")
        elif not candidates:
            _set_last_status("Waiting for Discord desktop client (no IPC socket found)")
            if not self._logged_no_socket:
                self._logged_no_socket = True
                file_only("INFO", "Discord Rich Presence: no running Discord client socket found yet; retrying.")
        return None, candidates, last_err

    def _open(self, started_at: int) -> Optional[object]:
        conn, _cands, _err = self._open_with_diag(started_at)
        return conn

    @staticmethod
    def _try_is_socket(path: Path) -> bool:
        try:
            return path.is_socket()
        except OSError:
            return False

    def _serve(self, conn: object, started_at: int, last_refresh: list[float]) -> bool:
        try:
            readable, _, _ = select.select([conn], [], [], _POLL_SECONDS)
            if not readable:
                now = time.monotonic()
                if now - last_refresh[0] >= _REFRESH_SECONDS:
                    last_refresh[0] = now
                    if isinstance(conn, _WsRpcConn):
                        conn.send_json(
                            {
                                "cmd": "SET_ACTIVITY",
                                "nonce": str(uuid.uuid4()),
                                "args": {"pid": int(self._pid), "activity": self._build_activity(started_at)},
                            }
                        )
                    else:
                        _set_activity(conn, self._build_activity(started_at), self._pid)  # type: ignore[arg-type]
                return True

            if isinstance(conn, _WsRpcConn):
                frame = conn.recv_json()
                if frame is None or frame[0] == "CLOSE":
                    return False
                payload = frame[1]
                if payload.get("evt") == "ERROR":
                    msg = str((payload.get("data") or {}).get("message") or payload)
                    warn(f"Discord Rich Presence error: {msg}")
                    _set_last_status(f"Error: {msg}")
                    if _is_app_id_rejection(msg):
                        self._rejected_app_ids.add(self._active_app_id)
                    return False
                return True

            frame_ipc = _recv(conn)  # type: ignore[arg-type]
        except OSError:
            return False

        if frame_ipc is None:
            return False
        opcode, payload = frame_ipc
        if opcode == _OP_CLOSE:
            return False
        if opcode == _OP_PING:
            try:
                _send(conn, _OP_PONG, payload)  # type: ignore[arg-type]
            except OSError:
                return False
        elif opcode == _OP_FRAME and payload.get("evt") == "ERROR":
            msg = str((payload.get("data") or {}).get("message") or payload)
            warn(f"Discord Rich Presence error: {msg}")
            _set_last_status(f"Error: {msg}")
            if _is_app_id_rejection(msg):
                self._rejected_app_ids.add(self._active_app_id)
            return False
        return True

    def _close(self, conn: object, clear: bool) -> None:
        if clear:
            try:
                if isinstance(conn, _WsRpcConn):
                    conn.send_json({"cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()), "args": {"pid": int(self._pid)}})
                else:
                    _set_activity(conn, None, self._pid)  # type: ignore[arg-type]
            except OSError:
                pass
        try:
            conn.close()  # type: ignore[attr-defined]
        except OSError:
            pass
        self.announced.clear()

    def _run(self) -> None:
        started_at = int(time.time())
        conn: Optional[object] = None
        last_refresh = [time.monotonic()]
        try:
            while not self._stop.is_set():
                if conn is None:
                    conn = self._open(started_at)
                    last_refresh[0] = time.monotonic()
                    if conn is None:
                        if self._stop.wait(_RETRY_SECONDS):
                            break
                    continue
                if not self._serve(conn, started_at, last_refresh):
                    self._close(conn, clear=False)
                    conn = None
                    if self._stop.wait(2.0):
                        break
        except Exception:
            pass
        finally:
            if conn is not None:
                self._close(conn, clear=True)


def test_connection(
    edition_id: str = "release",
    custom_app_id: str = "",
    version: str = "latest",
) -> dict[str, object]:
    """Synchronously test Discord Rich Presence right now and return live diagnostics."""
    global _ACTIVE_TEST_CONN

    with _TEST_TIMER_LOCK:
        if _ACTIVE_TEST_CONN is not None:
            try:
                _ACTIVE_TEST_CONN.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            _ACTIVE_TEST_CONN = None

    dp = DiscordPresence(
        app_id=(custom_app_id or "").strip() or DISCORD_APP_ID,
        edition_id=edition_id,
        version=version,
        custom_app_id=custom_app_id,
        state_override=f"Testing via {PRETTY}",
    )
    conn, candidates, last_err = dp._open_with_diag(int(time.time()))
    sock_strs = [str(p) for p in candidates]

    if conn is not None:
        status = get_last_status()
        with _TEST_TIMER_LOCK:
            _ACTIVE_TEST_CONN = conn

        def _cleanup_test(c: object) -> None:
            time.sleep(10.0)
            with _TEST_TIMER_LOCK:
                global _ACTIVE_TEST_CONN
                if _ACTIVE_TEST_CONN is c:
                    _ACTIVE_TEST_CONN = None
            dp._close(c, clear=True)

        threading.Thread(target=_cleanup_test, args=(conn,), daemon=True).start()
        return {
            "ok": True,
            "status": status,
            "appId": dp._active_app_id,
            "sockets": sock_strs,
            "message": f"Connected! {status} (visible on Discord for 10s; also verify User Settings -> Activity Privacy is enabled).",
        }

    if last_err:
        hint = (
            f"Discord rejected the RPC request ({last_err}). "
            "Try entering your own Discord Developer Portal App ID below, or verify Discord Activity Privacy is enabled."
        )
    elif not sock_strs:
        dirs = ", ".join(_runtime_dirs()[:3])
        hint = (
            f"No Discord IPC socket found in {dirs}. "
            "Make sure the Discord desktop app (not browser) is running. "
            "If using Snap Discord, switch to native/Flatpak Discord or enable desktop RPC permissions."
        )
    else:
        hint = "Found Discord socket, but handshake did not complete."

    _set_last_status(last_err or "Waiting for Discord desktop client (no IPC socket found)")
    return {
        "ok": False,
        "status": get_last_status(),
        "appId": dp.app_id,
        "sockets": sock_strs,
        "message": hint,
    }
