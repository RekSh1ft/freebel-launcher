"""freebel.xodus — Xodus downloader & Wine_DLL_FILE_MAP wrapper for WineGDK.

Based on Wyze3306/BedrockOnLinux (bol/xodus.py).
Uses the real xodus-cli positional syntax:
  xodus-cli login
  xodus-cli streaming <url_or_product> <dest>
  xodus-cli run <game_dir> <wrapper>
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from .config import (
    CACHE,
    GDK_LINKS_URL,
    MC_PRODUCTS,
    WINEGDK_PREBUILT_REPO,
    XODUS_ARCHIVE_SHA256,
    XODUS_BIN,
    XODUS_DIR,
    XODUS_HOME,
    XODUS_KEYRING,
    XODUS_REV,
)
from .log import FreebelError, info, ok, warn
from .util import download, fetch_json, sha256_file

PACKAGE_CACHE = ".xodus-streaming.msixvc"

_NOT_OWNED = re.compile(
    r"package was not found|is it owned by the user|not entitled to this content",
    re.I,
)
_TRIAL_LICENSE = re.compile(r"unknown variant `Trial`|Trial", re.I)

_WRAPPER_SCRIPT = """#!{interpreter}
import glob, json, os, re, shutil, struct, sys, tempfile, time

ARGV = json.loads({argv!r})
EXE_NAME = {exe_name!r}
STAGE_DIR = {stage_dir!r}
RESTORE_ENV = json.loads({restore_env!r})

def raise_stack_reserve(path, min_reserve=16 * 1024 * 1024):
    try:
        with open(path, "r+b") as f:
            if f.read(2) != b"MZ":
                return
            f.seek(0x3C)
            pe_off = struct.unpack("<I", f.read(4))[0]
            f.seek(pe_off)
            if f.read(4) != b"PE\\x00\\x00":
                return
            opt_off = pe_off + 24
            f.seek(opt_off)
            magic = struct.unpack("<H", f.read(2))[0]
            if magic != 0x20B:
                return
            stack_off = opt_off + 72
            f.seek(stack_off)
            cur = struct.unpack("<Q", f.read(8))[0]
            if cur < min_reserve:
                f.seek(stack_off)
                f.write(struct.pack("<Q", min_reserve))
    except Exception:
        pass

entries = []
for entry in (os.environ.get("WINE_DLL_FILE_MAP") or "").split("|"):
    fd_text, _, mapped = entry.partition(":")
    if fd_text.isdigit() and mapped:
        entries.append((int(fd_text), mapped))

target = next(
    (e for e in entries if re.split(r"[/\\\\]", e[1])[-1].lower() == EXE_NAME.lower()),
    None,
)
nt_name = target[1] if target else (sys.argv[1] if len(sys.argv) > 1 else None)
if not nt_name:
    sys.exit("No NT executable name passed by xodus-cli run")

os.makedirs(STAGE_DIR, mode=0o700, exist_ok=True)
cutoff = time.time() - 60
for old in glob.glob(os.path.join(STAGE_DIR, "freebel-*")):
    try:
        if os.path.getmtime(old) < cutoff:
            os.unlink(old)
    except OSError:
        pass

print(f"Preparing {{len(entries)}} game file(s) in {{STAGE_DIR}}...", flush=True)
staged = {{}}
try:
    for idx, (fd_num, mapped) in enumerate(entries, 1):
        handle, path = tempfile.mkstemp(prefix="freebel-", dir=STAGE_DIR)
        os.fchmod(handle, 0o600)
        os.lseek(fd_num, 0, os.SEEK_SET)
        with os.fdopen(fd_num, "rb", closefd=False) as src, os.fdopen(handle, "wb") as dst:
            shutil.copyfileobj(src, dst, length=1 << 22)
        staged[mapped] = path
        if len(entries) >= 4 and (idx == len(entries) or idx % max(1, len(entries) // 4) == 0):
            print(f"Prepared {{idx}}/{{len(entries)}} game files...", flush=True)
except OSError as exc:
    for path in staged.values():
        try:
            os.unlink(path)
        except OSError:
            pass
    sys.exit(f"Could not stage decrypted game in {{STAGE_DIR}}: {{exc}}")

if nt_name in staged:
    raise_stack_reserve(staged[nt_name])

if staged:
    os.environ["WINE_DLL_FILE_MAP"] = "|".join(f"{{p}}:{{m}}" for m, p in staged.items())

for key, val in RESTORE_ENV.items():
    if val is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = val
os.environ.pop("PYTHONHOME", None)

print("Starting GDKRuntime...", flush=True)
os.execvp(ARGV[0], ARGV + [nt_name])
"""


class XodusError(FreebelError):
    """Error raised during Xodus CLI execution."""


def edition(edition_id: str) -> Optional[dict]:
    return next((e for e in MC_PRODUCTS if e["id"] == edition_id), None)


def list_editions() -> list[dict]:
    return [dict(e) for e in MC_PRODUCTS]


def version_key(version: str) -> tuple[int, ...]:
    out = []
    for piece in str(version).split("."):
        m = re.match(r"\d+", piece)
        out.append(int(m.group()) if m else 0)
    return tuple(out)


def _indexed_url(edition_entry: dict, url: str) -> Optional[str]:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    host = parsed.hostname or ""
    if not (host == "xboxlive.com" or host.endswith(".xboxlive.com")):
        return None
    if not parsed.path.lower().endswith(".msixvc"):
        return None
    if edition_entry["content_id"].lower() not in parsed.path.lower():
        return None
    return url


def version_catalogue(edition_id: str) -> list[dict]:
    entry = edition(edition_id)
    if entry is None:
        return []
    payload = fetch_json(GDK_LINKS_URL, timeout=8.0)
    channel = (payload or {}).get(entry["channel"], {})
    out = []
    for ver, urls in channel.items():
        if not isinstance(urls, list):
            continue
        usable = [u for u in (_indexed_url(entry, str(c)) for c in urls) if u]
        if usable:
            out.append({"version": str(ver), "urls": usable})
    out.sort(key=lambda item: version_key(item["version"]), reverse=True)
    return out


def ensure_cli() -> Path:
    marker = XODUS_DIR / ".rev"
    if XODUS_BIN.is_file() and os.access(XODUS_BIN, os.X_OK) and marker.exists():
        if marker.read_text(encoding="utf-8").strip() == XODUS_REV:
            return XODUS_BIN

    asset_name = f"xodus-cli-{XODUS_REV}.tar.gz"
    tar_path = CACHE / asset_name
    if not tar_path.is_file():
        url = (
            f"https://github.com/{WINEGDK_PREBUILT_REPO}/releases/download/"
            f"xodus-{XODUS_REV}/{asset_name}"
        )
        info(f"Downloading xodus-cli ({XODUS_REV}) from {url}...")
        download(url, tar_path, "xodus-cli", timeout=90.0)

    actual = sha256_file(tar_path)
    if actual != XODUS_ARCHIVE_SHA256.lower():
        tar_path.unlink(missing_ok=True)
        raise XodusError(f"xodus-cli SHA-256 mismatch: {actual}")

    XODUS_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".xodus-", dir=XODUS_DIR.parent))
    try:
        with tarfile.open(tar_path) as archive:
            archive.extractall(staging)
        binary = staging / "xodus-cli"
        binary.chmod(0o755)
        for item in staging.iterdir():
            if item.is_file():
                shutil.copy2(item, XODUS_DIR / item.name)
        marker.write_text(XODUS_REV + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    ok(f"Xodus downloader ready ({XODUS_REV})")
    return XODUS_BIN


def xodus_env() -> dict[str, str]:
    env = os.environ.copy()
    XODUS_HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    env["HOME"] = str(XODUS_HOME)
    env["XDG_DATA_HOME"] = str(XODUS_HOME / ".local" / "share")
    env["XDG_CACHE_HOME"] = str(XODUS_HOME / ".cache")
    env["XDG_STATE_HOME"] = str(XODUS_HOME / ".local" / "state")
    return env


def distro_webkit_command() -> str:
    """Return recommended install command for libwebkit2gtk-4.1 based on host distro."""
    try:
        txt = Path("/etc/os-release").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        txt = ""
    if any(k in txt for k in ("arch", "manjaro", "endeavouros", "steamos")):
        return "sudo pacman -S --needed webkit2gtk-4.1"
    if any(k in txt for k in ("fedora", "nobara", "rhel", "centos")):
        return "sudo dnf install -y webkit2gtk4.1"
    if any(k in txt for k in ("suse", "opensuse")):
        return "sudo zypper install -y libwebkit2gtk-4_1-0"
    if "alpine" in txt:
        return "sudo apk add webkit2gtk-4.1"
    return "sudo apt install -y libwebkit2gtk-4.1-0"


def check_cli_error(binary: Path) -> Optional[str]:
    """Test whether xodus-cli can execute without missing shared libraries."""
    try:
        res = subprocess.run(
            [str(binary), "--help"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=2.0,
            env=xodus_env(),
        )
        if res.returncode == 0:
            return None
        err = (res.stderr or "").strip()
    except Exception as exc:
        err = str(exc)

    if "libwebkit2gtk-4.1" in err or "cannot open shared object file" in err:
        return err
    return None


def signed_in() -> bool:
    try:
        blob = XODUS_KEYRING.read_bytes()
        return b'"user-tokens"' in blob and b'"user-DA"' in blob
    except OSError:
        return False


def login(on_line: Optional[Callable[[str], None]] = None) -> bool:
    binary = ensure_cli()
    cli_err = check_cli_error(binary)
    if cli_err:
        cmd = distro_webkit_command()
        msg = (
            f"Missing required library 'libwebkit2gtk-4.1.so.0' required by Microsoft Store downloader (xodus-cli).\n"
            f"Please run this terminal command to install it:\n\n"
            f"    {cmd}\n\n"
            f"Once installed, try launching again."
        )
        warn(msg)
        raise XodusError(msg)

    info("Waiting for Microsoft Store sign-in (check browser/terminal prompt)...")
    code, output = _run_xodus_streaming([str(binary), "login"], on_line=on_line or info)
    if code != 0:
        if "libwebkit2gtk-4.1" in output or "cannot open shared object file" in output:
            cmd = distro_webkit_command()
            msg = (
                f"Missing required library 'libwebkit2gtk-4.1.so.0' required by xodus-cli.\n"
                f"Please install it with: {cmd}"
            )
            warn(msg)
            raise XodusError(msg)
    return code == 0 and signed_in()


def game_root(dest: Path) -> Optional[Path]:
    if not dest.exists():
        return None
    for exe in dest.rglob("Minecraft.Windows.exe"):
        if any((exe.parent / m).exists() for m in ("appxmanifest.xml", "AppxManifest.xml")):
            return exe.parent
    return None


_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_BYTES_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*([KMG]?i?B)\s*/\s*(\d+(?:\.\d+)?)\s*([KMG]?i?B)",
    re.I,
)


def _to_bytes(val: float, unit: str) -> int:
    u = unit.lower().rstrip("b")
    mult = {"": 1, "k": 1024, "ki": 1024, "m": 1024**2, "mi": 1024**2, "g": 1024**3, "gi": 1024**3}
    return int(val * mult.get(u, 1))


def _run_xodus_streaming(cmd: list[str], on_line: Optional[Callable[[str], None]] = None) -> tuple[int, str]:
    from .log import emit_progress

    proc = subprocess.Popen(
        cmd,
        env=xodus_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buf = b""
    is_streaming = "streaming" in cmd
    if is_streaming:
        emit_progress(0.0, "Downloading Minecraft...", 0, 0, True)

    def handle_segment(seg: str) -> None:
        clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", seg).strip()
        if not clean:
            return
        m_pct = _PCT_RE.search(clean)
        m_bytes = _BYTES_RE.search(clean)
        if m_pct or m_bytes:
            pct = float(m_pct.group(1)) if m_pct else 0.0
            rec = _to_bytes(float(m_bytes.group(1)), m_bytes.group(2)) if m_bytes else 0
            tot = _to_bytes(float(m_bytes.group(3)), m_bytes.group(4)) if m_bytes else 0
            if not m_pct and tot > 0:
                pct = (rec * 100.0) / tot
            emit_progress(pct, "Downloading Minecraft", rec, tot, True)
            return
        lines.append(clean)
        if on_line:
            if "CloudExperienceHost" in clean:
                on_line("Waiting for Microsoft sign-in (enter your credentials in the opened window)...")
            else:
                on_line(clean)

    while True:
        chunk = os.read(fd, 512)
        if not chunk:
            break
        buf += chunk
        while b"\r" in buf or b"\n" in buf:
            idx_r = buf.find(b"\r")
            idx_n = buf.find(b"\n")
            if idx_r == -1 or (idx_n != -1 and idx_n < idx_r):
                part, buf = buf[:idx_n], buf[idx_n + 1 :]
            else:
                part, buf = buf[:idx_r], buf[idx_r + 1 :]
            handle_segment(part.decode("utf-8", errors="replace"))

    if buf:
        handle_segment(buf.decode("utf-8", errors="replace"))

    code = proc.wait()
    if is_streaming and code == 0:
        emit_progress(100.0, "Minecraft download complete", 0, 0, True)
    return code, "\n".join(lines)


def exe_is_encrypted(exe: Path) -> bool:
    """Return True when the MSIXVC executable on disk is encrypted (not starting with 'MZ')."""
    try:
        with exe.open("rb") as handle:
            return handle.read(2) != b"MZ"
    except OSError:
        return False


def staging_dir() -> Path:
    """Return the RAM-backed directory reachable inside umu-run / pressure-vessel."""
    if os.environ.get("FLATPAK_ID") or Path("/.flatpak-info").is_file():
        runtime = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
        if runtime:
            return Path(runtime) / "freebel-launcher"
    return Path("/dev/shm")


def wrap_encrypted_launch(
    argv: list[str],
    game_dir: Path,
    work_dir: Path,
    restore_env: Optional[dict[str, Optional[str]]] = None,
    interpreter: Optional[str] = None,
) -> list[str]:
    """Wrap umu-run/GDKRuntime inside `xodus-cli run <game_dir> <wrapper>`."""
    import sys

    binary = ensure_cli()
    work_dir.mkdir(parents=True, exist_ok=True)
    wrapper = work_dir / "xodus-launch-wrapper.py"
    stage_dir = staging_dir()
    stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    chosen = interpreter or sys.executable
    interp = (
        chosen
        if chosen and len(chosen) < 120 and " " not in chosen and os.access(chosen, os.X_OK)
        else "/usr/bin/env python3"
    )
    wrapper.write_text(
        _WRAPPER_SCRIPT.format(
            interpreter=interp,
            argv=json.dumps(argv[:-1]),
            exe_name=Path(argv[-1]).name,
            stage_dir=str(stage_dir),
            restore_env=json.dumps(restore_env or {}),
        ),
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return [str(binary), "run", str(game_dir), str(wrapper)]


def install(
    edition_entry: dict,
    version: Optional[str],
    dest: Path,
    urls: Optional[list[str]] = None,
    allow_trial: bool = True,
    on_line: Optional[Callable[[str], None]] = None,
) -> dict:
    """Download and decrypt Minecraft Bedrock (full or Trial) via `xodus-cli streaming <source> <dest>`."""
    if not signed_in():
        info("Microsoft Store session not found; opening sign-in window...")
        if not login(on_line=on_line):
            raise XodusError(
                "Microsoft Store sign-in did not complete. Note: either own Minecraft Bedrock "
                "or claim the Free Trial in Microsoft Store on this Microsoft account."
            )

    binary = ensure_cli()
    dest.mkdir(parents=True, exist_ok=True)
    product_id = edition_entry["product"]
    plan = list(urls or []) + [product_id]

    last_output = ""
    for source in plan:
        cmd = [str(binary), "streaming", source, str(dest)]
        code, output = _run_xodus_streaming(cmd, on_line)
        last_output = output
        root = game_root(dest)
        if code == 0 and root is not None:
            mode = "trial" if _TRIAL_LICENSE.search(output) else "full"
            return {"root": root, "license_mode": mode, "url": source}
        if _NOT_OWNED.search(output):
            if allow_trial:
                warn(
                    "Full license not owned; ensure you claimed the Free Trial on this Microsoft account in Microsoft Store."
                )
            break

    raise XodusError(
        "Minecraft download did not complete. Note: Microsoft's licensing server requires the signed-in "
        "Microsoft account to either own Minecraft Bedrock or have the Free Trial claimed on Microsoft Store.\n"
        + last_output[-400:]
    )
