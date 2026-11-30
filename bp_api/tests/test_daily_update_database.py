"""Real transaction tests; BP_DAILY_UPDATE_TEST_DSN must name disposable PostgreSQL.

Each test creates an isolated schema. Queue publication is always mocked, so these
tests neither calculate portfolios nor contact Redis or notification services.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from bp_api import daily_update, db, tasking


@pytest.fixture
def database(monkeypatch):
    dsn = os.getenv("BP_DAILY_UPDATE_TEST_DSN")
    if not dsn:
        pytest.skip("BP_DAILY_UPDATE_TEST_DSN not set; requires disposable PostgreSQL")
    schema = "daily_update_test_" + uuid4().hex
    admin = psycopg.connect(dsn, autocommit=True)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    def connect():
        return psycopg.connect(
            dsn,
            options=f"-c search_path={schema} -c statement_timeout=5000 -c lock_timeout=1000",
        )

    try:
        with connect() as conn:
            conn.execute("""
                CREATE TABLE bp_user (user_id bigint PRIMARY KEY);
                CREATE TABLE bp_portfolio (
                    portfolio_id bigint PRIMARY KEY,
                    owner_user_id bigint REFERENCES bp_user(user_id),
                    status text NOT NULL,
                    error text,
                    data_as_of_date date
                );
                CREATE TABLE bp_portfolio_update_state (
                    portfolio_id bigint PRIMARY KEY REFERENCES bp_portfolio,
                    last_result_trade_date date
                );
                CREATE TABLE bp_portfolio_asset (
                    portfolio_id bigint REFERENCES bp_portfolio,
                    symbol text,
                    source text
                );
                CREATE TABLE bp_asset_data_status (
                    symbol text,
                    source text,
                    last_clean_date date,
                    PRIMARY KEY (symbol, source)
                );
                CREATE TABLE bp_task (
                    task_id uuid PRIMARY KEY,
                    task_type text NOT NULL,
                    status text NOT NULL,
                    portfolio_id bigint REFERENCES bp_portfolio,
                    owner_user_id bigint REFERENCES bp_user,
                    progress_current integer,
                    progress_total integer,
                    progress_message text,
                    celery_id text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    started_at timestamptz
                );
                INSERT INTO bp_user VALUES (1), (2);
                INSERT INTO bp_asset_data_status VALUES ('asset', 'test', '2026-09-21');
            """)

        def portfolio(pid, *, owner=1, status="done", result_date=date(2026, 9, 18)):
            with connect() as conn:
                conn.execute(
                    "INSERT INTO bp_portfolio VALUES (%s, %s, %s, NULL, %s)",
                    (pid, owner, status, result_date),
                )
                conn.execute("INSERT INTO bp_portfolio_asset VALUES (%s, 'asset', 'test')", (pid,))

        # A regression must never initialize a real application connection pool.
        monkeypatch.setattr(db, "init_pool", lambda *_: pytest.fail("unexpected local backtest fallback"))
        monkeypatch.setattr(tasking, "enqueue_backtest", lambda tid, pid: f"celery-{pid}")
        yield SimpleNamespace(connect=connect, portfolio=portfolio)
    finally:
        admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def test_worker_can_claim_immediately_when_task_is_published(database, monkeypatch):
    database.portfolio(1)
    claimed = []

    def publish(tid, pid):
        with database.connect() as worker:
            assert worker.execute(
                "SELECT status FROM bp_portfolio WHERE portfolio_id=%s", (pid,)
            ).fetchone() == ("running",)
            claimed.append(tasking.claim_compute_task(worker, tid, "worker started"))
        return "celery-1"

    monkeypatch.setattr(tasking, "enqueue_backtest", publish)
    with database.connect() as conn:
        queued = daily_update.enqueue_ready_portfolios(conn)
        assert conn.execute("SELECT status, celery_id FROM bp_task").fetchone() == ("running", "celery-1")
    assert len(queued) == 1
    assert claimed == [True]


def test_overlapping_schedulers_create_only_one_task(database, monkeypatch):
    database.portfolio(1)
    created, release = Event(), Event()
    original_create = tasking.create_task

    def pause_before_commit(*args, **kwargs):
        tid = original_create(*args, **kwargs)
        created.set()
        assert release.wait(5), "second scheduler did not finish"
        return tid

    monkeypatch.setattr(tasking, "create_task", pause_before_commit)

    def first_scheduler():
        with database.connect() as conn:
            return daily_update.enqueue_ready_portfolios(conn)

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(first_scheduler)
        try:
            assert created.wait(5), "first scheduler did not prepare a task"
            with database.connect() as conn:
                assert daily_update.enqueue_ready_portfolios(conn) == []
        finally:
            release.set()
        assert len(first.result(timeout=5)) == 1
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM bp_task").fetchone() == (1,)


@pytest.mark.parametrize("locked_table, key", [("bp_user", "user_id"), ("bp_portfolio", "portfolio_id")])
def test_locked_owner_or_portfolio_is_skipped_without_blocking(database, locked_table, key):
    database.portfolio(1)
    database.portfolio(2, owner=2)
    database.portfolio(3, owner=None)
    with database.connect() as blocker:
        blocker.execute(
            sql.SQL("SELECT {} FROM {} WHERE {}=1 FOR UPDATE").format(
                sql.Identifier(key), sql.Identifier(locked_table), sql.Identifier(key)
            )
        )
        with database.connect() as conn:
            queued = daily_update.enqueue_ready_portfolios(conn)
            assert {item["portfolio_id"] for item in queued} == {2, 3}
            assert conn.execute("SELECT status FROM bp_portfolio WHERE portfolio_id=1").fetchone() == ("done",)


def test_stale_daily_task_is_reused_even_at_current_date_and_retry_is_throttled(database, monkeypatch):
    database.portfolio(1, status="running", result_date=date(2026, 9, 21))
    with database.connect() as conn:
        tid = tasking.create_task(conn, "daily_update", portfolio_id=1, owner_user_id=1)
        conn.execute("UPDATE bp_task SET updated_at=now() - interval '20 minutes' WHERE task_id=%s", (tid,))
    published = []
    monkeypatch.setattr(tasking, "enqueue_backtest", lambda task_id, pid: published.append(task_id) or "celery-1")
    with database.connect() as conn:
        first = daily_update.enqueue_ready_portfolios(conn)
        assert [item["task_id"] for item in first] == [tid]
        assert daily_update.enqueue_ready_portfolios(conn) == []
        assert conn.execute("SELECT count(*) FROM bp_task").fetchone() == (1,)
    assert published == [tid]


@pytest.mark.parametrize(
    "task_type, status, age_minutes",
    [("daily_update", "running", 20), ("backtest", "queued", 20), ("daily_update", "queued", 1)],
)
def test_running_manual_and_recent_tasks_are_not_republished(database, monkeypatch, task_type, status, age_minutes):
    database.portfolio(1, status="running")
    with database.connect() as conn:
        tid = tasking.create_task(conn, task_type, portfolio_id=1, owner_user_id=1)
        conn.execute(
            "UPDATE bp_task SET status=%s, updated_at=now() - %s * interval '1 minute' WHERE task_id=%s",
            (status, age_minutes, tid),
        )
    published = []
    monkeypatch.setattr(tasking, "enqueue_backtest", lambda *args: published.append(args) or "unexpected-dispatch")
    with database.connect() as conn:
        assert daily_update.enqueue_ready_portfolios(conn) == []
        assert conn.execute("SELECT status FROM bp_task WHERE task_id=%s", (tid,)).fetchone() == (status,)
    assert published == []


def test_one_dispatch_failure_does_not_strand_remaining_portfolios(database, monkeypatch):
    database.portfolio(1)
    database.portfolio(2)
    published = []

    def publish(tid, pid):
        published.append(pid)
        if pid == 1:
            raise RuntimeError("dispatch initialization failed")
        return "celery-2"

    monkeypatch.setattr(tasking, "enqueue_backtest", publish)
    with database.connect() as conn:
        assert len(daily_update.enqueue_ready_portfolios(conn)) == 2
        assert conn.execute(
            "SELECT portfolio_id, status, celery_id FROM bp_task ORDER BY portfolio_id"
        ).fetchall() == [(1, "queued", None), (2, "queued", "celery-2")]
    assert published == [1, 2]


def test_portfolio_with_partial_missing_clean_date_is_skipped(database):
    database.portfolio(1, status="error", result_date=None)
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO bp_asset_data_status VALUES ('missing_asset', 'global_index_em', NULL)"
        )
        conn.execute(
            "INSERT INTO bp_portfolio_asset VALUES (1, 'missing_asset', 'global_index_em')"
        )
        conn.commit()
    with database.connect() as conn:
        assert daily_update.enqueue_ready_portfolios(conn) == []
        assert conn.execute("SELECT count(*) FROM bp_task").fetchone() == (0,)
