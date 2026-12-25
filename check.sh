#!/usr/bin/env bash
# Everything that can be checked without the network, in one command.
#
# CI runs it too. .github/workflows/check.yml runs this and tests/run_chunks.sh on every
# push and pull request; a push to main that passes then calls deploy.yml, which rebuilds
# the site, checks every internal link and publishes it, so a failure here keeps that push
# off the public site. The monthly job (collect.yml) is the only one that collects from
# government servers. Run this before you push anyway: it is quicker than a CI round
# trip, touches no government server and takes a few seconds.
set -uo pipefail
cd "$(dirname "$0")"

FAILED=()
step() {
  local label="$1"; shift
  printf '\033[1m%s\033[0m\n' "-- $label"
  if ! "$@"; then
    FAILED+=("$label")
    printf '   \033[31m!! FAILED\033[0m %s\n' "$label" >&2
  fi
}

# 1. Everything imports and parses. Catches the commonest breakage by far: an edit to a
#    1,200-line classifier that leaves a syntax error nothing notices until the 3rd.
step "python syntax" python3 - <<'PY'
import ast, pathlib, sys
bad = 0
for p in sorted(pathlib.Path(".").rglob("*.py")):
    if any(x in p.parts for x in (".git", "__pycache__", "site")) and p.name != "build.py":
        continue
    try:
        ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError as e:
        print(f"   {p}:{e.lineno}: {e.msg}"); bad += 1
print(f"   {bad} file(s) with a syntax error")
sys.exit(1 if bad else 0)
PY

# 2. The self-tests. Each of these exists because the thing it tests was wrong once and
#    the failure was invisible in the output.
step "parse/match.py self-tests"    python3 parse/match.py
step "acronym pairs (labels)"  python3 tests/test_match_acronyms.py
step "parse/krutidev.py self-tests" python3 parse/krutidev.py
step "parse/text.py self-tests"     python3 parse/text.py --self-test
step "parse/pdf.py self-tests"      python3 parse/pdf.py --self-test
step "parse/classify_common.py self-tests" python3 parse/classify_common.py --self-test
step "parse/classify_karnataka.py self-tests" python3 parse/classify_karnataka.py --self-test
[ -f parse/devanagari.py ] && step "parse/devanagari.py self-tests" python3 parse/devanagari.py
step "parse/cag.py self-tests"      python3 parse/cag.py --self-test
step "parse/dbt.py self-tests"      python3 parse/dbt.py --self-test
step "parse/registry.py self-tests" python3 parse/registry.py --self-test
step "parse/watchlist.py self-tests" python3 parse/watchlist.py --self-test
step "parse/changes.py self-tests"  python3 parse/changes.py --self-test
step "verify/verify.py self-tests"  python3 verify/verify.py --self-test
step "site/build.py self-tests"     python3 site/build.py --self-test
step "tools/release.py tests"       python3 tests/test_release.py
step "MCP server tests (node)"      node --test tests/mcp.test.mjs tests/metrics.test.mjs

# 2b. The monthly run's chunking: what counts as finished, and the side-branch checkpoint.
#     tests/run_chunks.sh drives run.sh itself through a stopped, resumed and repeated month
#     with every collector stubbed. It takes a minute, so run it when run.sh or
#     collect.yml changes rather than on every push. CI (check.yml) runs it on every push.
step "tools/cag_mirror.py tests"   python3 tests/test_cag_mirror.py
step "required documents tests"     python3 tests/test_myscheme_documents.py
step "progress.py self-tests"       python3 progress.py --self-test
step "checkpoint.sh"                bash tests/checkpoint.sh

# 3. Every published ratio divides two counts of the same list. See PLAN.md §4.
step "parse/ratios.py" python3 parse/ratios.py

# 4. The site builds, and every internal link in it resolves. A dead link here serves the
#    whole register under the wrong URL with HTTP 200, which is how 15,108 of them once
#    stayed invisible.
step "site builds" python3 site/build.py
step "internal links resolve" python3 tools/check_links.py

echo
if [ "${#FAILED[@]}" -gt 0 ]; then
  printf '\033[31m%d check(s) failed:\033[0m\n' "${#FAILED[@]}"
  for f in "${FAILED[@]}"; do echo "    $f"; done
  exit 1
fi
printf '\033[32mall checks passed\033[0m\n'
