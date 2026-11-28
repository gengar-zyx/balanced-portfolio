"""Feishu ``/position`` command ingestion, durable processing and replies."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import quote

import psycopg
import requests
from psycopg.types.json import Jsonb

from . import db, feishu_cards, notifications, repositories as repo, tasking

logger = logging.getLogger(__name__)

_COMMAND_RE = re.compile(r"^/position(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)
_VALUATION_RE = re.compile(r"^/valuation(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)
_BASKET_METHOD_LABELS = {
    "risk_parity": "一篮子 · 风险平价",
    "equal_weight": "一篮子 · 等权",
    "risk_budget": "一篮子 · 自定义风险预算",
    "max_sharpe": "一篮子 · 最大夏普",
}
_RETRY_DELAYS_SECONDS = (60, 300, 900, 3600, 10800)
_REPLY_URL = "https://open.feishu.cn/open-apis/im/v1/messages/{message_id}/reply"


@dataclass(frozen=True)
class FeishuCommandConfig:
    enabled_flag: bool
    max_attempts: int

    @property
    def enabled(self) -> bool:
        return self.enabled_flag and notifications.load_feishu_config().enabled


@dataclass(frozen=True)
class IncomingCommand:
    event_id: str
    message_id: str
    chat_id: str
    chat_type: str
    sender_type: str
    message_type: str
    text: str
    mention_keys: tuple[str, ...] = ()


def load_command_config() -> FeishuCommandConfig:
    enabled = os.getenv("BP_FEISHU_COMMANDS_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }
    try:
        max_attempts = max(1, int(os.getenv("BP_FEISHU_COMMAND_MAX_ATTEMPTS", "5") or "5"))
    except ValueError:
        max_attempts = 5
    return FeishuCommandConfig(enabled_flag=enabled, max_attempts=max_attempts)


def normalize_command_text(text: str, mention_keys: Iterable[str] = ()) -> str:
    """Remove Feishu mention placeholders and normalize surrounding whitespace."""
    normalized = text
    for key in mention_keys:
        if key:
            normalized = normalized.replace(key, " ")
    return " ".join(normalized.split())


def parse_position_command(text: str) -> str | None:
    match = _COMMAND_RE.fullmatch(text.strip())
    if not match:
        return None
    argument = (match.group(1) or "").strip()
    return argument


def parse_command(text: str) -> tuple[str, str] | None:
    """Parse supported Feishu slash commands: ``/position`` and ``/valuation``."""
    stripped = text.strip()
    pos = _COMMAND_RE.fullmatch(stripped)
    if pos:
        return "position", (pos.group(1) or "").strip()
    val = _VALUATION_RE.fullmatch(stripped)
    if val:
        return "valuation", (val.group(1) or "").strip()
    return None


def accept_incoming_command(
    command: IncomingCommand, config: FeishuCommandConfig | None = None
) -> tuple[str, str] | None:
    """Return ``(command_name, argument)`` when the event is an allowed slash command."""
    cfg = config or load_command_config()
    if not cfg.enabled or command.message_type != "text":
        return None
    if command.sender_type.lower() != "user":
        return None
    feishu = notifications.load_feishu_config()
    chat_type = command.chat_type.lower()
    if chat_type == "group":
        if command.chat_id != feishu.chat_id or not command.mention_keys:
            return None
    elif chat_type != "p2p":
        return None
    normalized = normalize_command_text(command.text, command.mention_keys)
    return parse_command(normalized)


def accept_incoming(command: IncomingCommand, config: FeishuCommandConfig | None = None) -> str | None:
    """Return the parsed argument when the event is an allowed /position command."""
    parsed = accept_incoming_command(command, config)
    if parsed is None or parsed[0] != "position":
        return None
    return parsed[1]


def persist_command_event(
    conn: psycopg.Connection,
    command: IncomingCommand,
    argument: str,
    *,
    command_name: str = "position",
) -> int | None:
    """Persist an accepted event once; raw event bodies and credentials are never stored."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO bp_feishu_command_event
                 (event_id, message_id, chat_id, chat_type, command, argument)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT DO NOTHING
               RETURNING command_event_id""",
            (command.event_id, command.message_id, command.chat_id, command.chat_type, command_name, argument or None),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def ingest_command(command: IncomingCommand) -> int | None:
    """Validate, persist, commit, then ask Celery to process an inbound event."""
    parsed = accept_incoming_command(command)
    if parsed is None:
        return None
    command_name, argument = parsed
    with db.get_conn() as conn:
        command_event_id = persist_command_event(conn, command, argument, command_name=command_name)
        conn.commit()
    if command_event_id is not None:
        tasking.enqueue_task(
            "bp_api.dispatch_feishu_commands",
            {"command_event_id": command_event_id, "limit": 1},
        )
    return command_event_id


def _error_payload(title: str, message: str) -> dict:
    return {"ok": False, "title": title, "message": message}


def _has_table(conn: psycopg.Connection, table_name: str) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
            row = cur.fetchone()
        return bool(row and row[0] is not None)
    except Exception:  # noqa: BLE001
        return False


def _query_basket_position(conn: psycopg.Connection, query_value: str) -> dict | None:
    """Look up a one-basket portfolio (``bp_basket``) by ID or name."""
    if not _has_table(conn, "bp_basket"):
        return None
    with conn.cursor() as cur:
        if query_value.isdecimal():
            cur.execute(
                """SELECT basket_id, name, method, assets, latest_result
                   FROM bp_basket WHERE basket_id = %s""",
                (int(query_value),),
            )
            rows = cur.fetchall()
        else:
            cur.execute(
                """SELECT basket_id, name, method, assets, latest_result
                   FROM bp_basket WHERE lower(name) = lower(%s)
                   ORDER BY basket_id""",
                (query_value,),
            )
            rows = cur.fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        candidates = "、".join(f"{r[1]}（basket:{r[0]}）" for r in rows)
        return _error_payload("篮子名称重复", f"请改用篮子 ID：{candidates}")

    basket_id, name, method, assets, latest_result = rows[0]
    latest = latest_result if isinstance(latest_result, dict) else {}
    asset_names: dict[str, str] = {}
    for a in assets if isinstance(assets, list) else []:
        if isinstance(a, dict) and a.get("symbol"):
            sym = str(a["symbol"])
            src = str(a.get("source") or "")
            label = str(a.get("name") or a.get("display_name") or sym)
            asset_names[sym] = label
            if src:
                asset_names[f"{sym}@{src}"] = label

    holdings: list[dict[str, Any]] = []
    if isinstance(latest.get("holdings"), list) and latest["holdings"]:
        for h in latest["holdings"]:
            if not isinstance(h, dict):
                continue
            key = str(h.get("key") or h.get("symbol") or "")
            weight = float(h.get("weight") or 0.0)
            holdings.append({"key": key, "name": str(h.get("name") or asset_names.get(key, key)), "weight": weight})
    elif isinstance(latest.get("weights"), dict) and latest["weights"]:
        for key, weight in latest["weights"].items():
            holdings.append({"key": str(key), "name": asset_names.get(str(key), str(key)), "weight": float(weight)})
    elif isinstance(latest.get("rebalances"), list) and latest["rebalances"]:
        last_rb = latest["rebalances"][-1]
        tw = last_rb.get("target_weights") if isinstance(last_rb, dict) else None
        if isinstance(tw, dict):
            for key, weight in tw.items():
                holdings.append({"key": str(key), "name": asset_names.get(str(key), str(key)), "weight": float(weight)})

    if not holdings:
        return _error_payload("暂无当前持仓", f"一篮子组合“{name}”尚无已保存的回测持仓结果。")

    holdings.sort(key=lambda item: -item["weight"])
    as_of = latest.get("as_of_date") or latest.get("end_date")
    holding_date = latest.get("holding_date") or as_of or "-"
    return {
        "ok": True,
        "portfolio_id": int(basket_id),
        "portfolio_name": f"{name}（一篮子）",
        "method": method,
        "method_name": _BASKET_METHOD_LABELS.get(str(method), f"一篮子 · {method}"),
        "data_as_of_date": str(as_of) if as_of else None,
        "holding_date": str(holding_date),
        "holdings": holdings,
        "total_weight": sum(item["weight"] for item in holdings),
        "kind": "basket",
    }


def query_position(conn: psycopg.Connection, argument: str | None) -> dict:
    """Read the current strategy's most recent rebalance target weights (supports portfolios & baskets)."""
    value = (argument or "").strip()
    if value.lower().startswith("basket:"):
        target = value.split(":", 1)[1].strip()
        if not target:
            return _error_payload("缺少篮子标识", "用法：/position basket:<篮子ID或名称>")
        basket_res = _query_basket_position(conn, target)
        if basket_res is not None:
            return basket_res
        return _error_payload("篮子不存在", f"未找到一篮子组合“{target}”。")

    if not value:
        portfolio_id = repo.get_demo_id(conn)
        if portfolio_id is None:
            return _error_payload("没有默认组合", "系统尚未配置公开 Demo 组合。")
    elif value.isdecimal():
        portfolio_id = int(value)
    else:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT portfolio_id, name FROM bp_portfolio
                   WHERE lower(name)=lower(%s)
                   ORDER BY portfolio_id""",
                (value,),
            )
            matches = cur.fetchall()
        if not matches:
            basket_res = _query_basket_position(conn, value)
            if basket_res is not None:
                return basket_res
            return _error_payload("组合不存在", f"未找到名称为“{value}”的组合。可改用 /position <组合ID>。")
        if len(matches) > 1:
            candidates = "、".join(f"{row[1]}（ID {row[0]}）" for row in matches)
            return _error_payload("组合名称重复", f"请改用组合 ID：{candidates}")
        portfolio_id = int(matches[0][0])

    with conn.cursor() as cur:
        cur.execute(
            """SELECT name, method, status, error, data_as_of_date
               FROM bp_portfolio WHERE portfolio_id=%s""",
            (portfolio_id,),
        )
        portfolio = cur.fetchone()
        if not portfolio:
            return _error_payload("组合不存在", f"未找到组合 ID {portfolio_id}。")
        name, method, status, error, data_as_of_date = portfolio
        if status != "done":
            if status == "error":
                detail = f"组合回测失败：{str(error)[:1000] if error else '未提供错误详情'}"
            elif status == "running":
                detail = "组合正在计算，请稍后重试。"
            else:
                detail = "组合尚未完成首次回测。"
            return _error_payload("暂无当前持仓", detail)

        cur.execute(
            """SELECT trade_date, target_weights
               FROM bp_backtest_rebalance
               WHERE portfolio_id=%s AND method=%s
               ORDER BY trade_date DESC LIMIT 1""",
            (portfolio_id, method),
        )
        rebalance = cur.fetchone()
        if not rebalance:
            return _error_payload("暂无当前持仓", "当前策略还没有调仓或建仓记录。")

        cur.execute(
            """SELECT symbol, source, max(display_name)
               FROM bp_portfolio_asset
               WHERE portfolio_id=%s
               GROUP BY symbol, source""",
            (portfolio_id,),
        )
        names = {f"{row[0]}@{row[1]}": (row[2] or row[0]) for row in cur.fetchall()}

    trade_date, weights = rebalance
    holdings = [
        {"key": key, "name": names.get(key, key), "weight": float(weight)}
        for key, weight in sorted((weights or {}).items(), key=lambda item: -float(item[1]))
    ]
    return {
        "ok": True,
        "portfolio_id": portfolio_id,
        "portfolio_name": name,
        "method": method,
        "method_name": repo.METHOD_LABELS_CN.get(method, method),
        "data_as_of_date": data_as_of_date.isoformat() if data_as_of_date else None,
        "holding_date": trade_date.isoformat() if hasattr(trade_date, "isoformat") else str(trade_date),
        "holdings": holdings,
        "total_weight": sum(item["weight"] for item in holdings),
    }


def _escape_lark_md(value: Any) -> str:
    return feishu_cards.escape_lark_md(value)


def build_position_card(payload: dict) -> dict:
    if not payload.get("ok"):
        return feishu_cards.build_card(
            title=str(payload.get("title", "查询失败")),
            template="red",
            elements=[
                {"tag": "div", "text": {"tag": "lark_md", "content": _escape_lark_md(payload.get("message", "未知错误"))}},
                {
                    "tag": "div",
                    "text": {
                        "tag": "plain_text",
                        "content": "用法：/position [组合ID或完整名称]",
                        "text_size": "notation",
                        "text_color": "grey",
                    },
                },
            ],
        )

    summary = (
        f"**组合：** {_escape_lark_md(payload['portfolio_name'])}（ID {payload['portfolio_id']}）\n"
        f"**当前策略：** {_escape_lark_md(payload['method_name'])}\n"
        f"**结果数据日期：** {payload.get('data_as_of_date') or '-'}\n"
        f"**持仓生效日期：** {payload['holding_date']}"
    )
    holding_elements: list[dict] = []
    lines = ["**当前目标持仓**"]
    for item in payload.get("holdings", []):
        lines.append(f"• {_escape_lark_md(item['name'])}：{float(item['weight']) * 100:.2f}%")
        if len(lines) >= 41:
            holding_elements.append(
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
            )
            lines = []
    lines.append(f"**合计：{float(payload.get('total_weight', 0)) * 100:.2f}%**")
    holding_elements.append(
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
    )
    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
    ]
    chart = feishu_cards.build_position_chart(payload.get("holdings", []))
    if chart is not None:
        elements.append(chart)
    elements.extend(({"tag": "hr"}, *holding_elements))
    return feishu_cards.build_card(
        title=f"当前持仓 · {payload['portfolio_name']}",
        template="blue",
        elements=elements,
    )


def _reply_once(message_id: str, card: dict, config: notifications.FeishuConfig, token: str) -> None:
    response = requests.post(
        _REPLY_URL.format(message_id=quote(message_id, safe="")),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
        json={
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False, allow_nan=False),
            # Feishu deduplicates retries carrying the same UUID. This closes the
            # crash window between a successful HTTP reply and our DB status update.
            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"bp-position:{message_id}")),
        },
        timeout=config.timeout_seconds,
    )
    notifications._response_json(response, "回复消息")  # noqa: SLF001


def reply_feishu(message_id: str, card: dict, config: notifications.FeishuConfig | None = None) -> None:
    cfg = config or notifications.load_feishu_config()
    if not cfg.enabled:
        raise RuntimeError("飞书应用机器人配置不完整")
    token = notifications.get_tenant_access_token(cfg)
    try:
        _reply_once(message_id, card, cfg, token)
    except notifications.FeishuApiError as exc:
        if not exc.is_auth_error:
            raise
        token = notifications.get_tenant_access_token(cfg, force_refresh=True)
        _reply_once(message_id, card, cfg, token)


def query_valuation(conn: psycopg.Connection, argument: str | None) -> dict:
    """Query market broad valuation overview or a specific index valuation card."""
    from . import repositories_valuation as rv
    from .valuation import _BROAD_PROXY_CODES

    value = (argument or "").strip()
    if not value:
        proxies = rv.get_broad_proxies(conn, _BROAD_PROXY_CODES, "5y")
        try:
            mvi = rv.get_market_valuation_index(conn)
            mvi_latest = mvi.get("latest") if isinstance(mvi, dict) else None
        except Exception:  # noqa: BLE001
            mvi_latest = None
        if not proxies and not mvi_latest:
            return _error_payload("暂无估值数据", "指数估值表尚未初始化或暂无最新快照。")
        return {"ok": True, "mode": "overview", "proxies": proxies, "mvi_latest": mvi_latest}

    detail = rv.get_index_detail(conn, value)
    if detail is None:
        rows, _total = rv.get_index_list(
            conn, query=value, window="5y", only_with_valuation=False, limit=5, offset=0
        )
        if not rows:
            return _error_payload("未找到指数", f"未匹配到代码或名称为“{value}”的指数。")
        if len(rows) > 1 and not any(str(r.get("name", "")).lower() == value.lower() for r in rows):
            cands = "、".join(f"{r.get('name')}（{r.get('index_code')}）" for r in rows[:5])
            return _error_payload("匹配到多个指数", f"请指定具体代码：{cands}")
        chosen = next(
            (r for r in rows if str(r.get("name", "")).lower() == value.lower()),
            rows[0],
        )
        detail = rv.get_index_detail(conn, str(chosen["index_code"])) or chosen

    code = str(detail.get("index_code") or value)
    trackers = rv.get_index_tracker_funds(conn, code)[:3]
    return {"ok": True, "mode": "detail", "detail": detail, "trackers": trackers}


def _fmt_num(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "-"
    try:
        return f"{float(val):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "-"


def _fmt_pct(val: Any, digits: int = 1) -> str:
    if val is None:
        return "-"
    try:
        num = float(val)
        return f"{num * 100:.{digits}f}%" if abs(num) <= 1.5 else f"{num:.{digits}f}%"
    except (TypeError, ValueError):
        return "-"


def build_valuation_card(payload: dict) -> dict:
    if not payload.get("ok"):
        return feishu_cards.build_card(
            title=str(payload.get("title", "估值查询失败")),
            template="red",
            elements=[
                {"tag": "div", "text": {"tag": "lark_md", "content": _escape_lark_md(payload.get("message", "未知错误"))}},
                {
                    "tag": "div",
                    "text": {
                        "tag": "plain_text",
                        "content": "用法：/valuation [指数代码或名称]，留空查看核心宽基总览",
                        "text_size": "notation",
                        "text_color": "grey",
                    },
                },
            ],
        )

    if payload.get("mode") == "overview":
        lines: list[str] = []
        mvi = payload.get("mvi_latest")
        if isinstance(mvi, dict) and mvi.get("mvi") is not None:
            lines.append(
                f"**全市场温度计 (MVI)：** {_fmt_num(mvi.get('mvi'), '', 1)}（{mvi.get('regime') or mvi.get('level') or '-'} · {mvi.get('as_of') or '-'}）"
            )
            lines.append("")
        lines.append("**核心宽基近 5 年估值概览**")
        for item in payload.get("proxies", []):
            name = _escape_lark_md(item.get("name") or item.get("index_code") or "-")
            code = item.get("index_code") or ""
            pe = _fmt_num(item.get("pe_ttm"))
            pe_pct = _fmt_pct(item.get("pe_pct_5y") or item.get("pe_percentile"))
            pb = _fmt_num(item.get("pb"))
            level = _escape_lark_md(item.get("valuation_level") or item.get("level") or "-")
            lines.append(f"• {name}（{code}）：PE {pe}（{pe_pct}）｜PB {pb}｜{level}")
        return feishu_cards.build_card(
            title="市场估值总览",
            template="blue",
            elements=[{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
        )

    detail = payload.get("detail") or {}
    name = detail.get("name") or detail.get("index_code") or "指数估值"
    code = detail.get("index_code") or "-"
    pe_stats = detail.get("pe_stats") if isinstance(detail.get("pe_stats"), dict) else {}
    pb_stats = detail.get("pb_stats") if isinstance(detail.get("pb_stats"), dict) else {}
    level = detail.get("valuation_level") or pe_stats.get("level") or "-"
    template = "green" if level == "低估" else "red" if level == "高估" else "blue"
    summary = (
        f"**指数：** {_escape_lark_md(name)}（{_escape_lark_md(code)}）\n"
        f"**数据日期：** {detail.get('trade_date') or detail.get('as_of') or '-'}\n"
        f"**估值状态：** {_escape_lark_md(level)}\n"
        f"**PE-TTM：** {_fmt_num(detail.get('pe_ttm'))}（5Y分位 {_fmt_pct(pe_stats.get('percentile'))}）\n"
        f"**PB：** {_fmt_num(detail.get('pb'))}（5Y分位 {_fmt_pct(pb_stats.get('percentile'))}）\n"
        f"**股息率 / ROE：** {_fmt_pct(detail.get('dividend_yield_ttm'))} / {_fmt_pct(detail.get('roe'))}"
    )
    elements: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content": summary}}]
    trackers = payload.get("trackers") or []
    if trackers:
        tlines = ["**主要跟踪基金（按规模）**"]
        for tr in trackers:
            tname = _escape_lark_md(tr.get("name") or tr.get("fund_code") or "-")
            tcode = tr.get("fund_code") or "-"
            aum = tr.get("aum")
            aum_str = f" · 规模 {float(aum) / 1e8:.1f}亿" if aum is not None else ""
            tlines.append(f"• {tname}（{tcode}）{aum_str}")
        elements.extend(({"tag": "hr"}, {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(tlines)}}))
    return feishu_cards.build_card(
        title=f"指数估值 · {name}",
        template=template,
        elements=elements,
    )


def _claim_one(max_attempts: int, command_event_id: int | None = None) -> dict | None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE bp_feishu_command_event
                   SET status='exhausted', locked_at=NULL,
                       last_error=COALESCE(last_error, '回复进程在最终尝试中断'), updated_at=now()
                   WHERE status='sending' AND attempts >= %s
                     AND locked_at < now() - interval '10 minutes'""",
                (max_attempts,),
            )
            cur.execute(
                """WITH candidate AS (
                       SELECT command_event_id FROM bp_feishu_command_event
                       WHERE attempts < %s AND next_attempt_at <= now()
                         AND (status IN ('pending','failed')
                              OR (status='sending' AND locked_at < now() - interval '10 minutes'))
                         AND (%s::bigint IS NULL OR command_event_id=%s)
                       ORDER BY created_at, command_event_id
                       FOR UPDATE SKIP LOCKED LIMIT 1
                   )
                   UPDATE bp_feishu_command_event AS e
                   SET status='sending', attempts=e.attempts+1, locked_at=now(), updated_at=now()
                   FROM candidate WHERE e.command_event_id=candidate.command_event_id
                   RETURNING e.command_event_id, e.message_id, e.argument, e.attempts, e.command""",
                (max_attempts, command_event_id, command_event_id),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return None
    cmd = str(row[4]).strip().lower() if len(row) > 4 and row[4] else "position"
    return {
        "command_event_id": int(row[0]),
        "message_id": row[1],
        "argument": row[2] or "",
        "attempts": int(row[3]),
        "command": cmd,
    }


def _mark_sent(command_event_id: int, payload: dict) -> None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE bp_feishu_command_event
                   SET status='sent', response_payload=%s, replied_at=now(), locked_at=NULL,
                       last_error=NULL, updated_at=now()
                   WHERE command_event_id=%s""",
                (Jsonb(payload), command_event_id),
            )
        conn.commit()


def _mark_failed(command_event_id: int, attempts: int, max_attempts: int, error: str, payload: dict | None) -> None:
    exhausted = attempts >= max_attempts
    delay_index = min(max(attempts - 1, 0), len(_RETRY_DELAYS_SECONDS) - 1)
    next_attempt = datetime.now(timezone.utc) + timedelta(seconds=_RETRY_DELAYS_SECONDS[delay_index])
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE bp_feishu_command_event
                   SET status=%s, response_payload=COALESCE(%s, response_payload),
                       next_attempt_at=%s, locked_at=NULL, last_error=%s, updated_at=now()
                   WHERE command_event_id=%s""",
                ("exhausted" if exhausted else "failed", Jsonb(payload) if payload is not None else None,
                 next_attempt, error[:2000], command_event_id),
            )
        conn.commit()


def dispatch_pending(command_event_id: int | None = None, limit: int = 20) -> dict:
    config = load_command_config()
    if not config.enabled:
        return {"sent": 0, "failed": 0, "disabled": True}
    feishu = notifications.load_feishu_config()
    sent = failed = 0
    for _ in range(max(1, limit)):
        claimed = _claim_one(config.max_attempts, command_event_id)
        if not claimed:
            break
        payload = None
        snapshot = None
        current_id = claimed["command_event_id"]
        try:
            cmd = claimed.get("command") or "position"
            with db.get_conn() as conn:
                if cmd == "valuation":
                    payload = query_valuation(conn, claimed["argument"])
                else:
                    payload = query_position(conn, claimed["argument"])
            card = build_valuation_card(payload) if cmd == "valuation" else build_position_card(payload)
            snapshot = {"command": cmd, "result": payload, "card": card}
            reply_feishu(claimed["message_id"], card, feishu)
            _mark_sent(current_id, snapshot)
            sent += 1
        except Exception as exc:  # noqa: BLE001 - durable retry boundary
            failed += 1
            _mark_failed(current_id, claimed["attempts"], config.max_attempts, str(exc), snapshot)
            logger.warning("飞书命令回复失败 command_event_id=%s: %s", current_id, exc)
        if command_event_id is not None:
            break
    return {"sent": sent, "failed": failed, "disabled": False}
