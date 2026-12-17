"""批量采集任务模型：持久化的任务状态与暂停/恢复进度。

为什么把状态落数据库而不是只放 Redis：
- 「页面刷新后状态保持一致」——Redis 里的 crawl:status 带 TTL 且易失，
  数据库里的任务记录才是刷新/重启后仍能对上的真源。
- 暂停后要记住「哪些站点还没抓」，恢复时从上次中断处继续。
  剩余站点 id 列表存进 pending_ids（JSON 文本），不用额外关联表。

状态机::

    running ──用户暂停──▶ paused ──用户恢复──▶ running ──全部抓完──▶ done
    running ──未预期异常──────────────────────────────────────────▶ failed

暂停是协作式的：暂停后不再发起新的站点抓取，在途的让它们抓完落库，
剩余站点记进 pending_ids；恢复后只抓剩余站点，已完成的不会重抓。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class CrawlTask(Base, TimestampMixin):
    """一次「批量采集」任务的持久化记录。每个用户每时刻最多一条 running/paused。"""

    __tablename__ = "crawl_tasks"
    __table_args__ = (
        # 按用户查最近一条任务：所有读取都是 user_id 等值 + id 倒序。
        Index("ix_crawl_tasks_user_id_id", "user_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # running / paused / done / failed
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)

    # 本次任务计划抓取的站点总数 / 已处理完（成功+失败）的站点数
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    done_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    crawled: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_posts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # 剩余待抓站点 id 的 JSON 数组文本。恢复后据此续跑。
    pending_ids: Mapped[str | None] = mapped_column(Text, default=None)

    # 是否强制抓取（跳过频率门槛）——批量任务固定为 True
    force: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    paused_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
