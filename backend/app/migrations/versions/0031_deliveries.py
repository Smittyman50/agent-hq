"""launch check, file bundles

launch_check on agents: off | flag | block, whether a program it sends from its workbench is
started there first. On attachments: path (where the file was in the agent's workspace),
launch (what the check found) and bundle (what is in a zip Agent HQ packed). Existing agents
stay off, and files already sent have none of the three.

Revision ID: 0031
Revises: 0030
Created: 2026-12-16 08:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel  # noqa: F401
from alembic import op


revision: str = '0031'
down_revision: str | None = '0030'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.add_column(sa.Column('launch_check', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default='off'))
    with op.batch_alter_table('attachment', schema=None) as batch_op:
        batch_op.add_column(sa.Column('path', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))
        batch_op.add_column(sa.Column('launch', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('bundle', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('attachment', schema=None) as batch_op:
        batch_op.drop_column('bundle')
        batch_op.drop_column('launch')
        batch_op.drop_column('path')
    with op.batch_alter_table('agentdef', schema=None) as batch_op:
        batch_op.drop_column('launch_check')
