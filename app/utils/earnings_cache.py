"""One bounded, memory-only cache policy for the Earnings Calls read path.

Every derived result carries the same one-minute generation, including nested
calls and worker jobs. No UPDATE_TIME, row-count signature or restored disk
result can extend its lifetime. SQL readers must raise on failure; Streamlit
then leaves the failed result uncached. Generation is an expiry boundary, not a
transactional database snapshot. A page already on screen refreshes on rerun.
"""
from contextvars import ContextVar, copy_context
from functools import wraps
from threading import Lock
import time

import streamlit as st

FRESHNESS_SECONDS = 60
_clock = time.monotonic
_generation = ContextVar('earnings_generation', default=None)
_lock = Lock()
_revision = 0


def generation():
    pinned = _generation.get()
    if pinned is not None:
        return pinned
    with _lock:
        return (int(_clock() // FRESHNESS_SECONDS), _revision)


def invalidate():
    """Expire Earnings Calls results without clearing other pages' caches."""
    global _revision
    with _lock:
        _revision += 1


def scope(fn):
    """Keep one render/build on a single generation, including nested caches."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        token = _generation.set(generation())
        try:
            return fn(*args, **kwargs)
        finally:
            _generation.reset(token)
    return wrapped


def submit(executor, fn, *args, **kwargs):
    """Propagate the render's generation into parallel reads and export jobs."""
    return executor.submit(copy_context().run, fn, *args, **kwargs)


def cached(fn=None, *, max_entries=256):
    def decorate(func):
        # Generation is a HASHED argument. TTL/max_entries just reclaim old data.
        def read(cache_generation, args, kwargs):
            token = _generation.set(cache_generation)
            try:
                return func(*args, **kwargs)
            finally:
                _generation.reset(token)

        # Streamlit hashes module/qualname/source. Each wrapped reader needs its
        # own identity even though the wrapper implementation is shared.
        read.__module__ = func.__module__
        read.__qualname__ = func.__qualname__ + '.earnings_cache'
        read = st.cache_data(ttl=FRESHNESS_SECONDS * 2, max_entries=max_entries,
                             show_spinner=False)(read)

        @wraps(func)
        def wrapped(*args, **kwargs):
            return read(generation(), args, kwargs)
        wrapped.clear = read.clear
        return wrapped
    return decorate(fn) if fn is not None else decorate
