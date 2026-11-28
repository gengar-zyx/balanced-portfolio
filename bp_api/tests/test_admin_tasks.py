"""管理端后台任务进度接口单元测试。"""

from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bp_api import admin_tasks, auth, data_health, db
from bp_api.main import app


class _FakeCursor:
    def __init__(self, handler):
        self._handler = handler
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self._rows = list(self._handler(sql, params))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, handler):
        self._handler = handler

    def cursor(self):
        return _FakeCursor(self._handler)


def test_progress_pct_and_duration_helpers():
    assert admin_tasks._progress_pct("queued", 0, 6) == 0
    assert admin_tasks._progress_pct("running", 201, 402) == 50
    assert admin_tasks._progress_pct("running", 999, 100) == 100
    assert admin_tasks._progress_pct("running", 3, 0) == 0
    assert admin_tasks._progress_pct("success", 0, 6) == 100

    t0 = dt.datetime(2026, 11, 28, 2, 0, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 11, 28, 2, 0, 12, 345000, tzinfo=dt.timezone.utc)
    assert admin_tasks._duration_ms(t0, t1) == 12345
    assert admin_tasks._duration_ms(t0, None) is None


def test_admin_tasks_requires_super_admin():
    client = TestClient(app)
    res = client.get("/api/admin/tasks")
    assert res.status_code == 401

    app.dependency_overrides[auth.require_user] = lambda: auth.UserContext(
        user_id=2, email="member@example.com", role="user", is_admin=False
    )
    try:
        # Normal user token cannot access require_super_admin
        token = auth.jwt.encode(
            {
                "sub": "member@example.com",
                "uid": 2,
                "role": "user",
                "iat": dt.datetime.now(dt.timezone.utc),
                "exp": dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1),
            },
            auth.settings.jwt_secret,
            algorithm="HS256",
        )
        orig_get = auth.get_user_by_email
        auth.get_user_by_email = lambda _e: auth.UserContext(
            user_id=2, email="member@example.com", role="user", is_admin=False
        )
        try:
            denied = client.get(
                "/api/admin/tasks",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert denied.status_code == 403
        finally:
            auth.get_user_by_email = orig_get
    finally:
        app.dependency_overrides.pop(auth.require_user, None)


def test_admin_tasks_aggregates_tasks_and_etl(monkeypatch: pytest.MonkeyPatch):
    t_created = dt.datetime(2026, 11, 28, 2, 10, 0, tzinfo=dt.timezone.utc)
    t_started = dt.datetime(2026, 11, 28, 2, 10, 2, tzinfo=dt.timezone.utc)
    t_finished = dt.datetime(2026, 11, 28, 2, 10, 9, 500000, tzinfo=dt.timezone.utc)

    def fake_sql(sql: str, params: Any):
        s = " ".join(sql.split())
        if "COUNT(*) FILTER (WHERE status = 'queued')" in s:
            return [(1, 2, 14, 1, 42)]
        if "GROUP BY task_type" in s:
            return [("backtest", 2), ("ingest_all", 1)]
        if "FROM information_schema.columns" in s:
            return [("task_id",), ("initiated_via",), ("execution_owner",), ("updated_at",)]
        if s.startswith("SELECT to_regclass"):
            target = params[0]
            if target in ("public.bp_portfolio", "public.bp_user", "public.bp_etl_run", "public.bp_trading_calendar"):
                return [(target,)]
            return [(None,)]
        if s.startswith("SELECT COUNT(*) FROM bp_task t"):
            return [(2,)]
        if "FROM bp_task t" in s and "LIMIT %s OFFSET %s" in s:
            return [
                (
                    "11111111-1111-1111-1111-111111111111",
                    "celery-abc",
                    "backtest",
                    "running",
                    7,
                    "全天候核心组合",
                    False,
                    3,
                    "alice@example.com",
                    "mcp",
                    "celery",
                    201,
                    402,
                    "全风险平价 完成，用时 1.2s",
                    {"portfolio_id": 7, "nan_val": float("nan")},
                    None,
                    t_created,
                    t_started,
                    None,
                    t_started,
                ),
                (
                    "22222222-2222-2222-2222-222222222222",
                    None,
                    "otc_price",
                    "success",
                    None,
                    None,
                    None,
                    3,
                    "alice@example.com",
                    None,
                    None,
                    7,
                    7,
                    "完成",
                    {"price": 1.0234, "status": "alive"},
                    None,
                    t_created,
                    t_started,
                    t_finished,
                    t_finished,
                ),
            ]
        if "SELECT COUNT(*) FROM bp_etl_run WHERE status = 'running'" in s:
            return [(1,)]
        if "FROM bp_etl_run ORDER BY" in s:
            return [
                (
                    88,
                    "a_stock",
                    dt.date(2026, 11, 27),
                    2,
                    "ok",
                    Decimal("0.9800"),
                    Decimal("0.9965"),
                    5340,
                    0,
                    t_started,
                    t_finished,
                )
            ]
        return []

    @contextmanager
    def fake_get_conn():
        yield _FakeConn(fake_sql)

    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    monkeypatch.setattr(data_health, "_latest_trading_date", lambda _conn: dt.date(2026, 11, 27))
    monkeypatch.setattr(
        data_health,
        "_dataset_overview",
        lambda _conn, latest: [
            {
                "dataset": "a_stock",
                "coverage_kind": "stock",
                "latest_trading_date": latest,
                "last_success_date": latest,
                "ready": True,
                "backlog": 0,
                "last_run": {
                    "run_id": 88,
                    "trade_date": latest,
                    "wave": 2,
                    "status": "ok",
                    "achieved_coverage": Decimal("0.9965"),
                    "finished_at": t_finished,
                },
                "state_updated_at": t_finished,
            }
        ],
    )
    monkeypatch.setattr(
        data_health,
        "_coverage_counts",
        lambda _conn, _latest: {"a_stock": {"covered": 5340, "total": 5360}},
    )

    app.dependency_overrides[auth.require_super_admin] = lambda: auth.UserContext(
        user_id=1, email="admin@example.com", role="admin", is_admin=True
    )
    try:
        client = TestClient(app)
        res = client.get("/api/admin/tasks?status=all&limit=20")
        assert res.status_code == 200
        body = res.json()
        assert body["summary"] == {
            "queued": 1,
            "running": 2,
            "active": 3,
            "success_24h": 14,
            "failed_24h": 1,
            "total": 42,
            "active_by_type": {"backtest": 2, "ingest_all": 1},
        }
        assert body["filtered_total"] == 2
        assert len(body["tasks"]) == 2

        running_task = body["tasks"][0]
        assert running_task["task_id"] == "11111111-1111-1111-1111-111111111111"
        assert running_task["progress_pct"] == 50
        assert running_task["portfolio_name"] == "全天候核心组合"
        assert running_task["initiated_via"] == "mcp"
        assert running_task["duration_ms"] is None
        assert running_task["result_summary"] == {"portfolio_id": 7, "nan_val": None}

        done_task = body["tasks"][1]
        assert done_task["progress_pct"] == 100
        assert done_task["duration_ms"] == 7500

        etl = body["etl"]
        assert etl["available"] is True
        assert etl["running_count"] == 1
        assert etl["datasets"][0]["coverage"] == {"covered": 5340, "total": 5360}
        assert etl["runs"][0]["achieved_coverage"] == pytest.approx(0.9965)
        assert etl["runs"][0]["duration_ms"] == 7500

        bad = client.get("/api/admin/tasks?status=bogus")
        assert bad.status_code == 400
    finally:
        app.dependency_overrides.pop(auth.require_super_admin, None)


def test_admin_tasks_graceful_when_etl_table_missing(monkeypatch: pytest.MonkeyPatch):
    def fake_sql(sql: str, params: Any):
        s = " ".join(sql.split())
        if "COUNT(*) FILTER (WHERE status = 'queued')" in s:
            return [(0, 0, 0, 0, 0)]
        if "FROM information_schema.columns" in s:
            return [("task_id",)]
        if s.startswith("SELECT to_regclass"):
            return [(None,)]
        if s.startswith("SELECT COUNT(*) FROM bp_task t"):
            return [(0,)]
        return []

    @contextmanager
    def fake_get_conn():
        yield _FakeConn(fake_sql)

    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    app.dependency_overrides[auth.require_super_admin] = lambda: auth.UserContext(
        user_id=1, email="admin@example.com", role="admin", is_admin=True
    )
    try:
        client = TestClient(app)
        res = client.get("/api/admin/tasks")
        assert res.status_code == 200
        body = res.json()
        assert body["tasks"] == []
        assert body["etl"]["available"] is False
        assert body["etl"]["runs"] == []
    finally:
        app.dependency_overrides.pop(auth.require_super_admin, None)
