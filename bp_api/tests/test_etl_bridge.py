"""L3 桥接测试：ETL 资产清洗路由、目标清单并集、状态统计路由。"""
from __future__ import annotations

from datetime import date

import pytest

from bp_api.quant import cleaning
from bp_api import repositories


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        self.conn.queries.append((sql, params))
        self.conn._rows = self.conn.results.pop(0) if self.conn.results else []

    def fetchall(self) -> list:
        return self.conn._rows

    def fetchone(self) -> object:
        return self.conn._rows[0] if self.conn._rows else None


class FakeConn:
    def __init__(self, results: list | None = None) -> None:
        self.results = list(results or [])
        self.queries: list[tuple[str, object]] = []
        self._rows: list = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)


def test_load_raw_routes_etl_sources_to_v3_tables() -> None:
    conn = FakeConn([[("2026-11-23", 1, 2, 0.5, 1.5, 100)]])
    df = cleaning._load_raw(conn, "600036", "etl_a_stock", "hfq")
    assert not df.empty
    sql, params = conn.queries[0]
    assert "FROM bp_stock_quote_daily" in sql
    assert "close > 0" in sql
    assert params == ("600036", "hfq")
    conn2 = FakeConn([[]])
    cleaning._load_raw(conn2, "510300", "etl_etf", "hfq")
    sql2, params2 = conn2.queries[0]
    assert "FROM bp_etf_quote_daily" in sql2 and "etf_code" in sql2
    assert "close > 0" in sql2
    assert params2 == ("510300", "hfq")


def test_load_raw_keeps_legacy_table_for_old_sources() -> None:
    conn = FakeConn([[]])
    cleaning._load_raw(conn, "000300", "cn_index_em", "bfq")
    sql, params = conn.queries[0]
    assert "bp_index_quote_daily" in sql
    assert "close > 0" in sql
    assert params == ("000300", "cn_index_em", "bfq")


def test_list_targets_union_includes_managed_assets(monkeypatch) -> None:
    monkeypatch.setenv("BP_ETL_L3", "on")
    conn = FakeConn([
        [("600036", "etl_a_stock", "hfq")],
        [("000300", "cn_index_em", "bfq")],
    ])
    targets = cleaning._list_targets(conn, ["600036", "000300"])
    assert ("600036", "etl_a_stock", "hfq") in targets
    assert ("000300", "cn_index_em", "bfq") in targets
    assert "managed_by = 'bp_etl'" in conn.queries[0][0]


def test_raw_scan_sql_routes_by_source() -> None:
    sql, extra = repositories._raw_scan_sql("etl_hk_stock", with_count=True)
    assert "bp_stock_quote_daily" in sql and "adjust='hfq'" in sql
    assert extra == ()
    sql2, _extra2 = repositories._raw_scan_sql("etl_etf", with_count=False)
    assert "bp_etf_quote_daily" in sql2 and "etf_code" in sql2
    sql3, extra3 = repositories._raw_scan_sql("cn_index_em", with_count=True)
    assert "bp_index_quote_daily" in sql3 and extra3 == ("cn_index_em",)


def test_seed_script_kind_map() -> None:
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "seed_etl_assets.py"
    spec = importlib.util.spec_from_file_location("seed_etl_assets", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    assert set(module.KIND_SQL) == {"a_stock", "hk_stock", "etf"}
    assert module.KIND_SQL["hk_stock"][2] == "HKD"


def test_etf_fallback_reanchors_by_overlap_median_and_prevents_seam_jump() -> None:
    """东财 hfq 基准与腾讯 hfq 基准绝对价相差常数倍时，跨表兜底必须按重叠日重锚。"""
    d1, d2, d3, d4 = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)
    # 主源（etf_em，绝对基准 4.0）：仅到 12-04
    em_rows = [
        (d1, 3.98, 4.02, 3.96, 4.00, 1000),
        (d2, 4.00, 4.06, 3.99, 4.04, 1100),
        (d3, 4.04, 4.10, 4.02, 4.08, 1200),
    ]
    # v3 表（tencent_etf_kline，绝对基准 1.0，仅为东财的 1/4）：已到 12-07（涨 1%）
    tx_rows = [
        ("tencent_etf_kline", d1, 0.995, 1.005, 0.99, 1.00, 1000),
        ("tencent_etf_kline", d2, 1.00, 1.015, 0.9975, 1.01, 1100),
        ("tencent_etf_kline", d3, 1.01, 1.025, 1.005, 1.02, 1200),
        ("tencent_etf_kline", d4, 1.02, 1.035, 1.015, 1.0302, 1300),
    ]
    # 查询顺序：bp_etf_quote_daily(主source) -> bp_index_quote_daily(主source)
    # -> max(bp_etf) -> max(bp_index) -> fallback(bp_etf) -> fallback(bp_index)
    conn = FakeConn([[], em_rows, [(d4,)], [(d3,)], tx_rows, []])
    df = cleaning._load_raw(conn, "512890", "etf_em", "hfq")
    assert list(df.index) == [d1, d2, d3, d4]
    # ratio = 4.0 → 12-07 close 必须重锚到 1.0302 * 4 = 4.1208，而非直接拼入 1.0302（假暴跌 75%）
    assert df.loc[d4, "close"] == pytest.approx(4.1208, rel=1e-6)
    assert df.loc[d4, "open"] == pytest.approx(4.08, rel=1e-6)
    assert df.loc[d4, "volume"] == 1300


def test_etf_fallback_skips_when_no_overlap_day() -> None:
    """无重叠交易日时必须拒绝盲拼，避免未知复权基准造成假跳空。"""
    d1, d2 = date(2026, 12, 4), date(2026, 12, 7)
    em_rows = [(d1, 4.0, 4.1, 3.9, 4.08, 1000)]
    tx_rows_no_overlap = [("tencent_etf_kline", d2, 1.02, 1.04, 1.01, 1.03, 1300)]
    conn = FakeConn([[], em_rows, [(d2,)], [(d1,)], tx_rows_no_overlap, []])
    df = cleaning._load_raw(conn, "512890", "etf_em", "hfq")
    assert list(df.index) == [d1]
    assert df.loc[d1, "close"] == pytest.approx(4.08)


def test_etf_fallback_prefers_highest_priority_coherent_source() -> None:
    """多 fallback 源并存时按优先级择一连贯源重锚，不混拼不同基准。"""
    d1, d2 = date(2026, 12, 4), date(2026, 12, 7)
    local_rows = [(d1, 10.0, 10.0, 10.0, 10.0, 100)]
    fb_rows = [
        ("em_kline:anchored", d1, 5.0, 5.0, 5.0, 5.0, 100),
        ("em_kline:anchored", d2, 5.5, 5.5, 5.5, 5.5, 100),      # +10%
        ("tencent_etf_kline", d1, 2.0, 2.0, 2.0, 2.0, 100),
        ("tencent_etf_kline", d2, 2.02, 2.02, 2.02, 2.02, 100),  # +1%（优先级更高）
    ]
    scaled, src_name, ratio = cleaning._reanchor_etf_fallback(local_rows, fb_rows, d1)
    assert src_name == "tencent_etf_kline"
    assert ratio == pytest.approx(5.0)
    assert len(scaled) == 1 and scaled[0][4] == pytest.approx(10.10)


def test_list_targets_includes_fallback_only_legacy_index_configs(monkeypatch) -> None:
    """配置为 cn_index_em 但原始行情仅落在免费源的指数也必须进入清洗目标。"""
    monkeypatch.setenv("BP_ETL_L3", "off")
    conn = FakeConn([[("930050", "cn_index_em", "bfq")]])
    targets = cleaning._list_targets(conn, ["930050"])
    assert targets == [("930050", "cn_index_em", "bfq")]
    sql, params = conn.queries[0]
    assert "UNION" in sql and "EXISTS" in sql
    assert "cn_index_em" in params[0]
    assert params[1] == ["930050"]