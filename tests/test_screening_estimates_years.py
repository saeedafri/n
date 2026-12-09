"""Screening's Estimates criterion must show each fiscal year's own estimate.

Before 2026-12-09 every year read the relative "next fiscal year" row, so FY2026
and FY2027 printed the same number and Estimates had no Year range. AV rows carry
the fiscal-period end (estimate_date); YF labels years only as 0y / +1y, anchored
here on the company's last reported annual year. Runs on a fake db_manager.
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.getcwd(), "app"))

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

import data.screening_service as screening_service  # noqa: E402
from data.screening_config import YEAR_RANGE_STMTS, get_metric_info  # noqa: E402

AV = {2026: 706564.4666e6, 2027: 754016.9328e6, 2028: 785474.1968e6}   # WMT
YF = {"0y": 132997.594e6, "+1y": 139838.6905e6}                          # ELUX-B, last annual FY2025


AAPL_Q = {date(2026, 9, 30): 155.5e9, date(2026, 12, 31): 153.0e9, date(2027, 3, 31): 124.9e9}
YF_Q = {"0q": 36.9e9, "+1q": 30.1e9}                                      # ELUX-B, last quarter 2026-09-30


class FakeDB:
    def __init__(self):
        self.sql = []

    def execute_query_readonly(self, sql, params=None):
        flat = " ".join(sql.split())
        self.sql.append(flat)
        if "'fiscal quarter'" in flat:            # AAPL: fiscal year ends in September
            return [{"ticker": "AAPL", "d": d, "val": v, "fy_month": 9, "last_q": date(2026, 9, 30)}
                    for d, v in AAPL_Q.items()]
        if "'0q'" in flat:
            return ([{"ticker": "ELUX-B", "period_label": p, "val": v, "run_id": "20261209_000546",
                      "fy_month": 12, "last_q": date(2026, 9, 30)} for p, v in YF_Q.items()]
                    + [{"ticker": "NOQ", "period_label": "0q", "val": 5e9, "run_id": "20261209_000546",
                        "fy_month": 1, "last_q": None}])   # no quarterly statements: anchored on the run date
        if "coreiq_av_financials_earnings_estimates" in flat:
            for year, value in AV.items():
                if f"BETWEEN '{year}-01-01'" in flat:
                    return [{"ticker": "WMT", "val": value}]
            if "last_fy + 2" in flat:          # Latest: last reported FY2026 + 2
                return [{"ticker": "WMT", "val": AV[2028]}]
            return []
        if "coreiq_yf_financials_earnings_estimates" in flat:
            return [{"ticker": "ELUX-B", "period_label": p, "val": v, "last_fy": 2025}
                    for p, v in YF.items()]
        return []


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(screening_service, "db_manager", db)
    monkeypatch.setattr(screening_service.CompanyRepository, "get_companies_map",
                        staticmethod(lambda: {"WMT": {"source": "SEC"}, "AAPL": {"source": "SEC"},
                                              "ELUX-B": {"source": "YFinance"},
                                              "NOQ": {"source": "YFinance"}}))
    for name in ("_fetch_estimates_for_year", "_fetch_estimates_for_quarter"):
        fn = getattr(screening_service, name)
        monkeypatch.setattr(screening_service, name, getattr(fn, "__wrapped__", fn))
    return db


def _criterion(**extra):
    return {"type": "financial", "statement": "Estimates", "period_type": "FY",
            "metric_info": get_metric_info("Estimates", "Revenue Estimate (Avg)"),
            "display_col": "col", **extra}


UNIVERSE = pd.DataFrame({"ticker": ["WMT", "ELUX-B", "NOEST"]})


def test_each_year_reads_its_own_estimate(fake_db):
    for year, expected in AV.items():
        out, _ = screening_service.apply_estimates_criterion(_criterion(year=year), UNIVERSE)
        assert out.set_index("ticker").at["WMT", "col"] == pytest.approx(expected / 1e6)


def test_yf_relative_years_anchor_on_last_annual(fake_db):
    got = {}
    for year in (2025, 2026, 2027, 2028):
        out, _ = screening_service.apply_estimates_criterion(_criterion(year=year), UNIVERSE)
        got[year] = out.set_index("ticker").at["ELUX-B", "col"]
    assert pd.isna(got[2025]) and pd.isna(got[2028])
    assert got[2026] == pytest.approx(YF["0y"] / 1e6)
    assert got[2027] == pytest.approx(YF["+1y"] / 1e6)


def test_year_range_gives_one_column_per_year_and_keeps_everyone(fake_db):
    assert "Estimates" in YEAR_RANGE_STMTS
    crit = _criterion(year="Latest", year_range=[2026, 2027, 2028])
    out, stats = screening_service._apply_generic_year_range(
        crit, UNIVERSE, screening_service.apply_estimates_criterion)
    cols = stats["year_cols"]
    assert cols == crit["year_cols"] and len(cols) == 3
    assert [c[-8:] for c in cols] == ["FY 2026]", "FY 2027]", "FY 2028]"]
    row = out.set_index("ticker")
    assert [row.at["WMT", c] for c in cols] == pytest.approx([v / 1e6 for v in AV.values()])
    assert len(out) == 3, "display-only: a company without estimates stays (N/A)"
    assert row.loc["NOEST", cols].isna().all()


def test_latest_is_each_companys_next_fiscal_year(fake_db):
    out, stats = screening_service.apply_estimates_criterion(_criterion(year="Latest"), UNIVERSE)
    row = out.set_index("ticker")
    assert row.at["WMT", "col"] == pytest.approx(AV[2028] / 1e6)
    assert row.at["ELUX-B", "col"] == pytest.approx(YF["+1y"] / 1e6)
    assert pd.isna(row.at["NOEST", "col"]) and stats["with_data"] == 2


QUARTERS = pd.DataFrame({"ticker": ["AAPL", "ELUX-B", "NOQ", "NOEST"]})


def quarter_values(period_type, quarter, year):
    out, _ = screening_service.apply_estimates_criterion(
        _criterion(period_type=period_type, quarter=quarter, year=year), QUARTERS)
    return {t: (None if pd.isna(v) else round(v)) for t, v in out.set_index("ticker")["col"].items()}


def test_quarter_and_year_pick_that_quarters_estimate(fake_db):
    assert quarter_values("CQ", "Q4", 2026)["AAPL"] == 153_000       # Dec 2026 = calendar Q4
    assert quarter_values("FQ", "Q1", 2026)["AAPL"] == 153_000       # ... = fiscal Q1 of a September year
    assert quarter_values("CQ", "Q3", 2026)["AAPL"] == 155_500
    assert quarter_values("CQ", "Q4", 2026)["ELUX-B"] == 36_900      # YF 0q = last quarter + 3 months
    assert quarter_values("CQ", "Q1", 2027)["ELUX-B"] == 30_100      # YF +1q
    assert quarter_values("CQ", "Q1", 2027)["NOQ"] == 5_000          # run 2026-12-09, January year -> Jan 2027
    assert set(quarter_values("CQ", "Q1", 2031).values()) == {None}


def test_quarter_latest_is_the_next_one_still_to_report(fake_db):
    got = quarter_values("CQ", "Q1", "Latest")
    assert got["AAPL"] == 124_900 and got["ELUX-B"] == 30_100 and got["NOEST"] is None
    assert quarter_values("FQ", "Q1", "Latest")["AAPL"] == 153_000
    assert quarter_values("CQ", "Q3", "Latest")["AAPL"] is None, "Sep 2026 is already reported"


def test_yf_zero_means_no_estimate(fake_db):
    quarter_values("CQ", "Q1", "Latest")
    screening_service.apply_estimates_criterion(_criterion(year=2026), UNIVERSE)
    yf_sql = [q for q in fake_db.sql if "coreiq_yf_financials_earnings_estimates" in q]
    assert len(yf_sql) == 2 and all("e.value <> 0" in q for q in yf_sql)


def test_quarter_range_gives_one_column_per_quarter(fake_db):
    crit = _criterion(period_type="CQ", quarter=None, year="Latest",
                      quarter_range={"from_q": 3, "from_y": 2026, "to_q": 1, "to_y": 2027})
    out, stats = screening_service.apply_estimates_criterion(crit, QUARTERS)
    cols = stats["quarter_cols"]
    assert cols == crit["quarter_cols"] and [c[-9:] for c in cols] == ["[Q3 2026]", "[Q4 2026]", "[Q1 2027]"]
    row = out.set_index("ticker")
    assert [row.at["AAPL", c] for c in cols] == pytest.approx([155_500, 153_000, 124_900])
    assert len(out) == 4 and row.loc["NOEST", cols].isna().all()
