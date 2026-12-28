"""Celery 应用配置。"""

from __future__ import annotations

import logging
import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_init

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
logger = logging.getLogger(__name__)

celery_app = Celery(
    "balanced_portfolio",
    broker=os.getenv("CELERY_BROKER_URL", REDIS_URL),
    backend=os.getenv("CELERY_RESULT_BACKEND", REDIS_URL),
    include=["bp_api.workers.jobs"],
)


@worker_process_init.connect
def _harden_http_on_worker_start(**_kwargs) -> None:
    """每个 ForkPoolWorker 启动时硬化 HTTP + 预热 EM 代码映射。

    ingest_all 走 Celery 时若不装 curl_cffi 指纹, push2his 会被掐断,
    secid 前缀探测全空 →「无法解析 secid」, 且空表不触发 sina 降级。
    """
    try:
        from bp_ingest.http_session import install_hardened_session
        from bp_ingest.sources import prewarm_em_code_maps

        install_hardened_session()
        prewarm_em_code_maps()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Celery worker HTTP 硬化失败(忽略): %s", exc)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_BEAT_SCHEDULE: dict[str, dict] = {
    "enqueue-ready-every-20m": {
        "task": "bp_api.enqueue_ready",
        "schedule": 1200.0,
    },
    "dispatch-notifications-every-minute": {
        "task": "bp_api.dispatch_notifications",
        "schedule": 60.0,
    },
    "dispatch-feishu-commands-every-minute": {
        "task": "bp_api.dispatch_feishu_commands",
        "schedule": 60.0,
    },
    # 每日刷新 A股交易日历(官方段升级 + 未来外推); 交易所公布次年安排后自动 estimated→official。
    "refresh-calendar-weekly": {
        "task": "bp_api.refresh_calendar",
        "schedule": 604800.0,
    },
    # 每日 05:30 北京(NYSE 收盘后 yfinance 已更新)兜底重算 crypto 相关性;
    # ingest 钩子为主触发, 此为调度器缺失时的兜底。
    "crypto-sync-daily": {
        "task": "bp_api.refresh_crypto",
        "schedule": crontab(minute=30, hour=5),  # 05:30 Asia/Shanghai (app timezone)
    },
}

if _env_flag("BP_ENABLE_DAILY_AUDIT_SCHEDULE", False):
    _BEAT_SCHEDULE["daily-data-audit"] = {
        "task": "bp_api.daily_data_audit",
        "schedule": crontab(minute=30, hour=9, day_of_week="1-5"),  # 工作日 09:30 Asia/Shanghai
    }

# 跟踪指数免费源行情采集：默认随每日体检开关启用，也可通过 BP_ENABLE_INDEX_QUOTES_SCHEDULE 单独覆盖。
if _env_flag(
    "BP_ENABLE_INDEX_QUOTES_SCHEDULE",
    _env_flag("BP_ENABLE_DAILY_AUDIT_SCHEDULE", False),
):
    _BEAT_SCHEDULE["index-quotes-free-evening"] = {
        "task": "bp_api.sync_index_quotes_free",
        "schedule": crontab(minute=30, hour="16,20", day_of_week="1-5"),  # 工作日 16:30 / 20:30 采集+补缺
    }
    _BEAT_SCHEDULE["index-quotes-free-morning-backfill"] = {
        "task": "bp_api.sync_index_quotes_free",
        "schedule": crontab(minute=0, hour=9, day_of_week="1-5"),  # 工作日 09:00 兜底（09:30 体检前）
    }

if _env_flag("BP_ENABLE_MVI_SCHEDULE", False):
    _BEAT_SCHEDULE["compute-mvi-daily"] = {
        "task": "bp_api.compute_mvi",
        "schedule": crontab(minute=10, hour=22, day_of_week="1-5"),  # 工作日 22:10 Asia/Shanghai
    }

# 旧链组合资产 + 汇率收盘后轻量刷新：默认随每日体检开关启用，也可由 BP_ENABLE_LEGACY_ASSETS_SCHEDULE 覆盖。
if _env_flag(
    "BP_ENABLE_LEGACY_ASSETS_SCHEDULE",
    _env_flag("BP_ENABLE_DAILY_AUDIT_SCHEDULE", False),
):
    _BEAT_SCHEDULE["legacy-assets-refresh"] = {
        "task": "bp_api.refresh_legacy_assets",
        "schedule": crontab(minute=30, hour="16,21", day_of_week="1-5"),  # 工作日 16:30 / 21:30 Asia/Shanghai
    }

# 收盘后数据时效性看门狗：容器内替代宿主机 /etc/cron.d/bp-watchdog，每 30 分钟巡检并按需自愈。
if _env_flag("BP_ENABLE_WATCHDOG_SCHEDULE", False):
    _BEAT_SCHEDULE["post-close-watchdog"] = {
        "task": "bp_api.post_close_watchdog",
        "schedule": crontab(minute="15,45", hour="16-22", day_of_week="1-5"),
    }

# 宏观曲线每日增量同步：容器内替代宿主机 /etc/cron.d/bp-macro-curves。
if _env_flag(
    "BP_ENABLE_MACRO_CURVES_SCHEDULE",
    _env_flag("BP_ENABLE_DAILY_AUDIT_SCHEDULE", False),
):
    _BEAT_SCHEDULE["macro-curves-daily"] = {
        "task": "bp_api.sync_macro_curves",
        "schedule": crontab(minute=15, hour=22),
    }


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


celery_app.conf.update(
    enable_utc=True,
    timezone="Asia/Shanghai",
    task_track_started=True,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    # Redis broker 默认 visibility_timeout 仅 3600s；全量拉取首次建库可能超过 1h，
    # 若不调大，task_acks_late=True 会导致 Redis 误判 worker 宕机并重复投递同一任务。
    broker_transport_options={
        "visibility_timeout": max(3600, _env_int("BP_CELERY_VISIBILITY_TIMEOUT", 21600)),
    },
    broker_connection_retry_on_startup=True,
    result_expires=86400,
    # 每 20 分钟巡检: 刷新资产状态 + 排队就绪组合的 T-1 自动更新。
    # 解耦于 bp_ingest 的 6h 调度, 清洗表追赶后能尽快排队。
    beat_schedule=_BEAT_SCHEDULE,
)
