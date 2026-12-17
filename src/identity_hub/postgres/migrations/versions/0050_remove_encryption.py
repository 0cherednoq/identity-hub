"""Ревизия 0050: оставить один формат хранения доступов."""

import hashlib
import json
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None

_GROUPS = (
    ("ih_credentials", "", True),
    ("ih_sessions", "", True),
    ("ih_proxies", "", True),
    ("ih_import_items", "", True),
    ("ih_webhook_endpoints", "", True),
    ("ih_notification_channels", "", True),
    ("ih_identities", "profile_", False),
    ("ih_verifications", "evidence_", False),
    ("ih_challenges", "context_", True),
    ("ih_challenges", "answer_", False),
)
_CIPHER = ("key_id", "wrapped_dek", "nonce", "ciphertext")
_BATCH = 500


def _schema() -> str | None:
    schema: str | None = op.get_context().version_table_schema
    return schema


def _table(name: str, *columns: str) -> sa.TableClause:
    return sa.table(name, *(sa.column(column) for column in columns), schema=_schema())


def _cipher_columns(prefix: str) -> tuple[str, ...]:
    return (
        ("answer_nonce", "answer_ciphertext") if prefix == "answer_" else tuple(prefix + c for c in _CIPHER)
    )


def _lock_access_tables() -> None:
    # Заблокировать запись до проверки, чтобы между проверкой и DDL данные не изменились.
    bind = op.get_bind()
    prepare = bind.dialect.identifier_preparer
    tables = ", ".join(prepare.format_table(_table(name)) for name in sorted({row[0] for row in _GROUPS}))
    bind.execute(sa.text(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE"))


def _check_plaintext() -> None:
    failed = []
    bind = op.get_bind()
    for name, prefix, _ in _GROUPS:
        columns = _cipher_columns(prefix)
        table = _table(name, *columns)
        count = bind.scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(sa.or_(*(table.c[column].is_not(None) for column in columns)))
        )
        if count:
            failed.append(f"{name} ({prefix or 'payload'}) — {count} строк")
    if failed:
        raise RuntimeError(
            "0050: найдены зашифрованные данные: "
            + ", ".join(failed)
            + ". Выполните identity-hub secrets convert --to plaintext на версии 1.x."
        )


def _recalculate(name: str, column: str, fields: tuple[str, ...], fingerprint: Callable[[Any], str]) -> None:
    table = _table(name, "id", column, *fields)
    bind = op.get_bind()
    after = None
    while True:
        query = (
            sa.select(table.c.id, *(table.c[field] for field in fields)).order_by(table.c.id).limit(_BATCH)
        )
        if after is not None:
            query = query.where(table.c.id > after)
        rows = bind.execute(query).all()
        if not rows:
            return
        bind.execute(
            table.update()
            .where(table.c.id == sa.bindparam("row_id"))
            .values({column: sa.bindparam("digest")}),
            [{"row_id": row.id, "digest": fingerprint(row)} for row in rows],
        )
        after = rows[-1].id


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _proxy_fingerprint(row: Any) -> str:
    username = row.payload.get("username") or ""
    return _sha256(f"proxy:v1|{row.scheme}|{row.host.lower()}|{row.port}|{username}")


def _value_fingerprint(row: Any) -> str:
    # payload уже декодирован из JSONB. Формат отпечатка зафиксирован для ревизии 0050.
    return _sha256(json.dumps(row.payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def upgrade() -> None:
    _lock_access_tables()
    _check_plaintext()
    schema = _schema()
    bind = op.get_bind()
    identities = _table("ih_identities", "profile", "profile_payload")
    bind.execute(
        identities.update()
        .where(identities.c.profile_payload.is_not(None))
        .values(profile=identities.c.profile.op("||")(identities.c.profile_payload))
    )
    _recalculate("ih_proxies", "fingerprint", ("scheme", "host", "port", "payload"), _proxy_fingerprint)
    for name in ("ih_credentials", "ih_sessions"):
        _recalculate(name, "value_fingerprint", ("payload",), _value_fingerprint)
    bind.execute(_table("ih_operation_keys").delete())
    bind.execute(
        _table("ih_services", "idempotency_fingerprint").update().values(idempotency_fingerprint=None)
    )
    for name in ("ih_operation_keys", "ih_proxies"):
        op.drop_column(name, "fingerprint_key_id", schema=schema)

    for name, prefix, required in _GROUPS:
        payload = prefix + "payload"
        op.drop_constraint(payload + "_format_valid", name, type_="check", schema=schema)
        for column in _cipher_columns(prefix):
            op.drop_column(name, column, schema=schema)
        if required:
            op.alter_column(name, payload, existing_type=JSONB(), nullable=False, schema=schema)
    op.drop_column("ih_identities", "profile_payload", schema=schema)


def downgrade() -> None:
    _lock_access_tables()
    bind = op.get_bind()
    for name in dict.fromkeys(name for name, _, _ in _GROUPS):
        if bind.execute(sa.select(sa.literal(1)).select_from(_table(name)).limit(1)).first():
            raise RuntimeError(f"0050: откат требует пустой таблицы {name}; восстановите копию версии 1.x")

    schema = _schema()
    op.add_column("ih_identities", sa.Column("profile_payload", JSONB()), schema=schema)
    for name in ("ih_operation_keys", "ih_proxies"):
        op.add_column(name, sa.Column("fingerprint_key_id", sa.String(64)), schema=schema)
    for name, prefix, required in _GROUPS:
        payload = prefix + "payload"
        for column in _cipher_columns(prefix):
            kind: sa.types.TypeEngine[Any] = sa.String(64) if column.endswith("key_id") else sa.LargeBinary()
            op.add_column(name, sa.Column(column, kind), schema=schema)
        if prefix == "answer_":
            condition = "NOT (answer_payload IS NOT NULL AND answer_ciphertext IS NOT NULL)"
        else:
            if required:
                op.alter_column(name, payload, existing_type=JSONB(), nullable=True, schema=schema)
            absent = " AND ".join(f"{column} IS NULL" for column in _cipher_columns(prefix))
            present = " AND ".join(f"{column} IS NOT NULL" for column in _cipher_columns(prefix))
            condition = f"({payload} IS NOT NULL AND {absent}) OR ({payload} IS NULL AND {present})"
            if not required:
                condition += f" OR ({payload} IS NULL AND {absent})"
        op.create_check_constraint(payload + "_format_valid", name, condition, schema=schema)
