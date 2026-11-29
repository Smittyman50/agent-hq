"""skill rejection notes reach the agent

SkillProposal.told_at: when an agent that proposed a skill you had turned down was given
your note (app/runtime.py submit_skill_proposal), so it's told once and can rework it.

Revision ID: 0017
Revises: 0016
Created: 2026-11-29 15:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel  # noqa: F401
from alembic import op


revision: str = '0017'
down_revision: str | None = '0016'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a nullable column (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('skillproposal', schema=None) as batch_op:
        batch_op.add_column(sa.Column('told_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('skillproposal', schema=None) as batch_op:
        batch_op.drop_column('told_at')
