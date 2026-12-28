"""Lightweight HTTP client for remote LAN / Tailscale Balanced Portfolio API."""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import httpx

from .errors import CliError, EXIT_NOT_FOUND, EXIT_RUNTIME, EXIT_USAGE


class BpClient:
    """Thin httpx client that sends zero auth headers by default (single-user LAN mode)."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_sec: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        headers: dict[str, str] = {"Accept": "application/json"}
        # Optional pass-through when server explicitly enforces internal secret or multi-user mode.
        internal_secret = os.getenv("BP_INTERNAL_SECRET", "").strip()
        if internal_secret:
            headers["X-Internal-Secret"] = internal_secret
        api_token = os.getenv("BP_API_TOKEN", "").strip()
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout_sec,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "BpClient":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _raise_for_status(self, response: httpx.Response, method: str, path: str) -> None:
        if 200 <= response.status_code < 300:
            return
        detail = ""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                detail = str(payload.get("detail") or payload.get("error") or "")
        except ValueError:
            detail = (response.text or "").strip()[:300]

        status = response.status_code
        if status == 404:
            raise CliError(
                detail or f"未找到资源: {method} {path} (HTTP 404)",
                exit_code=EXIT_NOT_FOUND,
                hint="请先运行对应的 `list` / `search` 命令确认 ID 或代码。",
            )
        if status in (400, 422):
            raise CliError(
                detail or f"请求参数无效: {method} {path} (HTTP {status})",
                exit_code=EXIT_USAGE,
                hint="请检查参数格式与单位（利率用小数 0.015，*_pct 用百分数），运行 `bp doctor` 查看合法枚举。",
            )
        if status == 401:
            raise CliError(
                detail or "服务要求登录鉴权 (HTTP 401)",
                exit_code=EXIT_RUNTIME,
                hint=(
                    "若为个人局域网单用户部署，请在 NAS 服务端 `.env` 设置 "
                    "`BP_SINGLE_USER_MODE=true` 后重启 API；多用户模式请导出 `BP_API_TOKEN`。"
                ),
            )
        if status == 403:
            raise CliError(
                detail or "服务拒绝访问 (HTTP 403)",
                exit_code=EXIT_RUNTIME,
                hint="若后端开启了 `BP_INTERNAL_SECRET`，请在客户端环境变量中同步设置或取消该限制。",
            )
        if status == 409:
            raise CliError(
                detail or f"当前状态冲突: {method} {path} (HTTP 409)",
                exit_code=EXIT_RUNTIME,
                hint="若组合正在运行回测，请稍候完成再修改或重试。",
            )
        raise CliError(
            detail or f"服务端异常 (HTTP {status}): {method} {path}",
            exit_code=EXIT_RUNTIME,
            hint=f"请检查 NAS API 健康状态: bp doctor --api-url {self.base_url}",
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = self._client.request(method, path, params=clean_params, json=json_body)
        except httpx.ConnectError as exc:
            raise CliError(
                f"无法连接到 Balanced Portfolio 服务 {self.base_url} ({exc})",
                exit_code=EXIT_RUNTIME,
                hint=(
                    "1) 确认局域网地址正确: `bp config set-url http://<nas-ip>:8000`\n"
                    "     2) 确认 NAS 侧 `.env` 已配置 `BP_API_BIND_IP=0.0.0.0` 与 `BP_SINGLE_USER_MODE=true` 且防火墙放行端口\n"
                    "     3) 用 `bp doctor` 验证连通性"
                ),
            ) from exc
        except httpx.TimeoutException as exc:
            raise CliError(
                f"请求超时 ({self.timeout_sec:.0f}s): {method} {self.base_url}{path}",
                exit_code=EXIT_RUNTIME,
                hint="请检查 NAS 负载与网络连通性，或通过 `--timeout-sec` 增大超时。",
            ) from exc
        except httpx.HTTPError as exc:
            raise CliError(
                f"网络请求失败: {exc}",
                exit_code=EXIT_RUNTIME,
                hint=f"请检查服务地址 {self.base_url} 是否可达。",
            ) from exc

        self._raise_for_status(response, method, path)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise CliError(
                f"服务返回了非 JSON 响应: {method} {path}",
                exit_code=EXIT_RUNTIME,
                hint=f"请确认 {self.base_url} 指向的是 FastAPI 后端（默认 8000 端口）而非网页前端。",
            ) from exc

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, json_body: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, json_body=json_body)

    def put(self, path: str, json_body: dict[str, Any] | None = None) -> Any:
        return self.request("PUT", path, json_body=json_body)

    def wait_task(
        self,
        task_id: str,
        *,
        status_path: str = "/api/tasks",
        timeout_sec: float = 180.0,
        poll_interval: float = 1.5,
    ) -> dict[str, Any]:
        """Poll a background compute task until completion, printing progress to stderr."""
        deadline = time.monotonic() + timeout_sec
        last_msg = ""
        while True:
            data = self.get(f"{status_path}/{task_id}")
            state = str(data.get("status") or data.get("state") or "").lower()
            msg = str(data.get("message") or "")
            if msg and msg != last_msg:
                print(f"[wait] task={task_id} status={state} {msg}", file=sys.stderr, flush=True)
                last_msg = msg
            if state in ("success", "done", "completed"):
                return data
            if state in ("failed", "error"):
                err = str(data.get("error") or msg or "后台任务执行失败")
                raise CliError(
                    f"任务 {task_id} 失败: {err}",
                    exit_code=EXIT_RUNTIME,
                    hint="请检查参数与数据覆盖率（`bp doctor`），修正后重试。",
                )
            if time.monotonic() >= deadline:
                raise CliError(
                    f"等待任务 {task_id} 超时 ({timeout_sec:.0f}s，当前状态: {state or 'unknown'})",
                    exit_code=EXIT_RUNTIME,
                    hint=f"任务可能仍在 NAS 上执行；稍后可调 `GET {status_path}/{task_id}` 或 `bp portfolio list` 查看状态。",
                )
            time.sleep(poll_interval)
