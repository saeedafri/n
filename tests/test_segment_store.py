"""Segments store: pages read prebuilt files only, builds run for changed companies
only, new rows are picked up per company, failures never replace a stored copy."""

import sys
import time
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "app"))

import utils.materialize as mat  # noqa: E402
from data import segment_store as store  # noqa: E402
from data.repository import SegmentDataRepository as Seg  # noqa: E402
import data.repository as repo_module  # noqa: E402

TABLES = {"years": [2023, 2024], "period_dates": {2023: date(2024, 2, 3), 2024: date(2025, 2, 1)},
          "business_segments": {"Revenues": {"Stores": {2023: 10.0, 2024: 12.0}}},
          "geo_segments": {}, "source": "db"}


def bundle(version="7:100", rules="r1", has_quarterly=True):
    return {"rules": rules, "version": version, "built": 1.0, "has_quarterly": has_quarterly,
            "annual": {"tables": TABLES, "dates": [date(2024, 1, 31), date(2025, 1, 31)]},
            "quarterly": {"tables": dict(store.NO_QUARTERLY), "dates": [date(2024, 5, 4)]}}


@pytest.fixture(autouse=True)
def clean_store(monkeypatch, tmp_path):
    monkeypatch.setattr(mat, "_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(store, "rules", lambda: "r1")
    monkeypatch.setitem(store._STATE, "started", True)       # no threads in tests
    monkeypatch.setitem(store._STATE, "busy", None)
    store._MEM.clear()
    store._WANT.clear()
    store._FAILED.clear()
    yield
    store._MEM.clear()
    store._WANT.clear()
    store._FAILED.clear()


def no_database(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a page read must not query the database")
    for name in ("execute_query_readonly", "execute_query_readonly_raising", "fetch_one"):
        monkeypatch.setattr(repo_module.db_manager, name, refuse)


def test_page_reads_come_from_the_stored_file_without_the_database(monkeypatch):
    store._save("M", bundle())
    store._MEM.clear()                                         # force the disk read
    no_database(monkeypatch)
    assert Seg.has_quarterly_segment_data("M") is True
    assert Seg.get_available_dates("M") == [date(2024, 1, 31), date(2025, 1, 31)]
    assert Seg.get_date_range("M") == (date(2024, 1, 31), date(2025, 1, 31))
    assert Seg.get_date_range("M", "quarterly") == (date(2024, 5, 4), date(2024, 5, 4))
    cut = Seg.get_segment_data("M", date(2024, 6, 1), date(2025, 6, 1))
    assert cut["years"] == [2024]
    assert cut["business_segments"] == {"Revenues": {"Stores": {2024: 12.0}}}
    assert store._WANT == {}                                   # current: nothing queued


def test_a_company_with_nothing_stored_is_queued_first_and_reads_pending(monkeypatch):
    no_database(monkeypatch)
    assert Seg.full_segment_tables("NEW")["pending"] is True
    assert Seg.get_date_range("NEW") == (None, None)
    assert Seg.has_quarterly_segment_data("NEW") is False
    assert store._WANT["NEW"][0] == store.VIEWER
    assert store.status("NEW") == "building"


def test_a_copy_built_under_older_rules_is_served_and_rebuilt(monkeypatch):
    store._save("M", bundle(rules="old"))
    no_database(monkeypatch)
    assert Seg.get_available_dates("M")                        # served at once
    assert store._WANT["M"][0] == store.VIEWER


def test_only_missing_old_or_changed_companies_are_rebuilt(monkeypatch):
    store._save("SAME", bundle(version="1:1"))
    store._save("MOVED", bundle(version="1:1"))
    store._save("OLDRULES", bundle(version="1:1", rules="old"))
    versions = {"SAME": "1:1", "MOVED": "2:5", "OLDRULES": "1:1", "MISSING": "3:3"}
    monkeypatch.setattr(Seg, "current_data_version", staticmethod(lambda t: versions[t]))
    monkeypatch.setattr(store.time, "sleep", lambda s: None)
    assert list(store.stale_tickers(["SAME", "MOVED", "OLDRULES", "MISSING"])) == \
        ["MOVED", "OLDRULES", "MISSING"]


def test_new_rows_queue_exactly_those_companies_after_they_settle(monkeypatch):
    monkeypatch.setitem(store._STATE, "watermark", 100)
    monkeypatch.setattr(store, "_max_id", lambda: 250)
    seen = {}

    def query(sql, params):
        seen.update(params)
        return [{"ticker": "M"}, {"ticker": "WMT"}, {"ticker": "x'; DROP"}]
    monkeypatch.setattr(repo_module.db_manager, "execute_query_readonly_raising", query)
    before = time.monotonic()
    store._on_rows_written({"coreiq_filing_metrics_v5"})
    assert seen == {"low": 100, "high": 250}
    assert sorted(store._WANT) == ["M", "WMT"]
    assert all(p == store.CHANGED and d >= before + store.SETTLE_S - 1 for p, d in store._WANT.values())
    assert store._STATE["watermark"] == 250
    first_due = store._WANT["M"][1]
    store.request("M", store.CHANGED, delay=store.SETTLE_S + 5)  # more rows arrived: wait for them
    assert store._WANT["M"][1] > first_due
    store._on_rows_written(None)                                 # no new ids: nothing more
    assert sorted(store._WANT) == ["M", "WMT"]


def test_a_viewer_jumps_ahead_of_the_sweep():
    store.request("AAA", store.SWEEP)
    store.request("BBB", store.SWEEP)
    store.request("ZZZ", store.VIEWER)
    assert store._next() == ("ZZZ", store.VIEWER)
    assert store._next() == ("AAA", store.SWEEP)


def test_a_failed_build_never_replaces_the_stored_copy(monkeypatch):
    store._save("M", bundle(version="1:1"))
    monkeypatch.setattr(store, "build", lambda t: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        store._build_and_save("M", "test")
    store._MEM.clear()
    assert store.read("M")["version"] == "1:1"


def test_failed_with_nothing_stored_reports_failed_not_building():
    store._FAILED["NEW"] = time.monotonic()
    assert store.status("NEW") == "failed"


def test_build_takes_dates_before_the_builders_touch_the_rows(monkeypatch):
    annual_rows = [{"report_fiscal_year": 2024, "period_end": date(2025, 2, 1)}]
    q_rows = [{"period_end": date(2009, 5, 2)}, {"period_end": date(2024, 5, 4)},
              {"period_end": date(2024, 5, 4)}]

    def builder_that_edits(ticker, rows, *a, **k):
        rows.clear()
        return dict(TABLES)
    monkeypatch.setattr(Seg, "current_data_version", staticmethod(lambda t: "9:9"))
    monkeypatch.setattr(Seg, "_query_all_db_rows", staticmethod(lambda t, raising=False: list(annual_rows)))
    monkeypatch.setattr(Seg, "_fetch_all_db_rows_quarterly",
                        staticmethod(lambda t, s, e, raising=False: list(q_rows)))
    monkeypatch.setattr(Seg, "_fiscal_year_ends", staticmethod(lambda rows: {r["report_fiscal_year"] for r in rows}))
    monkeypatch.setattr(Seg, "_fye_month", staticmethod(lambda t: 1))
    monkeypatch.setattr(Seg, "_build_segment_tables_from_rows", staticmethod(builder_that_edits))
    monkeypatch.setattr(Seg, "_build_segment_tables_quarterly",
                        staticmethod(lambda t, s, e, rows=None: builder_that_edits(t, rows)))
    b = store.build("M")
    assert b["version"] == "9:9" and b["rules"] == "r1"
    assert b["annual"]["dates"] == [date(2024, 1, 31)]
    assert b["quarterly"]["dates"] == [date(2024, 5, 4)]       # 2009 is outside the pickers
    assert b["has_quarterly"] is True


def test_no_rows_anywhere_stores_the_tabs_empty_answer(monkeypatch):
    monkeypatch.setattr(Seg, "current_data_version", staticmethod(lambda t: "None:0"))
    monkeypatch.setattr(Seg, "_query_all_db_rows", staticmethod(lambda t, raising=False: []))
    monkeypatch.setattr(Seg, "_fetch_all_db_rows_quarterly", staticmethod(lambda *a, **k: []))
    monkeypatch.setattr(Seg, "_fetch_from_edgartools", staticmethod(lambda t: None))
    monkeypatch.setattr(Seg, "_fye_month", staticmethod(lambda t: None))
    b = store.build("0700")
    assert b["annual"] == {"tables": store.NO_ANNUAL, "dates": []}
    assert b["quarterly"] == {"tables": store.NO_QUARTERLY, "dates": []}
    assert b["has_quarterly"] is False


def test_quarterly_rows_keep_each_quarters_query_order_and_raise_on_errors(monkeypatch):
    """One query per quarter on purpose: tied rows keep that query's order (the
    builder keeps the first), which is what the tab has always shown."""
    def query(sql, params):
        if "DISTINCT period_end" in sql:
            return [{"period_end": date(2024, 2, 3)}, {"period_end": date(2024, 5, 4)}]
        pe = params["period_end"]
        if "is_dimensioned = 1" in sql:
            return [{"period_end": pe, "full_dimension_label": "Segments: A", "original_label": "Rev", "v": 2},
                    {"period_end": pe, "full_dimension_label": "Segments: A", "original_label": "Rev", "v": 1}]
        return [{"period_end": pe, "original_label": "Revenue", "v": 0}]
    monkeypatch.setattr(repo_module.db_manager, "execute_query_readonly_raising", query)
    rows = Seg._fetch_all_db_rows_quarterly("M", Seg.FULL_START, Seg.FULL_END, raising=True)
    assert [(r["period_end"].month, r["v"], r.get("_is_ndim", False)) for r in rows] == [
        (2, 0, True), (2, 2, False), (2, 1, False), (5, 0, True), (5, 2, False), (5, 1, False)]

    def down(sql, params):
        raise RuntimeError("db down")
    monkeypatch.setattr(repo_module.db_manager, "execute_query_readonly_raising", down)
    with pytest.raises(RuntimeError):
        Seg._fetch_all_db_rows_quarterly("M", Seg.FULL_START, Seg.FULL_END, raising=True)


def test_annual_rows_need_no_separate_years_query(monkeypatch):
    calls = []

    def query(sql, params):
        calls.append((sql, params))
        if "is_dimensioned = 1" in sql:
            return [{"report_fiscal_year": 2024, "original_label": "Rev"},
                    {"report_fiscal_year": None, "original_label": "junk"}]
        return [{"report_fiscal_year": 2024, "original_label": "Revenue"}]
    monkeypatch.setattr(repo_module.db_manager, "execute_query_readonly_raising", query)
    rows = Seg._query_all_db_rows("M", raising=True)
    assert len(calls) == 2 and "DISTINCT" not in calls[0][0]
    assert calls[1][1]["y0"] == 2024 and "y1" not in calls[1][1]
    assert [r["original_label"] for r in rows] == ["Rev", "Revenue"]
