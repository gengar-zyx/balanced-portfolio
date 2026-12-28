---
name: bp-cli
description: >-
  通过远程免鉴权的 `bp` CLI 工具查询和分析 Balanced Portfolio（风险平价组合、回测绩效、目标持仓对账、
  指数估值与日频 MVI、A股/ETF/基金/指数日线与波动率/Beta、CFFEX 股指期货升贴水分位、宏观利率曲线、
  加密相关性、OTC 场外衍生品试算）。当用户想从局域网笔记本远程查行情/估值/组合/调仓、跑风险平价回测或 OTC 试算，
  或提到 `bp` CLI 时触发——无需配置任何 MCP 或令牌。
---

# Balanced Portfolio CLI (`bp`)

`bp` 是面向 LLM Agent 的**远程优先、单用户零鉴权**命令行工具（局域网/Tailscale 内直连 NAS 的 FastAPI `:8000`）。默认输出 `concise` 语义摘要，控制 Token 消耗并自带防呆校验。

## 首次配置（局域网笔记本）

```bash
# 保存 NAS 地址（仅需一次）
bp config set-url http://<nas-ip>:8000

# 一键检查连通性、鉴权模式、8类数据新鲜度
bp doctor
```

> NAS 服务端需在 `.env` 配置 `BP_SINGLE_USER_MODE=true` 和 `BP_API_BIND_IP=0.0.0.0`（仅限局域网/Tailscale，切勿暴露公网）。

## 核心工作流

### 1. 调仓巡检与持仓对账
1. `bp doctor` — 确认 8 类数据最新交易日，若存在滞后先告知用户。
2. `bp portfolio list` — 获取组合数字 ID 与状态。
3. `bp portfolio context <id-or-name>` — 一次拿到配置、绩效与最新目标权重。
4. `bp portfolio allocation <id-or-name> --basis latest_optimal` — 仅用于与外部实盘持仓比较偏离度（**明确区分「策略目标权重」与「实际账户持仓」**）。

### 2. 估值选基与建仓预演
1. `bp valuation overview --window 5y` — 看全市场温度（日频 MVI）与宽基分位。
2. `bp valuation inspect <code> --section trackers` — 查某指数的跟踪基金/ETF。
3. `bp asset search <关键词> --kind pool` — 查**回测可选池**（`symbol@source`）；查池外真实可买代码用 `--kind etf|fund|stock`。**严禁由指数代码猜 ETF 代码。**
4. `bp portfolio preview --spec-file /abs/path/spec.json` — 先做历史覆盖预检。
5. `bp portfolio create --spec-file /abs/path/spec.json --dry-run` — 先校验单位与结构，获准后再去掉 `--dry-run` 执行（默认 `--wait` 同步等待完成并打印摘要）。

### 3. 单标的深度研究 / 宏观与股指期货联动
- 日线/净值：`bp asset quotes <symbol> [--kind auto|stock|etf|index|fund] [--adjust hfq|bfq] [--from YYYY-MM-DD]`
- 风险指标：`bp asset risk <symbol> [--window-days 252]`
- 宏观利率：`bp macro rates`（列目录）/ `bp macro rates cn_10y_yield --from 2025-01-01 [--as-of YYYY-MM-DD]`
- 股指期货：`bp cffex status --variety IC --period 3Y`
- 加密相关性：`bp crypto status --section snapshot`
- 场外衍生品：`bp otc list` / `bp otc deal <id>` / `bp otc price --spec-file /abs/path/otc.json --dry-run`

## 常用全局选项（放在命令前后均可）

- `--format concise | detailed | json`（默认 `concise`，建议初筛一律用默认）
- `--out /abs/path/out.json`（大结果集落盘，stdout 仅返回路径与摘要）
- `--api-url http://<host>:<port>`（临时覆盖目标服务）

## 严格纪律

- 复权口径只支持 `hfq`（后复权，默认）或 `bfq`（不复权）；`qfq` 已彻底停用。
- 单位约定：利率/波动率/权重/偏离带为**小数**（`1.5%` → `0.015`）；`max_weight_pct` 与 `*_pct` 障碍线为**百分数**（`103%` → `103`）。详细模板按需读取 [references/spec-schemas.md](references/spec-schemas.md)。
- 写操作必须通过 `--spec-file <ABS_PATH>`（或 `--spec-file -` 走 stdin），不要在 Shell 参数里手写嵌套转义 JSON。
- 退出码语义：`0` 成功，`1` 网络/服务异常（按提示排查），`2` 参数/单位/名称歧义（修正后重试），`4` 资源不存在。
- 评测用例见 [references/evals.yaml](references/evals.yaml)。
