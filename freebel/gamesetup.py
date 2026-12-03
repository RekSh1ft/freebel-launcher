"""freebel.gamesetup — auto-update pipeline for CBL scripts, Minecraft Bedrock, and WineGDK."""

from pathlib import Path
from typing import Callable, Optional

from . import cbl_updater, games, xodus
from .config import CBL_DIR, CONTENT, GAMES
from .log import info, ok, warn
from .util import load_settings, mkdirs, save_settings
from .winegdk import ensure_umu, ensure_winegdk, install_gdk_xbox_dlls


def startup_sync(
    edition_id: Optional[str] = None,
    allow_trial: Optional[bool] = None,
    on_line: Optional[Callable[[str], None]] = None,
    version: Optional[str] = None,
    skip_cbl: bool = False,
) -> dict:
    """Run every time FREEBEL Launcher starts:
    1. Check user's server for a newer cbl.sh -> download cbl.zip, extract, and apply.
    2. Check for a newer Minecraft Bedrock build -> auto-update into
       ~/.local/share/freebel-launcher/minecraft and ~/.local/share/freebel-launcher/Content.
    3. Automatically run cbl.sh after any Minecraft Bedrock download finishes.
    4. Ensure WineGDK (GDK-Proton-xuser) + umu-launcher + GDK DLLs are ready.
    """
    mkdirs()
    settings = load_settings()
    ed = edition_id or settings.get("edition", "release")
    trial_ok = settings.get("allow_trial_fallback", True) if allow_trial is None else allow_trial

    cbl_result = {"updated": False, "version": cbl_updater.local_cbl_version(), "applied": False}
    if not skip_cbl and settings.get("cbl_auto_update", True):
        cbl_result = cbl_updater.check_and_update_cbl(auto_apply=False)
    else:
        cbl_updater.ensure_offline_cbl()

    installed_ver = settings.get("installed_version")
    installed_edition = settings.get("installed_edition")
    auto_update_mc = settings.get("auto_update_game", True)
    mc_updated = False
    license_mode = settings.get("license_mode", "trial")
    has_local_exe = (CONTENT / "Minecraft.Windows.exe").is_file()

    info(f"Checking Minecraft ({ed}) version catalogue...")
    try:
        catalogue = games.list_versions(ed)
        newest = catalogue[0]["version"] if catalogue else None
    except Exception as exc:
        warn(f"Offline or unreachable build list ({exc}); checking local install.")
        newest = None

    requested_ver = version if version and version != "latest" else None
    needs_install = (not installed_ver) or (not has_local_exe)
    edition_changed = bool(installed_edition and installed_edition != ed)
    wants_different = bool(requested_ver and (requested_ver != installed_ver or edition_changed))
    has_newer = bool(
        newest
        and installed_ver
        and xodus.version_key(newest) > xodus.version_key(installed_ver)
    )

    if (
        needs_install
        or edition_changed
        or wants_different
        or (not requested_ver and auto_update_mc and has_newer)
    ):
        target_ver = requested_ver or newest
        info(
            f"Downloading Minecraft ({ed} {target_ver or 'latest'}) "
            f"to {GAMES} (Content -> {CONTENT})..."
        )
        res = games.install_game(ed, version=target_ver, allow_trial=trial_ok, on_line=on_line)
        installed_ver = res["version"]
        license_mode = res["license_mode"]
        mc_updated = True
    else:
        info(f"Using installed Minecraft ({ed} {installed_ver}).")

    # Always run cbl.sh on every launch
    cbl_result["applied"] = cbl_updater.run_cbl_script()

    info("Checking GDKRuntime & umu-launcher...")
    ensure_winegdk()
    ensure_umu()
    if CONTENT.is_dir():
        install_gdk_xbox_dlls(CONTENT)

    ok(f"FREEBEL Launcher ready ({ed} {installed_ver or 'uninstalled'} · {license_mode}).")
    return {
        "edition": ed,
        "version": installed_ver,
        "license_mode": license_mode,
        "mc_updated": mc_updated,
        "cbl": cbl_result,
    }
