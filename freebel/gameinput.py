"""freebel.gameinput — Microsoft GameInput redistributable install (pure-Python MSI/CAB extraction)."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Optional

from .log import info, ok, warn
from .wine_registry import reg_dword, reg_sz, update_prefix_registry


def gameinput_redist_ok(prefix: Path) -> bool:
    return (
        (prefix / "drive_c/Program Files/Microsoft GameInput/x64/GameInputRedist.dll").exists()
        and (prefix / "drive_c/Program Files/Microsoft GameInput/x64/GameInputRedistService.exe").exists()
    )


def builtin_gameinput_override(prefix: Path) -> Optional[str]:
    return "gameinput=d" if gameinput_redist_ok(Path(prefix)) else None


def _msi_embedded_cab(msi: bytes) -> Optional[bytes]:
    if msi[:8] != bytes.fromhex("d0cf11e0a1b11ae1"):
        return None
    u = struct.unpack_from
    ssz = 1 << u("<H", msi, 0x1E)[0]
    mssz = 1 << u("<H", msi, 0x20)[0]
    dir0 = u("<I", msi, 0x30)[0]
    minicut = u("<I", msi, 0x38)[0]
    minifat0 = u("<I", msi, 0x3C)[0]
    difat0, ndifat = u("<I", msi, 0x44)[0], u("<I", msi, 0x48)[0]
    free, endc = 0xFFFFFFFF, 0xFFFFFFFE

    def sect(n: int) -> bytes:
        return msi[(n + 1) * ssz : (n + 2) * ssz]

    difat = list(u("<109I", msi, 0x4C))
    nxt = difat0
    for _ in range(ndifat):
        if nxt in (free, endc):
            break
        vals = list(u("<%dI" % (ssz // 4), sect(nxt), 0))
        difat += vals[:-1]
        nxt = vals[-1]

    fat: list[int] = []
    for fs in (d for d in difat if d != free):
        fat += list(u("<%dI" % (ssz // 4), sect(fs), 0))

    def chain(start: int) -> list[int]:
        out, n, seen = [], start, set()
        while n not in (endc, free) and n < len(fat) and n not in seen:
            seen.add(n)
            out.append(n)
            n = fat[n]
        return out

    def rbig(s: int, sz: int) -> bytes:
        return b"".join(sect(n) for n in chain(s))[:sz]

    dird = rbig(dir0, len(chain(dir0)) * ssz)
    ents = []
    for i in range(0, len(dird), 128):
        e = dird[i : i + 128]
        if len(e) < 128:
            break
        if u("<H", e, 64)[0]:
            ents.append((e[66], u("<I", e, 116)[0], u("<Q", e, 120)[0]))

    root = next((e for e in ents if e[0] == 5), None)
    if not root:
        return None
    ministream = rbig(root[1], root[2])
    mfat: list[int] = []
    for ms in chain(minifat0):
        mfat += list(u("<%dI" % (ssz // 4), sect(ms), 0))

    def rmini(s: int, sz: int) -> bytes:
        out, n, seen = b"", s, set()
        while n not in (endc, free) and n < len(mfat) and n not in seen:
            seen.add(n)
            out += ministream[n * mssz : (n + 1) * mssz]
            n = mfat[n]
        return out[:sz]

    cabs = []
    for kind, start, sz in ents:
        if kind != 2:
            continue
        raw = rmini(start, sz) if sz < minicut else rbig(start, sz)
        if raw[:4] == b"MSCF":
            cabs.append(raw)
    return max(cabs, key=len, default=None)


def _cab_payload(cab: bytes) -> list[tuple[int, bytes]]:
    if not cab or cab[:4] != b"MSCF":
        return []
    u = struct.unpack_from
    coff, nfol, nfiles = u("<IHH", cab, 16)[0], u("<H", cab, 26)[0], u("<H", cab, 28)[0]
    flags = u("<H", cab, 30)[0]
    p = 36 + (4 if flags & 4 else 0)
    if flags & 1:
        p += 256
    if flags & 2:
        p += 256
    folders = [u("<IH", cab, p + i * 8) for i in range(nfol)]
    p = coff
    files = []
    for _ in range(nfiles):
        cb, uoff, ifol = u("<IIH", cab, p)
        p += 16
        p = cab.index(b"\0", p) + 1
        files.append((cb, uoff, ifol))
    fdata = []
    for off, nblk in folders:
        out, prev, q = bytearray(), b"", off
        for _ in range(nblk):
            cb_d = u("<H", cab, q + 4)[0]
            q += 8
            blk = cab[q : q + cb_d]
            q += cb_d
            if blk[:2] != b"CK":
                return []
            d = zlib.decompressobj(-15, zdict=prev[-32768:] if prev else b"")
            out += d.decompress(blk[2:]) + d.flush()
            prev = out
        fdata.append(bytes(out))
    return [(cb, fdata[ifol][uoff : uoff + cb]) for cb, uoff, ifol in files]


def _pe_kind(data: bytes) -> Optional[str]:
    if data[:2] != b"MZ" or len(data) < 0x40:
        return None
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if pe + 24 > len(data) or data[pe : pe + 4] != b"PE\0\0":
        return None
    return "dll" if struct.unpack_from("<H", data, pe + 22)[0] & 0x2000 else "exe"


_VS_FIXEDFILEINFO = struct.pack("<I", 0xFEEF04BD)


def _pe_file_version(data: bytes) -> Optional[tuple[int, int, int, int]]:
    at = data.find(_VS_FIXEDFILEINFO)
    if at < 0 or at + 16 > len(data):
        return None
    high, low = struct.unpack_from("<II", data, at + 8)
    return (high >> 16, high & 0xFFFF, low >> 16, low & 0xFFFF)


def _bundled_redist_version(msi_path: Path) -> Optional[tuple[int, int, int, int]]:
    cab = _msi_embedded_cab(msi_path.read_bytes())
    if not cab:
        return None
    dlls = sorted((d for _, d in _cab_payload(cab) if _pe_kind(d) == "dll"), key=len, reverse=True)
    return _pe_file_version(dlls[0]) if dlls else None


def _redist_outdated(prefix: Path, msi_path: Path) -> bool:
    if not msi_path.exists():
        return False
    try:
        bundled = _bundled_redist_version(msi_path)
    except Exception:
        return False
    if bundled is None:
        return False
    try:
        installed = _pe_file_version(
            (prefix / "drive_c/Program Files/Microsoft GameInput/x64/GameInputRedist.dll").read_bytes()
        )
    except OSError:
        installed = None
    return installed is None or bundled > installed


def _extract_gameinput_redist(msi_path: Path, prefix: Path) -> bool:
    cab = _msi_embedded_cab(msi_path.read_bytes())
    if not cab:
        return False
    pes = [(len(d), k, d) for _, d in _cab_payload(cab) for k in [_pe_kind(d)] if k]
    dlls = sorted([d for _, k, d in pes if k == "dll"], key=len, reverse=True)
    exes = sorted([d for _, k, d in pes if k == "exe"], key=len, reverse=True)
    if not dlls or not exes:
        return False
    x64 = prefix / "drive_c/Program Files/Microsoft GameInput/x64"
    x86 = prefix / "drive_c/Program Files/Microsoft GameInput/x86"
    sys32 = prefix / "drive_c/windows/system32"
    x64.mkdir(parents=True, exist_ok=True)
    (x64 / "GameInputRedist.dll").write_bytes(dlls[0])
    (sys32 / "GameInputRedist.dll").write_bytes(dlls[0])
    (x64 / "GameInputRedistService.exe").write_bytes(exes[0])
    if len(dlls) >= 2:
        (x64 / "GameInputBridge.dll").write_bytes(dlls[1])
    if len(exes) >= 2:
        (x64 / "GameInputRawInputProxy.exe").write_bytes(exes[1])
    if len(dlls) >= 3:
        x86.mkdir(parents=True, exist_ok=True)
        (x86 / "GameInputRedist.dll").write_bytes(dlls[2])
    return gameinput_redist_ok(prefix)


def _set_gameinput_registry(prefix: Path) -> bool:
    redist = r"C:\Program Files\Microsoft GameInput\x64"
    service = r"System\CurrentControlSet\Services\GameInputRedistService"
    changes = [
        reg_sz(r"Software\Microsoft\GameInput", "RedistDir", redist),
        reg_sz(r"Software\Wow6432Node\Microsoft\GameInput", "RedistDir", redist),
        reg_sz(service, "DisplayName", "GameInput Redist Service"),
        reg_sz(service, "Description", "GameInput Redist Service"),
        reg_sz(service, "ImagePath", redist + r"\GameInputRedistService.exe"),
        reg_sz(service, "ObjectName", "LocalSystem"),
        reg_dword(service, "ErrorControl", 0),
        reg_dword(service, "Start", 3),
        reg_dword(service, "Type", 0x10),
    ]
    try:
        update_prefix_registry(prefix, machine=changes)
        return True
    except Exception as exc:
        warn(f"GameInput registry update warning: {exc}")
        return False


def install_gameinput(prefix: Path, game_dir: Path) -> None:
    prefix = Path(prefix)
    if not (prefix / "system.reg").is_file():
        return
    msi = game_dir / "Installers" / "GameInputRedist.msi"
    if gameinput_redist_ok(prefix):
        if not _redist_outdated(prefix, msi):
            _set_gameinput_registry(prefix)
            return
        info("Updating Microsoft GameInput redistributable...")
    elif not msi.exists():
        return
    else:
        info("Installing Microsoft GameInput redistributable...")
    try:
        if _extract_gameinput_redist(msi, prefix) and _set_gameinput_registry(prefix):
            ok("Microsoft GameInput redistributable ready.")
    except Exception as exc:
        warn(f"GameInput installation warning: {exc}")
