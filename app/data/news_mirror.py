"""Local copy of the two news tables, so the Newsroom feed and keyword search answer
in milliseconds instead of 1-16 s per query over the database link.

WHAT IT HOLDS
    A SQLite file on the persistent cache dir (/home/mdp-cache on Azure — survives
    deploys) with exactly the columns the Newsroom reads from
    coreiq_av_market_news_sentiment, coreiq_yf_market_news_sentiment and
    coreiq_av_companies_all (symbol, sector), plus `norm_title`: the title lower-cased
    with accents stripped, because MySQL's utf8mb4_0900_ai_ci compares titles that way
    and a plain SQLite LIKE would not ("café" must match "cafe").

HOW IT STAYS EXACT
    * A table is served from the copy only once the copy is COMPLETE (the first full
      copy runs in the background; until then every query goes to MySQL as before).
    * New rows (id above the copied maximum) are pulled on every freshness pass.
    * An in-place UPDATE or a DELETE moves the table's write time without a new id:
      the copy then compares COUNT + checksum per block of ids with MySQL and re-copies
      only the blocks that differ (SIP's per-slice approach).
    * Any error in the copy path falls back to MySQL for that query.

The SQL the repository already runs is executed unchanged against the copy, apart from
MySQL-only syntax (index hints, MATCH…AGAINST, GROUP_CONCAT…SEPARATOR), see _to_sqlite.

    NEWS_MIRROR=0     disable (always MySQL)
"""
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
from datetime import date, datetime

from utils.server_logger import log_warning as slog_warning, log_timing

TABLES = {
    "av": {
        "source": "coreiq_av_market_news_sentiment",
        "ts": "time_published_utc",
        "columns": ["id", "time_published_utc", "ticker", "title", "summary", "url",
                    "source_name", "source_domain", "ticker_sentiment_json", "topics_json"],
        # (time, norm_title): the keyword search tests the title inside the index
        # instead of reading every wide row — a 5-year no-hit search 1.4 s → 0.18 s.
        "indexes": ["time_published_utc, id", "ticker, time_published_utc", "time_published_utc, norm_title"],
        "chunk": 100000,   # ids per first-copy work unit (~85k rows, ~90 MB)
        "workers": 3,
    },
    "yf": {
        "source": "coreiq_yf_market_news_sentiment",
        "ts": "published_at",
        "columns": ["id", "news_id", "published_at", "ticker", "title", "publisher", "link",
                    "primary_topic_v1", "primary_topic_v2"],
        "indexes": ["published_at, id", "news_id", "published_at, norm_title"],
        "chunk": 250000,   # YF ids are sparse: ~40k rows per unit
        "workers": 1,
    },
    "tx": {
        "source": "coreiq_av_earnings_call_transcripts",
        "ts": "event_datetime_utc",
        "columns": ["id", "source", "ticker", "quarter", "year", "q", "transcript_text",
                    "has_transcript", "title", "event_datetime_utc", "fetched_at_utc", "raw_json_sha1"],
        "indexes": ["ticker, year, q", "has_transcript, ticker"],
        # Re-hashing ~2 GB of transcript text per check is too heavy; the table keeps
        # its own content hash (raw_json_sha1) and the text length moves on any edit.
        "checksum": ["source", "ticker", "quarter", "year", "q", "has_transcript", "title",
                     "event_datetime_utc", "fetched_at_utc", "raw_json_sha1",
                     "CHAR_LENGTH(transcript_text)"],
        "batch": 500,
        "chunk": 10000,    # ids per first-copy work unit (~2,200 transcripts, ~55 MB)
        "workers": 2,
        "block": 2000,     # ~450 transcripts: one checksum query stays well under the read timeout
        # Transcripts are re-fetched IN PLACE (~1,700 old ids a day), which a check of
        # the newest blocks never sees; every re-fetch stamps fetched_at_utc.
        "changed_col": "fetched_at_utc",
    },
}
COMPANIES = {"source": "coreiq_av_companies_all", "columns": ["symbol", "sector"]}
BATCH = 20000          # rows per copy round trip
FIRST_COPY_BATCH = 5000  # per round trip while the parallel first copy runs
BLOCK = 10000          # ids per reconciliation block (a 10k block checks in ~0.4 s)
HOT_BLOCKS = int(os.getenv("NEWS_MIRROR_HOT_BLOCKS", "2"))   # newest blocks checked on every write (~13 days of AV)
RESTORE_HOT_BLOCKS = 5                                          # …and once after a restore
# A restored/first copy is held back ("verify") until its newest blocks are checked
# against MySQL. That check talks to MySQL, and on a loaded server it can keep dying
# with "Lost connection during query" — which left the copy unserved for days and sent
# every transcript search to a 35 s LIKE scan. After this long, serve the copy anyway:
# the background sweep still reconciles it, and a stale row beats a 35 s page.
VERIFY_GRACE_S = float(os.getenv("NEWS_MIRROR_VERIFY_GRACE_S", "600"))
# Full checksum sweep: a whole-table scan on MySQL, so rare and throttled — recent
# edits are caught every cycle by the hot-block check / changed_col instead.
RECONCILE_EVERY_S = float(os.getenv("NEWS_MIRROR_RECONCILE_S", "21600"))
SWEEP_DUTY = float(os.getenv("NEWS_MIRROR_SWEEP_DUTY", "0.25"))     # max share of time spent querying
SNAPSHOT_EVERY_S = float(os.getenv("NEWS_MIRROR_SNAPSHOT_S", "21600"))
CHECKPOINT_S = float(os.getenv("NEWS_MIRROR_CHECKPOINT_S", "600"))   # snapshot cadence DURING the first copy
# Date windows a partial copy can serve as soon as every row published inside them is
# local (newest windows complete first). Older ranges keep using MySQL until done.
COVER_TIERS_DAYS = (7, 30, 90, 365)
_COPYING = {}                       # key -> running first-copy thread
_COVERED = {}                       # key -> 'YYYY-MM-DD HH:MM:SS': rows published since are all local
_PARTIAL_OK = {}                    # key -> partial copy brought up to date this process
_SNAPSHOT_LOCK = threading.Lock()
_BLOCK_LOCK = threading.Lock()     # one block re-copy at a time (sweep vs hot check)
_SWEEP_LOCK = threading.Lock()     # one full sweep at a time, across tables
_SWEEP_QUEUE = []                  # keys waiting for a sweep
_LOCAL = threading.local()
_STATE_LOCK = threading.Lock()
_READY = {}            # key -> bool (complete copy)
_SYNC_LOCK = threading.Lock()
_WANT = {"run": False, "all": False, "reconcile": False, "tables": set()}   # queued sync request
_ON_CHANGE = {}        # name -> (keys, fn): in-memory caches to clear when the copy changes
_STARTED = False
_BOOT = time.time()


def enabled():
    return os.getenv("NEWS_MIRROR", "1").strip().lower() in ("1", "true", "yes", "on")


def normalize(text):
    """Lower-case and strip accents, the way utf8mb4_0900_ai_ci compares."""
    if text is None:
        return None
    s = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _snapshot_path():
    """The snapshot on the persistent dir, gzip-compressed (4.8 GB → ~1.3 GB): /home on
    Azure is network storage, so the smaller file restores and saves ~3x faster."""
    from utils.materialize import _cache_dir
    d = _cache_dir()
    return os.path.join(d, "news_mirror.sqlite.gz") if d else None


def _path():
    """The working copy. On Azure the cache dir is /home — an SMB share, where SQLite's
    WAL locking does not work and every page read is a network trip — so the working
    copy lives on local disk and /home only keeps a snapshot that survives deploys."""
    snap = _snapshot_path()
    local = os.getenv("NEWS_MIRROR_DIR", "").strip()
    if not local:
        if not snap:
            return None
        if not snap.startswith("/home/"):
            return snap[:-len(".gz")]           # local dev: work file next to the snapshot
        local = "/tmp/mdp-news"
    os.makedirs(local, exist_ok=True)
    return os.path.join(local, "news_mirror.sqlite")


def _fetch_seed(snap):
    """No snapshot yet (first deploy): fetch a prepared one from Azure Blob if
    NEWS_MIRROR_SEED_BLOB names it (same storage account/container as the filings)."""
    name = os.getenv("NEWS_MIRROR_SEED_BLOB", "").strip()
    if not name or os.path.exists(snap):
        return False
    started = time.perf_counter()
    try:
        from utils.azure_blob import get_container_client
        container = get_container_client()
        if container is None:
            return False
        tmp = snap + ".seed"
        with open(tmp, "wb") as f:
            for chunk in container.get_blob_client(name).download_blob(max_concurrency=4).chunks():
                f.write(chunk)
        os.replace(tmp, snap)
        slog_warning(f"[NEWS_MIRROR] seed {name} fetched in {time.perf_counter() - started:.0f}s")
        return True
    except Exception as exc:
        slog_warning(f"[NEWS_MIRROR] seed fetch failed, building the copy instead: "
                     f"{type(exc).__name__}: {str(exc)[:160]}")
        return False


def _restore_snapshot():
    """First sync after a deploy/restart: start from the /home snapshot instead of a
    full copy. Rows changed since the snapshot are unknown, so each table is checked
    (new rows, re-fetched rows, newest blocks) before it is served again."""
    work, snap = _path(), _snapshot_path()
    if not snap or not work or os.path.exists(work):
        return False
    _fetch_seed(snap)
    if not os.path.exists(snap):
        return False
    started = time.perf_counter()
    tmp = work + ".restore"
    import gzip
    with gzip.open(snap, "rb") as src, open(tmp, "wb") as dst:
        shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
    os.replace(tmp, work)
    c = _conn()
    _schema(c)
    for key in TABLES:
        _set_state(c, f"{key}:verify", "1")
        _set_state(c, f"{key}:verify_at", time.time())
    c.commit()
    _VOCAB["terms"] = None
    _LIKE_IDS.clear()
    slog_warning(f"[NEWS_MIRROR] restored snapshot in {time.perf_counter() - started:.0f}s; verifying")
    return True


def _write_snapshot():
    """Consistent copy of the working file onto the persistent dir (backup API → local
    temp → gzip stream to /home → atomic rename)."""
    work, snap = _path(), _snapshot_path()
    if not snap or not work:
        return
    started = time.perf_counter()
    local_tmp, snap_tmp = work + ".snap", snap + ".tmp"
    import gzip
    try:
        src, dst = sqlite3.connect(work), sqlite3.connect(local_tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(local_tmp, "rb") as fin, gzip.open(snap_tmp, "wb", compresslevel=1) as fout:
            shutil.copyfileobj(fin, fout, 16 * 1024 * 1024)
        os.replace(snap_tmp, snap)
    finally:
        # A failed write (full disk) must not leave a working-file-sized temp behind.
        for leftover in (local_tmp, snap_tmp):
            try:
                os.remove(leftover)
            except FileNotFoundError:
                pass
    slog_warning(f"[NEWS_MIRROR] snapshot written in {time.perf_counter() - started:.0f}s")


def _conn():
    c = getattr(_LOCAL, "conn", None)
    if c is None:
        p = _path()
        if not p:
            raise RuntimeError("no cache dir")
        c = sqlite3.connect(p, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("PRAGMA mmap_size=268435456")
        # INSERT OR REPLACE must fire the DELETE trigger that keeps tx_words in step.
        c.execute("PRAGMA recursive_triggers=ON")
        _LOCAL.conn = c
    return c


def _schema(c):
    for key, t in TABLES.items():
        cols = ", ".join(("id INTEGER PRIMARY KEY" if col == "id" else f"{col}")
                         for col in t["columns"]) + ", norm_title TEXT"
        c.execute(f"CREATE TABLE IF NOT EXISTS {t['source']} ({cols})")
        for i, ix in enumerate(t["indexes"]):
            c.execute(f"CREATE INDEX IF NOT EXISTS ix_{key}_{i} ON {t['source']} ({ix})")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tx_search_metadata ON "
              "coreiq_av_earnings_call_transcripts "
              "(has_transcript, year DESC, q DESC, id DESC, ticker, quarter)")
    c.execute(f"CREATE TABLE IF NOT EXISTS {COMPANIES['source']} (symbol TEXT, sector TEXT)")
    c.execute(f"CREATE INDEX IF NOT EXISTS ix_avc_symbol ON {COMPANIES['source']} (symbol)")
    c.execute("CREATE TABLE IF NOT EXISTS mirror_state (k TEXT PRIMARY KEY, v TEXT)")
    _word_index(c)
    _title_index(c)
    c.commit()


def _title_index(c):
    """{key}_title_fts: trigrams of every article's norm_title, kept in step by triggers
    like tx_words. A title substring search over a year scanned ~1.4M index entries
    (282 MB for AV) — 4.5-6.6 s whenever those pages were not in memory; the trigrams
    narrow it to the candidate rows first (see _title_candidates)."""
    for key in ("av", "yf"):
        src, fts = TABLES[key]["source"], f"{key}_title_fts"
        c.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5(norm_title,
                      content='{src}', content_rowid='id', tokenize='trigram', detail=none)""")
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS {fts}_ai AFTER INSERT ON {src} BEGIN
                      INSERT INTO {fts}(rowid, norm_title) VALUES (new.id, new.norm_title); END""")
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS {fts}_ad AFTER DELETE ON {src} BEGIN
                      INSERT INTO {fts}({fts}, rowid, norm_title) VALUES ('delete', old.id, old.norm_title); END""")
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS {fts}_au AFTER UPDATE OF norm_title ON {src} BEGIN
                      INSERT INTO {fts}({fts}, rowid, norm_title) VALUES ('delete', old.id, old.norm_title);
                      INSERT INTO {fts}(rowid, norm_title) VALUES (new.id, new.norm_title); END""")
        if _get_state(c, f"{key}:title_fts") != "1":
            c.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")
            _set_state(c, f"{key}:title_fts", "1")


def _word_index(c):
    """tx_words: every word of every transcript (unicode61, accents removed, case-folded
    — the transcript column's utf8mb4_0900_ai_ci comparison), kept in step with the
    table by triggers. Backs transcript_like_ids()."""
    src = TABLES["tx"]["source"]
    c.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS tx_words USING fts5(transcript_text,
                  content='{src}', content_rowid='id', tokenize="unicode61 remove_diacritics 2", detail=none)""")
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS tx_vocab USING fts5vocab(tx_words, 'row')")
    c.execute(f"""CREATE TRIGGER IF NOT EXISTS tx_words_ai AFTER INSERT ON {src} BEGIN
                  INSERT INTO tx_words(rowid, transcript_text) VALUES (new.id, new.transcript_text); END""")
    c.execute(f"""CREATE TRIGGER IF NOT EXISTS tx_words_ad AFTER DELETE ON {src} BEGIN
                  INSERT INTO tx_words(tx_words, rowid, transcript_text) VALUES ('delete', old.id, old.transcript_text); END""")
    c.execute(f"""CREATE TRIGGER IF NOT EXISTS tx_words_au AFTER UPDATE ON {src} BEGIN
                  INSERT INTO tx_words(tx_words, rowid, transcript_text) VALUES ('delete', old.id, old.transcript_text);
                  INSERT INTO tx_words(rowid, transcript_text) VALUES (new.id, new.transcript_text); END""")
    if _get_state(c, "tx:words") != "1":
        c.execute("INSERT INTO tx_words(tx_words) VALUES ('rebuild')")
        _set_state(c, "tx:words", "1")


# tx_tri rowid = (year*10 + q) * TRI_SK + id, so ORDER BY rowid DESC is the search's
# newest-first order (year DESC, q DESC, id DESC) and a page stops early.
TRI_SK = 10_000_000
_TRI_SK = "((COALESCE({0}.year, 0) * 10 + COALESCE({0}.q, 0)) * 10000000 + {0}.id)"
# FTS5's trigram case folding leaves 'İ' (U+0130) alone, while lower() — Python's and
# MySQL's — turns it into 'i' + U+0307; index that spelling so "abi" finds "ABİLITY".
_TRI_TEXT = "replace({0}.transcript_text, char(304), 'i' || char(775))"
_TRI_TRIED = set()
TRIGRAM = os.getenv("TRANSCRIPT_TRIGRAM", "1").strip() != "0"     # 0: no build, searches use the old chain


def _trigram_index(c):
    """tx_tri: trigrams of every searchable transcript (has_transcript = 1), kept in step
    by triggers like tx_words — a new or re-fetched transcript is searchable the moment
    its row lands. Backs transcript_search(). ~165 MB for 30k transcripts; the one-time
    build (~70 s) runs here in the sync thread, once the copy is complete and no other
    thread is writing (_BLOCK_LOCK holds off the sweep)."""
    if (not TRIGRAM or _get_state(c, "tx:tri") == "1" or _get_state(c, "tx:complete") != "1"
            or copying() or "tx" in _TRI_TRIED):
        return
    _TRI_TRIED.add("tx")       # one attempt per process: a SQLite without trigram fails every time
    if int(_get_state(c, "tx:max_id", 0) or 0) >= TRI_SK:
        slog_warning("[NEWS_MIRROR][tx] ids reached 10M: trigram rowids would collide, index not built")
        return
    src = TABLES["tx"]["source"]
    sk_new, sk_old = _TRI_SK.format("new"), _TRI_SK.format("old")
    text_new, text_old = _TRI_TEXT.format("new"), _TRI_TEXT.format("old")
    # tx:rev moves in the writing transaction: readers drop word-index caches built
    # before it (_word_caches), so a new transcript is never hidden by them.
    rev = "INSERT INTO mirror_state(k, v) VALUES ('tx:rev', 1) ON CONFLICT(k) DO UPDATE SET v = v + 1;"
    started = time.perf_counter()
    with _BLOCK_LOCK:
        try:
            # A build cut short by a restart leaves the table and triggers without the flag.
            for name in ("tx_tri_ai", "tx_tri_ad", "tx_tri_au"):
                c.execute(f"DROP TRIGGER IF EXISTS {name}")
            c.execute("DROP TABLE IF EXISTS tx_tri")
            c.execute("DROP VIEW IF EXISTS tx_tri_src")
            c.execute(f"CREATE VIEW tx_tri_src AS SELECT {_TRI_SK.format(src)} AS sk, "
                      f"{_TRI_TEXT.format(src)} AS transcript_text FROM {src} WHERE has_transcript = 1")
            c.execute("""CREATE VIRTUAL TABLE tx_tri USING fts5(transcript_text, content='tx_tri_src',
                         content_rowid='sk', tokenize='trigram', detail=none)""")
            c.execute(f"""CREATE TRIGGER tx_tri_ai AFTER INSERT ON {src} WHEN new.has_transcript = 1 BEGIN
                          INSERT INTO tx_tri(rowid, transcript_text) VALUES ({sk_new}, {text_new}); {rev} END""")
            c.execute(f"""CREATE TRIGGER tx_tri_ad AFTER DELETE ON {src} WHEN old.has_transcript = 1 BEGIN
                          INSERT INTO tx_tri(tx_tri, rowid, transcript_text) VALUES ('delete', {sk_old}, {text_old}); {rev} END""")
            # One trigger, delete before insert: the other order would drop the trigrams
            # the old and new text share.
            c.execute(f"""CREATE TRIGGER tx_tri_au AFTER UPDATE ON {src} BEGIN
                          INSERT INTO tx_tri(tx_tri, rowid, transcript_text)
                              SELECT 'delete', {sk_old}, {text_old} WHERE old.has_transcript = 1;
                          INSERT INTO tx_tri(rowid, transcript_text)
                              SELECT {sk_new}, {text_new} WHERE new.has_transcript = 1;
                          {rev} END""")
            c.execute("INSERT INTO tx_tri(tx_tri) VALUES ('rebuild')")
            c.execute("INSERT INTO tx_tri(tx_tri) VALUES ('optimize')")
            _set_state(c, "tx:tri", "1")
            _set_state(c, "tx:tri_at", time.time())     # the next snapshot carries it across deploys
            c.commit()
        except Exception as exc:
            c.rollback()
            slog_warning(f"[NEWS_MIRROR][tx] trigram index not built, search keeps the word index: "
                         f"{type(exc).__name__}: {str(exc)[:160]}")
            return
    slog_warning(f"[NEWS_MIRROR][tx] trigram index built in {time.perf_counter() - started:.0f}s")


# tx_phrase indexes each '-' as this word: unicode61 splits on '-', and "same store sales"
# then matched "same-store sales" — 4,113 of its 4,441 phrase candidates on 2026-12-08.
HYPHEN_WORD = "xhyphenx"
_PHRASE_TEXT = "replace(" + _TRI_TEXT + ", '-', ' " + HYPHEN_WORD + " ')"


def _phrase_index(c):
    """tx_phrase: every word of every searchable transcript WITH its position (unicode61
    like tx_words, detail=full, '-' indexed as HYPHEN_WORD), rowid = the tx_tri sort key,
    so a phrase query streams newest first. A phrase's trigrams ("e s", "e p") sit in
    nearly every transcript: "same store sales" read 2,720 texts for a 15-row page (31 s
    on BIP live); its phrase query hands over near-exact candidates. Same trigger rules
    and build conditions as tx_tri; ~460 MB and ~65 s for 30k transcripts."""
    if (not TRIGRAM or _get_state(c, "tx:phrase") == "1" or _get_state(c, "tx:tri") != "1"
            or copying() or "phrase" in _TRI_TRIED):
        return
    _TRI_TRIED.add("phrase")
    src = TABLES["tx"]["source"]
    sk_new, sk_old = _TRI_SK.format("new"), _TRI_SK.format("old")
    text_new, text_old = _PHRASE_TEXT.format("new"), _PHRASE_TEXT.format("old")
    started = time.perf_counter()
    with _BLOCK_LOCK:
        try:
            for name in ("tx_phrase_ai", "tx_phrase_ad", "tx_phrase_au"):
                c.execute(f"DROP TRIGGER IF EXISTS {name}")
            c.execute("DROP TABLE IF EXISTS tx_phrase")
            c.execute("DROP VIEW IF EXISTS tx_phrase_src")
            c.execute(f"CREATE VIEW tx_phrase_src AS SELECT {_TRI_SK.format(src)} AS sk, "
                      f"{_PHRASE_TEXT.format(src)} AS transcript_text FROM {src} WHERE has_transcript = 1")
            c.execute("""CREATE VIRTUAL TABLE tx_phrase USING fts5(transcript_text, content='tx_phrase_src',
                         content_rowid='sk', tokenize="unicode61 remove_diacritics 2", detail=full)""")
            c.execute(f"""CREATE TRIGGER tx_phrase_ai AFTER INSERT ON {src} WHEN new.has_transcript = 1 BEGIN
                          INSERT INTO tx_phrase(rowid, transcript_text) VALUES ({sk_new}, {text_new}); END""")
            c.execute(f"""CREATE TRIGGER tx_phrase_ad AFTER DELETE ON {src} WHEN old.has_transcript = 1 BEGIN
                          INSERT INTO tx_phrase(tx_phrase, rowid, transcript_text) VALUES ('delete', {sk_old}, {text_old}); END""")
            c.execute(f"""CREATE TRIGGER tx_phrase_au AFTER UPDATE ON {src} BEGIN
                          INSERT INTO tx_phrase(tx_phrase, rowid, transcript_text)
                              SELECT 'delete', {sk_old}, {text_old} WHERE old.has_transcript = 1;
                          INSERT INTO tx_phrase(rowid, transcript_text)
                              SELECT {sk_new}, {text_new} WHERE new.has_transcript = 1; END""")
            c.execute("INSERT INTO tx_phrase(tx_phrase) VALUES ('rebuild')")
            c.execute("INSERT INTO tx_phrase(tx_phrase) VALUES ('optimize')")
            _set_state(c, "tx:phrase", "1")
            _set_state(c, "tx:tri_at", time.time())     # the next snapshot carries it across deploys
            c.commit()
        except Exception as exc:
            c.rollback()
            slog_warning(f"[NEWS_MIRROR][tx] phrase index not built, phrases keep the trigram index: "
                         f"{type(exc).__name__}: {str(exc)[:160]}")
            return
    slog_warning(f"[NEWS_MIRROR][tx] phrase index built in {time.perf_counter() - started:.0f}s")


# Vocabulary words ending in a phrase's first word that are ORed into its query
# ("pricing" → 8, "foot" → 12); past this ("e" → 13,495) the word is left out.
PHRASE_FIRST_MAX = 64


def _phrase_match(c, needle):
    """tx_phrase MATCH query for an ASCII lowercase `needle` of 2+ words: every
    transcript whose lowered text holds the needle matches it, so the LIKE check stays
    the judge. '-' becomes HYPHEN_WORD, as in the index. Inner words are whole words;
    the first may be the end of a longer word (every vocabulary word ending in it, ORed
    with the next word — tx_words holds the same words), the last the start of one (a
    prefix query). A word too costly to expand is left out, which only widens the
    candidates.
    None → fewer than two words to anchor (the trigram path serves it)."""
    needle = needle.replace("-", f" {HYPHEN_WORD} ")
    words = re.findall(r"[a-z0-9]+", needle)
    open_right = needle[-1].isalnum()
    if open_right and words and len(words[-1]) < 3:
        words, open_right = words[:-1], False      # "a*" would merge every word starting with a
    if len(words) < 2:
        return None
    firsts = [words[0]]
    if needle[0].isalnum():
        firsts = [t for t in _vocab(c) if t.endswith(words[0])] or firsts
        if len(firsts) > PHRASE_FIRST_MAX:
            words = words[1:]
            if len(words) < 2:
                return None
            firsts = [words[0]]
    star = "*" if open_right else ""
    # The longer words get a two-word phrase: with the whole tail each costs 15-120 ms
    # ("year-over-year": 369 ms a page, 20 ms this way) for the same candidates.
    second = words[1] + '"' + (star if len(words) == 2 else "")
    return " OR ".join([f'"{" ".join(words)}"{star}']
                       + [f'"{w} {second}' for w in firsts if w != words[0]])


def _get_state(c, k, default=None):
    r = c.execute("SELECT v FROM mirror_state WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def _set_state(c, k, v):
    c.execute("INSERT INTO mirror_state(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
              (k, None if v is None else str(v)))


def ready(key):
    """True once `key` ('av' / 'yf') is a complete copy and safe to serve from."""
    if not enabled():
        return False
    with _STATE_LOCK:
        if key in _READY:
            return _READY[key]
    try:
        # No _schema() here: a new index on a 4 GB copy takes ~10 s to build and
        # this runs on a page request. sync() builds it in the background.
        p = _path()
        if not p or not os.path.exists(p):
            return False     # connecting would create an empty file and block the restore
        c = _conn()
        copied = (_get_state(c, f"{key}:complete") == "1"
                  and _get_state(c, "companies:complete") == "1")
        held = _get_state(c, f"{key}:verify") == "1"
        if copied and held:
            # Held back until the copy is checked against MySQL. That check runs inside
            # a sync pass, and when it kept failing the hold outlived every pass — the
            # table was never served again and each search fell back to a 35 s scan.
            # Release it here once the grace has passed, and until then do NOT cache the
            # False: a cached False is what made the old state permanent.
            if _release_verify(c, key, "grace", grace=True):
                held = False
            else:
                return False
        ok = copied and not held
    except Exception:
        ok = False
    with _STATE_LOCK:
        _READY[key] = ok
    return ok


# ── copying ────────────────────────────────────────────────────────────────
def _db_rows(sql, params):
    from core.database import db_manager
    return db_manager.execute_query_readonly_raising(sql, params)


def _sqlite_value(v):
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", "replace")
    return v


def _insert(c, key, rows, replace=True):
    t = TABLES[key]
    cols = t["columns"] + ["norm_title"]
    marks = ", ".join("?" for _ in cols)
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    c.executemany(f"{verb} INTO {t['source']} ({', '.join(cols)}) VALUES ({marks})",
                  [tuple(_sqlite_value(r.get(col)) for col in t["columns"]) + (normalize(r.get("title")),)
                   for r in rows])


def _copy_range(c, key, where, params, order, progress=None, batch=None):
    """Copy rows matching `where` in id order, BATCH at a time. Returns rows copied.
    `progress`: state key that records the last id copied, so a copy interrupted by a
    restart resumes where it stopped."""
    t = TABLES[key]
    sel = ", ".join(t["columns"])
    done = 0
    cursor_id = params.pop("_start")
    while True:
        cmp = ">" if order == "ASC" else "<"
        batch = batch or t.get("batch", BATCH)
        rows = _db_rows(f"SELECT {sel} FROM {t['source']} WHERE id {cmp} :cur {where} "
                        f"ORDER BY id {order} LIMIT {batch}", {**params, "cur": cursor_id})
        if not rows:
            return done
        _insert(c, key, rows)
        done += len(rows)
        cursor_id = rows[-1]["id"]
        if progress:
            _set_state(c, progress, cursor_id)
        c.commit()
        if len(rows) < batch:
            return done


def _copy_companies(c):
    """Replace the (symbol, sector) copy. True if its content changed."""
    rows = sorted((r.get("symbol"), r.get("sector")) for r in
                  _db_rows(f"SELECT symbol, sector FROM {COMPANIES['source']}", {}))
    old = sorted(tuple(r) for r in c.execute(f"SELECT symbol, sector FROM {COMPANIES['source']}"))
    if rows == old and _get_state(c, "companies:complete") == "1":
        return False
    c.execute(f"DELETE FROM {COMPANIES['source']}")
    c.executemany(f"INSERT INTO {COMPANIES['source']} (symbol, sector) VALUES (?, ?)", rows)
    _set_state(c, "companies:complete", "1")
    c.commit()
    return True


def _tiers(key, top):
    """{window start: lowest id published since} for COVER_TIERS_DAYS, read once when
    the first copy starts (indexed range reads on the time column)."""
    import json
    from datetime import timedelta, timezone
    t = TABLES[key]
    out = {}
    for days in COVER_TIERS_DAYS:
        since = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)).replace(microsecond=0)
        # No id cap here: it turns this indexed time-range read into a primary-key scan
        # (timed out at 120 s). Ids above `top` are the tail's anyway.
        try:
            r = _db_rows(f"SELECT MIN(id) AS m FROM {t['source']} WHERE {t['ts']} >= :since", {"since": since})
        except Exception as exc:
            slog_warning(f"[NEWS_MIRROR][{key}] window {days}d not resolved ({type(exc).__name__}); "
                         f"it is served once the copy completes")
            continue
        if r and r[0]["m"] is not None:
            out[since.strftime("%Y-%m-%d %H:%M:%S")] = int(r[0]["m"])
    return json.dumps(out)


def _update_coverage(c, key):
    """Oldest window start whose rows are all in the copy (every chunk from the top
    down to that window's lowest id is done)."""
    import json
    if key not in ("av", "yf"):
        return
    top = int(_get_state(c, f"{key}:max_id", 0) or 0)
    size = TABLES[key]["chunk"]
    done = set(json.loads(_get_state(c, f"{key}:chunks_done", "[]")))
    lo = top + 1
    for start in sorted(range(0, top, size), reverse=True):
        if start not in done:
            break
        lo = start + 1
    tiers = json.loads(_get_state(c, f"{key}:tiers", "{}"))
    covered = [since for since, min_id in tiers.items() if min_id >= lo]
    with _STATE_LOCK:
        _COVERED[key] = min(covered) if covered else None


def _copy_table(key):
    """First copy of one table: id chunks, NEWEST first, `workers` at a time (MySQL
    reads in parallel — measured 2.5x one stream), each chunk recorded when done so a
    restart or redeploy resumes. Recent windows become servable as they complete."""
    import json
    from concurrent.futures import ThreadPoolExecutor
    t = TABLES[key]
    c = _conn()
    started = time.perf_counter()
    top = int(_get_state(c, f"{key}:max_id", 0) or 0)
    if not top:
        top = _db_rows(f"SELECT MAX(id) AS mx FROM {t['source']}", {})[0]["mx"] or 0
        _set_state(c, f"{key}:max_id", top)
        c.commit()
    if key in ("av", "yf") and _get_state(c, f"{key}:tiers") is None:
        _set_state(c, f"{key}:tiers", _tiers(key, top))
        c.commit()
    size = t["chunk"]
    done_lock = threading.Lock()
    done = set(json.loads(_get_state(c, f"{key}:chunks_done", "[]")))
    todo = [st for st in sorted(range(0, top, size), reverse=True) if st not in done]
    _update_coverage(c, key)
    rows = [0]

    def one(start):
        wc = _conn()
        for attempt in range(3):
            try:
                # Smaller reads than steady-state: several streams share MySQL's disk
                # here, and one 20k-row read of cold pages passed the 120 s timeout.
                n = _copy_range(wc, key, "AND id <= :hi", {"_start": start, "hi": min(start + size, top)},
                                "ASC", batch=min(t.get("batch", BATCH), FIRST_COPY_BATCH))
                break
            except Exception as exc:
                if attempt == 2:
                    raise
                slog_warning(f"[NEWS_MIRROR][{key}] chunk {start} retry {attempt + 1}: {type(exc).__name__}")
                time.sleep(10 * (attempt + 1))
        with done_lock:
            done.add(start)
            rows[0] += n
            _set_state(wc, f"{key}:chunks_done", json.dumps(sorted(done)))
            wc.commit()
            _update_coverage(wc, key)
        _maybe_snapshot(wc)

    with ThreadPoolExecutor(max_workers=t.get("workers", 1), thread_name_prefix=f"news-mirror-{key}") as ex:
        list(ex.map(one, todo))
    _set_state(c, f"{key}:copied_to", top)
    _set_state(c, f"{key}:complete", "1")
    # Rows copied early may have been edited while the rest copied: check the newest
    # blocks before serving (verify) and sweep the rest in the background.
    _set_state(c, f"{key}:verify", "1")
    _set_state(c, f"{key}:verify_at", time.time())
    _set_state(c, f"{key}:reconciled_at", 0)
    c.commit()
    with _STATE_LOCK:
        _READY.pop(key, None)
    slog_warning(f"[NEWS_MIRROR][{key}] first copy {rows[0]:,} rows to id {top} in "
                 f"{time.perf_counter() - started:.0f}s")


def _start_copy(key):
    with _STATE_LOCK:
        th = _COPYING.get(key)
        if th is not None and th.is_alive():
            return
    def run():
        try:
            _copy_table(key)
        except Exception as exc:
            slog_warning(f"[NEWS_MIRROR][{key}] first copy stopped (resumes in 30 s): "
                         f"{type(exc).__name__}: {str(exc)[:160]}")
            time.sleep(30)
        sync(None)          # verify + serve right away (or resume) instead of waiting for a write
    th = threading.Thread(target=run, name=f"news-mirror-copy-{key}", daemon=True)
    with _STATE_LOCK:
        _COPYING[key] = th
    th.start()


def copying():
    with _STATE_LOCK:
        return any(th.is_alive() for th in _COPYING.values())


def _tail(c, key):
    """Pull rows newer than the copied maximum. Returns rows pulled."""
    hi = int(_get_state(c, f"{key}:max_id", 0) or 0)
    n = _copy_range(c, key, "", {"_start": hi}, "ASC")
    if n:
        mx = c.execute(f"SELECT MAX(id) FROM {TABLES[key]['source']}").fetchone()[0] or hi
        _set_state(c, f"{key}:max_id", mx)
        c.commit()
    return n


def _pull_changed(c, key):
    """Re-copy in-place updates since the last completed change pass.

    The checkpoint is independent of timestamps copied by other refresh paths.
    Returns rows re-copied.
    """
    col = TABLES[key].get("changed_col")
    if not col:
        return 0
    t = TABLES[key]
    # New ids and checksum repairs can carry timestamps newer than updates to
    # older ids. MAX(local timestamp) therefore does not prove those updates
    # were copied. Keep a separate checkpoint, advanced only after a full pass.
    # Existing mirrors without a checkpoint get one catch-up pass over all ids.
    checkpoint = f"{key}:changed_through"
    since = _get_state(c, checkpoint)
    through = _db_rows(f"SELECT MAX({col}) AS through_time FROM {t['source']}", {})[0]["through_time"]
    if through is None:
        return 0
    params = {"through": through}
    where = f"{col} <= :through"
    if since:
        where += f" AND {col} >= :since"
        params["since"] = since
    ids = [r["id"] for r in _db_rows(f"SELECT id FROM {t['source']} WHERE {where}", params)]
    hi = int(_get_state(c, f"{key}:max_id", 0) or 0)
    ids = [i for i in ids if i <= hi]          # above hi: _tail's job
    sel = ", ".join(t["columns"])
    changed = 0
    for n in range(0, len(ids), 200):
        part = ids[n:n + 200]
        marks = ", ".join(f":i{k}" for k in range(len(part)))
        rows = _db_rows(f"SELECT {sel} FROM {t['source']} WHERE id IN ({marks})",
                        {f"i{k}": v for k, v in enumerate(part)})
        local = {r[0]: r[1] for r in c.execute(
            f"SELECT id, {col} FROM {t['source']} WHERE id IN ({', '.join('?' * len(part))})", part)}
        rows = [r for r in rows if local.get(r["id"]) != _sqlite_value(r.get(col))]
        if rows:
            with _BLOCK_LOCK:
                _insert(c, key, rows)
                c.commit()
            changed += len(rows)
    _set_state(c, checkpoint, _sqlite_value(through))
    c.commit()
    return changed


def _checksum_cols(key):
    t = TABLES[key]
    return t.get("checksum") or [col for col in t["columns"] if col != "id"]


def _block(key):
    return TABLES[key].get("block", BLOCK)


def _block_checksum_sql(key):
    t = TABLES[key]
    parts = ", ".join(f"IFNULL({col if '(' in col else '`' + col + '`'}, '~N~')" for col in _checksum_cols(key))
    return (f"SELECT FLOOR(id / {_block(key)}) AS b, COUNT(*) AS n, "
            f"SUM(CRC32(CONCAT_WS('|', id, {parts}))) AS h "
            f"FROM {t['source']} WHERE id BETWEEN :lo AND :hi GROUP BY b")


def _local_block_stats(c, key, lo, hi):
    import zlib
    t = TABLES[key]
    size = _block(key)
    # CHAR_LENGTH(x) → SQLite length(x) (characters, same as MySQL CHAR_LENGTH).
    cols = [re.sub(r"CHAR_LENGTH\((\w+)\)", r"length(\1)", col) for col in _checksum_cols(key)]
    out = {}
    for row in c.execute(f"SELECT id, {', '.join(cols)} FROM {t['source']} WHERE id BETWEEN ? AND ?", (lo, hi)):
        b = row[0] // size
        vals = [str(row[0])] + ["~N~" if v is None else str(v) for v in row[1:]]
        e = out.setdefault(b, [0, 0])
        e[0] += 1
        e[1] += zlib.crc32("|".join(vals).encode("utf-8"))
    return out


def _recopy_block(c, key, lo, hi):
    """Replace ids lo..hi in ONE transaction: a reader sees the old rows or the new
    ones, never a block with rows missing."""
    t = TABLES[key]
    with _BLOCK_LOCK:
        rows = _db_rows(f"SELECT {', '.join(t['columns'])} FROM {t['source']} "
                        f"WHERE id BETWEEN :lo AND :hi", {"lo": lo, "hi": hi})
        c.execute(f"DELETE FROM {t['source']} WHERE id BETWEEN ? AND ?", (lo, hi))
        _insert(c, key, rows)
        c.commit()


def _reconcile(c, key, from_id=0, duty=1.0):
    """Compare COUNT + checksum per block of ids (from `from_id` up to the copied
    maximum) with MySQL and re-copy just the blocks that differ. `duty` < 1 pauses
    after each query so MySQL spends at most that share of the time on this."""
    size = _block(key)
    hi = int(_get_state(c, f"{key}:max_id", 0) or 0)
    started = time.perf_counter()
    fixed = 0
    for lo in range((max(0, from_id) // size) * size, hi + 1, size * 10):
        top = min(hi, lo + size * 10 - 1)
        q_started = time.perf_counter()
        remote = {int(r["b"]): (int(r["n"]), int(r["h"] or 0))
                  for r in _db_rows(_block_checksum_sql(key), {"lo": lo, "hi": top})}
        if duty < 1.0:
            time.sleep((time.perf_counter() - q_started) * (1.0 / duty - 1.0))
        local = _local_block_stats(c, key, lo, top)
        for b in sorted(set(remote) | set(local)):
            if remote.get(b) != (tuple(local[b]) if b in local else None):
                _recopy_block(c, key, max(lo, b * size), min(top, b * size + size - 1))
                fixed += 1
    if fixed or not from_id:
        slog_warning(f"[NEWS_MIRROR][{key}] reconcile from id {from_id}: {fixed} block(s) "
                     f"re-copied in {time.perf_counter() - started:.0f}s")
    return fixed


def _start_sweep(key):
    """Full checksum pass in the background, one table at a time and throttled to
    SWEEP_DUTY of MySQL's time (it scans the whole table: minutes)."""
    with _STATE_LOCK:
        if key not in _SWEEP_QUEUE:
            _SWEEP_QUEUE.append(key)
    if not _SWEEP_LOCK.acquire(blocking=False):
        return                       # the running sweeper takes it from the queue

    def run():
        try:
            while True:
                with _STATE_LOCK:
                    if not _SWEEP_QUEUE:
                        return
                    k = _SWEEP_QUEUE.pop(0)
                try:
                    c = _conn()
                    _set_state(c, f"{k}:reconciled_at", time.time())
                    c.commit()
                    if _reconcile(c, k, duty=SWEEP_DUTY):
                        _changed({k})
                except Exception as exc:
                    slog_warning(f"[NEWS_MIRROR][{k}] sweep failed: {type(exc).__name__}: {str(exc)[:160]}")
        finally:
            _SWEEP_LOCK.release()
    threading.Thread(target=run, name="news-mirror-sweep", daemon=True).start()


def sync(changed_tables=None, reconcile=False):
    """Sync the copy. `changed_tables`: source tables whose write time moved (None =
    all). Called from the freshness thread; passes never overlap, and a call that
    arrives during a pass is queued and run right after it — the watcher reports a
    write only once, so dropping it would leave that edit unseen.
      new rows                  → pulled now (ids above the copied maximum)
      edits to recent rows      → the newest HOT_BLOCKS blocks are checksummed now
      edits anywhere            → full sweep in the background every RECONCILE_EVERY_S
      restored from snapshot    → full sweep before the table is served again"""
    if not enabled():
        return
    with _STATE_LOCK:
        _WANT["run"] = True
        _WANT["reconcile"] |= bool(reconcile)
        if changed_tables is None:
            _WANT["all"] = True
        else:
            _WANT["tables"] |= set(changed_tables)
    while True:
        if not _SYNC_LOCK.acquire(blocking=False):
            return                      # the running pass picks the request up
        try:
            with _STATE_LOCK:
                want = dict(_WANT)
                _WANT.update(run=False, all=False, reconcile=False, tables=set())
            if want["run"]:
                _sync_pass(None if want["all"] else want["tables"], want["reconcile"])
        finally:
            _SYNC_LOCK.release()
        with _STATE_LOCK:
            if not _WANT["run"]:
                return


def _release_verify(c, key, why, grace=False):
    """Clear the `verify` hold so `key` is served again.

    `grace=True` is the failure path: the check against MySQL did not get to run, so
    only release once VERIFY_GRACE_S has passed since the hold was set. Until then the
    table stays held and the next pass retries. Returns True when released."""
    if grace:
        try:
            held_since = float(_get_state(c, f"{key}:verify_at", 0) or 0)
        except (TypeError, ValueError):
            held_since = 0.0
        waited = time.time() - held_since
        if held_since and waited < VERIFY_GRACE_S:
            return False
        slog_warning(f"[NEWS_MIRROR][{key}] verify could not reach MySQL for "
                     f"{waited:.0f}s — serving the copy; the sweep reconciles it")
    _set_state(c, f"{key}:verify", "0")
    _set_state(c, f"{key}:reconciled_at", 0)
    c.commit()
    with _STATE_LOCK:
        _READY.pop(key, None)
    _VOCAB["terms"] = None
    _LIKE_IDS.clear()
    slog_warning(f"[NEWS_MIRROR][{key}] now serving the local copy ({why})")
    return True


def _sync_pass(changed_tables, reconcile):
    changed = set()
    try:
        _restore_snapshot()
        c = _conn()
        _schema(c)
        with _STATE_LOCK:
            _READY.clear()      # a copy that had no state table yet is re-checked
        if _get_state(c, "companies:complete") != "1" or (
                changed_tables is None or COMPANIES["source"] in changed_tables):
            if _copy_companies(c):
                changed.add("companies")
        for key, t in TABLES.items():
            if _get_state(c, f"{key}:complete") != "1":
                _start_copy(key)
                if _get_state(c, f"{key}:max_id") and (changed_tables is None or t["source"] in changed_tables):
                    # Partial copy serving recent windows: new rows and edits to the
                    # newest blocks are applied before (and while) it serves them.
                    if _tail(c, key):
                        changed.add(key)
                    hi = int(_get_state(c, f"{key}:max_id", 0) or 0)
                    if _reconcile(c, key, from_id=max(1, hi - RESTORE_HOT_BLOCKS * _block(key))):
                        changed.add(key)
                    with _STATE_LOCK:
                        _PARTIAL_OK[key] = True
                    _update_coverage(c, key)
                continue
            moved = changed_tables is None or t["source"] in changed_tables
            verify = _get_state(c, f"{key}:verify") == "1"
            # Per table: a MySQL hiccup on one of these steps used to abort the whole
            # pass, so `verify` was never cleared and the table stayed unserved until
            # the next restart — permanently, because the next restore set it again.
            try:
                if moved or verify:
                    if _tail(c, key):
                        changed.add(key)
                    if _pull_changed(c, key):
                        changed.add(key)
                    hi = int(_get_state(c, f"{key}:max_id", 0) or 0)
                    blocks = RESTORE_HOT_BLOCKS if verify else HOT_BLOCKS
                    if _reconcile(c, key, from_id=max(1, hi - blocks * _block(key))):
                        changed.add(key)
                if verify:
                    # Restored snapshot: new rows, re-fetched rows and the recent blocks
                    # are now exact — serve it; older edits are left to the sweep below.
                    _release_verify(c, key, "checked")
            except Exception as exc:
                slog_warning(f"[NEWS_MIRROR][{key}] sync step failed: "
                             f"{type(exc).__name__}: {str(exc)[:160]}")
                if verify:
                    _release_verify(c, key, "grace", grace=True)
            last = float(_get_state(c, f"{key}:reconciled_at", 0) or 0)
            if reconcile or time.time() - last >= RECONCILE_EVERY_S:
                _start_sweep(key)
        _trigram_index(c)
        _phrase_index(c)
        if ready("tx") and _get_state(c, "tx:words") == "1":
            _word_caches(c)
            _vocab(c)       # off the request path: transcript_search narrows rare-word pages with it
        _maybe_snapshot(c)
        _warm_title_indexes(c)
    except Exception as exc:
        slog_warning(f"[NEWS_MIRROR] sync failed: {type(exc).__name__}: {str(exc)[:160]}")
    finally:
        if changed:
            _changed(changed)


_TITLES_WARM = set()


def _warm_title_indexes(c):
    """Read each complete table's (time, norm_title) index once per process. After a
    restore or restart those pages are not in the OS cache, and the first keyword
    search over a year read them from disk: 3.95 s for 1.4M AV titles vs 0.19 s warm."""
    for key, t in TABLES.items():
        if key in _TITLES_WARM or _get_state(c, f"{key}:complete") != "1":
            continue
        for i, ix in enumerate(t.get("indexes", [])):
            if "norm_title" in ix:
                c.execute(f"SELECT COUNT(*) FROM {t['source']} INDEXED BY ix_{key}_{i} "
                          f"WHERE {t['ts']} > '' AND instr(norm_title, char(1)) > 0").fetchone()
        _TITLES_WARM.add(key)


def _maybe_snapshot(c):
    snap = _snapshot_path()
    if not snap or snap == _path():
        return
    in_progress = any(_get_state(c, f"{k}:complete") != "1" for k in TABLES)
    if not in_progress and any(_get_state(c, f"{k}:verify") == "1" for k in TABLES):
        return
    # During the first copy: a checkpoint every CHECKPOINT_S, so a redeploy resumes
    # from it instead of starting the copy again.
    every = CHECKPOINT_S if in_progress else SNAPSHOT_EVERY_S
    if (os.path.exists(snap) and time.time() - os.path.getmtime(snap) < every
            and os.path.getmtime(snap) > float(_get_state(c, "tx:tri_at", 0) or 0)):
        return
    if in_progress and not os.path.exists(snap) and time.time() - _BOOT < CHECKPOINT_S:
        return
    if not _SNAPSHOT_LOCK.acquire(blocking=False):
        return

    def run():
        try:
            _write_snapshot()
        except Exception as exc:
            slog_warning(f"[NEWS_MIRROR] snapshot failed: {type(exc).__name__}: {str(exc)[:160]}")
        finally:
            _SNAPSHOT_LOCK.release()
    threading.Thread(target=run, name="news-mirror-snapshot", daemon=True).start()


def start_background_copy():
    """Kick off the first full copy (resumable) off the request path, once."""
    global _STARTED
    if not enabled():
        return
    with _STATE_LOCK:
        if _STARTED:
            return
        _STARTED = True
    threading.Thread(target=sync, name="news-mirror-copy", daemon=True).start()


# ── reading ────────────────────────────────────────────────────────────────
_HINT = re.compile(r"/\*\+.*?\*/", re.S)
_INDEX_HINT = re.compile(r"\b(?:USE|FORCE|IGNORE)\s+INDEX\s*\([^)]*\)", re.I)
_MATCH = re.compile(r"MATCH\s*\(\s*([\w.]*?)title\s*\)\s*AGAINST\s*\(\s*:(\w+)\s+IN\s+BOOLEAN\s+MODE\s*\)", re.I)
_GROUP_CONCAT = re.compile(r"GROUP_CONCAT\s*\(\s*DISTINCT\s+(\w+)\s+SEPARATOR\s+'([^']*)'\s*\)", re.I)
_TITLE_LIKE = re.compile(r"(?<![\w.])([\w]+\.)?title\s+LIKE\s+:(\w+)", re.I)
_TX_ORDER = re.compile(r"ORDER BY ([^()]+?)(\s+LIMIT\b|\s*$)", re.I)
_AV_TIME_ORDER = re.compile(r"(?<![\w.])(\w+\.)?time_published_utc\s+(ASC|DESC)\b", re.I)


def _to_sqlite(sql, params):
    """Translate the repository's MySQL news SQL to SQLite with identical meaning."""
    p = {}
    for k, v in params.items():
        p[k] = _sqlite_value(v)
    sql = _HINT.sub("", sql)
    sql = _INDEX_HINT.sub("", sql)

    def _match(m):
        alias, name = m.group(1), m.group(2)
        # '+word*' terms: the Newsroom uses substring LIKE for every range up to a
        # year; this keeps that meaning for wider ranges too (a superset of the
        # FULLTEXT word-prefix match — no article that matched before is lost).
        words = [w.strip("+*") for w in str(p.pop(name)).split() if w.strip("+*")]
        conds = []
        for i, w in enumerate(words):
            k = f"{name}__{i}"
            p[k] = f"%{normalize(w)}%"
            conds.append(f"{alias}norm_title LIKE :{k}")
        return "(" + " AND ".join(conds or ["1=0"]) + ")"
    sql = _MATCH.sub(_match, sql)
    sql = _GROUP_CONCAT.sub(lambda m: f"REPLACE(GROUP_CONCAT(DISTINCT {m.group(1)}), ',', '{m.group(2)}')", sql)

    def _like(m):
        alias, name = m.group(1) or "", m.group(2)
        if name in p and isinstance(p[name], str):
            p[name] = normalize(p[name])
        return f"{alias}norm_title LIKE :{name}"
    sql = _TITLE_LIKE.sub(_like, sql)
    # MySQL walks idx_av_time_id (time_published_utc DESC, id ASC), so equal
    # timestamps come out with id running opposite to the time direction; SQLite's
    # tie order is arbitrary and would pick different rows at a LIMIT edge.
    sql = _AV_TIME_ORDER.sub(
        lambda m: f"{m.group(0)}, {m.group(1) or ''}id {'DESC' if m.group(2).upper() == 'ASC' else 'ASC'}", sql)
    # Transcript lists sort on (…, year, q) indexes whose last key is the primary key,
    # scanned in the ORDER BY's direction: ties come out by id in that same direction.
    if ("coreiq_av_earnings_call_transcripts" in sql and not re.search(r"\bDISTINCT\b", sql, re.I)
            and not re.search(r"\bGROUP\s+BY\b", sql, re.I)):
        sql = _TX_ORDER.sub(_tx_tie, sql)
    return sql, p


def _tx_tie(m):
    terms = m.group(1)
    if re.search(r"(?<![\w.])id\b", terms, re.I):
        return m.group(0)
    last = terms.strip().split(",")[-1].split()
    direction = last[-1].upper() if last and last[-1].upper() in ("ASC", "DESC") else "ASC"
    return f"ORDER BY {terms.rstrip()}, id {direction}{m.group(2)}"


# SQLite stores DATETIME as text. MySQL hands back datetime objects for these columns
# AND for anything computed from them (MIN/MAX(...) AS ts), so restore by value shape.
_DATETIME_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


_TITLE_FTS_MAX = 6000      # candidates; above this the time-ordered scan reaches LIMIT sooner
_NORM_LIKE = re.compile(r"(?<![\w.])((\w+\.)?)norm_title LIKE :(\w+)")
_YF_TIME_ORDER = re.compile(r"(?<![\w.])(\w+\.)?published_at\s+(ASC|DESC)\b(?!\s*,)", re.I)


def _title_candidates(c, sql, p):
    """Add `AND id IN (trigram candidates)` to each plain `norm_title LIKE '%word%'`.
    Same rows: every title containing the word contains all its trigrams, and the LIKE
    still decides. Skipped for words under 3 characters or with % / _ (wildcards in the
    original LIKE), and for common words, where the scan finds its LIMIT in the newest
    rows first ('quarterly': scan 0.05 s, candidates 2.2 s; 'tariff': 5.9 s vs 0.7 s)."""
    keys = [k for k in ("av", "yf") if TABLES[k]["source"] in sql]
    if len(keys) != 1 or _get_state(c, f"{keys[0]}:title_fts") != "1":
        return sql
    fts = f"{keys[0]}_title_fts"

    def narrow(m):
        alias, name = m.group(1), m.group(3)
        value = p.get(name)
        if not (isinstance(value, str) and len(value) >= 5 and value[0] == value[-1] == "%"):
            return m.group(0)
        word = value[1:-1]
        if "%" in word or "_" in word:
            return m.group(0)
        match = " AND ".join('"' + g.replace('"', '""') + '"'
                             for g in sorted({word[i:i + 3] for i in range(len(word) - 2)}))
        n = c.execute(f"SELECT COUNT(*) FROM (SELECT rowid FROM {fts} WHERE {fts} MATCH ? "
                      f"LIMIT {_TITLE_FTS_MAX + 1})", (match,)).fetchone()[0]
        if n > _TITLE_FTS_MAX:
            return m.group(0)
        p[f"{name}__fts"] = match
        return f"({m.group(0)} AND {alias}id IN (SELECT rowid FROM {fts} WHERE {fts} MATCH :{name}__fts))"
    narrowed = _NORM_LIKE.sub(narrow, sql)
    if narrowed != sql and keys[0] == "yf":
        # The scan returned equal timestamps in ix_yf_2 order (published_at, norm_title,
        # id); keep that order so the same rows survive a LIMIT edge.
        narrowed = _YF_TIME_ORDER.sub(
            lambda m: f"{m.group(0)}, {m.group(1) or ''}norm_title {m.group(2)}, {m.group(1) or ''}id {m.group(2)}",
            narrowed)
    return narrowed


def query(sql, params):
    """Run repository news SQL against the copy. Rows as dicts, datetimes restored."""
    sql2, p2 = _to_sqlite(sql, params)
    c = _conn()
    sql2 = _title_candidates(c, sql2, p2)
    out = []
    for row in c.execute(sql2, p2):
        d = dict(row)
        for k, v in d.items():
            if isinstance(v, str) and len(v) == 19 and _DATETIME_TEXT.match(v):
                try:
                    d[k] = datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    pass
        out.append(d)
    return out


def on_change(name, keys, fn):
    """Call `fn` after the copy of any of `keys` ('av', 'yf', 'tx', 'companies')
    took new or corrected rows. Keyed by `name`, so re-registering replaces."""
    with _STATE_LOCK:
        _ON_CHANGE[name] = (set(keys), fn)


def _changed(keys):
    """The copy now differs from what readers cached: rebuild the disk caches built
    from it (they may have been rebuilt from the copy a moment BEFORE it caught up),
    then clear the in-memory caches."""
    if "tx" in keys:
        _VOCAB["terms"] = None          # new or changed transcripts may add words
        _LIKE_IDS.clear()
    keys = {k for k in keys if k == "companies" or ready(k)}
    if not keys:
        return
    tables = {TABLES[k]["source"] for k in keys if k in TABLES}
    if "companies" in keys:
        tables.add(COMPANIES["source"])
    try:
        from utils.freshness import rebuild_readers
        rebuild_readers(tables)
    except Exception:
        pass
    try:
        from utils.persist import on_tables_moved
        on_tables_moved(tables)
    except Exception:
        pass
    with _STATE_LOCK:
        fns = [fn for ks, fn in _ON_CHANGE.values() if ks & keys]
    for fn in fns:
        try:
            fn()
        except Exception:
            pass


_VOCAB = {"terms": None}
# keyword -> ids. The vocabulary scan below is a substring test over every distinct word
# in the corpus, so paging ("load more") would repeat it per click. Cleared whenever the
# copy changes, next to _VOCAB.
_LIKE_IDS = {}
_FOLD = {}                  # non-ASCII char -> its one-char case/accent fold, or None


def _fold_char(ch):
    f = _FOLD.get(ch, "")
    if f == "":
        n = normalize(ch)
        # Exactly one non-ignorable character keeps every position where it was;
        # anything else (ß→ss, æ, soft hyphen, zero-width space) → ask MySQL.
        f = n if len(n) == 1 and unicodedata.category(ch) not in ("Cf", "Mn", "Me", "Cc") else None
        _FOLD[ch] = f
    return f


_ASCII_RUNS = re.compile(r"[\x00-\x7f]+")


def locate_ci(needle, text):
    """MySQL LOCATE(needle, text) under utf8mb4_0900_ai_ci (1-based, 0 = absent), or
    None when it can't be reproduced exactly here (caller asks MySQL)."""
    if not needle.isascii():
        return None
    n = needle.lower()
    if text.isascii():
        return text.lower().find(n) + 1
    # Fold only the few distinct non-ASCII characters, with replace(): set(text) plus
    # translate() over a 42 KB transcript cost ~1.3 ms — most of a 10,000-row export.
    table = {}
    for ch in set(_ASCII_RUNS.sub("", text)):
        f = _fold_char(ch)
        if f is None:
            return None
        if f != ch:
            table[ch] = f
    if any(table.get(f, f) != f for f in table.values()):     # a fold that would chain
        return text.translate({ord(k): v for k, v in table.items()}).lower().find(n) + 1
    for ch, f in table.items():
        text = text.replace(ch, f)
    return text.lower().find(n) + 1


def transcript_windows(ids, needle, before, width):
    """{id: SUBSTRING(transcript_text, GREATEST(1, LOCATE(needle, text) - before), width)}
    for the ids answerable exactly from the copy; the rest are left out (ask MySQL)."""
    if not ready("tx"):
        return {}
    c = _conn()
    out = {}
    for n in range(0, len(ids), 500):
        part = ids[n:n + 500]
        for rid, text in c.execute(
                f"SELECT id, transcript_text FROM {TABLES['tx']['source']} "
                f"WHERE id IN ({', '.join('?' * len(part))})", part):
            text = text or ""
            pos = locate_ci(needle, text)
            if pos is None:
                continue
            start = max(1, pos - before)
            out[rid] = text[start - 1:start - 1 + width]
    return out


def _word_caches(c):
    """Drop the word-index caches when transcripts changed since they were built:
    tx:rev moves inside the transaction that changes a row (tx_tri triggers), while
    _changed() only runs at the end of a sync pass."""
    rev = _get_state(c, "tx:rev")
    if _VOCAB.get("rev") != rev:
        _VOCAB["terms"] = None
        _LIKE_IDS.clear()
        _VOCAB["rev"] = rev


def _vocab(c):
    terms = _VOCAB["terms"]
    if terms is None:
        started = time.perf_counter()
        terms = _VOCAB["terms"] = [r[0] for r in c.execute("SELECT term FROM tx_vocab")]
        elapsed_ms = (time.perf_counter() - started) * 1000
        log_timing("TRANSCRIPT_LOCAL_VOCAB_LOAD", elapsed_ms, f"terms={len(terms)}",
                   level="WARNING" if elapsed_ms > 500 else "INFO")
    return terms


def transcript_like_ids(keyword):
    """ids of transcripts (has_transcript = 1) whose text matches LIKE '%keyword%' — the
    rows MySQL's LIKE returns (verified identical on 13 keywords) — from the word index,
    in milliseconds instead of a 6-14 s scan of 2 GB of text. A keyword of letters and
    digits can only occur inside one word, so "words containing it" is exact.
    None → not answerable here (copy not ready, or the keyword has other characters):
    the caller runs its MySQL query."""
    kw = normalize((keyword or "").strip())
    if not kw or not ready("tx"):
        return None
    try:
        _word_caches(_conn())
    except Exception:
        pass
    if not kw.isalnum():
        return _phrase_like_ids((keyword or "").strip(), kw)
    cached = _LIKE_IDS.get(kw)
    if cached is not None:
        return cached
    if len(_LIKE_IDS) >= 512:
        _LIKE_IDS.clear()
    try:
        c = _conn()
        if _get_state(c, "tx:words") != "1":
            return None
        terms = _vocab(c)
        started = time.perf_counter()
        hits = [t for t in terms if kw in t]
        if not hits:
            _LIKE_IDS[kw] = []
            return []
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in hits)
        src = TABLES["tx"]["source"]
        ids = [r[0] for r in c.execute(
            f"SELECT id FROM {src} INDEXED BY ix_tx_1 WHERE has_transcript = 1 "
            "AND id IN (SELECT rowid FROM tx_words WHERE tx_words MATCH ?)", (match,))]
        elapsed_ms = (time.perf_counter() - started) * 1000
        log_timing("TRANSCRIPT_LOCAL_MATCH_IDS", elapsed_ms,
                   f"keyword={kw[:80]!r} terms={len(hits)} rows={len(ids)}",
                   level="WARNING" if elapsed_ms > 500 else "INFO")
        _LIKE_IDS[kw] = ids
        return ids
    except Exception as exc:
        slog_warning(f"[NEWS_MIRROR][tx] word index lookup failed, using MySQL: {type(exc).__name__}: {str(exc)[:120]}")
        return None


def _phrase_like_ids(raw, kw):
    """LIKE '%keyword%' for a keyword with spaces or punctuation ("supply chain",
    "GLP-1", "e-commerce"), still exact and still local.

    Every letters-and-digits token of the keyword must occur inside some word of a
    matching transcript, so the word index narrows the candidates to the transcripts
    holding all tokens; the literal keyword is then confirmed against the copy's own
    text as a lowercase substring — byte-for-byte the rule these keywords always got
    from MySQL (data/transcript_infix.literal_match_sql: LOWER(keyword) in LOWER(text),
    no accent folding), so results do not change, only where they are computed. They
    used to go to MySQL batches that read every transcript's text and ran out of their
    20 s budget across all companies, so the export failed.
    None → not answerable exactly here (non-ASCII, no tokens, copy not ready)."""
    if not raw.isascii():
        return None
    cached = _LIKE_IDS.get(kw)
    if cached is not None:
        return cached
    tokens = sorted(set(re.findall(r"[a-z0-9]+", kw)), key=len, reverse=True)
    if not tokens:
        return None
    # Narrow on the 3+ character tokens only: "1" in "GLP-1" matches thousands of
    # vocabulary terms (every number with a 1). The literal check below keeps it exact.
    tokens = [tok for tok in tokens if len(tok) >= 3] or tokens
    started = time.perf_counter()
    candidates = None
    for token in tokens:
        part = transcript_like_ids(token)
        if part is None:
            return None
        candidates = set(part) if candidates is None else candidates & set(part)
        if not candidates:
            _LIKE_IDS[kw] = []
            return []
    ordered = sorted(candidates)
    needle = raw.lower()
    src = TABLES["tx"]["source"]
    ids = []
    try:
        c = _conn()
        for n in range(0, len(ordered), 500):
            batch = ordered[n:n + 500]
            for rid, text in c.execute(
                    f"SELECT id, transcript_text FROM {src} WHERE id IN ({', '.join('?' * len(batch))})", batch):
                if needle in (text or "").lower():
                    ids.append(rid)
    except Exception as exc:
        slog_warning(f"[NEWS_MIRROR][tx] phrase lookup failed, using MySQL: {type(exc).__name__}: {str(exc)[:120]}")
        return None
    elapsed_ms = (time.perf_counter() - started) * 1000
    log_timing("TRANSCRIPT_LOCAL_PHRASE_IDS", elapsed_ms,
               f"keyword={raw[:80]!r} candidates={len(ordered)} rows={len(ids)}",
               level="WARNING" if elapsed_ms > 500 else "INFO")
    if len(_LIKE_IDS) >= 512:
        _LIKE_IDS.clear()
    _LIKE_IDS[kw] = ids
    return ids


SHORT_SCAN_BUDGET_S = float(os.getenv("TRANSCRIPT_SHORT_SCAN_BUDGET_S", "8"))


def transcript_state():
    """(searchable transcripts, newest searchable id, tx:changed_through) in the copy, or
    None when it cannot serve. The repository compares it with MySQL before using the copy."""
    if not ready("tx"):
        return None
    try:
        c = _conn()
        n, max_id = c.execute(f"SELECT COUNT(*), MAX(id) FROM {TABLES['tx']['source']} INDEXED BY ix_tx_1 "
                              "WHERE has_transcript = 1").fetchone()
        return int(n or 0), int(max_id or 0), _get_state(c, "tx:changed_through")
    except Exception:
        return None


def transcript_search(keyword, tickers=(), year=None, q=None, limit=50, offset=0, after=None, text=True,
                      window=None):
    """Transcripts whose text holds `keyword` as a lowercase literal substring — the
    MySQL path's rule (data/transcript_infix.literal_match_sql; `keyword.lower() in
    text.lower()`) — newest first (year, q, id DESC): rows of id, ticker, year,
    quarter, q (+ transcript_text when `text`). `limit=None` → every match.
    `window=(before, width)`: transcript_text is instead the export window that
    transcript_windows() would cut, read in the same pass (None where the copy cannot
    reproduce MySQL's LOCATE exactly — the caller asks MySQL for those).

    3+ characters: the trigram index gives the candidates (a superset — every trigram
    of the keyword occurs in the text) in newest-first order, and each candidate's
    text is checked, so a first page reads ~a page of transcripts. Shorter keywords
    have no trigram: the same check over transcripts in newest-first order, within
    SHORT_SCAN_BUDGET_S (4x for exports). None → not answerable here (copy or index
    not ready, a non-ASCII keyword — matched under the column's accent-insensitive
    collation, which this check does not reproduce — or a short scan over budget):
    use the old chain."""
    kw = (keyword or "").strip()
    if not TRIGRAM or not kw or not kw.isascii() or not ready("tx"):
        return None
    import json
    started = time.perf_counter()
    try:
        c = _conn()
        if (_get_state(c, "tx:tri") != "1"
                or int(_get_state(c, "tx:max_id", 0) or 0) >= TRI_SK):
            return None
        src = TABLES["tx"]["source"]
        sk = _TRI_SK.format(src)
        needle, params, scope = kw.lower(), [], None
        _word_caches(c)
        phrase = (_phrase_match(c, needle) if len(needle) >= 3 and _get_state(c, "tx:phrase") == "1"
                  else None)
        if len(needle) >= 3:
            if phrase:
                index = "tx_phrase"
                params.append(phrase)
            else:
                index = "tx_tri"
                grams = dict.fromkeys(needle[i:i + 3] for i in range(len(needle) - 2))
                params.append(" AND ".join('"' + g.replace('"', '""') + '"' for g in grams))
            where = [f"{index} MATCH ?"]
            if year is not None:
                where.append("rowid BETWEEN ? AND ?")
                params += [(year * 10 + (q or 0)) * TRI_SK, (year * 10 + (q or 9)) * TRI_SK + TRI_SK - 1]
            if after is not None:
                where.append("rowid < ?")
                params.append((after[0] * 10 + after[1]) * TRI_SK + after[2])
            if tickers:
                # The scope's rowids, matched against the candidate stream in Python. In
                # the query (rowid IN …) FTS5 probes every trigram per rowid: 0.7-0.95 s
                # for a 30-company watchlist; a JOIN reads every match before ordering.
                scope = {r[0] for r in c.execute(
                    f"SELECT {sk} FROM {src} WHERE has_transcript = 1 "
                    "AND ticker IN (SELECT value FROM json_each(?))", (json.dumps(list(tickers)),))}
            sql = f"SELECT rowid FROM {index} WHERE {' AND '.join(where)} ORDER BY rowid DESC"
            deadline = None
        else:
            where = ["has_transcript = 1"]
            if year is not None:
                where.append("year = ?")
                params.append(year)
            if q is not None:
                where.append("q = ?")
                params.append(q)
            if after is not None:
                where.append("(year, q, id) < (?, ?, ?)")
                params += list(after)
            if tickers:
                where.append("ticker IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(list(tickers)))
            sql = f"SELECT {sk} FROM {src} WHERE {' AND '.join(where)} ORDER BY year DESC, q DESC, id DESC"
            # Exports run in a background job and read ~10,000 texts: 4x the page budget.
            deadline = started + SHORT_SCAN_BUDGET_S * (4 if limit is None or limit > 1000 else 1)
        # The check runs in SQLite: lower() in Python cost ~4 s per GB of text. LIKE folds
        # ASCII case only, which for an ASCII keyword equals lower() except in a text
        # holding 'İ' or the Kelvin sign (lower() makes them ASCII): those few rows come
        # back whole and are checked in Python.
        odd = "instr(transcript_text, char(304)) + instr(transcript_text, char(8490)) > 0"
        pattern = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cols = "id, ticker, year, quarter, q" + (", transcript_text" if text or window else "")
        # The word index narrows the candidates whose text is read. Every run of 3+
        # letters/digits in the keyword sits inside a word of each match, so these ids
        # are a superset — "tariff": 4,336 ids against 20,862 trigram candidates, which
        # cost a page 134 ms instead of 30 ms. Pages use it only with the vocabulary
        # already in memory (the sync thread keeps it loaded; loading takes ~1 s).
        # A phrase query's candidates are already near-exact.
        tokens = {t for t in re.findall(r"[a-z0-9]+", needle) if len(t) >= 3} if len(needle) >= 3 and not phrase else ()

        def word_ids():
            if _get_state(c, "tx:words") != "1":
                return None
            terms, found = _vocab(c), None
            for token in tokens:
                # Inside >1,000 vocabulary words ("the", "100") a token narrows little and
                # its OR-query costs ~1 s.
                if sum(token in t for t in terms) > 1000:
                    continue
                part = transcript_like_ids(token)
                if part is None:
                    return None
                found = set(part) if found is None else found & set(part)
            return found

        words = word_ids() if tokens and (limit is None or limit > 1000 or _VOCAB["terms"] is not None) else None
        def check(part):
            """The candidates of `part` that match, in order — on this thread's connection."""
            got = {r["id"]: r for r in _conn().execute(
                f"SELECT {cols}, CASE WHEN {odd} THEN transcript_text END AS odd FROM {src} "
                f"WHERE id IN ({', '.join('?' * len(part))}) AND has_transcript = 1 "
                f"AND (transcript_text LIKE ? ESCAPE '\\' OR {odd})",
                [s % TRI_SK for s in part] + [pattern])}
            found = []
            for s in part:
                r = got.get(s % TRI_SK)
                if (r is None or (year is not None and r["year"] != year)
                        or (q is not None and r["q"] != q)
                        or (r["odd"] is not None and needle not in r["odd"].lower())):
                    continue
                row = {k: r[k] for k in ("id", "ticker", "year", "quarter", "q")}
                if window:
                    full = r["transcript_text"] or ""
                    pos = locate_ci(kw, full)
                    start = max(1, (pos or 0) - window[0])
                    row["transcript_text"] = None if pos is None else full[start - 1:start - 1 + window[1]]
                elif text:
                    row["transcript_text"] = r["transcript_text"]
                found.append(row)
            return found

        cur = c.execute(sql, params)
        size, read = 32, 0

        def next_part():
            nonlocal size, read
            while True:
                fetched = cur.fetchmany(size)
                if not fetched:
                    return None
                size = min(size * 4, 512)
                part = [r[0] for r in fetched if (scope is None or r[0] in scope)
                        and (words is None or r[0] % TRI_SK in words)]
                if part:
                    read += len(part)
                    return part

        # Exports read ~10,000 texts: 8 readers in ordered waves (the window pass they
        # replace read with 14; one reader took 5.6 s for "tariff"'s 4,336 on a cold disk).
        pool = None
        if limit is None or limit > 1000:
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tx-search")
        rows, skip = [], max(0, int(offset or 0))
        try:
            while limit is None or len(rows) < limit:
                wave = [part for part in (next_part() for _ in range(8 if pool else 1)) if part]
                if not wave:
                    break
                for found in (pool.map(check, wave) if pool else map(check, wave)):
                    for row in found:
                        if skip:
                            skip -= 1
                        elif limit is None or len(rows) < limit:
                            rows.append(row)
                if deadline and time.perf_counter() > deadline:
                    log_timing("TRANSCRIPT_LOCAL_SHORT_SCAN_BUDGET", (time.perf_counter() - started) * 1000,
                               f"keyword={kw!r} read={read}", level="WARNING")
                    return None
        finally:
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:
        slog_warning(f"[NEWS_MIRROR][tx] trigram search failed, using the old path: "
                     f"{type(exc).__name__}: {str(exc)[:120]}")
        return None
    elapsed_ms = (time.perf_counter() - started) * 1000
    log_timing("TRANSCRIPT_LOCAL_TRIGRAM", elapsed_ms,
               f"keyword={kw[:80]!r} phrase={bool(phrase)} read={read} rows={len(rows)} offset={offset} limit={limit}",
               level="WARNING" if elapsed_ms > 500 else "INFO")
    return rows


_DATE_FROM_PARAMS = ("date_from", "d1")
_ID_PARAM = re.compile(r"^i\d+$")


def _partial_covers(key, params):
    """While the first copy is still running: True if this query only reads rows the
    copy already holds — a news query starting inside a fully copied recent window, or
    a by-id lookup of rows that are all present."""
    if key not in ("av", "yf") or not enabled():
        return False
    with _STATE_LOCK:
        frm, ok = _COVERED.get(key), _PARTIAL_OK.get(key)
    if not ok:
        return False
    try:
        c = _conn()
        if _get_state(c, "companies:complete") != "1":
            return False
        if params and all(_ID_PARAM.match(k) for k in params):
            ids = list(params.values())
            got = c.execute(f"SELECT COUNT(*) FROM {TABLES[key]['source']} WHERE id IN "
                            f"({', '.join('?' * len(ids))})", ids).fetchone()[0]
            return got == len(set(ids))
        if not frm:
            return False
        lo = next((params[k] for k in _DATE_FROM_PARAMS if params.get(k) is not None), None)
        if lo is None:
            return False
        lo = _sqlite_value(lo)
        if len(lo) == 10:
            lo += " 00:00:00"
        return lo >= frm
    except Exception:
        return False


def run(sql, params, key):
    """MySQL result for `sql`, served from the copy when it is complete (or, during the
    first copy, when it only reads rows already copied)."""
    try:
        from utils.persist import record
        record(sql)        # a persisted result read from the copy still tracks its tables
    except Exception:
        pass
    if ready(key) or _partial_covers(key, params):
        try:
            return query(sql, params)
        except Exception as exc:
            slog_warning(f"[NEWS_MIRROR][{key}] local query failed, using MySQL: "
                         f"{type(exc).__name__}: {str(exc)[:160]}")
    from core.database import db_manager
    return db_manager.execute_query_readonly(sql, params)
