"""轻量 Redis 缓存：检索结果缓存 + 全局版本号。

为什么要版本号而不是逐个删 key：
  文档新增/删除/重建后，之前的检索结果全部失效，但 key 是按 query 哈希散开的，
  逐个 SCAN+DEL 在高并发下代价不可控。改成 `search:v<N>:<hash>`：
  文档变更时只 `INCR search:ver`，旧 key 自然过期（TTL 兜底），O(1) 且不会误删。

所有操作失败都静默降级（返回 None/False），缓存挂了不能影响主流程。
"""

from __future__ import annotations

import json
import logging
from typing import Any

import redis.asyncio as aioredis

from .config import settings

log = logging.getLogger(__name__)

_VER_KEY = "search:ver"
_redis: aioredis.Redis | None = None


def _client() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
    return _redis


async def close() -> None:
    global _redis
    if _redis is not None:
        try:
            await _redis.aclose()
        except Exception:  # noqa: BLE001
            log.debug("关闭 Redis 缓存客户端失败", exc_info=True)
        _redis = None


async def version() -> str:
    """当前缓存版本，取不到就返回 0（等价于不缓存，但仍能正常工作）。"""
    try:
        v = await _client().get(_VER_KEY)
        return v or "0"
    except Exception:  # noqa: BLE001
        return "0"


async def bump_version() -> None:
    """文档集合发生变化时调用，让所有检索缓存立即失效。"""
    try:
        await _client().incr(_VER_KEY)
    except Exception:  # noqa: BLE001
        log.debug("缓存版本自增失败（忽略）", exc_info=True)


async def get_json(key: str) -> Any | None:
    try:
        raw = await _client().get(key)
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


async def set_json(key: str, value: Any, ttl: int) -> None:
    if ttl <= 0:
        return
    try:
        # default=str：检索结果里有 uuid.UUID / datetime，不处理会直接抛 TypeError
        # 而被这里的 except 吞掉——曾造成「缓存看上去开了但永远命中不了」。
        raw = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        log.warning("缓存值不可序列化，跳过写入", exc_info=True)
        return
    try:
        await _client().set(key, raw, ex=ttl)
    except Exception:  # noqa: BLE001
        log.debug("写缓存失败（忽略）", exc_info=True)


async def ping() -> bool:
    try:
        return bool(await _client().ping())
    except Exception:  # noqa: BLE001
        return False
