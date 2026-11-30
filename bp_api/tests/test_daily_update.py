from __future__ import annotations

from datetime import date

import pytest

from bp_api import daily_update


class _Cursor:
    def __init__(self, conn: "_Connection") -> None:
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if "SELECT p.portfolio_id" in sql:
            self._rows = self.conn.portfolios
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Connection:
    def __init__(self, portfolios) -> None:
        self.portfolios = portfolios
        self.executed = []
        self.committed = []

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.committed = list(self.executed)

    def rollback(self):
        pass


@pytest.fixture(autouse=True)
def no_active_task(monkeypatch):
    monkeypatch.setattr(daily_update.tasking, "find_active_portfolio_task", lambda *_: None)


def test_manual_enqueue_retries_failed_portfolio_at_same_trade_date(monkeypatch):
    trade_date = date(2026, 8, 28)
    conn = _Connection([(2, 7, "error", trade_date, trade_date)])

    monkeypatch.setattr(daily_update.tasking, "find_active_portfolio_task", lambda *_: None)
    monkeypatch.setattr(daily_update.tasking, "create_task", lambda *_args, **_kwargs: "task-2")
    monkeypatch.setattr(daily_update.tasking, "enqueue_backtest", lambda *_: "celery-2")
    monkeypatch.setattr(daily_update.tasking, "set_celery_id", lambda *_: None)

    queued = daily_update.enqueue_ready_portfolios(conn, include_failed=True)

    assert queued == [{
        "portfolio_id": 2,
        "task_id": "task-2",
        "target_trade_date": trade_date,
    }]
    assert any("UPDATE bp_portfolio SET status='running'" in sql for sql, _ in conn.executed)


def test_scheduled_enqueue_keeps_same_date_failed_portfolio_idempotent(monkeypatch):
    trade_date = date(2026, 8, 28)
    conn = _Connection([(2, 7, "error", trade_date, trade_date)])
    create_calls = []
    monkeypatch.setattr(
        daily_update.tasking,
        "create_task",
        lambda *_args, **_kwargs: create_calls.append(True),
    )

    queued = daily_update.enqueue_ready_portfolios(conn)

    assert queued == []
    assert create_calls == []


def test_manual_enqueue_still_skips_successful_current_portfolio(monkeypatch):
    trade_date = date(2026, 8, 28)
    conn = _Connection([(2, 7, "done", trade_date, trade_date)])
    create_calls = []
    monkeypatch.setattr(
        daily_update.tasking,
        "create_task",
        lambda *_args, **_kwargs: create_calls.append(True),
    )

    queued = daily_update.enqueue_ready_portfolios(conn, include_failed=True)

    assert queued == []
    assert create_calls == []


def test_worker_sees_task_and_running_portfolio_before_dispatch(monkeypatch):
    conn = _Connection([(2, 7, "done", date(2026, 9, 18), date(2026, 9, 21))])
    monkeypatch.setattr(daily_update.tasking, "find_active_portfolio_task", lambda *_: None)

    def create_task(connection, *_args, **_kwargs):
        connection.executed.append(("INSERT task-2", None))
        return "task-2"

    def dispatch(task_id, portfolio_id):
        assert (task_id, portfolio_id) == ("task-2", 2)
        assert ("INSERT task-2", None) in conn.committed
        assert any("UPDATE bp_portfolio SET status='running'" in sql for sql, _ in conn.committed)
        return "celery-2"

    monkeypatch.setattr(daily_update.tasking, "create_task", create_task)
    monkeypatch.setattr(daily_update.tasking, "enqueue_backtest", dispatch)
    monkeypatch.setattr(daily_update.tasking, "set_celery_id", lambda *_: None)
    assert len(daily_update.enqueue_ready_portfolios(conn)) == 1


def test_failed_commit_does_not_publish_task(monkeypatch):
    conn = _Connection([(2, 7, "done", date(2026, 9, 18), date(2026, 9, 21))])
    monkeypatch.setattr(daily_update.tasking, "find_active_portfolio_task", lambda *_: None)
    monkeypatch.setattr(daily_update.tasking, "create_task", lambda *_args, **_kwargs: "task-2")

    def fail_commit():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(conn, "commit", fail_commit)
    dispatched = []
    monkeypatch.setattr(daily_update.tasking, "enqueue_backtest", lambda *_: dispatched.append(True))
    with pytest.raises(RuntimeError, match="database unavailable"):
        daily_update.enqueue_ready_portfolios(conn)
    assert not dispatched


def test_queue_failure_uses_existing_background_executor(monkeypatch):
    from bp_api import db, settings, tasks

    conn = _Connection([])
    config = object()
    calls = []
    monkeypatch.setattr(daily_update.tasking, "enqueue_backtest", lambda *_: None)
    monkeypatch.setattr(settings, "load_settings", lambda: config)
    monkeypatch.setattr(db, "init_pool", lambda cfg: calls.append(("pool", cfg)))
    monkeypatch.setattr(tasks, "run_backtest_background", lambda pid, cfg, task_id: calls.append((pid, cfg, task_id)))
    daily_update._dispatch_backtest(conn, "task-2", 2)
    assert calls == [("pool", config), (2, config, "task-2")]


def test_enqueue_ready_sql_treats_any_missing_clean_date_as_null(monkeypatch):
    """MIN(last_clean_date) 在 SQL 中会忽略 NULL；必须显式拦截任一缺失成分，避免无限重排失败。"""
    conn = _Connection([(1, 1, "error", None, None)])
    create_calls = []
    monkeypatch.setattr(
        daily_update.tasking,
        "create_task",
        lambda *_args, **_kwargs: create_calls.append(True),
    )

    queued = daily_update.enqueue_ready_portfolios(conn, include_failed=True)

    assert queued == []
    assert create_calls == []
    select_sql = next(sql for sql, _ in conn.executed if "SELECT p.portfolio_id" in sql)
    assert "COUNT(*) FILTER (WHERE s.last_clean_date IS NULL) > 0" in select_sql
