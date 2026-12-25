"""AI 摘要服务。

计费双轨（需求 Q19=C）：
- 用户自带 Key → 不消耗平台额度，不受每日上限限制
- 用平台额度 → 按 (用户, 日期) 计数，超额直接拒绝

**平台额度其实是两桶**（v2.1.0 起）：

- 免费日额度 ``ai_daily_quota``：平台送的，每天重置，不用就作废
- 兑换余额 ``users.ai_summary_credits``：用户用兑换码买的，可累加、不过期

先花免费的那桶，再花花钱买的——免费额度当天不作废就没了，
余额永远在，顺序反了用户会觉得自己被薅。

防重复花钱：正文哈希没变就不重新生成。这一条比什么优化都有效——
大多数文章抓取后正文不会再变。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date

import httpx
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.tenant import as_tenant_async
from app.db import session_scope
from app.models import AIQuotaLog, Post, Site, User
from app.models.user import SUMMARY_MODE_AUTO
from app.services.extractor import (
    content_hash,
    extract_content,
    is_spa_skeleton,
    needs_summary,
    with_ssr_query,
)
from app.services.llm import LLMClient, LLMError, parse_summary_response
from app.services.summary_status import set_status
from app.core.sql_compat import desc_nulls_last

logger = logging.getLogger("ducircle.summary")


SUMMARY_PROMPT = """请阅读下面这篇博客文章，生成摘要和推荐分。

要求：
1. summary：用中文写2~3 句话概括核心内容，说清楚「作者讲了什么、有没有干货」。
   不要空话套话，不要"本文介绍了..."这种模板腔，直接讲内容。
   **控制在 150 字以内**，别展开细说。
2. score：0~10 的推荐分，衡量「值不值得点开」。
   9-10 必读干货；7-8 有价值；5-6 一般；3 以下可以不读。
3. reason：一句话说明打分理由，30 字以内。

文章标题：{title}
文章来源：{site}

正文：
{content}

只返回 JSON，格式：
{{"summary": "...", "score": 8.5, "reason": "..."}}"""

SYSTEM_PROMPT = (
    "你是一位资深博客编辑，擅长用简洁有力的中文概括文章要点。"
    "你的摘要直接讲内容，不使用任何模板化表达。"
)


class QuotaExceeded(Exception):
    """平台额度用尽。"""


class AIKeyRequired(Exception):
    """用户没填自己的 API Key，而平台又不提供免费额度。

    与 QuotaExceeded 分开是因为提示完全不同：
    前者是「今天用完了，明天再来」，
    后者是「填个 Key 就能用」——后者是可操作的引导。
    """


async def check_quota(user: User, db) -> tuple[bool, int, int]:
    """兼容旧调用：返回 (是否可用, 今日已用免费额度, 每日免费上限)。"""
    state = await quota_state(user, db)
    return state.allowed, state.used_today, state.daily_limit


@dataclass
class QuotaState:
    """一次额度判定的完整结果。

    ``source`` 决定这次生成从哪一桶里扣：

    - ``own_key``：用户自己的 Key，不占平台任何资源
    - ``free``：平台的每日免费额度
    - ``credit``：兑换码换来的余额（用户付过钱）
    - ``none``：都不行——要么去填 Key，要么去兑一张码
    """

    source: str
    used_today: int
    daily_limit: int
    credits: int

    @property
    def allowed(self) -> bool:
        return self.source != "none"

    @property
    def remaining(self) -> int | None:
        """还能生成几次。None 表示不受限（自带 Key）。"""
        if self.source == "own_key":
            return None
        return max(0, self.daily_limit - self.used_today) + self.credits


async def quota_state(user: User, db) -> QuotaState:
    """判定这次生成能用哪一桶额度。

    先按 ``ai_mode`` 分流：

    - ``custom``：用户自带 Key → ``own_key``（不扣平台）。
      选了自定义却没填 Key → ``none``，提示去填，绝不能悄悄改用平台额度。
    - ``platform``：走平台预算——每日免费额度 → 兑换余额。
      即使库里存着 Key 也**不用**，否则「选平台扣次数」就是空话。

    免费额度排在兑换余额前面，是因为免费额度当天不用就作废，
    而余额永远在——先花会过期的那个，对用户最有利。
    """
    settings = get_settings()
    limit = user.quota_limit(settings.ai_daily_quota)
    credits = user.ai_summary_credits or 0

    if not user.ai_enabled:
        return QuotaState("none", 0, limit, credits)

    if user.uses_custom_ai:
        if user.has_own_ai_key:
            return QuotaState("own_key", 0, limit, credits)
        return QuotaState("none", 0, limit, credits)

    # platform 模式：只看平台那两桶，不碰自带 Key
    # 只数「免费额度」那一桶：带 from_user_key 的是用户自己花的钱，
    # 带 from_credit 的是用户买来的余额，都不能算进平台白送的额度。
    used = (
        await db.execute(
            select(func.count(AIQuotaLog.id)).where(
                AIQuotaLog.user_id == user.id,
                AIQuotaLog.quota_date == date.today(),
                AIQuotaLog.from_user_key.is_(False),
                AIQuotaLog.from_credit.is_(False),
            )
        )
    ).scalar_one()

    used = int(used)
    if limit > 0 and used < limit:
        return QuotaState("free", used, limit, credits)
    if credits > 0:
        return QuotaState("credit", used, limit, credits)
    return QuotaState("none", used, limit, credits)


async def _log_usage(
    db,
    *,
    user: User,
    post: Post,
    provider: str,
    model: str | None,
    from_user_key: bool,
    from_credit: bool,
) -> None:
    """记一笔额度消耗。

    ``(user_id, quota_date, post_id)`` 上有唯一约束：用户点了「重置摘要」
    再生成一次，第二次插入会撞约束、把这批任务的会话搞脏。
    所以先查一次，有就不重复写——这一行的用途是「今日用量统计」，
    不是账本；真正的账本是 ``users.ai_summary_credits`` 余额。
    """
    today = date.today()
    exists = (
        await db.execute(
            select(AIQuotaLog.id).where(
                AIQuotaLog.user_id == user.id,
                AIQuotaLog.quota_date == today,
                AIQuotaLog.post_id == post.id,
            )
        )
    ).first()
    if exists:
        return

    db.add(
        AIQuotaLog(
            user_id=user.id,
            post_id=post.id,
            quota_date=today,
            provider=provider,
            model=model,
            from_user_key=from_user_key,
            from_credit=from_credit,
        )
    )


def _build_client(user: User, settings) -> tuple[LLMClient, str]:
    """按 ai_mode 构造客户端——与 quota_state 的分流必须一致。

    平台模式这里仍返回 .env 配置的客户端：库里没配置时走这条，
    保证升级前后行为一致；库里有配置时由 _resolve_client 改走主备分发。
    """
    if user.uses_custom_ai and user.has_own_ai_key:
        provider = user.ai_provider or settings.ai_platform_provider
        return (
            LLMClient(
                provider=provider,
                api_key=user.ai_api_key,
                model=user.ai_model,
            ),
            provider,
        )
    # platform 模式（或 custom 但没 Key 的兜底）：用平台内置配置
    return (
        LLMClient(
            provider=settings.ai_platform_provider,
            api_key=settings.ai_platform_api_key,
            model=settings.ai_platform_model,
        ),
        settings.ai_platform_provider,
    )


class _PlatformDispatcher:
    """平台主备的调用包装：对外像 LLMClient，内部按主→备切换。"""

    def __init__(self, clients: list) -> None:
        self.clients = clients
        self._used = clients[0]

    @property
    def model(self) -> str:
        return self._used.client.model

    @property
    def provider(self) -> str:
        return f"platform/{self._used.slot}"

    async def complete(self, prompt: str, **kwargs) -> str:
        from app.services.platform_ai import complete_on_platform

        raw, used = await complete_on_platform(self.clients, prompt, **kwargs)
        self._used = used
        return raw


def _resolve_client(user: User, settings, platform_clients: list | None = None):
    """库里配了平台接口就用主备分发；否则走原来的 _build_client。

    保留 _build_client 作为单一入口也照顾了现有测试：它们 monkeypatch
    这个函数来避免真实网络调用，库表为空时依然生效。
    """
    if platform_clients:
        return _PlatformDispatcher(platform_clients), "platform"
    return _build_client(user, settings)


async def summarize_post(
    post: Post, user: User, db, *, skip_reason: list[str] | None = None
) -> dict | None:
    """为单篇文章生成摘要。

    返回 None 表示跳过（正文抽取失败、人工锁定等）。
    skip_reason 传入列表时，跳过原因写进列表——手动触发的按钮需要把它提示给用户。
    """

    def skip(reason: str) -> None:
        if skip_reason is not None:
            skip_reason.append(reason)
        return None

    settings = get_settings()
    if not settings.ai_enabled:
        logger.debug("AI 摘要功能未启用")
        return skip("AI 摘要功能未启用")

    # 人工修正过的摘要不覆盖——Q19 的需求里明确要这个保护
    if post.summary_edited:
        return skip("这篇摘要已人工修改，不会被覆盖")

    if not user.ai_enabled:
        return skip("你的 AI 摘要已停用，请到「设置 → AI 摘要」开启")

    # ---- 抽取正文 ----
    site_url = None
    site = await db.get(Site, post.site_id)
    if site:
        site_url = site.url

    content = await _extract_content(post, site_url)
    if not content:
        logger.info("文章 %d 正文抽取失败，跳过摘要", post.id)
        return skip("正文抽取失败：文章页可能是动态渲染或已失效")

    chash = content_hash(content)

    # 正文没变就不重复花钱
    if not needs_summary(post.summary_content_hash, chash):
        logger.debug("文章 %d 正文未变化，跳过", post.id)
        return skip("正文未变化，无需重新生成")

    # ---- 平台模式前置检查 ----
    # 库里启用的接口优先；一条都没启用才回退 .env。
    # 两处都没有 Key 时给出可读提示，别让底层报 "Illegal header value"。
    platform_clients: list | None = None
    if not user.uses_custom_ai:
        from app.services.platform_ai import load_platform_clients

        platform_clients, platform_source = await load_platform_clients(db)
        # .env 回退仍走原来的 _build_client——保持升级前后行为一致，
        # 也让依赖 mock _build_client 的测试继续有效。
        if platform_source != "db":
            platform_clients = None
        if not platform_clients and not settings.ai_platform_api_key:
            logger.warning("平台 AI 未配置服务端 Key，用户 %d 无法生成摘要", user.id)
            return skip(
                "平台 AI 尚未配置服务端 Key，请联系管理员；"
                "或到「设置 → AI 摘要」切换到自定义 AI 并填自己的 Key"
            )

    # ---- 额度检查 ----
    # state 后面还要用来判断「这次从哪一桶扣」，所以整体留着而不是只取 allowed
    state = await quota_state(user, db)
    if not state.allowed:
        if user.uses_custom_ai and not user.has_own_ai_key:
            raise AIKeyRequired(
                "你用的是自定义 AI 模式，但还没填 API Key。"
                "到「设置 → AI 摘要 → 自定义 AI」填写服务商 Key；"
                "想改用平台 AI（扣兑换次数）就在同一处切换模式。"
            )
        if state.daily_limit <= 0:
            # 平台模式、无免费额度也无兑换余额
            raise AIKeyRequired(
                "平台 AI 次数不够了：用兑换码兑换次数，"
                "或到「设置 → AI 摘要」切换到自定义 AI 并填自己的 Key。"
            )
        raise QuotaExceeded(
            f"今日额度已用完（{state.used_today}/{state.daily_limit}）"
        )

    # ---- 调用模型 ----
    try:
        client, provider = _resolve_client(user, settings, platform_clients)
    except LLMError as exc:
        logger.warning("构造客户端失败：%s", exc)
        return skip(str(exc))

    prompt = SUMMARY_PROMPT.format(
        title=post.title,
        site=site.name if site else "未知来源",
        content=content,
    )

    try:
        raw = await client.complete(
            prompt, system=SYSTEM_PROMPT, json_mode=True, max_tokens=600
        )
    except LLMError as exc:
        if exc.retryable:
            logger.warning("文章 %d 摘要失败（可重试）：%s", post.id, exc)
        elif not getattr(exc, "permanent", True):
            # Key 无效这类：现在不该重试，但换 Key 后能恢复。
            # 不能标记 summary_failed，否则批量生成永远跳过这篇。
            logger.warning("文章 %d 摘要失败（换 Key 后可恢复）：%s", post.id, exc)
        else:
            # 真正不可重试（如模型内容安全拦截）——再试多少次都一样。
            # 标记出来，以后批量生成直接跳过，不浪费时间和额度。
            logger.warning("文章 %d 摘要失败（不再重试）：%s", post.id, exc)
            post.summary_failed = True
            post.summary_error = str(exc)[:500]
        return skip(str(exc))

    summary, score, reason = parse_summary_response(raw)
    if not summary:
        return skip("模型返回内容无法解析为摘要，请重试")

    # ---- 落库 ----
    post.summary = summary
    post.ai_score = score
    post.ai_reason = reason
    post.ai_model = client.model
    post.summary_content_hash = chash
    from datetime import datetime

    post.summary_at = datetime.now()

    # ---- 扣额度 ----
    # 兑换余额是用户付过钱的东西，必须真的扣在这个字段上；
    # 免费额度和自带 Key 只记一笔日志，不动余额。
    from_credit = state.source == "credit"
    if from_credit:
        user.ai_summary_credits = max(0, (user.ai_summary_credits or 0) - 1)

    await _log_usage(
        db,
        user=user,
        post=post,
        provider=provider,
        model=client.model,
        from_user_key=state.source == "own_key",
        from_credit=from_credit,
    )

    return {"summary": summary, "score": score, "model": client.model}


async def _extract_content(post, site_url: str | None) -> str | None:
    """拿到文章正文。

    两条路：
    1. **feed 里存的全文**——抓文章时从 RSS 的 content:encoded 顺手存下的。
       对「文章页是 SPA 骨架页」的站点这是唯一可行的途径：
       那些站返回的 HTML 只有一两 KB，正文全靠 JS 渲染，静态抓取拿不到。
    2. **抓文章页再抽取**——常规站点走这条，正文更完整（含更新后的内容）。

    优先用 1：它是现成的，不用再发请求，速度快一个数量级。
    抽不出（feed 没带全文、或者内容不像正文）再退到 2。
    """
    # 第 1 条：feed 全文
    raw = getattr(post, "raw_content", None)
    if raw:
        text = extract_content(raw, post.link)
        if text and len(text) >= 120:
            return text

    # 第 2 条：抓文章页
    return await _fetch_and_extract(post.link, site_url)


async def _fetch_and_extract(link: str, site_url: str | None) -> str | None:
    """抓取文章页面并抽取正文。

    两条健壮性措施：
    1. 网络抖动（超时 / 连接重置）按 ``crawl_retries`` 指数退避重试——
       部分 CDN 会间歇性 10~20 秒无响应，单次请求会把文章永久判死。
    2. 抽不出正文且页面是 SPA 骨架时，追加 ``?__ssr=1`` 强制 SSR 再取一次。
       obaby@mars 这类 Nuxt 站点的文章页默认只返回 1.8KB 的
       ``<div id="app"></div>``，trafilatura 必然 discard；SSR 参数能拿到
       完整 HTML 正文。只对骨架页多发一次请求，不影响正常站点。
    """
    settings = get_settings()
    retries = max(1, getattr(settings, "crawl_retries", 3))
    try:
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=True,
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        ) as client:
            resp = await _get_with_retry(client, link, retries)
            if resp is None:
                logger.warning("抓取正文失败 %s：重试 %d 次仍无响应", link, retries)
                return None
            text = extract_content(resp.text, link)
            if text:
                return text
            if not is_spa_skeleton(resp.text):
                logger.info(
                    "正文抽取失败 %s（HTTP %d，HTML %d 字节，非 SPA 骨架）",
                    link, resp.status_code, len(resp.text),
                )
                return None

            ssr_url = with_ssr_query(link)
            logger.info("文章 %s 返回 SPA 骨架，尝试强制 SSR：%s", link, ssr_url)
            ssr_resp = await _get_with_retry(client, ssr_url, retries)
            if ssr_resp is None:
                logger.warning("SSR 正文抓取失败 %s：重试 %d 次仍无响应", ssr_url, retries)
                return None
            text = extract_content(ssr_resp.text, link)
            if text:
                logger.info("SSR 正文抽取成功 %s（%d 字）", link, len(text))
                return text
            logger.warning(
                "SSR 正文抽取仍失败 %s（HTTP %d，HTML %d 字节）",
                ssr_url, ssr_resp.status_code, len(ssr_resp.text),
            )
            return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("抓取正文失败 %s: %s", link, exc)
        return None


async def _get_with_retry(
    client: httpx.AsyncClient, url: str, retries: int
) -> httpx.Response | None:
    """带指数退避的 GET；4xx 不重试，网络异常与 5xx 重试。"""
    for attempt in range(retries):
        try:
            resp = await client.get(url)
            if resp.status_code < 500:
                return resp
            logger.debug(
                "抓取 %s 第 %d 次返回 HTTP %d", url, attempt + 1, resp.status_code
            )
        except httpx.HTTPError as exc:
            logger.debug("抓取 %s 第 %d 次失败: %s", url, attempt + 1, exc)
        if attempt < retries - 1:
            await asyncio.sleep(0.5 * (attempt + 1))
    return None


async def summarize_pending_for_user(
    user_id: int, limit: int = 20, post_ids: list[int] | None = None
) -> dict:
    """为某用户批量生成待处理文章的摘要。

    ``post_ids`` 非空时只处理用户勾选的这几篇（文章页手动批量）；
    为空时维持原来的行为——按时间倒序挑最一批待摘要文章。
    两条路共用后面的生成与计费逻辑，不让「手动」和「自动」实现漂移。

    过程中会把进度写进 Redis（summary_status），
    前端轮询这个状态就能看到「跑到第几篇、失败没、为什么失败」——
    后台任务的异常会被 except 吞掉，不主动记状态的话用户只能干等。
    """
    results = {"generated": 0, "skipped": 0, "quota_exceeded": False,
               "key_required": False, "error": None}

    await set_status(
        user_id,
        {"state": "running", "generated": 0, "skipped": 0,
         "total": len(post_ids) if post_ids else limit, "error": None},
    )

    async with session_scope() as db, as_tenant_async(user_id):
        user = await db.get(User, user_id)
        if user is None or not user.ai_enabled:
            await set_status(
                user_id,
                {"state": "failed", "generated": 0, "skipped": 0,
                 "total": 0, "error": "AI 摘要功能未启用"},
            )
            return results

        stmt = select(Post).where(Post.deleted_at.is_(None))
        if post_ids:
            # 手动勾选：只跑这几篇，顺序仍按文章时间走。
            # 已删除的会被租户过滤和这里一起挡掉。
            stmt = stmt.where(Post.id.in_(post_ids)).limit(len(post_ids))
        else:
            stmt = stmt.where(
                Post.summary.is_(None),
                Post.summary_edited.is_(False),
                # 永久失败的文章不再重试（模型内容安全拦截等），
                # 否则每轮批量生成都会重新选中它，白费额度
                Post.summary_failed.is_(False),
            ).limit(limit)
        posts = (
            await db.execute(stmt.order_by(desc_nulls_last(Post.created)))
        ).scalars().all()

        if not posts:
            await set_status(
                user_id,
                {"state": "done", "generated": 0, "skipped": 0,
                 "total": 0, "error": None},
            )
            return results

        for post in posts:
            try:
                result = await summarize_post(post, user, db)
                if result:
                    results["generated"] += 1
                else:
                    results["skipped"] += 1
            except QuotaExceeded as exc:
                logger.info("用户 %d 触发额度上限：%s", user_id, exc)
                results["quota_exceeded"] = True
                results["error"] = str(exc)
                break
            except AIKeyRequired as exc:
                # 用户没填自己的 Key，生成不了。
                # 不是错误，是配置缺失——记一笔就跳过，继续处理下一个用户。
                logger.info("用户 %d 未配置 API Key，跳过摘要", user_id)
                results["key_required"] = True
                results["error"] = str(exc)
                break
            except Exception as exc:  # noqa: BLE001
                # 单篇失败不该让整批中断，但要让用户看到发生了什么
                logger.exception("用户 %d 生成摘要时出错", user_id)
                results["error"] = f"{type(exc).__name__}: {exc}"
                break

            # 每篇都更新一次进度，用户轮询能看到在动
            await set_status(
                user_id,
                {"state": "running", "generated": results["generated"],
                 "skipped": results["skipped"], "total": len(posts),
                 "error": None},
            )

    # 收尾写终态
    if results["error"] and not results["key_required"]:
        state = "failed"
    else:
        state = "done"
    await set_status(
        user_id,
        {"state": state, "generated": results["generated"],
         "skipped": results["skipped"], "total": len(posts),
         "error": results["error"]},
    )

    return results


async def summarize_all_pending(limit_per_user: int = 10) -> dict:
    """定时任务：为所有用户生成待处理文章的摘要。"""
    from app.core.tenant import no_tenant_filter_async

    settings = get_settings()
    if not settings.ai_enabled:
        logger.info("AI 摘要功能未启用，跳过摘要任务")
        return {
            "users": 0,
            "generated": 0,
            "quota_exceeded_users": 0,
            "key_required_users": 0,
        }

    async with session_scope() as db, no_tenant_filter_async():
        # 手动模式的用户不能被定时任务扫到——否则「手动摘要」就是空话。
        users = (
            await db.execute(
                select(User.id).where(
                    User.is_active.is_(True),
                    User.summary_mode == SUMMARY_MODE_AUTO,
                )
            )
        ).scalars().all()

    total_generated = 0
    quota_hit = 0
    key_missing = 0

    for user_id in users:
        result = await summarize_pending_for_user(user_id, limit=limit_per_user)
        total_generated += result["generated"]
        if result["quota_exceeded"]:
            quota_hit += 1
        if result.get("key_required"):
            key_missing += 1

    logger.info(
        "摘要任务完成：%d 用户，生成 %d 篇，%d 用户触发额度上限，%d 用户未配置 Key",
        len(users), total_generated, quota_hit, key_missing,
    )
    return {
        "users": len(users),
        "generated": total_generated,
        "quota_exceeded_users": quota_hit,
        "key_required_users": key_missing,
    }


async def summarize_single(user_id: int, post_id: int) -> dict:
    """手动触发单篇摘要（后台的「生成摘要」按钮）。"""
    async with session_scope() as db, as_tenant_async(user_id):
        user = await db.get(User, user_id)
        post = await db.get(Post, post_id)
        if (
            user is None
            or post is None
            or getattr(post, "deleted_at", None) is not None
        ):
            raise ValueError("用户或文章不存在")

        reasons: list[str] = []
        result = await summarize_post(post, user, db, skip_reason=reasons)
        if result is None:
            return {
                "ok": False,
                "reason": reasons[0] if reasons else "无需生成（正文抽取失败或已存在）",
            }
        return {"ok": True, **result}