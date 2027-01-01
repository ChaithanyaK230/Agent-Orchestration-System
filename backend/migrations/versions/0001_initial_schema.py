"""initial schema

Revision ID: 0001
Revises:
"""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SQL_FILE = Path(__file__).parents[1] / "sql" / "0001_initial_schema.sql"

TABLES = (
    "idempotency_keys, jobs, memory_deletions, memory_usages, memories, artifacts, task_events, "
    "trace_spans, llm_calls, tool_calls, notifications, approval_messages, approvals, step_runs, "
    "steps, plans, tasks, users"
)


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SQL_FILE.read_text(encoding="utf-8"))


def downgrade() -> None:
    """Deletes ALL application data and saved checkpoints."""
    op.execute(f"DROP TABLE {TABLES}")
    op.execute("DROP SCHEMA langgraph CASCADE")
