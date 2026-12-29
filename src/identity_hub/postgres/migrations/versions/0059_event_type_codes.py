"""Replace repeated event names with stable smallint codes."""

import sqlalchemy as sa
from alembic import op

from identity_hub.events._codes import EVENT_NAMES_0059

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    # No ELSE: an unknown name produces NULL and aborts the entire NOT NULL rewrite.
    cases = " ".join(f"WHEN '{name}' THEN {i}" for i, name in enumerate(EVENT_NAMES_0059, 1))
    op.alter_column(
        "ih_events",
        "type",
        type_=sa.SmallInteger(),
        existing_type=sa.String(64),
        postgresql_using=f"(CASE type {cases} END)::smallint",
        schema=schema,
    )
    op.create_check_constraint(
        op.f("ck_ih_events_type_code"),
        "ih_events",
        f"type BETWEEN 1 AND {len(EVENT_NAMES_0059)}",
        schema=schema,
    )


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
