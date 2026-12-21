"""
`scripts/scan_remote_gdb.py`: the coverage and skipped-blob reporting, run
against a synthetic file served from memory (no network).
"""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path

import pytest
from helpers import ChannelSpec, LineSpec, build_real_layout_gdb_bytes

from pygdb import gdb_reader
from pygdb.gdb_reader import BLOB_MAGIC

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scan_remote_gdb.py"
PAGE_SIZE = 512
BLOBS_MAX = 4
CHANNELS = [ChannelSpec("mag", dtype_code=5), ChannelSpec("Easting", dtype_code=5)]
LINES = [LineSpec("L10", data={"mag": [1.0, 2.0], "Easting": [3.0, 4.0]})]
DATA_SLOTS = (len(LINES) + 1) * len(CHANNELS)

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="scripts/ not present")


@pytest.fixture(scope="module")
def scanner():
    spec = importlib.util.spec_from_file_location("scan_remote_gdb", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _admin_blob(blob_index: int) -> bytes:
    blob = bytearray(PAGE_SIZE)
    blob[0:4] = BLOB_MAGIC
    struct.pack_into("<iii", blob, 4, 1, 1, blob_index)
    blob[44:48] = b"REG\x00"
    return bytes(blob)


@pytest.fixture
def served(scanner, monkeypatch):
    """A real-layout file with one live administrative blob, served from
    memory through the script's own range-fetch function."""
    data = build_real_layout_gdb_bytes(
        CHANNELS,
        LINES,
        page_size=PAGE_SIZE,
        blobs_max=BLOBS_MAX,
        blob_symbols={0: "obj0"},
        admin_blobs=[_admin_blob(DATA_SLOTS)],
    )

    # The helper leaves the administrative slots of the directory empty: make
    # the one blob live, as a real file does (docs/spec.md section 2.2).
    blob_start = gdb_reader.blob_region_start(data[:512])
    rel_page = (len(data) - PAGE_SIZE - blob_start) // PAGE_SIZE
    data = bytearray(data)
    struct.pack_into("<IH", data, 280 + 6 * DATA_SLOTS, 0x80000000 | rel_page, 1)
    data = bytes(data)

    def fake_range(url, start, end_inclusive, timeout):
        return data[start : end_inclusive + 1], len(data)

    monkeypatch.setattr(scanner, "_http_range", fake_range)
    return data


def test_small_file_is_scanned_in_full(scanner, served):
    res = scanner.scan_remote_gdb("mem://x.gdb")
    assert res["scan_status"] == "ok"
    assert res["coverage"] == "full"
    assert res["admin_skipped"] == ""
    assert "PARTIAL_SCAN" not in res["wishlist_tags"]


def test_large_file_says_that_only_the_admin_blobs_were_checked(scanner, served):
    res = scanner.scan_remote_gdb("mem://x.gdb", full_threshold=0)
    assert res["scan_status"] == "ok"
    assert res["coverage"] == "admin_only"
    assert res["n_admin_blobs"] == 1
    assert res["admin_skipped"] == ""
    assert "PARTIAL_SCAN(admin_only)" in res["wishlist_tags"]


def test_admin_blob_over_the_byte_budget_is_reported_not_dropped(scanner, served):
    res = scanner.scan_remote_gdb("mem://x.gdb", full_threshold=0, max_admin_bytes=0)
    assert res["scan_status"] == "ok"
    assert res["coverage"] == "admin_incomplete"
    assert res["n_admin_blobs"] == 0
    assert res["admin_skipped"] == "over_budget(slot 0)"
    assert "PARTIAL_SCAN(admin_incomplete)" in res["wishlist_tags"]


def test_admin_blob_without_the_blob_magic_is_reported(scanner, served, monkeypatch):
    data = bytearray(served)
    at = data.rfind(BLOB_MAGIC)
    data[at : at + 4] = b"\x00\x00\x00\x00"
    served_bad = bytes(data)
    monkeypatch.setattr(
        scanner,
        "_http_range",
        lambda url, start, end, timeout: (served_bad[start : end + 1], len(served_bad)),
    )
    res = scanner.scan_remote_gdb("mem://x.gdb", full_threshold=0)
    assert res["coverage"] == "admin_incomplete"
    assert res["admin_skipped"].startswith("bad_blob(slot ")
