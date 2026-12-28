#!/usr/bin/env python3
"""Docker / NAS 自动幂等 SQL 迁移器（带 bp_schema_migration 账本表）。

行为说明：
1. 获取 PostgreSQL 咨询锁，避免多容器并发执行迁移。
2. 创建/检查 `bp_schema_migration` 账本表。
3. 若库为全新空库（账本为空且未检测到 `bp_data_source` / 既有哨兵表）且存在 `schema.sql`，
   自动执行镜像内置 `ddl/schema.sql` 初始化基础表结构（支持 TrueNAS/Portainer 纯镜像部署，无需挂载 `./ddl`）。
4. 若账本为空但库中已存在历史表（说明是从旧版 `init-docker.sh` 升级过来的既有 NAS 数据卷），
   按哨兵表自动登记既有基线迁移（绝不重复执行历史非幂等 DDL）。
5. 仅按数值序依次执行尚未登记的增量迁移（`>= 51` 的 `[0-9]*_*.sql` 及 `dev_*.sql`）。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bp_ingest.config import load_config  # noqa: E402
from bp_ingest.db import connect  # noqa: E402

logger = logging.getLogger("run_docker_migrations")

MIGRATION_LOCK_KEY = 704_202_611
NUMERIC_MIGRATION_RE = re.compile(r"^(\d+)_.+\.sql$")
MIN_INCREMENTAL_NUM = 51
_BP_NEXT_IF_GUARD_RE = re.compile(
    r"^[ \t]*IF\b(?:(?!\bEND\s+IF\s*;).)*?current_database\(\)(?:(?!\bEND\s+IF\s*;).)*?bp_next(?:(?!\bEND\s+IF\s*;).)*?RAISE\s+EXCEPTION(?:(?!\bEND\s+IF\s*;).)*?\bEND\s+IF\s*;",
    flags=re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def _relax_bp_next_guard(sql: str, db_name: str) -> str:
    """在非 postgres、非 bp_next* 的自定义业务库（如 Docker balanced_portfolio）上，
    精准剥离上游迁移里硬编码的 `IF ... current_database() ... bp_next ... RAISE EXCEPTION ... END IF;` 护栏，
    同时保留同块内的其他校验（如 PostgreSQL 18 版本检查）与业务 DDL；
    也保留不提及 bp_next 的 `current_database() = 'postgres'` 护栏。
    """
    normalized = (db_name or "").strip()
    if (
        not normalized
        or normalized == "postgres"
        or normalized == "bp_next"
        or normalized.startswith("bp_next_")
    ):
        return sql
    return _BP_NEXT_IF_GUARD_RE.sub(
        "-- [docker-migrator] relaxed upstream bp_next database guard for custom db;",
        sql,
    )


_INDEX_CONCURRENTLY_RE = re.compile(
    r"\b(CREATE\s+(?:UNIQUE\s+)?INDEX|DROP\s+INDEX)\s+CONCURRENTLY\b",
    flags=re.IGNORECASE,
)
_NONEMPTY_HYPERTABLE_GUARD_RE = re.compile(
    r"IF\s+has_rows\s+THEN\s+RAISE\s+EXCEPTION\s+'refusing to convert non-empty plain table[^']*'\s*,\s*spec\.tbl\s*;\s*END\s+IF\s*;",
    flags=re.IGNORECASE | re.DOTALL,
)


def _strip_concurrently_for_tx(sql: str) -> str:
    """在单事务迁移执行器内去掉 CREATE/DROP INDEX 的 CONCURRENTLY 关键字，
    避免 PostgreSQL 报 ActiveSqlTransaction 错误（不改动上游 DDL 原文件）。
    """
    return _INDEX_CONCURRENTLY_RE.sub(r"\1", sql)


def _relax_nonempty_hypertable_guard(sql: str) -> str:
    """在既有非空普通表的 Docker/NAS 数据卷上跳过 ddl/89 的 hypertable 转换抛错，
    同时保留对全新空表的 create_hypertable 转换以及末尾的覆盖索引创建。
    """
    return _NONEMPTY_HYPERTABLE_GUARD_RE.sub(
        "IF has_rows THEN\n"
        "                RAISE NOTICE '[docker-migrator] skip hypertable conversion for existing non-empty plain table %', spec.tbl;\n"
        "                CONTINUE;\n"
        "            END IF;",
        sql,
    )


def _prepare_migration_sql(sql: str, db_name: str) -> str:
    prepared = _relax_bp_next_guard(sql, db_name)
    prepared = _strip_concurrently_for_tx(prepared)
    prepared = _relax_nonempty_hypertable_guard(prepared)
    return prepared

# 旧版无账本表数据卷的自动基线探测（从高到低匹配，命中即认为 <= N 已应用）。
BASELINE_SENTINELS: tuple[tuple[int, str], ...] = (
    (82, "public.bp_data_audit_daily"),
    (79, "public.bp_data_freshness"),
    (75, "public.bp_etl_run"),
    (73, "public.bp_etf_quote_daily"),
    (71, "public.bp_stock_quote_daily"),
    (70, "public.bp_basket"),
    (67, "public.bp_market_valuation_index"),
    (52, "public.bp_index_master"),
)


def discover_migrations(ddl_dir: Path, *, min_num: int = MIN_INCREMENTAL_NUM) -> list[Path]:
    """按严格数值序发现 >= min_num 的增量迁移与 dev_*.sql。"""
    numeric: list[tuple[int, str, Path]] = []
    dev_files: list[Path] = []
    if not ddl_dir.is_dir():
        return []
    for path in ddl_dir.iterdir():
        if not path.is_file() or path.suffix != ".sql":
            continue
        m = NUMERIC_MIGRATION_RE.match(path.name)
        if m:
            num = int(m.group(1))
            if num >= min_num:
                numeric.append((num, path.name, path))
        elif path.name.startswith("dev_"):
            dev_files.append(path)
    numeric.sort(key=lambda item: (item[0], item[1]))
    dev_files.sort(key=lambda item: item.name)
    return [item[2] for item in numeric] + dev_files


def migration_number(filename: str) -> int | None:
    m = NUMERIC_MIGRATION_RE.match(filename)
    return int(m.group(1)) if m else None


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_ledger_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bp_schema_migration (
                filename   TEXT PRIMARY KEY,
                sha256     TEXT NOT NULL,
                note       TEXT NOT NULL DEFAULT 'applied',
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )


def detect_existing_baseline(conn) -> int:
    """在账本为空时，根据库内已存在的哨兵表判断旧数据卷的基线编号。"""
    with conn.cursor() as cur:
        for num, regclass_name in BASELINE_SENTINELS:
            cur.execute("SELECT to_regclass(%s)", (regclass_name,))
            row = cur.fetchone()
            if row and row[0] is not None:
                return num
    return 0


def has_base_schema(conn) -> bool:
    """判断基础表结构（schema.sql）是否已经初始化。"""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", ("public.bp_data_source",))
        row = cur.fetchone()
        return bool(row and row[0] is not None)


def run_migrations(
    conn,
    ddl_dir: Path,
    *,
    dry_run: bool = False,
    baseline_up_to: int | None = None,
    statement_timeout_ms: int = 600_000,
) -> dict:
    migrations = discover_migrations(ddl_dir)
    schema_path = ddl_dir / "schema.sql"
    applied_now: list[str] = []
    baselined: list[str] = []
    skipped: list[str] = []
    bootstrapped = False

    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        ensure_ledger_table(conn)
        conn.commit()

        db_name = ""
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            row = cur.fetchone()
            db_name = str(row[0] or "") if row else ""

        with conn.cursor() as cur:
            cur.execute("SELECT filename FROM bp_schema_migration")
            existing = {row[0] for row in cur.fetchall()}

        effective_baseline = baseline_up_to
        if effective_baseline is None and not existing:
            effective_baseline = detect_existing_baseline(conn)

        # 全新空库且未通过 db 容器 initdb.d 初始化时，自动应用内置 schema.sql
        if (
            not existing
            and not (effective_baseline and effective_baseline > 0)
            and schema_path.is_file()
            and not has_base_schema(conn)
        ):
            bootstrapped = True
            if not dry_run:
                sql = schema_path.read_text(encoding="utf-8")
                digest = file_sha256(schema_path)
                started = time.perf_counter()
                logger.info("检测到全新空库，初始化基础结构: %s", schema_path.name)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(statement_timeout_ms),),
                    )
                    cur.execute(sql, prepare=False)
                    cur.execute(
                        """
                        INSERT INTO bp_schema_migration (filename, sha256, note)
                        VALUES (%s, %s, 'bootstrap')
                        ON CONFLICT (filename) DO NOTHING
                        """,
                        (schema_path.name, digest),
                    )
                conn.commit()
                logger.info("基础结构初始化完成: %s (%.2fs)", schema_path.name, time.perf_counter() - started)
            existing.add(schema_path.name)

        if effective_baseline and effective_baseline > 0:
            for path in migrations:
                num = migration_number(path.name)
                if num is not None and num <= effective_baseline and path.name not in existing:
                    baselined.append(path.name)
                    if not dry_run:
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                INSERT INTO bp_schema_migration (filename, sha256, note)
                                VALUES (%s, %s, 'baseline_detected')
                                ON CONFLICT (filename) DO NOTHING
                                """,
                                (path.name, file_sha256(path)),
                            )
                    existing.add(path.name)
            if baselined and not dry_run:
                conn.commit()
                logger.info(
                    "检测到既有数据卷基线（<= %d），已登记 %d 个历史迁移不重复执行",
                    effective_baseline,
                    len(baselined),
                )

        for path in migrations:
            if path.name in existing:
                skipped.append(path.name)
                continue
            if dry_run:
                applied_now.append(path.name)
                continue
            sql = _prepare_migration_sql(path.read_text(encoding="utf-8"), db_name)
            digest = file_sha256(path)
            started = time.perf_counter()
            logger.info("执行迁移: %s", path.name)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(statement_timeout_ms),),
                )
                cur.execute(sql, prepare=False)
                cur.execute(
                    """
                    INSERT INTO bp_schema_migration (filename, sha256, note)
                    VALUES (%s, %s, 'applied')
                    ON CONFLICT (filename) DO NOTHING
                    """,
                    (path.name, digest),
                )
            conn.commit()
            logger.info("迁移完成: %s (%.2fs)", path.name, time.perf_counter() - started)
            applied_now.append(path.name)
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
            conn.commit()
        except Exception:  # noqa: BLE001
            pass

    return {
        "bootstrapped": bootstrapped,
        "applied": applied_now,
        "baselined": baselined,
        "skipped": skipped,
    }


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行 Balanced Portfolio 增量 SQL 迁移")
    parser.add_argument("--ddl-dir", default=str(ROOT / "ddl"), help="DDL 目录路径")
    parser.add_argument("--dry-run", action="store_true", help="仅打印待执行迁移，不写库")
    parser.add_argument(
        "--baseline-up-to",
        type=int,
        default=None,
        help="显式将 <= N 的迁移标记为已应用基线（不执行）",
    )
    parser.add_argument("--timeout-ms", type=int, default=600_000, help="单迁移语句超时(ms)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=getattr(logging, os.getenv("BP_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    cfg = load_config()
    with connect(cfg.db) as conn:
        result = run_migrations(
            conn,
            Path(args.ddl_dir),
            dry_run=args.dry_run,
            baseline_up_to=args.baseline_up_to,
            statement_timeout_ms=args.timeout_ms,
        )
    logger.info(
        "迁移检查完成: 新执行=%d, 基线登记=%d, 已跳过=%d",
        len(result["applied"]),
        len(result["baselined"]),
        len(result["skipped"]),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
