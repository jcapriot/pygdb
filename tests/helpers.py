"""
Synthetic byte-level fixture builders for the unit test suite.

None of this depends on any real `.gdb`/`.grd` sample file -- everything
here hand-assembles minimal, byte-exact files (or byte fragments) that
match the on-disk layout documented in docs/spec.md, so the reader's
actual parsing logic gets exercised without needing real (uncommitted,
possibly non-redistributable) survey data. See tests/test_integration_samples.py
for tests that *do* use the real local samples/ corpus, skipped when it
isn't present.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field

SYMBOL_RECORD_SIZE = 128
BLOB_MAGIC = b"\xcc\xcc\x00\xff"
BLOB_HEADER_SIZE = 48
COMPRESSED_BLOB_HEADER_SIZE = 56
CHUNK_MAGIC = bytes.fromhex("0f0efffe12345678")

GS_TYPE_STRUCT = {
    0: "b",
    1: "H",
    2: "h",
    3: "i",
    4: "f",
    5: "d",
    6: "B",
    7: "I",
    8: "q",
    9: "Q",
}

MARKER_COMPRESSED = -186263865
MARKER_STORED_RAW = -253635901


def pad_name(name: str, width: int) -> bytes:
    raw = name.encode("ascii")
    if len(raw) >= width:
        raise ValueError(f"name {name!r} too long for a {width}-byte field")
    return raw + b"\x00" * (width - len(raw))


def pack_channel_record(
    name: str,
    dtype_code: int,
    format_code: int = 0,
    array_width: int = 1,
    array_basetype_code: int = 0,
    scale: float = 1.0,
) -> bytes:
    """One 128-byte channel-table record (docs/spec.md section 3.1)."""
    rec = bytearray(SYMBOL_RECORD_SIZE)
    rec[8 : 8 + 64] = pad_name(name, 64)
    struct.pack_into("<h", rec, 84, dtype_code)
    struct.pack_into("<h", rec, 86, array_basetype_code)
    struct.pack_into("<h", rec, 92, format_code)
    struct.pack_into("<h", rec, 94, 10)
    struct.pack_into("<i", rec, 96, 0)
    struct.pack_into("<d", rec, 108, scale)
    struct.pack_into(
        "<h", rec, 116, 5
    )  # 5 on every real channel (docs/spec.md section 3.1)
    struct.pack_into("<h", rec, 118, array_width)
    return bytes(rec)


def pack_line_record(name: str, category_code: int = 100) -> bytes:
    """One 128-byte line-table record (docs/spec.md section 3.2)."""
    rec = bytearray(SYMBOL_RECORD_SIZE)
    rec[32 : 32 + 64] = pad_name(name, 64)
    struct.pack_into("<i", rec, 108, category_code)
    return bytes(rec)


def pack_user_record(name: str, category: int = 0x20000, plus_124: int = -1) -> bytes:
    """One 128-byte user-table record, with the category and `+124` every
    real superuser record has (docs/spec.md section 3.3)."""
    rec = bytearray(SYMBOL_RECORD_SIZE)
    rec[8 : 8 + 64] = pad_name(name, 64)
    struct.pack_into("<i", rec, 84, category)
    struct.pack_into("<i", rec, 124, plus_124)
    return bytes(rec)


# The line record's true +104..+123, identical on every real line
# (docs/spec.md section 3.2).
LINE_BLOCK = bytes.fromhex("aec59df414e384bcd6bf91c6176e05b5b5b89346")


def empty_record() -> bytes:
    return bytes(SYMBOL_RECORD_SIZE)


def _encode_values(
    values: Sequence[int | float | str], dtype_code: int, string_width: int | None
) -> bytes:
    if dtype_code < 0:
        assert string_width is not None
        out = bytearray()
        for v in values:
            out += pad_name(str(v), string_width)
        return bytes(out)
    fmt = GS_TYPE_STRUCT[dtype_code]
    return struct.pack(f"<{len(values)}{fmt}", *values)


def pack_plain_blob(
    blob_index: int,
    values: Sequence[int | float | str],
    dtype_code: int,
    string_width: int | None = None,
    page_size: int = 64,
    timestamp: int = 0,
    fid_start: float = 0.0,
    fid_increment: float = 1.0,
) -> bytes:
    """
    A complete, page-padded DB_COMP_NONE blob: 48-byte header + raw
    values + zero padding out to a whole number of `page_size` pages
    (docs/spec.md section 6.3). The channel's fiducial start and
    increment go at `+24`/`+32`; the defaults, 0.0 and 1.0, write the
    same bytes this builder always has.
    """
    data = _encode_values(values, dtype_code, string_width)
    n_pages = max(1, math.ceil((BLOB_HEADER_SIZE + len(data)) / page_size))
    header = bytearray(BLOB_HEADER_SIZE)
    header[0:4] = BLOB_MAGIC
    struct.pack_into("<i", header, 4, n_pages)
    struct.pack_into("<i", header, 8, n_pages)
    struct.pack_into("<i", header, 12, blob_index)
    struct.pack_into("<i", header, 16, timestamp)
    struct.pack_into("<i", header, 20, 200)
    struct.pack_into("<d", header, 24, fid_start)
    struct.pack_into("<d", header, 32, fid_increment)
    struct.pack_into("<i", header, 40, len(values))
    struct.pack_into("<i", header, 44, dtype_code if dtype_code >= 0 else 5)
    blob = bytes(header) + data
    blob += b"\x00" * (n_pages * page_size - len(blob))
    return blob


@dataclass
class ChannelSpec:
    name: str
    dtype_code: int
    string_width: int | None = None
    array_width: int = 1
    format_code: int = 0


@dataclass
class LineSpec:
    name: str
    # channel name -> sequence of values recorded for that channel on this
    # line; a channel omitted here has no blob at all (a real, common,
    # sparse case -- docs/spec.md section 1).
    data: dict
    # channel name -> (fiducial start, fiducial increment) for that
    # channel's blob on this line; a channel omitted here gets the
    # builder's default (0.0, 1.0).
    fiducials: dict = field(default_factory=dict)


def build_gdb_bytes(
    channels: list[ChannelSpec],
    lines: list[LineSpec],
    page_size: int = 64,
    users_max: int = 2,
    comp_level: int = 0,
    super_name: str = "SUPER",
    line_table_prefix: bytes = b"",
    compressed: bool = False,
) -> bytes:
    """
    Assemble a complete, minimal, byte-exact synthetic `.gdb` file:
    header, channel table, user table (with the default superuser name
    `find_channel_table` anchors on), line table, and an uncompressed
    blob chain with real data for whatever (line, channel) pairs
    `lines[i].data` actually specifies.

    `line_table_prefix` optionally prepends raw 128-byte record(s) before
    `lines`' own records -- e.g. built with `pack_line_record(...,
    category_code=65636)` to reproduce the real, found-by-testing
    line-table indexing quirk documented in docs/spec.md section 3.2
    (see test_gdb.py's calibration regression test). This shifts every
    real line's *physical* slot number (and therefore its blob_index)
    forward by `len(line_table_prefix) // SYMBOL_RECORD_SIZE`, exactly
    as it would for a real file with such a prefix.

    `compressed=True` writes every blob as a one-chunk DB_COMP_SIZE blob
    (`pack_size_compressed_blob`, numeric channels only) and, if
    `comp_level` is left at 0, sets it to 2 (DB_COMP_SIZE) in the header.

    Deliberately does not attempt every real-world variant this format
    has (Speed compression, VA sub-array grouping beyond a flat value list,
    the REG/IPJ registry, older-file quirks) -- those are covered by
    smaller, targeted byte fragments elsewhere in this test suite
    instead of folding everything into one mega-builder.
    """
    chans_max = len(channels)
    phantom_lines = len(line_table_prefix) // SYMBOL_RECORD_SIZE

    channel_table = b"".join(
        pack_channel_record(
            c.name,
            c.dtype_code,
            format_code=c.format_code,
            array_width=c.array_width,
        )
        for c in channels
    )
    user_table = pack_user_record(super_name) + empty_record() * (users_max - 1)
    line_table = line_table_prefix + b"".join(pack_line_record(l.name) for l in lines)

    channel_table_start = 256
    user_table_start = channel_table_start + chans_max * SYMBOL_RECORD_SIZE
    line_table_start = user_table_start + users_max * SYMBOL_RECORD_SIZE
    tables_end = line_table_start + len(line_table)

    blob_start = ((tables_end + page_size - 1) // page_size) * page_size

    blobs = bytearray()
    for line_index, line in enumerate(lines):
        for chan_index, c in enumerate(channels):
            if c.name not in line.data:
                continue
            blob_index = (line_index + phantom_lines) * chans_max + chan_index
            fid_start, fid_increment = line.fiducials.get(c.name, (0.0, 1.0))
            if compressed:
                blobs += pack_size_compressed_blob(
                    blob_index,
                    line.data[c.name],
                    c.dtype_code,
                    page_size=page_size,
                    fid_start=fid_start,
                    fid_increment=fid_increment,
                )
                continue
            blobs += pack_plain_blob(
                blob_index,
                line.data[c.name],
                c.dtype_code,
                string_width=c.string_width,
                page_size=page_size,
                fid_start=fid_start,
                fid_increment=fid_increment,
            )

    total_size = blob_start + len(blobs)
    buf = bytearray(total_size)
    buf[0:4] = b"!CBD"
    buf[4:16] = bytes.fromhex("000000000000021008010000")[:12]
    struct.pack_into("<i", buf, 24, chans_max)
    struct.pack_into("<i", buf, 40, users_max)
    struct.pack_into("<i", buf, 100, page_size)
    struct.pack_into("<i", buf, 108, blob_start // page_size)
    struct.pack_into("<i", buf, 120, comp_level or (2 if compressed else 0))

    buf[channel_table_start : channel_table_start + len(channel_table)] = channel_table
    buf[user_table_start : user_table_start + len(user_table)] = user_table
    buf[line_table_start : line_table_start + len(line_table)] = line_table
    buf[blob_start : blob_start + len(blobs)] = blobs
    return bytes(buf)


def build_real_layout_gdb_bytes(
    channels: list[ChannelSpec],
    lines: list[LineSpec],
    page_size: int = 64,
    users_max: int = 2,
    comp_level: int = 0,
    line_table_prefix: bytes = b"",
    spare_line_slots: int = 1,
    directory: bool = True,
    stale_copies: Sequence[tuple] = (),
    unlisted: Sequence[tuple] = (),
    corrupt_entries: dict | None = None,
    blob_symbols: dict | None = None,
    blobs_max: int = 4,
    admin_blobs: Sequence[bytes] = (),
    leading_junk_pages: int = 0,
    user_records: Sequence[bytes] | None = None,
    line_types: dict | None = None,
    line_blocks: dict | None = None,
    line_categories: dict | None = None,
) -> bytes:
    """
    Like `build_gdb_bytes`, but laid out the way real files are
    (docs/spec.md section 2.1/2.2): header, 24 bytes, blob directory at
    offset 280, blob-symbol table, line table (`lines_max` slots),
    channel table, user table, page padding, blob chain -- with the
    header words (`lines_max`, `blobs_max`, the directory slot counts,
    the running symbol totals, ...) the reader now relies on.

    Records are placed at their true boundaries (docs/spec.md section
    2.1): each begins with its name, so the directory ends exactly where
    the blob-symbol table begins, and the line table's legacy start
    (32 bytes before its first name) overlaps the last blob symbol's
    zero tail.

    Parameters
    ----------
    line_table_prefix, spare_line_slots
        Raw records placed before `lines`' own, and empty capacity slots
        after them (`lines_max` covers all three).
    directory : bool
        Write a live directory entry for every listed blob. `False`
        leaves the directory all-zero (a file with no directory).
    stale_copies : sequence of (line_name, channel_name, values, "before" | "after")
        An extra, non-live copy of that (line, channel)'s blob placed
        before or after the live one in the chain.
    unlisted : sequence of (line_name, channel_name)
        Blobs kept in the chain but given a zero directory slot.
    corrupt_entries : dict of {(line_name, channel_name): kind}
        Give that pair a non-zero but invalid directory entry. `kind` is
        one of `"bad_page"` (start page is not a blob header),
        `"wrong_index"` (points at another pair's blob),
        `"wrong_pages"` (right start, wrong page count) or
        `"bad_flag"` (top nibble 0x4: the live bit is not set). The
        valid kind `"rewritten"` sets the 0x40000000 rewrite bit on an
        otherwise correct entry (top nibble 0xC, docs/spec.md section
        2.2).
    blob_symbols : dict of {int : str or (str, int)}, optional
        Blob-symbol records by slot: a name (a live symbol, category 0)
        or `(name, category)`, e.g. a freed slot's `0x10000`.
    blobs_max : int, default 4
        Blob-symbol table capacity.
    admin_blobs : sequence of bytes
        Complete, page-padded administrative blobs appended to the chain
        after the data blobs.
    leading_junk_pages : int, default 0
        Pages of non-blob bytes at the start of the blob region, before
        the first blob -- a real file was found with one (docs/spec.md
        section 6.2). Directory start pages still count from the region
        start.
    user_records : sequence of bytes, optional
        The user table's records (default: one real superuser record,
        then empty slots).
    line_types, line_blocks : dict, optional
        By line name, a line type (true `+96`, default 0) or 20-byte
        block (true `+104..+123`, default the real constant pattern).
    line_categories : dict, optional
        By line name, a category code (default 100). A group line (200)
        gets a group class name written at its true `+84` instead of a
        date and line number (docs/spec.md section 3.2), which runs on past
        `+96` when the name is long.
    """
    corrupt_entries = corrupt_entries or {}
    line_types = line_types or {}
    line_blocks = line_blocks or {}
    line_categories = line_categories or {}
    chans_max = len(channels)
    phantom = len(line_table_prefix) // SYMBOL_RECORD_SIZE
    lines_max = phantom + len(lines) + spare_line_slots
    cache = 4
    data_slots = lines_max * chans_max
    index_slots = data_slots + blobs_max + users_max + cache

    dir_start = 280
    blob_symbol_start = dir_start + 6 * index_slots
    line_table_start = blob_symbol_start + blobs_max * SYMBOL_RECORD_SIZE - 32
    channel_table_start = line_table_start + lines_max * SYMBOL_RECORD_SIZE + 24
    user_table_start = channel_table_start + chans_max * SYMBOL_RECORD_SIZE
    index_size = user_table_start + users_max * SYMBOL_RECORD_SIZE + 8
    blob_start = ((index_size + page_size - 1) // page_size) * page_size

    chan_index = {c.name: i for i, c in enumerate(channels)}
    line_index = {l.name: i + phantom for i, l in enumerate(lines)}
    spec = {c.name: c for c in channels}

    def blob_for(line_name, channel_name, values):
        c = spec[channel_name]
        return pack_plain_blob(
            line_index[line_name] * chans_max + chan_index[channel_name],
            values,
            c.dtype_code,
            string_width=c.string_width,
            page_size=page_size,
        )

    chain = []  # (key, is_live, bytes)
    for l in lines:
        for c in channels:
            if c.name not in l.data:
                continue
            key = (l.name, c.name)
            before = [
                v
                for (ln, cn, v, where) in stale_copies
                if (ln, cn) == key and where == "before"
            ]
            after = [
                v
                for (ln, cn, v, where) in stale_copies
                if (ln, cn) == key and where == "after"
            ]
            chain += [(key, False, blob_for(*key, v)) for v in before]
            chain.append((key, True, blob_for(*key, l.data[c.name])))
            chain += [(key, False, blob_for(*key, v)) for v in after]

    chain += [(None, False, bytes(raw)) for raw in admin_blobs]

    offsets, position = [], leading_junk_pages * page_size
    for _key, _live, raw in chain:
        offsets.append(position)
        position += len(raw)
    live_at = {
        key: (offsets[i], len(raw) // page_size)
        for i, (key, live, raw) in enumerate(chain)
        if live
    }

    buf = bytearray(blob_start + position)
    buf[0:4] = b"!CBD"
    buf[4:16] = bytes.fromhex("000000000000021008010000")
    for offset, value in (
        (24, chans_max),
        (28, blobs_max),
        (32, cache),
        (36, lines_max),
        (40, users_max),
        (44, index_slots),
        (48, data_slots),
        (52, data_slots + blobs_max),
        (56, data_slots + blobs_max + users_max),
        (60, data_slots + blobs_max + users_max),
        (64, blobs_max + lines_max + chans_max + users_max),
        (72, blobs_max),
        (76, blobs_max + lines_max),
        (80, blobs_max + lines_max + chans_max),
        (100, page_size),
        (104, index_size),
        (108, blob_start // page_size),
        (120, comp_level),
    ):
        struct.pack_into("<i", buf, offset, value)

    if directory:
        other_pages = {k: v for k, v in live_at.items()}
        for (line_name, channel_name), (offset, n_pages) in live_at.items():
            key = (line_name, channel_name)
            if key in unlisted:
                continue
            slot = line_index[line_name] * chans_max + chan_index[channel_name]
            word, count = 0x80000000 | (offset // page_size), n_pages
            kind = corrupt_entries.get(key)
            if kind == "bad_page":
                word += 1
            elif kind == "wrong_index":
                other = next(v for k, v in other_pages.items() if k != key)
                word = 0x80000000 | (other[0] // page_size)
            elif kind == "wrong_pages":
                count += 1
            elif kind == "bad_flag":
                word = 0x40000000 | (offset // page_size)
            elif kind == "rewritten":
                word = 0xC0000000 | (offset // page_size)
            struct.pack_into("<IH", buf, dir_start + 6 * slot, word, count)

    line_table = line_table_prefix + b"".join(
        pack_line_record(l.name, line_categories.get(l.name, 100)) for l in lines
    )
    buf[line_table_start : line_table_start + len(line_table)] = line_table
    for slot, symbol in (blob_symbols or {}).items():
        name, category = (symbol, 0) if isinstance(symbol, str) else symbol
        rec = bytearray(SYMBOL_RECORD_SIZE)
        rec[0:64] = pad_name(name, 64)
        struct.pack_into("<i", rec, 76, category)
        start = blob_symbol_start + slot * SYMBOL_RECORD_SIZE
        buf[start : start + SYMBOL_RECORD_SIZE] = rec
    channel_table = b"".join(
        pack_channel_record(
            c.name, c.dtype_code, format_code=c.format_code, array_width=c.array_width
        )
        for c in channels
    )
    buf[channel_table_start : channel_table_start + len(channel_table)] = channel_table
    if user_records is None:
        user_records = [pack_user_record("SUPER")] + [empty_record()] * (users_max - 1)
    user_table = b"".join(user_records)
    buf[user_table_start : user_table_start + len(user_table)] = user_table
    # Each line's true +96 (type) and +104..+123 fall in the next 128-byte
    # window; the last line's reach into the channel table's leading bytes,
    # as in real files. Written last so nothing overwrites them.
    for i in range(len(lines)):
        start = line_table_start + (phantom + i) * SYMBOL_RECORD_SIZE + 32
        struct.pack_into("<i", buf, start + 96, line_types.get(lines[i].name, 0))
        buf[start + 104 : start + 124] = line_blocks.get(lines[i].name, LINE_BLOCK)
        if line_categories.get(lines[i].name, 100) == 200:
            buf[start + 84 : start + 104] = pad_name("Addtional_Area", 20)
    for (_key, _live, raw), offset in zip(chain, offsets):
        buf[blob_start + offset : blob_start + offset + len(raw)] = raw
    for i in range(leading_junk_pages * page_size):
        buf[blob_start + i] = 0x70 + (i % 7)  # never the blob magic
    return bytes(buf)


# -- standalone compressed-blob fragments (no symbol table needed) ---------


def pack_size_chunk_wrapper(payload: bytes) -> bytes:
    """The 16-byte shared magic + DB_COMP_SIZE subtype, then a raw zlib
    stream directly (docs/spec.md section 7.2) -- no further sub-header."""
    header = CHUNK_MAGIC + struct.pack("<ii", 2, 0)
    return header + zlib.compress(payload)


def pack_size_compressed_blob(
    blob_index: int,
    values: Sequence[int | float],
    dtype_code: int,
    page_size: int = 64,
    fid_start: float = 0.0,
    fid_increment: float = 1.0,
) -> bytes:
    """
    A complete, page-padded DB_COMP_SIZE data blob: the 56-byte
    compressed header (docs/spec.md section 7.4) -- blob class 202 at
    `+20`, decompressed size at `+24`, chunk span at `+28`, the
    fiducial start and increment at `+32`/`+40`, row count at `+48`,
    type code at `+52` -- then one zlib chunk, zero-padded to whole
    pages. Numeric channels only.
    """
    data = _encode_values(values, dtype_code, None)
    chunk = pack_size_chunk_wrapper(data)
    n_pages = max(1, math.ceil((56 + len(chunk)) / page_size))
    header = bytearray(56)
    header[0:4] = BLOB_MAGIC
    struct.pack_into("<iiii", header, 4, n_pages, n_pages, blob_index, 0)
    struct.pack_into("<i", header, 20, 202)
    struct.pack_into("<ii", header, 24, len(data), len(chunk))
    struct.pack_into("<dd", header, 32, fid_start, fid_increment)
    struct.pack_into("<ii", header, 48, len(values), dtype_code)
    blob = bytes(header) + chunk
    return blob + b"\x00" * (n_pages * page_size - len(blob))


def pack_speed_chunk_wrapper(
    payload: bytes, decompressed_length: int, marker: int
) -> bytes:
    """
    The 16-byte shared magic + DB_COMP_SPEED subtype, then the 12-byte
    length sub-header, then `payload` (docs/spec.md section 7.3).
    `chunk_length` is computed to include the 12-byte sub-header, per
    the confirmed on-disk convention.
    """
    header = CHUNK_MAGIC + struct.pack("<ii", 1, 0)
    chunk_length = 12 + len(payload)
    length_header = struct.pack("<iii", decompressed_length, chunk_length, marker)
    return header + length_header + payload


def pack_speed_continuation_chunk(
    payload: bytes, decompressed_length: int, marker: int
) -> bytes:
    """
    A second-or-later chunk of a multi-chunk DB_COMP_SPEED blob
    (docs/spec.md section 7.3): just the bare 12-byte sub-header --
    *no* 16-byte magic, which only the blob's first chunk carries --
    immediately followed by its payload. `chunk_length` includes the 12
    header bytes, as for a first chunk.
    """
    return struct.pack("<iii", decompressed_length, 12 + len(payload), marker) + payload


def pack_compressed_blob_header(
    total_decompressed_length: int,
    fid_start: float | None = None,
    fid_increment: float | None = None,
) -> bytes:
    """
    The 56-byte header preceding a compressed blob's chunk chain
    (docs/spec.md section 7.4), zero-filled except for the one field
    the reader needs: `+24`, the blob's total decompressed size across
    every chunk. With `fid_start`/`fid_increment`, also the blob class
    (202, `+20`) and the channel's fiducial pair at `+32`/`+40`.
    """
    header = bytearray(56)
    struct.pack_into("<i", header, 24, total_decompressed_length)
    if fid_start is not None:
        header[0:4] = BLOB_MAGIC
        struct.pack_into("<i", header, 20, 202)
        struct.pack_into("<dd", header, 32, fid_start, fid_increment)
    return bytes(header)


def encode_lzrw1_literal(data: bytes) -> bytes:
    """
    Encode `data` (at most 16 bytes) as one canonical LZRW1 group: a
    control word of all-zero bits (every item in this group is a literal
    byte, per Ross Williams' original scheme -- see pygdb/lzrw1.py) plus
    the literal bytes themselves. A minimal, always-valid way to
    hand-construct real LZRW1 output without needing an actual encoder.
    """
    if not 0 < len(data) <= 16:
        raise ValueError("one LZRW1 group holds 1-16 items")
    control = 0  # every bit 0 => every item this group is a literal
    return struct.pack("<H", control) + data


def encode_lzrw1_literal_then_copy(
    literal: bytes, copy_offset: int, copy_length: int
) -> bytes:
    """
    Encode one LZRW1 group containing `literal`'s bytes (as individual
    literal items) followed by one copy-item referencing `copy_offset`
    bytes back in the *already-decoded output*, `copy_length` bytes long
    (1-16, offset up to 4095) -- exercising the back-reference path in
    `lzrw1_decompress`, not just all-literal groups.
    """
    if not 0 < len(literal) < 16:
        raise ValueError("need room in the 16-item group for the copy item too")
    if not 1 <= copy_length <= 16:
        raise ValueError("copy_length must be 1-16")
    if not 0 < copy_offset <= 4095:
        raise ValueError("copy_offset must fit the 12-bit field (1-4095)")
    control = 1 << len(literal)  # bit set only for the trailing copy item
    b0 = ((copy_offset >> 4) & 0xF0) | (copy_length - 1)
    b1 = copy_offset & 0xFF
    return struct.pack("<H", control) + literal + bytes([b0, b1])


# -- .grd builders -----------------------------------------------------------

GRD_HEADER_SIZE = 512


def build_grd_uncompressed(
    values: Sequence[float], shape_e: int, shape_v: int, typecode: str = "d"
) -> bytes:
    import array

    es = {"b": 1, "B": 1, "h": 2, "H": 2, "i": 4, "I": 4, "f": 4, "d": 8}[typecode]
    sign_flag = {"b": 1, "B": 0, "h": 1, "H": 0, "i": 1, "I": 0, "f": 2, "d": 2}[
        typecode
    ]
    header = bytearray(GRD_HEADER_SIZE)
    struct.pack_into("<5i", header, 0, es, sign_flag, shape_e, shape_v, 1)
    struct.pack_into("<5d", header, 20, 1.0, 1.0, 0.0, 0.0, 0.0)
    struct.pack_into("<2d", header, 60, 0.0, 1.0)
    body = array.array(typecode, values).tobytes()
    return bytes(header) + body


def build_grd_compressed(
    values: Sequence[float],
    shape_e: int,
    shape_v: int,
    typecode: str = "d",
    vectors_per_block: int = 1,
) -> bytes:
    """
    A synthetic compressed .grd: real zlib-compressed blocks assembled
    per docs/spec.md section 4's confirmed layout (offset table + size
    table + 16-byte-per-block sub-header + a standalone zlib stream per
    block).
    """
    import array

    es = {"b": 1, "B": 1, "h": 2, "H": 2, "i": 4, "I": 4, "f": 4, "d": 8}[typecode]
    sign_flag = {"b": 1, "B": 0, "h": 1, "H": 0, "i": 1, "I": 0, "f": 2, "d": 2}[
        typecode
    ]
    header = bytearray(GRD_HEADER_SIZE)
    struct.pack_into("<5i", header, 0, es + 1024, sign_flag, shape_e, shape_v, 1)
    struct.pack_into("<5d", header, 20, 1.0, 1.0, 0.0, 0.0, 0.0)
    struct.pack_into("<2d", header, 60, 0.0, 1.0)

    raw = array.array(typecode, values).tobytes()
    row_bytes = vectors_per_block * shape_e * es
    blocks = [raw[i : i + row_bytes] for i in range(0, len(raw), row_bytes)]
    n_blocks = len(blocks)

    block_sub_header = bytes.fromhex("0f0efffe12345678") + struct.pack("<ii", 2, 0)
    compressed_blocks = [zlib.compress(b) for b in blocks]
    sizes = [len(block_sub_header) + len(cb) for cb in compressed_blocks]

    body_prefix_len = 16 + n_blocks * 8 + n_blocks * 4
    offsets = []
    running = GRD_HEADER_SIZE + body_prefix_len
    for size in sizes:
        offsets.append(running)
        running += size

    body = bytearray()
    body += b"\x00" * 8  # unexamined 8-byte signature field
    body += struct.pack("<i", n_blocks)
    body += struct.pack("<i", vectors_per_block)
    for off in offsets:
        body += struct.pack("<q", off)
    for size in sizes:
        body += struct.pack("<i", size)
    for cb in compressed_blocks:
        body += block_sub_header + cb

    assert GRD_HEADER_SIZE + len(body) == running
    return bytes(header) + bytes(body)
