"""Login and roles: employee role, manager, password hash, and request decisions.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-17

Columns are added with plain ``ALTER TABLE ADD COLUMN``. SQLite allows a
REFERENCES clause there when the default is NULL, so the tables (and the rows
that point at them) never have to be copied. Existing employees become
``employee`` with no password; ``db.seed_demo`` gives the fictional demo
accounts their roles and password afterwards.
"""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("employees", sa.Column("role", sa.String(20), nullable=False, server_default="employee"))
    op.execute("ALTER TABLE employees ADD COLUMN manager_id VARCHAR(8) REFERENCES employees (id)")
    op.add_column("employees", sa.Column("password_hash", sa.String(300), nullable=True))
    op.create_index("ix_employees_email", "employees", ["email"], unique=True)

    op.execute("ALTER TABLE leave_requests ADD COLUMN decided_by VARCHAR(8) REFERENCES employees (id)")
    op.add_column("leave_requests", sa.Column("decided_at", sa.DateTime, nullable=True))
    op.add_column("leave_requests", sa.Column("decision_note", sa.String(300), nullable=True))


def downgrade() -> None:
    # DROP COLUMN fails on columns with a foreign key, so the tables are rebuilt. That is safe
    # because db.migration_connection switches foreign keys off and checks them before commit.
    with op.batch_alter_table("leave_requests") as batch:
        batch.drop_column("decision_note")
        batch.drop_column("decided_at")
        batch.drop_column("decided_by")
    op.drop_index("ix_employees_email", "employees")
    with op.batch_alter_table("employees") as batch:
        batch.drop_column("password_hash")
        batch.drop_column("manager_id")
        batch.drop_column("role")
