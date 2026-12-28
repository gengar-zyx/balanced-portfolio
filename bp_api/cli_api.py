"""面向 Agent CLI (`bp`) 的高内聚聚合只读端点。

所有路由均挂 `Depends(auth.require_user)`：
- 当 NAS 启用 `BP_SINGLE_USER_MODE=true` 时自动零鉴权放行（局域网/Tailscale 内直连 FastAPI）；
- 多用户模式下仍保持完整鉴权不降级。

整合了原本分散在 FastAPI 私有 MCP 与上游 Next.js MCP 中的全部高频查询能力：
  - GET /api/cli/doctor                         环境/新鲜度/方法与单位能力一次返回
  - GET /api/cli/assets/search                  回测可选池 + 全市场证券/指数统一检索
  - GET /api/cli/assets/quotes                  单标的历史日线 / 基金净值（单源优先 + 截断）
  - GET /api/cli/assets/risk                    股票/ETF 波动率与 Beta；基金跟踪误差/业绩
  - GET /api/cli/macro/rates                    宏观利率目录、曲线序列与 PIT `as_of` 查询
  - GET /api/cli/portfolios/{id}/context        组合配置 + 回测绩效 + 最新目标持仓一次返回
  - GET /api/cli/portfolios/{id}/allocation     目标配置权重对账口径（小数 + 百分比）
  - GET /api/cli/cffex/status                   CFFEX 最新确认收盘快照 + 历史升贴水分位
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import logging
import math
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query

from . import auth, db, freshness, market_risk, quote_store, repositories as repo, securities
from .quant import risk as risk_quant

logger = logging.getLogger(__name__)

MAX_QUOTE_ROWS = 500
MAX_SEARCH_ROWS = 50


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _table_exists(conn: Any, regclass_name: str) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (regclass_name,))
            row = cur.fetchone()
        return bool(row and row[0] is not None)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return False


def _parse_iso_date(raw: Optional[str], field: str) -> Optional[dt.date]:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(
            400,
            f"参数 {field} 日期格式无效: {text!r}（应为 YYYY-MM-DD）",
        ) from exc


def _parse_as_of_ts(raw: Optional[str]) -> Optional[str]:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        if len(text) == 10:
            d = dt.date.fromisoformat(text)
            return f"{d.isoformat()}T23:59:59+08:00"
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
        return parsed.isoformat()
    except ValueError as exc:
        raise HTTPException(
            400,
            f"参数 as_of 格式无效: {text!r}（应为 YYYY-MM-DD 或 ISO8601）",
        ) from exc


def _decimal_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return format(dec.normalize(), "f")


def _capabilities_payload() -> dict[str, Any]:
    return {
        "methods": list(getattr(repo, "BACKTEST_METHODS", ())),
        "benchmarks": list(getattr(repo, "BENCHMARKS", ())),
        "quadrants": ["overheat", "stagflation", "recovery", "recession"],
        "ratios": ["sharpe", "sortino"],
        "adjust_modes": ["hfq", "bfq"],
        "deprecated_adjust_modes": ["qfq"],
        "otc_engines": {
            "snowball": ["mc"],
            "phoenix": ["mc"],
            "airbag": ["mc", "analytic", "quad"],
            "barrier": ["mc", "analytic", "quad"],
        },
        "valuation_windows": ["1y", "3y", "5y", "10y", "all"],
        "cffex_varieties": ["IF", "IH", "IC", "IM"],
        "cffex_periods": ["3M", "6M", "1Y", "3Y", "5Y"],
        "units": {
            "rates": "decimal (e.g. 0.015 = 1.50%)",
            "max_weight_pct": "percent (e.g. 35 = 35%)",
            "barrier_pct": "percent (e.g. 103 = 103%)",
            "dates": "YYYY-MM-DD",
            "asset_key": "symbol@source",
        },
        "limits": {
            "max_search_rows": MAX_SEARCH_ROWS,
            "max_quote_rows": MAX_QUOTE_ROWS,
        },
    }


def _extract_allocation(
    portfolio: dict[str, Any],
    result: dict[str, Any],
    *,
    basis: Literal["last_rebalance", "latest_optimal"],
    expected_method: Optional[str],
) -> dict[str, Any]:
    selected = result.get("method")
    target_method = expected_method if expected_method is not None else portfolio.get("method")
    if not selected or (target_method and selected != target_method):
        return {
            "ready": False,
            "basis": basis,
            "method": target_method,
            "reason": "所选优化方法尚无结果，请先重算组合",
            "weights": [],
        }
    asset_meta = {
        repo.asset_key(a["symbol"], a["source"]): {
            "name": a.get("display_name") or a["symbol"],
            "quadrant": a.get("quadrant") or "",
        }
        for a in portfolio.get("assets", [])
    }
    if basis == "last_rebalance":
        rebalances = result.get("rebalances") or []
        latest = max(rebalances, key=lambda r: str(r.get("trade_date") or "")) if rebalances else {}
        allocation_date = latest.get("trade_date")
        raw_items = list((latest.get("target_weights") or {}).items())
        weights = [
            {
                "asset_key": key,
                "name": asset_meta.get(key, {}).get("name", key),
                "quadrant": asset_meta.get(key, {}).get("quadrant", ""),
                "weight": _decimal_str(val),
                "weight_pct": round(float(val) * 100.0, 4) if val is not None else None,
            }
            for key, val in raw_items
        ]
    else:
        optimal = result.get("optimal_holdings") or {}
        allocation_date = optimal.get("as_of_date")
        weights = [
            {
                "asset_key": row.get("key", ""),
                "name": row.get("name") or asset_meta.get(row.get("key", ""), {}).get("name", ""),
                "quadrant": asset_meta.get(row.get("key", ""), {}).get("quadrant", ""),
                "weight": _decimal_str(row.get("weight")),
                "weight_pct": (
                    round(float(row["weight"]) * 100.0, 4)
                    if row.get("weight") is not None
                    else None
                ),
            }
            for row in (optimal.get("holdings") or [])
        ]

    weights.sort(key=lambda r: -(r["weight_pct"] or 0.0))
    total_weight = sum(float(r["weight"]) for r in weights if r["weight"] is not None)
    return {
        "ready": bool(allocation_date and weights),
        "portfolio_id": portfolio.get("portfolio_id"),
        "name": portfolio.get("name"),
        "method": selected,
        "basis": basis,
        "allocation_date": str(allocation_date) if allocation_date else None,
        "data_as_of_date": str(portfolio["data_as_of_date"]) if portfolio.get("data_as_of_date") else None,
        "result_version": portfolio.get("result_version"),
        "rebalance_band": _decimal_str(portfolio.get("rebalance_band")),
        "weight_sum": round(total_weight, 6),
        "weights": weights,
    }


def _query_quotes_single_source(
    conn: Any,
    kind: str,
    code: str,
    adjust: str,
    start_date: Optional[dt.date],
    end_date: Optional[dt.date],
    limit: int,
) -> tuple[int, Optional[str], list[dict[str, Any]]]:
    table_map = {
        quote_store.KIND_STOCK: ("bp_stock_quote_daily", "symbol"),
        quote_store.KIND_ETF: ("bp_etf_quote_daily", "etf_code"),
        quote_store.KIND_INDEX: ("bp_index_quote_daily", "symbol"),
    }
    table, col = table_map[kind]
    if not _table_exists(conn, f"public.{table}"):
        return 0, None, []

    where = (
        f" WHERE {col} = %s AND adjust = %s"
        " AND (%s::date IS NULL OR trade_date >= %s)"
        " AND (%s::date IS NULL OR trade_date <= %s)"
    )
    base_params: tuple[Any, ...] = (code, adjust, start_date, start_date, end_date, end_date)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT source, count(*), max(trade_date) FROM {table}{where}"
            " GROUP BY source ORDER BY max(trade_date) DESC, count(*) DESC LIMIT 1",
            base_params,
        )
        best = cur.fetchone()
        if not best:
            return 0, None, []
        chosen_source, total_rows = str(best[0]), int(best[1])
        cur.execute(
            f"SELECT trade_date, open, high, low, close, volume, amount, pct_change, source"
            f" FROM {table}{where} AND source = %s"
            " ORDER BY trade_date DESC LIMIT %s",
            (*base_params, chosen_source, limit),
        )
        raw_rows = list(reversed(cur.fetchall()))
    rows = [
        {
            "trade_date": _json_safe(r[0]),
            "open": _json_safe(r[1]),
            "high": _json_safe(r[2]),
            "low": _json_safe(r[3]),
            "close": _json_safe(r[4]),
            "volume": _json_safe(r[5]),
            "amount": _json_safe(r[6]),
            "pct_change": _json_safe(r[7]),
            "source": str(r[8]),
        }
        for r in raw_rows
    ]
    return total_rows, chosen_source, rows


def _query_fund_nav(
    conn: Any,
    code: str,
    start_date: Optional[dt.date],
    end_date: Optional[dt.date],
    limit: int,
) -> tuple[int, Optional[str], list[dict[str, Any]]]:
    if not _table_exists(conn, "public.bp_fund_nav_daily"):
        return 0, None, []
    where = (
        " WHERE fund_code = %s"
        " AND (%s::date IS NULL OR trade_date >= %s)"
        " AND (%s::date IS NULL OR trade_date <= %s)"
    )
    base_params: tuple[Any, ...] = (code, start_date, start_date, end_date, end_date)
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM bp_fund_nav_daily{where}", base_params)
        total_rows = int((cur.fetchone() or [0])[0] or 0)
        if total_rows == 0:
            return 0, None, []
        cur.execute(
            "SELECT trade_date, unit_nav, acc_nav, daily_growth_pct, source"
            f" FROM bp_fund_nav_daily{where}"
            " ORDER BY trade_date DESC LIMIT %s",
            (*base_params, limit),
        )
        raw_rows = list(reversed(cur.fetchall()))
    source = str(raw_rows[-1][4]) if raw_rows and raw_rows[-1][4] else None
    rows = [
        {
            "trade_date": _json_safe(r[0]),
            "unit_nav": _json_safe(r[1]),
            "acc_nav": _json_safe(r[2]),
            "daily_growth_pct": _json_safe(r[3]),
            "source": str(r[4]) if r[4] else None,
        }
        for r in raw_rows
    ]
    return total_rows, source, rows


def _query_fund_risk(conn: Any, code: str) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": "fund", "code": code, "name": "", "status": "not_found"}
    if _table_exists(conn, "public.bp_fund_master"):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT fund_code, name, fund_type, company_name, established_date"
                " FROM bp_fund_master WHERE fund_code = %s",
                (code,),
            )
            row = cur.fetchone()
        if row:
            out.update(
                {
                    "status": "ok",
                    "name": row[1] or "",
                    "fund_type": row[2] or "",
                    "company_name": row[3] or "",
                    "established_date": _json_safe(row[4]),
                }
            )
    if _table_exists(conn, "public.bp_fund_risk"):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM bp_fund_risk WHERE fund_code = %s ORDER BY 1 DESC LIMIT 1",
                (code,),
            )
            row = cur.fetchone()
            if row and cur.description:
                cols = [d.name for d in cur.description]
                out["risk"] = _json_safe(dict(zip(cols, row)))
                out["status"] = "ok"
    if _table_exists(conn, "ads.fund_tracking_latest"):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM ads.fund_tracking_latest WHERE fund_code = %s LIMIT 1",
                (code,),
            )
            row = cur.fetchone()
            if row and cur.description:
                cols = [d.name for d in cur.description]
                out["tracking"] = _json_safe(dict(zip(cols, row)))
                out["status"] = "ok"
    if _table_exists(conn, "public.bp_fund_performance"):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM bp_fund_performance WHERE fund_code = %s LIMIT 1",
                (code,),
            )
            row = cur.fetchone()
            if row and cur.description:
                cols = [d.name for d in cur.description]
                out["performance"] = _json_safe(dict(zip(cols, row)))
                out["status"] = "ok"
    return out


def register_routes(app: FastAPI) -> None:
    @app.get("/api/cli/doctor")
    def cli_doctor(user: auth.UserContext = Depends(auth.require_user)) -> dict:
        freshness_payload: dict[str, Any]
        try:
            with db.get_conn() as conn:
                freshness_payload = freshness.load_payload_cached(conn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cli doctor 读取新鲜度失败: %s", exc)
            freshness_payload = {"data": [], "meta": {"error": str(exc)}}
        return _json_safe(
            {
                "status": "ok",
                "single_user_mode": auth.is_single_user_mode(),
                "user_email": user.email,
                "freshness": freshness_payload,
                "capabilities": _capabilities_payload(),
            }
        )

    @app.get("/api/cli/assets/search")
    def cli_assets_search(
        q: str = Query(..., min_length=1, max_length=100, description="代码或名称关键词"),
        kind: Literal["all", "pool", "stock", "etf", "fund", "index"] = Query("all"),
        limit: int = Query(20, ge=1, le=MAX_SEARCH_ROWS),
        _user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        kw = q.strip()
        if not kw:
            raise HTTPException(400, "关键词 q 不能为空")
        kw_cf = kw.casefold()
        items: list[dict[str, Any]] = []
        pool_keys: set[tuple[str, str]] = set()
        pool_symbols: set[str] = set()

        with db.get_conn() as conn:
            if kind in ("all", "pool"):
                pool_items = repo.list_assets(conn)
                for row in pool_items:
                    sym = str(row.get("symbol") or "")
                    src = str(row.get("source") or "")
                    name = str(row.get("name") or "")
                    cat = str(row.get("category") or "")
                    ak = repo.asset_key(sym, src)
                    pool_keys.add((sym, src))
                    pool_symbols.add(sym)
                    if kw_cf in f"{sym} {name} {cat} {ak}".casefold():
                        items.append(
                            {
                                "kind": "pool",
                                "symbol": sym,
                                "source": src,
                                "asset_key": ak,
                                "name": name,
                                "category": cat,
                                "currency": row.get("currency"),
                                "in_backtest_pool": True,
                            }
                        )

            if kind in ("all", "index") and _table_exists(conn, "public.bp_index_master"):
                pattern = f"%{kw}%"
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT index_code, name, market, index_type"
                        " FROM bp_index_master"
                        " WHERE index_code ILIKE %s OR name ILIKE %s"
                        " ORDER BY index_code LIMIT %s",
                        (pattern, pattern, limit),
                    )
                    for code, name, market, idx_type in cur.fetchall():
                        items.append(
                            {
                                "kind": "index",
                                "symbol": str(code),
                                "source": None,
                                "asset_key": f"IDX:{code}",
                                "name": name or "",
                                "category": idx_type or "index",
                                "market": market or "CN",
                                "in_backtest_pool": str(code) in pool_symbols,
                            }
                        )

        if kind in ("all", "stock", "etf", "fund"):
            universe: Literal["etf", "fund", "stock", "all"] = (
                "all" if kind == "all" else kind
            )
            try:
                sec = securities.search(kw, limit=limit, offset=0, universe=universe)
                for row in sec.get("items") or []:
                    sym = str(row.get("symbol") or "")
                    cat = str(row.get("category") or universe)
                    items.append(
                        {
                            "kind": cat,
                            "symbol": sym,
                            "exchange": row.get("exchange"),
                            "vendor_symbol": row.get("vendor_symbol"),
                            "name": row.get("name") or "",
                            "tracked_index": row.get("tracked_index"),
                            "last_date": row.get("last_date"),
                            "in_backtest_pool": sym in pool_symbols,
                            "ambiguity": row.get("ambiguity"),
                        }
                    )
            except securities.DirectoryUnavailable:
                if kind != "all":
                    raise HTTPException(503, "证券目录暂不可用，请稍后重试")

        total = len(items)
        return _json_safe(
            {
                "query": kw,
                "kind": kind,
                "total": total,
                "returned": min(total, limit),
                "truncated": total > limit,
                "items": items[:limit],
            }
        )

    @app.get("/api/cli/assets/quotes")
    def cli_assets_quotes(
        symbol: str = Query(..., min_length=1, max_length=64),
        kind: Literal["auto", "stock", "etf", "index", "fund"] = Query("auto"),
        adjust: str = Query("hfq"),
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        limit: int = Query(120, ge=1, le=MAX_QUOTE_ROWS),
        _user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        adj = adjust.strip().lower()
        if adj == "qfq":
            raise HTTPException(400, "qfq 前复权已彻底停用（ddl/100）；仅允许 hfq 或 bfq")
        if adj not in ("hfq", "bfq"):
            raise HTTPException(400, f"无效复权口径 {adjust!r}；仅允许 hfq 或 bfq")
        start_date = _parse_iso_date(start, "start")
        end_date = _parse_iso_date(end, "end")
        if start_date and end_date and start_date > end_date:
            raise HTTPException(400, "start 不能晚于 end")

        raw_sym = symbol.strip()
        with db.get_conn() as conn:
            if kind == "fund":
                code = raw_sym.upper().replace("OF", "")
                total_rows, source, rows = _query_fund_nav(conn, code, start_date, end_date, limit)
                if total_rows == 0:
                    raise HTTPException(404, f"未找到基金净值数据: {raw_sym}")
                name = ""
                if _table_exists(conn, "public.bp_fund_master"):
                    with conn.cursor() as cur:
                        cur.execute("SELECT name FROM bp_fund_master WHERE fund_code = %s", (code,))
                        found = cur.fetchone()
                        if found:
                            name = found[0] or ""
                return _json_safe(
                    {
                        "asset": {"code": code, "kind": "fund", "name": name, "source": source},
                        "adjust": "nav",
                        "total_rows": total_rows,
                        "returned": len(rows),
                        "truncated": total_rows > len(rows),
                        "rows": rows,
                    }
                )

            prefix_map = {"stock": "STK:", "etf": "ETF:", "index": "IDX:"}
            lookup_sym = f"{prefix_map[kind]}{raw_sym}" if kind in prefix_map else raw_sym
            effective_adj = "bfq" if kind == "index" else adj
            resolved, invalid = quote_store.resolve_codes(conn, [lookup_sym], adjust=effective_adj)
            if not resolved and kind == "auto" and effective_adj == "hfq":
                # 指数仅存 bfq，auto 模式下回退探测 bfq
                resolved, invalid = quote_store.resolve_codes(conn, [lookup_sym], adjust="bfq")
                if resolved:
                    effective_adj = "bfq"
            if invalid or lookup_sym not in resolved:
                raise HTTPException(
                    404,
                    f"未找到证券 {raw_sym!r}（可先运行 `bp asset search {raw_sym}` 确认代码与 --kind）",
                )
            info = resolved[lookup_sym]
            total_rows, source, rows = _query_quotes_single_source(
                conn,
                info["kind"],
                info["code"],
                "bfq" if info["kind"] == quote_store.KIND_INDEX else effective_adj,
                start_date,
                end_date,
                limit,
            )
            return _json_safe(
                {
                    "asset": {**info, "source": source},
                    "adjust": "bfq" if info["kind"] == quote_store.KIND_INDEX else effective_adj,
                    "total_rows": total_rows,
                    "returned": len(rows),
                    "truncated": total_rows > len(rows),
                    "rows": rows,
                }
            )

    @app.get("/api/cli/assets/risk")
    def cli_assets_risk(
        symbol: str = Query(..., min_length=1, max_length=64),
        kind: Literal["auto", "stock", "etf", "fund"] = Query("auto"),
        window_days: int = Query(252, ge=market_risk.WINDOW_MIN, le=market_risk.WINDOW_MAX),
        _user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        raw_sym = symbol.strip()
        with db.get_conn() as conn:
            if kind == "fund":
                data = _query_fund_risk(conn, raw_sym)
                if data["status"] == "not_found":
                    raise HTTPException(404, f"未找到基金 {raw_sym!r}")
                return _json_safe(data)

            lookup = f"STK:{raw_sym}" if kind == "stock" else f"ETF:{raw_sym}" if kind == "etf" else raw_sym
            resolved, invalid = quote_store.resolve_codes(conn, [lookup], adjust="hfq")
            if not resolved:
                resolved, invalid = quote_store.resolve_codes(conn, [lookup], adjust="bfq")
            if invalid or lookup not in resolved:
                if kind == "auto" and raw_sym.isdigit() and len(raw_sym) == 6:
                    fund_data = _query_fund_risk(conn, raw_sym)
                    if fund_data["status"] != "not_found":
                        return _json_safe(fund_data)
                raise HTTPException(404, f"未找到资产 {raw_sym!r}")

            info = resolved[lookup]
            if info["kind"] not in market_risk.SUPPORTED_KINDS:
                raise HTTPException(400, f"暂仅支持股票/ETF/基金风险计算，当前解析为 {info['kind']}")
            quote_rows = market_risk._load_quote_rows(conn, {lookup: info})
            bench = market_risk._benchmark_for(info)
            index_rows = market_risk._load_index_rows(conn, [bench])
            rows = market_risk._build_rows([lookup], {lookup: info}, quote_rows, index_rows, window_days)
            return _json_safe(rows[0] if rows else {"code": info["code"], "status": "insufficient_data"})

    @app.get("/api/cli/macro/rates")
    def cli_macro_rates(
        series: Optional[str] = Query(None, max_length=64),
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        as_of: Optional[str] = Query(None),
        limit: int = Query(120, ge=1, le=MAX_QUOTE_ROWS),
        _user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        start_date = _parse_iso_date(start, "start")
        end_date = _parse_iso_date(end, "end")
        as_of_ts = _parse_as_of_ts(as_of)

        with db.get_conn() as conn:
            has_catalog = _table_exists(conn, "public.bp_macro_catalog")
            has_history = _table_exists(conn, "ads.macro_history")
            has_latest = _table_exists(conn, "ads.macro_latest")
            has_legacy = _table_exists(conn, "public.bp_macro_series")

            if not series or not series.strip():
                catalog: list[dict[str, Any]] = []
                if has_catalog:
                    with conn.cursor() as cur:
                        if has_latest:
                            cur.execute(
                                "SELECT c.series_code, c.display_name, c.unit, c.frequency, c.is_derived,"
                                "       l.trade_date, l.value, l.source"
                                " FROM bp_macro_catalog c"
                                " LEFT JOIN LATERAL ("
                                "   SELECT trade_date, value, source FROM ads.macro_latest ml"
                                "    WHERE ml.series_code = c.series_code"
                                "    ORDER BY trade_date DESC, observed_at DESC LIMIT 1"
                                " ) l ON TRUE"
                                " ORDER BY c.is_derived, c.series_code"
                            )
                            catalog = [
                                {
                                    "series_code": r[0],
                                    "display_name": r[1],
                                    "unit": r[2],
                                    "frequency": r[3],
                                    "is_derived": bool(r[4]),
                                    "latest_date": _json_safe(r[5]),
                                    "latest_value": _json_safe(r[6]),
                                    "source": r[7],
                                }
                                for r in cur.fetchall()
                            ]
                        else:
                            cur.execute(
                                "SELECT series_code, display_name, unit, frequency, is_derived"
                                " FROM bp_macro_catalog ORDER BY is_derived, series_code"
                            )
                            catalog = [
                                {
                                    "series_code": r[0],
                                    "display_name": r[1],
                                    "unit": r[2],
                                    "frequency": r[3],
                                    "is_derived": bool(r[4]),
                                }
                                for r in cur.fetchall()
                            ]
                elif has_legacy:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT series_code, max(trade_date), count(*) FROM bp_macro_series"
                            " GROUP BY series_code ORDER BY series_code"
                        )
                        catalog = [
                            {
                                "series_code": r[0],
                                "display_name": r[0],
                                "unit": "%",
                                "latest_date": _json_safe(r[1]),
                                "count": int(r[2]),
                                "source": "bp_macro_series",
                            }
                            for r in cur.fetchall()
                        ]
                return _json_safe({"series": None, "total": len(catalog), "catalog": catalog})

            code = series.strip()
            meta: dict[str, Any] = {"series_code": code}
            if has_catalog:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT display_name, unit, frequency, source, is_derived"
                        " FROM bp_macro_catalog WHERE series_code = %s",
                        (code,),
                    )
                    mrow = cur.fetchone()
                if mrow:
                    meta.update(
                        {
                            "display_name": mrow[0],
                            "unit": mrow[1],
                            "frequency": mrow[2],
                            "source": mrow[3],
                            "is_derived": bool(mrow[4]),
                        }
                    )

            rows: list[dict[str, Any]] = []
            total_rows = 0
            if has_history:
                source_expr = "ads.macro_as_of(%s::timestamptz)" if as_of_ts else "ads.macro_history"
                where = (
                    " WHERE series_code = %s"
                    " AND (%s::date IS NULL OR trade_date >= %s)"
                    " AND (%s::date IS NULL OR trade_date <= %s)"
                )
                params_head: tuple[Any, ...] = (as_of_ts,) if as_of_ts else ()
                params = (*params_head, code, start_date, start_date, end_date, end_date)
                with conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) FROM {source_expr}{where}", params)
                    total_rows = int((cur.fetchone() or [0])[0] or 0)
                    cur.execute(
                        f"SELECT trade_date, value, unit, source, observed_at"
                        f" FROM {source_expr}{where}"
                        " ORDER BY trade_date DESC, observed_at DESC LIMIT %s",
                        (*params, limit),
                    )
                    raw_rows = list(reversed(cur.fetchall()))
                rows = [
                    {
                        "trade_date": _json_safe(r[0]),
                        "value": _json_safe(r[1]),
                        "unit": r[2],
                        "source": r[3],
                        "observed_at": _json_safe(r[4]),
                    }
                    for r in raw_rows
                ]
            elif has_legacy:
                where = (
                    " WHERE series_code = %s"
                    " AND (%s::date IS NULL OR trade_date >= %s)"
                    " AND (%s::date IS NULL OR trade_date <= %s)"
                )
                params = (code, start_date, start_date, end_date, end_date)
                with conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) FROM bp_macro_series{where}", params)
                    total_rows = int((cur.fetchone() or [0])[0] or 0)
                    cur.execute(
                        f"SELECT trade_date, value FROM bp_macro_series{where}"
                        " ORDER BY trade_date DESC LIMIT %s",
                        (*params, limit),
                    )
                    raw_rows = list(reversed(cur.fetchall()))
                rows = [
                    {"trade_date": _json_safe(r[0]), "value": _json_safe(r[1]), "unit": "%", "source": "bp_macro_series"}
                    for r in raw_rows
                ]
            if total_rows == 0:
                raise HTTPException(404, f"未找到宏观序列 {code!r} 的数据（不带参数运行 `bp macro rates` 查看目录）")
            return _json_safe(
                {
                    "series": code,
                    "as_of": as_of_ts,
                    "meta": meta,
                    "total_rows": total_rows,
                    "returned": len(rows),
                    "truncated": total_rows > len(rows),
                    "rows": rows,
                }
            )

    @app.get("/api/cli/portfolios/{portfolio_id}/context")
    def cli_portfolio_context(
        portfolio_id: int,
        method: Optional[str] = Query(None),
        benchmark: Optional[str] = Query(None),
        user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        with db.get_conn() as conn:
            if not repo.can_view_portfolio(conn, portfolio_id, user.user_id, user.is_admin):
                raise HTTPException(404, f"组合 #{portfolio_id} 不存在或无权查看")
            portfolio = repo.get_portfolio_dict(conn, portfolio_id)
            result: dict[str, Any] = {}
            if portfolio.get("status") == "done":
                try:
                    result = repo.get_result(conn, portfolio_id, method=method, benchmark=benchmark)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("读取组合 #%s 回测结果失败: %s", portfolio_id, exc)
                    result = {}

        allocation = (
            _extract_allocation(portfolio, result, basis="last_rebalance", expected_method=method)
            if result
            else {"ready": False, "reason": f"组合状态为 {portfolio.get('status')}", "weights": []}
        )
        metrics = result.get("metrics") or {}
        bench_metrics = result.get("benchmark_metrics") or {}
        return _json_safe(
            {
                "portfolio": {
                    "portfolio_id": portfolio.get("portfolio_id"),
                    "name": portfolio.get("name"),
                    "status": portfolio.get("status"),
                    "is_demo": portfolio.get("is_demo"),
                    "method": portfolio.get("method"),
                    "benchmark": portfolio.get("benchmark"),
                    "ratio_type": portfolio.get("ratio_type"),
                    "risk_free_rate": portfolio.get("risk_free_rate"),
                    "lookback_window": portfolio.get("lookback_window"),
                    "rebalance_band": portfolio.get("rebalance_band"),
                    "max_weight_pct": portfolio.get("max_weight_pct"),
                    "effective_start_date": portfolio.get("effective_start_date"),
                    "data_as_of_date": portfolio.get("data_as_of_date"),
                    "result_version": portfolio.get("result_version"),
                    "assets": portfolio.get("assets", []),
                },
                "result_method": result.get("method"),
                "result_benchmark": result.get("benchmark"),
                "metrics": metrics,
                "benchmark_metrics": bench_metrics,
                "rebalance_count": len(result.get("rebalances") or []),
                "latest_rebalances": (result.get("rebalances") or [])[-5:],
                "allocation": allocation,
            }
        )

    @app.get("/api/cli/portfolios/{portfolio_id}/allocation")
    def cli_portfolio_allocation(
        portfolio_id: int,
        basis: Literal["last_rebalance", "latest_optimal"] = Query("last_rebalance"),
        method: Optional[str] = Query(None),
        user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        with db.get_conn() as conn:
            if not repo.can_view_portfolio(conn, portfolio_id, user.user_id, user.is_admin):
                raise HTTPException(404, f"组合 #{portfolio_id} 不存在或无权查看")
            portfolio = repo.get_portfolio_dict(conn, portfolio_id)
            if portfolio.get("status") != "done":
                raise HTTPException(409, f"组合 #{portfolio_id} 当前状态为 {portfolio.get('status')}，尚无可读取的目标权重")
            result = repo.get_result(conn, portfolio_id, method=method)
        return _json_safe(
            _extract_allocation(portfolio, result, basis=basis, expected_method=method)
        )

    @app.get("/api/cli/cffex/status")
    def cli_cffex_status(
        variety: Optional[str] = Query(None, description="IF / IH / IC / IM"),
        period: Literal["3M", "6M", "1Y", "3Y", "5Y"] = Query("3Y"),
        _user: auth.UserContext = Depends(auth.require_user),
    ) -> dict:
        from .cffex import _handle_spot, _handle_statistics

        v = variety.strip().upper() if variety else None
        if v and v not in ("IF", "IH", "IC", "IM"):
            raise HTTPException(400, f"无效期货品种 {variety!r}；可选: IF, IH, IC, IM")
        spot = _handle_spot()
        stats = _handle_statistics(variety=v, period=period)
        return _json_safe({"variety": v or "ALL", "period": period, "spot": spot, "statistics": stats})
