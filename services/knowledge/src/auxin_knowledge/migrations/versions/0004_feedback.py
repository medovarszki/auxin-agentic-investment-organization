"""feedback (the human's corrections for the agents) and its uses

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-30 12:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0004'
down_revision: str | None = '0003'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('feedback',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('agent', sa.Text(), nullable=False),
    sa.Column('task_type', sa.Text(), nullable=False),
    sa.Column('scope', sa.Text(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('conid', sa.BigInteger(), nullable=True),
    sa.Column('symbol', sa.Text(), nullable=True),
    sa.Column('source_id', sa.UUID(), nullable=True),
    sa.Column('source_kind', sa.Text(), nullable=False),
    sa.Column('source_summary', sa.Text(), nullable=False),
    sa.Column('idea_id', sa.UUID(), nullable=True),
    sa.Column('task_id', sa.Text(), nullable=True),
    sa.Column('trace_id', sa.Text(), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    for column in ('agent', 'created_at', 'source_id', 'task_id'):
        op.create_index(op.f(f'ix_feedback_{column}'), 'feedback', [column], unique=False)
    op.create_table('feedback_uses',
    sa.Column('feedback_id', sa.UUID(), nullable=False),
    sa.Column('task_id', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('feedback_id', 'task_id')
    )
    op.create_index(op.f('ix_feedback_uses_task_id'), 'feedback_uses', ['task_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_feedback_uses_task_id'), table_name='feedback_uses')
    op.drop_table('feedback_uses')
    for column in ('task_id', 'source_id', 'created_at', 'agent'):
        op.drop_index(op.f(f'ix_feedback_{column}'), table_name='feedback')
    op.drop_table('feedback')
