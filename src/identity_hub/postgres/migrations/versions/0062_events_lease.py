"""Build the lease lookup without blocking event inserts."""

import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

_INDEX = "ix_ih_events_lease"


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    # An interrupted concurrent build leaves an invalid index. IF NOT EXISTS alone
    # would mark the revision complete without ever making the index usable.
    with op.get_context().autocommit_block():
        invalid = op.get_bind().scalar(
            sa.text("""
                SELECT NOT (i.indisvalid AND i.indisready)
                FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = coalesce(:schema, current_schema()) AND c.relname = :name
            """),
            {"schema": schema, "name": _INDEX},
        )
        if invalid:
            op.drop_index(_INDEX, table_name="ih_events", schema=schema, postgresql_concurrently=True)
        op.create_index(
            _INDEX,
            "ih_events",
            ["lease_id"],
            schema=schema,
            postgresql_where=sa.text("lease_id IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
