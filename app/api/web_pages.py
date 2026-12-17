"""Web 后台页面路由。

页面层与 API 层分离：页面渲染走 Jinja2，数据变更走 JSON API，
两者共用同一套认证依赖和 ORM 租户过滤。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import and_, func, or_, select

from app.api.deps import client_ip, validate_registration
from app.core.security import (
    generate_api_key,
    hash_api_key,
    hash_password,
    valid_username,
    verify_password,
)
from app.core.session import SESSION_COOKIE, session_cookie_kwargs, write_session
from app.db import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import CrawlLog, Post, Site, User
from app.core.zh_sort import to_pinyin
from app.web import (
    nav_counts,
    render,
    require_page_admin,
    require_page_user,
)
from app.core.sql_compat import desc_nulls_last

router = APIRouter(prefix="/web", tags=["后台页面"])

# 关键：别名必须指向 app.db.get_db 本身（同一个函数对象），
# FastAPI 才能按依赖的 callable 做缓存，让页面路由的 db 参数与
# require_page_user 内部用的是同一个会话。
# 若这里重新定义一个 wrapper，FastAPI 会当成两个不同依赖，
# 各自调用 get_db 生成器——路由拿到的就会是未 await 的协程。
DbSessionDep = Annotated[AsyncSession, Depends(get_db)]


async def _ai_state(user: User, db) -> dict:
    """仪表盘展示用的 AI 状态。"""
    from app.core.config import get_settings
    from app.services.ai_summary import quota_state

    settings = get_settings()
    state = await quota_state(user, db)
    return {
        "enabled": settings.ai_enabled and user.ai_enabled,
        "ai_mode": user.ai_mode,
        "has_own_key": user.has_own_ai_key,
        # daily_limit / used 是平台的每日免费额度，credits 是兑换来的余额。
        # 三个数字分开给，用户才看得懂「我的次数是从哪来的」。
        "daily_limit": state.daily_limit,
        "used": state.used_today,
        "remaining": state.remaining,
        "credits": state.credits,
        # 当前模式下缺配置：custom 缺 Key / platform 既无额度也无余额
        "key_required": (
            (user.uses_custom_ai and not user.has_own_ai_key)
            or (
                user.uses_platform_ai
                and state.daily_limit <= 0
                and state.credits <= 0
            )
        )
        and user.ai_enabled,
    }


async def _dashboard_insights(db) -> dict:
    """概览页专属数据：趋势、最新文章、抓取健康、活跃友链。

    统一用 Post.crawled_at 做时间轴而不是 created——created 是对方
    文章的发布时间，可能缺失甚至写错，用来画「最近收录」会失真。
    所有查询都走当前请求的会话，租户过滤由 ORM 事件自动注入。
    """
    from datetime import datetime, timedelta

    today = datetime.now().date()
    start_14 = datetime.combine(today - timedelta(days=13), datetime.min.time())
    start_7 = datetime.combine(today - timedelta(days=6), datetime.min.time())

    # 近 14 天每天收录几篇。MySQL 的 DATE() 返回字符串、SQLite 也是，
    # 但驱动可能给 date 对象，统一裁前 10 位最省心。
    raw_days = (
        await db.execute(
            select(func.date(Post.crawled_at), func.count(Post.id))
            .where(Post.deleted_at.is_(None), Post.crawled_at >= start_14)
            .group_by(func.date(Post.crawled_at))
        )
    ).all()
    day_counts = {str(day)[:10]: int(count) for day, count in raw_days}

    trend = []
    for back in range(13, -1, -1):
        day = today - timedelta(days=back)
        trend.append(
            {
                "label": f"{day.month}/{day.day}",
                "iso": day.isoformat(),
                "count": day_counts.get(day.isoformat(), 0),
            }
        )
    peak = max((row["count"] for row in trend), default=0) or 1

    new_7d = (
        await db.execute(
            select(func.count(Post.id)).where(
                Post.deleted_at.is_(None), Post.crawled_at >= start_7
            )
        )
    ).scalar_one()

    post_rows = (
        await db.execute(
            select(
                Post.title,
                Post.link,
                Post.created,
                Post.crawled_at,
                Post.summary,
                Post.ai_score,
                Site.name,
                Site.url,
                Site.avatar,
            )
            .join(Site, Post.site_id == Site.id)
            .where(Post.deleted_at.is_(None))
            .order_by(desc_nulls_last(Post.created), Post.id.desc())
            .limit(6)
        )
    ).all()
    recent_posts = [
        {
            "title": title,
            "link": link,
            "when": created or crawled_at,
            "summary": summary,
            "score": score,
            "site_name": site_name,
            "site_url": site_url,
            "avatar": avatar,
        }
        for title, link, created, crawled_at, summary, score, site_name, site_url, avatar in post_rows
    ]

    log_rows = (
        await db.execute(
            select(CrawlLog.status, func.count(CrawlLog.id))
            .where(CrawlLog.created_at >= start_7)
            .group_by(CrawlLog.status)
        )
    ).all()
    recent_runs = sum(int(count) for _, count in log_rows)
    recent_failed = sum(
        int(count) for status, count in log_rows if status == "failed"
    )

    top_rows = (
        await db.execute(
            select(
                Site.name, Site.url, Site.avatar, func.count(Post.id)
            )
            .join(Post, Post.site_id == Site.id)
            .where(Post.deleted_at.is_(None), Site.deleted_at.is_(None))
            .group_by(Site.id, Site.name, Site.url, Site.avatar)
            .order_by(func.count(Post.id).desc())
            .limit(5)
        )
    ).all()
    top_sites = [
        {"name": n, "url": u, "avatar": a, "count": int(c)}
        for n, u, a, c in top_rows
    ]

    failed_rows = (
        await db.execute(
            select(
                Site.name, Site.url, Site.error_message,
                Site.consecutive_failures,
            )
            .where(Site.error.is_(True))
            .order_by(Site.consecutive_failures.desc())
            .limit(3)
        )
    ).all()
    failed_sites = [
        {"name": n, "url": u, "message": m, "failures": f}
        for n, u, m, f in failed_rows
    ]

    return {
        "trend": trend,
        "trend_peak": peak,
        "new_7d": int(new_7d),
        "recent_posts": recent_posts,
        "recent_runs": recent_runs,
        "recent_failed": recent_failed,
        "top_sites": top_sites,
        "failed_sites": failed_sites,
    }


async def _page_context(request: Request, user: User, counts: dict, page: str) -> dict:
    """所有页面共用的上下文。

    counts 由调用方传入而非在这里查——部分路由（dashboard）
    自己管理会话，生命周期与其它路由不同。
    """
    return {
        "current_user": user,
        "current_page": page,
        "counts": counts,
        # 设置页直接展示明文 Key（v2.0.1 起）。
        #
        # 之前这里恒为空字符串，页面只能显示「（暂无）」。
        # 用户看到「暂无」会以为 Key 丢了，转而去点「重新生成」，
        # 而重新生成必然改变 Key——「看不到」被逼成了「Key 变了」。
        #
        # 存量账号这一列为 NULL（明文无从还原），页面会引导
        # 用户用「认领已有 Key」补上，Key 本身不变。
        "api_key_hint": (user.api_key_hash or "")[:8],
        "api_key_display": user.api_key_plain or "",
        "api_key_needs_import": not user.api_key_plain,
    }


@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
async def dashboard(
    request: Request,
    user: Annotated[User, Depends(require_page_user)],
) -> Response:
    """仪表盘。

    这里刻意不用 Depends(get_db) 注入 db，而是自己开一个会话。
    原因是叠加两个路由装饰器时，FastAPI 会为同一 handler 复用依赖缓存，
    注入的会话被求值一次后再次访问就拿到已关闭对象，
    表现为 `'coroutine' object has no attribute 'scalar_one'`。
    自己管理会话可以彻底绕开这个歧义。
    """
    from app.api.admin import compute_user_stats
    from app.db import session_scope

    async with session_scope() as db:
        stats = await compute_user_stats(db)

        strategy_rows = (
            await db.execute(
                select(Post.strategy, func.count(Post.id))
                .where(Post.deleted_at.is_(None))
                .group_by(Post.strategy)
                .order_by(func.count(Post.id).desc())
            )
        ).all()

        last_site = (
            await db.execute(
                select(Site).order_by(Site.last_crawled_at.desc()).limit(1)
            )
        ).scalar_one_or_none()

        counts = await nav_counts(db)
        ai_state = await _ai_state(user, db)
        insights = await _dashboard_insights(db)

    ctx = await _page_context(request, user, counts, "dashboard")
    ctx.update(
        stats=stats,
        strategy_rows=strategy_rows,
        last_crawled=last_site.last_crawled_at if last_site else None,
        ai=ai_state,
        insights=insights,
    )
    return render(request, "dashboard.html", ctx)


@router.get("/sites", include_in_schema=False)
async def sites_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
    filter: Annotated[str, Query(pattern="^(all|error)$")] = "all",
    search: str | None = None,
) -> Response:
    from sqlalchemy import or_

    stmt = select(Site)
    if filter == "error":
        stmt = stmt.where(Site.error.is_(True))
    if search:
        stmt = stmt.where(or_(Site.name.contains(search), Site.url.contains(search)))
    stmt = stmt.order_by(Site.error.desc())

    rows = (await db.execute(stmt)).scalars().all()
    # 应用层按拼音排，理由见 app/api/sites.py 的 list_sites
    rows = sorted(rows, key=lambda x: (not x.error, to_pinyin(x.name)))

    # 附上每站文章数，避免 N+1 查询
    counts = {}
    if rows:
        counts = dict(
            (
                await db.execute(
                    select(Post.site_id, func.count(Post.id))
                    .where(
                        Post.site_id.in_([s.id for s in rows]),
                        Post.deleted_at.is_(None),
                    )
                    .group_by(Post.site_id)
                )
            ).all()
        )

    sites = []
    for s in rows:
        s.post_count = counts.get(s.id, 0)
        sites.append(s)

    ctx = await _page_context(request, user, await nav_counts(db), "sites")
    # 批量采集任务状态从数据库读（持久化，刷新/重启后一致），
    # 首屏直接渲染，不依赖前端初次请求是否成功。
    from app.services import crawl_task

    crawl_init = await crawl_task.get_task_snapshot(user.id)
    ctx.update(sites=sites, filter=filter, search=search, crawl_init=crawl_init)
    return render(request, "sites.html", ctx)


@router.get("/posts", include_in_schema=False)
async def posts_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    summary: Annotated[str, Query()] = "all",
) -> Response:
    """文章流页。summary 三个标签：all / summarized / unsummarized。

    筛选在 SQL 层做，分页 total 也是筛选后的 count —— 否则切到
    「未摘要」时翻页会按全量文章算页码，翻两页就空了。
    三个标签各自的计数单独查，供标签上的角标显示。
    """
    # 标签值与 SQL 条件的映射。非法值一律回落到 all。
    # 空串摘要等同于「无摘要」，与模板里 {% if post.summary %} 的判断保持一致。
    has_summary = and_(Post.summary.is_not(None), Post.summary != "")
    no_summary = or_(Post.summary.is_(None), Post.summary == "")
    summary_cond = {
        "summarized": has_summary,
        "unsummarized": no_summary,
    }
    if summary not in summary_cond and summary != "all":
        summary = "all"

    base_where = [Post.deleted_at.is_(None)]
    if summary in summary_cond:
        base_where.append(summary_cond[summary])

    stmt = (
        select(Post, Site.name, Site.url, Site.avatar)
        .join(Site, Post.site_id == Site.id)
        .where(*base_where)
        .order_by(desc_nulls_last(Post.created), Post.id.desc())
        .offset(offset)
        .limit(limit + 1)
    )
    rows = (await db.execute(stmt)).all()

    has_more = len(rows) > limit
    rows = rows[:limit]

    posts = []
    for p, site_name, site_url, avatar in rows:
        p.site_name = site_name
        p.site_url = site_url
        p.avatar = avatar
        posts.append(p)

    counts = await nav_counts(db)
    count_all = counts["posts"]
    count_summarized = (
        await db.execute(
            select(func.count(Post.id)).where(
                Post.deleted_at.is_(None), has_summary
            )
        )
    ).scalar_one()
    count_unsummarized = count_all - count_summarized

    # 当前标签筛选后的总数，分页完全基于它。
    total = {
        "all": count_all,
        "summarized": count_summarized,
        "unsummarized": count_unsummarized,
    }[summary]
    total_pages = max(1, (total + limit - 1) // limit)
    ctx = await _page_context(request, user, counts, "posts")
    ctx.update(
        posts=posts,
        has_more=has_more,
        offset=offset,
        limit=limit,
        total=total,
        total_pages=total_pages,
        page=offset // limit + 1,
        prev_offset=max(0, offset - limit),
        last_offset=(total_pages - 1) * limit,
        summary=summary,
        count_all=count_all,
        count_summarized=count_summarized,
        count_unsummarized=count_unsummarized,
    )
    return render(request, "posts.html", ctx)


@router.get("/failed", include_in_schema=False)
async def failed_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
) -> Response:
    failed = (
        await db.execute(
            select(Site)
            .where(Site.error.is_(True))
            .order_by(Site.consecutive_failures.desc(), Site.last_crawled_at.desc())
        )
    ).scalars().all()

    logs = (
        await db.execute(
            select(CrawlLog).order_by(CrawlLog.created_at.desc()).limit(30)
        )
    ).scalars().all()

    ctx = await _page_context(request, user, await nav_counts(db), "failed")
    ctx.update(failed=failed, logs=logs)
    return render(request, "failed.html", ctx)


@router.get("/settings", include_in_schema=False)
async def settings_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
) -> Response:
    from app.core.config import get_settings
    from app.core.session import NEW_KEY_COOKIE

    ctx = await _page_context(request, user, await nav_counts(db), "settings")
    from app.core.cron import CRON_PRESETS, describe_cron
    from app.services.llm import PROVIDER_DISPLAY_NAMES
    from app.services.redeem import plan_catalog

    settings = get_settings()

    # 注册后的一次性 Cookie 只是为了多显示一条「账号创建成功」的提示，
    # 不再承担「唯一一次看到明文」的职责。
    #
    # 这里曾经写成 api_key_display=new_key（无条件覆盖），
    # 没带 Cookie 时就是空字符串 —— 设置页于是永远显示「（暂无）」，
    # 用户以为 Key 丢了只能去点「重新生成」。现在优先用库里的明文，
    # 只有刚注册那一刻才用 Cookie 里的值。
    new_key = request.cookies.get(NEW_KEY_COOKIE, "")

    ctx.update(
        quota=user.quota_limit(settings.ai_daily_quota),
        providers=list(PROVIDER_DISPLAY_NAMES),
        provider_names=PROVIDER_DISPLAY_NAMES,
        # 采集频率预设
        cron_presets=CRON_PRESETS,
        cron_preset_values=[v for _, v, _ in CRON_PRESETS],
        # 平台默认频率：用户不填就按这个跑，得让人看得见。
        default_crawl_cron=settings.crawl_cron,
        default_crawl_cron_desc=describe_cron(settings.crawl_cron),
        default_link_cron=settings.link_page_cron,
        default_link_cron_desc=describe_cron(settings.link_page_cron),
        allow_registration=settings.allow_registration,
        api_key_display=new_key or user.api_key_plain or "",
        api_key_is_new=bool(new_key),
        # 兑换码余额与定价目录：设置页的「AI 摘要」区直接展示与兑换
        ai_credits=user.ai_summary_credits or 0,
        redeem_plans=plan_catalog(),
    )
    response = render(request, "settings.html", ctx)
    if new_key:
        response.delete_cookie(NEW_KEY_COOKIE, path="/web")
    return response


@router.get("/link-pages", include_in_schema=False)
async def link_pages_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
) -> Response:
    """友链页管理。"""
    from app.models import LinkPage

    pages = (
        await db.execute(
            select(LinkPage)
            .where(LinkPage.user_id == user.id)
            .order_by(LinkPage.created_at.desc())
        )
    ).scalars().all()

    ctx = await _page_context(request, user, await nav_counts(db), "link-pages")
    ctx.update(link_pages=pages)
    return render(request, "link_pages.html", ctx)


# ---- 兑换码（用户侧） ----


@router.get("/redeem", include_in_schema=False)
async def redeem_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_user)],
) -> Response:
    """兑换平台 AI 摘要次数。

    单独开一页而不只放在设置页里，是因为这是**用户要花钱**的动作：
    他可能从概览页的提示、从群里发的链接直接进来，
    需要一屏说清「还剩几次 / 各档多少钱 / 怎么用」。

    设置页只放一个快捷入口，重活在这里。
    """
    from app.core.config import get_settings
    from app.services.redeem import my_codes, plan_catalog, price_yuan

    codes = await my_codes(db, user.id)
    ctx = await _page_context(request, user, await nav_counts(db), "redeem")
    ctx.update(
        credits=user.ai_summary_credits or 0,
        plans=plan_catalog(),
        my_codes=codes,
        price_yuan=price_yuan,
        # 购买入口走配置。留空时模板不渲染按钮——
        # 有些部署只想让管理员私下发码，不该硬塞一个买不到的链接。
        buy_url=get_settings().redeem_buy_url,
    )
    return render(request, "redeem.html", ctx)


# ---- 平台管理 ----


@router.get("/admin", include_in_schema=False)
async def admin_home(
    request: Request,
    user: Annotated[User, Depends(require_page_admin)],
    tab: str = Query(default="overview", pattern="^(overview|users|redeem|ai)$"),
) -> Response:
    """管理员中心统一入口。

    原来「用户管理」「兑换码管理」是两个并列的侧栏项，功能越加越散。
    这里只做跳转，筛选参数原样带过去——查询和分页逻辑仍由各自的
    页面路由负责，避免两处实现漂移。
    """
    from urllib.parse import parse_qsl, urlencode

    target = {
        "overview": "/web/admin/overview",
        "redeem": "/web/admin/redeem",
        "ai": "/web/admin/ai",
    }.get(tab, "/web/admin/users")
    rest = [(k, v) for k, v in parse_qsl(request.url.query) if k != "tab"]
    if rest:
        target = f"{target}?{urlencode(rest)}"
    return RedirectResponse(target, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/admin/overview", include_in_schema=False)
async def admin_overview_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_admin)],
) -> Response:
    """平台总览：友链/文章/兑换码/AI 用量等全站数字。仅管理员可见。"""
    from app.services.admin_overview import build_admin_overview

    overview = await build_admin_overview(db)
    ctx = await _page_context(
        request, user, await nav_counts(db), "admin-overview"
    )
    ctx.update(overview=overview, admin_tab="overview")
    return render(request, "admin_overview.html", ctx)


@router.get("/admin/users", include_in_schema=False)
async def admin_users_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_admin)],
    search: str | None = None,
    status_filter: str = Query(
        default="all", alias="status", pattern="^(all|active|disabled)$"
    ),
    role: str = Query(default="all", pattern="^(all|admin|user)$"),
    page: int = Query(default=1, ge=1),
) -> Response:
    """平台用户管理。仅管理员可见。

    查询本体复用 ``app.api.admin_users.query_users``——
    页面和 JSON 接口必须用同一套筛选逻辑，否则「搜出来的」
    和「翻页后的」会对不上。
    """
    from app.api.admin_users import platform_overview, query_users

    page_size = 25
    result = await query_users(
        db,
        search=search,
        status_filter=status_filter,
        role=role,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    overview = await platform_overview(user, db)

    ctx = await _page_context(
        request, user, await nav_counts(db), "admin-users"
    )
    ctx.update(
        overview=overview,
        users=result.items,
        total=result.total,
        page=page,
        page_size=page_size,
        total_pages=max(1, (result.total + page_size - 1) // page_size),
        search=search or "",
        status_filter=status_filter,
        role=role,
        # 前端据此判断「这一行是不是自己」，自己的停用/降权按钮要禁用
        me_id=user.id,
        # 管理员中心当前选中的 Tab
        admin_tab="users",
    )
    return render(request, "admin_users.html", ctx)


@router.get("/admin/redeem", include_in_schema=False)
async def admin_redeem_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_admin)],
    status_filter: str = Query(
        default="all", alias="status", pattern="^(all|unused|used|revoked)$"
    ),
    plan: str = Query(default="all", pattern="^(all|trial|standard)$"),
    batch_id: int | None = Query(default=None, ge=1),
    q: str | None = Query(default=None, max_length=32),
    page: int = Query(default=1, ge=1),
) -> Response:
    """兑换码生成器。仅管理员可见。

    生成逻辑走 ``POST /api/admin/redeem-codes/batches``，
    页面只负责把批次和码列出来。查询本体复用 ``query_codes`` /
    ``query_batches``，与 JSON 接口共用同一套筛选逻辑——
    否则「页面上看到的」和「导出/接口拿到的」会对不上。
    """
    from app.api.admin_redeem import query_batches, query_codes
    from app.services.redeem import plan_catalog, price_yuan

    page_size = 25
    codes, codes_total, counts = await query_codes(
        db,
        status_filter=status_filter,
        plan=plan,
        batch_id=batch_id,
        keyword=q,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    batches, _ = await query_batches(db, limit=30, offset=0)

    # 翻页链接要带上当前筛选条件，所以直接在 Python 里拼好 query string——
    # 模板里用 dict | urlencode 会把 batch_id=None 这种也塞进 URL。
    from urllib.parse import urlencode

    filter_params = {"q": q or "", "status": status_filter, "plan": plan}
    if batch_id:
        filter_params["batch_id"] = str(batch_id)

    ctx = await _page_context(
        request, user, await nav_counts(db), "admin-redeem"
    )
    ctx.update(
        plans=plan_catalog(),
        price_yuan=price_yuan,
        batches=batches,
        codes=codes,
        counts=counts,
        codes_total=codes_total,
        page=page,
        page_size=page_size,
        total_pages=max(1, (codes_total + page_size - 1) // page_size),
        status_filter=status_filter,
        plan=plan,
        batch_id=batch_id,
        q=q or "",
        filter_qs=urlencode(filter_params),
        # 管理员中心当前选中的 Tab
        admin_tab="redeem",
    )
    return render(request, "admin_redeem.html", ctx)


@router.get("/admin/ai", include_in_schema=False)
async def admin_ai_page(
    request: Request,
    db: DbSessionDep,
    user: Annotated[User, Depends(require_page_admin)],
) -> Response:
    """平台 AI 接口设置。仅管理员可见。

    直接复用 JSON 接口的查询函数——页面和 API 展示同一份数据，
    不会出现「页面显示已配置、接口说没配」这种漂移。
    """
    from app.api.admin_ai import get_providers

    data = await get_providers(user, db)
    ctx = await _page_context(
        request, user, await nav_counts(db), "admin-ai"
    )
    ctx.update(
        ai_providers=data.items,
        ai_source=data.source,
        ai_provider_catalog=data.providers,
        admin_tab="ai",
    )
    return render(request, "admin_ai.html", ctx)


# ---- 认证页面 ----


@router.get("/login", include_in_schema=False)
async def login_page(
    request: Request,
    db: DbSessionDep,
    next: str = "/web",
) -> Response:
    from app.core.config import get_settings

    return render(
        request,
        "auth.html",
        {
            "mode": "login",
            "next": next,
            "allow_registration": get_settings().allow_registration,
        },
    )


@router.get("/register", include_in_schema=False)
async def register_page(request: Request, db: DbSessionDep) -> Response:
    from app.core.config import get_settings

    return render(
        request,
        "auth.html",
        {
            "mode": "register",
            "allow_registration": get_settings().allow_registration,
        },
    )


@router.post("/login", include_in_schema=False)
async def login_submit(
    request: Request,
    db: DbSessionDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> Response:
    user = (
        await db.execute(
            select(User).where(func.lower(User.username) == username.strip().lower())
        )
    ).scalar_one_or_none()

    if user is None or not verify_password(password, user.password_hash):
        return render(
            request,
            "auth.html",
            {
                "mode": "login",
                "error": "用户名或密码错误",
                "form_data": {"username": username},
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if not user.is_active:
        return render(
            request,
            "auth.html",
            {"mode": "login", "error": "账号已被禁用"},
            status_code=status.HTTP_403_FORBIDDEN,
        )

    from datetime import datetime

    user.last_login_at = datetime.now()
    user.last_login_ip = client_ip(request)
    await db.commit()

    resp = RedirectResponse("/web", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        SESSION_COOKIE, write_session(user.id), **session_cookie_kwargs()
    )
    return resp


@router.post("/register", include_in_schema=False)
async def register_submit(
    request: Request,
    db: DbSessionDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    email: Annotated[str, Form()] = "",
) -> Response:
    from app.core.config import get_settings
    from app.core.session import NEW_KEY_COOKIE, NEW_KEY_COOKIE_MAX_AGE

    settings = get_settings()
    username = username.strip()

    if not settings.allow_registration:
        return render(
            request,
            "auth.html",
            {
                "mode": "register",
                "allow_registration": False,
                "error": "平台暂不开放自助注册，请联系管理员开通账号",
                "form_data": {"username": username, "email": email},
            },
            status_code=status.HTTP_403_FORBIDDEN,
        )

    error = None
    try:
        validate_registration(username, password)
    except HTTPException as exc:
        error = exc.detail

    if error is None:
        exists = (
            await db.execute(
                select(User).where(func.lower(User.username) == username.lower())
            )
        ).scalar_one_or_none()
        if exists is not None:
            error = "用户名已被占用"

    if error:
        return render(
            request,
            "auth.html",
            {
                "mode": "register",
                "allow_registration": True,
                "error": error,
                "form_data": {"username": username, "email": email},
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # 第一个账号自动成为管理员，否则全新部署没有人能进管理页
    user_count = (await db.execute(select(func.count(User.id)))).scalar_one()

    api_key = generate_api_key()
    user = User(
        username=username,
        password_hash=hash_password(password),
        email=email.strip() or None,
        api_key_hash=hash_api_key(api_key),
        api_key_plain=api_key,
        is_admin=int(user_count) == 0,
        last_login_ip=client_ip(request),
    )
    db.add(user)
    await db.commit()

    # 跳设置页：新用户一进来就能看到自己的 Key 并复制。
    # 即使这次没复制，明文也已经在库里，以后随时能查看。
    resp = RedirectResponse("/web/settings", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        SESSION_COOKIE, write_session(user.id), **session_cookie_kwargs()
    )
    resp.set_cookie(
        NEW_KEY_COOKIE,
        api_key,
        max_age=NEW_KEY_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.base_url.startswith("https://"),
        path="/web",
    )
    return resp





@router.post("/logout", include_in_schema=False)
async def logout() -> Response:
    resp = RedirectResponse("/web/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp