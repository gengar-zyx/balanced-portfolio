"""Public ETF identity lookup, independent of the configured backtest universe.

Uses the Sina ETF directory endpoint also used by AKShare's
fund_etf_category_sina. No quote in that response is exposed as a valuation.
"""
from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone

import requests

DIRECTORY_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/jsonp.php/"
    "IO.XSRV2.CallbackList['da_yPT46_Ll7K6WD']/Market_Center.getHQNodeDataSimple"
)
SOURCE_URL = "https://vip.stock.finance.sina.com.cn/fund_center/index.html#jjhqetf"
CACHE_SECONDS = 6 * 60 * 60
_lock = threading.Lock()
_cached = None
_expires = 0.0


class DirectoryUnavailable(Exception):
    pass


def normalize(value: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', value).casefold().split())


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


def search(keyword: str, limit: int, offset: int) -> dict:
    items, fetched_at = directory()
    query = normalize(keyword)
    matches = []
    for item in items:
        name = normalize(item['name'])
        if query in (item['symbol'], item['vendor_symbol']):
            kind, rank = 'exact_symbol', 0
        elif query == name:
            kind, rank = 'exact_name', 1
        elif query in name:
            kind, rank = 'name_contains', 2
        else:
            continue
        matches.append((rank, {**item, 'match_type': kind}))
    matches.sort(key=lambda pair: (pair[0], pair[1]['symbol'], pair[1]['exchange']))
    total = len(matches)
    return {'items': [item for _, item in matches[offset:offset + limit]],
            'total': total, 'next_offset': offset + limit if offset + limit < total else None,
            'ambiguous': total > 1, 'provider': 'sina', 'source_url': SOURCE_URL,
            'fetched_at': fetched_at, 'universe': 'exchange_listed_etfs',
            'usage': 'Security identity candidates only. Confirm ambiguous/truncated names against holdings. '
                     'No automatic index-to-ETF mapping. Use list_assets to check backtest availability; '
                     'directory membership does not imply configured assets or cleaned price history.'}
