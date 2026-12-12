"""freebel.cbl_updater — check GitHub repo or server for cbl.zip/cbl.sh, save cbl.zip, extract, and run cbl.sh."""

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Optional

from .config import CBL_DIR, CBL_SCRIPT, CBL_SERVER_URL, CBL_VERSION_FILE, CBL_ZIP, CONTENT, DATA, GAMES, PFX
from .log import FreebelError, info, ok, warn
from .util import download, fetch_json, sha256_file

_SCRIPT_VERSION_RE = re.compile(
    r"^\s*#?\s*(?:CBL_VERSION|VERSION)\s*[:=]\s*['\"]?([0-9]+(?:\.[0-9]+)*)['\"]?",
    re.MULTILINE,
)


def _ver_tuple(version: str) -> tuple[int, ...]:
    out = []
    for part in (version or "0").lstrip("vV").strip().split("."):
        m = re.match(r"\d+", part)
        out.append(int(m.group()) if m else 0)
    return tuple(out) or (0,)


def _parse_script_version(script_text: str) -> str:
    match = _SCRIPT_VERSION_RE.search(script_text or "")
    return match.group(1).strip() if match else ""


def local_cbl_version() -> str:
    try:
        ver = CBL_VERSION_FILE.read_text(encoding="utf-8").strip()
        if ver:
            return ver
    except OSError:
        pass
    try:
        if CBL_SCRIPT.is_file():
            parsed = _parse_script_version(CBL_SCRIPT.read_text(encoding="utf-8", errors="replace"))
            if parsed:
                return parsed
    except OSError:
        pass
    return "0.0.0"


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            norm = posixpath.normpath(member.filename)
            pure = PurePosixPath(norm)
            if not member.filename or pure.is_absolute() or norm == ".." or norm.startswith("../"):
                raise FreebelError(f"Unsafe path in cbl.zip: {member.filename}")
        zf.extractall(dest)


def _extract_cbl_zip(zip_path: Path, explicit_version: str = "") -> str:
    """Extract zip_path into CBL_DIR (~/.local/share/freebel-launcher/cbl) and return detected version."""
    CBL_DIR.mkdir(parents=True, exist_ok=True)
    tmp_extract = Path(tempfile.mkdtemp(prefix=".cbl-extract-", dir=CBL_DIR))
    try:
        _safe_extract_zip(zip_path, tmp_extract)
        candidates = list(tmp_extract.rglob("cbl.sh"))
        if not candidates:
            raise FreebelError(f"{zip_path.name} does not contain cbl.sh.")

        src_root = candidates[0].parent
        for item in src_root.iterdir():
            target = CBL_DIR / item.name
            if item.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)

        CBL_SCRIPT.chmod(0o755)

        resolved_ver = explicit_version.strip()
        if not resolved_ver:
            ver_json = CBL_DIR / "version.json"
            if ver_json.is_file():
                try:
                    resolved_ver = str(
                        json.loads(ver_json.read_text(encoding="utf-8")).get("version") or ""
                    ).strip()
                except Exception:
                    resolved_ver = ""
        if not resolved_ver:
            resolved_ver = _parse_script_version(
                CBL_SCRIPT.read_text(encoding="utf-8", errors="replace")
            )
        if not resolved_ver:
            resolved_ver = f"zip-{sha256_file(zip_path)[:7]}"

        CBL_VERSION_FILE.write_text(resolved_ver + "\n", encoding="utf-8")
        return resolved_ver
    finally:
        shutil.rmtree(tmp_extract, ignore_errors=True)


def _fetch_text(url: str, timeout: float = 6.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "FREEBEL-Launcher/1.0",
            "Cache-Control": "no-cache, no-store",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _install_raw_script(script_text: str, explicit_version: str = "", source_url: str = "") -> tuple[bool, str]:
    normalized = script_text.replace("\r\n", "\n")
    if not normalized.strip() or normalized.lstrip().lower().startswith(("<!doctype", "<html")):
        raise FreebelError(f"Remote file at {source_url or 'CBL source'} is not a shell script.")

    remote_bytes = normalized.encode("utf-8")
    remote_sha = hashlib.sha256(remote_bytes).hexdigest()
    local_sha = sha256_file(CBL_SCRIPT) if CBL_SCRIPT.is_file() else ""
    current = local_cbl_version()
    parsed_ver = explicit_version.strip() or _parse_script_version(normalized)

    if CBL_SCRIPT.is_file():
        if parsed_ver:
            cmp_cur = _ver_tuple(current)
            cmp_rem = _ver_tuple(parsed_ver)
            if cmp_rem < cmp_cur:
                info(f"cbl.sh is up to date (v{current}).")
                return False, current
            if cmp_rem == cmp_cur and remote_sha == local_sha:
                info(f"cbl.sh is up to date (v{current}).")
                return False, current
        elif remote_sha == local_sha:
            info(f"cbl.sh is up to date ({current}).")
            return False, current

    new_version = parsed_ver or f"git-{remote_sha[:7]}"
    CBL_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cbl-", dir=CBL_DIR)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(remote_bytes)
        tmp_path.chmod(0o755)
        tmp_path.replace(CBL_SCRIPT)
        CBL_VERSION_FILE.write_text(new_version + "\n", encoding="utf-8")
    finally:
        tmp_path.unlink(missing_ok=True)

    ok(f"Updated cbl.sh ({current} -> {new_version}) in {CBL_DIR}")
    return True, new_version


def _build_remote_bases(raw_url: str) -> tuple[Optional[str], Optional[str], Optional[str], list[str]]:
    """Return (direct_zip, direct_script, direct_manifest, candidate_bases)."""
    parsed = urllib.parse.urlparse(raw_url)
    host = (parsed.hostname or "").lower()
    path_parts = [p for p in parsed.path.split("/") if p]
    lower_path = parsed.path.lower()

    if host in ("github.com", "www.github.com") and len(path_parts) >= 2:
        owner = path_parts[0]
        repo = path_parts[1].removesuffix(".git")
        rest = path_parts[2:]

        if rest and rest[0] == "releases":
            if lower_path.endswith(".zip"):
                return raw_url, None, None, []
            return None, None, None, [raw_url.rstrip("/")]

        if len(rest) >= 2 and rest[0] in ("blob", "raw"):
            branch = rest[1]
            sub = "/".join(rest[2:])
            raw_file = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}"
            if raw_file.lower().endswith(".zip"):
                return raw_file, None, None, []
            if raw_file.lower().endswith(".sh"):
                return None, raw_file, None, []
            if raw_file.lower().endswith(".json"):
                return None, None, raw_file, []
            return None, None, None, [raw_file.rstrip("/")]

        if len(rest) >= 2 and rest[0] == "tree":
            branch = rest[1]
            sub = "/".join(rest[2:])
            base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}"
            if sub:
                base = f"{base}/{sub}"
            return None, None, None, [base, f"{base}/cbl"]

        return None, None, None, [
            f"https://raw.githubusercontent.com/{owner}/{repo}/main",
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/cbl",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/cbl",
        ]

    clean = raw_url.rstrip("/")
    if lower_path.endswith(".zip"):
        return clean, None, None, []
    if lower_path.endswith(".sh"):
        return None, clean, None, []
    if lower_path.endswith(".json"):
        return None, None, clean, []
    return None, None, None, [clean]


def ensure_offline_cbl() -> None:
    """Ensure ~/.local/share/freebel-launcher/cbl/cbl.sh exists, extracting saved cbl.zip or offline copy."""
    DATA.mkdir(parents=True, exist_ok=True)
    CBL_DIR.mkdir(parents=True, exist_ok=True)

    if CBL_ZIP.is_file():
        needs_extract = (not CBL_SCRIPT.is_file()) or (
            CBL_ZIP.stat().st_mtime > CBL_SCRIPT.stat().st_mtime
        )
        if needs_extract:
            try:
                _extract_cbl_zip(CBL_ZIP)
                return
            except Exception as exc:
                warn(f"Could not extract saved {CBL_ZIP}: {exc}")

    bundled_dir = Path(__file__).resolve().parent.parent / "cbl"
    if not CBL_SCRIPT.is_file() and (bundled_dir / "cbl.sh").is_file():
        shutil.copy2(bundled_dir / "cbl.sh", CBL_SCRIPT)
        CBL_SCRIPT.chmod(0o755)
    if not CBL_VERSION_FILE.is_file() and (bundled_dir / "version.json").is_file():
        try:
            ver = json.loads((bundled_dir / "version.json").read_text(encoding="utf-8")).get("version", "1.2.0")
            CBL_VERSION_FILE.write_text(str(ver).strip() + "\n", encoding="utf-8")
        except Exception:
            pass


def _apply_zip_update(
    zip_url: str,
    remote_version: str = "",
    expected_sha256: str = "",
    skip_if_same_zip: bool = False,
) -> tuple[bool, str]:
    """Download cbl.zip, save it permanently to DATA/cbl.zip, and extract cbl.sh into DATA/cbl/."""
    DATA.mkdir(parents=True, exist_ok=True)
    CBL_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cbl-zip-", dir=DATA)
    os.close(fd)
    tmp_zip = Path(tmp_name)

    try:
        download(zip_url, tmp_zip, "cbl.zip", timeout=30.0)
        new_sha = sha256_file(tmp_zip)
        if expected_sha256 and new_sha != expected_sha256:
            raise FreebelError(f"cbl.zip SHA-256 mismatch (expected {expected_sha256}, got {new_sha}).")

        if not zipfile.is_zipfile(tmp_zip):
            raise FreebelError(f"Downloaded file from {zip_url} is not a valid cbl.zip archive.")

        old_sha = sha256_file(CBL_ZIP) if CBL_ZIP.is_file() else ""
        current = local_cbl_version()

        if (
            skip_if_same_zip
            and CBL_ZIP.is_file()
            and new_sha == old_sha
            and CBL_SCRIPT.is_file()
        ):
            info(f"cbl.zip is up to date (v{current}).")
            return False, current

        # Save cbl.zip persistently in ~/.local/share/freebel-launcher/cbl.zip
        tmp_zip.replace(CBL_ZIP)
        final_version = _extract_cbl_zip(CBL_ZIP, explicit_version=remote_version)
        ok(f"Saved cbl.zip to {CBL_ZIP} and extracted cbl.sh ({final_version})")
        return True, final_version
    finally:
        tmp_zip.unlink(missing_ok=True)


def _check_manifest_url(manifest_url: str) -> dict:
    current = local_cbl_version()
    manifest = fetch_json(manifest_url, timeout=6.0)
    remote_version = str(manifest.get("version") or "").strip()
    have_local_zip = CBL_ZIP.is_file() and CBL_SCRIPT.is_file()

    if remote_version and _ver_tuple(remote_version) <= _ver_tuple(current) and have_local_zip:
        info(f"cbl.zip is up to date (v{current}).")
        return {"updated": False, "version": current, "applied": False}

    expected_sha256 = str(manifest.get("sha256") or "").strip().lower()
    raw_zip_url = str(manifest.get("zip_url") or "").strip()
    raw_script_url = str(manifest.get("script_url") or manifest.get("cbl_url") or "").strip()

    if raw_zip_url or not raw_script_url:
        zip_url = urllib.parse.urljoin(manifest_url, raw_zip_url or "cbl.zip")
        info(f"Downloading cbl.zip ({remote_version or 'latest'}) to {CBL_ZIP}...")
        try:
            updated, final_ver = _apply_zip_update(
                zip_url,
                remote_version=remote_version,
                expected_sha256=expected_sha256,
            )
            return {"updated": updated, "version": final_ver, "applied": False}
        except urllib.error.HTTPError as exc:
            if exc.code != 404 or not raw_script_url:
                raise

    script_url = urllib.parse.urljoin(manifest_url, raw_script_url)
    info(f"Downloading cbl.sh ({remote_version or 'latest'})...")
    updated, final_ver = _install_raw_script(
        _fetch_text(script_url),
        explicit_version=remote_version,
        source_url=script_url,
    )
    return {"updated": updated, "version": final_ver, "applied": False}


def check_and_update_cbl(auto_apply: bool = True) -> dict:
    """Check GitHub repo or server for cbl.zip/cbl.sh, save cbl.zip to FREEBEL directory, and optionally run cbl.sh."""
    ensure_offline_cbl()
    raw_url = CBL_SERVER_URL.strip()
    current = local_cbl_version()

    if not raw_url or "your-server.example.com" in raw_url:
        info(f"Using local cbl.sh (v{current}).")
        applied = run_cbl_script() if auto_apply else False
        return {"updated": False, "version": current, "applied": applied, "offline": True}

    direct_zip, direct_script, direct_manifest, bases = _build_remote_bases(raw_url)
    info(f"Checking for cbl.zip updates ({raw_url})...")
    result: Optional[dict] = None
    last_error: Optional[Exception] = None

    try:
        if direct_zip:
            updated, new_ver = _apply_zip_update(direct_zip, skip_if_same_zip=True)
            result = {"updated": updated, "version": new_ver, "applied": False}
        elif direct_script:
            text = _fetch_text(direct_script)
            updated, new_ver = _install_raw_script(text, source_url=direct_script)
            result = {"updated": updated, "version": new_ver, "applied": False}
        elif direct_manifest:
            result = _check_manifest_url(direct_manifest)
        else:
            for base in bases:
                # 1. Try version.json + cbl.zip
                manifest_url = f"{base}/version.json"
                try:
                    result = _check_manifest_url(manifest_url)
                    break
                except urllib.error.HTTPError as exc:
                    last_error = exc
                    if exc.code != 404:
                        continue
                except Exception as exc:
                    last_error = exc

                # 2. Try cbl.zip directly (no version.json needed)
                zip_url = f"{base}/cbl.zip"
                try:
                    updated, new_ver = _apply_zip_update(zip_url, skip_if_same_zip=True)
                    result = {"updated": updated, "version": new_ver, "applied": False}
                    break
                except urllib.error.HTTPError as exc:
                    last_error = exc
                    if exc.code != 404:
                        continue
                except Exception as exc:
                    last_error = exc

                # 3. Fallback: plain cbl.sh directly
                script_url = f"{base}/cbl.sh"
                try:
                    text = _fetch_text(script_url)
                    updated, new_ver = _install_raw_script(text, source_url=script_url)
                    result = {"updated": updated, "version": new_ver, "applied": False}
                    break
                except Exception as exc:
                    last_error = exc
    except Exception as exc:
        last_error = exc

    if result is None:
        warn(f"Could not fetch remote cbl.zip ({last_error}); using local cbl.sh (v{current}).")
        applied = run_cbl_script() if auto_apply else False
        return {"updated": False, "version": current, "applied": applied, "offline": True, "error": str(last_error)}

    if auto_apply:
        result["applied"] = run_cbl_script()
    return result


def run_cbl_script() -> bool:
    """Extract cbl.zip if needed and execute cbl.sh inside FREEBEL data directory."""
    ensure_offline_cbl()
    if not CBL_SCRIPT.is_file():
        warn(f"cbl.sh not found at {CBL_SCRIPT}; skipping cbl.sh.")
        return False

    CBL_SCRIPT.chmod(0o755)
    env = os.environ.copy()
    env["FREEBEL_DATA"] = str(CBL_DIR.parent)
    env["FREEBEL_MINECRAFT_DIR"] = str(GAMES)
    env["FREEBEL_CONTENT_DIR"] = str(CONTENT)
    env["WINEPREFIX"] = str(PFX)

    info("Running cbl.sh...")
    proc = subprocess.run(
        ["/bin/bash", str(CBL_SCRIPT)],
        cwd=str(CBL_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.stdout:
        for line in proc.stdout.strip().splitlines():
            info(f"[cbl.sh] {line}")
    if proc.returncode != 0:
        warn(f"cbl.sh exited with status {proc.returncode}: {proc.stderr.strip()}")
        return False

    ok("cbl.sh finished.")
    return True
