"""个人 NAS 适配改造回归测试（单用户免登录、自动迁移器、ETL 守护、飞书待机与审计任务）。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bp_api import auth, feishu_bot
from bp_api.main import app
from bp_api.workers import jobs
from bp_etl import guard
from scripts import run_docker_migrations as migrator


# ---------------------------------------------------------------------------
# 1. 单用户免登录模式
# ---------------------------------------------------------------------------
def test_single_user_mode_allows_passwordless_admin_bootstrap(monkeypatch):
    executed: list[tuple[str, tuple | None]] = []

    class _Cur:
        def __init__(self):
            self._res = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))
            norm = " ".join(sql.split())
            if norm.startswith("SELECT to_regclass"):
                self._res = ("bp_user",)
            else:
                self._res = None

        def fetchone(self):
            return self._res

    class _Conn:
        def __init__(self):
            self.cur = _Cur()
            self.committed = False

        def cursor(self):
            return self.cur

        def commit(self):
            self.committed = True

    conn = _Conn()

    @contextmanager
    def _get_conn():
        yield conn

    monkeypatch.setattr(auth.db, "get_conn", _get_conn)
    monkeypatch.setattr(
        auth,
        "settings",
        SimpleNamespace(
            admin_email="owner@nas.local",
            admin_initial_password=None,
            single_user_mode=True,
        ),
    )
    monkeypatch.delenv("BP_SINGLE_USER_MODE", raising=False)
    monkeypatch.setattr(auth, "hash_password", lambda raw: f"hashed:{len(raw)}")

    auth.ensure_admin()

    assert conn.committed
    assert any("INSERT INTO bp_user" in sql for sql, _ in executed)


def test_single_user_mode_bypasses_bearer_and_disables_forced_2fa(monkeypatch):
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(
        auth,
        "get_user_by_email",
        lambda email: auth.UserContext(1, email, "admin", True, True),
    )
    monkeypatch.setattr(auth, "totp_enabled", lambda _email: False)

    user = auth.require_user("")
    opt_user = auth.optional_user("")
    profile = auth.auth_profile(user)

    assert user.is_admin is True
    assert user.can_manage_assets is True
    assert opt_user == user
    assert profile["single_user_mode"] is True
    assert profile["must_setup_2fa"] is False

    client = TestClient(app)
    res_me = client.get("/api/auth/me")
    assert res_me.status_code == 200
    body = res_me.json()
    assert body["is_super_admin"] is True
    assert body["single_user_mode"] is True
    assert body["must_setup_2fa"] is False


def test_normal_mode_still_requires_bearer_token(monkeypatch):
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "false")
    with pytest.raises(HTTPException) as exc_info:
        auth.require_user("")
    assert exc_info.value.status_code == 401
    assert auth.optional_user("") is None


def test_single_user_context_recovers_missing_user_id_via_ensure_admin(monkeypatch):
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    state = {"ensured": False}

    def _fake_get_user(email: str):
        if state["ensured"]:
            return auth.UserContext(7, email, "admin", True, True)
        return None

    def _fake_ensure_admin():
        state["ensured"] = True

    monkeypatch.setattr(auth, "get_user_by_email", _fake_get_user)
    monkeypatch.setattr(auth, "ensure_admin", _fake_ensure_admin)

    ctx = auth._single_user_context()
    assert state["ensured"] is True
    assert ctx.user_id == 7
    assert ctx.is_admin is True


def test_single_user_mode_allows_creating_mcp_agent_token_without_totp(monkeypatch):
    import datetime as dt
    from fastapi import FastAPI
    from bp_api import agent_auth

    totp_row = {"enabled": False, "secret": None}
    inserted: list[tuple] = []

    class _Cur:
        def __init__(self):
            self._one = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            if norm.startswith("SELECT totp_enabled, totp_secret FROM bp_user"):
                self._one = (totp_row["enabled"], totp_row["secret"])
            elif norm.startswith("INSERT INTO bp_agent_token"):
                inserted.append(params)
                self._one = (dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc),)

        def fetchone(self):
            return self._one

    class _Conn:
        def __init__(self):
            self.committed = False

        def cursor(self):
            return _Cur()

        def commit(self):
            self.committed = True

    @contextmanager
    def _get_conn():
        yield _Conn()

    monkeypatch.setattr(agent_auth.db, "get_conn", _get_conn)
    monkeypatch.setattr(
        auth,
        "get_user_by_email",
        lambda email: auth.UserContext(1, email, "admin", True, True),
    )

    test_app = FastAPI()
    agent_auth.register_routes(test_app)
    client = TestClient(test_app)

    # 单用户模式：无 Authorization、未绑定 2FA，直接创建成功
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    res = client.post("/api/auth/agent-tokens", json={"name": "nas-agent", "scopes": ["read"]})
    assert res.status_code == 200
    body = res.json()
    assert body["token"].startswith("bp_agent_")
    assert len(inserted) == 1

    # 单用户模式：即使历史库里 totp_enabled=true，也无需输入 OTP 即可创建
    totp_row["enabled"] = True
    totp_row["secret"] = "JBSWY3DPEHPK3PXP"
    res2 = client.post("/api/auth/agent-tokens", json={"name": "nas-agent-2", "scopes": ["read"]})
    assert res2.status_code == 200
    assert res2.json()["token"].startswith("bp_agent_")
    assert len(inserted) == 2

    # 常规模式：管理员仍强制校验两步验证
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "false")
    test_app.dependency_overrides[auth.require_user] = lambda: auth.UserContext(
        1, "admin@nas.local", "admin", True, True
    )
    totp_row["enabled"] = False
    totp_row["secret"] = None
    res_no_2fa = client.post("/api/auth/agent-tokens", json={"name": "blocked", "scopes": ["read"]})
    assert res_no_2fa.status_code == 403
    assert "两步验证" in res_no_2fa.json()["detail"]

    totp_row["enabled"] = True
    totp_row["secret"] = "JBSWY3DPEHPK3PXP"
    res_no_otp = client.post("/api/auth/agent-tokens", json={"name": "blocked-otp", "scopes": ["read"]})
    assert res_no_otp.status_code == 400
    assert "两步验证码" in res_no_otp.json()["detail"]


# ---------------------------------------------------------------------------
# 2. Docker 自动幂等迁移器
# ---------------------------------------------------------------------------
def test_discover_migrations_sorts_numerically_and_appends_dev(tmp_path: Path):
    for name in (
        "50_ignored.sql",
        "100_future.sql",
        "82_market_data_audit.sql",
        "51_quote_adjust_dimension.sql",
        "dev_custom.sql",
        "schema.sql",
    ):
        (tmp_path / name).write_text("-- sql\n", encoding="utf-8")

    found = [p.name for p in migrator.discover_migrations(tmp_path)]
    assert found == [
        "51_quote_adjust_dimension.sql",
        "82_market_data_audit.sql",
        "100_future.sql",
        "dev_custom.sql",
    ]


def test_run_migrations_baselines_existing_volume_and_applies_only_new(tmp_path: Path):
    (tmp_path / "51_old.sql").write_text("SELECT 51;", encoding="utf-8")
    (tmp_path / "82_old.sql").write_text("SELECT 82;", encoding="utf-8")
    (tmp_path / "83_new.sql").write_text("SELECT 83;", encoding="utf-8")

    ledger: dict[str, tuple[str, str]] = {}
    executed_sql: list[str] = []

    class _FakeCur:
        def __init__(self):
            self._one = None
            self._all: list[tuple] = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None, **_kwargs):
            norm = " ".join(sql.split())
            if norm.startswith("SELECT to_regclass"):
                target = params[0]
                self._one = ("bp_data_audit_daily",) if target == "public.bp_data_audit_daily" else (None,)
            elif norm == "SELECT filename FROM bp_schema_migration":
                self._all = [(k,) for k in ledger]
            elif norm.startswith("INSERT INTO bp_schema_migration"):
                fname, digest = params[0], params[1]
                note = "baseline_detected" if "baseline_detected" in norm else "applied"
                ledger.setdefault(fname, (digest, note))
            elif norm.startswith("SELECT 51") or norm.startswith("SELECT 82") or norm.startswith("SELECT 83"):
                executed_sql.append(norm)

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._all

    class _FakeConn:
        def cursor(self):
            return _FakeCur()

        def commit(self):
            pass

    conn = _FakeConn()
    first = migrator.run_migrations(conn, tmp_path)
    assert first["baselined"] == ["51_old.sql", "82_old.sql"]
    assert first["applied"] == ["83_new.sql"]
    assert executed_sql == ["SELECT 83;"]

    # 第二次执行全部跳过，不重复执行任何 SQL
    second = migrator.run_migrations(conn, tmp_path)
    assert second["applied"] == []
    assert second["baselined"] == []
    assert second["skipped"] == ["51_old.sql", "82_old.sql", "83_new.sql"]
    assert executed_sql == ["SELECT 83;"]


def test_run_migrations_bootstraps_schema_on_empty_database(tmp_path: Path):
    (tmp_path / "schema.sql").write_text("CREATE TABLE bp_data_source (code TEXT);", encoding="utf-8")
    (tmp_path / "51_first.sql").write_text("SELECT 51;", encoding="utf-8")
    (tmp_path / "dev_ext.sql").write_text("SELECT 999;", encoding="utf-8")

    ledger: dict[str, tuple[str, str]] = {}
    executed_sql: list[str] = []
    schema_created = {"done": False}

    class _EmptyDbCur:
        def __init__(self):
            self._one = None
            self._all: list[tuple] = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None, **_kwargs):
            norm = " ".join(sql.split())
            if norm.startswith("SELECT to_regclass"):
                target = params[0]
                if target == "public.bp_data_source" and schema_created["done"]:
                    self._one = ("bp_data_source",)
                else:
                    self._one = (None,)
            elif norm == "SELECT filename FROM bp_schema_migration":
                self._all = [(k,) for k in ledger]
            elif norm.startswith("INSERT INTO bp_schema_migration"):
                fname, digest = params[0], params[1]
                note = "bootstrap" if "bootstrap" in norm else "applied"
                ledger.setdefault(fname, (digest, note))
            elif norm.startswith("CREATE TABLE bp_data_source"):
                schema_created["done"] = True
                executed_sql.append(norm)
            elif norm.startswith("SELECT 51") or norm.startswith("SELECT 999"):
                executed_sql.append(norm)

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._all

    class _EmptyDbConn:
        def cursor(self):
            return _EmptyDbCur()

        def commit(self):
            pass

    conn = _EmptyDbConn()
    first = migrator.run_migrations(conn, tmp_path)
    assert first["bootstrapped"] is True
    assert first["baselined"] == []
    assert first["applied"] == ["51_first.sql", "dev_ext.sql"]
    assert executed_sql == [
        "CREATE TABLE bp_data_source (code TEXT);",
        "SELECT 51;",
        "SELECT 999;",
    ]
    assert ledger["schema.sql"][1] == "bootstrap"

    # 第二次启动完全幂等，不重复建表也不重复执行迁移
    second = migrator.run_migrations(conn, tmp_path)
    assert second["bootstrapped"] is False
    assert second["applied"] == []
    assert second["skipped"] == ["51_first.sql", "dev_ext.sql"]
    assert len(executed_sql) == 3


# ---------------------------------------------------------------------------
# 3. ETL 守护：cgroup 内存感知 + PG 跨容器锁
# ---------------------------------------------------------------------------
def test_mem_available_mb_respects_cgroup_v2_limit(monkeypatch):
    monkeypatch.setattr(guard, "read_meminfo", lambda: {"MemAvailable": 4096 * 1024})
    monkeypatch.setattr(guard, "cgroup_available_mb", lambda: 512)
    assert guard.mem_available_mb() == 512


def test_heavy_lock_uses_pg_advisory_lock_when_enabled(monkeypatch):
    calls: list[str] = []

    class _Cur:
        def __init__(self, acquire_ok: bool):
            self.acquire_ok = acquire_ok
            self._one = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            calls.append(sql)
            if "pg_try_advisory_lock" in sql:
                self._one = (self.acquire_ok,)

        def fetchone(self):
            return self._one

    def _make_connect(acquire_ok: bool):
        @contextmanager
        def _connect(_db):
            class _Conn:
                def cursor(self):
                    return _Cur(acquire_ok)

                def commit(self):
                    pass

            yield _Conn()

        return _connect

    import bp_ingest.config
    import bp_ingest.db

    monkeypatch.setattr(bp_ingest.config, "load_config", lambda: SimpleNamespace(db=object()))
    monkeypatch.setattr(bp_ingest.db, "connect", _make_connect(True))

    with guard.heavy_lock(use_pg_lock=True):
        pass
    assert any("pg_try_advisory_lock" in c for c in calls)
    assert any("pg_advisory_unlock" in c for c in calls)

    monkeypatch.setattr(bp_ingest.db, "connect", _make_connect(False))
    with pytest.raises(guard.HeavyJobBusy):
        with guard.heavy_lock(use_pg_lock=True):
            pass


# ---------------------------------------------------------------------------
# 4. feishu-bot 禁用时待机模式（避免 Docker 重启循环）
# ---------------------------------------------------------------------------
def test_feishu_bot_idles_when_disabled_in_docker(monkeypatch):
    monkeypatch.setenv("BP_FEISHU_IDLE_WHEN_DISABLED", "1")
    monkeypatch.setattr(
        feishu_bot,
        "load_command_config",
        lambda: SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(
        feishu_bot,
        "load_feishu_config",
        lambda: SimpleNamespace(enabled=False),
    )
    slept: list[int] = []

    def _fake_sleep(seconds: int):
        slept.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(feishu_bot.time, "sleep", _fake_sleep)
    assert feishu_bot.main() == 0
    assert slept == [3600]


# ---------------------------------------------------------------------------
# 5. 每日数据体检任务触发飞书告警
# ---------------------------------------------------------------------------
def test_daily_data_audit_task_triggers_feishu_alert_on_errors(monkeypatch):
    import subprocess

    fake_stdout = '{"stat_date": "2026-11-28", "summary": {"ok": 10, "warn": 1, "error": 2}}'
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=fake_stdout, stderr=""),
    )
    monkeypatch.setattr(jobs, "load_settings", lambda: object())
    monkeypatch.setattr(jobs.db, "init_pool", lambda _s: None)

    alerted: list[object] = []

    @contextmanager
    def _fake_conn():
        class _C:
            def commit(self):
                pass

        yield _C()

    monkeypatch.setattr(jobs.db, "get_conn", _fake_conn)
    monkeypatch.setattr(
        jobs.notifications,
        "send_data_audit_alert",
        lambda _conn, stat_date=None: alerted.append(stat_date) or {"sent": True},
    )

    result = jobs.run_daily_data_audit()
    assert result["ok"] is False
    assert result["errors"] == 2
    assert result["warnings"] == 1
    assert len(alerted) == 1
    assert str(alerted[0]) == "2026-11-28"


# ---------------------------------------------------------------------------
# 6. Celery visibility_timeout 与 ingest_all 防重投幂等守卫
# ---------------------------------------------------------------------------
def test_celery_visibility_timeout_exceeds_one_hour():
    from bp_api.workers.celery_app import celery_app

    opts = celery_app.conf.broker_transport_options or {}
    assert int(opts.get("visibility_timeout", 0)) >= 21600


def test_ingest_all_job_skips_duplicate_redelivery(monkeypatch):
    import bp_ingest.http_session
    import bp_ingest.ingest
    import bp_ingest.sources

    monkeypatch.setattr(jobs, "load_settings", lambda: object())
    monkeypatch.setattr(jobs.db, "init_pool", lambda _s: None)
    monkeypatch.setattr(bp_ingest.http_session, "install_hardened_session", lambda: None)
    monkeypatch.setattr(bp_ingest.sources, "prewarm_em_code_maps", lambda: None)

    @contextmanager
    def _fake_conn():
        class _C:
            def commit(self):
                pass

        yield _C()

    monkeypatch.setattr(jobs.db, "get_conn", _fake_conn)
    monkeypatch.setattr(jobs.tasking, "claim_compute_task", lambda *_args, **_kwargs: False)

    called = {"ingest_run": 0}
    monkeypatch.setattr(
        bp_ingest.ingest,
        "run",
        lambda *_args, **_kwargs: called.__setitem__("ingest_run", called["ingest_run"] + 1),
    )

    res = jobs.run_ingest_all_job.run("4376e777-32cc-448b-be5c-b53b0ccf5f7a")
    assert res == {"task_id": "4376e777-32cc-448b-be5c-b53b0ccf5f7a", "duplicate": True}
    assert called["ingest_run"] == 0


# ---------------------------------------------------------------------------
# 7. bp_ingest 调度器与 bp_etl legacy_index 去重
# ---------------------------------------------------------------------------
def test_ingest_scheduler_skips_legacy_incremental_when_etl_on(monkeypatch):
    from bp_ingest import scheduler as sched_mod

    added_ids: list[str] = []
    started_threads: list[str] = []

    class _FakeScheduler:
        def __init__(self, **_kwargs):
            pass

        def add_job(self, _func, *_args, **kwargs):
            added_ids.append(kwargs["id"])

        def start(self):
            raise KeyboardInterrupt

    class _FakeThread:
        def __init__(self, *, target, name, daemon):
            self.name = name

        def start(self):
            started_threads.append(self.name)

    monkeypatch.setattr(sched_mod, "BlockingScheduler", _FakeScheduler)
    monkeypatch.setattr(sched_mod.threading, "Thread", _FakeThread)
    monkeypatch.setenv("BP_INGEST_SKIP_CELERY_DUPLICATES", "1")
    monkeypatch.setenv("BP_INGEST_SKIP_ETL_DUPLICATES", "1")
    monkeypatch.setenv("BP_ETL_MODE", "on")

    app_cfg = SimpleNamespace(schedule_hours=6, cffex_sync_hours=1, crypto_sync_hours=1)
    sched_mod.start(app_cfg)

    assert "bp_incremental" not in added_ids
    assert "bp-initial-ingest" not in started_threads
    assert "bp_cffex_sync" in added_ids
    assert "bp-initial-cffex" in started_threads
    assert "bp_crypto_sync_hourly" in added_ids


def test_ingest_scheduler_keeps_legacy_incremental_when_etl_off(monkeypatch):
    from bp_ingest import scheduler as sched_mod

    added_ids: list[str] = []
    started_threads: list[str] = []

    class _FakeScheduler:
        def __init__(self, **_kwargs):
            pass

        def add_job(self, _func, *_args, **kwargs):
            added_ids.append(kwargs["id"])

        def start(self):
            raise KeyboardInterrupt

    class _FakeThread:
        def __init__(self, *, target, name, daemon):
            self.name = name

        def start(self):
            started_threads.append(self.name)

    monkeypatch.setattr(sched_mod, "BlockingScheduler", _FakeScheduler)
    monkeypatch.setattr(sched_mod.threading, "Thread", _FakeThread)
    monkeypatch.setenv("BP_INGEST_SKIP_ETL_DUPLICATES", "1")
    monkeypatch.setenv("BP_ETL_MODE", "off")

    app_cfg = SimpleNamespace(schedule_hours=6, cffex_sync_hours=1, crypto_sync_hours=1)
    sched_mod.start(app_cfg)

    assert "bp_incremental" in added_ids
    assert "bp-initial-ingest" in started_threads


def test_sync_index_quotes_free_task_runs_script_and_parses_json(monkeypatch):
    import subprocess

    fake_stdout = (
        '{"status": "ok", "target_date": "2026-12-02", "universe": 438,'
        ' "db_covered": 435, "coverage": 0.9932, "rows_written": 420}'
    )
    seen_cmd: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        seen_cmd.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=fake_stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    result = jobs.run_sync_index_quotes_free()
    assert result["ok"] is True
    assert result["target_date"] == "2026-12-02"
    assert result["db_covered"] == 435
    assert result["universe"] == 438
    assert seen_cmd and seen_cmd[0][1].endswith("scripts/index_quotes_free.py")
    assert "--json" in seen_cmd[0]


def test_index_quotes_free_schedule_defaults_to_daily_audit_flag(monkeypatch):
    import importlib

    from bp_api.workers import celery_app as celery_mod

    monkeypatch.setenv("BP_ENABLE_DAILY_AUDIT_SCHEDULE", "true")
    monkeypatch.delenv("BP_ENABLE_INDEX_QUOTES_SCHEDULE", raising=False)
    reloaded = importlib.reload(celery_mod)
    try:
        sched = reloaded.celery_app.conf.beat_schedule
        assert "daily-data-audit" in sched
        assert "index-quotes-free-evening" in sched
        assert "index-quotes-free-morning-backfill" in sched
        assert sched["index-quotes-free-evening"]["task"] == "bp_api.sync_index_quotes_free"
        assert sched["index-quotes-free-morning-backfill"]["task"] == "bp_api.sync_index_quotes_free"
    finally:
        monkeypatch.delenv("BP_ENABLE_DAILY_AUDIT_SCHEDULE", raising=False)
        importlib.reload(celery_mod)


# ---------------------------------------------------------------------------
# 8. 上游时效性修复的容器化改造（估值 revalidate / 旧链刷新 / 收盘看门狗）
# ---------------------------------------------------------------------------
def test_valuation_revalidate_falls_back_to_bp_web_base(monkeypatch):
    from bp_ingest import valuation_run

    seen_urls: list[str] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"revalidated":true}'

    def _fake_urlopen(req, timeout=10):
        seen_urls.append(req.full_url)
        return _FakeResp()

    monkeypatch.setenv("BP_INTERNAL_REVALIDATE_TOKEN", "test-token-123456")
    monkeypatch.delenv("BP_WEB_INTERNAL_URL", raising=False)
    monkeypatch.setenv("BP_WEB_BASE", "http://web:3000/")
    monkeypatch.setattr(valuation_run.urllib.request, "urlopen", _fake_urlopen)

    assert valuation_run.ping_valuation_revalidate() is True
    assert seen_urls == ["http://web:3000/api/revalidate/valuation"]


def test_legacy_assets_refresh_uses_current_python_and_includes_fx_sina():
    import sys

    from scripts import legacy_assets_refresh as legacy_mod

    assert legacy_mod._python_bin() == sys.executable

    captured_sql: list[str] = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, _params=None):
            captured_sql.append(sql)

        def fetchall(self):
            return [("USDCNY",), ("VOO",)]

    class _Conn:
        def cursor(self):
            return _Cur()

    assert legacy_mod._symbols(_Conn()) == ["USDCNY", "VOO"]
    assert captured_sql and "source = 'fx_sina'" in captured_sql[0]


def test_post_close_watchdog_container_mode_avoids_pm2_and_handles_skipped_legacy(
    monkeypatch, tmp_path
):
    from datetime import datetime, timedelta

    from scripts import post_close_watchdog as wd

    now = datetime(2026, 12, 3, 18, 0, tzinfo=wd.CN)
    report = [
        {"dataset": "etf", "breach": True},
        {"dataset": "legacy_index", "breach": True},
        {"dataset": "index_quotes", "breach": True},
    ]

    ran: list[tuple[list[str], str]] = []

    def _fake_run(args, action, **_kwargs):
        ran.append((list(args), action))
        return {"action": action, "ok": True, "detail": "ok"}

    monkeypatch.setenv("BP_WATCHDOG_RUNTIME", "docker")
    monkeypatch.setenv("BP_WATCHDOG_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BP_ETL_SKIP_DATASETS", "legacy_index")
    monkeypatch.setattr(wd, "_etl_last_run", lambda _conn: now - timedelta(hours=2))
    monkeypatch.setattr(wd, "_run", _fake_run)
    monkeypatch.setattr(
        wd,
        "_pm2_restart",
        lambda _name: (_ for _ in ()).throw(AssertionError("container mode must not call pm2")),
    )

    actions = wd.remediate(object(), report, now, dry_run=False)
    action_names = [a["action"] for a in actions]

    assert "bp_etl run etf" in action_names
    assert "legacy_assets_refresh" in action_names
    assert "index_quotes (celery-beat-owned)" in action_names
    assert any(cmd[1:5] == ["-m", "bp_etl", "run", "--dataset"] and cmd[5] == "etf" for cmd, _ in ran)
    assert any(cmd[1].endswith("scripts/legacy_assets_refresh.py") for cmd, _ in ran)


def test_post_close_watchdog_run_falls_back_when_flock_binary_missing(monkeypatch, tmp_path):
    import subprocess

    from scripts import post_close_watchdog as wd

    seen_cmd: list[list[str]] = []

    def _fake_subproc(cmd, **_kwargs):
        seen_cmd.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(wd.shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", _fake_subproc)

    res = wd._run(
        ["python", "-c", "print(1)"],
        "demo",
        lock=str(tmp_path / "demo.lock"),
    )
    assert res["ok"] is True
    assert seen_cmd == [["python", "-c", "print(1)"]]


def test_relax_bp_next_guard_allows_custom_db_but_keeps_postgres_and_pg_version():
    # 上游 90_market_governance.sql 样式：同一 DO $$ 块内同时有 bp_next 护栏和 PG18 版本检查
    sql_90 = (Path(__file__).resolve().parents[2] / "ddl" / "90_market_governance.sql").read_text(
        encoding="utf-8"
    )
    relaxed_90 = migrator._relax_bp_next_guard(sql_90, "balanced_portfolio")
    assert "RAISE EXCEPTION '90_market_governance.sql 仅允许在新库" not in relaxed_90
    assert "server_version_num" in relaxed_90

    # 99_timescale_compression_policies.sql 样式：剥离 IF 后保留压缩循环
    sql_99 = (
        Path(__file__).resolve().parents[2] / "ddl" / "99_timescale_compression_policies.sql"
    ).read_text(encoding="utf-8")
    relaxed_99 = migrator._relax_bp_next_guard(sql_99, "balanced_portfolio")
    assert "只能用于 bp_next" not in relaxed_99
    assert "FOR spec IN" in relaxed_99
    assert "add_compression_policy" in relaxed_99

    # 默认 postgres 库仍严格保留原护栏，不被放宽
    assert migrator._relax_bp_next_guard(sql_90, "postgres") == sql_90

    # 92_mcp_quota.sql（仅拒 postgres，不提 bp_next）保持原样
    sql_92 = (Path(__file__).resolve().parents[2] / "ddl" / "92_mcp_quota.sql").read_text(
        encoding="utf-8"
    )
    assert migrator._relax_bp_next_guard(sql_92, "balanced_portfolio") == sql_92

    # 全部含 bp_next RAISE EXCEPTION 护栏的 ddl/*.sql 在 balanced_portfolio 上都能被剥离干净
    for path in sorted((Path(__file__).resolve().parents[2] / "ddl").glob("*.sql")):
        raw = path.read_text(encoding="utf-8")
        if "bp_next" in raw and "current_database()" in raw and "RAISE EXCEPTION" in raw:
            out = migrator._relax_bp_next_guard(raw, "balanced_portfolio")
            assert out != raw
            assert migrator._BP_NEXT_IF_GUARD_RE.search(out) is None


def test_prepare_migration_sql_handles_concurrently_and_nonempty_plain_tables():
    import re

    ddl_dir = Path(__file__).resolve().parents[2] / "ddl"

    sql_87 = (ddl_dir / "87_timescale_compression.sql").read_text(encoding="utf-8")
    prepared_87 = migrator._prepare_migration_sql(sql_87, "balanced_portfolio")
    assert re.search(r"CREATE\s+INDEX\s+CONCURRENTLY", prepared_87, re.IGNORECASE) is None
    assert "CREATE INDEX IF NOT EXISTS idx_stock_quote_code_adj_date" in prepared_87
    assert "CREATE INDEX IF NOT EXISTS idx_fund_nav_code_date" in prepared_87
    assert "add_compression_policy" in prepared_87

    sql_89 = (ddl_dir / "89_timescale_large_tables.sql").read_text(encoding="utf-8")
    prepared_89 = migrator._prepare_migration_sql(sql_89, "balanced_portfolio")
    assert "refusing to convert non-empty plain table" not in prepared_89
    assert "CONTINUE;" in prepared_89
    assert "create_hypertable" in prepared_89
    assert "idx_stock_quote_trade_date_adjust_symbol" in prepared_89



def test_legacy_assets_and_watchdog_celery_tasks_and_schedules(monkeypatch):
    import importlib
    import subprocess

    from bp_api.workers import celery_app as celery_mod

    def _fake_run(cmd, **_kwargs):
        if cmd[1].endswith("scripts/legacy_assets_refresh.py"):
            return SimpleNamespace(
                returncode=0,
                stdout='{"symbols": ["USDCNY", "VOO"]}\n{"ok": true, "ingest": 0, "clean": 0}\n',
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout='{"trading_day": true, "breaches_before": ["etf"], "breaches_after": [], "actions": [{"action": "bp_etl run etf"}]}',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    legacy_res = jobs.run_refresh_legacy_assets()
    assert legacy_res == {
        "ok": True,
        "returncode": 0,
        "symbols_count": 2,
        "skipped": False,
        "ingest": 0,
        "clean": 0,
    }
    wd_res = jobs.run_post_close_watchdog()
    assert wd_res == {
        "ok": True,
        "returncode": 0,
        "trading_day": True,
        "breaches_before": ["etf"],
        "breaches_after": [],
        "actions_count": 1,
    }

    monkeypatch.setenv("BP_ENABLE_DAILY_AUDIT_SCHEDULE", "true")
    monkeypatch.delenv("BP_ENABLE_LEGACY_ASSETS_SCHEDULE", raising=False)
    monkeypatch.setenv("BP_ENABLE_WATCHDOG_SCHEDULE", "true")
    reloaded = importlib.reload(celery_mod)
    try:
        sched = reloaded.celery_app.conf.beat_schedule
        assert sched["legacy-assets-refresh"]["task"] == "bp_api.refresh_legacy_assets"
        assert sched["post-close-watchdog"]["task"] == "bp_api.post_close_watchdog"
    finally:
        monkeypatch.delenv("BP_ENABLE_DAILY_AUDIT_SCHEDULE", raising=False)
        monkeypatch.delenv("BP_ENABLE_WATCHDOG_SCHEDULE", raising=False)
        importlib.reload(celery_mod)


def test_etf_quotes_db_params_respects_container_env(monkeypatch):
    from scripts import etf_quotes

    monkeypatch.setattr(etf_quotes, "load_env", lambda: {})
    monkeypatch.delenv("BP_ETL_DB_HOST", raising=False)
    monkeypatch.setenv("PGHOST", "db")
    monkeypatch.setenv("PGPORT", "5433")
    monkeypatch.setenv("PGDATABASE", "balanced_portfolio")
    monkeypatch.setenv("PGUSER", "bp_user")
    monkeypatch.setenv("PGPASSWORD", "secret_pw")
    assert etf_quotes._db_params() == {
        "host": "db",
        "port": 5433,
        "dbname": "balanced_portfolio",
        "user": "bp_user",
        "password": "secret_pw",
    }


def test_hk_stock_quotes_db_params_respects_container_env(monkeypatch):
    from scripts import hk_stock_quotes

    monkeypatch.setattr(hk_stock_quotes, "load_env", lambda: {})
    monkeypatch.delenv("BP_ETL_DB_HOST", raising=False)
    monkeypatch.setenv("PGHOST", "db")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGDATABASE", "balanced_portfolio")
    monkeypatch.setenv("PGUSER", "postgres")
    monkeypatch.setenv("PGPASSWORD", "pw")
    assert hk_stock_quotes._db_params() == {
        "host": "db",
        "port": 5432,
        "dbname": "balanced_portfolio",
        "user": "postgres",
        "password": "pw",
    }


def test_macro_curves_celery_task_and_schedule(monkeypatch):
    import importlib
    import subprocess

    from bp_api.workers import celery_app as celery_mod

    seen_cmd: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        seen_cmd.append(list(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout='{"ok": true, "applied": true, "sources": {"treasury": {"rows_written": 10}}, "errors": []}\n',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = jobs.run_sync_macro_curves()
    assert res["ok"] is True
    assert res["applied"] is True
    assert res["sources"] == {"treasury": {"rows_written": 10}}
    assert seen_cmd[0][1:] == ["-m", "scripts.sync_macro_curves", "--apply"]

    monkeypatch.setenv("BP_ENABLE_MACRO_CURVES_SCHEDULE", "true")
    reloaded = importlib.reload(celery_mod)
    try:
        sched = reloaded.celery_app.conf.beat_schedule
        assert sched["macro-curves-daily"]["task"] == "bp_api.sync_macro_curves"
    finally:
        monkeypatch.delenv("BP_ENABLE_MACRO_CURVES_SCHEDULE", raising=False)
        importlib.reload(celery_mod)
