"""抓取状态的 Redis 镜像。

两套状态分开存，互不覆盖：

- ``crawl:status:{user_id}``：批量采集任务（与数据库 crawl_tasks 同步的镜像，
  供只认 running/done/failed 的旧轮询兼容；真源是 crawl_tasks 表）。
- ``crawl:site:{user_id}``：单站「抓取/重试」按钮触发的状态
  （失败页、友链卡片上那个按钮轮询它）。

**为什么必须分开**：批量任务和单站抓取可能同时在跑。共用一个 key 时，
单站抓取把状态改成 done，批量任务还在跑却被前端当成结束了；
反过来单站抓取的状态也会被批量任务覆盖掉。

**为什么批量任务的状态真源在数据库**：Redis 状态带 TTL（1 小时）且易失，
「页面刷新后状态一致」要求状态能持久保存，见 app/services/crawl_task.py。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from app.core.ratelimit import RedisManager
from redis.exceptions import RedisError

logger = logging.getLogger("ducircle.crawlstatus")

STATUS_KEY = "crawl:status:{user_id}"
SINGLE_KEY = "crawl:site:{user_id}"
# 状态保留 1 小时——足够用户看完结果，之后自动过期
STATUS_TTL = 3600


def _key(user_id: int) -> str:
    return STATUS_KEY.format(user_id=user_id)


def _single_key(user_id: int) -> str:
    return SINGLE_KEY.format(user_id=user_id)


async def _set_raw(key: str, data: dict[str, Any]) -> None:
    payload = dict(data)
    payload["updated_at"] = datetime.now().isoformat()
    try:
        await RedisManager.instance().client.set(
            key, json.dumps(payload, ensure_ascii=False), ex=STATUS_TTL
        )
    except RedisError as exc:
        logger.warning("抓取状态写入失败: %s", exc)


async def _get_raw(key: str) -> dict[str, Any] | None:
    try:
        raw = await RedisManager.instance().client.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return json.loads(raw)
    except (RedisError, ValueError) as exc:
        logger.warning("抓取状态读取失败: %s", exc)
        return None


async def set_status(user_id: int, data: dict[str, Any]) -> None:
    """更新批量采集状态（Redis 镜像）。"""
    await _set_raw(_key(user_id), data)


async def get_status(user_id: int) -> dict[str, Any] | None:
    """读取批量采集状态。没有记录时返回 None。"""
    return await _get_raw(_key(user_id))


async def set_single_status(user_id: int, data: dict[str, Any]) -> None:
    """更新单站抓取状态。"""
    await _set_raw(_single_key(user_id), data)


async def get_single_status(user_id: int) -> dict[str, Any] | None:
    """读取单站抓取状态。没有记录时返回 None。"""
    return await _get_raw(_single_key(user_id))
