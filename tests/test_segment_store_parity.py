"""The prebuilt Segments store shows exactly what the tab showed before it.

Golden files (tests/fixtures/segment_golden/<TICKER>.pkl.gz) were written on
2026-12-06 by the previous code path (live build, every cache off) for 27
companies: retailers with Annual + Quarterly segments, an EDGAR-only company
(RKT), one with rows but no segments (SKX) and two non-SEC ones (0700, ABBN).
For each, the store's answer to every call the page makes must be identical.
A company whose filing rows changed since then (data version differs) is
skipped: its golden output is out of date, not wrong.
"""

import gzip
import pickle
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "app"))
GOLDEN = sorted((REPO / "tests" / "fixtures" / "segment_golden").glob("*.pkl.gz"))

pytestmark = pytest.mark.db


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    import utils.materialize as mat
    from data import segment_store
    folder = str(tmp_path_factory.mktemp("segment_store"))
    old = mat._cache_dir
    mat._cache_dir = lambda: folder
    segment_store._STATE["started"] = True        # build here, no background threads
    yield segment_store
    mat._cache_dir = old
    segment_store._MEM.clear()


@pytest.mark.parametrize("path", GOLDEN, ids=[p.name.split(".")[0] for p in GOLDEN])
def test_store_matches_the_previous_tab_output(store, path):
    from data.repository import SegmentDataRepository as Seg
    golden = pickle.loads(gzip.decompress(path.read_bytes()))
    ticker = path.name.split(".")[0]
    bundle = store._build_and_save(ticker, "parity")
    if bundle["version"] != golden["version"]:
        pytest.skip(f"{ticker}: filing rows changed since the golden run")
    assert Seg.has_quarterly_segment_data(ticker) == golden["has_quarterly"]
    for period in ("annual", "quarterly"):
        want = golden[period]
        assert Seg.get_date_range(ticker, period) == tuple(want["range"])
        assert Seg.get_available_dates(ticker, period) == want["dates"]
        assert Seg.full_segment_tables(ticker, period) == want["full"]
        if want["page_range"]:
            start, end = want["page_range"]
            assert Seg.get_segment_data(ticker, start, end, period) == want["page"]
