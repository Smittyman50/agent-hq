"""desktop and workbench tool server tokens

The bearer token a desktop's or workbench's own tool servers ask for (resource.mcp_token,
encrypted with AHQ_SECRET_KEY). Agent HQ makes one for each existing resource as it starts.

Revision ID: 0028
Revises: 0027
Created: 2026-12-15 14:10:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel  # noqa: F401
from alembic import op


revision: str = '0028'
down_revision: str | None = '0027'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a column (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('resource', schema=None) as batch_op:
        batch_op.add_column(sa.Column('mcp_token', sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('resource', schema=None) as batch_op:
        batch_op.drop_column('mcp_token')
