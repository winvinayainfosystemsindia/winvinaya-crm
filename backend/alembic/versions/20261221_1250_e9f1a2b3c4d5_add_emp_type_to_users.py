"""Add emp_type column to users table

Revision ID: e9f1a2b3c4d5
Revises: c8d4e5f6a1b2
Create Date: 2026-12-21 12:50:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e9f1a2b3c4d5"
down_revision: Union[str, None] = "c8d4e5f6a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "emp_type",
            sa.String(length=50),
            nullable=True,
            comment="Employee type (e.g. Full-Time, Part-Time, Contract, Intern, Consultant)",
        ),
    )
    op.create_index(op.f("ix_users_emp_type"), "users", ["emp_type"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_users_emp_type"), table_name="users")
    op.drop_column("users", "emp_type")
