"""编排器测试（T9）：无限追赶/退避/backlog/幂等/锁/收盘确认。"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone

import pytest

import bp_etl.orchestrator as orch_mod
from bp_etl.adapters.base import Bar
from bp_etl.channels import ChannelManager
from bp_etl.config import EtlConfig
from bp_etl.health import RunRecord
from bp_etl.orchestrator import (
    Orchestrator,
    WaveResult,
    retry_interval,
)
from bp_etl.registry import REGISTRY

CN = timezone(timedelta(hours=8))
D1 = date(2026, 11, 20)
D2 = date(2026, 11, 23)


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self.rowcount = 0

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        self.conn.queries.append((sql, params))

    def executemany(self, sql: str, payload: list) -> None:
        self.conn.executed.append((sql, list(payload)))

    def fetchone(self) -> object:
        if not self.conn.fetchone_queue:
            return None
        value = self.conn.fetchone_queue.pop(0)
        # psycopg 行是 tuple；测试队列允许只写标量，这里统一包成单列行
        if value is not None and not isinstance(value, tuple):
            return (value,)
        return value

    def fetchall(self) -> list:
        if self.conn.fetchall_queue:
            return self.conn.fetchall_queue.pop(0)
        return []


class FakeConn:
    def __init__(
        self,
        *,
        fetchone_queue: list | None = None,
        fetchall_queue: list | None = None,
    ) -> None:
        self.fetchone_queue = list(fetchone_queue or [])
        self.fetchall_queue = list(fetchall_queue or [])
        self.queries: list[tuple[str, object]] = []
        self.executed: list[tuple[str, list]] = []
        self.committed = 0

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def __enter__(self) -> "FakeConn":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def commit(self) -> None:
        self.committed += 1


class FakeRunner:
    def __init__(self, spec: object, codes: list[str], bars_by_adjust: dict[str, list[Bar]]) -> None:
        self.spec = spec
        self.codes = codes
        self.bars_by_adjust = bars_by_adjust
        self.fetch_calls: list[tuple[str, int]] = []

    def universe(self, conn: object) -> list[str]:
        return list(self.codes)

    def fetch(self, adjust: str, codes: list[str], trade_date: date, channels: object) -> list:
        self.fetch_calls.append((adjust, len(codes)))
        return list(self.bars_by_adjust.get(adjust, []))


def _bar(symbol: str, d: date = D2, close: float = 10.0, adjust: str = "hfq") -> Bar:
    return Bar(symbol=symbol, trade_date=d, open=close - 1, high=close + 1,
               low=close - 2, close=close, volume=100, source="sina_kline", adjust=adjust)


def _config() -> EtlConfig:
    return EtlConfig(
        db=object(),  # type: ignore[arg-type]
        mode="on", workers=2, relay_sg=None, relay_prologue=None,
        log_level="INFO", rebuild_window=(dtime(1, 0), dtime(5, 0)),
    )


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def __call__(self, name: str):
        def record(*args: object, **kwargs: object) -> object:
            self.calls.append((name, (args, kwargs)))
            if name == "start_run":
                return 42
            if name == "write_bars":
                return len(args[2])  # type: ignore[index]
            return None
        return record


def _patch(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    for name in (
        "start_run", "finish_run", "record_issues", "record_source_health",
        "upsert_dataset_state", "upsert_backlog", "clear_backlog",
        "write_bars", "write_navs", "refresh_coverage",
    ):
        monkeypatch.setattr(orch_mod, name, rec(name))
    return rec


def _orchestrator(conn: FakeConn, runner: FakeRunner, *, now: datetime, lock: bool = True) -> Orchestrator:
    orch = Orchestrator(
        _config(),
        runners={runner.spec.name: runner},
        conn_factory=lambda: conn,
        channel_manager=ChannelManager(_config()),
        now_fn=lambda: now,
        sleep_fn=lambda seconds: None,
    )
    monkeypatch_attr = lambda obj, name, value: setattr(obj, name, value)  # noqa: E731
    monkeypatch_attr(orch, "_try_lock", lambda c, d: lock)
    monkeypatch_attr(orch, "_unlock", lambda c, d: None)

    def _db_coverage(
        conn: object, spec: object, trade_date: object, adjust: str, expected: int,
        codes: object = None,
    ) -> float:
        if not expected:
            return 0.0
        bars = runner.bars_by_adjust.get(adjust, [])
        return min(1.0, len(bars) / expected)

    def _db_present(conn: object, spec: object, trade_date: object, adjust: str) -> set[str]:
        return {bar.symbol for bar in runner.bars_by_adjust.get(adjust, [])}

    monkeypatch_attr(orch, "_db_coverage", _db_coverage)
    monkeypatch_attr(orch, "_db_present_symbols", _db_present)
    return orch


def test_retry_interval_is_bounded_and_never_stops() -> None:
    assert retry_interval(1) == timedelta(minutes=10)
    assert retry_interval(3) == timedelta(minutes=20)
    assert retry_interval(9) == timedelta(minutes=30)  # 封顶但永不放弃


def test_run_wave_ok_marks_state_and_clears_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _patch(monkeypatch)
    codes = [f"{600000 + i}" for i in range(100)]
    runner = FakeRunner(REGISTRY["a_stock"], codes, {"hfq": [_bar(code) for code in codes]})
    conn = FakeConn(fetchone_queue=[None, (42,)])
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert result.ok and result.coverage == pytest.approx(1.0)
    names = [name for name, _ in rec.calls]
    assert "upsert_dataset_state" in names
    assert "upsert_backlog" not in names
    assert "clear_backlog" in names
    assert conn.committed == 1


def test_run_wave_incomplete_writes_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _patch(monkeypatch)
    codes = [f"{600000 + i}" for i in range(100)]
    bars = [_bar(code) for code in codes[:90]]
    runner = FakeRunner(REGISTRY["a_stock"], codes, {"hfq": bars})
    conn = FakeConn(fetchone_queue=[None, (42,)])
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert not result.ok and result.coverage == pytest.approx(0.9)
    assert result.next_retry_in == timedelta(minutes=10)
    backlog_calls = [(a, k) for name, (a, k) in rec.calls if name == "upsert_backlog"]
    assert backlog_calls
    symbols = backlog_calls[0][1]["symbols"]
    assert len(symbols) == 10
    assert "upsert_dataset_state" not in [name for name, _ in rec.calls]


def test_run_wave_before_schedule_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)
    runner = FakeRunner(REGISTRY["a_stock"], ["600036"], {"hfq": [_bar("600036")]})
    conn = FakeConn()
    now = datetime(2026, 11, 23, 15, 0, tzinfo=CN)  # hfq 15:20 开始
    orch = _orchestrator(conn, runner, now=now)
    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert result.skipped and result.skip_reason == "before_schedule"
    assert runner.fetch_calls == []


def test_run_wave_already_done_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)
    runner = FakeRunner(REGISTRY["a_stock"], ["600036"], {"hfq": [_bar("600036")]})
    conn = FakeConn(fetchone_queue=[D2])  # last_success == today（lock 已打桩）
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert result.skipped and result.skip_reason == "already_done" and result.ok


def test_run_wave_lock_contention_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)
    runner = FakeRunner(REGISTRY["a_stock"], ["600036"], {"hfq": [_bar("600036")]})
    conn = FakeConn()
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now, lock=False)
    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert result.skipped and result.skip_reason == "locked"


def test_confirmed_trade_date_rolls_back_before_close(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)
    runner = FakeRunner(REGISTRY["a_stock"], [], {})
    conn = FakeConn(fetchone_queue=[D2, D1])  # 当日候选、前一交易日
    now = datetime(2026, 11, 23, 14, 0, tzinfo=CN)  # A 股收盘确认 15:10 前
    orch = Orchestrator(_config(), runners={"a_stock": runner}, conn_factory=lambda: conn,
                        channel_manager=ChannelManager(_config()), now_fn=lambda: now)
    assert orch.confirmed_trade_date(conn, "A", now) == D1
    now2 = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    conn2 = FakeConn(fetchone_queue=[D2])
    assert orch.confirmed_trade_date(conn2, "A", now2) == D2


def test_run_due_respects_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)
    codes = [f"{600000 + i}" for i in range(100)]
    runner = FakeRunner(REGISTRY["a_stock"], codes, {"hfq": []})  # 永远未达标
    conn = FakeConn(fetchone_queue=[D2])  # confirmed_trade_date 使用
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = Orchestrator(_config(), runners={"a_stock": runner}, conn_factory=lambda: conn,
                        channel_manager=ChannelManager(_config()), now_fn=lambda: now,
                        sleep_fn=lambda s: None)
    setattr(orch, "_try_lock", lambda c, d: True)
    setattr(orch, "_unlock", lambda c, d: None)
    outcomes = orch.run_due(now=now)
    assert len(outcomes) == 2  # a_stock 的 bfq/hfq 都应触发（均未达标）
    # 下一轮仍在退避窗口内：不得重复轰炸源
    outcomes2 = orch.run_due(now=now + timedelta(minutes=1))
    assert outcomes2 == []

def test_run_backlog_replays_backlog_trade_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨日续跑必须以 backlog 自身 trade_date 重放，不能用"当前确认日"。"""
    from datetime import date as _date

    replay_dates = [_date(2026, 11, 23), _date(2026, 11, 20)]
    monkeypatch.setattr(
        orch_mod, "due_backlog_dates",
        lambda conn, dataset, adjust, now, *, limit=10: list(replay_dates),
    )
    code = "600036"
    runner = FakeRunner(REGISTRY["a_stock"], [code], {"hfq": [_bar(code)]})
    conn = FakeConn()
    now = datetime(2026, 11, 24, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    seen: list = []

    def fake_run_wave(name: str, adjust: str, **kwargs: object) -> object:
        seen.append(kwargs.get("trade_date"))
        return orch_mod.WaveResult(
            dataset=name, adjust=adjust, trade_date=kwargs["trade_date"],  # type: ignore[arg-type]
            wave=2, ok=True,
        )

    monkeypatch.setattr(orch, "run_wave", fake_run_wave)
    # 库内覆盖未达标 → 必须按 backlog 日期重放（若达标会被对账逻辑直接清理）
    monkeypatch.setattr(orch, "_db_coverage", lambda *a, **kw: 0.0)
    outcomes = orch.run_backlog(now=now)
    # a_stock 有 bfq/hfq 两个口径：每个口径都应按 backlog 日期重放
    assert seen == replay_dates * 2
    assert len(outcomes) == len(replay_dates) * 2

def test_run_backlog_clears_stale_entries_without_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """库内覆盖已达标的历史 backlog：直接清理，不再发慢请求。"""
    from datetime import date as _date

    backlog_date = _date(2026, 11, 23)
    monkeypatch.setattr(
        orch_mod, "due_backlog_dates",
        lambda conn, dataset, adjust, now, *, limit=10: [backlog_date],
    )
    cleared: list = []
    monkeypatch.setattr(
        orch_mod, "clear_backlog",
        lambda conn, dataset, trade_date, adjust, symbols=None: cleared.append(
            (dataset, trade_date, adjust)
        ) or 1,
    )
    code = "600036"
    runner = FakeRunner(REGISTRY["a_stock"], [code], {"hfq": [_bar(code)]})
    conn = FakeConn()
    now = datetime(2026, 11, 24, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    monkeypatch.setattr(orch, "_db_coverage", lambda *a, **kw: 1.0)
    called: list = []
    monkeypatch.setattr(orch, "run_wave", lambda *a, **kw: called.append(kw) or orch_mod.WaveResult(
        dataset="a_stock", adjust="hfq", trade_date=backlog_date, ok=True
    ))
    orch.run_backlog(now=now)
    assert called == [], "达标的历史 backlog 不应再发起抓取波次"
    assert cleared, "应清理达标 backlog"


def test_run_wave_skips_empty_universe_for_bar_dataset(monkeypatch: pytest.MonkeyPatch) -> None:
    """主表为空（如 etf/hk_stock 未初始化）时跳过波次，不写入 0% catching_up 记录。"""
    rec = _patch(monkeypatch)
    runner = FakeRunner(REGISTRY["etf"], [], {})
    conn = FakeConn(fetchone_queue=[None])
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)

    result = orch.run_wave("etf", "bfq", trade_date=D2, now=now)
    assert result.skipped is True
    assert result.skip_reason == "empty_universe"
    assert runner.fetch_calls == []
    assert [name for name, _ in rec.calls] == []


def test_run_wave_fund_nav_uses_full_table_coverage_when_master_smaller_than_expected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fund_nav 分母取全表上一交易日（如 19957）而 bp_fund_master 缺场外基金时，分子按全表统计避免恒算 0%。"""
    from bp_etl.adapters.base import NavRow

    rec = _patch(monkeypatch)
    monkeypatch.setattr(orch_mod, "write_navs", lambda conn, rows: len(rows))

    class _NavRunner:
        spec = REGISTRY["fund_nav"]

        def universe(self, conn: object) -> list[str]:
            return []

        def expected_count(self, conn: object, trade_date: date) -> int:
            return 100

        def fetch(self, adjust: str, codes: list[str], trade_date: date, channels: object) -> list:
            return [NavRow(f"{i:06d}", D2, 1.0, 1.0, "em_rankhandler") for i in range(95)]

    conn = FakeConn(fetchone_queue=[None])
    now = datetime(2026, 11, 23, 21, 0, tzinfo=CN)
    orch = Orchestrator(
        _config(),
        runners={"fund_nav": _NavRunner()},
        conn_factory=lambda: conn,
        channel_manager=ChannelManager(_config()),
        now_fn=lambda: now,
        sleep_fn=lambda seconds: None,
    )
    monkeypatch.setattr(orch, "_try_lock", lambda c, d: True)
    monkeypatch.setattr(orch, "_unlock", lambda c, d: None)
    seen_cov: dict = {}

    def _fake_cov(c, spec, td, adjust, expected, codes=None):
        seen_cov["expected"] = expected
        seen_cov["codes"] = codes
        return 0.95

    monkeypatch.setattr(orch, "_db_coverage", _fake_cov)
    monkeypatch.setattr(orch, "_db_present_symbols", lambda *a, **kw: set())

    result = orch.run_wave("fund_nav", "nav", trade_date=D2, now=now)
    assert result.ok is True
    assert result.coverage == pytest.approx(0.95)
    assert seen_cov == {"expected": 100, "codes": None}
    assert "upsert_dataset_state" in [name for name, _ in rec.calls]


def test_incomplete_wave_clears_already_filled_symbols_from_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部分补齐但未达标时，应删除已补齐标的的旧 backlog 行，防止过期 next_retry_at 触发每分钟空转。"""
    rec = _patch(monkeypatch)
    codes = ["600000", "600001", "600002", "600003"]
    runner = FakeRunner(REGISTRY["a_stock"], codes, {"hfq": [_bar("600000"), _bar("600001")]})
    conn = FakeConn(fetchone_queue=[None])
    now = datetime(2026, 11, 23, 16, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)

    result = orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    assert result.ok is False
    clear_calls = [k for name, (_a, k) in rec.calls if name == "clear_backlog"]
    assert clear_calls and clear_calls[0]["symbols"] == ["600000", "600001"]
    upsert_calls = [k for name, (_a, k) in rec.calls if name == "upsert_backlog"]
    assert upsert_calls and upsert_calls[0]["symbols"] == ["600002", "600003"]


def test_run_backlog_reconcile_advances_dataset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_backlog 对账达标清理 backlog 时应同步推进 bp_etl_dataset_state。"""
    rec = _patch(monkeypatch)
    monkeypatch.setattr(orch_mod, "due_backlog_dates", lambda *a, **kw: [D2])
    monkeypatch.setattr(orch_mod, "prune_backlog_symbols", lambda *a, **kw: 0)
    runner = FakeRunner(REGISTRY["a_stock"], ["600036"], {"hfq": [_bar("600036")]})
    conn = FakeConn()
    now = datetime(2026, 11, 24, 9, 0, tzinfo=CN)
    orch = _orchestrator(conn, runner, now=now)
    monkeypatch.setattr(orch, "_db_coverage", lambda *a, **kw: 1.0)

    orch.run_backlog(now=now)
    state_calls = [args for name, (args, _kw) in rec.calls if name == "upsert_dataset_state"]
    assert state_calls and state_calls[0][1] == "a_stock" and state_calls[0][3] == D2


def test_source_health_is_isolated_per_dataset_across_waves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：a_stock 使用的 sina_kline/tencent_qt 不得串写到后续 fund_nav/legacy_index 名下。"""
    rec = _patch(monkeypatch)
    now = datetime(2026, 11, 23, 21, 0, tzinfo=CN)

    class _ChannelUsingRunner(FakeRunner):
        def __init__(self, spec, codes, bars_by_adjust, source_to_hit: str | None) -> None:
            super().__init__(spec, codes, bars_by_adjust)
            self._source_to_hit = source_to_hit

        def fetch(self, adjust, codes, trade_date, channels):
            if self._source_to_hit:
                ch = channels.spawn(self._source_to_hit)
                ch.metrics.record(ok=True, latency_s=0.02)
            return super().fetch(adjust, codes, trade_date, channels)

    a_runner = _ChannelUsingRunner(
        REGISTRY["a_stock"], ["600036"], {"bfq": [_bar("600036", adjust="bfq")], "hfq": [_bar("600036")]},
        "sina_kline",
    )
    legacy_runner = _ChannelUsingRunner(
        REGISTRY["legacy_index"], ["000300"], {"hfq": [_bar("000300")]},
        None,  # legacy_index 走旧 bp_ingest，不使用 ChannelManager
    )
    conn = FakeConn(fetchone_queue=[None, None, None])
    orch = Orchestrator(
        _config(),
        runners={"a_stock": a_runner, "legacy_index": legacy_runner},
        conn_factory=lambda: conn,
        channel_manager=ChannelManager(_config()),
        now_fn=lambda: now,
        sleep_fn=lambda seconds: None,
    )
    monkeypatch.setattr(orch, "_try_lock", lambda c, d: True)
    monkeypatch.setattr(orch, "_unlock", lambda c, d: None)
    monkeypatch.setattr(orch, "_db_coverage", lambda *a, **kw: 1.0)
    monkeypatch.setattr(orch, "_db_present_symbols", lambda *a, **kw: {"600036", "000300"})

    orch.run_wave("a_stock", "bfq", trade_date=D2, now=now)
    orch.run_wave("a_stock", "hfq", trade_date=D2, now=now)
    orch.run_wave("legacy_index", "hfq", trade_date=D2, now=now)

    health_calls = [kw for name, (_a, kw) in rec.calls if name == "record_source_health"]
    # a_stock 跑了两波（bfq+hfq），同日累计 attempts=2；legacy_index 未用 ChannelManager，记录 0 条
    assert [c["dataset"] for c in health_calls] == ["a_stock", "a_stock"]
    assert health_calls[0]["source"] == "sina_kline" and health_calls[0]["snapshot"]["attempts"] == 1
    assert health_calls[1]["source"] == "sina_kline" and health_calls[1]["snapshot"]["attempts"] == 2