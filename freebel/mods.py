"""freebel.mods — Bedrock Edition addon/mod/pack management & symlinks."""

import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from .config import CACHE, CONTENT, DATA, GAMES, PFX
from .log import info, ok


def _newest_world_activity(mojang_dir: Path) -> tuple[int, float, float]:
    """Return (world_count, newest_world_mtime, newest_any_mtime) for a com.mojang dir."""
    worlds_dir = mojang_dir / "minecraftWorlds"
    world_count = 0
    newest_world_mtime = 0.0
    if worlds_dir.is_dir():
        try:
            for world in worlds_dir.iterdir():
                if not world.is_dir():
                    continue
                world_count += 1
                try:
                    newest_world_mtime = max(newest_world_mtime, world.stat().st_mtime)
                except OSError:
                    pass
                for marker_name in ("level.dat", "level.dat_old", "levelname.txt", "world_icon.jpeg"):
                    marker = world / marker_name
                    if marker.is_file():
                        try:
                            newest_world_mtime = max(newest_world_mtime, marker.stat().st_mtime)
                        except OSError:
                            pass
                db_dir = world / "db"
                if db_dir.is_dir():
                    try:
                        newest_world_mtime = max(newest_world_mtime, db_dir.stat().st_mtime)
                        for entry in db_dir.iterdir():
                            try:
                                newest_world_mtime = max(newest_world_mtime, entry.stat().st_mtime)
                            except OSError:
                                pass
                    except OSError:
                        pass
        except OSError:
            pass

    newest_any_mtime = newest_world_mtime
    for sub_name in ("resource_packs", "behavior_packs", "skin_packs", "minecraftpe"):
        sub = mojang_dir / sub_name
        if sub.is_dir():
            try:
                for entry in sub.iterdir():
                    try:
                        newest_any_mtime = max(newest_any_mtime, entry.stat().st_mtime)
                    except OSError:
                        pass
            except OSError:
                pass
    return world_count, newest_world_mtime, newest_any_mtime


def list_com_mojang_dirs() -> list[Path]:
    """Discover all com.mojang folders across the WineGDK prefix and compatdata."""
    roots: list[Path] = []
    users_dir = PFX / "drive_c" / "users"
    if users_dir.is_dir():
        roots.append(users_dir)

    for base in (PFX.parent, DATA / "steamcompat"):
        if not base.is_dir():
            continue
        try:
            for sub in base.iterdir():
                if not sub.is_dir():
                    continue
                for candidate_users in (sub / "drive_c" / "users", sub / "pfx" / "drive_c" / "users"):
                    if candidate_users.is_dir() and candidate_users not in roots:
                        roots.append(candidate_users)
        except OSError:
            continue

    seen: set[Path] = set()
    found: list[Path] = []
    for root in roots:
        try:
            for cand in root.rglob("com.mojang"):
                if not cand.is_dir():
                    continue
                try:
                    resolved = cand.resolve()
                except OSError:
                    resolved = cand
                if resolved in seen:
                    continue
                seen.add(resolved)
                found.append(cand)
        except OSError:
            continue

    real_data_mojang = DATA / "com.mojang"
    if real_data_mojang.is_dir() and not real_data_mojang.is_symlink():
        try:
            resolved = real_data_mojang.resolve()
        except OSError:
            resolved = real_data_mojang
        if resolved not in seen and any(p.is_file() for p in real_data_mojang.rglob("*")):
            found.append(real_data_mojang)

    return found


def find_com_mojang_dir(edition_id: str | None = None) -> Path:
    """Find the active com.mojang user data folder (preferring newest worlds & GDK paths)."""
    if not edition_id:
        try:
            from .util import load_settings
            edition_id = str(load_settings().get("edition") or "release")
        except Exception:
            edition_id = "release"
    is_preview = edition_id == "preview"

    candidates = list_com_mojang_dirs()
    if candidates:
        scored: list[tuple[tuple[int, int, float, int, int, float], Path]] = []
        any_matching_with_worlds = False
        meta_list: list[tuple[Path, bool, bool, int, float, float]] = []
        for cand in candidates:
            low = str(cand).lower()
            cand_is_preview = ("preview" in low) or ("windowsbeta" in low)
            edition_matches = cand_is_preview == is_preview
            is_gdk = "minecraft bedrock" in low
            world_count, world_mtime, any_mtime = _newest_world_activity(cand)
            if edition_matches and world_count > 0:
                any_matching_with_worlds = True
            meta_list.append((cand, edition_matches, is_gdk, world_count, world_mtime, any_mtime))

        for cand, edition_matches, is_gdk, world_count, world_mtime, any_mtime in meta_list:
            key = (
                1 if world_count > 0 else 0,
                1 if (edition_matches or not any_matching_with_worlds) else 0,
                world_mtime,
                1 if is_gdk else 0,
                world_count,
                any_mtime,
            )
            scored.append((key, cand))
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[0][1]

    users_dir = PFX / "drive_c" / "users"
    default_user = os.environ.get("USER") or "steamuser"
    app_folder = "Minecraft Bedrock Preview" if is_preview else "Minecraft Bedrock"
    mojang_dir = (
        users_dir
        / default_user
        / "AppData"
        / "Roaming"
        / app_folder
        / "Users"
        / "Shared"
        / "games"
        / "com.mojang"
    )
    mojang_dir.mkdir(parents=True, exist_ok=True)
    return mojang_dir


def ensure_mods_symlink(edition_id: str | None = None) -> Path:
    """Create/update symlink ~/.local/share/freebel-launcher/com.mojang -> active com.mojang."""
    mojang = find_com_mojang_dir(edition_id=edition_id)
    for sub in (
        "resource_packs",
        "behavior_packs",
        "skin_packs",
        "minecraftWorlds",
        "world_templates",
        "development_resource_packs",
        "development_behavior_packs",
    ):
        (mojang / sub).mkdir(parents=True, exist_ok=True)

    link = DATA / "com.mojang"
    try:
        if link.is_symlink():
            if link.resolve() != mojang.resolve():
                link.unlink()
                link.symlink_to(mojang)
        elif link.is_file():
            link.unlink()
            link.symlink_to(mojang)
        elif link.is_dir():
            has_files = any(p.is_file() or p.is_symlink() for p in link.rglob("*"))
            if not has_files:
                shutil.rmtree(link)
                link.symlink_to(mojang)
        else:
            link.symlink_to(mojang)
    except Exception:
        pass
    return mojang


def resolve_folder(target: str) -> Path:
    """Resolve 'content', 'install', or 'data' folder path."""
    key = (target or "data").strip().lower()
    if key == "content":
        CONTENT.mkdir(parents=True, exist_ok=True)
        return CONTENT
    if key in ("install", "installation", "minecraft"):
        GAMES.mkdir(parents=True, exist_ok=True)
        return GAMES
    return ensure_mods_symlink()


def open_folder(target: str = "data") -> tuple[bool, Path]:
    """Open Content, Installation, or Data (com.mojang) folder in the Linux file manager."""
    folder = resolve_folder(target)
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        try:
            subprocess.Popen([xdg_open, str(folder)])
            return True, folder
        except Exception:
            pass
    return False, folder


def open_mods_folder() -> bool:
    """Open the com.mojang packs folder in the desktop file manager."""
    opened, _ = open_folder("data")
    return opened


def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path, strip_prefix: str = "") -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    for info_item in zf.infolist():
        name = info_item.filename
        if strip_prefix:
            if not name.startswith(strip_prefix):
                continue
            name = name[len(strip_prefix):]
        if not name or name.endswith("/"):
            continue
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts:
            continue
        target = (dest / rel).resolve()
        if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info_item, "r") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)


def _classify_manifest(manifest_data: dict | None, fallback_name: str) -> tuple[str, str]:
    folder = "resource_packs"
    pack_name = fallback_name
    if not isinstance(manifest_data, dict):
        return folder, pack_name

    header = manifest_data.get("header", {})
    if isinstance(header, dict) and header.get("name"):
        sanitized = "".join(c for c in str(header["name"]) if c.isalnum() or c in " ._-").strip()
        if sanitized:
            pack_name = sanitized

    modules = manifest_data.get("modules", [])
    if isinstance(modules, list):
        for mod in modules:
            if not isinstance(mod, dict):
                continue
            mtype = str(mod.get("type", "")).lower()
            if mtype in ("data", "javascript", "client_data", "script"):
                return "behavior_packs", pack_name
            if mtype == "skin_pack":
                return "skin_packs", pack_name
            if mtype == "world_template":
                return "world_templates", pack_name
    return folder, pack_name


def _sanitize_name(name: str, fallback: str = "pack") -> str:
    cleaned = "".join(c for c in name if c.isalnum() or c in " ._-").strip()
    return cleaned or fallback


def import_pack(archive_path: Path, original_name: str | None = None) -> dict:
    """Import a .mcpack, .mcaddon, .mcworld, .mctemplate, or .zip into com.mojang."""
    archive_path = Path(archive_path).expanduser().resolve()
    if not archive_path.is_file():
        raise FileNotFoundError(f"Pack file not found: {archive_path}")

    mojang = ensure_mods_symlink()
    display_name = original_name or archive_path.name
    stem = _sanitize_name(Path(display_name).stem, "pack")
    low = display_name.lower()
    imported: list[str] = []

    if low.endswith(".mcworld"):
        dest = mojang / "minecraftWorlds" / stem
        with zipfile.ZipFile(archive_path, "r") as zf:
            _safe_extract_zip(zf, dest)
        label = f"minecraftWorlds/{stem}"
        ok(f"Imported world: {label}")
        return {"ok": True, "imported": [label], "modsDir": str(DATA / "com.mojang")}

    if low.endswith(".mctemplate"):
        dest = mojang / "world_templates" / stem
        with zipfile.ZipFile(archive_path, "r") as zf:
            _safe_extract_zip(zf, dest)
        label = f"world_templates/{stem}"
        ok(f"Imported template: {label}")
        return {"ok": True, "imported": [label], "modsDir": str(DATA / "com.mojang")}

    if low.endswith(".mcaddon"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            names = zf.namelist()
            # Case 1: .mcaddon containing nested .mcpack archives
            nested_packs = [n for n in names if n.lower().endswith(".mcpack") and not n.endswith("/")]
            for member in nested_packs:
                CACHE.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(suffix=".mcpack", dir=CACHE, delete=False) as tmp_f:
                    tmp_path = Path(tmp_f.name)
                try:
                    with zf.open(member) as src, open(tmp_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    sub_res = import_pack(tmp_path, original_name=Path(member).name)
                    imported.extend(sub_res.get("imported", []))
                finally:
                    tmp_path.unlink(missing_ok=True)

            # Case 2: .mcaddon containing subfolders with manifest.json (e.g. RP/ and BP/)
            if not imported:
                manifests = [n for n in names if Path(n).name.lower() == "manifest.json"]
                for mf in manifests:
                    prefix = str(Path(mf).parent)
                    strip_prefix = "" if prefix in ("", ".") else prefix.rstrip("/") + "/"
                    try:
                        mf_data = json.loads(zf.read(mf).decode("utf-8", errors="ignore"))
                    except Exception:
                        mf_data = None
                    fallback = _sanitize_name(Path(mf).parent.name or stem, stem)
                    folder, pack_name = _classify_manifest(mf_data, fallback)
                    dest = mojang / folder / pack_name
                    _safe_extract_zip(zf, dest, strip_prefix=strip_prefix)
                    label = f"{folder}/{pack_name}"
                    imported.append(label)
                    ok(f"Imported addon pack: {label}")

            if not imported:
                dest = mojang / "behavior_packs" / stem
                _safe_extract_zip(zf, dest)
                label = f"behavior_packs/{stem}"
                imported.append(label)
                ok(f"Imported addon: {label}")

        return {"ok": True, "imported": imported, "modsDir": str(DATA / "com.mojang")}

    # .mcpack or .zip
    with zipfile.ZipFile(archive_path, "r") as zf:
        manifests = [n for n in zf.namelist() if Path(n).name.lower() == "manifest.json"]
        if len(manifests) > 1:
            for mf in manifests:
                prefix = str(Path(mf).parent)
                strip_prefix = "" if prefix in ("", ".") else prefix.rstrip("/") + "/"
                try:
                    mf_data = json.loads(zf.read(mf).decode("utf-8", errors="ignore"))
                except Exception:
                    mf_data = None
                fallback = _sanitize_name(Path(mf).parent.name or stem, stem)
                folder, pack_name = _classify_manifest(mf_data, fallback)
                dest = mojang / folder / pack_name
                _safe_extract_zip(zf, dest, strip_prefix=strip_prefix)
                label = f"{folder}/{pack_name}"
                imported.append(label)
                ok(f"Imported pack: {label}")
        else:
            manifest_data = None
            strip_prefix = ""
            if manifests:
                mf = manifests[0]
                prefix = str(Path(mf).parent)
                if prefix not in ("", "."):
                    # Only strip single top-level directory if all files are inside it
                    top_prefix = prefix.rstrip("/") + "/"
                    non_dirs = [n for n in zf.namelist() if not n.endswith("/")]
                    if non_dirs and all(n.startswith(top_prefix) for n in non_dirs):
                        strip_prefix = top_prefix
                try:
                    manifest_data = json.loads(zf.read(mf).decode("utf-8", errors="ignore"))
                except Exception:
                    manifest_data = None

            folder, pack_name = _classify_manifest(manifest_data, stem)
            dest = mojang / folder / pack_name
            _safe_extract_zip(zf, dest, strip_prefix=strip_prefix)
            label = f"{folder}/{pack_name}"
            imported.append(label)
            ok(f"Imported pack: {label}")

    return {"ok": True, "imported": imported, "modsDir": str(DATA / "com.mojang")}


def import_pack_bytes(filename: str, raw: bytes) -> dict:
    """Write uploaded bytes to a temporary file and import into com.mojang."""
    CACHE.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix or ".mcpack"
    with tempfile.NamedTemporaryFile(suffix=suffix, dir=CACHE, delete=False) as tmp_f:
        tmp_f.write(raw)
        tmp_path = Path(tmp_f.name)
    try:
        info(f"Importing {filename} into Minecraft...")
        return import_pack(tmp_path, original_name=filename)
    finally:
        tmp_path.unlink(missing_ok=True)
