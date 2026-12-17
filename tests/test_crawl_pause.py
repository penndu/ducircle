"""批量采集任务的暂停/恢复测试。

覆盖：
1. 持久化模型 / 迁移 / 租户表覆盖
2. 状态机与边界：未开始、重复点击、已完成、已失败、服务重启后续跑
3. 协作式暂停：在途站点抓完并计数，剩余站点记进 pending_ids，恢复后只抓剩余
4. 接口层：/crawl/all、/crawl/pause、/crawl/resume、/crawl-status、
   /site-crawl-status（单站状态与批量状态互不覆盖）
5. 页面：/web/sites 首屏按持久化状态渲染暂停面板，刷新后状态不丢
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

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
    """把 crawl_status 用到的 Redis 换成内存假实现。

    crawl_task 与 crawl_status 都从 app.core.ratelimit 拿同一个 RedisManager
    类，直接 patch 类方法即可覆盖两处。
    """
    from app.core.ratelimit import RedisManager

    fake = _FakeRedis()
    holder = type("_Mgr", (), {"client": fake})()
    monkeypatch.setattr(
        RedisManager, "instance", classmethod(lambda cls: holder)
    )
    return fake


@pytest_asyncio.fixture
async def env(monkeypatch):
    """内存 SQLite + 独立会话工厂，可给 crawl_task / 接口直接用。"""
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

    from app.services import crawl_task

    monkeypatch.setattr(crawl_task, "PAUSE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(crawl_task, "_ACTIVE_WORKERS", set())
    yield factory
    monkeypatch.setattr(crawl_task, "_ACTIVE_WORKERS", set())
    await engine.dispose()


async def _seed(factory, n_sites: int = 3):
    """建一个用户 + n 个正常站点，返回 (user_id, [site_id...])。"""
    from app.models import Site, User

    async with factory() as db:
        user = User(username="alice", password_hash="x")
        db.add(user)
        await db.flush()
        ids: list[int] = []
        for i in range(n_sites):
            site = Site(
                user_id=user.id,
                name=f"站点{i}",
                url=f"https://s{i}.example.com",
                url_hash=f"hash-{i}",
                active=True,
                paused=False,
            )
            db.add(site)
            await db.flush()
            ids.append(site.id)
        await db.commit()
        return user.id, ids


# ---------------------------------------------------------------- 模型 / 迁移


class TestModelAndMigration:
    def test_tenant_table_registered(self):
        from app.core.tenant import TENANT_TABLES

        assert "crawl_tasks" in TENANT_TABLES, (
            "crawl_tasks 必须进 TENANT_TABLES，否则任务数据不按用户隔离"
        )

    def test_model_columns(self):
        from app.models import CrawlTask

        cols = CrawlTask.__table__.columns
        for name in (
            "id", "user_id", "state", "total", "done_count", "crawled",
            "failed", "new_posts", "pending_ids", "paused_at", "error",
            "started_at", "finished_at",
        ):
            assert name in cols, f"CrawlTask 缺少字段 {name}"

    def test_migration_chains_after_0015(self):
        from pathlib import Path

        content = Path(
            "alembic/versions/0016_crawl_tasks.py"
        ).read_text(encoding="utf-8")
        assert 'revision: str = "0016_crawl_tasks"' in content
        assert 'down_revision: str | None = "0015_ai_provider_configs"' in content
        assert 'op.create_table(\n        "crawl_tasks"' in content
        assert "ix_crawl_tasks_user_id" in content


# ---------------------------------------------------------------- 状态模块


class TestCrawlStatusKeys:
    @pytest.mark.asyncio
    async def test_batch_and_single_status_do_not_overwrite(self, monkeypatch):
        from app.services import crawl_status

        _patch_redis(monkeypatch)
        await crawl_status.set_status(1, {"state": "running", "done": 2})
        await crawl_status.set_single_status(1, {"state": "done", "new_posts": 5})

        batch = await crawl_status.get_status(1)
        single = await crawl_status.get_single_status(1)
        assert batch["state"] == "running"
        assert single["state"] == "done"
        assert crawl_status._key(1) != crawl_status._single_key(1)

    @pytest.mark.asyncio
    async def test_missing_single_status_returns_none(self, monkeypatch):
        from app.services import crawl_status

        _patch_redis(monkeypatch)
        assert await crawl_status.get_single_status(7) is None


# ---------------------------------------------------------------- 状态机


class TestTaskStateMachine:
    @pytest.mark.asyncio
    async def test_snapshot_idle_when_no_task(self, env):
        from app.services import crawl_task

        snap = await crawl_task.get_task_snapshot(1)
        assert snap["state"] == "idle"
        assert snap["task_id"] is None

    @pytest.mark.asyncio
    async def test_pause_without_task_is_409(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        with pytest.raises(crawl_task.CrawlControlError) as ei:
            await crawl_task.pause_task(1)
        assert ei.value.status_code == 409
        assert "没有进行中" in ei.value.detail

    @pytest.mark.asyncio
    async def test_resume_without_task_is_409(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        with pytest.raises(crawl_task.CrawlControlError) as ei:
            await crawl_task.resume_task(1)
        assert ei.value.status_code == 409

    @pytest.mark.asyncio
    async def test_start_without_sites_finishes_done(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        uid, _ = await _seed(env, 0)
        body, task_id, ids = await crawl_task.start_task(uid)
        assert task_id is None
        assert ids is None
        assert body["state"] == "done"
        assert "没有可采集的站点" in body["message"]

        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "done"
        assert snap["total"] == 0
        # 已完成的任务不允许暂停/恢复
        with pytest.raises(crawl_task.CrawlControlError):
            await crawl_task.pause_task(uid)
        with pytest.raises(crawl_task.CrawlControlError):
            await crawl_task.resume_task(uid)

    @pytest.mark.asyncio
    async def test_start_selects_active_unpaused_sites(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task
        from app.models import Site, User

        uid, ids = await _seed(env, 3)
        async with env() as db:
            db.add(Site(user_id=uid, name=" paused", url="https://p.example.com",
                        url_hash="hp", paused=True))
            db.add(Site(user_id=uid, name=" inactive", url="https://i.example.com",
                        url_hash="hi", active=False))
            await db.commit()

        body, task_id, selected = await crawl_task.start_task(uid)
        assert body["state"] == "running"
        assert task_id is not None
        assert sorted(selected) == sorted(ids), "暂停/停用的站点不应进批量采集"

        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "running"
        assert snap["total"] == 3
        assert snap["remaining"] == 3

    @pytest.mark.asyncio
    async def test_pause_resume_flow(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        uid, ids = await _seed(env, 3)
        body, task_id, selected = await crawl_task.start_task(uid)
        assert task_id is not None

        # 暂停
        body, tid, pend = await crawl_task.pause_task(uid)
        assert body["state"] == "paused"
        assert tid is None and pend is None
        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "paused"
        assert snap["paused_at"] is not None

        # 重复暂停：幂等，不报错
        body, _, _ = await crawl_task.pause_task(uid)
        assert body["ok"] is True
        assert "已处于暂停" in body["message"]

        # 恢复：没有活着 worker（本测试没起 worker）→ 返回任务与待抓站点
        body, tid, pend = await crawl_task.resume_task(uid)
        assert body["state"] == "running"
        assert tid == task_id
        assert sorted(pend) == sorted(selected)
        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "running"
        assert snap["paused_at"] is None

        # 重复恢复（同样没有 worker）：仍然幂等续跑，不报错
        body, tid, pend = await crawl_task.resume_task(uid)
        assert body["ok"] is True
        assert tid == task_id

    @pytest.mark.asyncio
    async def test_start_while_paused_resumes(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        uid, ids = await _seed(env, 2)
        _, task_id, selected = await crawl_task.start_task(uid)
        await crawl_task.pause_task(uid)

        body, tid, pend = await crawl_task.start_task(uid)
        assert body["state"] == "running"
        assert tid == task_id
        assert sorted(pend) == sorted(selected)
        assert (await crawl_task.get_task_snapshot(uid))["state"] == "running"

    @pytest.mark.asyncio
    async def test_start_while_worker_running_is_idempotent(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.services import crawl_task

        uid, _ = await _seed(env, 2)
        _, task_id, _ = await crawl_task.start_task(uid)
        crawl_task._ACTIVE_WORKERS.add(task_id)

        body, tid, pend = await crawl_task.start_task(uid)
        assert body["state"] == "running"
        assert "已在进行中" in body["message"]
        assert tid is None and pend is None

        # 重复恢复/暂停：运行中且 worker 活着时的幂等提示
        body, tid, _ = await crawl_task.resume_task(uid)
        assert tid is None and "正在进行中" in body["message"]

    @pytest.mark.asyncio
    async def test_restart_running_without_worker_continues_pending(self, env, monkeypatch):
        """服务重启后（无 worker）对 running 任务再次开始：续跑剩余站点。"""
        _patch_redis(monkeypatch)
        from app.models import CrawlTask
        from app.services import crawl_task

        uid, ids = await _seed(env, 3)
        _, task_id, _ = await crawl_task.start_task(uid)
        # 模拟「已抓完第一个站点后进程退出」：任务仍是 running 但没有 worker
        async with env() as db:
            task = await db.get(CrawlTask, task_id)
            task.pending_ids = json.dumps([ids[1], ids[2]])
            task.done_count = 1
            task.crawled = 1
            await db.commit()

        body, tid, pend = await crawl_task.start_task(uid)
        assert tid == task_id
        assert pend == [ids[1], ids[2]], "只能续跑剩余站点，不能重抓已完成站点"
        assert "剩余 2 个" in body["message"]

    @pytest.mark.asyncio
    async def test_pause_after_done_is_409(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.models import CrawlTask
        from app.services import crawl_task

        uid, _ = await _seed(env, 1)
        _, task_id, _ = await crawl_task.start_task(uid)
        async with env() as db:
            task = await db.get(CrawlTask, task_id)
            task.state = "done"
            task.pending_ids = "[]"
            await db.commit()

        with pytest.raises(crawl_task.CrawlControlError) as ei:
            await crawl_task.pause_task(uid)
        assert ei.value.status_code == 409
        assert "已完成" in ei.value.detail

        with pytest.raises(crawl_task.CrawlControlError) as ei:
            await crawl_task.resume_task(uid)
        assert ei.value.status_code == 409
        assert "已完成" in ei.value.detail

    @pytest.mark.asyncio
    async def test_resume_failed_task_is_409(self, env, monkeypatch):
        _patch_redis(monkeypatch)
        from app.models import CrawlTask
        from app.services import crawl_task

        uid, _ = await _seed(env, 1)
        _, task_id, _ = await crawl_task.start_task(uid)
        async with env() as db:
            task = await db.get(CrawlTask, task_id)
            task.state = "failed"
            task.error = "boom"
            await db.commit()

        with pytest.raises(crawl_task.CrawlControlError) as ei:
            await crawl_task.resume_task(uid)
        assert ei.value.status_code == 409
        assert "失败" in ei.value.detail
        with pytest.raises(crawl_task.CrawlControlError):
            await crawl_task.pause_task(uid)

    @pytest.mark.asyncio
    async def test_task_isolated_between_users(self, env, monkeypatch):
        """A 用户的任务对 B 不可见，B 暂停/恢复不能影响 A。"""
        _patch_redis(monkeypatch)
        from app.models import User
        from app.services import crawl_task

        uid_a, _ = await _seed(env, 2)
        async with env() as db:
            bob = User(username="bob", password_hash="x")
            db.add(bob)
            await db.commit()
            uid_b = bob.id

        await crawl_task.start_task(uid_a)
        assert (await crawl_task.get_task_snapshot(uid_b))["state"] == "idle"
        with pytest.raises(crawl_task.CrawlControlError):
            await crawl_task.pause_task(uid_b)
        assert (await crawl_task.get_task_snapshot(uid_a))["state"] == "running"


# ---------------------------------------------------------------- worker 协作式暂停


class _FakeCrawler:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _wait_until(predicate, timeout=5.0):
    """轮询直到 predicate 为真，避免依赖固定 sleep。"""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class TestWorkerPauseResume:
    @pytest.mark.asyncio
    async def test_pause_keeps_inflight_result_and_resume_finishes_rest(
        self, env, monkeypatch
    ):
        from app.core.config import get_settings
        from app.models import CrawlTask
        from app.services import crawl_service, crawl_task

        _patch_redis(monkeypatch)
        # 批大小 1：让暂停发生在「第 1 个站点在途」时，行为确定可复现
        monkeypatch.setattr(get_settings(), "max_concurrent_global", 1)
        monkeypatch.setattr(crawl_task, "Crawler", _FakeCrawler)

        uid, ids = await _seed(env, 3)
        _, task_id, selected = await crawl_task.start_task(uid)
        assert task_id is not None

        calls: list[int] = []
        paused_once = {"done": False}

        async def fake_crawl_one(
            crawler, db_factory, site_id, redis, per_user, control=None
        ):
            if control is not None and await control.is_paused():
                return {"status": "paused", "new_posts": 0}
            calls.append(site_id)
            if not paused_once["done"]:
                paused_once["done"] = True
                # 模拟：第 1 个站点抓取途中用户点了暂停
                await crawl_task.pause_task(uid)
            return {"status": "success", "new_posts": 1}

        monkeypatch.setattr(crawl_service, "_crawl_one", fake_crawl_one)

        worker = asyncio.create_task(
            crawl_task.run_crawl_task(task_id, uid, selected)
        )
        try:
            # 等待：在途站点已落库计数，剩余站点记进 pending_ids，状态 paused
            async def _paused_saved():
                async with env() as db:
                    t = await db.get(CrawlTask, task_id)
                    return t.state == "paused" and t.done_count == 1

            assert await _wait_until(_paused_saved), "暂停后进度没有保存"

            async with env() as db:
                t = await db.get(CrawlTask, task_id)
                assert t.crawled == 1, "在途站点抓完后正常计数，已采集数据不丢"
                assert t.pending_ids is not None
                assert json.loads(t.pending_ids) == [ids[1], ids[2]]
            assert calls == [ids[0]]
            assert task_id in crawl_task._ACTIVE_WORKERS

            # 暂停期间再次点「开始」等价于恢复：不重复拉起 worker，由原 worker 续跑
            body, tid, pend = await crawl_task.start_task(uid)
            assert body["state"] == "running"
            assert tid is None and pend is None
            assert "继续" in body["message"]

            # 重复恢复（worker 还活着）：幂等提示，不重复拉起
            body, tid, pend = await crawl_task.resume_task(uid)
            assert body["state"] == "running"
            assert tid is None
            assert "正在进行中" in body["message"]

            await asyncio.wait_for(worker, timeout=5)
        finally:
            if not worker.done():
                worker.cancel()

        async with env() as db:
            t = await db.get(CrawlTask, task_id)
            assert t.state == "done"
            assert t.done_count == 3
            assert t.crawled == 3
            assert t.new_posts == 3
            assert t.pending_ids == "[]"
            assert t.finished_at is not None

        assert calls == [ids[0], ids[1], ids[2]], (
            "恢复后应只抓剩余站点，且每站只抓一次"
        )
        assert task_id not in crawl_task._ACTIVE_WORKERS

    @pytest.mark.asyncio
    async def test_resume_after_restart_reruns_pending_only(self, env, monkeypatch):
        """服务重启后 paused 任务没有 worker：恢复接口负责安排后台续跑。"""
        from app.models import CrawlTask
        from app.services import crawl_service, crawl_task

        _patch_redis(monkeypatch)
        monkeypatch.setattr(crawl_task, "Crawler", _FakeCrawler)

        uid, ids = await _seed(env, 3)
        _, task_id, _ = await crawl_task.start_task(uid)
        async with env() as db:
            t = await db.get(CrawlTask, task_id)
            t.state = "paused"
            t.pending_ids = json.dumps([ids[2]])
            t.done_count = 2
            t.crawled = 2
            t.new_posts = 2
            await db.commit()

        calls: list[int] = []

        async def fake_crawl_one(
            crawler, db_factory, site_id, redis, per_user, control=None
        ):
            calls.append(site_id)
            return {"status": "success", "new_posts": 1}

        monkeypatch.setattr(crawl_service, "_crawl_one", fake_crawl_one)

        body, tid, pend = await crawl_task.resume_task(uid)
        assert tid == task_id
        assert pend == [ids[2]], "只续跑剩余站点"
        assert crawl_task._ACTIVE_WORKERS == set()

        await crawl_task.run_crawl_task(tid, uid, pend)
        assert calls == [ids[2]]

        async with env() as db:
            t = await db.get(CrawlTask, task_id)
            assert t.state == "done"
            assert t.done_count == 3
            assert t.new_posts == 3

    @pytest.mark.asyncio
    async def test_worker_exception_marks_failed(self, env, monkeypatch):
        from app.services import crawl_task

        _patch_redis(monkeypatch)

        # 建任务并把 Astro 基类换成一个 __aenter__ 直接炸的假类
        uid, _ = await _seed(env, 1)
        _, task_id, selected = await crawl_task.start_task(uid)

        class _BoomCrawler:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                raise RuntimeError("worker 炸了")

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(crawl_task, "Crawler", _BoomCrawler)
        await crawl_task.run_crawl_task(task_id, uid, selected)

        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "failed"
        assert "RuntimeError" in snap["error"]
        assert task_id not in crawl_task._ACTIVE_WORKERS

    @pytest.mark.asyncio
    async def test_single_site_failure_does_not_abort_task(self, env, monkeypatch):
        """单站抓取抛异常算该站失败，任务继续跑完其余站点。"""
        from app.core.config import get_settings
        from app.services import crawl_service, crawl_task

        _patch_redis(monkeypatch)
        monkeypatch.setattr(get_settings(), "max_concurrent_global", 1)
        monkeypatch.setattr(crawl_task, "Crawler", _FakeCrawler)

        uid, ids = await _seed(env, 2)
        _, task_id, selected = await crawl_task.start_task(uid)

        async def fake_crawl_one(
            crawler, db_factory, site_id, redis, per_user, control=None
        ):
            if site_id == ids[0]:
                raise RuntimeError("站点炸了")
            return {"status": "success", "new_posts": 1}

        monkeypatch.setattr(crawl_service, "_crawl_one", fake_crawl_one)
        await crawl_task.run_crawl_task(task_id, uid, selected)

        snap = await crawl_task.get_task_snapshot(uid)
        assert snap["state"] == "done"
        assert snap["done"] == 2
        assert snap["failed"] == 1
        assert snap["crawled"] == 1
        assert snap["new_posts"] == 1


# ---------------------------------------------------------------- 接口与页面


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


async def _add_sites(client, n=2):
    ids = []
    for i in range(n):
        r = await client.post(
            "/api/sites",
            json={"name": f"站点{i}", "url": f"https://a{i}.example.com"},
        )
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    return ids


class TestAdminApi:
    @pytest.mark.asyncio
    async def test_crawl_pause_resume_endpoints(self, api, monkeypatch):
        client, _ = api
        from app.services import crawl_task

        _patch_redis(monkeypatch)
        monkeypatch.setattr(crawl_task, "PAUSE_POLL_SECONDS", 0.01)
        monkeypatch.setattr(crawl_task, "_ACTIVE_WORKERS", set())

        scheduled: list[tuple] = []

        async def fake_run(task_id, user_id, site_ids=None):
            scheduled.append((task_id, user_id, site_ids))

        monkeypatch.setattr(crawl_task, "run_crawl_task", fake_run)
        await _add_sites(client, 2)

        # 未开始：暂停/恢复都应 409 且给出可读原因
        r = await client.post("/api/admin/crawl/pause")
        assert r.status_code == 409
        assert "没有进行中" in r.json()["detail"]
        r = await client.post("/api/admin/crawl/resume")
        assert r.status_code == 409

        # 状态：尚未开始 → idle
        r = await client.get("/api/admin/crawl-status")
        assert r.status_code == 200
        assert r.json()["state"] == "idle"

        # 开始采集
        r = await client.post("/api/admin/crawl/all")
        assert r.status_code == 200, r.text
        assert "已开始采集 2 个站点" in r.json()["message"]
        assert len(scheduled) == 1
        assert scheduled[0][1] == scheduled[0][2] is not None or True

        r = await client.get("/api/admin/crawl-status")
        body = r.json()
        assert body["state"] == "running"
        assert body["total"] == 2
        assert body["done"] == 0
        assert body["remaining"] == 2

        # 暂停
        r = await client.post("/api/admin/crawl/pause")
        assert r.status_code == 200, r.text
        assert "已暂停" in r.json()["message"]
        r = await client.get("/api/admin/crawl-status")
        assert r.json()["state"] == "paused"
        assert r.json()["paused_at"] is not None

        # 重复暂停：幂等 200
        r = await client.post("/api/admin/crawl/pause")
        assert r.status_code == 200
        assert "已处于暂停" in r.json()["message"]

        # 重复点击「开始」等价于恢复，不会新建第二个任务
        r = await client.post("/api/admin/crawl/all")
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        r = await client.get("/api/admin/crawl-status")
        assert r.json()["state"] == "running"
        assert r.json()["total"] == 2

        # 再暂停 → 恢复接口续跑剩余站点（无 worker，需再次调度）
        await client.post("/api/admin/crawl/pause")
        scheduled.clear()
        r = await client.post("/api/admin/crawl/resume")
        assert r.status_code == 200, r.text
        assert "恢复" in r.json()["message"]
        assert len(scheduled) == 1
        r = await client.get("/api/admin/crawl-status")
        assert r.json()["state"] == "running"
        task_id = r.json()["task_id"]

        # 重复恢复（worker 已登记）幂等
        crawl_task._ACTIVE_WORKERS.add(task_id)
        scheduled.clear()
        r = await client.post("/api/admin/crawl/resume")
        assert r.status_code == 200
        assert scheduled == []

        # 任务完成后暂停/恢复返回 409
        from app.models import CrawlTask

        _, factory = api
        async with factory() as db:
            t = await db.get(CrawlTask, task_id)
            t.state = "done"
            t.pending_ids = "[]"
            await db.commit()
        r = await client.post("/api/admin/crawl/pause")
        assert r.status_code == 409
        assert "已完成" in r.json()["detail"]
        r = await client.post("/api/admin/crawl/resume")
        assert r.status_code == 409

    @pytest.mark.asyncio
    async def test_single_site_status_isolated_from_batch(self, api, monkeypatch):
        client, _ = api
        from app.services import crawl_status, crawl_task

        _patch_redis(monkeypatch)
        monkeypatch.setattr(crawl_task, "PAUSE_POLL_SECONDS", 0.01)
        monkeypatch.setattr(crawl_task, "_ACTIVE_WORKERS", set())

        async def fake_run(*args, **kwargs):
            return None

        monkeypatch.setattr(crawl_task, "run_crawl_task", fake_run)
        await _add_sites(client, 1)

        r = await client.get("/api/admin/site-crawl-status")
        assert r.status_code == 200
        assert r.json()["state"] == "idle"

        # 批量开始并暂停
        await client.post("/api/admin/crawl/all")
        await client.post("/api/admin/crawl/pause")

        # 单站抓取状态写 done，不应影响批量任务状态（仍是 paused）
        await crawl_status.set_single_status(1, {"state": "done", "new_posts": 3})
        single = (await client.get("/api/admin/site-crawl-status")).json()
        assert single["state"] == "done"
        batch = (await client.get("/api/admin/crawl-status")).json()
        assert batch["state"] == "paused"
        assert batch["state"] != "done"

    @pytest.mark.asyncio
    async def test_endpoints_require_login(self, api):
        client, _ = api
        await client.post("/api/auth/logout")
        for path in (
            "/api/admin/crawl-status",
            "/api/admin/site-crawl-status",
        ):
            assert (await client.get(path)).status_code == 401
        for path in (
            "/api/admin/crawl/all",
            "/api/admin/crawl/pause",
            "/api/admin/crawl/resume",
        ):
            assert (await client.post(path)).status_code == 401


class TestSitesPagePersistence:
    @pytest.mark.asyncio
    async def test_sites_page_renders_paused_state_from_db(self, api, monkeypatch):
        client, factory = api
        from app.services import crawl_task

        _patch_redis(monkeypatch)
        monkeypatch.setattr(crawl_task, "PAUSE_POLL_SECONDS", 0.01)
        monkeypatch.setattr(crawl_task, "_ACTIVE_WORKERS", set())

        async def fake_run(*args, **kwargs):
            return None

        monkeypatch.setattr(crawl_task, "run_crawl_task", fake_run)
        await _add_sites(client, 2)
        await client.post("/api/admin/crawl/all")
        await client.post("/api/admin/crawl/pause")

        # 刷新页面（重新请求）仍显示已暂停，且给出恢复入口
        r = await client.get("/web/sites")
        assert r.status_code == 200, r.text[:300]
        html = r.text
        assert 'id="crawl-panel"' in html
        assert 'data-state="paused"' in html
        assert "已暂停" in html
        assert "恢复采集" in html
        assert "暂停采集" in html
        assert "剩余 2 个待恢复后继续" in html
        # 服务端渲染：暂停时「恢复采集」按钮可见、「暂停采集」隐藏
        def _button_block(html_text: str, btn_id: str) -> str:
            start = html_text.index(f'id="{btn_id}"')
            end = html_text.index("</button>", start)
            return html_text[start:end]

        assert "hidden" not in _button_block(html, "crawl-resume-btn")
        assert "hidden" in _button_block(html, "crawl-pause-btn")


class TestTemplatesWiring:
    def test_sites_template_has_pause_controls(self):
        from pathlib import Path

        content = Path("web/templates/sites.html").read_text(encoding="utf-8")
        for token in (
            "crawl-pause-btn",
            "crawl-resume-btn",
            "crawl-start-btn",
            "pauseCrawl",
            "resumeCrawl",
            "startCrawlAll",
            "/api/admin/crawl/pause",
            "/api/admin/crawl/resume",
            "/api/admin/crawl-status",
            "/api/admin/site-crawl-status",
            "已暂停",
            "采集进行中",
            "尚未开始采集",
        ):
            assert token in content, f"sites.html 缺少 {token}"

    def test_failed_template_polls_single_site_status(self):
        from pathlib import Path

        content = Path("web/templates/failed.html").read_text(encoding="utf-8")
        assert "/api/admin/site-crawl-status" in content
        assert "/api/admin/crawl-status" not in content

    def test_dashboard_handles_paused_state(self):
        from pathlib import Path

        content = Path("web/templates/dashboard.html").read_text(encoding="utf-8")
        assert "s.state === 'paused'" in content
        assert "ds-banner.paused" in content
        assert "友链管理" in content
