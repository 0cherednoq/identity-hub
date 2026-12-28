"""Identity Hub — встроенные таблицы библиотеки (SQLAlchemy 2.0, PostgreSQL).

Все таблицы с префиксом ih_ и собственным MetaData, чтобы не смешиваться
с таблицами приложения и мигрироваться отдельной веткой Alembic.

space_id денормализован во все дочерние таблицы: это нужно, чтобы
Row-Level Security фильтровал по одной колонке без join'ов.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Interval,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from identity_hub._ids import new_id
from identity_hub.enums import (
    AuthState,
    Availability,
    ChangeSource,
    DeliveryStatus,
    LeaseEndReason,
    Lifecycle,
    ProxyStatus,
    SessionStatus,
    Severity,
    Standing,
)

__all__ = [
    "BindingRecord",
    "ChallengeRecord",
    "CredentialsRecord",
    "EventCursorRecord",
    "EventRecord",
    "FieldChangeRecord",
    "FieldHourCoverageRecord",
    "FieldHourRecord",
    "FieldSampleCoverageRecord",
    "FieldSampleRecord",
    "IdentityDataRecord",
    "IdentityHubBase",
    "IdentityLinkRecord",
    "IdentityRecord",
    "ImportItemRecord",
    "ImportRunRecord",
    "LeaseHistoryRecord",
    "LeaseLogRecord",
    "LeaseRecord",
    "NotificationChannelRecord",
    "NotificationRecord",
    "NotificationRuleRecord",
    "OperationKeyRecord",
    "ProviderOperationRecord",
    "ProxyAllocationRecord",
    "ProxyGroupRecord",
    "ProxyRecord",
    "QuotaUsageRecord",
    "RegionStateRecord",
    "ServiceRecord",
    "SessionRecord",
    "SpaceRecord",
    "StateSnapshotCoverageRecord",
    "StateSnapshotRecord",
    "StatsMetricBatchRecord",
    "StatsRollupRecord",
    "ThrottleStateRecord",
    "VerificationRecord",
    "WebhookDeliveryRecord",
    "WebhookEndpointRecord",
]


class XID8(UserDefinedType[str]):
    """Тип Postgres xid8 (PG13+): 64-битный идентификатор транзакции."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "XID8"


# рефлексия (Alembic autogenerate, doctor) распознаёт xid8
ischema_names["xid8"] = XID8


class IdentityHubBase(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


# Состояние аккаунта — пять ортогональных регионов, а не один статус (enums.py).
# Синхронизируемые с внешним миром (standing, auth, verification, proxy) имеют
# служебную запись в ih_region_states; на ih_identities — денормализованные
# значения для быстрой выборки аренды.


def _enum_check(column: str, enum: type[StrEnum]) -> CheckConstraint:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return CheckConstraint(f"{column} IN ({values})", name=f"{column}_valid")


# ---------------------------------------------------------------- пространства и сервисы


class SpaceRecord(IdentityHubBase):
    """Граница изоляции: проект или человек. Всё остальное принадлежит пространству."""

    __tablename__ = "ih_spaces"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    timezone: Mapped[str] = mapped_column(String(64), server_default=text("'UTC'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ServiceRecord(IdentityHubBase):
    """Реестр сервисов для админки. Источник правды — объекты Service в коде,
    строка синхронизируется при старте приложения."""

    __tablename__ = "ih_services"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    url: Mapped[str | None] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(16), server_default=text("'static'"))
    template: Mapped[str | None] = mapped_column(String(128))
    config: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    idempotency_key: Mapped[str | None] = mapped_column(String(256))
    idempotency_fingerprint: Mapped[str | None] = mapped_column(String(128))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("origin IN ('static', 'runtime')", name="origin_valid"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint(
            "(origin = 'static' AND template IS NULL AND config IS NULL) OR "
            "(origin = 'runtime' AND template IS NOT NULL AND config IS NOT NULL)",
            name="runtime_definition_valid",
        ),
        UniqueConstraint("idempotency_key", name="uq_ih_services_idempotency_key"),
    )


class ImportRunRecord(IdentityHubBase):
    """Durable, secret-free progress and report for one admin import."""

    __tablename__ = "ih_import_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"))
    service: Mapped[str] = mapped_column(ForeignKey("ih_services.name", ondelete="RESTRICT"))
    actor: Mapped[str] = mapped_column(String(256))
    source: Mapped[str] = mapped_column(String(256))
    state: Mapped[str] = mapped_column(String(16), default="pending", server_default=text("'pending'"))
    on_existing: Mapped[str] = mapped_column(String(24), default="skip", server_default=text("'skip'"))
    verify_sessions: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    total: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    processed: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    created: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    updated: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    skipped: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        UniqueConstraint("id", "space_id", name="uq_ih_import_runs_id_space"),
        CheckConstraint(
            "state IN ('pending', 'running', 'succeeded', 'failed', 'cancelling', 'cancelled')",
            name="state_valid",
        ),
        CheckConstraint(
            "on_existing IN ('skip', 'update_session', 'merge', 'fail', 'update')", name="on_existing_valid"
        ),
        CheckConstraint(
            "total >= 0 AND processed >= 0 AND created >= 0 AND updated >= 0 "
            "AND skipped >= 0 AND failed >= 0",
            name="counts_nonnegative",
        ),
        Index("ix_ih_import_runs_space_started", "space_id", "started_at"),
        Index(
            "ix_ih_import_runs_active",
            "updated_at",
            postgresql_where=text("state IN ('pending', 'running', 'cancelling')"),
        ),
        Index(
            "ix_ih_import_runs_finished",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
    )


class ImportItemRecord(IdentityHubBase):
    """Normalized input retained only while its import can resume (BN1.3)."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_import_items"

    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    space_id: Mapped[UUID]
    state: Mapped[str] = mapped_column(String(16), default="pending", server_default=text("'pending'"))
    claim_token: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    claimed_by: Mapped[str | None] = mapped_column(String(256))
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "space_id"],
            ["ih_import_runs.id", "ih_import_runs.space_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        CheckConstraint(
            "state IN ('pending', 'running', 'succeeded', 'skipped', 'failed')",
            name="state_valid",
        ),
        Index(
            "ix_ih_import_items_claim",
            "run_id",
            "position",
            postgresql_where=text("state IN ('pending', 'running')"),
        ),
    )


class AcceptanceRecord(IdentityHubBase):
    """Durable acceptance policy for one newly imported identity (D-317)."""

    __tablename__ = "ih_acceptance"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["identity_id", "space_id"],
            ["ih_identities.id", "ih_identities.space_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        Index("ix_ih_acceptance_queue", "space_id", "created_at", "identity_id"),
    )


# ---------------------------------------------------------------- идентичности


def _default_normalized_ref(context: Any) -> str:
    """Вставка без normalized_ref (ORM, фикстуры) — нормализация по умолчанию `str.strip` (D-149)."""
    return str(context.get_current_parameters()["external_ref"]).strip()


class IdentityRecord(IdentityHubBase):
    __tablename__ = "ih_identities"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="RESTRICT"))
    service: Mapped[str] = mapped_column(ForeignKey("ih_services.name", ondelete="RESTRICT"))
    external_ref: Mapped[str] = mapped_column(String(256))  # телефон, логин, email — как ввели
    # результат Service.normalize_ref: уникальность и поиск (IMP-08, миграция 0008)
    normalized_ref: Mapped[str] = mapped_column(String(256), default=_default_normalized_ref)
    normalize_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))

    # --- регионы состояния (денормализовано для выборки; источник правды для
    #     синхронизируемых регионов — ih_region_states)
    lifecycle: Mapped[str] = mapped_column(String(16), default=Lifecycle.PROVISIONING)
    standing: Mapped[str] = mapped_column(String(16), default=Standing.GOOD)
    standing_code: Mapped[str | None] = mapped_column(
        String(64)
    )  # код платформы: spam_restricted, checkpoint
    standing_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    auth_state: Mapped[str] = mapped_column(String(24), default=AuthState.NO_SESSION)
    availability: Mapped[str] = mapped_column(String(16), default=Availability.AVAILABLE)
    availability_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Что платформа требует сейчас (по образцу Stripe requirements):
    # [{"code": "phone_verification", "deadline": "...", "since": "..."}]
    requirements: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))

    tags: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    attributes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # техника: device, UA
    profile: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # персона: имя, ДР, страна
    labels: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # плоские key→scalar для фильтров
    note: Mapped[str | None] = mapped_column(Text)  # заметка из админки

    # Денормализованная строка для текстового поиска: external_ref, короткий id,
    # поля profile, объявленные сервисом как searchable, значения labels, note.
    # Поддерживается библиотекой при каждой записи; нужен pg_trgm.
    search_text: Mapped[str] = mapped_column(Text, server_default=text("''"))

    # Кэш подтверждённых факторов для быстрой выборки аренды (verified_factors @> '{kyc_id}').
    # Поддерживается библиотекой при каждом переходе в ih_verifications.
    verified_factors: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    verification_tier_rank: Mapped[int | None] = mapped_column(SmallInteger)

    error_score: Mapped[float] = mapped_column(Float, default=0.0)
    fencing_seq: Mapped[int] = mapped_column(BigInteger, default=0)  # растёт с каждой арендой
    # последняя попытка фоновой сверки при любом исходе: очередь refresh_many идёт по ней (0013)
    probe_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    event_seq: Mapped[int] = mapped_column(BigInteger, default=0)  # номер последнего события аккаунта
    # последний захват аренды (обычной и shared), показывается в поиске (IMP-01, 0020)
    last_leased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # место в порядке выборки LRU: захват ставит то же время, что last_leased_at, а аккаунт с
    # исчерпанной квотой переносится в хвост без изменения last_leased_at (N1.3b, 0028)
    pick_order_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Короткая бронь после уступки: менее приоритетный ожидающий не перехватит identity (N3.2b).
    yield_reserved_priority: Mapped[int | None] = mapped_column(Integer)
    yield_reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # число команд, изменивших агрегат (IMP-07, D-205); новая строка — 0, событие создания даёт 1
    revision: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("1"))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        # глобально, а не в пространстве: один аккаунт не должен жить в двух пространствах
        UniqueConstraint("service", "normalized_ref", name="uq_ih_identities_service_normalized_ref"),
        # составной ключ для FK из дочерних таблиц — гарантирует совпадение space_id
        UniqueConstraint("id", "space_id", name="uq_ih_identities_id_space"),
        _enum_check("lifecycle", Lifecycle),
        _enum_check("standing", Standing),
        _enum_check("auth_state", AuthState),
        _enum_check("availability", Availability),
        # выборка аренды: готовые, авторизованные, не забаненные — сразу в порядке LRU (IMP-01)
        Index(
            "ix_ih_identities_pick",
            "space_id",
            "service",
            text("pick_order_at ASC NULLS FIRST"),
            "id",
            postgresql_where=text(
                "lifecycle = 'ready' AND auth_state = 'authenticated' AND standing IN ('good', 'limited')"
            ),
        ),
        Index("ix_ih_identities_regions", "space_id", "service", "lifecycle", "standing", "auth_state"),
        Index("ix_ih_identities_tags", "tags", postgresql_using="gin"),
        Index("ix_ih_identities_verified", "verified_factors", postgresql_using="gin"),
        # точные фильтры: labels @> '{"farm": "3"}', profile @> '{"country": "UA"}'
        Index(
            "ix_ih_identities_labels",
            "labels",
            postgresql_using="gin",
            postgresql_ops={"labels": "jsonb_path_ops"},
        ),
        Index(
            "ix_ih_identities_profile",
            "profile",
            postgresql_using="gin",
            postgresql_ops={"profile": "jsonb_path_ops"},
        ),
        # подстрочный поиск: search_text ILIKE '%olena%'
        Index(
            "ix_ih_identities_search",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ),
        # keyset-пагинация списка в админке
        Index("ix_ih_identities_list", "space_id", "created_at", "id"),
        Index("ix_ih_identities_space_id", "space_id", "id"),
        # ленивое снятие временных состояний
        Index(
            "ix_ih_identities_availability_until",
            "availability_until",
            postgresql_where=text("availability_until IS NOT NULL"),
        ),
        Index(
            "ix_ih_identities_standing_until",
            "standing_until",
            postgresql_where=text("standing_until IS NOT NULL"),
        ),
        # очередь фоновой сверки: кого не пробовали дольше всех (миграция 0014)
        Index(
            "ix_ih_identities_probe_queue",
            "space_id",
            "service",
            text("probe_attempted_at NULLS FIRST"),
            "id",
            postgresql_where=text("lifecycle = 'ready'"),
        ),
    )


def _identity_fk() -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["identity_id", "space_id"],
        ["ih_identities.id", "ih_identities.space_id"],
        ondelete="CASCADE",
    )


# ---------------------------------------------------------------- состояния регионов


class RegionStateRecord(IdentityHubBase):
    """Служебная запись синхронизируемого региона: источник правды и метаданные сверки.

    region: standing | auth | verification | requirement
    key:    '' для standing, slot сессии для auth, factor для verification,
            code требования для requirement.

    Денормализованные значения на ih_identities обновляются в той же транзакции.
    """

    __tablename__ = "ih_region_states"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    region: Mapped[str] = mapped_column(String(32), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True, default="")
    space_id: Mapped[UUID]

    state: Mapped[str] = mapped_column(String(32))
    code: Mapped[str | None] = mapped_column(String(64))
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    change_source: Mapped[str] = mapped_column(String(16), default=ChangeSource.COMMAND)
    changed_by: Mapped[str | None] = mapped_column(String(256))  # воркер или пользователь админки
    change_reason: Mapped[str | None] = mapped_column(Text)  # обязательно для override

    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw_status: Mapped[str | None] = mapped_column(String(128))  # как сказала платформа
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_observation: Mapped[str | None] = mapped_column(String(32))  # для confirm_leaving
    pinned_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # после override
    retryable: Mapped[bool | None] = mapped_column()  # последний отказ auth допускает автоповтор (D-317)

    version: Mapped[int] = mapped_column(BigInteger, default=1)

    __table_args__ = (
        _identity_fk(),
        CheckConstraint(
            "change_source IN (" + ", ".join(f"'{c.value}'" for c in ChangeSource) + ")",
            name="change_source_valid",
        ),
        CheckConstraint(
            "change_source <> 'override' OR change_reason IS NOT NULL",
            name="override_has_reason",
        ),
        Index("ix_ih_region_states_state", "space_id", "region", "key", "state"),
        # кандидаты на сверку: давно не сверялись
        Index("ix_ih_region_states_synced", "region", "synced_at"),
        Index(
            "ix_ih_region_states_pinned", "pinned_until", postgresql_where=text("pinned_until IS NOT NULL")
        ),
        # снятие временных состояний: только строки со сроком (миграция 0014)
        Index(
            "ix_ih_region_states_due",
            "space_id",
            "region",
            "until",
            postgresql_where=text("until IS NOT NULL"),
        ),
    )


# ---------------------------------------------------------------- связи между аккаунтами


class IdentityLinkRecord(IdentityHubBase):
    """Направленная связь аккаунт → аккаунт с ролью.

    Пример: instagram-аккаунт --recovery_email--> gmail-аккаунт.
    Роль — строка, её смысл задаёт сервис (какие роли он понимает при входе/рекавери).
    """

    __tablename__ = "ih_identity_links"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)  # зависимый
    role: Mapped[str] = mapped_column(String(64), primary_key=True)  # recovery_email, registered_phone
    space_id: Mapped[UUID]
    linked_identity_id: Mapped[UUID]  # тот, от кого зависят
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _identity_fk(),
        # связанный аккаунт из того же пространства; удалить его, пока на него ссылаются, нельзя
        ForeignKeyConstraint(
            ["linked_identity_id", "space_id"],
            ["ih_identities.id", "ih_identities.space_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("identity_id <> linked_identity_id", name="not_self"),
        Index("ix_ih_identity_links_linked", "linked_identity_id"),  # «кто зависит от этой почты»
    )


# ---------------------------------------------------------------- пользовательские данные


class IdentityDataRecord(IdentityHubBase):
    """Произвольные данные пользователя библиотеки, по неймспейсам.

    Escape hatch для небольшого, редко агрегируемого состояния
    (например, статистика одной игры). Схему задаёт Pydantic-модель
    на стороне пользователя, библиотека хранит JSON и версию.
    """

    __tablename__ = "ih_identity_data"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128), primary_key=True)  # "farm.hamster", "farm.notcoin"
    space_id: Mapped[UUID]
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    version: Mapped[int] = mapped_column(BigInteger, default=1)  # оптимистическая блокировка
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _identity_fk(),
        Index("ix_ih_identity_data_namespace", "space_id", "namespace"),
    )


class FieldChangeRecord(IdentityHubBase):
    """Журнал изменений поля. Числовые строки переживают удаление аккаунта."""

    __tablename__ = "ih_field_changes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    space_id: Mapped[UUID]
    service: Mapped[str] = mapped_column(String(64))
    identity_id: Mapped[UUID]
    field: Mapped[str] = mapped_column(String)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    kind: Mapped[str] = mapped_column(String(16))
    old_num: Mapped[Decimal | None] = mapped_column(Numeric)
    new_num: Mapped[Decimal | None] = mapped_column(Numeric)
    delta: Mapped[Decimal | None] = mapped_column(Numeric)
    old_text: Mapped[str | None] = mapped_column(Text)
    new_text: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String)
    lease_id: Mapped[UUID | None]
    reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("kind IN ('initial', 'change', 'correction', 'removed')", name="kind_valid"),
        CheckConstraint(
            "(old_num IS NULL AND new_num IS NULL AND delta IS NULL) "
            "OR (old_text IS NULL AND new_text IS NULL)",
            name="value_type",
        ),
        Index("ix_ih_field_changes_identity_field", "identity_id", "field", changed_at.desc(), id.desc()),
        Index("ix_ih_field_changes_space_service_field", "space_id", "service", "field", "changed_at"),
    )


class FieldHourCoverageRecord(IdentityHubBase):
    """Час пространства, пересчитанный из журнала полей: час без строк итогов значит ноль."""

    __tablename__ = "ih_field_hour_coverage"

    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"), primary_key=True)
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FieldHourRecord(IdentityHubBase):
    """Прирост и убыль числового поля за час, пересчитанные из журнала целиком."""

    __tablename__ = "ih_field_hours"

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    service: Mapped[str] = mapped_column(String(64), primary_key=True)
    field: Mapped[str] = mapped_column(String, primary_key=True)
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    increase: Mapped[Decimal] = mapped_column(Numeric)
    decrease: Mapped[Decimal] = mapped_column(Numeric)
    changes: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("increase >= 0 AND decrease >= 0 AND changes > 0", name="totals_valid"),
        ForeignKeyConstraint(
            ["space_id", "hour"],
            ["ih_field_hour_coverage.space_id", "ih_field_hour_coverage.hour"],
            ondelete="CASCADE",
        ),
        Index("ix_ih_field_hours_space_hour", "space_id", "hour"),
    )


class FieldSampleCoverageRecord(IdentityHubBase):
    """Срез остатков сервиса на начало часа и поля, вошедшие в него."""

    __tablename__ = "ih_field_sample_coverage"

    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"), primary_key=True)
    service: Mapped[str] = mapped_column(String(64), primary_key=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source: Mapped[str] = mapped_column(String(16))
    fields: Mapped[list[str]] = mapped_column(ARRAY(String))


class FieldSampleRecord(IdentityHubBase):
    """Остаток числового поля на аккаунтах одного `standing` в момент среза."""

    __tablename__ = "ih_field_samples"

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    service: Mapped[str] = mapped_column(String(64), primary_key=True)
    field: Mapped[str] = mapped_column(String, primary_key=True)
    standing: Mapped[str] = mapped_column(String(16), primary_key=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    accounts: Mapped[int] = mapped_column(Integer)
    total: Mapped[Decimal] = mapped_column(Numeric)
    minimum: Mapped[Decimal] = mapped_column(Numeric)
    maximum: Mapped[Decimal] = mapped_column(Numeric)

    __table_args__ = (
        CheckConstraint("accounts > 0", name="accounts_positive"),
        ForeignKeyConstraint(
            ["space_id", "service", "taken_at"],
            [
                "ih_field_sample_coverage.space_id",
                "ih_field_sample_coverage.service",
                "ih_field_sample_coverage.taken_at",
            ],
            ondelete="CASCADE",
        ),
        Index("ix_ih_field_samples_coverage", "space_id", "service", "taken_at"),
    )


class VerificationRecord(IdentityHubBase):
    """Специфичные данные одной верификации аккаунта.

    factor — имя из VerificationSpec сервиса (email, phone, kyc_id, liveness...).
    Само состояние, код и метаданные сверки — в ih_region_states
    (region='verification', key=factor); здесь то, чего нет у других регионов.
    """

    __tablename__ = "ih_verifications"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    factor: Mapped[str] = mapped_column(String(64), primary_key=True)
    space_id: Mapped[UUID]

    attempts: Mapped[int] = mapped_column(Integer, default=0)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # чем подтверждено: связанная почта или номер; подтверждающий аккаунт удалён — ссылка обнуляется
    via_identity_id: Mapped[UUID | None] = mapped_column(ForeignKey("ih_identities.id", ondelete="SET NULL"))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))  # не секретное

    # секретные доказательства (номер документа и т.п.), если сервис их объявил;
    # Доказательство верификации.
    evidence_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))

    __table_args__ = (
        _identity_fk(),
        Index(
            "ix_ih_verifications_expires_at",
            "expires_at",
            postgresql_where=text("expires_at IS NOT NULL"),
        ),
        Index(
            "ix_ih_verifications_via_identity",
            "via_identity_id",
            postgresql_where=text("via_identity_id IS NOT NULL"),
        ),
    )


# ---------------------------------------------------------------- авторизация


class CredentialsRecord(IdentityHubBase):
    """Как войти: пароль, TOTP, API-ключи. Несколько записей на аккаунт — по виду и имени (0022, D-214)."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_credentials"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    identity_id: Mapped[UUID]
    space_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(64), default="default", server_default="default")
    name: Mapped[str] = mapped_column(String(128), default="default", server_default="default")
    public_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # логин, id ключа: без секрета
    lifecycle: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # срок — по времени
    value_fingerprint: Mapped[str | None] = mapped_column(String(64))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reject_code: Mapped[str | None] = mapped_column(String(64))
    login_version: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    revision: Mapped[int] = mapped_column(BigInteger, default=1, server_default=text("1"))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _identity_fk(),
        UniqueConstraint("identity_id", "kind", "name"),
        CheckConstraint("lifecycle IN ('active', 'disabled', 'revoked')", name="lifecycle_valid"),
    )


class LoginRetryRecord(IdentityHubBase):
    """Расписание и допуск пакетного входа, привязанные к версиям credentials."""

    __tablename__ = "ih_login_retry"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int]
    credentials: Mapped[dict[str, int]] = mapped_column(JSONB)

    __table_args__ = (_identity_fk(),)


class SessionRecord(IdentityHubBase):
    """Результат входа: StringSession, cookies, OAuth-токены.

    slot позволяет держать несколько авторизаций одного аккаунта.
    """

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_sessions"

    # запись сессии слота; replace отзывает прежнюю и вставляет новую — история сохраняется (0023)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    identity_id: Mapped[UUID]
    slot: Mapped[str] = mapped_column(String(64), default="default")
    space_id: Mapped[UUID]

    status: Mapped[str] = mapped_column(String(16), default=SessionStatus.ACTIVE, server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    value_fingerprint: Mapped[str | None] = mapped_column(String(64))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reject_code: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    revision: Mapped[int] = mapped_column(BigInteger, default=1, server_default=text("1"))
    written_by_fencing: Mapped[int] = mapped_column(BigInteger)  # запись отклоняется, если меньше текущего
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        _identity_fk(),
        _enum_check("status", SessionStatus),
        # история слота и индекс под FK аккаунта: частичный уникальный индекс для FK не годится
        Index("ix_ih_sessions_identity_slot", "identity_id", "slot"),
        # в слоте одна не отозванная запись
        Index(
            "uq_ih_sessions_current",
            "identity_id",
            "slot",
            unique=True,
            postgresql_where=text("status <> 'revoked'"),
        ),
        Index(
            "ix_ih_sessions_expires_at",
            "expires_at",
            postgresql_where=text("expires_at IS NOT NULL"),
        ),
    )


class ChallengeRecord(IdentityHubBase):
    """Вопрос платформы при входе, на который должен ответить человек."""

    __tablename__ = "ih_challenges"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    identity_id: Mapped[UUID]
    space_id: Mapped[UUID]

    kind: Mapped[str] = mapped_column(String(32))  # sms_code, captcha, email_confirm
    hint: Mapped[str] = mapped_column(Text)

    # Контекст и ответ открытого запроса платформы.
    context_payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    # ответ в plaintext-режиме хранится открытой строкой (sibling-DEK контекста недоступен, D-323)
    answer_payload: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        _identity_fk(),
        # не больше одного открытого вопроса на аккаунт
        Index(
            "uq_ih_challenges_open",
            "identity_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        # все вопросы аккаунта, включая закрытые: каскад при удалении аккаунта (миграция 0014)
        Index("ix_ih_challenges_identity", "identity_id", "created_at"),
        # чистка закрытых вопросов по сроку хранения (миграция 0015)
        Index("ix_ih_challenges_resolved", "resolved_at", postgresql_where=text("resolved_at IS NOT NULL")),
    )


# ---------------------------------------------------------------- аренда


class LeaseRecord(IdentityHubBase):
    """Живая аренда. PK = lease_id: строка на держателя (D-354, миграция 0049).

    Сколько строк допускает аккаунт, задаёт лимит сервиса; класс аренды фиксируется в
    `exclusive` при захвате. Строка с истёкшим expires_at места не занимает: её удаляет
    следующий захват этого аккаунта или фоновая уборка.
    """

    __tablename__ = "ih_leases"

    proxy_id: Mapped[UUID | None]
    proxy_allocation_id: Mapped[UUID | None]
    proxy_request: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))

    identity_id: Mapped[UUID]
    space_id: Mapped[UUID]

    lease_id: Mapped[UUID] = mapped_column(primary_key=True)  # публичный id = ih_lease_history.lease_id
    # выдана при лимите сервиса 1: не сосуществует ни с одной живой арендой аккаунта (D-355)
    exclusive: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    token: Mapped[UUID] = mapped_column(unique=True, default=uuid4)  # приватный: только для extend/release
    fencing: Mapped[int] = mapped_column(BigInteger)
    pool: Mapped[str] = mapped_column(String(128))  # для админки: кто и зачем держит
    holder: Mapped[str] = mapped_column(String(256))  # hostname:pid:worker
    idempotency_key: Mapped[str | None] = mapped_column(String(256))
    purpose: Mapped[str | None] = mapped_column(String(64))  # метка вида работы (N1.1)
    ref: Mapped[str | None] = mapped_column(String(256))  # ссылка на задачу держателя
    # потолок удержания (N1.2): продление не ставит expires_at позже
    hold_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    priority: Mapped[int] = mapped_column(Integer, server_default="0")
    yield_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    yield_requested_priority: Mapped[int | None] = mapped_column(Integer)

    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # индекса на expires_at/heartbeat_at нет и место на странице оставлено: heartbeat — HOT (0021)
    __table_args__ = (
        _identity_fk(),
        # подсчёт держателей аккаунта при захвате и каскад удаления аккаунта
        Index("ix_ih_leases_identity", "identity_id"),
        Index("uq_ih_leases_exclusive", "identity_id", unique=True, postgresql_where=text("exclusive")),
        # поиск живой аренды по ключу в пределах пространства; единственность даёт ih_operation_keys
        Index(
            "ix_ih_leases_idempotency",
            "space_id",
            "idempotency_key",
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )


class LeaseHistoryRecord(IdentityHubBase):
    """Одна строка на одну аренду: когда взяли, кто, сколько держал, чем закончилось.

    Строка создаётся в той же транзакции, что и запись в ih_leases,
    и закрывается при освобождении или при обнаружении истечения.
    Без FK на ih_identities: история переживает удаление аккаунта.
    """

    __tablename__ = "ih_lease_history"

    lease_id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)  # публичный id аренды
    space_id: Mapped[UUID]
    identity_id: Mapped[UUID]
    token: Mapped[UUID] = mapped_column(unique=True)  # связь с ih_leases.token
    fencing: Mapped[int] = mapped_column(BigInteger)

    pool: Mapped[str] = mapped_column(String(128))
    holder: Mapped[str] = mapped_column(String(256))
    proxy_id: Mapped[UUID | None]  # через какой прокси работали
    proxy_allocation_id: Mapped[UUID | None]
    proxy_request: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    purpose: Mapped[str | None] = mapped_column(String(64))  # метка вида работы (N1.1)
    ref: Mapped[str | None] = mapped_column(String(256))  # ссылка на задачу держателя
    # потолок удержания (N1.2): продление не ставит expires_at позже
    hold_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    priority: Mapped[int] = mapped_column(Integer, server_default="0")

    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration: Mapped[timedelta | None] = mapped_column(
        Interval, Computed("released_at - acquired_at", persisted=True)
    )
    end_reason: Mapped[str | None] = mapped_column(String(16))

    # счётчики копятся в памяти воркера и сбрасываются вместе с heartbeat
    operations: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # {"resolve": 12}
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("lease_id", "space_id", "identity_id", name="uq_ih_lease_history_owner_scope"),
        CheckConstraint(
            "end_reason IS NULL OR end_reason IN (" + ", ".join(f"'{r.value}'" for r in LeaseEndReason) + ")",
            name="end_reason_valid",
        ),
        Index("ix_ih_lease_history_identity", "identity_id", "acquired_at"),
        Index(
            "ix_ih_lease_history_proxy_allocation",
            "proxy_allocation_id",
            "space_id",
            postgresql_where=text("proxy_allocation_id IS NOT NULL"),
        ),
        Index("ix_ih_lease_history_space_acquired", "space_id", "acquired_at"),
        Index("ix_ih_lease_history_space_released", "space_id", "released_at"),
        Index("ix_ih_lease_history_space_holder_acquired", "space_id", "holder", "acquired_at"),
        # чистильщик истёкших аренд идёт от открытой истории своего пространства (миграция 0011)
        Index(
            "ix_ih_lease_history_open_space",
            "space_id",
            "lease_id",
            postgresql_where=text("released_at IS NULL"),
        ),
    )


class LeaseLogRecord(IdentityHubBase):
    """Журнал аренды в Postgres — опциональный sink для важных, негромких записей.

    Основной поток логов идёт в обычный logging/structlog с lease_id в контексте.
    Сюда попадает только то, что прошло фильтр sink'а (уровень, лимит строк на аренду).
    Пишется пачками: буфер в памяти сбрасывается на heartbeat и release.
    """

    __tablename__ = "ih_lease_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    lease_id: Mapped[UUID]
    identity_id: Mapped[UUID]
    space_id: Mapped[UUID]
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # время на воркере
    level: Mapped[int] = mapped_column(Integer)  # logging.INFO = 20
    message: Mapped[str] = mapped_column(Text)
    fields: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        Index("ix_ih_lease_logs_lease", "lease_id", "id"),
        Index("ix_ih_lease_logs_identity_ts", "identity_id", "ts"),
        Index("ix_ih_lease_logs_ts", "ts"),  # для чистки по сроку хранения
    )


# ---------------------------------------------------------------- квоты и операции


class QuotaUsageRecord(IdentityHubBase):
    """Счётчик фиксированного окна. window_seconds в ключе, потому что у одного
    вида операции может быть несколько правил (в час и в сутки).

    Pacing использует ту же таблицу с kind = '__pacing__'.
    """

    __tablename__ = "ih_quota_usage"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_seconds: Mapped[int] = mapped_column(Integer, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    space_id: Mapped[UUID]
    used: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        _identity_fk(),
        # чистка завершившихся окон: отдельно по каждому размеру окна (миграция 0015)
        Index("ix_ih_quota_usage_window", "window_seconds", "window_start"),
    )


class ThrottleStateRecord(IdentityHubBase):
    """Сохранённый theoretical arrival time GCRA для аккаунта и имени лимита."""

    __tablename__ = "ih_throttle_state"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    space_id: Mapped[UUID]
    tat: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (_identity_fk(),)


class ThrottleRecoveryRecord(IdentityHubBase):
    """Последнее нечистое завершение эксклюзивной аренды для GCRA."""

    __tablename__ = "ih_throttle_recovery"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (_identity_fk(),)


class OperationKeyRecord(IdentityHubBase):
    """Ключи идемпотентности (IMP-03): повтор команды с тем же ключом не выполняет её дважды.

    `namespace` — пространство и семейство команд (`<space_id>:operation`); ключ уникален в нём.
    """

    __tablename__ = "ih_operation_keys"

    namespace: Mapped[str] = mapped_column(String(128), primary_key=True)
    key: Mapped[str] = mapped_column(String(256), primary_key=True)
    # аккаунт последней попытки; без FK: ключ переживает удаление аккаунта до expires_at (D-153)
    identity_id: Mapped[UUID | None]
    space_id: Mapped[UUID]
    operation: Mapped[str] = mapped_column(String(64))
    fingerprint_version: Mapped[int] = mapped_column(SmallInteger)  # 0 — запись до протокола
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(String(32))  # None — выполняется или исход неизвестен
    result_type: Mapped[str | None] = mapped_column(String(64))
    result_version: Mapped[int | None] = mapped_column(SmallInteger)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_ih_operation_keys_expires_at", "expires_at"),)  # чистка истёкших ключей


class ProviderOperationRecord(IdentityHubBase):
    """Durable claim/call/apply state for login, refresh and probe adapters."""

    __tablename__ = "ih_provider_operations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID]
    identity_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16), default="pending", server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    claim_id: Mapped[UUID | None]
    claim_token: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    claimed_by: Mapped[str | None] = mapped_column(String(256))
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(BigInteger, default=1, server_default=text("1"))  # 0024, D-220
    request_key: Mapped[str | None] = mapped_column(String(160))  # 0040, AR3.3

    __table_args__ = (
        _identity_fk(),
        CheckConstraint("attempt >= 0 AND claim_token >= 0", name="counters_nonnegative"),
        CheckConstraint(
            "state IN ('pending', 'running', 'retryable', 'succeeded', 'failed', 'cancelled')",
            name="state_valid",
        ),
        Index(
            "ix_ih_provider_operations_claim",
            "space_id",
            "available_at",
            postgresql_where=text("state IN ('pending', 'retryable')"),
        ),
        Index("ix_ih_provider_operations_identity", "identity_id", "created_at"),
        # одна живая операция вида на аккаунт: параллельные пробы и входы не запускаются (0032, D-223)
        Index(
            "uq_ih_provider_operations_live",
            "identity_id",
            "kind",
            unique=True,
            postgresql_where=text("state IN ('pending', 'running')"),
        ),
        # один логический запрос (аккаунт, вид, ключ) - одна живая или успешная операция (0040, AR3.3)
        Index(
            "uq_ih_provider_operations_request",
            "identity_id",
            "kind",
            "request_key",
            unique=True,
            postgresql_where=text("request_key IS NOT NULL AND state IN ('pending', 'running', 'succeeded')"),
        ),
        Index(
            "ix_ih_provider_operations_stale",
            "claim_expires_at",
            postgresql_where=text("state = 'running'"),
        ),
        Index(
            "ix_ih_provider_operations_finished",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
    )


# ---------------------------------------------------------------- прокси


class ProxyRecord(IdentityHubBase):
    """Прокси. host/port открыто (для админки и дедупликации),
    логин и пароль — в payload."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_proxies"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="RESTRICT"))
    pool: Mapped[str] = mapped_column(String(128))  # residential-ua, datacenter-de
    scheme: Mapped[str] = mapped_column(String(16))  # socks5, http, mtproxy
    host: Mapped[str] = mapped_column(String(256))
    port: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))  # SHA-256 канонического адреса и логина
    # ключ кольца отпечатков; NULL — SHA-256 без ключа до 0018, до пересчёта

    status: Mapped[str] = mapped_column(String(16), default=ProxyStatus.ALIVE)
    error_score: Mapped[float] = mapped_column(Float, default=0.0)
    fail_streak: Mapped[int] = mapped_column(Integer, default=0)  # для экспоненциального бэкоффа
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # синхронизация здоровья прокси (тот же принцип, что у регионов аккаунта)
    status_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status_source: Mapped[str] = mapped_column(String(16), default=ChangeSource.COMMAND)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pinned_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_observation: Mapped[str | None] = mapped_column(
        String(16)
    )  # confirm_leaving (D-116, миграция 0003)
    # намерение оператора, отдельное от здоровья: выключенный прокси не выдаётся (D-224, 0025)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    disabled_reason: Mapped[str | None] = mapped_column(Text)
    disabled_by: Mapped[str | None] = mapped_column(String(128))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_identities: Mapped[int | None]
    kind: Mapped[str | None] = mapped_column(String(16))
    country: Mapped[str | None] = mapped_column(String(2))
    country_source: Mapped[str | None] = mapped_column(String(16))
    down_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resting_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bound_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )  # D-117, миграция 0004
    reserved_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    draining_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("space_id", "fingerprint", name="uq_ih_proxies_space_fingerprint"),
        UniqueConstraint("id", "space_id", name="uq_ih_proxies_id_space"),
        _enum_check("status", ProxyStatus),
        CheckConstraint("bound_count >= 0", name="bound_count_nonnegative"),
        CheckConstraint("reserved_count >= 0", name="reserved_count_nonnegative"),
        CheckConstraint("draining_count >= 0", name="draining_count_nonnegative"),
        CheckConstraint("max_identities >= 1", name="max_identities_positive"),
        CheckConstraint("port BETWEEN 1 AND 65535", name="port_valid"),
        CheckConstraint("kind IN ('residential', 'mobile', 'datacenter')", name="kind_valid"),
        CheckConstraint("country ~ '^[A-Z]{2}$'", name="country_format"),
        CheckConstraint("country_source IN ('manual', 'exit_ip', 'proxy_ip')", name="country_source_valid"),
        CheckConstraint("(country IS NULL) = (country_source IS NULL)", name="country_source_pair"),
        Index("ix_ih_proxies_space_country", "space_id", "country", "created_at", "id"),
        Index("ix_ih_proxies_space_kind", "space_id", "kind", "created_at", "id"),
        Index("ix_ih_proxies_space_status", "space_id", "status", "created_at", "id"),
        Index("ix_ih_proxies_pick", "space_id", "pool", "status"),
        Index("ix_ih_proxies_space_id", "space_id", "id"),
        Index("ix_ih_proxies_host", "host", postgresql_using="gin", postgresql_ops={"host": "gin_trgm_ops"}),
    )


class ProxyGroupRecord(IdentityHubBase):
    """Общий режим допуска группы для всех процессов и способов назначения."""

    __tablename__ = "ih_proxy_groups"

    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    capacity_accounting: Mapped[str] = mapped_column(
        String(16), default="bindings", server_default="bindings"
    )
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    title: Mapped[str] = mapped_column(String(200))
    access: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    provider_url: Mapped[str | None] = mapped_column(Text)
    default_kind: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("default_kind IN ('residential', 'mobile', 'datacenter')", name="default_kind_valid"),
        CheckConstraint("capacity_accounting IN ('bindings', 'allocations')", name="accounting_valid"),
        CheckConstraint("revision > 0", name="revision_positive"),
    )


class ServiceProxyPolicyRecord(IdentityHubBase):
    """Настройки прокси сервиса, общие для всех пространств."""

    __tablename__ = "ih_service_proxy_policies"

    service: Mapped[str] = mapped_column(ForeignKey("ih_services.name", ondelete="CASCADE"), primary_key=True)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB)
    revision: Mapped[int]
    updated_by: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("jsonb_typeof(settings) = 'object'", name="settings_object"),
    )


class ServiceViewRecord(IdentityHubBase):
    """Вид списка аккаунтов сервиса, общий для всех пространств: общий (owner NULL) и личные."""

    __tablename__ = "ih_service_views"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    service: Mapped[str] = mapped_column(ForeignKey("ih_services.name", ondelete="CASCADE"))
    owner: Mapped[str | None] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    revision: Mapped[int]
    updated_by: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # NULLS NOT DISTINCT есть только с PostgreSQL 15, библиотека поддерживает 14.
        Index("uq_ih_service_views_shared", "service", unique=True, postgresql_where=text("owner IS NULL")),
        Index(
            "uq_ih_service_views_owner",
            "service",
            "owner",
            unique=True,
            postgresql_where=text("owner IS NOT NULL"),
        ),
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="config_object"),
    )


class ProxyAllocationRecord(IdentityHubBase):
    """Временное либо постоянное назначение; срок использования принадлежит lease."""

    __tablename__ = "ih_proxy_allocations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID]
    identity_id: Mapped[UUID]
    proxy_id: Mapped[UUID]
    active_identity_id: Mapped[UUID | None] = mapped_column(
        Computed(
            "CASE WHEN state::text <> 'released'::text THEN identity_id ELSE NULL::uuid END", persisted=True
        )
    )
    active_proxy_id: Mapped[UUID | None] = mapped_column(
        Computed(
            "CASE WHEN state::text <> 'released'::text THEN proxy_id ELSE NULL::uuid END", persisted=True
        )
    )
    state: Mapped[str] = mapped_column(String(16))
    owner_lease_id: Mapped[UUID | None]
    policy: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    expected_binding_id: Mapped[UUID | None]
    expected_proxy_id: Mapped[UUID | None]
    policy_fingerprint: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        ForeignKeyConstraint(["space_id"], ["ih_spaces.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["active_identity_id", "space_id"],
            ["ih_identities.id", "ih_identities.space_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["active_proxy_id", "space_id"], ["ih_proxies.id", "ih_proxies.space_id"], ondelete="RESTRICT"
        ),
        UniqueConstraint("id", "space_id", "identity_id", "proxy_id", name="uq_ih_proxy_allocations_scope"),
        ForeignKeyConstraint(
            ["owner_lease_id", "space_id", "identity_id"],
            ["ih_lease_history.lease_id", "ih_lease_history.space_id", "ih_lease_history.identity_id"],
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("state <> 'reserved' OR owner_lease_id IS NOT NULL", name="reserved_owner_required"),
        CheckConstraint("state IN ('reserved', 'bound', 'draining', 'released')", name="state_valid"),
        CheckConstraint("(state = 'released') = (ended_at IS NOT NULL)", name="ended_at_valid"),
        Index(
            "uq_ih_proxy_allocations_active_pair",
            "space_id",
            "identity_id",
            "proxy_id",
            unique=True,
            postgresql_where=text("state <> 'released'"),
        ),
        Index("ix_ih_proxy_allocations_proxy", "proxy_id", "space_id", "state"),
        Index("ix_ih_proxy_allocations_owner", "owner_lease_id", "space_id"),
        Index("ix_ih_proxy_allocations_identity", "identity_id", "space_id"),
        Index("ix_ih_proxy_allocations_space", "space_id"),
        Index(
            "ix_ih_proxy_allocations_pending",
            "space_id",
            "id",
            postgresql_where=text("state IN ('reserved', 'draining')"),
        ),
        Index(
            "ix_ih_proxy_allocations_released",
            "space_id",
            "ended_at",
            "id",
            postgresql_where=text("state = 'released'"),
        ),
        Index(
            "ix_ih_proxy_allocations_active_identity_id",
            "active_identity_id",
            "space_id",
            postgresql_where=text("active_identity_id IS NOT NULL"),
        ),
        Index(
            "ix_ih_proxy_allocations_active_proxy_id",
            "active_proxy_id",
            "space_id",
            postgresql_where=text("active_proxy_id IS NOT NULL"),
        ),
    )


class BindingRecord(IdentityHubBase):
    """Постоянная пара аккаунт ↔ прокси (sticky)."""

    __tablename__ = "ih_bindings"

    identity_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    proxy_id: Mapped[UUID]
    allocation_id: Mapped[UUID | None]
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _identity_fk(),
        ForeignKeyConstraint(
            ["allocation_id", "space_id", "identity_id", "proxy_id"],
            [
                "ih_proxy_allocations.id",
                "ih_proxy_allocations.space_id",
                "ih_proxy_allocations.identity_id",
                "ih_proxy_allocations.proxy_id",
            ],
            ondelete="RESTRICT",
        ),
        # прокси из того же пространства, что и аккаунт
        ForeignKeyConstraint(
            ["proxy_id", "space_id"],
            ["ih_proxies.id", "ih_proxies.space_id"],
            ondelete="RESTRICT",
        ),
        Index("ix_ih_bindings_proxy_id", "proxy_id"),  # загрузка прокси
        Index("ix_ih_bindings_allocation_id", "allocation_id"),
    )


# ---------------------------------------------------------------- события


class EventRecord(IdentityHubBase):
    """Журнал событий = transactional outbox.

    Пишется в той же транзакции, что и изменение. Потребители читают по курсору
    (tx_id, id) и только ниже горизонта видимости pg_snapshot_xmin, чтобы не
    пропустить события транзакций, закоммиченных позже с меньшим id.
    """

    __tablename__ = "ih_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[UUID] = mapped_column(unique=True, default=new_id)  # ключ идемпотентности получателей
    tx_id: Mapped[str] = mapped_column(XID8, server_default=text("pg_current_xact_id()"))

    type: Mapped[str] = mapped_column(String(64))  # identity.standing.changed
    severity: Mapped[str] = mapped_column(String(16), default=Severity.INFO)
    space_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ih_spaces.id", ondelete="CASCADE"), nullable=True
    )
    service: Mapped[str | None] = mapped_column(String(64))
    identity_id: Mapped[UUID | None]  # без FK: журнал переживает удаление
    proxy_id: Mapped[UUID | None]
    lease_id: Mapped[UUID | None]
    sequence: Mapped[int | None] = mapped_column(BigInteger)  # event_seq аккаунта на момент события
    revision: Mapped[int | None] = mapped_column(BigInteger)  # ревизия аккаунта после команды (0017)
    actor: Mapped[str] = mapped_column(String(256))  # воркер, пользователь админки, platform
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))  # без секретов
    external: Mapped[bool] = mapped_column(default=True)  # False — только журнал (lease.*, operation.*)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _enum_check("severity", Severity),
        Index("ix_ih_events_cursor", "tx_id", "id", postgresql_where=text("external")),
        Index("ix_ih_events_identity", "identity_id", "occurred_at"),
        Index("ix_ih_events_identity_type_occurred", "identity_id", "type", "occurred_at"),
        Index("ix_ih_events_space_occurred", "space_id", "occurred_at"),
        Index("ix_ih_events_type", "space_id", "type", "occurred_at"),
    )


class EventCursorRecord(IdentityHubBase):
    """Позиция потребителя в журнале. Один активный экземпляр на потребителя
    обеспечивается блокировкой строки (FOR UPDATE SKIP LOCKED) на время пачки."""

    __tablename__ = "ih_event_cursors"

    consumer: Mapped[str] = mapped_column(
        String(128), primary_key=True
    )  # webhooks, notifications, callbacks:<name>
    last_tx_id: Mapped[str] = mapped_column(XID8, server_default=text("'0'::xid8"))
    last_id: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_ih_event_cursors_position", "last_tx_id", "last_id"),)


class StatsRollupRecord(IdentityHubBase):
    """Absolute event aggregates; unique keys make dispatcher retries idempotent."""

    __tablename__ = "ih_stats_rollup"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"))
    service: Mapped[str] = mapped_column(String(64), default="", server_default=text("''"))
    metric: Mapped[str] = mapped_column(String(128))
    dims: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    bucket_size: Mapped[str] = mapped_column(String(2))
    value: Mapped[float] = mapped_column(Float, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint("bucket_size IN ('1m', '1h', '1d')", name="bucket_size_valid"),
        UniqueConstraint(
            "space_id",
            "service",
            "metric",
            "dims",
            "bucket_start",
            "bucket_size",
            name="uq_ih_stats_rollup_key",
        ),
        Index(
            "ix_ih_stats_rollup_series",
            "space_id",
            "metric",
            "bucket_size",
            "bucket_start",
        ),
        Index(
            "ix_ih_stats_rollup_minute_retention",
            "bucket_start",
            postgresql_where=text("bucket_size = '1m'"),
        ),
        Index(
            "ix_ih_stats_rollup_coarse_retention",
            "bucket_size",
            "bucket_start",
            postgresql_where=text("bucket_size IN ('1h', '1d')"),
        ),
    )


class StatsMetricBatchRecord(IdentityHubBase):
    """Exactly-once receipt for one process-local buffered MetricsHook flush."""

    __tablename__ = "ih_stats_metric_batches"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_ih_stats_metric_batches_created_at", "created_at"),)


class StateSnapshotCoverageRecord(IdentityHubBase):
    """One explicit coverage marker per space/hour, including empty spaces."""

    __tablename__ = "ih_state_snapshot_coverage"

    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"), primary_key=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source: Mapped[str] = mapped_column(String(16))
    complete: Mapped[bool] = mapped_column(default=True, server_default=text("true"))


class StateSnapshotRecord(IdentityHubBase):
    """Count for one service/region/state in an explicitly covered hour."""

    __tablename__ = "ih_state_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    space_id: Mapped[UUID]
    service: Mapped[str] = mapped_column(String(64))
    region: Mapped[str] = mapped_column(String(192))
    state: Mapped[str] = mapped_column(String(64))
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("count >= 0", name="count_nonnegative"),
        ForeignKeyConstraint(
            ["space_id", "taken_at"],
            ["ih_state_snapshot_coverage.space_id", "ih_state_snapshot_coverage.taken_at"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "space_id",
            "service",
            "region",
            "state",
            "taken_at",
            name="uq_ih_state_snapshots_key",
        ),
        Index(
            "ix_ih_state_snapshots_series",
            "space_id",
            "region",
            "taken_at",
        ),
    )


# ---------------------------------------------------------------- исходящие вебхуки


class WebhookEndpointRecord(IdentityHubBase):
    """Получатель событий. Секрет подписи HMAC — в payload."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_webhook_endpoints"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    event_types: Mapped[list[str]] = mapped_column(ARRAY(String(64)))  # поддерживает маски: pool.capacity.*
    filter: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # service, labels
    min_severity: Mapped[str] = mapped_column(String(16), default=Severity.INFO)

    enabled: Mapped[bool] = mapped_column(default=True)
    disabled_reason: Mapped[str | None] = mapped_column(Text)
    failure_streak: Mapped[int] = mapped_column(Integer, default=0)
    # порядок доставок внутри потока одного аккаунта (IMP-21, D-328, миграция 0039)
    ordered: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _enum_check("min_severity", Severity),
        Index("ix_ih_webhook_endpoints_space_id", "space_id"),
    )


class WebhookDeliveryRecord(IdentityHubBase):
    """Одна доставка одного события одному endpoint'у, с ретраями."""

    __tablename__ = "ih_webhook_deliveries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    endpoint_id: Mapped[UUID] = mapped_column(ForeignKey("ih_webhook_endpoints.id", ondelete="CASCADE"))
    event_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(String(16), default=DeliveryStatus.PENDING)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    response_code: Mapped[int | None] = mapped_column(Integer)
    response_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # поток ресурса для ordered-доставки: аккаунт события и его ревизия (D-328); иначе NULL
    resource_key: Mapped[str | None] = mapped_column(String(64))
    resource_revision: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        UniqueConstraint("endpoint_id", "event_id", name="uq_ih_webhook_deliveries_endpoint_event"),
        # выборка ordered: предыдущая незавершённая доставка того же потока
        Index(
            "ix_ih_webhook_deliveries_order",
            "endpoint_id",
            "resource_key",
            "resource_revision",
            "id",
            postgresql_where=text("status <> 'succeeded' AND resource_key IS NOT NULL"),
        ),
        _enum_check("status", DeliveryStatus),
        Index(
            "ix_ih_webhook_deliveries_due",
            "next_attempt_at",
            postgresql_where=text("status IN ('pending', 'failed')"),
        ),
        Index("ix_ih_webhook_deliveries_created_at", "created_at"),  # чистка по сроку хранения
        Index("ix_ih_webhook_deliveries_event_id", "event_id"),  # доставки удаляемых событий
    )


# ---------------------------------------------------------------- уведомления (Telegram)


class NotificationChannelRecord(IdentityHubBase):
    """Канал доставки уведомлений. v1: только Telegram-бот; токен — в payload."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    __tablename__ = "ih_notification_channels"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32), default="telegram")
    title: Mapped[str] = mapped_column(String(200))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)  # {"chat_id": -100..., "thread_id": 12}
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # пауза после 429: до этого момента уведомления канала не захватываются (миграция 0012)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind IN ('telegram')", name="kind_valid"),
        Index("ix_ih_notification_channels_space_id", "space_id"),
    )


class NotificationRuleRecord(IdentityHubBase):
    """Правило маршрутизации событий в канал. Редактируется из админки."""

    __tablename__ = "ih_notification_rules"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=new_id)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("ih_spaces.id", ondelete="CASCADE"))
    channel_id: Mapped[UUID] = mapped_column(ForeignKey("ih_notification_channels.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(default=True)

    event_types: Mapped[list[str]] = mapped_column(ARRAY(String(64)))
    min_severity: Mapped[str] = mapped_column(String(16), default=Severity.WARNING)
    # декларативный фильтр, без кода: {"service": ["telegram"], "data.to": ["frozen", "banned"],
    #                                   "labels": {"farm": "3"}}
    filter: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    digest_seconds: Mapped[int | None] = mapped_column(Integer)  # None — сразу, иначе окно сводки
    template: Mapped[str | None] = mapped_column(Text)  # None — шаблон по умолчанию для типа

    created_by: Mapped[str] = mapped_column(String(256))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        _enum_check("min_severity", Severity),
        CheckConstraint("digest_seconds IS NULL OR digest_seconds BETWEEN 10 AND 86400", name="digest_range"),
        Index("ix_ih_notification_rules_space", "space_id"),
        Index("ix_ih_notification_rules_channel_id", "channel_id"),
    )


class NotificationRecord(IdentityHubBase):
    """Исходящее уведомление. Для дайджеста — копит события до scheduled_at."""

    __tablename__ = "ih_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    rule_id: Mapped[UUID] = mapped_column(ForeignKey("ih_notification_rules.id", ondelete="CASCADE"))
    channel_id: Mapped[UUID] = mapped_column(ForeignKey("ih_notification_channels.id", ondelete="CASCADE"))
    digest_key: Mapped[str | None] = mapped_column(String(128))  # rule_id + начало окна
    event_ids: Mapped[list[UUID]] = mapped_column(ARRAY(PGUUID(as_uuid=True)))
    status: Mapped[str] = mapped_column(String(16), default=DeliveryStatus.PENDING)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # когда отправлять
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        # `paused` бывает только у доставок вебхуков: канал уведомлений ставится на паузу целиком
        CheckConstraint("status IN ('pending', 'succeeded', 'failed', 'dead')", name="status_valid"),
        Index("ix_ih_notifications_rule_id", "rule_id"),
        Index("ix_ih_notifications_channel_id", "channel_id"),
        # чистка по сроку хранения: отправленные — от sent_at, остальные — от scheduled_at
        Index("ix_ih_notifications_retention", text("(COALESCE(sent_at, scheduled_at))")),
        # одно открытое окно дайджеста на правило
        Index(
            "uq_ih_notifications_open_digest",
            "digest_key",
            unique=True,
            postgresql_where=text("digest_key IS NOT NULL AND status = 'pending'"),
        ),
        Index(
            "ix_ih_notifications_due",
            "scheduled_at",
            postgresql_where=text("status IN ('pending', 'failed')"),
        ),
        # без дайджеста: одно уведомление на (правило, событие) — повтор пачки не даёт дубль (0012)
        Index(
            "uq_ih_notifications_rule_event",
            "rule_id",
            text("(event_ids[1])"),
            unique=True,
            postgresql_where=text("digest_key IS NULL"),
        ),
    )
