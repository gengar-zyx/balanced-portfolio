"""ETF discovery must not confuse the backtest universe with real securities."""
import json
from uuid import uuid4

import pytest
import requests

from bp_api import agent_tools as t, mcp_server, securities as s
from bp_api.agent_auth import AgentIdentity


@pytest.fixture
def catalog(monkeypatch):
    rows = [{'symbol': 'sh512050', 'name': 'A500ETF华夏'},
            {'symbol': 'sh563360', 'name': 'A500ETF华泰柏瑞'},
            {'symbol': 'sh510300', 'name': '沪深300ETF华泰柏瑞'},
            {'symbol': 'sz159919', 'name': '沪深300ETF嘉实'}]
    items = s.parse_directory('callback(' + json.dumps(rows) + ');')
    monkeypatch.setattr(s, 'directory', lambda: (items, '2026-09-21T00:00:00+00:00'))
    return items


def test_discovery_outside_database_preserves_ambiguity(catalog):
    result = t.search_securities('A500ETF华', limit=1)
    assert result['total'] == 2 and result['ambiguous'] and result['next_offset'] == 1
    assert result['items'][0]['symbol'] == '512050'
    assert result['items'][0]['match_type'] == 'name_contains'
    assert t.search_securities('A500ETF华', limit=1, offset=1)['items'][0]['symbol'] == '563360'
    assert len(t.search_securities('沪深300ETF')['items']) == 2
    assert t.search_securities('000300')['total'] == 0


@pytest.mark.parametrize('keyword', ['512050', 'SH512050', '５１２０５０', ' A500 ETF 华夏 '])
def test_exact_identity_normalization(catalog, keyword):
    result = t.search_securities(keyword)
    assert result['total'] == 1 and not result['ambiguous']
    item = result['items'][0]
    assert (item['symbol'], item['exchange'], item['vendor_symbol']) == ('512050', 'SSE', 'sh512050')
    assert 'asset_key' not in item and 'price' not in item
    assert result['fetched_at'] == '2026-09-21T00:00:00+00:00'


@pytest.mark.parametrize('text', ['blocked', 'cb([]);', 'cb({});',
                                  'cb([{"symbol":"000300","name":"指数"}]);',
                                  'cb([{"symbol":"sh512050","name":null}]);'])
def test_bad_directory_is_not_silently_empty(text):
    with pytest.raises(ValueError):
        s.parse_directory(text)


def test_cache_and_failure_do_not_serve_expired_data(monkeypatch):
    monkeypatch.setattr(s, '_cached', None)
    monkeypatch.setattr(s, '_expires', 0)
    calls = []

    class Response:
        text = 'cb([{"symbol":"sh512050","name":"A500ETF华夏"}]);'

        def raise_for_status(self):
            pass

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        return Response()

    monkeypatch.setattr(s.requests, 'get', fetch)
    assert s.directory() == s.directory()
    assert len(calls) == 1 and calls[0]['timeout'] == (5, 15)
    monkeypatch.setattr(s, '_expires', 0)

    def fail(*args, **kwargs):
        raise requests.Timeout('private upstream details')

    monkeypatch.setattr(s.requests, 'get', fail)
    with pytest.raises(s.DirectoryUnavailable):
        s.directory()
    with pytest.raises(t.ToolError) as exc:
        t.search_securities('512050')
    assert exc.value.code == 'UPSTREAM_UNAVAILABLE' and exc.value.retryable
    assert 'private' not in str(exc.value)


def test_mcp_schema_validation_scope_and_text_results(catalog):
    token = t.identity.set(AgentIdentity(11, str(uuid4()), frozenset({'read'})))
    try:
        result = mcp_server.execute_tool('search_securities', {'keyword': '512050'}, 'lookup')
        assert not result.isError
        assert result.structuredContent['data']['items'][0]['symbol'] == '512050'
        assert json.loads(result.content[0].text.split('\n', 1)[1]) == result.structuredContent
        for args in ({'keyword': ' '}, {'keyword': ''}, {'keyword': 'a' * 101},
                     {'keyword': 'ETF', 'limit': 501}, {'keyword': 'ETF', 'offset': -1},
                     {'keyword': 'ETF', 'url': 'https://example.com'}):
            result = mcp_server.execute_tool('search_securities', args, 'bad')
            assert result.structuredContent['error']['code'] == 'INVALID_ARGUMENT'
        denied = t.identity.set(AgentIdentity(11, str(uuid4()), frozenset()))
        try:
            assert mcp_server.execute_tool('search_securities', {'keyword': 'ETF'}, 'denied').structuredContent['error']['code'] == 'FORBIDDEN'
        finally:
            t.identity.reset(denied)
    finally:
        t.identity.reset(token)


def test_local_master_takes_priority_and_matches_tracked_index(monkeypatch):
    from contextlib import contextmanager
    from datetime import date, datetime, timezone
    from bp_api import db

    class _Cur:
        def __init__(self):
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, sql, params=None):
            q = " ".join(sql.split())
            if q.startswith("SELECT to_regclass"):
                self._rows = [(params[0],)]
            elif "FROM bp_asset_coverage" in q:
                self._rows = [("etf", "510300", date(2015, 1, 5), date(2026, 11, 27))]
            elif "FROM bp_index_tracker_fund" in q:
                self._rows = [("510300", "000300", 350000000000.0)]
            elif "FROM bp_etf_master" in q:
                self._rows = [
                    ("510300", "沪深300ETF华泰柏瑞", "SH", "etf", datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)),
                ]
            else:
                self._rows = []

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _Conn:
        def cursor(self):
            return _Cur()

    @contextmanager
    def fake_get_conn():
        yield _Conn()

    monkeypatch.setattr(db, "_pool", object())
    monkeypatch.setattr(db, "get_conn", fake_get_conn)
    monkeypatch.setattr(s, "directory", lambda: (_ for _ in ()).throw(AssertionError("should not call Sina")))

    res = s.search("000300", 10, 0)
    assert res["provider"] == "local_master"
    assert res["total"] == 1
    item = res["items"][0]
    assert item["symbol"] == "510300"
    assert item["match_type"] == "tracks_index"
    assert item["data_start"] == "2015-01-05"
    assert item["data_end"] == "2026-11-27"
    assert item["tracked_indices"] == [{"index_code": "000300", "aum": 350000000000.0}]
    assert "asset_key" not in item and "price" not in item
