"""freebel.cli — CLI interface for FREEBEL Launcher."""

import argparse
import sys

from . import auth, cbl_updater, gamesetup, launch, self_update, xodus
from .config import CONTENT, GAMES, PRETTY, VERSION
from .log import FreebelError, info
from .util import load_settings, save_settings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="freebel-launcher", description=PRETTY)
    parser.add_argument("--version", action="version", version=f"{PRETTY} {VERSION}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("gui", help="Open the FREEBEL Launcher desktop window (default)")
    p_launch = sub.add_parser("launch", help="Auto-update MCBE & cbl.sh, then launch Minecraft")
    p_launch.add_argument("--edition", choices=["release", "preview"], default=None)
    p_launch.add_argument("--skip-update", action="store_true")

    p_update = sub.add_parser("update", help="Check and apply CBL + Minecraft Bedrock updates")
    p_update.add_argument("--edition", choices=["release", "preview"], default=None)

    sub.add_parser("cbl-check", help="Check CBL_SERVER_URL in config.py for a newer cbl.sh zip")

    sub.add_parser("login", help="Sign in with Microsoft Store account (optional; Trial works without)")
    sub.add_parser("xbox-login", help="Sign in with Microsoft Xbox Live account (fixes Error Code: Llama)")

    sub.add_parser("open-mods", help="Open the com.mojang mods and packs folder in file manager")
    p_import = sub.add_parser("import-pack", help="Import a .mcpack, .mcaddon, or .mcworld file into com.mojang")
    p_import.add_argument("path", help="Path to .mcpack, .mcaddon, or .mcworld file")

    p_self = sub.add_parser("self-update", help="Check for and install FREEBEL Launcher updates")
    p_self.add_argument("--check", action="store_true", help="Only check without installing")

    args = parser.parse_args(argv)
    try:
        if args.command == "open-mods":
            from . import mods
            mods.open_mods_folder()
            print(f"Mods & packs folder: {mods.ensure_mods_symlink()}")
            return 0
        if args.command == "import-pack":
            from . import mods
            from pathlib import Path
            res = mods.import_pack(Path(args.path))
            for item in res.get("imported", []):
                print(f"[OK] Imported: {item}")
            return 0
        if args.command == "launch":
            return launch.launch_game(edition_id=args.edition, skip_update=args.skip_update)
        if args.command == "update":
            gamesetup.startup_sync(edition_id=args.edition)
            return 0
        if args.command == "cbl-check":
            cbl_updater.check_and_update_cbl(auto_apply=True)
            return 0
        if args.command == "login":
            xodus.login()
            return 0
        if args.command == "xbox-login":
            return auth.cli_login()
        if args.command == "self-update":
            res = self_update.check_for_update()
            print(res.get("message") or res.get("state"))
            if not args.check and res.get("updateAvailable"):
                applied = self_update.apply_update()
                print(applied.get("message") or applied.get("state"))
                return 0 if applied.get("state") != "error" else 1
            return 0 if res.get("state") != "error" else 1

        # Default: open GUI (falls back to CLI sync+launch if no display / tkinter)
        from . import gui
        return gui.run_gui()
    except FreebelError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        info("Interrupted by user.")
        return 130
