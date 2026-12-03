"""freebel.winegdk — install, verify, and wire GDKRuntime (GDK-Proton-xuser) and online/runtime fixups.

Adapted from Wyze3306/BedrockOnLinux (bol/winegdk.py & bol/fixups.py).
"""

import hashlib
import os
import re
import shutil
import struct
import tarfile
import tempfile
from pathlib import Path
from typing import Callable, Optional

from .brarchive import BrArchive, BrArchiveError
from .config import (
    CACERT_URL,
    CACHE,
    GDK_DEPS_DLLS,
    GDK_DEPS_SHA256,
    GDK_DEPS_URL,
    OPENSSL_XCURL_ARCHIVE_SHA256,
    OPENSSL_XCURL_REV,
    OPENSSL_XCURL_SET,
    PROTON_DIR,
    UMU_ARCHIVE_SHA256,
    UMU_ASSET,
    UMU_DIR,
    UMU_REPO,
    UMU_VERSION,
    WINEGDK_ARCHIVE_SHA256,
    WINEGDK_BUILD_REV,
    WINEGDK_OUT,
    WINEGDK_PREBUILT_REPO,
)
from .log import FreebelError, info, ok, warn
from .util import (
    asset_url,
    download,
    gh_releases,
    load_settings,
    safe_extract_tar,
    save_settings,
    sha256_file,
)


def _pe_export_rva_and_off(data: bytes, symbol: str) -> tuple[Optional[int], Optional[int]]:
    try:
        if data[:2] != b"MZ":
            return None, None
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe_off : pe_off + 4] != b"PE\x00\x00":
            return None, None
        num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
        opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
        opt_off = pe_off + 24
        magic = struct.unpack_from("<H", data, opt_off)[0]
        dd_off = opt_off + (112 if magic == 0x20B else 96)
        exp_rva = struct.unpack_from("<I", data, dd_off)[0]
        if not exp_rva:
            return None, None
        sec_off = opt_off + opt_size
        secs = []
        for idx in range(num_sec):
            s_off = sec_off + idx * 40
            vsz, va, rsz, ra = struct.unpack_from("<4I", data, s_off + 8)
            secs.append((va, max(vsz, rsz), ra))

        def rva2off(rva: int) -> Optional[int]:
            for va, span, ra in secs:
                if va <= rva < va + span:
                    return ra + (rva - va)
            return None

        exp_off = rva2off(exp_rva)
        if exp_off is None:
            return None, None
        num_names, = struct.unpack_from("<I", data, exp_off + 24)
        addrs_rva, names_rva, ords_rva = struct.unpack_from("<3I", data, exp_off + 28)
        addrs_off, names_off, ords_off = rva2off(addrs_rva), rva2off(names_rva), rva2off(ords_rva)
        if None in (addrs_off, names_off, ords_off):
            return None, None
        for idx in range(num_names):
            nrva = struct.unpack_from("<I", data, names_off + idx * 4)[0]
            noff = rva2off(nrva)
            if noff is None:
                continue
            end = data.find(b"\x00", noff)
            if end == -1:
                continue
            if data[noff:end].decode("ascii", errors="ignore") == symbol:
                ordinal = struct.unpack_from("<H", data, ords_off + idx * 2)[0]
                fn_rva = struct.unpack_from("<I", data, addrs_off + ordinal * 4)[0]
                return fn_rva, rva2off(fn_rva)
    except Exception:
        pass
    return None, None


def patch_proton(root: Path) -> None:
    """Apply non-strict RoOriginateErrorW & ntdll stub safety checks matching bol/proton.py."""
    wine_dir = root / "files" / "lib" / "wine" / "x86_64-windows"
    combase = wine_dir / "combase.dll"
    ntdll = wine_dir / "ntdll.dll"
    if not combase.is_file() or not ntdll.is_file():
        return
    try:
        cdata = combase.read_bytes()
        _rva, off = _pe_export_rva_and_off(cdata, "RoOriginateErrorW")
        if off is not None:
            stub = bytes.fromhex("31c0c390")
            if cdata[off : off + 4] != stub and cdata[off : off + 2] == b"\x48\x83":
                bak = combase.with_suffix(".dll.bol-orig")
                if not bak.is_file():
                    shutil.copy2(combase, bak)
                raw = bytearray(cdata)
                raw[off : off + 4] = stub
                combase.write_bytes(raw)
    except OSError:
        pass


def _wire_winegdk() -> Path:
    patch_proton(WINEGDK_OUT)
    s = load_settings()
    s["proton"] = str(WINEGDK_OUT)
    s["proton_tag"] = "winegdk"
    s["proton_source"] = "winegdk"
    save_settings(s)
    return WINEGDK_OUT


def activate_vkd3d_variant(winegdk_dir: Path, variant: str = "ext-dgc") -> bool:
    """Ensure d3d12.dll and d3d12core.dll are copied from their .bol-<variant> payloads."""
    changed = False
    for arch in ("x86_64-windows", "i386-windows"):
        vkd3d_dir = winegdk_dir / "files" / "lib" / "wine" / "vkd3d-proton" / arch
        if not vkd3d_dir.is_dir():
            continue
        for dll in ("d3d12.dll", "d3d12core.dll"):
            src = vkd3d_dir / f"{dll}.bol-{variant}"
            if not src.is_file():
                continue
            dst = vkd3d_dir / dll
            if not dst.is_file() or sha256_file(dst) != sha256_file(src):
                shutil.copy2(src, dst)
                changed = True
    return changed


def ensure_openssl_xcurl_set() -> bool:
    """Fetch + unpack the OpenSSL XCurl set (PlayFab / Azure TLS fix) into OPENSSL_XCURL_SET."""
    marker = OPENSSL_XCURL_SET / ".rev"
    have = (OPENSSL_XCURL_SET / "libcurl-4.dll").is_file() and (
        OPENSSL_XCURL_SET / "xcurl-cashim.dll"
    ).is_file()
    if have and marker.is_file():
        try:
            if marker.read_text(encoding="utf-8").strip() == OPENSSL_XCURL_REV:
                return True
        except OSError:
            pass

    asset = f"openssl-xcurl-set-{OPENSSL_XCURL_REV}.tar.gz"
    tar_path = CACHE / asset
    expected_hash = OPENSSL_XCURL_ARCHIVE_SHA256.strip().lower()

    if not tar_path.is_file() or sha256_file(tar_path) != expected_hash:
        tar_path.unlink(missing_ok=True)
        url = (
            f"https://github.com/{WINEGDK_PREBUILT_REPO}/releases/download/"
            f"xcurl-{OPENSSL_XCURL_REV}/{asset}"
        )
        try:
            info("Downloading online-login OpenSSL XCurl components (one-time)...")
            download(url, tar_path, "OpenSSL XCurl", timeout=120.0)
        except Exception:
            try:
                rels = gh_releases(WINEGDK_PREBUILT_REPO, fetch_all=True)
                found_url = None
                for rel in rels:
                    found_url, _, _ = asset_url(rel, lambda n: n == asset)
                    if found_url:
                        break
                if found_url:
                    download(found_url, tar_path, "OpenSSL XCurl", timeout=120.0)
                else:
                    warn(f"OpenSSL XCurl asset '{asset}' could not be located.")
                    return have
            except Exception as exc:
                warn(f"OpenSSL XCurl download warning: {exc}")
                return have

    actual = sha256_file(tar_path)
    if actual != expected_hash:
        tar_path.unlink(missing_ok=True)
        warn(f"OpenSSL XCurl SHA-256 mismatch (expected {expected_hash}, got {actual}).")
        return have

    OPENSSL_XCURL_SET.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".xcurl-set-", dir=OPENSSL_XCURL_SET.parent))
    try:
        with tarfile.open(tar_path) as archive:
            safe_extract_tar(archive, tmp)
        OPENSSL_XCURL_SET.mkdir(parents=True, exist_ok=True)
        for src in tmp.rglob("*"):
            if src.is_file() and not src.is_symlink():
                dest = OPENSSL_XCURL_SET / src.name
                fd, tmp_name = tempfile.mkstemp(prefix=f".{src.name}-", dir=OPENSSL_XCURL_SET)
                os.close(fd)
                staged = Path(tmp_name)
                try:
                    shutil.copy2(src, staged)
                    staged.replace(dest)
                finally:
                    staged.unlink(missing_ok=True)
        marker.write_text(OPENSSL_XCURL_REV + "\n", encoding="utf-8")
    except Exception as exc:
        warn(f"OpenSSL XCurl extraction warning: {exc}")
        return have
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ok("OpenSSL XCurl components ready.")
    return True


def seed_cryptbase(winegdk_dir: Path, prefix: Path) -> None:
    """Install verified cryptbase.dll RNG stub into prefix system32 (and syswow64)."""
    openssl_cryptbase = OPENSSL_XCURL_SET / "cryptbase.dll"
    builtin_64 = winegdk_dir / "files/lib/wine/x86_64-windows/cryptbase.dll"
    src_64 = openssl_cryptbase if openssl_cryptbase.is_file() and not openssl_cryptbase.is_symlink() else builtin_64
    dst_64 = prefix / "drive_c/windows/system32/cryptbase.dll"

    if src_64.is_file() and dst_64.parent.is_dir():
        try:
            src_hash = sha256_file(src_64)
            if not (dst_64.is_file() and not dst_64.is_symlink() and sha256_file(dst_64) == src_hash):
                bak = dst_64.parent / "cryptbase.dll.bol-orig"
                if (dst_64.exists() or dst_64.is_symlink()) and not (bak.exists() or bak.is_symlink()):
                    if dst_64.is_symlink():
                        bak.symlink_to(os.readlink(dst_64))
                    elif dst_64.is_file():
                        shutil.copy2(dst_64, bak, follow_symlinks=False)
                fd, tmp_name = tempfile.mkstemp(prefix=".cryptbase-", dir=dst_64.parent)
                os.close(fd)
                staged = Path(tmp_name)
                try:
                    shutil.copy2(src_64, staged, follow_symlinks=False)
                    staged.replace(dst_64)
                finally:
                    staged.unlink(missing_ok=True)
        except Exception as exc:
            warn(f"cryptbase install warning: {exc}")

    src_32 = winegdk_dir / "files/lib/wine/i386-windows/cryptbase.dll"
    dst_32 = prefix / "drive_c/windows/syswow64/cryptbase.dll"
    if src_32.is_file() and not dst_32.is_file():
        dst_32.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_32, dst_32)


def repair_prefix_user32(winegdk_dir: Path, prefix: Path) -> None:
    """Restore verified 64-bit user32.dll into prefix system32 if missing or mismatched."""
    src = winegdk_dir / "files/lib/wine/x86_64-windows/user32.dll"
    dst = prefix / "drive_c/windows/system32/user32.dll"
    if not src.is_file() or not dst.parent.is_dir():
        return
    try:
        src_hash = sha256_file(src)
        if dst.is_file() and not dst.is_symlink() and sha256_file(dst) == src_hash:
            return
        fd, tmp_name = tempfile.mkstemp(prefix=".user32-", dir=dst.parent)
        os.close(fd)
        staged = Path(tmp_name)
        try:
            shutil.copy2(src, staged, follow_symlinks=False)
            staged.replace(dst)
        finally:
            staged.unlink(missing_ok=True)
    except Exception as exc:
        warn(f"user32 repair warning: {exc}")


def ensure_winegdk(force: bool = False, progress: Optional[Callable[[int, int], None]] = None) -> Path:
    marker = WINEGDK_OUT / ".freebel_rev"
    if not force and (WINEGDK_OUT / "proton").is_file() and marker.exists():
        if marker.read_text(encoding="utf-8").strip() == WINEGDK_BUILD_REV:
            activate_vkd3d_variant(WINEGDK_OUT)
            return _wire_winegdk()

    asset_name = f"GDK-Proton-xuser-{WINEGDK_BUILD_REV}.tar.gz"
    tar_path = CACHE / asset_name
    if force or not tar_path.is_file():
        url = (
            f"https://github.com/{WINEGDK_PREBUILT_REPO}/releases/download/"
            f"engine-{WINEGDK_BUILD_REV}/{asset_name}"
        )
        info(f"Downloading GDKRuntime ({WINEGDK_BUILD_REV})...")
        download(url, tar_path, "GDKRuntime", progress=progress, timeout=180.0)

    actual = sha256_file(tar_path)
    if actual != WINEGDK_ARCHIVE_SHA256.lower():
        tar_path.unlink(missing_ok=True)
        raise FreebelError(
            f"GDKRuntime SHA-256 mismatch (expected {WINEGDK_ARCHIVE_SHA256}, got {actual})."
        )

    PROTON_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".winegdk-", dir=PROTON_DIR))
    try:
        with tarfile.open(tar_path) as archive:
            safe_extract_tar(archive, staging)
        root = staging
        if not (root / "proton").is_file():
            subdirs = [p for p in staging.iterdir() if p.is_dir() and (p / "proton").is_file()]
            if not subdirs:
                raise FreebelError("Extracted GDKRuntime archive has no proton binary.")
            root = subdirs[0]
        if WINEGDK_OUT.exists():
            shutil.rmtree(WINEGDK_OUT)
        shutil.move(str(root), str(WINEGDK_OUT))
        (WINEGDK_OUT / ".freebel_rev").write_text(WINEGDK_BUILD_REV + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    activate_vkd3d_variant(WINEGDK_OUT)
    ok(f"GDKRuntime ready ({WINEGDK_BUILD_REV})")
    return _wire_winegdk()


def ensure_umu(force: bool = False) -> Path:
    umu_run = UMU_DIR / "umu-run"
    if not force and umu_run.is_file():
        return umu_run
    tar_path = CACHE / UMU_ASSET
    if force or not tar_path.is_file():
        url = f"https://github.com/{UMU_REPO}/releases/download/{UMU_VERSION}/{UMU_ASSET}"
        info(f"Fetching umu-launcher {UMU_VERSION}...")
        download(url, tar_path, "umu-launcher", timeout=60.0)
    actual = sha256_file(tar_path)
    if actual != UMU_ARCHIVE_SHA256.lower():
        tar_path.unlink(missing_ok=True)
        raise FreebelError(f"umu-launcher SHA-256 mismatch: {actual}")
    UMU_DIR.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path) as archive:
        safe_extract_tar(archive, UMU_DIR)
    for candidate in UMU_DIR.rglob("umu-run"):
        candidate.chmod(0o755)
        if candidate != umu_run:
            shutil.copy2(candidate, umu_run)
            umu_run.chmod(0o755)
        break
    ok(f"umu-launcher {UMU_VERSION} ready")
    return umu_run


def _install_openssl_xcurl(content_dir: Path) -> None:
    """Route Minecraft HTTP/PlayFab over OpenSSL XCurl + cacert.pem instead of Wine secur32."""
    ensure_openssl_xcurl_set()
    libcurl = OPENSSL_XCURL_SET / "libcurl-4.dll"
    shim = OPENSSL_XCURL_SET / "xcurl-cashim.dll"
    if not libcurl.is_file() or not shim.is_file():
        warn("OpenSSL XCurl set incomplete — keeping Schannel XCurl.dll.")
        return

    for nm in ("XCurl.dll", "Xcurl.dll"):
        dst = content_dir / nm
        bak = Path(str(dst) + ".bol-orig")
        if dst.is_file() and not bak.is_file():
            shutil.copy2(dst, bak)

    skip = {"cryptbase.dll", "xcurl-cashim.dll"}
    for dll in sorted(OPENSSL_XCURL_SET.glob("*.dll")):
        if dll.name in skip or dll.name.endswith((".bak", ".fwd-bak", ".1export-bak")):
            continue
        dst = content_dir / dll.name
        if not dst.is_file() or sha256_file(dst) != sha256_file(dll):
            shutil.copy2(dll, dst)

    real_dst = content_dir / "xcurl_real.dll"
    if not real_dst.is_file() or sha256_file(real_dst) != sha256_file(libcurl):
        shutil.copy2(libcurl, real_dst)

    shim_hash = sha256_file(shim)
    for nm in ("XCurl.dll", "Xcurl.dll"):
        dst = content_dir / nm
        if not dst.is_file() or sha256_file(dst) != shim_hash:
            shutil.copy2(shim, dst)

    cacert = CACHE / "cacert.pem"
    if not cacert.is_file():
        try:
            download(CACERT_URL, cacert, "SSL certificates", timeout=60.0)
        except Exception as exc:
            warn(f"cacert.pem download warning: {exc}")
    if cacert.is_file():
        dst_ca = content_dir / "cacert.pem"
        if not dst_ca.is_file() or sha256_file(dst_ca) != sha256_file(cacert):
            shutil.copy2(cacert, dst_ca)

    ok("OpenSSL XCurl + cacert.pem ready in Content.")


def _patch_lhc_xcurl_gate(content_dir: Path) -> None:
    """NOP the 6-byte `ja` gate in libHttpClient.GDK.dll so XCurl is always used instead of WinHTTP."""
    dll = content_dir / "libHttpClient.GDK.dll"
    if not dll.is_file():
        return
    data = dll.read_bytes()
    m = re.search(
        rb"\x83\xc0\xfe\xba\x04\x00\x00\x00\x48\x8d\x0d.{4}\x83\xf8\x06(?:\x0f\x87.{4}|\x90{6})",
        data,
        re.S,
    )
    if not m:
        warn("libHttpClient XCurl gate pattern not found; skipping patch.")
        return
    ja_off = m.start() + 18
    expect = data[ja_off : ja_off + 6]
    if expect == b"\x90" * 6:
        return
    if expect[:2] != b"\x0f\x87":
        warn("libHttpClient gate anchor misaligned; skipping patch.")
        return
    bak = dll.with_suffix(dll.suffix + ".bol-orig")
    if not bak.is_file():
        shutil.copy2(dll, bak)
    raw = bytearray(data)
    raw[ja_off : ja_off + 6] = b"\x90" * 6
    dll.write_bytes(raw)
    ok("Patched libHttpClient.GDK.dll to force XCurl HTTP provider.")


def hide_signin_button(content_dir: Path) -> None:
    """Hide the dead in-game title-screen Sign-in button cleanly without breaking ui.brarchive."""
    try:
        vanilla = content_dir / "data" / "resource_packs" / "vanilla"
        bra = vanilla / "__brarchive" / "ui.brarchive"
        bak = vanilla / "__brarchive" / "ui.brarchive.bol-bak"
        orig_bak = vanilla / "__brarchive" / "ui.brarchive.bol-orig"

        if bak.exists():
            if not bra.exists():
                bak.rename(bra)
            else:
                bak.unlink(missing_ok=True)

        ss = vanilla / "ui" / "start_screen.json"
        if ss.is_file():
            if bra.exists():
                bra.rename(bak)
            txt = ss.read_text(encoding="utf-8", errors="ignore")
            new, n = re.subn(
                r'("xbl_signin_button@start\.xbl_signin_button"\s*:\s*\{\}\s*\}\s*\]'
                r'\s*,\s*"bindings"\s*:\s*\[\s*\{\s*"binding_name"\s*:\s*)'
                r'"#sign_in_visible"',
                r'\g<1>"#edu_demo_only_ui_visible"',
                txt,
                count=1,
            )
            if n:
                ss.write_text(new, encoding="utf-8")
            return

        if not bra.is_file():
            return
        try:
            archive = BrArchive.from_file(bra)
        except BrArchiveError:
            if orig_bak.is_file():
                shutil.copy2(orig_bak, bra)
            return
        if "start_screen.json" not in archive:
            return
        content = archive.read_bytes("start_screen.json")
        if b'"#sign_in_visible"' not in content:
            return
        if not orig_bak.is_file():
            shutil.copy2(bra, orig_bak)
        archive.set("start_screen.json", content.replace(b'"#sign_in_visible"', b'"#edu_demo_only_ui_visible"'))
        archive.write(bra)
        ok("Updated ui.brarchive sign-in binding.")
    except Exception as exc:
        warn(f"ui.brarchive sign-in binding warning: {exc}")


_HBUI_FACET_MAP = r"(?:\(0,\w+\.useFacetMap\)|\s[\w$]+)\("
_HBUI_GATE = re.compile(r"(function\s+\w+\(\)\{)(return" + _HBUI_FACET_MAP + ")")
_HBUI_GATE_MARKS = (
    "isSignedInPlatformNetwork",
    "isLoggedInWithMicrosoftAccount",
    '"not-signed-in"',
    '"msa-guest-playstation"',
)
_HBUI_GATE_SELECTOR = re.compile(r"\(?\([\w$,\s]*\)=>\{")
_HBUI_GATE_RETURN = 'return"";'
_HBUI_LINK = re.compile(
    r"(_NotLoggedInWarning_OreUI`\)\}\)?,\[[^\]]*\]\);)"
    r"(return \w+\.createElement\(\w+,)"
)
_HBUI_LINK_DONE = re.compile(
    r"_NotLoggedInWarning_OreUI`\)\}\)?,\[[^\]]*\]\);return null;"
)


def _hbui_gate_from_2_3_0(data: str) -> str:
    return re.sub(
        r'(function\s+\w+\(\)\{)return"";(?=return' + _HBUI_FACET_MAP + ")",
        r"\1",
        data,
    )


def _hbui_gate_patch(data: str) -> tuple[str, str]:
    for m in _HBUI_GATE.finditer(data):
        stop = data.find("}function ", m.end())
        body = data[m.end() : stop if stop != -1 else m.end() + 2000]
        if not all(mark in body for mark in _HBUI_GATE_MARKS):
            continue
        selector = _HBUI_GATE_SELECTOR.match(data, m.end())
        if not selector:
            continue
        if data.startswith(_HBUI_GATE_RETURN, selector.end()):
            return data, "already"
        return data[: selector.end()] + _HBUI_GATE_RETURN + data[selector.end() :], "applied"
    return data, "missing"


def _hbui_link_patch(data: str) -> tuple[str, str]:
    if _HBUI_LINK_DONE.search(data):
        return data, "already"
    m = _HBUI_LINK.search(data)
    if not m:
        return data, "missing"
    return data[: m.end(1)] + "return null;" + data[m.end(1) :], "applied"


def _hbui_bundles(content_dir: Path) -> list[Path]:
    hbui_dir = Path(content_dir) / "data" / "gui" / "dist" / "hbui"
    if not hbui_dir.is_dir():
        return []
    return sorted(hbui_dir.glob("index-*.js"))


def _patch_hbui_signin_gate(content_dir: Path) -> bool:
    """Neutralise HBUI's Microsoft-account gate and dead in-game Sign-in link (prevents Error Code: Llama)."""
    bundles = _hbui_bundles(content_dir)
    if not bundles:
        return False
    results: list[tuple[str, str, str]] = []
    for js in bundles:
        try:
            data = js.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        orig = data
        data, gate = _hbui_gate_patch(_hbui_gate_from_2_3_0(data))
        data, link = _hbui_link_patch(data)
        if data != orig:
            bak = Path(str(js) + ".bol-orig")
            if not bak.exists():
                shutil.copy2(js, bak)
            js.write_text(data, encoding="utf-8")
        results.append((js.name, gate, link))

    name, gate, link = max(
        results,
        key=lambda r: (r[1] != "missing") + (r[2] != "missing"),
        default=("", "missing", "missing"),
    )
    if gate == "missing" and link == "missing":
        warn("HBUI sign-in gate anchors not found in bundle; sign in via Settings -> Microsoft Account.")
        return False
    ok(f"HBUI sign-in gate + link ready ({name or 'hbui'}).")
    return True


def install_gdk_xbox_dlls(content_dir: Path) -> None:
    """Install OSS GDK DLLs, OpenSSL XCurl + cacert.pem, and XCurl/HBUI patches into Content."""
    content_dir.mkdir(parents=True, exist_ok=True)
    for dll in GDK_DEPS_DLLS:
        dest = content_dir / dll
        bak = Path(str(dest) + ".bol-orig")
        cached = CACHE / ("gdkdeps-" + dll)
        expected = GDK_DEPS_SHA256[dll]

        if not cached.is_file() or sha256_file(cached) != expected:
            cached.unlink(missing_ok=True)
            url = f"{GDK_DEPS_URL}/{dll}"
            info(f"Installing {dll} into {content_dir}...")
            download(url, cached, dll, timeout=60.0)
            if sha256_file(cached) != expected:
                cached.unlink(missing_ok=True)
                raise FreebelError(f"Verification failed for {dll}.")

        if dll == "libHttpClient.GDK.dll":
            # Ensure dest exists (either unpatched or already patched with .bol-orig backup)
            if not dest.is_file():
                shutil.copy2(cached, dest)
            elif not bak.is_file() and sha256_file(dest) != expected:
                # Re-seed verified OSS base if unknown file was there without backup
                shutil.copy2(dest, bak)
                shutil.copy2(cached, dest)
        elif not bak.is_file():
            if dest.is_file():
                shutil.copy2(dest, bak)
            shutil.copy2(cached, dest)

    _install_openssl_xcurl(content_dir)
    _patch_lhc_xcurl_gate(content_dir)
    hide_signin_button(content_dir)
    _patch_hbui_signin_gate(content_dir)
