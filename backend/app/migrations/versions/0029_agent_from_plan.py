"""agent from_plan

from_plan on agents: decide | one_run. How the agent takes a task delegated from inside
another agent's next action: its planner decides (with the stricter rule for work that's
already a step of a plan), or it always works the task as one run. Existing agents decide.

Revision ID: 0029
Revises: 0028
Created: 2026-12-15 16:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel  # noqa: F401
from alembic import op


revision: str = '0029'
down_revision: str | None = '0028'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.add_column(sa.Column('from_plan', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default='decide'))


def downgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.drop_column('from_plan')
