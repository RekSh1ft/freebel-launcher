"""freebel.games — install to ~/.local/share/freebel-launcher/minecraft and sync Content."""

import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

from . import xodus
from .config import CONTENT, GAMES
from .log import info, ok, warn
from .util import load_settings, save_settings

_INSTALL_METADATA = ".freebel-install.json"


def version_dir(edition_id: str, version: str) -> Path:
    """Download location: ~/.local/share/freebel-launcher/minecraft/<edition>/<version>."""
    return GAMES / edition_id / version


def sync_content_folder(game_root: Path) -> Path:
    """Ensure the game Content folder lives at ~/.local/share/freebel-launcher/Content.

    Places the actual Content files at ~/.local/share/freebel-launcher/Content and
    links the version's Content directory back to it so WineGDK & xodus-cli run
    seamlessly from both paths.
    """
    CONTENT.parent.mkdir(parents=True, exist_ok=True)
    # Determine whether xodus extracted into <dest>/Content or directly into <dest>
    source_content = game_root / "Content" if (game_root / "Content").is_dir() else game_root

    if source_content.resolve() != CONTENT.resolve():
        if CONTENT.is_symlink():
            CONTENT.unlink()
        elif CONTENT.exists():
            shutil.rmtree(CONTENT)
        if source_content == game_root:
            CONTENT.mkdir(parents=True, exist_ok=True)
            for item in list(game_root.iterdir()):
                if item.name == _INSTALL_METADATA:
                    continue
                target = CONTENT / item.name
                shutil.move(str(item), str(target))
            # Symlink exe & assets back so game_root still resolves
            for item in CONTENT.iterdir():
                link = game_root / item.name
                if not link.exists():
                    os.symlink(item, link)
        else:
            shutil.move(str(source_content), str(CONTENT))
            os.symlink(CONTENT, source_content)

    ok(f"Minecraft Content synchronized at {CONTENT}")
    return CONTENT


def list_versions(edition_id: str) -> list[dict]:
    on_disk = _installed_versions(edition_id)
    try:
        catalogue = xodus.version_catalogue(edition_id)
    except Exception as exc:
        warn(f"Could not fetch online Minecraft build list ({exc}); using local builds.")
        catalogue = []

    out = []
    for entry in catalogue:
        item = dict(entry)
        item["installed"] = item["version"] in on_disk
        out.append(item)

    listed = {item["version"] for item in out}
    for ver in on_disk - listed:
        out.append({"version": ver, "urls": [], "installed": True})

    out.sort(key=lambda item: xodus.version_key(item["version"]), reverse=True)
    return out


def _installed_versions(edition_id: str) -> set[str]:
    base = GAMES / edition_id
    if not base.is_dir():
        return set()
    return {
        folder.name
        for folder in base.iterdir()
        if folder.is_dir() and (xodus.game_root(folder) is not None or CONTENT.is_dir())
    }


def _write_install_record(dest: Path, edition_entry: dict, version: str, result: dict) -> None:
    record = {
        "edition": edition_entry["id"],
        "product": edition_entry["product"],
        "version": version,
        "license_mode": result.get("license_mode", "trial"),
        "source_url": result.get("url", ""),
        "minecraft_dir": str(dest),
        "content_dir": str(CONTENT),
        "installed_at": int(time.time()),
    }
    (dest / _INSTALL_METADATA).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def install_game(
    edition_id: str,
    version: Optional[str] = None,
    allow_trial: bool = True,
    on_line: Optional[Callable[[str], None]] = None,
) -> dict:
    entry = xodus.edition(edition_id)
    if entry is None:
        raise ValueError(f"Unknown Minecraft edition: {edition_id}")

    catalogue = list_versions(edition_id)
    if not version:
        if not catalogue:
            raise RuntimeError("No Minecraft versions available to download.")
        version = catalogue[0]["version"]

    urls = next((v["urls"] for v in catalogue if v["version"] == version), [])
    dest = version_dir(edition_id, version)
    info(f"Installing {entry['name']} {version} to {dest} (Content -> {CONTENT})...")
    result = xodus.install(entry, version, dest, urls=urls, allow_trial=allow_trial, on_line=on_line)
    sync_content_folder(result["root"])
    _write_install_record(dest, entry, version, result)

    s = load_settings()
    s["edition"] = edition_id
    s["installed_edition"] = edition_id
    s["installed_version"] = version
    s["license_mode"] = result["license_mode"]
    s["game_dir"] = str(dest)
    s["content_dir"] = str(CONTENT)
    save_settings(s)

    return {
        "edition": edition_id,
        "version": version,
        "license_mode": result["license_mode"],
        "game_dir": dest,
        "content_dir": CONTENT,
    }
