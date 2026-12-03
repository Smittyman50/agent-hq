"""knowledge collections: your own content or outside content

KnowledgeCollection.own_content: whether a collection is your own material (your notes,
runbooks, vault, shares). Only your own collections are auto-recalled into agents' turns;
outside content (web pages, other people's Git repos) is searched when needed and marked as
outside. NULL = decided from the collection's sources (app/knowledge.py own_map), so existing
collections need no back-fill.

Revision ID: 0018
Revises: 0017
Created: 2026-12-02 20:30:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0018'
down_revision: str | None = '0017'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds a nullable column (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    with op.batch_alter_table('knowledgecollection', schema=None) as batch_op:
        batch_op.add_column(sa.Column('own_content', sa.Boolean(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('knowledgecollection', schema=None) as batch_op:
        batch_op.drop_column('own_content')
