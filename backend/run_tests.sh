#!/usr/bin/env bash
# AutoERP 全量测试：每个套件独立进程+独立DB，互不污染
cd "$(dirname "$0")"
PASS=0; FAIL=0; FAILED=""
for f in tests/test_*.py; do
  name=$(basename "$f" .py)
  rm -f /tmp/erp_test*.db*
  if python -m unittest "tests.$name" -v > /tmp/tout_$name.log 2>&1; then
    n=$(grep -c "ok$" /tmp/tout_$name.log)
    echo "✅ $name  ($n 用例)"
    PASS=$((PASS+n))
  else
    echo "❌ $name  详见 /tmp/tout_$name.log"
    tail -5 /tmp/tout_$name.log
    FAIL=$((FAIL+1)); FAILED="$FAILED $name"
  fi
done
echo "------------------------------------"
echo "通过用例: $PASS   失败套件: $FAIL$FAILED"
[ $FAIL -eq 0 ]
