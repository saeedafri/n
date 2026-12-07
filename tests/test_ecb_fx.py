import io
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

# Three real ECB rows (eurofxref-hist.csv, Dec 2025 / Dec 2026), newest first and
# with the trailing comma the ECB file has; RUB stopped in 2022 (N/A).
HISTORY = """Date,USD,GBP,MYR,RUB,
2026-12-03,1.0827,0.834,4.5132,N/A,
2026-12-02,1.0856,0.83385,4.5210,N/A,
2025-12-31,1.1750,0.8726,4.7700,N/A,
"""


def table():
    from data.ecb_fx import parse_history
    return parse_history(io.StringIO(HISTORY))


def test_cross_rates_through_euro():
    from data.ecb_fx import pair_series, rate_on
    eur_usd = pair_series(table(), "EUR", "USD")
    assert rate_on(eur_usd) == 1.0827
    gbp_usd = pair_series(table(), "GBP", "USD")
    assert round(rate_on(gbp_usd), 4) == round(1.0827 / 0.834, 4)
    # a Saturday takes Friday's (last earlier) rate; before the first quote there is none
    assert rate_on(eur_usd, date(2026, 12, 5)) == 1.0827
    assert rate_on(eur_usd, date(2025, 1, 1)) is None


def test_unquoted_currency_falls_back():
    from data.ecb_fx import pair_series, quoted_currencies
    assert pair_series(table(), "EUR", "RUB") is None     # retired: no rate at all
    assert pair_series(table(), "EUR", "XYZ") is None     # unknown: caller uses AV
    assert pair_series(None, "EUR", "USD") is None        # no ECB file
    assert quoted_currencies(table()) == ["EUR", "GBP", "MYR", "USD"]


def test_year_end_usd_rates_for_people_pay():
    from data.ecb_fx import year_end_usd_rates
    rates = year_end_usd_rates(table())
    assert round(rates["MYR"][2025], 4) == round(4.77 / 1.175, 4)
    assert round(rates["EUR"][2026], 4) == round(1 / 1.0827, 4)
    assert rates["USD"][2026] == 1.0 and "RUB" not in rates
