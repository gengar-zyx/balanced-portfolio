#!/usr/bin/env bash
# 一键备份 Docker Compose 中的 PostgreSQL 数据库到宿主机目录，并按天数自动轮转清理。
# 用法：
#   ./scripts/nas_backup.sh [备份目录，默认 ./backups] [保留天数，默认 14]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

BACKUP_DIR="${1:-${BP_BACKUP_DIR:-./backups}}"
KEEP_DAYS="${2:-${BP_BACKUP_KEEP_DAYS:-14}}"

if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

mkdir -p "$BACKUP_DIR"
TS="$(date +%Y%m%d_%H%M%S)"
OUT_FILE="${BACKUP_DIR%/}/bp_${TS}.dump"

echo "[nas_backup] 正在导出数据库 ${PGDATABASE:-balanced_portfolio} -> ${OUT_FILE}"
docker compose exec -T db pg_dump \
    -U "${PGUSER:-postgres}" \
    -d "${PGDATABASE:-balanced_portfolio}" \
    -Fc -Z 6 --no-owner --no-privileges \
    > "${OUT_FILE}.tmp"

mv "${OUT_FILE}.tmp" "$OUT_FILE"
SIZE="$(du -h "$OUT_FILE" | awk '{print $1}')"
echo "[nas_backup] 备份完成: ${OUT_FILE} (${SIZE})"

find "$BACKUP_DIR" -maxdepth 1 -name 'bp_*.dump' -type f -mtime "+${KEEP_DAYS}" -print -delete
