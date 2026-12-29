"""
Unit tests for pygdb.gdb_reader -- header, channel table, line table, and
the blob chain (all three compression variants). Everything here uses
hand-built synthetic byte fixtures (tests/helpers.py); see
test_integration_samples.py for tests against the real local corpus.
"""

from __future__ import annotations

import struct
import warnings
import zlib
from pathlib import Path

import helpers
import numpy as np
import numpy.testing as npt
import pytest
from helpers import ChannelSpec, LineSpec, build_gdb_bytes, build_real_layout_gdb_bytes

import pygdb.gdb_reader as gdb_reader_module
from pygdb.gdb_reader import (
    COMPRESSED_BLOB_HEADER_SIZE,
    BlobHeader,
    GDBParseWarning,
    _decode_numeric_or_string,
    check_magic,
    exact_line_table_start,
    find_blob,
    find_line_table,
    header_fields,
    iter_blobs,
    magic_signature_matches_common_case,
    read_blob_directory,
    read_blob_values,
    read_channels,
    read_lines,
)


@pytest.fixture(params=["python", "native"])
def backend(request, monkeypatch):
    """
    Forces `_decode_numeric_or_string`'s string-decode branch through a
    specific backend for the duration of a test -- mirrors
    tests/test_lzrw1.py's `backend` fixture, for the same reason: without
    it, whichever tests use it only ever exercise ONE of
    `pygdb._native.decode_fixed_width_strings_ucs4` / the pure-Python fallback
    per test run, so a regression in the one NOT currently active
    (typically the pure-Python fallback, since `pygdb._native` is built
    in this dev environment and in CI) would go unnoticed.
    """
    if request.param == "native" and gdb_reader_module._native_ext is None:
        pytest.skip("pygdb._native is not built in this environment")
    if request.param == "python":
        monkeypatch.setattr(gdb_reader_module, "_native_ext", None)
    return request.param


# -- magic / header -----------------------------------------------------------


def test_check_magic():
    assert check_magic(b"!CBD" + b"\x00" * 20)
    assert not check_magic(b"NOPE" + b"\x00" * 20)
    assert not check_magic(b"")


def test_magic_signature_common_case():
    common = bytes.fromhex("21434244000000000000021008010000")[:16]
    assert magic_signature_matches_common_case(common)
    assert not magic_signature_matches_common_case(b"!CBD" + b"\xf0" * 12)


def test_header_fields_basic():
    header = bytearray(128)
    header[0:4] = b"!CBD"
    for offset, value in (
        (24, 50),
        (28, 7),
        (36, 9),
        (40, 10),
        (44, 600),
        (48, 450),
        (100, 1024),
        (120, 2),
    ):
        struct.pack_into("<i", header, offset, value)
    fields = header_fields(bytes(header))
    assert fields == {
        "chans_max": 50,
        "blobs_max": 7,
        "lines_max": 9,
        "users_max": 10,
        "index_slots": 600,
        "data_slots": 450,
        "page_size": 1024,
        "comp_level": 2,
    }


def test_header_fields_truncated_warns_and_returns_none():
    with pytest.warns(GDBParseWarning):
        fields = header_fields(b"!CBD" + b"\x00" * 10)
    assert fields["chans_max"] is None


# -- channel table -------------------------------------------------------------

SIMPLE_CHANNELS = [
    ChannelSpec("Fiducial", dtype_code=3),  # GS_LONG
    ChannelSpec("Easting", dtype_code=5),  # GS_DOUBLE
    ChannelSpec("LineName", dtype_code=-8, string_width=8),
    ChannelSpec("Depths", dtype_code=5, array_width=3),
]
SIMPLE_LINES = [
    LineSpec(
        "L100",
        data={
            "Fiducial": [1, 2, 3],
            "Easting": [100.0, 100.5, 101.0],
            "LineName": ["L100", "L100", "L100"],
            # array_width=3, flattened: 3 fiducials x 3 elements each = 9 values
            "Depths": [0.0, 1.5, 3.0, 4.5, 6.0, 7.5, 9.0, 10.5, 12.0],
        },
    ),
    LineSpec(
        "L200",
        data={
            "Fiducial": [10, 11],
            "Easting": [200.0, 200.5],
            "LineName": ["L200", "L200"],
            # no "Depths" on this line -- a real, sparse, deliberately-missing case
        },
    ),
]


def test_read_channels_happy_path(tmp_path):
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))

    channels = read_channels(str(path))
    by_name = {c.name: c for c in channels}
    assert set(by_name) == {"Fiducial", "Easting", "LineName", "Depths"}

    fid = by_name["Fiducial"]
    assert fid.type_name == "GS_LONG"
    assert not fid.is_string
    assert fid.array_width == 1 and not fid.is_array

    name_chan = by_name["LineName"]
    assert name_chan.is_string
    assert name_chan.string_width == 8
    assert name_chan.type_name == "string[8]"

    depths = by_name["Depths"]
    assert depths.is_array
    assert depths.array_width == 3


def test_read_channels_bad_magic_warns_and_returns_empty(tmp_path):
    path = tmp_path / "not_a_gdb.gdb"
    path.write_bytes(b"NOPE" + b"\x00" * 124)
    with pytest.warns(GDBParseWarning):
        channels = read_channels(str(path))
    assert channels == []


def test_find_channel_table_lowercase_super(tmp_path):
    path = tmp_path / "lowercase_super.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES, super_name="super"))
    channels = read_channels(str(path))
    assert {c.name for c in channels} == {"Fiducial", "Easting", "LineName", "Depths"}


def test_leftover_super_record_before_the_real_one_is_skipped(tmp_path):
    """
    Regression test for `DB_AGG_1164` (GSQ): a freed "SUPER" record left in
    unused line-table capacity implies a channel table whose first slot holds
    a clean line name. The real superuser record, later in the file, must win.
    """
    chans_max = len(SIMPLE_CHANNELS)
    data = bytearray(
        build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES, page_size=4096, users_max=2)
    )
    # Past the synthetic tables, in the padding before the blob region.
    stale_table = 256 + (chans_max + 2 + len(SIMPLE_LINES)) * 128
    stale_user = stale_table + chans_max * 128
    assert stale_user + 128 <= 4096
    data[stale_table : stale_table + 128] = helpers.pack_channel_record("L100", 0)
    data[stale_user : stale_user + 128] = helpers.pack_user_record("SUPER", 0x10000)
    # Put a second copy of the leftover pair first in search order.
    real = data[256 : 256 + (chans_max + 2) * 128]
    shifted = stale_user + 128
    assert shifted + len(real) <= 4096
    data[shifted : shifted + len(real)] = real
    data[256 : 256 + len(real)] = bytes(len(real))
    path = tmp_path / "leftover_super.gdb"
    path.write_bytes(bytes(data))

    assert gdb_reader_module.find_channel_table(bytes(data[:4096])) == shifted
    assert {c.name for c in read_channels(str(path))} == {
        c.name for c in SIMPLE_CHANNELS
    }


def test_channel_table_rejects_a_record_with_both_constants_wrong(tmp_path):
    """Leftover text in `DB_451` (GSQ) passes the dtype, format and width
    checks, but has garbage at both `+108` and `+116`."""
    data = bytearray(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    struct.pack_into("<d", data, 256 + 108, 2.5e257)
    struct.pack_into("<h", data, 256 + 116, 29555)
    path = tmp_path / "leftover_constants.gdb"
    path.write_bytes(bytes(data))

    assert "Fiducial" not in {c.name for c in read_channels(str(path))}


def test_a_real_channel_with_array_width_zero_is_read_as_scalar(tmp_path):
    """`DB_Rad_129` (GSQ) stores width 0 on every channel, with the usual
    constants at `+108`/`+116`; it used to read as having no channels."""
    data = bytearray(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    struct.pack_into("<h", data, 256 + 118, 0)
    path = tmp_path / "zero_width.gdb"
    path.write_bytes(bytes(data))

    widths = {c.name: c.array_width for c in read_channels(str(path))}
    assert widths["Fiducial"] == 1


def test_channel_table_rejects_insane_dtype_code(tmp_path):
    """
    docs/spec.md section 3.1: a real reader must sanity-check candidate
    channel records (dtype/format codes in known valid ranges) rather
    than trust every clean-looking name -- this was found to matter for
    real leftover/uninitialized channel-table capacity in some 1990s
    files. Simulate an insane dtype code directly and confirm it's
    excluded rather than accepted as a bogus channel.
    """
    data = bytearray(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel_table_start = 256  # matches build_gdb_bytes's own layout
    struct.pack_into("<h", data, channel_table_start + 84, 12345)  # nonsense dtype
    path = tmp_path / "insane_dtype.gdb"
    path.write_bytes(bytes(data))

    channels = read_channels(str(path))
    assert "Fiducial" not in {c.name for c in channels}


def test_channel_table_rejects_a_leftover_record_with_zero_array_width(tmp_path):
    """
    Regression test for a real finding (docs/provenance/notes.md section
    6.2d): three real GSQ files hold 16 leftover records in unused
    channel-table capacity with clean names (e.g. a second "RADAR", "UTM
    zone 45N"), a valid dtype (0) and format (0), but array width 0 --
    and no data. They were returned as channels. They also read `+108` = 0
    and `+116` = 0, which tells them from a real zero-width channel.
    """
    data = bytearray(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel_table_start = 256  # matches build_gdb_bytes's own layout
    first = channel_table_start
    struct.pack_into("<h", data, first + 84, 0)  # GS_BYTE, a valid code
    struct.pack_into("<h", data, first + 118, 0)  # zero elements per fiducial
    struct.pack_into("<d", data, first + 108, 0.0)
    struct.pack_into("<h", data, first + 116, 0)
    path = tmp_path / "leftover_record.gdb"
    path.write_bytes(bytes(data))

    names = {c.name for c in read_channels(str(path))}
    assert "Fiducial" not in names
    assert "Easting" in names


# -- line table -----------------------------------------------------------------


def test_read_lines_happy_path(tmp_path):
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))

    lines = read_lines(str(path))
    assert [l.name for l in lines] == ["L100", "L200"]
    assert [l.index for l in lines] == [0, 1]
    assert all(l.category_name == "NORMAL" for l in lines)


def test_read_lines_no_line_table_warns_and_returns_empty(tmp_path):
    path = tmp_path / "no_lines.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, lines=[]))
    with pytest.warns(GDBParseWarning):
        lines = read_lines(str(path))
    assert lines == []


def test_find_line_table_raises_on_no_match():
    data = b"\x00" * 10_000
    with pytest.raises(ValueError):
        find_line_table(data)


# -- blob chain: uncompressed ----------------------------------------------------


def test_iter_blobs_and_find_blob_roundtrip(tmp_path):
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    chans_max = len(SIMPLE_CHANNELS)

    blobs = list(iter_blobs(str(path)))
    seen = {b.line_channel(chans_max) for b in blobs}
    # L100 (line_slot 0) has all 4 channels; L200 (line_slot 1) has 3 (no Depths)
    assert (0, 0) in seen and (0, 3) in seen
    assert (1, 0) in seen and (1, 3) not in seen

    blob = find_blob(str(path), line_slot=0, channel_slot=1)  # L100/Easting
    assert blob is not None
    assert blob.blob_index == 0 * chans_max + 1

    assert (
        find_blob(str(path), line_slot=1, channel_slot=3) is None
    )  # L200 has no Depths


def test_read_blob_values_uncompressed_numeric_and_string(tmp_path):
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channels = {c.name: c for c in read_channels(str(path))}

    blob = find_blob(str(path), line_slot=0, channel_slot=1)
    values = read_blob_values(str(path), blob, channels["Easting"], comp_level=0)
    npt.assert_array_equal(values, [100.0, 100.5, 101.0])
    assert values.flags.writeable

    blob = find_blob(str(path), line_slot=1, channel_slot=2)
    values = read_blob_values(str(path), blob, channels["LineName"], comp_level=0)
    npt.assert_array_equal(values, ["L200", "L200"])
    assert values.flags.writeable

    # dtype sanity: GS_LONG -> int32, GS_DOUBLE -> float64, per
    # GS_TYPE_NUMPY_DTYPE.
    blob = find_blob(str(path), line_slot=0, channel_slot=0)
    values = read_blob_values(str(path), blob, channels["Fiducial"], comp_level=0)
    assert values.dtype == np.dtype("<i4")
    blob = find_blob(str(path), line_slot=0, channel_slot=1)
    values = read_blob_values(str(path), blob, channels["Easting"], comp_level=0)
    assert values.dtype == np.dtype("<f8")


def test_read_blob_values_array_channel_reshapes_to_2d(tmp_path):
    """
    Regression test for VA/array-channel decoding (docs/spec.md section
    5): no test anywhere previously decoded an array channel's actual
    blob values (only its symbol-table metadata, array_width/is_array,
    was tested). `Depths` (array_width=3) on L100 is 3 fiducials x 3
    elements each, flattened on disk -- `read_blob_values` must reshape
    it back into a (3, 3) array with values in the right positions, not
    hand back the flat 9-element buffer.
    """
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channels = {c.name: c for c in read_channels(str(path))}

    blob = find_blob(str(path), line_slot=0, channel_slot=3)  # L100/Depths
    values = read_blob_values(str(path), blob, channels["Depths"], comp_level=0)
    assert values.shape == (3, 3)
    npt.assert_array_equal(
        values,
        [[0.0, 1.5, 3.0], [4.5, 6.0, 7.5], [9.0, 10.5, 12.0]],
    )


def test_decode_array_channel_truncated_flat_count_drops_incomplete_row():
    """
    A flat element count that isn't a whole multiple of array_width
    (truncated file / corrupt data) must warn and drop the trailing
    incomplete row, not raise or return a ragged/unreshapeable result.
    """
    from pygdb.gdb_reader import ChannelRecord

    channel = ChannelRecord(
        index=0,
        offset=0,
        name="Depths",
        dtype_code=5,
        format_code=0,
        raw=b"",
        array_width=3,
    )
    # 3 full rows worth of data (9 doubles) plus 1 extra, incomplete value.
    raw = struct.pack("<10d", 0, 1.5, 3.0, 4.5, 6.0, 7.5, 9.0, 10.5, 12.0, 99.0)
    with pytest.warns(GDBParseWarning, match="incomplete"):
        values = _decode_numeric_or_string(raw, channel, row_count=10)
    assert values.shape == (3, 3)
    npt.assert_array_equal(
        values,
        [[0.0, 1.5, 3.0], [4.5, 6.0, 7.5], [9.0, 10.5, 12.0]],
    )


def test_decode_string_array_channel_edge_case(backend):
    """
    A string-typed array channel (is_string and is_array both true) has
    never been observed in any real sample (docs/spec.md section 5's
    documented open gap) -- confirm it still decodes gracefully (no
    crash, correct shape) rather than assuming it can't happen.
    """
    from pygdb.gdb_reader import ChannelRecord

    channel = ChannelRecord(
        index=0,
        offset=0,
        name="Labels",
        dtype_code=-4,
        format_code=0,
        raw=b"",
        array_width=2,
    )
    raw = b"AB\x00\x00" + b"CD\x00\x00" + b"EF\x00\x00" + b"GH\x00\x00"
    values = _decode_numeric_or_string(raw, channel, row_count=4)
    assert values.shape == (2, 2)
    # dtype width is the longest *decoded* record (2, for "AB"/"CD"/etc.),
    # not the on-disk field width (4) -- see _decode_numeric_or_string's
    # docstring for why.
    assert values.dtype == np.dtype("<U2")
    npt.assert_array_equal(values, [["AB", "CD"], ["EF", "GH"]])


def test_decode_string_channel_edge_cases(tmp_path, backend):
    """
    Direct unit test for the string-decode branch's edge cases -- null
    mid-record, exactly-width-with-no-null, and a non-ASCII byte (which
    must become U+FFFD, matching Python's `bytes.decode("ascii",
    errors="replace")` exactly). Runs against both backends (see the
    `backend` fixture) -- both must agree with this exact expected
    output, including through the all-ASCII fast path
    `decode_fixed_width_strings_ucs4` (rust/src/lib.rs) takes for the
    first two records here.
    """
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel = read_channels(str(path))[2]  # LineName, string_width=8
    assert channel.is_string

    raw = (
        b"abc\x00\x00\x00\x00\x00"  # null mid-record
        + b"exactly8"  # exactly width, no null at all
        + bytes([0xC3, 0xA9])
        + b"\x00" * 6  # non-ASCII bytes -> U+FFFD each
    )
    values = _decode_numeric_or_string(raw, channel, row_count=3)
    npt.assert_array_equal(values, ["abc", "exactly8", "��"])


def test_decode_string_channel_all_empty_records(tmp_path, backend):
    """
    Regression for a real file (USGS OFR 2011-1270 `Kalay_nk.gdb`, a
    `string[255]` coordinate channel): when every record is empty the
    native backend reported a maximum length of 0, and `np.frombuffer`
    cannot view a buffer as the zero-width dtype `<U0`. Both backends
    must return empty strings with the same dtype.
    """
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel = read_channels(str(path))[2]  # LineName, string_width=8
    values = _decode_numeric_or_string(bytes(8 * 3), channel, row_count=3)
    npt.assert_array_equal(values, ["", "", ""])
    assert values.dtype == np.dtype("<U1")


def test_decode_string_arrays_are_writable(tmp_path, backend):
    """
    String decode results are independent, writable arrays -- not
    read-only views -- for both backends. The native path specifically
    returns a `bytearray` (not `bytes`) from Rust (`PyByteArray::new_with`,
    see rust/src/lib.rs), which is what makes `np.frombuffer(...)` on it
    writable with no extra copy; the pure-Python fallback is writable by
    ordinary `np.array()` construction.
    """
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel = {c.name: c for c in read_channels(str(path))}["LineName"]

    values = _decode_numeric_or_string(b"abc\x00\x00\x00\x00\x00", channel, row_count=1)
    assert values.flags.writeable
    values[0] = "xyz"
    assert values[0] == "xyz"


def test_decode_numeric_arrays_are_writable_when_raw_is_a_bytearray(tmp_path):
    """
    Numeric decode results are writable whenever `raw` itself is a
    `bytearray` -- true for all three real on-disk sources
    `read_blob_values` can hand `_decode_numeric_or_string`: a plain
    read (`_read_writable`'s `f.readinto(bytearray(...))`), this
    reader's own LZRW1 decompression (`lzrw1.lzrw1_decompress`, native
    or pure-Python -- both build their result in a mutable buffer
    internally now), and zlib decompression (`read_blob_values` wraps
    stdlib `zlib`'s always-immutable `bytes` output in an explicit
    `bytearray(...)` copy specifically to keep this consistent, since
    `zlib` itself has no way to decompress into a caller-supplied
    buffer). This doesn't exercise the native/Python backend split
    (`_decode_numeric_or_string`'s numeric branch is backend-agnostic,
    just `np.frombuffer` over whatever `raw` already is), so it isn't
    parametrized over `backend` the way the string test above is.
    """
    path = tmp_path / "test.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel = {c.name: c for c in read_channels(str(path))}["Easting"]

    raw = bytearray(struct.pack("<3d", 1.0, 2.0, 3.0))
    values = _decode_numeric_or_string(raw, channel, row_count=3)
    assert values.flags.writeable
    values[0] = 999.0
    assert values[0] == 999.0


def test_iter_blobs_truncated_file_warns_and_returns_partial(tmp_path):
    full = build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES)
    path = tmp_path / "truncated.gdb"
    path.write_bytes(full[: len(full) - 10])  # cut off inside the last blob

    with pytest.warns(GDBParseWarning):
        blobs = list(iter_blobs(str(path)))
    assert len(blobs) > 0  # everything before the truncation point is still returned


def test_iter_blobs_resumes_after_a_page_that_is_not_a_blob(tmp_path):
    """
    Regression for a real file (docs/spec.md section 6.2): pages between
    blobs that are not blobs (leftover data, never-written zero pages).
    The walk used to stop at the first one; it must resume at the next
    page that starts a blob and warn once.
    """
    page_size = 64
    full = build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES, page_size=page_size)
    blob_start = struct.unpack_from("<i", full, 108)[0] * page_size
    first_blob_pages = struct.unpack_from("<i", full, blob_start + 4)[0]
    cut = blob_start + first_blob_pages * page_size
    data = (
        full[:cut] + bytes(page_size) + bytes(page_size) + full[cut:]
    )  # two zero pages
    path = tmp_path / "gap.gdb"
    path.write_bytes(data)

    with pytest.warns(GDBParseWarning, match=r"skipped 2 page\(s\)"):
        blobs = list(iter_blobs(str(path)))
    expected = list(iter_blobs(_write(tmp_path, "full.gdb", full)))
    assert [b.blob_index for b in blobs] == [b.blob_index for b in expected]


# -- blob chain: compressed (standalone fragments, no symbol table needed) ------


def _write(tmp_path, name, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_read_blob_values_compressed_zlib(tmp_path):
    payload = struct.pack("<3d", 1.5, 2.5, 3.5)
    wrapper = helpers.pack_size_chunk_wrapper(payload)
    prefix = helpers.pack_compressed_blob_header(len(payload))
    page_size = len(prefix) + len(wrapper)
    path = _write(tmp_path, "size.gdb", prefix + wrapper)

    from pygdb.gdb_reader import ChannelRecord

    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=3,
        gs_type_code=5,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    values = read_blob_values(path, blob, channel, comp_level=2, page_size=page_size)
    npt.assert_array_equal(values, [1.5, 2.5, 3.5])
    # zlib has no API to decompress into a caller-supplied buffer, so
    # `read_blob_values` pays an explicit `bytearray(...)` copy to keep
    # this writable anyway -- see `_decode_numeric_or_string`'s docstring.
    assert values.flags.writeable


def test_read_blob_values_compressed_lzrw1(tmp_path):
    from pygdb.gdb_reader import ChannelRecord

    payload = helpers.encode_lzrw1_literal(struct.pack("<2i", 42, 43))
    wrapper = helpers.pack_speed_chunk_wrapper(
        payload, decompressed_length=8, marker=helpers.MARKER_COMPRESSED
    )
    prefix = b"\x00" * COMPRESSED_BLOB_HEADER_SIZE
    page_size = len(prefix) + len(wrapper)
    path = _write(tmp_path, "speed.gdb", prefix + wrapper)

    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=2,
        gs_type_code=3,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=3, format_code=0, raw=b""
    )

    values = read_blob_values(path, blob, channel, comp_level=1, page_size=page_size)
    npt.assert_array_equal(values, [42, 43])
    # LZRW1 decompression builds its result in a mutable buffer directly
    # (native `PyByteArray::new_with`, or a `bytearray` in the pure-Python
    # fallback) -- zero-copy writable either way.
    assert values.flags.writeable


def test_read_blob_values_compressed_lzrw1_stored_raw(tmp_path):
    from pygdb.gdb_reader import ChannelRecord

    payload = struct.pack("<2i", 7, 8)  # stored verbatim, no compression
    wrapper = helpers.pack_speed_chunk_wrapper(
        payload, decompressed_length=len(payload), marker=helpers.MARKER_STORED_RAW
    )
    prefix = b"\x00" * COMPRESSED_BLOB_HEADER_SIZE
    page_size = len(prefix) + len(wrapper)
    path = _write(tmp_path, "speed_raw.gdb", prefix + wrapper)

    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=2,
        gs_type_code=3,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=3, format_code=0, raw=b""
    )

    values = read_blob_values(path, blob, channel, comp_level=1, page_size=page_size)
    npt.assert_array_equal(values, [7, 8])


def test_read_blob_values_compressed_lzrw1_multi_chunk_regression(tmp_path):
    """
    Regression: a DB_COMP_SPEED blob is a *chain* of chunks of at most
    16368 decompressed bytes (2046 float64 values) each, not one chunk --
    only the first carries the 16-byte magic, later ones are a bare
    12-byte sub-header plus payload (docs/spec.md section 7.3), and the
    blob header's `+24` field is the total decompressed size across all
    of them. `read_blob_values` used to decode only the first chunk, so
    any channel holding more than 2046 float64 values on a line came
    back silently truncated to exactly 2046 rows, with no warning.
    """
    from pygdb.gdb_reader import ChannelRecord

    chunk_rows = 2046
    rows = 2 * chunk_rows + 100  # two full chunks plus a short last one
    expected = np.arange(rows, dtype="<f8")
    raw = expected.tobytes()
    sizes = [chunk_rows * 8, chunk_rows * 8, 100 * 8]
    offsets = [0, sizes[0], sizes[0] + sizes[1]]
    parts = [raw[o : o + n] for o, n in zip(offsets, sizes)]
    chain = helpers.pack_speed_chunk_wrapper(
        parts[0], sizes[0], helpers.MARKER_STORED_RAW
    )
    for part in parts[1:]:
        chain += helpers.pack_speed_continuation_chunk(
            part, len(part), helpers.MARKER_STORED_RAW
        )
    # Real blobs are padded out to whole pages with non-zero bytes.
    chain += bytes([0xAB]) * 300
    blob_bytes = helpers.pack_compressed_blob_header(len(raw)) + chain
    path = _write(tmp_path, "multi_chunk.gdb", blob_bytes)

    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=0,
        gs_type_code=5,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    values = read_blob_values(
        path, blob, channel, comp_level=1, page_size=len(blob_bytes)
    )
    assert len(values) == rows
    npt.assert_array_equal(values, expected)
    assert values.flags.writeable


def _string_channel(tmp_path):
    path = tmp_path / "strings.gdb"
    path.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    channel = read_channels(str(path))[2]  # LineName, string_width=8
    assert channel.is_string
    return channel


def _string_blob_header(row_count):
    return BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=row_count,
        gs_type_code=-8,
    )


STRING_RECORDS = b"abc\x00\x00\x00\x00\x00" + b"exactly8"


def test_read_blob_values_compressed_zlib_string_channel(tmp_path, backend):
    """A string channel in a Size blob decodes through either backend (the
    native one is asked for an immutable `bytes` here, not a `bytearray`)."""
    channel = _string_channel(tmp_path)
    payload = STRING_RECORDS
    prefix = helpers.pack_compressed_blob_header(len(payload))
    wrapper = helpers.pack_size_chunk_wrapper(payload)
    path = _write(tmp_path, "str_size.gdb", prefix + wrapper)

    values = read_blob_values(
        path,
        _string_blob_header(2),
        channel,
        comp_level=2,
        page_size=len(prefix) + len(wrapper),
    )
    npt.assert_array_equal(values, ["abc", "exactly8"])


def test_read_blob_values_compressed_lzrw1_string_channel(tmp_path, backend):
    channel = _string_channel(tmp_path)
    payload = STRING_RECORDS
    wrapper = helpers.pack_speed_chunk_wrapper(
        payload, len(payload), helpers.MARKER_STORED_RAW
    )
    prefix = helpers.pack_compressed_blob_header(len(payload))
    path = _write(tmp_path, "str_speed.gdb", prefix + wrapper)

    values = read_blob_values(
        path,
        _string_blob_header(2),
        channel,
        comp_level=1,
        page_size=len(prefix) + len(wrapper),
    )
    npt.assert_array_equal(values, ["abc", "exactly8"])


def test_read_blob_values_plain_string_channel_is_read_as_bytes(tmp_path, backend):
    channel = _string_channel(tmp_path)
    blob_bytes = helpers.pack_plain_blob(0, ["abc", "seven77"], -8, 8, page_size=128)
    path = _write(tmp_path, "str_plain.gdb", blob_bytes)

    values = read_blob_values(
        path, _string_blob_header(2), channel, comp_level=0, page_size=128
    )
    npt.assert_array_equal(values, ["abc", "seven77"])
    assert values.flags.writeable


def test_decode_string_input_kinds_agree(tmp_path, backend):
    """bytes (borrowed with no copy), bytearray and memoryview (copied first)
    all decode to the same array."""
    channel = _string_channel(tmp_path)
    expected = ["abc", "exactly8"]
    raws = [bytes(STRING_RECORDS), bytearray(STRING_RECORDS)]
    if backend == "native":
        # Only the native decoder takes any buffer-protocol object; the
        # pure-Python fallback has only ever been given bytes or bytearray.
        raws.append(memoryview(bytearray(STRING_RECORDS)))
    for raw in raws:
        values = _decode_numeric_or_string(raw, channel, row_count=2)
        npt.assert_array_equal(values, expected)


def test_native_decompressors_return_bytes_when_not_writable():
    ext = gdb_reader_module._native_ext
    if ext is None:
        pytest.skip("pygdb._native is not built in this environment")
    payload = struct.pack("<3d", 1.5, 2.5, 3.5)
    compressed = zlib.compress(payload)
    assert type(ext.zlib_decompress(compressed)) is bytearray
    out = ext.zlib_decompress(compressed, writable=False)
    assert type(out) is bytes and out == payload

    chain = helpers.pack_speed_chunk_wrapper(
        payload, len(payload), helpers.MARKER_STORED_RAW
    )
    assert type(ext.decode_speed_blob(chain, len(payload))) is bytearray
    out = ext.decode_speed_blob(chain, len(payload), writable=False)
    assert type(out) is bytes and out == payload


def test_read_blob_values_bare_blob_inside_compressed_file(tmp_path):
    """
    docs/spec.md section 7.4: a real third on-disk variant -- a blob
    inside a file that declares comp_level != 0 but which itself carries
    no chunk wrapper at all, just a plain 48-byte header with raw data.
    A correct reader must probe for the chunk magic and fall back to
    plain decoding when it's absent, rather than trusting comp_level.
    """
    from pygdb.gdb_reader import ChannelRecord

    plain_blob = helpers.pack_plain_blob(0, [1.0, 2.0], dtype_code=5, page_size=64)
    path = _write(tmp_path, "bare.gdb", plain_blob)

    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=0,
        row_count=2,
        gs_type_code=5,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    # comp_level=2 (declared compressed at the file level), but this
    # specific blob has no chunk magic at the expected offset.
    values = read_blob_values(path, blob, channel, comp_level=2, page_size=64)
    npt.assert_array_equal(values, [1.0, 2.0])
    # Same plain-read path as an ordinary DB_COMP_NONE blob (`_read_writable`
    # via `f.readinto`) -- writable with no extra copy.
    assert values.flags.writeable


def _size_blob_header(reserved_200, row_count):
    return BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=0,
        timestamp=0,
        reserved_200=reserved_200,
        row_count=row_count,
        gs_type_code=5,
    )


def _crafted_plain_blob(page_size=256):
    """A plain blob whose data happens to be laid out like a DB_COMP_SIZE blob:
    the chunk magic where the reader probes (data byte 8, header +56), subtype
    2, then a real zlib stream of [101, 102, 103]. Returns the file bytes, the
    number of float64 values the plain header describes, and the data bytes."""
    data = (
        bytes(8)
        + gdb_reader_module._lzrw1.CHUNK_MAGIC
        + struct.pack("<i", 2)
        + bytes(4)
        + zlib.compress(struct.pack("<3d", 101.0, 102.0, 103.0))
    )
    data += bytes(-len(data) % 8)
    n = len(data) // 8
    blob = bytearray(
        helpers.pack_plain_blob(0, [0.0] * n, dtype_code=5, page_size=page_size)
    )
    blob[48 : 48 + len(data)] = data
    return bytes(blob), n, data


def test_plain_class_blob_that_starts_with_the_chunk_magic_is_not_decompressed(
    tmp_path,
):
    """
    A blob whose own header says it is plain (class 200) is decoded as plain
    data even in a compressing file, however its data starts. Without this the
    probe alone took such a blob for a compressed one and quietly returned the
    zlib stream's contents (here [101, 102, 103]) in place of its 6 values.
    """
    from pygdb.gdb_reader import ChannelRecord

    blob_bytes, n, data = _crafted_plain_blob()
    path = _write(tmp_path, "crafted.gdb", blob_bytes)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        values = read_blob_values(
            path, _size_blob_header(200, n), channel, comp_level=2, page_size=256
        )
    npt.assert_array_equal(values, np.frombuffer(data, "<f8"))


def test_zlib_blob_whose_size_disagrees_with_its_header_warns_but_returns_data(
    tmp_path,
):
    """The same bytes under an unknown class still take the compressed path
    (nothing that decoded before stops decoding), but the blob header's +24
    total (0 here, where the zlib stream holds 24 bytes) is cross-checked."""
    from pygdb.gdb_reader import ChannelRecord

    blob_bytes, n, _data = _crafted_plain_blob()
    path = _write(tmp_path, "mismatch.gdb", blob_bytes)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with pytest.warns(
        GDBParseWarning, match=r"decompressed to 24 byte\(s\) but .* says 0"
    ):
        values = read_blob_values(
            path, _size_blob_header(0, n), channel, comp_level=2, page_size=256
        )
    npt.assert_array_equal(values, [101.0, 102.0, 103.0])


def test_class_202_blob_without_the_chunk_magic_warns_and_returns_nothing(tmp_path):
    """A blob whose header says compressed but whose bytes carry no chunk
    magic is not plain data: reading it as plain would return garbage."""
    from pygdb.gdb_reader import ChannelRecord

    plain_bytes = helpers.pack_plain_blob(
        0, [1.0, 2.0, 3.0], dtype_code=5, page_size=64
    )
    path = _write(tmp_path, "no_magic.gdb", plain_bytes)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with pytest.warns(
        GDBParseWarning, match=r"says compressed .* chunk magic is missing"
    ):
        values = read_blob_values(
            path, _size_blob_header(202, 3), channel, comp_level=2, page_size=64
        )
    assert len(values) == 0


def test_class_202_blob_with_the_chunk_magic_decodes_quietly(tmp_path):
    from pygdb.gdb_reader import ChannelRecord

    blob_bytes = helpers.pack_size_compressed_blob(0, [1.5, 2.5, 3.5], 5, page_size=128)
    path = _write(tmp_path, "size202.gdb", blob_bytes)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        values = read_blob_values(
            path, _size_blob_header(202, 3), channel, comp_level=2, page_size=128
        )
    npt.assert_array_equal(values, [1.5, 2.5, 3.5])


def test_chunk_subtype_disagreeing_with_comp_level_warns_but_decodes(tmp_path):
    from pygdb.gdb_reader import ChannelRecord

    blob_bytes = helpers.pack_size_compressed_blob(0, [1.5, 2.5, 3.5], 5, page_size=128)
    path = _write(tmp_path, "size_vs_level.gdb", blob_bytes)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with pytest.warns(GDBParseWarning, match=r"chunk subtype \(2\) disagrees"):
        values = read_blob_values(
            path, _size_blob_header(202, 3), channel, comp_level=1, page_size=128
        )
    npt.assert_array_equal(values, [1.5, 2.5, 3.5])


def test_chunk_subtype_disagreement_warns_once_per_file(tmp_path):
    """The two real `comp_level` 3 files (`EMFlow*_Miller`) carry 1,273
    DB_COMP_SIZE blobs each, and used to warn for every one."""
    from pygdb.gdb_reader import ChannelRecord

    blob_bytes = helpers.pack_size_compressed_blob(0, [1.5, 2.5, 3.5], 5, page_size=128)
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    def read_twice(path):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for _ in (1, 2):
                read_blob_values(
                    path,
                    _size_blob_header(202, 3),
                    channel,
                    comp_level=3,
                    page_size=128,
                )
        return [w for w in caught if "disagrees" in str(w.message)]

    first = _write(tmp_path, "level3_a.gdb", blob_bytes)
    second = _write(tmp_path, "level3_b.gdb", blob_bytes)
    assert len(read_twice(first)) == 1
    assert len(read_twice(second)) == 1  # another file warns again


def test_read_blob_values_administrative_blob_negative_row_count_warns(tmp_path):
    from pygdb.gdb_reader import ChannelRecord

    path = _write(tmp_path, "admin.gdb", b"\x00" * 64)
    blob = BlobHeader(
        offset=0,
        n_pages=1,
        n_pages_dup=1,
        blob_index=999,
        timestamp=0,
        reserved_200=0,
        row_count=-1,
        gs_type_code=4670802,
    )
    channel = ChannelRecord(
        index=0, offset=0, name="x", dtype_code=5, format_code=0, raw=b""
    )

    with pytest.warns(GDBParseWarning):
        values = read_blob_values(path, blob, channel, comp_level=0)
    npt.assert_array_equal(values, [])


# -- blob directory and exact line table ------------------------------------------


def _real_layout_file(tmp_path, **kwargs):
    path = tmp_path / "real.gdb"
    path.write_bytes(
        build_real_layout_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES, **kwargs)
    )
    return str(path)


def test_read_blob_directory_maps_live_slots_to_start_page_and_page_count(tmp_path):
    path = _real_layout_file(tmp_path)
    directory = read_blob_directory(path)
    blobs = {b.blob_index: b for b in iter_blobs(path)}
    first = min(b.offset for b in blobs.values())

    assert directory.data_slots == (len(SIMPLE_LINES) + 1) * len(
        SIMPLE_CHANNELS
    )  # +1 spare line slot
    assert set(directory.entries) == set(blobs)
    for index, (word, n_pages) in directory.entries.items():
        assert word == 0x80000000 | ((blobs[index].offset - first) // 64)
        assert n_pages == blobs[index].n_pages


def test_read_blob_directory_is_none_when_the_directory_is_all_zero(tmp_path):
    assert read_blob_directory(_real_layout_file(tmp_path, directory=False)) is None


def test_read_blob_directory_is_none_when_header_words_are_inconsistent(tmp_path):
    path = _real_layout_file(tmp_path)
    data = bytearray(Path(path).read_bytes())
    struct.pack_into(
        "<i", data, 48, struct.unpack_from("<i", data, 48)[0] + 1
    )  # data_slots != lines_max*chans_max
    Path(path).write_bytes(data)
    assert read_blob_directory(path) is None


def test_read_blob_directory_is_none_for_the_legacy_layout_and_bad_magic(tmp_path):
    legacy = tmp_path / "legacy.gdb"
    legacy.write_bytes(build_gdb_bytes(SIMPLE_CHANNELS, SIMPLE_LINES))
    assert read_blob_directory(str(legacy)) is None
    bad = tmp_path / "bad.gdb"
    bad.write_bytes(b"NOPE" + b"\x00" * 400)
    assert read_blob_directory(str(bad)) is None


def test_directory_resolve_reports_each_status(tmp_path):
    from pygdb.gdb_reader import (
        DIRECTORY_ABSENT,
        DIRECTORY_INVALID,
        DIRECTORY_LIVE,
        DIRECTORY_OUTSIDE,
    )

    path = _real_layout_file(tmp_path, unlisted=[(SIMPLE_LINES[0].name, "Easting")])
    directory = read_blob_directory(path)
    by_offset = {b.offset: b for b in iter_blobs(path)}
    first = min(by_offset)
    live_index = next(i for i in directory.entries)
    assert directory.resolve(live_index, by_offset, first, 64)[0] == DIRECTORY_LIVE
    assert (
        directory.resolve(1, by_offset, first, 64)[0] == DIRECTORY_ABSENT
    )  # L-first/Easting, unlisted
    assert (
        directory.resolve(directory.data_slots, by_offset, first, 64)[0]
        == DIRECTORY_OUTSIDE
    )
    assert (
        directory.resolve(live_index, {}, first, 64)[0] == DIRECTORY_INVALID
    )  # start page is no known blob


def test_exact_line_table_start_matches_the_layout(tmp_path):
    path = _real_layout_file(tmp_path)
    data = Path(path).read_bytes()
    fields = header_fields(data[:256])
    start = exact_line_table_start(data, fields["lines_max"])
    lines = read_lines(path)
    assert [l.offset for l in lines] == [
        start + i * 128 for i in range(len(SIMPLE_LINES))
    ]
    assert [l.index for l in lines] == list(range(len(SIMPLE_LINES)))


def test_exact_line_table_start_declines_when_it_cannot_be_validated(tmp_path):
    legacy = build_gdb_bytes(
        SIMPLE_CHANNELS, SIMPLE_LINES
    )  # no lines_max in the header
    assert exact_line_table_start(legacy, None) is None
    assert exact_line_table_start(legacy, 0) is None
    # a lines_max whose arithmetic lands before the header ends, or on no line record
    assert exact_line_table_start(legacy, 10_000) is None
    assert exact_line_table_start(legacy, 1) is None
    # the fallback still reads that file
    path = tmp_path / "legacy.gdb"
    path.write_bytes(legacy)
    assert [l.name for l in read_lines(str(path))] == [l.name for l in SIMPLE_LINES]
