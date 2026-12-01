"""管理端后台任务进度 API（仅超级管理员）。

聚合展示两类后台任务进度：
1. `bp_task`：组合回测、T-1 自动日更、全量/单标的增量拉取、场外衍生品定价及 MCP 异步任务；
2. `bp_etl_run`：统一行情 ETL 波次运行进度、数据集覆盖率与待追赶队列（表未初始化时优雅降级）。
"""

from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query

from . import auth, data_health, db, feishu_commands, notifications, tasking
from .repositories import _json_safe

logger = logging.getLogger(__name__)

VALID_TASK_STATUSES = ("queued", "running", "success", "failed", "cancelled")
ACTIVE_TASK_STATUSES = ("queued", "running")


def _iso(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def _duration_ms(started_at: Any, finished_at: Any) -> Optional[int]:
    if not isinstance(started_at, dt.datetime) or not isinstance(finished_at, dt.datetime):
        return None
    try:
        delta = (finished_at - started_at).total_seconds()
    except TypeError:
        return None
    return max(0, int(delta * 1000))


def _progress_pct(status: str, current: Any, total: Any) -> int:
    if status == "success":
        return 100
    cur_n = int(current or 0)
    tot_n = int(total or 0)
    if tot_n <= 0:
        return 0
    return max(0, min(100, round((cur_n / tot_n) * 100)))


def _table_exists(conn: Any, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
        row = cur.fetchone()
    return bool(row and row[0] is not None)


def _bp_task_columns(conn: Any) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'bp_task'"
        )
        return {row[0] for row in cur.fetchall()}


def query_task_summary(conn: Any) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT
                 COUNT(*) FILTER (WHERE status = 'queued') AS queued,
                 COUNT(*) FILTER (WHERE status = 'running') AS running,
                 COUNT(*) FILTER (
                   WHERE status = 'success' AND created_at >= now() - interval '24 hours'
                 ) AS success_24h,
                 COUNT(*) FILTER (
                   WHERE status = 'failed' AND created_at >= now() - interval '24 hours'
                 ) AS failed_24h,
                 COUNT(*) AS total
               FROM bp_task"""
        )
        row = cur.fetchone() or (0, 0, 0, 0, 0)
        queued = int(row[0] or 0)
        running = int(row[1] or 0)
        success_24h = int(row[2] or 0)
        failed_24h = int(row[3] or 0)
        total = int(row[4] or 0)

        cur.execute(
            """SELECT task_type, COUNT(*)
               FROM bp_task
               WHERE status IN ('queued', 'running')
               GROUP BY task_type
               ORDER BY task_type"""
        )
        active_by_type = {str(t): int(c or 0) for t, c in cur.fetchall()}

    return {
        "queued": queued,
        "running": running,
        "active": queued + running,
        "success_24h": success_24h,
        "failed_24h": failed_24h,
        "total": total,
        "active_by_type": active_by_type,
    }


def query_tasks(
    conn: Any,
    *,
    status: Optional[str] = None,
    task_type: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    cols = _bp_task_columns(conn)
    has_initiated_via = "initiated_via" in cols
    has_execution_owner = "execution_owner" in cols
    has_updated_at = "updated_at" in cols
    has_portfolio = _table_exists(conn, "bp_portfolio")
    has_user = _table_exists(conn, "bp_user")

    initiated_expr = "t.initiated_via" if has_initiated_via else "NULL::text"
    owner_exec_expr = "t.execution_owner" if has_execution_owner else "NULL::text"
    updated_expr = "t.updated_at" if has_updated_at else "t.created_at"
    portfolio_join = (
        "LEFT JOIN bp_portfolio p ON p.portfolio_id = t.portfolio_id" if has_portfolio else ""
    )
    portfolio_name_expr = "p.name" if has_portfolio else "NULL::text"
    portfolio_demo_expr = "p.is_demo" if has_portfolio else "NULL::boolean"
    user_join = "LEFT JOIN bp_user u ON u.user_id = t.owner_user_id" if has_user else ""
    user_email_expr = "u.email" if has_user else "NULL::text"

    where_clauses: list[str] = []
    params: list[Any] = []

    norm_status = (status or "").strip().lower()
    if norm_status and norm_status != "all":
        if norm_status == "active":
            where_clauses.append("t.status IN ('queued', 'running')")
        elif norm_status in VALID_TASK_STATUSES:
            where_clauses.append("t.status = %s")
            params.append(norm_status)
        else:
            raise HTTPException(400, f"未知任务状态筛选: {status}")

    norm_type = (task_type or "").strip()
    if norm_type and norm_type.lower() != "all":
        where_clauses.append("t.task_type = %s")
        params.append(norm_type)

    norm_q = (q or "").strip()
    if norm_q:
        like = f"%{norm_q}%"
        search_parts = [
            "t.task_id::text ILIKE %s",
            "COALESCE(t.celery_id, '') ILIKE %s",
            "COALESCE(t.progress_message, '') ILIKE %s",
            "COALESCE(t.error, '') ILIKE %s",
        ]
        search_params: list[Any] = [like, like, like, like]
        if has_portfolio:
            search_parts.append("COALESCE(p.name, '') ILIKE %s")
            search_params.append(like)
        if has_user:
            search_parts.append("COALESCE(u.email, '') ILIKE %s")
            search_params.append(like)
        where_clauses.append("(" + " OR ".join(search_parts) + ")")
        params.extend(search_params)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    count_sql = f"""
        SELECT COUNT(*)
        FROM bp_task t
        {portfolio_join}
        {user_join}
        {where_sql}
    """

    list_sql = f"""
        SELECT
            t.task_id::text,
            t.celery_id,
            t.task_type,
            t.status,
            t.portfolio_id,
            {portfolio_name_expr} AS portfolio_name,
            {portfolio_demo_expr} AS portfolio_is_demo,
            t.owner_user_id,
            {user_email_expr} AS owner_email,
            {initiated_expr} AS initiated_via,
            {owner_exec_expr} AS execution_owner,
            t.progress_current,
            t.progress_total,
            t.progress_message,
            CASE
                WHEN jsonb_typeof(t.result) = 'object' THEN t.result - 'chart' - 'nav'
                ELSE t.result
            END AS result_summary,
            t.error,
            t.created_at,
            t.started_at,
            t.finished_at,
            {updated_expr} AS updated_at
        FROM bp_task t
        {portfolio_join}
        {user_join}
        {where_sql}
        ORDER BY
            CASE t.status
                WHEN 'running' THEN 0
                WHEN 'queued' THEN 1
                ELSE 2
            END ASC,
            t.created_at DESC,
            t.task_id DESC
        LIMIT %s OFFSET %s
    """

    with conn.cursor() as cur:
        cur.execute(count_sql, params)
        filtered_total = int((cur.fetchone() or (0,))[0] or 0)
        cur.execute(list_sql, [*params, limit, offset])
        rows = cur.fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        raw_summary = r[14] if isinstance(r[14], dict) else {}
        st = str(r[3])
        cur_n = int(r[11] or 0)
        tot_n = int(r[12] or 0)
        started_at = r[17]
        finished_at = r[18]
        items.append(
            {
                "task_id": str(r[0]),
                "celery_id": r[1],
                "task_type": r[2],
                "status": st,
                "portfolio_id": r[4],
                "portfolio_name": r[5],
                "portfolio_is_demo": bool(r[6]) if r[6] is not None else None,
                "owner_user_id": r[7],
                "owner_email": r[8],
                "initiated_via": r[9],
                "execution_owner": r[10],
                "progress_current": cur_n,
                "progress_total": tot_n,
                "progress_pct": _progress_pct(st, cur_n, tot_n),
                "progress_message": r[13],
                "result_summary": _json_safe(raw_summary),
                "error": r[15],
                "created_at": _iso(r[16]),
                "started_at": _iso(started_at),
                "finished_at": _iso(finished_at),
                "updated_at": _iso(r[19]),
                "duration_ms": _duration_ms(started_at, finished_at),
            }
        )
    return items, filtered_total


def query_etl_progress(conn: Any, *, etl_limit: int = 20) -> dict[str, Any]:
    if not _table_exists(conn, "bp_etl_run"):
        return {
            "available": False,
            "latest_trading_date": None,
            "running_count": 0,
            "catching_up_count": 0,
            "backlog_total": 0,
            "datasets": [],
            "runs": [],
        }

    try:
        latest = data_health._latest_trading_date(conn) if _table_exists(conn, "bp_trading_calendar") else None
        datasets = data_health._dataset_overview(conn, latest)
        try:
            coverage = data_health._coverage_counts(conn, latest)
        except Exception:  # noqa: BLE001 - 主数据表未就绪时仅缺省覆盖分子分母
            coverage = {}

        serialized_datasets: list[dict[str, Any]] = []
        for item in datasets:
            last_run = item.get("last_run")
            if isinstance(last_run, dict):
                last_run = {
                    **last_run,
                    "trade_date": _iso(last_run.get("trade_date")),
                    "achieved_coverage": (
                        float(last_run["achieved_coverage"])
                        if last_run.get("achieved_coverage") is not None
                        else None
                    ),
                    "finished_at": _iso(last_run.get("finished_at")),
                }
            serialized_datasets.append(
                {
                    "dataset": item["dataset"],
                    "coverage_kind": item.get("coverage_kind"),
                    "latest_trading_date": _iso(item.get("latest_trading_date")),
                    "last_success_date": _iso(item.get("last_success_date")),
                    "ready": bool(item.get("ready")),
                    "backlog": int(item.get("backlog") or 0),
                    "coverage": coverage.get(item["dataset"]),
                    "last_run": last_run,
                    "state_updated_at": _iso(item.get("state_updated_at")),
                }
            )

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM bp_etl_run WHERE status = 'running'")
            running_count = int((cur.fetchone() or (0,))[0] or 0)

            cur.execute(
                """SELECT run_id, dataset, trade_date, wave, status,
                          target_coverage, achieved_coverage, rows_written,
                          errors, started_at, finished_at
                   FROM bp_etl_run
                   ORDER BY
                       CASE WHEN status = 'running' THEN 0 ELSE 1 END ASC,
                       run_id DESC
                   LIMIT %s""",
                (etl_limit,),
            )
            run_rows = cur.fetchall()

        runs: list[dict[str, Any]] = []
        for r in run_rows:
            started_at = r[9]
            finished_at = r[10]
            runs.append(
                {
                    "run_id": int(r[0]),
                    "dataset": r[1],
                    "trade_date": _iso(r[2]),
                    "wave": int(r[3] or 0),
                    "status": r[4],
                    "target_coverage": float(r[5]) if r[5] is not None else None,
                    "achieved_coverage": float(r[6]) if r[6] is not None else None,
                    "rows_written": int(r[7] or 0),
                    "errors": int(r[8] or 0),
                    "started_at": _iso(started_at),
                    "finished_at": _iso(finished_at),
                    "duration_ms": _duration_ms(started_at, finished_at),
                }
            )

        backlog_total = sum(int(d.get("backlog") or 0) for d in serialized_datasets)

        def _is_empty_master(item: dict[str, Any]) -> bool:
            cov = item.get("coverage")
            return (
                isinstance(cov, dict)
                and int(cov.get("total") or 0) == 0
                and int(item.get("backlog") or 0) == 0
                and item.get("last_success_date") is None
            )

        catching_up_count = sum(
            1
            for d in serialized_datasets
            if not _is_empty_master(d)
            and (
                not d.get("ready")
                or (isinstance(d.get("last_run"), dict) and d["last_run"].get("status") == "catching_up")
            )
        )
        return {
            "available": True,
            "latest_trading_date": _iso(latest),
            "running_count": running_count,
            "catching_up_count": catching_up_count,
            "backlog_total": backlog_total,
            "datasets": serialized_datasets,
            "runs": runs,
        }
    except Exception:  # noqa: BLE001 - ETL 监控异常不阻断 bp_task 展示
        logger.warning("读取 ETL 运行进度失败，降级为空状态", exc_info=True)
        return {
            "available": False,
            "latest_trading_date": None,
            "running_count": 0,
            "catching_up_count": 0,
            "backlog_total": 0,
            "datasets": [],
            "runs": [],
        }


def query_feishu_queues(conn: Any, *, limit: int = 20) -> dict[str, Any]:
    """Query Feishu outbound notification outbox and inbound command event queues."""
    has_outbox = _table_exists(conn, "bp_notification_outbox")
    has_commands = _table_exists(conn, "bp_feishu_command_event")
    if not has_outbox and not has_commands:
        return {
            "available": False,
            "outbox_summary": {"pending": 0, "sending": 0, "sent": 0, "failed": 0, "exhausted": 0, "total": 0},
            "command_summary": {"pending": 0, "sending": 0, "sent": 0, "failed": 0, "exhausted": 0, "total": 0},
            "notifications": [],
            "commands": [],
        }

    def _empty_summary() -> dict[str, int]:
        return {"pending": 0, "sending": 0, "sent": 0, "failed": 0, "exhausted": 0, "total": 0}

    outbox_summary = _empty_summary()
    command_summary = _empty_summary()
    notif_items: list[dict[str, Any]] = []
    cmd_items: list[dict[str, Any]] = []

    try:
        has_portfolio = _table_exists(conn, "bp_portfolio")
        if has_outbox:
            with conn.cursor() as cur:
                cur.execute("SELECT status, COUNT(*) FROM bp_notification_outbox GROUP BY status")
                for st, cnt in cur.fetchall():
                    n = int(cnt or 0)
                    outbox_summary["total"] += n
                    if st in outbox_summary:
                        outbox_summary[str(st)] = n

                pjoin = "LEFT JOIN bp_portfolio p ON p.portfolio_id = n.portfolio_id" if has_portfolio else ""
                pname = "p.name" if has_portfolio else "NULL::text"
                cur.execute(
                    f"""SELECT n.notification_id, n.channel, n.event_type, n.portfolio_id,
                               {pname} AS portfolio_name, n.method, n.trade_date,
                               n.status, n.attempts, n.next_attempt_at, n.sent_at,
                               n.last_error, n.created_at, n.updated_at
                        FROM bp_notification_outbox n
                        {pjoin}
                        ORDER BY
                            CASE n.status
                                WHEN 'failed' THEN 0
                                WHEN 'exhausted' THEN 1
                                WHEN 'pending' THEN 2
                                WHEN 'sending' THEN 3
                                ELSE 4
                            END ASC,
                            n.created_at DESC,
                            n.notification_id DESC
                        LIMIT %s""",
                    (limit,),
                )
                for r in cur.fetchall():
                    notif_items.append(
                        {
                            "notification_id": int(r[0]),
                            "channel": r[1],
                            "event_type": r[2],
                            "portfolio_id": int(r[3]) if r[3] is not None else None,
                            "portfolio_name": r[4],
                            "method": r[5],
                            "trade_date": _iso(r[6]),
                            "status": r[7],
                            "attempts": int(r[8] or 0),
                            "next_attempt_at": _iso(r[9]),
                            "sent_at": _iso(r[10]),
                            "last_error": r[11],
                            "created_at": _iso(r[12]),
                            "updated_at": _iso(r[13]),
                        }
                    )

        if has_commands:
            with conn.cursor() as cur:
                cur.execute("SELECT status, COUNT(*) FROM bp_feishu_command_event GROUP BY status")
                for st, cnt in cur.fetchall():
                    n = int(cnt or 0)
                    command_summary["total"] += n
                    if st in command_summary:
                        command_summary[str(st)] = n

                cur.execute(
                    """SELECT command_event_id, chat_type, command, argument,
                              status, attempts, next_attempt_at, replied_at,
                              last_error, created_at, updated_at
                       FROM bp_feishu_command_event
                       ORDER BY
                           CASE status
                               WHEN 'failed' THEN 0
                               WHEN 'exhausted' THEN 1
                               WHEN 'pending' THEN 2
                               WHEN 'sending' THEN 3
                               ELSE 4
                           END ASC,
                           created_at DESC,
                           command_event_id DESC
                       LIMIT %s""",
                    (limit,),
                )
                for r in cur.fetchall():
                    cmd_items.append(
                        {
                            "command_event_id": int(r[0]),
                            "chat_type": r[1],
                            "command": r[2],
                            "argument": r[3],
                            "status": r[4],
                            "attempts": int(r[5] or 0),
                            "next_attempt_at": _iso(r[6]),
                            "replied_at": _iso(r[7]),
                            "last_error": r[8],
                            "created_at": _iso(r[9]),
                            "updated_at": _iso(r[10]),
                        }
                    )
        return {
            "available": True,
            "outbox_summary": outbox_summary,
            "command_summary": command_summary,
            "notifications": notif_items,
            "commands": cmd_items,
        }
    except Exception:  # noqa: BLE001 - 飞书队列异常不阻断主任务页展示
        logger.warning("读取飞书消息队列失败，降级为空状态", exc_info=True)
        return {
            "available": False,
            "outbox_summary": _empty_summary(),
            "command_summary": _empty_summary(),
            "notifications": [],
            "commands": [],
        }


def register_routes(app: FastAPI) -> None:
    @app.get("/api/admin/tasks")
    def list_admin_tasks(
        status: Optional[str] = Query(None, description="状态筛选: all/active/queued/running/success/failed/cancelled"),
        task_type: Optional[str] = Query(None, description="任务类型筛选"),
        q: Optional[str] = Query(None, description="搜索关键字(task_id/组合名/邮箱/消息/错误)"),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        etl_limit: int = Query(20, ge=1, le=100),
        feishu_limit: int = Query(20, ge=1, le=100),
        _user: auth.UserContext = Depends(auth.require_super_admin),
    ) -> dict[str, Any]:
        with db.get_conn() as conn:
            summary = query_task_summary(conn)
            tasks, filtered_total = query_tasks(
                conn,
                status=status,
                task_type=task_type,
                q=q,
                limit=limit,
                offset=offset,
            )
            etl = query_etl_progress(conn, etl_limit=etl_limit)
            feishu = query_feishu_queues(conn, limit=feishu_limit)

        return {
            "summary": summary,
            "tasks": tasks,
            "filtered_total": filtered_total,
            "limit": limit,
            "offset": offset,
            "etl": etl,
            "feishu": feishu,
            "task_mode": os.getenv("BP_TASK_MODE", "celery").lower(),
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }

    @app.post("/api/admin/tasks/notifications/{notification_id}/retry")
    def retry_feishu_notification(
        notification_id: int,
        background_tasks: BackgroundTasks,
        _user: auth.UserContext = Depends(auth.require_super_admin),
    ) -> dict[str, Any]:
        """重置失败/待发的飞书通知并立即触发重推。"""
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM bp_notification_outbox WHERE notification_id = %s",
                    (notification_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(404, "通知记录不存在")
                if row[0] == "sent":
                    raise HTTPException(409, "该通知已发送成功，无需重推")
                cur.execute(
                    """UPDATE bp_notification_outbox
                       SET status='pending', attempts=0, next_attempt_at=now(),
                           locked_at=NULL, last_error=NULL, updated_at=now()
                       WHERE notification_id=%s""",
                    (notification_id,),
                )
            conn.commit()
        celery_id = tasking.enqueue_task("bp_api.dispatch_notifications", {})
        if not celery_id:
            background_tasks.add_task(
                notifications.dispatch_pending, notification_id=notification_id, limit=1
            )
        return {"ok": True, "notification_id": notification_id, "dispatched": "celery" if celery_id else "inline"}

    @app.post("/api/admin/tasks/feishu-commands/{command_event_id}/retry")
    def retry_feishu_command(
        command_event_id: int,
        background_tasks: BackgroundTasks,
        _user: auth.UserContext = Depends(auth.require_super_admin),
    ) -> dict[str, Any]:
        """重置失败/待回复的飞书机器人命令并立即触发重试回复。"""
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM bp_feishu_command_event WHERE command_event_id = %s",
                    (command_event_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(404, "命令记录不存在")
                if row[0] == "sent":
                    raise HTTPException(409, "该命令已回复成功，无需重试")
                cur.execute(
                    """UPDATE bp_feishu_command_event
                       SET status='pending', attempts=0, next_attempt_at=now(),
                           locked_at=NULL, last_error=NULL, updated_at=now()
                       WHERE command_event_id=%s""",
                    (command_event_id,),
                )
            conn.commit()
        celery_id = tasking.enqueue_task(
            "bp_api.dispatch_feishu_commands",
            {"command_event_id": command_event_id, "limit": 1},
        )
        if not celery_id:
            background_tasks.add_task(
                feishu_commands.dispatch_pending, command_event_id=command_event_id, limit=1
            )
        return {"ok": True, "command_event_id": command_event_id, "dispatched": "celery" if celery_id else "inline"}
