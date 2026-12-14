"""Every 8-K / 6-K EX-99 exhibit: investor presentations, call transcripts, shareholder letters,
press releases and other exhibits.

The market-data-updates pipeline (production/SEC/coreiq_sec_filing_downloader.py) saves them to
the SEC filings container, one folder per filing:

    <TICKER>/<YEAR>/<FORM>/filing_<N>/presentation/<ACCESSION_NO_DASHES>/
        presentation.meta.json   always written; its "presentations" list is the truth
        <exhibit>.htm | .pdf     the saved exhibit(s)
        *.jpg / *.png / *.gif    pictures the .htm links to by relative name

The portal is READ-ONLY here: nothing in this module writes to the container or to MySQL.

Listing: rows of coreiq_filing_document_logs (event_type='presentation_saved', status='ok') say
which folders exist, so no container scan is needed. Those rows can be stale (a deck deleted
later as wrong still has its row), so each folder's presentation.meta.json is read and every
entry whose blob is gone is dropped. "kind" also comes from the meta file, not the log row: the
pipeline still re-labels items, so the result is cached for minutes only.

Viewing: an .htm exhibit shows its pictures through relative <img src="x.jpg"> links. Streamlit
cannot proxy a blob folder, so the HTML is fetched here and only those relative picture names are
pointed at short-lived read-only SAS URLs for the exact blobs in that folder. PDFs open directly
through a read-only SAS URL.
"""

from __future__ import annotations

import json
import posixpath
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote

import streamlit as st

from utils.azure_blob import _get_azure_config, get_container_client
from utils.server_logger import log_structured_error, log_warning

KINDS: Tuple[Tuple[str, str], ...] = (
    ("deck", "Decks"),
    ("transcript", "Transcripts"),
    ("shareholder_letter", "Shareholder letters"),
    ("press_release", "Press releases"),
    ("other", "Other exhibits"),
)
_KNOWN_KINDS = {k for k, _ in KINDS}
# Document Type dropdown label -> kind. Shown after the SEC form types.
PRESENTATION_DOC_TYPES: Dict[str, str] = {
    "Investor Presentations": "deck",
    "Call Transcripts": "transcript",
    "Shareholder Letters": "shareholder_letter",
    "Press Releases": "press_release",
    "Other Exhibits": "other",
}
META_NAME = "presentation.meta.json"
SAS_TTL = timedelta(hours=2)
_LIST_TTL_SECONDS = 600          # kind can change on the pipeline side: keep this short


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

@st.cache_resource(show_spinner=False)
def _container():
    return get_container_client()


def _folder_listing(folder: str) -> Optional[Set[str]]:
    """Names of every blob directly inside ``folder`` (no trailing slash); None on error."""
    container = _container()
    if container is None:
        return None
    prefix = folder.rstrip("/") + "/"
    try:
        return {b.name for b in container.list_blobs(name_starts_with=prefix)
                if "/" not in b.name[len(prefix):]}
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="list_presentation_folder", context=folder)
        return None


def _read_blob(name: str) -> Optional[bytes]:
    container = _container()
    if container is None:
        return None
    try:
        return container.get_blob_client(name).download_blob().readall()
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="download_presentation_blob", context=name)
        return None


def sas_url(blob_name: str, content_type: Optional[str] = None) -> Optional[str]:
    """Read-only URL for ONE blob, valid for SAS_TTL. Signed locally with the account key."""
    try:
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas
    except ImportError:
        return None
    account, key, container_name = _get_azure_config()
    if not (account and key and container_name):
        return None
    try:
        now = datetime.now(timezone.utc)
        token = generate_blob_sas(
            account_name=account, container_name=container_name, blob_name=blob_name,
            account_key=key, permission=BlobSasPermissions(read=True),
            start=now - timedelta(minutes=5), expiry=now + SAS_TTL,
            content_type=content_type, content_disposition="inline" if content_type else None,
        )
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="sign_blob_sas", context=blob_name)
        return None
    return (f"https://{account}.blob.core.windows.net/{container_name}/"
            f"{quote(blob_name, safe='/')}?{token}")


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

class _Incomplete(Exception):
    """Raised inside a cached function so that a result hit by an error is not cached.

    st.cache_data stores return values only: a transient storage / DB error would otherwise hide
    a company's documents (or show "could not be loaded") for the whole cache period.
    """

    def __init__(self, result):
        super().__init__("incomplete result")
        self.result = result


def _log_rows(ticker: str) -> List[dict]:
    """Raises on a DB error (an empty list would be cached as "no documents")."""
    from core.database import db_manager
    return db_manager.execute_query_readonly_raising(
        """
        SELECT id, form_type, filing_date, accession_number, meta_json
        FROM coreiq_filing_document_logs
        WHERE ticker = :ticker AND event_type = 'presentation_saved' AND status = 'ok'
        ORDER BY filing_date DESC, id DESC
        """,
        {"ticker": ticker},
    )


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _date_str(value) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value or "")[:10]


def _folders_from_log(rows: List[dict]) -> Dict[str, dict]:
    """folder -> fallback filing fields from the newest log row naming it."""
    folders: Dict[str, dict] = {}
    for row in rows:
        for entry in _as_dict(row.get("meta_json")).get("presentations") or []:
            blob = (entry or {}).get("blob") or ""
            if "/presentation/" not in blob:
                continue
            folder = posixpath.dirname(blob)
            folders.setdefault(folder, {
                "form_type": row.get("form_type") or "",
                "filing_date": _date_str(row.get("filing_date")),
                "accession_number": row.get("accession_number") or "",
            })
    return folders


def _items_for_folder(folder: str, fallback: dict, ticker: str) -> Optional[List[dict]]:
    """The folder's documents; [] if the folder or its meta file is gone; None on a read error."""
    names = _folder_listing(folder)
    if names is None:
        return None
    if not names:
        return []                        # folder gone: show nothing from it
    meta_blob = f"{folder}/{META_NAME}"
    if meta_blob not in names:
        return []
    raw_meta = _read_blob(meta_blob)
    if raw_meta is None:
        return None
    meta = _as_dict(raw_meta)
    items = []
    for entry in meta.get("presentations") or []:
        if not isinstance(entry, dict):
            continue
        blob = entry.get("blob") or ""
        if not blob and entry.get("document"):
            blob = f"{folder}/{entry['document']}"
        if blob not in names:
            continue                     # named but deleted later: never show a broken link
        kind = (entry.get("kind") or "deck").strip()
        if kind not in _KNOWN_KINDS:
            continue
        document = entry.get("document") or posixpath.basename(blob)
        items.append({
            "ticker": ticker,
            "kind": kind,
            "blob": blob,
            "folder": folder,
            "document": document,
            "label": (entry.get("description") or "").strip() or document,
            "exhibit_type": entry.get("exhibit_type") or "",
            "form_type": meta.get("form_type") or fallback.get("form_type", ""),
            "filing_date": _date_str(meta.get("filing_date")) or fallback.get("filing_date", ""),
            "accession_number": meta.get("accession_number") or fallback.get("accession_number", ""),
            "ext": posixpath.splitext(blob)[1].lower(),
        })
    return items


def list_presentations(ticker: str) -> Dict[str, List[dict]]:
    """{kind: [item, ...]} for ``ticker``, newest filing_date first. Only blobs that exist.

    A result hit by a storage / DB error is returned (what could be read) but not cached.
    """
    try:
        return _list_presentations_cached((ticker or "").strip().upper())
    except _Incomplete as partial:
        return partial.result


@st.cache_data(ttl=_LIST_TTL_SECONDS, show_spinner=False, max_entries=200)
def _list_presentations_cached(ticker: str) -> Dict[str, List[dict]]:
    grouped: Dict[str, List[dict]] = {k: [] for k, _ in KINDS}
    if not ticker:
        return grouped
    if _container() is None:
        raise _Incomplete(grouped)
    try:
        folders = _folders_from_log(_log_rows(ticker))
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="read_presentation_log", context=ticker)
        raise _Incomplete(grouped)
    if not folders:
        return grouped
    with ThreadPoolExecutor(max_workers=min(8, len(folders))) as pool:
        results = list(pool.map(lambda f: _items_for_folder(f, folders[f], ticker), folders))
    failed = sum(1 for r in results if r is None)
    seen = set()
    for items in results:
        if items is None:
            continue
        for item in items:
            if item["blob"] in seen:
                continue
            seen.add(item["blob"])
            grouped[item["kind"]].append(item)
    for kind in grouped:
        grouped[kind].sort(key=lambda i: (i["filing_date"], i["accession_number"], i["document"]),
                           reverse=True)
    if failed:
        log_warning(f"[PRESENTATIONS] {ticker}: {failed} of {len(folders)} folders could not be "
                    f"read; not caching this list")
        raise _Incomplete(grouped)
    dropped = len(folders) - len({i["folder"] for g in grouped.values() for i in g})
    if dropped:
        log_warning(f"[PRESENTATIONS] {ticker}: {dropped} of {len(folders)} logged folders "
                    f"have nothing to show (deleted or empty)")
    return grouped


def logged_kinds_by_year(ticker: str) -> Dict[str, Set[str]]:
    """{filing year: {kind, ...}} from the log table alone: one indexed query, no blob calls.

    Cheap enough to run on every page load, so it only decides which Year / Document Type
    options to offer. The documents themselves come from list_presentations (meta + blob checks).
    A DB error gives {} for this run only (not cached).
    """
    try:
        return _logged_kinds_cached((ticker or "").strip().upper())
    except _Incomplete as partial:
        return partial.result


@st.cache_data(ttl=_LIST_TTL_SECONDS, show_spinner=False, max_entries=500)
def _logged_kinds_cached(ticker: str) -> Dict[str, Set[str]]:
    years: Dict[str, Set[str]] = {}
    if not ticker:
        return years
    try:
        rows = _log_rows(ticker)
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="read_presentation_log", context=ticker)
        raise _Incomplete(years)
    for row in rows:
        year = _date_str(row.get("filing_date"))[:4]
        if not year.isdigit():
            continue
        for entry in _as_dict(row.get("meta_json")).get("presentations") or []:
            kind = ((entry or {}).get("kind") or "deck").strip()
            if kind in _KNOWN_KINDS:
                years.setdefault(year, set()).add(kind)
    return years


# ---------------------------------------------------------------------------
# Fiscal period label ("Q3 FY2027") for a document's filing date
# ---------------------------------------------------------------------------
#
# The Year filter places these documents by calendar filing year, so each Document item also says
# which fiscal quarter it most likely covers: the last fiscal quarter that ended before the filing
# date. The fiscal calendar comes from the latest annual report's own dei tags (year end and the
# company's year-naming convention: WMT names a year by its end, KSS/ANF by its start). The
# table's fiscal_year / fiscal_quarter columns were not used: they disagree with the filings.

_FISCAL_TTL_SECONDS = 86400
_QUARTER_SETTLE_DAYS = 7         # 52/53-week quarter ends drift a few days from the month end


@st.cache_data(ttl=_FISCAL_TTL_SECONDS, show_spinner=False, max_entries=1000)
def _annual_basis(ticker: str) -> Tuple[Tuple[str, str, int], ...]:
    """Every 10-K / 20-F / 40-F, oldest first: (reported year end, normalized year end, offset).

    The normalized year end is the month end the quarters are counted from. The offset is how
    the company numbers its years (WMT by the calendar year its fiscal year ends in, KSS by the
    year it starts in). A single report's DocumentFiscalYearFocus can be wrong (BBW and DLTH
    tagged the year ending Jan 2026 as 2026 instead of 2025; 22 of 432 companies have such a
    year; DLTH tagged every year from 2016 to 2021 one too high), so the offset is the majority
    over the five newest reports with the same year-end month, applied to older years too: naming
    conventions rarely change, old tags are the unreliable ones. A change of year end (BBW moved
    from December to January in 2018) has its own vote.
    Raises on a DB error, so a failure is not cached for a day.
    """
    from core.database import db_manager
    rows = db_manager.execute_query_readonly_raising(
        """
        SELECT filing_accession, filing_date, concept, value
        FROM coreiq_filing_metrics_v5
        WHERE ticker = :ticker AND doc_type IN ('10-K', '20-F', '40-F')
          AND concept IN ('dei:DocumentFiscalYearFocus', 'dei:DocumentPeriodEndDate')
        """,
        {"ticker": ticker},
    )
    by_filing: Dict[str, Dict[str, str]] = {}
    for row in rows:
        by_filing.setdefault(row.get("filing_accession") or "", {})[row["concept"]] = str(row["value"] or "")
    reports: Dict[object, Tuple[object, int]] = {}   # reported end -> (normalized end, raw offset)
    for tags in by_filing.values():
        try:
            reported = datetime.strptime(tags["dei:DocumentPeriodEndDate"].strip()[:10], "%Y-%m-%d").date()
            focus = int(tags["dei:DocumentFiscalYearFocus"].strip()[:4])
        except (KeyError, ValueError):
            continue
        end = reported
        if end.day <= 7:                     # 53-week year ending early in a month: use the month before
            end = end.replace(day=1) - timedelta(days=1)
        if abs(focus - end.year) <= 1:       # anything else is a broken tag
            reports.setdefault(reported, (end, focus - end.year))
    ordered = sorted(reports.items())
    out = []
    for reported, (end, _) in ordered:
        newest = [o for _, (e, o) in reversed(ordered) if e.month == end.month][:5]
        offset = max(newest, key=lambda o: (newest.count(o), -newest.index(o)))   # tie: the newest
        out.append((reported.isoformat(), end.isoformat(), offset))
    return tuple(out)


def _month_end(year: int, month: int):
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    nxt = datetime(year + month // 12, month % 12 + 1, 1)
    return (nxt - timedelta(days=1)).date()


def fiscal_period_label(ticker: str, filing_date: str) -> str:
    """'Q3 FY2027' for a document filed on ``filing_date`` (YYYY-MM-DD), or '' if unknown.

    The quarter is the last fiscal quarter that ended at least a few days before the filing
    date: for an earnings deck the quarter it reports, for a conference deck the latest one
    reported. Quarters are counted from the last year end before the filing date.
    """
    try:
        reports = _annual_basis((ticker or "").strip().upper())
        filed = datetime.strptime((filing_date or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return ""
    except Exception as exc:
        log_structured_error(exc, page="company_filings", component="sec_presentations",
                             operation="fiscal_period_label", context=ticker)
        return ""
    if not reports:
        return ""
    before = [r for r in reports if r[0] < filing_date[:10]]
    _, end_iso, offset = before[-1] if before else reports[0]
    end = datetime.strptime(end_iso, "%Y-%m-%d").date()
    # Walk the quarter ends (every 3 months from the fiscal year end) to the last one that ended
    # at least a few days before the filing date.
    months = ((filed.year - end.year) * 12 + (filed.month - end.month)) // 3 * 3 + 3
    while months > -240:
        q_end = _month_end(end.year, end.month + months)
        if q_end + timedelta(days=_QUARTER_SETTLE_DAYS) <= filed:
            quarter = (months // 3) % 4 or 4          # months from the year end: 0 -> Q4, 3 -> Q1
            fy_end_year = _month_end(end.year, end.month + months + (4 - quarter) * 3).year
            return f"Q{quarter} FY{fy_end_year + offset}"
        months -= 3
    return ""


def items_for(ticker: str, doc_type: str, year: str) -> List[dict]:
    """Verified documents of ``doc_type`` (a PRESENTATION_DOC_TYPES label) filed in ``year``."""
    kind = PRESENTATION_DOC_TYPES.get(doc_type)
    if not kind:
        return []
    return [i for i in list_presentations(ticker).get(kind, []) if i["filing_date"][:4] == str(year)]


def document_options(ticker: str, items: List[dict]) -> List[Tuple[str, dict]]:
    """(dropdown text, item) per item, same order: "Q3 FY2027 · 2026-11-19 · <label>".

    Every text is unique. When two documents would read the same (two exhibits of one filing
    both described "EX-99.2", or two filings on one day), ALL of them get their file name, and
    the accession number if that is not enough, so none of them is left looking alike.
    """
    def base(item: dict) -> str:
        text = f"{item['filing_date']} · {item['label']}"
        period = fiscal_period_label(ticker, item["filing_date"])
        return f"{period} · {text}" if period else text

    texts = [base(i) for i in items]
    for extra in (lambda i: i["document"], lambda i: i.get("accession_number") or i["blob"]):
        counts: Dict[str, int] = {}
        for t in texts:
            counts[t] = counts.get(t, 0) + 1
        texts = [f"{t} ({extra(i)})" if counts[t] > 1 and extra(i) not in t else t
                 for t, i in zip(texts, items)]
    return list(zip(texts, items))


# ---------------------------------------------------------------------------
# Viewing an .htm exhibit
# ---------------------------------------------------------------------------

_SRC_RE = re.compile(r"""(\bsrc\s*=\s*)(?:(["'])(.*?)\2|([^\s>"']+))""", re.IGNORECASE | re.DOTALL)
_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", "replace")


def _exhibit_html(blob: str) -> Optional[str]:
    try:
        return _exhibit_html_cached(blob)
    except _Incomplete:
        return None


@st.cache_data(ttl=_LIST_TTL_SECONDS, show_spinner=False, max_entries=20)
def _exhibit_html_cached(blob: str) -> str:
    raw = _read_blob(blob)
    if raw is None:
        raise _Incomplete(None)          # not cached: the next view retries
    return _decode(raw)


def pdf_bytes(blob: str) -> Optional[bytes]:
    """A PDF exhibit's bytes for the in-page viewer; None if it cannot be read (not cached)."""
    try:
        return _pdf_bytes_cached(blob)
    except _Incomplete:
        return None


@st.cache_data(ttl=_LIST_TTL_SECONDS, show_spinner=False, max_entries=4)
def _pdf_bytes_cached(blob: str) -> bytes:
    raw = _read_blob(blob)
    if raw is None:
        raise _Incomplete(None)
    return raw


def exhibit_html_with_pictures(blob: str) -> Optional[str]:
    """The exhibit HTML with its relative picture links pointed at per-picture SAS URLs.

    Nothing else in the document is changed except that <script> blocks are dropped (the page is
    shown inside the portal). Links to names that are not in the folder are left alone.
    """
    html_text = _exhibit_html(blob)
    if html_text is None:
        return None
    folder = posixpath.dirname(blob)
    names = _folder_listing(folder) or set()
    signed: Dict[str, Optional[str]] = {}

    def _rewrite(match: re.Match) -> str:
        quote_char = match.group(2) or '"'
        value = match.group(3) if match.group(2) else match.group(4)
        ref = (value or "").strip()
        if not ref or re.match(r"^(?:[a-z][a-z0-9+.-]*:|//|#)", ref, re.IGNORECASE):
            return match.group(0)
        target = posixpath.normpath(posixpath.join(folder, unquote(ref.split("?")[0].split("#")[0])))
        if target not in names:
            return match.group(0)
        if target not in signed:
            signed[target] = sas_url(target)
        url = signed[target]
        if not url:
            return match.group(0)
        return f"{match.group(1)}{quote_char}{url}{quote_char}"

    html_text = _SCRIPT_RE.sub("", html_text)
    html_text = _SRC_RE.sub(_rewrite, html_text)
    # Links in the exhibit open in a new tab instead of replacing the embedded frame.
    base = '<base target="_blank">'
    if re.search(r"<head[^>]*>", html_text, re.IGNORECASE):
        html_text = re.sub(r"(<head[^>]*>)", r"\1" + base, html_text, count=1, flags=re.IGNORECASE)
    else:
        html_text = base + html_text
    return html_text


def clear_caches() -> None:
    _list_presentations_cached.clear()
    _logged_kinds_cached.clear()
    _exhibit_html_cached.clear()
    _pdf_bytes_cached.clear()
