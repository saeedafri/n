"""Newsroom must clamp stored dates into the news range before drawing the date
pickers: st.date_input raises when `value` is outside min/max, which crashed the whole
page whenever the date.today() placeholder outlived an interrupted first run while news
ingestion lagged the calendar (2026-12-07: value 2026-12-07 > max 2026-12-06)."""
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "app" / "pages" / "newsroom.py").read_text()


def test_dates_are_clamped_before_the_pickers():
    clamp = PAGE.index('st.session_state[_date_key] = min(max(st.session_state[_date_key], news_min_date), news_max_date)')
    assert clamp < PAGE.index('date_from = st.date_input(') < PAGE.index('date_to = st.date_input(')
    assert PAGE.index("news_max_date = date_bounds['max_date']") < clamp


def test_clamp_rule():
    from datetime import date
    lo, hi = date(2011, 8, 17), date(2026, 12, 6)
    clamp = lambda d: min(max(d, lo), hi)  # noqa: E731 — the page's exact rule
    assert clamp(date(2026, 12, 7)) == hi
    assert clamp(date(2000, 1, 1)) == lo
    assert clamp(date(2026, 11, 30)) == date(2026, 11, 30)
