#!/bin/sh
# Each test in its own process, six at a time.
cd "$(dirname "$0")/.." || exit 1
if [ -n "$1" ]; then
  log=$(mktemp)
  if .venv/bin/python -m unittest "tests.test_yoto.Tests.$1" >"$log" 2>&1; then echo "ok   $1"; else echo "FAIL $1"; tail -15 "$log"; fi
  rm -f "$log"
  exit 0
fi
tests=$(grep -oE 'def test_[a-z0-9_]+' tests/test_yoto.py | cut -c5-)
out=$(echo "$tests" | xargs -P6 -n1 tests/run.sh)
echo "$out" | grep -v '^ok'
echo "$(echo "$out" | grep -c '^ok') of $(echo "$tests" | wc -l | tr -d ' ') passed"
