"""How every Macro page writes figures and dates (BIP-NextJs web/src/macro/format.ts, same names in snake_case).

Dates arrive as ISO strings already in Eastern time ("2026-12-16T08:30-05:00" or "2026-12-11") and are read as text.
Rounding is JavaScript's, so every figure matches the Next.js page digit for digit: toFixed rounds the double's exact
value half away from zero (1.005 → "1.00"), toLocaleString its shortest decimal (1.005 → "1.01").
"""
from __future__ import annotations

import math
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

PREPARING = "Preparing data…"   # a macro answer the builder process has not written yet (the page reruns when it lands)

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
MINUS = "−"


def rounded(value: float, digits: int, shortest: bool = False) -> Decimal:
    return Decimal(repr(value) if shortest else value).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP)


def fixed(value: float, digits: int = 1) -> str:
    """JavaScript's value.toFixed(digits)."""
    return format(rounded(value, digits), "f")


def parts(iso: str) -> tuple[int, int, int]:
    y, m, d = (int(x) for x in iso[:10].split("-"))
    return y, m, d


def month_name(iso: str, style: str = "long") -> str:
    """"2026-10-01" → "October 2026"; `month` "October"; `short` "Oct", `short-year` "Oct 2026", `year` "2026"."""
    year, month, _ = parts(iso)
    name = MONTHS[month - 1]
    return {"month": name, "year": str(year), "short": name[:3], "short-year": f"{name[:3]} {year}"}.get(style, f"{name} {year}")


def months_before(iso: str, months: int) -> str:
    year, month, _ = parts(iso)
    index = year * 12 + month - 1 - months
    return f"{index // 12}-{index % 12 + 1:02d}-01"


def release_parts(release: dict) -> dict:
    """A release ({"at", "period"}) in the design's words: date "Dec 16", year "Dec 16, 2026", full "Wed Dec 16, 2026",
    weekday "Wed Dec 16", time "8:30 AM ET", period "November", detail "November data, 8:30 AM ET"."""
    at, period = release["at"], release.get("period")
    y, m, d = parts(at)
    day, month = DAYS[date(y, m, d).isoweekday() % 7], MONTHS[m - 1][:3]
    hhmm = at[11:16]
    hour = int(hhmm[:2]) if hhmm else 0
    time = f"{hour % 12 or 12}:{hhmm[3:]} {'AM' if hour < 12 else 'PM'} ET" if hhmm else ""
    if period is None:
        name = ""
    elif re.match(r"^\d{4}-\d{2}", period):
        name = MONTHS[int(period[5:7]) - 1]
    else:
        name = period.split(" ")[0] if period.split(" ")[0] in MONTHS else period
    return {"date": f"{month} {d}", "year": f"{month} {d}, {y}", "full": f"{day} {month} {d}, {y}", "weekday": f"{day} {month} {d}",
            "time": time, "period": name, "detail": ", ".join(x for x in (name and f"{name} data", time) if x)}


def release_time(iso: str, weekday: bool = False, year: bool = False) -> str:
    """"Dec 16, 8:30 AM ET"; `weekday` → "Wed Dec 16, 8:30 AM ET"; `year` → "Dec 4, 2026". A date with no time: "Dec 11"."""
    p = release_parts({"at": iso, "period": None})
    if year:
        return p["year"]
    day = p["weekday"] if weekday else p["date"]
    return f"{day}, {p['time']}" if p["time"] else day


def signed(value: float | None, unit: str = "%", digits: int = 1) -> str:
    """+0.4% / −1.8% / 0.0%; `unit` " pts" for percentage points; "—" for no value."""
    if value is None:
        return "—"
    text = fixed(abs(value), digits)
    return f"{text}{unit}" if float(text) == 0 else f"{MINUS if value < 0 else '+'}{text}{unit}"


def rate(value: float) -> str:
    """1.4% / −0.3% with no plus sign."""
    return f"{MINUS if value < 0 else ''}{fixed(abs(value), 1)}%"


def grouped(value: float | None, digits: int = 0) -> str:
    """22,562 / 1,234.5 / "—" (thousands separators, true minus sign)."""
    return "—" if value is None else format(rounded(value, digits, True), ",f").replace("-", MINUS)


def billions(value: float) -> str:
    """$748.2B from a value in billions."""
    return f"${format(rounded(value, 1, True), ',f')}B"


def sentence(title: str) -> str:
    """"Retail Trade and Food Services" → "Retail trade and food services" (all-capital words such as PCE stay)."""
    return " ".join(w.lower() if i and not re.fullmatch(r"[A-Z0-9().,&-]{2,}", w) else w for i, w in enumerate(title.split(" ")))


def js_text(value) -> str | None:
    """A cell as JavaScript's String(value) writes it in a CSV (748220.0 → "748220", True → "true"); None stays empty."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and math.isfinite(value) and value == int(value) and abs(value) < 1e21:
        return str(int(value))
    return repr(value)


if __name__ == "__main__":
    assert fixed(0.25, 1) == "0.3" and fixed(2.675, 2) == "2.67" and fixed(1.005, 2) == "1.00"
    assert signed(0.212) == "+0.2%" and signed(-1.2858, " pts") == "−1.3 pts" and signed(-0.04) == "0.0%" and signed(None) == "—"
    assert grouped(1.005, 2) == "1.01" and grouped(2.675, 2) == "2.68"
    assert grouped(60340878) == "60,340,878" and grouped(-1234.56, 1) == "−1,234.6" and billions(748.22) == "$748.2B"
    assert month_name("2026-10-01") == "October 2026" and months_before("2026-01-01", 1) == "2025-12-01"
    assert release_time("2026-12-16T08:30-05:00", weekday=True) == "Wed Dec 16, 8:30 AM ET" and release_time("2026-12-11") == "Dec 11"
    assert release_parts({"at": "2026-11-17T08:30-05:00", "period": "October 2026"})["detail"] == "October data, 8:30 AM ET"
    assert sentence("Personal Consumption Expenditures (PCE) by Type") == "Personal consumption expenditures (PCE) by type"
    assert js_text(748220.0) == "748220" and js_text(6115.4) == "6115.4" and js_text(None) is None
    print("ok")
