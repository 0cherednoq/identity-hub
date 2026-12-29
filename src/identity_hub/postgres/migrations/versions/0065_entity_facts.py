"""Keep current entity facts independently of short-lived audit details."""

import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    prefix = op.get_bind().dialect.identifier_preparer.quote_schema(schema) + "." if schema else ""
    for table, columns in (
        ("ih_identities", ("lifecycle_changed_at", "availability_changed_at")),
        ("ih_region_states", ("last_authenticated_at", "last_session_invalid_at")),
        ("ih_proxies", ("last_check_success_at", "last_check_failure_at")),
    ):
        for column in columns:
            op.add_column(table, sa.Column(column, sa.DateTime(timezone=True)), schema=schema)

    # Frozen codes from 0059. Use registration or an actual transition, never
    # identity.updated_at or a same-state change of metadata. Missing facts stay NULL.
    op.execute(f"""
        WITH last_change AS (
            SELECT i.id,
                   max(e.occurred_at) FILTER (WHERE
                       (e.type=1 AND e.data->>'lifecycle'=i.lifecycle) OR
                       (e.type=4 AND e.data->>'to'=i.lifecycle)
                   ) AS lifecycle_at,
                   max(e.occurred_at) FILTER (WHERE
                       e.type=13 AND e.data->>'to'=i.availability
                   ) AS availability_at
            FROM {prefix}ih_events e
            JOIN {prefix}ih_identities i
              ON i.id=e.identity_id AND i.space_id=e.space_id AND i.service=e.service
            WHERE e.type=1 OR (e.type IN (4,13) AND e.data->>'from' <> e.data->>'to')
            GROUP BY i.id
        )
        UPDATE {prefix}ih_identities i
        SET lifecycle_changed_at = c.lifecycle_at, availability_changed_at = c.availability_at
        FROM last_change c
        WHERE i.id=c.id AND (c.lifecycle_at IS NOT NULL OR c.availability_at IS NOT NULL)
    """)
    op.execute(f"""
        WITH changes AS (
            SELECT space_id, service, identity_id, occurred_at,
                   CASE WHEN type=1 THEN 'default' ELSE data->>'key' END AS slot,
                   CASE WHEN type=1 THEN data->>'auth' ELSE data->>'to' END AS state
            FROM {prefix}ih_events
            WHERE type=1 OR (type=7 AND data->>'from' <> data->>'to')
        ), last_entry AS (
            SELECT space_id, service, identity_id, slot,
                   max(occurred_at) FILTER (WHERE state='authenticated') AS authenticated,
                   max(occurred_at) FILTER (WHERE state='session_invalid') AS invalid
            FROM changes
            WHERE slot IS NOT NULL AND state IN ('authenticated','session_invalid')
            GROUP BY space_id, service, identity_id, slot
        )
        UPDATE {prefix}ih_region_states r
        SET last_authenticated_at=e.authenticated, last_session_invalid_at=e.invalid
        FROM last_entry e JOIN {prefix}ih_identities i
          ON i.id=e.identity_id AND i.space_id=e.space_id AND i.service=e.service
        WHERE r.identity_id=i.id AND r.space_id=i.space_id AND r.region='auth' AND r.key=e.slot
    """)
    # A health status or checked_at alone is not evidence of a checker result.
    # Repair only failures with an exact lease owner. Never use a current binding.
    op.execute(f"""
        UPDATE {prefix}ih_events e SET proxy_id=h.proxy_id
        FROM {prefix}ih_lease_history h
        WHERE e.type=18 AND e.proxy_id IS NULL AND h.proxy_id IS NOT NULL
          AND e.lease_id=h.lease_id AND e.space_id=h.space_id AND e.identity_id=h.identity_id
    """)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
