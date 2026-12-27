"""voice choices per agent

agentdef.talk_provider_id and talk_model: the model that answers in voice mode (empty = the
agent's own). read_aloud, read_brief, send_speech, talk_updates: how voice behaves in the agent's
chats, which each browser used to keep for all of them.

Revision ID: 0045
Revises: 0044
Created: 2026-12-27 13:45:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0045'
down_revision: str | None = '0044'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True

FLAGS = (('read_aloud', False), ('read_brief', False), ('send_speech', False), ('talk_updates', True))


def upgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.add_column(sa.Column('talk_provider_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column('talk_model', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))
        for name, on in FLAGS:
            batch_op.add_column(sa.Column(name, sa.Boolean(), nullable=False,
                                          server_default=sa.true() if on else sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        for name, _ in reversed(FLAGS):
            batch_op.drop_column(name)
        batch_op.drop_column('talk_model')
        batch_op.drop_column('talk_provider_id')
