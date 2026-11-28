"""Public security identity lookup, independent of the configured backtest universe.

Priority order:
1. Local master tables populated by ``bp_etl`` (``bp_etf_master`` / ``bp_fund_master`` /
   ``bp_stock_master``, enriched with ``bp_asset_coverage`` and ``bp_index_tracker_fund``
   when available).
2. Fallback to the Sina public ETF directory endpoint (same source used by AKShare's
   ``fund_etf_category_sina``) when local master tables are absent or empty.

No quote or valuation price is ever exposed in this response.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Literal

import requests

from . import db

logger = logging.getLogger(__name__)

DIRECTORY_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/jsonp.php/"
    "IO.XSRV2.CallbackList['da_yPT46_Ll7K6WD']/Market_Center.getHQNodeDataSimple"
)
SOURCE_URL = "https://vip.stock.finance.sina.com.cn/fund_center/index.html#jjhqetf"
CACHE_SECONDS = 6 * 60 * 60
_lock = threading.Lock()
_cached = None
_expires = 0.0

Universe = Literal["etf", "fund", "stock", "all"]

_MARKET_TO_EXCHANGE = {
    "SH": "SSE",
    "SZ": "SZSE",
    "BJ": "BSE",
    "HK": "HKEX",
}


class DirectoryUnavailable(Exception):
    pass


def normalize(value: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', value).casefold().split())


def _vendor_symbol(code: str, market: str | None) -> tuple[str, str]:
    mkt = (market or '').strip().upper()
    if not mkt and re.fullmatch(r'\d{6}', code):
        mkt = 'SH' if code.startswith(('5', '6', '9')) else 'SZ'
    exchange = _MARKET_TO_EXCHANGE.get(mkt, mkt or 'CN')
    prefix = mkt.lower() if mkt in ('SH', 'SZ', 'BJ') else ''
    return exchange, f'{prefix}{code}' if prefix else code


def parse_directory(text: str) -> list[dict]:
    # Parse JSON only; never execute the JavaScript wrapper from the vendor.
    start, end = text.find('(['), text.rfind(')')
    if start < 0 or end < start:
        raise ValueError('Invalid directory wrapper')
    rows = json.loads(text[start + 1:end])
    if not isinstance(rows, list) or not rows or len(rows) >= 5000:
        raise ValueError('Empty or potentially truncated directory')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid directory row')
        raw, name = row.get('symbol'), row.get('name')
        if not isinstance(raw, str) or not re.fullmatch(r'(sh|sz)\d{6}', raw):
            raise ValueError('Invalid exchange symbol')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('Missing security name')
        item = {'symbol': raw[2:], 'exchange': 'SSE' if raw[:2] == 'sh' else 'SZSE',
                'vendor_symbol': raw, 'name': name.strip(), 'category': 'etf'}
        if raw in result and result[raw] != item:
            raise ValueError('Conflicting security identities')
        result[raw] = item
    return sorted(result.values(), key=lambda item: (item['symbol'], item['exchange']))


def directory() -> tuple[list[dict], str]:
    global _cached, _expires
    with _lock:
        if _cached is not None and time.monotonic() < _expires:
            return _cached
        try:
            response = requests.get(DIRECTORY_URL, params={
                'page': '1', 'num': '5000', 'sort': 'symbol', 'asc': '0', 'node': 'etf_hq_fund',
            }, timeout=(5, 15))
            response.raise_for_status()
            items = parse_directory(response.text)
        except (requests.RequestException, ValueError) as exc:
            # Do not turn an upstream failure into an empty result or serve expired data.
            raise DirectoryUnavailable from exc
        fetched_at = datetime.now(timezone.utc).isoformat()
        _cached = (items, fetched_at)
        _expires = time.monotonic() + CACHE_SECONDS
        return _cached


def _table_exists(conn: Any, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
        row = cur.fetchone()
    return bool(row and row[0] is not None)


def _local_master_directory(universe: Universe = "etf") -> tuple[list[dict], str] | None:
    """Query local master tables populated by bp_etl. Returns None when unavailable or empty."""
    if getattr(db, "_pool", None) is None:
        return None
    try:
        with db.get_conn() as conn:
            items_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            latest_ts: datetime | None = None

            def _track_ts(ts: Any) -> None:
                nonlocal latest_ts
                if isinstance(ts, datetime):
                    if latest_ts is None or ts > latest_ts:
                        latest_ts = ts

            coverage_map: dict[tuple[str, str], tuple[str | None, str | None]] = {}
            if _table_exists(conn, "bp_asset_coverage"):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT kind, code, min(first_date), max(last_date)"
                        " FROM bp_asset_coverage"
                        " WHERE kind IN ('etf', 'fund', 'stock')"
                        " GROUP BY kind, code"
                    )
                    for kind, code, first_d, last_d in cur.fetchall():
                        coverage_map[(str(kind), str(code))] = (
                            first_d.isoformat() if first_d else None,
                            last_d.isoformat() if last_d else None,
                        )

            tracker_map: dict[str, list[dict[str, Any]]] = {}
            if universe in ("etf", "fund", "all") and _table_exists(conn, "bp_index_tracker_fund"):
                with conn.cursor() as cur:
                    cur.execute(
                        """SELECT DISTINCT ON (fund_code, index_code)
                                  fund_code, index_code, aum
                           FROM bp_index_tracker_fund
                           ORDER BY fund_code, index_code, trade_date DESC"""
                    )
                    for fcode, icode, aum in cur.fetchall():
                        tracker_map.setdefault(str(fcode), []).append(
                            {
                                "index_code": str(icode),
                                "aum": float(aum) if aum is not None else None,
                            }
                        )

            if universe in ("etf", "all") and _table_exists(conn, "bp_etf_master"):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT etf_code, name, market, category, updated_at"
                        " FROM bp_etf_master WHERE name IS NOT NULL AND trim(name) <> ''"
                    )
                    for code, name, market, cat, updated_at in cur.fetchall():
                        code_s = str(code).strip()
                        name_s = str(name).strip()
                        if not code_s or not name_s:
                            continue
                        exchange, vsym = _vendor_symbol(code_s, market)
                        item: dict[str, Any] = {
                            "symbol": code_s,
                            "exchange": exchange,
                            "vendor_symbol": vsym,
                            "name": name_s,
                            "category": (str(cat).strip().lower() if cat else "etf") or "etf",
                        }
                        cov = coverage_map.get(("etf", code_s)) or coverage_map.get(("fund", code_s))
                        if cov:
                            item["data_start"], item["data_end"] = cov
                        if code_s in tracker_map:
                            item["tracked_indices"] = tracker_map[code_s]
                        items_by_key[(code_s, item["category"])] = item
                        _track_ts(updated_at)

            if universe in ("fund", "all") and _table_exists(conn, "bp_fund_master"):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT fund_code, name, is_etf, updated_at"
                        " FROM bp_fund_master WHERE name IS NOT NULL AND trim(name) <> ''"
                    )
                    for code, name, is_etf, updated_at in cur.fetchall():
                        code_s = str(code).strip()
                        name_s = str(name).strip()
                        if not code_s or not name_s:
                            continue
                        cat = "etf" if is_etf else "fund"
                        if universe == "fund" and is_etf:
                            continue
                        if (code_s, cat) in items_by_key:
                            continue
                        exchange, vsym = _vendor_symbol(code_s, None) if is_etf else ("CN", code_s)
                        item = {
                            "symbol": code_s,
                            "exchange": exchange,
                            "vendor_symbol": vsym,
                            "name": name_s,
                            "category": cat,
                        }
                        cov = coverage_map.get(("fund", code_s)) or coverage_map.get(("etf", code_s))
                        if cov:
                            item["data_start"], item["data_end"] = cov
                        if code_s in tracker_map:
                            item["tracked_indices"] = tracker_map[code_s]
                        items_by_key[(code_s, cat)] = item
                        _track_ts(updated_at)

            if universe in ("stock", "all") and _table_exists(conn, "bp_stock_master"):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT stock_code, name, market, updated_at"
                        " FROM bp_stock_master"
                        " WHERE NOT COALESCE(is_delisted, FALSE)"
                        "   AND name IS NOT NULL AND trim(name) <> ''"
                    )
                    for code, name, market, updated_at in cur.fetchall():
                        code_s = str(code).strip()
                        name_s = str(name).strip()
                        if not code_s or not name_s:
                            continue
                        exchange, vsym = _vendor_symbol(code_s, market)
                        item = {
                            "symbol": code_s,
                            "exchange": exchange,
                            "vendor_symbol": vsym,
                            "name": name_s,
                            "category": "stock",
                        }
                        cov = coverage_map.get(("stock", code_s))
                        if cov:
                            item["data_start"], item["data_end"] = cov
                        items_by_key[(code_s, "stock")] = item
                        _track_ts(updated_at)

            if not items_by_key:
                return None

            items = sorted(
                items_by_key.values(),
                key=lambda it: (it["symbol"], it["exchange"], it["category"]),
            )
            fetched_at = (
                latest_ts.astimezone(timezone.utc).isoformat()
                if latest_ts is not None
                else datetime.now(timezone.utc).isoformat()
            )
            return items, fetched_at
    except Exception:  # noqa: BLE001 - fall back to Sina directory when DB unavailable
        logger.debug("本地主数据证券目录不可用，回退至新浪目录", exc_info=True)
        return None


def search(keyword: str, limit: int, offset: int, *, universe: Universe = "etf") -> dict:
    local = _local_master_directory(universe=universe)
    if local is not None:
        items, fetched_at = local
        provider = "local_master"
        source_url = None
        universe_label = {
            "etf": "exchange_listed_etfs",
            "fund": "cn_mutual_funds",
            "stock": "cn_hk_stocks",
            "all": "local_security_master",
        }[universe]
    else:
        if universe in ("fund", "stock"):
            return {
                "items": [],
                "total": 0,
                "next_offset": None,
                "ambiguous": False,
                "provider": "local_master",
                "source_url": None,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "universe": "cn_mutual_funds" if universe == "fund" else "cn_hk_stocks",
                "usage": "Local master table is empty or unavailable for this universe.",
            }
        items, fetched_at = directory()
        provider = "sina"
        source_url = SOURCE_URL
        universe_label = "exchange_listed_etfs"

    query = normalize(keyword)
    matches = []
    for item in items:
        name = normalize(item['name'])
        sym_norm = normalize(item['symbol'])
        vsym_norm = normalize(item['vendor_symbol'])
        tracked_codes = [
            normalize(t['index_code'])
            for t in (item.get('tracked_indices') or [])
            if isinstance(t, dict) and t.get('index_code')
        ]
        if query in (sym_norm, vsym_norm):
            kind, rank = 'exact_symbol', 0
        elif query == name:
            kind, rank = 'exact_name', 1
        elif query in tracked_codes:
            kind, rank = 'tracks_index', 2
        elif query in name:
            kind, rank = 'name_contains', 3
        else:
            continue
        matches.append((rank, {**item, 'match_type': kind}))
    matches.sort(key=lambda pair: (pair[0], pair[1]['symbol'], pair[1]['exchange']))
    total = len(matches)
    return {'items': [item for _, item in matches[offset:offset + limit]],
            'total': total, 'next_offset': offset + limit if offset + limit < total else None,
            'ambiguous': total > 1, 'provider': provider, 'source_url': source_url,
            'fetched_at': fetched_at, 'universe': universe_label,
            'usage': 'Security identity candidates only. Confirm ambiguous/truncated names against holdings. '
                     'No automatic index-to-ETF mapping. Use list_assets to check backtest availability; '
                     'directory membership does not imply configured assets or cleaned price history.'}
