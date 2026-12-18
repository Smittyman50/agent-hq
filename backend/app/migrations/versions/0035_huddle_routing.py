"""huddle routing

thread.routing: who answers a message in a huddle that mentions nobody, "lead" or "router"
(app/huddle_router.py). Existing huddles keep the lead.

Revision ID: 0035
Revises: 0034
Created: 2026-12-18 07:00:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0035'
down_revision: str | None = '0034'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('thread', schema=None) as batch_op:
        batch_op.add_column(sa.Column('routing', sqlmodel.sql.sqltypes.AutoString(),
                                      server_default='lead', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('thread', schema=None) as batch_op:
        batch_op.drop_column('routing')
