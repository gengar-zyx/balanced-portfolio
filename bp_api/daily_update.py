"""行情刷新后的 T-1 portfolio 自动更新编排。"""

from __future__ import annotations

import logging

import psycopg

from . import repositories as repo, tasking

logger = logging.getLogger(__name__)


def _dispatch_backtest(conn: psycopg.Connection, task_id: str, portfolio_id: int) -> None:
    """Dispatch a committed task; atomic claiming makes queue fallback safe."""
    celery_id = tasking.enqueue_backtest(task_id, portfolio_id)
    if celery_id:
        tasking.set_celery_id(conn, task_id, celery_id)
        conn.commit()
        return

    # Schedulers have no FastAPI BackgroundTasks lifecycle. Run the existing
    # fallback here, on its own connection, after releasing all portfolio locks.
    from . import db
    from .settings import load_settings
    from .tasks import run_backtest_background

    logger.warning("自动更新队列不可用，使用本地回测 task_id=%s portfolio_id=%s", task_id, portfolio_id)
    settings = load_settings()
    db.init_pool(settings)
    run_backtest_background(portfolio_id, settings, task_id=task_id)


def refresh_all_asset_status(conn: psycopg.Connection, *, with_count: bool = False) -> None:
    """批量刷新全部非删除资产的状态行。

    默认 with_count=False: 只做廉价的 MAX(trade_date) 刷新(巡检/ingest 收尾等热路径,
    不触碰 raw_rows/clean_rows)。管理端「刷新状态」按钮等需要精确行数的调用方
    显式传 with_count=True(全表 COUNT 扫描, 低频手动操作可接受)。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, source FROM bp_index_config"
            " WHERE is_deleted = 0 AND (managed_by IS NULL)"
        )
        pairs = cur.fetchall()
    for symbol, source in pairs:
        repo.refresh_asset_status(conn, symbol, source, with_count=with_count)


def enqueue_ready_portfolios(
    conn: psycopg.Connection,
    *,
    include_failed: bool = False,
) -> list[dict]:
    """每组合排队更新到"该组合所有成分都有完整行情的那一天"。

    target_per_portfolio = MIN(各成分 last_clean_date)。
    - 任一成分无清洗数据(min_clean IS NULL) → 跳过(数据未到齐)。
    - result_date >= min_clean → 跳过(已更新到该日)。
    - include_failed=True 时，已失败组合即使日期未推进也重试；用于管理员手动排障，
      定时巡检仍保持日期幂等，避免永久性计算错误每 20 分钟反复重试。
    - 否则排队回测; 回测引擎(load_price_panel)会截断面板到 min last_valid, nav 止于该日。
    - 超过 10 分钟仍 queued 的自动更新复用任务 ID 重投，恢复进程中断或消息丢失。

    本函数会提交传入连接的事务（包括此前刷新过的资产状态），再发布任务。
    调用方不得将它放在需要整体回滚的事务或 conn.transaction() 中。
    """
    with conn.cursor() as cur:
        # REST/MCP mutations lock the owner before the portfolio. Use the same
        # order because creating a task also takes a foreign-key lock on its owner.
        cur.execute(
            """SELECT user_id FROM bp_user
               WHERE user_id IN (SELECT owner_user_id FROM bp_portfolio)
               ORDER BY user_id FOR KEY SHARE SKIP LOCKED"""
        )
        owners = [row[0] for row in cur.fetchall()]
        cur.execute(
            """SELECT p.portfolio_id, p.owner_user_id, p.status,
                      COALESCE(st.last_result_trade_date, p.data_as_of_date) AS result_date,
                      mins.min_clean
               FROM bp_portfolio p
               LEFT JOIN bp_portfolio_update_state st ON st.portfolio_id = p.portfolio_id
               LEFT JOIN LATERAL (
                   SELECT CASE
                              WHEN COUNT(*) = 0
                                OR COUNT(*) FILTER (WHERE s.last_clean_date IS NULL) > 0
                              THEN NULL
                              ELSE MIN(s.last_clean_date)
                          END AS min_clean
                   FROM (
                       SELECT DISTINCT symbol, source
                       FROM bp_portfolio_asset
                       WHERE portfolio_id = p.portfolio_id
                   ) a
                   LEFT JOIN bp_asset_data_status s
                     ON s.symbol = a.symbol AND s.source = a.source
               ) mins ON true
               WHERE (p.owner_user_id IS NULL OR p.owner_user_id = ANY(%s))
                 AND (p.status <> 'running' OR EXISTS (
                     SELECT 1 FROM bp_task t WHERE t.portfolio_id=p.portfolio_id
                       AND t.task_type='daily_update' AND t.status='queued'
                       AND t.updated_at < now() - interval '10 minutes'
                 ))
               ORDER BY p.portfolio_id
               FOR UPDATE OF p SKIP LOCKED""",
            (owners,),
        )
        portfolios = cur.fetchall()

    enqueued: list[dict] = []
    skipped: list[dict] = []
    for pid, owner_user_id, status, result_date, min_clean in portfolios:
        active = tasking.find_active_portfolio_task(conn, pid)
        if active:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE bp_task SET updated_at=now()
                       WHERE task_id=%s AND task_type='daily_update' AND status='queued'
                         AND updated_at < now() - interval '10 minutes'
                       RETURNING task_id""",
                    (active,),
                )
                recover = cur.fetchone()
            if recover:
                enqueued.append({"portfolio_id": pid, "task_id": active, "target_trade_date": min_clean})
            else:
                skipped.append({"portfolio_id": pid, "active_task": active})
            continue
        if min_clean is None:
            skipped.append({"portfolio_id": pid, "reason": "成分无清洗数据"})
            continue
        if result_date is not None and result_date >= min_clean and not (
            include_failed and status == "error"
        ):
            skipped.append({"portfolio_id": pid, "already_at": result_date, "min_clean": min_clean})
            continue
        task_id = tasking.create_task(
            conn,
            "daily_update",
            portfolio_id=pid,
            owner_user_id=owner_user_id,
            progress_total=6,
            message=f"行情已更新至 {min_clean}, 等待自动回测",
        )
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE bp_portfolio SET status='running', error=NULL WHERE portfolio_id=%s",
                (pid,),
            )
        enqueued.append({"portfolio_id": pid, "task_id": task_id, "target_trade_date": min_clean})

    # A fast worker can claim as soon as send_task returns. Both the task and
    # portfolio state must be visible first; publishing earlier loses the job.
    conn.commit()
    for item in enqueued:
        try:
            _dispatch_backtest(conn, item["task_id"], item["portfolio_id"])
        except Exception:  # noqa: BLE001 - committed queued tasks retry on the next scan
            conn.rollback()
            logger.exception("自动更新派发失败，将在后续巡检重试 task_id=%s", item["task_id"])

    logger.info(
        "自动更新 portfolio: 排队=%d 跳过=%d 跳过详情=%s",
        len(enqueued), len(skipped), skipped,
    )
    return enqueued
