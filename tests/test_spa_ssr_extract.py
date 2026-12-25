"""SPA 骨架页强制 SSR 回退（obaby@mars / zhongxiaojie.com 实测）。

站点改版为 Nuxt 后：
- 普通文章页只返回 1.8KB 的 <div id="app"></div> 骨架，trafilatura 直接 discard；
- RSS feed 不再带 content:encoded 全文（只剩 65 字摘要）；
- 站点 robots.txt 明确列出 Disallow: /*__ssr=，说明 ?__ssr=1 可强制服务端渲染。

修复后正文抽取应对 SPA 骨架自动追加 ?__ssr=1 再抓一次，
且对正常页面不多发请求、对 4xx 不重试。
"""

from __future__ import annotations

import httpx
import pytest

from app.services import ai_summary
from app.services.extractor import is_spa_skeleton, with_ssr_query

SPA_HTML = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<title>obaby 𝐢‍𝐧⃝ void</title><script src="/assets/index.js"></script>'
    '</head><body><div id="app"></div></body></html>'
)

ARTICLE_HTML = (
    "<html><head><title>测试文章</title></head><body><article>"
    + "<p>这是一段足够长的正文内容，用来模拟SSR之后拿到的完整文章内容，"
    + "包含具体的技术细节和实际操作步骤，确保抽取器能识别为文章正文。</p>" * 4
    + "</article></body></html>"
)


def test_is_spa_skeleton():
    assert is_spa_skeleton(SPA_HTML) is True
    assert is_spa_skeleton(ARTICLE_HTML) is False
    assert is_spa_skeleton("") is False
    assert is_spa_skeleton("<html><div id='app'></div>" + "x" * 20000) is False
    # 带内联脚本的小文章不应被误判成骨架
    assert is_spa_skeleton(
        "<html><script>console.log(1)</script><body><p>"
        + "这是一段正常的短文章正文内容，长度超过四十个字符以免被当成骨架页。" * 2
        + "</p></body></html>"
    ) is False


def test_with_ssr_query_preserves_existing_query():
    assert with_ssr_query("https://zhongxiaojie.com/post/2695/") == (
        "https://zhongxiaojie.com/post/2695/?__ssr=1"
    )
    assert with_ssr_query("https://zhongxiaojie.com/post/2695/?a=1") == (
        "https://zhongxiaojie.com/post/2695/?a=1&__ssr=1"
    )


@pytest.mark.asyncio
async def test_fetch_and_extract_spa_falls_back_to_ssr(monkeypatch):
    calls = []

    async def fake_get(self, url, **kwargs):
        calls.append(url)
        if "__ssr=1" in url:
            return httpx.Response(200, text=ARTICLE_HTML, request=httpx.Request("GET", url))
        return httpx.Response(200, text=SPA_HTML, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    text = await ai_summary._fetch_and_extract("https://zhongxiaojie.com/post/2695/", None)
    assert text and "具体的技术细节" in text
    assert calls == [
        "https://zhongxiaojie.com/post/2695/",
        "https://zhongxiaojie.com/post/2695/?__ssr=1",
    ]


@pytest.mark.asyncio
async def test_fetch_and_extract_normal_page_no_ssr_request(monkeypatch):
    calls = []

    async def fake_get(self, url, **kwargs):
        calls.append(url)
        return httpx.Response(200, text=ARTICLE_HTML, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    text = await ai_summary._fetch_and_extract("https://example.com/post/1/", None)
    assert text and "具体的技术细节" in text
    assert calls == ["https://example.com/post/1/"]


@pytest.mark.asyncio
async def test_fetch_and_extract_retries_transient_timeout(monkeypatch):
    calls = []

    async def fake_get(self, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ReadTimeout("upstream timeout")
        return httpx.Response(200, text=ARTICLE_HTML, request=httpx.Request("GET", url))

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(ai_summary.asyncio, "sleep", fake_sleep)
    text = await ai_summary._fetch_and_extract("https://example.com/post/1/", None)
    assert text and "具体的技术细节" in text
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_fetch_and_extract_does_not_retry_4xx(monkeypatch):
    calls = []

    async def fake_get(self, url, **kwargs):
        calls.append(url)
        return httpx.Response(404, text="not found", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    assert await ai_summary._fetch_and_extract("https://example.com/post/404/", None) is None
    assert len(calls) == 1
