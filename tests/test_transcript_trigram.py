"""Transcript search over the local trigram index (news_mirror.transcript_search):
results equal a brute-force `keyword.lower() in text.lower()` scan, newest first, for
pages, filters and full exports, and the index follows inserts/updates/deletes at once.

Opt-in check against a real local copy (every transcript, ~2 min):
    TRANSCRIPT_PARITY_MIRROR=/path/to/cache_dir .venv/bin/python -m pytest tests/test_transcript_trigram.py
"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from data import news_mirror as nm
from data import repository as repo

TEXTS = [
    "Tariff headwinds and inflation hit the consumer.",
    "Our supply chain and e-commerce grew 100% year over year.",
    "GLP-1 drugs changed snacking; AI helps planning.",
    "ABİLITY to pass through TARIFFS",            # 'İ' lowers to 'i' + U+0307
    "Kelvin-scale café results",             # Kelvin sign lowers to 'k'
    "Nothing relevant here.",
    "supply  chain (two spaces) and 5% growth",
    "Consumer, consumer, CONSUMER — and the café",
    "Same-store sales rose 4%; foot-traffic too.",
    "Our same store sales and pricing power held.",
    "Repricing powerhouse, foot  traffic (two spaces).",
    "\u212aelvin scale: the ABİLITY of e-commerce",   # Kelvin sign + 'İ' inside phrases
]
KEYWORDS = ["tariff", "inflation", "consumer", "AI", "supply chain", "e-commerce", "GLP-1",
            "100%", "abi", "kelvin", "zzqxv", "5%", "a", "the", "chain (two",
            "same store sales", "same-store sales", "store sales", "-store", "pricing power",
            "foot traffic", "foot-traffic", "foot  traffic", "kelvin scale", "the abi", "e sales",
            "sales rose 4", "4%; foot", "ricing pow", "of e-commerce"]


def _rows():
    rows, i = [], 0
    for year in (2024, 2025, 2026):
        for q in (1, 2, 3, 4):
            for ticker in ("WMT", "TGT", "M"):
                i += 1
                rows.append(dict(id=i, ticker=ticker, year=year, quarter=f"{year}Q{q}", q=q,
                                 has_transcript=1, transcript_text=TEXTS[i % len(TEXTS)]))
    rows.append(dict(id=900, ticker="WMT", year=2026, quarter="2026Q4", q=4,
                     has_transcript=0, transcript_text="tariff placeholder"))
    return rows


@pytest.fixture
def mirror(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)   # exports read on worker threads
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA recursive_triggers=ON")
    nm._schema(conn)
    nm._insert(conn, "tx", _rows())
    nm._set_state(conn, "tx:complete", "1")
    nm._set_state(conn, "tx:max_id", 900)
    conn.commit()
    monkeypatch.setattr(nm, "_conn", lambda: conn)
    monkeypatch.setattr(nm, "ready", lambda key: True)
    monkeypatch.setattr(nm, "_TRI_TRIED", set())
    monkeypatch.setattr(nm, "_VOCAB", {"terms": None})
    monkeypatch.setattr(nm, "_LIKE_IDS", {})
    nm._trigram_index(conn)
    nm._phrase_index(conn)
    assert nm._get_state(conn, "tx:tri") == "1" and nm._get_state(conn, "tx:phrase") == "1"
    repo.EarningsCallRepository.search_transcripts_fulltext.clear()
    yield conn
    repo.EarningsCallRepository.search_transcripts_fulltext.clear()
    conn.close()


def brute(conn, keyword, year=None, q=None, tickers=()):
    rows = conn.execute("SELECT id, ticker, year, q, transcript_text FROM "
                        "coreiq_av_earnings_call_transcripts WHERE has_transcript = 1 "
                        "ORDER BY year DESC, q DESC, id DESC").fetchall()
    return [r["id"] for r in rows if keyword.lower() in (r["transcript_text"] or "").lower()
            and (year is None or r["year"] == year) and (q is None or r["q"] == q)
            and (not tickers or r["ticker"] in tickers)]


def ids(rows):
    return [r["id"] for r in rows]


@pytest.mark.parametrize("keyword", KEYWORDS)
def test_every_match_equals_brute_force(mirror, keyword):
    assert ids(nm.transcript_search(keyword, limit=None, text=False)) == brute(mirror, keyword)


@pytest.mark.parametrize("keyword", ["consumer", "tariff", "AI", "supply chain"])
def test_pages_filters_and_cursor(mirror, keyword):
    want = brute(mirror, keyword)
    assert ids(nm.transcript_search(keyword, limit=3)) == want[:3]
    assert ids(nm.transcript_search(keyword, limit=3, offset=3)) == want[3:6]
    last = mirror.execute("SELECT year, q, id FROM coreiq_av_earnings_call_transcripts WHERE id = ?",
                          (want[2],)).fetchone()
    assert ids(nm.transcript_search(keyword, limit=3, after=tuple(last))) == want[3:6]
    assert ids(nm.transcript_search(keyword, year=2025, limit=None)) == brute(mirror, keyword, year=2025)
    assert ids(nm.transcript_search(keyword, year=2025, q=2, limit=None)) == brute(mirror, keyword, 2025, 2)
    assert ids(nm.transcript_search(keyword, q=3, limit=None)) == brute(mirror, keyword, q=3)
    assert ids(nm.transcript_search(keyword, tickers=("TGT", "M"), limit=None)) == \
        brute(mirror, keyword, tickers=("TGT", "M"))


def phrase_ids(conn, keyword):
    match = nm._phrase_match(conn, keyword.lower())
    return match and {r[0] % nm.TRI_SK for r in conn.execute(
        "SELECT rowid FROM tx_phrase WHERE tx_phrase MATCH ?", (match,))}


def test_phrase_candidates_are_near_exact(mirror):
    """"same store sales" must not pull in "same-store sales" (4,113 of its 4,441 phrase
    candidates on the real copy, when '-' was a plain separator)."""
    for kw in ("same store sales", "same-store sales", "pricing power", "foot traffic", "kelvin scale"):
        assert phrase_ids(mirror, kw) >= set(brute(mirror, kw)), kw
    assert phrase_ids(mirror, "same store sales") == set(brute(mirror, "same store sales"))
    assert phrase_ids(mirror, "same-store sales") == set(brute(mirror, "same-store sales"))
    # Words can't tell one space from two: "foot  traffic" stays a candidate, the
    # LIKE check drops it; "foot-traffic" is no longer one.
    assert phrase_ids(mirror, "foot traffic") == set(brute(mirror, "foot  traffic"))
    assert brute(mirror, "foot traffic") == []


def test_single_words_keep_the_trigram_path(mirror):
    for kw in ("tariff", "100%", "abi", "foot "):
        assert nm._phrase_match(mirror, kw) is None, kw


@pytest.mark.parametrize("first_max", [0, 1, 64])
def test_phrases_equal_brute_force_whatever_the_first_word_expansion(mirror, monkeypatch, first_max):
    monkeypatch.setattr(nm, "PHRASE_FIRST_MAX", first_max)
    for kw in KEYWORDS:
        assert ids(nm.transcript_search(kw, limit=None, text=False)) == brute(mirror, kw), kw


def test_phrases_without_the_phrase_index_use_trigrams(mirror):
    nm._set_state(mirror, "tx:phrase", "0")
    for kw in KEYWORDS:
        assert ids(nm.transcript_search(kw, limit=None, text=False)) == brute(mirror, kw), kw


def test_page_carries_text_and_metadata(mirror):
    row = nm.transcript_search("glp-1", limit=1)[0]
    assert set(row) == {"id", "ticker", "year", "quarter", "q", "transcript_text"}
    assert "GLP-1" in row["transcript_text"]


def test_non_ascii_goes_to_the_old_path(mirror):
    assert nm.transcript_search("café") is None


def test_non_ascii_page_keeps_todays_chain(mirror, monkeypatch):
    Repo = repo.EarningsCallRepository
    seen = []
    monkeypatch.setattr(Repo, "_like_page_from_word_index",
                        staticmethod(lambda keyword, *a, **k: seen.append(keyword) or []))
    assert Repo.search_transcripts_fulltext("café") == []
    assert seen == ["café"]


def test_kill_switch_goes_to_the_old_path(mirror, monkeypatch):
    monkeypatch.setattr(nm, "TRIGRAM", False)
    assert nm.transcript_search("tariff") is None


def test_not_built_goes_to_the_old_path(mirror):
    nm._set_state(mirror, "tx:tri", "0")
    assert nm.transcript_search("tariff") is None


def test_new_changed_and_deleted_transcripts_are_searchable_at_once(mirror):
    src = "coreiq_av_earnings_call_transcripts"
    assert nm.transcript_search("deglobalization") == []
    nm._insert(mirror, "tx", [dict(id=1000, ticker="M", year=2027, quarter="2027Q1", q=1,
                                   has_transcript=1, transcript_text="Deglobalization is here")])
    assert ids(nm.transcript_search("deglobalization")) == [1000]
    # Re-fetched in place (INSERT OR REPLACE, as the sync does): old words gone, new found.
    nm._insert(mirror, "tx", [dict(id=1000, ticker="M", year=2027, quarter="2027Q1", q=1,
                                   has_transcript=1, transcript_text="Nearshoring is here")])
    assert nm.transcript_search("deglobalization") == []
    assert ids(nm.transcript_search("nearshoring")) == [1000]
    mirror.execute(f"UPDATE {src} SET transcript_text = 'tariff placeholder now real', has_transcript = 1 "
                   "WHERE id = 900")
    assert 900 in ids(nm.transcript_search("placeholder now"))
    mirror.execute(f"UPDATE {src} SET has_transcript = 0 WHERE id = 900")
    assert 900 not in ids(nm.transcript_search("placeholder now", limit=None))
    mirror.execute(f"DELETE FROM {src} WHERE id = 1000")
    assert nm.transcript_search("nearshoring") == []
    assert mirror.execute("INSERT INTO tx_tri(tx_tri, rank) VALUES ('integrity-check', 1)") is not None
    assert mirror.execute("INSERT INTO tx_phrase(tx_phrase, rank) VALUES ('integrity-check', 1)") is not None
    for kw in KEYWORDS:
        assert ids(nm.transcript_search(kw, limit=None)) == brute(mirror, kw)


def test_short_keyword_over_budget_goes_to_the_old_path(mirror, monkeypatch):
    monkeypatch.setattr(nm, "SHORT_SCAN_BUDGET_S", -1)
    assert nm.transcript_search("ai", limit=None) is None


def test_repository_page_and_export_use_the_index(mirror, monkeypatch):
    Repo = repo.EarningsCallRepository
    monkeypatch.setattr(Repo, "_like_page_from_word_index",
                        staticmethod(lambda *a, **k: pytest.fail("old path not expected")))
    monkeypatch.setattr(Repo, "_search_transcripts_mysql",
                        staticmethod(lambda *a, **k: pytest.fail("MySQL not expected")))
    page = Repo.search_transcripts_fulltext("Consumer", limit=2, offset=1)
    assert ids(page) == brute(mirror, "consumer")[1:3]
    want_windows = nm.transcript_windows(brute(mirror, "supply chain"), "supply chain", 3000, 8000)
    monkeypatch.setattr(nm, "transcript_windows", lambda *a, **k: pytest.fail("second read not expected"))
    rows = Repo.search_transcript_windows_for_export("supply chain", ticker="ALL")
    assert ids(rows) == brute(mirror, "supply chain")
    assert {r["id"]: r["transcript_text"] for r in rows} == want_windows


REAL_KEYWORDS = ["tariff", "inflation", "consumer", "AI", "supply chain", "e-commerce", "GLP-1",
                 "100%", "Temu", "zzqxvq", "the", "5%", "pricing power", "same store sales",
                 "foot traffic", "private label", "same-store sales", "year-over-year", "u.s. tariffs"]


@pytest.mark.skipif(not os.getenv("TRANSCRIPT_PARITY_MIRROR"), reason="needs a full local copy")
def test_real_copy_parity(monkeypatch):
    """Every transcript of a real copy against Python's `kw.lower() in text.lower()`."""
    monkeypatch.setenv("MDP_CACHE_DIR", os.environ["TRANSCRIPT_PARITY_MIRROR"])
    from utils import materialize
    monkeypatch.setattr(materialize, "_CACHE_DIR", None)
    monkeypatch.setattr(nm, "_VOCAB", {"terms": None})
    monkeypatch.setattr(nm, "_LIKE_IDS", {})
    conn = nm._conn()
    assert nm.ready("tx") and nm._get_state(conn, "tx:tri") == "1"
    want = {kw: [] for kw in REAL_KEYWORDS}
    for r in conn.execute("SELECT id, ticker, year, q, transcript_text FROM coreiq_av_earnings_call_transcripts "
                          "WHERE has_transcript = 1 ORDER BY year DESC, q DESC, id DESC"):
        low = (r[4] or "").lower()
        for kw in REAL_KEYWORDS:
            if kw.lower() in low:
                want[kw].append(tuple(r[:4]))
    watchlist = tuple(r[0] for r in conn.execute(
        "SELECT ticker FROM coreiq_av_earnings_call_transcripts WHERE has_transcript = 1 "
        "GROUP BY ticker ORDER BY COUNT(*) DESC LIMIT 30"))
    for kw in REAL_KEYWORDS:
        rows = want[kw]
        every = [r[0] for r in rows]
        if len(kw) >= 3:
            assert ids(nm.transcript_search(kw, limit=None, text=False)) == every, kw
        assert ids(nm.transcript_search(kw, limit=10000, text=False)) == every[:10000], kw
        assert ids(nm.transcript_search(kw, limit=50)) == every[:50], kw
        assert ids(nm.transcript_search(kw, limit=50, offset=100)) == every[100:150], kw
        if len(rows) > 60:
            last = rows[49]
            assert ids(nm.transcript_search(kw, limit=50, after=(last[2], last[3], last[0]))) == every[50:100], kw
        assert ids(nm.transcript_search(kw, year=2025, limit=None, text=False)) == \
            [r[0] for r in rows if r[2] == 2025], kw
        assert ids(nm.transcript_search(kw, year=2025, q=2, limit=None, text=False)) == \
            [r[0] for r in rows if r[2] == 2025 and r[3] == 2], kw
        assert ids(nm.transcript_search(kw, q=3, limit=60)) == [r[0] for r in rows if r[3] == 3][:60], kw
        assert ids(nm.transcript_search(kw, tickers=watchlist, limit=50)) == \
            [r[0] for r in rows if r[1] in watchlist][:50], kw
        if len(kw) >= 3:
            export = nm.transcript_search(kw, limit=10000, window=(3000, 8000))
            assert ids(export) == every[:10000], kw
            sample = every[:300]
            cut = {r["id"]: r["transcript_text"] for r in export[:300] if r["transcript_text"] is not None}
            assert cut == nm.transcript_windows(sample, kw.lower(), 3000, 8000), kw
