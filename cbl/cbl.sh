#!/usr/bin/env bash
# CBL_VERSION=1.2.2
# FREEBEL Launcher — CBL (Client Bedrock Linux) GDKRuntime Optimization Script
# Executed automatically on every launch and updated from CBL_SERVER_URL in freebel/config.py.

set -euo pipefail

FREEBEL_DATA="${FREEBEL_DATA:-$HOME/.local/share/freebel-launcher}"
FREEBEL_MINECRAFT_DIR="${FREEBEL_MINECRAFT_DIR:-$FREEBEL_DATA/minecraft}"
FREEBEL_CONTENT_DIR="${FREEBEL_CONTENT_DIR:-$FREEBEL_DATA/Content}"
WINEPREFIX="${WINEPREFIX:-$FREEBEL_DATA/compatdata/pfx}"
CBL_DIR="$FREEBEL_DATA/cbl"

echo "[cbl.sh] Running cbl.sh..."
mkdir -p "$CBL_DIR" "$FREEBEL_DATA/cache/dxvk" "$FREEBEL_DATA/cache/vkd3d" "$FREEBEL_MINECRAFT_DIR" "$FREEBEL_CONTENT_DIR"

# 1. Persist optimized WineGDK environment flags consumed by freebel.launch
cat > "$CBL_DIR/cbl.env" <<EOF
DXVK_ASYNC=1
DXVK_STATE_CACHE=1
DXVK_STATE_CACHE_PATH=$FREEBEL_DATA/cache/dxvk
VKD3D_SHADER_CACHE_PATH=$FREEBEL_DATA/cache/vkd3d
MESA_SHADER_CACHE_MAX_SIZE=2G
__GL_SHADER_DISK_CACHE=1
__GL_SHADER_DISK_CACHE_SKIP_CLEANUP=1
EOF

# 2. Tune Minecraft Bedrock options.txt inside the WineGDK prefix if present
OPTIONS_FILE="$(find "$WINEPREFIX/drive_c" -name "options.txt" -path "*Minecraft*" 2>/dev/null | head -n 1 || true)"
if [[ -n "$OPTIONS_FILE" && -f "$OPTIONS_FILE" ]]; then
  echo "[CBL] Tuning graphics options at $OPTIONS_FILE"
  sed -i 's/^gfx_vsync:.*/gfx_vsync:0/' "$OPTIONS_FILE" || true
  sed -i 's/^gfx_max_framerate:.*/gfx_max_framerate:0/' "$OPTIONS_FILE" || true
  sed -i 's/^gfx_texel_aa:.*/gfx_texel_aa:0/' "$OPTIONS_FILE" || true
fi

echo "[cbl.sh] Done. Content path: $FREEBEL_CONTENT_DIR"
