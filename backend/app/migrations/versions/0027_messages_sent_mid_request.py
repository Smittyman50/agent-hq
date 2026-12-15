"""messages sent mid-request

steeringmessage: a message you sent while an agent was working, kept until the running turn
picks it up (app/steering.py).

Revision ID: 0027
Revises: 0026
Created: 2026-12-15 06:14:48.458024

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel  # noqa: F401  (autogenerate renders sqlmodel.sql.sqltypes.AutoString)
from alembic import op


revision: str = '0027'
down_revision: str | None = '0026'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a table (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    op.create_table('steeringmessage',
    sa.Column('id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('job_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('thread_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('agent_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('message_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('meta', sa.JSON(), nullable=True),
    sa.Column('status', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('step', sa.Integer(), nullable=True),
    sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.Column('settled_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_steeringmessage_job_id'), ['job_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_steeringmessage_thread_id'), ['thread_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('steeringmessage', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_steeringmessage_thread_id'))
        batch_op.drop_index(batch_op.f('ix_steeringmessage_job_id'))

    op.drop_table('steeringmessage')
