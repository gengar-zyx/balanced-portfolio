"""清洗行情缺口与跳变审计单测（纯函数，不连库）。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from bp_api.quant.gap_audit import audit_series_gaps, detect_return_spikes


def _cal(n: int, start: date = date(2021, 1, 4)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def test_clean_series_passes_all_acceptance_checks() -> None:
    cal = _cal(220)
    rows = [(d, 10.0 * (1.001 ** i), "real") for i, d in enumerate(cal)]
    res = audit_series_gaps(cal, rows, lookback=156)
    assert res["real_days"] == 220
    assert res["synthetic_days"] == 0
    assert res["missing_days"] == 0
    assert res["real_days"] + res["synthetic_days"] + res["missing_days"] == res["total_trading_days"]
    assert res["max_gap_in_window"] == 0
    assert res["windows_with_any_gap"] == 0
    assert res["windows_failing_coverage"] == 0
    assert res["spike_count"] == 0
    assert res["gap_runs"] == []


def test_single_day_interp_gap_triggers_old_rule_but_passes_90pct_rule() -> None:
    cal = _cal(350)
    rows = []
    for i, d in enumerate(cal):
        flag = "interp" if i == 170 else "real"
        rows.append((d, 10.0 + 0.01 * i, flag))
    res = audit_series_gaps(cal, rows, lookback=156, include_details=True)
    assert res["real_days"] == 349
    assert res["synthetic_days"] == 1
    assert res["missing_days"] == 0
    assert res["max_gap_in_window"] == 1
    # 旧口径（100% 满窗）整整 156 个窗口受影响，新口径（90%）0 个窗口被踢出
    assert res["windows_with_any_gap"] == 156
    assert res["windows_failing_coverage"] == 0
    assert res["gap_runs"] == [
        {"start": cal[170].isoformat(), "end": cal[170].isoformat(), "days": 1, "kind": "interp"}
    ]
    assert len(res["gap_dates"]) == 1


def test_prolonged_missing_and_interp_runs_trigger_window_failure() -> None:
    cal = _cal(260)
    rows = []
    for i, d in enumerate(cal):
        if 100 <= i < 110:
            # 10 天完全缺行（如无汇率行被删除）
            continue
        if 110 <= i < 120:
            # 紧接 10 天插值行
            rows.append((d, 10.0, "interp"))
            continue
        rows.append((d, 10.0 + 0.01 * i, "real"))
    res = audit_series_gaps(cal, rows, lookback=156)
    assert res["real_days"] == 240
    assert res["synthetic_days"] == 10
    assert res["missing_days"] == 10
    assert res["max_gap_in_window"] == 20
    assert res["windows_failing_coverage"] > 0
    assert res["worst_window"] is not None
    assert res["worst_window"]["gap_days"] == 20
    assert len(res["gap_runs"]) == 2
    assert res["gap_runs"][0]["kind"] == "missing" and res["gap_runs"][0]["days"] == 10
    assert res["gap_runs"][1]["kind"] == "interp" and res["gap_runs"][1]["days"] == 10


def test_detect_return_spikes_catches_cross_source_seam_jump() -> None:
    cal = _cal(120)
    # 模拟温和波动（±0.5%），第 60 天混入跨源基准（价格直接腰斩 -50%）
    points: list[tuple[date, float]] = []
    price = 10.0
    for i, d in enumerate(cal):
        if i == 60:
            price *= 0.50
        elif i > 0:
            price *= 1.005 if i % 2 == 0 else 0.996
        points.append((d, price))
    spikes = detect_return_spikes(points, sigma_threshold=5.0)
    assert len(spikes) == 1
    assert spikes[0]["trade_date"] == cal[60].isoformat()
    assert spikes[0]["ret"] == pytest.approx(-0.5, abs=1e-4)
    assert abs(spikes[0]["z_score"]) > 5.0
