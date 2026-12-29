"""
Integration tests for the voxel reader against real files in `samples/`.

Skipped (not failed) when no `.geosoft_voxel` / `.geosoft_vectorvoxel` file is
present locally. The public deliveries these files come from are listed, with
URLs, in docs/provenance/notes.md section 14.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import numpy as np
import numpy.testing as npt
import pytest

from pygdb.voxel_reader import read_voxel

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


def _voxel_paths() -> list[Path]:
    if not SAMPLES_DIR.is_dir():
        return []
    return sorted(
        p
        for p in SAMPLES_DIR.rglob("*")
        if p.suffix in (".geosoft_voxel", ".geosoft_vectorvoxel")
    )


@pytest.fixture(scope="module")
def voxel_paths():
    paths = _voxel_paths()
    if not paths:
        pytest.skip("no .geosoft_voxel / .geosoft_vectorvoxel files in samples/")
    return paths


def _magnitude(values: np.ndarray) -> np.ndarray:
    return np.sqrt((values**2).sum(axis=-1)) if values.ndim == 4 else values


def test_every_real_voxel_reads_without_warnings(voxel_paths):
    for path in voxel_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            data = read_voxel(path)
        assert data.values.shape[:3] == (
            data.header.nx,
            data.header.ny,
            data.header.nz,
        ), path


def test_voxinfo_stats_are_parsed_and_match_the_data(voxel_paths):
    """
    The `ST` group's tag is the bytes `ST  ` on disk. A reader that looks for
    the byte-reversed `  TS` finds no stats on any real file, and synthetic
    fixtures built with the same mistake still pass, so this needs real files.
    """
    full_match = 0
    for path in voxel_paths:
        data = read_voxel(path)
        assert data.stats is not None, f"no stats parsed from {path.name}"
        st = data.stats
        mag = _magnitude(data.values)
        ok = np.isfinite(mag)
        assert st.valid_count == int(ok.sum()), path
        assert st.valid_count + st.dummy_count == int(np.prod(data.values.shape[:3]))
        npt.assert_allclose(mag[ok].max(), st.maximum, rtol=1e-5, atol=1e-6)
        shifted = float((mag[ok].astype("f8") - st.shift).sum())
        if np.isclose(mag[ok].min(), st.minimum, rtol=1e-5, atol=1e-6) and np.isclose(
            shifted, st.sum_shifted, rtol=1e-4, atol=1e-3
        ):
            full_match += 1
    # Seven Chalice voxi result files store a minimum of 0.0 and a sum that
    # disagree with their data (the counts and maximum still match), so the
    # minimum and sum are not asserted for every file.
    assert full_match >= len(voxel_paths) - 7
