"""listening model

speechserver.listen_model: the model that turns speech into text, typed in for a speech server
that doesn't say which of its models does (app/speech_servers.py).

Revision ID: 0044
Revises: 0043
Created: 2026-12-26 09:00:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0044'
down_revision: str | None = '0043'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a column (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.add_column(sa.Column('listen_model', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))


def downgrade() -> None:
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.drop_column('listen_model')
