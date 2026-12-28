"""Ревизия 0051: разрешить режим update в фоновых прогонах импорта."""

import sqlalchemy as sa
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None

_TABLE = "ih_import_runs"
_CONSTRAINT = "ck_ih_import_runs_on_existing_valid"
_PREVIOUS = "on_existing IN ('skip', 'update_session', 'fail')"
_CURRENT = "on_existing IN ('skip', 'update_session', 'fail', 'update')"


def _replace_constraint(condition: str, schema: str | None) -> None:
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check", schema=schema)
    op.create_check_constraint(op.f(_CONSTRAINT), _TABLE, condition, schema=schema)


def upgrade() -> None:
    _replace_constraint(_CURRENT, op.get_context().version_table_schema)


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    # DDL берёт эксклюзивную блокировку до проверки, чтобы новый прогон не появился между ними.
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check", schema=schema)
    runs = sa.table(_TABLE, sa.column("on_existing"), schema=schema)
    has_update = op.get_bind().scalar(sa.select(sa.exists().where(runs.c.on_existing == "update")))
    if has_update:
        raise RuntimeError("0051: откат невозможен, пока существуют прогоны импорта в режиме update")
    op.create_check_constraint(op.f(_CONSTRAINT), _TABLE, _PREVIOUS, schema=schema)
