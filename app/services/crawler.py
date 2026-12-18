"""抓取编排。

四层策略的调度者：
    第 0 层  用户自定义规则   —— 配了就完全信任，不做静默降级
    第 1 层  RSS / Atom 自动发现
    第 2 层  框架指纹识别
    第 3 层  通用结构推断
    失败     标记失败，写 crawl_logs，等后台人工介入

每层的结果与命中策略都记入日志，这是持续优化规则覆盖的唯一依据——
上线后可以据此统计各层实际贡献率，知道该继续加框架规则还是加通用规则。
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.ratelimit import Semaphore
from app.core.security import normalize_url, request_url, site_hash
from app.models import CrawlLog, Post, Site, SiteRule
from app.parser.base import CrawlResult, ParsedSite
from app.parser.custom import CustomRuleSet, parse_with_custom
from app.parser.feed import (
    COMMON_FEED_PATHS,
    discover_feed_url,
    parse_feed,
)
from app.parser.fingerprint import detect_framework, parse_with_framework
from app.parser.heuristic import parse_with_heuristic, looks_like_article

logger = logging.getLogger("ducircle.crawl")

# 连续失败达到该次数后停止高频重试
FAILURE_THRESHOLD = 5

# 连续失败达到该次数后彻底暂停采集，等用户手动恢复。
#
# 和 FAILURE_THRESHOLD 的区别：
# - FAILURE_THRESHOLD（5 次）→ 降频，最少 7 天抓一次，仍会继续试
# - PAUSE_AFTER_FAILURES（10 次）→ 暂停，完全不再自动抓
#
# 为什么要有后者：有些站点是彻底挂了（域名过期、服务器下线），
# 降频后还是每 7 天骚扰一次，永远失败还污染失败列表。
# 暂停后需要用户确认「这站还能用」或「填好 RSS 地址了」才恢复。
PAUSE_AFTER_FAILURES = 10


# 遇到明确拒绝时的降级 UA。
#
# 为什么要降级：有些站点会按 User-Agent 拦截「不像浏览器」的请求。
# 默认用自研 bot UA 是对站主的尊重（可识别、可联系），
# 但被明确拒绝（403/406/429）时，说明这个站不接受访问方式，
# 换浏览器 UA 重试一次是合理的。
#
# 边界：
# - 只在明确拒绝时降级，不对所有请求都伪装
# - 每个请求最多降级一次，不轮换 UA（那等于 UA 攻击）
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 拒绝类状态码。这些码明确表示「不接受这个请求」，而不是「没找到」。
BLOCKED_STATUS = (403, 406, 429)


def _browser_headers(referer: str | None = None) -> dict[str, str]:
    """一套完整的浏览器请求头。

    有些站点的反爬不只看 UA——Accept、Sec-Fetch-* 这些头缺了也会被拦。
    """
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Sec-Ch-Ua": '"Chromium";v="120", "Not?A_Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"macOS"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _explain_http_status(status: int, url: str) -> str:
    """给 HTTP 错误码一个能指导下一步的说法。

    403/406/429 表示「拒绝了访问方式」，和 404「没这个页面」完全不同——
    前者要换个访问方式或换 IP，后者只能放弃。
    """
    if status in (403, 406):
        return (
            f"HTTP {status}：站点拒绝了本服务的访问（{url}）。"
            "已尝试更换 User-Agent 仍被拒，多半是按来源 IP 拦截，"
            "本机浏览器能正常打开。"
        )
    if status == 429:
        return (
            f"HTTP 429：站点限流了（{url}）。"
            "降低采集频率即可，稍后会自动重试。"
        )
    if status == 404:
        return f"HTTP 404：页面不存在（{url}）"
    return f"HTTP {status}: {url}"


def _origin_of(url: str) -> str | None:
    """取 URL 的 origin（协议 + 域名），用作 Referer。

    有些站点会校验 Referer 是同源的，跨源或缺失都会被拦。
    """
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _explain_connect_error(error_name: str, url: str) -> str:
    """给连接类错误一个能指明方向的说法。

    「RemoteProtocolError: https://x.com」对用户毫无意义——
    到底是自己网络的问题，还是对方不让我们访问？
    这两种情况的应对完全不同，提示必须区分开。
    """
    if error_name in ("RemoteProtocolError", "ConnectError"):
        return (
            f"{error_name}：目标站点拒绝了本服务器的访问（{url}）。"
            "该站可能屏蔽了云服务器机房 IP 或存在 HTTP/2 配置问题，"
            "本机浏览器访问正常、服务端抓不到。"
        )
    if error_name in ("ConnectTimeout", "ReadTimeout", "TimeoutException"):
        return (
            f"{error_name}：连接 {url} 超时，站点无响应或网络不通。"
        )
    return f"{error_name}: {url}"


def _with_www(url: str) -> str | None:
    """给裸域地址加上 www. 前缀。

    只处理 http/https 的根域名，不动子域名（blog.x.com 加 www 没意义）。
    已经带 www 的返回 None（没有别的可试）。
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    netloc = parts.netloc
    if netloc.startswith("www.") or "." not in netloc:
        return None
    # 带端口的先摘出来
    port = ""
    if ":" in netloc:
        host, port_text = netloc.rsplit(":", 1)
        if port_text.isdigit():
            netloc = host
            port = f":{port_text}"
    if netloc.count(".") != 1:
        # blog.x.com 这种子域名，不加 www
        return None
    return urlunsplit(
        (parts.scheme, f"www.{netloc}{port}", parts.path, parts.query, "")
    )


def _explain_failure(html: str) -> str:
    """给「解析不出内容」一个能指导下一步的说明。

    光说「四层策略都没解析出内容」用户完全不知道该怎么办。
    最常见的原因是这是个纯前端 SPA——HTML 里没有正文，
    文章要靠 JS 渲染或调私有 API 才能拿到。
    """
    # SPA 的典型特征：页面里有空的挂载点，脚本才是内容的来源
    if re.search(
        r'<div[^>]+id=["\'](app|root|__nuxt|__next)["\'][^>]*>\s*</div>',
        html,
        re.I,
    ):
        return (
            "页面内容由 JavaScript 渲染，静态抓取拿不到文章；"
            "该站需要自己提供 RSS 地址才能收录"
        )
    if "<script" in html and len(html) < 8000:
        return (
            "页面内容疑似由 JavaScript 渲染（响应体很小），"
            "该站需要自己提供 RSS 地址才能收录"
        )
    return "四层策略均未解析出内容（可尝试为该站配置自定义规则）"


class Crawler:
    def __init__(self, settings: Settings | None = None, redis=None) -> None:
        self.settings = settings or get_settings()
        self._client: httpx.AsyncClient | None = None
        self._redis = redis
        self._global_sem = Semaphore(
            "crawl", self.settings.max_concurrent_global
        )

    async def __aenter__(self) -> "Crawler":
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.crawl_timeout),
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("Crawler 必须用 async with 打开")
        return self._client

    async def _fetch(
        self, url: str, *, stream: bool = False
    ) -> tuple[int, str | bytes]:
        """带重试的请求。指数退避 + 抖动，避免多个任务同时重试撞在一起。"""
        last_error: str = "unknown"
        for attempt in range(self.settings.crawl_retries):
            try:
                if stream:
                    resp = await self.client.get(url)
                    return resp.status_code, resp.text
                resp = await self.client.get(url)
                # 被明确拒绝时换浏览器 UA 重试一次（见 _fetch_final_url 的说明）
                if resp.status_code in BLOCKED_STATUS:
                    retry = await self.client.get(
                        url, headers=_browser_headers(referer=_origin_of(url))
                    )
                    if retry.status_code not in BLOCKED_STATUS:
                        return retry.status_code, retry.text
                return resp.status_code, resp.text
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = type(exc).__name__
                if attempt < self.settings.crawl_retries - 1:
                    backoff = (2**attempt) + random.uniform(0, 1)
                    await asyncio.sleep(backoff)
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                break
        raise CrawlError(f"{last_error}: {url}")

    async def _fetch_final_url(self, url: str) -> tuple[int, str, str]:
        """请求并返回 (状态码, 正文, 重定向后的最终 URL)。

        有些站点会把域名整个换掉（vjo.cc → liuz.cn）。
        后续拼相对路径时必须用最终地址，否则 /feed 会拼到旧域名上，
        被重定向回首页——表现为「feed 找到了但 0 篇文章」。
        """
        resp = await self.client.get(url)

        # 被明确拒绝时，换浏览器 UA 再试一次。
        # 有些站点按 UA 拦截非浏览器请求，换个 UA 就能进。
        if resp.status_code in BLOCKED_STATUS:
            retry = await self.client.get(
                url, headers=_browser_headers(referer=_origin_of(url))
            )
            if retry.status_code not in BLOCKED_STATUS:
                return retry.status_code, retry.text, str(retry.url)

        return resp.status_code, resp.text, str(resp.url)

    async def crawl_site(self, url: str, feed_url: str | None = None) -> CrawlResult:
        """抓取一个站点首页/文章列表页。不涉及数据库，可独立测试。

        feed_url 是用户手动指定的 RSS 地址。填了就只用它，
        不再自动发现——用户既然明确指定了，自动猜出来的结果
        反而可能不是他想要的。
        """
        started = time.monotonic()
        # 发请求用 request_url（保留 www.），不能用 normalize_url——
        # 后者会剥掉 www.，很多站点裸域没有 DNS，抓取直接 ConnectError。
        url = request_url(url)

        if not await self._respect_robots(url):
            return CrawlResult(
                url=url,
                status="skipped",
                error="robots.txt 禁止抓取",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        try:
            status, html, final_url = await self._fetch_final_url(url)
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPError) as exc:
            # 裸域连不上就试 www.。
            # 很多国内博客只在 www 上配了 DNS——存量数据里存的就是裸域，
            # 不做这个回退就永远连不上。
            fallback = _with_www(url)
            if fallback and fallback != url:
                try:
                    status, html, final_url = await self._fetch_final_url(fallback)
                    url = fallback
                except Exception:  # noqa: BLE001
                    return CrawlResult(
                        url=url,
                        status="failed",
                        error=_explain_connect_error(type(exc).__name__, url),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
            else:
                return CrawlResult(
                    url=url,
                    status="failed",
                    error=_explain_connect_error(type(exc).__name__, url),
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
        except Exception as exc:  # noqa: BLE001
            return CrawlResult(
                url=url,
                status="failed",
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        if status >= 400:
            return CrawlResult(
                url=url,
                status="failed",
                http_status=status,
                error=_explain_http_status(status, url),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # 后续拼相对路径用重定向后的最终地址。
        # 有些站点整个换域名（vjo.cc → liuz.cn），
        # 用原地址拼出来的 /feed 会被重定向回首页，表现为「0 篇文章」。
        base_url = request_url(final_url)

        site = await self._apply_strategies(base_url, html, feed_url=feed_url)

        if site is None:
            return CrawlResult(
                url=url,
                status="failed",
                http_status=status,
                error=_explain_failure(html),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # 只保留站内文章
        site.posts = [p for p in site.posts if looks_like_article(p.link)][
            : self.settings.max_posts_per_site
        ]

        return CrawlResult(
            url=url,
            status="success",
            strategy=site.strategy,
            http_status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
            post_count=len(site.posts),
            site=site,
        )

    async def _apply_strategies(
        self,
        url: str,
        html: str,
        rules: CustomRuleSet | None = None,
        feed_url: str | None = None,
    ) -> ParsedSite | None:
        """按优先级依次尝试各层策略。"""
        # 第 1 层：RSS 自动发现。
        # 注意只调一次——之前写成 `if await self._try_feed(...) is not None:
        # return await self._try_feed(...)`，等于把整个探测流程跑两遍，
        # 每个候选路径都发两次请求。
        feed = await self._try_feed(url, html, feed_url=feed_url)
        if feed is not None:
            return feed

        # 第 2 层：框架指纹
        framework = detect_framework(html)
        if framework:
            parsed = parse_with_framework(html, url, framework)
            if parsed:
                return parsed

        # 第 3 层：通用结构推断
        return parse_with_heuristic(html, url)

    async def _try_feed(
        self, url: str, html: str, feed_url: str | None = None
    ) -> ParsedSite | None:
        """尝试 RSS/Atom。

        候选来源有三个：
        1. 用户手动填的 feed_url——填了就只用它，不再猜
        2. 页面里声明的 <link rel="alternate">（最准）
        3. 一组常见路径（兜底）

        三者都保留 www. 前缀。
        """
        candidates: list[str] = []

        if feed_url:
            # 用户指定的地址优先，且**只用**它。
            # 试不通就明确报错，而不是悄悄换成别的源——
            # 静默降级会让用户以为自己的配置生效了。
            candidates.append(request_url(feed_url))
        else:
            declared = discover_feed_url(html, url)
            if declared:
                # 声明的地址最可信，优先试
                candidates.append(request_url(declared))
            for path in COMMON_FEED_PATHS:
                candidates.append(request_url(urljoin(url, path)))

        # 每个候选再补一个「带末尾斜杠」的变体，且**带斜杠的排前面**。
        # 很多站点的 /feed 会 301 跳到 /feed/，而 /feed/ 是权威地址；
        # 也有站点只认带斜杠的那个。先试带斜杠的，少一跳重定向。
        # 只对「目录型」路径补（/feed、/rss 这类），
        # 文件型路径（/rss.xml、/atom.xml）补斜杠没意义还多一次请求。
        expanded: list[str] = []
        for candidate in candidates:
            path = urlsplit(candidate).path
            is_file = "." in path.rsplit("/", 1)[-1]
            if is_file or candidate.endswith("/"):
                expanded.append(candidate)
                continue
            expanded.append(candidate + "/")
            expanded.append(candidate)
        candidates = expanded

        seen: set[str] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            try:
                status, content = await self._fetch(candidate)
                if status >= 400:
                    continue
                parsed = parse_feed(
                    content.encode("utf-8") if isinstance(content, str) else content,
                    candidate,
                    url,
                )
                if parsed:
                    parsed.name = parsed.name or url
                    parsed.feed_url = candidate
                    return parsed
            except CrawlError:
                continue
        return None

    async def load_rules(self, session, site: Site) -> CustomRuleSet | None:
        """加载站点的自定义规则。需要数据库会话。"""
        if not self.settings.enable_custom_rules:
            return None
        stmt = (
            select(SiteRule)
            .where(SiteRule.site_id == site.id, SiteRule.enabled.is_(True))
        )
        rules = (await session.execute(stmt)).scalars().all()
        return CustomRuleSet(rules) if rules else None

    async def crawl_site_with_rules(
        self, session, site: Site
    ) -> CrawlResult:
        """针对数据库中的站点执行抓取，含自定义规则优先与结果落库。"""
        rules = await self.load_rules(session, site)
        return await self.crawl_site_with_loaded_rules(site, rules)

    async def crawl_site_with_loaded_rules(
        self, site: Site, rules: CustomRuleSet | None
    ) -> CrawlResult:
        """用**已加载好**的规则抓取站点。

        与 crawl_site_with_rules 的区别是不需要数据库会话——
        这样抓取（网络 IO，可能几十秒）期间不会占着数据库连接。
        批量抓取几十个站点时，这是连接池不被撑爆的关键。
        """
        started = time.monotonic()

        if not await self._acquire():
            return CrawlResult(
                url=site.url, status="skipped", error="超出全局并发上限"
            )

        try:
            # 第 0 层：用户规则优先。配了就完全信任，失败也不静默降级——
            # 明确记日志，让用户看到自己的规则哪里不对。
            if rules is not None and rules.has_rules():
                return await self._crawl_with_custom(site, rules, started)

            return await self.crawl_site(
                site.url, feed_url=getattr(site, "feed_url", None)
            )
        finally:
            await self._release()

    async def _crawl_with_custom(
        self, site: Site, rules: CustomRuleSet, started: float
    ) -> CrawlResult:
        try:
            status, html = await self._fetch(site.url)
        except CrawlError as exc:
            return CrawlResult(
                url=site.url,
                status="failed",
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        if status >= 400:
            return CrawlResult(
                url=site.url,
                status="failed",
                http_status=status,
                error=f"HTTP {status}",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        parsed = parse_with_custom(html, site.url, rules)
        if parsed is None:
            return CrawlResult(
                url=site.url,
                status="failed",
                http_status=status,
                error="自定义规则未命中任何内容（规则已配，不会自动降级）",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        return CrawlResult(
            url=site.url,
            status="success",
            strategy="custom",
            http_status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
            post_count=len(parsed.posts),
            site=parsed,
        )

    async def _load_rules(self, session, site: Site) -> CustomRuleSet | None:
        """兼容旧调用点。"""
        return await self.load_rules(session, site)

    async def _acquire(self) -> bool:
        if self._redis is None:
            return True
        return await self._global_sem.acquire(self._redis)

    async def _release(self) -> None:
        if self._redis is not None:
            await self._global_sem.release(self._redis)

    async def _respect_robots(self, url: str) -> bool:
        if not self.settings.respect_robots:
            return True
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            from urllib.robotparser import RobotFileParser

            status, text = await self._fetch(robots_url)
            if status >= 400:
                return True  # 没有 robots.txt 即视为允许
            parser = RobotFileParser()
            parser.parse(text.splitlines())
            return parser.can_fetch(self.settings.user_agent, url)
        except Exception:  # noqa: BLE001
            # robots.txt 拉取失败时不阻塞主流程
            return True


class CrawlError(Exception):
    pass


async def save_crawl_result(session, site: Site, result: CrawlResult) -> int:
    """把抓取结果落库，返回新增文章数。"""
    now = datetime.now()
    new_posts = 0

    if result.status == "success" and result.site is not None:
        for parsed in result.site.posts:
            link = parsed.link
            if not link:
                continue

            from app.core.security import content_hash, guid_hash

            gh = guid_hash(link)
            site_id = await _resolve_site_id(session, parsed.link, site)
            if site_id is None:
                continue

            # content_hash 基于 RSS guid（WordPress 是文章 ID），
            # 不随永久链接结构或域名变化——同一篇文章换个链接形态也能认出来。
            #
            # ⚠️ 必须在确定 site_id 之后才算：指纹里带 site_id，
            # 而文章最终归属哪个站点由 _resolve_site_id 决定（按 host 匹配）。
            # 先算就会用错站点的 id，指纹对不上，去重等于没做。
            ch = content_hash(parsed.guid, site_id=site_id)

            # 用 scalars().all() 而不是 scalar_one_or_none()——
            # 历史数据里可能存在重复的 guid_hash（唯一约束是后补的），
            # scalar_one_or_none() 遇到多行会直接抛 MultipleResultsFound，
            # 整个站点的抓取结果全丢。
            #
            # 注意查询**不能**过滤 deleted_at：软删除的文章行必须能被找到，
            # 否则这里会当成「新文章」重新插入，删掉的文章又回来了。
            # 找到后优先复用未删除的行；只有软删除行时直接跳过，
            # 不刷新、不复活、不重复采集。
            existing = None
            soft_deleted_hit = False
            for candidate_stmt in (
                (
                    select(Post)
                    .where(Post.user_id == site.user_id, Post.content_hash == ch)
                    .order_by(Post.deleted_at.is_not(None), Post.id)
                    if ch is not None
                    else None
                ),
                select(Post)
                .where(Post.user_id == site.user_id, Post.guid_hash == gh)
                .order_by(Post.deleted_at.is_not(None), Post.id),
            ):
                if candidate_stmt is None:
                    continue
                # 每条索引最多取两条就够：一条未删除优先，否则看是否软删。
                # 用 first() 而不是 all()：多行历史数据不会抛异常，
                # 也避免把整批重复行读进内存。
                candidates = (
                    (await session.execute(candidate_stmt.limit(2)))
                    .scalars()
                    .all()
                )
                active = next(
                    (p for p in candidates if p.deleted_at is None), None
                )
                if active is not None:
                    existing = active
                    break
                if candidates:
                    soft_deleted_hit = True

            if existing is None and soft_deleted_hit:
                # 用户已在后台删除过这篇文章：跳过，保持删除状态与原始数据。
                continue

            if existing is not None:
                # 已存在：只刷新可能变化的字段
                if parsed.title and existing.title != parsed.title:
                    existing.title = parsed.title
                existing.strategy = parsed.strategy or existing.strategy
                # 老数据可能还没回填 content_hash，顺手补上
                if ch is not None and not existing.content_hash:
                    existing.content_hash = ch
                # feed 里的全文可能是后补的（站点改了 feed 设置）
                if parsed.content and not existing.raw_content:
                    existing.raw_content = parsed.content
                continue

            session.add(
                Post(
                    user_id=site.user_id,
                    site_id=site_id,
                    title=parsed.title,
                    link=link,
                    guid_hash=gh,
                    content_hash=ch,
                    raw_content=parsed.content,
                    created=parsed.created,
                    updated=parsed.updated,
                    crawled_at=now,
                    strategy=parsed.strategy,
                )
            )
            new_posts += 1

        site.strategy = result.strategy
        site.framework = result.site.framework
        site.error = False
        site.error_message = None
        site.consecutive_failures = 0
        site.last_crawled_at = now
        site.last_success_at = now
        site.crawl_interval_hours = 12
        # 抓取成功了就不再暂停——用户可能已经手动修好了 RSS 地址。
        # 但只自动解除「失败自动暂停」：用户手动暂停的站点，即使在途的
        # 这次抓取成功落库，也必须保持暂停，等用户显式恢复。
        if site.paused and site.pause_source != "manual":
            site.paused = False
            site.paused_at = None
            site.paused_reason = None
            site.pause_source = None
    else:
        site.error = result.status == "failed"
        site.error_message = result.error
        site.consecutive_failures += 1
        site.last_crawled_at = now
        # 连续失败则逐步降频，最多每 7 天一次，避免反复骚扰已下线站点
        if site.consecutive_failures >= FAILURE_THRESHOLD:
            site.crawl_interval_hours = min(24 * 7, 12 * site.consecutive_failures)
        # 失败够多次就彻底停下，等用户手动处理。
        # 降频只是「少来几次」，站点照样会被反复骚扰；
        # 暂停才是真正的「别再试了，等我修好再说」。
        if (
            site.consecutive_failures >= PAUSE_AFTER_FAILURES
            and not site.paused
        ):
            site.paused = True
            site.paused_at = now
            site.pause_source = "auto"
            site.paused_reason = (
                f"连续失败 {site.consecutive_failures} 次，已暂停采集。"
                f"最后一次错误：{result.error or '未知'}"
            )
            logger.info(
                "站点 %d（%s）连续失败 %d 次，暂停采集",
                site.id, site.name, site.consecutive_failures,
            )

    session.add(
        CrawlLog(
            user_id=site.user_id,
            site_id=site.id,
            site_url=site.url,
            status=result.status,
            strategy=result.strategy,
            error=result.error,
            duration_ms=result.duration_ms,
            post_count=new_posts,
            http_status=result.http_status,
        )
    )
    return new_posts


async def _resolve_site_id(session, article_url: str, current_site: Site) -> int | None:
    """文章可能属于另一个友链站点。按 host 匹配，找不到就归到当前站点。"""
    from urllib.parse import urlsplit

    from app.models import Site as SiteModel

    host = urlsplit(article_url).netloc
    if not host:
        return None

    target_hash = site_hash(article_url)
    stmt = (
        select(SiteModel)
        .where(
            SiteModel.user_id == current_site.user_id,
            SiteModel.url_hash == target_hash,
        )
        .order_by(SiteModel.id)
    )
    # 同样用 first() 而非 scalar_one_or_none()：同一 host 可能有多条历史记录
    matched = (await session.execute(stmt)).scalars().first()
    if matched is not None:
        return matched.id
    return current_site.id


def should_crawl(site: Site, now: datetime | None = None) -> bool:
    """按上次抓取时间与失败次数判断是否该抓这个站点。"""
    now = now or datetime.now()
    # 注意用 `is False` 而非 `not` —— SQLAlchemy 的 Python 侧默认值只在
    # INSERT 时生效，构造出的对象属性可能是 None。用 `not` 判断会把
    # 「没设过 active」误判成「已停用」，导致站点永远不被抓取。
    if site.active is False:
        return False
    # 站点级暂停（手动或连续失败自动）：不再发起新的采集
    if site.paused:
        return False
    if site.last_crawled_at is None:
        return True
    interval = timedelta(hours=site.crawl_interval_hours or 12)
    return now - site.last_crawled_at >= interval