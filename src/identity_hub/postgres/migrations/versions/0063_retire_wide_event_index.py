"""Retire the wide per-identity index once both new lookups exist."""

from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_ih_events_identity_type_occurred",
            table_name="ih_events",
            schema=schema,
            postgresql_concurrently=True,
            if_exists=True,
        )


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
