"""Regression tests for `/api/cli/*` aggregation endpoints."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt

from fastapi.testclient import TestClient
import pytest

from bp_api import auth, cli_api, main as api_main


class _FakeCur:
    def __init__(self, conn: "_FakeConn") -> None:
        self._conn = conn
        self._one = None
        self._all: list[tuple] = []
        self.description = None

    def __enter__(self) -> "_FakeCur":
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        self._conn.queries.append((sql, params))
        norm = " ".join(sql.split())
        if norm.startswith("SELECT to_regclass"):
            target = params[0]
            self._one = (target,) if target in self._conn.existing_tables else (None,)
        elif "FROM bp_index_master" in norm:
            self._all = list(self._conn.index_rows)
        elif "GROUP BY source ORDER BY" in norm:
            self._one = self._conn.best_source
        elif "ORDER BY trade_date DESC LIMIT" in norm and "bp_etf_quote_daily" in norm:
            self._all = list(self._conn.quote_rows)
        elif "SELECT count(*) FROM bp_fund_nav_daily" in norm:
            self._one = (len(self._conn.fund_rows),)
        elif "FROM bp_fund_nav_daily" in norm:
            self._all = list(self._conn.fund_rows)
        elif "SELECT name FROM bp_fund_master" in norm:
            self._one = ("示例基金",)
        elif "FROM bp_macro_catalog c" in norm:
            self._all = list(self._conn.macro_catalog)
        elif "SELECT display_name, unit, frequency" in norm:
            self._one = ("中国10Y国债收益率", "%", "daily", "cn", False)
        elif norm.startswith("SELECT count(*) FROM ads.macro_"):
            self._one = (self._conn.macro_total,)
        elif "FROM ads.macro_" in norm:
            self._all = list(self._conn.macro_rows)
        else:
            self._one = None
            self._all = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _FakeConn:
    def __init__(self) -> None:
        self.queries: list[tuple[str, object]] = []
        self.existing_tables: set[str] = {
            "public.bp_index_master",
            "public.bp_etf_quote_daily",
            "public.bp_fund_nav_daily",
            "public.bp_fund_master",
            "public.bp_macro_catalog",
            "ads.macro_history",
            "ads.macro_latest",
        }
        self.index_rows: list[tuple] = []
        self.best_source = ("etf_em", 250, dt.date(2026, 12, 25))
        self.quote_rows: list[tuple] = [
            (dt.date(2026, 12, 25), 4.02, 4.05, 4.00, 4.04, 100000, 404000, 0.5, "etf_em"),
            (dt.date(2026, 12, 24), 4.00, 4.03, 3.99, 4.02, 95000, 381000, 0.2, "etf_em"),
        ]
        self.fund_rows: list[tuple] = [
            (dt.date(2026, 12, 25), 1.2345, 2.3456, 0.52, "em_rankhandler"),
        ]
        self.macro_catalog: list[tuple] = [
            ("cn_10y_yield", "中国10Y国债收益率", "%", "daily", False, dt.date(2026, 12, 25), 1.72, "cn"),
        ]
        self.macro_total = 300
        self.macro_rows: list[tuple] = [
            (dt.date(2026, 12, 25), 1.72, "%", "cn", dt.datetime(2026, 12, 25, 18, 0, tzinfo=dt.timezone.utc)),
        ]

    def cursor(self) -> _FakeCur:
        return _FakeCur(self)

    def rollback(self) -> None:
        pass


def _patch_conn(monkeypatch: pytest.MonkeyPatch, conn: _FakeConn) -> None:
    @contextmanager
    def _get_conn():
        yield conn

    monkeypatch.setattr(cli_api.db, "get_conn", _get_conn)


def test_cli_doctor_zero_auth_in_single_user_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(
        auth,
        "get_user_by_email",
        lambda email: auth.UserContext(1, email, "admin", True, True),
    )
    conn = _FakeConn()
    _patch_conn(monkeypatch, conn)
    monkeypatch.setattr(
        cli_api.freshness,
        "load_payload_cached",
        lambda _conn: {"data": [{"dataset": "a_stock", "status": "ok", "as_of": "2026-12-25"}], "meta": {}},
    )

    client = TestClient(api_main.app)
    res = client.get("/api/cli/doctor")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["single_user_mode"] is True
    assert "qfq" in body["capabilities"]["deprecated_adjust_modes"]
    assert body["freshness"]["data"][0]["as_of"] == "2026-12-25"


def test_cli_doctor_requires_auth_when_single_user_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "false")
    client = TestClient(api_main.app)
    res = client.get("/api/cli/doctor")
    assert res.status_code == 401


def test_cli_assets_search_combines_pool_index_and_securities(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(auth, "get_user_by_email", lambda e: auth.UserContext(1, e, "admin", True, True))
    conn = _FakeConn()
    conn.index_rows = [("000300", "沪深300", "CN", "broad")]
    _patch_conn(monkeypatch, conn)
    monkeypatch.setattr(
        cli_api.repo,
        "list_assets",
        lambda _conn: [{"symbol": "510300", "source": "etf_em", "name": "沪深300ETF", "category": "etf", "currency": "CNY"}],
    )
    monkeypatch.setattr(
        cli_api.securities,
        "search",
        lambda q, limit, offset, universe="all": {
            "items": [{"symbol": "510310", "exchange": "SSE", "vendor_symbol": "sh510310", "name": "沪深300ETF易方达", "category": "etf"}]
        },
    )

    client = TestClient(api_main.app)
    res = client.get("/api/cli/assets/search", params={"q": "沪深300", "kind": "all", "limit": 10})
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 3
    keys = [item["asset_key"] for item in body["items"] if item.get("asset_key")]
    assert "510300@etf_em" in keys
    assert "IDX:000300" in keys


def test_cli_assets_quotes_rejects_qfq_and_reports_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(auth, "get_user_by_email", lambda e: auth.UserContext(1, e, "admin", True, True))
    conn = _FakeConn()
    _patch_conn(monkeypatch, conn)
    monkeypatch.setattr(
        cli_api.quote_store,
        "resolve_codes",
        lambda _c, codes, adjust="hfq": (
            {codes[0]: {"code": "510300", "kind": "etf", "market": "SH", "currency": "CNY", "name": "沪深300ETF", "canonical": "510300.SH"}},
            [],
        ),
    )

    client = TestClient(api_main.app)
    bad = client.get("/api/cli/assets/quotes", params={"symbol": "510300", "adjust": "qfq"})
    assert bad.status_code == 400
    assert "qfq" in bad.json()["detail"]

    ok = client.get("/api/cli/assets/quotes", params={"symbol": "510300", "kind": "etf", "adjust": "hfq", "limit": 2})
    assert ok.status_code == 200
    body = ok.json()
    assert body["total_rows"] == 250
    assert body["returned"] == 2
    assert body["truncated"] is True
    assert body["rows"][0]["trade_date"] == "2026-12-24"
    assert body["rows"][-1]["trade_date"] == "2026-12-25"


def test_cli_macro_rates_catalog_and_pit_as_of(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(auth, "get_user_by_email", lambda e: auth.UserContext(1, e, "admin", True, True))
    conn = _FakeConn()
    _patch_conn(monkeypatch, conn)

    client = TestClient(api_main.app)
    cat = client.get("/api/cli/macro/rates")
    assert cat.status_code == 200
    assert cat.json()["catalog"][0]["series_code"] == "cn_10y_yield"

    hist = client.get("/api/cli/macro/rates", params={"series": "cn_10y_yield", "as_of": "2026-12-25", "limit": 10})
    assert hist.status_code == 200
    body = hist.json()
    assert body["series"] == "cn_10y_yield"
    assert body["truncated"] is True
    assert any("ads.macro_as_of" in sql for sql, _ in conn.queries)


def test_cli_portfolio_context_and_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(auth, "get_user_by_email", lambda e: auth.UserContext(1, e, "admin", True, True))
    conn = _FakeConn()
    _patch_conn(monkeypatch, conn)
    monkeypatch.setattr(cli_api.repo, "can_view_portfolio", lambda *_a: True)
    monkeypatch.setattr(
        cli_api.repo,
        "get_portfolio_dict",
        lambda *_a: {
            "portfolio_id": 2,
            "name": "全天候示例",
            "status": "done",
            "is_demo": True,
            "method": "all_risk_parity",
            "benchmark": "000300",
            "risk_free_rate": 0.015,
            "lookback_window": 126,
            "rebalance_band": 0.05,
            "effective_start_date": dt.date(2020, 1, 2),
            "data_as_of_date": dt.date(2026, 12, 25),
            "result_version": 3,
            "assets": [
                {"symbol": "510300", "source": "etf_em", "display_name": "沪深300ETF", "quadrant": "overheat"},
                {"symbol": "511010", "source": "etf_em", "display_name": "国债ETF", "quadrant": "recession"},
            ],
        },
    )
    monkeypatch.setattr(
        cli_api.repo,
        "get_result",
        lambda *_a, **_kw: {
            "method": "all_risk_parity",
            "benchmark": "000300",
            "metrics": {"cagr": 0.09, "volatility": 0.06, "sharpe": 1.25, "max_drawdown": -0.07, "calmar": 1.29},
            "benchmark_metrics": {"cagr": 0.04},
            "rebalances": [
                {
                    "trade_date": "2026-12-18",
                    "target_weights": {"510300@etf_em": 0.4, "511010@etf_em": 0.6},
                }
            ],
            "optimal_holdings": {
                "as_of_date": "2026-12-25",
                "holdings": [
                    {"key": "510300@etf_em", "name": "沪深300ETF", "weight": 0.35},
                    {"key": "511010@etf_em", "name": "国债ETF", "weight": 0.65},
                ],
            },
        },
    )

    client = TestClient(api_main.app)
    ctx = client.get("/api/cli/portfolios/2/context")
    assert ctx.status_code == 200
    assert ctx.json()["allocation"]["weights"][0]["asset_key"] == "511010@etf_em"

    alloc = client.get("/api/cli/portfolios/2/allocation", params={"basis": "latest_optimal"})
    assert alloc.status_code == 200
    assert alloc.json()["allocation_date"] == "2026-12-25"
    assert alloc.json()["weights"][0]["weight_pct"] == pytest.approx(65.0)


def test_cli_cffex_status(monkeypatch: pytest.MonkeyPatch) -> None:
    from bp_api import cffex

    monkeypatch.setenv("BP_SINGLE_USER_MODE", "true")
    monkeypatch.setattr(auth, "get_user_by_email", lambda e: auth.UserContext(1, e, "admin", True, True))
    monkeypatch.setattr(cffex, "_handle_spot", lambda: {"trade_date": "2026-12-25", "items": [{"variety": "IC"}]})
    monkeypatch.setattr(cffex, "_handle_statistics", lambda variety=None, period="3Y": {"variety": variety, "period": period})

    client = TestClient(api_main.app)
    res = client.get("/api/cli/cffex/status", params={"variety": "IC", "period": "3Y"})
    assert res.status_code == 200
    assert res.json()["spot"]["trade_date"] == "2026-12-25"
    assert res.json()["statistics"]["variety"] == "IC"
