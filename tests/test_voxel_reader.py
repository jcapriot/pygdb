"""Synthetic unit tests for pygdb.voxel_reader (no external sample data required)."""

from __future__ import annotations

import math
import struct
import zlib

import numpy as np
import pytest

from pygdb import (
    VoxelData,
    VoxelHeader,
    VoxelParseWarning,
    VoxelStats,
    read_voxel,
    read_voxel_header,
)
from pygdb.lzrw1 import CHUNK_MAGIC, DB_COMP_SIZE, DB_COMP_SPEED, MARKER_STORED_RAW
from pygdb.voxel_reader import (
    TLV_CHUNK_MAGIC,
    TLV_GROUP_MAGIC,
    VOX_OBJECT_MAGIC,
    VOX_OBJECT_SENTINEL,
)


def _tlv_node(
    magic: int,
    tag: bytes,
    payload: bytes,
    *,
    version: int = 1,
    len_hi: int = 0,
) -> bytes:
    """Build one 32-byte Geosoft TLV header + payload."""
    assert len(tag) <= 16
    tag_padded = tag.ljust(16, b"\x00")
    hdr = struct.pack("<4I", magic, len(payload), len_hi, version) + tag_padded
    return hdr + payload


def _zlib_stream(raw: bytes) -> bytes:
    return (
        CHUNK_MAGIC + struct.pack("<2I", DB_COMP_SIZE, 1) + zlib.compress(raw, level=1)
    )


def _lzrw1_stored_raw_stream(raw: bytes) -> bytes:
    """Build a valid Geosoft DB_COMP_SPEED stored-raw stream (marker 0xF0E1D2C3)."""
    return (
        CHUNK_MAGIC
        + struct.pack("<2I", DB_COMP_SPEED, 0)
        + struct.pack("<2Ii", len(raw), len(raw) + 12, MARKER_STORED_RAW)
        + raw
    )


def _lzrw1_stored_raw_multi_chunk_stream(raw: bytes, first: int) -> bytes:
    """
    A DB_COMP_SPEED stream split over two chunks: `first` bytes in the chunk
    that carries the 16-byte magic, the rest in a bare continuation chunk
    (just the 12-byte sub-header, no magic -- docs/spec.md section 7.3).
    """
    head, tail = raw[:first], raw[first:]
    return (
        CHUNK_MAGIC
        + struct.pack("<2I", DB_COMP_SPEED, 0)
        + struct.pack("<2Ii", len(head), len(head) + 12, MARKER_STORED_RAW)
        + head
        + struct.pack("<2Ii", len(tail), len(tail) + 12, MARKER_STORED_RAW)
        + tail
    )


def _build_ipj_group(
    *,
    crs_name: str = "NAD83 / UTM zone 17N",
    datum_name: str = "NAD83",
    ellipsoid_name: str = "GRS 1980",
    semi_major: float = 6378137.0,
    eccentricity: float = 0.0818191910428158,
    transform_name: str = "NAD83 to WGS 84 (1)",
    units_name: str = "m",
    units_factor: float = 1.0,
    projection_name: str = "UTM zone 17N",
    method_code: int = 11,
    central_meridian: float = -81.0,
    scale_factor: float = 0.9996,
    false_easting: float = 500000.0,
    false_northing: float = 0.0,
    epsg_code: int | None = None,
) -> bytes:
    """Build a realistic 560-byte IPJ member 0 (+ optional member 4 EPSG) TLV group."""
    m0 = bytearray(560)
    struct.pack_into("<I", m0, 0, VOX_OBJECT_SENTINEL)
    m0[4:8] = b" JPI"
    struct.pack_into("<I", m0, 8, 1)

    def _put_str(off: int, s: str) -> None:
        enc = s.encode("ascii")[:63]
        m0[off : off + len(enc)] = enc

    _put_str(0x00C, crs_name)
    struct.pack_into("<i", m0, 0x04C, method_code)
    _put_str(0x058, datum_name)
    _put_str(0x098, ellipsoid_name)
    struct.pack_into("<3d", m0, 0x0D8, semi_major, eccentricity, 0.0)
    _put_str(0x0F0, transform_name)
    struct.pack_into("<7d", m0, 0x130, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)
    _put_str(0x168, units_name)
    struct.pack_into("<d", m0, 0x1A8, units_factor)
    _put_str(0x1B0, projection_name)
    dm = -1.0e32
    struct.pack_into(
        "<8d",
        m0,
        0x1F0,
        0.0,
        central_meridian,
        dm,
        dm,
        scale_factor,
        false_easting,
        false_northing,
        dm,
    )

    chunks = [_tlv_node(TLV_CHUNK_MAGIC, b"\x00" * 16, bytes(m0))]
    if epsg_code is not None:
        m4 = bytearray(72)
        m4[:4] = b"EPSG"
        struct.pack_into("<2I", m4, 64, epsg_code, method_code)
        chunks.append(_tlv_node(TLV_CHUNK_MAGIC, b"\x04" * 16, bytes(m4)))
    return _tlv_node(TLV_GROUP_MAGIC, b"IPJ", b"".join(chunks))


def _build_st_group(valid_vals: np.ndarray, total_cells: int) -> bytes:
    """Build a realistic VOXINFO -> ST group from valid scalar/magnitude values."""
    valid_cnt = int(valid_vals.size)
    dummy_cnt = total_cells - valid_cnt
    vmin = float(valid_vals.min()) if valid_cnt else -1.0e32
    vmax = float(valid_vals.max()) if valid_cnt else -1.0e32
    shifted = valid_vals.astype(np.float64) - vmin if valid_cnt else np.array([])
    sum_s = float(shifted.sum()) if valid_cnt else 0.0
    sumsq_s = float((shifted**2).sum()) if valid_cnt else 0.0
    st0 = bytearray(108)
    struct.pack_into("<I", st0, 0, VOX_OBJECT_SENTINEL)
    st0[4:8] = b"ST  "
    struct.pack_into("<3I", st0, 8, 1, valid_cnt, dummy_cnt)
    struct.pack_into("<5d", st0, 20, vmin, vmin, vmax, sum_s, sumsq_s)
    c0 = _tlv_node(TLV_CHUNK_MAGIC, b"\x00" * 16, bytes(st0))
    return _tlv_node(TLV_GROUP_MAGIC, b"ST", c0)


def build_synthetic_voxel(
    values: np.ndarray,
    *,
    dtype_code: int = 4,
    origin: tuple[float, float, float] = (1000.0, 2000.0, -50.0),
    dx: np.ndarray | None = None,
    dy: np.ndarray | None = None,
    dz: np.ndarray | None = None,
    tile_size: int = 16,
    legacy_len_hi: int = 0,
    include_voxs: bool = False,
    include_ipj: bool = True,
    epsg_code: int | None = 26917,
    include_st: bool = True,
    tile_compressor: str = "zlib",
    corrupt_tile_index: int | None = None,
    omit_voxinfo: bool = False,
) -> bytes:
    """Construct a byte-accurate synthetic .geosoft_voxel or .geosoft_vectorvoxel."""
    is_vec = values.ndim == 4
    if is_vec:
        nx, ny, nz, ncomp = values.shape
    else:
        nx, ny, nz = values.shape
        ncomp = 1

    if dx is None:
        dx = np.full(nx, 25.0, dtype=np.float64)
    if dy is None:
        dy = np.full(ny, 25.0, dtype=np.float64)
    if dz is None:
        dz = np.full(nz, 10.0, dtype=np.float64)

    ntx = math.ceil(nx / tile_size)
    nty = math.ceil(ny / tile_size)
    ntz = math.ceil(nz / tile_size)
    n_tiles = ntx * nty * ntz

    dt = values.dtype
    dummy_val = -1.0e32 if dt.kind == "f" else -2147483647

    tile_blobs = bytearray()
    tile_entries: list[tuple[int, int]] = []
    for ti in range(n_tiles):
        tx = ti % ntx
        ty = (ti // ntx) % nty
        tz = ti // (ntx * nty)
        x0, x1 = tx * tile_size, min((tx + 1) * tile_size, nx)
        y0, y1 = ty * tile_size, min((ty + 1) * tile_size, ny)
        z0, z1 = tz * tile_size, min((tz + 1) * tile_size, nz)
        sub = values[x0:x1, y0:y1, z0:z1]

        # Skip all-dummy tiles (mirrors real Geosoft sparse brick storage).
        if dt.kind == "f":
            is_all_dummy = bool(np.all(np.isnan(sub) | (sub <= -1.0e31)))
        else:
            is_all_dummy = bool(np.all(sub == dummy_val))
        if is_all_dummy:
            tile_entries.append((0, 0))
            continue

        if is_vec:
            brick = np.full(
                (tile_size, tile_size, tile_size, ncomp), dummy_val, dtype=dt
            )
            sub_clean = np.where(np.isnan(sub), dummy_val, sub).astype(dt)
            brick[: z1 - z0, : y1 - y0, : x1 - x0, :] = sub_clean.transpose(2, 1, 0, 3)
        else:
            brick = np.full((tile_size, tile_size, tile_size), dummy_val, dtype=dt)
            if dt.kind == "f":
                sub_clean = np.where(np.isnan(sub), dummy_val, sub).astype(dt)
            else:
                sub_clean = sub.astype(dt)
            brick[: z1 - z0, : y1 - y0, : x1 - x0] = sub_clean.transpose(2, 1, 0)

        raw_brick = brick.tobytes()
        if corrupt_tile_index is not None and ti == corrupt_tile_index:
            comp = (
                CHUNK_MAGIC
                + struct.pack("<2I", DB_COMP_SIZE, 1)
                + b"\x78\x9cBADCORRUPT"
            )
        elif tile_compressor == "zlib":
            comp = _zlib_stream(raw_brick)
        elif tile_compressor == "lzrw1_raw":
            comp = _lzrw1_stored_raw_stream(raw_brick)
        elif tile_compressor == "lzrw1_multi":
            comp = _lzrw1_stored_raw_multi_chunk_stream(raw_brick, len(raw_brick) // 3)
        elif tile_compressor == "raw":
            comp = CHUNK_MAGIC + struct.pack("<2I", 0, 0) + raw_brick
        else:
            raise ValueError(tile_compressor)

        tile_entries.append((len(tile_blobs), len(comp)))
        tile_blobs.extend(comp)

    tbl_raw = b"".join(struct.pack("<QI", off, sz) for off, sz in tile_entries)
    tbl_stream = _zlib_stream(tbl_raw)

    voxs_blob = (
        _tlv_node(TLV_GROUP_MAGIC, b"VOXS", b"\x00" * 16) if include_voxs else b""
    )

    pre = bytearray(96)
    struct.pack_into(
        "<12I",
        pre,
        0,
        VOX_OBJECT_SENTINEL,
        VOX_OBJECT_MAGIC,
        dtype_code,
        1,
        nx,
        ny,
        nz,
        ntx,
        nty,
        ntz,
        tile_size,
        n_tiles,
    )
    struct.pack_into("<I", pre, 0x4C, len(tbl_stream))
    struct.pack_into("<2Q", pre, 0x50, len(tile_blobs), len(voxs_blob))

    inner_hdr = _tlv_node(
        TLV_CHUNK_MAGIC, b"\x00" * 16, bytes(pre) + tbl_stream, len_hi=legacy_len_hi
    )
    outer_vox = _tlv_node(TLV_GROUP_MAGIC, b"VOX", inner_hdr, len_hi=legacy_len_hi)

    if omit_voxinfo:
        return outer_vox + bytes(tile_blobs) + voxs_blob

    voxinfo0 = bytearray()
    voxinfo0.extend(struct.pack("<3d", *origin))
    voxinfo0.extend(np.asarray(dx, dtype="<f8").tobytes())
    voxinfo0.extend(np.asarray(dy, dtype="<f8").tobytes())
    voxinfo0.extend(np.asarray(dz, dtype="<f8").tobytes())
    if include_ipj:
        voxinfo0.extend(_build_ipj_group(epsg_code=epsg_code))
    if include_st:
        if is_vec:
            valid_mask = np.all(np.isfinite(values) & (values > -1.0e31), axis=-1)
            valid_vals = np.linalg.norm(values[valid_mask].astype(np.float64), axis=-1)
        elif dt.kind == "f":
            valid_mask = np.isfinite(values) & (values > -1.0e31)
            valid_vals = values[valid_mask]
        else:
            valid_mask = values != dummy_val
            valid_vals = values[valid_mask]
        voxinfo0.extend(_build_st_group(valid_vals, nx * ny * nz))

    guid1 = bytes(range(16))
    vi_chunks = _tlv_node(
        TLV_CHUNK_MAGIC, b"\x00" * 16, bytes(voxinfo0), len_hi=legacy_len_hi
    ) + _tlv_node(TLV_CHUNK_MAGIC, b"\x01" * 16, guid1, len_hi=legacy_len_hi)
    voxinfo_group = _tlv_node(
        TLV_GROUP_MAGIC, b"VOXINFO", vi_chunks, len_hi=legacy_len_hi
    )
    return outer_vox + bytes(tile_blobs) + voxs_blob + voxinfo_group


def test_read_scalar_float32_and_float64_roundtrip():
    rng = np.random.default_rng(42)
    for dtype_code, np_dt in [(4, np.float32), (5, np.float64)]:
        arr = rng.normal(loc=5.0, scale=2.0, size=(20, 18, 17)).astype(np_dt)
        # Carve an entire empty tile (tx=1, ty=1, tz=1) + isolated dummy cells.
        arr[16:, 16:, 16:] = np.nan
        arr[0, 0, 0] = np.nan
        arr[3, 5, 7] = np.nan

        dz = np.linspace(5.0, 20.0, 17, dtype=np.float64)
        raw = build_synthetic_voxel(
            arr,
            dtype_code=dtype_code,
            origin=(500000.0, 5500000.0, -250.0),
            dz=dz,
            include_voxs=True,
            epsg_code=26917,
        )

        hdr = read_voxel_header(raw)
        assert isinstance(hdr, VoxelHeader)
        assert hdr.shape == (20, 18, 17)
        assert hdr.n_tiles == 8
        assert hdr.non_empty_tiles == 7
        assert not hdr.is_vector
        assert not hdr.legacy_32bit_tlv

        vox = read_voxel(raw)
        assert isinstance(vox, VoxelData)
        assert vox.shape == (20, 18, 17)
        assert vox.values.dtype == np_dt
        assert np.array_equal(np.isnan(vox.values), np.isnan(arr))
        valid = ~np.isnan(arr)
        np.testing.assert_allclose(vox.values[valid], arr[valid], rtol=0, atol=0)

        # Geometry checks: origin is cell-center of (0,0,0), dz is non-uniform.
        assert vox.origin == (500000.0, 5500000.0, -250.0)
        assert vox.origin_corner == (499987.5, 5499987.5, -252.5)
        np.testing.assert_allclose(vox.cell_sizes_z, dz)
        np.testing.assert_allclose(np.diff(vox.z_edges), dz)
        assert vox.z_centers[0] == pytest.approx(-250.0)

        # IPJ + EPSG + ST checks.
        assert vox.projection is not None
        assert vox.projection.name == "NAD83 / UTM zone 17N"
        assert vox.projection.central_meridian == -81.0
        assert vox.epsg_authority == "EPSG"
        assert vox.epsg_code == 26917
        assert isinstance(vox.stats, VoxelStats)
        assert vox.stats.valid_count == int(valid.sum())
        assert vox.stats.dummy_count == arr.size - int(valid.sum())
        assert vox.stats.minimum == pytest.approx(float(arr[valid].min()))
        assert vox.stats.maximum == pytest.approx(float(arr[valid].max()))
        assert vox.stats.mean == pytest.approx(float(arr[valid].mean()), rel=1e-6)
        assert vox.guids == (bytes(range(16)),)

        # Raw dummy preservation when mask_dummies=False.
        vox_raw = read_voxel(raw, mask_dummies=False)
        assert not vox_raw.dummies_masked
        assert vox_raw.values[0, 0, 0] == pytest.approx(-1.0e32)


def test_read_vectorvoxel_float32_roundtrip():
    rng = np.random.default_rng(7)
    vec = rng.normal(0.0, 0.05, size=(19, 17, 10, 3)).astype(np.float32)
    vec[0, 0, 0, :] = np.nan
    vec[16:, 16:, :, :] = np.nan

    raw = build_synthetic_voxel(vec, dtype_code=10, epsg_code=26720)
    vox = read_voxel(raw)
    assert vox.is_vector
    assert vox.shape == (19, 17, 10, 3)
    assert vox.header.dtype_name == "GS_FLOAT3D"
    valid = np.all(~np.isnan(vec), axis=-1)
    np.testing.assert_allclose(vox.values[valid], vec[valid], rtol=0, atol=0)
    assert np.all(np.isnan(vox.values[0, 0, 0]))

    expected_mag = np.linalg.norm(vec[valid].astype(np.float64), axis=-1)
    np.testing.assert_allclose(vox.magnitude[valid], expected_mag, rtol=1e-6)
    assert vox.stats is not None
    assert vox.stats.valid_count == int(valid.sum())
    assert vox.stats.maximum == pytest.approx(float(expected_mag.max()), rel=1e-6)


def test_legacy_32bit_tlv_high_word_garbage():
    """2008 32-bit Oasis montaj v7 files leave uninitialized bytes in TLV len_hi."""
    arr = np.arange(8 * 6 * 5, dtype=np.float32).reshape(8, 6, 5)
    raw = build_synthetic_voxel(arr, dtype_code=4, legacy_len_hi=0x34007DA1)
    vox = read_voxel(raw)
    assert vox.header.legacy_32bit_tlv is True
    np.testing.assert_allclose(vox.values, arr)


def test_lzrw1_and_uncompressed_tile_streams():
    arr = np.arange(5 * 4 * 3, dtype=np.float32).reshape(5, 4, 3)
    for mode in ("lzrw1_raw", "raw"):
        raw = build_synthetic_voxel(arr, dtype_code=4, tile_compressor=mode)
        vox = read_voxel(raw)
        np.testing.assert_allclose(vox.values, arr)


@pytest.mark.parametrize("native", [True, False], ids=["native", "python"])
def test_a_tile_split_over_several_speed_chunks_decodes_in_full(monkeypatch, native):
    """
    Only a blob's first chunk carries the 16-byte magic, and a reader that
    decodes just that chunk returns a short tile. The pure-Python path used to
    do exactly that for this call, and nothing flagged it, because the test
    tiles all fit one chunk.
    """
    import warnings

    import pygdb.lzrw1 as lzrw1_module

    if not native:
        monkeypatch.setattr(lzrw1_module, "_native_ext", None)
    arr = np.arange(5 * 4 * 3, dtype=np.float32).reshape(5, 4, 3)
    raw = build_synthetic_voxel(arr, dtype_code=4, tile_compressor="lzrw1_multi")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        vox = read_voxel(raw)
    np.testing.assert_allclose(vox.values, arr)


# A `VOXINFO` -> `ST` member copied from a real file (a public Quebec
# susceptibility voxel), its 32-byte node header followed by the 108-byte body,
# with the header's length field cut down to 108 to match. The synthetic voxels
# above build their stats group with the reader's own constants, so a wrong tag
# would pass them: the reader once looked for the byte-reversed `  TS` and
# parsed no stats on any real file.
_REAL_ST_MEMBER = bytes.fromhex(
    "ff00e11e6c000000000000000100000000000000000000000000000000000000"
    "001accff5354202001000000415d030027ef0200000000a04da3dabf000000a0"
    "4da3dabf000000c09a10e23ff8569c6cc67ef6402c95ce275be1e24002020000"
    "000000a04da3dabf0000009041625f3f00000000010000000100000000000000"
    "010000000000000001000000"
)


def test_stats_parse_from_bytes_copied_from_a_real_file():
    from pygdb.voxel_reader import _parse_st_group

    assert _REAL_ST_MEMBER[36:40] == b"ST  "
    stats = _parse_st_group(_REAL_ST_MEMBER)
    assert stats is not None
    assert (stats.valid_count, stats.dummy_count) == (220481, 192295)
    assert stats.minimum == pytest.approx(-0.41621723771095276)
    assert stats.maximum == pytest.approx(0.5645269155502319)


def test_corrupt_tile_and_missing_voxinfo_warn_gracefully():
    arr = np.ones((20, 4, 4), dtype=np.float32) * 3.5
    raw_bad_tile = build_synthetic_voxel(arr, dtype_code=4, corrupt_tile_index=1)
    with pytest.warns(VoxelParseWarning, match="failed to decompress"):
        vox = read_voxel(raw_bad_tile)
    # Tile 0 (x=0..15) decoded fine; tile 1 (x=16..19) left as NaN.
    np.testing.assert_allclose(vox.values[:16], 3.5)
    assert np.all(np.isnan(vox.values[16:]))

    raw_no_vi = build_synthetic_voxel(arr, dtype_code=4, omit_voxinfo=True)
    with pytest.warns(VoxelParseWarning, match="VOXINFO section missing"):
        vox2 = read_voxel(raw_no_vi)
    np.testing.assert_allclose(vox2.values, 3.5)
    assert vox2.origin == (0.0, 0.0, 0.0)


def test_unconfirmed_integer_dtype_warns_and_decodes():
    arr = np.arange(4 * 4 * 4, dtype=np.int32).reshape(4, 4, 4)
    arr[0, 0, 0] = -2147483647
    raw = build_synthetic_voxel(arr, dtype_code=3)
    with pytest.warns(VoxelParseWarning, match="GS_LONG"):
        vox = read_voxel(raw)
    assert vox.values.dtype == np.int32
    assert not vox.dummies_masked
    np.testing.assert_array_equal(vox.values, arr)


def test_invalid_file_raises_value_error():
    with pytest.raises(ValueError, match="unexpected TLV magic"):
        read_voxel(b"NOT_A_VOXEL_FILE" * 8)
    wrong_tag = _tlv_node(TLV_GROUP_MAGIC, b"NOTVOX", b"\x00" * 64)
    with pytest.raises(ValueError, match="not a Geosoft voxel"):
        read_voxel(wrong_tag)


def test_to_xarray_scalar_and_vector_and_name_collision():
    xr = pytest.importorskip("xarray")
    arr = np.arange(4 * 3 * 2, dtype=np.float32).reshape(4, 3, 2)
    vox = read_voxel(build_synthetic_voxel(arr, dtype_code=4, epsg_code=26917))
    ds = vox.to_xarray(name="chargeability")
    assert isinstance(ds, xr.Dataset)
    assert "chargeability" in ds.data_vars
    assert ds["chargeability"].dims == ("x", "y", "z")
    assert ds.attrs["epsg"] == "EPSG:26917"
    np.testing.assert_allclose(ds["chargeability"].values, arr)

    # Reserved coordinate name collision triggers warning and renames variable.
    with pytest.warns(VoxelParseWarning, match="collides with a reserved"):
        ds_col = vox.to_xarray(name="x")
    assert "voxel_x" in ds_col.data_vars

    vec = np.ones((3, 2, 2, 3), dtype=np.float32)
    vec[..., 0] = 3.0
    vec[..., 1] = 4.0
    vec[..., 2] = 0.0
    vvox = read_voxel(build_synthetic_voxel(vec, dtype_code=10))
    vds = vvox.to_xarray(name="mvi")
    assert set(vds.data_vars) == {"mvi_x", "mvi_y", "mvi_z", "mvi_magnitude"}
    np.testing.assert_allclose(vds["mvi_magnitude"].values, 5.0)


def test_to_geoh5_centroid_alignment(tmp_path):
    geoh5py = pytest.importorskip("geoh5py")
    from geoh5py.objects import BlockModel
    from geoh5py.workspace import Workspace

    _ = geoh5py
    # Asymmetric dims (3, 4, 5) with non-uniform cell widths so any transpose bug fails immediately!
    nx, ny, nz = 3, 4, 5
    dx = np.array([10.0, 20.0, 30.0])
    dy = np.array([15.0, 25.0, 35.0, 45.0])
    dz = np.array([5.0, 10.0, 15.0, 20.0, 25.0])
    origin = (100.0, 200.0, -10.0)

    # Encode cell (ix, iy, iz) uniquely into its value: 100*ix + 10*iy + iz
    arr = np.empty((nx, ny, nz), dtype=np.float64)
    for ix in range(nx):
        for iy in range(ny):
            for iz in range(nz):
                arr[ix, iy, iz] = 100.0 * ix + 10.0 * iy + float(iz)

    raw = build_synthetic_voxel(arr, dtype_code=5, origin=origin, dx=dx, dy=dy, dz=dz)
    vox = read_voxel(raw)
    out = tmp_path / "test_voxel.geoh5"
    vox.to_geoh5(out, name="TestBM", data_name="code")

    with Workspace(str(out)) as ws:
        bms = [o for o in ws.objects if isinstance(o, BlockModel)]
        assert len(bms) == 1
        bm = bms[0]
        centroids = bm.centroids
        vals = bm.get_data("code")[0].values
        assert len(centroids) == nx * ny * nz
        # Verify EVERY single cell's exported value sits at the exact (xc, yc, zc) centroid!
        for k in range(len(vals)):
            code = round(float(vals[k]))
            ix, rem = divmod(code, 100)
            iy, iz = divmod(rem, 10)
            expected_xyz = (vox.x_centers[ix], vox.y_centers[iy], vox.z_centers[iz])
            np.testing.assert_allclose(centroids[k], expected_xyz, atol=1e-9)
