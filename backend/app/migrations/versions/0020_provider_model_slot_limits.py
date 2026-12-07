"""per-model slot limits on a provider

ModelProvider.model_max_concurrent: {model: n}, a model's own limit on concurrent requests,
replacing the provider's max_concurrent for that model (Basalt 0.7.1: Inkling 4, Gemma 2,
Qwen4 1). See app/slots.py.

Revision ID: 0020
Revises: 0019
Created: 2026-12-06 22:15:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0020'
down_revision: str | None = '0019'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.add_column(sa.Column('model_max_concurrent', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.drop_column('model_max_concurrent')
