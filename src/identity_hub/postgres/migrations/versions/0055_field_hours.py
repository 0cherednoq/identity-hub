"""Ревизия 0055: почасовые приросты и остатки полей с учётом покрытия."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.create_table(
        "ih_field_hour_coverage",
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id"],
            ["ih_spaces.id"],
            name=op.f("fk_ih_field_hour_coverage_space_id_ih_spaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("space_id", "hour", name=op.f("pk_ih_field_hour_coverage")),
        schema=schema,
    )
    op.create_table(
        "ih_field_hours",
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("service", sa.String(64), nullable=False),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("increase", sa.Numeric(), nullable=False),
        sa.Column("decrease", sa.Numeric(), nullable=False),
        sa.Column("changes", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "increase >= 0 AND decrease >= 0 AND changes > 0", name=op.f("ck_ih_field_hours_totals_valid")
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "hour"],
            ["ih_field_hour_coverage.space_id", "ih_field_hour_coverage.hour"],
            name=op.f("fk_ih_field_hours_space_id_ih_field_hour_coverage"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("space_id", "service", "field", "hour", name=op.f("pk_ih_field_hours")),
        schema=schema,
    )
    op.create_index("ix_ih_field_hours_space_hour", "ih_field_hours", ["space_id", "hour"], schema=schema)
    op.create_table(
        "ih_field_sample_coverage",
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("service", sa.String(64), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("fields", postgresql.ARRAY(sa.String()), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id"],
            ["ih_spaces.id"],
            name=op.f("fk_ih_field_sample_coverage_space_id_ih_spaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("space_id", "service", "taken_at", name=op.f("pk_ih_field_sample_coverage")),
        schema=schema,
    )
    op.create_table(
        "ih_field_samples",
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("service", sa.String(64), nullable=False),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column("standing", sa.String(16), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accounts", sa.Integer(), nullable=False),
        sa.Column("total", sa.Numeric(), nullable=False),
        sa.Column("minimum", sa.Numeric(), nullable=False),
        sa.Column("maximum", sa.Numeric(), nullable=False),
        sa.CheckConstraint("accounts > 0", name=op.f("ck_ih_field_samples_accounts_positive")),
        sa.ForeignKeyConstraint(
            ["space_id", "service", "taken_at"],
            [
                "ih_field_sample_coverage.space_id",
                "ih_field_sample_coverage.service",
                "ih_field_sample_coverage.taken_at",
            ],
            name=op.f("fk_ih_field_samples_space_id_ih_field_sample_coverage"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "space_id", "service", "field", "standing", "taken_at", name=op.f("pk_ih_field_samples")
        ),
        schema=schema,
    )
    op.create_index(
        "ix_ih_field_samples_coverage",
        "ih_field_samples",
        ["space_id", "service", "taken_at"],
        schema=schema,
    )


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    op.drop_table("ih_field_samples", schema=schema)
    op.drop_table("ih_field_sample_coverage", schema=schema)
    op.drop_table("ih_field_hours", schema=schema)
    op.drop_table("ih_field_hour_coverage", schema=schema)
