"""Read-only, bounded-memory XLSX exports of the complete selected warehouse scope."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import os
import tempfile

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from . import catalog

EXCEL_MAX_ROWS = 1_048_576
SERIES_COLUMNS = (
    "source", "id", "code", "title", "dataset", "unit", "sa", "unit_kind", "frequency",
    "first_period", "last_period", "observation_count", "latest_value", "latest_yoy",
    "subject", "measure", "area", "dimensions", "category_code", "category_desc",
    "category_level", "category_sort", "measure_code", "measure_desc", "measure_kind", "geo_code", "geo_desc",
)
OBSERVATION_COLUMNS = (
    "source", "dataset", "series_id", "frequency", "date", "period_code", "value", "value_exact",
    "flags", "unit_kind", "yoy_pct_stored", "pop_pct_stored", "pop_label",
    "mom_pct", "qoq_pct", "half_year_pct", "annual_pct", "yoy_diff", "pop_diff", "change_unit",
)
COVERAGE_COLUMNS = (
    "source", "code", "name", "selected_scope", "series_count", "observation_count", "first_period", "last_period",
    "last_loaded_at", "last_status", "source_url", "content_signature", "exported_series_count",
    "exported_observation_count", "exported_first_period", "exported_last_period",
)
_FONT = Font(name="Arial", size=10)
_HEADER_FONT = Font(name="Arial", size=10, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="17365D")


def _cells(sheet, values, header=False):
    for value in values:
        if isinstance(value, (dict, list)):
            raise ValueError("workbook cells require scalar values")
        if isinstance(value, str) and len(value) > 32767:
            raise ValueError("text exceeds Excel's cell limit; refusing silent truncation")
        cell = WriteOnlyCell(sheet, value=value)
        # Explicit string type preserves the original text without Excel formula execution.
        if isinstance(value, str):
            cell.data_type = "s"
        cell.font = _HEADER_FONT if header else _FONT
        if header:
            cell.fill = _HEADER_FILL
        yield cell


class SheetRows:
    def __init__(self, book, name, columns):
        self.book, self.name, self.columns = book, name, columns
        self.count, self.part, self.sheet = 0, 0, None
        self.sheets = []
        self._new()

    def _new(self):
        self.part += 1
        title = self.name if self.part == 1 else f"{self.name}_{self.part}"
        self.sheet = self.book.create_sheet(title)
        self.sheet.freeze_panes = "A2"
        for index in range(1, len(self.columns) + 1):
            self.sheet.column_dimensions[get_column_letter(index)].width = 22
        self.sheet.append(_cells(self.sheet, self.columns, header=True))
        self.count = 1
        self.sheets.append(title)

    def append(self, values):
        if self.count >= EXCEL_MAX_ROWS:
            self.sheet.auto_filter.ref = f"A1:{get_column_letter(len(self.columns))}{self.count}"
            self._new()
        self.sheet.append(_cells(self.sheet, values))
        self.count += 1

    def finish(self):
        self.sheet.auto_filter.ref = f"A1:{get_column_letter(len(self.columns))}{self.count}"


def export_workbook(path, source, dataset=None, series_ids=None, start=None, end=None, conn=None):
    """Export every selected series and observation; pagination applies only to browse()."""
    source, dataset, ids, first, last = catalog.validate_scope(source, dataset, series_ids, start, end)
    sources = catalog.SOURCES if source == "all" else (source,)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".macro-export-", suffix=".xlsx", dir=path.parent)
    os.close(descriptor)
    book = Workbook(write_only=True)
    scope_sheet = SheetRows(book, "Scope", ("field", "value"))
    coverage_sheet = SheetRows(book, "Coverage", COVERAGE_COLUMNS)
    series_sheet = SheetRows(book, "Series", SERIES_COLUMNS)
    total_rows = total_series = observed_series = 0
    minimum = maximum = None
    dataset_counts = {}
    sheets = []
    try:
        with catalog.connection(conn) as db:
            with db.cursor() as cur:
                cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            available = catalog.coverage(db)
            for src in sources:
                clause, params = catalog.series_filter(src, dataset, ids)
                sql = f"SELECT {catalog.series_select(src)} FROM {src}_series s WHERE {clause} ORDER BY s.series_id"
                for record in catalog.stream(db, sql, params):
                    record["source"] = src
                    series_sheet.append(record.get(column) for column in SERIES_COLUMNS)
                    total_series += 1
                    stats = dataset_counts.setdefault((src, record["dataset"]), _empty_counts())
                    stats["series_count"] += 1
                observation_sheet = SheetRows(book, src.capitalize() + " Observations", OBSERVATION_COLUMNS)
                previous_id = None
                for row in catalog.changed_rows(catalog.export_observations(db, src, dataset, ids, first, last)):
                    if first and row["date"] < first:
                        continue
                    value = row["value"]
                    row["source"] = src
                    row["value_exact"] = str(value) if value is not None else None
                    row["yoy_pct_stored"], row["pop_pct_stored"] = row["yoy_pct"], row["pop_pct"]
                    pop_col = {"M": "mom_pct", "Q": "qoq_pct", "S": "half_year_pct", "A": "annual_pct"}.get(row["frequency"])
                    if pop_col:
                        row[pop_col] = row["pop_pct"]
                    observation_sheet.append(row.get(column) for column in OBSERVATION_COLUMNS)
                    total_rows += 1
                    if row["series_id"] != previous_id:
                        observed_series += 1
                        previous_id = row["series_id"]
                    period = row["date"]
                    minimum = period if minimum is None else min(minimum, period)
                    maximum = period if maximum is None else max(maximum, period)
                    stats = dataset_counts.setdefault((src, row["dataset"]), _empty_counts())
                    stats["observation_count"] += 1
                    stats["first_period"] = period if stats["first_period"] is None else min(stats["first_period"], period)
                    stats["last_period"] = period if stats["last_period"] is None else max(stats["last_period"], period)
                observation_sheet.finish()
                sheets.extend(observation_sheet.sheets)
            for row in available:
                stats = dataset_counts.get((row["source"], row["code"]), _empty_counts())
                row["selected_scope"] = row["source"] in sources and (dataset is None or row["code"] == dataset)
                row.update({"exported_" + key: value for key, value in stats.items()})
                coverage_sheet.append(row.get(column) for column in COVERAGE_COLUMNS)
        scope = {
            "database": catalog.DATABASE, "source": source, "dataset": dataset or "all",
            "series_ids": (f"{len(ids)} selected IDs; see Series tab" if len(",".join(map(str, ids))) > 32000 else ",".join(map(str, ids))) if ids else "all", "requested_start": first,
            "requested_end": last, "exported_series_count": total_series,
            "series_with_exported_observations": observed_series, "exported_observation_count": total_rows,
            "exported_first_period": minimum, "exported_last_period": maximum,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "data_provenance": "Stored warehouse values and flags; original source bytes are not retained here.",
            "coverage_counts": "Coverage series_count/observation_count and date bounds are stored dataset counters; exported_* values are counted during this export.",
            "changes": "Stored YoY/PoP percent changes are precomputed values, in percent units (5 means 5%). Rate differences use exact same-frequency calendar predecessors; gaps remain blank.",
            "rate_difference_units": "pp for rate series; ratio points for ratios. Percentage-change series use differences in their published percentage units.",
            "frequency": "Native stored M/Q/S/A retained; MoM applies only to M, QoQ to Q, half-year to S, annual to A.",
            "date_filters": "No implicit cutoff. Explicit date ranges are inclusive; earlier comparison rows are read but excluded from the export.",
            "value_exact": "Exact decimal text preserves stored precision; the numeric value column follows Excel numeric precision.",
            "snapshot": "All reads use one consistent read-only MySQL transaction.",
        }
        for key, value in scope.items():
            scope_sheet.append((key, value))
        for sheet in (scope_sheet, coverage_sheet, series_sheet):
            sheet.finish()
        book.save(temporary)
        digest = sha256()
        with open(temporary, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        size = os.path.getsize(temporary)
        os.replace(temporary, path)
        return {"path": str(path), "bytes": size, "sha256": digest.hexdigest(),
                "source": source, "dataset": dataset, "series_count": total_series,
                "observed_series_count": observed_series, "observation_count": total_rows,
                "first_period": minimum.isoformat() if minimum else None,
                "last_period": maximum.isoformat() if maximum else None,
                "sheets": [*scope_sheet.sheets, *coverage_sheet.sheets, *series_sheet.sheets, *sheets],
                "datasets": [{"source": src, "code": code, **catalog.serializable(stats)} for (src, code), stats in dataset_counts.items()]}
    finally:
        for worksheet in book.worksheets:
            if not worksheet.closed:
                worksheet.close()
            writer = worksheet._writer
            if writer is not None and os.path.exists(writer.out):
                writer.cleanup()
        book.close()
        if os.path.exists(temporary):
            os.unlink(temporary)


def _empty_counts():
    return {"series_count": 0, "observation_count": 0, "first_period": None, "last_period": None}
