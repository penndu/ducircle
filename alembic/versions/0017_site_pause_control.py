"""站点级暂停的来源与恢复策略

背景：站点级暂停（Site.paused）原来既可能是「连续失败自动暂停」，
也可能是「用户手动暂停」，但只有一个布尔值，无法区分：
- 抓取成功时原逻辑会无条件清掉 paused——会把用户手动暂停也悄悄解除；
- 恢复时原逻辑一律清零失败计数并按 12 小时重排——无法「从暂停位置继续」。

新增字段：
- pause_source：manual / auto，区分手动暂停与连续失败自动暂停；
  自动暂停在抓取成功后可自动解除，手动暂停必须由用户显式恢复。
- resume_mode：continue / restart（默认 restart，保持原恢复行为），
  站点级默认恢复策略：continue 保留失败计数与抓取计划从暂停位置继续；
  restart 清零失败状态并按默认频率重新开始。

回填：迁移前已暂停的站点按「连续失败 ≥ 10 次」判定为 auto，其余为 manual。

Revision ID: 0017_site_pause_control
Revises: 0016_crawl_tasks
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_site_pause_control"
down_revision: str | None = "0016_crawl_tasks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 与 app.services.crawler.PAUSE_AFTER_FAILURES 保持一致
PAUSE_AFTER_FAILURES = 10


def upgrade() -> None:
    op.add_column(
        "sites",
        sa.Column("pause_source", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "sites",
        sa.Column(
            "resume_mode",
            sa.String(length=16),
            nullable=False,
            server_default="restart",
        ),
    )

    # 回填暂停来源：已有 paused 记录里，达到自动暂停阈值的归为 auto，
    # 其余（用户手动点的暂停）归为 manual。
    # 用纯 SQL 的常量比较，SQLite / MySQL 都兼容，不依赖 CONCAT 等方言函数。
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE sites SET pause_source = 'auto' "
            "WHERE paused = 1 AND consecutive_failures >= :threshold"
        ).bindparams(threshold=PAUSE_AFTER_FAILURES)
    )
    conn.execute(
        sa.text(
            "UPDATE sites SET pause_source = 'manual' "
            "WHERE paused = 1 AND pause_source IS NULL"
        )
    )


def downgrade() -> None:
    op.drop_column("sites", "resume_mode")
    op.drop_column("sites", "pause_source")
