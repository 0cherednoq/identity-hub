"""Ревизия 0052: разрешить режим merge в фоновых прогонах импорта."""

import sqlalchemy as sa
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

_TABLE = "ih_import_runs"
_CONSTRAINT = "ck_ih_import_runs_on_existing_valid"
_PREVIOUS = "on_existing IN ('skip', 'update_session', 'fail', 'update')"
_CURRENT = "on_existing IN ('skip', 'update_session', 'merge', 'fail', 'update')"


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check", schema=schema)
    op.create_check_constraint(op.f(_CONSTRAINT), _TABLE, _CURRENT, schema=schema)


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    # DDL блокирует таблицу до проверки наличия прогонов.
    op.drop_constraint(op.f(_CONSTRAINT), _TABLE, type_="check", schema=schema)
    runs = sa.table(_TABLE, sa.column("on_existing"), schema=schema)
    if op.get_bind().scalar(sa.select(sa.exists().where(runs.c.on_existing == "merge"))):
        raise RuntimeError("0052: откат невозможен, пока существуют прогоны импорта в режиме merge")
    op.create_check_constraint(op.f(_CONSTRAINT), _TABLE, _PREVIOUS, schema=schema)
