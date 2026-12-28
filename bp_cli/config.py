"""Lightweight configuration store for remote-first `bp` CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import CliError, EXIT_USAGE

DEFAULT_API_URL = "http://127.0.0.1:8000"


def config_path() -> Path:
    override = os.getenv("BP_CLI_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "bp-cli" / "config.json"


def normalize_api_url(raw: str) -> str:
    text = (raw or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CliError(
            f"无效的服务地址: {raw!r}",
            exit_code=EXIT_USAGE,
            hint="请传入完整的 HTTP/HTTPS 基址，例如: bp config set-url http://192.168.1.50:8000",
        )
    if parsed.username or parsed.password:
        raise CliError(
            "服务地址中不应包含用户名或密码",
            exit_code=EXIT_USAGE,
            hint="示例: bp config set-url http://192.168.1.50:8000",
        )
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise CliError(
            f"服务地址不应包含路径或查询参数: {raw!r}",
            exit_code=EXIT_USAGE,
            hint=f"请改为根地址: bp config set-url {parsed.scheme}://{parsed.netloc}",
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(
            f"配置文件读取失败 ({path}): {exc}",
            exit_code=EXIT_USAGE,
            hint=f"可修复或重建配置: bp config set-url http://<nas-ip>:8000",
        ) from exc


def save_config(data: dict[str, Any]) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_api_url(explicit: str | None = None) -> tuple[str, str]:
    """Return (api_url, source) following precedence: flag > env > config > default."""
    if explicit and explicit.strip():
        return normalize_api_url(explicit), "flag"
    env_url = os.getenv("BP_API_URL", "").strip()
    if env_url:
        return normalize_api_url(env_url), "env:BP_API_URL"
    cfg_url = str(load_config().get("api_url") or "").strip()
    if cfg_url:
        return normalize_api_url(cfg_url), f"config:{config_path()}"
    return DEFAULT_API_URL, "default"
