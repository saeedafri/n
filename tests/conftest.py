"""Shared test setup.

Earnings Calls answers a transcript search from the local copy only when the copy
matches MySQL's signature (`EarningsCallRepository._local_copy_current`, commit
bb1010b). Unit tests build fake in-memory copies that can never match the live
database, so without this fixture they silently searched STG over the VPN (real ids
came back) or failed offline with "Transcript search is temporarily unavailable".

Every test therefore treats the copy as current, unless it is marked `copy_gate`,
which runs the real gate (see tests/test_transcript_copy_gate.py).
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


@pytest.fixture(autouse=True)
def local_copy_is_current(request, monkeypatch):
    if request.node.get_closest_marker("copy_gate"):
        yield
        return
    from data.repository import EarningsCallRepository
    monkeypatch.setattr(EarningsCallRepository, "_local_copy_current", staticmethod(lambda: True))
    yield
