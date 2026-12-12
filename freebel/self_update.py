"""freebel.self_update — automatic update checker and in-place updater for FREEBEL Launcher."""

import datetime as _dt
import ipaddress
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from .config import CBL_DIR, CBL_SCRIPT, CBL_VERSION_FILE, DATA, LAUNCHER_UPDATE_URL, VERSION
from .log import FreebelError, info, ok, warn
from .util import download, load_settings, safe_extract_tar, sha256_file

_LOCK = threading.Lock()
_STATUS: dict[str, Any] = {
    "checking": False,
    "state": "idle",  # idle | checking | up_to_date | available | downloading | ready_restart | error
    "currentVersion": VERSION,
    "currentHash": "",
    "latestVersion": "",
    "latestHash": "",
    "downloadUrl": "",
    "expectedSha256": "",
    "changelog": "",
    "updateAvailable": False,
    "restartRequired": False,
    "lastCheckedAt": "",
    "sourceUrl": "",
    "message": "",
    "error": "",
}


def _app_root() -> Path:
    return Path(__file__).resolve().parent.parent


def local_bundle_meta() -> dict[str, str]:
    meta_file = _app_root() / ".bundle-meta.json"
    ver = VERSION
    bundle_hash = ""
    try:
        if meta_file.is_file():
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                ver = str(raw.get("version") or VERSION).strip() or VERSION
                bundle_hash = str(raw.get("bundleHash") or "").strip()
    except (OSError, ValueError, TypeError):
        pass
    return {"version": ver, "bundleHash": bundle_hash}


def _ver_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for seg in (version or "0").lstrip("vV").strip().split("."):
        m = re.match(r"\d+", seg)
        parts.append(int(m.group()) if m else 0)
    return tuple(parts) or (0,)


def _iso_now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _validate_remote_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise FreebelError("No launcher update source URL is configured.")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise FreebelError("Update URL must start with http:// or https://.")

    host = parsed.hostname.lower().strip("[]")
    if host in ("localhost", "localhost.localdomain"):
        raise FreebelError("Loopback update URLs are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise FreebelError("Private or link-local update URLs are not allowed.")
    except ValueError:
        pass
    return cleaned


def _fetch_json_strict(url: str, timeout: float = 8.0) -> Any:
    _validate_remote_url(url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"FREEBEL-Launcher/{VERSION}",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        body = resp.read().decode("utf-8", errors="replace")
    stripped = body.lstrip()
    if stripped.startswith("<") or ("text/html" in ctype and not stripped.startswith("{") and not stripped.startswith("[")):
        raise FreebelError("Update source returned an HTML page instead of JSON (check repo URL or public access).")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise FreebelError(f"Invalid JSON from update source: {exc}") from exc


def configured_source_url(override: Optional[str] = None) -> str:
    if override is not None and override.strip():
        return override.strip()
    return LAUNCHER_UPDATE_URL.strip()


def _is_placeholder_url(url: str) -> bool:
    return not url or "your-username" in url or "your-server.example.com" in url


def _resolve_github_manifest(owner: str, repo: str) -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    try:
        rel = _fetch_json_strict(api_url, timeout=8.0)
        if isinstance(rel, dict) and rel.get("tag_name"):
            tag = str(rel["tag_name"]).lstrip("vV").strip()
            dl_url = ""
            for asset in rel.get("assets", []) or []:
                name = str(asset.get("name") or "").lower()
                if name.endswith(".tar.gz") or name.endswith(".tgz") or name.endswith(".zip"):
                    dl_url = str(asset.get("browser_download_url") or "")
                    break
            if not dl_url:
                dl_url = str(rel.get("tarball_url") or "")
            if dl_url:
                return {
                    "version": tag,
                    "bundleHash": "",
                    "downloadUrl": dl_url,
                    "sha256": "",
                    "changelog": str(rel.get("body") or rel.get("name") or "").strip()[:400],
                }
    except Exception:
        pass

    for branch in ("main", "master"):
        raw_manifest = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/version.json"
        try:
            data = _fetch_json_strict(raw_manifest, timeout=6.0)
            if isinstance(data, dict) and data.get("version"):
                dl = str(data.get("download_url") or data.get("tar_url") or data.get("zip_url") or "")
                if dl and not dl.startswith("http"):
                    dl = urllib.parse.urljoin(raw_manifest, dl)
                return {
                    "version": str(data.get("version") or "").lstrip("vV").strip(),
                    "bundleHash": str(data.get("bundleHash") or data.get("hash") or "").strip(),
                    "downloadUrl": dl or f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.tar.gz",
                    "sha256": str(data.get("sha256") or "").strip().lower(),
                    "changelog": str(data.get("changelog") or "").strip()[:400],
                }
        except Exception:
            continue

    raise FreebelError(f"No release or version.json found in GitHub repo {owner}/{repo}.")


def _resolve_remote_manifest(source_url: str) -> dict[str, Any]:
    validated = _validate_remote_url(source_url)
    parsed = urllib.parse.urlparse(validated)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]

    if host in ("github.com", "www.github.com") and len(parts) >= 2:
        owner = parts[0]
        repo = parts[1].removesuffix(".git")
        return _resolve_github_manifest(owner, repo)

    candidates: list[str] = []
    clean = validated.rstrip("/")
    if clean.lower().endswith(".json"):
        candidates.append(clean)
    else:
        candidates.extend([f"{clean}/api/launcher/manifest", f"{clean}/version.json"])

    last_err: Optional[Exception] = None
    for cand in candidates:
        try:
            data = _fetch_json_strict(cand, timeout=8.0)
            if isinstance(data, dict) and data.get("version"):
                raw_dl = str(
                    data.get("download_url")
                    or data.get("tar_url")
                    or data.get("zip_url")
                    or f"{clean}/api/export/bundle.tar.gz"
                ).strip()
                dl_url = urllib.parse.urljoin(cand, raw_dl)
                _validate_remote_url(dl_url)
                return {
                    "version": str(data.get("version") or "").lstrip("vV").strip(),
                    "bundleHash": str(data.get("bundleHash") or data.get("hash") or "").strip(),
                    "downloadUrl": dl_url,
                    "sha256": str(data.get("sha256") or "").strip().lower(),
                    "changelog": str(data.get("changelog") or "").strip()[:400],
                }
        except Exception as exc:
            last_err = exc

    raise FreebelError(str(last_err or "Could not reach launcher update server."))


def get_status() -> dict[str, Any]:
    meta = local_bundle_meta()
    with _LOCK:
        snap = dict(_STATUS)
        snap["currentVersion"] = VERSION
        if not snap.get("currentHash"):
            snap["currentHash"] = meta["bundleHash"]
        return snap


def check_for_update(source_url: Optional[str] = None) -> dict[str, Any]:
    meta = local_bundle_meta()
    src = configured_source_url(source_url)
    if _is_placeholder_url(src):
        with _LOCK:
            _STATUS.update(
                {
                    "checking": False,
                    "state": "idle",
                    "currentVersion": VERSION,
                    "currentHash": meta["bundleHash"],
                    "updateAvailable": False,
                    "error": "",
                    "message": "Set LAUNCHER_UPDATE_URL in freebel/config.py",
                }
            )
            return dict(_STATUS)

    with _LOCK:
        if _STATUS.get("restartRequired"):
            return dict(_STATUS)
        _STATUS.update(
            {
                "checking": True,
                "state": "checking",
                "currentVersion": VERSION,
                "currentHash": meta["bundleHash"],
                "sourceUrl": src,
                "error": "",
                "message": "Checking for FREEBEL Launcher updates...",
            }
        )

    try:
        remote = _resolve_remote_manifest(src)
        latest_ver = str(remote.get("version") or "").strip()
        latest_hash = str(remote.get("bundleHash") or "").strip()
        local_hash = meta["bundleHash"]

        newer_semver = bool(latest_ver and _ver_tuple(latest_ver) > _ver_tuple(VERSION))
        same_semver_newer_hash = bool(
            latest_ver == VERSION
            and latest_hash
            and local_hash
            and latest_hash != local_hash
        )
        update_available = newer_semver or same_semver_newer_hash

        with _LOCK:
            _STATUS.update(
                {
                    "checking": False,
                    "state": "available" if update_available else "up_to_date",
                    "currentVersion": VERSION,
                    "currentHash": local_hash,
                    "latestVersion": latest_ver or VERSION,
                    "latestHash": latest_hash,
                    "downloadUrl": str(remote.get("downloadUrl") or ""),
                    "expectedSha256": str(remote.get("sha256") or ""),
                    "changelog": str(remote.get("changelog") or ""),
                    "updateAvailable": update_available,
                    "lastCheckedAt": _iso_now(),
                    "sourceUrl": src,
                    "error": "",
                    "message": (
                        f"Update ready to download: v{latest_ver}"
                        if update_available
                        else f"Up to date (v{VERSION})"
                    ),
                }
            )
            return dict(_STATUS)
    except Exception as exc:
        msg = str(exc)
        with _LOCK:
            _STATUS.update(
                {
                    "checking": False,
                    "state": "error",
                    "currentVersion": VERSION,
                    "currentHash": meta["bundleHash"],
                    "updateAvailable": False,
                    "lastCheckedAt": _iso_now(),
                    "sourceUrl": src,
                    "error": msg,
                    "message": msg,
                }
            )
            return dict(_STATUS)


def _find_extracted_app_root(extract_dir: Path) -> Path:
    if (extract_dir / "freebel" / "__init__.py").is_file():
        return extract_dir
    if (extract_dir / "freebel-linux" / "freebel" / "__init__.py").is_file():
        return extract_dir / "freebel-linux"
    for child in extract_dir.iterdir():
        if child.is_dir():
            if (child / "freebel" / "__init__.py").is_file():
                return child
            if (child / "freebel-linux" / "freebel" / "__init__.py").is_file():
                return child / "freebel-linux"
    raise FreebelError("Downloaded update archive does not contain the freebel Python package.")


def _safe_extract_zip(archive_path: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            norm = posixpath.normpath(member.filename)
            pure = PurePosixPath(norm)
            if not member.filename or pure.is_absolute() or norm == ".." or norm.startswith("../"):
                raise FreebelError(f"Unsafe path in update zip: {member.filename}")
            # Reject symlinks inside zip (Unix external attributes mode 0o120000)
            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise FreebelError(f"Symlink entries are not allowed in update zip: {member.filename}")
        zf.extractall(dest)


def _replace_tree(src: Path, dest: Path) -> None:
    if not src.exists():
        return
    staging = dest.with_name(f".{dest.name}.new")
    backup = dest.with_name(f".{dest.name}.old")
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(backup, ignore_errors=True)
    shutil.copytree(src, staging, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if dest.exists():
        dest.rename(backup)
    try:
        staging.rename(dest)
    except Exception:
        if backup.exists() and not dest.exists():
            backup.rename(dest)
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def apply_update(source_url: Optional[str] = None) -> dict[str, Any]:
    app_root = _app_root()
    if os.environ.get("APPIMAGE") and str(app_root).startswith("/tmp/.mount_"):
        msg = "AppImage builds cannot self-modify in place; download the latest release archive."
        with _LOCK:
            _STATUS.update({"state": "error", "error": msg, "message": msg})
            return dict(_STATUS)

    with _LOCK:
        dl_url = str(_STATUS.get("downloadUrl") or "")
        expected_sha = str(_STATUS.get("expectedSha256") or "")
        latest_ver = str(_STATUS.get("latestVersion") or "")
        latest_hash = str(_STATUS.get("latestHash") or "")

    if not dl_url:
        checked = check_for_update(source_url)
        if checked.get("state") == "error":
            return checked
        dl_url = str(checked.get("downloadUrl") or "")
        expected_sha = str(checked.get("expectedSha256") or "")
        latest_ver = str(checked.get("latestVersion") or "")
        latest_hash = str(checked.get("latestHash") or "")

    if not dl_url:
        raise FreebelError("No update archive URL found.")

    _validate_remote_url(dl_url)
    with _LOCK:
        _STATUS.update(
            {
                "checking": False,
                "state": "downloading",
                "error": "",
                "message": f"Downloading FREEBEL Launcher {latest_ver or 'update'}...",
            }
        )

    DATA.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".self-update-", dir=DATA))
    archive_path = tmp_dir / ("update.zip" if dl_url.lower().split("?")[0].endswith(".zip") else "update.tar.gz")
    extract_dir = tmp_dir / "extracted"

    try:
        info(f"Downloading FREEBEL Launcher update from {dl_url}...")
        download(dl_url, archive_path, "FREEBEL Launcher update", timeout=60.0)

        if expected_sha:
            actual_sha = sha256_file(archive_path)
            if actual_sha != expected_sha.lower():
                raise FreebelError(
                    f"Update archive SHA-256 mismatch (expected {expected_sha}, got {actual_sha})."
                )

        extract_dir.mkdir(parents=True, exist_ok=True)
        if zipfile.is_zipfile(archive_path):
            _safe_extract_zip(archive_path, extract_dir)
        else:
            with tarfile.open(archive_path, "r:*") as tf:
                safe_extract_tar(tf, extract_dir)

        src_root = _find_extracted_app_root(extract_dir)
        app_root.mkdir(parents=True, exist_ok=True)

        # Replace code & UI directories cleanly while preserving user data folders
        _replace_tree(src_root / "freebel", app_root / "freebel")
        if (src_root / "ui").is_dir():
            _replace_tree(src_root / "ui", app_root / "ui")
        if (src_root / "data").is_dir():
            _replace_tree(src_root / "data", app_root / "data")
        if (src_root / "freebel-launcher").is_file():
            entry_dst = app_root / "freebel-launcher"
            shutil.copy2(src_root / "freebel-launcher", entry_dst)
            entry_dst.chmod(0o755)

        if (src_root / "cbl" / "cbl.sh").is_file():
            CBL_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_root / "cbl" / "cbl.sh", CBL_SCRIPT)
            CBL_SCRIPT.chmod(0o755)
        if (src_root / "cbl" / "version.json").is_file():
            try:
                cbl_ver = str(
                    json.loads((src_root / "cbl" / "version.json").read_text(encoding="utf-8")).get("version") or ""
                ).strip()
                if cbl_ver:
                    CBL_VERSION_FILE.write_text(cbl_ver + "\n", encoding="utf-8")
            except Exception:
                pass

        # Persist updated bundle metadata
        src_meta = src_root / ".bundle-meta.json"
        if src_meta.is_file():
            shutil.copy2(src_meta, app_root / ".bundle-meta.json")
        else:
            (app_root / ".bundle-meta.json").write_text(
                json.dumps(
                    {
                        "version": latest_ver or VERSION,
                        "bundleHash": latest_hash,
                        "updatedAt": _iso_now(),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

        ok(f"Updated FREEBEL Launcher to {latest_ver or 'latest'} in {app_root}. Restart to apply.")
        with _LOCK:
            _STATUS.update(
                {
                    "checking": False,
                    "state": "ready_restart",
                    "latestVersion": latest_ver or VERSION,
                    "latestHash": latest_hash,
                    "currentHash": latest_hash or _STATUS.get("currentHash", ""),
                    "updateAvailable": False,
                    "restartRequired": True,
                    "error": "",
                    "message": f"Updated to v{latest_ver or VERSION} — restart launcher to finish.",
                }
            )
            return dict(_STATUS)
    except Exception as exc:
        msg = str(exc)
        warn(f"Launcher auto-update failed: {msg}")
        with _LOCK:
            _STATUS.update(
                {
                    "checking": False,
                    "state": "error",
                    "error": msg,
                    "message": msg,
                }
            )
            return dict(_STATUS)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def check_and_auto_update() -> dict[str, Any]:
    """Check for launcher updates in background and install automatically when enabled."""
    settings = load_settings()
    if not settings.get("auto_update_launcher", True):
        return get_status()
    if _is_placeholder_url(configured_source_url()):
        return get_status()
    res = check_for_update()
    if res.get("updateAvailable"):
        return apply_update()
    return res


def restart_launcher() -> None:
    """Spawn a fresh launcher process and terminate the current one."""
    app_root = _app_root()
    entry = app_root / "freebel-launcher"
    cmd = [str(entry)] if entry.is_file() and os.access(entry, os.X_OK) else [sys.executable, "-m", "freebel"]
    subprocess.Popen(cmd, cwd=str(app_root), start_new_session=True)
    os._exit(0)
