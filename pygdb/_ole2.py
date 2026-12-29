"""
Pure-Python read-only Microsoft Compound File Binary Format (OLE2 / CFBF v3 & v4)
storage-tree extractor used by `pygdb.surface_reader` and `pygdb.map_reader`.

Supports 512-byte (v3) and 4096-byte (v4) sectors, DIFAT chains, MiniFAT small
streams (<4096 B), and full slash-delimited storage paths preserving the
red-black directory tree.
"""

from __future__ import annotations

import struct

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_DIFSECT = 0xFFFFFFFC
_NOSTREAM = 0xFFFFFFFF


class Ole2ContainerError(ValueError):
    """Raised when input bytes are not a valid OLE2 Compound Binary File."""


def read_ole2_tree(data: bytes) -> dict[str, bytes]:
    """Return ``{slash_path: raw_bytes}`` for every stream in an OLE2 file."""
    if len(data) < 512 or data[:8] != OLE2_MAGIC:
        raise Ole2ContainerError(
            "Input is not an OLE2 Compound Binary file (missing D0 CF 11 E0 magic)"
        )

    major_ver = struct.unpack_from("<H", data, 26)[0]
    sec_shift = struct.unpack_from("<H", data, 30)[0]
    mini_shift = struct.unpack_from("<H", data, 32)[0]
    if sec_shift not in (9, 12):
        raise Ole2ContainerError(f"Unsupported OLE2 sector shift {sec_shift}")
    sec_size = 1 << sec_shift
    mini_sec_size = 1 << mini_shift

    first_dir = struct.unpack_from("<I", data, 48)[0]
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]
    first_mfat = struct.unpack_from("<I", data, 60)[0]
    n_mfat = struct.unpack_from("<I", data, 64)[0]
    first_difat = struct.unpack_from("<I", data, 68)[0]
    n_difat = struct.unpack_from("<I", data, 72)[0]

    fat_secs = [x for x in struct.unpack_from("<109I", data, 76) if x < _DIFSECT]
    difat_sec = first_difat
    seen_difat: set[int] = set()
    for _ in range(n_difat):
        if difat_sec >= _DIFSECT or difat_sec in seen_difat:
            break
        seen_difat.add(difat_sec)
        off = (difat_sec + 1) * sec_size
        if off + sec_size > len(data):
            break
        vals = struct.unpack_from(f"<{sec_size // 4}I", data, off)
        fat_secs.extend(x for x in vals[:-1] if x < _DIFSECT)
        difat_sec = vals[-1]

    fat: list[int] = []
    per_sec = sec_size // 4
    for fs in fat_secs:
        off = (fs + 1) * sec_size
        if off + sec_size <= len(data):
            fat.extend(struct.unpack_from(f"<{per_sec}I", data, off))

    def _read_chain(start_sec: int, expected_size: int | None = None) -> bytes:
        chunks: list[bytes] = []
        s = start_sec
        seen: set[int] = set()
        total = 0
        while s < _DIFSECT and s not in seen:
            seen.add(s)
            off = (s + 1) * sec_size
            if off >= len(data):
                break
            chunk = data[off : off + sec_size]
            chunks.append(chunk)
            total += len(chunk)
            if expected_size is not None and total >= expected_size:
                break
            if s >= len(fat):
                break
            s = fat[s]
        out = b"".join(chunks)
        return out[:expected_size] if expected_size is not None else out

    dir_bytes = _read_chain(first_dir)
    if len(dir_bytes) < 128:
        raise Ole2ContainerError("OLE2 directory stream is empty or truncated")

    nodes: list[tuple[int, str, int, int, int, int, int]] = []
    for off in range(0, len(dir_bytes), 128):
        ent = dir_bytes[off : off + 128]
        if len(ent) < 128:
            break
        nlen = struct.unpack_from("<H", ent, 64)[0]
        otype = ent[66]
        left, right, child = struct.unpack_from("<3I", ent, 68)
        s0 = struct.unpack_from("<I", ent, 116)[0]
        sz = struct.unpack_from("<Q" if major_ver == 4 else "<I", ent, 120)[0]
        nm = (
            ent[: max(0, nlen - 2)].decode("utf-16-le", errors="replace")
            if otype != 0 and nlen >= 2
            else ""
        )
        nodes.append((otype, nm, left, right, child, s0, sz))

    root = nodes[0]
    mini_stream = _read_chain(root[5], root[6]) if root[6] > 0 else b""
    mfat_bytes = _read_chain(first_mfat, n_mfat * sec_size) if n_mfat > 0 else b""
    mfat = (
        struct.unpack_from(f"<{len(mfat_bytes) // 4}I", mfat_bytes, 0)
        if mfat_bytes
        else ()
    )

    def _get_stream_bytes(s0: int, sz: int) -> bytes:
        if sz == 0:
            return b""
        if sz < mini_cutoff and mini_stream:
            chunks: list[bytes] = []
            s = s0
            seen: set[int] = set()
            total = 0
            while s < _DIFSECT and s not in seen:
                seen.add(s)
                off = s * mini_sec_size
                chunks.append(mini_stream[off : off + mini_sec_size])
                total += mini_sec_size
                if total >= sz or s >= len(mfat):
                    break
                s = mfat[s]
            return b"".join(chunks)[:sz]
        return _read_chain(s0, sz)

    streams: dict[str, bytes] = {}
    visited_nodes: set[int] = set()

    def _walk(idx: int, prefix: str) -> None:
        if idx == _NOSTREAM or idx >= len(nodes) or idx in visited_nodes:
            return
        visited_nodes.add(idx)
        otype, nm, left, right, child, s0, sz = nodes[idx]
        _walk(left, prefix)
        full = f"{prefix}/{nm}" if prefix else nm
        if otype == 2:
            streams[full] = _get_stream_bytes(s0, sz)
        elif otype in (1, 5):
            _walk(child, "" if otype == 5 else full)
        _walk(right, prefix)

    _walk(root[4], "")
    return streams
