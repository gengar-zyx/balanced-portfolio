"""清洗行情缺口与跳变审计（纯函数，无 DB 强依赖）。

提供三项可观测能力（供全池扫描脚本、回补验收断言及管理端诊断复用）：
  1. 三分数覆盖率：real_days / synthetic_days (interp) / missing_days，
     严格满足 real_days + synthetic_days + missing_days == 区间内交易日总数；
  2. 滚动窗口（默认 156 日）缺口分布：同时统计旧口径（任意 1 天缺口即剔除）与
     当前口径（覆盖率 < 90% 才剔除）的受影响窗口数及最差窗口；
  3. 孤立单日收益 >5σ 尖刺检测：用于识别跨源复权基准未重锚造成的假跳空。
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Optional, Sequence

import numpy as np

from .coverage import DEFAULT_MIN_COVERAGE_RATIO


def _collapse_gap_runs(gaps: list[dict[str, str]]) -> list[dict[str, Any]]:
    """将逐日缺口按连续索引合并为区间，便于区分单日漏行与多日停牌。"""
    if not gaps:
        return []
    runs: list[dict[str, Any]] = []
    cur_start = gaps[0]["trade_date"]
    cur_end = gaps[0]["trade_date"]
    cur_kind = gaps[0]["kind"]
    cur_idx = int(gaps[0]["_cal_idx"])
    cur_days = 1

    for item in gaps[1:]:
        idx = int(item["_cal_idx"])
        if item["kind"] == cur_kind and idx == cur_idx + 1:
            cur_end = item["trade_date"]
            cur_idx = idx
            cur_days += 1
        else:
            runs.append(
                {"start": cur_start, "end": cur_end, "days": cur_days, "kind": cur_kind}
            )
            cur_start = item["trade_date"]
            cur_end = item["trade_date"]
            cur_kind = item["kind"]
            cur_idx = idx
            cur_days = 1

    runs.append({"start": cur_start, "end": cur_end, "days": cur_days, "kind": cur_kind})
    return runs


def detect_return_spikes(
    real_points: Sequence[tuple[date, float]],
    *,
    sigma_threshold: float = 5.0,
    min_abs_return: float = 0.03,
    min_samples: int = 20,
    max_items: int = 20,
) -> list[dict[str, Any]]:
    """检测相邻真实收盘间的孤立单日收益 >Nσ 尖刺（用于排查跨源假跳空）。"""
    if len(real_points) < min_samples + 1:
        return []
    rets: list[tuple[date, float, float, float]] = []
    for i in range(1, len(real_points)):
        prev_d, prev_c = real_points[i - 1]
        cur_d, cur_c = real_points[i]
        if prev_c <= 0 or cur_c <= 0:
            continue
        r = cur_c / prev_c - 1.0
        if math.isfinite(r):
            rets.append((cur_d, r, prev_c, cur_c))
    if len(rets) < min_samples:
        return []

    arr = np.array([item[1] for item in rets], dtype=float)
    # 用截尾均值/标准差或中位数+MAD 作为稳健尺度，避免单个极大跳空（如 300%）
    # 把样本 std 拉爆从而掩盖自身（masking effect）。
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    robust_sigma = 1.4826 * mad
    sample_sigma = float(np.std(arr, ddof=1))
    sigma = robust_sigma if robust_sigma > 1e-12 else sample_sigma
    if sigma <= 1e-12:
        return []

    spikes: list[dict[str, Any]] = []
    for d, r, prev_c, cur_c in rets:
        z = (r - med) / sigma
        if abs(z) > sigma_threshold and abs(r) >= min_abs_return:
            spikes.append(
                {
                    "trade_date": d.isoformat(),
                    "ret": round(r, 6),
                    "z_score": round(z, 2),
                    "prev_close": round(prev_c, 6),
                    "close": round(cur_c, 6),
                }
            )
    spikes.sort(key=lambda item: (-abs(item["z_score"]), item["trade_date"]))
    return spikes[:max_items]


def audit_series_gaps(
    calendar_days: Sequence[date],
    rows: Sequence[tuple[date, Optional[float], str]],
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
    lookback: int = 156,
    min_coverage_ratio: float = DEFAULT_MIN_COVERAGE_RATIO,
    spike_sigma: float = 5.0,
    include_details: bool = False,
) -> dict[str, Any]:
    """对单只标的的 bp_quote_clean 序列做缺口与窗口覆盖审计。

    参数:
      calendar_days: 升序排列的交易日历（通常取 bp_trading_calendar CN）。
      rows: (trade_date, close, fill_flag) 列表。
      start / end: 审计区间；缺省时取该标的 [首个真实收盘日, 末个真实收盘日]。
    """
    by_date: dict[date, tuple[Optional[float], str]] = {}
    real_dates: list[date] = []
    for d, close, flag in rows:
        c = float(close) if close is not None and math.isfinite(float(close)) else None
        f = str(flag or "real")
        by_date[d] = (c, f)
        if f == "real" and c is not None and c > 0:
            real_dates.append(d)

    if not real_dates:
        return {
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "total_trading_days": 0,
            "real_days": 0,
            "synthetic_days": 0,
            "missing_days": 0,
            "real_ratio": 0.0,
            "lookback": lookback,
            "total_windows": 0,
            "max_gap_in_window": 0,
            "windows_with_any_gap": 0,
            "windows_failing_coverage": 0,
            "worst_window": None,
            "spike_count": 0,
            "spikes": [],
            "gap_runs": [],
            **({"gap_dates": []} if include_details else {}),
        }

    eff_start = start or min(real_dates)
    eff_end = end or max(real_dates)
    cal = [d for d in calendar_days if eff_start <= d <= eff_end]

    real_flags = np.zeros(len(cal), dtype=np.int64)
    real_points: list[tuple[date, float]] = []
    real_days = 0
    synthetic_days = 0
    missing_days = 0
    raw_gaps: list[dict[str, Any]] = []

    for idx, d in enumerate(cal):
        entry = by_date.get(d)
        if entry is not None and entry[1] == "real" and entry[0] is not None and entry[0] > 0:
            real_flags[idx] = 1
            real_days += 1
            real_points.append((d, entry[0]))
        elif entry is not None and entry[1] == "interp":
            synthetic_days += 1
            raw_gaps.append({"trade_date": d.isoformat(), "kind": "interp", "_cal_idx": idx})
        else:
            missing_days += 1
            raw_gaps.append({"trade_date": d.isoformat(), "kind": "missing", "_cal_idx": idx})

    total_days = len(cal)
    total_windows = 0
    max_gap_in_window = 0
    windows_with_any_gap = 0
    windows_failing_coverage = 0
    worst_window: Optional[dict[str, Any]] = None

    if total_days >= lookback and lookback >= 2:
        cum = np.cumsum(real_flags)
        required = math.ceil(lookback * min_coverage_ratio)
        total_windows = total_days - lookback + 1
        for end_i in range(lookback - 1, total_days):
            start_i = end_i - lookback + 1
            real_cnt = int(cum[end_i] - (cum[start_i - 1] if start_i > 0 else 0))
            gap_cnt = lookback - real_cnt
            if gap_cnt > 0:
                windows_with_any_gap += 1
            if real_cnt < required:
                windows_failing_coverage += 1
            if gap_cnt > max_gap_in_window:
                max_gap_in_window = gap_cnt
                worst_window = {
                    "start": cal[start_i].isoformat(),
                    "end": cal[end_i].isoformat(),
                    "real_days": real_cnt,
                    "gap_days": gap_cnt,
                }

    spikes = detect_return_spikes(real_points, sigma_threshold=spike_sigma)
    gap_runs = _collapse_gap_runs(raw_gaps)

    result: dict[str, Any] = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
        "total_trading_days": total_days,
        "real_days": real_days,
        "synthetic_days": synthetic_days,
        "missing_days": missing_days,
        "real_ratio": round(real_days / total_days, 6) if total_days else 0.0,
        "lookback": lookback,
        "total_windows": total_windows,
        "max_gap_in_window": max_gap_in_window,
        "windows_with_any_gap": windows_with_any_gap,
        "windows_failing_coverage": windows_failing_coverage,
        "worst_window": worst_window,
        "spike_count": len(spikes),
        "spikes": spikes,
        "gap_runs": gap_runs,
    }
    if include_details:
        result["gap_dates"] = [
            {"trade_date": g["trade_date"], "kind": g["kind"]} for g in raw_gaps
        ]
    return result
