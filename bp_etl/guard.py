"""资源守护：单机内存检查 + 重活全局互斥锁（防止并行重任务把 2C/3.7GB 生产机打爆）。

背景：2026-11-24 生产事故——A 股 hfq 重建 + ETF 全量 + 临时 L3 抽样同时跑，内存耗尽导致
PostgreSQL 异常终止。本模块提供：
- `mem_available_mb()`：读取 /proc/meminfo MemAvailable（Linux；其它平台返回 None）；
- `require_memory(min_mb=700)`：低于阈值抛 `MemoryGuardError`（调用方应排队/放弃）；
- `heavy_lock(path="/tmp/bp_etl-heavy.lock")`：fcntl.flock 非阻塞互斥，保证任意时刻只有一个
  重 ETL 进程（rebuild/全量 run）；拿不到锁抛 `HeavyJobBusy`；非 POSIX 平台退化为进程内锁。
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)

DEFAULT_MIN_MB = 700
DEFAULT_LOCK_PATH = "/tmp/bp_etl-heavy.lock"
PG_HEAVY_LOCK_KEY = 704_202_612
_UNLIMITED_BYTES = 1 << 50
_PROCESS_LOCK = threading.Lock()


class MemoryGuardError(RuntimeError):
    """可用内存低于安全阈值（默认 700MB），拒绝启动重活。"""


class HeavyJobBusy(RuntimeError):
    """已有另一个重 ETL 进程在运行（全局互斥锁被占用）。"""


def read_meminfo() -> dict[str, int] | None:
    path = "/proc/meminfo"
    if not os.path.exists(path):
        return None
    values: dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                parts = line.split(":", 1)
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                value = parts[1].strip().split()[0]
                try:
                    values[key] = int(value)
                except ValueError:
                    continue
    except OSError:
        return None
    return values


def _read_int_file(path: str) -> int | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read().strip()
        if not raw or raw == "max":
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def cgroup_available_mb() -> int | None:
    """读取容器 cgroup v2/v1 剩余可用内存（MB）；无限制或非容器环境返回 None。"""
    # cgroup v2
    max_bytes = _read_int_file("/sys/fs/cgroup/memory.max")
    cur_bytes = _read_int_file("/sys/fs/cgroup/memory.current")
    if max_bytes is not None and cur_bytes is not None and 0 < max_bytes < _UNLIMITED_BYTES:
        return max(0, int((max_bytes - cur_bytes) // (1024 * 1024)))
    # cgroup v1 fallback
    v1_limit = _read_int_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    v1_usage = _read_int_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if v1_limit is not None and v1_usage is not None and 0 < v1_limit < _UNLIMITED_BYTES:
        return max(0, int((v1_limit - v1_usage) // (1024 * 1024)))
    return None


def mem_available_mb() -> int | None:
    values = read_meminfo()
    host_mb = int(values["MemAvailable"] // 1024) if values and "MemAvailable" in values else None
    cg_mb = cgroup_available_mb()
    if host_mb is not None and cg_mb is not None:
        return min(host_mb, cg_mb)
    return cg_mb if cg_mb is not None else host_mb


def require_memory(min_mb: int = DEFAULT_MIN_MB) -> None:
    available = mem_available_mb()
    if available is None:
        return  # 非 Linux（本地开发）不阻断
    if available < min_mb:
        raise MemoryGuardError(
            f"可用内存 {available}MB < 安全阈值 {min_mb}MB，拒绝启动重 ETL（请等待重活结束/扩容）"
        )


def _use_pg_lock(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    return os.getenv("BP_ETL_PG_LOCK", "").strip().lower() in {"1", "true", "yes", "on"}


@contextmanager
def _pg_advisory_heavy_lock(lock_key: int = PG_HEAVY_LOCK_KEY) -> Iterator[None]:
    """跨容器 PostgreSQL 咨询锁；容器崩溃或连接断开自动释放。"""
    from bp_ingest.config import load_config
    from bp_ingest.db import connect

    cfg = load_config()
    with connect(cfg.db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
            row = cur.fetchone()
            acquired = bool(row and row[0])
        if not acquired:
            raise HeavyJobBusy("重 ETL 跨容器全局锁被占用（PostgreSQL advisory lock）")
        try:
            yield
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
                conn.commit()
            except Exception:  # noqa: BLE001
                pass


@contextmanager
def _local_heavy_lock(path: str = DEFAULT_LOCK_PATH) -> Iterator[None]:
    """本机重活互斥：同一容器/主机上同时只允许一个 rebuild/全量 run 进程。"""
    try:
        import fcntl  # noqa: PLC0415 - 仅 POSIX
    except ImportError:  # pragma: no cover - Windows/本地
        acquired = _PROCESS_LOCK.acquire(blocking=False)
        if not acquired:
            raise HeavyJobBusy("已有重 ETL 进程在运行（进程内锁）")
        try:
            yield
        finally:
            _PROCESS_LOCK.release()
        return

    handle = open(path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise HeavyJobBusy(f"重 ETL 全局锁被占用（{path}）") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextmanager
def heavy_lock(path: str = DEFAULT_LOCK_PATH, *, use_pg_lock: bool | None = None) -> Iterator[None]:
    """全局重活互斥：本机 flock +（Docker 下可选）PostgreSQL 跨容器咨询锁。"""
    with _local_heavy_lock(path):
        if _use_pg_lock(use_pg_lock):
            with _pg_advisory_heavy_lock():
                yield
        else:
            yield
