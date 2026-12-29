"""Remove obsolete derived statistics. The delivery log and field audit stay in Core."""

import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    cursors = sa.table("ih_event_cursors", sa.column("consumer", sa.Text), schema=schema)
    op.execute(cursors.delete().where(cursors.c.consumer == "stats-rollups"))
    for table in (
        "ih_field_samples",
        "ih_field_sample_coverage",
        "ih_field_hours",
        "ih_field_hour_coverage",
        "ih_state_snapshots",
        "ih_state_snapshot_coverage",
        "ih_stats_metric_batches",
        "ih_stats_rollup",
    ):
        op.drop_table(table, schema=schema)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup to recover discarded statistics.")
