#!/usr/bin/env bash
# ORCHESTRATION TEST (PLAN.md §7): exercises checkpoint.sh / run.sh only, never fetches.
# End-to-end test of run.sh's chunking, with every collector and parser stubbed.
# Runs in a throwaway git worktree; nothing fetches, nothing touches the real checkout.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SP="$(mktemp -d)"
W="$SP/wt-e2e"; fails=0
want() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1 (want '$3', got '$2')"; fails=$((fails+1)); fi; }

# Removed on any exit, so an interrupted or failing run leaves no worktree registered in the
# real repository.
trap 'cd "$REPO" && git worktree remove --force "$W" 2>/dev/null; rm -rf "$SP"' EXIT
git -C "$REPO" worktree add -q --detach "$W" HEAD
cp "$REPO/run.sh" "$REPO/progress.py" "$REPO/checkpoint.sh" "$W/"
cd "$W" || exit 1

# timeout(1) stand-in with GNU semantics: -k GRACE SECS cmd..., exit 124 on timeout
mkdir -p "$SP/bin"
cat > "$SP/bin/timeout" <<'EOF'
#!/usr/bin/env python3
import signal, subprocess, sys
a = sys.argv[1:]; grace = 0
if a[0] == "-k": grace, a = float(a[1]), a[2:]
secs, cmd = float(a[0]), a[1:]
p = subprocess.Popen(cmd)
try:
    sys.exit(p.wait(timeout=secs))
except subprocess.TimeoutExpired:
    p.send_signal(signal.SIGTERM)
    try: p.wait(timeout=grace)
    except subprocess.TimeoutExpired: p.kill(); p.wait()
    sys.exit(124)
EOF
chmod +x "$SP/bin/timeout"
export PATH="$SP/bin:$PATH" BUDGET_UNIT=1

# Every parser, enricher, verifier, the build and the release: succeed, do nothing.
mkdir -p tools
for f in parse/*.py enrich/*.py verify/verify.py site/build.py tools/release.py; do echo 'import sys; sys.exit(0)' > "$f"; done
# myScheme: one record a second up to NEED, resuming from what is on disk, like the real one.
cat > collect/myscheme.py <<'EOF'
import argparse, json, os, time
ap = argparse.ArgumentParser(); ap.add_argument("--date"); ap.add_argument("--pace"); ap.add_argument("--limit")
a = ap.parse_args(); d = f"archive/myscheme/{a.date}"; os.makedirs(d, exist_ok=True)
NEED = int(os.environ.get("NEED", "6")); f = f"{d}/details"
have = sum(1 for _ in open(f)) if os.path.exists(f) else 0
def man(done): json.dump({"finished": "x" if done else None, "in_progress": not done, "details_expected": NEED,
                          "details_written": have, "pages_expected": 1, "pages_written": 1}, open(f"{d}/_manifest.json", "w"))
while have < NEED:
    time.sleep(1); open(f, "a").write("rec\n"); have += 1; man(False)
man(True)
EOF
# Required documents: the same shape, resuming from its own file.
cat > collect/myscheme_documents.py <<'EOF'
import argparse, json, os, time
ap = argparse.ArgumentParser(); ap.add_argument("--date"); ap.add_argument("--pace")
a = ap.parse_args(); d = f"archive/myscheme_documents/{a.date}"; os.makedirs(d, exist_ok=True)
f = f"{d}/documents"; have = sum(1 for _ in open(f)) if os.path.exists(f) else 0
while have < 4:
    time.sleep(float(os.environ.get("DOC_SECS", "0"))); open(f, "a").write("rec\n"); have += 1
    json.dump({"finished": "x" if have == 4 else None, "complete": have == 4}, open(f"{d}/_manifest.json", "w"))
EOF
cat > collect/dbt.py <<'EOF'
import argparse, json, os
ap = argparse.ArgumentParser(); ap.add_argument("--date"); a = ap.parse_args()
os.makedirs(f"archive/dbt/{a.date}", exist_ok=True)
json.dump({"error_count": 0}, open(f"archive/dbt/{a.date}/_manifest.json", "w"))
EOF
cat > collect/cag.py <<'EOF'
import argparse, json, os, time
ap = argparse.ArgumentParser(); ap.add_argument("--date"); a = ap.parse_args()
d = f"archive/cag/{a.date}"; os.makedirs(d, exist_ok=True); open(f"{d}/page-000.html.gz", "w").write("x")
time.sleep(int(os.environ.get("CAG_SECS", "0")))
json.dump({"complete": True}, open(f"{d}/_manifest.json", "w"))
EOF
# Annual sources: mark themselves held for the cycle, as the real manifests do.
for f in collect/*.py; do
  case "$f" in collect/myscheme.py|collect/myscheme_documents.py|collect/dbt.py|collect/cag.py|collect/common.py) continue ;; esac
  st=$(basename "$f" .py)
  cat > "$f" <<EOF
import argparse, json, os
ap = argparse.ArgumentParser(); ap.add_argument("--date"); ap.add_argument("--cycle"); ap.add_argument("--year")
a = ap.parse_args(); d = "archive/$st/" + (a.year or a.date); os.makedirs(d, exist_ok=True)
json.dump({"cycle": "2026-27"}, open(d + "/_manifest.json", "w"))
EOF
done
# State parsers: say they ran, so a skipped one can be told from a re-run one.
for st in karnataka andhra kerala tamilnadu maharashtra odisha westbengal telangana punjab \
          jharkhand tripura delhi haryana uttarakhand uttarpradesh chhattisgarh; do
  printf "open('%s', 'a').write('%s\\\\n')\\n" "$SP/parsed.log" "$st" > "parse/$st.py"
done
parsed() { [ -f "$SP/parsed.log" ] && wc -l < "$SP/parsed.log" | tr -d ' ' || echo 0; }
# Start the month from nothing, whatever this checkout already holds for it.
M=$(date -u +%Y-%m)
rm -rf archive/myscheme/"$M"-* archive/myscheme_documents/"$M"-* archive/dbt/"$M"-* archive/cag/"$M"-* run.json data/*/inputs.json

# Every file under archive/ plus run.json, with its modification time: a run that writes
# anything at all changes this.
fingerprint() {
  python3 - <<'EOF'
import hashlib, os
files = [os.path.join(r, f) for r, _, fs in os.walk("archive") for f in fs] + ["run.json"]
print(hashlib.sha256(repr(sorted((f, os.stat(f).st_mtime_ns) for f in files)).encode()).hexdigest())
EOF
}

DAY1=$(date -u +%Y-%m-%d)

echo "-- attempt 1: myScheme needs 6s, the run has 6s for collection"
NEED=6 RESERVE_MIN=2 ./run.sh --resume-month --if-needed --deadline-min 8 > "$SP/e2e-1.log" 2>&1; rc=$?
want "an unfinished run exits 75" "$rc" 75
want "myScheme was stopped, not failed" "$(grep -c 'STOPPED.*collect/myscheme' "$SP/e2e-1.log")" 1
got=$(wc -l < "archive/myscheme/$DAY1/details" | tr -d ' ')
want "what it fetched stays on disk" "$([ "$got" -ge 3 ] && [ "$got" -lt 6 ] && echo yes || echo "no ($got)")" yes
want "sources it had no time for are deferred" "$(grep -c 'DEFERRED' "$SP/e2e-1.log" | awk '{print ($1>0)?"yes":"no"}')" yes
want "documents wait for the scheme records" "$([ -d archive/myscheme_documents/"$DAY1" ] && echo started || echo waiting)" waiting
want "run.json says not ok" "$(python3 -c "import json;print(json.load(open('run.json'))['ok'])")" False
want "every state is parsed the first time" "$(parsed)" 16
rm -f "$SP/parsed.log"

echo "-- attempt 2: continues the same snapshot, CAG hangs past its budget"
NEED=6 CAG_SECS=100 RESERVE_MIN=2 ./run.sh --resume-month --if-needed --deadline-min 60 > "$SP/e2e-2.log" 2>&1; rc=$?
want "the same snapshot date is resumed" "$(grep -c "collect · myScheme ($DAY1)" "$SP/e2e-2.log")" 1
want "myScheme finished from where it stopped" "$(wc -l < "archive/myscheme/$DAY1/details" | tr -d ' ')" 6
want "a stopped CAG walk is discarded" "$([ -d "archive/cag/$DAY1" ] && echo kept || echo gone)" gone
want "still exits 75 while CAG is unfinished" "$rc" 75
want "no state is parsed again when nothing it reads changed" "$(parsed)" 0
echo "new book" > archive/delhi/new-book.pdf

echo "-- attempt 2b: the documents run out of time"
NEED=6 DOC_SECS=2 RESERVE_MIN=2 ./run.sh --resume-month --if-needed --deadline-min 7 > "$SP/e2e-2b.log" 2>&1; rc=$?
want "documents were stopped, not failed" "$(grep -c 'STOPPED.*collect/myscheme_documents' "$SP/e2e-2b.log")" 1
want "a run with documents unfinished exits 75" "$rc" 75
got=$(wc -l < "archive/myscheme_documents/$DAY1/documents" | tr -d ' ')
want "the lists it fetched stay on disk" "$([ "$got" -ge 1 ] && [ "$got" -lt 4 ] && echo yes || echo "no ($got)")" yes
rm -f "$SP/parsed.log"
echo "another new book" > archive/delhi/new-book-2.pdf

echo "-- attempt 3: everything left fits"
NEED=6 RESERVE_MIN=2 ./run.sh --resume-month --if-needed --deadline-min 60 > "$SP/e2e-3.log" 2>&1; rc=$?
want "finished myScheme is skipped" "$(grep -c 'every detail for .* is archived, skipping' "$SP/e2e-3.log")" 1
want "finished DBT is skipped" "$(grep -c 'DBT for .* is archived, skipping' "$SP/e2e-3.log")" 1
want "a clean run exits 0" "$rc" 0
want "every document list is archived" "$(wc -l < "archive/myscheme_documents/$DAY1/documents" | tr -d ' ')" 4
want "a changed archive re-parses that state alone" "$(cat "$SP/parsed.log" 2>/dev/null)" delhi
want "run.json says ok" "$(python3 -c "import json;print(json.load(open('run.json'))['ok'])")" True

echo "-- attempt 4: the month is done"
before=$(fingerprint)
./run.sh --resume-month --if-needed --deadline-min 60 > "$SP/e2e-4.log" 2>&1; rc=$?
after=$(fingerprint)
want "a repeat exits 0" "$rc" 0
want "a repeat says there is nothing to do" "$(grep -c 'nothing to do' "$SP/e2e-4.log")" 1
want "a repeat changes no file" "$before" "$after"

if [ "$fails" = 0 ]; then echo "all e2e tests pass"; else echo "$fails failed"; exit 1; fi
