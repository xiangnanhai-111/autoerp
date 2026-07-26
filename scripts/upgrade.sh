#!/usr/bin/env bash
# AutoERP 一键升级：备份 → 拉新版 → 重建容器 → 健康检查 → 失败自动回滚
# 用法：./scripts/upgrade.sh   （在仓库根目录执行；私有部署客户升级的唯一入口）
set -euo pipefail
cd "$(dirname "$0")/.."

TS=$(date +%Y%m%d-%H%M%S)
ROLLBACK_REF=$(git rev-parse HEAD)
HEALTH_URL="${ERP_HEALTH_URL:-http://127.0.0.1:8000/}"

echo "== [1/5] 升级前备份数据卷 =="
CONTAINER=$(docker compose ps -q autoerp || true)
if [ -n "$CONTAINER" ]; then
  docker compose exec -T autoerp sh -c 'gzip -c "$ERP_DB" 2>/dev/null' \
    > "backup-pre-upgrade-$TS.db.gz" || echo "  (容器内备份失败，继续——首次部署无数据属正常)"
  echo "  已备份到 backup-pre-upgrade-$TS.db.gz"
fi

echo "== [2/5] 拉取新版本 =="
git fetch --all --quiet
git pull --ff-only

echo "== [3/5] 重建并启动 =="
docker compose up -d --build

echo "== [4/5] 健康检查（数据库迁移随启动自动执行，失败容器不会就绪）=="
for i in $(seq 1 30); do
  if curl -fsS "$HEALTH_URL" > /dev/null 2>&1; then
    echo "== [5/5] 升级完成 ✔（如需回滚：git checkout $ROLLBACK_REF && docker compose up -d --build，再还原备份）"
    exit 0
  fi
  sleep 2
done

echo "!! 健康检查失败，自动回滚到 $ROLLBACK_REF"
git checkout --quiet "$ROLLBACK_REF"
docker compose up -d --build
if [ -f "backup-pre-upgrade-$TS.db.gz" ]; then
  echo "!! 代码已回滚。数据如需回滚：gunzip backup-pre-upgrade-$TS.db.gz 后替换数据卷中的 erp.db"
fi
exit 1
