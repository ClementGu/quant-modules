#!/usr/bin/env bash
# 跑全部 tests/test_*.py，全部 ALL PASS 才算过（详设 v3.2.2 §12 交付 8）。
set -euo pipefail
cd "$(dirname "$0")/.."

fail=0
for f in tests/test_*.py; do
  echo "=== $f ==="
  if ! python3 "$f"; then
    fail=1
  fi
done

if [ "$fail" -ne 0 ]; then
  echo "FAIL"
  exit 1
fi
echo "ALL PASS"
