#!/usr/bin/env bash
# Pre-deploy gate. Run it before copying any change to MIP-STG; exit 0 = safe to ship.
#
#   bash scripts/predeploy_check.sh            # offline checks (no VPN needed)
#   bash scripts/predeploy_check.sh --with-db  # also the tests that read STG (VPN)
#
# Tests are never copied to STG (they live only here), so this repo is the only
# place a deploy can be gated: STG deploys straight from Bitbucket with no test step.
set -uo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
MARK='not db'
[[ "${1:-}" == "--with-db" ]] && MARK=''
failed=0
step() { printf '\n== %s\n' "$1"; }

step "1/3 every app file compiles (catches the /logs IndentationError class of bug)"
"$PY" - <<'PY' || failed=1
import pathlib, py_compile, sys
bad = []
for path in sorted(pathlib.Path("app").rglob("*.py")):
    if any(part.endswith(" 2") for part in path.parts):  # stale shadow copies, never loaded
        continue
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        bad.append(str(exc))
print("\n".join(bad) or "all compile")
sys.exit(1 if bad else 0)
PY

step "2/3 test suite"
"$PY" -m pytest -q -p no:cacheprovider ${MARK:+-m "$MARK"} || failed=1

step "3/3 no secrets in tracked files"
leaks=$(git ls-files | grep -E '(^|/)\.env[^/]*$|^docs/envs$')
hits=$(git ls-files -z -- app scripts '*.sh' '*.yml' '*.yaml' '*.toml' '*.json' \
        | xargs -0 grep -nIE \
          "AccountKey=[A-Za-z0-9+/=]{20,}|sk-[A-Za-z0-9_-]{20,}|BEGIN [A-Z ]*PRIVATE KEY|_SECRET *= *\"[^\"\$]{12,}\"" \
          2>/dev/null | cut -d: -f1,2)
if [[ -n "$leaks$hits" ]]; then
    echo "Secret material is tracked by git (values not shown):"
    [[ -n "$leaks" ]] && echo "$leaks" | sed 's/^/  file: /'
    [[ -n "$hits" ]] && echo "$hits" | sed 's/^/  line: /'
    echo "Remove with: git rm --cached <file>, move values to App Settings, rotate them."
    failed=1
else
    echo "none found"
fi

printf '\n'
if [[ $failed -ne 0 ]]; then echo "PRE-DEPLOY GATE: FAILED — do not deploy"; exit 1; fi
echo "PRE-DEPLOY GATE: PASSED"
