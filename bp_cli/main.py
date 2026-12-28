"""`bp` CLI entrypoint — remote-first, zero-auth (single-user LAN mode), Agent-friendly."""

from __future__ import annotations

import argparse
import sys
from typing import Any, Sequence

from . import __version__
from .client import BpClient
from .config import config_path, load_config, normalize_api_url, resolve_api_url, save_config
from .errors import CliError, EXIT_NOT_FOUND, EXIT_OK, EXIT_USAGE
from .formatters import (
    emit_output,
    render_allocation,
    render_asset_search,
    render_cffex_status,
    render_doctor,
    render_generic,
    render_macro_rates,
    render_portfolio_context,
    render_portfolio_list,
    render_quotes,
    render_risk,
    render_valuation_overview,
)
from .spec import load_spec_file, validate_otc_spec, validate_portfolio_spec


def _make_common_parser(*, suppress_defaults: bool = False) -> argparse.ArgumentParser:
    """Shared global options accepted both before and after any subcommand (Poka-yoke)."""
    default_val = argparse.SUPPRESS if suppress_defaults else None
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--api-url",
        default=default_val,
        help="覆盖服务端基址 (优先级: --api-url > BP_API_URL > config.json > http://127.0.0.1:8000)",
    )
    common.add_argument(
        "--format",
        dest="fmt",
        choices=("concise", "detailed", "json"),
        default=default_val,
        help="输出格式: concise(默认, 低Token) | detailed | json",
    )
    common.add_argument(
        "--out",
        default=default_val,
        help="将完整 JSON 结果写入指定文件路径，stdout 仅返回路径与摘要",
    )
    common.add_argument(
        "--timeout-sec",
        type=float,
        default=default_val,
        help="HTTP 请求超时秒数 (默认 30)",
    )
    return common


def _resolve_portfolio_id(client: BpClient, selector: str) -> int:
    raw = selector.strip()
    if raw.isdigit():
        return int(raw)
    data = client.get("/api/portfolios")
    items = data.get("portfolios") if isinstance(data, dict) else data
    items = items or []
    exact = [p for p in items if str(p.get("name") or "").strip() == raw]
    matches = exact or [p for p in items if raw.casefold() in str(p.get("name") or "").casefold()]
    if len(matches) == 1:
        return int(matches[0]["portfolio_id"])
    if not matches:
        raise CliError(
            f"未找到匹配组合: {raw!r}",
            exit_code=EXIT_NOT_FOUND,
            hint="运行 `bp portfolio list` 查看全部可用组合 ID。",
        )
    listing = "\n".join(
        f"  - #{p.get('portfolio_id')}  {p.get('name')} ({p.get('status')}, as_of={p.get('data_as_of_date') or 'N/A'})"
        for p in matches
    )
    first_id = matches[0]["portfolio_id"]
    raise CliError(
        f"组合名称 {raw!r} 存在歧义（匹配 {len(matches)} 个）:\n{listing}",
        exit_code=EXIT_USAGE,
        hint=f"请改用精确数字 ID，例如: bp portfolio context {first_id}",
    )


def _client(args: argparse.Namespace) -> BpClient:
    api_url, _src = resolve_api_url(args.api_url)
    return BpClient(api_url, timeout_sec=args.timeout_sec or 30.0)


def _fmt(args: argparse.Namespace) -> str:
    return args.fmt or "concise"


def _cmd_config_show(args: argparse.Namespace) -> int:
    api_url, source = resolve_api_url(args.api_url)
    payload = {"api_url": api_url, "source": source, "config_file": str(config_path()), "raw": load_config()}
    emit_output(
        payload,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: (
            f"API URL: {d['api_url']} (source={d['source']})\n"
            f"Config file: {d['config_file']}\n"
            f"Tip: Change server with `bp config set-url http://<nas-ip>:8000`."
        ),
    )
    return EXIT_OK


def _cmd_config_set_url(args: argparse.Namespace) -> int:
    url = normalize_api_url(args.url)
    cfg = load_config()
    cfg["api_url"] = url
    path = save_config(cfg)
    emit_output(
        {"api_url": url, "config_file": str(path)},
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: (
            f"Saved API URL: {d['api_url']} -> {d['config_file']}\n"
            f"Next: Run `bp doctor` to verify connectivity and data freshness."
        ),
    )
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    api_url, _src = resolve_api_url(args.api_url)
    with _client(args) as client:
        data = client.get("/api/cli/doctor")
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_doctor(d, api_url=api_url, detailed=False),
        detailed_fn=lambda d: render_doctor(d, api_url=api_url, detailed=True),
    )
    return EXIT_OK


def _cmd_asset_search(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(
            "/api/cli/assets/search",
            params={"q": args.query, "kind": args.kind, "limit": args.limit},
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_asset_search(d, detailed=False),
        detailed_fn=lambda d: render_asset_search(d, detailed=True),
        summary_hint=f"Matched {data.get('total')} assets for {args.query!r}.",
    )
    return EXIT_OK


def _cmd_asset_quotes(args: argparse.Namespace) -> int:
    if args.adjust.lower() == "qfq":
        raise CliError(
            "qfq 前复权已彻底停用（ddl/100）",
            exit_code=EXIT_USAGE,
            hint="请改为 `--adjust hfq`（后复权，默认）或 `--adjust bfq`（不复权）。",
        )
    with _client(args) as client:
        data = client.get(
            "/api/cli/assets/quotes",
            params={
                "symbol": args.symbol,
                "kind": args.kind,
                "adjust": args.adjust,
                "start": args.start,
                "end": args.end,
                "limit": args.limit,
            },
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_quotes(d, detailed=False),
        detailed_fn=lambda d: render_quotes(d, detailed=True),
        summary_hint=f"Returned {data.get('returned')} / {data.get('total_rows')} rows for {args.symbol}.",
    )
    return EXIT_OK


def _cmd_asset_risk(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(
            "/api/cli/assets/risk",
            params={"symbol": args.symbol, "kind": args.kind, "window_days": args.window_days},
        )
    emit_output(data, fmt=_fmt(args), out_path=args.out, concise_fn=render_risk)
    return EXIT_OK


def _cmd_valuation_overview(args: argparse.Namespace) -> int:
    with _client(args) as client:
        overview = client.get("/api/valuation/overview", params={"window": args.window})
        mvi = {}
        try:
            mvi = client.get("/api/valuation/published-mvi")
        except CliError:
            mvi = {}
    payload = {"window": args.window, "overview": overview, "mvi": mvi}
    emit_output(
        payload,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_valuation_overview(d, detailed=False),
        detailed_fn=lambda d: render_valuation_overview(d, detailed=True),
    )
    return EXIT_OK


def _cmd_valuation_inspect(args: argparse.Namespace) -> int:
    with _client(args) as client:
        if args.section == "history":
            data = client.get(
                f"/api/valuation/{args.code}/history",
                params={"window": args.window, "limit": args.limit},
            )
        else:
            detail = client.get(f"/api/valuation/{args.code}", params={"window": args.window})
            if args.section == "constituents":
                data = {"code": args.code, "constituents": detail.get("constituents")}
            elif args.section == "trackers":
                data = {"code": args.code, "trackers": detail.get("trackers") or detail.get("funds")}
            else:
                data = detail
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title=f"Valuation {args.code} ({args.section}):"),
        detailed_fn=lambda d: render_generic(d, title=f"Valuation {args.code} ({args.section}):", detailed=True),
    )
    return EXIT_OK


def _cmd_portfolio_list(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get("/api/portfolios")
    emit_output(data, fmt=_fmt(args), out_path=args.out, concise_fn=render_portfolio_list)
    return EXIT_OK


def _cmd_portfolio_context(args: argparse.Namespace) -> int:
    with _client(args) as client:
        pid = _resolve_portfolio_id(client, args.portfolio)
        data = client.get(
            f"/api/cli/portfolios/{pid}/context",
            params={"method": args.method, "benchmark": args.benchmark},
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_portfolio_context(d, detailed=False),
        detailed_fn=lambda d: render_portfolio_context(d, detailed=True),
    )
    return EXIT_OK


def _cmd_portfolio_allocation(args: argparse.Namespace) -> int:
    with _client(args) as client:
        pid = _resolve_portfolio_id(client, args.portfolio)
        data = client.get(
            f"/api/cli/portfolios/{pid}/allocation",
            params={"basis": args.basis, "method": args.method},
        )
    emit_output(data, fmt=_fmt(args), out_path=args.out, concise_fn=render_allocation)
    return EXIT_OK


def _cmd_portfolio_preview(args: argparse.Namespace) -> int:
    spec = validate_portfolio_spec(load_spec_file(args.spec_file), require_name=False)
    body = {"assets": spec.get("assets") or []}
    if spec.get("lookback_window") is not None:
        body["lookback_window"] = spec["lookback_window"]
    with _client(args) as client:
        data = client.post("/api/coverage/preview", json_body=body)
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title="Coverage Preview:"),
        detailed_fn=lambda d: render_generic(d, title="Coverage Preview:", detailed=True),
    )
    return EXIT_OK


def _cmd_portfolio_create(args: argparse.Namespace) -> int:
    spec = validate_portfolio_spec(load_spec_file(args.spec_file), require_name=True)
    if args.dry_run:
        emit_output(
            {"dry_run": True, "action": "portfolio.create", "payload": spec},
            fmt=_fmt(args),
            out_path=args.out,
            concise_fn=lambda d: (
                f"[DRY-RUN] Validated portfolio create spec: name={spec.get('name')!r}, "
                f"assets={len(spec.get('assets') or [])}, method={spec.get('method') or 'default'}\n"
                f"Next: Remove `--dry-run` to create and run backtest."
            ),
        )
        return EXIT_OK
    with _client(args) as client:
        created = client.post("/api/portfolios", json_body=spec)
        task_id = created.get("task_id")
        pid = created.get("portfolio_id")
        if args.wait and task_id:
            client.wait_task(str(task_id), timeout_sec=args.wait_timeout)
            data = client.get(f"/api/cli/portfolios/{pid}/context")
            emit_output(
                data,
                fmt=_fmt(args),
                out_path=args.out,
                concise_fn=lambda d: render_portfolio_context(d, detailed=False),
                detailed_fn=lambda d: render_portfolio_context(d, detailed=True),
            )
            return EXIT_OK
    emit_output(
        created,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: (
            f"Created portfolio #{d.get('portfolio_id')} (task_id={d.get('task_id')}, status={d.get('status')}).\n"
            f"Next: Check results with `bp portfolio context {d.get('portfolio_id')}`."
        ),
    )
    return EXIT_OK


def _cmd_portfolio_update(args: argparse.Namespace) -> int:
    spec = validate_portfolio_spec(load_spec_file(args.spec_file), require_name=False)
    if args.dry_run:
        emit_output(
            {"dry_run": True, "action": "portfolio.update", "target": args.portfolio, "payload": spec},
            fmt=_fmt(args),
            out_path=args.out,
            concise_fn=lambda d: (
                f"[DRY-RUN] Validated portfolio update spec for {args.portfolio!r}.\n"
                f"Next: Remove `--dry-run` to apply and trigger backtest."
            ),
        )
        return EXIT_OK
    with _client(args) as client:
        pid = _resolve_portfolio_id(client, args.portfolio)
        updated = client.put(f"/api/portfolios/{pid}", json_body=spec)
        task_id = updated.get("task_id")
        if args.wait and task_id:
            client.wait_task(str(task_id), timeout_sec=args.wait_timeout)
            data = client.get(f"/api/cli/portfolios/{pid}/context")
            emit_output(
                data,
                fmt=_fmt(args),
                out_path=args.out,
                concise_fn=lambda d: render_portfolio_context(d, detailed=False),
                detailed_fn=lambda d: render_portfolio_context(d, detailed=True),
            )
            return EXIT_OK
    emit_output(
        updated,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: f"Updated portfolio #{pid} (task_id={d.get('task_id')}).",
    )
    return EXIT_OK


def _cmd_portfolio_recompute(args: argparse.Namespace) -> int:
    with _client(args) as client:
        pid = _resolve_portfolio_id(client, args.portfolio)
        res = client.post(f"/api/portfolios/{pid}/recompute")
        task_id = res.get("task_id")
        if args.wait and task_id:
            client.wait_task(str(task_id), timeout_sec=args.wait_timeout)
            data = client.get(f"/api/cli/portfolios/{pid}/context")
            emit_output(
                data,
                fmt=_fmt(args),
                out_path=args.out,
                concise_fn=lambda d: render_portfolio_context(d, detailed=False),
                detailed_fn=lambda d: render_portfolio_context(d, detailed=True),
            )
            return EXIT_OK
    emit_output(
        res,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: f"Queued recompute for portfolio #{pid} (task_id={d.get('task_id')}).",
    )
    return EXIT_OK


def _cmd_basket_list(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get("/api/baskets", params={"scope": args.scope})
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title="Baskets:"),
        detailed_fn=lambda d: render_generic(d, title="Baskets:", detailed=True),
    )
    return EXIT_OK


def _cmd_basket_get(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(f"/api/baskets/{args.basket_id}")
    if args.section != "summary" and isinstance(data, dict):
        result = data.get("latest_result") or {}
        if args.section == "nav":
            data = {"basket_id": args.basket_id, "nav": result.get("nav")}
        elif args.section == "rebalances":
            data = {"basket_id": args.basket_id, "rebalances": result.get("rebalances")}
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title=f"Basket #{args.basket_id} ({args.section}):"),
        detailed_fn=lambda d: render_generic(d, title=f"Basket #{args.basket_id} ({args.section}):", detailed=True),
    )
    return EXIT_OK


def _cmd_cffex_status(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(
            "/api/cli/cffex/status",
            params={"variety": args.variety, "period": args.period},
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_cffex_status(d, detailed=False),
        detailed_fn=lambda d: render_cffex_status(d, detailed=True),
    )
    return EXIT_OK


def _cmd_cffex_history(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(
            "/api/cffex/history",
            params={
                "variety": args.variety,
                "start_date": args.start,
                "end_date": args.end,
                "days": args.days,
            },
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title="CFFEX History:"),
        detailed_fn=lambda d: render_generic(d, title="CFFEX History:", detailed=True),
    )
    return EXIT_OK


def _cmd_macro_rates(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(
            "/api/cli/macro/rates",
            params={
                "series": args.series,
                "start": args.start,
                "end": args.end,
                "as_of": args.as_of,
                "limit": args.limit,
            },
        )
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_macro_rates(d, detailed=False),
        detailed_fn=lambda d: render_macro_rates(d, detailed=True),
    )
    return EXIT_OK


def _cmd_crypto_status(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get("/api/crypto/correlation", params={"section": args.section})
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title=f"Crypto Correlation ({args.section}):"),
        detailed_fn=lambda d: render_generic(d, title=f"Crypto Correlation ({args.section}):", detailed=True),
    )
    return EXIT_OK


def _cmd_otc_list(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get("/api/otc/deals")
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title="OTC Deals:"),
        detailed_fn=lambda d: render_generic(d, title="OTC Deals:", detailed=True),
    )
    return EXIT_OK


def _cmd_otc_deal(args: argparse.Namespace) -> int:
    with _client(args) as client:
        data = client.get(f"/api/otc/deals/{args.deal_id}")
    if args.section != "summary" and isinstance(data, dict):
        result = data.get("result") or data.get("latest_result") or {}
        if args.section == "events":
            data = {"deal_id": args.deal_id, "events": result.get("events")}
        elif args.section == "chart":
            data = {"deal_id": args.deal_id, "chart": result.get("chart")}
    emit_output(
        data,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title=f"OTC Deal #{args.deal_id} ({args.section}):"),
        detailed_fn=lambda d: render_generic(d, title=f"OTC Deal #{args.deal_id} ({args.section}):", detailed=True),
    )
    return EXIT_OK


def _cmd_otc_price(args: argparse.Namespace) -> int:
    spec = validate_otc_spec(load_spec_file(args.spec_file))
    if args.dry_run:
        emit_output(
            {"dry_run": True, "action": "otc.price", "payload": spec},
            fmt=_fmt(args),
            out_path=args.out,
            concise_fn=lambda d: (
                f"[DRY-RUN] Validated OTC pricing spec (product={spec.get('product') or spec.get('structure')}).\n"
                f"Next: Remove `--dry-run` to execute pricing."
            ),
        )
        return EXIT_OK
    with _client(args) as client:
        res = client.post("/api/otc/price", json_body=spec)
        task_id = res.get("task_id")
        if args.wait and task_id:
            task = client.wait_task(str(task_id), status_path="/api/otc/tasks", timeout_sec=args.wait_timeout)
            emit_output(
                task,
                fmt=_fmt(args),
                out_path=args.out,
                concise_fn=lambda d: render_generic(d, title=f"OTC Pricing Result (task={task_id}):"),
                detailed_fn=lambda d: render_generic(d, title=f"OTC Pricing Result (task={task_id}):", detailed=True),
            )
            return EXIT_OK
    emit_output(
        res,
        fmt=_fmt(args),
        out_path=args.out,
        concise_fn=lambda d: render_generic(d, title="OTC Pricing:"),
        detailed_fn=lambda d: render_generic(d, title="OTC Pricing:", detailed=True),
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    root_common = _make_common_parser(suppress_defaults=False)
    common = _make_common_parser(suppress_defaults=True)
    parser = argparse.ArgumentParser(
        prog="bp",
        parents=[root_common],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Balanced Portfolio 远程优先 Agent CLI（局域网单用户免鉴权）。\n"
            "首次配置: bp config set-url http://<nas-ip>:8000 && bp doctor"
        ),
        epilog=(
            "高频工作流示例:\n"
            "  bp doctor\n"
            "  bp asset search 沪深300 --kind pool\n"
            "  bp asset quotes 510300 --kind etf --adjust hfq --from 2025-01-01\n"
            "  bp portfolio context 2\n"
            "  bp cffex status --variety IC --period 3Y\n"
            "  bp macro rates cn_10y_yield --from 2025-01-01\n"
            "\n退出码: 0=成功  1=网络/服务异常  2=参数/单位/歧义错误  4=资源不存在"
        ),
    )
    parser.add_argument("--version", action="version", version=f"bp {__version__}")

    sub = parser.add_subparsers(dest="resource", required=True)

    # config
    p_cfg = sub.add_parser("config", help="查看或配置远程 NAS 服务地址", parents=[common])
    sub_cfg = p_cfg.add_subparsers(dest="action", required=True)
    p_cfg_show = sub_cfg.add_parser("show", help="查看当前生效的 API URL 与来源", parents=[common])
    p_cfg_show.set_defaults(func=_cmd_config_show)
    p_cfg_set = sub_cfg.add_parser("set-url", help="保存默认远程 API 地址 (如 http://192.168.1.50:8000)", parents=[common])
    p_cfg_set.add_argument("url", help="FastAPI 服务根地址 (http://host:port)")
    p_cfg_set.set_defaults(func=_cmd_config_set_url)

    # doctor
    p_doc = sub.add_parser("doctor", help="一键检查连通性、鉴权模式、8类数据新鲜度与能力枚举", parents=[common])
    p_doc.set_defaults(func=_cmd_doctor)

    # asset
    p_asset = sub.add_parser("asset", help="检索资产池/证券目录、查询日线行情与波动率风险", parents=[common])
    sub_asset = p_asset.add_subparsers(dest="action", required=True)
    p_as = sub_asset.add_parser("search", help="统一检索回测可选池、全市场股票/ETF/基金与指数", parents=[common])
    p_as.add_argument("query", help="代码或名称关键词")
    p_as.add_argument("--kind", choices=("all", "pool", "stock", "etf", "fund", "index"), default="all")
    p_as.add_argument("--limit", type=int, default=10, help="最多返回条数 (1..50, 默认 10)")
    p_as.set_defaults(func=_cmd_asset_search)

    p_aq = sub_asset.add_parser("quotes", help="查询单只股票/ETF/指数日线或公募基金净值 (单源不混拼)", parents=[common])
    p_aq.add_argument("symbol", help="证券代码 (如 510300, 600519, 000300, 000001)")
    p_aq.add_argument("--kind", choices=("auto", "stock", "etf", "index", "fund"), default="auto")
    p_aq.add_argument("--adjust", default="hfq", help="复权口径: hfq(默认) | bfq (qfq 已停用)")
    p_aq.add_argument("--from", dest="start", default=None, help="起始日期 YYYY-MM-DD")
    p_aq.add_argument("--to", dest="end", default=None, help="结束日期 YYYY-MM-DD")
    p_aq.add_argument("--limit", type=int, default=120, help="最多返回最新 N 行 (1..500, 默认 120)")
    p_aq.set_defaults(func=_cmd_asset_quotes)

    p_ar = sub_asset.add_parser("risk", help="计算股票/ETF 波动率与 Beta，或查询基金跟踪误差", parents=[common])
    p_ar.add_argument("symbol", help="证券代码")
    p_ar.add_argument("--kind", choices=("auto", "stock", "etf", "fund"), default="auto")
    p_ar.add_argument("--window-days", type=int, default=252, help="滚动交易日窗口 (60..504, 默认 252)")
    p_ar.set_defaults(func=_cmd_asset_risk)

    # valuation
    p_val = sub.add_parser("valuation", help="指数估值概览、日频 MVI 与单指数深度详情", parents=[common])
    sub_val = p_val.add_subparsers(dest="action", required=True)
    p_vo = sub_val.add_parser("overview", help="全市场估值概览 + 新版日频 MVI", parents=[common])
    p_vo.add_argument("--window", choices=("1y", "3y", "5y", "10y", "all"), default="5y")
    p_vo.set_defaults(func=_cmd_valuation_overview)

    p_vi = sub_val.add_parser("inspect", help="单只指数估值详情、历史、成分或跟踪基金", parents=[common])
    p_vi.add_argument("code", help="指数代码 (如 000300)")
    p_vi.add_argument("--section", choices=("summary", "history", "constituents", "trackers"), default="summary")
    p_vi.add_argument("--window", choices=("1y", "3y", "5y", "10y", "all"), default="5y")
    p_vi.add_argument("--limit", type=int, default=60)
    p_vi.set_defaults(func=_cmd_valuation_inspect)

    # portfolio
    p_pf = sub.add_parser("portfolio", help="风险平价组合查询、目标持仓对账、预览与回测执行", parents=[common])
    sub_pf = p_pf.add_subparsers(dest="action", required=True)
    p_pfl = sub_pf.add_parser("list", help="列出全部可见组合与状态", parents=[common])
    p_pfl.set_defaults(func=_cmd_portfolio_list)

    p_pfc = sub_pf.add_parser("context", help="一次返回组合配置、回测绩效与最新目标持仓", parents=[common])
    p_pfc.add_argument("portfolio", help="组合数字 ID 或名称关键词")
    p_pfc.add_argument("--method", default=None, help="指定优化方法")
    p_pfc.add_argument("--benchmark", default=None, help="指定基准代码")
    p_pfc.set_defaults(func=_cmd_portfolio_context)

    p_pfa = sub_pf.add_parser("allocation", help="读取策略目标持仓权重（用于实盘偏离度对账）", parents=[common])
    p_pfa.add_argument("portfolio", help="组合数字 ID 或名称关键词")
    p_pfa.add_argument("--basis", choices=("last_rebalance", "latest_optimal"), default="last_rebalance")
    p_pfa.add_argument("--method", default=None)
    p_pfa.set_defaults(func=_cmd_portfolio_allocation)

    p_pfp = sub_pf.add_parser("preview", help="创建前预检候选资产的历史数据覆盖区间", parents=[common])
    p_pfp.add_argument("--spec-file", required=True, help="JSON/YAML 文件路径（传 - 从 stdin 读取）")
    p_pfp.set_defaults(func=_cmd_portfolio_preview)

    for act, help_txt, fn in (
        ("create", "创建组合并自动执行回测（支持 --dry-run / 默认同步等待）", _cmd_portfolio_create),
        ("update", "更新组合配置并重算回测（支持 --dry-run / 默认同步等待）", _cmd_portfolio_update),
    ):
        p_act = sub_pf.add_parser(act, help=help_txt, parents=[common])
        if act == "update":
            p_act.add_argument("portfolio", help="组合数字 ID 或名称关键词")
        p_act.add_argument("--spec-file", required=True, help="JSON/YAML 参数文件路径（传 - 从 stdin 读取）")
        p_act.add_argument("--dry-run", action="store_true", help="仅做本地单位与结构校验，不写库")
        g = p_act.add_mutually_exclusive_group()
        g.add_argument("--wait", dest="wait", action="store_true", default=True, help="同步等待回测完成并返回摘要(默认)")
        g.add_argument("--no-wait", dest="wait", action="store_false", help="仅入队并立即返回 task_id")
        p_act.add_argument("--wait-timeout", type=float, default=180.0, help="同步等待超时秒数 (默认 180)")
        p_act.set_defaults(func=fn)

    p_pfr = sub_pf.add_parser("recompute", help="重算已有组合回测", parents=[common])
    p_pfr.add_argument("portfolio", help="组合数字 ID 或名称关键词")
    g_re = p_pfr.add_mutually_exclusive_group()
    g_re.add_argument("--wait", dest="wait", action="store_true", default=True)
    g_re.add_argument("--no-wait", dest="wait", action="store_false")
    p_pfr.add_argument("--wait-timeout", type=float, default=180.0)
    p_pfr.set_defaults(func=_cmd_portfolio_recompute)

    # basket
    p_bk = sub.add_parser("basket", help="一篮子组合查询", parents=[common])
    sub_bk = p_bk.add_subparsers(dest="action", required=True)
    p_bkl = sub_bk.add_parser("list", help="列出一篮子组合", parents=[common])
    p_bkl.add_argument("--scope", choices=("all", "demo", "mine"), default="all")
    p_bkl.set_defaults(func=_cmd_basket_list)
    p_bkg = sub_bk.add_parser("get", help="查看单个一篮子组合详情", parents=[common])
    p_bkg.add_argument("basket_id", type=int)
    p_bkg.add_argument("--section", choices=("summary", "nav", "rebalances"), default="summary")
    p_bkg.set_defaults(func=_cmd_basket_get)

    # cffex
    p_cf = sub.add_parser("cffex", help="中金所股指期货快照、升贴水分位与历史", parents=[common])
    sub_cf = p_cf.add_subparsers(dest="action", required=True)
    p_cfs = sub_cf.add_parser("status", help="一次返回最新确认收盘快照与历史升贴水分位", parents=[common])
    p_cfs.add_argument("--variety", choices=("IF", "IH", "IC", "IM"), default=None)
    p_cfs.add_argument("--period", choices=("3M", "6M", "1Y", "3Y", "5Y"), default="3Y")
    p_cfs.set_defaults(func=_cmd_cffex_status)
    p_cfh = sub_cf.add_parser("history", help="查询历史升贴水走势", parents=[common])
    p_cfh.add_argument("--variety", choices=("IF", "IH", "IC", "IM"), default=None)
    p_cfh.add_argument("--from", dest="start", default=None)
    p_cfh.add_argument("--to", dest="end", default=None)
    p_cfh.add_argument("--days", type=int, default=120)
    p_cfh.set_defaults(func=_cmd_cffex_history)

    # macro
    p_mc = sub.add_parser("macro", help="宏观利率与利差曲线（支持 PIT as_of）", parents=[common])
    sub_mc = p_mc.add_subparsers(dest="action", required=True)
    p_mcr = sub_mc.add_parser("rates", help="不传 series 列目录；传 series 查历史", parents=[common])
    p_mcr.add_argument("series", nargs="?", default=None, help="序列代码 (如 cn_10y_yield, us_10y_2y_spread)")
    p_mcr.add_argument("--from", dest="start", default=None, help="起始日期 YYYY-MM-DD")
    p_mcr.add_argument("--to", dest="end", default=None, help="结束日期 YYYY-MM-DD")
    p_mcr.add_argument("--as-of", dest="as_of", default=None, help="PIT 时点 YYYY-MM-DD 或 ISO8601")
    p_mcr.add_argument("--limit", type=int, default=120, help="最多返回条数 (1..500, 默认 120)")
    p_mcr.set_defaults(func=_cmd_macro_rates)

    # crypto
    p_cr = sub.add_parser("crypto", help="加密资产与美元相关性看板", parents=[common])
    sub_cr = p_cr.add_subparsers(dest="action", required=True)
    p_crs = sub_cr.add_parser("status", help="查询相关性快照/滚动/滞后序列", parents=[common])
    p_crs.add_argument("--section", choices=("snapshot", "rolling", "lagged"), default="snapshot")
    p_crs.set_defaults(func=_cmd_crypto_status)

    # otc
    p_otc = sub.add_parser("otc", help="场外衍生品合约查询与临时试算定价", parents=[common])
    sub_otc = p_otc.add_subparsers(dest="action", required=True)
    p_ol = sub_otc.add_parser("list", help="列出存续 OTC 合约与示例", parents=[common])
    p_ol.set_defaults(func=_cmd_otc_list)
    p_od = sub_otc.add_parser("deal", help="查看单笔 OTC 合约与定价结果", parents=[common])
    p_od.add_argument("deal_id", type=int)
    p_od.add_argument("--section", choices=("summary", "events", "chart"), default="summary")
    p_od.set_defaults(func=_cmd_otc_deal)
    p_op = sub_otc.add_parser("price", help="基于 spec 文件执行 OTC 临时试算定价", parents=[common])
    p_op.add_argument("--spec-file", required=True, help="JSON/YAML 参数文件路径（传 - 从 stdin 读取）")
    p_op.add_argument("--dry-run", action="store_true")
    g_otc = p_op.add_mutually_exclusive_group()
    g_otc.add_argument("--wait", dest="wait", action="store_true", default=True)
    g_otc.add_argument("--no-wait", dest="wait", action="store_false")
    p_op.add_argument("--wait-timeout", type=float, default=180.0)
    p_op.set_defaults(func=_cmd_otc_price)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    try:
        return int(args.func(args))
    except CliError as exc:
        print(exc.format_text(), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("Error: 操作已中断", file=sys.stderr)
        return 130
