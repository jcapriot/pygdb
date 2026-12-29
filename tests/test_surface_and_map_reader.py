"""Self-contained synthetic unit tests for pygdb.surface_reader and pygdb.map_reader."""

from __future__ import annotations

import itertools
import json
import struct
import uuid
from pathlib import Path

import numpy as np
import pytest

from pygdb import (
    read_map,
    read_surface,
)
from pygdb._ole2 import Ole2ContainerError, read_ole2_tree
from pygdb.voxel_reader import TLV_CHUNK_MAGIC, TLV_GROUP_MAGIC, VOX_OBJECT_SENTINEL

# ---------------------------------------------------------------------------
# Minimal synthetic OLE2 CFBF v3 multi-storage builder (for unit tests only)
# ---------------------------------------------------------------------------


def _build_ole2_tree(files: dict[str, bytes]) -> bytes:
    """Build a valid OLE2 CFBF v3 file supporting nested slash-delimited paths.

    All stream payloads are padded internally to >=4096 B sector allocation
    (while recording exact sizes when >=4096 or using MiniFAT-free >=4096 cutoff=0).
    """
    sec_size = 512
    # Build tree of directories & streams
    # Node: [otype (5=root, 1=stor, 2=stream), name, children_dict_or_bytes, left, right, child, start_sec, size]
    nodes: list[list] = [
        [5, "Root Entry", {}, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFE, 0]
    ]

    def _get_or_create_dir(parent_idx: int, name: str) -> int:
        children = nodes[parent_idx][2]
        if name not in children:
            idx = len(nodes)
            nodes.append(
                [1, name, {}, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFE, 0]
            )
            children[name] = idx
        return children[name]

    for path_str, payload in sorted(files.items()):
        parts = path_str.split("/")
        cur = 0
        for dname in parts[:-1]:
            cur = _get_or_create_dir(cur, dname)
        idx = len(nodes)
        nodes.append(
            [
                2,
                parts[-1],
                payload,
                0xFFFFFFFF,
                0xFFFFFFFF,
                0xFFFFFFFF,
                0xFFFFFFFE,
                len(payload),
            ]
        )
        nodes[cur][2][parts[-1]] = idx

    # Link siblings as simple right-leaning binary tree under each storage
    for node in nodes:
        if node[0] in (1, 5) and node[2]:
            child_ids = list(node[2].values())
            node[5] = child_ids[0]
            for a, b in itertools.pairwise(child_ids):
                nodes[a][4] = b

    # Allocate sectors: first allocate stream sectors, then directory sectors, then FAT sectors
    sec_chunks: list[bytes] = []
    fat: list[int] = []

    def _alloc_chain(raw: bytes) -> int:
        if not raw:
            return 0xFFFFFFFE
        n_secs = (len(raw) + sec_size - 1) // sec_size
        start = len(sec_chunks)
        padded = raw.ljust(n_secs * sec_size, b"\x00")
        for i in range(n_secs):
            sec_chunks.append(padded[i * sec_size : (i + 1) * sec_size])
            fat.append(start + i + 1 if i + 1 < n_secs else 0xFFFFFFFE)
        return start

    for node in nodes:
        if node[0] == 2:
            node[6] = _alloc_chain(node[2])

    # Serialize directory entries (128 bytes each)
    dir_buf = bytearray()
    for otype, nm, _pay, left, right, child, s0, sz in nodes:
        ent = bytearray(128)
        raw_nm = (nm + "\x00").encode("utf-16-le")
        ent[: len(raw_nm)] = raw_nm
        struct.pack_into("<H", ent, 64, len(raw_nm))
        ent[66] = otype
        ent[67] = 1
        struct.pack_into("<3I", ent, 68, left, right, child)
        struct.pack_into("<2I", ent, 116, s0, sz)
        dir_buf.extend(ent)

    first_dir = _alloc_chain(bytes(dir_buf))

    # Allocate FAT sectors (128 entries per sector; <= 109 FAT sectors easily)
    n_fat = 1
    while (len(sec_chunks) + n_fat) > n_fat * 128:
        n_fat += 1
    fat_sec_ids: list[int] = []
    for _ in range(n_fat):
        fid = len(sec_chunks)
        fat_sec_ids.append(fid)
        fat.append(0xFFFFFFFD)  # FATSECT
        sec_chunks.append(b"")  # placeholder

    # Pad FAT to n_fat * 128 entries and fill placeholders
    fat.extend([0xFFFFFFFF] * (n_fat * 128 - len(fat)))
    for i, fid in enumerate(fat_sec_ids):
        sec_chunks[fid] = struct.pack("<128I", *fat[i * 128 : (i + 1) * 128])

    # 512-byte OLE2 header (mini_cutoff = 0 so every stream uses standard FAT directly!)
    hdr = bytearray(512)
    hdr[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<H", hdr, 24, 0x003E)
    struct.pack_into("<H", hdr, 26, 0x0003)
    struct.pack_into("<H", hdr, 28, 0xFFFE)
    struct.pack_into("<H", hdr, 30, 9)
    struct.pack_into("<H", hdr, 32, 6)
    struct.pack_into("<I", hdr, 44, n_fat)
    struct.pack_into("<I", hdr, 48, first_dir)
    struct.pack_into("<I", hdr, 56, 0)  # mini_cutoff = 0 -> no MiniFAT needed
    struct.pack_into("<I", hdr, 60, 0xFFFFFFFE)
    struct.pack_into("<I", hdr, 68, 0xFFFFFFFE)
    for i in range(109):
        struct.pack_into(
            "<I",
            hdr,
            76 + i * 4,
            fat_sec_ids[i] if i < len(fat_sec_ids) else 0xFFFFFFFF,
        )

    return bytes(hdr) + b"".join(sec_chunks)


def _tlv_wrap(group_tag: str, members: list[bytes]) -> bytes:
    body = bytearray()
    for m in members:
        body.extend(
            struct.pack("<IQII12s", TLV_CHUNK_MAGIC, len(m), 1, 0, b"\x00" * 12)
        )
        body.extend(m)
    tag16 = group_tag.encode("ascii").ljust(16, b"\x00")[:16]
    return (
        struct.pack("<IQII", TLV_GROUP_MAGIC, len(body), 1, 0)[:16]
        + tag16
        + bytes(body)
    )


def _build_reg(kv: dict[str, str], stride: int = 256) -> bytes:
    buf = bytearray()
    buf.extend(struct.pack("<I4s2I", VOX_OBJECT_SENTINEL, b"REG ", 2, 1))
    buf.extend(
        struct.pack("<I4sIiI", VOX_OBJECT_SENTINEL, b"VV  ", 0, -stride, len(kv))
    )
    for k, v in kv.items():
        slot = (k.encode("latin1") + b"\x00" + v.encode("latin1") + b"\x00").ljust(
            stride, b"\x00"
        )[:stride]
        buf.extend(slot)
    return _tlv_wrap("REG", [bytes(buf)])


def _build_synthetic_surface(*, zero_normal_on_last_vertex: bool = False) -> bytes:
    file_guid = uuid.UUID("11111111-2222-3333-4444-555555555555")
    surf_guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    info_m0 = (
        struct.pack("<2I", VOX_OBJECT_SENTINEL, 0)
        + file_guid.bytes_le
        + struct.pack("<I", 1)
        + surf_guid.bytes_le
    )
    info_bytes = _tlv_wrap("GEOSURFACEFILE", [info_m0])

    # GEOPROPS
    props = bytearray(struct.pack("<3I", VOX_OBJECT_SENTINEL, 0, 5))

    def _add_prop(k: str, t: int, raw: bytes) -> None:
        kb = k.encode("utf-8")
        props.extend(struct.pack("<I", len(kb)) + kb + struct.pack("<I", t) + raw)

    _add_prop("Name", 7, struct.pack("<I", 15) + b"Isosurface 0.01")
    _add_prop("Type", 7, struct.pack("<I", 10) + b"ISOSURFACE")
    _add_prop("SecondarySourceMeasure", 5, struct.pack("<d", 0.01))
    _add_prop(
        "DefaultColour", 9, bytes([255, 0, 0, 255])
    )  # A=255, B=0, G=0, R=255 -> Red
    _add_prop("DefaultTransparency", 5, struct.pack("<d", 0.5))
    props.extend(b"\x00\x00\x00\x00")
    props_bytes = _tlv_wrap("GEOPROPS", [bytes(props)])

    # GEOSURFACE geometry: 1 triangle on Z=100
    geom = bytearray(struct.pack("<3I", VOX_OBJECT_SENTINEL, 1, 1))
    geom.extend(
        struct.pack("<4I2dI", VOX_OBJECT_SENTINEL, 0, 0, 0xFFFFFFFF, 0.5, -1.0e32, 3)
    )
    for i, (x, y, z) in enumerate(
        [(0.0, 0.0, 100.0), (1.0, 0.0, 100.0), (0.0, 1.0, 100.0)]
    ):
        nz = 0.0 if zero_normal_on_last_vertex and i == 2 else 1.0
        geom.extend(struct.pack("<6d", x, y, z, 0.0, 0.0, nz))
    geom.extend(struct.pack("<I", 1))
    geom.extend(struct.pack("<3I3d", 0, 1, 2, 0.0, 0.0, 1.0))
    geom.extend(struct.pack("<2Id", VOX_OBJECT_SENTINEL, 0, -1.0e32))
    geom_bytes = _tlv_wrap("GEOSURFACE", [bytes(geom)])

    folder = "{" + str(surf_guid)[:28] + "~1"
    return _build_ole2_tree(
        {
            "info": info_bytes,
            f"surfaces/{folder}/properties": props_bytes,
            f"surfaces/{folder}/geometry": geom_bytes,
        }
    )


def _build_synthetic_grd() -> bytes:
    """Minimal uncompressed 2x2 float32 Geosoft GRD v2 file (SF=2 = float)."""
    hdr = bytearray(512)
    struct.pack_into(
        "<5i", hdr, 0, 4, 2, 2, 2, 1
    )  # ES=4, SF=2 (float), NE=2, NV=2, KX=1
    struct.pack_into("<7d", hdr, 20, 10.0, 10.0, 500000.0, 6000000.0, 0.0, 0.0, 1.0)
    data = struct.pack("<4f", 10.0, 20.0, 30.0, 40.0)
    return bytes(hdr) + data


def _build_synthetic_map() -> bytes:
    # Build MVIEW contour stream: set Z=55000, polyline (2 pts), polygon (3 pts), label, EOF
    def _var_op(op: int, fl: int, pay: bytes) -> bytes:
        return struct.pack("<BBI", op, fl, len(pay)) + pay

    def _fix_op(op: int, pay8: bytes) -> bytes:
        return struct.pack("<BB", op, 0x01) + pay8

    contour_stream = bytearray()
    contour_stream.extend(_fix_op(0x5E, struct.pack("<d", 55000.0)))
    contour_stream.extend(
        _var_op(
            0xF5, 0x81, struct.pack("<4d", 500000.0, 6000000.0, 500100.0, 6000100.0)
        )
    )
    contour_stream.extend(
        _var_op(0xF6, 0x81, struct.pack("<6d", 0.0, 0.0, 10.0, 0.0, 10.0, 10.0))
    )
    contour_stream.extend(
        _var_op(
            0x30,
            0x82,
            struct.pack("<2d", 500050.0, 6000050.0) + b"\xef\xbb\xbf55000\x00",
        )
    )
    contour_stream.extend(b"\x00\x00STALE_SLACK_BYTES")

    # Build 3D group stream with 3D polyline (0x20/0x83), 3D point (0x34/0x83), and VECTOR3D (0x66/0x82)
    vv_pos = _tlv_wrap(
        "VV",
        [
            struct.pack("<I4sIiI", VOX_OBJECT_SENTINEL, b"VV  ", 0, 10, 1)
            + struct.pack("<3f", 1.0, 2.0, 3.0)
        ],
    )
    vv_vec = _tlv_wrap(
        "VV",
        [
            struct.pack("<I4sIiI", VOX_OBJECT_SENTINEL, b"VV  ", 0, 10, 1)
            + struct.pack("<3f", 0.1, 0.2, 0.3)
        ],
    )
    v3_m0 = (
        struct.pack("<I4s", VOX_OBJECT_SENTINEL, b"3TCV")
        + b"\x00" * (0x10E - 8)
        + vv_pos
        + vv_vec
    )
    v3_tlv = _tlv_wrap(
        "VECTOR3D", [v3_m0, b"test.geosoft_vectorvoxel\x00", _build_reg({"SRC": "MVI"})]
    )

    grp3d = bytearray()
    grp3d.extend(
        _var_op(0x20, 0x83, struct.pack("<I6d", 2, 1.0, 2.0, -10.0, 1.0, 2.0, -50.0))
    )
    grp3d.extend(_var_op(0x34, 0x83, struct.pack("<4d", 5.0, 6.0, 7.0, 42.0)))
    grp3d.extend(_var_op(0x66, 0x82, v3_tlv))
    grp3d.extend(b"\x00\x00")

    return _build_ole2_tree(
        {
            "info": b"MAP\x1aAB\x0f\x00\x01\x00\x00\x00",
            "reg": _build_reg({"MAP.STYLE": "figure", "PROJECT": "TEST"}),
            "views/data/ viewdata /reg": _build_reg({"VIEW": "DATA"}),
            "views/data/contours": bytes(contour_stream),
            "views/3d/ viewdata /_3dn": b"\x00" * 16,
            "views/3d/drill_and_vec": bytes(grp3d),
            "packedfiles/mag.grd": _build_synthetic_grd(),
        }
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_ole2_tree_roundtrip_and_invalid() -> None:
    raw = _build_ole2_tree({"a/b.txt": b"hello", "root.bin": b"\x01\x02\x03"})
    streams = read_ole2_tree(raw)
    assert streams == {"a/b.txt": b"hello", "root.bin": b"\x01\x02\x03"}
    with pytest.raises(Ole2ContainerError):
        read_ole2_tree(b"not an ole2 file")


def test_read_surface_and_exports(tmp_path: Path) -> None:
    raw = _build_synthetic_surface()
    sf = read_surface(raw, source_name="synth.geosoft_surface")
    assert sf.file_guid == "11111111-2222-3333-4444-555555555555"
    assert sf.surface_names == ["Isosurface 0.01"]

    s = sf.get_surface("Isosurface 0.01")
    assert s.guid == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert s.surface_type == "ISOSURFACE"
    assert s.iso_value == pytest.approx(0.01)
    assert s.color_rgba == (255, 0, 0, 255)
    assert s.transparency == pytest.approx(0.5)
    assert s.n_vertices == 3
    assert s.n_triangles == 1
    assert s.components[0].area == pytest.approx(0.5)
    assert s.components[0].volume is None

    verts, tris, norms = s.merged_mesh()
    assert verts.shape == (3, 3)
    assert tris.tolist() == [[0, 1, 2]]
    assert norms[0].tolist() == [0.0, 0.0, 1.0]

    obj = s.to_obj(tmp_path / "iso.obj")
    assert "f 1//1 2//2 3//3" in obj.read_text(encoding="utf-8")
    ply = s.to_ply(tmp_path / "iso.ply")
    assert ply.read_bytes().startswith(b"ply\nformat binary_little_endian 1.0\n")


def test_read_map_and_3dv_and_exports(tmp_path: Path) -> None:
    raw = _build_synthetic_map()
    gm = read_map(raw, source_name="synth.map")
    assert gm.is_3d is True
    assert gm.reg == {"MAP.STYLE": "figure", "PROJECT": "TEST"}
    assert set(gm.view_names) == {"data", "3d"}

    # Packed .grd decoded via pygdb.read_grd
    assert len(gm.packed_grids) == 1
    pg = gm.packed_grids[0]
    assert pg.stream_name == "mag.grd"
    assert pg.data.shape == (2, 2)
    assert np.allclose(pg.data, [[10.0, 20.0], [30.0, 40.0]])

    # 2D contours & labels
    v_data = gm.get_view("data")
    g_cnt = v_data.get_group("contours")
    assert len(g_cnt.polylines_2d) == 1
    assert g_cnt.polylines_2d[0].z_value == pytest.approx(55000.0)
    assert len(g_cnt.polygons_2d) == 1
    assert len(g_cnt.text_labels) == 1
    assert g_cnt.text_labels[0].text == "55000"

    # 3D drillhole polyline, 3D point, and VECTOR3D arrows
    v_3d = gm.get_view("3d")
    g_3d = v_3d.get_group("drill_and_vec")
    assert len(g_3d.polylines_3d) == 1
    assert g_3d.polylines_3d[0].shape == (2, 3)
    assert g_3d.points_3d.shape == (1, 4)
    assert g_3d.points_3d[0, 3] == pytest.approx(42.0)
    assert len(g_3d.vectors_3d) == 1
    vec = g_3d.vectors_3d[0]
    assert vec.source_voxel == "test.geosoft_vectorvoxel"
    assert np.allclose(vec.positions, [[1.0, 2.0, 3.0]])
    assert np.allclose(vec.vectors, [[0.1, 0.2, 0.3]])
    assert vec.reg == {"SRC": "MVI"}

    # GeoJSON & packed extraction
    gj = gm.to_geojson(tmp_path / "data.geojson", view_name="data")
    fc = json.loads(gj.read_text(encoding="utf-8"))
    assert fc["type"] == "FeatureCollection"
    assert len(fc["features"]) == 3
    extracted = gm.extract_packed_files(tmp_path / "packed")
    assert len(extracted) == 1 and extracted[0].name == "mag.grd"


def test_a_surface_with_a_zero_length_vertex_normal_reads_and_exports(
    tmp_path: Path,
) -> None:
    """
    Real surfaces have a few vertices whose stored normal has zero length (15
    of 1.8 million over ten public files). They read as stored, with no
    warning, and the exports do not choke on them.
    """
    import warnings

    raw = _build_synthetic_surface(zero_normal_on_last_vertex=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        s = read_surface(raw).surfaces[0]
        _verts, _tris, norms = s.merged_mesh()
        s.to_obj(tmp_path / "z.obj")
        s.to_ply(tmp_path / "z.ply")
    assert norms[2].tolist() == [0.0, 0.0, 0.0]
    assert norms[:2].tolist() == [[0.0, 0.0, 1.0], [0.0, 0.0, 1.0]]
    assert np.isfinite(norms).all()


def test_a_map_in_another_container_is_rejected_clearly() -> None:
    """
    Twenty `.map` files in one public delivery start `00 0a 0e 15 0e 16 1b a2`
    and are not OLE2 compound files. The reader says so, rather than failing
    deeper in.
    """
    other = b"\x00\x0a\x0e\x15\x0e\x16\x1b\xa2" + bytes(1024)
    with pytest.raises(ValueError, match="OLE2"):
        read_map(other, source_name="other.map")
    with pytest.raises(ValueError, match="OLE2"):
        read_surface(other, source_name="other.geosoft_surface")
