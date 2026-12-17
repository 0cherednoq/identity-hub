"""Ревизия 0053: данные прокси, групп и правил сервиса."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None

_PROXIES = "ih_proxies"
_GROUPS = "ih_proxy_groups"
_POLICIES = "ih_service_proxy_policies"
_KINDS = "IN ('residential', 'mobile', 'datacenter')"
_PROXY_CHECKS = {
    "kind_valid": f"kind {_KINDS}",
    "country_format": "country ~ '^[A-Z]{2}$'",
    "country_source_valid": "country_source IN ('manual', 'exit_ip', 'proxy_ip')",
    "country_source_pair": "(country IS NULL) = (country_source IS NULL)",
}
_FILTERS = ("country", "kind", "status")


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    for column in (
        sa.Column("kind", sa.String(16)),
        sa.Column("country", sa.String(2)),
        sa.Column("country_source", sa.String(16)),
        sa.Column("down_since", sa.DateTime(timezone=True)),
        sa.Column("resting_until", sa.DateTime(timezone=True)),
    ):
        op.add_column(_PROXIES, column, schema=schema)
    op.alter_column(_PROXIES, "max_identities", nullable=True, schema=schema)
    proxies = sa.table(
        _PROXIES, sa.column("status"), sa.column("status_changed_at"), sa.column("down_since"), schema=schema
    )
    op.execute(
        proxies.update()
        .where(proxies.c.status.in_(("quarantined", "dead")))
        .values(down_since=proxies.c.status_changed_at)
    )
    for name, condition in _PROXY_CHECKS.items():
        op.create_check_constraint(op.f(f"ck_{_PROXIES}_{name}"), _PROXIES, condition, schema=schema)
    for name in _FILTERS:
        op.create_index(
            f"ix_{_PROXIES}_space_{name}", _PROXIES, ["space_id", name, "created_at", "id"], schema=schema
        )
    for column in (
        sa.Column("title", sa.String(200)),
        sa.Column("access", ARRAY(sa.String(64))),
        sa.Column("provider_url", sa.Text()),
        sa.Column("default_kind", sa.String(16)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ):
        op.add_column(_GROUPS, column, schema=schema)
    groups = sa.table(_GROUPS, sa.column("name"), sa.column("title"), schema=schema)
    op.execute(groups.update().values(title=groups.c.name))
    op.alter_column(_GROUPS, "title", nullable=False, schema=schema)
    op.create_check_constraint(
        op.f(f"ck_{_GROUPS}_default_kind_valid"), _GROUPS, f"default_kind {_KINDS}", schema=schema
    )
    op.create_table(
        _POLICIES,
        sa.Column("service", sa.String(64), primary_key=True),
        sa.Column("settings", JSONB(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["service"], ["ih_services.name"], ondelete="CASCADE"),
        sa.CheckConstraint("revision > 0", name="revision_positive"),
        sa.CheckConstraint("jsonb_typeof(settings) = 'object'", name="settings_object"),
        schema=schema,
    )


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    # SET NOT NULL берёт эксклюзивную блокировку и проверяет данные под ней.
    op.alter_column(_PROXIES, "max_identities", nullable=False, schema=schema)
    op.drop_table(_POLICIES, schema=schema)
    op.drop_constraint(op.f(f"ck_{_GROUPS}_default_kind_valid"), _GROUPS, type_="check", schema=schema)
    for name in ("updated_at", "created_at", "default_kind", "provider_url", "access", "title"):
        op.drop_column(_GROUPS, name, schema=schema)
    for name in _FILTERS:
        op.drop_index(f"ix_{_PROXIES}_space_{name}", table_name=_PROXIES, schema=schema)
    for name in _PROXY_CHECKS:
        op.drop_constraint(op.f(f"ck_{_PROXIES}_{name}"), _PROXIES, type_="check", schema=schema)
    for name in ("resting_until", "down_since", "country_source", "country", "kind"):
        op.drop_column(_PROXIES, name, schema=schema)
