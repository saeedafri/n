"""The screening metric cache is bounded and expires (moved from
test_transcript_fts_plan.py, whose planner tests covered a build_fts_plan that was
never implemented in any repo)."""

import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "app"))

from data.screening_service import _MetricCache  # noqa: E402


def test_metric_cache_is_bounded_and_expires():
    cache = _MetricCache(max_keys=2, ttl_seconds=0.2)
    cache.merge(("a",), {"X": 1.0})
    cache.merge(("b",), {"Y": 2.0})
    cache.merge(("c",), {"Z": 3.0})
    assert cache.get(("a",)) is None and cache.get(("c",)) == {"Z": 3.0}
    cache.merge(("c",), {"W": 4.0})
    assert cache.get(("c",)) == {"Z": 3.0, "W": 4.0}
    time.sleep(0.3)
    assert cache.get(("c",)) is None
