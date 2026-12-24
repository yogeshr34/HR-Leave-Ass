"""Leave ledger and public holidays.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24

Each employee's stored balance becomes an "opening" row in ``leave_ledger`` for
the current leave year, and the ``employees.leave_balance`` column is dropped:
from now on a balance is
the sum of the ledger rows. Existing requests keep the days they were charged.
Downgrading writes the ledger sums back into ``leave_balance``.
"""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "holidays",
        sa.Column("date", sa.Date, primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
    )
    op.create_table(
        "leave_ledger",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.String(8), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("entry_type", sa.String(20), nullable=False),
        sa.Column("delta", sa.Integer, nullable=False),
        sa.Column("note", sa.String(200), nullable=False),
        sa.Column("year", sa.Integer, nullable=True),
        sa.Column("request_id", sa.Integer, sa.ForeignKey("leave_requests.id"), nullable=True),
        sa.Column("expires_on", sa.Date, nullable=True),
        sa.Column("expires_entry_id", sa.Integer, sa.ForeignKey("leave_ledger.id"), nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("employee_id", "entry_type", "year"),
        sa.UniqueConstraint("request_id", "entry_type"),
        sa.UniqueConstraint("expires_entry_id"),
    )
    op.create_index("ix_leave_ledger_employee_id", "leave_ledger", ["employee_id"])
    # The stored balances belong to the leave year the migration runs in.
    op.execute("INSERT INTO leave_ledger (employee_id, entry_type, delta, year, note, created_at) "
               "SELECT id, 'opening', leave_balance, CAST(strftime('%Y', 'now') AS INTEGER), "
               "'Opening balance for ' || strftime('%Y', 'now'), CURRENT_TIMESTAMP FROM employees")
    with op.batch_alter_table("employees") as batch:
        batch.drop_column("leave_balance")


def downgrade() -> None:
    op.add_column("employees", sa.Column("leave_balance", sa.Integer, nullable=False, server_default="0"))
    op.execute("UPDATE employees SET leave_balance = COALESCE((SELECT SUM(delta) FROM leave_ledger "
               "WHERE leave_ledger.employee_id = employees.id), 0)")
    op.drop_index("ix_leave_ledger_employee_id", "leave_ledger")
    op.drop_table("leave_ledger")
    op.drop_table("holidays")
