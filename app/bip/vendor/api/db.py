"""Read-only database access for the API: admin roles, watchlists, the readiness check, the calls stamp.
A small pool: up to BIP_DB_POOL queries run at once, each on its own connection; a broken connection is dropped and
the query retried once on a fresh one. (It was one connection behind a lock: 100 users arriving together queued
their first watchlist read behind it, p99 16.1 s at STG size, loadtest/RESULTS.md 2026-12-11.)
The API never writes to the database."""
from __future__ import annotations

import os
import queue
import threading
from contextlib import suppress
from pathlib import Path

SLOTS = threading.BoundedSemaphore(int(os.environ.get("BIP_DB_POOL", 8)))   # per gunicorn worker
IDLE = queue.LifoQueue()                                                    # open connections not in use


def connect():
    import pymysql
    ca = Path(os.environ.get("SSL_CA") or Path(os.environ.get("BIP_APP_DIR") or Path(__file__).resolve().parents[2] / "app")
              / "DigiCertGlobalRootG2.crt.pem")
    return pymysql.connect(host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", 3306)), user=os.environ["DB_USER"],
                           password=os.environ["DB_PASSWORD"], database=os.environ["DB_NAME"], connect_timeout=10,
                           read_timeout=int(os.environ.get("BIP_DB_READ_TIMEOUT", 120)), autocommit=True,
                           ssl={"ca": str(ca)} if ca.exists() and os.environ.get("ENABLE_SSL", "true") != "false" else None)


def fetch_all(sql: str, args=()):
    with SLOTS:
        for attempt in (1, 2):
            conn = None
            try:
                with suppress(queue.Empty):
                    conn = IDLE.get_nowait() if attempt == 1 else None   # the retry always opens a fresh one
                conn = conn or connect()
                with conn.cursor() as cur:
                    cur.execute(sql, args)
                    rows = cur.fetchall()
                IDLE.put(conn)
                return rows
            except Exception:
                if conn is not None:
                    with suppress(Exception):
                        conn.close()
                if attempt == 2:
                    raise
