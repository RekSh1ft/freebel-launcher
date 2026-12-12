#!/usr/bin/env bash
# FREEBEL Launcher — Linux Installer
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/freebel-launcher"
BIN_DIR="$HOME/.local/bin"
ICON_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

echo "Installing FREEBEL Launcher to $DATA_DIR..."

has_lib() {
  local lib="$1"
  if command -v ldconfig &>/dev/null && ldconfig -p 2>/dev/null | grep -q "$lib"; then
    return 0
  fi
  for dir in /usr/lib /usr/lib64 /usr/lib/x86_64-linux-gnu /lib /lib64 /lib/x86_64-linux-gnu /usr/local/lib; do
    if [[ -f "$dir/$lib" || -L "$dir/$lib" ]]; then
      return 0
    fi
  done
  return 1
}

# Check for libwebkit2gtk-4.1.so.0 required by Xodus & Microsoft Store sign-in
if ! has_lib "libwebkit2gtk-4.1.so.0"; then
  echo "[!] libwebkit2gtk-4.1.so.0 is missing (required for Xodus & Microsoft Store sign-in)."
  SUDO_CMD=""
  if [[ ${EUID:-$(id -u)} -eq 0 ]]; then
    SUDO_CMD=""
  elif command -v sudo &>/dev/null; then
    SUDO_CMD="sudo"
  fi

  if command -v apt-get &>/dev/null; then
    echo "[*] Detected Debian/Ubuntu/Mint. Installing libwebkit2gtk-4.1-0..."
    $SUDO_CMD apt-get update -qq && $SUDO_CMD apt-get install -y libwebkit2gtk-4.1-0 || true
  elif command -v pacman &>/dev/null; then
    echo "[*] Detected Arch Linux/Manjaro. Installing webkit2gtk-4.1..."
    $SUDO_CMD pacman -S --needed --noconfirm webkit2gtk-4.1 || true
  elif command -v dnf &>/dev/null; then
    echo "[*] Detected Fedora. Installing webkit2gtk4.1..."
    $SUDO_CMD dnf install -y webkit2gtk4.1 || true
  elif command -v zypper &>/dev/null; then
    echo "[*] Detected openSUSE. Installing libwebkit2gtk-4_1-0..."
    $SUDO_CMD zypper install -y libwebkit2gtk-4_1-0 || true
  fi

  if ! has_lib "libwebkit2gtk-4.1.so.0"; then
    echo ""
    echo "===================================================================="
    echo "  WARNING: libwebkit2gtk-4.1.so.0 could not be installed automatically."
    echo "  Microsoft Store downloading requires this library."
    echo "  Please run this in terminal:"
    echo "    Ubuntu / Debian / Linux Mint:  sudo apt install -y libwebkit2gtk-4.1-0"
    echo "    Arch Linux / Manjaro:          sudo pacman -S --needed webkit2gtk-4.1"
    echo "    Fedora / Nobara:               sudo dnf install -y webkit2gtk4.1"
    echo "===================================================================="
    echo ""
  else
    echo "[OK] libwebkit2gtk-4.1.so.0 installed successfully."
  fi
fi

pkill -f "freebel-launcher" 2>/dev/null || true
pkill -f "freebel\.cli" 2>/dev/null || true
sleep 0.3 || true
mkdir -p "$DATA_DIR/app" "$DATA_DIR/minecraft" "$DATA_DIR/Content" "$DATA_DIR/cbl" "$BIN_DIR" "$ICON_DIR" "$APPS_DIR"

rm -rf "$DATA_DIR/app/freebel" "$DATA_DIR/app/ui" "$DATA_DIR/cache/web-profile"
cp -r "$SCRIPT_DIR/freebel" "$DATA_DIR/app/"
find "$DATA_DIR/app" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

if [[ -d "$SCRIPT_DIR/ui" ]]; then
  cp -r "$SCRIPT_DIR/ui" "$DATA_DIR/app/ui"
elif [[ -f "$SCRIPT_DIR/../dist/index.html" ]]; then
  cp -r "$SCRIPT_DIR/../dist" "$DATA_DIR/app/ui"
fi
cp "$SCRIPT_DIR/freebel-launcher" "$DATA_DIR/app/freebel-launcher"
chmod +x "$DATA_DIR/app/freebel-launcher"
if [[ -f "$SCRIPT_DIR/.bundle-meta.json" ]]; then
  cp "$SCRIPT_DIR/.bundle-meta.json" "$DATA_DIR/app/.bundle-meta.json"
fi

if [[ -f "$SCRIPT_DIR/cbl/cbl.sh" ]]; then
  cp "$SCRIPT_DIR/cbl/cbl.sh" "$DATA_DIR/cbl/cbl.sh"
  chmod +x "$DATA_DIR/cbl/cbl.sh"
fi
if [[ -f "$SCRIPT_DIR/cbl/version.json" ]]; then
  python3 -c "import json; print(json.load(open('$SCRIPT_DIR/cbl/version.json'))['version'])" > "$DATA_DIR/cbl/cbl.version" || echo "1.2.2" > "$DATA_DIR/cbl/cbl.version"
fi

if [[ -f "$SCRIPT_DIR/data/freebel-launcher.png" ]]; then
  mkdir -p "$DATA_DIR/app/data"
  cp "$SCRIPT_DIR/data/freebel-launcher.png" "$DATA_DIR/app/data/freebel-launcher.png"
  cp "$SCRIPT_DIR/data/freebel-launcher.png" "$ICON_DIR/freebel-launcher.png"
fi

ln -sf "$DATA_DIR/app/freebel-launcher" "$BIN_DIR/freebel-launcher"
cp "$SCRIPT_DIR/freebel-launcher.desktop" "$APPS_DIR/freebel-launcher.desktop"
sed -i "s|^Exec=.*|Exec=$DATA_DIR/app/freebel-launcher|" "$APPS_DIR/freebel-launcher.desktop"

echo "FREEBEL Launcher installed!"
echo "  App path:      $DATA_DIR/app/freebel-launcher"
echo "  Minecraft dir: $DATA_DIR/minecraft"
echo "  Content dir:   $DATA_DIR/Content"
echo "Run '$DATA_DIR/app/freebel-launcher' (or FREEBEL Launcher from your menu)."
