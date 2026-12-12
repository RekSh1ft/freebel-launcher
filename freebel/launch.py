"""freebel.launch — run Minecraft Bedrock via GDKRuntime, Xodus, umu-run, and Discord presence."""

import math
import os
import platform
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from . import auth, cbl_updater, discord, gamesetup, gpus, mods, stats, xodus
from .config import CACHE, CONTENT, DATA, DISCORD_APP_ID, LOGS, PFX, WINEGDK_REG, WINEGDK_OUT
from .gameinput import builtin_gameinput_override, install_gameinput
from .log import FreebelError, emit_progress, info, ok, warn
from .util import load_settings
from .wine_registry import (
    force_kill_prefix_procs,
    prefix_processes,
    reg_delete,
    stop_prefix_procs,
    update_prefix_registry,
    wine_apply_winegdk_prereqs,
)
from .winegdk import (
    activate_vkd3d_variant,
    ensure_openssl_xcurl_set,
    ensure_umu,
    ensure_winegdk,
    install_gdk_xbox_dlls,
    repair_prefix_user32,
    seed_cryptbase,
)

_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_VK_FOUND_RE = re.compile(r"Found device:\s*(.+)", re.I)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROC: Optional[subprocess.Popen] = None
_ACTIVE_ENV: Optional[dict[str, str]] = None
_STOP_EVENT = threading.Event()
_FORCE_STOP_EVENT = threading.Event()
_STOPPED_BY_USER = False


def reset_stop_state() -> None:
    """Clear stop/emergency-kill flags before starting a new launch pipeline."""
    global _STOPPED_BY_USER
    with _ACTIVE_LOCK:
        _STOP_EVENT.clear()
        _FORCE_STOP_EVENT.clear()
        _STOPPED_BY_USER = False


def is_stop_requested() -> bool:
    return _STOP_EVENT.is_set()


def was_stopped_by_user() -> bool:
    return _STOPPED_BY_USER


def _run_wineserver_kill(sig_arg: str, env_override: Optional[dict[str, str]] = None) -> None:
    for cand in (
        WINEGDK_OUT / "files" / "bin" / "wineserver",
        WINEGDK_OUT / "bin" / "wineserver",
    ):
        if cand.is_file():
            env = dict(env_override) if env_override else os.environ.copy()
            env["WINEPREFIX"] = str(PFX)
            try:
                subprocess.run(
                    [str(cand), sig_arg],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                )
            except Exception:
                pass
            return


def request_stop(force: bool = False) -> dict[str, object]:
    """Send a graceful stop (SIGTERM) or Emergency Stop (SIGKILL) to the active game."""
    global _STOPPED_BY_USER
    with _ACTIVE_LOCK:
        _STOP_EVENT.set()
        _STOPPED_BY_USER = True
        if force:
            _FORCE_STOP_EVENT.set()
        proc = _ACTIVE_PROC
        proc_env = _ACTIVE_ENV

    killed_pids = 0
    if force:
        warn("EMERGENCY STOP: Forcefully killing Minecraft and Wine/GDK processes...")
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                killed_pids += 1
            except OSError:
                try:
                    proc.kill()
                    killed_pids += 1
                except OSError:
                    pass
        killed_pids += force_kill_prefix_procs(PFX)
        _run_wineserver_kill("-k9", proc_env)
        return {"ok": True, "force": True, "killed": killed_pids}

    info("Sending graceful stop signal to Minecraft...")
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            killed_pids += 1
        except OSError:
            try:
                proc.terminate()
                killed_pids += 1
            except OSError:
                pass
    for pid in prefix_processes(PFX):
        try:
            os.kill(pid, signal.SIGTERM)
            killed_pids += 1
        except OSError:
            pass
    _run_wineserver_kill("-k15", proc_env)
    return {"ok": True, "force": False, "signaled": killed_pids}


def ntsync_status() -> tuple[bool, str]:
    """Return (available, human_summary) for Linux /dev/ntsync fast sync."""
    if Path("/dev/ntsync").exists():
        return True, "OK (/dev/ntsync)"
    rel = platform.release() or "unknown"
    modinfo = shutil.which("modinfo") or ("/sbin/modinfo" if Path("/sbin/modinfo").is_file() else "")
    if modinfo:
        try:
            res = subprocess.run(
                [modinfo, "-n", "ntsync"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            if res.returncode == 0:
                return (
                    False,
                    f"Slow (/dev/ntsync unloaded on {rel} — run 'sudo modprobe ntsync')",
                )
        except Exception:
            pass
    return (
        False,
        f"Slow (kernel {rel} lacks /dev/ntsync; Linux 6.14+ / Mint HWE recommended)",
    )


def _package_cache_dir(settings: dict) -> Optional[Path]:
    if (CONTENT / xodus.PACKAGE_CACHE).is_file():
        return CONTENT
    game_dir = Path(str(settings.get("game_dir") or ""))
    if game_dir.is_dir():
        if (game_dir / xodus.PACKAGE_CACHE).is_file():
            return game_dir
        if (game_dir / "Content" / xodus.PACKAGE_CACHE).is_file():
            return game_dir / "Content"
    return None


def _steam_compat_dir() -> Path:
    if "FLATPAK_ID" not in os.environ and not Path("/.flatpak-info").is_file():
        host_steam = Path.home() / ".steam/steam"
        if host_steam.is_dir():
            return host_steam
    fallback = DATA / "steamcompat"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _seed_ca_bundle() -> None:
    cacert = CACHE / "cacert.pem"
    candidates = [cacert] if cacert.is_file() else []
    candidates.extend([
        Path("/etc/ssl/certs/ca-certificates.crt"),
        Path("/etc/pki/tls/certs/ca-bundle.crt"),
        Path("/etc/ssl/cert.pem"),
    ])
    for candidate in candidates:
        if candidate.is_file():
            for base in (CONTENT, CONTENT.parent):
                dst = base / "etc" / "ssl" / "certs" / "ca-bundle.crt"
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, dst)
            break


def _bump_stack_reserve(exe: Path, min_reserve: int = 16 * 1024 * 1024) -> None:
    try:
        with exe.open("r+b") as f:
            if f.read(2) != b"MZ":
                return
            f.seek(0x3C)
            pe_off = struct.unpack("<I", f.read(4))[0]
            f.seek(pe_off)
            if f.read(4) != b"PE\x00\x00":
                return
            opt_off = pe_off + 24
            f.seek(opt_off)
            if struct.unpack("<H", f.read(2))[0] != 0x20B:
                return
            stack_off = opt_off + 72
            f.seek(stack_off)
            cur = struct.unpack("<Q", f.read(8))[0]
            if cur < min_reserve:
                f.seek(stack_off)
                f.write(struct.pack("<Q", min_reserve))
    except OSError:
        pass


def _host_python(appdir: str) -> str:
    if appdir:
        for d in os.environ.get("PATH", "").split(":"):
            if not d or d.startswith(appdir):
                continue
            cand = Path(d) / "python3"
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        if Path("/usr/bin/python3").is_file():
            return "/usr/bin/python3"
    return shutil.which("python3") or sys.executable


def _prefix_ready(prefix: Path) -> bool:
    if not (prefix / "drive_c/windows/system32").is_dir():
        return False
    for reg in ("system.reg", "user.reg"):
        try:
            with (prefix / reg).open("rb") as h:
                if not h.read(64).startswith(b"WINE REGISTRY Version "):
                    return False
        except OSError:
            return False
    return True


def _boot_prefix_if_needed(
    umu_python: str,
    umu_run: Path,
    winegdk_dir: Path,
    prefix: Path,
    base_env: dict[str, str],
) -> None:
    prefix.mkdir(parents=True, exist_ok=True)
    seed_cryptbase(winegdk_dir, prefix)
    if _prefix_ready(prefix):
        stop_prefix_procs(prefix, grace=4.0)
        repair_prefix_user32(winegdk_dir, prefix)
        return

    info("Initializing GDKRuntime prefix (first run)...")
    emit_progress(0.0, "Initializing runtime prefix...", 0, 0, True)
    boot_env = dict(base_env)
    boot_env.pop("DISPLAY", None)
    boot_env.pop("WAYLAND_DISPLAY", None)
    boot_env.pop("XAUTHORITY", None)
    boot_env["SDL_VIDEODRIVER"] = "dummy"
    boot_env["WINEDLLOVERRIDES"] = "cryptbase=n,b;winevulkan=;dxgi=;d3d11=;d3d12="
    try:
        res = subprocess.run(
            [umu_python, str(umu_run), "wineboot", "-u"],
            env=boot_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=300,
        )
        for line in (res.stdout or "").splitlines():
            clean = line.strip()
            if clean:
                info(clean)
        stop_prefix_procs(prefix, grace=5.0)
        seed_cryptbase(winegdk_dir, prefix)
        repair_prefix_user32(winegdk_dir, prefix)
        if res.returncode != 0:
            warn(f"Prefix initialization exited with code {res.returncode}; attempting launch anyway.")
    except Exception as exc:
        warn(f"Prefix initialization warning: {exc}")


def find_options_files(prefix: Path) -> list[Path]:
    """Locate Minecraft Bedrock options.txt files inside the WineGDK prefix."""
    users_dir = prefix / "drive_c" / "users"
    if not users_dir.is_dir():
        return []
    found: list[Path] = []
    for cand in users_dir.rglob("options.txt"):
        parts_low = [p.lower() for p in cand.parts]
        if "minecraftpe" in parts_low and any("minecraft" in p for p in parts_low):
            found.append(cand)
    return sorted(found)


def _detect_refresh_hz() -> int:
    """Return highest connected display refresh rate (rounded up), defaulting to 60."""
    xrandr = shutil.which("xrandr")
    if xrandr and os.environ.get("DISPLAY"):
        try:
            out = subprocess.check_output(
                [xrandr, "--current"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            rates = [float(m.group(1)) for m in re.finditer(r"(\d+(?:\.\d+)?)\s*\*", out)]
            if rates:
                return max(30, min(360, math.ceil(max(rates))))
        except Exception:
            pass
    return 60


def tune_game_options(prefix: Path, fast_graphics: bool = True) -> int:
    """Disable Wine spin-loop frame limiter / VSync and optionally disable heavy Vibrant Visuals / MSAA."""
    tuned = 0
    for opt_path in find_options_files(prefix):
        try:
            text = opt_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lines = text.splitlines()
        out: list[str] = []
        changed = False
        seen_vsync = False
        seen_max_fps = False
        seen_gfx_mode = False
        seen_msaa = False
        for line in lines:
            if line.startswith("gfx_vsync:"):
                seen_vsync = True
                if line != "gfx_vsync:0":
                    out.append("gfx_vsync:0")
                    changed = True
                    continue
            elif line.startswith("gfx_max_framerate:"):
                seen_max_fps = True
                if line != "gfx_max_framerate:0":
                    out.append("gfx_max_framerate:0")
                    changed = True
                    continue
            elif fast_graphics and line.startswith("graphics_mode:"):
                seen_gfx_mode = True
                try:
                    mode_val = int(line.split(":", 1)[1].strip())
                except ValueError:
                    mode_val = 2
                if mode_val >= 2:
                    out.append("graphics_mode:1")
                    changed = True
                    continue
            elif fast_graphics and line.startswith("gfx_msaa:"):
                seen_msaa = True
                try:
                    msaa_val = int(line.split(":", 1)[1].strip())
                except ValueError:
                    msaa_val = 4
                if msaa_val > 1:
                    out.append("gfx_msaa:1")
                    changed = True
                    continue
            elif fast_graphics and line.startswith("gfx_texel_aa:"):
                if line != "gfx_texel_aa:0":
                    out.append("gfx_texel_aa:0")
                    changed = True
                    continue
            elif fast_graphics and line.startswith("gfx_fancyskies:"):
                if line != "gfx_fancyskies:0":
                    out.append("gfx_fancyskies:0")
                    changed = True
                    continue
            elif line.startswith("gfx_viewdistance:"):
                try:
                    chunks = int(line.split(":", 1)[1].strip())
                    if fast_graphics and chunks > 16:
                        out.append("gfx_viewdistance:16")
                        changed = True
                        continue
                    if chunks > 32:
                        info(f"Render distance is {chunks} chunks in options.txt — lowering in Video Settings improves FPS.")
                except ValueError:
                    pass
            out.append(line)
        if not seen_vsync:
            out.append("gfx_vsync:0")
            changed = True
        if not seen_max_fps:
            out.append("gfx_max_framerate:0")
            changed = True
        if fast_graphics and not seen_gfx_mode:
            out.append("graphics_mode:1")
            changed = True
        if fast_graphics and not seen_msaa:
            out.append("gfx_msaa:1")
            changed = True
        if changed:
            try:
                opt_path.write_text("\n".join(out) + ("\n" if out else ""), encoding="utf-8")
                tuned += 1
            except OSError:
                pass
    if tuned:
        mode_note = " + Fast Graphics (Fancy lighting, MSAA off)" if fast_graphics else ""
        info(f"Tuned graphics options (vsync off, uncapped Wine loop{mode_note}) in {tuned} profile(s).")
    return tuned


def launch_game(
    edition_id: Optional[str] = None,
    skip_update: bool = False,
    skip_cbl: bool = False,
    on_gpu: Optional[Callable[[str], None]] = None,
) -> int:
    settings = load_settings()
    if not skip_update:
        sync_info = gamesetup.startup_sync(edition_id=edition_id, skip_cbl=skip_cbl)
    else:
        if not skip_cbl:
            cbl_updater.check_and_update_cbl(auto_apply=True)
        sync_info = {
            "edition": edition_id or settings.get("edition", "release"),
            "version": settings.get("installed_version", "latest"),
            "license_mode": settings.get("license_mode", "trial"),
        }

    if _STOP_EVENT.is_set():
        info("Launch stopped by user.")
        return 0

    winegdk_dir = ensure_winegdk()
    activate_vkd3d_variant(winegdk_dir)
    umu_run = ensure_umu()
    exe = CONTENT / "Minecraft.Windows.exe"
    if not exe.is_file():
        raise FreebelError(f"Minecraft executable not found at {exe}. Run setup/download first.")

    # Ensure OpenSSL XCurl + cacert.pem + libHttpClient XCurl gate patch before launching
    ensure_openssl_xcurl_set()
    install_gdk_xbox_dlls(CONTENT)
    _seed_ca_bundle()

    dxvk_cache = DATA / "cache" / "dxvk"
    vkd3d_cache = DATA / "cache" / "vkd3d"
    dxvk_cache.mkdir(parents=True, exist_ok=True)
    vkd3d_cache.mkdir(parents=True, exist_ok=True)

    # Build clean environment for umu-run + GDKRuntime
    env = os.environ.copy()
    restore_env = {
        "HOME": env.get("HOME"),
        "XDG_DATA_HOME": env.get("XDG_DATA_HOME"),
        "XDG_CACHE_HOME": env.get("XDG_CACHE_HOME"),
        "XDG_STATE_HOME": env.get("XDG_STATE_HOME"),
    }

    env["PROTONPATH"] = str(winegdk_dir)
    env["PROTON_USE_WOW64"] = "1"
    env["PROTON_VERB"] = "run"
    env["PROTON_ENABLE_WAYLAND"] = "0"
    env["PROTON_PREFER_SDL"] = "1"
    if env.get("WAYLAND_DISPLAY"):
        env["WINE_DISABLE_VULKAN_OPWR"] = "1"
    if str(settings.get("renderer") or "auto").strip().lower() == "opengl":
        env["PROTON_USE_WINED3D"] = "1"
        info("Using Legacy Compatibility Renderer (OpenGL / WineD3D).")
    env["WINEPREFIX"] = str(PFX)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(_steam_compat_dir())
    env["UMU_FOLDERS_PATH"] = str(DATA)
    env["UMU_RUNTIME_UPDATE"] = "0"
    env["GAMEID"] = "umu-default"
    env["UMU_LOG"] = "1"
    env["WINEDEBUG"] = "-all"
    env["VKD3D_CONFIG"] = "force_raw_va_cbv"
    env["VKD3D_DEBUG"] = "info"
    env["MICROSOFT_WINDOWSAPPRUNTIME_BOOTSTRAP_INITIALIZE_SHOWUI"] = "0"
    env["MICROSOFT_WINDOWSAPPRUNTIME_BOOTSTRAP_INITIALIZE_FAILFAST"] = "0"
    env["MICROSOFT_WINDOWSAPPRUNTIME_DEPLOYMENT_INITIALIZE_ONERRORSHOWUI"] = "0"
    env.pop("GNUTLS_SYSTEM_PRIORITY_FILE", None)
    env.pop("GNUTLS_SYSTEM_PRIORITY_FAIL_ON_INVALID", None)

    env["DXVK_STATE_CACHE_PATH"] = str(dxvk_cache)
    env["VKD3D_SHADER_CACHE_PATH"] = str(vkd3d_cache)

    if env.get("DISPLAY"):
        for cand in (
            env.get("XAUTHORITY"),
            str(Path.home() / ".Xauthority"),
            f"/run/user/{os.getuid()}/.mutter-Xwaylandauth.0",
        ):
            if cand and Path(cand).is_file():
                env["XAUTHORITY"] = cand
                break

    # Apply cbl.env written by cbl.sh (dropping legacy no_upload_hvv / obsolete sync flags)
    cbl_env_file = DATA / "cbl" / "cbl.env"
    if cbl_env_file.is_file():
        for line in cbl_env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in ("WINEFSYNC", "WINEESYNC"):
                continue
            if k == "VKD3D_CONFIG" and v:
                opts = [
                    o.strip()
                    for o in v.replace(";", ",").split(",")
                    if o.strip() and o.strip() != "no_upload_hvv"
                ]
                if "force_raw_va_cbv" not in opts:
                    opts.insert(0, "force_raw_va_cbv")
                env[k] = ",".join(opts)
            else:
                env[k] = v

    # Select discrete GPU automatically (or honour user's choice in Settings)
    gpu_list = gpus.list_gpus()
    selected_gpu = gpus.apply_gpu_choice(env, settings, gpus=gpu_list)
    if selected_gpu is not None:
        gpu_label = f"{selected_gpu.name} ({selected_gpu.driver or 'drm'})"
        info(f"Graphics card: {gpu_label}")
        if on_gpu is not None:
            on_gpu(gpu_label)
    driver_warn = gpus.diagnose_gpu_driver(gpu_list, selected_gpu)
    if driver_warn:
        warn(driver_warn)

    ntsync_ok, ntsync_msg = ntsync_status()
    if ntsync_ok:
        ok(f"Wine synchronization: {ntsync_msg}")
    else:
        warn(
            f"Performance notice: {ntsync_msg}. Without /dev/ntsync, Wine 11 serializes worker threads across wineserver."
        )

    # Strip AppImage PYTHONHOME / bundled python LD_LIBRARY_PATH so umu-run/Proton use host/runtime libs
    env.pop("PYTHONHOME", None)
    appdir = env.get("APPDIR", "")
    if appdir and "LD_LIBRARY_PATH" in env:
        cleaned = [p for p in env["LD_LIBRARY_PATH"].split(":") if p and not p.startswith(appdir)]
        if cleaned:
            env["LD_LIBRARY_PATH"] = ":".join(cleaned)
        else:
            env.pop("LD_LIBRARY_PATH", None)

    if _STOP_EVENT.is_set():
        info("Launch stopped by user.")
        return 0

    umu_python = _host_python(appdir)
    _boot_prefix_if_needed(umu_python, umu_run, winegdk_dir, PFX, env)

    fast_gfx = bool(settings.get("fast_graphics", True))
    is_opengl = str(settings.get("renderer") or "auto").strip().lower() == "opengl"
    if not is_opengl and not env.get("VKD3D_FRAME_RATE"):
        hz = _detect_refresh_hz()
        env["VKD3D_FRAME_RATE"] = str(hz)
        info(f"VKD3D frame pacing: {hz} FPS (sleep-based limiter).")

    # Apply critical offline prefix prerequisites & GameInput BEFORE launch (fixes 39% loading hang)
    stop_prefix_procs(PFX, grace=4.0)
    seed_cryptbase(winegdk_dir, PFX)
    wine_apply_winegdk_prereqs(PFX)
    install_gameinput(PFX, CONTENT)
    tune_game_options(PFX, fast_graphics=fast_gfx)

    # Sync Microsoft / Xbox Live session into prefix (prevents Llama 0x80070002)
    if auth.msa_signed_in():
        preauth = auth.prepare_xbox_session(PFX)
        if preauth is not None:
            env["WINEGDK_PREAUTH_DEVICE"] = "Z:" + str(preauth).replace("/", "\\")
            ok(f"Xbox Live session ready ({auth.msa_gamertag() or 'signed in'}).")
        else:
            detail = auth.last_preauth_error() or (
                "Xbox Live pre-auth failed — sign out and sign in again under Settings -> Microsoft Account."
            )
            warn(detail)
    else:
        try:
            if (PFX / "system.reg").is_file():
                update_prefix_registry(PFX, machine=[reg_delete(WINEGDK_REG, "RefreshToken")])
        except Exception:
            pass
        warn("No Microsoft Xbox Live account linked — starting offline (Error Code: Llama if online servers/profiles requested).")

    overrides = [
        "cryptbase=n,b",
        "vrclient=",
        "vrclient_x64=",
        "openvr_api=",
        "wineopenxr=",
        "amd_ags_x64=",
    ]
    gi_override = builtin_gameinput_override(PFX)
    if gi_override:
        overrides.append(gi_override)
    if env.get("WINEDLLOVERRIDES"):
        overrides.append(env["WINEDLLOVERRIDES"])
    env["WINEDLLOVERRIDES"] = ";".join(overrides)

    base_cmd = [umu_python, str(umu_run), str(exe)]

    if xodus.exe_is_encrypted(exe):
        pkg_dir = _package_cache_dir(settings)
        if pkg_dir is None:
            raise FreebelError(
                f"Minecraft executable is encrypted and {xodus.PACKAGE_CACHE} is missing. "
                "Remove the installed folder and re-download via PLAY."
            )
        cmd = xodus.wrap_encrypted_launch(
            base_cmd,
            pkg_dir,
            DATA / "work",
            restore_env=restore_env,
            interpreter=umu_python,
        )
        env.update(xodus.xodus_env())
    else:
        _bump_stack_reserve(exe)
        cmd = base_cmd

    if settings.get("mangohud_enabled", False) and shutil.which("mangohud"):
        cmd = ["mangohud"] + cmd
        info("MangoHud overlay enabled (mangohud).")

    if _STOP_EVENT.is_set():
        info("Launch stopped by user.")
        return 0

    rpc = None
    if settings.get("discord_rpc_enabled", True):
        custom_rpc_id = str(settings.get("discord_app_id") or "").strip()
        rpc = discord.DiscordPresence(
            app_id=custom_rpc_id or DISCORD_APP_ID,
            edition_id=sync_info["edition"],
            version=str(sync_info["version"] or "latest"),
            license_mode=str(sync_info["license_mode"] or "trial"),
            custom_app_id=custom_rpc_id,
        )
        rpc.start()

    try:
        mods.ensure_mods_symlink(sync_info["edition"])
    except Exception:
        pass

    info(f"Launching Minecraft ({sync_info['edition']})...")
    emit_progress(0.0, "Starting Minecraft...", 0, 0, False)
    LOGS.mkdir(parents=True, exist_ok=True)
    stats.begin_session(sync_info["edition"], str(sync_info["version"] or "latest"))
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=str(CONTENT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        with _ACTIVE_LOCK:
            globals()["_ACTIVE_PROC"] = proc
            globals()["_ACTIVE_ENV"] = env

        if _STOP_EVENT.is_set():
            request_stop(force=_FORCE_STOP_EVENT.is_set())

        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        buf = b""
        marked_running = False
        vk_devices: list[str] = []
        hw_device_reported = False

        with (LOGS / "minecraft.log").open("w", encoding="utf-8", errors="replace") as mlog:
            def handle_line(raw_line: str) -> None:
                nonlocal marked_running, hw_device_reported
                line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw_line).strip()
                if not line:
                    return
                mlog.write(line + "\n")
                mlog.flush()
                low = line.lower()

                m_found = _VK_FOUND_RE.search(line)
                if m_found:
                    dev_name = m_found.group(1).strip()
                    if dev_name and dev_name not in vk_devices:
                        vk_devices.append(dev_name)
                        if "llvmpipe" not in dev_name.lower() and not hw_device_reported:
                            hw_device_reported = True
                            if on_gpu is not None:
                                on_gpu(f"Vulkan: {dev_name}")
                        elif "llvmpipe" in dev_name.lower() and not hw_device_reported:
                            warn(
                                "Vulkan enumerated CPU software rendering (llvmpipe) — FPS will be very low! "
                                "Install GPU Vulkan drivers or enable Legacy Renderer (OpenGL) in Settings."
                            )
                            if on_gpu is not None:
                                on_gpu("CPU software rendering (llvmpipe) — check GPU Vulkan drivers")
                elif "selected device:" in low:
                    dev_name = line.split(":", 2)[-1].strip()
                    if dev_name and on_gpu is not None:
                        on_gpu(f"Vulkan: {dev_name}")
                elif "does not support vulkan 1.3" in low or "vulkan 1.3 capable setup is required" in low:
                    warn(
                        "Your GPU driver lacks Vulkan 1.3 — enable Legacy Renderer (OpenGL) in Settings for better compatibility."
                    )

                m = _PCT_RE.search(line)
                if m and ("umu" in low or "download" in low or "extract" in low):
                    emit_progress(float(m.group(1)), "Setting up runtime", 0, 0, True)
                info(line)
                if not marked_running and (
                    "proton:" in low
                    or "vkd3d-proton" in low
                    or "found device:" in low
                    or "starting gdkruntime" in low
                ):
                    marked_running = True
                    emit_progress(0.0, "", 0, 0, False)
                    info("Minecraft process started.")

            while True:
                ready, _, _ = select.select([fd], [], [], 0.25)
                if not ready:
                    if (_FORCE_STOP_EVENT.is_set() or _STOP_EVENT.is_set()) and proc.poll() is not None:
                        break
                    continue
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
                    handle_line(part.decode("utf-8", errors="replace"))
            if buf:
                handle_line(buf.decode("utf-8", errors="replace"))

        code = proc.wait()
        if _STOPPED_BY_USER:
            info("Minecraft stopped by user.")
        else:
            ok(f"Minecraft exited with code {code}.")
        return code
    finally:
        with _ACTIVE_LOCK:
            globals()["_ACTIVE_PROC"] = None
            globals()["_ACTIVE_ENV"] = None
        try:
            mods.ensure_mods_symlink(sync_info["edition"])
        except Exception:
            pass
        stats.end_session(edition=sync_info["edition"], version=str(sync_info["version"] or "latest"))
        emit_progress(0.0, "", 0, 0, False)
        if rpc is not None:
            rpc.stop()
