"""speech servers and voices

speechserver: speech servers of your own whose voices agents can use; speechvoice: voices made
from a recording, with who agreed to it (app/speech_servers.py).

Revision ID: 0040
Revises: 0039
Created: 2026-12-23 08:10:00

Rules (see docs/schema-migrations.md): never import app.models here; use sa.table() /
sa.column() stubs for data changes.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = '0040'
down_revision: str | None = '0039'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds tables (see migrate.additive_since_baseline).
additive = True


def upgrade() -> None:
    op.create_table('speechserver',
    sa.Column('id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('url', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('api_key', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('voices', sa.JSON(), nullable=True),
    sa.Column('model', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('saves_voices', sa.Boolean(), nullable=False),
    sa.Column('clones', sa.Boolean(), nullable=False),
    sa.Column('error', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('checked_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
    sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_speechserver_name'), ['name'], unique=True)

    op.create_table('speechvoice',
    sa.Column('id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('server_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('person', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('confirmed_by', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('confirmed_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.Column('transcript', sa.Text(), nullable=True),
    sa.Column('seconds', sa.Float(), nullable=False),
    sa.Column('recording', sa.LargeBinary(), nullable=True),
    sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['server_id'], ['speechserver.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('server_id', 'name')
    )
    with op.batch_alter_table('speechvoice', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_speechvoice_server_id'), ['server_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('speechvoice', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_speechvoice_server_id'))

    op.drop_table('speechvoice')
    with op.batch_alter_table('speechserver', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_speechserver_name'))

    op.drop_table('speechserver')
