"""freebel.util — settings persistence, downloads, and SHA-256 verification."""
import hashlib
import json
import os
import posixpath
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional

from .config import (
    CACHE,
    CBL_DIR,
    COMPAT,
    CONTENT,
    DATA,
    GAMES,
    LOGS,
    MSA_DIR,
    PFX,
    PROTON_DIR,
    SETTINGS,
    UMU_DIR,
)

DEFAULT_SETTINGS = {
    "edition": "release",
    "auto_update_game": True,
    "auto_update_launcher": True,
    "allow_trial_fallback": True,
    "cbl_auto_update": True,
    "cbl_run_after_download": True,
    "discord_rpc_enabled": True,
    "discord_app_id": "",
    "gpu": "auto",
    "renderer": "auto",
    "fast_graphics": True,
    "mangohud_enabled": False,
    "proton_source": "winegdk",
}


def mkdirs() -> None:
    for folder in (
        DATA, PROTON_DIR, UMU_DIR, COMPAT, PFX,
        GAMES, CONTENT, CBL_DIR, CACHE, LOGS, MSA_DIR,
    ):
        folder.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    try:
        raw = json.loads(SETTINGS.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            settings.update(raw)
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings: dict[str, Any]) -> None:
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".settings-", dir=SETTINGS.parent)
    tmp = Path(tmp_path)
    try:
        with open(fd, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2, sort_keys=True)
            handle.write("\n")
        tmp.replace(SETTINGS)
    finally:
        tmp.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def download(
    url: str,
    dest: Path,
    label: str = "file",
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: float = 30.0,
) -> Path:
    from .log import emit_progress, info

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "FREEBEL-Launcher/1.0 (+https://github.com/Wyze3306/BedrockOnLinux)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            received = 0
            last_log_pct = -10
            last_emit_pct = -1.0
            emit_progress(0.0, f"Downloading {label}...", 0, total, True)
            with tmp.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
                    if total > 0:
                        pct = (received * 100.0) / total
                        if pct >= last_emit_pct + 0.5 or pct >= 100.0:
                            last_emit_pct = pct
                            emit_progress(pct, f"Downloading {label}", received, total, True)
                        int_pct = int(pct)
                        if int_pct >= last_log_pct + 10 or int_pct == 100:
                            last_log_pct = int_pct
                            info(f"Downloading {label}: {int_pct}% ({received // (1024 * 1024)}/{max(1, total // (1024 * 1024))} MB)")
                    else:
                        emit_progress(0.0, f"Downloading {label}", received, 0, True)
        tmp.replace(dest)
        emit_progress(100.0, f"Downloaded {label}", total or received, total or received, True)
        return dest
    finally:
        tmp.unlink(missing_ok=True)


def fetch_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "FREEBEL-Launcher/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_form(url: str, data: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        method="POST",
        headers={
            "User-Agent": "FREEBEL-Launcher/1.0",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            return {"error": f"http_{exc.code}"}


def gh_releases(repo: str, fetch_all: bool = False) -> list[dict[str, Any]]:
    if not fetch_all:
        return fetch_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    out: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        batch = fetch_json(
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        )
        if not isinstance(batch, list) or not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return out


def asset_url(release: dict[str, Any], matcher: Callable[[str], bool]):
    for asset in release.get("assets", []):
        name = asset.get("name", "")
        if matcher(name):
            return asset.get("browser_download_url"), name, asset.get("size", 0)
    return None, None, 0


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _normalise_tar_member(member: tarfile.TarInfo) -> Optional[str]:
    raw_name = member.name
    raw_path = PurePosixPath(raw_name)
    if not raw_name or raw_path.is_absolute() or ".." in raw_path.parts:
        raise ValueError(f"Unsafe path in TAR archive: {raw_name}")
    name = posixpath.normpath(raw_name)
    if name in ("", "."):
        if member.isdir():
            return None
        raise ValueError(f"Unsafe path in TAR archive: {raw_name}")
    return name


def _normalise_tar_link(name: str, target: str, *, symlink: bool) -> str:
    if not target or PurePosixPath(target).is_absolute():
        raise ValueError(f"Unsafe link in TAR archive: {name} -> {target}")
    base = posixpath.dirname(name) if symlink else ""
    resolved = posixpath.normpath(posixpath.join(base, target))
    if resolved in ("", ".", "..") or resolved.startswith("../"):
        raise ValueError(f"Unsafe link in TAR archive: {name} -> {target}")
    return resolved


def safe_extract_tar(archive: tarfile.TarFile, destination: Path) -> None:
    """Safely extract a TarFile into an empty directory (handles ./ dirs, links, hardlinks)."""
    destination = Path(destination)
    members = archive.getmembers()
    entries: dict[str, tuple[tarfile.TarInfo, str, Optional[str]]] = {}
    directories: list[tuple[str, int]] = []

    for member in members:
        name = _normalise_tar_member(member)
        if name is None:
            continue
        if name in entries:
            raise ValueError(f"Duplicate path in TAR archive: {member.name}")
        target = None
        if member.isdir():
            kind = "directory"
            directories.append((name, member.mode))
        elif member.isfile():
            kind = "file"
        elif member.issym():
            kind = "symlink"
            target = _normalise_tar_link(name, member.linkname, symlink=True)
        elif member.islnk():
            kind = "hardlink"
            target = _normalise_tar_link(name, member.linkname, symlink=False)
        else:
            raise ValueError(f"Unsupported entry in TAR archive: {member.name}")
        entries[name] = (member, kind, target)

    for name in entries:
        parts = PurePosixPath(name).parts
        for end in range(1, len(parts)):
            parent = PurePosixPath(*parts[:end]).as_posix()
            parent_entry = entries.get(parent)
            if parent_entry and parent_entry[1] != "directory":
                raise ValueError(f"Archive member nested below non-directory {parent}: {name}")

    hardlink_targets: dict[str, str] = {}

    def regular_target(name: str, trail: tuple[str, ...] = ()) -> str:
        if name in trail:
            raise ValueError(f"Hard-link cycle in TAR archive: {name}")
        entry = entries.get(name)
        if entry is None:
            raise ValueError(f"Hard-link target missing from TAR archive: {name}")
        _m, kind, tgt = entry
        if kind == "file":
            return name
        if kind != "hardlink" or tgt is None:
            raise ValueError(f"Hard-link target is not a regular file: {name}")
        return regular_target(tgt, trail + (name,))

    for name, (_m, kind, tgt) in entries.items():
        if kind == "hardlink":
            assert tgt is not None
            hardlink_targets[name] = regular_target(tgt, (name,))

    if destination.is_symlink():
        raise ValueError("TAR extraction destination must not be a symlink")

    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, (_m, kind, _t) in entries.items():
        if kind == "directory":
            (destination / name).mkdir(parents=True, exist_ok=True, mode=0o700)

    for name, (member, kind, _t) in entries.items():
        if kind != "file":
            continue
        output = destination / name
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if output.exists() or output.is_symlink():
            raise ValueError(f"Conflicting path in TAR archive: {name}")
        source = archive.extractfile(member)
        if source is None:
            raise tarfile.ExtractError(f"Could not read TAR member: {name}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(output, flags, 0o600)
        try:
            with source, os.fdopen(fd, "wb") as stream:
                fd = -1
                shutil.copyfileobj(source, stream)
        finally:
            if fd >= 0:
                os.close(fd)
        output.chmod((member.mode & 0o777) | 0o600)

    for name, target in hardlink_targets.items():
        output = destination / name
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.link(destination / target, output, follow_symlinks=False)

    for name, (member, kind, _t) in entries.items():
        if kind != "symlink":
            continue
        output = destination / name
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        output.symlink_to(member.linkname)

    for name, mode in sorted(
        directories, key=lambda item: len(PurePosixPath(item[0]).parts), reverse=True
    ):
        (destination / name).chmod((mode & 0o777) | 0o700)
