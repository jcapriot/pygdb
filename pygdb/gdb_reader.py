"""
Clean-room reader for Geosoft .gdb database files.

Status: reads the file magic/header, walks the channel and line symbol
tables, and reads real channel data for every compression mode
(DB_COMP_NONE, DB_COMP_SPEED/LZRW1, DB_COMP_SIZE/zlib, single- or
multi-page blobs, and the "bare"/uncompressed-blob-inside-a-compressed-
file variant) via iter_blobs()/find_blob()/read_blob_values() -- see
docs/provenance/notes.md sections 6.6/6.6b/6.6d for the full derivation.
Still open: REG/IPJ registry content is only partially decoded (section
6.7/6.8), and a handful of header/record fields remain [UNKNOWN] -- see
docs/spec.md and docs/provenance/notes.md for the complete, current
picture.

Robustness: this reader is designed to degrade gracefully rather than
hard-crash on a blob/chunk/record it can't parse -- a truncated file
(cut-off download, or a blob chain that runs past EOF), an
administrative-blob variant it doesn't recognize, an unrecognized
channel type, or anything else that doesn't fit the confirmed
structure. Functions return whatever they successfully decoded up to
the point of trouble (an empty list/dict in the worst case) rather than
raising, and always pair that with a `GDBParseWarning` (see its
docstring) identifying what couldn't be decoded and why. This is a
deliberate engineering choice, not new format research -- see docs/provenance/notes.md
for the design rationale and docs/provenance/log.md for when/why it was added.

Confidence markers below mirror docs/provenance/notes.md: [CONFIRMED] =
verified against two independent real files with a falsifiable
structural test; [LIKELY] = passed one real test but not independently
cross-checked; [GUESS] = plausible pattern, not tested; values otherwise
unlabeled in comments are the [UNKNOWN] raw offsets, kept for whoever
continues this.

Every numeric constant used for interpretation (GS_* type codes,
DB_CHAN_FORMAT_*, DB_SYMB_NAME_SIZE, etc.) comes from reading Geosoft's
own published, BSD-licensed source at
https://github.com/GeosoftInc/gxpy/blob/master/geosoft/gxapi/__init__.py
-- publicly available vendor source, not obtained by running anything.

No Geosoft software of any kind was installed, imported, or executed to
produce this code.
"""

from __future__ import annotations

import contextlib
import re
import struct
import warnings
import zlib
from dataclasses import dataclass
from typing import BinaryIO

import numpy as np

from . import lzrw1 as _lzrw1
from . import unseen

try:
    from . import _native as _native_ext
except ImportError:
    _native_ext = None


class GDBParseWarning(RuntimeWarning):
    """
    Warned whenever this reader hits a blob, chunk, or record it can't parse.

    Covers an unexpected byte sequence, a file that ends prematurely
    (truncated download, or a blob chain that runs past EOF), an
    administrative-blob variant it doesn't recognize, or anything else
    that doesn't fit the confirmed structure. This reader is designed
    to degrade gracefully rather than hard-crash on this whole class
    of problem: functions return whatever they successfully decoded up
    to the point of trouble (a shorter-than-expected list, an empty
    list, or in the worst case an empty result) instead of raising,
    and a `GDBParseWarning` describing what couldn't be decoded and
    why is always issued alongside, so a caller can tell a clean,
    complete result from a partial one and go investigate.

    Notes
    -----
    See docs/provenance/notes.md's "reader robustness" notes for the
    design rationale (an explicit engineering request, not new format
    research).

    This does not apply to a handful of genuine precondition failures
    that aren't "this file has an interesting anomaly" (e.g. calling
    `read_blob_values` with a `channel`/`blob` pair that can't
    possibly match) -- those still raise normally.
    """


def _warn(msg: str) -> None:
    warnings.warn(msg, GDBParseWarning, stacklevel=3)


MAGIC = b"!CBD"
# The 16-byte header opening was found byte-identical across both real
# sample files (Magnetic_Data.gdb and Radiometric_Data.gdb) -- see
# docs/provenance/notes.md 6.1. Treated here as a fixed format/version signature.
HEADER_SIGNATURE = bytes.fromhex("21434244000000000000021008010000".replace(" ", ""))[
    :16
]

SYMBOL_RECORD_SIZE = 128  # [CONFIRMED] -- constant stride of every symbol
# table record (channel, line, and user records
# all observed at this stride)

# Vendor-published GX type codes (geosoft/gxapi/__init__.py). Positive
# values only here -- negative values in a channel record instead mean
# "string, N bytes wide" where N = -value (see decode_dtype below).
GS_TYPE_NAMES = {
    0: "GS_BYTE",
    1: "GS_USHORT",
    2: "GS_SHORT",
    3: "GS_LONG",
    4: "GS_FLOAT",
    5: "GS_DOUBLE",
    6: "GS_UBYTE",
    7: "GS_ULONG",
    8: "GS_LONG64",
    9: "GS_ULONG64",
    10: "GS_FLOAT3D",
    11: "GS_DOUBLE3D",
    12: "GS_FLOAT2D",
    13: "GS_DOUBLE2D",
}

# struct format codes for each GS_* type -- used for `_element_width`'s
# byte-width math (struct.calcsize), independent of whichever decode
# strategy actually reads the bytes.
GS_TYPE_STRUCT = {
    0: "b",  # GS_BYTE (signed, per GS_S1* constants)
    1: "H",  # GS_USHORT
    2: "h",  # GS_SHORT
    3: "i",  # GS_LONG
    4: "f",  # GS_FLOAT
    5: "d",  # GS_DOUBLE
    6: "B",  # GS_UBYTE
    7: "I",  # GS_ULONG
    8: "q",  # GS_LONG64
    9: "Q",  # GS_ULONG64
}

# Little-endian numpy dtype strings for each GS_* type (explicit `<`
# byte-order prefix, matching this format's confirmed little-endian
# layout everywhere else -- a platform-native dtype would silently
# misdecode on a big-endian host). Used by `_decode_numeric_or_string`
# for `np.frombuffer`; `GS_TYPE_STRUCT` above is kept separately since
# `_element_width` only needs a byte count, not a full dtype.
GS_TYPE_NUMPY_DTYPE = {
    0: "<i1",  # GS_BYTE (signed)
    1: "<u2",  # GS_USHORT
    2: "<i2",  # GS_SHORT
    3: "<i4",  # GS_LONG
    4: "<f4",  # GS_FLOAT
    5: "<f8",  # GS_DOUBLE
    6: "<u1",  # GS_UBYTE
    7: "<u4",  # GS_ULONG
    8: "<i8",  # GS_LONG64
    9: "<u8",  # GS_ULONG64
}

# Vendor-published per-type "dummy"/no-data sentinel (docs/spec.md
# section 4, docs/provenance/notes.md section 2) -- keyed identically
# to `GS_TYPE_NUMPY_DTYPE` above. The byte/short/long/float/double
# entries (codes 0-6) are **[CONFIRMED]**: independently cross-checked
# against two unrelated sources (Geosoft's own published constants and
# the separate, independent Loop3D reader's own table -- see
# `grd_reader.py`'s `_DUMMIES`, which has the identical values keyed by
# `array` module typecode instead) and confirmed appearing verbatim as
# real "no data" markers in real decoded channel values (e.g.
# `rDUMMY=-1.0E32` in real `Easting`-type channels). `GS_ULONG`'s
# (code 7) and both 64-bit types' (codes 8-9) dummy values are
# **[LIKELY]**: vendor-published (`docs/provenance/log.md`'s
# vendor-constant dump), matching the same enum's pattern exactly, but
# not yet independently observed as an in-file sentinel the way the
# others were -- `.grd` files, the one other place this project reads
# these dummies from, apparently never use 8-byte elements in practice,
# so there's been no real data to check codes 8-9 against yet either.
GS_TYPE_DUMMY_VALUE = {
    0: -127,  # GS_BYTE / GS_S1DM
    1: 65535,  # GS_USHORT / GS_U2DM
    2: -32767,  # GS_SHORT / GS_S2DM
    3: -2147483647,  # GS_LONG / GS_S4DM (== iDUMMY)
    4: -1.0e32,  # GS_FLOAT / GS_R4DM (== rDUMMY)
    5: -1.0e32,  # GS_DOUBLE / GS_R8DM (== rDUMMY)
    6: 255,  # GS_UBYTE / GS_U1DM
    7: 4294967295,  # GS_ULONG / GS_U4DM -- [LIKELY], see above
    8: -(2**63),  # GS_LONG64 / GS_S8DM -- [LIKELY], see above
    9: 2**64 - 1,  # GS_ULONG64 / GS_U8DM -- [LIKELY], see above
}

DB_CHAN_FORMAT_NAMES = {
    0: "NORMAL",
    1: "EXP",
    2: "TIME",
    3: "DATE",
    4: "GEOGR",
    5: "SIGDIG",
    6: "HEX",
}

# Vendor-published DB_ARRAY_BASETYPE_* constants (geosoft/gxapi/__init__.py).
# [LIKELY] match for the int16 field at relative offset +86 -- see
# docs/provenance/notes.md "VA / array channels" section. Confirmed to hold value 1
# (TIME_WINDOWS) on real multi-gate TEM decay-curve array channels, but
# also seen as a constant non-zero value across *every* channel (including
# obviously-scalar ones) in three older real files, so treat this field's
# meaning with more caution than the array-width field below.
DB_ARRAY_BASETYPE_NAMES = {
    0: "NONE",
    1: "TIME_WINDOWS",
    2: "TIMES",
    3: "FREQUENCIES",
    4: "ELEVATIONS",
    5: "DEPTHS",
    6: "VELOCITIES",
    7: "DISCRETE_TIME_WINDOWS",
    8: "ENERGIES",
}


@dataclass(eq=False)
class ChannelRecord:
    """
    One record from a `.gdb` file's channel symbol table.

    Attributes
    ----------
    index : int
        Slot index into the channel table.
    offset : int
        Byte offset of this record within the file.
    name : str
        Channel name.
    dtype_code : int
        Raw int16 value: positive = `GS_*` type (see
        `GS_TYPE_NUMPY_DTYPE`), negative = `-string_width`.
    format_code : int
        Raw int16 display-format code (see `DB_CHAN_FORMAT_NAMES`).
    raw : bytes
        The record's raw, undecoded bytes.
    array_width : int, default 1
        **[CONFIRMED]** relative offset +118, int16. 1 = plain scalar
        channel (the overwhelming majority of real channels seen). >1
        = a true VA/array channel storing that many elements per
        fiducial "cell" -- e.g. 24 (time-decay gates) or 30 (depth
        layers) in the real AG106386 Georgetown conductivity file.
        Independently cross-checked against that same file's
        plain-text ASCII sibling (.dfn) format, which spells out
        "30F10.4" (Fortran-style: 30 repetitions of a float field) for
        the exact same channel name -- see docs/provenance/notes.md.
    array_basetype_code : int, default 0
        **[LIKELY]** relative offset +86, int16.
    name_is_clean : bool, default True
        False if the name field was NUL-unterminated or had
        non-printable bytes -- see docs/provenance/notes.md re: older
        (pre-2020, e.g. 1990s GEOTEM) files sometimes leaving unused
        capacity slots un-zeroed rather than clean, unlike the 2020
        USGS samples.

    Notes
    -----
    `eq=False` keeps the default identity-based `__eq__`/`__hash__`
    instead of dataclass's usual field-by-field one, so instances stay
    hashable (`GDB.iter_line()` yields these and documents `dict(...)`
    keyed by the record itself as safe -- see its docstring -- which
    needs `__hash__` to actually work). Value equality between two
    separately-constructed-but-identical records is never used
    anywhere in this codebase; every real lookup returns the same
    cached instance from `GDB.channels`, so identity is all that's
    ever needed in practice.
    """

    index: int
    offset: int
    name: str
    dtype_code: int
    format_code: int
    raw: bytes
    array_width: int = 1
    array_basetype_code: int = 0
    name_is_clean: bool = True

    @property
    def is_string(self) -> bool:
        """bool: True if `dtype_code` encodes a string width (negative)."""
        return self.dtype_code < 0

    @property
    def string_width(self) -> int | None:
        """int or None: Fixed on-disk width in bytes, for a string channel."""
        return -self.dtype_code if self.is_string else None

    @property
    def type_name(self) -> str:
        """str: Human-readable type name (a `GS_*` name, or `"string[N]"`)."""
        if self.is_string:
            return f"string[{self.string_width}]"
        return GS_TYPE_NAMES.get(self.dtype_code, f"unknown({self.dtype_code})")

    @property
    def format_name(self) -> str:
        """str: Human-readable display-format name (a `DB_CHAN_FORMAT_*` name)."""
        return DB_CHAN_FORMAT_NAMES.get(
            self.format_code, f"unknown({self.format_code})"
        )

    @property
    def is_array(self) -> bool:
        """bool: True for a real VA/array channel (`array_width > 1`). **[CONFIRMED]**."""
        return self.array_width > 1

    @property
    def array_basetype_name(self) -> str:
        """str: Human-readable array base-type name (a `DB_ARRAY_BASETYPE_*` name)."""
        return DB_ARRAY_BASETYPE_NAMES.get(
            self.array_basetype_code, f"unknown({self.array_basetype_code})"
        )

    @property
    def looks_sane(self) -> bool:
        """
        Heuristic sanity check distinguishing a real channel record
        from leftover-garbage bytes.

        Returns
        -------
        bool
            True if this record looks like real channel data rather
            than leftover-garbage bytes that happen to decode a clean
            printable name (observed for real in DB_Mag_833.gdb -- see
            docs/provenance/notes.md). Real records seen so far always
            have dtype either a known GS_* code (0-13) or a small
            negative string width, a format code in the known
            DB_CHAN_FORMAT_* range (0-6), and an array width of at least
            1 (elements per fiducial), and at least one of the two
            constants every real record has (`+108` = 1.0, `+116` = 5).

        Notes
        -----
        The array-width test catches leftover records that pass the
        other two: 16 records in three real GSQ files (`DB_AGG_1213`,
        `DB_Mag_1213`, `DB_Mag_1212`) hold clean names -- fill-pattern
        names, projection-catalog names, second copies of real channel
        names -- with dtype 0 and array width 0 (or garbage), and own no
        data blob at all (docs/provenance/notes.md section 6.2d). Some
        genuine records also store 0; `_parse_channel_record` reads those
        as 1.

        Leftover text can pass all three: `DB_451` (GSQ) holds six such
        records, widths 18,208 to 30,066, with both constants wrong. Only
        both being wrong rejects a record, so a real channel that differs
        in one of them is still read (and raises an unseen-feature notice).
        """
        dtype_ok = self.dtype_code in GS_TYPE_NAMES or -256 <= self.dtype_code < 0
        format_ok = self.format_code in DB_CHAN_FORMAT_NAMES
        width_ok = self.array_width >= 1
        constants_ok = len(self.raw) < 118 or (
            struct.unpack_from("<d", self.raw, 108)[0] == 1.0
            or struct.unpack_from("<h", self.raw, 116)[0] == 5
        )
        return dtype_ok and format_ok and width_ok and constants_ok


def _read_name(raw: bytes, offset: int, max_len: int = 64):
    """
    Read a NUL-padded name field.

    Parameters
    ----------
    raw : bytes
        Buffer containing the name field.
    offset : int
        Offset into `raw` where the field starts.
    max_len : int, default 64
        Field width in bytes.

    Returns
    -------
    name : str
        The decoded name.
    is_clean : bool
        False when the field has no NUL terminator within `max_len`,
        or contains non-printable bytes before the terminator --
        observed **[CONFIRMED against a real 1992 file, DB_Mag_293.gdb
        from GSQ's Holroy River survey]** to happen for *unused*
        channel-table capacity slots in at least one older (pre-2020)
        real `.gdb` file: unlike the 2020 USGS samples (where unused
        capacity slots are cleanly zeroed), this older file leaves
        unused slots holding leftover/uninitialized bytes that happen
        to look like binary float data, not padding. Treat
        `is_clean=False` slots as "unused capacity, contents
        undefined" rather than as real channels.
    """
    field = raw[offset : offset + max_len]
    nul = field.find(b"\x00")
    if nul == -1:
        return field.decode("ascii", errors="replace"), False
    text = field[:nul]
    is_clean = all(32 <= b < 127 for b in text)
    return text.decode("ascii", errors="replace"), is_clean


def check_magic(data: bytes) -> bool:
    """
    Check whether `data` starts with the format's magic bytes.

    Parameters
    ----------
    data : bytes
        The file's leading bytes (at least 4).

    Returns
    -------
    bool
        True if `data` starts with the 4-byte `"!CBD"` magic.

    Notes
    -----
    **[CONFIRMED]** against 9/9 real files across two independent
    sources (2020 USGS Mojave survey, 1990s-2020s GSQ Queensland
    surveys from three different TEM systems/vendors).

    The full 16-byte `HEADER_SIGNATURE` is only **[LIKELY]** -- it
    matched exactly in 8/9 real files, but one real file
    (DB_Mag_Elaine_1003.gdb, from GSQ's Mount Gordon delivery) has
    `f0 f0 f0 f0` at bytes 4-7 instead of the usual `00 00 00 00`.
    That file is otherwise structurally normal
    (chans_max/users_max/page_size all decode sanely), so this looks
    like a real, if rare, variation in that sub-block rather than a
    different format entirely -- flagged **[UNKNOWN]** in
    docs/provenance/notes.md. Only the 4-byte magic is treated as a
    hard requirement here; the rest of the signature is reported
    separately (`magic_signature_matches_common_case`).
    """
    return data[:4] == MAGIC


def magic_signature_matches_common_case(data: bytes) -> bool:
    """
    Check whether `data`'s first 16 bytes match the common-case signature.

    Parameters
    ----------
    data : bytes
        The file's leading bytes (at least 16).

    Returns
    -------
    bool
        True if bytes 0-15 exactly match `HEADER_SIGNATURE`, the
        signature seen in most real files (see `check_magic`'s notes
        for the one real exception found).
    """
    return data[:16] == HEADER_SIGNATURE


def header_fields(data: bytes) -> dict:
    """
    Extract the header int32 fields whose approximate meaning is known.

    Parameters
    ----------
    data : bytes
        The file's header bytes.

    Returns
    -------
    dict
        Maps each of `"chans_max"` (word 24), `"blobs_max"` (28),
        `"lines_max"` (36), `"users_max"` (40), `"index_slots"` (44,
        the total number of blob-directory slots), `"data_slots"` (48,
        the number of those that address (line, channel) data blobs),
        `"page_size"` (100), and `"comp_level"` (120) to its decoded
        int32 value. See docs/spec.md section 2 for the full table
        with a confidence rating per word, and
        docs/provenance/notes.md section 6.1/6.1b for the derivations
        and the still-unknown offsets.

    Warns
    -----
    GDBParseWarning
        If `data` is truncated: any field that can't be read (not
        enough bytes at its offset) is set to `None` in the returned
        dict rather than raising. Callers that need a field should
        check for `None` before using it (every function in this
        module that consumes `header_fields()` output does).

    Notes
    -----
    `comp_level==1` (`DB_COMP_SPEED`) does NOT mean the payload is
    zlib -- confirmed it is NOT (docs/provenance/notes.md section
    6.5b), it's canonical LZRW1 (section 6.5c). `comp_level==2`
    (`DB_COMP_SIZE`) IS confirmed real zlib.
    """
    result = {}
    for name, offset in (
        ("chans_max", 24),
        ("blobs_max", 28),
        ("lines_max", 36),
        ("users_max", 40),
        ("index_slots", 44),
        ("data_slots", 48),
        ("page_size", 100),
        ("comp_level", 120),
    ):
        try:
            result[name] = struct.unpack_from("<i", data, offset)[0]
        except struct.error:
            _warn(
                f"header truncated: only {len(data)} byte(s) available, not enough "
                f"to read '{name}' at offset {offset} -- returning None for it"
            )
            result[name] = None
    # comp_level==1 (DB_COMP_SPEED) does NOT mean the payload is zlib --
    # confirmed it is NOT (docs/provenance/notes.md section 6.5b), it's canonical LZRW1
    # (section 6.5c). comp_level==2 (DB_COMP_SIZE) IS confirmed real zlib.
    return result


def _parse_channel_record(data: bytes, rec_start: int, index: int) -> ChannelRecord:
    raw = data[rec_start : rec_start + SYMBOL_RECORD_SIZE]
    name, is_clean = _read_name(raw, 8)
    dtype_code = struct.unpack_from("<h", raw, 84)[0]
    array_basetype_code = struct.unpack_from("<h", raw, 86)[0]
    format_code = struct.unpack_from("<h", raw, 92)[0]
    array_width = struct.unpack_from("<h", raw, 118)[0]
    # An older writer leaves the width 0 on scalar channels (`DB_Rad_129`).
    # Leftover records that read 0 there have neither constant set.
    if (
        array_width == 0
        and struct.unpack_from("<d", raw, 108)[0] == 1.0
        and struct.unpack_from("<h", raw, 116)[0] == 5
    ):
        array_width = 1
    return ChannelRecord(
        index=index,
        offset=rec_start,
        name=name,
        dtype_code=dtype_code,
        format_code=format_code,
        raw=raw,
        array_width=array_width,
        array_basetype_code=array_basetype_code,
        name_is_clean=is_clean,
    )


_SUPERUSER_CATEGORY = (0x20000).to_bytes(4, "little")


def find_channel_table(data: bytes, search_window=(0, None)) -> int:
    """
    Locate the start of the channel symbol table.

    Parameters
    ----------
    data : bytes
        Buffer to search (typically the start of the file).
    search_window : tuple of (int, int or None), default (0, None)
        `(lo, hi)` byte range within `data` to search; `hi=None`
        means the end of `data`.

    Returns
    -------
    int
        Byte offset of the channel table's first record.

    Raises
    ------
    ValueError
        If no `"SUPER"`/`"super"` occurrence in the search window
        implies a valid channel table.

    Notes
    -----
    Strategy **[CONFIRMED against 2 real 2020 USGS files, RE-CONFIRMED
    -- with one revision -- against 5 more real 1990s-2020s GSQ files,
    see docs/provenance/notes.md/docs/provenance/log.md "pressure
    test" round]**: search for the default super-user name (from
    `GXDB.create()`'s documented default `super="SUPER"`). The channel
    table is found to occupy exactly `chans_max` consecutive 128-byte
    records immediately before the user table, i.e.

    ::

        channel_table_start == offset_of(super_name) - 8 - chans_max*128

    This isn't a generic file-format constant we can hardcode a single
    offset for -- it depends on `chans_max`, which itself varies
    between files -- so we compute it.

    REVISION from the original derivation: the two 2020 USGS files
    both had the default super-user name stored as literal uppercase
    ASCII "SUPER". Five real 1990s-2020s GSQ files instead have it
    stored as lowercase "super" -- confirmed to be the *same*
    structural pattern (same 128-byte-per-record math, same position
    relative to the channel table) once the case is corrected, not a
    different layout. Search for both cases. (One of the GSQ files,
    DB_Mag_833.gdb, also demonstrated that the literal string can
    coincidentally appear elsewhere in a file, e.g. inside embedded
    metadata blobs, and that the *word* "super"/"SUPER" appearing is
    not on its own sufficient -- a naive first-match there pointed at
    a bogus offset. Confirmed correct instead via an independent
    generic 128-byte-periodicity scan that landed on the identical
    answer once cross-checked.)

    Every occurrence of "SUPER"/"super" is tried. One is a candidate if
    its implied table start decodes a *clean* (NUL-terminated,
    printable) channel name. The first candidate whose own record has
    the superuser category `0x20000` (at `+84`, as on every real user
    record seen) is used, else the first candidate.

    The category test matters: `DB_AGG_1164` (GSQ) holds a leftover
    `"SUPER"` record, category `0x10000` (a free slot), in unused
    line-table capacity 24 slots before the real one. Line names there
    decode as clean channel names, so taking the first candidate found
    no channels and shifted the line table by 24 slots.
    """
    lo, hi = search_window
    if hi is None:
        hi = len(data)
    chans_max = header_fields(data)["chans_max"]

    start = lo
    fallback = None
    while True:
        idx_upper = data.find(b"SUPER", start, hi)
        idx_lower = data.find(b"super", start, hi)
        candidates = [i for i in (idx_upper, idx_lower) if i != -1]
        super_idx = min(candidates) if candidates else -1
        if super_idx == -1:
            if fallback is not None:
                return fallback
            raise ValueError(
                "could not find a 'SUPER' user record that implies a valid "
                "channel table in the search window; try widening `search_window`"
            )
        super_rec_start = super_idx - 8
        table_start = super_rec_start - chans_max * SYMBOL_RECORD_SIZE
        if table_start >= 0:
            raw = data[table_start : table_start + SYMBOL_RECORD_SIZE]
            if len(raw) == SYMBOL_RECORD_SIZE:
                name, is_clean = _read_name(raw, 8)
                if is_clean and name:
                    category = data[super_rec_start + 84 : super_rec_start + 88]
                    if category == _SUPERUSER_CATEGORY:
                        return table_start
                    if fallback is None:
                        fallback = table_start
        start = super_idx + 1


def read_channels(path: str) -> list[ChannelRecord]:
    """
    Decode the channel symbol table.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.

    Returns
    -------
    list of ChannelRecord
        Every channel successfully decoded, in table order.

    Warns
    -----
    GDBParseWarning
        A file that isn't a real `.gdb` (bad magic), has a truncated
        header, has no locatable channel table, or has a channel
        table that's cut off partway through all result in this
        warning plus whatever channels *were* successfully decoded
        before the problem (an empty list in the first three cases,
        since nothing was decodable yet; a real, non-empty,
        shorter-than-`chans_max` list in the last case). Never raises
        for these -- see `GDBParseWarning`'s docstring.
    """
    with open(path, "rb") as f:
        # Reading the whole file is wasteful for a 700MB+ real survey
        # database, but the symbol table's exact byte extent isn't fully
        # pinned down yet (docs/provenance/notes.md 6.1), so for correctness this reads
        # generously. A production version should read a memory-mapped
        # view instead -- left as a TODO once the header's table-size
        # field (offset 104, currently [UNKNOWN]) is confirmed.
        header = f.read(4096)
        if not check_magic(header):
            _warn(
                f"{path}: does not start with the expected '!CBD' magic -- "
                f"not a recognized .gdb file, returning no channels"
            )
            return []
        fields = header_fields(header)
        if fields["chans_max"] is None:
            _warn(
                f"{path}: header too short to read chans_max -- returning no channels"
            )
            return []

        f.seek(0, 2)
        size = f.tell()
        f.seek(0)
        # Only need enough of the file to reach the channel + user tables.
        # Observed table offsets range from ~130KB to ~580KB across 9 real
        # files so far, but read generously (all of a file up to 200MB,
        # else the first 20MB) since the exact extent isn't pinned down.
        data = f.read(size if size <= 200_000_000 else 20_000_000)

    try:
        table_start = find_channel_table(data)
    except ValueError as e:
        _warn(
            f"{path}: could not locate the channel symbol table ({e}) -- "
            f"returning no channels"
        )
        return []
    chans_max = fields["chans_max"]

    channels = []
    for i in range(chans_max):
        rec_start = table_start + i * SYMBOL_RECORD_SIZE
        if rec_start + SYMBOL_RECORD_SIZE > len(data):
            _warn(
                f"{path}: channel table truncated at record {i} of {chans_max} "
                f"(need bytes up to {rec_start + SYMBOL_RECORD_SIZE}, only "
                f"{len(data)} were read/available) -- returning the "
                f"{len(channels)} channel(s) decoded so far"
            )
            break
        rec = _parse_channel_record(data, rec_start, i)
        if not rec.name:
            continue  # cleanly empty/unused slot (NUL name, zeroed record)
        if not rec.name_is_clean:
            # Unused capacity slot with leftover/uninitialized bytes rather
            # than a clean NUL name -- observed in at least one real 1990s
            # file (see _read_name docstring / docs/provenance/notes.md). Not a real channel.
            continue
        if not rec.looks_sane:
            # A NUL-terminated printable "name" can still show up by pure
            # coincidence inside leftover garbage bytes in an unused slot
            # (observed in DB_Mag_833.gdb: "L2161" and "1", both leftover
            # fragments of an embedded projection-name blob that happened
            # to land in unused channel-table capacity). Real channel
            # records always have a dtype matching a known GS_* code or a
            # small negative string width, and a format code in the known
            # DB_CHAN_FORMAT_* range -- garbage doesn't. See docs/provenance/notes.md.
            continue
        channels.append(rec)
    unseen.check_channels(path, channels)
    if fields["users_max"] is not None:
        # The user table directly follows the channel table (docs/spec.md section 2.1).
        unseen.check_users(
            path,
            data,
            table_start + chans_max * SYMBOL_RECORD_SIZE,
            fields["users_max"],
        )
    return channels


DB_CATEGORY_LINE_NAMES = {
    100: "NORMAL",  # DB_CATEGORY_LINE_NORMAL / DB_CATEGORY_LINE_FLIGHT (same value)
    200: "GROUP",  # DB_CATEGORY_LINE_GROUP
}

_LINE_TABLE_EMPTY_CATEGORY = 65536  # [CONFIRMED] sentinel seen on unused line-table
# capacity slots -- docs/spec.md section 3.2

_NAME_LIKE_RE = re.compile(rb"[\x20-\x7e]{1,63}\x00")


@dataclass(eq=False)
class LineRecord:
    """
    One 128-byte line-table record.

    Attributes
    ----------
    index : int
        0-based physical slot number -- this IS `line_slot_index` in
        the blob_index formula (`BlobHeader.line_channel`).
    offset : int
        Byte offset of this record within the file.
    name : str
        Line name.
    category_code : int or None
        Raw int32 category code (see `DB_CATEGORY_LINE_NAMES`).
    raw : bytes
        The record's raw, undecoded bytes.
    name_is_clean : bool, default True
        See `ChannelRecord.name_is_clean`.

    Notes
    -----
    **[LIKELY]/[UNKNOWN]** -- much less firmly established than
    `ChannelRecord`: only the name (relative +32) and category code
    (relative +108) fields are decoded. The table is located exactly
    (`exact_line_table_start`, **[CONFIRMED]** on the corpus) and only
    falls back to the `find_line_table` heuristic scan when that
    cannot be validated. See docs/spec.md section 3.2 and docs/provenance/notes.md
    section 6.3.

    `eq=False` keeps the default identity-based `__eq__`/`__hash__`
    instead of dataclass's usual field-by-field one -- needed both to
    stay hashable (see `ChannelRecord`'s docstring for why) and
    because `GDB._calibrate_line_indices` mutates `.index` in place on
    these after construction; a value-based `__eq__`/`__hash__` pair
    would be actively wrong for an object whose fields change
    post-construction.
    """

    index: int
    offset: int
    name: str
    category_code: int | None
    raw: bytes
    name_is_clean: bool = True

    @property
    def category_name(self) -> str:
        """str: Human-readable category name (a `DB_CATEGORY_LINE_*` name)."""
        if self.category_code is None:
            return "unknown"
        return DB_CATEGORY_LINE_NAMES.get(
            self.category_code, f"unknown({self.category_code})"
        )


def _parse_line_record(data: bytes, rec_start: int, index: int) -> LineRecord:
    raw = data[rec_start : rec_start + SYMBOL_RECORD_SIZE]
    name, is_clean = _read_name(raw, 32)
    try:
        category_code = struct.unpack_from("<i", raw, 108)[0]
    except struct.error:
        category_code = None
    return LineRecord(
        index=index,
        offset=rec_start,
        name=name,
        category_code=category_code,
        raw=raw,
        name_is_clean=is_clean,
    )


def find_line_table(
    data: bytes, search_window: tuple[int, int | None] = (128, None)
) -> int:
    """
    Locate the start of the line symbol table.

    Parameters
    ----------
    data : bytes
        Buffer to search.
    search_window : tuple of (int, int or None), default (128, None)
        `(lo, hi)` byte range within `data` to search; `hi=None`
        means the end of `data`. Callers should generally narrow `hi`
        to `blob_region_start(data)` when known, since every real
        file examined has its symbol tables (line, channel, user)
        entirely before the blob region, and narrowing avoids
        false-positive matches inside actual channel data.

    Returns
    -------
    int
        Byte offset of the line table's first record.

    Raises
    ------
    ValueError
        If no line-record-shaped data (clean name + a known category
        code) is found in the search window.

    Notes
    -----
    **Prefer `exact_line_table_start`** (via `read_lines`): the line
    table's start follows exactly from `lines_max` and the channel
    table's position (docs/spec.md section 2.1), which this heuristic
    predates. This scan is now only the fallback for a file where that
    arithmetic cannot be validated.

    Unlike `find_channel_table`, there's no known default-name anchor
    (the line table has nothing analogous to the channel table's
    "SUPER" user record immediately after it), so this is a
    heuristic **[LIKELY]** scan, not a structurally-proven technique:
    it looks for a run of 128-byte records
    whose relative +32 field looks like a clean, NUL-terminated,
    printable line name and whose relative +108 category field
    matches one of the two confirmed real values (100=NORMAL/FLIGHT,
    200=GROUP), then returns the earliest such record in the run with
    the most hits at a consistent 128-byte phase.

    **Known limitation, found by real-file testing (fixed by using
    `exact_line_table_start` instead, not here):** if a table's true first slot(s) don't carry a category
    code in {100, 200}, this returns a start that's one or more slots
    too late -- every subsequent `LineRecord.index` is then off by
    that same fixed amount, which breaks blob_index lookups by line
    name. Observed for real on a GSQ file (`rm001141`): physical slot
    0 is a genuine, named record (`"L0"`) with category `65636`
    (**[GUESS]**: `65536 + 100`, plausibly "a NORMAL line that was
    since cleared," not confirmed), which this function doesn't
    recognize, so it starts the table one slot late. A generic
    backward-scan fix was tried and rejected: "keep walking backward
    while the name field still looks clean" massively over-extends on
    at least one real file (walked 30+ slots into what turned out to
    be unrelated, legitimately-empty space before the real table).
    `GDB` (in `gdb.py`) instead cross-validates and corrects this
    against the actual blob chain, which is a strictly stronger
    signal than anything available from the symbol-table bytes alone
    -- prefer it over calling this function directly when correct
    line-indexed data access matters, not just names.
    """
    lo, hi = search_window
    if hi is None:
        hi = len(data)

    phase_hits = {}
    for m in _NAME_LIKE_RE.finditer(data, lo, hi):
        rec_start = m.start() - 32
        if rec_start < lo or rec_start + SYMBOL_RECORD_SIZE > hi:
            continue
        raw = data[rec_start : rec_start + SYMBOL_RECORD_SIZE]
        try:
            category_code = struct.unpack_from("<i", raw, 108)[0]
        except struct.error:
            continue
        if category_code not in DB_CATEGORY_LINE_NAMES:
            continue
        phase_hits.setdefault(rec_start % SYMBOL_RECORD_SIZE, []).append(rec_start)

    if not phase_hits:
        raise ValueError(
            "no line-record-shaped data (clean name + a known category "
            "code) found in the search window"
        )
    best_phase = max(phase_hits, key=lambda p: len(phase_hits[p]))
    return min(phase_hits[best_phase])


_LINE_TABLE_GAP = 24  # [CONFIRMED] bytes between the end of the line table and the
# channel table -- docs/spec.md section 2.1


def exact_line_table_start(data: bytes, lines_max: int | None) -> int | None:
    """
    Compute the line table's start from the header and the channel table.

    Parameters
    ----------
    data : bytes
        The file's bytes up to at least the end of the channel table
        (`read_lines` passes everything before the blob region).
    lines_max : int or None
        The line-table capacity (header word 36); `None` or non-positive
        means unknown.

    Returns
    -------
    int or None
        Byte offset of the line table's first record, or `None` if the
        arithmetic cannot be validated (unknown `lines_max`, no
        locatable channel table, a start before the header ends, or no
        line-shaped record anywhere in the computed table) -- the
        caller then falls back to `find_line_table`.

    Notes
    -----
    The line table is `lines_max` 128-byte slots followed by a 24-byte
    gap and then the channel table, so its start is
    `find_channel_table(data) - 24 - lines_max * 128`. **[CONFIRMED]**
    on all 23 real files examined (docs/spec.md section 2.1;
    docs/provenance/notes.md section 6.1b): the computed start is
    always a slot boundary that matches the heuristic's start, or is an
    earlier slot the heuristic missed. The at-least-one-line-record
    check only guards a file whose layout does not follow this
    arithmetic; it is not needed for any real file seen.
    """
    if not lines_max or lines_max <= 0:
        return None
    try:
        channel_start = find_channel_table(data)
    except ValueError:
        return None
    start = channel_start - _LINE_TABLE_GAP - lines_max * SYMBOL_RECORD_SIZE
    if start < 256:
        return None
    for i in range(lines_max):
        rec = _parse_line_record(data, start + i * SYMBOL_RECORD_SIZE, i)
        if (
            rec.name
            and rec.name_is_clean
            and rec.category_code in DB_CATEGORY_LINE_NAMES
        ):
            return start
    return None


def read_lines(path: str) -> list[LineRecord]:
    """
    Decode the line symbol table.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.

    Returns
    -------
    list of LineRecord
        Every line successfully decoded, in table order.

    Warns
    -----
    GDBParseWarning
        A bad magic, truncated header, or unlocatable line table all
        return `[]` with this warning rather than raising.

    Notes
    -----
    The table is located **exactly** whenever possible (see
    `exact_line_table_start`): it holds `lines_max` (header word 36)
    128-byte slots and ends 24 bytes before the channel table, so its
    start is `channel_table_start - 24 - lines_max * 128`
    (**[CONFIRMED]** on every real file in the corpus, docs/spec.md
    section 2.1). Every one of the `lines_max` slots is then examined,
    and `LineRecord.index` is the true slot number, so
    `LineRecord.index` is exact and blob_index lookups keyed on it
    are right.

    Only when that arithmetic cannot be validated (a header without
    `lines_max`, or no line-shaped record at the computed position) does
    this fall back to the older heuristic (see `find_line_table`):
    **[LIKELY]**, less firmly established, reading forward until 8
    consecutive records fail to look like either a populated line
    record or clean unused capacity. In that fallback
    **`LineRecord.index` can be off by a small, fixed amount** when the
    scan starts one or more slots late -- `.name` is still correct but
    `.index` is wrong. `GDB` (in `gdb.py`) corrects this against the
    actual blob chain only in that case.

    A populated slot whose category is neither `100` nor `200` (for
    example the `65636` slot 0 of one 1991 file) is not returned, as
    before -- but, unlike the fallback, it no longer shifts the
    indices of the lines after it.
    """
    return _read_lines(path)[0]


def _read_lines(path: str) -> tuple[list[LineRecord], bool]:
    """
    Decode the line symbol table, also reporting how it was located.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.

    Returns
    -------
    lines : list of LineRecord
        As `read_lines`.
    exact : bool
        True if the table was located by `exact_line_table_start`
        (indices are exact); False if the heuristic fallback was used
        (indices may need `GDB`'s blob-chain calibration).
    """
    with open(path, "rb") as f:
        header = f.read(4096)
        if not check_magic(header):
            _warn(
                f"{path}: does not start with the expected '!CBD' magic -- "
                f"not a recognized .gdb file, returning no lines"
            )
            return [], False
        blob_start = blob_region_start(header)
        f.seek(0, 2)
        size = f.tell()
        f.seek(0)
        read_size = (
            blob_start
            if (blob_start is not None and 0 < blob_start <= size)
            else min(size, 20_000_000)
        )
        data = f.read(read_size)

    lines_max = header_fields(header).get("lines_max")
    exact_start = exact_line_table_start(data, lines_max)
    if exact_start is not None:
        lines = []
        for i in range(lines_max):
            rec = _parse_line_record(data, exact_start + i * SYMBOL_RECORD_SIZE, i)
            if (
                rec.name
                and rec.name_is_clean
                and rec.category_code in DB_CATEGORY_LINE_NAMES
            ):
                lines.append(rec)
        unseen.check_lines(path, data, lines)
        return lines, True

    try:
        table_start = find_line_table(data, search_window=(128, len(data)))
    except ValueError as e:
        _warn(
            f"{path}: could not locate the line symbol table ({e}) -- "
            f"returning no lines"
        )
        return [], False

    lines = []
    consecutive_bad = 0
    i = 0
    while True:
        rec_start = table_start + i * SYMBOL_RECORD_SIZE
        if rec_start + SYMBOL_RECORD_SIZE > len(data):
            break
        rec = _parse_line_record(data, rec_start, i)
        i += 1
        if (
            rec.name
            and rec.name_is_clean
            and rec.category_code in DB_CATEGORY_LINE_NAMES
        ):
            lines.append(rec)
            consecutive_bad = 0
        elif not rec.name and rec.name_is_clean:
            # Empty/unused capacity slot (matches the channel table's own
            # zeroed-padding convention, or the 65536 empty-category
            # sentinel confirmed in docs/spec.md section 3.2) -- keep
            # scanning past it, it doesn't count as "bad".
            consecutive_bad = 0
        else:
            consecutive_bad += 1
            if consecutive_bad >= 8:
                break
    return lines, False


BLOB_MAGIC = b"\xcc\xcc\x00\xff"
BLOB_HEADER_SIZE = 48  # [CONFIRMED] -- see docs/provenance/notes.md section 6.6

# [CONFIRMED] (docs/provenance/notes.md section 6.6b): for COMPRESSED blobs specifically
# (DB_COMP_SPEED or DB_COMP_SIZE), the blob header is 56 bytes, not 48 --
# the extra 8 bytes hold a preview of the first chunk's decompressed
# length and total on-disk span (not fully decoded, see docs/provenance/notes.md section
# 6.5e). The already-known 16-byte page-primitive chunk magic
# (lzrw1.CHUNK_MAGIC) sits immediately after these 56 bytes, verified
# directly against real ground truth on AG106386 (DB_COMP_SIZE): the
# zlib payload for blob_index=0 (GA_project_number) is found at exactly
# blob.offset + COMPRESSED_BLOB_HEADER_SIZE + 16 and decompresses to the
# known real constant value 5027.
COMPRESSED_BLOB_HEADER_SIZE = 56

# Blob class at header +20 -- [CONFIRMED], docs/spec.md section 6.3: 200
# for a plain data blob (DB_COMP_NONE, and the "bare" blobs of a
# compressing file), 202 for a compressed one, 100 for an administrative
# blob.
_BLOB_CLASS_PLAIN = 200
_BLOB_CLASS_COMPRESSED = 202

# Where a data blob's header keeps its channel's fiducial start and
# increment (two float64s), by blob class -- docs/spec.md sections 6.3 and
# 7.4. Both header layouts end in the same four fields (fiducial start,
# fiducial increment, row count, GS type code); the compressed header's
# two extra int32 size fields at +24/+28 put them 8 bytes later.
_FIDUCIAL_OFFSET = {_BLOB_CLASS_PLAIN: 24, _BLOB_CLASS_COMPRESSED: 32}
_UNSET_FIDUCIAL_PAIR = struct.pack("<dd", -1.0e32, -1.0e32)


@dataclass
class BlobHeader:
    """
    The per-channel-per-line data block header.

    Attributes
    ----------
    offset : int
        Absolute file offset of this header's first byte.
    n_pages : int
        **[CONFIRMED]** -- this blob's total on-disk size, in pages
        (`page_size` from `header_fields()`).
    n_pages_dup : int
        **[LIKELY]** -- always seen equal to `n_pages`.
    blob_index : int
        **[CONFIRMED]** -- see `line_channel`.
    timestamp : int
        **[LIKELY]**, modern files only -- see Notes.
    reserved_200 : int
        The blob class at `+20`: 200 plain data, 202 compressed data,
        100 administrative -- **[CONFIRMED]**, docs/spec.md section 6.3
        (the field keeps its older name).
    row_count : int
        **[CONFIRMED]**, modern plain blobs only (verified against real
        ground-truth-matching decoded values). In a compressed blob
        `+40` is part of the fiducial increment and the row count sits
        at `+48` (docs/provenance/notes.md section 6.6e).
    gs_type_code : int
        **[CONFIRMED]**, modern files only (matches owning channel's
        own symbol-table dtype exactly).
    fid_start : float or None
        The fiducial of this channel's first row on this line: the
        float64 at `+24` in a plain blob, `+32` in a compressed one.
        **[CONFIRMED]** for compressed blobs, **[LIKELY]** for plain
        ones (docs/spec.md sections 6.3 and 7.4). `None` where the pair
        doesn't decode: an administrative blob, an older file whose
        header tail isn't this layout, or a non-finite value.
    fid_increment : float or None
        The fiducial step from one row to the next: the float64 right
        after `fid_start`. Same ratings; `None` with `fid_start`, or
        when it isn't a positive, finite number.
    fid_unset : bool
        True when both fields hold the `-1e32` dummy, seen in empty plain
        blobs and in some non-empty compressed ones.

    Notes
    -----
    **[CONFIRMED]** for fields up to and including `blob_index`
    (verified byte-exact on 5 real DB_COMP_NONE files via a
    whole-file, zero-error chain walk that lands exactly on each
    file's true size -- see docs/provenance/notes.md section 6.6).
    Fields from `timestamp` onward are only **[LIKELY]**/**[UNKNOWN]**
    and are known NOT to decode sensibly at these byte offsets in at
    least one real older (1991 GSQ) file -- kept here for the modern
    (2020 USGS) case where they were verified, not assumed general.
    `fid_start`/`fid_increment` are gated so that such a file gives
    `None` rather than a wrong number (`_parse_fiducial`).

    The fiducials describe the rows as the file records them. They are
    not used to move any channel's values: a real file has a channel
    with no creation record (unlike the file's other channels) whose
    values match another channel's row for row while its fiducial
    start differs (docs/provenance/notes.md section 6.6g).
    """

    offset: int
    n_pages: int
    n_pages_dup: int
    blob_index: int
    timestamp: int
    reserved_200: int
    row_count: int
    gs_type_code: int
    fid_start: float | None = None
    fid_increment: float | None = None
    fid_unset: bool = False

    def line_channel(self, chans_max: int):
        """
        Decompose `blob_index` into `(line_slot_index, channel_slot_index)`.

        Parameters
        ----------
        chans_max : int
            The file's channel-table capacity (from `header_fields()`).

        Returns
        -------
        tuple of (int, int)
            `(line_slot_index, channel_slot_index)`, both 0-based
            physical slot numbers in their respective symbol tables
            (same indexing as `ChannelRecord.index` and the line table
            walked ad hoc in docs/provenance/notes.md section 6.3),
            via the formula **[CONFIRMED]** in
            docs/provenance/notes.md section 6.6:

            ::

                blob_index == line_slot_index * chans_max + channel_slot_index
        """
        return divmod(self.blob_index, chans_max)

    @property
    def data_offset(self) -> int:
        """int: Absolute file offset where this blob's value data begins."""
        return self.offset + BLOB_HEADER_SIZE


def _parse_blob_header(raw: bytes, offset: int) -> BlobHeader | None:
    if len(raw) < BLOB_HEADER_SIZE or raw[:4] != BLOB_MAGIC:
        return None
    n_pages = struct.unpack_from("<i", raw, 4)[0]
    n_pages_dup = struct.unpack_from("<i", raw, 8)[0]
    blob_index = struct.unpack_from("<i", raw, 12)[0]
    timestamp = struct.unpack_from("<i", raw, 16)[0]
    reserved_200 = struct.unpack_from("<i", raw, 20)[0]
    row_count = struct.unpack_from("<i", raw, 40)[0]
    gs_type_code = struct.unpack_from("<i", raw, 44)[0]
    fid_start, fid_increment = _parse_fiducial(raw, reserved_200)
    return BlobHeader(
        offset=offset,
        n_pages=n_pages,
        n_pages_dup=n_pages_dup,
        blob_index=blob_index,
        timestamp=timestamp,
        reserved_200=reserved_200,
        row_count=row_count,
        gs_type_code=gs_type_code,
        fid_start=fid_start,
        fid_increment=fid_increment,
        fid_unset=(
            reserved_200 in _FIDUCIAL_OFFSET
            and raw[_FIDUCIAL_OFFSET[reserved_200] :][:16] == _UNSET_FIDUCIAL_PAIR
        ),
    )


def _parse_fiducial(raw: bytes, blob_class: int) -> tuple[float | None, float | None]:
    """
    A data blob's fiducial `(start, increment)` from its header, or `(None, None)`.

    The pair is read only where the header is known to have this layout
    (docs/spec.md sections 6.3 and 7.4): a plain blob (class 200) whose
    `+44` holds a valid `GS_*` type code -- the older files where that
    field decodes as nonsense fail this -- or a compressed blob (class
    202), whose type code sits at `+52`, past the 48 bytes parsed here.
    An increment that isn't positive and finite, or a start that isn't
    finite, also gives `(None, None)`.
    """
    offset = _FIDUCIAL_OFFSET.get(blob_class)
    if offset is None:
        return None, None
    if blob_class == _BLOB_CLASS_PLAIN:
        type_code = struct.unpack_from("<i", raw, 44)[0]
        if not (type_code in GS_TYPE_NAMES or -256 <= type_code < 0):
            return None, None
    start, increment = struct.unpack_from("<dd", raw, offset)
    if not (np.isfinite(start) and np.isfinite(increment) and increment > 0):
        return None, None
    return float(start), float(increment)


def blob_region_start(data: bytes) -> int | None:
    """
    Find the absolute byte offset of the first real blob header.

    Parameters
    ----------
    data : bytes
        The file's header bytes (at least 112 bytes).

    Returns
    -------
    int or None
        The offset, or `None` (with a `GDBParseWarning`) if `data` is
        too short to even read the two fields this needs (offset 108
        + 4 bytes) -- a severely truncated header.

    Notes
    -----
    **[CONFIRMED]** on 20+ real files (every compression mode,
    chans_max 20-500, ~1991-2020, all 3 agencies) -- see
    docs/provenance/notes.md section 6.6/6.6b. Header offset 108
    (int32) is a PAGE NUMBER; multiplying by `page_size` (header
    offset 100) lands exactly on the `CC CC 00 FF` magic every time.
    (Header offset 104, an earlier "live lead" for this same purpose
    in this project's own notes, is a close-but-wrong red herring --
    it sits near, but not exactly on, the end of the symbol tables,
    and isn't even page-aligned.)
    """
    try:
        page_size = struct.unpack_from("<i", data, 100)[0]
        start_page = struct.unpack_from("<i", data, 108)[0]
    except struct.error:
        _warn(
            f"header truncated: only {len(data)} byte(s) available, not enough "
            f"to locate the blob region (need offset 108 + 4 bytes)"
        )
        return None
    return start_page * page_size


def _next_blob_page(f: BinaryIO, start: int, page_size: int, size: int) -> int | None:
    """Offset of the first page boundary at or after `start` whose first
    bytes are the blob magic, or `None` if there is none before `size`
    minus one header. Reads in large chunks rather than seeking per page."""
    chunk_pages = max(1, (1 << 20) // page_size)
    pos = start
    while pos + BLOB_HEADER_SIZE <= size:
        f.seek(pos)
        buf = f.read(chunk_pages * page_size)
        if not buf:
            return None
        for i in range(0, len(buf), page_size):
            if buf[i : i + 4] == BLOB_MAGIC and pos + i + BLOB_HEADER_SIZE <= size:
                return pos + i
        pos += len(buf)
    return None


def iter_blobs(path: str, max_blobs: int | None = None):
    """
    Walk the self-describing blob chain.

    Walks from the start of the blob region to end of file (or
    `max_blobs`, or a framing anomaly it cannot step past). A page that
    does not start a blob is skipped: the walk resumes at the next page
    that does.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.
    max_blobs : int, optional
        Stop after yielding this many blobs, if given.

    Yields
    ------
    BlobHeader
        Each blob header, in on-disk order.

    Warns
    -----
    GDBParseWarning
        Reaching the file's true end cleanly is silent (the expected,
        common case). Pages skipped because they do not start a blob get
        one summary warning (count and offsets). A magic mismatch with no
        later blob page, a non-positive `n_pages`,
        a file that ends mid-header, or landing short of true EOF by
        less than one full header (i.e. real leftover bytes, not
        enough to be read at all) are all real anomalies and each gets
        its own specific warning identifying the offset and how many
        blobs were walked first -- so a caller can tell "the chain
        looked completely normal and just ended" from "something
        didn't fit the confirmed structure" without having to guess
        from the return value alone. Never raises for a bad/truncated
        file; only for a real precondition problem (can't even open
        `path`, propagated normally from `open`).

    Notes
    -----
    **[CONFIRMED]** end-to-end (zero framing errors, landing exactly
    on the true file size) on 20 real files spanning all 3 agencies
    this project has files from and all three `DB_COMP_*` compression
    modes, 2MB to 1.93GB -- see docs/provenance/notes.md section
    6.6b/6.6d/6.9. One later real file (OpenEI BRIDGE
    `GP_Master_Gravity_11082023.gdb`, 2023) has pages between blobs
    that are not blobs: one page of leftover data at the region start
    and a run of 96 all-zero pages. Its blobs are still contiguous
    around those gaps, and the resynchronizing walk lands exactly on
    the file's end.

    As a generator, this already "returns partial results" in the most
    natural way possible: whatever's been yielded before a problem is
    hit stays with the caller (a `for blob in iter_blobs(path): ...`
    loop simply ends, keeping everything already processed) -- nothing
    is lost by stopping early.
    """
    with open(path, "rb") as f:
        header = f.read(128)
        if not check_magic(header):
            _warn(
                f"{path}: does not start with the expected '!CBD' magic -- "
                f"no blobs to walk"
            )
            return
        off = blob_region_start(header)
        if off is None:
            _warn(
                f"{path}: could not determine the blob region start -- no blobs to walk"
            )
            return
        page_size = struct.unpack_from("<i", header, 100)[0]
        f.seek(0, 2)
        size = f.tell()
        if off > size:
            _warn(
                f"{path}: computed blob region start ({off}) is past the end "
                f"of the file ({size} byte(s)) -- file is likely severely "
                f"truncated; no blobs to walk"
            )
            return
        f.seek(off)
        n = 0
        skipped_runs = []  # [(first offset, page count)] of pages that are not blobs
        while off + BLOB_HEADER_SIZE <= size:
            if max_blobs is not None and n >= max_blobs:
                return
            raw = f.read(BLOB_HEADER_SIZE)
            blob = _parse_blob_header(raw, off)
            if blob is None:
                if len(raw) < BLOB_HEADER_SIZE:
                    _warn(
                        f"{path}: blob chain ends mid-header at offset {off} "
                        f"(only {len(raw)} of {BLOB_HEADER_SIZE} expected "
                        f"byte(s) available) after {n} blob(s) successfully "
                        f"walked -- file is likely truncated; returning the "
                        f"{n} blob(s) already yielded"
                    )
                    return
                # A page that is not a blob header. Real files can hold
                # such pages between blobs -- leftover data or never-written
                # zero pages (docs/spec.md section 6.2) -- so resynchronize on
                # the next page that starts with the blob magic.
                resume = _next_blob_page(f, off + page_size, page_size, size)
                if resume is None:
                    _warn(
                        f"{path}: blob magic mismatch at offset {off} "
                        f"(got {raw[:4].hex()}, expected {BLOB_MAGIC.hex()}) "
                        f"after {n} blob(s) successfully walked, and no later "
                        f"page starts a blob -- stopping the chain walk here "
                        f"and returning the {n} blob(s) already yielded"
                    )
                    return
                skipped_runs.append((off, (resume - off) // page_size))
                off = resume
                f.seek(off)
                continue
            if blob.n_pages <= 0:
                _warn(
                    f"{path}: blob at offset {off} (blob_index={blob.blob_index}) "
                    f"has a non-positive n_pages ({blob.n_pages}) after {n} "
                    f"blob(s) successfully walked -- cannot safely continue "
                    f"(don't know how far to skip to find the next header); "
                    f"returning the {n} blob(s) already yielded"
                )
                return
            # NOTE: n_pages_dup (relative +8) is NOT always equal to n_pages
            # (relative +4) -- confirmed on real Ontario GDS1251 files
            # (MLGRAV.gdb/MLMAG.gdb), where a small number of "reserved/
            # administrative" blobs (same class flagged [UNKNOWN] elsewhere
            # in this section -- out-of-range line index, gs_type_code
            # reading the same 4670802 constant) have n_pages_dup != n_pages.
            # Directly verified: n_pages (not n_pages_dup) is the field that
            # correctly lands on the next real blob header every time -- an
            # earlier version of this function required the two to match and
            # broke immediately on these files as a result. Trust n_pages
            # alone; n_pages_dup is kept on BlobHeader for whoever wants to
            # investigate what it actually means.
            yield blob
            skip = blob.n_pages * page_size - BLOB_HEADER_SIZE
            f.seek(skip, 1)
            off += blob.n_pages * page_size
            n += 1
        if skipped_runs:
            pages = sum(count for _start, count in skipped_runs)
            runs = ", ".join(
                f"{count} at offset {start}" for start, count in skipped_runs[:5]
            )
            more = (
                f" and {len(skipped_runs) - 5} more run(s)"
                if len(skipped_runs) > 5
                else ""
            )
            _warn(
                f"{path}: skipped {pages} page(s) of the blob region that do not "
                f"start a blob ({runs}{more}) and resumed the chain walk after "
                f"each -- leftover or never-written pages between blobs"
            )
        if n > 0 and off > size:
            # The last blob successfully parsed claimed a page count that
            # implies more data than the file actually contains -- off
            # jumped past true EOF. A real, distinct anomaly: the file is
            # cut off in the middle of what should have been that blob's
            # data (or its padding).
            _warn(
                f"{path}: after {n} blob(s), the last one (offset "
                f"{off - blob.n_pages * page_size}, blob_index={blob.blob_index}, "
                f"n_pages={blob.n_pages}) claims data extending "
                f"{off - size} byte(s) past the true end of file ({size} "
                f"byte(s) total) -- file is truncated mid-blob; returning "
                f"the {n} blob header(s) already yielded (note: that last "
                f"blob's own data may itself be incomplete -- see "
                f"read_blob_values()'s truncation handling)"
            )
        elif n > 0 and off != size:
            # Loop condition failed (off + 48 > size) but we're not exactly
            # at the true end either -- real leftover bytes, less than one
            # full header's worth. Every real file checked in this project
            # (docs/provenance/notes.md section 6.6b/6.9) ends with an EXACT match, so any
            # slack here is new/unusual and worth flagging, not silently
            # accepted.
            _warn(
                f"{path}: blob chain walk stopped {size - off} byte(s) short "
                f"of the true end of file (at offset {off} of {size}) after "
                f"{n} blob(s) -- less than one full header remains there, "
                f"which doesn't match any real file checked in this project "
                f"so far (they all end with an exact match); file may be "
                f"truncated"
            )


def find_blob(
    path: str, line_slot: int, channel_slot: int, chans_max: int | None = None
) -> BlobHeader | None:
    """
    Locate the blob for a specific (line, channel) pair.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.
    line_slot : int
        0-based physical line-table slot index.
    channel_slot : int
        0-based physical channel-table slot index.
    chans_max : int, optional
        The file's channel-table capacity. If not given, it's read
        from the file's own header.

    Returns
    -------
    BlobHeader or None
        The matching blob header, or `None` if the chain ends (or
        breaks -- see `iter_blobs`'s warnings for why) before the
        target is found, or if `chans_max` can't be determined at all
        (bad magic / truncated header) -- never raises for these,
        consistent with the rest of this module.

    Notes
    -----
    Walks the chain (see `iter_blobs`) and computes the target
    `blob_index` via the formula **[CONFIRMED]** in
    docs/provenance/notes.md section 6.6.

    This does a linear walk from the start of the blob region every
    call -- fine for occasional lookups or for building a full
    line/channel -> offset index once (walk the whole chain yourself
    with `iter_blobs()` and record every `blob.offset` keyed by
    `blob.line_channel(chans_max)` if you need many lookups).
    """
    if chans_max is None:
        with open(path, "rb") as f:
            header = f.read(128)
        if not check_magic(header):
            _warn(
                f"{path}: does not start with the expected '!CBD' magic -- "
                f"cannot determine chans_max, blob not found"
            )
            return None
        try:
            chans_max = struct.unpack_from("<i", header, 24)[0]
        except struct.error:
            _warn(f"{path}: header too short to read chans_max -- blob not found")
            return None
    target = line_slot * chans_max + channel_slot
    for blob in iter_blobs(path):
        if blob.blob_index == target:
            return blob
    return None


DIRECTORY_OFFSET = (
    280  # [CONFIRMED] first blob-directory slot -- docs/spec.md section 2.2
)
_DIRECTORY_SLOT_DTYPE = np.dtype(
    [("word", "<u4"), ("n_pages", "<u2")]
)  # 6 bytes, unaligned
# A live entry's 32-bit word has the 0x80000000 bit set; the 0x40000000
# bit flips each time the blob is rewritten (docs/spec.md section 2.2), so
# the top nibble is 0x8 or 0xC. The remaining 30 bits are the start page.
_DIRECTORY_LIVE_BIT = 0x80000000
_DIRECTORY_PAGE_MASK = 0x3FFFFFFF

DIRECTORY_LIVE = "live"
DIRECTORY_ABSENT = "absent"
DIRECTORY_INVALID = "invalid"
DIRECTORY_OUTSIDE = "outside"


@dataclass(eq=False)
class BlobDirectory:
    """
    The persisted blob directory: which blob is the live one for each slot.

    Attributes
    ----------
    data_slots : int
        Number of directory slots that address (line, channel) data
        blobs (header word 48, `lines_max * chans_max`); slot `i` is
        the blob whose `blob_index` is `i`.
    entries : dict of {int : (int, int)}
        Every **non-zero** data slot as `(32-bit word, n_pages)`, keyed
        by slot. A zero slot is simply absent from this dict.

    Notes
    -----
    **[CONFIRMED]** layout, **[LIKELY]** interpretation
    (docs/spec.md section 2.2; docs/provenance/notes.md section 6.1c).
    The directory is an array of 6-byte slots starting at file offset
    280. A live entry is `(0x80000000 | start page, n_pages)` where
    the start page is relative to the first blob (`(offset - blob
    region start) / page_size`), optionally with the `0x40000000` bit,
    which flips each time the blob is rewritten. (Every data entry in
    the first 22 corpus files read `0x8`; the first data entry with
    `0xC`, in USGS OFR 2011-1270 `Kalay_nk.gdb`, is the live copy -- the
    other copy is on the free list.) Across the real corpus it addressed
    100% of the real (line, channel) blobs of 20 of 22 files, and for
    every duplicated pair with an independent oracle (13 of 13) it
    pointed at the correct copy. A slot that is all-zero belongs to a
    blob the file does not list as live.
    """

    data_slots: int
    entries: dict

    def resolve(
        self, blob_index: int, blobs_by_offset: dict, first_offset: int, page_size: int
    ):
        """
        Look up the live blob for `blob_index`.

        Parameters
        ----------
        blob_index : int
            The slot, `line_slot * chans_max + channel_slot`.
        blobs_by_offset : dict of {int : BlobHeader}
            Every blob of the chain walk, keyed by absolute `offset`.
        first_offset : int
            Absolute offset of the first blob (`blob_region_start`).
        page_size : int
            The file's page size.

        Returns
        -------
        status : str
            `"live"`: the entry's start page lands on a walked blob
            header whose `blob_index` equals `blob_index` and whose
            `n_pages` equals the entry's page count (the strict
            check). `"absent"`: the slot is all-zero. `"invalid"`: the
            slot is non-zero but fails the strict check. `"outside"`:
            `blob_index` is not a data slot at all (an administrative
            slot), so the directory says nothing about it.
        blob : BlobHeader or None
            The live blob for `"live"`, otherwise `None`.
        """
        if not 0 <= blob_index < self.data_slots:
            return DIRECTORY_OUTSIDE, None
        entry = self.entries.get(blob_index)
        if entry is None:
            return DIRECTORY_ABSENT, None
        word, n_pages = entry
        if not word & _DIRECTORY_LIVE_BIT:
            return DIRECTORY_INVALID, None
        blob = blobs_by_offset.get(
            first_offset + (word & _DIRECTORY_PAGE_MASK) * page_size
        )
        if blob is None or blob.blob_index != blob_index or blob.n_pages != n_pages:
            return DIRECTORY_INVALID, None
        return DIRECTORY_LIVE, blob


def read_blob_directory(path: str) -> BlobDirectory | None:
    """
    Read the persisted blob directory.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.

    Returns
    -------
    BlobDirectory or None
        The directory, or `None` when the file has none to trust: a bad
        magic or truncated header, header words that are inconsistent
        with the layout (`data_slots != lines_max * chans_max`, or the
        data slots would run past the blob region), or a directory
        whose every data slot is zero. Absence is not an anomaly, so
        nothing is warned.

    Notes
    -----
    See `BlobDirectory`. Only the data slots (`0 <= slot <
    data_slots`) are read; the registry blob-symbol slots and the
    cache slots after them are not used by the reader.
    """
    with open(path, "rb") as f:
        header = f.read(4096)
        if not check_magic(header):
            return None
        fields = header_fields(header)
        chans_max, lines_max, data_slots, page_size = (
            fields["chans_max"],
            fields["lines_max"],
            fields["data_slots"],
            fields["page_size"],
        )
        if None in (chans_max, lines_max, data_slots, page_size):
            return None
        blob_start = blob_region_start(header)
        if (
            blob_start is None
            or data_slots <= 0
            or data_slots != lines_max * chans_max
            or DIRECTORY_OFFSET + data_slots * _DIRECTORY_SLOT_DTYPE.itemsize
            > blob_start
        ):
            return None
        f.seek(DIRECTORY_OFFSET)
        raw = f.read(data_slots * _DIRECTORY_SLOT_DTYPE.itemsize)
    if len(raw) != data_slots * _DIRECTORY_SLOT_DTYPE.itemsize:
        return None
    slots = np.frombuffer(raw, dtype=_DIRECTORY_SLOT_DTYPE)
    nonzero = np.nonzero((slots["word"] != 0) | (slots["n_pages"] != 0))[0]
    if len(nonzero) == 0:
        return None
    entries = {
        int(i): (int(slots["word"][i]), int(slots["n_pages"][i])) for i in nonzero
    }
    return BlobDirectory(data_slots=data_slots, entries=entries)


# Blob-symbol record fields, measured from the record's first byte (its
# name) -- docs/spec.md section 2.1, docs/provenance/notes.md section 6.2d.
_BLOB_SYMBOL_CATEGORY_OFFSET = 76
_DB_CATEGORY_BLOB_NORMAL = 0  # vendor constant; the live-symbol category


def read_blob_symbols(path: str) -> dict[int, str] | None:
    """
    Read the names of the file's live administrative objects.

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.

    Returns
    -------
    dict of {int : str} or None
        `{symbol_slot: name}` for every live blob symbol. The object
        named by slot `k` is the administrative blob whose `blob_index`
        is `data_slots + k` (`header_fields()["data_slots"]`). `None`
        when the file has no table to trust: a bad magic or truncated
        header, or header words that would put the table outside the
        region before the first blob. Absence is not an anomaly, so
        nothing is warned.

    Notes
    -----
    **[CONFIRMED]** layout (docs/spec.md section 2.1,
    docs/provenance/notes.md section 6.2d): `blobs_max` 128-byte records
    starting right after the blob directory, at `280 + 6 * index_slots`,
    each beginning with its NUL-terminated name. A record is live when
    its category (record `+76`) is `DB_CATEGORY_BLOB_NORMAL` (0), which
    held on exactly the 1,267 corpus records that own an administrative
    blob. A freed slot has bit `0x10000` set and may still hold its old
    name, so the category, not the name, decides.

    Names seen on real files: four fixed objects (`"__dbreg"`,
    `"Display List"`, `"Line Selection"`, `"Database Extension
    Objects"`), `"?|IPJ_<X>:<Y>"` projection objects, and `"__<n>"` REG
    objects where `n` is a global symbol handle (`blobs_max + lines_max
    + channel_slot` for a channel).
    """
    with open(path, "rb") as f:
        header = f.read(4096)
        if not check_magic(header):
            return None
        fields = header_fields(header)
        blobs_max, index_slots = fields["blobs_max"], fields["index_slots"]
        if (
            blobs_max is None
            or index_slots is None
            or blobs_max <= 0
            or index_slots <= 0
        ):
            return None
        blob_start = blob_region_start(header)
        start = DIRECTORY_OFFSET + index_slots * _DIRECTORY_SLOT_DTYPE.itemsize
        size = blobs_max * SYMBOL_RECORD_SIZE
        if blob_start is None or start + size > blob_start:
            return None
        f.seek(start)
        raw = f.read(size)
    if len(raw) != size:
        return None
    symbols = {}
    for slot in range(blobs_max):
        rec = raw[slot * SYMBOL_RECORD_SIZE : (slot + 1) * SYMBOL_RECORD_SIZE]
        if (
            struct.unpack_from("<i", rec, _BLOB_SYMBOL_CATEGORY_OFFSET)[0]
            != _DB_CATEGORY_BLOB_NORMAL
        ):
            continue
        name, is_clean = _read_name(rec, 0)
        if name and is_clean:
            symbols[slot] = name
    return symbols


def _element_width(channel: ChannelRecord) -> int | None:
    """
    Byte width of one element of `channel`'s data.

    Parameters
    ----------
    channel : ChannelRecord
        The channel to check.

    Returns
    -------
    int or None
        The element width, or `None` if `channel` is a type this
        reader doesn't know how to decode -- e.g. one of the
        multi-dimensional `GS_FLOAT3D`/`GS_DOUBLE3D`/`GS_FLOAT2D`/
        `GS_DOUBLE2D` types, none of which have been seen in any real
        sample yet (docs/provenance/notes.md section 4). Callers
        should check for `None` and warn/return gracefully rather
        than assume a format exists.
    """
    if channel.is_string:
        return channel.string_width
    fmt = GS_TYPE_STRUCT.get(channel.dtype_code)
    return struct.calcsize(fmt) if fmt is not None else None


def _decode_numeric_or_string(
    raw: bytes, channel: ChannelRecord, row_count: int | None = None
):
    """
    Interpret a raw byte buffer as `channel`'s known type.

    Shared by the uncompressed and compressed decode paths.

    Parameters
    ----------
    raw : bytes or bytearray
        The decoded/decompressed source buffer.
    channel : ChannelRecord
        The owning channel, for its dtype/width/array-ness.
    row_count : int, optional
        Number of rows to decode. If not given, as many complete
        elements as fit in `raw` are decoded.

    Returns
    -------
    numpy.ndarray
        1-D `(n_rows,)` for an ordinary scalar channel, or 2-D
        `(n_rows, channel.array_width)` for a VA/array channel
        (docs/spec.md section 5 -- e.g. a 512-wide airborne gamma-ray
        spectrum recorded per station; `array_width` is fixed per
        channel, never seen to vary row-to-row, so this reshape is
        always a clean rectangle). Numeric channels get the dtype
        matching their `GS_*` type (`GS_TYPE_NUMPY_DTYPE`); string
        channels (including the unconfirmed-but-handled case of a
        *string* array channel) get a fixed-width Unicode dtype,
        `<U{max_len}>` (`max_len` = the longest *decoded* record
        actually present, not `width`, the on-disk field size -- see
        Notes). Both string and numeric results are writable (see
        Notes for how).

    Warns
    -----
    GDBParseWarning
        An unrecognized element type returns an empty array; a `raw`
        buffer shorter than needed for the requested `row_count` (the
        file was truncated mid-blob, a real scenario for a cut-off
        download) decodes as many *complete* elements as actually fit
        and warns about the shortfall, rather than raising a
        `struct.error` and discarding everything; for an array
        channel, a flat element count that isn't a whole multiple of
        `array_width` similarly warns and drops the trailing
        incomplete row rather than raising. Never raises for these.

    Notes
    -----
    Both string and numeric results are writable -- this project is
    fundamentally a file *reader* with no inherent need to mutate
    decoded values itself, but a caller who wants to is never blocked
    by an artificial read-only restriction, and the goal throughout is
    getting there with *no extra copy* wherever that's actually
    achievable rather than uniformly copying (always writable, always
    pays for it) or uniformly viewing (always free, never writable).
    Concretely: string decoding and the plain-read/LZRW1-decompression
    numeric paths all build their result directly in a Python-owned
    `bytearray` (native) or `bytearray` (pure-Python) with no separate
    buffer that then needs copying, so `np.frombuffer(...)` on top of
    them is writable for free. `zlib`-compressed numeric data
    (`DB_COMP_SIZE`) is the one case that can't avoid a copy entirely:
    the native path (`pygdb._native.zlib_decompress`, `flate2` on the
    `zlib-rs` backend) decompresses into a growable Rust buffer and
    copies it into the final `bytearray` once; the pure-Python fallback
    (stdlib `zlib.decompressobj()`, which can only ever hand back
    immutable `bytes`) pays that same copy plus one more to make the
    result writable. See `read_blob_values`'s `DB_COMP_SIZE` branch and
    `rust/src/lib.rs`'s `zlib_decompress` docstring for the full
    reasoning, including a real finding from testing against this
    project's sample corpus: `blob.row_count` (trustworthy for the
    plain-read path) turns out to be unpopulated for compressed blobs,
    which is why this path can't use the same zero-copy,
    known-size-upfront technique the other two do.

    `<U{max_len}>` rather than `dtype=object` holding individual Python
    `str`: building N separate `str` objects and then a *second*
    container (`np.array(values, dtype=object)`) to hold them measured
    at ~22% of this operation's total time on real data, just for that
    double conversion. Sized to `max_len`, not `width`, because a real
    field is often generously over-sized relative to its actual content
    (e.g. a 64-byte name field holding 5-character names like "L1000")
    -- a first version of the native backend sized its buffer to `width`
    unconditionally and, for exactly this shape of field, that measured
    2.5x *slower* than the `dtype=object` approach it was meant to
    replace, from zero-filling and returning ~12x more buffer than the
    content needed. Computing the real max length first fixed it (see
    `rust/src/lib.rs`'s `decode_fixed_width_strings_ucs4` docstring for
    the full numbers) and is mirrored here in the pure-Python fallback
    for the same reason, and so both backends produce the identical
    dtype width.

    The native backend returns a `bytearray`, not `bytes` --
    `PyByteArray::new_with` writes the decoded UCS-4 codepoints directly
    into a Python-owned buffer, so there's exactly one allocation total
    (no separate Rust-side buffer that then needs copying across the
    FFI boundary, unlike returning a plain `Vec<u8>`, which PyO3 would
    convert to `bytes` by copying it into a second buffer). Since
    `bytearray` reports itself as writable through the buffer protocol
    (unlike `bytes`, which is genuinely immutable), `np.frombuffer(...)`
    on it gives back a real, independent, writable array with no further
    copy either -- not a risky reinterpret-as-mutable cast, just an
    honest buffer that happens to already be mutable. The pure-Python
    fallback's `np.array(values, dtype=...)` is writable by ordinary
    construction (a fresh, owned buffer, same as always) with nothing
    extra needed to match.

    For numeric channels, `np.frombuffer(memoryview(raw)[:n*width],
    dtype=dtype)` is already exactly the right size (no padding to
    waste, unlike the string case before its own fix) -- skipping
    `.copy()` is a plain, proportional win that scales with the buffer,
    measured on real data at ~3x for a small scalar channel (22KB,
    sub-microsecond either way) up to ~13.6x for a wide VA/array channel
    (290KB, a few real microseconds saved) -- on top of which it's
    writable whenever `raw` itself is a `bytearray`, which is now true
    for every numeric code path (see above): `_read_writable` for plain
    reads, native/pure-Python `lzrw1_decompress` for `DB_COMP_SPEED`,
    and an explicit copy in `read_blob_values` for `DB_COMP_SIZE`
    (`zlib`). `memoryview(raw)[...]` rather than plain `raw[...]`
    specifically because slicing a `bytearray` directly always
    allocates a new, independent copy (unlike `bytes`, which can share
    storage) -- slicing a `memoryview` instead is a real, zero-copy view
    that also passes through whichever `readonly` flag `raw`'s
    underlying buffer actually has, so this works unchanged for both
    writable and (if a caller ever passes plain `bytes`) read-only
    input.

    String-typed channels dispatch to the compiled `pygdb._native`
    extension when it's available (same decode, ported to Rust -- see
    `rust/src/lib.rs`'s `decode_fixed_width_strings_ucs4`; profiling
    found this the second real CPU-bound hot path in this reader besides
    LZRW1, unlike numeric decode which stays near memory-bandwidth speed
    via `np.frombuffer` either way), falling back to the pure-Python list
    comprehension below when it isn't -- both backends produce the same
    `<U{max_len}>`-dtype, writable result either way.
    """
    width = _element_width(channel)
    if width is None:
        _warn(
            f"channel {channel.name!r} has dtype_code={channel.dtype_code}, a type "
            f"this reader doesn't know how to decode (likely a multi-dimensional "
            f"GS_FLOAT3D/GS_DOUBLE3D/etc type, never seen in a real sample) -- "
            f"returning no values for it"
        )
        return np.array([])
    n_available = len(raw) // width
    n = row_count if row_count is not None else n_available
    if n > n_available:
        _warn(
            f"channel {channel.name!r}: expected {n} row(s) but only enough raw "
            f"bytes for {n_available} complete element(s) (got {len(raw)} byte(s), "
            f"need {n * width}) -- data is truncated (file cut off mid-blob?); "
            f"returning the {n_available} row(s) that could be decoded"
        )
        n = n_available
    if channel.is_array:
        # `n` here is the FLAT element count (row_count == n_rows *
        # array_width for an array channel, confirmed docs/spec.md
        # section 5); truncate to the largest whole number of complete
        # rows before reshaping if it doesn't divide evenly.
        usable_rows, remainder = divmod(n, channel.array_width)
        if remainder:
            _warn(
                f"channel {channel.name!r}: {n} flat element(s) isn't a whole "
                f"multiple of array_width={channel.array_width} -- dropping the "
                f"trailing {remainder} incomplete element(s) rather than "
                f"returning a raggedly-shaped result"
            )
            n = usable_rows * channel.array_width
    if channel.is_string:
        if _native_ext is not None:
            max_len, ucs4 = _native_ext.decode_fixed_width_strings_ucs4(raw, width, n)
            if max_len == 0:
                # Every record is empty: there is no zero-width numpy string
                # dtype to view the (empty) buffer as. `np.array(..., "<U0")`
                # in the fallback below becomes `<U1` the same way.
                arr = np.zeros(n, dtype="<U1")
            else:
                arr = np.frombuffer(ucs4, dtype=f"<U{max_len}")
        else:
            values = [
                raw[i * width : (i + 1) * width]
                .split(b"\x00")[0]
                .decode("ascii", errors="replace")
                for i in range(n)
            ]
            # Size the dtype to the longest *decoded* record, not `width`
            # (the on-disk field size) -- matches the native backend
            # exactly (see its docstring for why: a generously-sized
            # real field otherwise wastes space/time proportional to
            # `width` regardless of how short the actual content is).
            max_len = max((len(s) for s in values), default=0)
            arr = np.array(values, dtype=f"<U{max_len}")
    else:
        dtype = GS_TYPE_NUMPY_DTYPE[channel.dtype_code]
        # `memoryview(raw)[:n*width]` rather than plain `raw[:n*width]`:
        # slicing a `bytearray` directly always allocates a new,
        # independent `bytearray` (mutable buffers can't share storage
        # the way immutable `bytes` can), which would silently defeat
        # the zero-copy-writable result `raw` was built for whenever `n`
        # doesn't happen to need the whole buffer. Slicing a
        # `memoryview` instead is a real view -- no copy either way --
        # and passes through whichever `readonly` flag the underlying
        # buffer actually has, so this line works unchanged whether
        # `raw` is a writable `bytearray` or plain read-only `bytes`.
        arr = np.frombuffer(memoryview(raw)[: n * width], dtype=dtype)
    if channel.is_array:
        arr = arr.reshape(-1, channel.array_width)
    return arr


@contextlib.contextmanager
def _file_handle(path: str, file: BinaryIO | None):
    """
    Context manager yielding an open file handle for `path`.

    Parameters
    ----------
    path : str
        Path to open if `file` isn't given.
    file : BinaryIO or None
        An already-open handle to reuse, or `None` to open `path`
        fresh.

    Yields
    ------
    BinaryIO
        `file` directly if given (an already-open handle a caller
        wants reused across many calls), otherwise a freshly-opened
        handle on `path`, closed on exit.

    Notes
    -----
    Lets `read_blob_values` support both "just give me a path" (the
    default, used everywhere else in this module) and "reuse this
    open handle" (what `GDB` does, to avoid reopening the file on
    every single read -- benchmarked at ~1.7-1.9x slower per call
    otherwise, see the project's Rust-plan notes) with the same `with
    _file_handle(path, file) as f:` call sites either way.
    """
    if file is not None:
        yield file
    else:
        with open(path, "rb") as f:
            yield f


def _read_writable(f: BinaryIO, n: int) -> bytearray:
    """
    Read up to `n` bytes from `f` into a writable buffer.

    Parameters
    ----------
    f : BinaryIO
        Open, readable file handle.
    n : int
        Maximum number of bytes to read.

    Returns
    -------
    bytearray
        A freshly-allocated, writable `bytearray` -- unlike `f.read(n)`,
        which always hands back immutable `bytes` no matter what it's
        read from, this is what lets the numpy array
        `_decode_numeric_or_string` builds on top end up genuinely
        writable with no extra copy (see that function's docstring).
        If the file ends before `n` bytes are available (a truncated
        download, the same real scenario the old `f.read(n)` call
        already tolerated), the returned buffer is trimmed to the
        amount actually read rather than left zero-padded out to `n`
        -- callers rely on `len()` reflecting real data, not requested
        size.
    """
    buf = bytearray(n)
    n_read = f.readinto(buf)
    del buf[n_read:]
    return buf


# (path, chunk subtype, comp_level) triples already warned about, so a file whose
# every blob disagrees warns once, not once per blob.
_SUBTYPE_MISMATCH_WARNED: set[tuple[str, int, int]] = set()


def read_blob_values(
    path: str,
    blob: BlobHeader,
    channel: ChannelRecord,
    comp_level: int = 0,
    page_size: int | None = None,
    file: BinaryIO | None = None,
):
    """
    Decode a found blob's real row data.

    Uses the owning channel's already-known type (from the symbol
    table, docs/provenance/notes.md section 6.2).

    Parameters
    ----------
    path : str
        Path to the `.gdb` file.
    blob : BlobHeader
        The blob to decode, as returned by `find_blob`/`iter_blobs`.
    channel : ChannelRecord
        The owning channel.
    comp_level : int, default 0
        The file's declared compression level: 0 (`DB_COMP_NONE`), 1
        (`DB_COMP_SPEED`), or 2 (`DB_COMP_SIZE`).
    page_size : int, optional
        The file's page size, needed to locate a compressed blob's
        full span for `comp_level != 0`. If not given, it's read from
        the file's own header.
    file : BinaryIO, optional
        An already-open binary file handle for `path`, reused instead
        of opening `path` fresh -- pass this if you're calling this
        function many times for the same file (e.g. `GDB` does,
        internally). Reopening `path` on every call is real, measured
        overhead (~1.7-1.9x slower per call, benchmarked against this
        project's real sample corpus -- see the Rust-plan's M4 notes);
        `file=None` (the default) keeps this function's plain "just
        give me a path" behavior for every other caller.

    Returns
    -------
    numpy.ndarray
        See `_decode_numeric_or_string`'s docstring for the exact
        shape/dtype rules -- 1-D `ndarray` for a scalar channel, 2-D
        `(n_rows, array_width)` for a VA/array channel, dtype matching
        the channel's `GS_*` type or a fixed-width Unicode dtype for a
        string channel.

    Warns
    -----
    GDBParseWarning
        Per an explicit engineering request, this fails gracefully
        rather than raising: a negative `row_count` (a
        reserved/administrative blob, docs/provenance/notes.md section
        6.4/6.9, not real data), a channel type this reader can't
        decode, a truncated read (file cut off mid-blob), an
        unrecognized chunk subtype, or a chunk that fails to
        decompress (corrupt/truncated compressed data, or
        `lzrw1.LZRW1DecodeError`) all return an empty `ndarray`
        (`np.array([])`) with this warning describing what went wrong,
        instead of raising and losing the caller's place in a larger
        loop (e.g. a whole-file scan that's decoded hundreds of blobs
        already). The one exception where full graceful salvage
        wasn't attempted is a truncated/corrupt *compressed* stream:
        unlike the plain-data case, there's no simple way to hand back
        "the first K decoded values" from a partially-decompressed
        zlib/LZRW1 stream, so those cases warn and return an empty
        array rather than a partial decode -- documented here rather
        than silently implied to be as complete as the plain-data
        truncation handling.

    Notes
    -----
    **[CONFIRMED]** against real ground truth for GS_DOUBLE data and
    for fixed-width strings, for DB_COMP_NONE (docs/provenance/notes.md
    section 6.6: a real `fid` blob decoded this way reproduces the
    exact CSV ground-truth value, and a real `line`-channel blob
    decodes to the correct real line name repeated once per row).

    Also handles compressed blobs (`comp_level` 1=DB_COMP_SPEED or
    2=DB_COMP_SIZE), **including multi-page ones** -- **[CONFIRMED]**
    against real ground truth for both single- and multi-page
    DB_COMP_SIZE (a real single-page blob_index=0 decodes to the known
    constant 5027; a real 36-page array-channel blob decodes to
    `LEI_Depth`'s exact known real depth profile, `0.0, 3.0, 6.3, 9.9,
    ...`, repeated once per station -- both matching
    docs/provenance/notes.md section 6.5/6.2b's independently-
    established ground truth exactly) and for both single- and
    multi-page DB_COMP_SPEED (a real 2-page `Northing_AMGz55` blob
    decodes to sane real coordinates with real `rDUMMY` sentinels).
    See docs/provenance/notes.md section 6.6d: a multi-page blob has no
    per-page re-framing -- just read the full `n_pages*page_size` span
    instead of one page. **A DB_COMP_SPEED blob is, however, a chain of
    chunks of at most 16368 decompressed bytes each, not one chunk**
    (docs/provenance/notes.md section 6.6e): only the first carries the
    16-byte magic, later ones are a bare 12-byte sub-header plus
    payload, and the blob header's `+24` field is the total
    decompressed size across the chain. Decoding only the first chunk
    -- as this function once did -- silently truncated any channel
    longer than 2046 float64 values on a line.

    **A real third on-disk variant, auto-detected here rather than
    assumed away (docs/provenance/notes.md section 6.6b):** even
    inside a file that genuinely declares (and elsewhere uses)
    DB_COMP_SPEED, some individual blobs turn out to carry no chunk
    wrapper at all -- just the plain 48-byte DB_COMP_NONE-style header
    with real, directly readable data straight after it (confirmed on
    a real `Easting_AMGz55` blob in `DB_EM_293.gdb`: decoding it as if
    `comp_level==0` reproduces sane, real coordinate values with real
    `rDUMMY=-1.0E32` sentinels in the expected places). When
    `comp_level != 0`, this function checks for the 16-byte chunk
    magic at the 56-byte-header position first and only falls back to
    the genuinely-compressed path if it's actually there -- otherwise
    it decodes the blob exactly like a DB_COMP_NONE one. A blob whose
    own header says it is plain (class 200 at `+20`, docs/spec.md section
    6.3) is never probed at all: the header decides, so data that merely
    starts with the chunk magic isn't taken for a compressed blob. One that
    says compressed (class 202) must carry the magic, or this warns and
    returns no values rather than reading compressed bytes as plain data.
    Any other class (such as 0) keeps the probe. On the corpus the class
    and the magic agree on every blob of every compressing file, and the
    chunk subtype agrees with the file's `comp_level` on every compressed
    blob.
    """
    if comp_level == 0 or blob.reserved_200 == _BLOB_CLASS_PLAIN:
        if blob.row_count < 0:
            _warn(
                f"blob_index={blob.blob_index}: negative row_count "
                f"({blob.row_count}) -- this is one of the reserved/"
                f"administrative blobs flagged [UNKNOWN] in docs/provenance/notes.md "
                f"section 6.4/6.9, not a real data blob; returning no values"
            )
            return np.array([])
        width = _element_width(channel)
        if width is None:
            _warn(
                f"channel {channel.name!r} has dtype_code={channel.dtype_code}, a "
                f"type this reader doesn't know how to decode -- returning no values"
            )
            return np.array([])
        with _file_handle(path, file) as f:
            f.seek(blob.data_offset)
            # A string channel is only read, never handed back as a view, so
            # plain `bytes` will do; the native string decoder borrows that
            # with no copy, where a `bytearray` has to be copied first.
            if channel.is_string:
                raw = f.read(blob.row_count * width)
            else:
                raw = _read_writable(f, blob.row_count * width)
        return _decode_numeric_or_string(raw, channel, blob.row_count)

    # comp_level != 0: could still be any of three real on-disk variants
    # (docs/provenance/notes.md section 6.6b) -- check which one this specific blob
    # actually is rather than assuming from the file-level comp_level.
    with _file_handle(path, file) as f:
        f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
        chunk_magic_probe = f.read(8)
    if len(chunk_magic_probe) < 8:
        _warn(
            f"blob_index={blob.blob_index}: file ends before the compressed-blob "
            f"header/chunk-magic region (offset {blob.offset + COMPRESSED_BLOB_HEADER_SIZE}) "
            f"could be fully read -- truncated mid-blob; returning no values"
        )
        return np.array([])
    if chunk_magic_probe != _lzrw1.CHUNK_MAGIC:
        if blob.reserved_200 == _BLOB_CLASS_COMPRESSED:
            # The header says compressed, so the bytes are not plain data:
            # decoding them as plain would return garbage with no warning.
            # Class and chunk magic agree on every blob of every compressing
            # file in the corpus (docs/provenance/notes.md section 6.2f).
            _warn(
                f"blob_index={blob.blob_index}: the blob header says compressed "
                f"(class {_BLOB_CLASS_COMPRESSED}) but the chunk magic is missing "
                f"-- the blob may be corrupt; returning no values. If this is a "
                f"real file, please report it at https://github.com/jcapriot/pygdb/issues"
            )
            return np.array([])
        # Variant 3: no chunk wrapper at all -- a "bare" blob, byte-for-byte
        # identical in layout to a DB_COMP_NONE one, just living inside an
        # otherwise-compressed file. Use the plain 48-byte-header fields,
        # which decoded sanely for real in this exact case.
        if blob.row_count < 0:
            _warn(
                f"blob_index={blob.blob_index}: negative row_count "
                f"({blob.row_count}) -- this is one of the reserved/"
                f"administrative blobs flagged [UNKNOWN] in docs/provenance/notes.md "
                f"section 6.4/6.9, not a real data blob; returning no values"
            )
            return np.array([])
        width = _element_width(channel)
        if width is None:
            _warn(
                f"channel {channel.name!r} has dtype_code={channel.dtype_code}, a "
                f"type this reader doesn't know how to decode -- returning no values"
            )
            return np.array([])
        with _file_handle(path, file) as f:
            f.seek(blob.data_offset)
            # A string channel is only read, never handed back as a view, so
            # plain `bytes` will do; the native string decoder borrows that
            # with no copy, where a `bytearray` has to be copied first.
            if channel.is_string:
                raw = f.read(blob.row_count * width)
            else:
                raw = _read_writable(f, blob.row_count * width)
        return _decode_numeric_or_string(raw, channel, blob.row_count)

    # Compressed (DB_COMP_SPEED / DB_COMP_SIZE): 56-byte blob header,
    # then the shared 16-byte page-primitive chunk magic -- see
    # COMPRESSED_BLOB_HEADER_SIZE and docs/provenance/notes.md section 6.6b/6.6d.
    #
    # Multi-page blobs (blob.n_pages > 1) are [CONFIRMED] (section 6.6d)
    # to be a SINGLE continuous compressed stream spanning the whole
    # n_pages*page_size span -- NOT one independently-framed chunk per
    # page. There is no per-page re-framing to handle: reading the full
    # span is sufficient for zlib (zlib.decompressobj() naturally stops
    # at the real end of stream and reports the rest as padding, and its
    # single stream always matches the blob header's `+24` total). LZRW1
    # is different: the span holds a chain of chunks, not one -- see the
    # DB_COMP_SPEED branch below.
    if page_size is None:
        with _file_handle(path, file) as f:
            header = f.read(128)
        try:
            page_size = struct.unpack_from("<i", header, 100)[0]
        except struct.error:
            _warn(
                f"blob_index={blob.blob_index}: header too short to read "
                f"page_size -- cannot decode, returning no values"
            )
            return np.array([])
    with _file_handle(path, file) as f:
        f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
        expected_span = blob.n_pages * page_size - COMPRESSED_BLOB_HEADER_SIZE
        raw_span = f.read(expected_span)
    if len(raw_span) < expected_span:
        _warn(
            f"blob_index={blob.blob_index}: expected {expected_span} byte(s) of "
            f"compressed payload but the file only had {len(raw_span)} available "
            f"-- truncated mid-blob; attempting to decode what's there, but this "
            f"may fail or be incomplete"
        )
    if len(raw_span) < 16:
        _warn(
            f"blob_index={blob.blob_index}: not enough bytes to read even the "
            f"chunk sub-header ({len(raw_span)} available, need 16) -- cannot "
            f"decode, returning no values"
        )
        return np.array([])
    subtype = struct.unpack_from("<i", raw_span, 8)[0]
    if (
        subtype in (_lzrw1.DB_COMP_SPEED, _lzrw1.DB_COMP_SIZE)
        and subtype != comp_level
        and (path, subtype, comp_level) not in _SUBTYPE_MISMATCH_WARNED
    ):
        # The chunk's own subtype is what decodes it (the file's comp_level
        # agrees with it on every compressed blob in the corpus except the
        # two comp_level 3 files); say so once per file if they differ.
        _SUBTYPE_MISMATCH_WARNED.add((path, subtype, comp_level))
        _warn(
            f"blob_index={blob.blob_index}: the chunk subtype ({subtype}) "
            f"disagrees with the file's comp_level ({comp_level}); decoding by "
            f"the chunk subtype (said once per file, not for every blob). If "
            f"this is a real file, please report it at "
            f"https://github.com/jcapriot/pygdb/issues"
        )
    if subtype == _lzrw1.DB_COMP_SIZE:
        decompressed = None
        # `pygdb._native.zlib_decompress` (flate2 on the `zlib-rs`
        # backend -- see rust/src/lib.rs's docstring) decompresses into
        # a writable `bytearray` with only one internal copy (Rust's
        # own growable decode buffer -> the final Python object) --
        # better than the stdlib fallback below, which pays that same
        # copy PLUS a second one (`bytes` -> `bytearray`), since stdlib
        # `zlib` can only ever hand back immutable `bytes`. Falls
        # through to stdlib on any failure (corrupt/truncated data)
        # rather than trying to be clever about partial output --
        # stdlib's own graceful-degradation warning below covers it.
        if _native_ext is not None:
            try:
                decompressed = _native_ext.zlib_decompress(
                    raw_span[16:], writable=not channel.is_string
                )
            except ValueError:
                decompressed = None
        if decompressed is None:
            try:
                d = zlib.decompressobj()
                # `zlib`'s stdlib API has no way to decompress into a
                # caller-supplied buffer -- `decompress()` always hands
                # back a fresh, immutable `bytes` object. Wrapping it in
                # a `bytearray` here is a deliberate, explicit copy so
                # that every numeric channel ends up writable regardless
                # of which compression mode or backend produced it.
                decompressed = d.decompress(raw_span[16:])
                if not channel.is_string:
                    decompressed = bytearray(decompressed)
            except zlib.error as e:
                _warn(
                    f"blob_index={blob.blob_index}: zlib decompression failed ({e}) "
                    f"-- likely truncated or corrupt compressed data; returning no values"
                )
                return np.array([])
        # The blob header's `+24` is the total decompressed size
        # (docs/spec.md section 7.4), exactly on every real Size blob. A
        # mismatch means this isn't the blob it claims to be: say so, but
        # still hand back what decoded.
        with _file_handle(path, file) as f:
            f.seek(blob.offset + 24)
            total_field = f.read(4)
        if len(total_field) == 4:
            expected_size = struct.unpack("<i", total_field)[0]
            if len(decompressed) != expected_size:
                _warn(
                    f"blob_index={blob.blob_index}: zlib stream decompressed to "
                    f"{len(decompressed)} byte(s) but the blob header (+24) says "
                    f"{expected_size} -- the blob may be corrupt or mislabeled; "
                    f"returning what decoded"
                )
    elif subtype == _lzrw1.DB_COMP_SPEED:
        # A blob is a chain of chunks of at most 16368 decompressed bytes
        # each (docs/spec.md section 7.3); the blob header's `+24` field
        # is the total across all of them, and is what tells the decoder
        # where the chain ends (the bytes after the last chunk are page
        # padding, not a reliable terminator).
        with _file_handle(path, file) as f:
            f.seek(blob.offset + 24)
            total_field = f.read(4)
        total_decompressed = (
            struct.unpack("<i", total_field)[0] if len(total_field) == 4 else 0
        )
        try:
            decompressed = _lzrw1.decode_speed_blob(
                raw_span, total_decompressed, writable=not channel.is_string
            )
        except _lzrw1.LZRW1DecodeError as e:
            _warn(
                f"blob_index={blob.blob_index}: LZRW1 chunk decode failed ({e}) "
                f"-- likely truncated or corrupt compressed data, or an "
                f"unrecognized chunk variant; returning no values"
            )
            return np.array([])
    else:
        _warn(
            f"blob_index={blob.blob_index}: unrecognized chunk subtype={subtype} "
            f"(expected {_lzrw1.DB_COMP_SIZE}=Size or {_lzrw1.DB_COMP_SPEED}=Speed) "
            f"-- returning no values"
        )
        return np.array([])
    return _decode_numeric_or_string(decompressed, channel)


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        print("usage: python -m pygdb.gdb_reader <path-to.gdb>")
        raise SystemExit(1)

    path = sys.argv[1]
    with open(path, "rb") as f:
        header = f.read(128)
    if not check_magic(header):
        print("WARNING: file does not start with the expected '!CBD' magic")
    elif not magic_signature_matches_common_case(header):
        print(
            "NOTE: '!CBD' magic OK, but bytes 8-15 differ from the common "
            f"case (got {header[4:16].hex()}) -- see docs/provenance/notes.md, seen once before"
        )
    fields = header_fields(header)
    print(f"header fields: {fields}")

    channels = read_channels(path)
    print(f"\n{len(channels)} channel(s) found:\n")
    print(
        f"{'#':>3} {'name':30s} {'type':16s} {'format':8s} {'width':>5s} {'basetype':13s}"
    )
    for c in channels:
        width = f"{c.array_width}*" if c.is_array else str(c.array_width)
        print(
            f"{c.index:3d} {c.name:30s} {c.type_name:16s} {c.format_name:8s} "
            f"{width:>5s} {c.array_basetype_name:13s}"
        )
    n_array = sum(1 for c in channels if c.is_array)
    if n_array:
        print(
            f"\n({n_array} of {len(channels)} channels are VA/array channels, marked with '*' in width)"
        )

    by_slot = {c.index: c for c in channels}
    comp_level = fields["comp_level"]
    print(
        f"\nWalking the blob chain (comp_level={comp_level}) looking for "
        "the first blob that decodes to real data (the first few are "
        "often reserved/administrative ones, see docs/provenance/notes.md section 6.6)..."
    )
    shown = 0
    for blob in iter_blobs(path, max_blobs=50):
        if blob.row_count is not None and blob.row_count <= 0 and comp_level == 0:
            continue  # cheap skip for the common admin-blob case, comp_level==0 only
        line_slot, chan_slot = blob.line_channel(fields["chans_max"])
        chan = by_slot.get(chan_slot)
        if chan is None:
            continue
        # read_blob_values() never raises for a blob/channel it can't decode --
        # it warns (GDBParseWarning) and returns an empty array instead, so a
        # plain empty-result check is all that's needed here; no try/except
        # required.
        values = read_blob_values(
            path, blob, chan, comp_level=comp_level, page_size=fields["page_size"]
        )
        if len(values) == 0:
            continue
        print(
            f"  line_slot={line_slot} channel_slot={chan_slot} ({chan.name}), "
            f"n_pages={blob.n_pages}, offset={blob.offset}, first 3 values: {values[:3]}"
        )
        shown += 1
        if shown >= 3:
            break
    if shown == 0:
        print("  (no easily-decodable blob found in the first 50 of the chain)")
    print(
        "\nUse iter_blobs()/find_blob()/read_blob_values() to read real "
        "channel data for any (line, channel) pair, single- or multi-page, "
        "any compression mode -- see docs/provenance/notes.md section 6.6/6.6b/6.6d."
    )
