"""High-signal stdout formatters (`concise` / `detailed` / `json`) and `--out` sink."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable


def _fmt_pct(value: Any, *, multiply_100: bool = False, digits: int = 2) -> str:
    if value is None:
        return "N/A"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if multiply_100:
        num *= 100.0
    return f"{num:.{digits}f}%"


def _fmt_num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def emit_output(
    data: Any,
    *,
    fmt: str,
    out_path: str | None,
    concise_fn: Callable[[Any], str],
    detailed_fn: Callable[[Any], str] | None = None,
    summary_hint: str = "",
) -> None:
    """Write output cleanly to stdout (no ANSI codes) or dump full JSON to `--out`."""
    if out_path:
        target = Path(out_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        lines = [f"Saved full JSON output to: {target}"]
        if summary_hint:
            lines.append(summary_hint)
        print("\n".join(lines))
        return

    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if fmt == "detailed" and detailed_fn is not None:
        print(detailed_fn(data))
        return
    print(concise_fn(data))


def render_doctor(data: dict[str, Any], *, api_url: str, detailed: bool = False) -> str:
    fresh = data.get("freshness") or {}
    rows = fresh.get("data") or []
    lines = [
        f"Status: {data.get('status')} | API: {api_url} | Auth: {'single-user (no auth)' if data.get('single_user_mode') else 'bearer/session'}",
    ]
    if rows:
        lines.append("Data Freshness:")
        for item in rows:
            key = item.get("dataset") or item.get("key") or ""
            status = item.get("status") or "unknown"
            as_of = item.get("as_of") or "N/A"
            lag = item.get("lag_trading_days")
            lag_txt = f" (lag={lag}d)" if lag not in (None, 0) else ""
            lines.append(f"  - {key:18s} {status:10s} as_of={as_of}{lag_txt}")
    else:
        err = (fresh.get("meta") or {}).get("error")
        lines.append(f"Data Freshness: unavailable{f' ({err})' if err else ''}")

    caps = data.get("capabilities") or {}
    if detailed:
        lines.append("Capabilities:")
        lines.append(f"  - methods: {', '.join(caps.get('methods') or [])}")
        lines.append(f"  - benchmarks: {', '.join(caps.get('benchmarks') or [])}")
        lines.append(f"  - adjust_modes: {', '.join(caps.get('adjust_modes') or [])} (qfq removed)")
        lines.append(f"  - cffex: {', '.join(caps.get('cffex_varieties') or [])} | periods: {', '.join(caps.get('cffex_periods') or [])}")
        lines.append(f"  - units: {json.dumps(caps.get('units') or {}, ensure_ascii=False)}")
    else:
        lines.append("Tip: Run `bp doctor --format detailed` to list all supported methods, benchmarks, and unit rules.")
    return "\n".join(lines)


def render_asset_search(data: dict[str, Any], *, detailed: bool = False) -> str:
    items = data.get("items") or []
    total = int(data.get("total") or len(items))
    q = data.get("query") or ""
    if not items:
        return f"No assets matched {q!r} (kind={data.get('kind')}).\nTip: Try broadening with `--kind all` or searching by code/short name."

    lines = [f"Found {total} match(es) for {q!r} (showing {len(items)}, kind={data.get('kind')}):"]
    for i, item in enumerate(items, 1):
        pool_tag = " [POOL]" if item.get("in_backtest_pool") else ""
        key = item.get("asset_key") or item.get("symbol") or ""
        kind = item.get("kind") or ""
        name = item.get("name") or ""
        extra = ""
        if detailed:
            parts = []
            if item.get("exchange"):
                parts.append(f"ex={item['exchange']}")
            if item.get("tracked_index"):
                parts.append(f"idx={item['tracked_index']}")
            if item.get("last_date"):
                parts.append(f"last={item['last_date']}")
            if item.get("category"):
                parts.append(f"cat={item['category']}")
            extra = f" | {' '.join(parts)}" if parts else ""
        lines.append(f"  {i:2d}. {key:18s} [{kind}]{pool_tag} {name}{extra}")
    if data.get("truncated"):
        lines.append(
            f"[Truncated: showing {len(items)} of {total}]\n"
            f"Next: Narrow with `--kind pool|stock|etf|fund|index` or raise `--limit 50`."
        )
    return "\n".join(lines)


def render_quotes(data: dict[str, Any], *, detailed: bool = False) -> str:
    asset = data.get("asset") or {}
    rows = data.get("rows") or []
    total = int(data.get("total_rows") or len(rows))
    is_fund = asset.get("kind") == "fund"
    lines = [
        f"Asset: {asset.get('code')} {asset.get('name') or ''} "
        f"(kind={asset.get('kind')}, adjust={data.get('adjust')}, source={asset.get('source') or 'N/A'})",
    ]
    if not rows:
        return "\n".join(lines + ["No rows returned."])

    display_rows = rows if detailed else rows[-15:]
    if is_fund:
        lines.append("  date        unit_nav   acc_nav   daily_pct")
        for r in display_rows:
            lines.append(
                f"  {r.get('trade_date')}  {_fmt_num(r.get('unit_nav'), 4):>9s}  "
                f"{_fmt_num(r.get('acc_nav'), 4):>8s}  {_fmt_pct(r.get('daily_growth_pct')):>9s}"
            )
    else:
        lines.append("  date        close      open       high       low        volume")
        for r in display_rows:
            lines.append(
                f"  {r.get('trade_date')}  {_fmt_num(r.get('close'), 3):>9s}  "
                f"{_fmt_num(r.get('open'), 3):>9s}  {_fmt_num(r.get('high'), 3):>9s}  "
                f"{_fmt_num(r.get('low'), 3):>9s}  {_fmt_num(r.get('volume'), 0):>10s}"
            )

    if len(display_rows) < len(rows) or data.get("truncated"):
        first_d = rows[0].get("trade_date")
        last_d = rows[-1].get("trade_date")
        lines.append(
            f"[Truncated: printed {len(display_rows)} of {total} total rows (fetched window {first_d}..{last_d})]\n"
            f"Next: Narrow with `--from YYYY-MM-DD --to YYYY-MM-DD`, inspect all with `--format detailed`, "
            f"or export via `--out /tmp/{asset.get('code')}.json`."
        )
    return "\n".join(lines)


def render_risk(data: dict[str, Any]) -> str:
    if data.get("kind") == "fund":
        lines = [
            f"Fund: {data.get('code')} {data.get('name') or ''} "
            f"({data.get('fund_type') or 'N/A'}, status={data.get('status')})"
        ]
        if data.get("tracking"):
            lines.append(f"Tracking: {json.dumps(data['tracking'], ensure_ascii=False)}")
        if data.get("risk"):
            lines.append(f"Risk: {json.dumps(data['risk'], ensure_ascii=False)}")
        if data.get("performance"):
            lines.append(f"Performance: {json.dumps(data['performance'], ensure_ascii=False)}")
        return "\n".join(lines)

    lines = [
        f"Asset: {data.get('canonical') or data.get('code')} {data.get('name') or ''} "
        f"(kind={data.get('kind')}, basis={data.get('basis')}, status={data.get('status')})",
        f"  Vol (1Y ann.): {_fmt_pct(data.get('vol_1y'))} (n={data.get('vol_n')}) | "
        f"Beta vs {data.get('benchmark_name') or data.get('benchmark')}: {_fmt_num(data.get('beta'), 3)} (n={data.get('beta_n')})",
        f"  As of: {data.get('as_of')} | Benchmark as of: {data.get('benchmark_as_of')}",
    ]
    if data.get("short_sample"):
        lines.append("  Note: short_sample=true (样本不足目标交易日数)")
    return "\n".join(lines)


def render_portfolio_list(data: Any) -> str:
    items = data.get("portfolios") if isinstance(data, dict) else data
    items = items or []
    if not items:
        return "No portfolios found.\nTip: Create one with `bp portfolio create --spec-file <ABS_PATH>`."
    lines = [f"Portfolios ({len(items)}):"]
    for p in items:
        demo = " [DEMO]" if p.get("is_demo") else ""
        lines.append(
            f"  - #{p.get('portfolio_id'):<4} {p.get('name')}{demo} | "
            f"status={p.get('status')} | method={p.get('method')} | as_of={p.get('data_as_of_date') or 'N/A'}"
        )
    lines.append("Tip: Inspect details with `bp portfolio context <id>`.")
    return "\n".join(lines)


def render_portfolio_context(data: dict[str, Any], *, detailed: bool = False) -> str:
    p = data.get("portfolio") or {}
    m = data.get("metrics") or {}
    bm = data.get("benchmark_metrics") or {}
    alloc = data.get("allocation") or {}
    lines = [
        f"Portfolio #{p.get('portfolio_id')}: {p.get('name')} "
        f"(status={p.get('status')}, method={data.get('result_method') or p.get('method')}, "
        f"benchmark={data.get('result_benchmark') or p.get('benchmark')})",
        f"  Effective: {p.get('effective_start_date') or 'N/A'} .. {p.get('data_as_of_date') or 'N/A'} | "
        f"rf={_fmt_pct(p.get('risk_free_rate'), multiply_100=True)} | "
        f"lookback={p.get('lookback_window')} | band={_fmt_pct(p.get('rebalance_band'), multiply_100=True)}",
    ]
    if m:
        lines.append(
            f"Performance: CAGR={_fmt_pct(m.get('cagr'), multiply_100=True)} "
            f"(bench {_fmt_pct(bm.get('cagr'), multiply_100=True)}) | "
            f"Vol={_fmt_pct(m.get('volatility') or m.get('vol'), multiply_100=True)} | "
            f"Sharpe={_fmt_num(m.get('sharpe'))} | "
            f"MaxDD={_fmt_pct(m.get('max_drawdown'), multiply_100=True)} | "
            f"Calmar={_fmt_num(m.get('calmar'))}"
        )
    lines.append(render_allocation(alloc))
    if detailed and data.get("latest_rebalances"):
        lines.append("Recent Rebalances:")
        for rb in data["latest_rebalances"]:
            lines.append(f"  - {rb.get('trade_date')}: {json.dumps(rb.get('target_weights') or {}, ensure_ascii=False)}")
    lines.append(
        f"Next: `bp portfolio allocation {p.get('portfolio_id')} --basis latest_optimal` | "
        f"`bp portfolio context {p.get('portfolio_id')} --format json`"
    )
    return "\n".join(lines)


def render_allocation(data: dict[str, Any]) -> str:
    if not data.get("ready"):
        return f"Target Allocation: unavailable ({data.get('reason') or 'not ready'})"
    lines = [
        f"Target Allocation (basis={data.get('basis')}, date={data.get('allocation_date')}, "
        f"as_of={data.get('data_as_of_date')}, sum={_fmt_pct(data.get('weight_sum'), multiply_100=True)}):"
    ]
    for w in data.get("weights") or []:
        quad = f" [{w['quadrant']}]" if w.get("quadrant") else ""
        lines.append(f"  - {w.get('asset_key'):22s} {(w.get('name') or ''):16s} {_fmt_pct(w.get('weight_pct')):>8s}{quad}")
    return "\n".join(lines)


def render_macro_rates(data: dict[str, Any], *, detailed: bool = False) -> str:
    if data.get("series") is None:
        cat = data.get("catalog") or []
        lines = [f"Macro Series Catalog ({len(cat)}):"]
        for c in cat:
            val = c.get("latest_value")
            unit = c.get("unit") or ""
            latest = f" latest={val}{unit} ({c.get('latest_date')})" if val is not None else ""
            dtag = " [derived]" if c.get("is_derived") else ""
            lines.append(f"  - {c.get('series_code'):24s}{dtag} {c.get('display_name')}{latest}")
        lines.append("Tip: Query history with `bp macro rates cn_10y_yield --from 2025-01-01`.")
        return "\n".join(lines)

    meta = data.get("meta") or {}
    rows = data.get("rows") or []
    total = int(data.get("total_rows") or len(rows))
    as_of = f" | as_of={data.get('as_of')}" if data.get("as_of") else ""
    lines = [
        f"Macro Series: {data.get('series')} ({meta.get('display_name') or ''}, unit={meta.get('unit') or ''}{as_of})"
    ]
    display_rows = rows if detailed else rows[-15:]
    for r in display_rows:
        lines.append(f"  {r.get('trade_date')}  {r.get('value')} {r.get('unit') or ''}  [{r.get('source') or ''}]")
    if len(display_rows) < len(rows) or data.get("truncated"):
        lines.append(
            f"[Truncated: printed {len(display_rows)} of {total} rows]\n"
            f"Next: Narrow with `--from YYYY-MM-DD --to YYYY-MM-DD` or pass `--format detailed` / `--out <file>`."
        )
    return "\n".join(lines)


def render_cffex_status(data: dict[str, Any], *, detailed: bool = False) -> str:
    spot = data.get("spot") or {}
    stats = data.get("statistics") or {}
    lines = [
        f"CFFEX Status (variety={data.get('variety')}, period={data.get('period')}, "
        f"trade_date={spot.get('trade_date') or spot.get('date') or 'N/A'})"
    ]
    items = spot.get("items") or spot.get("contracts") or spot.get("rows") or []
    if items:
        for item in (items if detailed else items[:12]):
            lines.append("  - " + json.dumps(item, ensure_ascii=False))
    elif spot:
        lines.append("  Spot: " + json.dumps(spot, ensure_ascii=False)[:600])
    if stats:
        stat_text = json.dumps(stats, ensure_ascii=False)
        lines.append(f"  Stats: {stat_text if detailed else stat_text[:600]}")
    return "\n".join(lines)


def render_valuation_overview(data: dict[str, Any], *, detailed: bool = False) -> str:
    mvi = data.get("mvi") or data.get("published_mvi") or {}
    lines = ["Valuation Overview:"]
    if mvi:
        latest = mvi.get("latest") if isinstance(mvi, dict) and "latest" in mvi else mvi
        lines.append("  MVI: " + json.dumps(latest, ensure_ascii=False)[:400])
    summary = data.get("overview") or data.get("indices") or data
    if detailed:
        lines.append(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        text = json.dumps(summary, ensure_ascii=False)
        if len(text) > 1200:
            lines.append(text[:1200] + "\n[Truncated: use `--format detailed` or `--out <file>` for full overview]")
        else:
            lines.append(text)
    return "\n".join(lines)


def render_generic(data: Any, *, title: str = "", detailed: bool = False, max_chars: int = 2400) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2 if detailed else None)
    prefix = f"{title}\n" if title else ""
    if not detailed and len(text) > max_chars:
        return (
            prefix
            + text[:max_chars]
            + f"\n[Truncated at {max_chars} of {len(text)} chars]\n"
            + "Next: Use `--format detailed` or `--out /tmp/output.json`."
        )
    return prefix + text
