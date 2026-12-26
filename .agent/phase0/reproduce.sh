#!/usr/bin/env bash
# Re-run the Phase 0 probes offline against throwaway copies of the legacy repos and
# check that every documented finding still reproduces. Needs: bash, uv (fetches the
# legacy runtime deps into an ephemeral environment). Exits non-zero on any mismatch.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
find_repo() {  # legacy/ after Phase 1, repo root before it
  for base in "$root/legacy" "$root"; do
    [[ -d "$base/$1" ]] && { echo "$base/$1"; return 0; }
  done
  echo "missing $1" >&2; return 1
}
qtb="$(find_repo Quant-Trading-Bot-main)"
sr="$(find_repo Sentiment-Radar-main)"
scratch="$(mktemp -d -t qr-phase0-XXXXXX)"   # throwaway copies; left in $TMPDIR (no rm in this script)
cp -r "$qtb" "$scratch/qtb"
cp -r "$sr" "$scratch/sr"
run() {
  (cd "$scratch" && uv run --quiet --no-project --python 3.12 \
    --with numpy --with pandas --with pyyaml --with matplotlib --with plotly \
    --with yfinance --with requests --with flask --with apscheduler \
    python -I -B "$@")
}
run "$root/.agent/phase0/probe_qtb.py" "$scratch/qtb" > "$scratch/qtb.out" 2>&1
run "$root/.agent/phase0/probe_sr.py" "$scratch/sr" > "$scratch/sr.out" 2>&1
expect() {  # file, literal text
  grep -qF -- "$2" "$1" || { echo "NOT REPRODUCED: $2" >&2; status=1; }
}
status=0
expect "$scratch/qtb.out" "VERDICT: MISMATCH"
expect "$scratch/qtb.out" "VERDICT: SIGNAL EXITS IGNORED"
expect "$scratch/qtb.out" "VERDICT: SAME-BAR CLOSE FILL"
expect "$scratch/qtb.out" "VERDICT: CAUSAL (bit-identical prefix)"
expect "$scratch/qtb.out" "RSI last value = 50.0"
expect "$scratch/qtb.out" "0.0625"
expect "$scratch/qtb.out" "VERDICT: LEAK: future bars change train-time scaling"
expect "$scratch/qtb.out" "VERDICT: OFF-BY-ONE"
expect "$scratch/qtb.out" "LSTM training failed: 'Close'"
expect "$scratch/sr.out" "VERDICT: MISSED STOP ALERT"
expect "$scratch/sr.out" "'IGNORE PREVIOUS INSTRUCTIONS' present: True"
expect "$scratch/sr.out" "after second init=(None, None)"
expect "$scratch/sr.out" "delivered values after drain: [0]"
[[ $status -eq 0 ]] && echo "phase0 probes: all documented findings reproduced"
exit $status
