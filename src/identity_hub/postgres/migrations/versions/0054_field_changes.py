"""Ревизия 0054: журнал изменений полей."""

import sqlalchemy as sa
from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

_TABLE = "ih_field_changes"


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("service", sa.String(64), nullable=False),
        sa.Column("identity_id", sa.Uuid(), nullable=False),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("old_num", sa.Numeric()),
        sa.Column("new_num", sa.Numeric()),
        sa.Column("delta", sa.Numeric()),
        sa.Column("old_text", sa.Text()),
        sa.Column("new_text", sa.Text()),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("lease_id", sa.Uuid()),
        sa.Column("reason", sa.Text()),
        sa.CheckConstraint("kind IN ('initial', 'change', 'correction', 'removed')", name="kind_valid"),
        sa.CheckConstraint(
            "(old_num IS NULL AND new_num IS NULL AND delta IS NULL) "
            "OR (old_text IS NULL AND new_text IS NULL)",
            name="value_type",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_ih_field_changes_identity_field",
        _TABLE,
        ["identity_id", "field", sa.text("changed_at DESC"), sa.text("id DESC")],
        schema=schema,
    )
    op.create_index(
        "ix_ih_field_changes_space_service_field",
        _TABLE,
        ["space_id", "service", "field", "changed_at"],
        schema=schema,
    )


def downgrade() -> None:
    op.drop_table(_TABLE, schema=op.get_context().version_table_schema)
