"""Spec file loader with Poka-yoke unit & constraint validation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .errors import CliError, EXIT_USAGE


def load_spec_file(spec_path: str) -> dict[str, Any]:
    """Load JSON or YAML spec from an absolute/relative path or '-' (stdin)."""
    if spec_path == "-":
        raw = sys.stdin.read()
        source = "<stdin>"
    else:
        path = Path(spec_path).expanduser()
        if not path.is_file():
            raise CliError(
                f"找不到参数文件: {path.resolve()}",
                exit_code=EXIT_USAGE,
                hint="请确认绝对路径正确，或使用 `--spec-file -` 从 stdin 传入 JSON/YAML。",
            )
        raw = path.read_text(encoding="utf-8")
        source = str(path.resolve())

    text = raw.strip()
    if not text:
        raise CliError(
            f"参数文件为空: {source}",
            exit_code=EXIT_USAGE,
            hint="请提供合法的 JSON 或 YAML 对象（参考 skills/bp-cli/references/spec-schemas.md）。",
        )

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as json_err:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise CliError(
                f"无法解析 JSON 参数文件 {source}: {json_err.msg} (line {json_err.lineno})",
                exit_code=EXIT_USAGE,
                hint="请改为合法 JSON，或安装 PyYAML (`pip install pyyaml`) 以支持 YAML。",
            ) from exc
        try:
            parsed = yaml.safe_load(text)
        except Exception as yaml_err:  # noqa: BLE001
            raise CliError(
                f"无法解析 YAML/JSON 参数文件 {source}: {yaml_err}",
                exit_code=EXIT_USAGE,
                hint="请检查缩进、引号或改用标准 JSON。",
            ) from yaml_err

    if not isinstance(parsed, dict):
        raise CliError(
            f"参数文件根节点必须是对象 (dict): {source}",
            exit_code=EXIT_USAGE,
            hint='示例: {"name": "我的组合", "assets": [...]}',
        )
    return parsed


def validate_portfolio_spec(spec: dict[str, Any], *, require_name: bool = True) -> dict[str, Any]:
    """Validate common unit mistakes before sending to the NAS backend."""
    if require_name and not str(spec.get("name") or "").strip():
        raise CliError(
            "组合参数缺少必填字段 `name`",
            exit_code=EXIT_USAGE,
            hint='请在 spec 文件中补充 `"name": "组合名称"`。',
        )

    rf = spec.get("risk_free_rate")
    if rf is not None:
        try:
            rf_val = float(rf)
        except (TypeError, ValueError) as exc:
            raise CliError(
                f"risk_free_rate 必须是小数数字，当前值: {rf!r}",
                exit_code=EXIT_USAGE,
                hint="例如 1.5% 应写为 `0.015`。",
            ) from exc
        if rf_val > 0.5 or rf_val < -0.1:
            raise CliError(
                f"risk_free_rate={rf_val} 超出合理小数范围（疑似填成了百分数）",
                exit_code=EXIT_USAGE,
                hint=f"所有利率字段使用小数单位：例如 {rf_val}% 应写为 `{round(rf_val / 100.0, 6)}`。",
            )

    band = spec.get("rebalance_band")
    if band is not None:
        band_val = float(band)
        if band_val > 1.0 or band_val < 0.0:
            raise CliError(
                f"rebalance_band={band_val} 必须是 0~1 的小数（疑似填成了百分数）",
                exit_code=EXIT_USAGE,
                hint=f"例如 5% 应写为 `0.05`（而非 `5`）。",
            )

    max_w = spec.get("max_weight_pct")
    if max_w is not None:
        max_w_val = float(max_w)
        if 0 < max_w_val <= 1.0:
            raise CliError(
                f"max_weight_pct={max_w_val} 疑似填成了小数",
                exit_code=EXIT_USAGE,
                hint=f"max_weight_pct 使用百分数单位：例如 {int(round(max_w_val * 100))}% 应写为 `{max_w_val * 100:g}`。",
            )

    assets = spec.get("assets")
    if assets is not None:
        if not isinstance(assets, list) or not assets:
            raise CliError(
                "assets 必须是非空数组",
                exit_code=EXIT_USAGE,
                hint='示例: [{"symbol": "510300", "source": "etf_em", "quadrant": "overheat"}]',
            )
        for idx, item in enumerate(assets):
            if not isinstance(item, dict) or not item.get("symbol") or not item.get("source"):
                raise CliError(
                    f"assets[{idx}] 缺少必填的 symbol 或 source",
                    exit_code=EXIT_USAGE,
                    hint="请先运行 `bp asset search <关键词> --kind pool` 获取准确 symbol 与 source。",
                )
            if str(item.get("adjust") or "").lower() == "qfq":
                raise CliError(
                    f"assets[{idx}] 使用了已停用的复权口径 adjust='qfq'",
                    exit_code=EXIT_USAGE,
                    hint="仅允许 `hfq`（后复权）或 `bfq`（不复权）。",
                )
    return spec


def validate_otc_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate common OTC pricing unit mistakes before submission."""
    for field in ("r", "rf", "q", "vol", "volatility"):
        if field in spec and spec[field] is not None:
            val = float(spec[field])
            if val > 2.0:
                raise CliError(
                    f"OTC 参数 {field}={val} 超出合理小数范围（疑似填成了百分数）",
                    exit_code=EXIT_USAGE,
                    hint=f"利率与波动率使用小数单位：例如 {val}% 应写为 `{round(val / 100.0, 6)}`。",
                )
    for field in ("ko_barrier_pct", "ki_barrier_pct", "barrier_pct"):
        if field in spec and spec[field] is not None:
            val = float(spec[field])
            if 0 < val <= 3.0:
                raise CliError(
                    f"OTC 参数 {field}={val} 疑似填成了小数",
                    exit_code=EXIT_USAGE,
                    hint=f"*_pct 敲出/敲入线使用百分数单位：103% 应写为 `103`（而非 `1.03`）。",
                )
    return spec
