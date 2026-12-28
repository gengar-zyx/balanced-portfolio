"""Celery worker jobs."""

from __future__ import annotations

import logging

from bp_api import cache, db, feishu_commands, notifications, repositories as repo, tasking
from bp_api.settings import load_settings
from bp_api.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="bp_api.backtest", bind=True, max_retries=1)
def run_backtest_job(self, task_id: str, portfolio_id: int) -> dict:
    settings = load_settings()
    db.init_pool(settings)
    logger.info("Celery 回测开始 task_id=%s portfolio_id=%s", task_id, portfolio_id)
    try:
        notification_id = None
        with db.get_conn() as conn:
            if not tasking.claim_compute_task(conn, task_id, "正在加载行情与组合参数", executor="celery"):
                return {"task_id": task_id, "duplicate": True}
            conn.commit()
            notification_id = repo.run_and_save(conn, portfolio_id, settings, task_id=task_id)
            tasking.mark_success(conn, task_id, {"portfolio_id": portfolio_id})
            conn.commit()
        if notification_id is not None:
            try:
                notifications.dispatch_pending(notification_id=notification_id, limit=1)
            except Exception:  # noqa: BLE001 - 通知基础设施不得改变回测状态
                logger.exception("即时飞书通知派发失败 notification_id=%s", notification_id)
        cache.delete_pattern(f"portfolio_result:{portfolio_id}:*")
        logger.info("Celery 回测完成 task_id=%s portfolio_id=%s", task_id, portfolio_id)
        return {"portfolio_id": portfolio_id, "task_id": task_id}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Celery 回测失败 task_id=%s portfolio_id=%s", task_id, portfolio_id)
        alert_id = None
        with db.get_conn() as conn:
            tasking.mark_failed(conn, task_id, str(exc))
            try:
                alert_id = notifications.enqueue_task_failure_event(
                    conn,
                    task_id=task_id,
                    portfolio_id=portfolio_id,
                    error=str(exc),
                )
            except Exception:  # noqa: BLE001 - 告警失败不影响任务状态
                logger.exception("失败告警入队异常 task_id=%s", task_id)
            conn.commit()
        if alert_id is not None:
            try:
                notifications.dispatch_pending(notification_id=alert_id, limit=1)
            except Exception:  # noqa: BLE001
                logger.exception("即时失败告警派发失败 notification_id=%s", alert_id)
        raise


@celery_app.task(name="bp_api.ingest_all", bind=True, max_retries=1)
def run_ingest_all_job(self, task_id: str) -> dict:
    """全量增量行情拉取 + 清洗 + 组合自动排队更新。"""
    settings = load_settings()
    db.init_pool(settings)
    logger.info("Celery 全量拉取开始 task_id=%s", task_id)
    try:
        from bp_ingest.config import load_config as load_ingest_config
        from bp_ingest import ingest as bp_ingest_run
        from bp_ingest.http_session import install_hardened_session
        from bp_ingest.sources import prewarm_em_code_maps

        # 幂等; worker_process_init 已装过则直接返回。兜底: 热重载/非 prefork 池。
        install_hardened_session()
        prewarm_em_code_maps()

        with db.get_conn() as conn:
            if not tasking.claim_compute_task(
                conn,
                task_id,
                "步骤 1/3：拉取全量增量行情",
                executor="celery",
            ):
                logger.info("Celery 全量拉取重复投递已跳过 task_id=%s", task_id)
                return {"task_id": task_id, "duplicate": True}
            conn.commit()
        app_cfg = load_ingest_config()
        results = bp_ingest_run.run(app_cfg, symbols=None, refresh_clean=True)
        # ingest.run 内部已刷新清洗表并调用 enqueue_ready_portfolios。
        with db.get_conn() as conn:
            tasking.update_progress(conn, task_id, 3, 3, "全量拉取完成")
            tasking.mark_success(conn, task_id, {"symbols": len(results)})
            conn.commit()
        logger.info("Celery 全量拉取完成 task_id=%s", task_id)
        return {"task_id": task_id, "symbols": len(results)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Celery 全量拉取失败 task_id=%s", task_id)
        with db.get_conn() as conn:
            tasking.mark_failed(conn, task_id, str(exc))
            conn.commit()
        raise


@celery_app.task(name="bp_api.asset_ingest", bind=True, max_retries=1)
def run_asset_ingest_job(self, task_id: str, symbol: str, source: str) -> dict:
    """单资产补拉: 保存新投资品后立即拉该标的的全量历史 + 清洗 + 状态校准。

    与 bp_api.ingest_all 的区别是只处理一个 symbol(probe 被限频挡住的场景),
    复用同一份实现在 bp_api.tasks, 避免 inline/Celery 两条路径行为漂移。
    """
    settings = load_settings()
    db.init_pool(settings)
    logger.info("Celery 单资产补拉开始 task_id=%s %s@%s", task_id, symbol, source)
    from bp_api import tasks as api_tasks

    api_tasks.run_asset_ingest_background(symbol, source, task_id)
    return {"task_id": task_id, "symbol": symbol, "source": source}


@celery_app.task(name="bp_api.price_otc", bind=True, max_retries=0)
def run_otc_price_job(self, task_id: str, spec: dict, deal_id: int | None = None) -> dict:
    """场外衍生品异步定价 (含 Greeks)。"""
    settings = load_settings()
    db.init_pool(settings)
    logger.info("Celery OTC 定价开始 task_id=%s deal_id=%s", task_id, deal_id)
    try:
        with db.get_conn() as conn:
            if not tasking.claim_compute_task(conn, task_id, "开始定价", executor="celery"):
                return {"task_id": task_id, "duplicate": True}
            conn.commit()

        def cb(cur: int, total: int, msg: str) -> None:
            try:
                with db.get_conn() as c2:
                    tasking.update_progress(c2, task_id, cur, total, msg)
                    c2.commit()
            except Exception:  # noqa: BLE001
                pass

        from bp_api.otc_service import run_otc_pricing
        with db.get_conn() as conn:
            result = run_otc_pricing(conn, spec, progress_cb=cb)
            if deal_id is not None:
                from bp_api import repositories_otc as rotc
                rotc.save_deal_valuation(conn, deal_id, result, task_id=task_id)
                conn.commit()
            tasking.mark_success(conn, task_id, result)
            conn.commit()
        logger.info("Celery OTC 定价完成 task_id=%s", task_id)
        return {"task_id": task_id}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Celery OTC 定价失败 task_id=%s", task_id)
        with db.get_conn() as conn:
            tasking.mark_failed(conn, task_id, str(exc))
            conn.commit()
        raise


@celery_app.task(name="bp_api.refresh_calendar")
def run_refresh_calendar() -> dict:
    """定时刷新 A股交易日历 (官方段 + 未来外推)。"""
    settings = load_settings()
    db.init_pool(settings)
    from bp_api import repositories_otc as rotc
    try:
        with db.get_conn() as conn:
            info = rotc.refresh_trading_calendar(conn)
            conn.commit()
        logger.info("交易日历定时刷新完成: %s", info)
        return info
    except Exception:  # noqa: BLE001
        logger.exception("交易日历定时刷新失败")
        raise


@celery_app.task(name="bp_api.refresh_crypto")
def run_refresh_crypto() -> dict:
    """每日 (beat) 兜底重算 crypto 相关性: 调度器(inline 模式)不可用时由 worker 跑。

    请求路径永不计算; 27s 全量重算落库 + 失效 Redis + ping Next.js revalidate。
    """
    settings = load_settings()
    db.init_pool(settings)
    try:
        from bp_ingest.crypto_corr import compute_and_store_crypto_corr, _ping_crypto_revalidate
        from bp_api.crypto import invalidate_crypto_cache
        with db.get_conn() as conn:
            stats = compute_and_store_crypto_corr(conn, full=False)
            conn.commit()
        invalidate_crypto_cache()
        _ping_crypto_revalidate()
        logger.info("Celery crypto 重算完成: %s", stats)
        return stats
    except Exception:  # noqa: BLE001
        logger.exception("Celery crypto 重算失败")
        raise


@celery_app.task(
    name="bp_api.enqueue_ready",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def run_enqueue_ready() -> dict:
    """定时(beat)巡检: 刷新资产状态 + 排队就绪组合的 T-1 自动更新。

    解耦于 bp_ingest 的 6h 调度, 使组合能在清洗表追赶后尽快被排队。
    """
    settings = load_settings()
    db.init_pool(settings)
    from bp_api.daily_update import enqueue_ready_portfolios, refresh_all_asset_status

    try:
        with db.get_conn() as conn:
            # 防止 beat 每 20 分钟任务在慢巡检(5-7min)时重叠：并发 refresh_asset_status
            # 曾在 bp_asset_data_status 上造成 PostgreSQL deadlock。
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_try_advisory_lock(hashtext('bp.enqueue_ready'))"
                )
                locked = bool(cur.fetchone()[0])
            if not locked:
                logger.info("beat enqueue_ready 已有实例在跑，跳过本轮")
                return {"queued": 0, "skipped": "already_running"}
            try:
                refresh_all_asset_status(conn)
                queued = enqueue_ready_portfolios(conn)
                conn.commit()
            finally:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT pg_advisory_unlock(hashtext('bp.enqueue_ready'))"
                    )
        logger.info("beat 巡检完成, 排队 %d 个组合", len(queued))
        return {"queued": len(queued)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("beat enqueue_ready 失败")
        raise


@celery_app.task(name="bp_api.dispatch_notifications")
def run_dispatch_notifications() -> dict:
    """Retry due notification outbox rows without affecting portfolio tasks."""
    settings = load_settings()
    db.init_pool(settings)
    result = notifications.dispatch_pending(limit=20)
    logger.info("通知发件箱巡检完成: %s", result)
    return result


@celery_app.task(name="bp_api.dispatch_feishu_commands")
def run_dispatch_feishu_commands(command_event_id: int | None = None, limit: int = 20) -> dict:
    """Reply to due /position command events and persist delivery failures."""
    settings = load_settings()
    db.init_pool(settings)
    result = feishu_commands.dispatch_pending(command_event_id=command_event_id, limit=limit)
    logger.info("飞书命令发件箱巡检完成: %s", result)
    return result


@celery_app.task(name="bp_api.daily_data_audit")
def run_daily_data_audit() -> dict:
    """Docker/NAS 每日数据体检（子进程执行释放内存，异常项自动推送飞书告警）。"""
    import json as _json
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "daily_data_audit.py"
    if not script.is_file():
        return {"ok": False, "skipped": True, "reason": "scripts/daily_data_audit.py 不存在"}

    proc = subprocess.run(
        [_sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    report: dict = {}
    if proc.stdout.strip():
        try:
            report = _json.loads(proc.stdout)
        except ValueError:
            report = {"raw_stdout": proc.stdout[-1000:]}
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    errors = int(summary.get("error", 0) or 0)
    warnings = int(summary.get("warn", 0) or 0)

    if errors > 0 or proc.returncode != 0:
        try:
            from datetime import date as _date

            parsed_date = None
            raw_stat_date = report.get("stat_date")
            if isinstance(raw_stat_date, str) and raw_stat_date:
                try:
                    parsed_date = _date.fromisoformat(raw_stat_date)
                except ValueError:
                    parsed_date = None
            settings = load_settings()
            db.init_pool(settings)
            with db.get_conn() as conn:
                notifications.send_data_audit_alert(conn, stat_date=parsed_date)
                conn.commit()
        except Exception:  # noqa: BLE001 - 告警发送失败不覆盖审计结果
            logger.exception("发送每日数据审计飞书告警失败")
    logger.info(
        "每日数据体检完成: rc=%s errors=%d warnings=%d",
        proc.returncode,
        errors,
        warnings,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stat_date": report.get("stat_date"),
        "errors": errors,
        "warnings": warnings,
    }


@celery_app.task(name="bp_api.compute_mvi")
def run_compute_mvi() -> dict:
    """Docker/NAS 市场温度计 MVI 重算（子进程执行，结束后自动回收内存）。"""
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "compute_mvi.py"
    if not script.is_file():
        return {"ok": False, "skipped": True, "reason": "scripts/compute_mvi.py 不存在"}

    proc = subprocess.run(
        [_sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        logger.error("MVI 重算失败(rc=%s): %s", proc.returncode, (proc.stderr or proc.stdout)[-800:])
    else:
        logger.info("MVI 重算完成: %s", (proc.stdout or "").strip().splitlines()[-1] if proc.stdout.strip() else "ok")
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
    }


@celery_app.task(name="bp_api.sync_index_quotes_free")
def run_sync_index_quotes_free() -> dict:
    """Docker/NAS 跟踪指数免费源日线行情采集（子进程执行，结束后自动回收内存）。"""
    import json as _json
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "index_quotes_free.py"
    if not script.is_file():
        return {"ok": False, "skipped": True, "reason": "scripts/index_quotes_free.py 不存在"}

    proc = subprocess.run(
        [_sys.executable, str(script), "--json"],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    payload: dict = {}
    if proc.stdout.strip():
        try:
            payload = _json.loads(proc.stdout)
        except ValueError:
            payload = {"raw_stdout": proc.stdout[-800:]}
    if proc.returncode != 0:
        logger.error(
            "指数免费源行情采集失败(rc=%s): %s",
            proc.returncode,
            (proc.stderr or proc.stdout)[-800:],
        )
    else:
        logger.info(
            "指数免费源行情采集完成: target=%s status=%s covered=%s/%s rows=%s",
            payload.get("target_date"),
            payload.get("status"),
            payload.get("db_covered"),
            payload.get("universe"),
            payload.get("rows_written"),
        )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "status": payload.get("status"),
        "target_date": payload.get("target_date"),
        "universe": payload.get("universe"),
        "db_covered": payload.get("db_covered"),
        "coverage": payload.get("coverage"),
        "rows_written": payload.get("rows_written"),
    }


@celery_app.task(name="bp_api.refresh_legacy_assets")
def run_refresh_legacy_assets() -> dict:
    """Docker/NAS 旧链组合资产 + 汇率收盘后轻量刷新（子进程执行，结束后自动回收内存）。"""
    import json as _json
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "legacy_assets_refresh.py"
    if not script.is_file():
        return {"ok": False, "skipped": True, "reason": "scripts/legacy_assets_refresh.py 不存在"}

    proc = subprocess.run(
        [_sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    symbols: list[str] = []
    skipped = False
    ingest_rc = None
    clean_rc = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = _json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("symbols"), list):
                symbols = [str(s) for s in obj["symbols"]]
            if "skipped" in obj:
                skipped = bool(obj["skipped"])
            if "ingest" in obj:
                ingest_rc = obj["ingest"]
            if "clean" in obj:
                clean_rc = obj["clean"]
    if proc.returncode != 0:
        logger.error(
            "旧链组合资产刷新失败(rc=%s): %s",
            proc.returncode,
            (proc.stderr or proc.stdout)[-800:],
        )
    else:
        logger.info(
            "旧链组合资产刷新完成: symbols=%d skipped=%s ingest=%s clean=%s",
            len(symbols),
            skipped,
            ingest_rc,
            clean_rc,
        )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "symbols_count": len(symbols),
        "skipped": skipped,
        "ingest": ingest_rc,
        "clean": clean_rc,
    }


@celery_app.task(name="bp_api.post_close_watchdog")
def run_post_close_watchdog() -> dict:
    """Docker/NAS 收盘后数据时效性看门狗（子进程执行，容器内无 PM2 时按数据集受锁自愈）。"""
    import json as _json
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "post_close_watchdog.py"
    if not script.is_file():
        return {"ok": False, "skipped": True, "reason": "scripts/post_close_watchdog.py 不存在"}

    proc = subprocess.run(
        [_sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=2400,
        check=False,
    )
    payload: dict = {}
    if proc.stdout.strip():
        try:
            payload = _json.loads(proc.stdout)
        except ValueError:
            payload = {"raw_stdout": proc.stdout[-800:]}
    breaches_before = payload.get("breaches_before") if isinstance(payload.get("breaches_before"), list) else []
    breaches_after = payload.get("breaches_after") if isinstance(payload.get("breaches_after"), list) else []
    actions = payload.get("actions") if isinstance(payload.get("actions"), list) else []
    if proc.returncode != 0:
        logger.error(
            "收盘后数据时效性看门狗异常(rc=%s): %s",
            proc.returncode,
            (proc.stderr or proc.stdout)[-800:],
        )
    else:
        logger.info(
            "收盘后数据时效性看门狗完成: trading_day=%s before=%s after=%s actions=%d",
            payload.get("trading_day"),
            breaches_before,
            breaches_after,
            len(actions),
        )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "trading_day": payload.get("trading_day"),
        "breaches_before": breaches_before,
        "breaches_after": breaches_after,
        "actions_count": len(actions),
    }


@celery_app.task(name="bp_api.sync_macro_curves")
def run_sync_macro_curves() -> dict:
    """Docker/NAS 宏观曲线每日增量同步（子进程执行，结束后自动回收内存）。"""
    import json as _json
    import subprocess
    import sys as _sys

    proc = subprocess.run(
        [_sys.executable, "-m", "scripts.sync_macro_curves", "--apply"],
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    payload: dict = {}
    for line in reversed((proc.stdout or "").splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = _json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            payload = obj
            break
    ok = proc.returncode == 0 and bool(payload.get("ok", True))
    if not ok:
        logger.error(
            "宏观曲线同步异常(rc=%s): %s",
            proc.returncode,
            (proc.stderr or proc.stdout)[-800:],
        )
    else:
        logger.info(
            "宏观曲线同步完成: applied=%s sources=%s",
            payload.get("applied"),
            list((payload.get("sources") or {}).keys()) if isinstance(payload.get("sources"), dict) else [],
        )
    return {
        "ok": ok,
        "returncode": proc.returncode,
        "applied": payload.get("applied"),
        "sources": payload.get("sources"),
        "errors": payload.get("errors"),
    }
