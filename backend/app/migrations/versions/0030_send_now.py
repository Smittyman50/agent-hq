"""send now

steeringmessage.now: a message that interrupts what the agent is doing instead of waiting for
its next action (app/interrupt.py).

Revision ID: 0030
Revises: 0029
Created: 2026-12-16 06:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0030'
down_revision: str | None = '0029'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.add_column(sa.Column('now', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.drop_column('now')
