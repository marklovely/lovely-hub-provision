#!/usr/bin/env bash
# Runs a command for invoice-app CI without putting its output in this public log.
# invoice-app is private: test output can carry source snippets and sample data,
# so the full log stays on the runner and only a pass/fail summary is printed.
# Full logs: run "CI full logs (VPS)" in invoice-app on the same commit.
set -uo pipefail
log="$(mktemp)"
"$@" >"$log" 2>&1
code=$?
grep -E '^(FAIL |[[:space:]]*(Test Suites:|Tests:|Test Files|Snapshots:|# (tests|pass|fail)|[0-9]+ (passed|failed|flaky|skipped)|✖ [0-9]+ problems?|  FAIL ))' "$log" \
  | sed -E 's/\x1b\[[0-9;]*m//g' | cut -c1-120 || true
if [ "$code" -eq 0 ]; then echo "OK"; else echo "FAILED (exit $code). Full log is private: run 'CI full logs (VPS)' in invoice-app."; fi
rm -f "$log"
exit "$code"
