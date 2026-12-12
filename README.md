<img width="300" height="200" alt="freebel-launcher" src="https://github.com/user-attachments/assets/74376c84-f7eb-4e4c-b18c-d7e54746207a" />

# FREEBEL Launcher

_World's first **cracked** Bedrock launcher for **Linux**_

A cracked launcher for **Minecraft Bedrock Edition** (Release & Preview) on **Linux** powered by **WineGDK**, **umu-launcher**, and **Xodus**.

---

## Important Information

I have transferred this repo to [The LinuxBridge Project](https://github.com/LinuxBridge/freebel-launcher). Check it out!
I might not update this repo.

---
## Features

- **Automatic Download & Updates:** Downloads Minecraft Bedrock / Preview into `~/.local/share/freebel-launcher/minecraft` and syncs `Content`.
- **Microsoft Account & Free Trial Support:** Sign in with Microsoft Store / Xbox Live, with automatic Free Trial fallback.
- **Mod, Addon & World Importer:** Click **Import** in the top-left corner to drag & drop `.mcpack`, `.mcaddon`, `.mcworld`, `.mctemplate`, or `.zip` files directly into `com.mojang`, or open your `Content`, `Installation`, and `Data` folders in your file manager.
- **GPU & Performance Settings:** Choose your graphics card, toggle **Legacy Renderer (OpenGL)** for GPUs without Vulkan 1.3, enable **Fast Graphics**, or toggle **MangoHud**.
- **Auto-update crack script.**

---

## Installation (Linux)

1. Extract the downloaded `freebel-launcher-linux.tar.gz` archive.
2. Run the installer inside the extracted folder:

```bash
chmod +x install.sh
./install.sh
```

3. Launch **FREEBEL Launcher** from your application menu or run:

```bash
freebel-launcher
```

---

## Installing WebView (`libwebkit2gtk-4.1`) on Distros Without It

Some minimal or older Linux distributions do not ship WebKit2GTK out of the box. Both the native launcher window and the Microsoft Store downloader (`xodus-cli`) rely on `libwebkit2gtk-4.1.so.0`.

If you see `libwebkit2gtk-4.1.so.0: cannot open shared object file` or want native desktop WebView support, install it for your distro:

### Ubuntu / Debian / Linux Mint / Pop!_OS
```bash
sudo apt update && sudo apt install -y libwebkit2gtk-4.1-0 python3-gi gir1.2-webkit2-4.1
```

### Arch Linux / Manjaro / EndeavourOS / CachyOS
```bash
sudo pacman -S --needed webkit2gtk-4.1 python-gobject
```

### Fedora / Nobara / RHEL
```bash
sudo dnf install -y webkit2gtk4.1 python3-gobject
```

### openSUSE (Tumbleweed / Leap)
```bash
sudo zypper install -y libwebkit2gtk-4_1-0 typelib-1_0-WebKit2-4_1 python3-gobject
```

---

## Building AppImage

Inside `freebel-linux/`:

```bash
./build-appimage.sh
```

---
## ARM computers (Apple silicon, Snapdragon, Raspberry Pi 5)

Minecraft for Windows only exists for x86-64, so on ARM the game and Wine run through an x86-64 emulator.
I am not currently planning for a ARM version of this launcher.


## Credits

- **[Wyze3306/BedrockOnLinux](https://github.com/Wyze3306/BedrockOnLinux)** — WineGDK (`GDK-Proton-xuser`) and Linux Bedrock compatibility layer (MIT License).
- **Xodus (`xodus-cli`)** — Microsoft Store GDK package streaming and decryption.
- **[Open-Wine-Components/umu-launcher](https://github.com/Open-Wine-Components/umu-launcher)** — Unified Linux Wine runtime launcher (`umu-run`).
- **[minecraft-linux/mcpelauncher-gdk-dependencies](https://github.com/minecraft-linux/mcpelauncher-gdk-dependencies)** — GDK `XCurl.dll` and `libHttpClient.GDK.dll` dependencies.
- **[MinecraftBedrockArchiver/GdkLinks](https://github.com/MinecraftBedrockArchiver/GdkLinks)** — Minecraft Bedrock Edition & Preview version archive.

---

## License

This project is licensed under the **MIT License** — see the [LICENSE](./LICENSE) file for details.
