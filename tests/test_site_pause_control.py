"""站点级（单条友链）手动暂停 / 恢复测试。

覆盖：
1. 字段与迁移：pause_source（manual/auto）、resume_mode（continue/restart）
2. 接口：POST /api/sites/{id}/pause|resume 幂等、404、恢复策略、租户与站点隔离
3. 触发拦截：暂停期间 POST /api/admin/sites/{id}/crawl 返回 409；
   crawl_single_site 抛 SitePausedError；_run_crawl 写 paused 状态不算失败
4. 调度兼容：should_crawl 对 paused 返回 False；_crawl_one 跳过暂停站点；
   批量选择已过滤 paused（既有用例 + 新增站点隔离）
5. 在途处理：抓取成功后不解除手动暂停（自动暂停仍会解除）；
   在途失败不覆盖手动暂停来源
6. 恢复策略：continue 保留失败计数/错误/间隔；restart 清零并恢复 12h
7. 页面：sites.html 有手动暂停按钮与恢复方式展示
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PASSWORD = "password123"


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def get(self, key):
        return self.store.get(key)


def _patch_redis(monkeypatch) -> _FakeRedis:
    from app.core.ratelimit import RedisManager

    fake = _FakeRedis()
    holder = type("_Mgr", (), {"client": fake})()
    monkeypatch.setattr(
        RedisManager, "instance", classmethod(lambda cls: holder)
    )
    return fake


@pytest_asyncio.fixture
async def env(monkeypatch):
    """内存 SQLite + 独立会话工厂，返回 (factory, user_id, [site_id...])。"""
    import app.db as db_module
    from app.models import Base, Site, User

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "get_session_factory", lambda: factory)

    async with factory() as db:
        user = User(username="owner", password_hash="x")
        db.add(user)
        await db.flush()
        ids = []
        for i in range(3):
            s = Site(
                user_id=user.id,
                name=f"站点{i}",
                url=f"https://s{i}.example.com",
                url_hash=f"hash-{i}",
                active=True,
                paused=False,
            )
            db.add(s)
            await db.flush()
            ids.append(s.id)
        await db.commit()
        uid = user.id

    yield factory, uid, ids
    await engine.dispose()


@pytest_asyncio.fixture
async def api(monkeypatch):
    import app.db as db_module
    from app.models import Base

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "get_session_factory", lambda: factory)

    async def _check_db():
        return True

    monkeypatch.setattr(db_module, "check_db", _check_db)

    from app.core.ratelimit import RateLimiter

    async def _allow(self, user_id, cost=1.0, rate=None, burst=None):
        return True

    monkeypatch.setattr(RateLimiter, "allow", _allow)

    from app.main import app as fastapi_app

    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/auth/register",
            json={"username": "alice", "password": PASSWORD},
        )
        assert r.status_code == 201, r.text
        r = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": PASSWORD},
        )
        assert r.status_code == 200, r.text
        yield client, factory
    await engine.dispose()


async def _add_site(client, i: int = 0) -> int:
    r = await client.post(
        "/api/sites",
        json={"name": f"站点{i}", "url": f"https://a{i}.example.com"},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ---------------------------------------------------------------- 模型 / 迁移


class TestModelAndMigration:
    def test_site_has_pause_source_and_resume_mode(self):
        from app.models.site import Site

        cols = Site.__table__.columns
        assert "pause_source" in cols
        assert "resume_mode" in cols
        assert cols["resume_mode"].nullable is False
        assert cols["resume_mode"].default.arg == "restart"

    def test_migration_chains_after_0016(self):
        from pathlib import Path

        content = Path(
            "alembic/versions/0017_site_pause_control.py"
        ).read_text(encoding="utf-8")
        assert 'revision: str = "0017_site_pause_control"' in content
        assert 'down_revision: str | None = "0016_crawl_tasks"' in content
        assert '"pause_source"' in content
        assert '"resume_mode"' in content


# ---------------------------------------------------------------- 暂停 / 恢复接口


class TestPauseResumeApi:
    @pytest.mark.asyncio
    async def test_pause_sets_manual_source(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)

        r = await client.post(f"/api/sites/{sid}/pause")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["paused"] is True
        assert data["pause_source"] == "manual"
        assert data["paused_at"] is not None

    @pytest.mark.asyncio
    async def test_pause_is_idempotent(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)

        first = (await client.post(f"/api/sites/{sid}/pause")).json()
        second = (await client.post(f"/api/sites/{sid}/pause")).json()
        assert second["paused"] is True
        assert second["paused_at"] == first["paused_at"], "重复暂停不应刷新暂停时间"
        assert second["paused_reason"] == first["paused_reason"]

    @pytest.mark.asyncio
    async def test_pause_upgrades_auto_to_manual(self, api, monkeypatch):
        """自动暂停的站点上用户主动暂停：升级为 manual，防止成功抓取自动解除。"""
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        from app.models import Site

        _, factory = api
        async with factory() as db:
            site = await db.get(Site, sid)
            site.paused = True
            site.pause_source = "auto"
            site.paused_at = site.paused_at or None
            site.paused_reason = "连续失败 10 次"
            await db.commit()

        r = await client.post(f"/api/sites/{sid}/pause")
        assert r.status_code == 200
        data = r.json()
        assert data["paused"] is True
        assert data["pause_source"] == "manual"
        assert data["paused_reason"] == "用户手动暂停采集"

    @pytest.mark.asyncio
    async def test_pause_unknown_site_404(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        assert (await client.post("/api/sites/999999/pause")).status_code == 404

    @pytest.mark.asyncio
    async def test_pause_isolated_to_target_site(self, api, monkeypatch):
        """暂停 A 站点不影响同用户的其他站点。"""
        client, _ = api
        _patch_redis(monkeypatch)
        a = await _add_site(client, 0)
        b = await _add_site(client, 1)

        await client.post(f"/api/sites/{a}/pause")
        assert (await client.get(f"/api/sites/{a}")).json()["paused"] is True
        rb = (await client.get(f"/api/sites/{b}")).json()
        assert rb["paused"] is False
        assert rb["pause_source"] is None
        # 未暂停的 B 仍可手动触发
        r = await client.post(f"/api/admin/sites/{b}/crawl")
        assert r.status_code == 200, r.text

    @pytest.mark.asyncio
    async def test_paused_site_trigger_rejected_409(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)

        await client.post(f"/api/sites/{sid}/pause")
        r = await client.post(f"/api/admin/sites/{sid}/crawl")
        assert r.status_code == 409, r.text
        assert "已暂停采集" in r.json()["detail"]
        assert "恢复" in r.json()["detail"]

    @pytest.mark.asyncio
    async def test_resume_restart_clears_failure_state(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        from app.models import Site

        _, factory = api
        async with factory() as db:
            site = await db.get(Site, sid)
            site.paused = True
            site.pause_source = "manual"
            site.paused_reason = "用户手动暂停采集"
            site.consecutive_failures = 7
            site.error = True
            site.error_message = "boom"
            site.crawl_interval_hours = 84
            await db.commit()

        r = await client.post(f"/api/sites/{sid}/resume", json={"mode": "restart"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["paused"] is False
        assert data["pause_source"] is None
        assert data["consecutive_failures"] == 0
        assert data["error"] is False
        assert data["error_message"] is None
        assert data["crawl_interval_hours"] == 12
        assert data["resume_mode"] == "restart"

    @pytest.mark.asyncio
    async def test_resume_continue_keeps_failure_state(self, api, monkeypatch):
        """continue：只解除暂停，失败计数/错误/抓取间隔原样保留。"""
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        from app.models import Site

        _, factory = api
        async with factory() as db:
            site = await db.get(Site, sid)
            site.paused = True
            site.pause_source = "manual"
            site.paused_reason = "用户手动暂停采集"
            site.consecutive_failures = 3
            site.error = True
            site.error_message = "boom"
            site.crawl_interval_hours = 36
            await db.commit()

        r = await client.post(f"/api/sites/{sid}/resume", json={"mode": "continue"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["paused"] is False
        assert data["pause_source"] is None
        assert data["consecutive_failures"] == 3, "continue 不应清零失败计数"
        assert data["error"] is True
        assert data["error_message"] == "boom"
        assert data["crawl_interval_hours"] == 36
        assert data["resume_mode"] == "continue", "本次选择应记为站点默认策略"

    @pytest.mark.asyncio
    async def test_resume_without_body_uses_site_resume_mode(self, api, monkeypatch):
        """不传 mode 时按站点配置的 resume_mode 执行。"""
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        from app.models import Site

        await client.patch(f"/api/sites/{sid}", json={"resume_mode": "continue"})
        _, factory = api
        async with factory() as db:
            site = await db.get(Site, sid)
            site.paused = True
            site.pause_source = "manual"
            site.consecutive_failures = 4
            await db.commit()

        r = await client.post(f"/api/sites/{sid}/resume")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["paused"] is False
        assert data["consecutive_failures"] == 4, "continue 默认策略保留失败计数"

    @pytest.mark.asyncio
    async def test_resume_unpaused_is_idempotent(self, api, monkeypatch):
        """未暂停时重复恢复不改写失败计数。"""
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        from app.models import Site

        _, factory = api
        async with factory() as db:
            site = await db.get(Site, sid)
            site.consecutive_failures = 2
            site.crawl_interval_hours = 24
            await db.commit()

        r = await client.post(f"/api/sites/{sid}/resume")
        assert r.status_code == 200
        data = r.json()
        assert data["paused"] is False
        assert data["consecutive_failures"] == 2
        assert data["crawl_interval_hours"] == 24

    @pytest.mark.asyncio
    async def test_patch_resume_mode_validates(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        r = await client.patch(f"/api/sites/{sid}", json={"resume_mode": "continue"})
        assert r.status_code == 200
        assert r.json()["resume_mode"] == "continue"
        r = await client.patch(f"/api/sites/{sid}", json={"resume_mode": "bogus"})
        assert r.status_code == 422


# ---------------------------------------------------------------- 暂停来源与在途处理


def _ok_result(url: str):
    from app.parser.base import CrawlResult, ParsedPost, ParsedSite

    return CrawlResult(
        url=url,
        status="success",
        strategy="feed",
        site=ParsedSite(
            url=url,
            name="s",
            strategy="feed",
            posts=[ParsedPost(title="一", link=f"{url}/p/1/")],
        ),
    )


class TestPauseSourceAndInflight:
    @pytest.mark.asyncio
    async def test_manual_pause_survives_successful_inflight(self, env):
        """在途的单站抓取成功后正常落库，但手动暂停不被成功结果解除。"""
        from app.models import Site
        from app.services.crawler import save_crawl_result

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            site.paused = True
            site.pause_source = "manual"
            site.paused_at = None
            site.paused_reason = "用户手动暂停采集"
            await db.commit()

            added = await save_crawl_result(
                db, site, _ok_result("https://s0.example.com")
            )
            await db.commit()
            assert added == 1, "在途结果应正常落库，不能因暂停丢数据"
            refreshed = await db.get(Site, ids[0])
            assert refreshed.paused is True, "手动暂停不能被成功结果自动解除"
            assert refreshed.pause_source == "manual"
            assert refreshed.paused_reason == "用户手动暂停采集"
            assert refreshed.last_success_at is not None

    @pytest.mark.asyncio
    async def test_auto_pause_cleared_by_success(self, env):
        """连续失败触发的自动暂停，成功后可自动解除（保持原有行为）。"""
        from app.models import Site
        from app.services.crawler import save_crawl_result

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            site.paused = True
            site.pause_source = "auto"
            site.paused_reason = "连续失败 10 次"
            await db.commit()

            await save_crawl_result(db, site, _ok_result("https://s0.example.com"))
            await db.commit()
            refreshed = await db.get(Site, ids[0])
            assert refreshed.paused is False
            assert refreshed.pause_source is None
            assert refreshed.paused_at is None

    @pytest.mark.asyncio
    async def test_failure_does_not_overwrite_manual_pause(self, env):
        """在途失败不会把手动暂停改写成自动暂停。"""
        from app.parser.base import CrawlResult
        from app.models import Site
        from app.services.crawler import save_crawl_result

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            site.paused = True
            site.pause_source = "manual"
            site.paused_reason = "用户手动暂停采集"
            site.consecutive_failures = 9
            await db.commit()

            failed = CrawlResult(
                url="https://s0.example.com", status="failed", error="timeout"
            )
            await save_crawl_result(db, site, failed)
            await db.commit()
            refreshed = await db.get(Site, ids[0])
            assert refreshed.paused is True
            assert refreshed.pause_source == "manual"
            assert refreshed.paused_reason == "用户手动暂停采集"

    @pytest.mark.asyncio
    async def test_auto_pause_sets_source(self, env):
        from app.parser.base import CrawlResult
        from app.models import Site
        from app.services.crawler import save_crawl_result

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            failed = CrawlResult(
                url="https://s0.example.com", status="failed", error="boom"
            )
            for _ in range(10):
                await save_crawl_result(db, site, failed)
                await db.commit()
            refreshed = await db.get(Site, ids[0])
            assert refreshed.paused is True
            assert refreshed.pause_source == "auto"


# ---------------------------------------------------------------- 调度 / 手动触发兼容


class TestCrawlCompatibility:
    @pytest.mark.asyncio
    async def test_should_crawl_skips_paused(self, env):
        from datetime import datetime, timedelta

        from app.models import Site
        from app.services.crawler import should_crawl

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            # 从未抓过：正常该抓，暂停后不该抓
            assert should_crawl(site) is True
            site.paused = True
            assert should_crawl(site) is False

            # 即使已到期（超过间隔），暂停站点也不抓
            site.last_crawled_at = datetime.now() - timedelta(days=5)
            assert should_crawl(site) is False

            # 恢复后重新按间隔判断
            site.paused = False
            assert should_crawl(site) is True

    @pytest.mark.asyncio
    async def test_crawl_single_site_raises_when_paused(self, env, monkeypatch):
        from app.models import Site
        from app.services import crawl_service
        from app.services.crawl_service import SitePausedError, crawl_single_site

        _patch_redis(monkeypatch)
        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            site.paused = True
            site.pause_source = "manual"
            site.paused_reason = "用户手动暂停采集"
            await db.commit()

        class _BoomCrawler:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                raise AssertionError("暂停站点不应进入抓取阶段")

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(crawl_service, "Crawler", _BoomCrawler)
        with pytest.raises(SitePausedError) as ei:
            await crawl_single_site(uid, ids[0])
        assert "手动暂停" in str(ei.value)

    @pytest.mark.asyncio
    async def test_crawl_single_site_other_site_unaffected(self, env, monkeypatch):
        """暂停 A 站点时，B 站点仍能走完单站抓取的读站点阶段。"""
        from app.models import Site
        from app.services import crawl_service
        from app.services.crawl_service import SitePausedError, crawl_single_site

        _patch_redis(monkeypatch)
        factory, uid, ids = env
        async with factory() as db:
            a = await db.get(Site, ids[0])
            a.paused = True
            a.pause_source = "manual"
            await db.commit()

        class _FakeCrawler:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def load_rules(self, db, site):
                return None

            async def crawl_site_with_loaded_rules(self, site, rules):
                from app.parser.base import CrawlResult

                return CrawlResult(
                    url=site.url, status="skipped", error="测试占位"
                )

        monkeypatch.setattr(crawl_service, "Crawler", _FakeCrawler)
        with pytest.raises(SitePausedError):
            await crawl_single_site(uid, ids[0])
        result = await crawl_single_site(uid, ids[1])
        assert result.status == "skipped"

    @pytest.mark.asyncio
    async def test_crawl_one_skips_paused_without_network(self, env):
        """批量执行 _crawl_one 时，读取站点后发现暂停立即返回 skipped。"""
        from app.models import Site
        from app.services import crawl_service

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[0])
            site.paused = True
            site.pause_source = "manual"
            await db.commit()

        class _Crawler:
            async def load_rules(self, db, site):
                raise AssertionError("暂停站点不该加载规则/发起抓取")

        class _Sem:
            async def acquire(self, redis):
                return True

            async def release(self, redis):
                return None

        res = await crawl_service._crawl_one(
            _Crawler(), factory, ids[0], None, _Sem()
        )
        assert res == {"status": "skipped", "new_posts": 0}

    @pytest.mark.asyncio
    async def test_batch_selection_skips_paused_isolated(self, env, monkeypatch):
        """批量选站只跳过被暂停的那个，其余站点照常选中。"""
        _patch_redis(monkeypatch)
        from app.models import Site
        from app.services import crawl_task

        factory, uid, ids = env
        async with factory() as db:
            site = await db.get(Site, ids[1])
            site.paused = True
            site.pause_source = "manual"
            await db.commit()

        selected = await crawl_task._select_site_ids(uid)
        assert ids[1] not in selected
        assert ids[0] in selected and ids[2] in selected

    @pytest.mark.asyncio
    async def test_run_crawl_paused_state_not_failure(self, monkeypatch):
        """触发后站点被暂停：_run_crawl 写 paused 状态，不记为 failed。"""
        from app.api import admin
        from app.services import crawl_service, crawl_status

        _patch_redis(monkeypatch)

        async def fake_crawl_single_site(user_id, site_id):
            raise crawl_service.SitePausedError("用户手动暂停采集")

        monkeypatch.setattr(
            crawl_service, "crawl_single_site", fake_crawl_single_site
        )
        await admin._run_crawl(1, 42)
        status = await crawl_status.get_single_status(1)
        assert status is not None
        assert status["state"] == "paused"
        assert status["failed"] == 0
        assert "暂停" in status["error"]


# ---------------------------------------------------------------- 页面


class TestPauseUiManual:
    def test_sites_page_has_manual_pause_button(self):
        from pathlib import Path

        content = Path("web/templates/sites.html").read_text(encoding="utf-8")
        assert "pauseSite" in content
        assert "/api/sites/${id}/pause" in content
        assert "manual" in content
        assert "resume_mode" in content
        assert "从暂停位置继续" in content
        assert "按配置重新开始" in content

    @pytest.mark.asyncio
    async def test_sites_page_renders_manual_paused_site(self, api, monkeypatch):
        client, _ = api
        _patch_redis(monkeypatch)
        sid = await _add_site(client)
        await client.post(f"/api/sites/{sid}/pause")

        r = await client.get("/web/sites")
        assert r.status_code == 200
        html = r.text
        assert "已暂停采集" in html
        assert "手动暂停" in html
        assert "用户手动暂停采集" in html
        assert "恢复方式" in html
        assert "暂停" in html
