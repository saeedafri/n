"""Company Filings has one year model: the Year dropdown lists fiscal years, and the
storage bucket (blob folder) for each (doc type, fiscal year) is looked up internally.

Before: the dropdown listed storage buckets while the header showed fiscal years
(AMZN FY2025 10-K = bucket 2026, Macy's FY2024 10-K = bucket 2025), and deep links
opened the wrong document. Data from STG coreiq_filing_metrics_v5, 2026-12-06.
"""
import ast
from collections import Counter
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "app" / "pages" / "company_filings.py"
TREE = ast.parse(PAGE.read_text())


def _load(*names):
    nodes = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name in names]
    scope = {"Counter": Counter}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PAGE), "exec"), scope)
    return [scope[n] for n in names]


fiscal_year_index, resolve_link_year = _load("fiscal_year_index", "resolve_link_year")

# Macy's (January fiscal year end): a fiscal year's 10-K lands in the next bucket.
M_YEARS = {"10-K": ["2026", "2025", "2024"], "10-Q-Q1": ["2027", "2026", "2025"], "8-K": ["2026", "2025"]}
M_LABELS = {"10-K": {"2026": "2025", "2025": "2024", "2024": "2023"},
            "10-Q-Q1": {"2027": "2027", "2026": "2025", "2025": "2024"},
            "8-K": {"2026": "2026", "2025": "2025"}}
M = fiscal_year_index(M_YEARS, M_LABELS)


def test_macys_fiscal_years_map_to_their_buckets():
    assert M["10-K"] == {"2025": "2026", "2024": "2025", "2023": "2024"}
    assert M["8-K"] == {"2026": "2026", "2025": "2025"}


def test_amazon_fy2025_10k_is_in_bucket_2026_and_10q_in_2025():
    amzn = fiscal_year_index({"10-K": ["2026", "2024"], "10-Q-Q3": ["2026", "2025"]},
                             {"10-K": {"2026": "2025", "2024": "2024"},
                              "10-Q-Q3": {"2026": "2026", "2025": "2025"}})
    assert amzn["10-K"]["2025"] == "2026"
    assert amzn["10-Q-Q3"]["2025"] == "2025"


def test_every_fiscal_year_points_at_one_bucket():
    # Two buckets can record the same fiscal year; each year must still open ONE filing.
    for case in (
        # CRM 10-K: bucket 2026 (filed 2026-03) and bucket 2025 (filed 2025-03) both say 2025
        ({"10-K": ["2026", "2025", "2024"]}, {"10-K": {"2026": "2025", "2025": "2025", "2024": "2024"}},
         {"2026": "2026", "2025": "2025", "2024": "2024"}),
        # ABG 10-K: buckets 2023 and 2022 both say 2021; the usual offset is -1
        ({"10-K": ["2024", "2023", "2022", "2021"]},
         {"10-K": {"2024": "2023", "2023": "2021", "2022": "2021", "2021": "2020"}},
         {"2023": "2024", "2022": "2023", "2021": "2022", "2020": "2021"}),
        # COST 10-Q-Q1: bucket 2026 (the real FY2026 Q1) and a mislabelled bucket 2025
        ({"10-Q-Q1": ["2026", "2025", "2024"]},
         {"10-Q-Q1": {"2026": "2026", "2025": "2026", "2024": "2025"}},
         {"2026": "2026", "2025": "2024"}),
    ):
        years, labels, expected = case
        doc = next(iter(years))
        assert fiscal_year_index(years, labels)[doc] == expected


def test_buckets_without_a_fiscal_label_use_the_bucket_year():
    assert fiscal_year_index({"annual-report": ["2024"]}, {}) == {"annual-report": {"2024": "2024"}}


def test_no_year_opens_the_newest_fiscal_year_holding_that_doc_type():
    assert resolve_link_year(M, "10-K") == "2025"      # not 2027 (no 10-K that year)


def test_year_is_the_fiscal_year_the_user_reads():
    assert resolve_link_year(M, "10-K", "2025") == "2025"
    assert resolve_link_year(M, "10-K", "2024") == "2024"


def test_accession_links_carry_a_bucket_year():
    assert resolve_link_year(M, "10-K", "2025", year_is_bucket=True) == "2024"
    assert resolve_link_year(M, "8-K", "2026", year_is_bucket=True) == "2026"


def test_old_bucket_style_link_still_opens_its_bucket():
    assert resolve_link_year(M, "10-K", "2026") == "2025"


def test_unknown_year_falls_back_to_newest_for_the_doc_type():
    assert resolve_link_year(M, "10-K", "1999") == "2025"


def test_doc_type_never_filed_returns_empty():
    assert resolve_link_year(M, "20-F", "2025") == ""


def test_year_dropdown_has_no_format_func():
    # Streamlit 1.55 stores a selectbox value as its label: a label that depends on
    # another widget remaps the value on the next rerun (memory: selectbox-label-...).
    for node in ast.walk(TREE):
        if (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "selectbox"
                and any(k.arg == "key" and getattr(k.value, "value", "") == "cf_year_select"
                        for k in node.keywords)):
            assert not any(k.arg == "format_func" for k in node.keywords)
            break
    else:
        raise AssertionError("Year selectbox not found")
