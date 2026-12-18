"""send now pressed

steeringmessage.now_at: when Send now was pressed, which can be well after the message was
sent, so a trace can show how long the interruption itself took.

Revision ID: 0034
Revises: 0033
Created: 2026-12-17 19:20:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0034'
down_revision: str | None = '0033'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.add_column(sa.Column('now_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.drop_column('now_at')
