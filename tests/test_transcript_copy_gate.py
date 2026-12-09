"""The local transcript copy answers a search only when it holds exactly MySQL's
searchable transcripts; anything else (behind, ahead, unreadable, signature query
failing) sends the search to MySQL, never to a stale copy."""
import pytest

import data.news_mirror as mirror
from data.repository import EarningsCallRepository as Repo

pytestmark = pytest.mark.copy_gate

MYSQL = (30532, 313413, "2026-12-08 07:15:02")


@pytest.fixture
def signature(monkeypatch):
    calls = []

    def remote():
        calls.append(1)
        return MYSQL
    monkeypatch.setattr(Repo, "_mysql_transcript_signature", staticmethod(remote))
    return calls


def test_copy_matching_mysql_is_used(monkeypatch, signature):
    monkeypatch.setattr(mirror, "transcript_state", lambda: MYSQL)
    assert Repo._local_copy_current() is True


@pytest.mark.parametrize("local", [
    (30531, 313413, "2026-12-08 07:15:02"),   # a transcript not copied yet
    (30532, 313400, "2026-12-08 07:15:02"),   # newest id missing
    (30532, 313413, "2026-12-07 23:00:00"),   # an in-place update not applied
    (30533, 313414, "2026-12-08 07:15:02"),   # copy ahead (MySQL row deleted)
])
def test_copy_differing_from_mysql_is_not_used(monkeypatch, signature, local):
    monkeypatch.setattr(mirror, "transcript_state", lambda: local)
    assert Repo._local_copy_current() is False


def test_unreadable_copy_skips_the_mysql_query(monkeypatch, signature):
    monkeypatch.setattr(mirror, "transcript_state", lambda: None)
    assert Repo._local_copy_current() is False
    assert signature == []


def test_failing_signature_query_is_not_trusted(monkeypatch):
    def boom():
        raise RuntimeError("read timeout")
    monkeypatch.setattr(Repo, "_mysql_transcript_signature", staticmethod(boom))
    monkeypatch.setattr(mirror, "transcript_state", lambda: MYSQL)
    assert Repo._local_copy_current() is False


def test_conftest_bypass_is_off_for_this_module():
    assert getattr(Repo._local_copy_current, "__name__", "") == "_local_copy_current"
