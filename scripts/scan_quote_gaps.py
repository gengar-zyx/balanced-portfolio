#!/usr/bin/env python3
"""清洗行情全池/单标的缺口与跳变扫描脚本（只读，不修改数据库）。

用法:
  # 1. 全池扫描（全部可选旧链回测资产 × 全历史，156 日滚动窗缺口分布）
  python scripts/scan_quote_gaps.py
  python scripts/scan_quote_gaps.py --json --only-issues

  # 2. 单标的区间逐日缺口明细与回补验收断言
  python scripts/scan_quote_gaps.py --symbol 512890 --source etf_em \
      --start 2021-01-01 --end 2022-12-31 --detail
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bp_api.quant.coverage import DEFAULT_MIN_COVERAGE_RATIO  # noqa: E402
from bp_api.quant.gap_audit import audit_series_gaps  # noqa: E402


def _load_calendar(conn: Any) -> list[date]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date FROM bp_trading_calendar"
            " WHERE market = 'CN' AND is_trading ORDER BY cal_date"
        )
        return [r[0] for r in cur.fetchall()]


def _load_targets(
    conn: Any, symbol: str | None, source: str | None
) -> list[tuple[str, str, str, str]]:
    sql = (
        "SELECT symbol, source, COALESCE(adjust, 'bfq'), COALESCE(name, '')"
        " FROM bp_index_config"
        " WHERE is_deleted = 0 AND managed_by IS NULL"
    )
    params: list[Any] = []
    if symbol:
        sql += " AND symbol = %s"
        params.append(symbol)
    else:
        sql += " AND is_selectable = TRUE"
    if source:
        sql += " AND source = %s"
        params.append(source)
    sql += " ORDER BY category, symbol, source"
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        return [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]


def _load_clean_rows(
    conn: Any, symbol: str, source: str, adjust: str
) -> list[tuple[date, float | None, str]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date, close, fill_flag FROM bp_quote_clean"
            " WHERE symbol = %s AND source = %s AND adjust = %s"
            " ORDER BY trade_date",
            (symbol, source, adjust),
        )
        return [(r[0], float(r[1]) if r[1] is not None else None, str(r[2] or "real")) for r in cur.fetchall()]


def scan_pool(
    conn: Any,
    *,
    symbol: str | None = None,
    source: str | None = None,
    start: date | None = None,
    end: date | None = None,
    lookback: int = 156,
    min_coverage_ratio: float = DEFAULT_MIN_COVERAGE_RATIO,
    spike_sigma: float = 5.0,
    include_details: bool = False,
) -> dict[str, Any]:
    calendar = _load_calendar(conn)
    targets = _load_targets(conn, symbol, source)
    items: list[dict[str, Any]] = []
    for sym, src, adjust, name in targets:
        rows = _load_clean_rows(conn, sym, src, adjust)
        audit = audit_series_gaps(
            calendar,
            rows,
            start=start,
            end=end,
            lookback=lookback,
            min_coverage_ratio=min_coverage_ratio,
            spike_sigma=spike_sigma,
            include_details=include_details,
        )
        items.append(
            {
                "asset_key": f"{sym}@{src}",
                "symbol": sym,
                "source": src,
                "adjust": adjust,
                "name": name,
                **audit,
            }
        )
    items.sort(
        key=lambda x: (
            -x["windows_failing_coverage"],
            -x["max_gap_in_window"],
            -x["spike_count"],
            x["asset_key"],
        )
    )
    summary = {
        "total_assets": len(items),
        "assets_with_any_gap": sum(1 for x in items if (x["synthetic_days"] + x["missing_days"]) > 0),
        "assets_with_missing_rows": sum(1 for x in items if x["missing_days"] > 0),
        "assets_failing_window_rule": sum(1 for x in items if x["windows_failing_coverage"] > 0),
        "assets_with_spikes": sum(1 for x in items if x["spike_count"] > 0),
        "lookback": lookback,
        "min_coverage_ratio": min_coverage_ratio,
    }
    return {"summary": summary, "items": items}


def _print_text(report: dict[str, Any], *, only_issues: bool, detail: bool) -> None:
    s = report["summary"]
    print(
        f"扫描标的={s['total_assets']} | 有缺口={s['assets_with_any_gap']} "
        f"| 缺行={s['assets_with_missing_rows']} | 触发>{int((1 - s['min_coverage_ratio']) * 100)}%窗口剔除={s['assets_failing_window_rule']} "
        f"| >5σ尖刺={s['assets_with_spikes']} (lookback={s['lookback']})"
    )
    rows = report["items"]
    if only_issues:
        rows = [
            x
            for x in rows
            if x["synthetic_days"] > 0
            or x["missing_days"] > 0
            or x["windows_failing_coverage"] > 0
            or x["spike_count"] > 0
        ]
    for item in rows:
        print(
            f"  {item['asset_key']:<22} {item['name']:<16} "
            f"real={item['real_days']} interp={item['synthetic_days']} miss={item['missing_days']} "
            f"max_win_gap={item['max_gap_in_window']} fail_win={item['windows_failing_coverage']} "
            f"spikes={item['spike_count']}"
        )
        if detail:
            if item["gap_runs"]:
                print(f"    gap_runs: {item['gap_runs']}")
            if item["spikes"]:
                print(f"    spikes:   {item['spikes'][:5]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scan_quote_gaps")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--source", default=None)
    parser.add_argument("--start", type=date.fromisoformat, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--lookback", type=int, default=156)
    parser.add_argument("--min-coverage", type=float, default=DEFAULT_MIN_COVERAGE_RATIO)
    parser.add_argument("--spike-sigma", type=float, default=5.0)
    parser.add_argument("--detail", action="store_true")
    parser.add_argument("--only-issues", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    from bp_ingest.config import load_config  # noqa: PLC0415
    from bp_ingest.db import connect  # noqa: PLC0415

    with connect(load_config().db) as conn:
        report = scan_pool(
            conn,
            symbol=args.symbol,
            source=args.source,
            start=args.start,
            end=args.end,
            lookback=args.lookback,
            min_coverage_ratio=args.min_coverage,
            spike_sigma=args.spike_sigma,
            include_details=args.detail,
        )
    if args.as_json:
        if args.only_issues:
            report["items"] = [
                x
                for x in report["items"]
                if x["synthetic_days"] > 0
                or x["missing_days"] > 0
                or x["windows_failing_coverage"] > 0
                or x["spike_count"] > 0
            ]
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_text(report, only_issues=args.only_issues, detail=args.detail)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
