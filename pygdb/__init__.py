"""
pygdb: a clean-room Python reader for Geosoft's proprietary `.gdb`
("Geosoft Database") and sibling `.grd` grid file formats.

This package is an independent, third-party implementation produced by
reverse-engineering the on-disk format using only publicly available
information (vendor-published open-source code/docs, independent
third-party readers, and byte-level analysis of real, publicly
downloaded sample files). It has no affiliation with, and is not
endorsed by, Geosoft Inc., Seequent, or Bentley Systems -- see
docs/provenance/ for the full research trail behind this
implementation.

Reading only: writing/mutating `.gdb` or `.grd` files is out of scope.
"""

from .gdb import GDB, CompressionInfo
from .gdb_reader import (
    BlobDirectory,
    BlobHeader,
    ChannelRecord,
    GDBParseWarning,
    LineRecord,
    check_magic,
    exact_line_table_start,
    find_blob,
    find_channel_table,
    find_line_table,
    header_fields,
    iter_blobs,
    read_blob_directory,
    read_blob_symbols,
    read_blob_values,
    read_channels,
    read_lines,
)
from .grd_reader import GrdHeader, GRDParseWarning, read_grd
from .lzrw1 import LZRW1DecodeError
from .map_reader import (
    GeosoftMap,
    MapParseWarning,
    MapPolygon2D,
    MapPolyline2D,
    MapTextLabel,
    MapVector3D,
    MapVectorGroup,
    MapView,
    PackedGrid,
    read_map,
)
from .registry import (
    ChannelMaker,
    DisplayListEntry,
    ProjectionParameters,
    find_channel_makers,
    find_channel_roles,
    find_channel_settings,
    find_coordinate_systems,
    find_display_lists,
    find_projection_parameters,
)
from .surface_reader import (
    GeoSurface,
    GeoSurfaceComponent,
    GeoSurfaceFile,
    SurfaceParseWarning,
    read_surface,
)
from .unseen import GDBUnseenFeatureWarning, unseen_feature_report
from .voxel_reader import (
    VoxelData,
    VoxelHeader,
    VoxelParseWarning,
    VoxelStats,
    read_voxel,
    read_voxel_header,
)

__all__ = [
    "GDB",
    "BlobDirectory",
    "BlobHeader",
    "ChannelMaker",
    "ChannelRecord",
    "CompressionInfo",
    "DisplayListEntry",
    "GDBParseWarning",
    "GDBUnseenFeatureWarning",
    "GRDParseWarning",
    "GeoSurface",
    "GeoSurfaceComponent",
    "GeoSurfaceFile",
    "GeosoftMap",
    "GrdHeader",
    "LZRW1DecodeError",
    "LineRecord",
    "MapParseWarning",
    "MapPolygon2D",
    "MapPolyline2D",
    "MapTextLabel",
    "MapVector3D",
    "MapVectorGroup",
    "MapView",
    "PackedGrid",
    "ProjectionParameters",
    "SurfaceParseWarning",
    "VoxelData",
    "VoxelHeader",
    "VoxelParseWarning",
    "VoxelStats",
    "check_magic",
    "exact_line_table_start",
    "find_blob",
    "find_channel_makers",
    "find_channel_roles",
    "find_channel_settings",
    "find_channel_table",
    "find_coordinate_systems",
    "find_display_lists",
    "find_line_table",
    "find_projection_parameters",
    "header_fields",
    "iter_blobs",
    "read_blob_directory",
    "read_blob_symbols",
    "read_blob_values",
    "read_channels",
    "read_grd",
    "read_lines",
    "read_map",
    "read_surface",
    "read_voxel",
    "read_voxel_header",
    "unseen_feature_report",
]

from importlib.metadata import PackageNotFoundError, version

try:
    # Reads the installed distribution's metadata -- itself sourced
    # from rust/Cargo.toml's [package].version via pyproject.toml's
    # dynamic version (see [project] there), so this never needs its
    # own hardcoded copy to keep in sync.
    __version__ = version("python-gdb")
except PackageNotFoundError:  # pragma: no cover -- only when not installed
    __version__ = "0.0.0+unknown"
