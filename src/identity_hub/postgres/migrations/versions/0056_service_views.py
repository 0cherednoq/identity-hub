"""Ревизия 0056: сохранённые виды списка аккаунтов сервиса, общий и личные."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

_VIEWS = "ih_service_views"


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.create_table(
        _VIEWS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("service", sa.String(64), nullable=False),
        sa.Column("owner", sa.Text(), nullable=True),
        sa.Column("config", JSONB(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["service"],
            ["ih_services.name"],
            name=op.f(f"fk_{_VIEWS}_service_ih_services"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_VIEWS}")),
        # Общий вид хранится с owner NULL: NULL не должен давать второй общий вид.
        sa.UniqueConstraint(
            "service", "owner", name=op.f(f"uq_{_VIEWS}_owner"), postgresql_nulls_not_distinct=True
        ),
        sa.CheckConstraint("revision > 0", name=op.f(f"ck_{_VIEWS}_revision_positive")),
        sa.CheckConstraint("jsonb_typeof(config) = 'object'", name=op.f(f"ck_{_VIEWS}_config_object")),
        schema=schema,
    )


def downgrade() -> None:
    op.drop_table(_VIEWS, schema=op.get_context().version_table_schema)
