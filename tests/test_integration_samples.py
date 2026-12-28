"""
Integration tests against the real, local `samples/` corpus.

These are **skipped entirely** (not failed) when `samples/` isn't
present -- the real .gdb/.grd files used to develop and validate this
reader are not committed to the repository (see
docs/provenance/notes.md for exact provenance and re-download info for
each). Anyone with that directory populated locally gets full-corpus
regression coverage; everyone else just doesn't run these tests.
"""

from __future__ import annotations

import glob
import os
import struct
import warnings
import zlib

import numpy as np
import numpy.testing as npt
import pytest

from pygdb import GDB, find_projection_parameters, registry
from pygdb.gdb_reader import (
    COMPRESSED_BLOB_HEADER_SIZE,
    header_fields,
    iter_blobs,
    read_blob_symbols,
)
from pygdb.grd_reader import read_grd
from pygdb.lzrw1 import (
    CHUNK_MAGIC,
    DB_COMP_SIZE,
    DB_COMP_SPEED,
    LZRW1DecodeError,
    _decode_speed_blob_py,
    _lzrw1_decompress_py,
    _native_ext,
    decode_speed_blob,
    parse_chunk_header,
)

pytestmark = pytest.mark.usefixtures("samples_dir")


def _basename(path):
    return os.path.basename(path)


def test_every_real_file_parses_without_exception(all_gdb_sample_paths):
    failures = []
    for path in all_gdb_sample_paths:
        try:
            db = GDB(path)
            assert db.channel_names, f"{path}: no channels found"
            assert db.line_names, f"{path}: no lines found"
            first_line = db.lines[0]
            cols = db.channels_on_line(first_line)
            assert cols, f"{path}: first line has no data on any channel"
        except Exception as e:  # noqa: BLE001 -- deliberately broad, this is a corpus sweep
            failures.append(f"{_basename(path)}: {e!r}")
    assert not failures, "\n".join(failures)


def test_channel_settings_runs_cleanly_on_every_real_file(all_gdb_sample_paths):
    """
    `find_channel_settings` (docs/provenance/notes.md section 6.8c) is
    the newest, least-tested-in-the-wild registry function -- sweep the
    whole corpus to catch anything the synthetic fixtures in
    tests/test_registry.py can't (an unexpected real byte layout).
    """
    failures = []
    for path in all_gdb_sample_paths:
        try:
            _ = GDB(path).channel_settings
        except Exception as e:  # noqa: BLE001 -- deliberately broad, this is a corpus sweep
            failures.append(f"{_basename(path)}: {e!r}")
    assert not failures, "\n".join(failures)


def test_channel_settings_matches_known_real_values(samples_dir):
    """
    Values whose owning channel is evident from the value itself
    (docs/provenance/notes.md section 6.2d). An earlier version of this
    test asserted `ch_11`/`base` values on `Magnetic_Data.gdb` that came
    from the old `blob_index % chans_max` attribution, which named the
    wrong channel: `ch_11`'s formula object carries a line handle, and
    the label pinned on `base` belongs to `time`.
    """
    cases = {
        "DB_Mag_1141.gdb": {
            ("Line", "LABEL"): "Line number",
            ("Date", "UNITS"): "YYYYMMDD",
            ("Longitude", "LABEL"): "WGS84 Longitude",
        },
        "DB_EM_MountGordon_1003.gdb": {("FLIGHT", "LABEL"): "FLIGHT"},
    }
    found = {
        os.path.basename(p): p
        for p in glob.glob(os.path.join(samples_dir, "**", "*.gdb"), recursive=True)
    }
    checked = 0
    for name, expected in cases.items():
        if name not in found:
            continue
        settings = GDB(found[name]).channel_settings
        for (channel, key), value in expected.items():
            assert settings[channel][key] == value
        checked += 1
    if not checked:
        pytest.skip("none of the known-value files present locally")


def test_leftover_channel_records_are_not_channels(all_gdb_sample_paths):
    """
    Regression for docs/provenance/notes.md section 6.2d: three GSQ files
    hold leftover records in unused channel-table capacity (second copies
    of real names such as "RADAR", projection-catalog names such as "UTM
    zone 45N") with array width 0 and no data. They used to appear as
    channels, duplicating real names.
    """
    wanted = {"DB_AGG_1213.gdb", "DB_Mag_1213.gdb", "DB_Mag_1212.gdb"}
    checked = 0
    for path in all_gdb_sample_paths:
        if _basename(path) not in wanted:
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            names = GDB(path).channel_names
        assert len(names) == len(set(names)) == 16, _basename(path)
        assert not any("UTM zone" in n for n in names)
        checked += 1
    if not checked:
        pytest.skip("none of the affected files present locally")


def test_channel_settings_labels_name_their_own_channel(all_gdb_sample_paths):
    """
    Corpus-wide regression for docs/provenance/notes.md section 6.2d:
    where a channel's `LABEL` is itself the name of a real channel, it
    should almost always be that channel's own name. The exceptions are
    derived channels whose label was copied from their source (e.g.
    `MGA_East` labelled `EASTING`). Under the old modulo attribution
    this held for 0 objects.
    """
    own = other = 0
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            settings = db.channel_settings
        names = set(db.channel_names)
        for channel, keys in settings.items():
            label = keys.get("LABEL")
            if label in names:
                if label == channel:
                    own += 1
                else:
                    other += 1
    if own + other == 0:
        pytest.skip("no checkable labels in the local corpus")
    assert own / (own + other) >= 0.9


def test_channel_makers_and_display_lists_run_cleanly_on_every_real_file(
    all_gdb_sample_paths,
):
    """Corpus sweep for `find_channel_makers` / `find_display_lists`
    (docs/spec.md section 9): no exceptions, and every display-list entry
    carries a handle."""
    failures = []
    for path in all_gdb_sample_paths:
        try:
            db = GDB(path)
            _ = db.channel_makers
            for entries in db.display_lists:
                assert all(isinstance(e.handle, int) for e in entries)
        except Exception as e:  # noqa: BLE001 -- deliberately broad, this is a corpus sweep
            failures.append(f"{_basename(path)}: {e!r}")
    assert not failures, "\n".join(failures)


def test_channel_makers_and_display_lists_known_real_values(samples_dir):
    """
    `AG106386`'s `Date` channel was made by the math expression builder
    with a date formula; `Kalay_nk.gdb`'s display list still names two
    channels by their pre-rename labels (`Afghan_X` for `AfghanTM_X`).
    """
    checked = 0
    ag = os.path.join(
        samples_dir, "GSQ_Data", "AG106386_Northern Georgetown_Conductivity.gdb"
    )
    if os.path.exists(ag):
        maker = GDB(ag).channel_makers["Date"]
        assert "MathExpressionBuilder" in maker.tool
        assert maker.parameters["MATHEXPRESSIONBUILDER.CHANNELINPUTBOX"].startswith(
            "C0 = date_year(C1)"
        )
        checked += 1
    kalay = os.path.join(samples_dir, "usgs_afghanistan_2011", "Kalay_nk.gdb")
    if os.path.exists(kalay):
        (entries,) = GDB(kalay).display_lists
        assert [(e.label, e.channel) for e in entries][2:4] == [
            ("Afghan_X", "AfghanTM_X"),
            ("Afghan_Y", "AfghanTM_Y"),
        ]
        checked += 1
    if not checked:
        pytest.skip("neither known-value file present locally")


def test_projection_parameters_runs_cleanly_on_every_real_file(all_gdb_sample_paths):
    """
    `find_projection_parameters` (docs/spec.md section 8, docs/provenance/
    notes.md section 6.7b) is the newest, least-tested-in-the-wild
    registry function -- sweep the whole corpus to catch anything the
    synthetic fixtures in tests/test_registry.py can't.
    """
    failures = []
    for path in all_gdb_sample_paths:
        try:
            _ = GDB(path).projection_parameters
        except Exception as e:  # noqa: BLE001 -- deliberately broad, this is a corpus sweep
            failures.append(f"{_basename(path)}: {e!r}")
    assert not failures, "\n".join(failures)


def test_projection_parameters_matches_known_real_values(samples_dir):
    """
    Cross-checked against this session's own by-hand decode
    (docs/spec.md section 8, docs/provenance/notes.md section 6.7b):
    `AG106386`'s working CRS parameters match the paired ASEG-GDF2
    `.prj` sidecar exactly, digit for digit, independently of
    `find_projection_parameters`.
    """
    path = os.path.join(
        samples_dir, "GSQ_Data", "AG106386_Northern Georgetown_Conductivity.gdb"
    )
    if not os.path.exists(path):
        pytest.skip("AG106386_Northern Georgetown_Conductivity.gdb not present locally")
    params = GDB(path).projection_parameters["WGS 84 / UTM zone 54S"]
    assert params.datum_name == "WGS 84"
    assert params.semi_major_axis == 6378137.0
    assert params.eccentricity == pytest.approx(0.0818191908426215)
    assert params.central_meridian == 141.0
    assert params.scale_factor == 0.9996
    assert params.false_easting == 500000.0
    assert params.false_northing == 10000000.0


def test_projection_parameters_by_method_on_a_lambert_file(samples_dir):
    """
    USGS OFR 2006-1204 `afgrav.gdb` (docs/spec.md section 8): its readme
    states a Transverse Mercator projection with base latitude 34 N and
    central meridian 66 E; the file also holds a Lambert Conic Conformal
    (2SP) system whose registry text reads `30,38,0,66,0,0`.
    """
    path = os.path.join(samples_dir, "usgs_afghanistan_2006", "afgrav.gdb")
    if not os.path.exists(path):
        pytest.skip("afgrav.gdb not present locally")
    params = GDB(path).projection_parameters
    tm = params["WGS 84 / *tm_afghan"]
    assert (
        tm.method_code,
        tm.latitude_of_origin,
        tm.central_meridian,
        tm.scale_factor,
    ) == (11, 34.0, 66.0, 0.9996)
    lcc = params["WGS 84 / *lcc_afghan"]
    assert lcc.method_code == 3
    assert (lcc.standard_parallel_1, lcc.standard_parallel_2) == (30.0, 38.0)
    assert (lcc.latitude_of_origin, lcc.central_meridian, lcc.scale_factor) == (
        0.0,
        66.0,
        None,
    )


def test_projection_parameters_polar_stereographic_and_second_lambert(samples_dir):
    """
    British Antarctic Survey `Brunt_mag_2017.gdb` (docs/spec.md section 8):
    a Polar Stereographic system (method 14) whose registry text reads
    `"Polar Stereographic",-71,0,0.994,0,2082760.109` and whose survey
    metadata states "Standard parallel -71", plus an independent Lambert
    system.
    """
    path = os.path.join(samples_dir, "bas_brunt_2017", "Brunt_mag_2017.gdb")
    if not os.path.exists(path):
        pytest.skip("Brunt_mag_2017.gdb not present locally")
    params = GDB(path).projection_parameters
    ps = params["WGS 84 / *bas_polar"]
    assert (ps.method_code, ps.latitude_of_origin, ps.central_meridian) == (
        14,
        -71.0,
        0.0,
    )
    assert (ps.scale_factor, ps.false_easting, ps.false_northing) == (
        0.994,
        0.0,
        2082760.109,
    )
    lcc = params["WGS 84 / *Weddel_lamb"]
    assert lcc.method_code == 3
    assert (lcc.standard_parallel_1, lcc.standard_parallel_2) == (-82.0, -78.0)
    assert (lcc.latitude_of_origin, lcc.central_meridian) == (-80.0, -81.0)
    assert (ps.method, ps.projection_name) == ("Polar Stereographic", "*bas_polar")
    assert ps.method_parameters["latitude_of_natural_origin"] == -71.0
    assert lcc.method_parameters["latitude_of_false_origin"] == -80.0


def test_blobs_over_one_page_are_compressed_in_a_file_that_compresses(
    all_gdb_sample_paths,
):
    """
    docs/spec.md section 7.6: in a file that holds compressed blobs, every
    compressed blob has more than `page_size - 24` bytes of data and no
    plain data blob more than `page_size - 21`. The exact cutoff lies in
    between. A new sample that breaks either has found something new: log
    it in docs/provenance rather than loosening this.
    """
    from pygdb.gdb_reader import GS_TYPE_NUMPY_DTYPE

    def width(code):
        if code < 0:
            return -code
        dtype = GS_TYPE_NUMPY_DTYPE.get(code)
        return None if dtype is None else np.dtype(dtype).itemsize

    failures = []
    mixed_files = 0
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            blobs = list(db._ensure_blob_index().values())
        page_size = db.page_size
        compressed = [b for b in blobs if b.reserved_200 == 202]
        if not compressed:
            continue
        with open(path, "rb") as f:
            raw = f.read()
        for blob in compressed:
            size = struct.unpack_from("<i", raw, blob.offset + 24)[0]
            if size <= page_size - 24:
                failures.append(
                    f"{_basename(path)}: compressed blob {blob.blob_index} "
                    f"has only {size} bytes of data (page {page_size})"
                )
        plain = [b for b in blobs if b.reserved_200 == 200 and b.row_count > 0]
        mixed_files += bool(plain)
        for blob in plain:
            w = width(blob.gs_type_code)
            if w is not None and blob.row_count * w > page_size - 21:
                failures.append(
                    f"{_basename(path)}: plain blob {blob.blob_index} has "
                    f"{blob.row_count * w} bytes of data (page {page_size})"
                )
    assert not failures, "\n".join(failures[:20])
    assert mixed_files >= 8


def test_blob_class_matches_chunk_magic_and_zlib_size_matches_header(
    all_gdb_sample_paths,
):
    """
    The two facts `read_blob_values` leans on in a compressing file
    (docs/spec.md sections 6.3 and 7.4): a blob's class is 202 exactly when
    the chunk magic sits at `+56` (so the reader can trust class 200 as
    plain), a compressed blob's chunk subtype equals its file's
    `comp_level`, and a `DB_COMP_SIZE` blob's `+24` total equals the size its
    zlib stream decompresses to. A new sample that breaks any of them has
    found something new: log it in docs/provenance rather than loosening this.
    """
    from pygdb.lzrw1 import CHUNK_MAGIC, DB_COMP_SIZE

    failures = []
    checked = 0
    size_blobs = 0
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            blobs = list(db._ensure_blob_index().values())
        if not db.comp_level:
            continue
        with open(path, "rb") as f:
            for blob in blobs:
                if blob.reserved_200 not in (200, 202):
                    continue
                f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
                head = f.read(16)
                has_magic = head[:8] == CHUNK_MAGIC
                checked += 1
                if has_magic != (blob.reserved_200 == 202):
                    failures.append(
                        f"{_basename(path)}: blob {blob.blob_index} is class "
                        f"{blob.reserved_200}, magic present: {has_magic}"
                    )
                    continue
                if has_magic and struct.unpack_from("<i", head, 8)[0] != db.comp_level:
                    failures.append(
                        f"{_basename(path)}: blob {blob.blob_index} has chunk subtype "
                        f"{struct.unpack_from('<i', head, 8)[0]}, file comp_level "
                        f"{db.comp_level}"
                    )
                if has_magic and struct.unpack_from("<i", head, 8)[0] == DB_COMP_SIZE:
                    f.seek(blob.offset + 24)
                    total = struct.unpack("<i", f.read(4))[0]
                    f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE + 16)
                    span = (
                        blob.n_pages * db.page_size - COMPRESSED_BLOB_HEADER_SIZE - 16
                    )
                    size = len(zlib.decompressobj().decompress(f.read(span)))
                    size_blobs += 1
                    if size != total:
                        failures.append(
                            f"{_basename(path)}: Size blob {blob.blob_index} "
                            f"decompresses to {size} bytes, header says {total}"
                        )
    assert not failures, "\n".join(failures[:20])
    assert checked > 50_000 and size_blobs > 3_000


def test_no_unseen_feature_notice_on_any_real_file(all_gdb_sample_paths):
    """
    Every baseline `pygdb.unseen` checks against was measured on this
    corpus, so no real file here may trigger a notice. A new sample that
    does has found something new: log it in docs/provenance and widen
    the baseline, rather than silencing this test.
    """
    from pygdb import GDBUnseenFeatureWarning

    noticed = []
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            db = GDB(path)
            _ = db.channels
            _ = db.lines
            _ = db.projection_parameters
            _ = db.channel_makers
            _ = db._ensure_blob_index()
        noticed += [
            f"{_basename(path)}: {w.message}"
            for w in caught
            if w.category is GDBUnseenFeatureWarning
        ]
    assert not noticed, "\n".join(noticed)


def test_unseen_feature_report_finds_nothing_on_any_real_file(all_gdb_sample_paths):
    """The report runs the same checks as the notices, so it agrees: nothing
    unseen anywhere in the corpus, and the file is never named."""
    from pygdb import unseen_feature_report

    for path in all_gdb_sample_paths:
        text = unseen_feature_report(path)
        assert "No unseen features found in this file." in text, _basename(path)
        assert os.path.basename(path) not in text


def test_projection_text_agrees_with_binary_on_every_real_file(all_gdb_sample_paths):
    """
    Regression for the naming rule in docs/spec.md section 8: a
    registry's `_PJ_PROJECTION` text lists the binary's set parameter
    slots in order (43 of 43 corpus objects with text). No real file
    should trip the mismatch warning, and every projected object with a
    known method code is named from one source or the other.
    """
    from pygdb.registry import find_projection_parameters

    mismatches, unnamed = [], []
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            params = find_projection_parameters(path)
        mismatches += [
            f"{_basename(path)}: {w.message}"
            for w in caught
            if "_PJ_PROJECTION" in str(w.message)
        ]
        unnamed += [
            f"{_basename(path)}: {n}"
            for n, p in params.items()
            if p.method_code in (1, 3, 11, 14) and p.parameter_source is None
        ]
    assert not mismatches, "\n".join(mismatches)
    assert not unnamed, "\n".join(unnamed)


def test_projection_datum_transform_matches_registry_text(samples_dir):
    """
    docs/spec.md section 8: `DB_EM_MountGordon_1003`'s `AGD66 to WGS 84
    (12)` transform, stored with rotations in radians and scale as a
    multiplier, converts back to its registry text
    `-129.193,-41.212,130.73,0.246,0.374,0.329,-2.955...`.
    """
    path = os.path.join(
        samples_dir,
        "GSQ_Data",
        "extracted",
        "mountgordon",
        "em001003",
        "DB_EM_MountGordon_1003.gdb",
    )
    if not os.path.exists(path):
        pytest.skip("DB_EM_MountGordon_1003.gdb not present locally")
    transforms = {
        p.datum_transform_name: p.datum_transform_parameters
        for p in GDB(path).projection_parameters.values()
    }
    assert transforms["AGD66 to WGS 84 (12)"] == pytest.approx(
        (-129.193, -41.212, 130.73, 0.246, 0.374, 0.329, -2.955),
        abs=1e-6,
    )


def test_every_real_file_has_reg_or_ipj_content(all_gdb_sample_paths):
    """
    Regression test for the correction in docs/spec.md section 9: an
    earlier hardcoded line_slot>700 threshold silently missed real
    administrative-blob content in several files, wrongly concluding
    they had none. Nearly every file in the corpus has its database
    registry (`__dbreg`, docs/spec.md section 2.1). A coordinate system
    is not universal: two OFR 2011-1270 profile databases (resistivity,
    chargeability) have registries but no IPJ object. GSQ
    `DB_Rad_104146.gdb` has neither `__dbreg` nor an IPJ object, only
    channel registries. The 31 Quebec SIGEOM `GM75247_*` IP databases
    have no `__dbreg` or IPJ object either, only `__<n>` channel registries.
    """
    from pygdb import read_blob_symbols

    empty = []
    for path in all_gdb_sample_paths:
        symbols = read_blob_symbols(path) or {}
        if _basename(path) == "DB_Rad_104146.gdb" or _basename(path).startswith(
            "GM75247_"
        ):
            assert "__dbreg" not in symbols.values()
            assert any(name.startswith("__") for name in symbols.values())
            continue
        if "__dbreg" not in symbols.values() and not GDB(path).coordinate_systems:
            empty.append(_basename(path))
    assert not empty, (
        f"expected REG/IPJ content in every real file, found none in: {empty}"
    )


@pytest.mark.parametrize(
    "relpath,expected_first_line,expected_line_count",
    [
        ("usgs_mojave_2020/Magnetic_Data.gdb", "L1000", 631),
        ("usgs_mojave_2020/Radiometric_Data.gdb", "L1000", 631),
        ("geoh5_east_isa/East_Isa_VTEM_Inversion.gdb", "L1000", 258),
    ],
)
def test_known_line_table_ground_truth(
    samples_dir, relpath, expected_first_line, expected_line_count
):
    path = os.path.join(samples_dir, relpath)
    if not os.path.exists(path):
        pytest.skip(f"{relpath} not present locally")
    db = GDB(path)
    assert db.line_names[0] == expected_first_line
    assert len(db.line_names) == expected_line_count


def test_magnetic_data_matches_published_ground_truth(samples_dir):
    """
    Cross-checked in the original research against the paired public CSV
    export (docs/provenance/notes.md section 5): row 1 of
    Magnetic_Data.csv has fid=577342, raw_mag=47657.635.
    """
    path = os.path.join(samples_dir, "usgs_mojave_2020", "Magnetic_Data.gdb")
    if not os.path.exists(path):
        pytest.skip("Magnetic_Data.gdb not present locally")
    db = GDB(path)
    assert db.read("L1000", "fid")[0] == 577342.0
    assert db.read("L1000", "raw_mag")[0] == pytest.approx(47657.635)
    assert "NAD83 / UTM zone 11N" in db.coordinate_systems


def test_radiometric_data_array_channel_matches_documented_shape(samples_dir):
    """
    Permanent regression test for the confirmed real VA/array-channel
    ground truth in docs/spec.md section 5: `ISPD`/`ISPU` in this real
    USGS file are `array_width=512` (a full airborne gamma-ray energy
    spectrum per station), and `row_count` (145,408) is exactly
    `284 stations x 512 channels`. `read()` must hand back a `(284,
    512)` array, not the flat 145,408-element buffer.
    """
    path = os.path.join(samples_dir, "usgs_mojave_2020", "Radiometric_Data.gdb")
    if not os.path.exists(path):
        pytest.skip("Radiometric_Data.gdb not present locally")
    db = GDB(path)
    for chan_name in ("ISPD", "ISPU"):
        channel = db.channel(chan_name)
        assert channel.array_width == 512
        values = db.read(db.line_names[0], chan_name)
        assert values.shape == (284, 512)
        assert values.dtype == np.dtype("<u2")


def test_radiometric_data_to_xarray_gives_isp_channels_separate_dimensions(samples_dir):
    """
    Real-corpus confirmation of to_xarray()'s documented behavior: ISPD
    and ISPU are both array_width=512 in this real file, but that's a
    coincidence, not a guarantee they share a semantic axis -- they must
    come through as separate ISPD_bin/ISPU_bin dimensions, not one
    shared dimension.
    """
    pytest.importorskip("xarray")
    path = os.path.join(samples_dir, "usgs_mojave_2020", "Radiometric_Data.gdb")
    if not os.path.exists(path):
        pytest.skip("Radiometric_Data.gdb not present locally")
    db = GDB(path)
    ds = db.to_xarray(db.line_names[0])
    assert ds["ISPD"].dims == ("station", "ISPD_bin")
    assert ds["ISPU"].dims == ("station", "ISPU_bin")
    assert ds.sizes["ISPD_bin"] == 512
    assert ds.sizes["ISPU_bin"] == 512


def test_ag106386_matches_published_ground_truth(samples_dir):
    """
    Cross-checked in the original research against real decompressed
    values (docs/spec.md section 6.5): the first three channels in
    symbol-table order decode to GA_project_number=5027,
    NRG_Job_Number=2347, and a real ascending Fiducial sequence.
    """
    matches = [
        p
        for p in [
            os.path.join(
                samples_dir, "GSQ_Data", "AG106386_Northern Georgetown_Conductivity.gdb"
            )
        ]
        if os.path.exists(p)
    ]
    if not matches:
        pytest.skip("AG106386_Northern Georgetown_Conductivity.gdb not present locally")
    db = GDB(matches[0])
    line0 = db.line_names[0]
    assert db.read(line0, "GA_project_number")[0] == 5027
    assert db.read(line0, "NRG_Job_Number")[0] == 2347
    fiducial = db.read(line0, "Fiducial")
    npt.assert_array_equal(
        fiducial, sorted(fiducial)
    )  # a real ascending fiducial sequence
    assert any("WGS 84 / UTM zone 54S" in n for n in db.coordinate_systems)


def test_every_line_names_channel_matches_its_own_line_name(samples_dir):
    """
    Exhaustive self-consistency check (not just a first-row spot check):
    for every real file in the corpus that has an explicit line-name-ish
    channel, every one of that file's lines should decode to a value
    matching its own name -- the strongest available check that line
    indexing (docs/spec.md section 3.2, including the off-by-one
    calibration) is correct end-to-end, not just for line 0.
    """
    candidates = {
        "usgs_mojave_2020/Magnetic_Data.gdb": ("line", lambda v: str(v).strip()),
        "GSQ_Data/extracted/rm001141/DB_Mag_1141.gdb": (
            "Line",
            lambda v: str(v).lstrip("L"),
        ),
        "GSQ_Data/extracted/rm001141/DB_Rad_1141.gdb": (
            "Line",
            lambda v: str(v).lstrip("L"),
        ),
    }
    checked_any = False
    for relpath, (chan_name, transform) in candidates.items():
        path = os.path.join(samples_dir, relpath.replace("/", os.sep))
        if not os.path.exists(path):
            continue
        db = GDB(path)
        if chan_name not in db.channel_names:
            continue
        checked_any = True
        for line in db.lines:
            values = db.read(line, chan_name)
            if len(values) == 0:
                continue
            assert transform(values[0]) == transform(line.name), (
                f"{relpath}: line {line.name!r} decoded {chan_name}={values[0]!r}"
            )
    if not checked_any:
        pytest.skip(
            "none of the line-name cross-check candidate files are present locally"
        )


def test_lzrw1_backends_agree_on_every_real_compressed_chunk(all_gdb_sample_paths):
    """
    Cross-checks pygdb._native's LZRW1 decoder against the pure-Python
    reference implementation on every genuinely LZRW1-compressed chunk
    in the real corpus -- not just the small hand-built fixtures in
    test_lzrw1.py. This is the same check (originally run as a one-off
    script) that validated the Rust port during development; captured
    here as a permanent regression test instead of something that has to
    be re-derived by hand if either backend ever changes.

    Walks the blob chain and reads each blob's own bounded span (like
    `read_blob_values` does) rather than loading whole files -- this
    corpus has real files up to ~2GB, and most of the wall-clock time in
    an earlier, cruder version of this check was `open().read()` on
    entire files rather than actual decompression.

    Skipped (not failed) if `pygdb._native` isn't built, since there's
    nothing to cross-check against.
    """
    if _native_ext is None:
        pytest.skip("pygdb._native is not built in this environment")

    n_checked = 0
    for path in all_gdb_sample_paths:
        with open(path, "rb") as f:
            header = f.read(128)
            fields = header_fields(header)
            if fields["comp_level"] != DB_COMP_SPEED:
                continue
            page_size = fields["page_size"]
            if page_size is None:
                continue
            for blob in iter_blobs(path):
                f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
                probe = f.read(8)
                if probe != CHUNK_MAGIC:
                    continue  # "bare" blob, not a Speed chunk at all
                f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
                span = blob.n_pages * page_size - COMPRESSED_BLOB_HEADER_SIZE
                raw_span = f.read(span)
                if len(raw_span) < 16:
                    continue
                subtype = struct.unpack_from("<i", raw_span, 8)[0]
                if subtype != DB_COMP_SPEED:
                    continue
                try:
                    chunk = parse_chunk_header(raw_span, 0)
                except LZRW1DecodeError:
                    continue
                if not chunk.is_compressed:
                    continue  # stored-raw -- not a decompression, nothing to cross-check
                py_out = _lzrw1_decompress_py(
                    raw_span, chunk.payload_offset, chunk.decompressed_length
                )
                native_out = bytes(
                    _native_ext.lzrw1_decompress(
                        raw_span, chunk.payload_offset, chunk.decompressed_length
                    )
                )
                assert native_out == py_out, (
                    f"{os.path.basename(path)}: blob_index={blob.blob_index} backend mismatch"
                )
                n_checked += 1

    if n_checked == 0:
        pytest.skip("no genuinely LZRW1-compressed chunks found in the local corpus")


def test_speed_blobs_decode_to_the_size_their_header_declares(all_gdb_sample_paths):
    """
    Regression for multi-chunk DB_COMP_SPEED blobs (docs/spec.md section
    7.3/7.4): a blob is a chain of chunks of at most 16368 decompressed
    bytes each, and the blob header's `+24` field is the total across all
    of them. Decoding only the first chunk -- what this reader used to do
    -- silently truncated every channel longer than 2046 float64 values
    on a line; this corpus has well over a thousand such blobs.

    For every real Speed blob: the decoded length must equal the header's
    declared total exactly. Where `pygdb._native` is built, its decoder
    must also agree with the pure-Python reference on multi-chunk blobs
    (capped, since the pure-Python decoder is slow).
    """
    n_blobs = n_multi = n_cross_checked = 0
    for path in all_gdb_sample_paths:
        with open(path, "rb") as f:
            fields = header_fields(f.read(128))
            page_size = fields["page_size"]
            if fields["comp_level"] != DB_COMP_SPEED or page_size is None:
                continue
            for blob in iter_blobs(path):
                f.seek(blob.offset)
                header = f.read(COMPRESSED_BLOB_HEADER_SIZE)
                raw_span = f.read(
                    blob.n_pages * page_size - COMPRESSED_BLOB_HEADER_SIZE
                )
                if (
                    len(header) < COMPRESSED_BLOB_HEADER_SIZE
                    or raw_span[:8] != CHUNK_MAGIC
                ):
                    continue  # bare blob, not a chunk chain at all
                if (
                    len(raw_span) < 28
                    or struct.unpack_from("<i", raw_span, 8)[0] != DB_COMP_SPEED
                ):
                    continue
                total = struct.unpack_from("<i", header, 24)[0]
                if total <= 0:
                    continue
                out = decode_speed_blob(raw_span, total)
                assert len(out) == total, (
                    f"{os.path.basename(path)}: blob_index={blob.blob_index} decoded "
                    f"{len(out)} byte(s), header declares {total}"
                )
                n_blobs += 1
                if parse_chunk_header(raw_span, 0).decompressed_length < total:
                    n_multi += 1
                    if _native_ext is not None and n_cross_checked < 25:
                        assert bytes(out) == bytes(
                            _decode_speed_blob_py(raw_span, total)
                        ), (
                            f"{os.path.basename(path)}: blob_index={blob.blob_index} backend mismatch"
                        )
                        n_cross_checked += 1

    if n_blobs == 0:
        pytest.skip("no DB_COMP_SPEED chunk chains found in the local corpus")
    assert n_multi > 0, (
        "expected at least one multi-chunk blob in the corpus this regression covers"
    )


def test_zlib_backends_agree_on_every_real_compressed_chunk(all_gdb_sample_paths):
    """
    Cross-checks `pygdb._native.zlib_decompress` (flate2, `zlib-rs`
    backend -- rust/src/lib.rs) against stdlib `zlib.decompressobj()`
    on every real `DB_COMP_SIZE` chunk in the local corpus.

    This test exists because a real, non-obvious finding only turned up
    by running real files through both paths: an earlier version of
    `zlib_decompress` tried to pre-size its output buffer from
    `blob.row_count * width` (the same value the plain-read path
    already trusts for the very same channel), matching the zero-copy
    technique the LZRW1/string paths use -- but `blob.row_count` turned
    out to be unpopulated (0) for every real `DB_COMP_SIZE` blob tried,
    making that guess useless. See `zlib_decompress`'s docstring for
    the design that replaced it (decompress into a growable Rust
    buffer, GIL released, then one final copy into the Python object).
    Captured here as a permanent regression test rather than a one-off
    script, so a future change to either backend can't silently regress
    without this catching it.

    Skipped (not failed) if `pygdb._native` isn't built.
    """
    if _native_ext is None:
        pytest.skip("pygdb._native is not built in this environment")

    n_checked = 0
    for path in all_gdb_sample_paths:
        with open(path, "rb") as f:
            header = f.read(128)
            fields = header_fields(header)
            if fields["comp_level"] != DB_COMP_SIZE:
                continue
            page_size = fields["page_size"]
            if page_size is None:
                continue
            for blob in iter_blobs(path):
                f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
                probe = f.read(8)
                if probe != CHUNK_MAGIC:
                    continue  # "bare" blob, not a chunk-wrapped one at all
                f.seek(blob.offset + COMPRESSED_BLOB_HEADER_SIZE)
                span = blob.n_pages * page_size - COMPRESSED_BLOB_HEADER_SIZE
                raw_span = f.read(span)
                if len(raw_span) < 16:
                    continue
                subtype = struct.unpack_from("<i", raw_span, 8)[0]
                if subtype != DB_COMP_SIZE:
                    continue
                payload = raw_span[16:]
                try:
                    stdlib_out = zlib.decompressobj().decompress(payload)
                except zlib.error:
                    continue  # corrupt/truncated -- nothing to cross-check
                native_out = bytes(_native_ext.zlib_decompress(payload))
                assert native_out == stdlib_out, (
                    f"{os.path.basename(path)}: blob_index={blob.blob_index} backend mismatch"
                )
                n_checked += 1

    if n_checked == 0:
        pytest.skip(
            "no genuinely DB_COMP_SIZE-compressed chunks found in the local corpus"
        )


def test_string_decode_backends_agree_on_every_real_string_channel(
    all_gdb_sample_paths,
):
    """
    Cross-checks pygdb._native's `decode_fixed_width_strings_ucs4`
    against the pure-Python reference on every real string-typed channel
    with data in the corpus -- the same kind of permanent regression
    coverage as the LZRW1 backend-parity check above, for the other real
    CPU-bound hot path profiling found (see rust/src/lib.rs's module
    doc). The native function returns a flat UCS-4 buffer rather than a
    list of str (see its docstring for why) -- reinterpret it the same
    way `_decode_numeric_or_string` does before comparing. Skipped (not
    failed) if `pygdb._native` isn't built.
    """
    from pygdb.gdb_reader import _element_width
    from pygdb.gdb_reader import _native_ext as gdb_reader_native_ext

    if gdb_reader_native_ext is None:
        pytest.skip("pygdb._native is not built in this environment")

    n_checked = 0
    for path in all_gdb_sample_paths:
        db = GDB(path)
        string_channels = [c for c in db.channels if c.is_string]
        if not string_channels:
            continue
        index = db._ensure_blob_index()
        for c in string_channels:
            width = _element_width(c)
            for line in db.lines:
                blob = index.get((line.index, c.index))
                if blob is None or blob.row_count is None or blob.row_count < 0:
                    continue
                with open(path, "rb") as f:
                    f.seek(blob.data_offset)
                    raw = f.read(blob.row_count * width)
                n = len(raw) // width
                if n == 0:
                    continue
                max_len, ucs4 = gdb_reader_native_ext.decode_fixed_width_strings_ucs4(
                    raw, width, n
                )
                if max_len == 0:
                    # Every record is empty, and numpy has no zero-width string
                    # dtype (the reader sizes this case as `<U1`).
                    native_out = [""] * n
                else:
                    native_out = list(np.frombuffer(ucs4, dtype=f"<U{max_len}"))
                py_out = [
                    raw[i * width : (i + 1) * width]
                    .split(b"\x00")[0]
                    .decode("ascii", errors="replace")
                    for i in range(n)
                ]
                assert native_out == py_out, (
                    f"{os.path.basename(path)}: channel {c.name!r} line {line.name!r} backend mismatch"
                )
                n_checked += 1

    if n_checked == 0:
        pytest.skip("no real string channels with data found in the local corpus")


def test_grd_compressed_matches_uncompressed_twin(samples_dir):
    """
    `samples/loop3d_grd_test/` holds a real compressed .grd and a real
    uncompressed .grd of the same grid (see grd_reader.py's module
    docstring and docs/provenance/notes.md section 4 for how this pair
    established the block layout in the first place). Cross-checking
    them against each other here also exercises
    `pygdb._native.decompress_grd_blocks` end-to-end on real,
    multi-block compressed data -- not just the small synthetic
    fixtures in test_grd_reader.py.
    """
    compressed_path = os.path.join(
        samples_dir, "loop3d_grd_test", "test_compressed.grd"
    )
    uncompressed_path = os.path.join(
        samples_dir, "loop3d_grd_test", "test_uncompressed.grd"
    )
    if not (os.path.exists(compressed_path) and os.path.exists(uncompressed_path)):
        pytest.skip("loop3d_grd_test/ pair not present locally")

    header_c, values_c = read_grd(compressed_path)
    header_u, values_u = read_grd(uncompressed_path)

    assert header_c.is_compressed and not header_u.is_compressed
    assert (header_c.shape_e, header_c.shape_v) == (header_u.shape_e, header_u.shape_v)
    assert list(values_c) == list(values_u)


def test_exact_line_table_matches_the_heuristic_plus_calibration_on_every_real_file(
    all_gdb_sample_paths,
):
    """
    The exact position (`channel table - 24 - lines_max * 128`) must agree
    with what the older heuristic + blob-chain calibration produced: every
    real file's lines (name and index), including the 1991 file whose slot 0
    made the heuristic start one slot late.
    """
    from pygdb.gdb_reader import _read_lines

    for path in all_gdb_sample_paths:
        lines, exact = _read_lines(path)
        assert exact, f"{_basename(path)}: exact line-table position was not used"
        db = GDB(path)
        assert [(l.name, l.index) for l in db.lines] == [
            (l.name, l.index) for l in lines
        ]


def _unlisted_blobs_are_freed(path):
    """
    docs/spec.md section 2.2: every chain blob that no data or registry
    directory slot references is on the free list (the `cache` slots),
    and the pages of any that are not add up to header word 116.
    Returns `(orphan count, free-listed count, unlisted pages, word 116)`.
    """
    with open(path, "rb") as f:
        header = f.read(4096)
    fields = header_fields(header)
    page_size, index_slots = fields["page_size"], fields["index_slots"]
    free_start = struct.unpack_from("<i", header, 60)[0]
    word116 = struct.unpack_from("<i", header, 116)[0]
    with open(path, "rb") as f:
        f.seek(280)
        raw = f.read(6 * index_slots)
    words = [struct.unpack_from("<IH", raw, 6 * s) for s in range(index_slots)]
    live = {w & 0x0FFFFFFF for w, _n in words[:free_start] if w >> 28 in (0x8, 0xC)}
    free = {w & 0x0FFFFFFF for w, _n in words[free_start:] if w >> 28 in (0x8, 0xC)}
    first = struct.unpack_from("<i", header, 108)[0] * page_size
    orphans = [
        b for b in iter_blobs(path) if (b.offset - first) // page_size not in live
    ]
    listed = [b for b in orphans if (b.offset - first) // page_size in free]
    unlisted_pages = sum(
        b.n_pages for b in orphans if (b.offset - first) // page_size not in free
    )
    return len(orphans), len(listed), unlisted_pages, word116


def _was_resized(path):
    """
    docs/spec.md section 2.2: a database whose tables were resized keeps
    its old administrative objects (blob class 100, docs/spec.md section
    6.3) at blob indexes inside the *new* data range, and leaves blobs
    that neither the directory nor the free list references. Such a file
    is exempt from the free-list / word-116 bookkeeping rules.
    """
    with open(path, "rb") as f:
        header = f.read(4096)
        data_slots = header_fields(header)["data_slots"]
        for blob in iter_blobs(path):
            if blob.blob_index < data_slots:
                f.seek(blob.offset + 20)
                if struct.unpack("<i", f.read(4))[0] == 100:
                    return True
    return False


def test_blob_directory_lists_every_real_blob_except_known_unlisted_channels(
    all_gdb_sample_paths,
):
    """
    Where a file has a blob directory, every entry that exists passes the
    strict check and no duplicated pair is left unresolved. Blobs the
    directory does not list (two whole channels of `SAMAGEM_CDI`, 13
    single-line channels of `afgrav.gdb`) are freed blobs: they are on the
    free list, or counted by header word 116 when the list is full
    (docs/spec.md section 2.2) -- except in a resized database.
    """
    import warnings

    from pygdb import GDBParseWarning

    for path in all_gdb_sample_paths:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            db = GDB(path)
            db._ensure_blob_index()
        messages = [
            str(w.message) for w in caught if issubclass(w.category, GDBParseWarning)
        ]
        assert not any("does not point at a blob" in m for m in messages), (
            f"{_basename(path)}: {messages}"
        )
        assert not any("no blob directory" in m for m in messages), (
            f"{_basename(path)}: {messages}"
        )
        skipped = [
            m for m in messages if "(line, channel) blob(s)" in m and "skipped" in m
        ]
        if _basename(path) == "SAMAGEM_CDI.gdb":
            assert (
                len(skipped) == 1
                and "'CVG_GSCLevel' (291)" in skipped[0]
                and "'mag_gsclevel' (291)" in skipped[0]
            )
        if skipped and not _was_resized(path):
            orphans, listed, unlisted_pages, word116 = _unlisted_blobs_are_freed(path)
            assert listed == orphans or unlisted_pages == word116, (
                f"{_basename(path)}: {orphans} orphaned blob(s), {listed} on the free list, "
                f"{unlisted_pages} unlisted page(s) vs word 116 = {word116}"
            )


def test_header_word_116_counts_orphans_missing_from_the_free_list(
    all_gdb_sample_paths,
):
    """
    Regression for docs/spec.md section 2 (word 116, `DB_INFO_LOST_SIZE`):
    exact on every corpus file that was not resized, including five with a
    full free list (`SAMAGEM_CDI` 26,966, `Magnetic_Data` 26,
    `long_valley_ed` 1,148, `Brunt_mag_2017` 354). The one resized file
    (OpenEI BRIDGE `GP_Master_Gravity_11082023.gdb`) keeps unreferenced
    leftovers the counter does not include. GSQ `Rad_1098.gdb` is the one
    unexplained case: it counts 5 lost pages but has no unlisted blob.
    Two Quebec SIGEOM single-line databases (`GM75247_2024_L-0`,
    `GM75247_2025_L2200E`) are the reverse: word 116 is 0 although 755 and
    2,170 pages of blobs sit unreferenced after the last live blob. Those
    blobs belong to line slots the file's one line is not in.
    """
    unexplained = {
        "Rad_1098.gdb": (0, 5),
        "GM75247_2024_L-0.gdb": (755, 0),
        "GM75247_2025_L2200E.gdb": (2170, 0),
    }
    resized = []
    for path in all_gdb_sample_paths:
        if _was_resized(path):
            resized.append(_basename(path))
            continue
        _orphans, _listed, unlisted_pages, word116 = _unlisted_blobs_are_freed(path)
        expected = unexplained.get(_basename(path), (word116, word116))
        assert (unlisted_pages, word116) == expected, (
            f"{_basename(path)}: {unlisted_pages} vs {word116}"
        )
    assert set(resized) <= {"GP_Master_Gravity_11082023.gdb", "DB_804.gdb"}, resized


def test_a_file_with_non_blob_pages_in_the_blob_region_reads(samples_dir):
    """
    OpenEI BRIDGE `GP_Master_Gravity_11082023.gdb` (docs/spec.md section
    6.2): one page of leftover data at the start of the blob region and 96
    all-zero pages later. The chain walk used to stop at the first page and
    return no blobs, and the directory lookup measured start pages from the
    first blob walked instead of the region start.
    """
    import warnings

    path = os.path.join(
        samples_dir, "openei_bridge_2024", "GP_Master_Gravity_11082023.gdb"
    )
    if not os.path.exists(path):
        pytest.skip("GP_Master_Gravity_11082023.gdb not present locally")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db = GDB(path)
        line = db.line_names[0]
        channels = db.channels_on_line(line)
        rows = len(db.read(line, channels[0]))
    messages = [str(w.message) for w in caught]
    assert len(channels) == 72 and rows == 124
    assert any("skipped 97 page(s)" in m for m in messages)
    assert not any("does not point at a blob" in m for m in messages)


def test_fiducial_pair_decodes_on_every_modern_data_blob(all_gdb_sample_paths):
    """
    Every compressed data blob, and every plain one whose `+44` is a
    `GS_*` type code, carries a finite fiducial start and a positive,
    finite increment (docs/spec.md sections 6.3 and 7.4). An older file
    whose plain-blob tail isn't this layout may give None; that is
    allowed, and counted rather than asserted.
    """
    from pygdb.gdb_reader import GS_TYPE_NAMES

    failures = []
    for path in all_gdb_sample_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            blobs = db._ensure_blob_index().values()
        for blob in blobs:
            modern = blob.reserved_200 == 202 or (
                blob.reserved_200 == 200
                and (
                    blob.gs_type_code in GS_TYPE_NAMES or -256 <= blob.gs_type_code < 0
                )
            )
            # An empty plain blob (row_count 0) holds the dummy pair (-1e32,
            # -1e32), which correctly reads as None. (A compressed blob's
            # row_count field is the increment's low half, so it can't be used.)
            empty = blob.reserved_200 == 200 and blob.row_count == 0
            if modern and not empty and not blob.fid_unset and blob.fid_start is None:
                failures.append(
                    f"{_basename(path)}: blob_index {blob.blob_index} "
                    f"(class {blob.reserved_200}) has no usable fiducial pair"
                )
    assert not failures, "\n".join(failures[:20])


def _line_fiducial_range(db, line):
    """Lowest first and highest last fiducial over the line's channels."""
    first = last = None
    for channel in db.channel_names:
        try:
            start, step = db.fiducial(line.name, channel)
            n = len(db.read(line.name, channel))
        except Exception:  # noqa: BLE001, S112 -- a channel with no data on this line
            continue
        if n == 0:
            continue
        first = start if first is None else min(first, start)
        end = start + (n - 1) * step
        last = end if last is None else max(last, end)
    return first, last


@pytest.mark.parametrize(
    "name, exact",
    [("North_Sheet.gdb", True), ("Database_final.gdb", False)],
)
def test_line_start_and_end_fiducials_bound_the_data(samples_dir, name, exact):
    """True `+108` and `+116` of a line record, its map clip start and end
    (notes 6.3j): equal to the line's first and last fiducial in one file and
    around them in another."""
    path = os.path.join(samples_dir, "Other_Agencies", name)
    if not os.path.exists(path):
        pytest.skip(f"{name} not in samples/Other_Agencies")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        db = GDB(path)
        with open(path, "rb") as f:
            data = f.read()
        checked = 0
        for line in db.lines:
            if line.category_code != 100:
                continue
            start, end = struct.unpack_from("<dd", data, line.offset + 32 + 108)
            first, last = _line_fiducial_range(db, line)
            if first is None:
                continue
            if exact:
                assert (start, end) == (first, last), line.name
            else:
                assert start <= first and last <= end, line.name
            checked += 1
    assert checked > 40


def test_base_trend_and_group_lines_in_other_agency_files(samples_dir):
    """Line types 1 (`B99`) and 4 (`R` lines) and a group line's class name at
    `+84` (notes 6.3j)."""
    expected = {
        "Albion Downs North Final Gravity.gdb": ("B99", 1),
        "Kulyk_Lake-CET_PS_THRESH_SKEL.gdb": ("R1", 4),
        "GT801_Axis_Final_rev.gdb": ("R0", 4),
    }
    found = 0
    for name, (line_name, line_type) in expected.items():
        path = os.path.join(samples_dir, "Other_Agencies", name)
        if not os.path.exists(path):
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            with open(path, "rb") as f:
                data = f.read()
        (line,) = [r for r in db.lines if r.name == line_name]
        assert struct.unpack_from("<i", data, line.offset + 32 + 96)[0] == line_type
        found += 1
    path = os.path.join(samples_dir, "Other_Agencies", "Addtional Area.gdb")
    if os.path.exists(path):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            with open(path, "rb") as f:
                data = f.read()
        (group,) = [r for r in db.lines if r.category_code == 200]
        assert data[group.offset + 32 + 84 :].startswith(b"Addtional_Area\x00")
        found += 1
    if not found:
        pytest.skip("samples/Other_Agencies not present")


def test_populated_extension_lists_in_saskatchewan_files(samples_dir):
    """The 194- and 267-byte populated `Database Extension Objects` lists
    open without a notice, and the 267-byte form is the same two members
    (notes 6.3j)."""
    expected = {
        "Wollaston North - Grid A.gdb": 194,
        "Wollaston North - Grid B.gdb": 194,
        "Riou Lake Pole-pole1.gdb": 267,
        "munroe_Resistivity.gdb": 267,
    }
    found = 0
    for name, length in expected.items():
        path = os.path.join(samples_dir, "Other_Agencies", name)
        if not os.path.exists(path):
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            objects = registry._live_admin_objects(path)
            symbols = read_blob_symbols(path)
        (obj,) = [
            o
            for slot, o in objects.items()
            if o[44:48] == b"EXT\x00"
            and symbols.get(slot) == "Database Extension Objects"
        ]
        assert struct.unpack_from("<i", obj, 24)[0] == length
        payload = obj[28 : 28 + length]
        second = (126, 158) if length == 194 else (199, 231)
        assert payload[8:12] == payload[40:44]
        assert payload[second[0] : second[0] + 4] == payload[second[1] : second[1] + 4]
        assert b"LFDBEXT" in payload and b"LDEX" in payload
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            GDB(path).close()
        assert not [w for w in caught if "unseen" in str(w.category).lower()]
        found += 1
    if not found:
        pytest.skip("samples/Other_Agencies not present")


def test_quebec_sigeom_files(samples_dir):
    """The Quebec IP databases carry the 267-byte extension list with zero ids,
    and the magnetic one is the first 2,048-byte-page file, a compressed one
    with a Lambert projection (notes 6.3j, 6.5g)."""
    folder = os.path.join(samples_dir, "Quebec_SIGEOM")
    ip = os.path.join(folder, "GM75247_2024_L-1600E.gdb")
    mag = os.path.join(folder, "GM75253_Mag_OML_BL6.gdb")
    if not (os.path.exists(ip) and os.path.exists(mag)):
        pytest.skip("samples/Quebec_SIGEOM not present")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        GDB(ip).close()
        objects = registry._live_admin_objects(ip)
        symbols = read_blob_symbols(ip)
    assert not [w for w in caught if "unseen" in str(w.category).lower()]
    (obj,) = [
        o
        for slot, o in objects.items()
        if o[44:48] == b"EXT\x00" and symbols.get(slot) == "Database Extension Objects"
    ]
    assert struct.unpack_from("<i", obj, 24)[0] == 267
    assert obj[28:][8:12] == bytes(4)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        db = GDB(mag)
        assert db.page_size == 2048
        values = db.read(db.lines[0].name, db.channel_names[3])
        assert len(values) > 0
        db.close()
        projections = find_projection_parameters(mag)
    lambert = projections["NAD83 / Quebec Lambert"]
    assert lambert.method_code == 3
    assert lambert.parameters == (60.0, 46.0, 44.0, -68.5, None, 0.0, 0.0, None)


def test_size_codec_streams_are_stock_zlib_level_1(all_gdb_sample_paths):
    """
    docs/spec.md section 7: every `DB_COMP_SIZE` stream in a `comp_level` 2
    file (362 blobs in seven files) begins `78 01` and is byte-identical to
    stock zlib level 1 on its decompressed bytes. The two `comp_level` 3
    files (`EMFlow*_Miller`) are not: they begin `78 9c`.
    """
    from pygdb.gdb_reader import iter_blobs

    checked = 0
    for path in all_gdb_sample_paths:
        with open(path, "rb") as f:
            header = header_fields(f.read(4096))
            if header["comp_level"] != 2:
                continue
            page_size = header["page_size"]
            for blob in list(iter_blobs(path))[:200]:
                if blob.reserved_200 != 202:
                    continue
                f.seek(blob.offset + 56)
                span = f.read(blob.n_pages * page_size - 56)
                d = zlib.decompressobj()
                raw = d.decompress(span[16:])
                stored = span[16 : len(span) - len(d.unused_data)]
                level1 = zlib.compressobj(1)
                assert level1.compress(raw) + level1.flush() == stored, (
                    f"{_basename(path)} blob {blob.blob_index}"
                )
                checked += 1
    if not checked:
        pytest.skip("no comp_level 2 sample with compressed blobs")


def test_comp_level_3_files_decode_and_warn_once(samples_dir):
    """
    The two Saskatchewan `EMFlow*_Miller` files declare `comp_level` 3, and
    every compressed blob carries the `DB_COMP_SIZE` chunk subtype. They
    decode to logical values (`Line` equal to the line, `FID` increasing), and
    the subtype/level disagreement is said once per file, not per blob.
    """
    from pygdb.gdb_reader import _SUBTYPE_MISMATCH_WARNED

    path = os.path.join(samples_dir, "Other_Agencies", "EMFlowZ_Miller.gdb")
    if not os.path.exists(path):
        pytest.skip("EMFlowZ_Miller.gdb not present locally")
    _SUBTYPE_MISMATCH_WARNED.clear()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db = GDB(path)
        for line in db.line_names[:10]:
            fid = np.asarray(db.read(line, "FID"), float)
            assert np.all(np.diff(fid) > 0)
            assert np.all(
                np.asarray(db.read(line, "Line"), float) == fid * 0 + float(line[1:])
            )
    assert len([w for w in caught if "disagrees" in str(w.message)]) == 1


def test_compression_cutoff_notice_is_silent_on_the_corpus(all_gdb_sample_paths):
    """
    No sample file has a blob that narrows the plain/compressed cutoff
    (`unseen.COMPRESSION_BRACKETS`), over 96 files with compressed blobs.
    """
    from pygdb import unseen

    for path in all_gdb_sample_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            db = GDB(path)
            blobs = list(db._ensure_blob_index().values())
            findings = unseen._find_cutoff(path, blobs, db.page_size)
            db.close()
        assert findings == [], f"{_basename(path)}: {findings[0].evidence}"
