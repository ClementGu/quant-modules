#!/usr/bin/env bash
# 跑全部 tests/test_*.py，全部 ALL PASS 才算过（详设 v3.2.2 §12 交付 8）。
set -euo pipefail
cd "$(dirname "$0")/.."

# Python >= 3.11 守卫（千问 P2-4）：core 用 str|None 等新语法，3.9 会直接炸
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
  echo "需要 Python >= 3.11，当前 $(python3 --version 2>&1)" >&2
  exit 1
}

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
