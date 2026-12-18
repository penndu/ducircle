"""AI 摘要相关接口。"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import CurrentUserSession, DbSession
from app.models import AIQuotaLog, Post
from app.services.ai_summary import (
    AIKeyRequired,
    QuotaExceeded,
    summarize_single,
)

router = APIRouter(prefix="/api/ai", tags=["AI 摘要"])


class QuotaOut(BaseModel):
    enabled: bool
    ai_mode: str
    has_own_key: bool
    used_today: int
    daily_limit: int
    remaining: int | None
    # 当前模式下缺少生成所需配置：
    # custom 模式缺 Key，或 platform 模式既没额度也没兑换余额。
    key_required: bool = False
    # 兑换码换来的剩余次数
    credits: int = 0


class RedeemIn(BaseModel):
    code: str = Field(min_length=4, max_length=64)


class RedeemOut(BaseModel):
    ok: bool
    code: str
    plan: str
    plan_label: str
    credits_added: int
    credits: int


class SummarizeResultOut(BaseModel):
    ok: bool
    summary: str | None = None
    score: float | None = None
    model: str | None = None
    reason: str | None = None


class SelectedBatchIn(BaseModel):
    # 文章页勾选的 IDs。上限和后台任务一次能跑的量保持一致，
    # 防止一次塞几千篇把后台任务拖死。
    post_ids: list[int] = Field(min_length=1, max_length=50)


def _reject_without_quota(state) -> None:
    """手动生成前的统一拦截：没 Key 也没余额就别说「已开始」。"""
    if state.allowed:
        return
    raise HTTPException(
        status_code=403,
        detail=(
            "生成摘要需要你自己的 API Key，或用兑换码兑换平台内置 AI 的摘要次数。"
            "到「设置 → AI 摘要」填写或兑换，填完立即生效。"
        ),
    )


@router.get("/quota", response_model=QuotaOut, summary="我的 AI 额度")
async def my_quota(user: CurrentUserSession, db: DbSession) -> QuotaOut:
    """查询今天的可用情况。设置页与概览页展示这个。

    三个数字要分开给：``daily_limit``/``used_today`` 是平台每天送的免费额度，
    ``credits`` 是用户用兑换码买来的余额。混成一个数字的话，
    用户没法判断「我的次数怎么突然变少了」。
    """
    from app.core.config import get_settings
    from app.services.ai_summary import quota_state

    state = await quota_state(user, db)
    settings = get_settings()

    return QuotaOut(
        enabled=settings.ai_enabled and user.ai_enabled,
        ai_mode=user.ai_mode,
        has_own_key=user.has_own_ai_key,
        used_today=state.used_today,
        daily_limit=state.daily_limit,
        remaining=state.remaining,
        key_required=(
            (user.uses_custom_ai and not user.has_own_ai_key)
            or (
                user.uses_platform_ai
                and state.daily_limit <= 0
                and state.credits <= 0
            )
        )
        and user.ai_enabled,
        credits=state.credits,
    )


@router.post("/redeem", response_model=RedeemOut, summary="兑换码兑换 AI 摘要次数")
async def redeem(user: CurrentUserSession, db: DbSession, payload: RedeemIn) -> RedeemOut:
    """把兑换码换成平台 AI 摘要次数。

    次数直接累加到余额上：同一账号可以兑多张，2 元 + 10 元 = 1100 次。
    兑换码不设有效期，兑了就一直有效。
    """
    from app.services.redeem import RedeemError, redeem_code

    try:
        result = await redeem_code(db, user=user, raw_code=payload.code)
    except RedeemError as exc:
        # 400 而不是 404/409：对用户来说都是「这个码不能用」，
        # 具体原因写在 detail 里，前端原样显示。
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await db.commit()
    return RedeemOut(**result)


@router.get("/usage", summary="额度使用历史")
async def usage_history(
    user: CurrentUserSession,
    db: DbSession,
    days: int = Query(default=14, ge=1, le=90),
) -> list[dict]:
    """最近 N 天的额度消耗。用于画出使用趋势。

    只统计平台免费额度那一桶——自带 Key 和兑换余额都不是平台的支出。
    """
    from datetime import date, timedelta

    since = date.today() - timedelta(days=days)

    rows = (
        await db.execute(
            select(AIQuotaLog.quota_date, func.count(AIQuotaLog.id))
            .where(
                AIQuotaLog.user_id == user.id,
                AIQuotaLog.quota_date >= since,
                AIQuotaLog.from_user_key.is_(False),
                AIQuotaLog.from_credit.is_(False),
            )
            .group_by(AIQuotaLog.quota_date)
            .order_by(AIQuotaLog.quota_date)
        )
    ).all()

    # 补齐没有记录的日期，折线图才不会断裂
    counts = dict(rows)
    today = date.today()
    return [
        {
            "date": (since + timedelta(days=i)).isoformat(),
            "count": counts.get(since + timedelta(days=i), 0),
        }
        for i in range(days + 1)
        if since + timedelta(days=i) <= today
    ]


@router.post(
    "/posts/{post_id}/summarize",
    response_model=SummarizeResultOut,
    summary="为单篇文章生成摘要",
)
async def trigger_summarize(
    post_id: int,
    user: CurrentUserSession,
    db: DbSession,
) -> SummarizeResultOut:
    """立即为指定文章生成摘要。

    会真的去抓文章页面（可能耗时十几秒），因此同步返回而不是后台任务——
    用户点按钮就是想看到结果。
    """
    from app.models import User as UserModel

    post = (
        await db.execute(
            select(Post).where(Post.id == post_id, Post.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="文章不存在")

    user_model = await db.get(UserModel, user.id)
    try:
        result = await summarize_single(user.id, post_id)
    except AIKeyRequired as exc:
        # 403 而不是 429：这不是「等一会儿再来」，是「去填个 Key」
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return SummarizeResultOut(**result)


@router.get("/batch-status", summary="摘要生成的状态")
async def batch_summary_status(user: CurrentUserSession) -> dict:
    """批量摘要任务的进度与结果。

    前端轮询这个接口显示「跑到第几篇、成不成功、为什么失败」，
    而不是只弹一句「已触发」就让人干等。
    """
    from app.services.summary_status import get_status

    status = await get_status(user.id)
    if status is None:
        return {"state": "idle"}
    return status


@router.post("/batch", summary="批量生成待处理文章的摘要")
async def batch_summarize(
    user: CurrentUserSession,
    db: DbSession,
    limit: int = Query(default=20, ge=1, le=100),
    background: BackgroundTasks = None,  # type: ignore[assignment]
) -> dict:
    """为所有「还没有摘要」的文章生成摘要。

    放后台执行——可能要跑几分钟，用户不该干等。
    """
    from app.services.ai_summary import quota_state, summarize_pending_for_user

    # 前置拦截：既没填 Key 又没有兑换余额时，直接说清楚，
    # 别让用户点了按钮等半天，最后看到一句「生成失败」。
    #
    # ⚠️ 别把 quota_state 的 daily_limit 写回 limit 变量——
    # 那会把「要处理几篇」变成「每日额度上限」，用户自带 Key 时上限是 0，
    # 结果一篇都不处理，接口还返回 200 说「已开始」。
    # 两个值含义不同，名字必须分开。
    state = await quota_state(user, db)
    _reject_without_quota(state)

    background.add_task(summarize_pending_for_user, user.id, limit)
    return {"ok": True, "message": f"已开始为最多 {limit} 篇文章生成摘要"}


@router.post(
    "/posts/batch-summarize",
    summary="批量生成勾选文章的摘要",
)
async def batch_summarize_selected(
    payload: SelectedBatchIn,
    user: CurrentUserSession,
    db: DbSession,
    background: BackgroundTasks = None,  # type: ignore[assignment]
) -> dict:
    """文章页勾选批量生成。和 ``/batch`` 的区别是**只跑选中的文章**。

    手动摘要模式下，这是唯一的生成入口；自动模式下也允许用它补漏。
    文章归属由租户过滤器保证——传别人的 ID 会当成「不存在」。
    """
    from app.services.ai_summary import quota_state, summarize_pending_for_user

    ids = list(dict.fromkeys(payload.post_ids))
    found = set(
        (
            await db.execute(
                select(Post.id).where(
                    Post.id.in_(ids), Post.deleted_at.is_(None)
                )
            )
        ).scalars().all()
    )
    if len(found) != len(ids):
        raise HTTPException(status_code=404, detail="部分文章不存在或已删除")

    _reject_without_quota(await quota_state(user, db))
    background.add_task(summarize_pending_for_user, user.id, len(ids), ids)
    return {"ok": True, "message": f"已开始为 {len(ids)} 篇文章生成摘要"}


@router.post("/posts/{post_id}/reset", summary="清除文章摘要")
async def reset_summary(
    post_id: int, user: CurrentUserSession, db: DbSession
) -> dict:
    """清除摘要以便重新生成。也会解锁人工修正状态。"""
    post = (
        await db.execute(
            select(Post).where(Post.id == post_id, Post.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="文章不存在")

    post.summary = None
    post.ai_score = None
    post.ai_reason = None
    post.summary_content_hash = None
    post.summary_edited = False
    # 一并清掉「永久失败」标记——用户手动点了就是想让重试
    post.summary_failed = False
    post.summary_error = None
    return {"ok": True}


@router.patch("/posts/{post_id}", summary="手动修正摘要")
async def edit_summary(
    post_id: int,
    user: CurrentUserSession,
    db: DbSession,
    summary: str = Query(..., min_length=1, max_length=1000),
    score: float | None = Query(None, ge=0, le=10),
) -> dict:
    """人工修正摘要。

    修正后会被标记 summary_edited，自动任务不再覆盖——
    用户的判断优先于模型的判断。
    """
    post = (
        await db.execute(
            select(Post).where(Post.id == post_id, Post.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="文章不存在")

    post.summary = summary.strip()
    post.summary_edited = True
    if score is not None:
        post.ai_score = score
    return {"ok": True, "summary": post.summary}