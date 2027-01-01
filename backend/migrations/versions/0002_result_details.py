"""keep sources and the review outcome with each result

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN result_details jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP COLUMN result_details")
