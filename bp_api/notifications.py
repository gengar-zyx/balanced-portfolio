"""Persistent outbound notifications and Feishu app-bot delivery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import psycopg
import requests
from psycopg.types.json import Json

from . import cache, db, feishu_cards

logger = logging.getLogger(__name__)

_RETRY_DELAYS_SECONDS = (60, 300, 900, 3600, 10800)
_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
_AUTH_ERROR_CODES = {99991663, 99991664, 99991668}
_TOKEN_EARLY_EXPIRY_SECONDS = 300
_token_lock = threading.Lock()
_local_tokens: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class FeishuConfig:
    app_id: str
    app_secret: str
    chat_id: str
    site_url: str
    max_attempts: int
    timeout_seconds: float

    @property
    def enabled(self) -> bool:
        return bool(self.app_id and self.app_secret and self.chat_id)


def load_feishu_config() -> FeishuConfig:
    try:
        max_attempts = max(1, int(os.getenv("BP_FEISHU_NOTIFY_MAX_ATTEMPTS", "5") or "5"))
    except ValueError:
        max_attempts = 5
    try:
        timeout_seconds = max(1.0, float(os.getenv("BP_FEISHU_NOTIFY_TIMEOUT_SECONDS", "10") or "10"))
    except ValueError:
        timeout_seconds = 10.0
    return FeishuConfig(
        app_id=os.getenv("BP_FEISHU_APP_ID", "").strip(),
        app_secret=os.getenv("BP_FEISHU_APP_SECRET", "").strip(),
        chat_id=os.getenv("BP_FEISHU_CHAT_ID", "").strip(),
        site_url=os.getenv("BP_SITE_URL", "").strip().rstrip("/"),
        max_attempts=max_attempts,
        timeout_seconds=timeout_seconds,
    )


def _is_daily_update(conn: psycopg.Connection, task_id: str | None) -> bool:
    if not task_id:
        return False
    with conn.cursor() as cur:
        cur.execute("SELECT task_type FROM bp_task WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
    return bool(row and row[0] == "daily_update")


def enqueue_rebalance_event(
    conn: psycopg.Connection,
    *,
    task_id: str | None,
    portfolio_id: int,
    portfolio_name: str,
    method: str,
    method_name: str,
    trade_date: date,
    reason: str,
    rebalance_band: float,
    max_deviation: float | None,
    target_weights: dict[str, float],
    prev_weights: dict[str, float],
    delta: dict[str, float],
    asset_names: dict[str, str],
) -> int | None:
    """Insert one idempotent outbox event for a completed daily update."""
    if not load_feishu_config().enabled or not _is_daily_update(conn, task_id):
        return None
    if reason == "建仓":
        return None

    assets = []
    keys = set(target_weights) | set(prev_weights) | set(delta)
    for key in sorted(keys, key=lambda item: abs(float(delta.get(item, 0.0))), reverse=True):
        assets.append(
            {
                "key": key,
                "name": asset_names.get(key, key),
                "previous": float(prev_weights.get(key, 0.0)),
                "target": float(target_weights.get(key, 0.0)),
                "delta": float(delta.get(key, 0.0)),
            }
        )
    payload = {
        "portfolio_id": portfolio_id,
        "portfolio_name": portfolio_name,
        "method": method,
        "method_name": method_name,
        "trade_date": trade_date.isoformat(),
        "reason": reason,
        "rebalance_band": float(rebalance_band),
        "max_deviation": None if max_deviation is None else float(max_deviation),
        "assets": assets,
    }
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO bp_notification_outbox
                 (channel, event_type, portfolio_id, method, trade_date, payload)
               VALUES ('feishu', 'rebalance', %s, %s, %s, %s)
               ON CONFLICT (channel, event_type, portfolio_id, method, trade_date)
               DO NOTHING
               RETURNING notification_id""",
            (portfolio_id, method, trade_date, Json(payload)),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def enqueue_task_failure_event(
    conn: psycopg.Connection,
    *,
    task_id: str | None,
    portfolio_id: int,
    error: str,
    trade_date: date | None = None,
) -> int | None:
    """Insert an idempotent Feishu failure alert when a daily_update task fails."""
    if not load_feishu_config().enabled or not _is_daily_update(conn, task_id):
        return None
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, method FROM bp_portfolio WHERE portfolio_id = %s",
            (portfolio_id,),
        )
        prow = cur.fetchone()
        portfolio_name = str(prow[0]) if prow and prow[0] else f"组合 #{portfolio_id}"
        method = str(prow[1]) if prow and prow[1] else "unknown"
        event_date = trade_date or date.today()
        payload = {
            "event_type": "task_failed",
            "task_id": str(task_id or ""),
            "task_type": "daily_update",
            "portfolio_id": portfolio_id,
            "portfolio_name": portfolio_name,
            "method": method,
            "trade_date": event_date.isoformat(),
            "error": str(error or "未知错误")[:1000],
        }
        cur.execute(
            """INSERT INTO bp_notification_outbox
                 (channel, event_type, portfolio_id, method, trade_date, payload)
               VALUES ('feishu', 'task_failed', %s, %s, %s, %s)
               ON CONFLICT (channel, event_type, portfolio_id, method, trade_date)
               DO NOTHING
               RETURNING notification_id""",
            (portfolio_id, method, event_date, Json(payload)),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def send_data_audit_alert(
    conn: psycopg.Connection,
    *,
    stat_date: date | None = None,
    config: FeishuConfig | None = None,
) -> dict[str, Any]:
    """Send a Feishu alert card when ``bp_data_audit_daily`` contains error-level rows."""
    cfg = config or load_feishu_config()
    if not cfg.enabled:
        return {"sent": False, "reason": "disabled", "errors": 0}
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.bp_data_audit_daily')")
        if not (cur.fetchone() or (None,))[0]:
            return {"sent": False, "reason": "table_missing", "errors": 0}
        target_date = stat_date
        if target_date is None:
            cur.execute("SELECT max(stat_date) FROM bp_data_audit_daily")
            row = cur.fetchone()
            target_date = row[0] if row else None
        if target_date is None:
            return {"sent": False, "reason": "no_audit_rows", "errors": 0}
        cur.execute(
            """SELECT dataset, metric, value, threshold, detail
               FROM bp_data_audit_daily
               WHERE stat_date = %s AND status = 'error'
               ORDER BY dataset, metric""",
            (target_date,),
        )
        failed_rows = cur.fetchall()
    if not failed_rows:
        return {"sent": False, "reason": "all_ok", "errors": 0, "stat_date": target_date.isoformat()}
    payload = {
        "event_type": "data_audit_alert",
        "stat_date": target_date.isoformat(),
        "errors": [
            {
                "dataset": str(r[0]),
                "metric": str(r[1]),
                "value": float(r[2]) if r[2] is not None else None,
                "threshold": float(r[3]) if r[3] is not None else None,
                "detail": str(r[4] or ""),
            }
            for r in failed_rows
        ],
    }
    send_feishu(payload, cfg)
    return {"sent": True, "errors": len(failed_rows), "stat_date": target_date.isoformat()}


def _escape_lark_md(value: Any) -> str:
    return feishu_cards.escape_lark_md(value)


def _build_task_failed_card(payload: dict) -> dict:
    portfolio_name = _escape_lark_md(payload.get("portfolio_name") or f"组合 #{payload.get('portfolio_id', '-')}")
    err = _escape_lark_md(str(payload.get("error") or "未知错误")[:800])
    content = (
        f"**组合：** {portfolio_name}（ID {payload.get('portfolio_id', '-')}）\n"
        f"**任务类型：** {_escape_lark_md(payload.get('task_type') or 'daily_update')}\n"
        f"**任务 ID：** `{_escape_lark_md(payload.get('task_id') or '-')}`\n"
        f"**日期：** {payload.get('trade_date') or '-'}\n"
        f"**错误信息：** {err}"
    )
    return feishu_cards.build_card(
        title=f"自动更新失败告警 · {payload.get('portfolio_name') or payload.get('portfolio_id', '-')}",
        template="red",
        elements=[{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
    )


def _build_data_audit_alert_card(payload: dict) -> dict:
    stat_date = payload.get("stat_date") or "-"
    errors = payload.get("errors") or []
    lines = [f"**体检日期：** {stat_date}", f"**异常指标数：** {len(errors)}", ""]
    for item in errors[:20]:
        ds = _escape_lark_md(item.get("dataset", "-"))
        metric = _escape_lark_md(item.get("metric", "-"))
        val = item.get("value")
        th = item.get("threshold")
        val_txt = "-" if val is None else f"{float(val):.4g}"
        th_txt = "-" if th is None else f"{float(th):.4g}"
        detail = _escape_lark_md(item.get("detail") or "")
        lines.append(f"• {ds} / {metric}：当前 {val_txt}（阈值 {th_txt}）{f' · {detail}' if detail else ''}")
    if len(errors) > 20:
        lines.append(f"…其余 {len(errors) - 20} 项请前往管理后台「数据健康」查看")
    return feishu_cards.build_card(
        title=f"每日数据体检告警 · {stat_date}",
        template="red",
        elements=[{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
    )


def build_feishu_card(payload: dict, config: FeishuConfig) -> dict:
    event_type = payload.get("event_type")
    if event_type == "task_failed":
        return _build_task_failed_card(payload)
    if event_type == "data_audit_alert":
        return _build_data_audit_alert_card(payload)
    portfolio_name = _escape_lark_md(payload["portfolio_name"])
    method_name = _escape_lark_md(payload["method_name"])
    reason = _escape_lark_md(payload["reason"])
    max_deviation = payload.get("max_deviation")
    deviation_text = "-" if max_deviation is None else f"{float(max_deviation) * 100:.2f}pp"
    summary = (
        f"**组合：** {portfolio_name}\n"
        f"**策略：** {method_name}\n"
        f"**数据日期：** {payload['trade_date']}\n"
        f"**触发原因：** {reason}\n"
        f"**最大偏离：** {deviation_text}　**偏离带：** {float(payload['rebalance_band']) * 100:.2f}pp"
    )
    asset_lines = ["**资产权重变动（调前 → 目标｜增减）**"]
    assets = payload.get("assets", [])
    for index, asset in enumerate(assets):
        line = (
            f"• {_escape_lark_md(asset['name'])}："
            f"{float(asset['previous']) * 100:.2f}% → {float(asset['target']) * 100:.2f}%｜"
            f"{float(asset['delta']) * 100:+.2f}pp"
        )
        candidate = "\n".join([*asset_lines, line])
        if len(candidate.encode("utf-8")) > 20_000:
            asset_lines.append(f"…其余 {len(assets) - index} 项请在组合详情中查看")
            break
        asset_lines.append(line)

    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
    ]
    chart = feishu_cards.build_rebalance_chart(assets)
    if chart is not None:
        elements.append(chart)
    elements.extend(
        (
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(asset_lines)}},
        )
    )
    return feishu_cards.build_card(
        title=f"调仓提醒 · {payload['portfolio_name']}",
        template="orange",
        elements=elements,
    )


class FeishuApiError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code

    @property
    def is_auth_error(self) -> bool:
        return self.status_code == 401 or self.code in _AUTH_ERROR_CODES


def _response_json(response: requests.Response, operation: str) -> dict:
    try:
        result = response.json()
    except ValueError as exc:
        raise FeishuApiError(f"飞书{operation}返回了非 JSON 响应", status_code=response.status_code) from exc
    code = result.get("code")
    if response.status_code >= 400 or code != 0:
        message = result.get("msg", "unknown error")
        raise FeishuApiError(
            f"飞书{operation}失败 code={code}: {message}",
            code=code if isinstance(code, int) else None,
            status_code=response.status_code,
        )
    return result


def _token_cache_key(app_id: str) -> str:
    digest = hashlib.sha256(app_id.encode("utf-8")).hexdigest()[:16]
    return f"feishu:tenant_access_token:{digest}"


def _valid_cached_token(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    token = value.get("token")
    expires_at = value.get("expires_at")
    if isinstance(token, str) and token and isinstance(expires_at, (int, float)):
        if float(expires_at) > time.time():
            return token
    return None


def invalidate_tenant_access_token(config: FeishuConfig) -> None:
    key = _token_cache_key(config.app_id)
    _local_tokens.pop(key, None)
    cache.delete(key)


def get_tenant_access_token(config: FeishuConfig, *, force_refresh: bool = False) -> str:
    if not config.enabled:
        raise RuntimeError("飞书应用机器人配置不完整")
    key = _token_cache_key(config.app_id)
    if force_refresh:
        invalidate_tenant_access_token(config)
    else:
        token = _valid_cached_token(_local_tokens.get(key))
        if token:
            return token
        cached = cache.get_json(key)
        token = _valid_cached_token(cached)
        if token:
            _local_tokens[key] = cached
            return token

    with _token_lock:
        if not force_refresh:
            token = _valid_cached_token(_local_tokens.get(key))
            if token:
                return token
            cached = cache.get_json(key)
            token = _valid_cached_token(cached)
            if token:
                _local_tokens[key] = cached
                return token
        response = requests.post(
            _TOKEN_URL,
            json={"app_id": config.app_id, "app_secret": config.app_secret},
            timeout=config.timeout_seconds,
        )
        result = _response_json(response, "获取 tenant_access_token")
        token = result.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise FeishuApiError("飞书获取 tenant_access_token 响应缺少令牌")
        try:
            expires_in = max(1, int(result.get("expire", 7200)))
        except (TypeError, ValueError):
            expires_in = 7200
        safety_margin = min(_TOKEN_EARLY_EXPIRY_SECONDS, max(1, expires_in // 10))
        ttl = max(1, expires_in - safety_margin)
        cached_value = {"token": token, "expires_at": time.time() + ttl}
        _local_tokens[key] = cached_value
        cache.set_json(key, cached_value, ttl_seconds=ttl)
        return token


def _send_feishu_once(payload: dict, config: FeishuConfig, token: str) -> None:
    response = requests.post(
        _MESSAGE_URL,
        params={"receive_id_type": "chat_id"},
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
        json={
            "receive_id": config.chat_id,
            "msg_type": "interactive",
            "content": json.dumps(
                build_feishu_card(payload, config), ensure_ascii=False, allow_nan=False
            ),
        },
        timeout=config.timeout_seconds,
    )
    _response_json(response, "发送消息")


def send_feishu(payload: dict, config: FeishuConfig | None = None) -> None:
    cfg = config or load_feishu_config()
    if not cfg.enabled:
        raise RuntimeError("飞书应用机器人配置不完整")
    token = get_tenant_access_token(cfg)
    try:
        _send_feishu_once(payload, cfg, token)
    except FeishuApiError as exc:
        if not exc.is_auth_error:
            raise
        token = get_tenant_access_token(cfg, force_refresh=True)
        _send_feishu_once(payload, cfg, token)


def _claim_one(config: FeishuConfig, notification_id: int | None = None) -> dict | None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            # A worker may die after claiming its final allowed attempt. Retire
            # that stale lease instead of leaving it in "sending" forever.
            cur.execute(
                """UPDATE bp_notification_outbox
                   SET status='exhausted', locked_at=NULL,
                       last_error=COALESCE(last_error, '发送进程在最终尝试中断'), updated_at=now()
                   WHERE channel='feishu' AND status='sending'
                     AND attempts >= %s
                     AND locked_at < now() - interval '10 minutes'""",
                (config.max_attempts,),
            )
            cur.execute(
                """WITH candidate AS (
                       SELECT notification_id
                       FROM bp_notification_outbox
                       WHERE channel='feishu'
                         AND attempts < %s
                         AND next_attempt_at <= now()
                         AND (status IN ('pending', 'failed')
                              OR (status='sending' AND locked_at < now() - interval '10 minutes'))
                         AND (%s::bigint IS NULL OR notification_id=%s)
                       ORDER BY created_at, notification_id
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1
                   )
                   UPDATE bp_notification_outbox AS n
                   SET status='sending', attempts=n.attempts+1, locked_at=now(), updated_at=now()
                   FROM candidate
                   WHERE n.notification_id=candidate.notification_id
                   RETURNING n.notification_id, n.payload, n.attempts""",
                (config.max_attempts, notification_id, notification_id),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return None
    return {"notification_id": int(row[0]), "payload": row[1], "attempts": int(row[2])}


def _mark_sent(notification_id: int) -> None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE bp_notification_outbox
                   SET status='sent', sent_at=now(), locked_at=NULL, last_error=NULL, updated_at=now()
                   WHERE notification_id=%s""",
                (notification_id,),
            )
        conn.commit()


def _mark_failed(notification_id: int, attempts: int, max_attempts: int, error: str) -> None:
    exhausted = attempts >= max_attempts
    delay_index = min(max(attempts - 1, 0), len(_RETRY_DELAYS_SECONDS) - 1)
    next_attempt = datetime.now(timezone.utc) + timedelta(seconds=_RETRY_DELAYS_SECONDS[delay_index])
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE bp_notification_outbox
                   SET status=%s, next_attempt_at=%s, locked_at=NULL,
                       last_error=%s, updated_at=now()
                   WHERE notification_id=%s""",
                ("exhausted" if exhausted else "failed", next_attempt, error[:2000], notification_id),
            )
        conn.commit()


def dispatch_pending(notification_id: int | None = None, limit: int = 20) -> dict:
    """Deliver due outbox rows. Failures are persisted and never fail a backtest."""
    config = load_feishu_config()
    if not config.enabled:
        return {"sent": 0, "failed": 0, "disabled": True}
    sent = failed = 0
    for _ in range(max(1, limit)):
        claimed = _claim_one(config, notification_id)
        if not claimed:
            break
        current_id = claimed["notification_id"]
        try:
            send_feishu(claimed["payload"], config)
            _mark_sent(current_id)
            sent += 1
        except Exception as exc:  # noqa: BLE001 - delivery must not affect portfolio results
            failed += 1
            _mark_failed(current_id, claimed["attempts"], config.max_attempts, str(exc))
            logger.warning("飞书通知发送失败 notification_id=%s: %s", current_id, exc)
        if notification_id is not None:
            break
    return {"sent": sent, "failed": failed, "disabled": False}
