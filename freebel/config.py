"""freebel.config — constants, paths, repos, WineGDK pins, and CBL server defaults."""
# Adapted from Wyze3306/BedrockOnLinux (MIT License) for FREEBEL Launcher.

import os
from pathlib import Path

APP = "freebel-launcher"
PRETTY = "FREEBEL Launcher"
VERSION = "1.0.2"

HOME = Path.home()
XDG_DATA_HOME = Path(
    os.environ.get("XDG_DATA_HOME") or HOME / ".local" / "share"
).expanduser()
XDG_CONFIG_HOME = Path(
    os.environ.get("XDG_CONFIG_HOME") or HOME / ".config"
).expanduser()

# Primary FREEBEL data root: ~/.local/share/freebel-launcher
DEFAULT_DATA = XDG_DATA_HOME / APP
_custom_home = os.environ.get("FREEBEL_HOME", "").strip()
DATA = Path(_custom_home).expanduser() if _custom_home else DEFAULT_DATA

PROTON_DIR = DATA / "proton"
UMU_DIR = DATA / "umu"
COMPAT = DATA / "compatdata"
PFX = COMPAT / "pfx"

# Required Minecraft download & Content paths
GAMES = DATA / "minecraft"        # ~/.local/share/freebel-launcher/minecraft
CONTENT = DATA / "Content"        # ~/.local/share/freebel-launcher/Content
CBL_DIR = DATA / "cbl"            # ~/.local/share/freebel-launcher/cbl
CBL_ZIP = DATA / "cbl.zip"        # ~/.local/share/freebel-launcher/cbl.zip
CBL_SCRIPT = CBL_DIR / "cbl.sh"
CBL_VERSION_FILE = CBL_DIR / "cbl.version"

CACHE = DATA / "cache"
LOGS = DATA / "logs"
MSA_DIR = DATA / "msa"
SETTINGS = DATA / "settings.json"

# CBL remote update source (configured directly in config.py)
# Host cbl.zip (containing cbl.sh) in a GitHub repository (no server needed):
#   CBL_SERVER_URL = "https://github.com/your-username/your-cbl-repo"
#   CBL_SERVER_URL = "https://github.com/your-username/your-cbl-repo/blob/main/cbl.zip"
#   CBL_SERVER_URL = "https://github.com/your-username/your-cbl-repo/releases/latest/download/cbl.zip"
CBL_SERVER_URL = "https://github.com/RekSh1ft/cbl-linux"

# BedrockOnLinux / WineGDK upstream engine pins
UMU_REPO = "Open-Wine-Components/umu-launcher"
UMU_VERSION = "1.4.3"
UMU_ASSET = "umu-launcher-1.4.3-zipapp.tar"
UMU_ARCHIVE_SHA256 = (
    "3f8fdc033f547afdb3408ea48ad07194769405148dcfa2b2f945b7fb368a33bb"
)
UMU_RUN_SHA256 = (
    "577181dbff2eccdaa78b411c0fd1aa7fde574028449c3e0e99f508536a76870e"
)

MSA_CLIENT_ID = "0000000048183522"
MSA_SCOPE = "service::user.auth.xboxlive.com::MBI_SSL"
MSA_CONNECT = "https://login.live.com/oauth20_connect.srf"
MSA_TOKEN = "https://login.live.com/oauth20_token.srf"
WINEGDK_REG = r"Software\Wine\WineGDK"

WINEGDK_SOURCE_COMMIT = "75637b674e1f191e65753663c4c0c32bea05ba6e"
WINEGDK_PREBUILT_REPO = "Wyze3306/BedrockOnLinux"
WINEGDK_BUILD_REV = "wow64-archs-native22"
WINEGDK_ARCHIVE_SHA256 = (
    "46927aa8d180c7151a6240c5e2196136cd515041292dd848218ea809284cb3ed"
)
WINEGDK_OUT = PROTON_DIR / "GDK-Proton-xuser"

GDK_DEPS_URL = (
    "https://github.com/minecraft-linux/mcpelauncher-gdk-dependencies/releases/download/v0.0.0"
)
GDK_DEPS_DLLS = ("libHttpClient.GDK.dll", "XCurl.dll")
GDK_DEPS_SHA256 = {
    "libHttpClient.GDK.dll": "718f0c6842c8e35d7cac5c18ec025404c83be03ec035f0d3904e70d6508b9e24",
    "XCurl.dll": "28443194e9860733f24294219bcb45226677636f9721d4bf145094d977f7161f",
}

CACERT_URL = "https://curl.se/ca/cacert.pem"
OPENSSL_XCURL_SET = DATA / "xodus-xcurl" / "openssl-set"
OPENSSL_XCURL_REV = "504bb166e4e7"
OPENSSL_XCURL_ARCHIVE_SHA256 = (
    "504bb166e4e737ad81c3ac8e7a917740b28478f69acd89e538c3bf921c29523f"
)

# Xodus downloader pins + Minecraft Bedrock Trial support
XODUS_SOURCE_COMMIT = "64d39eb87a56c7d0d7e7fde0b233654ac5477b0f"
XODUS_REV = "64d39eb87a56-p11"
XODUS_ARCHIVE_SHA256 = (
    "adb23afbcf6315b4278ec01e06ee9d512a3ea705d0ed182c26d9a1a5952d853a"
)
XODUS_DIR = DATA / "xodus"
XODUS_BIN = XODUS_DIR / "xodus-cli"
XODUS_HOME = DATA / "xodus-home"
XODUS_KEYRING = XODUS_HOME / ".xodus-keyring.ron"

GDK_LINKS_URL = (
    "https://raw.githubusercontent.com/MinecraftBedrockArchiver/GdkLinks/master/urls.json"
)

MC_PRODUCTS = [
    {
        "id": "release",
        "name": "Minecraft Bedrock",
        "channel": "release",
        "product": "9NBLGGH2JHXJ",
        "content_id": "7792d9ce-355a-493c-afbd-768f4a77c3b0",
        "trial_product": "9NBLGGH2JHXJ",
        "beta": False,
    },
    {
        "id": "preview",
        "name": "Minecraft Preview",
        "channel": "preview",
        "product": "9P5X4QVLC2XR",
        "content_id": "98bd2335-9b01-4e4c-bd05-ccc01614078b",
        "trial_product": "9P5X4QVLC2XR",
        "beta": True,
    },
]

# Discord Rich Presence App IDs (configured directly in config.py)
# Default verified IDs correspond to Minecraft (9NBLGGH2JHXJ) and Minecraft Preview (9P5X4QVLC2XR).
DISCORD_APP_ID = "1402418491272986635"
DISCORD_PREVIEW_APP_ID = "1439435363859828908"
DISCORD_LARGE_IMAGE = ""
DISCORD_SMALL_IMAGE = ""
SITE_URL = "https://github.com/Wyze3306/BedrockOnLinux"
DISCORD_INVITE = ""
