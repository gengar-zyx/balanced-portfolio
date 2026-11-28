"""Regression tests for dev roadmap upgrades across Docker/ETL, MCP, Feishu, Security, and Admin Tasks."""

from __future__ import annotations

import datetime as dt
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bp_api import (
    agent_auth,
    agent_tools as t,
    auth,
    db,
    feishu_commands as fc,
    freshness,
    notifications,
    rate_limit,
    repositories as repo,
    repositories_valuation as rv,
    tasking,
)
from bp_api.main import app

ROOT = Path(__file__).resolve().parents[2]


class _FakeCur:
    def __init__(self, handler):
        self._handler = handler
        self._rows: list[tuple[Any, ...]] = []
        self.description: list[Any] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        res = self._handler(sql, params)
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], list) and isinstance(res[1], list):
            self.description = [type("D", (), {"name": n})() for n in res[0]]
            self._rows = list(res[1])
        else:
            self.description = []
            self._rows = list(res)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, handler):
        self._handler = handler
        self.committed = False

    def cursor(self):
        return _FakeCur(self._handler)

    def commit(self):
        self.committed = True


def test_compose_has_etl_and_init_docker_script_valid():
    compose_text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "etl:" in compose_text
    assert '["python", "-m", "bp_etl", "service"]' in compose_text

    script = ROOT / "ddl/init-docker.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    content = script.read_text(encoding="utf-8")
    assert "10#$prefix >= 51" in content
    assert "dev_*.sql" in content


def test_new_mcp_tools_freshness_coverage_valuation_and_baskets(monkeypatch: pytest.MonkeyPatch):
    agent = agent_auth.AgentIdentity(7, str(uuid4()), frozenset({"read"}))
    tok = t.identity.set(agent)

    def fake_sql(sql: str, params: Any):
        q = " ".join(sql.split())
        if "FROM bp_basket WHERE is_demo = TRUE OR owner_user_id" in q:
            return (
                ["basket_id", "owner_user_id", "name", "description", "method", "assets", "params", "latest_result", "is_demo", "display_order", "created_at", "updated_at"],
                [(5, 7, "我的篮子", "desc", "risk_parity", [{"symbol": "000300", "source": "cn_index_em"}], {}, {"metrics": {"sharpe": 1.2}}, False, 0, None, None)],
            )
        if "FROM bp_basket WHERE basket_id = %s" in q:
            bid = params[0]
            owner = 7 if bid == 5 else 99
            return (
                ["basket_id", "owner_user_id", "name", "description", "method", "assets", "params", "latest_result", "is_demo", "display_order", "created_at", "updated_at"],
                [(bid, owner, "篮子", "", "risk_parity", [], {}, {"metrics": {"sharpe": 1.2}, "nav": [{"trade_date": "2026-11-26", "nav": 1.05}]}, False, 0, None, None)],
            )
        return []

    @contextmanager
    def fake_get_conn():
        yield _FakeConn(fake_sql)

    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    monkeypatch.setattr(freshness, "load_payload_cached", lambda _c: {"data": [{"dataset": "a_stock", "status": "ok"}], "meta": {"all_complete": True}})
    monkeypatch.setattr(repo, "preview_coverage", lambda _c, pairs, start, lb, _s: [{"symbol": pairs[0][0], "source": pairs[0][1], "covered": True}])
    monkeypatch.setattr(rv, "get_market_overview", lambda _c, _d: [{"sector": "全市场", "pe_ttm": 13.5}])
    monkeypatch.setattr(rv, "get_broad_proxies", lambda _c, _codes, _w: [{"index_code": "000300", "pe_ttm": 12.1}])
    monkeypatch.setattr(rv, "get_market_valuation_index", lambda _c: {"latest": {"mvi": 45.2}, "history": []})
    monkeypatch.setattr(rv, "get_index_list", lambda _c, **_kw: ([{"index_code": "000300", "name": "沪深300"}], 1))
    monkeypatch.setattr(rv, "get_index_detail", lambda _c, code: {"index_code": code, "name": "沪深300", "pe_ttm": 12.1} if code == "000300" else None)
    monkeypatch.setattr(rv, "get_index_risk_stats", lambda _c, _code: {"ann_vol": 0.18})
    monkeypatch.setattr(rv, "get_index_tracker_funds", lambda _c, _code: [{"fund_code": "510300", "name": "沪深300ETF", "aum": 3e11}])
    monkeypatch.setattr(rv, "get_index_tracker_funds_meta", lambda _c, _code: {"count": 1})

    try:
        fr = t.get_data_freshness()
        assert fr["meta"]["all_complete"] is True

        cov = t.preview_portfolio_coverage(
            assets=[t.CoverageAssetIn(symbol="000300", source="cn_index_em")],
            start_date=dt.date(2024, 1, 1),
        )
        assert cov["assets"][0]["covered"] is True

        ov = t.get_valuation_overview(window="5y")
        assert ov["mvi_latest"] == {"mvi": 45.2}

        lst = t.list_index_valuations(query="300")
        assert lst["total"] == 1 and lst["items"][0]["index_code"] == "000300"

        det = t.get_index_valuation_detail(code="000300", section="tracker_funds")
        assert det["items"][0]["fund_code"] == "510300"

        baskets = t.list_baskets()
        assert baskets["total"] == 1 and baskets["items"][0]["basket_id"] == 5

        b_nav = t.get_basket(basket_id=5, section="nav")
        assert b_nav["nav"]["total"] == 1

        with pytest.raises(t.ToolError) as exc:
            t.get_basket(basket_id=999)
        assert exc.value.code == "NOT_FOUND"
    finally:
        t.identity.reset(tok)


def test_feishu_basket_position_and_valuation_command(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BP_FEISHU_COMMANDS_ENABLED", "true")
    monkeypatch.setenv("BP_FEISHU_APP_ID", "app")
    monkeypatch.setenv("BP_FEISHU_APP_SECRET", "sec")
    monkeypatch.setenv("BP_FEISHU_CHAT_ID", "oc_chat")

    cmd = fc.IncomingCommand(
        event_id="e1",
        message_id="m1",
        chat_id="oc_chat",
        chat_type="group",
        sender_type="user",
        message_type="text",
        text="@_bot /valuation 000300",
        mention_keys=("@_bot",),
    )
    assert fc.accept_incoming_command(cmd) == ("valuation", "000300")
    assert fc.accept_incoming(cmd) is None

    def basket_sql(sql: str, params: Any):
        q = " ".join(sql.split())
        if q.startswith("SELECT to_regclass"):
            return [("public.bp_basket",)]
        if "FROM bp_basket WHERE basket_id" in q:
            return [
                (
                    3,
                    "全球股债篮子",
                    "risk_parity",
                    [{"symbol": "000300", "source": "cn_index_em", "name": "沪深300"}],
                    {"as_of_date": "2026-11-27", "weights": {"000300@cn_index_em": 0.6, "10Y@bond_csi_treasury": 0.4}},
                )
            ]
        return []

    pos = fc.query_position(_FakeConn(basket_sql), "basket:3")
    assert pos["ok"] is True
    assert pos["kind"] == "basket"
    assert len(pos["holdings"]) == 2
    card = fc.build_position_card(pos)
    assert card["header"]["template"] == "blue"

    monkeypatch.setattr(
        rv,
        "get_index_detail",
        lambda _c, code: {
            "index_code": code,
            "name": "沪深300",
            "trade_date": "2026-11-27",
            "pe_ttm": 12.3,
            "pb": 1.35,
            "dividend_yield_ttm": 0.031,
            "roe": 0.11,
            "valuation_level": "低估",
            "pe_stats": {"percentile": 0.25},
            "pb_stats": {"percentile": 0.20},
        },
    )
    monkeypatch.setattr(rv, "get_index_tracker_funds", lambda _c, _code: [{"fund_code": "510300", "name": "沪深300ETF", "aum": 3e11}])
    val = fc.query_valuation(_FakeConn(lambda _s, _p: []), "000300")
    assert val["ok"] is True and val["mode"] == "detail"
    vcard = fc.build_valuation_card(val)
    assert vcard["header"]["template"] == "green"
    assert "沪深300" in vcard["header"]["title"]["content"]


def test_feishu_task_failure_and_data_audit_alert_cards(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BP_FEISHU_APP_ID", "app")
    monkeypatch.setenv("BP_FEISHU_APP_SECRET", "sec")
    monkeypatch.setenv("BP_FEISHU_CHAT_ID", "oc_chat")

    cfg = notifications.load_feishu_config()
    fail_card = notifications.build_feishu_card(
        {
            "event_type": "task_failed",
            "task_id": "t-123",
            "task_type": "daily_update",
            "portfolio_id": 9,
            "portfolio_name": "核心组合",
            "trade_date": "2026-11-28",
            "error": "tail missing data",
        },
        cfg,
    )
    assert fail_card["header"]["template"] == "red"
    assert "自动更新失败告警" in fail_card["header"]["title"]["content"]

    sent_payloads: list[dict] = []
    monkeypatch.setattr(notifications, "send_feishu", lambda payload, _cfg=None: sent_payloads.append(payload))

    def audit_sql(sql: str, _params: Any):
        q = " ".join(sql.split())
        if "to_regclass" in q:
            return [("public.bp_data_audit_daily",)]
        if "SELECT max(stat_date)" in q:
            return [(dt.date(2026, 11, 28),)]
        if "FROM bp_data_audit_daily" in q:
            return [("a_stock", "coverage", 0.85, 0.98, "below threshold")]
        return []

    out = notifications.send_data_audit_alert(_FakeConn(audit_sql))
    assert out["sent"] is True and out["errors"] == 1
    audit_card = notifications.build_feishu_card(sent_payloads[0], cfg)
    assert audit_card["header"]["template"] == "red"
    assert "每日数据体检告警" in audit_card["header"]["title"]["content"]


def test_agent_token_peppered_hash_and_mcp_rate_limit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BP_AGENT_TOKEN_PEPPER", "super-secret-pepper")
    raw = "bp_agent_example_token_1234567890"
    peppered = agent_auth.token_hash(raw)
    legacy = agent_auth.legacy_token_hash(raw)
    assert len(peppered) == 64
    assert peppered != legacy

    seen_params: list[Any] = []

    def auth_sql(_sql: str, params: Any):
        seen_params.append(params)
        return [(42, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", ["read"], "u@example.com")]

    @contextmanager
    def fake_get_conn():
        yield _FakeConn(auth_sql)

    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    ident = agent_auth.authenticate_token(raw)
    assert ident.user_id == 42
    assert seen_params[0][0] == peppered
    assert set(seen_params[0][1]) == {peppered, legacy}

    rate_limit.reset()
    rate_limit.check("mcp:tok-1", rpm=2)
    rate_limit.check("mcp:tok-1", rpm=2)
    with pytest.raises(HTTPException) as exc:
        rate_limit.check("mcp:tok-1", rpm=2)
    assert exc.value.status_code == 429
    rate_limit.reset()


def test_admin_tasks_retry_feishu_endpoints(monkeypatch: pytest.MonkeyPatch):
    states = {"notif": "failed", "cmd": "exhausted"}

    def retry_sql(sql: str, _params: Any):
        q = " ".join(sql.split())
        if "SELECT status FROM bp_notification_outbox" in q:
            return [(states["notif"],)] if states["notif"] else []
        if "SELECT status FROM bp_feishu_command_event" in q:
            return [(states["cmd"],)] if states["cmd"] else []
        return []

    @contextmanager
    def fake_get_conn():
        yield _FakeConn(retry_sql)

    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    monkeypatch.setattr(tasking, "enqueue_task", lambda _name, _kw: "celery-retry-1")

    app.dependency_overrides[auth.require_super_admin] = lambda: auth.UserContext(
        user_id=1, email="admin@example.com", role="admin", is_admin=True
    )
    try:
        client = TestClient(app)
        r1 = client.post("/api/admin/tasks/notifications/10/retry")
        assert r1.status_code == 200 and r1.json()["dispatched"] == "celery"

        r2 = client.post("/api/admin/tasks/feishu-commands/20/retry")
        assert r2.status_code == 200 and r2.json()["dispatched"] == "celery"

        states["notif"] = "sent"
        assert client.post("/api/admin/tasks/notifications/10/retry").status_code == 409

        states["cmd"] = ""
        assert client.post("/api/admin/tasks/feishu-commands/999/retry").status_code == 404
    finally:
        app.dependency_overrides.pop(auth.require_super_admin, None)
