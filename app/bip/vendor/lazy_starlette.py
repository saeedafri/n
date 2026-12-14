"""Vendored api/macro.py and api/sector.py: starlette imports moved from the top into the HTTP functions that use them
(MIP does not install starlette and never calls those functions). Usage: python lazy_starlette.py <vendor/api dir>"""
import re, sys
from pathlib import Path
d = Path(sys.argv[1])
NEEDS = {"macro.py": {"send": ["responses import Response"], "file_route": ["concurrency import run_in_threadpool"],
                      "calendar_route": ["concurrency import run_in_threadpool"]},
         "sector.py": {"error_response": ["responses import JSONResponse"], "sectors_route": ["concurrency import run_in_threadpool"],
                       "sector_file_route": ["concurrency import run_in_threadpool"],
                       "sector_route": ["concurrency import run_in_threadpool", "responses import JSONResponse"]}}
for name, needs in NEEDS.items():
    p = d / name
    src = re.sub(r"^from starlette\.\S+ import \w+\n", "", p.read_text(), flags=re.M)
    for fn, imports in needs.items():
        src, n = re.subn(rf"^((?:async )?def {fn}\(.*\n(?:    \"\"\"[^\n]*\"\"\"\n)?)", lambda m: m[1] + "".join(f"    from starlette.{i}\n" for i in imports),
                         src, count=1, flags=re.M)
        assert n == 1, (name, fn)
    assert "starlette" not in src.split("\ndef ", 1)[0], name
    p.write_text(src)
