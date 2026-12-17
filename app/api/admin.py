"""后台管理接口：手动触发抓取、查看抓取状态与统计。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.deps import AdminUser, CurrentUserSession, DbSession
from app.models import CrawlLog, Post, Site

router = APIRouter(prefix="/api/admin", tags=["后台管理"])


class CrawlTriggerResponse(BaseModel):
    ok: bool
    message: str
    site_id: int | None = None


class CrawlLogOut(BaseModel):
    id: int
    site_url: str
    status: str
    strategy: str | None
    error: str | None
    duration_ms: int
    post_count: int
    http_status: int | None
    created_at: datetime


class FailedSiteOut(BaseModel):
    id: int
    name: str
    url: str
    error: bool
    error_message: str | None
    consecutive_failures: int
    last_crawled_at: datetime | None
    last_success_at: datetime | None


@router.post(
    "/sites/{site_id}/crawl",
    response_model=CrawlTriggerResponse,
    summary="立即抓取某个站点",
)
async def trigger_crawl(
    site_id: int,
    user: CurrentUserSession,
    db: DbSession,
    background: BackgroundTasks,
) -> CrawlTriggerResponse:
    """把站点标记为待抓，并在后台立刻执行。

    用 BackgroundTasks 而非直接 await：一次抓取可能要几十秒，
    让 HTTP 请求等在那里会超时，而且用户只想知道「已触发」。
    """
    site = (
        await db.execute(select(Site).where(Site.id == site_id))
    ).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="站点不存在")

    # 从库中读出的 active 一定是布尔值，但用 is False 与 crawler.py 保持一致，
    # 避免将来有人改成内存对象时把 None 误判为已停用
    if site.active is False:
        raise HTTPException(status_code=400, detail="站点已停用，请先启用")
    # 站点级暂停期间不再发起新采集（定时、批量与手动触发一致跳过），
    # 返回 409 并给出原因，让用户知道该先恢复采集。
    if site.paused:
        reason = site.paused_reason or "已暂停采集"
        raise HTTPException(
            status_code=409,
            detail=f"站点已暂停采集，请先恢复后再抓取（{reason}）",
        )

    background.add_task(_run_crawl, user.id, site_id)

    return CrawlTriggerResponse(
        ok=True, message="抓取任务已触发，稍后刷新查看结果", site_id=site_id
    )


async def _run_crawl(user_id: int, site_id: int) -> None:
    """后台抓取。异常在这里被吞掉——没人接收返回值，抛出只会污染日志。

    但失败要写进状态里：不然用户点了「抓取」，
    刷新页面看到还是 0 篇，会以为按钮坏了。
    """
    import logging

    logger = logging.getLogger("ducircle.admin")
    from app.services.crawl_service import SitePausedError, crawl_single_site
    from app.services.crawl_status import set_single_status

    await set_single_status(
        user_id, {"state": "running", "crawled": 0, "new_posts": 0, "failed": 0}
    )
    try:
        result = await crawl_single_site(user_id, site_id)
    except Exception as exc:  # noqa: BLE001
        # 触发后、执行前站点被暂停：不算失败，明确告知本次已跳过
        if isinstance(exc, SitePausedError):
            logger.info("手动抓取跳过：site=%d 已暂停", site_id)
            await set_single_status(
                user_id,
                {
                    "state": "paused",
                    "crawled": 0,
                    "new_posts": 0,
                    "failed": 0,
                    "error": str(exc),
                },
            )
            return
        logger.exception("手动抓取失败：site=%d", site_id)
        await set_single_status(
            user_id,
            {
                "state": "failed",
                "crawled": 0,
                "new_posts": 0,
                "failed": 1,
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
        return

    await set_single_status(
        user_id,
        {
            "state": "done",
            "crawled": 1 if result.status == "success" else 0,
            # 用 new_posts（真正新增的），不是 post_count（本次抓到的）。
            # 重复抓取时抓到 10 篇但新增 0 篇，报「新增 10 篇」是误导。
            "new_posts": result.new_posts or 0,
            "failed": 0 if result.status == "success" else 1,
            "error": result.error,
        },
    )
    logger.info(
        "手动抓取完成：site=%d status=%s strategy=%s posts=%d new=%d",
        site_id, result.status, result.strategy, result.post_count,
        result.new_posts,
    )


@router.post("/crawl/all", response_model=CrawlTriggerResponse, summary="立即抓取全部站点")
async def trigger_crawl_all(
    user: CurrentUserSession, background: BackgroundTasks
) -> CrawlTriggerResponse:
    """开始/继续我的全部站点批量采集（持久化任务，可暂停/恢复）。

    force=True 跳过 cron 频率门槛——用户点了按钮就是明确意图，
    不该因为「还没到自动抓取时间」而什么都不发生。
    状态落库（crawl_tasks），所以页面刷新甚至服务重启后仍能对上；
    采集进行中可随时暂停，恢复后从剩余站点继续。
    """
    from app.services import crawl_task

    try:
        body, task_id, site_ids = await crawl_task.start_task(user.id)
    except crawl_task.CrawlControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    if task_id is not None:
        background.add_task(crawl_task.run_crawl_task, task_id, user.id, site_ids)
    return CrawlTriggerResponse(ok=True, message=body.get("message", "已触发全部站点抓取"))


@router.post(
    "/crawl/pause", response_model=CrawlTriggerResponse, summary="暂停当前批量采集任务"
)
async def pause_crawl(
    user: CurrentUserSession,
) -> CrawlTriggerResponse:
    """暂停进行中的批量采集任务。

    不打断已经在抓的站点（让它们抓完正常落库），只是不再发起新的站点抓取；
    剩余站点被记住，恢复后从这些站点继续。重复暂停幂等成功；
    任务未开始/已完成时返回 409 并说明原因。
    """
    from app.services import crawl_task

    try:
        body, _, _ = await crawl_task.pause_task(user.id)
    except crawl_task.CrawlControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return CrawlTriggerResponse(ok=True, message=body.get("message", "已暂停采集"))


@router.post(
    "/crawl/resume", response_model=CrawlTriggerResponse, summary="恢复已暂停的批量采集任务"
)
async def resume_crawl(
    user: CurrentUserSession, background: BackgroundTasks
) -> CrawlTriggerResponse:
    """恢复已暂停的批量采集任务，从上次中断处继续。

    重复恢复幂等成功；若原 worker 仍在等待（进程未重启），它会自行继续；
    若 worker 已不在（服务重启过），这里重新安排后台执行剩余站点。
    任务已完成/失败或从未开始时返回 409。
    """
    from app.services import crawl_task

    try:
        body, task_id, site_ids = await crawl_task.resume_task(user.id)
    except crawl_task.CrawlControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    if task_id is not None:
        background.add_task(crawl_task.run_crawl_task, task_id, user.id, site_ids)
    return CrawlTriggerResponse(ok=True, message=body.get("message", "已恢复采集"))


@router.get("/crawl-status", summary="批量采集任务的状态")
async def crawl_status(user: CurrentUserSession) -> dict:
    """批量采集任务的状态与进度。

    真源是数据库的 crawl_tasks 表（state: idle/running/paused/done/failed），
    页面刷新、服务重启后仍一致；Redis 的 crawl:status 只做镜像，
    仅在数据库里没有任何任务记录时作为兜底返回。
    单站抓取（/sites/{id}/crawl）的状态走 /site-crawl-status，互不覆盖。
    """
    from app.services import crawl_task
    from app.services.crawl_status import get_status

    snap = await crawl_task.get_task_snapshot(user.id)
    if snap.get("state") != "idle":
        return snap
    status = await get_status(user.id)
    return status if status is not None else {"state": "idle"}


@router.get("/site-crawl-status", summary="单站抓取（抓取/重试按钮）的状态")
async def site_crawl_status(user: CurrentUserSession) -> dict:
    """单站「抓取 / 重试」按钮轮询的状态。

    与批量采集任务的状态分开存（crawl:site:{user_id}），
    避免单站抓取完成时把批量任务的状态覆盖成 done。
    """
    from app.services.crawl_status import get_single_status

    status = await get_single_status(user.id)
    return status if status is not None else {"state": "idle"}


@router.get(
    "/crawl-logs", response_model=list[CrawlLogOut], summary="抓取日志"
)
async def crawl_logs(
    user: CurrentUserSession,
    db: DbSession,
    only_failed: Annotated[bool, Query(description="只看失败记录")] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[CrawlLogOut]:
    """最近的抓取记录。这是「错误透明」需求的核心——不翻服务器日志
    就能知道哪个站坏了、为什么坏。"""
    stmt = select(CrawlLog).order_by(CrawlLog.created_at.desc()).limit(limit)
    if only_failed:
        stmt = stmt.where(CrawlLog.status == "failed")
    rows = (await db.execute(stmt)).scalars().all()
    return [CrawlLogOut.model_validate(r) for r in rows]


@router.get(
    "/failed-sites", response_model=list[FailedSiteOut], summary="抓取失败的站点"
)
async def failed_sites(
    user: CurrentUserSession, db: DbSession
) -> list[FailedSiteOut]:
    """抓取失败的站点列表，用户在这里配自定义规则补救。"""
    rows = (
        await db.execute(
            select(Site)
            .where(Site.error.is_(True))
            .order_by(Site.consecutive_failures.desc(), Site.last_crawled_at.desc())
        )
    ).scalars().all()
    return [FailedSiteOut.model_validate(s) for s in rows]


@router.get("/stats", summary="我的统计概览")
async def my_stats(
    user: CurrentUserSession, db: DbSession
) -> dict:
    """活跃度统计。需求 Q2-B「谁还活着、谁已失联」的落地。

    统计逻辑本体在 compute_user_stats，页面路由（web_pages.dashboard）
    也直接调用它——直接调用 API 层函数不会触发 FastAPI 的依赖注入，
    因此调用方必须自己保证 db 已注入、租户上下文已设置。
    """
    return await compute_user_stats(db)


async def compute_user_stats(db) -> dict:
    """统计逻辑。与路由分离，供页面、API、定时任务共用。"""
    sites_total = (
        await db.execute(select(func.count(Site.id)))
    ).scalar_one()
    sites_active = (
        await db.execute(
            select(func.count(Site.id)).where(Site.active.is_(True), Site.error.is_(False))
        )
    ).scalar_one()
    sites_error = (
        await db.execute(
            select(func.count(Site.id)).where(Site.error.is_(True))
        )
    ).scalar_one()

    posts_total = (
        await db.execute(
            select(func.count(Post.id)).where(Post.deleted_at.is_(None))
        )
    ).scalar_one()
    posts_summarized = (
        await db.execute(
            select(func.count(Post.id)).where(
                Post.deleted_at.is_(None), Post.summary.is_not(None)
            )
        )
    ).scalar_one()

    # 策略命中分布——用户能直观看到系统靠什么抓到他的文章
    strategy_rows = (
        await db.execute(
            select(Post.strategy, func.count(Post.id))
            .where(Post.deleted_at.is_(None))
            .group_by(Post.strategy)
        )
    ).all()

    # 抓取成功率
    total_logs = (
        await db.execute(select(func.count(CrawlLog.id)))
    ).scalar_one()
    failed_logs = (
        await db.execute(
            select(func.count(CrawlLog.id)).where(CrawlLog.status == "failed")
        )
    ).scalar_one()

    success_rate = None
    if total_logs:
        success_rate = round((total_logs - failed_logs) / total_logs * 100, 2)

    return {
        "sites": {
            "total": sites_total,
            "active": sites_active,
            "error": sites_error,
            "zombie_rate": round(sites_error / sites_total * 100, 2) if sites_total else 0,
        },
        "posts": {
            "total": posts_total,
            "summarized": posts_summarized,
            "summary_rate": (
                round(posts_summarized / posts_total * 100, 2) if posts_total else 0
            ),
        },
        "crawl": {
            "total_runs": total_logs,
            "failed_runs": failed_logs,
            "success_rate": success_rate,
        },
        "strategy_distribution": {s or "unknown": c for s, c in strategy_rows},
    }


@router.get("/platform-stats", summary="全站统计（管理员）")
async def platform_stats(user: AdminUser) -> dict:
    """全站概况。从 Redis 快照读，读不到则实时计算。

    ⚠️ 必须是 ``AdminUser`` 而不是 ``CurrentUserSession``：
    这份快照是**跨租户**的聚合数据（全站友链数、全站文章数）。
    只要登录就能看的话，任何普通用户都能从统计数字反推平台规模，
    更重要的是这个接口一旦被当成「我的统计」用，就会掩盖真正的
    租户隔离问题——两个数字长得一样，没人会发现查错了范围。
    """
    from app.services.stats_cache import load_snapshot

    snapshot = await load_snapshot()
    if snapshot:
        return snapshot

    return {"error": "统计快照尚未生成，请等待定时任务或联系管理员"}