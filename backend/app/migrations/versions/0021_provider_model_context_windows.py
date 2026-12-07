"""per-model context windows on a provider

ModelProvider.model_context_windows: {model: tokens}, the context window the server holds
for each model (a model router whose models run with different sizes: Basalt's qwen4
65,536). Set on the Models page, or saved from a server's refusal. See app/context.py.

Revision ID: 0021
Revises: 0020
Created: 2026-12-07 11:10:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0021'
down_revision: str | None = '0020'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds columns (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.add_column(sa.Column('model_context_windows', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('modelprovider', schema=None) as batch_op:
        batch_op.drop_column('model_context_windows')
