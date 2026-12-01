"""risk snapshots (Risk function runs)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01 12:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('risk_snapshots',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('nav', sa.Float(), nullable=False),
    sa.Column('var_pct', sa.Float(), nullable=False),
    sa.Column('es_pct', sa.Float(), nullable=False),
    sa.Column('beta', sa.Float(), nullable=False),
    sa.Column('drawdown_pct', sa.Float(), nullable=False),
    sa.Column('risk_off', sa.Boolean(), nullable=False),
    sa.Column('measures', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('breaches', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('reductions', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('trace_id', sa.Text(), nullable=True),
    sa.Column('task_id', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_risk_snapshots_created_at'), 'risk_snapshots', ['created_at'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_risk_snapshots_created_at'), table_name='risk_snapshots')
    op.drop_table('risk_snapshots')
