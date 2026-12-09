"""Аренда с лимитом держателей: строка `ih_leases` на держателя (LH1.1, D-354, D-356)

Revision ID: 0049
Revises: 0048

Первичный ключ `ih_leases` переходит с `identity_id` на `lease_id`: у аккаунта может быть
несколько живых аренд, строка удаляется при завершении. Класс аренды фиксируется колонкой
`exclusive`; частичный уникальный индекс не даёт аккаунту двух эксклюзивных строк.

Обновление — только с остановкой всех процессов библиотеки (`docs/upgrade.md`): прежний код
захватывает аренду через `ON CONFLICT (identity_id)` и после этой ревизии работать не может.

Таблица из перезаписываемой становится вставочно-удаляемой, поэтому autovacuum для неё
настраивается плотнее умолчаний. `fillfactor = 70` (0021) сохраняется: heartbeat остаётся HOT,
новые индексы не включают `heartbeat_at` и `expires_at`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AUTOVACUUM = "autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 200"


def _schema() -> str | None:
    schema: str | None = op.get_context().version_table_schema
    return schema


def _name(schema: str | None, table: str) -> str:
    return f'"{schema}".{table}' if schema else table


def upgrade() -> None:
    schema = _schema()
    leases, history = _name(schema, "ih_leases"), _name(schema, "ih_lease_history")
    # release оставлял строку с expires_at = now() до следующего захвата; при ключе lease_id
    # её никто не перезапишет
    op.execute(
        f"DELETE FROM {leases} AS l WHERE NOT EXISTS ("
        f"SELECT 1 FROM {history} AS h WHERE h.lease_id = l.lease_id AND h.released_at IS NULL)"
    )
    op.create_index("ix_ih_leases_identity", "ih_leases", ["identity_id"], schema=schema)
    # все существующие строки выданы при одном держателе на аккаунт
    op.add_column(
        "ih_leases",
        sa.Column("exclusive", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        schema=schema,
    )
    op.drop_constraint("pk_ih_leases", "ih_leases", type_="primary", schema=schema)
    op.drop_constraint("uq_ih_leases_lease_id", "ih_leases", type_="unique", schema=schema)
    op.create_primary_key("pk_ih_leases", "ih_leases", ["lease_id"], schema=schema)
    op.create_index(
        "uq_ih_leases_exclusive",
        "ih_leases",
        ["identity_id"],
        unique=True,
        schema=schema,
        postgresql_where=sa.text("exclusive"),
    )
    # Открытая история без строки аренды — shared-аренды прежней модели (D-140), в том числе
    # брошенные упавшими воркерами: их не закрывал никто. Новый код владение по истории не признаёт.
    op.execute(
        f"UPDATE {history} AS h SET released_at = now(), end_reason = 'lost' "
        f"WHERE h.released_at IS NULL "
        f"AND NOT EXISTS (SELECT 1 FROM {leases} AS l WHERE l.lease_id = h.lease_id)"
    )
    op.execute(f"ALTER TABLE {leases} SET ({_AUTOVACUUM})")


def downgrade() -> None:
    schema = _schema()
    leases, history = _name(schema, "ih_leases"), _name(schema, "ih_lease_history")
    bind = op.get_bind()
    live: bool = bind.execute(
        sa.text(f"SELECT EXISTS (SELECT 1 FROM {leases} WHERE NOT exclusive AND expires_at > now())")
    ).scalar_one()
    if live:
        raise RuntimeError("lease holders: drain live leases before downgrade")
    # просроченные неэксклюзивные строки, до которых не дошла уборка: прежний код считал бы
    # их открытую историю живой арендой
    op.execute(
        f"UPDATE {history} AS h SET released_at = l.expires_at, end_reason = 'expired' "
        f"FROM {leases} AS l WHERE l.lease_id = h.lease_id AND NOT l.exclusive AND h.released_at IS NULL"
    )
    op.execute(f"DELETE FROM {leases} WHERE NOT exclusive")
    op.execute(f"ALTER TABLE {leases} RESET (autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold)")
    op.drop_index("uq_ih_leases_exclusive", table_name="ih_leases", schema=schema)
    op.drop_constraint("pk_ih_leases", "ih_leases", type_="primary", schema=schema)
    op.create_primary_key("pk_ih_leases", "ih_leases", ["identity_id"], schema=schema)
    op.create_unique_constraint("uq_ih_leases_lease_id", "ih_leases", ["lease_id"], schema=schema)
    op.drop_column("ih_leases", "exclusive", schema=schema)
    op.drop_index("ix_ih_leases_identity", table_name="ih_leases", schema=schema)
