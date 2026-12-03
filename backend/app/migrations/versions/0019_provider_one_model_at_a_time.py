"""providers that load one model at a time

ModelProvider.one_model_at_a_time: the server can run only one model at once (one GPU, a
model router such as Basalt), so its request slots all go to the running model and a
request for another model waits until that model's requests are done (app/slots.py).

Revision ID: 0019
Revises: 0018
Created: 2026-12-03 16:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0019'
down_revision: str | None = '0018'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.add_column(sa.Column('one_model_at_a_time', sa.Boolean(), nullable=False,
                                      server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.drop_column('one_model_at_a_time')
