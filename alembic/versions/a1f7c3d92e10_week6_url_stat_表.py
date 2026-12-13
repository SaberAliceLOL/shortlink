"""week6: url_stat 访问统计聚合表

Revision ID: a1f7c3d92e10
Revises: d91a5c3e7b28
Create Date: 2026-12-13 09:30:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1f7c3d92e10"
down_revision: Union[str, Sequence[str], None] = "d91a5c3e7b28"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "url_stat",
        sa.Column("code", sa.CHAR(length=7), nullable=False),
        sa.Column("hit_count", sa.BIGINT(), nullable=False, server_default="0"),
        sa.Column("last_hit_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("code"),
    )
    op.create_index("ix_url_stat_last_hit_at", "url_stat", ["last_hit_at"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_url_stat_last_hit_at", table_name="url_stat")
    op.drop_table("url_stat")
