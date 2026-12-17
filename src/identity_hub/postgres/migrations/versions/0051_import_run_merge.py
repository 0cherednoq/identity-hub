"""Поддержка режима merge в фоновых прогонах импорта.

Revision ID: 0051
Revises: 0050
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _set_constraint(condition: str) -> None:
    schema = op.get_context().version_table_schema
    table = "ih_import_runs"
    name = op.f("ck_ih_import_runs_on_existing_valid")
    op.drop_constraint(name, table, type_="check", schema=schema)
    op.create_check_constraint(name, table, condition, schema=schema)


def upgrade() -> None:
    _set_constraint("on_existing IN ('skip', 'update_session', 'merge', 'fail')")


def downgrade() -> None:
    _set_constraint("on_existing IN ('skip', 'update_session', 'fail')")
