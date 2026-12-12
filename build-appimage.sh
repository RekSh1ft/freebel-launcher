#!/usr/bin/env bash
# Build FREEBEL-Launcher-x86_64.AppImage on Linux (x86_64) with bundled Python 3.12 + Tkinter.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="$ROOT/dist"
APPDIR="$DIST/FREEBEL_Launcher.AppDir"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/freebel-appimage"
VER="$(grep -m1 '^VERSION = ' "$ROOT/freebel/config.py" | cut -d'"' -f2)"

mkdir -p "$DIST" "$CACHE"
rm -rf "$APPDIR"

mkdir -p \
  "$APPDIR/usr/bin" \
  "$APPDIR/usr/lib/freebel-launcher" \
  "$APPDIR/usr/share/applications" \
  "$APPDIR/usr/share/icons/hicolor/256x256/apps"

# Bundle standalone Python 3.12 with built-in Tcl/Tk so the AppImage never
# depends on host python3-tk packages.
PBS_TAG="20260610"
PBS_PY="3.12.13"
PBS_ASSET="cpython-${PBS_PY}+${PBS_TAG}-x86_64-unknown-linux-gnu-install_only.tar.gz"
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/${PBS_ASSET}"
PBS_SHA256="c218f50baeb2c06a30c2f03db5986b2bad6ab7c8a52faad2d5a59bda0677b93a"
PBS_TARBALL="$CACHE/$PBS_ASSET"

if [[ -f "$PBS_TARBALL" ]]; then
  read -r actual _ < <(sha256sum "$PBS_TARBALL")
  if [[ "$actual" != "$PBS_SHA256" ]]; then
    rm -f "$PBS_TARBALL"
  fi
fi

if [[ ! -f "$PBS_TARBALL" ]]; then
  echo "== Downloading portable Python ${PBS_PY} with Tkinter"
  curl -fL --retry 3 -o "$PBS_TARBALL.part" "$PBS_URL"
  read -r actual _ < <(sha256sum "$PBS_TARBALL.part")
  if [[ "$actual" != "$PBS_SHA256" ]]; then
    rm -f "$PBS_TARBALL.part"
    echo "!! Python tarball SHA-256 mismatch: got $actual, expected $PBS_SHA256" >&2
    exit 1
  fi
  mv -f "$PBS_TARBALL.part" "$PBS_TARBALL"
fi

echo "== Extracting portable Python into AppDir"
tar -C "$APPDIR/usr" -xzf "$PBS_TARBALL"

echo "== Copying FREEBEL Launcher package into AppDir"
cp -r "$ROOT/freebel" "$APPDIR/usr/lib/freebel-launcher/"
if [[ -d "$ROOT/ui" ]]; then
  cp -r "$ROOT/ui" "$APPDIR/usr/lib/freebel-launcher/ui"
elif [[ -f "$ROOT/../dist/index.html" ]]; then
  cp -r "$ROOT/../dist" "$APPDIR/usr/lib/freebel-launcher/ui"
fi
cp "$ROOT/freebel-launcher" "$APPDIR/usr/lib/freebel-launcher/freebel-launcher"
chmod +x "$APPDIR/usr/lib/freebel-launcher/freebel-launcher"

if [[ -d "$ROOT/cbl" ]]; then
  cp -r "$ROOT/cbl" "$APPDIR/usr/lib/freebel-launcher/"
  chmod +x "$APPDIR/usr/lib/freebel-launcher/cbl/cbl.sh" || true
fi

if [[ -f "$ROOT/data/freebel-launcher.png" ]]; then
  mkdir -p "$APPDIR/usr/lib/freebel-launcher/data"
  cp "$ROOT/data/freebel-launcher.png" "$APPDIR/usr/lib/freebel-launcher/data/freebel-launcher.png"
  cp "$ROOT/data/freebel-launcher.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/freebel-launcher.png"
  cp "$ROOT/data/freebel-launcher.png" "$APPDIR/freebel-launcher.png"
  ln -sf "freebel-launcher.png" "$APPDIR/.DirIcon"
fi

cp "$ROOT/freebel-launcher.desktop" "$APPDIR/usr/share/applications/freebel-launcher.desktop"
cp "$ROOT/freebel-launcher.desktop" "$APPDIR/freebel-launcher.desktop"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$HERE/usr/lib/freebel-launcher${PYTHONPATH:+:$PYTHONPATH}"

# Prefer host python3 when PyGObject + WebKit2 are installed so the HTML UI
# opens inside a native GTK WebKit2 window.
if command -v python3 >/dev/null 2>&1 && python3 -c "import gi; gi.require_version('Gtk','3.0'); gi.require_version('WebKit2','4.1' if hasattr(gi,'require_version') else '4.0')" >/dev/null 2>&1; then
  exec python3 -m freebel "$@"
elif command -v python3 >/dev/null 2>&1 && python3 -c "import gi; gi.require_version('Gtk','3.0'); gi.require_version('WebKit2','4.0'); from gi.repository import Gtk, WebKit2" >/dev/null 2>&1; then
  exec python3 -m freebel "$@"
fi

if [[ -x "$HERE/usr/python/bin/python3" ]]; then
  export PYTHONHOME="$HERE/usr/python"
  export LD_LIBRARY_PATH="$HERE/usr/python/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  exec "$HERE/usr/python/bin/python3" -m freebel "$@"
fi
exec python3 -m freebel "$@"
EOF
chmod +x "$APPDIR/AppRun"

APPIMAGETOOL="$(command -v appimagetool || true)"
if [[ -z "$APPIMAGETOOL" ]]; then
  APPIMAGETOOL="$CACHE/appimagetool-x86_64.AppImage"
  if [[ ! -x "$APPIMAGETOOL" ]]; then
    echo "== Downloading appimagetool-x86_64.AppImage"
    curl -fL --retry 3 -o "$APPIMAGETOOL.part" \
      "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
    mv -f "$APPIMAGETOOL.part" "$APPIMAGETOOL"
    chmod +x "$APPIMAGETOOL"
  fi
fi

OUT_IMAGE="$DIST/FREEBEL-Launcher-${VER}-x86_64.AppImage"
echo "== Building $OUT_IMAGE"
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "$APPIMAGETOOL" "$APPDIR" "$OUT_IMAGE"
chmod +x "$OUT_IMAGE"

echo "== Done: $OUT_IMAGE"
