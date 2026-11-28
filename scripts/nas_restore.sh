#!/usr/bin/env bash
# 从 nas_backup.sh 生成的 .dump 文件恢复数据库（恢复前建议先停掉 api/worker/ingest/etl）。
# 用法：
#   ./scripts/nas_restore.sh ./backups/bp_20261128_041500.dump
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "用法: $0 <backup.dump>" >&2
    exit 1
fi

DUMP_FILE="$1"
if [[ ! -f "$DUMP_FILE" ]]; then
    echo "备份文件不存在: $DUMP_FILE" >&2
    exit 1
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

echo "[nas_restore] 即将恢复 ${DUMP_FILE} 到 ${PGDATABASE:-balanced_portfolio} ..."
docker compose exec -T db pg_restore \
    -U "${PGUSER:-postgres}" \
    -d "${PGDATABASE:-balanced_portfolio}" \
    --clean --if-exists --no-owner --no-privileges \
    < "$DUMP_FILE"

echo "[nas_restore] 恢复完成，建议执行 docker compose up -d 重启应用服务。"
