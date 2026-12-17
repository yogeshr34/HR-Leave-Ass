"""Server-side sessions, persistent sign-in lockout, and forced password change.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-17

Tokens issued before this revision have no session row, so they stop working
and their users sign in again.
"""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("employee_id", sa.String(8), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("created_at", sa.Integer, nullable=False),
        sa.Column("expires_at", sa.Integer, nullable=False),
        sa.Column("revoked_at", sa.Integer, nullable=True),
    )
    op.create_index("ix_auth_sessions_employee_id", "auth_sessions", ["employee_id"])
    op.create_table(
        "login_throttle",
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("failures", sa.Integer, nullable=False),
        sa.Column("window_started_at", sa.Integer, nullable=False),
        sa.Column("locked_until", sa.Integer, nullable=True),
    )
    op.add_column("employees", sa.Column("must_change_password", sa.Boolean, nullable=False,
                                         server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("employees") as batch:
        batch.drop_column("must_change_password")
    op.drop_table("login_throttle")
    op.drop_index("ix_auth_sessions_employee_id", "auth_sessions")
    op.drop_table("auth_sessions")
