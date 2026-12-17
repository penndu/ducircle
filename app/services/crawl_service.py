"""抓取服务：调度器与抓取引擎之间的胶水层。

职责边界：
- crawler.py 只管「怎么解析一个页面」，不碰数据库
- 本模块管「哪些站点该抓、怎么并发、抓完怎么落库、失败怎么记」

这样分层的好处是 crawler 可以脱离数据库独立测试
（scripts/live_check.py 就是这么用的）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.ratelimit import RedisManager, Semaphore
from app.core.tenant import as_tenant_async, no_tenant_filter_async
from app.db import session_scope
from app.models import CrawlLog, Post, Site, User
from app.parser.base import CrawlResult
from app.services.crawler import Crawler, save_crawl_result, should_crawl
from app.core.sql_compat import asc_nulls_first

logger = logging.getLogger("ducircle.crawl")


class SitePausedError(Exception):
    """站点处于暂停状态，不能发起新的抓取。

    接口层据此返回 409 并提示用户先恢复采集。
    """

    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason
        super().__init__(reason or "站点已暂停采集，请先恢复")


class _DetachedSite:
    """脱离 ORM 会话的站点快照。

    抓取阶段（网络 IO，可能几十秒）不应该占着数据库连接，
    所以把站点信息抄成这个轻量对象带着走，落库时再重新查一次。

    feed_url 也要带上——用户在后台填了指定的 RSS 地址，
    抓取时得用得上，不然这个功能等于没做。
    """

    __slots__ = ("id", "name", "url", "user_id", "feed_url")

    def __init__(
        self,
        site_id: int,
        name: str,
        url: str,
        user_id: int,
        feed_url: str | None = None,
    ) -> None:
        self.id = site_id
        self.name = name
        self.url = url
        self.user_id = user_id
        self.feed_url = feed_url


async def crawl_all_pending(
    max_sites: int | None = None, force: bool = False
) -> dict:
    """抓取所有用户所有到期站点。

    用 as_tenant_async 逐用户切换上下文，让 ORM 钩子自动做隔离——
    调度器不需要也不能手工拼 user_id 条件。

    单用户内部用信号量限并发，全局再套一层并发上限（见 Crawler）。

    **按用户自己的频率过滤**：每个用户可以在设置页指定
    多久抓一次（cron 表达式），这里只抓「到点了」的用户。
    调度器每 5 分钟调一次这个函数，具体频率判断在
    app/core/cron.py 的 should_run_now()。

    **force=True 时跳过频率判断**——用户手动点「立即抓取」时用。
    手动是明确意图，不该被 cron 门槛拦下：
    用户在 15:57 点按钮，但 cron 是「每天 4 点」，
    should_run_now 会返回 False，于是点了跟没点一样。
    """
    settings = get_settings()
    now = datetime.now()

    # 系统级查询：跨用户，需要显式豁免
    async with session_scope() as db, no_tenant_filter_async():
        users = (
            await db.execute(
                select(
                    User.id, User.crawl_cron, User.last_crawl_at
                ).where(User.is_active.is_(True))
            )
        ).all()

    if not users:
        return {"users": 0, "crawled": 0, "new_posts": 0}

    from app.core.cron import should_run_now

    total_crawled = 0
    total_new = 0
    executed = 0

    for user_id, user_cron, last_crawl_at in users:
        # 到点了才抓；手动触发（force）时无视频率门槛
        if not force and not should_run_now(
            user_cron, last_crawl_at, now, default=settings.crawl_cron
        ):
            continue

        executed += 1
        try:
            async with as_tenant_async(user_id):
                result = await _crawl_user_sites(
                    db_factory=session_scope,
                    user_id=user_id,
                    force=force,
                )
            # 记录执行时间，下次按这个判断
            await _mark_crawled(user_id, now)
        except Exception:  # noqa: BLE001
            logger.exception("用户 %d 的抓取任务失败", user_id)
            continue
        total_crawled += result["crawled"]
        total_new += result["new_posts"]

    logger.info(
        "抓取完成：%d/%d 个用户执行，%d 个站点，新增 %d 篇文章%s",
        executed, len(users), total_crawled, total_new,
        "（手动强制）" if force else "",
    )
    return {
        "users": len(users),
        "executed": executed,
        "crawled": total_crawled,
        "new_posts": total_new,
        "forced": force,
    }


async def _mark_crawled(user_id: int, when: datetime) -> None:
    """记录用户的抓取执行时间。"""
    async with session_scope() as db, no_tenant_filter_async():
        await db.execute(
            update(User).where(User.id == user_id).values(last_crawl_at=when)
        )
        await db.commit()


async def _crawl_user_sites(
    db_factory, user_id: int, force: bool = False
) -> dict:
    """抓一个用户的所有到期站点。

    **每个站点用独立的数据库会话**——AsyncSession 不是线程/协程安全的，
    几十个站点共用一个 session 并发写会互相踩踏。
    """
    settings = get_settings()

    async with db_factory() as db:
        # paused 的站点一律跳过——包括手动「立即抓取全部」。
        # 暂停的意思是「等用户处理」，用户要恢复得显点「恢复采集」，
        # 不该被批量抓取绕过。
        stmt = select(Site).where(
            Site.active.is_(True), Site.paused.is_(False)
        )

        if not force:
            # 上次抓过且间隔不够的站点先跳过，避免重复打扰对方服务器。
            # force（手动触发）时不跳过——用户明确要求现在就抓。
            cutoff = datetime.now() - timedelta(
                minutes=settings.crawl_min_interval // 60
            )
            stmt = stmt.where(
                (Site.last_crawled_at.is_(None)) | (Site.last_crawled_at < cutoff)
            )
        else:
            # 手动触发时也要跳过彻底不活跃的僵尸站点
            pass

        stmt = stmt.order_by(asc_nulls_first(Site.last_crawled_at))

        if settings.outdate_clean_days:
            # 彻底不活跃的站点先跳过，把资源留给还在更新的
            zombie_cutoff = datetime.now() - timedelta(days=settings.outdate_clean_days * 3)
            stmt = stmt.where(
                (Site.last_success_at.is_(None)) | (Site.last_success_at > zombie_cutoff)
            )

        sites = (await db.execute(stmt)).scalars().all()
        if not sites:
            return {"crawled": 0, "new_posts": 0}

        redis = RedisManager.instance().client
        per_user = Semaphore(f"crawl-user-{user_id}", settings.max_concurrent_per_user)

        async with Crawler(settings, redis=redis) as crawler:
            results = await _run_bounded(
                [
                    _crawl_one(crawler, db_factory, site.id, redis, per_user)
                    for site in sites
                ]
            )

        crawled = sum(1 for r in results if r["status"] == "success")
        new_posts = sum(r["new_posts"] for r in results)
        return {"crawled": crawled, "new_posts": new_posts}


async def _crawl_one(
    crawler: Crawler,
    db_factory,
    site_id: int,
    redis,
    per_user: Semaphore,
    control=None,
) -> dict:
    """抓取单个站点。每个站点独立会话、独立事务，单站失败不影响其他站点。

    control 是可选的任务暂停检查器（见 crawl_task._PauseControl）：
    在真正开始抓取前检查一次，若任务已暂停则返回 status="paused" 且
    不发起网络请求、不写库——调用方会把该站点留在待抓列表里，恢复后续跑。
    不传 control（定时任务、批量定时抓取）时行为与原来完全一致。
    """
    if control is not None and await control.is_paused():
        return {"status": "paused", "new_posts": 0}

    if not await per_user.acquire(redis):
        return {"status": "skipped", "new_posts": 0}

    try:
        # 第一段：读站点与规则（短会话）
        async with db_factory() as db:
            site = (
                await db.execute(select(Site).where(Site.id == site_id))
            ).scalar_one_or_none()
            if site is None:
                return {"status": "skipped", "new_posts": 0}
            # 站点级暂停：不再发起新的抓取。返回 skipped 而不是 paused——
            # paused 是「批量任务暂停，恢复后要重抓」，站点暂停是用户明确
            # 不想抓这个站，批量任务里直接记为已跳过，避免原地打转。
            if site.paused:
                return {"status": "skipped", "new_posts": 0}
            rules = await crawler.load_rules(db, site)
            site_url = site.url
            site_name = site.name
            site_user_id = site.user_id
            site_feed_url = site.feed_url

        # 已暂停就不再发起新的网络抓取（读源信息这一步很轻，不做也无妨）
        if control is not None and await control.is_paused():
            return {"status": "paused", "new_posts": 0}

        # 第二段：真正抓取（网络 IO，不占用数据库连接）
        result = await crawler.crawl_site_with_loaded_rules(
            _DetachedSite(
                site_id, site_name, site_url, site_user_id, site_feed_url
            ),
            rules,
        )

        # 第三段：落库（短会话）
        # 注意：即使抓取期间用户点了暂停，这一站已经发出去的请求也让它
        # 正常落库——已采集的数据不能因为暂停而丢掉。
        async with db_factory() as db:
            site = (
                await db.execute(select(Site).where(Site.id == site_id))
            ).scalar_one_or_none()
            if site is None:
                return {"status": "skipped", "new_posts": 0}
            new_posts = await save_crawl_result(db, site, result)
            await db.commit()

        if result.status == "success":
            logger.info(
                "站点 %s 抓取成功（%s），新增 %d 篇",
                site_name, result.strategy, new_posts,
            )
        else:
            logger.warning(
                "站点 %s 抓取失败：%s", site_name, result.error or "未知原因"
            )

        return {"status": result.status, "new_posts": new_posts}
    except Exception as exc:  # noqa: BLE001
        logger.exception("站点 %s 抓取异常", site_id)
        # 抓取本身崩了也要落一条失败日志，否则后台看不到
        try:
            async with session_scope() as log_db, as_tenant_async(site_user_id):
                log_db.add(
                    CrawlLog(
                        user_id=site_user_id,
                        site_id=site_id,
                        site_url=site_url,
                        status="failed",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        except Exception:  # noqa: BLE001
            logger.exception("连失败日志都写不进去")
        return {"status": "failed", "new_posts": 0}
    finally:
        await per_user.release(redis)


async def _run_bounded(coros: list) -> list:
    """跑一批协程，但不让它们同时全开。

    站点可能有几百个，一次性 spawn 几百个协程会打爆连接池。
    """
    results = []
    batch_size = get_settings().max_concurrent_global
    for i in range(0, len(coros), batch_size):
        batch = coros[i : i + batch_size]
        gathered = await asyncio.gather(*batch, return_exceptions=True)
        for item in gathered:
            if isinstance(item, BaseException):
                logger.error("抓取任务异常: %s", item)
                results.append({"status": "failed", "new_posts": 0})
            else:
                results.append(item)
    return results


async def crawl_single_site(user_id: int, site_id: int) -> CrawlResult:
    """手动触发抓取单个站点。后台的「立即抓取」按钮走这里。

    同样分三段（读站点 → 抓取 → 落库），
    避免网络 IO 期间占着数据库连接。

    站点处于暂停状态时拒绝发起抓取，抛 SitePausedError（接口层转 409）；
    在途抓取期间被暂停的，本函数仍会正常落库，但不会解除手动暂停。
    """
    settings = get_settings()
    redis = RedisManager.instance().client

    # 先做暂停/存在性预检，再构造抓取客户端：
    # 暂停的站点连 HTTP 客户端都不该创建，也不可能发出任何请求。
    async with session_scope() as db, as_tenant_async(user_id):
        pre = (
            await db.execute(select(Site).where(Site.id == site_id))
        ).scalar_one_or_none()
        if pre is None:
            raise ValueError("站点不存在")
        if pre.paused:
            raise SitePausedError(pre.paused_reason)

    async with Crawler(settings, redis=redis) as crawler:
        # 第一段：读站点与规则
        async with session_scope() as db, as_tenant_async(user_id):
            site = (
                await db.execute(select(Site).where(Site.id == site_id))
            ).scalar_one_or_none()
            if site is None:
                raise ValueError("站点不存在")
            if site.paused:
                raise SitePausedError(site.paused_reason)

            rules = await crawler.load_rules(db, site)
            site_url = site.url
            site_name = site.name
            site_feed_url = site.feed_url

        # 第二段：抓取（网络 IO，不占数据库连接）
        result = await crawler.crawl_site_with_loaded_rules(
            _DetachedSite(site_id, site_name, site_url, user_id, site_feed_url),
            rules,
        )

    # 第三段：落库
    new_posts = 0
    async with session_scope() as db, as_tenant_async(user_id):
        site = (
            await db.execute(select(Site).where(Site.id == site_id))
        ).scalar_one_or_none()
        if site is None:
            raise ValueError("站点不存在")
        new_posts = await save_crawl_result(db, site, result)
        await db.commit()

    # 把「新增几篇」带上——post_count 是「本次抓到几篇」，
    # 两者不同：重复抓取时抓到 10 篇但新增 0 篇，
    # 前端显示「新增 10 篇」会误导用户。
    result.new_posts = new_posts
    return result


async def cleanup_expired() -> dict:
    """清理过期文章与软删除记录。"""
    settings = get_settings()
    if not settings.outdate_clean_days:
        return {"deleted_posts": 0, "purged_sites": 0}

    cutoff = datetime.now() - timedelta(days=settings.outdate_clean_days)

    async with session_scope() as db, no_tenant_filter_async():
        # 只删软删除超过 7 天的记录，保留窗口给误删恢复
        purge_cutoff = datetime.now() - timedelta(days=7)

        # 1) 清理已被软删除且过期的文章
        stale_posts = (
            await db.execute(
                select(Post).where(
                    Post.deleted_at.is_not(None), Post.deleted_at < purge_cutoff
                )
            )
        ).scalars().all()
        for post in stale_posts:
            await db.delete(post)

        # 2) 清理软删除的站点（级联删掉其文章）
        stale_sites = (
            await db.execute(
                select(Site).where(
                    Site.deleted_at.is_not(None), Site.deleted_at < purge_cutoff
                )
            )
        ).scalars().all()
        purged_sites = len(stale_sites)
        for site in stale_sites:
            await db.delete(site)

        # 3) 清理旧日志，防止表无限膨胀
        log_cutoff = datetime.now() - timedelta(days=30)
        old_logs = (
            await db.execute(
                select(CrawlLog).where(CrawlLog.created_at < log_cutoff)
            )
        ).scalars().all()
        for log in old_logs:
            await db.delete(log)

    logger.info(
        "清理完成：文章 %d、站点 %d、日志 %d",
        len(stale_posts), purged_sites, len(old_logs),
    )
    return {
        "deleted_posts": len(stale_posts),
        "purged_sites": purged_sites,
        "deleted_logs": len(old_logs),
    }


async def build_stats_snapshot() -> dict:
    """全站统计。定时任务跑，缓存起来给后台看板读。

    实时算 count 在数据量大时很慢，而看板不需要秒级实时。
    """
    from app.services.stats_cache import save_snapshot

    async with session_scope() as db, no_tenant_filter_async():
        snapshot = await compute_global_stats(db)
    await save_snapshot(snapshot)
    return snapshot


async def compute_global_stats(db) -> dict:
    """计算全站与分用户的统计数据。"""
    total_users = (
        await db.execute(select(func.count(User.id)).where(User.is_active.is_(True)))
    ).scalar_one()
    total_sites = (
        await db.execute(select(func.count(Site.id)).where(Site.deleted_at.is_(None)))
    ).scalar_one()
    error_sites = (
        await db.execute(
            select(func.count(Site.id)).where(
                Site.deleted_at.is_(None), Site.error.is_(True)
            )
        )
    ).scalar_one()
    total_posts = (
        await db.execute(
            select(func.count(Post.id)).where(Post.deleted_at.is_(None))
        )
    ).scalar_one()

    # 各策略命中分布——这是持续优化解析规则的核心依据
    strategy_rows = (
        await db.execute(
            select(Post.strategy, func.count(Post.id))
            .where(Post.deleted_at.is_(None))
            .group_by(Post.strategy)
        )
    ).all()
    strategy_dist: dict[str, int] = {
        (s or "unknown"): c for s, c in strategy_rows
    }

    return {
        "generated_at": datetime.now().isoformat(),
        "total_users": total_users,
        "total_sites": total_sites,
        "error_sites": error_sites,
        "total_posts": total_posts,
        "strategy_distribution": strategy_dist,
    }