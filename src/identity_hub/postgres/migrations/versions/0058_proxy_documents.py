"""Deduplicate closed proxy documents. Active rows continue to use inline JSONB."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

_TABLE = "ih_proxy_documents"
_TARGETS = (
    ("ih_lease_history", "proxy_request", "released_at IS NOT NULL"),
    ("ih_proxy_allocations", "policy", "state = 'released'"),
)


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    q = op.get_bind().dialect.identifier_preparer.quote
    prefix = f"{q(schema or op.get_bind().dialect.default_schema_name or 'public')}."
    docs = prefix + _TABLE
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("format_version", sa.SmallInteger(), nullable=False),
        sa.Column("fingerprint", sa.LargeBinary(), nullable=False),
        sa.Column("body", JSONB(), nullable=False),
        sa.UniqueConstraint("space_id", "id", name="uq_ih_proxy_documents_scope"),
        sa.UniqueConstraint(
            "space_id", "kind", "format_version", "fingerprint", name="uq_ih_proxy_documents_key"
        ),
        schema=schema,
    )
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    for table, column, closed in _TARGETS:
        target = prefix + table
        ref = column + "_id"
        op.add_column(table, sa.Column(ref, sa.BigInteger()), schema=schema)
        # The caller pauses writers for the migration. Build the dictionary once per kind.
        op.execute(f"""
            INSERT INTO {docs} (space_id, kind, format_version, fingerprint, body)
            SELECT DISTINCT space_id, '{column}', 1, sha256(convert_to({column}::text, 'UTF8')), {column}
            FROM {target} WHERE {closed} AND {column} IS NOT NULL
        """)
        op.execute(f"""
            UPDATE {target} AS t SET {ref} = d.id, {column} = NULL
            FROM {docs} AS d
            WHERE t.{closed} AND t.{column} IS NOT NULL AND t.space_id = d.space_id
              AND d.kind = '{column}' AND d.format_version = 1
              AND d.fingerprint = sha256(convert_to(t.{column}::text, 'UTF8'))
              AND d.body = t.{column}
        """)
        # Validate the backfill before installing the trigger. Never accept a partial conversion.
        op.create_check_constraint(
            op.f(f"ck_{table}_document_state"),
            table,
            f"CASE WHEN {closed} THEN {column} IS NULL ELSE {ref} IS NULL END",
            schema=schema,
        )
        op.create_foreign_key(
            f"fk_{table}_document",
            table,
            _TABLE,
            ["space_id", ref],
            ["space_id", "id"],
            source_schema=schema,
            referent_schema=schema,
        )
        op.create_index(
            f"ix_{table}_document",
            table,
            [ref],
            schema=schema,
            postgresql_where=sa.text(f"{ref} IS NOT NULL"),
        )
        # Covers release, expiry, revocation, orphan recovery and allocation upsert.
        # Serialize creation via the unique key. Hits never rewrite a shared row.
        fn = prefix + "ih_pack_" + column
        op.execute(f"""
            CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $pack$
            DECLARE
                fp bytea := sha256(convert_to(NEW.{column}::text, 'UTF8'));
                doc_id bigint;
                identical boolean;
            BEGIN
                SELECT id, body = NEW.{column} INTO doc_id, identical FROM {docs}
                  WHERE space_id = NEW.space_id AND kind = '{column}'
                    AND format_version = 1 AND fingerprint = fp FOR KEY SHARE;
                IF NOT FOUND THEN
                    INSERT INTO {docs} (space_id, kind, format_version, fingerprint, body)
                      VALUES (NEW.space_id, '{column}', 1, fp, NEW.{column})
                      ON CONFLICT ON CONSTRAINT uq_ih_proxy_documents_key DO NOTHING
                      RETURNING id INTO doc_id;
                    IF NOT FOUND THEN
                        SELECT id, body = NEW.{column} INTO STRICT doc_id, identical FROM {docs}
                          WHERE space_id = NEW.space_id AND kind = '{column}'
                            AND format_version = 1 AND fingerprint = fp FOR KEY SHARE;
                    END IF;
                END IF;
                IF identical IS FALSE THEN
                    RAISE EXCEPTION 'Proxy document fingerprint conflict';
                END IF;
                NEW.{ref} := doc_id;
                NEW.{column} := NULL;
                RETURN NEW;
            END;
            $pack$
        """)
        op.execute(f"""
            CREATE TRIGGER ih_pack_{column} BEFORE INSERT OR UPDATE ON {target}
              FOR EACH ROW WHEN (NEW.{closed} AND NEW.{column} IS NOT NULL)
              EXECUTE FUNCTION {fn}()
        """)


def downgrade() -> None:
    raise NotImplementedError("Restore a pre-migration backup.")
