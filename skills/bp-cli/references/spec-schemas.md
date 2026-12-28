# `bp` CLI `--spec-file` 参数模板

所有写操作和预检命令（`portfolio preview/create/update`、`otc price`）均接受 `--spec-file <ABS_PATH>` 或 `--spec-file -`（stdin），支持 JSON 与 YAML。

## 1. 组合预览 / 创建 / 更新 (`portfolio`)

```json
{
  "name": "全天候低波测试",
  "method": "quadrant_inner_sharpe_outer_rp",
  "benchmark": "000300",
  "ratio_type": "sharpe",
  "risk_free_rate": 0.015,
  "lookback_window": 126,
  "rebalance_band": 0.05,
  "max_weight_pct": 40,
  "assets": [
    {"symbol": "510300", "source": "etf_em", "quadrant": "overheat"},
    {"symbol": "511010", "source": "etf_em", "quadrant": "recession"},
    {"symbol": "518880", "source": "etf_em", "quadrant": "stagflation"},
    {"symbol": "513100", "source": "etf_em", "quadrant": "recovery"}
  ]
}
```

### 字段单位与约束（Poka-yoke）
- `risk_free_rate`：**小数**（`0.015` = 1.50%）。填 `1.5` 会被 CLI 直接拦截报 Exit Code 2。
- `rebalance_band`：**小数**（`0.05` = 5%）。
- `max_weight_pct`：**百分数**（`40` = 40%）。填 `0.4` 会被 CLI 直接拦截报 Exit Code 2。
- `assets[].adjust`：仅允许 `hfq` 或 `bfq`（`qfq` 已停用）。
- `assets[].symbol` + `source`：必须通过 `bp asset search <关键词> --kind pool` 查实，不要猜。

## 2. OTC 临时试算定价 (`otc price`)

```json
{
  "product": "snowball",
  "underlying": "000905",
  "engine": "mc",
  "r": 0.02,
  "q": 0.015,
  "vol": 0.22,
  "ko_barrier_pct": 103,
  "ki_barrier_pct": 80,
  "start_date": "2026-12-28",
  "maturity_date": "2027-12-28"
}
```

### 字段单位与约束
- `r`、`q`、`vol`：**小数**（`0.22` = 22% 年化波动率）。
- `ko_barrier_pct`、`ki_barrier_pct`：**百分数**（`103` = 103%）。填 `1.03` 会被 CLI 拦截。
