"""
Clean-room reader for Geosoft Oasis montaj `.map` (2D maps) and `.geosoft_3dv`
(3D views) OLE2 binary containers.

Derived entirely from public information:
  - Byte-level analysis of real public `.map` and `.geosoft_3dv` files from
    Newfoundland & Labrador GeoFiles and Quebec MERN EXAMINE (`54/54` MVIEW
    vector group streams parsed cleanly with zero framing errors).
  - Shared Geosoft TLV (`0x0FF000FF` / `0x1EE100FF`), `0xFFCC1A00` sentinel,
    `IPJ` projection framing (`pygdb.voxel_reader`), and `read_grd` for
    byte-for-byte embedded Geosoft `.grd` files inside `packedfiles/`.

Decodes:
  - Root and per-view `REG` key/value metadata (`0xFFCC1A00 "REG "` + `"VV  "`)
  - Per-view `IPJ` coordinate reference systems (`ProjectionParameters`)
  - Embedded `packedfiles/` Geosoft `.grd` grids (decoded via `pygdb.read_grd`)
  - 2D and 3D `MVIEW` vector group streams:
      * `0xF4/0x81` 2D line segments
      * `0xF5/0x81` 2D polylines (contours, survey flight paths, drillholes)
      * `0xF6/0x81` 2D polygons (closed contour rings, claim polygons)
      * `0xF7/0x81` 2D rectangles
      * `0xF9/0x81` 2D multi-segments
      * `0x0E/0x82` 2D multi-polygons (`n_rings`, `n_total_pts`, ring counts + XY)
      * `0x30/0x82` UTF-8 text labels (`x, y, text`)
      * `0x5E/0x01` contour Z-level (`float64`)
      * `0x20/0x83` 3D polylines / drillhole traces (`n_pts`, `float64[N, 3]`)
      * `0x34/0x83` 3D points / symbols (`float64[4]` = `x, y, z, value/size`)
      * `0x86/0x81` 3D local-to-world plane transform (`float64[9]`)
      * `0x66/0x82` `VECTOR3D` (`3TCV`) 3D vector arrow arrays (`positions`, `vectors`)
      * `0x58`/`0x61`/`0x63` embedded `AGG` / `VOXD` / `VOXSURF` references

Reading only: writing/mutating `.map` or `.geosoft_3dv` files is out of scope.
"""

from __future__ import annotations

import json
import os
import struct
import tempfile
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ._ole2 import Ole2ContainerError, read_ole2_tree
from .grd_reader import GrdHeader, read_grd
from .registry import ProjectionParameters
from .voxel_reader import (
    TLV_CHUNK_MAGIC,
    TLV_GROUP_MAGIC,
    VOX_OBJECT_SENTINEL,
    _parse_ipj_group,
    _read_tlv_header,
)


class MapParseWarning(RuntimeWarning):
    """Warned on recoverable anomalies when reading a `.map` or `.geosoft_3dv` file."""


def _warn(msg: str) -> None:
    warnings.warn(msg, MapParseWarning, stacklevel=3)


@dataclass(frozen=True)
class MapPolyline2D:
    """2D polyline or line segment in view coordinates (with optional contour Z)."""

    coords: np.ndarray  # float64 (N, 2)
    z_value: float | None = None
    closed: bool = False


@dataclass(frozen=True)
class MapPolygon2D:
    """2D polygon or multi-ring polygon in view coordinates."""

    rings: tuple[np.ndarray, ...]  # each float64 (N, 2)
    z_value: float | None = None


@dataclass(frozen=True)
class MapTextLabel:
    """2D text label (`0x30 / 0x82`)."""

    x: float
    y: float
    text: str


@dataclass(frozen=True)
class MapVector3D:
    """3D vector arrow array decoded from an embedded `VECTOR3D` (`3TCV`) block."""

    source_voxel: str
    positions: np.ndarray  # float32 (N, 3)
    vectors: np.ndarray  # float32 (N, 3)
    reg: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MapVectorGroup:
    """One vector / display group inside a Geosoft `.map` or `.geosoft_3dv` view."""

    name: str
    polylines_2d: tuple[MapPolyline2D, ...]
    polygons_2d: tuple[MapPolygon2D, ...]
    text_labels: tuple[MapTextLabel, ...]
    polylines_3d: tuple[np.ndarray, ...]  # each float64 (N, 3)
    points_3d: np.ndarray  # float64 (N, 4) [x, y, z, attr]
    vectors_3d: tuple[MapVector3D, ...]
    embedded_objects: tuple[str, ...]  # e.g. ("AGG",), ("VOXD",), ("VOXSURF",)
    plane_transforms: tuple[tuple[float, ...], ...] = ()

    @property
    def has_geometry(self) -> bool:
        return bool(
            self.polylines_2d
            or self.polygons_2d
            or self.text_labels
            or self.polylines_3d
            or len(self.points_3d) > 0
            or self.vectors_3d
        )


@dataclass(frozen=True)
class MapView:
    """One view (`base`, `data`, `3d`, etc.) inside a Geosoft map / 3D view."""

    name: str
    crs: ProjectionParameters | None
    reg: dict[str, str]
    groups: tuple[MapVectorGroup, ...]

    @property
    def group_names(self) -> list[str]:
        return [g.name for g in self.groups]

    def get_group(self, name: str) -> MapVectorGroup:
        for g in self.groups:
            if g.name == name or g.name.lower() == name.lower():
                return g
        raise KeyError(
            f"Group {name!r} not found in view {self.name!r} (available: {self.group_names})"
        )


@dataclass(frozen=True)
class PackedGrid:
    """Embedded Geosoft `.grd` grid unpacked from `packedfiles/`."""

    stream_name: str
    header: GrdHeader
    data: np.ndarray


@dataclass(frozen=True)
class GeosoftMap:
    """Decoded Geosoft `.map` or `.geosoft_3dv` document."""

    source_name: str
    is_3d: bool
    reg: dict[str, str]
    views: tuple[MapView, ...]
    packed_files: dict[str, bytes] = field(repr=False)
    packed_grids: tuple[PackedGrid, ...] = ()

    @property
    def view_names(self) -> list[str]:
        return [v.name for v in self.views]

    def get_view(self, name: str) -> MapView:
        for v in self.views:
            if v.name == name or v.name.lower() == name.lower():
                return v
        raise KeyError(f"View {name!r} not found (available: {self.view_names})")

    def extract_packed_files(self, out_dir: str | Path) -> list[Path]:
        """Write all `packedfiles/` streams (embedded `.grd`, `.xml`, etc.) to `out_dir`."""
        dst = Path(out_dir)
        dst.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for name, raw in self.packed_files.items():
            safe = name.replace("/", "_").replace("\\", "_")
            p = dst / safe
            p.write_bytes(raw)
            written.append(p)
        return written

    def to_geojson(self, out_path: str | Path, *, view_name: str | None = None) -> Path:
        """Export 2D/3D vector features from a view (default: `data`, else `3d`, else first) to GeoJSON."""
        if view_name is not None:
            view = self.get_view(view_name)
        else:
            names_lower = {v.name.lower(): v for v in self.views}
            view = (
                names_lower.get("data")
                or names_lower.get("3d")
                or (self.views[0] if self.views else None)
            )
            if view is None:
                raise ValueError(f"No views available in {self.source_name}")

        features: list[dict[str, Any]] = []
        for g in view.groups:
            for pl in g.polylines_2d:
                props: dict[str, Any] = {
                    "view": view.name,
                    "group": g.name,
                    "kind": "polyline_2d",
                }
                if pl.z_value is not None:
                    props["z_value"] = pl.z_value
                features.append(
                    {
                        "type": "Feature",
                        "properties": props,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": pl.coords.tolist(),
                        },
                    }
                )
            for poly in g.polygons_2d:
                props = {"view": view.name, "group": g.name, "kind": "polygon_2d"}
                if poly.z_value is not None:
                    props["z_value"] = poly.z_value
                rings_list = []
                for ring in poly.rings:
                    pts = ring.tolist()
                    if len(pts) >= 3 and pts[0] != pts[-1]:
                        pts.append(pts[0])
                    rings_list.append(pts)
                if len(rings_list) == 1:
                    geom: dict[str, Any] = {
                        "type": "Polygon",
                        "coordinates": rings_list,
                    }
                else:
                    geom = {
                        "type": "MultiPolygon",
                        "coordinates": [[r] for r in rings_list],
                    }
                features.append(
                    {"type": "Feature", "properties": props, "geometry": geom}
                )
            for pl3 in g.polylines_3d:
                features.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "view": view.name,
                            "group": g.name,
                            "kind": "polyline_3d",
                        },
                        "geometry": {"type": "LineString", "coordinates": pl3.tolist()},
                    }
                )
            for row in g.points_3d:
                features.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "view": view.name,
                            "group": g.name,
                            "kind": "point_3d",
                            "value": float(row[3]),
                        },
                        "geometry": {
                            "type": "Point",
                            "coordinates": [
                                float(row[0]),
                                float(row[1]),
                                float(row[2]),
                            ],
                        },
                    }
                )
            for lbl in g.text_labels:
                features.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "view": view.name,
                            "group": g.name,
                            "kind": "label",
                            "text": lbl.text,
                        },
                        "geometry": {"type": "Point", "coordinates": [lbl.x, lbl.y]},
                    }
                )

        fc: dict[str, Any] = {
            "type": "FeatureCollection",
            "name": f"{self.source_name}:{view.name}",
            "features": features,
        }
        if view.crs is not None:
            fc["crs_name"] = view.crs.name
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fc, indent=2), encoding="utf-8")
        return path


def _unwrap_tlv_members(buf: bytes) -> tuple[str, list[bytes]]:
    magic, grp_len, _ver, tag, _leg = _read_tlv_header(buf, 0, len(buf))
    if magic != TLV_GROUP_MAGIC:
        raise ValueError(f"Expected TLV group magic 0x0FF000FF, got {magic:#x}")
    grp_name = tag.rstrip(b"\x00").decode("ascii", errors="replace")
    pos = 32
    end = min(len(buf), 32 + grp_len)
    members: list[bytes] = []
    while pos < end:
        cmagic, clen, _cv, _ct, _cl = _read_tlv_header(buf, pos, end)
        if cmagic != TLV_CHUNK_MAGIC:
            break
        pos += 32
        members.append(buf[pos : pos + clen])
        pos += clen
    return grp_name, members


def _parse_reg_stream(buf: bytes) -> dict[str, str]:
    gname, mems = _unwrap_tlv_members(buf)
    if gname != "REG" or not mems:
        return {}
    m = mems[0]
    if len(m) < 36:
        return {}
    sent, tag, _ver, _flag = struct.unpack_from("<I4s2I", m, 0)
    if sent != VOX_OBJECT_SENTINEL or tag != b"REG ":
        return {}
    vs, vtag, _vfl, gs_type, count = struct.unpack_from("<I4sIiI", m, 16)
    if vs != VOX_OBJECT_SENTINEL or vtag != b"VV  ":
        return {}
    stride = -gs_type if gs_type < 0 else 256
    out: dict[str, str] = {}
    pos = 36
    for _ in range(count):
        if pos + stride > len(m):
            break
        slot = m[pos : pos + stride]
        pos += stride
        parts = slot.split(b"\x00")
        key = parts[0].decode("latin1", errors="replace")
        val = parts[1].decode("latin1", errors="replace") if len(parts) > 1 else ""
        if key:
            out[key] = val
    return out


def _parse_vector3d(buf: bytes) -> MapVector3D | None:
    gname, mems = _unwrap_tlv_members(buf)
    if gname != "VECTOR3D" or not mems:
        return None
    m0 = mems[0]
    if len(m0) < 0x110 or struct.unpack_from("<I4s", m0, 0) != (
        VOX_OBJECT_SENTINEL,
        b"3TCV",
    ):
        return None

    # Locate embedded VV TLV groups carrying GS_FLOAT3D (positions, then vectors)
    vv_arrays: list[np.ndarray] = []
    pos = m0.find(b"\xff\x00\xf0\x0f")
    while pos != -1 and pos + 32 <= len(m0):
        magic, glen, _v, tag, _l = _read_tlv_header(m0, pos, len(m0))
        if magic != TLV_GROUP_MAGIC:
            break
        tname = tag.rstrip(b"\x00").decode("ascii", errors="replace")
        sub = m0[pos : pos + 32 + glen]
        if tname == "VV":
            _, smems = _unwrap_tlv_members(sub)
            if smems and len(smems[0]) >= 20:
                s0 = smems[0]
                vs, vtag, _vfl, gs_type, cnt = struct.unpack_from("<I4sIiI", s0, 0)
                if (
                    vs == VOX_OBJECT_SENTINEL
                    and vtag == b"VV  "
                    and gs_type == 10
                    and 20 + cnt * 12 <= len(s0)
                ):
                    arr = (
                        np.frombuffer(s0, dtype="<f4", count=cnt * 3, offset=20)
                        .reshape(cnt, 3)
                        .copy()
                    )
                    vv_arrays.append(arr)
        pos += 32 + glen
        nxt = m0.find(b"\xff\x00\xf0\x0f", pos)
        pos = nxt

    if len(vv_arrays) < 2:
        return None
    src_vox = (
        mems[1].split(b"\x00", 1)[0].decode("latin1", errors="replace")
        if len(mems) > 1
        else ""
    )
    reg = _parse_reg_stream(mems[2]) if len(mems) > 2 else {}
    return MapVector3D(
        source_voxel=src_vox, positions=vv_arrays[0], vectors=vv_arrays[1], reg=reg
    )


def _parse_mview_group(name: str, buf: bytes) -> MapVectorGroup:
    polylines_2d: list[MapPolyline2D] = []
    polygons_2d: list[MapPolygon2D] = []
    text_labels: list[MapTextLabel] = []
    polylines_3d: list[np.ndarray] = []
    points_3d: list[tuple[float, float, float, float]] = []
    vectors_3d: list[MapVector3D] = []
    embedded_objs: list[str] = []
    plane_xforms: list[tuple[float, ...]] = []

    pos = 0
    n = len(buf)
    cur_z: float | None = None

    while pos + 2 <= n:
        op = buf[pos]
        fl = buf[pos + 1]
        if op == 0x00 and fl == 0x00:
            break  # MVIEW end-of-group terminator
        if fl & 0x80:
            if pos + 6 > n:
                _warn(
                    f"Truncated variable opcode ({op:#x}, {fl:#x}) in group {name!r} at {pos:#x}"
                )
                break
            plen = struct.unpack_from("<I", buf, pos + 2)[0]
            if pos + 6 + plen > n:
                _warn(
                    f"Variable opcode ({op:#x}, {fl:#x}) length {plen} overflows group {name!r}"
                )
                break
            pay = buf[pos + 6 : pos + 6 + plen]
            pos += 6 + plen
        elif fl == 0x01:
            if pos + 10 > n:
                break
            pay = buf[pos + 2 : pos + 10]
            pos += 10
        else:
            _warn(
                f"Unknown MVIEW opcode flags ({op:#x}, {fl:#x}) in group {name!r} at {pos:#x}"
            )
            break

        # Decode geometry & metadata opcodes
        if op == 0x5E and fl == 0x01 and len(pay) == 8:
            cur_z = struct.unpack_from("<d", pay, 0)[0]
        elif op == 0xF4 and fl == 0x81 and len(pay) == 32:
            x0, y0, x1, y1 = struct.unpack_from("<4d", pay, 0)
            polylines_2d.append(
                MapPolyline2D(
                    coords=np.array([[x0, y0], [x1, y1]], dtype=np.float64),
                    z_value=cur_z,
                )
            )
        elif op == 0xF5 and fl == 0x81 and len(pay) >= 16 and len(pay) % 16 == 0:
            pts = np.frombuffer(pay, dtype="<f8").reshape(-1, 2).copy()
            polylines_2d.append(MapPolyline2D(coords=pts, z_value=cur_z, closed=False))
        elif op == 0xF6 and fl == 0x81 and len(pay) >= 16 and len(pay) % 16 == 0:
            pts = np.frombuffer(pay, dtype="<f8").reshape(-1, 2).copy()
            polygons_2d.append(MapPolygon2D(rings=(pts,), z_value=cur_z))
        elif op == 0xF7 and fl == 0x81 and len(pay) == 32:
            x0, y0, x1, y1 = struct.unpack_from("<4d", pay, 0)
            rect = np.array(
                [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]], dtype=np.float64
            )
            polygons_2d.append(MapPolygon2D(rings=(rect,), z_value=cur_z))
        elif op == 0xF9 and fl == 0x81 and len(pay) >= 32 and len(pay) % 32 == 0:
            segs = np.frombuffer(pay, dtype="<f8").reshape(-1, 2, 2).copy()
            for seg in segs:
                polylines_2d.append(MapPolyline2D(coords=seg, z_value=cur_z))
        elif op == 0x0E and fl == 0x82 and len(pay) >= 8:
            n_rings, n_total = struct.unpack_from("<2I", pay, 0)
            hdr_sz = 8 + 4 * n_rings
            if hdr_sz + n_total * 16 <= len(pay):
                counts = struct.unpack_from(f"<{n_rings}I", pay, 8)
                all_xy = np.frombuffer(
                    pay, dtype="<f8", count=n_total * 2, offset=hdr_sz
                ).reshape(n_total, 2)
                rings: list[np.ndarray] = []
                idx = 0
                for cnt in counts:
                    rings.append(all_xy[idx : idx + cnt].copy())
                    idx += cnt
                polygons_2d.append(MapPolygon2D(rings=tuple(rings), z_value=cur_z))
        elif op == 0x30 and fl == 0x82 and len(pay) >= 17:
            tx, ty = struct.unpack_from("<2d", pay, 0)
            raw_s = pay[16:].split(b"\x00", 1)[0]
            if raw_s.startswith(b"\xef\xbb\xbf"):
                text = raw_s[3:].decode("utf-8", errors="replace")
            else:
                text = raw_s.decode("latin1", errors="replace")
            text_labels.append(MapTextLabel(x=tx, y=ty, text=text))
        elif op == 0x20 and fl == 0x83 and len(pay) >= 4:
            n_pts = struct.unpack_from("<I", pay, 0)[0]
            if 4 + n_pts * 24 <= len(pay):
                pts3 = (
                    np.frombuffer(pay, dtype="<f8", count=n_pts * 3, offset=4)
                    .reshape(n_pts, 3)
                    .copy()
                )
                polylines_3d.append(pts3)
        elif op == 0x34 and fl == 0x83 and len(pay) == 32:
            points_3d.append(struct.unpack_from("<4d", pay, 0))
        elif op == 0x86 and fl == 0x81 and len(pay) == 72:
            plane_xforms.append(struct.unpack_from("<9d", pay, 0))
        elif (
            op in (0x58, 0x61, 0x63, 0x66)
            and fl == 0x82
            and len(pay) >= 32
            and pay[:4] == b"\xff\x00\xf0\x0f"
        ):
            tname = pay[16:32].rstrip(b"\x00").decode("ascii", errors="replace")
            embedded_objs.append(tname)
            if op == 0x66 and tname == "VECTOR3D":
                v3 = _parse_vector3d(pay)
                if v3 is not None:
                    vectors_3d.append(v3)

    pts3_arr = (
        np.asarray(points_3d, dtype=np.float64)
        if points_3d
        else np.empty((0, 4), dtype=np.float64)
    )
    return MapVectorGroup(
        name=name,
        polylines_2d=tuple(polylines_2d),
        polygons_2d=tuple(polygons_2d),
        text_labels=tuple(text_labels),
        polylines_3d=tuple(polylines_3d),
        points_3d=pts3_arr,
        vectors_3d=tuple(vectors_3d),
        embedded_objects=tuple(embedded_objs),
        plane_transforms=tuple(plane_xforms),
    )


def _try_parse_packed_grd(stream_name: str, raw: bytes) -> PackedGrid | None:
    """Attempt to decode a Geosoft GRD v2 payload from `packedfiles/` via `read_grd`."""
    if len(raw) < 512:
        return None
    es, sf = struct.unpack_from("<2i", raw, 0)
    if es not in (1, 2, 4, 8, 1025, 1026, 1028, 1032) or sf not in (1, 2):
        return None
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".grd", delete=False) as tf:
            tf.write(raw)
            tmp_path = tf.name
        hdr, vals = read_grd(tmp_path)
        arr = np.asarray(vals, dtype=np.float64)
        if (
            hdr.shape_v > 0
            and hdr.shape_e > 0
            and arr.size == hdr.shape_v * hdr.shape_e
        ):
            arr = arr.reshape(hdr.shape_v, hdr.shape_e)
        return PackedGrid(stream_name=stream_name, header=hdr, data=arr)
    except (ValueError, struct.error, OSError):
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def read_map(
    source: str | Path | bytes, *, source_name: str | None = None
) -> GeosoftMap:
    """Read and parse a Geosoft `.map` or `.geosoft_3dv` binary container."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        raw = bytes(source)
        name = source_name or "<bytes>"
    else:
        path = Path(source)
        raw = path.read_bytes()
        name = source_name or path.name

    try:
        streams = read_ole2_tree(raw)
    except Ole2ContainerError as exc:
        raise ValueError(
            f"Not a valid Geosoft .map/.geosoft_3dv OLE2 file ({name}): {exc}"
        ) from exc

    info = streams.get("info", b"")
    if len(info) < 4 or info[:4] != b"MAP\x1a":
        raise ValueError(
            f"Missing Geosoft MAP\\x1a info header in {name} (got {info[:8]!r})"
        )

    root_reg = _parse_reg_stream(streams["reg"]) if "reg" in streams else {}

    # Discover all views under `views/<view_name>/`
    view_names = sorted(
        {
            k.split("/")[1]
            for k in streams
            if k.startswith("views/") and k.count("/") >= 2
        }
    )
    views: list[MapView] = []
    is_3d = False
    for vname in view_names:
        prefix = f"views/{vname}/"
        if (
            vname.lower() == "3d"
            or f"{prefix} viewdata /_3dn" in streams
            or f"{prefix} viewdata /view3d_tree" in streams
        ):
            is_3d = True

        crs: ProjectionParameters | None = None
        ipj_key = f"{prefix} viewdata /ipj"
        if ipj_key in streams and len(streams[ipj_key]) > 32:
            try:
                crs = _parse_ipj_group(streams[ipj_key][32:])[0]
            except (ValueError, struct.error) as exc:
                _warn(f"Could not parse IPJ in {name} view {vname!r}: {exc}")

        vreg_key = f"{prefix} viewdata /reg"
        vreg = _parse_reg_stream(streams[vreg_key]) if vreg_key in streams else {}

        groups: list[MapVectorGroup] = []
        for k, b in sorted(streams.items()):
            if not k.startswith(prefix):
                continue
            rest = k[len(prefix) :]
            if (
                "/" in rest
                or rest == vname
                or rest == "___~___"
                or rest.startswith("_____temp")
            ):
                continue
            groups.append(_parse_mview_group(rest, b))
        views.append(MapView(name=vname, crs=crs, reg=vreg, groups=tuple(groups)))

    packed_files: dict[str, bytes] = {}
    packed_grids: list[PackedGrid] = []
    for k, b in sorted(streams.items()):
        if not k.startswith("packedfiles/"):
            continue
        short = k[len("packedfiles/") :]
        if short == "___~___":
            continue
        packed_files[short] = b
        pg = _try_parse_packed_grd(short, b)
        if pg is not None:
            packed_grids.append(pg)

    return GeosoftMap(
        source_name=name,
        is_3d=is_3d,
        reg=root_reg,
        views=tuple(views),
        packed_files=packed_files,
        packed_grids=tuple(packed_grids),
    )
