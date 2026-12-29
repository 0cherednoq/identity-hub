"""Keep the earliest known default authentication independently of event retention."""

import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.add_column(
        "ih_identities", sa.Column("first_authenticated_at", sa.DateTime(timezone=True)), schema=schema
    )
    prefix = op.get_bind().dialect.identifier_preparer.quote_schema(schema) + "." if schema else ""
    # Frozen 0059 codes: 1 registered, 7 auth.changed. A default session
    # may be supplied at creation without a subsequent transition event.
    op.execute(f"""
        UPDATE {prefix}ih_identities i
        SET first_authenticated_at = first.at
        FROM (
            SELECT space_id, service, identity_id, min(occurred_at) AS at
            FROM {prefix}ih_events
            WHERE identity_id IS NOT NULL AND (
                (type = 1 AND data->>'auth' = 'authenticated') OR
                (type = 7 AND data->>'key' = 'default' AND data->>'to' = 'authenticated')
            )
            GROUP BY space_id, service, identity_id
        ) first
        WHERE i.id = first.identity_id AND i.service = first.service AND i.space_id = first.space_id
    """)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
