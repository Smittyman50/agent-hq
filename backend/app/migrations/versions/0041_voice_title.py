"""voice names as typed

speechvoice.title: the name as it was typed, to show. The server's own name for the voice is in
lowercase (app/speech_servers.py).

Revision ID: 0041
Revises: 0040
Created: 2026-12-24 09:15:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0041'
down_revision: str | None = '0040'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a column (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('speechvoice', schema=None) as batch_op:
        batch_op.add_column(sa.Column('title', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))


def downgrade() -> None:
    with op.batch_alter_table('speechvoice', schema=None) as batch_op:
        batch_op.drop_column('title')
