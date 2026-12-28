"""End-to-end tests for the remote-first `bp` Agent CLI."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from bp_cli import client as cli_client, config as cli_config, main as cli_main


def _mock_transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    transport = _mock_transport(handler)
    orig_cls = cli_client.BpClient

    def _factory(base_url: str, *, timeout_sec: float = 30.0, **_kw):
        return orig_cls(base_url, timeout_sec=timeout_sec, transport=transport)

    monkeypatch.setattr(cli_main, "BpClient", _factory)


def test_config_set_url_and_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("BP_CLI_CONFIG", str(cfg_file))
    monkeypatch.delenv("BP_API_URL", raising=False)

    assert cli_main.main(["config", "set-url", "http://192.168.1.50:8000/"]) == 0
    out = capsys.readouterr().out
    assert "http://192.168.1.50:8000" in out
    assert cli_config.resolve_api_url() == ("http://192.168.1.50:8000", f"config:{cfg_file}")

    monkeypatch.setenv("BP_API_URL", "http://10.0.0.8:8000")
    assert cli_config.resolve_api_url()[0] == "http://10.0.0.8:8000"
    assert cli_config.resolve_api_url("http://127.0.0.1:9000")[0] == "http://127.0.0.1:9000"

    # Reject URL with path or credentials
    assert cli_main.main(["config", "set-url", "http://192.168.1.50:8000/api"]) == 2
    assert "Error:" in capsys.readouterr().err


def test_global_flags_work_before_and_after_subcommand(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert "authorization" not in {k.lower() for k in request.headers}
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "single_user_mode": True,
                "freshness": {"data": [{"dataset": "a_stock", "status": "ok", "as_of": "2026-12-25"}]},
                "capabilities": {"methods": ["all_risk_parity"]},
            },
        )

    _patch_client(monkeypatch, handler)
    assert cli_main.main(["--api-url", "http://nas.local:8000", "--format", "json", "doctor"]) == 0
    data1 = json.loads(capsys.readouterr().out)
    assert data1["single_user_mode"] is True

    assert cli_main.main(["doctor", "--api-url", "http://nas2.local:8000", "--format", "concise"]) == 0
    out2 = capsys.readouterr().out
    assert "single-user (no auth)" in out2
    assert seen_urls[0].startswith("http://nas.local:8000/api/cli/doctor")
    assert seen_urls[1].startswith("http://nas2.local:8000/api/cli/doctor")


def test_asset_quotes_truncation_and_out_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "asset": {"code": "510300", "kind": "etf", "name": "沪深300ETF", "source": "etf_em"},
                "adjust": "hfq",
                "total_rows": 400,
                "returned": 2,
                "truncated": True,
                "rows": [
                    {"trade_date": "2026-12-24", "close": 4.02, "open": 4.0, "high": 4.03, "low": 3.99, "volume": 100},
                    {"trade_date": "2026-12-25", "close": 4.04, "open": 4.02, "high": 4.05, "low": 4.0, "volume": 120},
                ],
            },
        )

    _patch_client(monkeypatch, handler)
    # qfq blocked client-side with Exit 2
    assert cli_main.main(["asset", "quotes", "510300", "--adjust", "qfq"]) == 2
    assert "qfq" in capsys.readouterr().err

    assert cli_main.main(["asset", "quotes", "510300", "--kind", "etf"]) == 0
    out = capsys.readouterr().out
    assert "[Truncated:" in out
    assert "--from YYYY-MM-DD" in out

    out_file = tmp_path / "quotes.json"
    assert cli_main.main(["asset", "quotes", "510300", "--out", str(out_file)]) == 0
    sink_out = capsys.readouterr().out
    assert str(out_file.resolve()) in sink_out
    assert json.loads(out_file.read_text(encoding="utf-8"))["total_rows"] == 400


def test_portfolio_ambiguous_name_returns_exit_2(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "portfolios": [
                    {"portfolio_id": 2, "name": "全天候核心", "status": "done", "data_as_of_date": "2026-12-25"},
                    {"portfolio_id": 9, "name": "全天候增强", "status": "done", "data_as_of_date": "2026-12-25"},
                ]
            },
        )

    _patch_client(monkeypatch, handler)
    assert cli_main.main(["portfolio", "context", "全天候"]) == 2
    err = capsys.readouterr().err
    assert "#2" in err and "#9" in err
    assert "bp portfolio context 2" in err


def test_portfolio_spec_poka_yoke_and_create_wait(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    bad_spec = tmp_path / "bad.json"
    bad_spec.write_text(
        json.dumps({"name": "坏单位测试", "risk_free_rate": 1.5, "assets": [{"symbol": "510300", "source": "etf_em"}]}),
        encoding="utf-8",
    )
    assert cli_main.main(["portfolio", "create", "--spec-file", str(bad_spec), "--dry-run"]) == 2
    assert "0.015" in capsys.readouterr().err

    bad_max_w = tmp_path / "bad_w.json"
    bad_max_w.write_text(
        json.dumps({"name": "坏权重测试", "max_weight_pct": 0.35, "assets": [{"symbol": "510300", "source": "etf_em"}]}),
        encoding="utf-8",
    )
    assert cli_main.main(["portfolio", "create", "--spec-file", str(bad_max_w), "--dry-run"]) == 2
    assert "35" in capsys.readouterr().err

    good_spec = tmp_path / "good.json"
    good_spec.write_text(
        json.dumps(
            {
                "name": "测试组合",
                "risk_free_rate": 0.015,
                "max_weight_pct": 40,
                "assets": [{"symbol": "510300", "source": "etf_em", "quadrant": "overheat"}],
            }
        ),
        encoding="utf-8",
    )
    assert cli_main.main(["portfolio", "create", "--spec-file", str(good_spec), "--dry-run"]) == 0
    assert "[DRY-RUN]" in capsys.readouterr().out

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/portfolios" and request.method == "POST":
            return httpx.Response(200, json={"portfolio_id": 15, "task_id": "t-1", "status": "running"})
        if request.url.path == "/api/tasks/t-1":
            return httpx.Response(200, json={"status": "success", "message": "done"})
        if request.url.path == "/api/cli/portfolios/15/context":
            return httpx.Response(
                200,
                json={
                    "portfolio": {"portfolio_id": 15, "name": "测试组合", "status": "done", "method": "all_risk_parity", "risk_free_rate": 0.015, "data_as_of_date": "2026-12-25"},
                    "metrics": {"cagr": 0.1, "sharpe": 1.3, "max_drawdown": -0.05},
                    "benchmark_metrics": {"cagr": 0.04},
                    "allocation": {"ready": True, "basis": "last_rebalance", "allocation_date": "2026-12-18", "data_as_of_date": "2026-12-25", "weight_sum": 1.0, "weights": [{"asset_key": "510300@etf_em", "name": "沪深300ETF", "weight_pct": 100.0}]},
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    _patch_client(monkeypatch, handler)
    assert cli_main.main(["portfolio", "create", "--spec-file", str(good_spec), "--wait"]) == 0
    out = capsys.readouterr().out
    assert "Portfolio #15" in out
    assert calls == [
        "POST /api/portfolios",
        "GET /api/tasks/t-1",
        "GET /api/cli/portfolios/15/context",
    ]


def test_connect_error_prints_actionable_lan_hint(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _patch_client(monkeypatch, handler)
    assert cli_main.main(["doctor", "--api-url", "http://192.168.1.99:8000"]) == 1
    err = capsys.readouterr().err
    assert "BP_API_BIND_IP=0.0.0.0" in err
    assert "BP_SINGLE_USER_MODE=true" in err
