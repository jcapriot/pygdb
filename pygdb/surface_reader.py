"""
Clean-room reader for Geosoft `.geosoft_surface` 3D geological/geophysical
isosurface & mesh files.

Derived entirely from public information:
  - Byte-level analysis of 4 real public `.geosoft_surface` files (16 surface
    shells, 375,977 vertices, 728,212 triangles) from Newfoundland & Labrador
    GeoFiles (`013K0365`, `013K0374`, `013K0376`, `014E0232`).
  - Independent verification against all 4 paired `.geosoft_voxel` 3D inversion
    models via `pygdb.read_voxel`: trilinearly interpolating the paired 3D
    susceptibility/MVI voxel at mesh vertices matches `SecondarySourceMeasure`
    (`Isosurface <val>`) to `1e-9`--`1e-6`, with unit vertex/face normals
    accurate to IEEE 754 float64 precision (`3.3e-16`) and `0` trailing bytes.
  - Shared Geosoft TLV (`0x0FF000FF` / `0x1EE100FF`), `0xFFCC1A00` sentinel,
    and `IPJ` projection framing established in `pygdb.voxel_reader`.

Reading only: writing/mutating `.geosoft_surface` files is out of scope.
"""

from __future__ import annotations

import struct
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ._ole2 import Ole2ContainerError, read_ole2_tree
from .registry import ProjectionParameters
from .voxel_reader import (
    TLV_CHUNK_MAGIC,
    TLV_GROUP_MAGIC,
    VOX_OBJECT_SENTINEL,
    _parse_ipj_group,
    _read_tlv_header,
)

_DUMMY_F64 = -1.0e32
_TRI_DTYPE = np.dtype([("idx", "<u4", 3), ("normal", "<f8", 3)])


class SurfaceParseWarning(RuntimeWarning):
    """Warned on recoverable anomalies when reading a `.geosoft_surface` file."""


def _warn(msg: str) -> None:
    warnings.warn(msg, SurfaceParseWarning, stacklevel=3)


@dataclass(frozen=True)
class GeoSurfaceComponent:
    """One connected mesh component inside a `GEOSURFACE` geometry stream."""

    version: int
    flags: int
    component_id: int
    area: float | None
    volume: float | None
    vertices: np.ndarray  # float64 (N, 3) [x, y, z]
    vertex_normals: np.ndarray  # float64 (N, 3) [nx, ny, nz]
    triangles: np.ndarray  # uint32 (M, 3) [v0, v1, v2]
    face_normals: np.ndarray  # float64 (M, 3) [fnx, fny, fnz]

    @property
    def n_vertices(self) -> int:
        return int(self.vertices.shape[0])

    @property
    def n_triangles(self) -> int:
        return int(self.triangles.shape[0])


@dataclass(frozen=True)
class GeoSurface:
    """One named 3D surface shell inside a `.geosoft_surface` archive."""

    guid: str
    storage_name: str
    name: str
    surface_type: str
    source_name: str
    iso_value: float | None
    color_rgba: tuple[int, int, int, int] | None  # (R, G, B, A) 0..255
    transparency: float | None
    properties: dict[str, Any]
    components: tuple[GeoSurfaceComponent, ...]

    @property
    def n_vertices(self) -> int:
        return sum(c.n_vertices for c in self.components)

    @property
    def n_triangles(self) -> int:
        return sum(c.n_triangles for c in self.components)

    def merged_mesh(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return ``(vertices, triangles, vertex_normals)`` merged across all components."""
        if not self.components:
            return (
                np.empty((0, 3), dtype=np.float64),
                np.empty((0, 3), dtype=np.uint32),
                np.empty((0, 3), dtype=np.float64),
            )
        if len(self.components) == 1:
            c = self.components[0]
            return c.vertices, c.triangles, c.vertex_normals
        verts_list: list[np.ndarray] = []
        norms_list: list[np.ndarray] = []
        tris_list: list[np.ndarray] = []
        offset = 0
        for c in self.components:
            verts_list.append(c.vertices)
            norms_list.append(c.vertex_normals)
            tris_list.append(c.triangles + np.uint32(offset))
            offset += c.n_vertices
        return np.vstack(verts_list), np.vstack(tris_list), np.vstack(norms_list)

    def to_obj(self, out_path: str | Path) -> Path:
        """Export this 3D surface mesh to Wavefront OBJ (zero extra dependencies)."""
        path = Path(out_path)
        verts, tris, norms = self.merged_mesh()
        lines = [
            f"# Exported from Geosoft .geosoft_surface ({self.name}) via pygdb",
            f"o {self.name}",
        ]
        for x, y, z in verts:
            lines.append(f"v {x:.6f} {y:.6f} {z:.6f}")
        for nx, ny, nz in norms:
            lines.append(f"vn {nx:.6f} {ny:.6f} {nz:.6f}")
        for v0, v1, v2 in tris:
            a, b, c = int(v0) + 1, int(v1) + 1, int(v2) + 1
            lines.append(f"f {a}//{a} {b}//{b} {c}//{c}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def to_ply(self, out_path: str | Path) -> Path:
        """Export this 3D surface mesh to binary little-endian Stanford PLY."""
        path = Path(out_path)
        verts, tris, norms = self.merged_mesh()
        header = (
            "ply\n"
            "format binary_little_endian 1.0\n"
            f"comment Geosoft .geosoft_surface: {self.name}\n"
            f"element vertex {len(verts)}\n"
            "property float x\nproperty float y\nproperty float z\n"
            "property float nx\nproperty float ny\nproperty float nz\n"
            f"element face {len(tris)}\n"
            "property list uchar int vertex_indices\n"
            "end_header\n"
        ).encode("ascii")
        v_buf = np.hstack([verts.astype("<f4"), norms.astype("<f4")]).tobytes()
        face_dt = np.dtype([("cnt", "u1"), ("idx", "<i4", 3)])
        f_arr = np.empty(len(tris), dtype=face_dt)
        f_arr["cnt"] = 3
        f_arr["idx"] = tris.astype("<i4")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(header + v_buf + f_arr.tobytes())
        return path


@dataclass(frozen=True)
class GeoSurfaceFile:
    """Decoded Geosoft `.geosoft_surface` container."""

    source_name: str
    file_guid: str
    surface_guids: tuple[str, ...]
    crs: ProjectionParameters | None
    surfaces: tuple[GeoSurface, ...]
    extra_streams: tuple[str, ...] = field(default=())

    @property
    def surface_names(self) -> list[str]:
        return [s.name for s in self.surfaces]

    def get_surface(self, name: str) -> GeoSurface:
        for s in self.surfaces:
            if s.name == name:
                return s
        for s in self.surfaces:
            if s.name.lower() == name.lower():
                return s
        raise KeyError(f"Surface {name!r} not found (available: {self.surface_names})")

    def to_geoh5(self, out_path: str | Path) -> Path:
        """Export all surfaces in this file into a Geoscience ANALYST ``.geoh5`` workspace."""
        from geoh5py.objects import Surface
        from geoh5py.workspace import Workspace

        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        ws = Workspace(str(path)) if path.exists() else Workspace.create(str(path))
        with ws:
            for surf in self.surfaces:
                verts, tris, _ = surf.merged_mesh()
                if len(verts) == 0 or len(tris) == 0:
                    continue
                Surface.create(
                    ws,
                    name=surf.name or surf.guid,
                    vertices=verts,
                    cells=tris.astype(np.uint32),
                )
        return path


def _read_guid(buf: bytes, off: int) -> str:
    return str(uuid.UUID(bytes_le=buf[off : off + 16]))


def _unwrap_tlv_members(
    buf: bytes, expected_tag: str | None = None
) -> tuple[str, list[bytes]]:
    magic, grp_len, _ver, tag, _leg = _read_tlv_header(buf, 0, len(buf))
    if magic != TLV_GROUP_MAGIC:
        raise ValueError(f"Expected TLV group magic 0x0FF000FF, got {magic:#x}")
    grp_name = tag.rstrip(b"\x00").decode("ascii", errors="replace")
    if expected_tag is not None and grp_name != expected_tag:
        raise ValueError(f"Expected TLV group {expected_tag!r}, got {grp_name!r}")
    pos = 32
    end = min(len(buf), 32 + grp_len)
    members: list[bytes] = []
    while pos < end:
        cmagic, clen, _cv, _ct, _cl = _read_tlv_header(buf, pos, end)
        if cmagic != TLV_CHUNK_MAGIC:
            raise ValueError(
                f"Expected TLV member magic 0x1EE100FF at {pos:#x}, got {cmagic:#x}"
            )
        pos += 32
        members.append(buf[pos : pos + clen])
        pos += clen
    return grp_name, members


def _parse_geoprops(buf: bytes) -> dict[str, Any]:
    _, members = _unwrap_tlv_members(buf, "GEOPROPS")
    if not members:
        return {}
    m = members[0]
    sent, _ver, n_props = struct.unpack_from("<3I", m, 0)
    if sent != VOX_OBJECT_SENTINEL:
        raise ValueError(f"Unexpected GEOPROPS sentinel {sent:#x}")
    pos = 12
    props: dict[str, Any] = {}
    for _ in range(n_props):
        klen = struct.unpack_from("<I", m, pos)[0]
        pos += 4
        key = m[pos : pos + klen].decode("utf-8", errors="replace")
        pos += klen
        vtype = struct.unpack_from("<I", m, pos)[0]
        pos += 4
        if vtype == 1:  # int32
            val: Any = struct.unpack_from("<i", m, pos)[0]
            pos += 4
        elif vtype == 5:  # float64
            raw_f = struct.unpack_from("<d", m, pos)[0]
            val = None if raw_f <= _DUMMY_F64 * 0.9 else raw_f
            pos += 8
        elif vtype == 6:  # GUID
            val = _read_guid(m, pos)
            pos += 16
        elif vtype == 7:  # length-prefixed UTF-8 string
            slen = struct.unpack_from("<I", m, pos)[0]
            pos += 4
            val = m[pos : pos + slen].decode("utf-8", errors="replace")
            pos += slen
        elif vtype == 9:  # Geosoft 4-byte colour (A, B, G, R) -> (R, G, B, A)
            a, b, g, r = m[pos : pos + 4]
            val = (r, g, b, a)
            pos += 4
        else:
            _warn(
                f"Unknown GEOPROPS value type {vtype} for key {key!r}; stopping property scan"
            )
            break
        props[key] = val
    return props


def _parse_geosurface_geometry(buf: bytes) -> tuple[GeoSurfaceComponent, ...]:
    _, members = _unwrap_tlv_members(buf, "GEOSURFACE")
    if not members:
        return ()
    m = members[0]
    sent, _ver, n_comp = struct.unpack_from("<3I", m, 0)
    if sent != VOX_OBJECT_SENTINEL:
        raise ValueError(f"Unexpected GEOSURFACE sentinel {sent:#x}")
    pos = 12
    comps: list[GeoSurfaceComponent] = []
    for _ in range(n_comp):
        csent, cver, cflags, cid, area_raw, vol_raw, n_verts = struct.unpack_from(
            "<4I2dI", m, pos
        )
        if csent != VOX_OBJECT_SENTINEL:
            raise ValueError(
                f"Unexpected GEOSURFACE component sentinel {csent:#x} at {pos:#x}"
            )
        pos += 36
        v_arr = np.frombuffer(m, dtype="<f8", count=n_verts * 6, offset=pos).reshape(
            n_verts, 6
        )
        pos += n_verts * 48
        n_tris = struct.unpack_from("<I", m, pos)[0]
        pos += 4
        t_arr = np.frombuffer(m, dtype=_TRI_DTYPE, count=n_tris, offset=pos)
        pos += n_tris * 36
        comps.append(
            GeoSurfaceComponent(
                version=cver,
                flags=cflags,
                component_id=cid,
                area=None if area_raw <= _DUMMY_F64 * 0.9 else area_raw,
                volume=None if vol_raw <= _DUMMY_F64 * 0.9 else vol_raw,
                vertices=v_arr[:, :3].copy(),
                vertex_normals=v_arr[:, 3:6].copy(),
                triangles=t_arr["idx"].copy(),
                face_normals=t_arr["normal"].copy(),
            )
        )

    if pos + 16 <= len(m):
        fsent = struct.unpack_from("<I", m, pos)[0]
        if fsent != VOX_OBJECT_SENTINEL:
            _warn(f"Unexpected GEOSURFACE footer sentinel {fsent:#x} at {pos:#x}")
        pos += 16
    if pos != len(m):
        _warn(f"Unconsumed trailing bytes in GEOSURFACE geometry: {len(m) - pos}")
    return tuple(comps)


def read_surface(
    source: str | Path | bytes, *, source_name: str | None = None
) -> GeoSurfaceFile:
    """Read and parse a Geosoft ``.geosoft_surface`` binary file."""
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
            f"Not a valid .geosoft_surface OLE2 file ({name}): {exc}"
        ) from exc

    if "info" not in streams:
        raise ValueError(f"Missing 'info' stream in .geosoft_surface file ({name})")

    _, info_mems = _unwrap_tlv_members(streams["info"], "GEOSURFACEFILE")
    m0 = info_mems[0]
    sent, _ver = struct.unpack_from("<2I", m0, 0)
    if sent != VOX_OBJECT_SENTINEL:
        raise ValueError(f"Unexpected GEOSURFACEFILE sentinel {sent:#x}")
    file_guid = _read_guid(m0, 8)
    n_surf = struct.unpack_from("<I", m0, 24)[0]
    surface_guids = tuple(_read_guid(m0, 28 + 16 * i) for i in range(n_surf))

    crs: ProjectionParameters | None = None
    if "ipj" in streams and len(streams["ipj"]) > 32:
        try:
            crs = _parse_ipj_group(streams["ipj"][32:])[0]
        except (ValueError, struct.error) as exc:
            _warn(f"Could not parse IPJ CRS in {name}: {exc}")

    # Match OLE2 truncated 31-char storage names `{xxxxxxxx-...~1` to full GUIDs by prefix
    folders = sorted(
        {
            k.split("/")[1]
            for k in streams
            if k.startswith("surfaces/") and k.count("/") >= 2
        }
    )
    guid_by_folder: dict[str, str] = {}
    for fld in folders:
        prefix = fld.split("~")[0].lstrip("{").lower()
        match = next(
            (g for g in surface_guids if g.lower().startswith(prefix)), fld.strip("{}")
        )
        guid_by_folder[fld] = match

    # Preserve declared order from GEOSURFACEFILE info where possible
    order_map = {g: i for i, g in enumerate(surface_guids)}
    folders.sort(key=lambda fld: order_map.get(guid_by_folder[fld], 9999))

    surfaces: list[GeoSurface] = []
    for fld in folders:
        prop_key = f"surfaces/{fld}/properties"
        geom_key = f"surfaces/{fld}/geometry"
        if geom_key not in streams:
            continue
        props = _parse_geoprops(streams[prop_key]) if prop_key in streams else {}
        comps = _parse_geosurface_geometry(streams[geom_key])
        color = props.get("DefaultColour")
        surfaces.append(
            GeoSurface(
                guid=guid_by_folder[fld],
                storage_name=fld,
                name=str(props.get("Name") or guid_by_folder[fld]),
                surface_type=str(props.get("Type") or ""),
                source_name=str(props.get("SourceName") or ""),
                iso_value=props.get("SecondarySourceMeasure")
                if isinstance(props.get("SecondarySourceMeasure"), float)
                else None,
                color_rgba=color
                if isinstance(color, tuple) and len(color) == 4
                else None,
                transparency=props.get("DefaultTransparency")
                if isinstance(props.get("DefaultTransparency"), float)
                else None,
                properties=props,
                components=comps,
            )
        )

    return GeoSurfaceFile(
        source_name=name,
        file_guid=file_guid,
        surface_guids=surface_guids,
        crs=crs,
        surfaces=tuple(surfaces),
    )
