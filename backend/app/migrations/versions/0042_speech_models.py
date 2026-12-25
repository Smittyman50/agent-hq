"""speech models

agentdef.voice_model: which of a speech server's models speaks the agent's voice (empty = the
voice's own). speechserver.models and voice_models: the models a server has, and which of them
speak each voice, as it said when last looked at (app/speech_servers.py).

Revision ID: 0042
Revises: 0041
Created: 2026-12-24 21:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0042'
down_revision: str | None = '0041'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.add_column(sa.Column('voice_model', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.add_column(sa.Column('models', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('voice_models', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.drop_column('voice_models')
        batch_op.drop_column('models')
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.drop_column('voice_model')
