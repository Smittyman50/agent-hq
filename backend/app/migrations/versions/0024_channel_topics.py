"""topics on a notification channel, each tied to an agent

NotificationChannel.topics: Telegram forum topics (or private-chat topics) given to agents, so
each agent has a thread of its own in the chat. See app/notifications.py.

Revision ID: 0024
Revises: 0023
Created: 2026-12-10 18:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0024'
down_revision: str | None = '0023'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('notificationchannel', schema=None) as batch_op:
        batch_op.add_column(sa.Column('topics', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('notificationchannel', schema=None) as batch_op:
        batch_op.drop_column('topics')
