"""freebel.gui — HTML UI desktop launcher (GTK WebKit2 / Chromium App / Browser)."""

import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path

from . import webui
from .config import CACHE, PRETTY
from .log import info, warn


def _icon_path() -> Path | None:
    candidates = [
        Path(__file__).resolve().parent.parent / "data" / "freebel-launcher.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "freebel-launcher.png",
    ]
    for icon in candidates:
        if icon.is_file():
            return icon
    return None


def _run_webkit_window(url: str) -> bool:
    """Try opening the HTML UI inside a native GTK3 + WebKit2 desktop window."""
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        try:
            gi.require_version("WebKit2", "4.1")
        except ValueError:
            gi.require_version("WebKit2", "4.0")

        from gi.repository import Gdk, Gtk, WebKit2  # type: ignore
    except Exception:
        return False

    win = Gtk.Window(title=PRETTY)
    win.set_default_size(1020, 660)
    win.set_position(Gtk.WindowPosition.CENTER)

    icon = _icon_path()
    if icon is not None:
        try:
            win.set_icon_from_file(str(icon))
        except Exception:
            pass

    view = WebKit2.WebView()
    try:
        bg = Gdk.RGBA(0.051, 0.059, 0.078, 1.0)
        view.set_background_color(bg)
    except Exception:
        pass

    settings = view.get_settings()
    settings.set_enable_developer_extras(False)
    try:
        settings.set_enable_write_console_messages_to_stdout(True)
    except Exception:
        pass

    def _on_load_failed(wv, load_event, failing_uri, error):
        msg = getattr(error, "message", str(error))
        warn(f"WebKit load notice on {failing_uri}: {msg}")
        return False

    try:
        view.connect("load-failed", _on_load_failed)
    except Exception:
        pass

    view.load_uri(url)

    win.add(view)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()
    return True


def _run_chromium_app(url: str) -> bool:
    """Open the HTML UI in a standalone frameless Chromium/Chrome/Edge app window."""
    browsers = (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "brave-browser",
        "microsoft-edge",
        "vivaldi-stable",
    )
    exe = None
    for name in browsers:
        found = shutil.which(name)
        if found:
            exe = found
            break
    if not exe:
        return False

    profile_dir = CACHE / "web-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--app={url}",
        "--class=freebel-launcher",
        "--window-size=1020,660",
        "--disk-cache-size=1",
        f"--user-data-dir={profile_dir}",
    ]
    info(f"Opening HTML UI app window with {Path(exe).name}...")
    proc = subprocess.Popen(cmd)
    proc.wait()
    return True


def run_gui() -> int:
    ui_index = webui._ui_root() / "index.html"
    if not ui_index.is_file():
        warn(f"HTML UI not found at {ui_index}; make sure ui/ is bundled.")

    server, port = webui.start_server()
    url = f"http://127.0.0.1:{port}/?v={int(time.time())}"
    try:
        if _run_webkit_window(url):
            return 0
        if _run_chromium_app(url):
            return 0

        info(f"Opening {PRETTY} HTML UI in your browser at {url}...")
        webbrowser.open(url)
        stop = threading.Event()
        try:
            stop.wait()
        except KeyboardInterrupt:
            pass
        return 0
    finally:
        server.shutdown()
        server.server_close()
