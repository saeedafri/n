"""The All Companies transcript export never touches MySQL FULLTEXT (STG has no such
index: error 1191 → silent empty CSV) and never runs an unbounded LIKE scan."""

import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

import data.repository as repo  # noqa: E402

Repo = repo.EarningsCallRepository
META = [{"id": 2, "ticker": "WMT", "year": 2026, "quarter": "2026Q3", "q": 3},
        {"id": 1, "ticker": "TGT", "year": 2026, "quarter": "2026Q2", "q": 2}]


class FakeDB:
    def __init__(self):
        self.sql = []

    def execute_query_readonly(self, sql, params=None):
        self.sql.append(sql)
        return []

    def execute_query_readonly_raising(self, sql, params=None):
        self.sql.append(sql)
        return [{"id": params[k], "transcript_text": "… tariff refunds …"}
                for k in params if k.startswith("id_")]


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(repo, "db_manager", fake)
    import data.news_mirror as mirror
    monkeypatch.setattr(mirror, "transcript_windows", lambda ids, needle, before, window: {})
    monkeypatch.setattr(mirror, "transcript_search", lambda *a, **k: None)  # index not built
    return fake


def test_all_companies_uses_the_local_word_index(monkeypatch, db):
    seen = {}

    def word_index(keyword, scoped, year, q, limit, offset, cap=500, after=None):
        seen.update(keyword=keyword, scoped=scoped, cap=cap)
        return META
    monkeypatch.setattr(Repo, "_like_page_from_word_index", staticmethod(word_index))
    monkeypatch.setattr(Repo, "_search_transcripts_mysql",
                        staticmethod(lambda *a, **k: pytest.fail("MySQL fallback not expected")))

    rows = Repo.search_transcript_windows_for_export("tariff", ticker="ALL")

    assert [r["id"] for r in rows] == [2, 1]
    assert seen == {"keyword": "tariff", "scoped": (), "cap": 10000}
    assert not any("MATCH(" in s or "LIKE" in s for s in db.sql)


def test_phrase_falls_back_to_bounded_mysql_capped(monkeypatch, db):
    calls = {}
    monkeypatch.setattr(Repo, "_like_page_from_word_index", staticmethod(lambda *a, **k: None))

    def mysql(keyword, scoped, year, q, limit, offset, after=None):
        calls.update(keyword=keyword, scoped=scoped, limit=limit)
        return [{**m, "transcript_text": "x" * 40_000} for m in META]
    monkeypatch.setattr(Repo, "_search_transcripts_mysql", staticmethod(mysql))

    rows = Repo.search_transcript_windows_for_export("supply chain", ticker="WMT", year="2026")

    assert calls == {"keyword": "supply chain", "scoped": ("WMT",), "limit": repo._EXPORT_MYSQL_CAP}
    assert {r["id"] for r in rows} == {1, 2}
    assert all(len(r["transcript_text"]) < 100 for r in rows)  # windows, not 40 KB bodies
    assert not any("MATCH(" in s for s in db.sql)


def test_window_is_centred_on_the_whole_phrase(monkeypatch, db):
    monkeypatch.setattr(Repo, "_like_page_from_word_index", staticmethod(lambda *a, **k: META))
    Repo.search_transcript_windows_for_export("Supply Chain", ticker="ALL")
    window_sql = [s for s in db.sql if "LOCATE(:needle" in s]
    assert window_sql, "windows are cut by MySQL LOCATE when the local copy lacks them"


def test_mysql_timeout_is_an_error_not_an_empty_file(monkeypatch, db):
    monkeypatch.setattr(Repo, "_like_page_from_word_index", staticmethod(lambda *a, **k: None))

    def mysql(*a, **k):
        raise repo.TranscriptSearchError("Transcript search is temporarily unavailable. Please retry.")
    monkeypatch.setattr(Repo, "_search_transcripts_mysql", staticmethod(mysql))

    with pytest.raises(repo.TranscriptSearchError):
        Repo.search_transcript_windows_for_export("tariff", ticker="ALL")
