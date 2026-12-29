"""Keep lease class in history and protect outstanding delivery work."""

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.add_column("ih_event_cursors", sa.Column("external_only", sa.Boolean()), schema=schema)
    op.create_index(
        "ix_ih_event_cursors_internal",
        "ih_event_cursors",
        ["last_tx_id", "last_id"],
        schema=schema,
        postgresql_where=sa.text("external_only IS NOT TRUE"),
    )
    prefix = op.get_bind().dialect.identifier_preparer.quote(schema) + "." if schema else ""
    op.add_column("ih_lease_history", sa.Column("exclusive", sa.Boolean()), schema=schema)
    op.execute(f"""
        UPDATE {prefix}ih_lease_history h SET exclusive = l.exclusive
          FROM {prefix}ih_leases l WHERE l.lease_id = h.lease_id AND l.space_id = h.space_id
    """)
    op.create_index(
        "ix_ih_notifications_unfinished_events",
        "ih_notifications",
        ["event_ids"],
        schema=schema,
        postgresql_using="gin",
        postgresql_where=sa.text("status <> 'succeeded'"),
    )
    op.create_index(
        "ix_ih_webhook_deliveries_success",
        "ih_webhook_deliveries",
        ["delivered_at"],
        schema=schema,
        postgresql_where=sa.text("status = 'succeeded'"),
    )
    op.drop_index("ix_ih_webhook_deliveries_created_at", table_name="ih_webhook_deliveries", schema=schema)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
