"""批量采集任务：持久化的任务状态与暂停/恢复控制。

为什么把状态落数据库而不是只放 Redis：
- 「页面刷新后状态保持一致」是硬要求。Redis 里的 crawl:status 带 TTL 且易失，
  数据库里的任务记录才是刷新/重启后仍能对上的真源。
- 暂停后要记住「哪些站点还没抓」，恢复时从上次中断处继续。
  剩余站点 id 列表存在 pending_ids（JSON 文本），不额外建关联表。

状态机::

    running ──用户暂停──▶ paused ──用户恢复──▶ running ──全部抓完──▶ done
    running ──未预期异常──────────────────────────────────────────▶ failed

暂停是**协作式**的：暂停后不再发起新的站点抓取，在途的让它们抓完并落库
（不丢已采集的数据），剩余站点记进 pending_ids；恢复后只抓剩余站点，
已经抓过的不会重抓。

与「单条友链暂停」（Site.paused）的关系：那是站点级开关（连续失败自动暂停
或用户手动暂停），影响所有抓取路径的站点筛选；本模块是**整次批量采集任务**
的暂停/恢复，不改任何 Site 的 paused 字段，也不影响已入库的文章。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.ratelimit import RedisManager, Semaphore
from app.core.sql_compat import asc_nulls_first
from app.core.tenant import as_tenant_async
from app.db import session_scope
from app.models import CrawlTask, Site
from app.services.crawl_status import set_status
from app.services.crawler import Crawler

logger = logging.getLogger("ducircle.crawltask")

# 暂停中的 worker 每隔多久读一次数据库确认是否已恢复。
# 进程内 worker 原地等待恢复，避免恢复接口和仍在等待的 worker 重复拉起两个执行体；
# 进程重启后内存里没有 worker，由恢复接口重新安排后台执行。
PAUSE_POLL_SECONDS = 0.5

# 每个进程里正在跑的 worker 对应的 task_id。
# 生产是单 worker（Dockerfile 里 --workers 1），进程内集合即可。
_ACTIVE_WORKERS: set[int] = set()


class CrawlControlError(Exception):
    """暂停/恢复/开始不能执行时的业务错误（带 HTTP 状态码与用户可读提示）。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------- 快照与读取


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def idle_snapshot() -> dict[str, Any]:
    return {
        "state": "idle",
        "task_id": None,
        "total": 0,
        "done": 0,
        "remaining": 0,
        "crawled": 0,
        "failed": 0,
        "new_posts": 0,
        "error": None,
        "paused_at": None,
        "started_at": None,
        "finished_at": None,
        "updated_at": None,
    }


def snapshot(task: CrawlTask) -> dict[str, Any]:
    return {
        "state": task.state,
        "task_id": task.id,
        "total": task.total,
        "done": task.done_count,
        "remaining": max(task.total - task.done_count, 0),
        "crawled": task.crawled,
        "failed": task.failed,
        "new_posts": task.new_posts,
        "error": task.error,
        "paused_at": _iso(task.paused_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "updated_at": _iso(task.updated_at),
    }


def _decode_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[int] = []
    for item in data:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


async def _latest_task(user_id: int) -> CrawlTask | None:
    async with session_scope() as db, as_tenant_async(user_id):
        return (
            await db.execute(
                select(CrawlTask)
                .where(CrawlTask.user_id == user_id)
                .order_by(CrawlTask.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _remaining_ids(task: CrawlTask, user_id: int) -> list[int]:
    """任务还剩哪些站点要抓。

    pending_ids 非空就按它续跑（"[]" 也照用——那表示明确没有剩余）；
    只有旧数据/异常情况下 pending_ids 为 NULL 才重新筛选站点。
    """
    if task.pending_ids is not None:
        return _decode_ids(task.pending_ids)
    return await _select_site_ids(user_id)


async def _task_state(task_id: int, user_id: int) -> str | None:
    async with session_scope() as db, as_tenant_async(user_id):
        return (
            await db.execute(
                select(CrawlTask.state).where(
                    CrawlTask.id == task_id, CrawlTask.user_id == user_id
                )
            )
        ).scalar_one_or_none()


async def get_task_snapshot(user_id: int) -> dict[str, Any]:
    """最近一次批量采集任务的状态快照；没有记录时返回 idle。"""
    task = await _latest_task(user_id)
    if task is None:
        return idle_snapshot()
    return snapshot(task)


async def _select_site_ids(user_id: int) -> list[int]:
    """选出本次要抓的站点——与 _crawl_user_sites(force=True) 的筛选规则一致。

    单条友链的 paused（连续失败自动暂停 / 用户手动暂停）在批量采集里跳过，
    这是站点级暂停，与本任务的整任务暂停互不影响。
    """
    settings = get_settings()
    async with session_scope() as db, as_tenant_async(user_id):
        stmt = select(Site).where(
            Site.active.is_(True), Site.paused.is_(False)
        )
        stmt = stmt.order_by(asc_nulls_first(Site.last_crawled_at))
        if settings.outdate_clean_days:
            zombie_cutoff = datetime.now() - timedelta(
                days=settings.outdate_clean_days * 3
            )
            stmt = stmt.where(
                (Site.last_success_at.is_(None))
                | (Site.last_success_at > zombie_cutoff)
            )
        sites = (await db.execute(stmt)).scalars().all()
        return [s.id for s in sites]


# ---------------------------------------------------------------- 状态写入


async def _save_progress(
    task_id: int,
    user_id: int,
    pending: list[int],
    counters: dict[str, int],
    total: int,
) -> None:
    async with session_scope() as db, as_tenant_async(user_id):
        await db.execute(
            update(CrawlTask)
            .where(CrawlTask.id == task_id, CrawlTask.user_id == user_id)
            .values(
                pending_ids=json.dumps(pending),
                done_count=counters["done"],
                crawled=counters["crawled"],
                failed=counters["failed"],
                new_posts=counters["new_posts"],
            )
        )
        await db.commit()
    # Redis 镜像状态仅供轮询兼容；状态以数据库为准，这里按库里的实际状态写
    state = await _task_state(task_id, user_id) or "running"
    await set_status(
        user_id,
        {
            "state": state,
            "crawled": counters["crawled"],
            "new_posts": counters["new_posts"],
            "failed": counters["failed"],
            "total": total,
            "done": counters["done"],
        },
    )


async def _finish_done(
    task_id: int,
    user_id: int,
    counters: dict[str, int],
    total: int,
) -> None:
    now = datetime.now()
    async with session_scope() as db, as_tenant_async(user_id):
        await db.execute(
            update(CrawlTask)
            .where(CrawlTask.id == task_id, CrawlTask.user_id == user_id)
            .values(
                state="done",
                pending_ids="[]",
                done_count=counters["done"],
                crawled=counters["crawled"],
                failed=counters["failed"],
                new_posts=counters["new_posts"],
                paused_at=None,
                error=None,
                finished_at=now,
            )
        )
        await db.commit()
    await set_status(
        user_id,
        {
            "state": "done",
            "crawled": counters["crawled"],
            "new_posts": counters["new_posts"],
            "failed": counters["failed"],
            "total": total,
            "done": counters["done"],
        },
    )


async def _mark_failed(task_id: int, user_id: int, error: str) -> None:
    try:
        async with session_scope() as db, as_tenant_async(user_id):
            await db.execute(
                update(CrawlTask)
                .where(CrawlTask.id == task_id, CrawlTask.user_id == user_id)
                .values(
                    state="failed",
                    error=error,
                    finished_at=datetime.now(),
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("采集任务 %s 的失败状态写入失败", task_id)
    await set_status(
        user_id,
        {
            "state": "failed",
            "crawled": 0,
            "new_posts": 0,
            "failed": 1,
            "error": error,
        },
    )


# ---------------------------------------------------------------- 开始/暂停/恢复


async def start_task(
    user_id: int,
) -> tuple[dict[str, Any], int | None, list[int] | None]:
    """开始新的批量采集任务（已有运行中/已暂停任务则沿用它）。

    返回 ``(响应体, 需要安排后台执行的 task_id | None, 待抓站点 ids | None)``。

    - 运行中且本进程有 worker：幂等提示「已在进行中」
    - 运行中但本进程无 worker（服务重启过）：继续剩余站点
    - 暂停中：等价于恢复
    - 其他（无任务/已完成/已失败）：新建任务
    """
    task = await _latest_task(user_id)
    if task is not None and task.state == "paused":
        return await resume_task(user_id)
    if task is not None and task.state == "running":
        if task.id in _ACTIVE_WORKERS:
            return (
                {
                    "ok": True,
                    "state": "running",
                    "message": "采集任务已在进行中",
                    "task": snapshot(task),
                },
                None,
                None,
            )
        pending = await _remaining_ids(task, user_id)
        if pending:
            await set_status(
                user_id,
                {
                    "state": "running",
                    "crawled": task.crawled,
                    "new_posts": task.new_posts,
                    "failed": task.failed,
                    "total": task.total,
                    "done": task.done_count,
                },
            )
            return (
                {
                    "ok": True,
                    "state": "running",
                    "message": f"继续上次未完成的采集（剩余 {len(pending)} 个站点）",
                    "task": snapshot(task),
                },
                task.id,
                pending,
            )
        # 运行中却没有剩余站点（理论上不会出现）：按完成收尾后重新建任务
        await _finish_done(
            task.id,
            user_id,
            {
                "done": task.done_count,
                "crawled": task.crawled,
                "failed": task.failed,
                "new_posts": task.new_posts,
            },
            task.total,
        )

    site_ids = await _select_site_ids(user_id)
    now = datetime.now()
    async with session_scope() as db, as_tenant_async(user_id):
        new_task = CrawlTask(
            user_id=user_id,
            state="running" if site_ids else "done",
            total=len(site_ids),
            done_count=0,
            crawled=0,
            failed=0,
            new_posts=0,
            pending_ids=json.dumps(site_ids),
            started_at=now,
            finished_at=None if site_ids else now,
        )
        db.add(new_task)
        await db.flush()
        task_id = new_task.id
        await db.commit()

    if not site_ids:
        await set_status(
            user_id,
            {"state": "done", "crawled": 0, "new_posts": 0, "failed": 0,
             "total": 0, "done": 0},
        )
        return (
            {
                "ok": True,
                "state": "done",
                "message": "没有可采集的站点（可能全部已暂停或停用）",
                "task": await get_task_snapshot(user_id),
            },
            None,
            None,
        )

    await set_status(
        user_id,
        {"state": "running", "crawled": 0, "new_posts": 0, "failed": 0,
         "total": len(site_ids), "done": 0},
    )
    return (
        {
            "ok": True,
            "state": "running",
            "message": f"已开始采集 {len(site_ids)} 个站点",
            "task": await get_task_snapshot(user_id),
        },
        task_id,
        site_ids,
    )


async def pause_task(
    user_id: int,
) -> tuple[dict[str, Any], int | None, list[int] | None]:
    """暂停当前进行中的批量采集任务。

    - running：置为 paused 并立即返回；worker 在下一个检查点停手，
      在途的站点请求让它完成并正常落库。
    - paused：幂等成功，提示已暂停。
    - 无任务 / 已完成 / 已失败：409，明确告知为什么不能暂停。
    """
    task = await _latest_task(user_id)
    if task is None:
        raise CrawlControlError(409, "当前没有进行中的采集任务")
    if task.state == "paused":
        return (
            {
                "ok": True,
                "state": "paused",
                "message": "采集已处于暂停状态",
                "task": snapshot(task),
            },
            None,
            None,
        )
    if task.state == "done":
        raise CrawlControlError(409, "上次采集任务已完成，无需暂停")
    if task.state != "running":
        raise CrawlControlError(409, "当前没有进行中的采集任务")

    now = datetime.now()
    async with session_scope() as db, as_tenant_async(user_id):
        await db.execute(
            update(CrawlTask)
            .where(
                CrawlTask.id == task.id,
                CrawlTask.user_id == user_id,
                CrawlTask.state == "running",
            )
            .values(state="paused", paused_at=now)
        )
        await db.commit()

    task.state = "paused"
    task.paused_at = now
    await set_status(
        user_id,
        {
            "state": "paused",
            "crawled": task.crawled,
            "new_posts": task.new_posts,
            "failed": task.failed,
            "total": task.total,
            "done": task.done_count,
        },
    )
    return (
        {
            "ok": True,
            "state": "paused",
            "message": "已暂停采集，进行中的站点完成后停止",
            "task": snapshot(task),
        },
        None,
        None,
    )


async def resume_task(
    user_id: int,
) -> tuple[dict[str, Any], int | None, list[int] | None]:
    """恢复已暂停的任务，从剩余站点继续。

    - paused：置回 running；本进程若有该任务的 worker 在等待，它自己会继续；
      否则返回待抓站点让接口重新安排后台执行（覆盖服务重启后的情况）。
    - running：幂等成功；无 worker 时同样续跑剩余站点。
    - 无任务 / 已完成 / 已失败：409。
    """
    task = await _latest_task(user_id)
    if task is None:
        raise CrawlControlError(409, "当前没有可恢复的采集任务")
    if task.state == "done":
        raise CrawlControlError(409, "上次采集任务已完成，请重新开始采集")
    if task.state == "failed":
        raise CrawlControlError(409, "上次采集任务失败，请重新开始采集")
    if task.state not in ("paused", "running"):
        raise CrawlControlError(409, "当前没有可恢复的采集任务")

    if task.state == "running" and task.id in _ACTIVE_WORKERS:
        return (
            {
                "ok": True,
                "state": "running",
                "message": "采集正在进行中",
                "task": snapshot(task),
            },
            None,
            None,
        )

    if task.state == "paused":
        async with session_scope() as db, as_tenant_async(user_id):
            await db.execute(
                update(CrawlTask)
                .where(
                    CrawlTask.id == task.id,
                    CrawlTask.user_id == user_id,
                    CrawlTask.state == "paused",
                )
                .values(state="running", paused_at=None)
            )
            await db.commit()
        task.state = "running"
        task.paused_at = None

    pending = await _remaining_ids(task, user_id)
    await set_status(
        user_id,
        {
            "state": "running",
            "crawled": task.crawled,
            "new_posts": task.new_posts,
            "failed": task.failed,
            "total": task.total,
            "done": task.done_count,
        },
    )

    if task.id in _ACTIVE_WORKERS:
        # 原 worker 还活着，它会在下一次轮询发现状态已变回 running 后继续
        return (
            {
                "ok": True,
                "state": "running",
                "message": "已恢复采集，将从上次中断处继续",
                "task": snapshot(task),
            },
            None,
            None,
        )
    if not pending:
        await _finish_done(
            task.id,
            user_id,
            {
                "done": task.done_count,
                "crawled": task.crawled,
                "failed": task.failed,
                "new_posts": task.new_posts,
            },
            task.total,
        )
        return (
            {
                "ok": True,
                "state": "done",
                "message": "没有剩余站点，采集任务已完成",
                "task": await get_task_snapshot(user_id),
            },
            None,
            None,
        )
    return (
        {
            "ok": True,
            "state": "running",
            "message": "已恢复采集，将从上次中断处继续",
            "task": snapshot(task),
        },
        task.id,
        pending,
    )


# ---------------------------------------------------------------- 执行 worker


class _PauseControl:
    """传给 _crawl_one 的暂停检查器：每次读库确认任务是否仍处于暂停。"""

    def __init__(self, task_id: int, user_id: int) -> None:
        self.task_id = task_id
        self.user_id = user_id

    async def is_paused(self) -> bool:
        return await _task_state(self.task_id, self.user_id) == "paused"


async def run_crawl_task(
    task_id: int,
    user_id: int,
    site_ids: list[int] | None = None,
) -> None:
    """后台执行批量采集任务（由接口通过 BackgroundTasks 安排）。

    按批并发抓取；每站开始前检查暂停标记，暂停后不再发起新的抓取，
    已完成的站点落库保留，剩余站点记入 pending_ids，恢复后续跑。
    暂停期间 worker 原地等待状态恢复（轮询），不退出。
    """
    if task_id in _ACTIVE_WORKERS:
        return
    _ACTIVE_WORKERS.add(task_id)
    try:
        await _run_task(task_id, user_id, site_ids)
    except Exception as exc:  # noqa: BLE001
        logger.exception("采集任务 %s 异常终止", task_id)
        try:
            await _mark_failed(task_id, user_id, f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            logger.exception("采集任务 %s 失败状态写入失败", task_id)
    finally:
        _ACTIVE_WORKERS.discard(task_id)


async def _run_task(
    task_id: int,
    user_id: int,
    site_ids: list[int] | None,
) -> None:
    from app.services import crawl_service

    async with session_scope() as db, as_tenant_async(user_id):
        task = (
            await db.execute(
                select(CrawlTask).where(
                    CrawlTask.id == task_id, CrawlTask.user_id == user_id
                )
            )
        ).scalar_one_or_none()
    if task is None:
        return

    pending = (
        list(site_ids) if site_ids is not None else _decode_ids(task.pending_ids)
    )
    total = task.total
    counters = {
        "done": task.done_count,
        "crawled": task.crawled,
        "failed": task.failed,
        "new_posts": task.new_posts,
    }
    control = _PauseControl(task_id, user_id)
    settings = get_settings()
    redis = RedisManager.instance().client
    per_user = Semaphore(
        f"crawl-user-{user_id}", settings.max_concurrent_per_user
    )
    batch_size = max(1, settings.max_concurrent_global)

    while pending:
        if await control.is_paused():
            await _save_progress(task_id, user_id, pending, counters, total)
            # 进程存活时原地等恢复：恢复接口看到 worker 还在就不会重复拉起
            while await control.is_paused():
                await asyncio.sleep(PAUSE_POLL_SECONDS)
            continue

        async with Crawler(settings, redis=redis) as crawler:
            while pending:
                if await control.is_paused():
                    await _save_progress(task_id, user_id, pending, counters, total)
                    break

                batch = pending[:batch_size]
                rest = pending[batch_size:]
                gathered = await asyncio.gather(
                    *[
                        crawl_service._crawl_one(
                            crawler,
                            session_scope,
                            sid,
                            redis,
                            per_user,
                            control=control,
                        )
                        for sid in batch
                    ],
                    return_exceptions=True,
                )

                still_pending: list[int] = []
                for sid, res in zip(batch, gathered):
                    if isinstance(res, BaseException):
                        logger.error("抓取任务异常: %s", res)
                        res = {"status": "failed", "new_posts": 0}
                    if res.get("status") == "paused":
                        # 暂停检查点拦下的站点：没抓，退回待抓列表
                        still_pending.append(sid)
                        continue
                    counters["done"] += 1
                    counters["new_posts"] += int(res.get("new_posts") or 0)
                    status = res.get("status")
                    if status == "success":
                        counters["crawled"] += 1
                    elif status == "failed":
                        counters["failed"] += 1
                pending = still_pending + rest
                await _save_progress(task_id, user_id, pending, counters, total)
                if still_pending:
                    # 批次里已有站点被暂停检查拦下，回外层检查暂停状态
                    break

    await _finish_done(task_id, user_id, counters, total)
