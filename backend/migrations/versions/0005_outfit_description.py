"""The outfit photo described in words, for alert texts.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session_photos", sa.Column("outfit_description", sa.String(160)))


def downgrade() -> None:
    op.drop_column("session_photos", "outfit_description")
