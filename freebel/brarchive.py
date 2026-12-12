"""freebel.brarchive — Bedrock binary resource archive (.brarchive) reader/writer."""

from __future__ import annotations

import os
import posixpath
import stat
import struct
import tempfile
from pathlib import Path, PurePosixPath
from typing import Dict, Iterator, List, Optional, Tuple, Union

MAGIC = b"\x7d\x27\x25\xb1\xa0\x52\x70\x26"
HEADER_SIZE = 16
ENTRY_SIZE = 256
MAX_NAME_LEN = 247
CURRENT_VERSION = 1


class BrArchiveError(ValueError):
    """Raised when parsing or manipulating a .brarchive fails."""


class BrArchive:
    def __init__(self, entries: Optional[List[Tuple[str, bytes]]] = None, version: int = CURRENT_VERSION):
        self._entries: Dict[str, bytes] = {}
        self._order: List[str] = []
        self.version = version
        if entries:
            for name, data in entries:
                self.set(name, data)

    @classmethod
    def from_bytes(cls, data: bytes) -> "BrArchive":
        if len(data) < HEADER_SIZE:
            raise BrArchiveError("File too short to be a valid .brarchive")
        magic, count, version = struct.unpack("<8sII", data[:HEADER_SIZE])
        if magic != MAGIC:
            raise BrArchiveError(f"Invalid .brarchive magic: {magic!r}")
        table_size = count * ENTRY_SIZE
        data_start = HEADER_SIZE + table_size
        if len(data) < data_start:
            raise BrArchiveError(
                f"File truncated: expected at least {data_start} bytes for table, got {len(data)}"
            )
        entries: List[Tuple[str, bytes]] = []
        for i in range(count):
            entry_offset = HEADER_SIZE + i * ENTRY_SIZE
            entry_bytes = data[entry_offset : entry_offset + ENTRY_SIZE]
            name_len = entry_bytes[0]
            if name_len > MAX_NAME_LEN:
                raise BrArchiveError(f"Invalid entry name length {name_len} at index {i}")
            try:
                name = entry_bytes[1 : 1 + name_len].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise BrArchiveError(f"Invalid UTF-8 filename in entry {i}: {exc}") from exc
            file_offset, file_len = struct.unpack("<II", entry_bytes[248:256])
            abs_start = data_start + file_offset
            abs_end = abs_start + file_len
            if abs_end > len(data):
                raise BrArchiveError(f"Entry {name!r} extends beyond file bounds")
            entries.append((name, data[abs_start:abs_end]))
        return cls(entries=entries, version=version)

    @classmethod
    def from_file(cls, path: Union[str, Path]) -> "BrArchive":
        return cls.from_bytes(Path(path).read_bytes())

    def to_bytes(self) -> bytes:
        count = len(self._order)
        header = struct.pack("<8sII", MAGIC, count, self.version)
        table = bytearray()
        data_section = bytearray()
        current_offset = 0
        for name in self._order:
            file_bytes = self._entries[name]
            name_bytes = name.encode("utf-8")
            if len(name_bytes) > MAX_NAME_LEN:
                raise BrArchiveError(f"Filename {name!r} exceeds maximum length of {MAX_NAME_LEN}")
            entry = bytearray(ENTRY_SIZE)
            entry[0] = len(name_bytes)
            entry[1 : 1 + len(name_bytes)] = name_bytes
            entry[248:252] = struct.pack("<I", current_offset)
            entry[252:256] = struct.pack("<I", len(file_bytes))
            table.extend(entry)
            data_section.extend(file_bytes)
            current_offset += len(file_bytes)
        return header + bytes(table) + bytes(data_section)

    def write(self, path: Union[str, Path]) -> None:
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        content = self.to_bytes()
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, target)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def names(self) -> List[str]:
        return list(self._order)

    def read_bytes(self, name: str) -> bytes:
        if name not in self._entries:
            raise KeyError(f"Entry {name!r} not found in archive")
        return self._entries[name]

    def set(self, name: str, data: Union[str, bytes], encoding: str = "utf-8") -> None:
        if isinstance(data, str):
            data = data.encode(encoding)
        if name not in self._entries:
            self._order.append(name)
        self._entries[name] = bytes(data)

    def __contains__(self, name: str) -> bool:
        return name in self._entries

    def __len__(self) -> int:
        return len(self._order)

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)
