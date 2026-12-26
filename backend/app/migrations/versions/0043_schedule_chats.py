"""schedule chats

schedule.conversation: a chat for each run ("new") or one for all of them ("same", what
schedules made before this keep). schedule.keep_chats and include_last: how many run chats stay
in the sidebar, and whether a run is given the last one's reply. thread.schedule_id: the
schedule that made the chat for one of its runs (app/scheduler.py).

Revision ID: 0043
Revises: 0042
Created: 2026-12-26 08:00:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0043'
down_revision: str | None = '0042'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns and an index (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('schedule', schema=None) as batch_op:
        batch_op.add_column(sa.Column('conversation', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default='same'))
        batch_op.add_column(sa.Column('keep_chats', sa.Integer(), nullable=False, server_default='14'))
        batch_op.add_column(sa.Column('include_last', sa.Boolean(), nullable=False,
                                      server_default=sa.false()))
    with op.batch_alter_table('thread', schema=None) as batch_op:
        batch_op.add_column(sa.Column('schedule_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.create_index(batch_op.f('ix_thread_schedule_id'), ['schedule_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('thread', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_thread_schedule_id'))
        batch_op.drop_column('schedule_id')
    with op.batch_alter_table('schedule', schema=None) as batch_op:
        batch_op.drop_column('include_last')
        batch_op.drop_column('keep_chats')
        batch_op.drop_column('conversation')
