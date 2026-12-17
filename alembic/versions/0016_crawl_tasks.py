"""批量采集任务表：持久化的暂停/恢复状态

背景：友链管理页要支持「采集进行中随时暂停并恢复」，
并在页面刷新后状态仍保持一致。原来只有 Redis 里的 crawl:status，
带 TTL 且易失，且只记录 running/done/failed，无法表达暂停与续跑进度。

新增 crawl_tasks 表：
- 每次批量采集一条记录（state: running/paused/done/failed）
- pending_ids 存剩余待抓站点 id 的 JSON 数组，恢复时据此续跑
- 计数列（total/done_count/crawled/failed/new_posts）+ 暂停/开始/结束时间

Revision ID: 0016_crawl_tasks
Revises: 0015_ai_provider_configs
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_crawl_tasks"
down_revision: str | None = "0015_ai_provider_configs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "crawl_tasks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column(
            "total", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "done_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "crawled", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "failed", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "new_posts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("pending_ids", sa.Text(), nullable=True),
        sa.Column(
            "force",
            sa.Boolean(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("paused_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_crawl_tasks_user_id", "crawl_tasks", ["user_id"], unique=False
    )
    op.create_index(
        "ix_crawl_tasks_state", "crawl_tasks", ["state"], unique=False
    )
    op.create_index(
        "ix_crawl_tasks_user_id_id", "crawl_tasks", ["user_id", "id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_crawl_tasks_user_id_id", table_name="crawl_tasks")
    op.drop_index("ix_crawl_tasks_state", table_name="crawl_tasks")
    op.drop_index("ix_crawl_tasks_user_id", table_name="crawl_tasks")
    op.drop_table("crawl_tasks")
