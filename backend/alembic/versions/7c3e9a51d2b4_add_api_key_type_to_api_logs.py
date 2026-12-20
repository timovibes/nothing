"""add api_key_type to api_logs, plus indexes for the API status page

Revision ID: 7c3e9a51d2b4
Revises: f0f50aa1bc1a
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7c3e9a51d2b4"
down_revision: Union[str, None] = "f0f50aa1bc1a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing rows stay null: they can't be told apart from dashboard calls, so the status
    # page only counts calls logged from this migration onwards.
    op.add_column("api_logs", sa.Column("api_key_type", sa.String(length=20), nullable=True))
    op.create_index("ix_api_logs_merchant_id_created_at", "api_logs", ["merchant_id", "created_at"], unique=False)
    op.create_index("ix_api_logs_created_at", "api_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_api_logs_created_at", table_name="api_logs")
    op.drop_index("ix_api_logs_merchant_id_created_at", table_name="api_logs")
    op.drop_column("api_logs", "api_key_type")
