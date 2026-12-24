"""
Clean-room reader for Geosoft `.geosoft_voxel` (3D scalar grid) and
`.geosoft_vectorvoxel` (3D 3-component vector grid) binary files.

Derived entirely from public information:
  - Byte-level analysis of 16 real, publicly downloaded `.geosoft_voxel`
    and `.geosoft_vectorvoxel` files from Quebec (MERN EXAMINE) and
    Newfoundland & Labrador (GeoFiles) spanning 2008--2023 (Oasis montaj
    v7 32-bit through modern 64-bit).
  - Independent bit-exact cross-validation against paired public
    UBC-GIF `.msh`/`.mod` inversion models (3 scalar models, both
    `float32` and `float64`, uniform and variable `dz`) and against
    paired scalar component voxels (`Susc_X`, `Susc_Y`, `Susc_Z`) for
    3-component `.geosoft_vectorvoxel` models.
  - Shared Geosoft container primitives already established in this
    project: the `0x0FF000FF`/`0x1EE100FF` object/member TLV framing and
    560-byte `IPJ` record (docs/spec.md section 8), the 16-byte
    `0f 0e ff fe 12 34 56 78` compressed stream wrapper (zlib and
    canonical LZRW1, docs/spec.md section 7), and the `GS_TYPE` enum and
    dummy sentinels (docs/spec.md section 4).

No Geosoft software of any kind was installed, imported, or executed to
produce this code. Reading only: writing/mutating Geosoft voxel files is
out of scope.
"""

from __future__ import annotations

import math
import os
import struct
import warnings
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .gdb_reader import GS_TYPE_DUMMY_VALUE, GS_TYPE_NUMPY_DTYPE
from .lzrw1 import (
    CHUNK_MAGIC,
    DB_COMP_SIZE,
    DB_COMP_SPEED,
    LZRW1DecodeError,
    decode_speed_blob,
    decode_speed_chunk,
    parse_chunk_header,
)
from .registry import (
    _GXF_METHOD_PARAMETERS,
    _IPJ_METHOD_LAYOUTS,
    _IPJ_SLOTS,
    _RADIANS_TO_ARC_SECONDS,
    ProjectionParameters,
)

TLV_GROUP_MAGIC = 0x0FF000FF  # b"\xff\x00\xf0\x0f"
TLV_CHUNK_MAGIC = 0x1EE100FF  # b"\xff\x00\xe1\x1e"
TLV_HEADER_SIZE = 32

VOX_OBJECT_SENTINEL = 0xFFCC1A00  # b"\x00\x1a\xcc\xff"
VOX_OBJECT_MAGIC = 0x564F5801  # b"\x01XOV"
VOX_PREHEADER_SIZE = 96

_IPJ_GATE_TAG = b" JPI"
_IPJ_MEMBER0_SIZE = 560
_IPJ_DUMMY_FLOAT = -1.0e32
_ST_TAG = b"  TS"

# Maps Geosoft GS_TYPE codes to (name, numpy_dtype, n_components, dummy_value).
# Codes 4 (GS_FLOAT), 5 (GS_DOUBLE), and 10 (GS_FLOAT3D) are [CONFIRMED] on
# real public .geosoft_voxel / .geosoft_vectorvoxel files with exact witness
# verification. Codes 0-3, 6-9 match pygdb.gdb_reader's GS_TYPE table and code
# 11 (GS_DOUBLE3D) matches the published GX API enum ([LIKELY] for voxels
# until observed on a real file).
VOX_DTYPE_SPEC: dict[int, tuple[str, str, int, int | float]] = {
    0: ("GS_BYTE", GS_TYPE_NUMPY_DTYPE[0], 1, GS_TYPE_DUMMY_VALUE[0]),
    1: ("GS_USHORT", GS_TYPE_NUMPY_DTYPE[1], 1, GS_TYPE_DUMMY_VALUE[1]),
    2: ("GS_SHORT", GS_TYPE_NUMPY_DTYPE[2], 1, GS_TYPE_DUMMY_VALUE[2]),
    3: ("GS_LONG", GS_TYPE_NUMPY_DTYPE[3], 1, GS_TYPE_DUMMY_VALUE[3]),
    4: ("GS_FLOAT", GS_TYPE_NUMPY_DTYPE[4], 1, GS_TYPE_DUMMY_VALUE[4]),
    5: ("GS_DOUBLE", GS_TYPE_NUMPY_DTYPE[5], 1, GS_TYPE_DUMMY_VALUE[5]),
    6: ("GS_UBYTE", GS_TYPE_NUMPY_DTYPE[6], 1, GS_TYPE_DUMMY_VALUE[6]),
    7: ("GS_ULONG", GS_TYPE_NUMPY_DTYPE[7], 1, GS_TYPE_DUMMY_VALUE[7]),
    8: ("GS_LONG64", GS_TYPE_NUMPY_DTYPE[8], 1, GS_TYPE_DUMMY_VALUE[8]),
    9: ("GS_ULONG64", GS_TYPE_NUMPY_DTYPE[9], 1, GS_TYPE_DUMMY_VALUE[9]),
    10: ("GS_FLOAT3D", "<f4", 3, -1.0e32),
    11: ("GS_DOUBLE3D", "<f8", 3, -1.0e32),
}

_CONFIRMED_VOX_DTYPES = frozenset({4, 5, 10})


class VoxelParseWarning(RuntimeWarning):
    """
    Warned on recoverable anomalies when reading a `.geosoft_voxel` or
    `.geosoft_vectorvoxel` file.

    Issued for truncated or corrupt tiles, trailing metadata missing or
    malformed, or a `GS_TYPE` code not yet confirmed on real voxel files.
    Consistent with `GDBParseWarning` and `GRDParseWarning`: returns
    whatever voxel data could be decoded rather than raising over a
    single corrupt brick or optional metadata section.
    """


def _warn(msg: str) -> None:
    warnings.warn(msg, VoxelParseWarning, stacklevel=3)


def _read_tlv_header(
    buf: bytes, pos: int, end: int
) -> tuple[int, int, int, bytes, bool]:
    """
    Decode one 32-byte Geosoft TLV object/member header.

    Returns ``(magic, payload_len, version, tag_bytes, legacy_32bit)``.

    Notes
    -----
    **[CONFIRMED]** on 16 real files: 64-bit Oasis montaj writes the
    payload length as a little-endian ``uint64`` at ``+4..+11`` (high
    32 bits zero for normal metadata/header chunks), while 32-bit Oasis
    montaj v7 (observed on 3 real 2008 Buchans voxels) writes a
    ``uint32`` at ``+4..+7`` and leaves uninitialized memory in
    ``+8..+11``. If the 64-bit length fits within ``end`` it is used as
    is; otherwise if ``len_hi != 0`` and ``pos + 32 + len_lo <= end``
    the header is decoded in legacy 32-bit mode.
    """
    if pos + TLV_HEADER_SIZE > end:
        raise ValueError(
            f"truncated TLV header at offset {pos:#x} (need 32 B, {end - pos} B left)"
        )
    magic, len_lo, len_hi, version = struct.unpack_from("<4I", buf, pos)
    if magic not in (TLV_GROUP_MAGIC, TLV_CHUNK_MAGIC):
        raise ValueError(
            f"unexpected TLV magic {magic:#010x} at offset {pos:#x} "
            f"(expected {TLV_GROUP_MAGIC:#010x} or {TLV_CHUNK_MAGIC:#010x})"
        )
    len_64 = (len_hi << 32) | len_lo
    legacy_32bit = False
    if pos + TLV_HEADER_SIZE + len_64 <= end:
        plen = len_64
    elif len_hi != 0 and pos + TLV_HEADER_SIZE + len_lo <= end:
        plen = len_lo
        legacy_32bit = True
    else:
        raise ValueError(
            f"TLV payload length {len_64} (lo={len_lo}, hi={len_hi:#x}) "
            f"at offset {pos:#x} exceeds buffer end {end:#x}"
        )
    tag = buf[pos + 16 : pos + 32]
    return magic, plen, version, tag, legacy_32bit


def _decompress_geosoft_stream(
    buf: bytes, *, expected_size: int | None = None
) -> bytes:
    """
    Decompress one Geosoft ``0f 0e ff fe 12 34 56 78`` compressed stream.

    Supports ``comp_type == 2`` (zlib, **[CONFIRMED]** across all 16 real
    files for both tile directories and tiles), ``comp_type == 1``
    (canonical LZRW1 via `pygdb.lzrw1`, **[CONFIRMED]** in embedded
    `VOXS` sections), and ``comp_type == 0`` (uncompressed raw payload,
    **[LIKELY]**).
    """
    if len(buf) < 16 or buf[:8] != CHUNK_MAGIC:
        raise ValueError("missing 8-byte Geosoft stream magic (0f0efffe12345678)")
    comp_type, _flag = struct.unpack_from("<2I", buf, 8)
    if comp_type == DB_COMP_SIZE:
        return zlib.decompress(buf[16:])
    if comp_type == DB_COMP_SPEED:
        if expected_size is not None:
            return bytes(decode_speed_blob(buf, 0, expected_size))
        chunk = parse_chunk_header(buf, 0)
        return bytes(decode_speed_chunk(buf, chunk))
    if comp_type == 0:
        return buf[16:]
    raise ValueError(f"unsupported Geosoft stream compression type {comp_type}")


def _read_cstr(buf: bytes, offset: int, max_len: int = 64) -> str:
    """Read a NUL-terminated Latin-1/ASCII string from a fixed-width slot."""
    raw = buf[offset : offset + max_len]
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("latin1", errors="replace")


def _parse_ipj_group(
    group_bytes: bytes,
) -> tuple[ProjectionParameters | None, str | None, int | None]:
    """
    Parse a `VOXINFO` nested ``IPJ`` TLV group.

    Member 0 is the exact 560-byte Geosoft `IPJ` projection record already
    confirmed in `.gdb` administrative blobs (docs/spec.md section 8,
    shifted by ``-92`` bytes because `.geosoft_voxel` stores the member
    body directly without a `.gdb` blob preamble). Optional member 4
    (72 bytes) stores ``authority`` (64-byte C-string, e.g. ``"EPSG"``)
    and ``code`` (``uint32``, e.g. ``26720``).
    """
    members: dict[int, bytes] = {}
    pos = 0
    end = len(group_bytes)
    while pos + TLV_HEADER_SIZE <= end:
        try:
            magic, plen, _ver, tag, _leg = _read_tlv_header(group_bytes, pos, end)
        except ValueError:
            break
        if magic == TLV_CHUNK_MAGIC:
            members[tag[0]] = group_bytes[
                pos + TLV_HEADER_SIZE : pos + TLV_HEADER_SIZE + plen
            ]
        pos += TLV_HEADER_SIZE + plen

    epsg_authority: str | None = None
    epsg_code: int | None = None
    if 4 in members and len(members[4]) >= 68:
        auth = _read_cstr(members[4], 0, 64).strip()
        code = struct.unpack_from("<I", members[4], 64)[0]
        if auth and code:
            epsg_authority = auth
            epsg_code = int(code)

    m0 = members.get(0)
    if m0 is None or len(m0) < _IPJ_MEMBER0_SIZE or m0[4:8] != _IPJ_GATE_TAG:
        return None, epsg_authority, epsg_code

    name = _read_cstr(m0, 0x00C, 64)
    method_code = struct.unpack_from("<i", m0, 0x04C)[0]
    datum_name = _read_cstr(m0, 0x058, 64)
    ellipsoid_name = _read_cstr(m0, 0x098, 64)
    semi_major_axis = struct.unpack_from("<d", m0, 0x0D8)[0]
    eccentricity = struct.unpack_from("<d", m0, 0x0E0)[0]

    def _opt_double(off: int) -> float | None:
        v = struct.unpack_from("<d", m0, off)[0]
        return None if v == _IPJ_DUMMY_FLOAT else v

    # Unknown/unset projection (observed on 2008 Buchans voxels whose XML
    # sidecar declares `<projection type="UNKNOWN"/>`): all strings empty
    # and ellipsoid parameters set to rDUMMY.
    if (
        not name
        and not datum_name
        and not ellipsoid_name
        and semi_major_axis == _IPJ_DUMMY_FLOAT
    ):
        return None, epsg_authority, epsg_code

    transform_name: str | None = _read_cstr(m0, 0x0F0, 64) or None
    if transform_name is not None and " to " not in transform_name:
        transform_name = None

    raw_transform = struct.unpack_from("<7d", m0, 0x130)
    if _IPJ_DUMMY_FLOAT in raw_transform:
        transform_gxf: tuple[float, ...] | None = None
    else:
        transform_gxf = (
            raw_transform[:3]
            + tuple(v * _RADIANS_TO_ARC_SECONDS for v in raw_transform[3:6])
            + ((raw_transform[6] - 1.0) * 1e6,)
        )

    units_name = _read_cstr(m0, 0x168, 64) or None
    units_factor = _opt_double(0x1A8)
    projection_name = _read_cstr(m0, 0x1B0, 64) or None
    raw_params = struct.unpack_from("<8d", m0, 0x1F0)
    slots = tuple(None if v == _IPJ_DUMMY_FLOAT else v for v in raw_params)

    slot_map = _IPJ_SLOTS.get(method_code, {})
    named = {key: slots[slot] for key, slot in slot_map.items()}
    method_layout = _IPJ_METHOD_LAYOUTS.get(method_code)
    if method_layout is not None:
        method_name, positions = method_layout
        param_names = _GXF_METHOD_PARAMETERS[method_name]
        method_parameters = {
            pname: slots[sidx] for pname, sidx in zip(param_names, positions)
        }
        parameter_source: str | None = "binary"
    else:
        method_name = None
        method_parameters = {}
        parameter_source = None

    proj = ProjectionParameters(
        name=name,
        datum_name=datum_name,
        ellipsoid_name=ellipsoid_name,
        datum_transform_name=transform_name,
        semi_major_axis=semi_major_axis,
        eccentricity=eccentricity,
        central_meridian=named.get("central_meridian"),
        scale_factor=named.get("scale_factor"),
        false_easting=named.get("false_easting"),
        false_northing=named.get("false_northing"),
        method_code=method_code,
        latitude_of_origin=named.get("latitude_of_origin"),
        standard_parallel_1=named.get("standard_parallel_1"),
        standard_parallel_2=named.get("standard_parallel_2"),
        parameters=slots,
        method=method_name,
        method_parameters=method_parameters,
        parameter_source=parameter_source,
        prime_meridian=_opt_double(0x0E8),
        datum_transform_parameters=transform_gxf,
        units_name=units_name,
        units_factor=units_factor,
        projection_name=projection_name,
    )
    return proj, epsg_authority, epsg_code


@dataclass(frozen=True)
class VoxelStats:
    """
    Summary statistics stored in a voxel's trailing `VOXINFO` -> `ST` group.

    Attributes
    ----------
    valid_count : int
        Number of non-dummy cells (**[CONFIRMED]** exact match to decoded
        voxel data across scalar and vector files).
    dummy_count : int
        Number of dummy/no-data cells (`valid_count + dummy_count ==
        nx * ny * nz`).
    minimum : float
        Minimum valid cell value (or minimum Euclidean vector magnitude
        ``||V||`` for `.geosoft_vectorvoxel`).
    shift : float
        Origin shift subtracted from values before accumulating
        `sum_shifted` and `sum_sq_shifted` for numerical stability
        (equals `minimum` on every real file checked).
    maximum : float
        Maximum valid cell value (or maximum vector magnitude).
    sum_shifted : float
        ``sum(x - shift)`` over all valid cells.
    sum_sq_shifted : float
        ``sum((x - shift) ** 2)`` over all valid cells.
    """

    valid_count: int
    dummy_count: int
    minimum: float
    shift: float
    maximum: float
    sum_shifted: float
    sum_sq_shifted: float

    @property
    def mean(self) -> float | None:
        """
        Arithmetic mean of valid values (or ``None`` if `valid_count == 0`).

        Returns
        -------
        float or None
        """
        if self.valid_count <= 0:
            return None
        return self.shift + self.sum_shifted / self.valid_count

    @property
    def std(self) -> float | None:
        """
        Population standard deviation of valid values (or ``None`` if empty).

        Returns
        -------
        float or None
        """
        if self.valid_count <= 0:
            return None
        mean_shifted = self.sum_shifted / self.valid_count
        var = max(0.0, self.sum_sq_shifted / self.valid_count - mean_shifted**2)
        return math.sqrt(var)


def _parse_st_group(group_bytes: bytes) -> VoxelStats | None:
    """Parse member 0 of a `VOXINFO` nested ``ST`` statistics TLV group."""
    pos = 0
    end = len(group_bytes)
    while pos + TLV_HEADER_SIZE <= end:
        try:
            magic, plen, _ver, tag, _leg = _read_tlv_header(group_bytes, pos, end)
        except ValueError:
            break
        if magic == TLV_CHUNK_MAGIC and tag[0] == 0 and plen >= 60:
            body = group_bytes[pos + TLV_HEADER_SIZE : pos + TLV_HEADER_SIZE + plen]
            sentinel = struct.unpack_from("<I", body, 0)[0]
            if sentinel == VOX_OBJECT_SENTINEL and body[4:8] == _ST_TAG:
                valid_cnt, dummy_cnt = struct.unpack_from("<2I", body, 12)
                vmin, vshift, vmax, sum_s, sumsq_s = struct.unpack_from("<5d", body, 20)
                return VoxelStats(
                    valid_count=valid_cnt,
                    dummy_count=dummy_cnt,
                    minimum=vmin,
                    shift=vshift,
                    maximum=vmax,
                    sum_shifted=sum_s,
                    sum_sq_shifted=sumsq_s,
                )
        pos += TLV_HEADER_SIZE + plen
    return None


@dataclass(frozen=True)
class VoxelHeader:
    """
    Parsed header of a `.geosoft_voxel` or `.geosoft_vectorvoxel` file.

    Attributes
    ----------
    dtype_code : int
        Geosoft `GS_TYPE` code (`4` = `GS_FLOAT`, `5` = `GS_DOUBLE`,
        `10` = `GS_FLOAT3D` 3-component vector).
    dtype_name : str
        Human-readable `GS_*` type name.
    n_components : int
        Components per cell (`1` for scalar voxels, `3` for vector voxels).
    version : int
        Format flag/version field at pre-header offset `+12` (`1` on all
        observed real files).
    nx, ny, nz : int
        Grid dimensions along X (East), Y (North), and Z (Elevation,
        bottom-to-top).
    ntx, nty, ntz : int
        Tile-grid dimensions along X, Y, and Z (`ceil(n / tile_size)`).
    tile_size : int
        Cubic brick edge length in cells (`16` on all observed real files,
        i.e. `16 x 16 x 16 = 4,096` cells per brick).
    n_tiles : int
        Total entries in the tile directory (`ntx * nty * ntz`).
    non_empty_tiles : int
        Number of tiles with stored compressed data (`comp_size > 0`);
        all other tiles consist entirely of dummy cells.
    tile_data_offset : int
        Absolute byte offset where Section 1 (compressed tiles) begins.
    tile_data_bytes : int
        Total byte length of Section 1 (compressed tiles).
    voxs_section_bytes : int
        Total byte length of Section 2 (embedded `VOXS` spatial display
        cache; `0` if absent).
    voxinfo_offset : int
        Absolute byte offset where the trailing `VOXINFO` metadata group
        begins (`tile_data_offset + tile_data_bytes + voxs_section_bytes`).
    legacy_32bit_tlv : bool
        True if the file's outer TLV header carried non-zero uninitialized
        high-32-bit length bytes (observed on 2008 32-bit Oasis montaj v7
        files).
    """

    dtype_code: int
    dtype_name: str
    n_components: int
    version: int
    nx: int
    ny: int
    nz: int
    ntx: int
    nty: int
    ntz: int
    tile_size: int
    n_tiles: int
    non_empty_tiles: int
    tile_data_offset: int
    tile_data_bytes: int
    voxs_section_bytes: int
    voxinfo_offset: int
    legacy_32bit_tlv: bool = False

    @property
    def is_vector(self) -> bool:
        """
        Whether this voxel stores 3-component vectors rather than scalars.

        Returns
        -------
        bool
        """
        return self.n_components > 1

    @property
    def shape(self) -> tuple[int, ...]:
        """
        Decoded array shape: ``(nx, ny, nz)`` for scalar or ``(nx, ny, nz, 3)`` for vector.

        Returns
        -------
        tuple of int
        """
        if self.n_components == 1:
            return (self.nx, self.ny, self.nz)
        return (self.nx, self.ny, self.nz, self.n_components)


@dataclass
class VoxelData:
    """
    Decoded `.geosoft_voxel` or `.geosoft_vectorvoxel` 3D volume and metadata.

    Attributes
    ----------
    header : VoxelHeader
        Parsed binary header and tile layout metadata.
    values : numpy.ndarray
        3D scalar array of shape ``(nx, ny, nz)`` or 4D vector array of
        shape ``(nx, ny, nz, 3)`` with components ``(Vx, Vy, Vz)``.
        Axis 0 is X (West-to-East), axis 1 is Y (South-to-North), and
        axis 2 is Z (**bottom-to-top** — opposite UBC-GIF `.mod`).
    origin : tuple of (float, float, float)
        ``(ox, oy, oz)`` world coordinates of the **center** of cell
        ``(0, 0, 0)`` (bottom-SW corner cell), matching Geosoft's
        on-disk `VOXINFO` convention.
    cell_sizes_x, cell_sizes_y, cell_sizes_z : numpy.ndarray
        1D `float64` arrays of cell widths along X, Y, and Z (lengths
        `nx`, `ny`, `nz`; Z ordered bottom-to-top).
    projection : ProjectionParameters or None
        Decoded `IPJ` coordinate reference system, or `None` if the voxel
        has an unknown/unset projection.
    epsg_authority : str or None
        Authority name from optional `IPJ` member 4 (e.g. ``"EPSG"``).
    epsg_code : int or None
        Numeric CRS code from optional `IPJ` member 4 (e.g. ``26720``).
    stats : VoxelStats or None
        Summary statistics from `VOXINFO` -> `ST`, if present.
    guids : tuple of bytes
        Raw 16-byte sibling chunk payloads from `VOXINFO` (members 1, 2).
    dummies_masked : bool
        True if floating-point Geosoft dummy sentinels (``-1e32``) were
        replaced with ``NaN``.
    path : str or None
        Source file path when read from disk; `None` when read from bytes.
    """

    header: VoxelHeader
    values: np.ndarray = field(repr=False)
    origin: tuple[float, float, float]
    cell_sizes_x: np.ndarray = field(repr=False)
    cell_sizes_y: np.ndarray = field(repr=False)
    cell_sizes_z: np.ndarray = field(repr=False)
    projection: ProjectionParameters | None = None
    epsg_authority: str | None = None
    epsg_code: int | None = None
    stats: VoxelStats | None = None
    guids: tuple[bytes, ...] = ()
    dummies_masked: bool = True
    path: str | None = None

    @property
    def shape(self) -> tuple[int, ...]:
        """
        Shape of `values`: ``(nx, ny, nz)`` or ``(nx, ny, nz, 3)``.

        Returns
        -------
        tuple of int
        """
        return self.values.shape

    @property
    def is_vector(self) -> bool:
        """
        True if this is a 3-component vector voxel (`.geosoft_vectorvoxel`).

        Returns
        -------
        bool
        """
        return self.header.is_vector

    @staticmethod
    def _axis_edges(origin_center: float, widths: np.ndarray) -> np.ndarray:
        if len(widths) == 0:
            return np.array([origin_center], dtype=np.float64)
        start = origin_center - 0.5 * float(widths[0])
        edges = np.empty(len(widths) + 1, dtype=np.float64)
        edges[0] = start
        np.cumsum(widths, out=edges[1:])
        edges[1:] += start
        return edges

    @staticmethod
    def _axis_centers(origin_center: float, widths: np.ndarray) -> np.ndarray:
        edges = VoxelData._axis_edges(origin_center, widths)
        return 0.5 * (edges[:-1] + edges[1:])

    @property
    def x_edges(self) -> np.ndarray:
        """
        Cell boundary coordinates along X (length ``nx + 1``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_edges(self.origin[0], self.cell_sizes_x)

    @property
    def y_edges(self) -> np.ndarray:
        """
        Cell boundary coordinates along Y (length ``ny + 1``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_edges(self.origin[1], self.cell_sizes_y)

    @property
    def z_edges(self) -> np.ndarray:
        """
        Cell boundary coordinates along Z, bottom-to-top (length ``nz + 1``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_edges(self.origin[2], self.cell_sizes_z)

    @property
    def x_centers(self) -> np.ndarray:
        """
        Cell-center coordinates along X (length ``nx``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_centers(self.origin[0], self.cell_sizes_x)

    @property
    def y_centers(self) -> np.ndarray:
        """
        Cell-center coordinates along Y (length ``ny``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_centers(self.origin[1], self.cell_sizes_y)

    @property
    def z_centers(self) -> np.ndarray:
        """
        Cell-center coordinates along Z, bottom-to-top (length ``nz``).

        Returns
        -------
        numpy.ndarray
        """
        return self._axis_centers(self.origin[2], self.cell_sizes_z)

    @property
    def origin_corner(self) -> tuple[float, float, float]:
        """
        World coordinates of the outer bottom-SW corner of cell ``(0, 0, 0)``.

        Returns
        -------
        tuple of (float, float, float)
        """
        return (
            float(self.x_edges[0]),
            float(self.y_edges[0]),
            float(self.z_edges[0]),
        )

    @property
    def bounds(self) -> tuple[float, float, float, float, float, float]:
        """
        Outer spatial bounding box ``(xmin, xmax, ymin, ymax, zmin, zmax)``.

        Returns
        -------
        tuple of float
        """
        xe, ye, ze = self.x_edges, self.y_edges, self.z_edges
        return (
            float(xe[0]),
            float(xe[-1]),
            float(ye[0]),
            float(ye[-1]),
            float(ze[0]),
            float(ze[-1]),
        )

    @property
    def magnitude(self) -> np.ndarray:
        """
        Euclidean vector magnitude ``sqrt(Vx^2 + Vy^2 + Vz^2)`` of shape ``(nx, ny, nz)``.

        Returns
        -------
        numpy.ndarray

        Raises
        ------
        ValueError
            If called on a scalar voxel (`is_vector` is False).
        """
        if not self.is_vector:
            raise ValueError("magnitude is only defined for vector voxels")
        arr = self.values.astype(np.float64, copy=False)
        if not self.dummies_masked:
            dm = np.any(arr <= -1.0e31, axis=-1)
            mag = np.linalg.norm(arr, axis=-1)
            mag[dm] = np.nan
            return mag
        return np.linalg.norm(arr, axis=-1)

    def to_xarray(self, name: str = "value"):
        """
        Convert this voxel into an `xarray.Dataset` indexed by `(x, y, z)`.

        Needs the optional `xarray` dependency
        (``pip install python-gdb[xarray]``), imported lazily here.

        Parameters
        ----------
        name : str, default "value"
            Base variable name for scalar voxels (or prefix for vector
            voxels, which expose ``f"{name}_x"``, ``f"{name}_y"``,
            ``f"{name}_z"``, and ``f"{name}_magnitude"``).

        Returns
        -------
        xarray.Dataset

        Raises
        ------
        ImportError
            If `xarray` is not installed.
        """
        try:
            import xarray as xr
        except ImportError as e:
            raise ImportError(
                "to_xarray() needs the optional 'xarray' dependency -- "
                "install with `pip install python-gdb[xarray]`"
            ) from e

        # Guard against reserved coordinate names colliding with data_vars.
        reserved = {"x", "y", "z", "dx", "dy", "dz"}
        var_base = name
        if var_base in reserved:
            var_base = f"voxel_{var_base}"
            _warn(
                f"variable name {name!r} collides with a reserved coordinate "
                f"name -- using {var_base!r} instead"
            )

        data_vars: dict[str, tuple[tuple[str, ...], np.ndarray]] = {}
        if self.is_vector:
            data_vars[f"{var_base}_x"] = (("x", "y", "z"), self.values[..., 0])
            data_vars[f"{var_base}_y"] = (("x", "y", "z"), self.values[..., 1])
            data_vars[f"{var_base}_z"] = (("x", "y", "z"), self.values[..., 2])
            data_vars[f"{var_base}_magnitude"] = (("x", "y", "z"), self.magnitude)
        else:
            data_vars[var_base] = (("x", "y", "z"), self.values)

        attrs: dict[str, object] = {
            "dtype_name": self.header.dtype_name,
            "is_vector": self.is_vector,
            "origin_center": self.origin,
            "origin_corner": self.origin_corner,
            "bounds": self.bounds,
        }
        if self.path is not None:
            attrs["path"] = self.path
        if self.projection is not None:
            attrs["crs_name"] = self.projection.name
            attrs["datum_name"] = self.projection.datum_name
            if self.projection.units_name is not None:
                attrs["units"] = self.projection.units_name
        if self.epsg_authority and self.epsg_code:
            attrs["epsg"] = f"{self.epsg_authority}:{self.epsg_code}"

        return xr.Dataset(
            data_vars,
            coords={
                "x": ("x", self.x_centers),
                "y": ("y", self.y_centers),
                "z": ("z", self.z_centers),
                "dx": ("x", self.cell_sizes_x),
                "dy": ("y", self.cell_sizes_y),
                "dz": ("z", self.cell_sizes_z),
            },
            attrs=attrs,
        )

    def to_geoh5(
        self,
        path: str | os.PathLike[str],
        *,
        name: str | None = None,
        data_name: str = "value",
    ) -> None:
        """
        Export this voxel to a `geoh5py.objects.BlockModel` in a `.geoh5` file.

        Needs the optional `geoh5py` dependency
        (``pip install python-gdb[geoh5]``), imported lazily here.

        Parameters
        ----------
        path : str or path-like
            Destination `.geoh5` workspace path (created or appended to
            via ``Workspace(path)``).
        name : str, optional
            `BlockModel` object name inside the workspace. Defaults to
            the source filename stem when `self.path` is set, else
            ``"Voxel"``.
        data_name : str, default "value"
            Property name for scalar data (or prefix for vector
            components ``_x``, ``_y``, ``_z``, and ``_magnitude``).

        Raises
        ------
        ImportError
            If `geoh5py` is not installed.

        Notes
        -----
        `geoh5py.objects.BlockModel.centroids` constructs its 3D grid via
        ``np.meshgrid(u, v, z)`` (default ``indexing="xy"``), so cell
        ordering is ``(ny, nx, nz)`` flattened in C-order (``z`` fastest,
        then ``x``, then ``y``). This method transposes `(nx, ny, nz)` to
        `(ny, nx, nz)` before raveling so every exported cell value lands
        on its exact corresponding centroid.
        """
        try:
            from geoh5py.objects import BlockModel
            from geoh5py.workspace import Workspace
        except ImportError as e:
            raise ImportError(
                "to_geoh5() needs the optional 'geoh5py' dependency -- "
                "install with `pip install python-gdb[geoh5]`"
            ) from e

        obj_name = (
            name
            if name is not None
            else (Path(self.path).stem if self.path else "Voxel")
        )
        u_delim = np.concatenate(([0.0], np.cumsum(self.cell_sizes_x)))
        v_delim = np.concatenate(([0.0], np.cumsum(self.cell_sizes_y)))
        z_delim = np.concatenate(([0.0], np.cumsum(self.cell_sizes_z)))

        def _ravel_for_geoh5(arr_xyz: np.ndarray) -> np.ndarray:
            return np.ascontiguousarray(arr_xyz.transpose(1, 0, 2)).ravel(order="C")

        if self.is_vector:
            data_dict = {
                f"{data_name}_x": {"values": _ravel_for_geoh5(self.values[..., 0])},
                f"{data_name}_y": {"values": _ravel_for_geoh5(self.values[..., 1])},
                f"{data_name}_z": {"values": _ravel_for_geoh5(self.values[..., 2])},
                f"{data_name}_magnitude": {"values": _ravel_for_geoh5(self.magnitude)},
            }
        else:
            data_dict = {data_name: {"values": _ravel_for_geoh5(self.values)}}

        out_path = Path(path)
        ws_ctx = (
            Workspace(str(out_path))
            if out_path.exists()
            else Workspace.create(str(out_path))
        )
        with ws_ctx as ws:
            bm = BlockModel.create(
                ws,
                name=obj_name,
                origin=np.asarray(self.origin_corner, dtype=np.float64),
                u_cell_delimiters=u_delim,
                v_cell_delimiters=v_delim,
                z_cell_delimiters=z_delim,
            )
            bm.add_data(data_dict)


def _load_bytes(
    source: str | os.PathLike[str] | bytes | bytearray | memoryview,
) -> tuple[bytes, str | None]:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source), None
    path_str = os.fspath(source)
    with open(path_str, "rb") as f:
        return f.read(), path_str


def _parse_header_and_tiles(
    data: bytes,
) -> tuple[VoxelHeader, list[tuple[int, int]]]:
    """Parse outer `VOX` TLV group, 96-byte pre-header, and tile directory."""
    n = len(data)
    m0, l0, _v0, t0, leg0 = _read_tlv_header(data, 0, n)
    tag0 = t0.rstrip(b"\x00").decode("latin1", errors="replace")
    if m0 != TLV_GROUP_MAGIC or tag0 != "VOX":
        raise ValueError(
            f"not a Geosoft voxel file: expected GROUP 'VOX', got "
            f"magic={m0:#010x} tag={tag0!r}"
        )

    inner_end = TLV_HEADER_SIZE + l0
    m1, l1, _v1, _t1, leg1 = _read_tlv_header(data, TLV_HEADER_SIZE, inner_end)
    if m1 != TLV_CHUNK_MAGIC or l1 < VOX_PREHEADER_SIZE + 16:
        raise ValueError(
            f"malformed VOX header chunk: magic={m1:#010x} length={l1}"
        )

    body1 = data[2 * TLV_HEADER_SIZE : 2 * TLV_HEADER_SIZE + l1]
    (
        obj_sentinel,
        vox_magic,
        dtype_code,
        version,
        nx,
        ny,
        nz,
        ntx,
        nty,
        ntz,
        tile_size,
        n_tiles,
    ) = struct.unpack_from("<12I", body1, 0)

    if obj_sentinel != VOX_OBJECT_SENTINEL or vox_magic != VOX_OBJECT_MAGIC:
        raise ValueError(
            f"unexpected VOX object magic ({obj_sentinel:#010x}, {vox_magic:#010x}); "
            f"expected ({VOX_OBJECT_SENTINEL:#010x}, {VOX_OBJECT_MAGIC:#010x})"
        )

    if dtype_code not in VOX_DTYPE_SPEC:
        raise NotImplementedError(f"unsupported Geosoft voxel dtype_code={dtype_code}")

    if dtype_code not in _CONFIRMED_VOX_DTYPES:
        _warn(
            f"voxel dtype_code={dtype_code} ({VOX_DTYPE_SPEC[dtype_code][0]}) "
            f"is [LIKELY] from the GX API enum but has not yet been confirmed "
            f"on a real public voxel file"
        )

    tile_table_stream_bytes = struct.unpack_from("<I", body1, 0x4C)[0]
    tile_data_bytes, voxs_section_bytes = struct.unpack_from("<2Q", body1, 0x50)

    stream_slice = body1[VOX_PREHEADER_SIZE:]
    if (
        tile_table_stream_bytes > 0
        and tile_table_stream_bytes <= len(stream_slice)
    ):
        stream_slice = stream_slice[:tile_table_stream_bytes]

    tbl_raw = _decompress_geosoft_stream(
        stream_slice, expected_size=n_tiles * 12
    )
    if len(tbl_raw) < n_tiles * 12:
        raise ValueError(
            f"tile directory truncated: got {len(tbl_raw)} B, expected {n_tiles * 12} B"
        )
    tiles = [struct.unpack_from("<QI", tbl_raw, i * 12) for i in range(n_tiles)]
    non_empty = sum(1 for _off, sz in tiles if sz > 0)

    dtype_name, _np_dt, n_comp, _dummy = VOX_DTYPE_SPEC[dtype_code]
    data_base = TLV_HEADER_SIZE + l0
    voxinfo_offset = data_base + tile_data_bytes + voxs_section_bytes

    header = VoxelHeader(
        dtype_code=dtype_code,
        dtype_name=dtype_name,
        n_components=n_comp,
        version=version,
        nx=nx,
        ny=ny,
        nz=nz,
        ntx=ntx,
        nty=nty,
        ntz=ntz,
        tile_size=tile_size,
        n_tiles=n_tiles,
        non_empty_tiles=non_empty,
        tile_data_offset=data_base,
        tile_data_bytes=tile_data_bytes,
        voxs_section_bytes=voxs_section_bytes,
        voxinfo_offset=voxinfo_offset,
        legacy_32bit_tlv=leg0 or leg1,
    )
    return header, tiles


def read_voxel_header(
    source: str | os.PathLike[str] | bytes | bytearray | memoryview,
) -> VoxelHeader:
    """
    Parse only the header and tile directory of a Geosoft voxel file.

    Does not decompress any 3D data bricks or parse the trailing
    `VOXINFO` section.

    Parameters
    ----------
    source : str, path-like, or bytes-like
        Path to a `.geosoft_voxel` / `.geosoft_vectorvoxel` file, or its
        raw bytes.

    Returns
    -------
    VoxelHeader
        Parsed grid dimensions, data type, tile counts, and section offsets.

    Raises
    ------
    ValueError
        If the file does not start with a valid `VOX` TLV header.
    NotImplementedError
        If `dtype_code` is not a recognized `GS_TYPE` value.
    """
    data, _path = _load_bytes(source)
    header, _tiles = _parse_header_and_tiles(data)
    return header


def _parse_voxinfo(
    data: bytes, header: VoxelHeader
) -> tuple[
    tuple[float, float, float],
    np.ndarray,
    np.ndarray,
    np.ndarray,
    ProjectionParameters | None,
    str | None,
    int | None,
    VoxelStats | None,
    tuple[bytes, ...],
]:
    """Parse trailing `VOXINFO` TLV group (origin, cell widths, IPJ, ST, GUIDs)."""
    default_origin = (0.0, 0.0, 0.0)
    default_dx = np.ones(header.nx, dtype=np.float64)
    default_dy = np.ones(header.ny, dtype=np.float64)
    default_dz = np.ones(header.nz, dtype=np.float64)

    n = len(data)
    if header.voxinfo_offset >= n:
        _warn(
            f"VOXINFO section missing (expected at {header.voxinfo_offset:#x}, "
            f"file size {n:#x}) -- using unit cell sizes and zero origin"
        )
        return (
            default_origin,
            default_dx,
            default_dy,
            default_dz,
            None,
            None,
            None,
            None,
            (),
        )

    try:
        mg, plen, _ver, tag, _leg = _read_tlv_header(data, header.voxinfo_offset, n)
    except ValueError as e:
        _warn(f"malformed VOXINFO header ({e}) -- using unit cell sizes")
        return (
            default_origin,
            default_dx,
            default_dy,
            default_dz,
            None,
            None,
            None,
            None,
            (),
        )

    tag_s = tag.rstrip(b"\x00").decode("latin1", errors="replace")
    if mg != TLV_GROUP_MAGIC or tag_s != "VOXINFO":
        _warn(
            f"expected GROUP 'VOXINFO' at {header.voxinfo_offset:#x}, got "
            f"magic={mg:#010x} tag={tag_s!r}"
        )

    pos = header.voxinfo_offset + TLV_HEADER_SIZE
    end = min(pos + plen, n)

    origin = default_origin
    dx, dy, dz = default_dx, default_dy, default_dz
    projection: ProjectionParameters | None = None
    epsg_authority: str | None = None
    epsg_code: int | None = None
    stats: VoxelStats | None = None
    guids: list[bytes] = []

    while pos + TLV_HEADER_SIZE <= end:
        try:
            cm, cl, _cv, ct, _clg = _read_tlv_header(data, pos, end)
        except ValueError as e:
            _warn(f"truncated VOXINFO subchunk at {pos:#x}: {e}")
            break
        cbody = data[pos + TLV_HEADER_SIZE : pos + TLV_HEADER_SIZE + cl]
        pos += TLV_HEADER_SIZE + cl

        if cm != TLV_CHUNK_MAGIC:
            continue

        if ct == b"\x00" * 16:
            need = 24 + 8 * (header.nx + header.ny + header.nz)
            if len(cbody) < need:
                _warn(
                    f"VOXINFO member 0 truncated ({len(cbody)} B < {need} B "
                    f"for origin + cell widths)"
                )
                continue
            ox, oy, oz = struct.unpack_from("<3d", cbody, 0)
            origin = (float(ox), float(oy), float(oz))
            off = 24
            dx = np.frombuffer(cbody, dtype="<f8", count=header.nx, offset=off).copy()
            off += 8 * header.nx
            dy = np.frombuffer(cbody, dtype="<f8", count=header.ny, offset=off).copy()
            off += 8 * header.ny
            dz = np.frombuffer(cbody, dtype="<f8", count=header.nz, offset=off).copy()
            off += 8 * header.nz

            # Walk nested TLV groups inside VOXINFO[00]: IPJ, META, ST.
            c_end = len(cbody)
            while off + TLV_HEADER_SIZE <= c_end:
                try:
                    gm, gl, _gv, gt, _glg = _read_tlv_header(cbody, off, c_end)
                except ValueError:
                    break
                gtag = gt.rstrip(b"\x00").decode("latin1", errors="replace")
                gbody = cbody[off + TLV_HEADER_SIZE : off + TLV_HEADER_SIZE + gl]
                off += TLV_HEADER_SIZE + gl
                if gm != TLV_GROUP_MAGIC:
                    continue
                if gtag == "IPJ":
                    projection, epsg_authority, epsg_code = _parse_ipj_group(gbody)
                elif gtag == "ST":
                    stats = _parse_st_group(gbody)
        elif len(cbody) == 16:
            guids.append(cbody)

    return (
        origin,
        dx,
        dy,
        dz,
        projection,
        epsg_authority,
        epsg_code,
        stats,
        tuple(guids),
    )


def read_voxel(
    source: str | os.PathLike[str] | bytes | bytearray | memoryview,
    *,
    mask_dummies: bool = True,
) -> VoxelData:
    """
    Read a Geosoft `.geosoft_voxel` or `.geosoft_vectorvoxel` file.

    Parameters
    ----------
    source : str, path-like, or bytes-like
        Path to a `.geosoft_voxel` or `.geosoft_vectorvoxel` file, or its
        raw bytes.
    mask_dummies : bool, default True
        When True (default), floating-point Geosoft dummy cells
        (``-1.0e32``) and empty tiles are returned as ``numpy.nan``.
        When False, raw Geosoft dummy sentinels are preserved verbatim.
        Integer voxels always retain their native Geosoft integer dummy
        sentinel (`GS_TYPE_DUMMY_VALUE`).

    Returns
    -------
    VoxelData
        Decoded 3D (scalar) or 4D (vector) array, origin, cell-width
        arrays, coordinate system (`IPJ`), EPSG code (when present), and
        embedded `ST` summary statistics.

    Raises
    ------
    ValueError
        If the outer `VOX` TLV header or tile directory is invalid.
    NotImplementedError
        If `dtype_code` is not a recognized `GS_TYPE` value.

    Warns
    -----
    VoxelParseWarning
        If an individual tile is truncated or fails to decompress (that
        tile is left filled with dummy/NaN so the rest of the volume is
        still returned), if `VOXINFO` is missing or truncated, or if
        `dtype_code` has not yet been confirmed on real public files.

    Notes
    -----
    **Axis ordering ([CONFIRMED] bit-exact against UBC-GIF `.msh`/`.mod`
    and paired `Susc_X`/`Susc_Y`/`Susc_Z` witnesses):**

    - Tile index: ``ti = tx + ntx * (ty + nty * tz)``.
    - Within each ``tile_size x tile_size x tile_size`` brick (``16^3``):
      C-order ``(z, y, x)`` for scalar voxels and ``(z, y, x, 3)``
      interleaved ``(Vx, Vy, Vz)`` for vector voxels.
    - Output ``values`` is transposed to ``(nx, ny, nz)`` (or
      ``(nx, ny, nz, 3)``) with ``z = 0`` at the **bottom** (increasing
      elevation).
    """
    data, path_str = _load_bytes(source)
    header, tiles = _parse_header_and_tiles(data)

    _dtype_name, np_dtype_str, n_comp, dummy_val = VOX_DTYPE_SPEC[header.dtype_code]
    dt = np.dtype(np_dtype_str)
    is_float = dt.kind == "f"

    fill_val: float | int = np.nan if (is_float and mask_dummies) else dummy_val
    vol = np.full(header.shape, fill_val, dtype=dt)

    tsz = header.tile_size
    nx, ny, nz = header.nx, header.ny, header.nz
    ntx, nty = header.ntx, header.nty
    data_base = header.tile_data_offset
    file_len = len(data)
    expected_tile_bytes = (tsz**3) * n_comp * dt.itemsize

    for ti, (toff, tsz_b) in enumerate(tiles):
        if tsz_b == 0:
            continue
        tx = ti % ntx
        ty = (ti // ntx) % nty
        tz = ti // (ntx * nty)
        x0, x1 = tx * tsz, min((tx + 1) * tsz, nx)
        y0, y1 = ty * tsz, min((ty + 1) * tsz, ny)
        z0, z1 = tz * tsz, min((tz + 1) * tsz, nz)
        dx_t, dy_t, dz_t = x1 - x0, y1 - y0, z1 - z0
        if dx_t <= 0 or dy_t <= 0 or dz_t <= 0:
            continue

        start = data_base + toff
        end = start + tsz_b
        if end > file_len:
            _warn(
                f"tile {ti} ({tx},{ty},{tz}) truncated: slice "
                f"{start:#x}..{end:#x} exceeds file size {file_len:#x}"
            )
            continue

        try:
            tdec = _decompress_geosoft_stream(
                data[start:end], expected_size=expected_tile_bytes
            )
        except (ValueError, zlib.error, LZRW1DecodeError) as e:
            _warn(f"tile {ti} ({tx},{ty},{tz}) failed to decompress: {e}")
            continue

        arr = np.frombuffer(tdec, dtype=dt)
        full_count = (tsz**3) * n_comp
        partial_count = dx_t * dy_t * dz_t * n_comp
        if len(arr) == full_count:
            if n_comp == 1:
                blk = arr.reshape(tsz, tsz, tsz)[:dz_t, :dy_t, :dx_t].transpose(
                    2, 1, 0
                )
            else:
                blk = arr.reshape(tsz, tsz, tsz, n_comp)[
                    :dz_t, :dy_t, :dx_t, :
                ].transpose(2, 1, 0, 3)
        elif len(arr) == partial_count:
            if n_comp == 1:
                blk = arr.reshape(dz_t, dy_t, dx_t).transpose(2, 1, 0)
            else:
                blk = arr.reshape(dz_t, dy_t, dx_t, n_comp).transpose(2, 1, 0, 3)
        else:
            _warn(
                f"tile {ti} ({tx},{ty},{tz}) decoded {len(arr)} elements "
                f"(expected {full_count} or {partial_count})"
            )
            continue

        if is_float and mask_dummies:
            blk = blk.copy()
            # Geosoft float32/float64 dummy sentinel is -1e32 (GS_R4DM/GS_R8DM).
            blk[blk <= -1.0e31] = np.nan

        vol[x0:x1, y0:y1, z0:z1] = blk

    (
        origin,
        dx,
        dy,
        dz,
        projection,
        epsg_authority,
        epsg_code,
        stats,
        guids,
    ) = _parse_voxinfo(data, header)

    return VoxelData(
        header=header,
        values=vol,
        origin=origin,
        cell_sizes_x=dx,
        cell_sizes_y=dy,
        cell_sizes_z=dz,
        projection=projection,
        epsg_authority=epsg_authority,
        epsg_code=epsg_code,
        stats=stats,
        guids=guids,
        dummies_masked=is_float and mask_dummies,
        path=path_str,
    )
