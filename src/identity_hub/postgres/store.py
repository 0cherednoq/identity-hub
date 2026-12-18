"""PostgreSQL-реализация хранилища. Весь SQL библиотеки живёт здесь (D-008).

Правила (ТЗ §7, §8):
- своя транзакция — `sessionmaker()` + `begin()`; сессия пользователя — только `begin_nested()` (T-1);
- `set_config('ih.space', slug, true)` в начале каждой транзакции (T-3);
- таблицы — только Core-конструкции с `schema_translate_map` (D-013), без text() с именами таблиц.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    Interval,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    and_,
    any_,
    case,
    delete,
    exists,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy import column as sa_column
from sqlalchemy import values as sa_values
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.engine import Result, RowMapping
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import ColumnElement, Executable, Select
from sqlalchemy.sql.base import ColumnCollection
from sqlalchemy.sql.selectable import FromClause

from identity_hub._ids import new_id
from identity_hub.domain.account_status import BLOCKED_STANDING
from identity_hub.domain.field_aggregate import (
    GROUP_LIMIT,
    SYSTEM_GROUP_COLUMNS,
    AggregateGroup,
    AggregateSpec,
    FieldAggregate,
    enum_group_choices,
    measure_result,
)
from identity_hub.domain.field_series import FieldBalance, FieldHourTotals
from identity_hub.domain.fields import FieldInfo, FieldKind
from identity_hub.domain.idempotency import FINGERPRINT_VERSION, LEGACY_FINGERPRINT_VERSION
from identity_hub.domain.profile_query import (
    DATE_PATTERN,
    DATETIME_PATTERN,
    DECIMAL_PATTERN,
    NUMERIC_FRACTION_DIGITS,
    NUMERIC_INTEGER_DIGITS,
    NUMERIC_KINDS,
    OFFSET_PATTERN,
    ProfileCondition,
    ProfileEquality,
    ProfileSort,
)
from identity_hub.domain.provider_operations import CLAIMABLE as CLAIMABLE_OPERATIONS
from identity_hub.domain.provider_operations import TERMINAL as TERMINAL_OPERATIONS
from identity_hub.domain.provider_operations import resolve_outcome, resolve_recovery
from identity_hub.domain.region_specs import AVAILABILITY, STANDING
from identity_hub.domain.regions import RegionState
from identity_hub.enums import (
    AccountStatus,
    AuthState,
    Availability,
    ChangeSource,
    DeliveryStatus,
    LeaseEndReason,
    LeaseUnavailableReason,
    Lifecycle,
    ProxyStatus,
    SessionStatus,
    Severity,
    VerificationState,
)
from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    ConsumerCursorExpired,
    DatabaseBusy,
    IdempotencyConflict,
    IdentityHubError,
    LeaseOwnershipLost,
    LeaseUnavailable,
    NotFound,
    RevisionConflict,
    SpaceMismatch,
    StorageError,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import Event, EventDraft
from identity_hub.postgres import schema_options
from identity_hub.postgres.migrate import SCHEMA_COMPATIBLE, SCHEMA_HEAD, VERSION_TABLE
from identity_hub.postgres.models import (
    XID8,
    AcceptanceRecord,
    BindingRecord,
    ChallengeRecord,
    CredentialsRecord,
    EventCursorRecord,
    EventRecord,
    FieldChangeRecord,
    FieldHourCoverageRecord,
    FieldHourRecord,
    FieldSampleCoverageRecord,
    FieldSampleRecord,
    IdentityDataRecord,
    IdentityLinkRecord,
    IdentityRecord,
    ImportItemRecord,
    ImportRunRecord,
    LeaseHistoryRecord,
    LeaseLogRecord,
    LeaseRecord,
    LoginRetryRecord,
    NotificationChannelRecord,
    NotificationRecord,
    NotificationRuleRecord,
    OperationKeyRecord,
    ProviderOperationRecord,
    ProxyAllocationRecord,
    ProxyGroupRecord,
    ProxyRecord,
    QuotaUsageRecord,
    RegionStateRecord,
    ServiceProxyPolicyRecord,
    ServiceRecord,
    ServiceViewRecord,
    SessionRecord,
    SpaceRecord,
    StateSnapshotCoverageRecord,
    StateSnapshotRecord,
    StatsMetricBatchRecord,
    StatsRollupRecord,
    ThrottleRecoveryRecord,
    ThrottleStateRecord,
    VerificationRecord,
    WebhookDeliveryRecord,
    WebhookEndpointRecord,
)
from identity_hub.proxy_allocator import (
    close_lease_use,
    close_reclaimed_use,
    lock_identity_proxy_rows,
    reconcile_counters,
    require_legacy,
    validate_proxy_change,
)
from identity_hub.rollups import BucketSize, RollupDelta, RollupKey, RollupRow
from identity_hub.snapshots import StateSnapshotFrame, StateSnapshotRow
from identity_hub.state import DEFAULT_SLOT
from identity_hub.store.base import (
    NO_LEASE_OPTIONS,
    NOTIFY_CHANNEL,
    PICK_DEMOTE_CHUNK,
    UNCLEAN_LEASE_ENDS,
    AcceptanceRow,
    AccessCredentialPageRow,
    AttentionChallengeRow,
    AttentionIdentityRow,
    CandidateQuery,
    ChallengeRow,
    ChargeOutcome,
    CredentialMetadataRow,
    CredentialRow,
    DataRow,
    DeliveryEnqueue,
    DoctorIssue,
    EventReadFilter,
    EventReadRow,
    FieldChangeRow,
    IdempotencyClaim,
    IdempotencyRequest,
    IdentityFieldChange,
    IdentityRow,
    ImportItemResult,
    ImportItemRow,
    ImportRunRow,
    LeaseCounters,
    LeaseFence,
    LeaseHistoryRow,
    LeaseLogRow,
    LeaseOptions,
    LeasePoolRow,
    LeaseReadRow,
    LeaseRenewal,
    LeaseRow,
    LeaseStatsRow,
    LinkRow,
    LoginRetryRow,
    MetricsSnapshot,
    NewCredentialRow,
    NewIdentity,
    NewIdentityRows,
    NewImportItem,
    NewImportRun,
    NewNotificationChannel,
    NewNotificationRule,
    NewProxy,
    NewSessionRow,
    NewWebhookEndpoint,
    NotificationAttempt,
    NotificationChannelRow,
    NotificationChannelSecretRow,
    NotificationDeliveryReadRow,
    NotificationEnqueue,
    NotificationRuleRow,
    NotificationTargetRow,
    OperationSnapshot,
    OverviewRequirementRow,
    OverviewServiceRow,
    OverviewSnapshot,
    ProviderClaim,
    ProviderOperationRow,
    ProxyAllocationRow,
    ProxyBindingHistoryRow,
    ProxyBindingRow,
    ProxyBoundIdentityRow,
    ProxyDownBindingRow,
    ProxyGroupRow,
    ProxyPoolCapacityRow,
    ProxyReadRow,
    ProxyRow,
    ProxySelection,
    QuotaCharge,
    QuotaWindow,
    RuntimeServiceRow,
    SearchFilter,
    ServiceProxyPolicyRow,
    ServiceRow,
    ServiceViewRow,
    SessionAccessRow,
    SessionHistoryRow,
    SessionMetadataRow,
    SessionWrite,
    SpaceRef,
    Store,
    StoreTx,
    VerificationRow,
    WebhookAttempt,
    WebhookDeliveryRow,
    WebhookEndpointReadRow,
    WebhookEndpointRow,
    YieldRequest,
    expiry_reason,
)
from identity_hub.store.facets import REGION_COLUMNS, FacetFilters

__all__ = ["NOTIFY_CHANNEL", "PgStore", "PgTx"]

_CURSOR_TX_END = 2**63 - 1
# Свободные места прокси без общего предела в сумме свободных мест группы.
_UNLIMITED_SLOTS = 1_000_000_000

IDENTITIES = cast(Table, IdentityRecord.__table__)
IMPORT_RUNS = cast(Table, ImportRunRecord.__table__)
IMPORT_ITEMS = cast(Table, ImportItemRecord.__table__)
REGION_STATES = cast(Table, RegionStateRecord.__table__)
LOGIN_RETRIES = cast(Table, LoginRetryRecord.__table__)
CREDENTIALS = cast(Table, CredentialsRecord.__table__)
SESSIONS = cast(Table, SessionRecord.__table__)
LINKS = cast(Table, IdentityLinkRecord.__table__)
DATA = cast(Table, IdentityDataRecord.__table__)
FIELD_CHANGES = cast(Table, FieldChangeRecord.__table__)
FIELD_HOURS = cast(Table, FieldHourRecord.__table__)
FIELD_HOUR_COVERAGE = cast(Table, FieldHourCoverageRecord.__table__)
FIELD_SAMPLES = cast(Table, FieldSampleRecord.__table__)
FIELD_SAMPLE_COVERAGE = cast(Table, FieldSampleCoverageRecord.__table__)
LEASES = cast(Table, LeaseRecord.__table__)
HISTORY = cast(Table, LeaseHistoryRecord.__table__)
LEASE_LOGS = cast(Table, LeaseLogRecord.__table__)
QUOTAS = cast(Table, QuotaUsageRecord.__table__)
THROTTLES = cast(Table, ThrottleStateRecord.__table__)
THROTTLE_RECOVERY = cast(Table, ThrottleRecoveryRecord.__table__)
OPERATION_KEYS = cast(Table, OperationKeyRecord.__table__)
PROVIDER_OPERATIONS = cast(Table, ProviderOperationRecord.__table__)
PROXIES = cast(Table, ProxyRecord.__table__)
BINDINGS = cast(Table, BindingRecord.__table__)
PROXY_GROUPS = cast(Table, ProxyGroupRecord.__table__)
SERVICE_PROXY_POLICIES = cast(Table, ServiceProxyPolicyRecord.__table__)
SERVICE_VIEWS = cast(Table, ServiceViewRecord.__table__)
PROXY_ALLOCATIONS = cast(Table, ProxyAllocationRecord.__table__)
CHALLENGES = cast(Table, ChallengeRecord.__table__)
VERIFICATIONS = cast(Table, VerificationRecord.__table__)
EVENTS = cast(Table, EventRecord.__table__)
CURSORS = cast(Table, EventCursorRecord.__table__)
ROLLUPS = cast(Table, StatsRollupRecord.__table__)
METRIC_BATCHES = cast(Table, StatsMetricBatchRecord.__table__)
STATE_SNAPSHOTS = cast(Table, StateSnapshotRecord.__table__)
SNAPSHOT_COVERAGE = cast(Table, StateSnapshotCoverageRecord.__table__)
SPACES = cast(Table, SpaceRecord.__table__)
WEBHOOK_ENDPOINTS = cast(Table, WebhookEndpointRecord.__table__)
WEBHOOK_DELIVERIES = cast(Table, WebhookDeliveryRecord.__table__)
LISTEN_PROBE_TIMEOUT = 5.0  # секунд ждать пробное уведомление при подписке LISTEN
_logger = logging.getLogger("identity_hub")
DOCTOR_PAGE = 1000  # аккаунтов на одну транзакцию doctor
_OPEN_DELIVERY = (DeliveryStatus.PENDING, DeliveryStatus.FAILED)
# результат попытки принимается и у доставки, поставленной на паузу после захвата
_FINISHABLE_DELIVERY = (*_OPEN_DELIVERY, DeliveryStatus.PAUSED)


# Поля сортировки, у которых колонка объявлена NOT NULL: курсор по ним идёт кортежным
# сравнением под индекс, без NULLS LAST (I6.2, R2-D09).
NOT_NULL_SORTS = frozenset({"created_at", "error_score"})


# Потолок параметров одного запроса у драйвера — 32767; пакетная вставка режется на части с
# запасом: SQLAlchemy добавляет к строкам значения по умолчанию (I6.3).
MAX_BIND_PARAMS = 8_000


def _profile_sort_expression(profile: Any, service: Any, sort: ProfileSort) -> ColumnElement[Any]:
    services_by_path: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for name, path in sort.paths.items():
        services_by_path[path].append(name)
    expressions = []
    for path, names in services_by_path.items():
        raw = profile[path]
        expression = (
            _typed_json_scalar(raw, sort.kind) if sort.cursor_kind != "string" else raw.astext.collate("C")
        )
        expressions.append((service.in_(names), expression))
    result = case(*expressions)
    return result if sort.cursor_kind != "string" else result.collate("C")


def _typed_json_scalar(raw: Any, kind: FieldKind) -> ColumnElement[Any]:
    value, json_type = raw.astext, func.jsonb_typeof(raw)
    if kind == "decimal":
        return _profile_decimal(value, json_type)
    if kind in NUMERIC_KINDS:
        number = case((json_type == "number", sa_cast(value, Numeric)))
        return case((number == func.trunc(number), number)) if kind == "integer" else number
    if kind == "date":
        return case((and_(json_type == "string", value.op("~")(DATE_PATTERN)), sa_cast(value, Date)))
    return _profile_datetime(value, json_type)


def _aggregate_group_expression(raw: Any, field: FieldInfo) -> ColumnElement[Any]:
    if field.kind == "enum":
        choices = [(raw == literal(choice, JSONB), index) for index, choice in enum_group_choices(field)]
        return case(*choices) if choices else literal(None, Integer)
    if field.kind == "text":
        return case((func.jsonb_typeof(raw) == "string", raw.astext)).collate("C")
    if field.kind == "bool":
        return case((func.jsonb_typeof(raw) == "boolean", raw.astext == "true"))
    return _typed_json_scalar(raw, field.kind)


def _profile_decimal(value: Any, json_type: Any) -> ColumnElement[Any]:
    parts = func.regexp_match(value, DECIMAL_PATTERN, type_=ARRAY(Text))
    whole = func.length(parts[1])
    fraction = func.length(func.coalesce(parts[2], ""))
    shift = sa_cast(func.coalesce(parts[3], "0"), Numeric)
    # CASE не даёт PostgreSQL привести произвольную строку или число вне диапазона numeric.
    valid = and_(
        json_type == "string",
        whole + fraction > 0,
        whole + shift <= NUMERIC_INTEGER_DIGITS,
        fraction - shift <= NUMERIC_FRACTION_DIGITS,
    )
    return case((valid, sa_cast(value, Numeric)))


def _profile_datetime(value: Any, json_type: Any) -> ColumnElement[Any]:
    # Смещение применяем отдельно, чтобы обработать весь допустимый в Python диапазон.
    offset = case(
        (value.op("~")(OFFSET_PATTERN), sa_cast(func.right(value, 6), Interval)),
        else_=sa_cast(literal("00:00"), Interval),
    )
    local = func.regexp_replace(value, rf"(?:Z$|{OFFSET_PATTERN})", "")
    utc = func.timezone("UTC", sa_cast(local, DateTime) - offset, type_=DateTime(timezone=True))
    parsed = case((and_(json_type == "string", value.op("~")(DATETIME_PATTERN)), utc))
    # Драйвер кодирует datetime.min и datetime.max как бесконечности.
    first = sa_cast(literal("0001-01-01T00:00:00+00:00"), DateTime(timezone=True))
    last = sa_cast(literal("9999-12-31T23:59:59.999999+00:00"), DateTime(timezone=True))
    return case((parsed.between(first, last), parsed))


def _account_status(columns: Any) -> ColumnElement[str]:
    """SQL-вариант `domain.account_status.account_status` над колонками регионов."""
    return case(
        (columns.lifecycle == Lifecycle.RETIRED, AccountStatus.RETIRED.value),
        (columns.standing.in_(sorted(BLOCKED_STANDING)), AccountStatus.BANNED.value),
        (columns.auth_state != AuthState.AUTHENTICATED, AccountStatus.NEEDS_LOGIN.value),
        (
            or_(columns.lifecycle != Lifecycle.READY, columns.availability != Availability.AVAILABLE),
            AccountStatus.PAUSED.value,
        ),
        else_=AccountStatus.WORKING.value,
    )


def _profile_condition(profile: Any, condition: ProfileCondition) -> ColumnElement[bool]:
    if not isinstance(condition, ProfileEquality):
        return cast(ColumnElement[bool], profile.contains(condition))
    raw = profile[condition.path]
    value, json_type = raw.astext, func.jsonb_typeof(raw)
    if isinstance(condition.expected, Decimal):
        expression = _profile_decimal(value, json_type)
        expected = literal(condition.expected, Numeric)
    else:
        expression = _profile_datetime(value, json_type)
        expected = literal(condition.expected, DateTime(timezone=True))
    return expression == expected


def _in_chunks(rows: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    """Разбить строки для `INSERT ... VALUES` так, чтобы уложиться в лимит параметров."""
    if not rows:
        return
    per_row = max(1, len(rows[0]))
    size = max(1, MAX_BIND_PARAMS // per_row)
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _field_change_pairs(space_id: UUID) -> Any:
    """CTE пар (сервис, поле) журнала пространства: обход индекса скачками, без чтения всех строк."""
    change = FIELD_CHANGES.c
    order = (change.service, change.field)
    pairs = (
        select(*order)
        .where(change.space_id == space_id)
        .order_by(*order)
        .limit(1)
        .cte("pairs", recursive=True)
    )
    following = (
        select(*order)
        .where(change.space_id == space_id, tuple_(*order) > tuple_(pairs.c.service, pairs.c.field))
        .order_by(*order)
        .limit(1)
        .lateral("following")
    )
    return pairs.union_all(
        select(following.c.service, following.c.field).select_from(pairs.join(following, true()))
    )


def _any_of(column: Any, values: Iterable[Any]) -> Any:
    """`column = ANY(:values)` одним параметром-массивом.

    `IN (…)` с длинным списком упирается в предел 32 767 параметров запроса asyncpg (R2-D06).
    """
    return column == any_(literal(list(values), ARRAY(column.type)))


def _pause_deliveries(endpoint_id: UUID) -> Any:
    """Очередь отключённого endpoint'а уходит из частичного индекса claim (R2-D15)."""
    d = WEBHOOK_DELIVERIES.c
    return (
        update(WEBHOOK_DELIVERIES)
        .where(d.endpoint_id == endpoint_id, d.status.in_(_OPEN_DELIVERY))
        .values(status=DeliveryStatus.PAUSED)
    )


def _resume_deliveries(endpoint_id: UUID) -> Any:
    d = WEBHOOK_DELIVERIES.c
    return (
        update(WEBHOOK_DELIVERIES)
        .where(d.endpoint_id == endpoint_id, d.status == DeliveryStatus.PAUSED)
        .values(status=DeliveryStatus.PENDING, next_attempt_at=func.now())
    )


NOTIFICATION_CHANNELS = cast(Table, NotificationChannelRecord.__table__)


NOTIFICATION_RULES = cast(Table, NotificationRuleRecord.__table__)
NOTIFICATIONS = cast(Table, NotificationRecord.__table__)
ACCEPTANCE = cast(Table, AcceptanceRecord.__table__)
PROXY_FIELDS = tuple(f.name for f in fields(ProxyRow))
LEASE_HISTORY_FIELDS = tuple(f.name for f in fields(LeaseHistoryRow))
LEASE_READ_HISTORY_FIELDS = tuple(
    name for name in LEASE_HISTORY_FIELDS if name in LeaseReadRow.__dataclass_fields__
)
IDENTITY_FIELDS = tuple(f.name for f in fields(IdentityRow) if f.name != "profile_sort_value")
IMPORT_RUN_FIELDS = tuple(f.name for f in fields(ImportRunRow))
PROVIDER_OPERATION_FIELDS = tuple(f.name for f in fields(ProviderOperationRow))
REGION_FIELDS = tuple(f.name for f in fields(RegionState))

SESSION_SPACE_KEY = "identity_hub.space"


def _requirement_deadline(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _optional_uuid(value: Any) -> UUID | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError):
        return None


class PgTx(StoreTx):
    def __init__(self, store: PgStore, session: AsyncSession, space: SpaceRef) -> None:
        self.store = store
        self.session = session
        self.space = space
        self._now: datetime | None = None
        self._revised: set[UUID] = set()  # identity, чья ревизия уже поднята этой командой (D-205)
        self._proxy_group_cache: dict[str, ProxyGroupRow | None] = {}
        self._deferred_events: list[EventDraft] = []

    async def execute(self, stmt: Executable, params: Any = None) -> Result[Any]:
        return await _execute(self.session, stmt, params, execution_options=self.store.options)

    async def now(self) -> datetime:
        if self._now is None:
            self._now = (await _execute(self.session, select(func.now()))).scalar_one()
        return self._now

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[None]:
        revised = set(self._revised)
        proxy_groups = dict(self._proxy_group_cache)
        deferred = list(self._deferred_events)
        try:
            async with self.session.begin_nested():
                yield
        except BaseException:
            self._revised = revised  # ревизии, поднятые в откатанном блоке, не подняты
            self._proxy_group_cache = proxy_groups
            self._deferred_events = deferred
            raise

    async def emit(self, drafts: Sequence[EventDraft]) -> list[UUID]:
        if not drafts:
            return []
        counters = await self._bump_event_counters(drafts)
        seen: dict[UUID, int] = {}
        rows: list[dict[str, Any]] = []
        for draft in drafts:
            sequence: int | None = None
            revision: int | None = None
            if draft.identity_id is not None and draft.identity_id in counters:
                base, revision = counters[draft.identity_id]
                seen[draft.identity_id] = seen.get(draft.identity_id, 0) + 1
                sequence = base + seen[draft.identity_id]
            rows.append(
                {
                    "event_id": new_id(),
                    "type": draft.type,
                    "severity": str(draft.effective_severity),
                    "space_id": self.space.id,
                    "service": draft.service,
                    "identity_id": draft.identity_id,
                    "proxy_id": draft.proxy_id,
                    "lease_id": draft.lease_id,
                    "sequence": sequence,
                    "revision": revision,
                    "actor": draft.actor,
                    "data": dict(draft.data),
                    "external": draft.spec.external,
                }
            )
        for chunk in _in_chunks(rows):  # длинная пачка не упирается в лимит параметров (I6.3)
            await self.execute(insert(EventRecord).values(chunk))
        if any(r["external"] for r in rows):
            # доставляется слушателям при коммите; при откате — нет (FR-13.6)
            await _execute(
                self.session,
                text("SELECT pg_notify(:channel, :payload)"),
                {"channel": NOTIFY_CHANNEL, "payload": self.space.slug},
            )
        return [r["event_id"] for r in rows]

    async def _bump_event_counters(self, drafts: Sequence[EventDraft]) -> dict[UUID, tuple[int, int | None]]:
        """I6.3: счётчики событий и ревизии всей пачки одним запросом вместо запроса на событие.

        Возвращает `identity_id → (номер до пачки, ревизия после)`. Ревизия поднимается не больше
        одного раза на команду (`D-205`): все события одной команды несут одну ревизию.
        """
        counts: dict[UUID, int] = {}
        bumps: dict[UUID, int] = {}
        for draft in drafts:
            if draft.identity_id is None:
                continue
            counts[draft.identity_id] = counts.get(draft.identity_id, 0) + 1
            if draft.spec.aggregate and draft.identity_id not in self._revised:
                bumps[draft.identity_id] = 1
        if not counts:
            return {}
        wanted = sa_values(
            sa_column("want_id", IDENTITIES.c.id.type),
            sa_column("want_count", Integer),
            sa_column("want_bump", Integer),
            name="event_counters",
        ).data([(identity_id, count, bumps.get(identity_id, 0)) for identity_id, count in counts.items()])
        rows = (
            await self.execute(
                update(IDENTITIES)
                .where(IDENTITIES.c.id == wanted.c.want_id, IDENTITIES.c.space_id == self.space.id)
                .values(
                    event_seq=IDENTITIES.c.event_seq + wanted.c.want_count,
                    revision=IDENTITIES.c.revision + wanted.c.want_bump,
                )
                .returning(IDENTITIES.c.id, IDENTITIES.c.event_seq, IDENTITIES.c.revision)
            )
        ).mappings()
        found: dict[UUID, tuple[int, int | None]] = {}
        for row in rows:
            identity_id = row["id"]
            found[identity_id] = (int(row["event_seq"]) - counts[identity_id], int(row["revision"]))
            if bumps.get(identity_id):
                self._revised.add(identity_id)
        return found

    # --------------------------------------------------------- аккаунт и регионы

    async def get_identities(self, identity_ids: Sequence[UUID]) -> list[IdentityRow]:
        if not identity_ids:
            return []
        rows = await self.execute(
            select(IDENTITIES).where(
                _any_of(IDENTITIES.c.id, list(identity_ids)), IDENTITIES.c.space_id == self.space.id
            )
        )
        return [IdentityRow(**{f: row[f] for f in IDENTITY_FIELDS}) for row in rows.mappings()]

    async def get_identity(self, identity_id: UUID) -> IdentityRow | None:
        row = (
            (
                await self.execute(
                    select(IDENTITIES).where(
                        IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return IdentityRow(**{f: row[f] for f in IDENTITY_FIELDS}) if row else None

    async def lock_identity_revision(self, identity_id: UUID, expected_revision: int) -> int:
        revision = (
            await self.execute(
                select(IDENTITIES.c.revision)
                .where(IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if revision is None:
            raise NotFound("identity", identity_id)
        actual = int(revision)
        if actual != expected_revision:
            raise RevisionConflict("identity", identity_id, expected_revision, actual)
        return actual

    async def update_identity(
        self, identity_id: UUID, values: dict[str, Any], expected: dict[str, Any] | None = None
    ) -> bool:
        stmt = (
            update(IDENTITIES)
            .where(IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id)
            .values(**values, updated_at=func.now())
        )
        for column, value in (expected or {}).items():
            stmt = stmt.where(IDENTITIES.c[column].is_not_distinct_from(value))
        result = await self.execute(stmt)
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def load_region(self, identity_id: UUID, region: str, key: str) -> RegionState | None:
        row = (
            (
                await self.execute(
                    select(REGION_STATES).where(
                        REGION_STATES.c.identity_id == identity_id,
                        REGION_STATES.c.space_id == self.space.id,
                        REGION_STATES.c.region == region,
                        REGION_STATES.c.key == key,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        values = {f: row[f] for f in REGION_FIELDS}
        values["change_source"] = ChangeSource(values["change_source"])
        return RegionState(**values)

    async def load_regions(
        self, identity_ids: Sequence[UUID], region: str, key: str
    ) -> dict[UUID, RegionState]:
        if not identity_ids:
            return {}
        rows = (
            await self.execute(
                select(REGION_STATES.c.identity_id, *(REGION_STATES.c[name] for name in REGION_FIELDS)).where(
                    REGION_STATES.c.space_id == self.space.id,
                    REGION_STATES.c.identity_id.in_(identity_ids),
                    REGION_STATES.c.region == region,
                    REGION_STATES.c.key == key,
                )
            )
        ).mappings()
        result: dict[UUID, RegionState] = {}
        for row in rows:
            values = {name: row[name] for name in REGION_FIELDS}
            values["change_source"] = ChangeSource(values["change_source"])
            result[row["identity_id"]] = RegionState(**values)
        return result

    async def save_region(
        self, identity_id: UUID, region: str, key: str, previous: RegionState | None, new: RegionState
    ) -> bool:
        values = {f: getattr(new, f) for f in REGION_FIELDS}
        values["change_source"] = str(new.change_source)
        if previous is None:
            stmt = (
                insert(REGION_STATES)
                .values(identity_id=identity_id, space_id=self.space.id, region=region, key=key, **values)
                .on_conflict_do_nothing()
            )
            return bool((await self.execute(stmt)).rowcount)  # type: ignore[attr-defined]
        stmt_upd = (
            update(REGION_STATES)
            .where(
                REGION_STATES.c.identity_id == identity_id,
                REGION_STATES.c.space_id == self.space.id,
                REGION_STATES.c.region == region,
                REGION_STATES.c.key == key,
                REGION_STATES.c.version == previous.version,
            )
            .values(**values)
        )
        return bool((await self.execute(stmt_upd)).rowcount)  # type: ignore[attr-defined]

    # --------------------------------------------------------- регистрация

    async def find_identity(
        self, identity_id: UUID, service: str, normalized_ref: str
    ) -> tuple[UUID, UUID] | None:
        row = (
            await self.execute(
                select(IDENTITIES.c.id, IDENTITIES.c.space_id)
                .where(
                    or_(
                        IDENTITIES.c.id == identity_id,
                        and_(IDENTITIES.c.service == service, IDENTITIES.c.normalized_ref == normalized_ref),
                    )
                )
                .limit(1)
            )
        ).one_or_none()
        return (row.id, row.space_id) if row else None

    async def insert_identities(self, rows: Sequence[NewIdentityRows]) -> list[UUID]:
        """I6.3: пачка аккаунтов и их дочерние строки — несколько запросов на всю пачку."""
        if not rows:
            return []
        inserted: set[UUID] = set()
        identity_values = [self._identity_values(item.identity) for item in rows]
        for chunk in _in_chunks(identity_values):
            inserted.update(
                (
                    await self.execute(
                        insert(IDENTITIES).values(chunk).on_conflict_do_nothing().returning(IDENTITIES.c.id)
                    )
                ).scalars()
            )
        if not inserted:
            return []
        accepted = [item for item in rows if item.identity.id in inserted]
        credentials: list[dict[str, Any]] = []
        sessions: list[dict[str, Any]] = []
        regions: list[dict[str, Any]] = []
        links: list[dict[str, Any]] = []
        for item in accepted:
            identity_id = item.identity.id
            if item.credentials is not None:
                credentials.append(
                    self._credential_values(
                        identity_id,
                        NewCredentialRow(
                            "default",
                            "default",
                            item.credentials,
                            value_fingerprint=item.credential_fingerprint,
                        ),
                    )
                )
            credentials.extend(
                self._credential_values(identity_id, record) for record in item.credential_records
            )
            sessions.extend(self._session_values(identity_id, record) for record in item.sessions)
            for region, key, state in item.regions:
                values = {f: getattr(state, f) for f in REGION_FIELDS}
                values["change_source"] = str(state.change_source)
                regions.append(
                    {
                        "identity_id": identity_id,
                        "space_id": self.space.id,
                        "region": region,
                        "key": key,
                        **values,
                    }
                )
            links.extend(
                {
                    "identity_id": identity_id,
                    "role": role,
                    "space_id": self.space.id,
                    "linked_identity_id": target,
                }
                for role, target in item.links
            )
        for table, batch in (
            (CREDENTIALS, credentials),
            (SESSIONS, sessions),
            (REGION_STATES, regions),
            (LINKS, links),
        ):
            for chunk in _in_chunks(batch):
                await self.execute(insert(table).values(chunk).on_conflict_do_nothing())
        return [item.identity.id for item in accepted]

    def _identity_values(self, row: NewIdentity) -> dict[str, Any]:
        values: dict[str, Any] = {
            "id": row.id,
            "space_id": self.space.id,
            "service": row.service,
            "external_ref": row.external_ref,
            "normalized_ref": row.unique_ref,
            "normalize_version": row.normalize_version,
            "lifecycle": row.lifecycle,
            "standing": row.standing,
            "auth_state": row.auth_state,
            "tags": row.tags,
            "attributes": row.attributes,
            "profile": row.profile,
            "labels": row.labels,
            "note": row.note,
            "search_text": row.search_text,
        }
        return values

    def _credential_values(self, identity_id: UUID, record: NewCredentialRow) -> dict[str, Any]:
        return {
            "id": new_id(),
            "identity_id": identity_id,
            "space_id": self.space.id,
            "kind": record.kind,
            "name": record.name,
            "public_value": record.public_value,
            "expires_at": record.expires_at,
            "value_fingerprint": record.value_fingerprint,
            "payload": record.payload,
        }

    def _session_values(self, identity_id: UUID, record: NewSessionRow) -> dict[str, Any]:
        return {
            "id": new_id(),
            "identity_id": identity_id,
            "space_id": self.space.id,
            "slot": record.slot,
            "expires_at": record.expires_at,
            "value_fingerprint": record.value_fingerprint,
            "written_by_fencing": 0,
            "payload": record.payload,
        }

    async def insert_identity(self, row: NewIdentity) -> bool:
        values: dict[str, Any] = {
            "id": row.id,
            "space_id": self.space.id,
            "service": row.service,
            "external_ref": row.external_ref,
            "normalized_ref": row.unique_ref,
            "normalize_version": row.normalize_version,
            "lifecycle": row.lifecycle,
            "standing": row.standing,
            "auth_state": row.auth_state,
            "tags": row.tags,
            "attributes": row.attributes,
            "profile": row.profile,
            "labels": row.labels,
            "note": row.note,
            "search_text": row.search_text,
        }
        stmt = insert(IDENTITIES).values(**values).on_conflict_do_nothing()
        return bool((await self.execute(stmt)).rowcount)  # type: ignore[attr-defined]

    async def find_by_refs(self, refs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], tuple[UUID, UUID]]:
        if not refs:
            return {}
        pairs = list(dict.fromkeys(refs))
        rows = await self.execute(
            select(
                IDENTITIES.c.id, IDENTITIES.c.space_id, IDENTITIES.c.service, IDENTITIES.c.normalized_ref
            ).where(tuple_(IDENTITIES.c.service, IDENTITIES.c.normalized_ref).in_(pairs))
        )
        return {(r.service, r.normalized_ref): (r.id, r.space_id) for r in rows}

    async def existing_identities(self, ids: Sequence[UUID]) -> set[UUID]:
        if not ids:
            return set()
        rows = await self.execute(
            select(IDENTITIES.c.id).where(
                _any_of(IDENTITIES.c.id, ids), IDENTITIES.c.space_id == self.space.id
            )
        )
        return set(rows.scalars())

    async def put_credentials(
        self,
        identity_id: UUID,
        payload: dict[str, Any],
        *,
        value_fingerprint: str | None = None,
    ) -> None:
        await self.put_credential(
            identity_id,
            "default",
            "default",
            payload,
            value_fingerprint=value_fingerprint,
        )

    async def put_credential(
        self,
        identity_id: UUID,
        kind: str,
        name: str,
        payload: dict[str, Any],
        *,
        public_value: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
        value_fingerprint: str | None = None,
    ) -> CredentialRow:
        c = CREDENTIALS.c
        stmt = insert(CREDENTIALS).values(
            id=new_id(),
            identity_id=identity_id,
            space_id=self.space.id,
            kind=kind,
            name=name,
            public_value=public_value,
            expires_at=expires_at,
            value_fingerprint=value_fingerprint,
            payload=payload,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=[c.identity_id, c.kind, c.name],
            set_={
                "payload": payload,
                "public_value": stmt.excluded.public_value,
                "expires_at": stmt.excluded.expires_at,
                "value_fingerprint": stmt.excluded.value_fingerprint,
                "last_verified_at": None,
                "last_rejected_at": None,
                "reject_code": None,
                "version": c.version + 1,
                "revision": c.revision + 1,
                "login_version": case(
                    (c.value_fingerprint == stmt.excluded.value_fingerprint, c.login_version),
                    (
                        and_(
                            c.value_fingerprint.is_(None),
                            stmt.excluded.value_fingerprint.is_(None),
                            c.payload == stmt.excluded.payload,
                        ),
                        c.login_version,
                    ),
                    else_=c.login_version + 1,
                ),
                "updated_at": func.now(),
            },
        ).returning(*_CREDENTIAL_COLUMNS)
        return _credential_row((await self.execute(upsert)).mappings().one())

    async def get_credential(
        self, identity_id: UUID, kind: str, name: str
    ) -> tuple[dict[str, Any], CredentialRow] | None:
        c = CREDENTIALS.c
        row = (
            (
                await self.execute(
                    select(
                        *_CREDENTIAL_COLUMNS,
                        c.payload,
                    ).where(
                        c.identity_id == identity_id,
                        c.space_id == self.space.id,
                        c.kind == kind,
                        c.name == name,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return row["payload"], _credential_row(row)

    async def set_credential_lifecycle(
        self, identity_id: UUID, kind: str, name: str, lifecycle: str
    ) -> CredentialRow | None:
        c = CREDENTIALS.c
        row = (
            (
                await self.execute(
                    update(CREDENTIALS)
                    .where(
                        c.identity_id == identity_id,
                        c.space_id == self.space.id,
                        c.kind == kind,
                        c.name == name,
                    )
                    .values(lifecycle=lifecycle, revision=c.revision + 1, updated_at=func.now())
                    .returning(*_CREDENTIAL_COLUMNS)
                )
            )
            .mappings()
            .one_or_none()
        )
        return _credential_row(row) if row is not None else None

    async def access_credentials_page(self, ids: Sequence[UUID]) -> dict[UUID, AccessCredentialPageRow]:
        i, c = IDENTITIES.c, CREDENTIALS.c
        usable = and_(
            c.lifecycle == "active",
            or_(c.expires_at.is_(None), c.expires_at > func.now()),
            c.last_rejected_at.is_(None),
        )
        # Сначала учитываем вид и пригодность, затем предпочитаем имя default и старшие записи.
        ranked = (
            select(
                c.id,
                c.identity_id,
                func.count().over(partition_by=c.identity_id).label("total"),
                func.row_number()
                .over(
                    partition_by=c.identity_id,
                    order_by=(
                        (c.kind == "default").desc(),
                        case((and_(usable, c.last_verified_at.is_not(None)), 0), (usable, 1), else_=2),
                        (c.name == "default").desc(),
                        c.created_at,
                        c.id,
                    ),
                )
                .label("rank"),
            )
            .where(c.space_id == self.space.id, c.identity_id.in_(ids), c.lifecycle != "revoked")
            .subquery()
        )
        rows = await self.execute(
            select(
                i.id.label("owner"),
                i.service,
                func.now().label("now"),
                ranked.c.total,
                *_CREDENTIAL_COLUMNS,
                c.payload,
            )
            .select_from(IDENTITIES)
            .outerjoin(ranked, and_(ranked.c.identity_id == i.id, ranked.c.rank == 1))
            .outerjoin(CREDENTIALS, and_(ranked.c.id == c.id, c.kind == "default"))
            .where(i.space_id == self.space.id, i.id.in_(ids))
        )
        return {
            row["owner"]: AccessCredentialPageRow(
                row["service"],
                row["now"],
                row["total"] or 0,
                (_credential_row(row), row["payload"]) if row["id"] is not None else None,
            )
            for row in rows.mappings()
        }

    async def access_credential_values(self, identity_id: UUID) -> list[tuple[CredentialRow, dict[str, Any]]]:
        c = CREDENTIALS.c
        rows = await self.execute(
            select(*_CREDENTIAL_COLUMNS, c.payload)
            .where(c.identity_id == identity_id, c.space_id == self.space.id)
            .order_by(c.kind, c.name)
        )
        return [(_credential_row(row), row["payload"]) for row in rows.mappings()]

    async def access_sessions(
        self, ids: Sequence[UUID], *, include_values: bool
    ) -> dict[UUID, list[SessionAccessRow]]:
        s = SESSIONS.c
        columns = (
            s.id,
            s.identity_id,
            s.slot,
            s.status,
            s.expires_at,
            s.last_verified_at,
            s.last_rejected_at,
        )
        query = select(*columns).where(s.space_id == self.space.id, s.identity_id.in_(ids))
        if include_values:
            query = query.add_columns(s.payload)
        else:
            cookies = s.payload["cookies"]
            count = case((func.jsonb_typeof(cookies) == "array", func.jsonb_array_length(cookies)), else_=0)
            query = query.add_columns(count.label("cookie_count")).where(s.status != SessionStatus.REVOKED)
        rows = await self.execute(query.order_by(s.slot, s.created_at, s.id))
        result: dict[UUID, list[SessionAccessRow]] = defaultdict(list)
        for row in rows.mappings():
            result[row["identity_id"]].append(
                SessionAccessRow(
                    row["id"],
                    row["slot"],
                    row["status"],
                    row["expires_at"],
                    row["last_verified_at"],
                    row["last_rejected_at"],
                    row.get("cookie_count"),
                    row.get("payload"),
                )
            )
        return result

    async def list_credentials(self, identity_id: UUID) -> list[CredentialRow]:
        c = CREDENTIALS.c
        rows = await self.execute(
            select(*_CREDENTIAL_COLUMNS)
            .where(c.identity_id == identity_id, c.space_id == self.space.id)
            .order_by(c.kind, c.name)
        )
        return [_credential_row(row) for row in rows.mappings()]

    async def mark_credential_validity(
        self,
        identity_id: UUID,
        kind: str,
        name: str,
        *,
        rejected: bool,
        code: str | None = None,
        disable: bool = False,
        expected_login_version: tuple[UUID, int] | None = None,
    ) -> CredentialRow | None:
        c = CREDENTIALS.c
        values: dict[str, Any] = {
            "last_verified_at": None if rejected else func.now(),
            "last_rejected_at": func.now() if rejected else None,
            "reject_code": code if rejected else None,
            "revision": c.revision + 1,
            "updated_at": func.now(),
        }
        if disable:
            values["lifecycle"] = case(
                (c.lifecycle == "revoked", c.lifecycle),
                else_="disabled",
            )
        match = [
            c.identity_id == identity_id,
            c.space_id == self.space.id,
            c.kind == kind,
            c.name == name,
        ]
        if expected_login_version is not None:
            expected_id, expected_version = expected_login_version
            match.extend([c.id == expected_id, c.login_version == expected_version])
        row = (
            (
                await self.execute(
                    update(CREDENTIALS).where(*match).values(**values).returning(*_CREDENTIAL_COLUMNS)
                )
            )
            .mappings()
            .one_or_none()
        )
        return _credential_row(row) if row is not None else None

    def _credential_records(self, identity_id: UUID | ColumnElement[UUID]) -> Select[Any]:
        c = CREDENTIALS.c
        return select(c.id).where(c.identity_id == identity_id, c.space_id == self.space.id)

    def _active_credential_records(self, identity_id: UUID | ColumnElement[UUID]) -> Select[Any]:
        c = CREDENTIALS.c
        return self._credential_records(identity_id).where(
            c.lifecycle == "active",
            or_(c.expires_at.is_(None), c.expires_at > func.now()),
            c.last_rejected_at.is_(None),
        )

    def _login_candidate_condition(
        self, identity_id: ColumnElement[UUID], *, ignore_backoff: bool = False
    ) -> ColumnElement[bool]:
        auth, retry, c = REGION_STATES.c, LOGIN_RETRIES.c, CREDENTIALS.c
        rejected = (
            select(auth.identity_id)
            .where(
                auth.space_id == self.space.id,
                auth.identity_id == identity_id,
                auth.region == "auth",
                auth.key == DEFAULT_SLOT,
                auth.retryable.is_(False),
            )
            .exists()
        )
        present = self._credential_records(identity_id).exists()
        active = self._active_credential_records(identity_id).exists()
        changed = (
            self._active_credential_records(identity_id)
            .where(
                retry.credentials.op("->>")(sa_cast(c.id, Text)).is_distinct_from(
                    sa_cast(c.login_version, Text)
                )
            )
            .correlate(IDENTITIES, LOGIN_RETRIES)
            .exists()
        )
        blocked = (
            select(retry.identity_id)
            .where(
                retry.identity_id == identity_id,
                retry.space_id == self.space.id,
                retry.retry_at.is_(None)
                if ignore_backoff
                else or_(retry.retry_at.is_(None), retry.retry_at > func.now()),
                ~changed,
            )
            .exists()
        )
        return and_(or_(active, and_(~present, ~rejected)), ~blocked)

    async def login_candidate_eligible(self, identity_id: UUID, *, ignore_backoff: bool = False) -> bool:
        i = IDENTITIES.c
        stmt = select(self._login_candidate_condition(i.id, ignore_backoff=ignore_backoff)).where(
            i.id == identity_id, i.space_id == self.space.id
        )
        return bool((await self.execute(stmt)).scalar_one_or_none())

    async def get_login_retry(self, identity_id: UUID) -> LoginRetryRow | None:
        retry = LOGIN_RETRIES.c
        row = (
            await self.execute(
                select(retry.retry_at, retry.failures, retry.credentials).where(
                    retry.identity_id == identity_id, retry.space_id == self.space.id
                )
            )
        ).one_or_none()
        return LoginRetryRow(row.retry_at, row.failures, row.credentials) if row is not None else None

    async def save_login_retry(self, identity_id: UUID, retry: LoginRetryRow | None) -> None:
        table = LOGIN_RETRIES
        if retry is None:
            await self.execute(
                delete(table).where(table.c.identity_id == identity_id, table.c.space_id == self.space.id)
            )
            return
        values = {"retry_at": retry.retry_at, "failures": retry.failures, "credentials": retry.credentials}
        stmt = insert(table).values(identity_id=identity_id, space_id=self.space.id, **values)
        await self.execute(stmt.on_conflict_do_update(index_elements=[table.c.identity_id], set_=values))

    async def put_session(
        self,
        identity_id: UUID,
        slot: str,
        payload: dict[str, Any],
        *,
        fencing: int,
        expires_at: datetime | None = None,
        mode: str = "in_place",
        value_fingerprint: str | None = None,
        expected_revision: int | None = None,
    ) -> SessionWrite | None:
        c = SESSIONS.c
        for _ in range(2):  # повтор — если параллельная транзакция успела вставить первую запись слота
            current = (
                await self.execute(
                    select(c.id, c.revision, c.written_by_fencing)
                    .where(
                        c.identity_id == identity_id,
                        c.slot == slot,
                        c.space_id == self.space.id,
                        c.status != SessionStatus.REVOKED,
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if current is not None and current.written_by_fencing > fencing:
                return None
            # Сравнение после блокировки записи (D-357). На втором проходе запись уже вставил
            # конкурент: ожидание «записи нет» (0) даёт конфликт, а не перезапись.
            actual = int(current.revision) if current is not None else 0
            if expected_revision is not None and expected_revision != actual:
                raise RevisionConflict("session", f"{identity_id}/{slot}", expected_revision, actual)
            if current is not None and mode == "in_place":
                revision = (
                    await self.execute(
                        update(SESSIONS)
                        .where(c.id == current.id)
                        .values(
                            payload=payload,
                            status=SessionStatus.ACTIVE,
                            expires_at=expires_at,
                            written_by_fencing=fencing,
                            value_fingerprint=value_fingerprint,
                            last_verified_at=None,
                            last_rejected_at=None,
                            reject_code=None,
                            version=c.version + 1,
                            revision=c.revision + 1,
                            updated_at=func.now(),
                        )
                        .returning(c.revision)
                    )
                ).scalar_one()
                return SessionWrite(current.id, int(revision))
            if current is not None:
                await self.execute(
                    update(SESSIONS)
                    .where(c.id == current.id)
                    .values(status=SessionStatus.REVOKED, revoked_at=func.now(), updated_at=func.now())
                )
            session_id = new_id()
            revision = current.revision + 1 if current is not None else 1
            inserted = (
                await self.execute(
                    insert(SESSIONS)
                    .values(
                        id=session_id,
                        identity_id=identity_id,
                        space_id=self.space.id,
                        slot=slot,
                        status=SessionStatus.ACTIVE,
                        expires_at=expires_at,
                        written_by_fencing=fencing,
                        revision=revision,
                        value_fingerprint=value_fingerprint,
                        payload=payload,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[c.identity_id, c.slot], index_where=text("status <> 'revoked'")
                    )
                    .returning(c.id)
                )
            ).scalar_one_or_none()
            if inserted is not None:
                return SessionWrite(session_id, revision, current.id if current is not None else None)
        raise ConcurrentModification("session", f"{identity_id}/{slot}")

    async def revoke_session(self, identity_id: UUID, slot: str) -> bool:
        c = SESSIONS.c
        result = await self.execute(
            update(SESSIONS)
            .where(
                c.identity_id == identity_id,
                c.slot == slot,
                c.space_id == self.space.id,
                c.status != SessionStatus.REVOKED,
            )
            .values(status=SessionStatus.REVOKED, revoked_at=func.now(), updated_at=func.now())
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def session_history(self, identity_id: UUID, slot: str) -> list[SessionHistoryRow]:
        c = SESSIONS.c
        rows = await self.execute(
            select(
                c.id,
                c.status,
                c.revision,
                c.created_at,
                c.updated_at,
                c.revoked_at,
                c.value_fingerprint,
                c.last_verified_at,
                c.last_rejected_at,
                c.reject_code,
            )
            .where(c.identity_id == identity_id, c.slot == slot, c.space_id == self.space.id)
            .order_by(c.revision, c.created_at)
        )
        return [SessionHistoryRow(**dict(row)) for row in rows.mappings()]

    async def mark_session_validity(
        self,
        identity_id: UUID,
        slot: str,
        *,
        rejected: bool,
        code: str | None = None,
    ) -> bool:
        c = SESSIONS.c
        result = await self.execute(
            update(SESSIONS)
            .where(
                c.identity_id == identity_id,
                c.space_id == self.space.id,
                c.slot == slot,
                c.status != SessionStatus.REVOKED,
            )
            .values(
                last_verified_at=None if rejected else func.now(),
                last_rejected_at=func.now() if rejected else None,
                reject_code=code if rejected else None,
                revision=c.revision + 1,
                updated_at=func.now(),
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def insert_link(self, identity_id: UUID, role: str, linked_identity_id: UUID) -> bool:
        stmt = (
            insert(LINKS)
            .values(
                identity_id=identity_id,
                role=role,
                space_id=self.space.id,
                linked_identity_id=linked_identity_id,
            )
            .on_conflict_do_nothing()
        )
        return bool((await self.execute(stmt)).rowcount)  # type: ignore[attr-defined]

    # --------------------------------------------------------- данные аккаунта

    async def incoming_links(self, identity_id: UUID) -> list[tuple[UUID, str]]:
        rows = await self.execute(
            select(LINKS.c.identity_id, LINKS.c.role).where(
                LINKS.c.linked_identity_id == identity_id, LINKS.c.space_id == self.space.id
            )
        )
        return [(r.identity_id, r.role) for r in rows]

    async def delete_identity(self, identity_id: UUID) -> bool:
        if await self.proxy_allocations(identity_id=identity_id):
            raise ValidationFailed("managed identity requires allocator")
        bound = (
            await self.execute(select(BINDINGS.c.proxy_id).where(BINDINGS.c.identity_id == identity_id))
        ).scalar_one_or_none()
        if bound is not None:  # ёмкость прокси освобождается вместе с привязкой (D-117)
            await self.execute(
                update(PROXIES)
                .where(PROXIES.c.id == bound, PROXIES.c.bound_count > 0)
                .values(bound_count=PROXIES.c.bound_count - 1)
            )
        # Строка ih_leases уйдёт каскадом: истёкшую, но ещё не закрытую чистильщиком аренду
        # закрываем здесь, иначе её история осталась бы открытой навсегда (R2-D14).
        await self.execute(
            update(HISTORY)
            .where(
                HISTORY.c.lease_id == LEASES.c.lease_id,
                LEASES.c.identity_id == identity_id,
                LEASES.c.space_id == self.space.id,
                HISTORY.c.released_at.is_(None),
            )
            .values(released_at=LEASES.c.expires_at, end_reason=_expiry_reason(LEASES.c.expires_at))
        )
        result = await self.execute(
            delete(IDENTITIES).where(IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id)
        )
        deleted = bool(result.rowcount)  # type: ignore[attr-defined]
        if deleted:
            change = FIELD_CHANGES.c
            await self.execute(
                delete(FIELD_CHANGES).where(
                    change.space_id == self.space.id,
                    change.identity_id == identity_id,
                    change.old_text.is_not(None) | change.new_text.is_not(None),
                )
            )
        return deleted

    async def load_data(self, identity_id: UUID, namespace: str) -> DataRow | None:
        return await self._read_data(identity_id, namespace, lock=False)

    async def lock_data(self, identity_id: UUID, namespace: str) -> DataRow | None:
        return await self._read_data(identity_id, namespace, lock=True)

    async def _read_data(self, identity_id: UUID, namespace: str, *, lock: bool) -> DataRow | None:
        stmt = select(DATA.c.data, DATA.c.schema_version, DATA.c.version, DATA.c.updated_at).where(
            DATA.c.identity_id == identity_id,
            DATA.c.namespace == namespace,
            DATA.c.space_id == self.space.id,
        )
        if lock:
            stmt = stmt.with_for_update(key_share=True)
        row = (await self.execute(stmt)).one_or_none()
        return DataRow(row.data, row.schema_version, row.version, row.updated_at) if row else None

    async def save_data(
        self,
        identity_id: UUID,
        namespace: str,
        data: dict[str, Any],
        schema_version: int,
        expected_version: int | None,
    ) -> int | None:
        stmt: Executable
        if expected_version is None:
            stmt = (
                insert(DATA)
                .values(
                    identity_id=identity_id,
                    namespace=namespace,
                    space_id=self.space.id,
                    data=data,
                    schema_version=schema_version,
                    version=1,
                )
                .on_conflict_do_nothing()
                .returning(DATA.c.version)
            )
        else:
            stmt = (
                update(DATA)
                .where(
                    DATA.c.identity_id == identity_id,
                    DATA.c.namespace == namespace,
                    DATA.c.space_id == self.space.id,
                    DATA.c.version == expected_version,
                )
                .values(
                    data=data,
                    schema_version=schema_version,
                    version=DATA.c.version + 1,
                    updated_at=func.now(),
                )
                .returning(DATA.c.version)
            )
        version: int | None = (await self.execute(stmt)).scalar_one_or_none()
        return version

    async def load_data_many(self, identity_ids: Sequence[UUID], namespace: str) -> dict[UUID, DataRow]:
        if not identity_ids:
            return {}
        rows = await self.execute(
            select(
                DATA.c.identity_id, DATA.c.data, DATA.c.schema_version, DATA.c.version, DATA.c.updated_at
            ).where(
                _any_of(DATA.c.identity_id, identity_ids),
                DATA.c.namespace == namespace,
                DATA.c.space_id == self.space.id,
            )
        )
        return {
            row.identity_id: DataRow(row.data, row.schema_version, row.version, row.updated_at)
            for row in rows
        }

    async def insert_field_changes_many(self, changes: Sequence[IdentityFieldChange]) -> None:
        values = [
            dict(
                asdict(item.change),
                space_id=self.space.id,
                identity_id=item.identity_id,
                service=item.service,
            )
            for item in changes
        ]
        for chunk in _in_chunks(values):
            await self.execute(insert(FIELD_CHANGES).values(chunk))

    async def field_history_keys(
        self, identity_ids: Sequence[UUID], fields: Sequence[str]
    ) -> set[tuple[UUID, str]]:
        if not identity_ids or not fields:
            return set()
        change = FIELD_CHANGES.c
        rows = await self.execute(
            select(change.identity_id, change.field)
            .where(
                change.space_id == self.space.id,
                _any_of(change.identity_id, identity_ids),
                _any_of(change.field, fields),
            )
            .distinct()
        )
        return {(row.identity_id, row.field) for row in rows}

    async def read_field_changes(
        self,
        identity_id: UUID,
        field: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        before: tuple[datetime, int] | None = None,
        limit: int | None = None,
    ) -> list[FieldChangeRow]:
        change = FIELD_CHANGES.c
        stmt = select(FIELD_CHANGES).where(
            change.space_id == self.space.id, change.identity_id == identity_id, change.field == field
        )
        if start is not None:
            stmt = stmt.where(change.changed_at >= start)
        if end is not None:
            stmt = stmt.where(change.changed_at < end)
        if before is not None:
            stmt = stmt.where(tuple_(change.changed_at, change.id) < tuple_(before[0], before[1]))
        stmt = stmt.order_by(change.changed_at.desc(), change.id.desc())
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = await self.execute(stmt)
        return [FieldChangeRow(**row) for row in rows.mappings()]

    # --------------------------------------------------------- часы и срезы полей

    async def field_hours_bounds(self) -> tuple[datetime | None, datetime | None]:
        space_id = self.space.id
        coverage, change = FIELD_HOUR_COVERAGE.c, FIELD_CHANGES.c
        pairs = _field_change_pairs(space_id)
        # первая строка каждого поля берётся по индексу (space_id, service, field, changed_at)
        first_of_pair = (
            select(func.min(change.changed_at))
            .where(
                change.space_id == space_id, change.service == pairs.c.service, change.field == pairs.c.field
            )
            .scalar_subquery()
        )
        row = (
            (
                await self.execute(
                    select(
                        select(func.max(coverage.hour))
                        .where(coverage.space_id == space_id)
                        .scalar_subquery()
                        .label("last_hour"),
                        select(func.min(first_of_pair))
                        .select_from(pairs)
                        .scalar_subquery()
                        .label("first_change"),
                    )
                )
            )
            .mappings()
            .one()
        )
        return row["last_hour"], row["first_change"]

    async def rebuild_field_hours(self, start: datetime, end: datetime) -> int:
        space_id = self.space.id
        # пересчёты одного пространства идут по очереди: иначе вставки покрытия столкнутся
        lock = literal(f"identity_hub:field_hours:{space_id}")
        await self.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock, 0))))
        coverage = FIELD_HOUR_COVERAGE.c
        # строки итогов уходят каскадом вместе с покрытием часов
        await self.execute(
            delete(FIELD_HOUR_COVERAGE).where(
                coverage.space_id == space_id, coverage.hour >= start, coverage.hour < end
            )
        )
        hours: list[dict[str, Any]] = []
        cursor = start
        while cursor < end:
            hours.append({"space_id": space_id, "hour": cursor})
            cursor += timedelta(hours=1)
        for chunk in _in_chunks(hours):
            await self.execute(insert(FIELD_HOUR_COVERAGE).values(chunk))
        change = FIELD_CHANGES.c
        pairs = _field_change_pairs(space_id)
        moves = (
            select(
                pairs.c.service,
                pairs.c.field,
                func.date_trunc(literal_column("'hour'"), change.changed_at, literal_column("'UTC'")).label(
                    "hour"
                ),
                change.delta,
            )
            .select_from(
                pairs.join(
                    FIELD_CHANGES,
                    and_(
                        change.space_id == space_id,
                        change.service == pairs.c.service,
                        change.field == pairs.c.field,
                    ),
                )
            )
            .where(
                change.changed_at >= start,
                change.changed_at < end,
                change.kind == "change",
                change.delta.is_not(None),
            )
            .subquery()
        )
        totals = select(
            literal(space_id, PGUUID()).label("space_id"),
            moves.c.service,
            moves.c.field,
            moves.c.hour,
            func.coalesce(func.sum(moves.c.delta).filter(moves.c.delta > 0), 0).label("increase"),
            func.coalesce(func.sum(-moves.c.delta).filter(moves.c.delta < 0), 0).label("decrease"),
            func.count().label("changes"),
        ).group_by(moves.c.service, moves.c.field, moves.c.hour)
        result: Any = await self.execute(
            insert(FIELD_HOURS).from_select(
                ["space_id", "service", "field", "hour", "increase", "decrease", "changes"], totals
            )
        )
        return int(result.rowcount or 0)

    async def read_field_hours(
        self, service: str, field: str, start: datetime, end: datetime
    ) -> dict[datetime, FieldHourTotals]:
        coverage, hours = FIELD_HOUR_COVERAGE.c, FIELD_HOURS.c
        rows = await self.execute(
            select(coverage.hour, hours.increase, hours.decrease, hours.changes)
            .select_from(
                FIELD_HOUR_COVERAGE.outerjoin(
                    FIELD_HOURS,
                    and_(
                        hours.space_id == coverage.space_id,
                        hours.service == service,
                        hours.field == field,
                        hours.hour == coverage.hour,
                    ),
                )
            )
            .where(coverage.space_id == self.space.id, coverage.hour >= start, coverage.hour < end)
            .order_by(coverage.hour)
        )
        return {
            row.hour: (
                FieldHourTotals(row.increase, row.decrease, row.changes)
                if row.changes is not None
                else FieldHourTotals(Decimal(0), Decimal(0), 0)
            )
            for row in rows
        }

    async def save_field_samples(
        self,
        service: str,
        taken_at: datetime,
        samples: Mapping[str, Sequence[FieldBalance]],
        *,
        source: str,
    ) -> int:
        space_id = self.space.id
        # строка покрытия блокируется первой: одновременные срезы одного часа идут по очереди
        upsert = insert(FIELD_SAMPLE_COVERAGE).values(
            space_id=space_id, service=service, taken_at=taken_at, source=source, fields=sorted(samples)
        )
        await self.execute(
            upsert.on_conflict_do_update(
                index_elements=["space_id", "service", "taken_at"],
                set_={
                    "captured_at": func.now(),
                    "source": upsert.excluded.source,
                    "fields": upsert.excluded.fields,
                },
            )
        )
        sample = FIELD_SAMPLES.c
        await self.execute(
            delete(FIELD_SAMPLES).where(
                sample.space_id == space_id, sample.service == service, sample.taken_at == taken_at
            )
        )
        rows = [
            {
                "space_id": space_id,
                "service": service,
                "field": field,
                "standing": balance.standing,
                "taken_at": taken_at,
                "accounts": balance.accounts,
                "total": balance.total,
                "minimum": balance.minimum,
                "maximum": balance.maximum,
            }
            for field, balances in samples.items()
            for balance in balances
        ]
        for chunk in _in_chunks(rows):
            await self.execute(insert(FIELD_SAMPLES).values(chunk))
        return len(rows)

    async def read_field_samples(
        self, service: str, field: str, start: datetime, end: datetime
    ) -> dict[datetime, tuple[FieldBalance, ...]]:
        coverage, sample = FIELD_SAMPLE_COVERAGE.c, FIELD_SAMPLES.c
        rows = await self.execute(
            select(
                coverage.taken_at,
                sample.standing,
                sample.accounts,
                sample.total,
                sample.minimum,
                sample.maximum,
            )
            .select_from(
                FIELD_SAMPLE_COVERAGE.outerjoin(
                    FIELD_SAMPLES,
                    and_(
                        sample.space_id == coverage.space_id,
                        sample.service == coverage.service,
                        sample.taken_at == coverage.taken_at,
                        sample.field == field,
                    ),
                )
            )
            .where(
                coverage.space_id == self.space.id,
                coverage.service == service,
                coverage.taken_at >= start,
                coverage.taken_at < end,
                literal(field) == any_(coverage.fields),
            )
            .order_by(coverage.taken_at, sample.standing.collate("C"))
        )
        result: dict[datetime, list[FieldBalance]] = {}
        for row in rows:
            balances = result.setdefault(row.taken_at, [])
            if row.standing is not None:
                balances.append(FieldBalance(row.standing, row.accounts, row.total, row.minimum, row.maximum))
        return {taken_at: tuple(balances) for taken_at, balances in result.items()}

    # --------------------------------------------------------- связи

    async def delete_link(self, identity_id: UUID, role: str) -> UUID | None:
        result = await self.execute(
            delete(LINKS)
            .where(
                LINKS.c.identity_id == identity_id, LINKS.c.role == role, LINKS.c.space_id == self.space.id
            )
            .returning(LINKS.c.linked_identity_id)
        )
        linked: UUID | None = result.scalar_one_or_none()
        return linked

    async def links_of(self, identity_id: UUID) -> tuple[list[LinkRow], list[LinkRow]]:
        other = IDENTITIES.alias("other")
        out_rows = await self.execute(
            select(LINKS, other.c.service, other.c.external_ref)
            .join(other, other.c.id == LINKS.c.linked_identity_id)
            .where(LINKS.c.identity_id == identity_id, LINKS.c.space_id == self.space.id)
            .order_by(LINKS.c.role)
        )
        in_rows = await self.execute(
            select(LINKS, other.c.service, other.c.external_ref)
            .join(other, other.c.id == LINKS.c.identity_id)
            .where(LINKS.c.linked_identity_id == identity_id, LINKS.c.space_id == self.space.id)
            .order_by(LINKS.c.role, LINKS.c.identity_id)
        )

        def build(rows: Any) -> list[LinkRow]:
            return [
                LinkRow(r.identity_id, r.role, r.linked_identity_id, r.service, r.external_ref, r.created_at)
                for r in rows
            ]

        return build(out_rows), build(in_rows)

    async def link_counts(self, ids: Sequence[UUID]) -> dict[UUID, tuple[int, int, list[str]]]:
        if not ids:
            return {}
        id_list = list(ids)
        outgoing = (
            select(
                LINKS.c.identity_id.label("id"),
                func.count().label("n"),
                func.array_agg(LINKS.c.role).label("roles"),
            )
            .where(_any_of(LINKS.c.identity_id, id_list), LINKS.c.space_id == self.space.id)
            .group_by(LINKS.c.identity_id)
            .subquery()
        )
        incoming = (
            select(LINKS.c.linked_identity_id.label("id"), func.count().label("n"))
            .where(_any_of(LINKS.c.linked_identity_id, id_list), LINKS.c.space_id == self.space.id)
            .group_by(LINKS.c.linked_identity_id)
            .subquery()
        )
        ids_values = select(func.unnest(cast_uuid_array(id_list)).label("id")).subquery()
        rows = await self.execute(
            select(ids_values.c.id, outgoing.c.n, outgoing.c.roles, incoming.c.n.label("incoming"))
            .outerjoin(outgoing, outgoing.c.id == ids_values.c.id)
            .outerjoin(incoming, incoming.c.id == ids_values.c.id)
        )
        return {r.id: (r.n or 0, r.incoming or 0, sorted(r.roles or [])) for r in rows}

    async def dependents(self, identity_id: UUID, max_depth: int) -> list[tuple[UUID, int, list[str]]]:
        base = (
            select(
                LINKS.c.identity_id.label("id"),
                literal(1).label("depth"),
                pg_array([sa_cast(LINKS.c.role, Text)]).label("path"),
                pg_array([LINKS.c.identity_id]).label("seen"),
            )
            .where(LINKS.c.linked_identity_id == identity_id, LINKS.c.space_id == self.space.id)
            .cte("impact", recursive=True)
        )
        step = (
            select(
                LINKS.c.identity_id,
                base.c.depth + 1,
                base.c.path.op("||")(pg_array([sa_cast(LINKS.c.role, Text)])),
                base.c.seen.op("||")(pg_array([LINKS.c.identity_id])),
            )
            .join(base, LINKS.c.linked_identity_id == base.c.id)
            .where(
                base.c.depth < max_depth,
                LINKS.c.space_id == self.space.id,
                ~(LINKS.c.identity_id == func.any(base.c.seen)),
                LINKS.c.identity_id != identity_id,
            )
        )
        impact = base.union_all(step)
        rows = await self.execute(select(impact.c.id, impact.c.depth, impact.c.path).order_by(impact.c.depth))
        best: dict[UUID, tuple[UUID, int, list[str]]] = {}
        for r in rows:
            best.setdefault(r.id, (r.id, r.depth, list(r.path)))
        result = list(best.values())
        return sorted(result, key=lambda item: (item[1], str(item[0])))

    # --------------------------------------------------------- аренда

    def _incoming_link_exists(self, identity_id: Any, predicate: tuple[str, str | None]) -> Any:
        role, from_service = predicate
        incoming = select(literal(1)).where(
            LINKS.c.space_id == self.space.id,
            LINKS.c.linked_identity_id == identity_id,
            LINKS.c.role == role,
        )
        if from_service is not None:
            source = IDENTITIES.alias("link_source")
            incoming = incoming.select_from(LINKS.join(source, source.c.id == LINKS.c.identity_id)).where(
                source.c.service == from_service, source.c.space_id == self.space.id
            )
        return incoming.exists()

    def _candidate_conditions(self, query: CandidateQuery) -> list[Any]:
        i, lease = IDENTITIES.c, LEASES.c
        now = func.now()
        conditions: list[Any] = [
            i.space_id == self.space.id,
            i.service == query.service,
            i.lifecycle.in_(sorted(query.lifecycles)),
            i.standing.in_(sorted(query.standing)),
            i.availability.in_(sorted(query.availability))
            if query.availability is not None
            else or_(
                i.availability == Availability.AVAILABLE,
                and_(
                    i.availability.in_([Availability.PAUSED, Availability.COOLING]),
                    i.availability_until <= now,
                ),
            ),
        ]
        if query.auth_states is not None:
            conditions.append(i.auth_state.in_(sorted(query.auth_states)))
        elif query.needs_auth:
            conditions.append(i.auth_state == AuthState.AUTHENTICATED)
        if query.automatic_login:
            conditions.append(self._login_candidate_condition(i.id))
        if query.required_factors:
            conditions.append(i.verified_factors.contains(sorted(query.required_factors)))
            # фактор с вышедшим сроком действия допуска не даёт и до прогона обслуживания (R2-F13)
            expired = (
                select(REGION_STATES.c.identity_id)
                .where(
                    REGION_STATES.c.identity_id == i.id,
                    REGION_STATES.c.region == "verification",
                    REGION_STATES.c.key.in_(sorted(query.required_factors)),
                    REGION_STATES.c.state == VerificationState.VERIFIED,
                    REGION_STATES.c.until <= now,
                )
                .exists()
            )
            conditions.append(~expired)
        if query.tags:
            conditions.append(i.tags.contains(sorted(query.tags)))
        if query.labels:
            conditions.append(i.labels.contains(query.labels))
        if query.profile:
            conditions.append(i.profile.contains(query.profile))
        conditions.extend(_profile_condition(i.profile, item) for item in query.profile_equals)
        if query.among is not None:
            among = query.among if isinstance(query.among, Select) else list(query.among)
            conditions.append(i.id.in_(among))
        if query.exclude:
            conditions.append(i.id.not_in(list(query.exclude)))
        if query.without_link:
            outgoing = select(literal(1)).where(
                LINKS.c.space_id == self.space.id,
                LINKS.c.identity_id == i.id,
                LINKS.c.role.in_(sorted(query.without_link)),
            )
            conditions.append(~outgoing.exists())
        if query.not_target_of is not None:
            conditions.append(~self._incoming_link_exists(i.id, query.not_target_of))
        if query.is_target_of is not None:
            conditions.append(self._incoming_link_exists(i.id, query.is_target_of))
        if not query.any_lease:
            # NOT EXISTS, а не outer join с OR: иначе планировщик недооценивает число строк и
            # соединяет хешем все живые аренды с сортировкой вместо обхода индекса LRU (D-209)
            live = select(lease.identity_id).where(lease.identity_id == i.id, lease.expires_at > now)
            if query.max_holders == 1:
                conditions.append(~live.exists())
                conditions.append(
                    or_(
                        i.yield_reserved_until.is_(None),
                        i.yield_reserved_until <= now,
                        i.yield_reserved_priority <= query.priority,
                    )
                )
            else:
                # лимит сняли при живой эксклюзивной аренде: к ней не подселяемся (D-354)
                conditions.append(~live.where(lease.exclusive).exists())
                if query.max_holders is not None:
                    holders = (
                        select(func.count())
                        .select_from(LEASES)
                        .where(lease.identity_id == i.id, lease.expires_at > now)
                        .scalar_subquery()
                    )
                    conditions.append(holders < query.max_holders)
                if query.pool is not None and query.pool_max_holders is not None:
                    in_pool = live.where(lease.pool == query.pool)
                    if query.pool_max_holders == 1:
                        conditions.append(~in_pool.exists())
                    else:
                        pool_holders = (
                            select(func.count())
                            .select_from(LEASES)
                            .where(
                                lease.identity_id == i.id,
                                lease.expires_at > now,
                                lease.pool == query.pool,
                            )
                            .scalar_subquery()
                        )
                        conditions.append(pool_holders < query.pool_max_holders)
        if query.proxy_wait or query.proxy_enabled:
            unusable: Any = PROXIES.c.enabled.is_(False)  # выключение ведёт себя как WAIT (D-224)
            if query.proxy_wait:
                unusable = or_(PROXIES.c.status != ProxyStatus.ALIVE, unusable)
            down = (
                select(BINDINGS.c.identity_id)
                .join(PROXIES, PROXIES.c.id == BINDINGS.c.proxy_id)
                .where(BINDINGS.c.identity_id == i.id, unusable)
            )
            conditions.append(~down.exists())
        # исчерпанное текущее окно квоты: поиск по первичному ключу ih_quota_usage (N1.3)
        conditions.extend(~_exhausted_window(charge).exists() for charge in query.quotas)
        return conditions

    async def quota_reopens_at(self, query: CandidateQuery) -> datetime | None:
        if not query.quotas:
            return None
        ends = [
            case(
                (
                    _exhausted_window(charge).exists(),
                    _window_start_sql(charge) + timedelta(seconds=charge.window_seconds),
                ),
                else_=None,
            )
            for charge in query.quotas
        ]
        # `greatest` пропускает NULL: у аккаунта без исчерпанных окон значение пустое и в минимум не идёт
        reopens = func.greatest(*ends) if len(ends) > 1 else ends[0]
        stmt = select(func.min(reopens)).where(*self._candidate_conditions(replace(query, quotas=())))
        return cast("datetime | None", (await self.execute(stmt)).scalar_one())

    async def pick_candidate(self, query: CandidateQuery) -> IdentityRow | None:
        row = await self._pick_candidate(query, skip_locked=True)
        if row is not None or query.max_holders == 1 or query.any_lease:
            return row
        # D-360: при лимите держателей больше одного заблокированная строка аккаунта — это
        # соседний захват длиной в миллисекунды, после него место может остаться. Пропуск строки
        # давал ложное «нет кандидатов»; ждём её блокировку с ограничением по времени.
        try:
            async with self.savepoint():
                previous = (await self.execute(select(func.current_setting("lock_timeout")))).scalar_one()
                await self.execute(
                    select(func.set_config("lock_timeout", f"{PICK_LOCK_WAIT_MS}ms", literal(True)))
                )
                row = await self._pick_candidate(query, skip_locked=False)
                await self.execute(select(func.set_config("lock_timeout", previous, literal(True))))
                return row
        except DatabaseBusy as busy:
            if busy.sqlstate != "55P03":  # не lock_timeout: deadlock и прочее — наверх
                raise
            return None

    async def _pick_candidate(self, query: CandidateQuery, *, skip_locked: bool) -> IdentityRow | None:
        i = IDENTITIES.c
        order = (i.pick_order_at.asc().nulls_first(), i.id)
        if query.quotas:
            # Быстрый установившийся путь: проверяем квоты только у первого LRU-кандидата.
            # Если голова свободна, отдельного запроса на перенос нет. Если исчерпана — строка
            # уже заблокирована, переносим ограниченную пачку и выбираем первого свободного.
            quota_windows = or_(
                *(
                    and_(
                        QUOTAS.c.kind == charge.kind,
                        QUOTAS.c.window_seconds == charge.window_seconds,
                        QUOTAS.c.window_start == _window_start_sql(charge),
                        QUOTAS.c.used >= charge.limit,
                    )
                    for charge in query.quotas
                )
            )
            quota_hit = (
                select(literal(True).label("exhausted"))
                .select_from(QUOTAS)
                .where(QUOTAS.c.identity_id == i.id, quota_windows)
                .limit(1)
                .lateral("quota_hit")
            )
            probe_stmt = (
                select(IDENTITIES, quota_hit.c.exhausted.is_not(None).label("_quota_exhausted"))
                .select_from(IDENTITIES.outerjoin(quota_hit, literal(True)))
                .where(*self._candidate_conditions(replace(query, quotas=())))
                .order_by(*order)
                .limit(1)
                .with_for_update(of=IDENTITIES, skip_locked=skip_locked)
            )
            probe = (await self.execute(probe_stmt)).mappings().one_or_none()
            if probe is None:
                return None
            if not probe["_quota_exhausted"]:
                return IdentityRow(**{f: probe[f] for f in IDENTITY_FIELDS})
            await self._demote_exhausted(query)

        conditions = self._candidate_conditions(query)
        # IMP-01 (D-209): наименее недавно арендованный по `pick_order_at` — порядок индекса
        # ix_ih_identities_pick. Захват ставит время, и занятые уходят в хвост: выборка не перебирает их.
        stmt = (
            select(IDENTITIES)
            .where(*conditions)
            .order_by(*order)
            .limit(1)
            .with_for_update(of=IDENTITIES, skip_locked=skip_locked)
        )
        row = (await self.execute(stmt)).mappings().one_or_none()
        return IdentityRow(**{f: row[f] for f in IDENTITY_FIELDS}) if row else None

    async def pick_candidate_reserving(
        self, query: CandidateQuery, reserve: int
    ) -> tuple[IdentityRow | None, bool]:
        if reserve == 0:
            return await self.pick_candidate(query), False
        i = IDENTITIES.c
        stmt = (
            select(IDENTITIES)
            .where(*self._candidate_conditions(query))
            .order_by(i.pick_order_at.asc().nulls_first(), i.id)
            .limit(reserve + 1)
            .with_for_update(of=IDENTITIES, skip_locked=True)
        )
        rows = (await self.execute(stmt)).mappings().all()
        if len(rows) <= reserve:
            return None, bool(rows)
        row = rows[0]
        return IdentityRow(**{f: row[f] for f in IDENTITY_FIELDS}), False

    async def request_yield(
        self, query: CandidateQuery, priority: int, grace_seconds: float | None = None
    ) -> YieldRequest | None:
        i, lease = IDENTITIES.c, LEASES.c
        stmt = (
            select(lease.identity_id, lease.lease_id, i.service)
            .select_from(LEASES.join(IDENTITIES, i.id == lease.identity_id))
            .where(
                lease.space_id == self.space.id,
                lease.expires_at > func.now(),
                lease.priority < priority,
                *self._candidate_conditions(replace(query, any_lease=True)),
            )
            .order_by(lease.priority, lease.acquired_at, lease.identity_id)
            .limit(1)
            .with_for_update(of=IDENTITIES, skip_locked=True)
        )
        candidate = (await self.execute(stmt)).one_or_none()
        if candidate is None:
            return None
        victim = (
            (
                await self.execute(
                    select(LEASES).where(
                        lease.identity_id == candidate.identity_id, lease.lease_id == candidate.lease_id
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if victim is None or victim["expires_at"] <= await self.now():
            return None
        if (
            grace_seconds is not None
            and victim["yield_requested_at"] is not None
            and victim["yield_requested_at"] + timedelta(seconds=grace_seconds) <= await self.now()
        ):
            # Identity уже захвачена. Proxy/ledger завершаются до lease/history-lock;
            # heartbeat может лишь продлить того же владельца и не меняет это решение.
            await close_lease_use(self, _lease_row(victim))
            now = await self.now()
            closed = await self.execute(
                update(HISTORY)
                .where(HISTORY.c.lease_id == victim["lease_id"], HISTORY.c.released_at.is_(None))
                .values(released_at=now, end_reason=LeaseEndReason.YIELDED)
            )
            if closed.rowcount:  # type: ignore[attr-defined]
                await self._record_throttle_recovery_end(victim["identity_id"], now)
            await self.execute(delete(LEASES).where(LEASES.c.lease_id == victim["lease_id"]))
            await self.execute(
                update(IDENTITIES)
                .where(IDENTITIES.c.id == victim["identity_id"])
                .values(
                    yield_reserved_priority=priority,
                    yield_reserved_until=now + timedelta(seconds=max(1.0, grace_seconds)),
                    updated_at=IDENTITIES.c.updated_at,
                )
            )
            return YieldRequest(victim["lease_id"], forced=True)
        if victim["yield_requested_priority"] is not None and victim["yield_requested_priority"] >= priority:
            return None
        await self.execute(
            update(LEASES)
            .where(LEASES.c.identity_id == victim["identity_id"])
            .values(yield_requested_at=func.now(), yield_requested_priority=priority)
        )
        await self.emit(
            [
                EventDraft(
                    "lease.yield_requested",
                    actor="system",
                    service=candidate.service,
                    identity_id=victim["identity_id"],
                    lease_id=victim["lease_id"],
                    data={
                        "pool": victim["pool"],
                        "holder": victim["holder"],
                        "priority": victim["priority"],
                        "requested_priority": priority,
                    },
                )
            ]
        )
        return YieldRequest(victim["lease_id"])

    async def _demote_exhausted(self, query: CandidateQuery) -> None:
        """Перенести аккаунты с исчерпанной квотой из головы порядка выборки в хвост (N1.3b).

        Исчерпанные аккаунты не арендуются, поэтому сами из головы не уходят, и выборка проходила бы
        мимо каждого. Проход смотрит только первые `PICK_DEMOTE_CHUNK` строк порядка — стоимость не
        зависит от размера парка. `SKIP LOCKED` не даёт двум захватам ждать друг друга на одних строках.
        `last_leased_at` не меняется.
        """
        i = IDENTITIES.c
        head = (
            select(i.id)
            .where(*self._candidate_conditions(replace(query, quotas=())))
            .order_by(i.pick_order_at.asc().nulls_first(), i.id)
            .limit(PICK_DEMOTE_CHUNK)
            .with_for_update(of=IDENTITIES, skip_locked=True)
            .cte("pick_head")
        )
        exhausted = or_(
            *(_exhausted_window(charge, head.c.id).correlate(head).exists() for charge in query.quotas)
        )
        stmt = (
            update(IDENTITIES)
            .where(i.id.in_(select(head.c.id).where(exhausted)))
            .values(pick_order_at=func.clock_timestamp(), updated_at=i.updated_at)
        )
        await self.execute(stmt)

    async def count_candidates(self, query: CandidateQuery, limit: int) -> int:
        i = IDENTITIES.c
        capped = select(i.id).where(*self._candidate_conditions(query)).limit(limit).subquery()
        return int((await self.execute(select(func.count()).select_from(capped))).scalar_one())

    async def count_live_candidates(self, query: CandidateQuery, limit: int) -> int:
        i, lease = IDENTITIES.c, LEASES.c
        unrestricted = replace(query, any_lease=True)
        # EXISTS, а не join: у аккаунта может быть несколько живых аренд, считаем аккаунты (D-354)
        live = select(lease.identity_id).where(lease.identity_id == i.id, lease.expires_at > func.now())
        capped = (
            select(i.id)
            .where(*self._candidate_conditions(unrestricted), live.exists())
            .limit(limit)
            .subquery()
        )
        return int((await self.execute(select(func.count()).select_from(capped))).scalar_one())

    async def find_live_lease(self, idempotency_key: str) -> LeaseRow | None:
        row = (
            (
                await self.execute(
                    select(LEASES).where(
                        LEASES.c.idempotency_key == idempotency_key,
                        LEASES.c.space_id == self.space.id,
                        LEASES.c.expires_at > func.now(),
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _lease_row(row) if row else None

    async def acquire_lease(
        self,
        identity: IdentityRow,
        *,
        pool: str,
        holder: str,
        ttl_seconds: float,
        idempotency_key: str | None,
        max_holders: int | None = 1,
        pool_max_holders: int | None = None,
        proxy_id: UUID | None = None,
        options: LeaseOptions = NO_LEASE_OPTIONS,
        lease_id: UUID | None = None,
    ) -> tuple[LeaseRow, tuple[LeaseRow, ...]]:
        exclusive = max_holders == 1
        now = await self.now()
        expires_at = now + timedelta(seconds=ttl_seconds)
        hold_deadline: datetime | None = None
        if options.max_hold_seconds is not None:
            hold_deadline = now + timedelta(seconds=options.max_hold_seconds)
            expires_at = min(expires_at, hold_deadline)
        # fencing растёт только при эксклюзивном захвате: остальные держатели берут текущий номер
        # и друг друга не вытесняют (D-355). Время захвата ставят все — по нему идёт LRU-выборка
        # (IMP-01, D-209). Одно значение для обеих колонок: два вхождения clock_timestamp()
        # PostgreSQL вычисляет независимо и изредка разводит их на микросекунду.
        leased_at = now
        values: dict[str, Any] = {
            "last_leased_at": leased_at,
            "pick_order_at": leased_at,
            "yield_reserved_priority": None,
            "yield_reserved_until": None,
        }
        if exclusive:
            values["fencing_seq"] = IDENTITIES.c.fencing_seq + 1
        fencing_stmt = (
            update(IDENTITIES)
            .values(**values)
            .returning(IDENTITIES.c.fencing_seq)
            .where(IDENTITIES.c.id == identity.id, IDENTITIES.c.space_id == self.space.id)
        )
        fencing: int = (await self.execute(fencing_stmt)).scalar_one()
        lease_id, token = lease_id if lease_id is not None else new_id(), uuid4()
        # Строка аккаунта заблокирована обновлением выше: до конца транзакции набор его аренд
        # меняет только этот захват (docs/lock-order.md, очередь LH). Продление соседа строку
        # не блокирует, но просроченную не оживляет: условие `expires_at > now()`.
        held = list(
            (
                await self.execute(
                    select(LEASES)
                    .where(LEASES.c.identity_id == identity.id, LEASES.c.space_id == self.space.id)
                    .order_by(LEASES.c.acquired_at, LEASES.c.lease_id)
                )
            ).mappings()
        )
        live = [row for row in held if row["expires_at"] > now]
        if (
            (exclusive and live)
            or any(row["exclusive"] for row in live)
            or (max_holders is not None and len(live) >= max_holders)
            or (pool_max_holders is not None and sum(row["pool"] == pool for row in live) >= pool_max_holders)
        ):
            raise LeaseUnavailable(f"аккаунт {identity.id} уже в аренде", reason=LeaseUnavailableReason.BUSY)
        reclaimed: list[LeaseRow] = []
        for old in held:
            if old["expires_at"] > now:
                continue
            # просроченная строка места не занимает с момента истечения, уборку не ждём (D-355)
            await close_reclaimed_use(self, _lease_row(old))
            closed = await self.execute(
                update(HISTORY)
                .where(HISTORY.c.lease_id == old["lease_id"], HISTORY.c.released_at.is_(None))
                .values(released_at=old["expires_at"], end_reason=_expiry_reason(old["expires_at"]))
            )
            if closed.rowcount:  # type: ignore[attr-defined]
                reclaimed.append(_lease_row(old))
                if old["exclusive"]:
                    await self._record_throttle_recovery_end(identity.id, old["expires_at"])
            await self.execute(delete(LEASES).where(LEASES.c.lease_id == old["lease_id"]))
        await self.execute(
            insert(LEASES).values(
                identity_id=identity.id,
                space_id=self.space.id,
                lease_id=lease_id,
                exclusive=exclusive,
                token=token,
                fencing=fencing,
                pool=pool,
                holder=holder,
                idempotency_key=idempotency_key,
                purpose=options.purpose,
                ref=options.ref,
                hold_deadline=hold_deadline,
                priority=options.priority,
                acquired_at=now,
                heartbeat_at=now,
                expires_at=expires_at,
                proxy_id=proxy_id,
            )
        )
        await self.execute(
            insert(HISTORY).values(
                lease_id=lease_id,
                space_id=self.space.id,
                identity_id=identity.id,
                token=token,
                fencing=fencing,
                pool=pool,
                holder=holder,
                proxy_id=proxy_id,
                purpose=options.purpose,
                ref=options.ref,
                hold_deadline=hold_deadline,
                priority=options.priority,
                acquired_at=now,
                last_heartbeat_at=now,
            )
        )
        lease = LeaseRow(
            lease_id=lease_id,
            token=token,
            identity_id=identity.id,
            fencing=fencing,
            pool=pool,
            holder=holder,
            acquired_at=now,
            expires_at=expires_at,
            idempotency_key=idempotency_key,
            proxy_id=proxy_id,
            heartbeat_at=now,
            purpose=options.purpose,
            ref=options.ref,
            hold_deadline=hold_deadline,
            priority=options.priority,
            exclusive=exclusive,
        )
        return lease, tuple(reclaimed)

    async def extend_lease(
        self,
        lease: LeaseRow,
        ttl_seconds: float,
        counters: LeaseCounters,
        *,
        flush: bool = True,
    ) -> LeaseRenewal:
        renewed = (
            await self.execute(
                update(LEASES)
                .where(
                    LEASES.c.lease_id == lease.lease_id,
                    LEASES.c.token == lease.token,
                    LEASES.c.expires_at > func.now(),
                )
                .values(heartbeat_at=func.now(), expires_at=_renewed_until(ttl_seconds))
                .returning(LEASES.c.expires_at, LEASES.c.yield_requested_at)
            )
        ).one_or_none()
        if renewed is None:
            return await self._gone(lease.token)
        renewal = LeaseRenewal(renewed.expires_at, yield_requested=renewed.yield_requested_at is not None)
        if flush:
            await self.execute(
                update(HISTORY)
                .where(
                    HISTORY.c.lease_id == lease.lease_id,
                    HISTORY.c.token == lease.token,
                    HISTORY.c.released_at.is_(None),
                )
                .values(last_heartbeat_at=func.now(), **_counter_values(counters))
            )
        return renewal

    async def _gone(self, token: UUID) -> LeaseRenewal:
        rows = await self.execute(_end_reasons([token]))
        return _renewals_of_gone([token], rows)[token]

    async def release_lease(self, lease: LeaseRow, reason: str, counters: LeaseCounters) -> str:
        await close_lease_use(self, lease)
        # Те же блокировки и порядок, что при захвате, отзыве и expiration.
        await self.lock_identities([lease.identity_id])
        leases = LEASES.c
        current = (
            await self.execute(
                select(
                    leases.expires_at,
                    leases.exclusive,
                    (leases.expires_at <= func.now()).label("expired"),
                )
                .where(
                    leases.lease_id == lease.lease_id,
                    leases.token == lease.token,
                    leases.space_id == self.space.id,
                )
                .with_for_update()
            )
        ).one_or_none()
        history = (
            await self.execute(
                select(HISTORY.c.released_at, HISTORY.c.end_reason)
                .where(
                    HISTORY.c.lease_id == lease.lease_id,
                    HISTORY.c.token == lease.token,
                    HISTORY.c.identity_id == lease.identity_id,
                    HISTORY.c.fencing == lease.fencing,
                    HISTORY.c.space_id == self.space.id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if history is None or history.released_at is not None:
            revoked = history is not None and history.end_reason == LeaseEndReason.REVOKED
            return "revoked" if revoked else "closed"
        released_at: Any = func.now()
        end_reason: Any = reason
        expired = False
        if current is not None:
            # завершение удаляет строку: место освобождается в той же транзакции (D-355)
            await self.execute(
                delete(LEASES).where(LEASES.c.lease_id == lease.lease_id, LEASES.c.token == lease.token)
            )
        if current is None or current.expired:
            # срок вышел, аккаунт никто не взял: история закрывается как истёкшая (D-213)
            released_at = current.expires_at if current is not None else func.now()
            end_reason, expired = _expiry_reason(released_at), True
        closed = (
            await self.execute(
                update(HISTORY)
                .where(HISTORY.c.lease_id == lease.lease_id, HISTORY.c.released_at.is_(None))
                .values(released_at=released_at, end_reason=end_reason, **_counter_values(counters))
                .returning(HISTORY.c.released_at, HISTORY.c.end_reason)
            )
        ).one()
        exclusive = current.exclusive if current is not None else lease.exclusive
        if exclusive and closed.end_reason in UNCLEAN_LEASE_ENDS:
            await self._record_throttle_recovery_end(lease.identity_id, closed.released_at)
        return "expired" if expired else "released"

    async def get_throttle_state(self, identity_id: UUID, names: Sequence[str]) -> dict[str, datetime]:
        if not names:
            return {}
        rows = (
            await self.execute(
                select(THROTTLES.c.name, THROTTLES.c.tat).where(
                    THROTTLES.c.identity_id == identity_id,
                    THROTTLES.c.space_id == self.space.id,
                    THROTTLES.c.name.in_(list(names)),
                )
            )
        ).all()
        return {row.name: row.tat for row in rows}

    async def save_throttle_state(self, identity_id: UUID, state: Mapping[str, datetime]) -> None:
        for name, tat in state.items():
            stmt = insert(THROTTLES).values(
                identity_id=identity_id, space_id=self.space.id, name=name, tat=tat
            )
            await self.execute(
                stmt.on_conflict_do_update(
                    index_elements=[THROTTLES.c.identity_id, THROTTLES.c.name],
                    set_={"tat": func.greatest(THROTTLES.c.tat, stmt.excluded.tat)},
                )
            )

    async def get_throttle_recovery_end(self, identity_id: UUID) -> datetime | None:
        recovery = THROTTLE_RECOVERY.c
        return cast(
            "datetime | None",
            (
                await self.execute(
                    select(recovery.ended_at).where(
                        recovery.identity_id == identity_id, recovery.space_id == self.space.id
                    )
                )
            ).scalar_one_or_none(),
        )

    async def _record_throttle_recovery_end(self, identity_id: UUID, ended_at: datetime) -> None:
        recovery = THROTTLE_RECOVERY.c
        stmt = insert(THROTTLE_RECOVERY).values(
            identity_id=identity_id, space_id=self.space.id, ended_at=ended_at
        )
        await self.execute(
            stmt.on_conflict_do_update(
                index_elements=[recovery.identity_id],
                set_={"ended_at": func.greatest(recovery.ended_at, stmt.excluded.ended_at)},
            )
        )

    async def take_shared_throttle(
        self, identity_id: UUID, name: str, interval_seconds: float, burst: int
    ) -> float:
        now = await self.now()
        await self.execute(
            insert(THROTTLES)
            .values(identity_id=identity_id, space_id=self.space.id, name=name, tat=now)
            .on_conflict_do_nothing(index_elements=[THROTTLES.c.identity_id, THROTTLES.c.name])
        )
        tat = cast(
            datetime,
            (
                await self.execute(
                    select(THROTTLES.c.tat)
                    .where(
                        THROTTLES.c.identity_id == identity_id,
                        THROTTLES.c.space_id == self.space.id,
                        THROTTLES.c.name == name,
                    )
                    .with_for_update()
                )
            ).scalar_one(),
        )
        allowed_at = tat - timedelta(seconds=interval_seconds * (burst - 1))
        if now < allowed_at:
            return max(0.0, (allowed_at - now).total_seconds())
        next_tat = max(tat, now) + timedelta(seconds=interval_seconds)
        await self.execute(
            update(THROTTLES)
            .where(THROTTLES.c.identity_id == identity_id, THROTTLES.c.name == name)
            .values(tat=next_tat)
        )
        return 0.0

    async def lock_identities(self, identity_ids: Sequence[UUID]) -> None:
        ordered = sorted(set(identity_ids))
        if not ordered:
            return
        await self.execute(
            select(IDENTITIES.c.id)
            .where(_any_of(IDENTITIES.c.id, ordered), IDENTITIES.c.space_id == self.space.id)
            .order_by(IDENTITIES.c.id)
            .with_for_update(key_share=True)
        )

    async def check_fence(self, fence: LeaseFence, *, lock: bool = True) -> None:
        i = IDENTITIES.c
        stmt = select(i.fencing_seq).where(i.id == fence.identity_id, i.space_id == self.space.id)
        if lock:
            stmt = stmt.with_for_update(of=IDENTITIES, key_share=True)
        current = (await self.execute(stmt)).scalar_one_or_none()
        if current is not None and current == fence.fencing:
            # владение — только строка аренды; открытая история его не подтверждает (D-355)
            owner = select(LEASES.c.lease_id).where(
                LEASES.c.lease_id == fence.lease_id,
                LEASES.c.identity_id == fence.identity_id,
                LEASES.c.token == fence.token,
                LEASES.c.expires_at > func.statement_timestamp(),
            )
            if (await self.execute(owner)).scalar_one_or_none() is not None:
                return
        raise LeaseOwnershipLost(
            fence.lease_id, "fence", identity_id=fence.identity_id, fencing=fence.fencing
        )

    async def operation_snapshot(self, fence: LeaseFence) -> OperationSnapshot:
        """I6.1: fence, аккаунт, истёкшие факторы и время базы одним запросом."""
        i, rs = IDENTITIES.c, REGION_STATES.c
        expired = (
            select(func.array_agg(rs.key))
            .where(
                rs.identity_id == fence.identity_id,
                rs.space_id == self.space.id,
                rs.region == "verification",
                rs.state == VerificationState.VERIFIED,
                rs.until <= func.now(),
            )
            .scalar_subquery()
        )
        owner = select(literal(1)).where(
            LEASES.c.lease_id == fence.lease_id,
            LEASES.c.identity_id == fence.identity_id,
            LEASES.c.token == fence.token,
            LEASES.c.expires_at > func.now(),
        )
        row = (
            (
                await self.execute(
                    select(
                        IDENTITIES,
                        func.now().label("snapshot_now"),
                        expired.label("expired_factors"),
                        owner.exists().label("owns_lease"),
                    )
                    .where(i.id == fence.identity_id, i.space_id == self.space.id)
                    .with_for_update(of=IDENTITIES, key_share=True)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("identity", fence.identity_id)
        if row["fencing_seq"] != fence.fencing or not row["owns_lease"]:
            raise LeaseOwnershipLost(
                fence.lease_id, "fence", identity_id=fence.identity_id, fencing=fence.fencing
            )
        return OperationSnapshot(
            identity=IdentityRow(**{f: row[f] for f in IDENTITY_FIELDS}),
            expired_factors=tuple(sorted(row["expired_factors"] or ())),
            now=row["snapshot_now"],
        )

    async def current_fencing(self, identity_id: UUID, *, lock: bool = False) -> int | None:
        stmt = select(IDENTITIES.c.fencing_seq).where(
            IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id
        )
        if lock:
            stmt = stmt.with_for_update(read=True)
        value: int | None = (await self.execute(stmt)).scalar_one_or_none()
        return value

    async def revoke_leases(self, identity_id: UUID, *, lease_id: UUID | None = None) -> list[LeaseRow]:
        await self.lock_identities([identity_id])
        live = [
            row for row in await self.live_leases(identity_id) if lease_id is None or row.lease_id == lease_id
        ]
        revoked: list[LeaseRow] = []
        for current in live:
            await close_lease_use(self, current)
            row = (
                (
                    await self.execute(
                        delete(LEASES)
                        .where(
                            LEASES.c.lease_id == current.lease_id,
                            LEASES.c.space_id == self.space.id,
                            LEASES.c.expires_at > func.now(),
                        )
                        .returning(*LEASES.c)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                continue
            closed = await self.execute(
                update(HISTORY)
                .where(HISTORY.c.lease_id == row["lease_id"], HISTORY.c.released_at.is_(None))
                .values(released_at=func.now(), end_reason=LeaseEndReason.REVOKED)
            )
            if row["exclusive"] and closed.rowcount:  # type: ignore[attr-defined]
                await self._record_throttle_recovery_end(identity_id, await self.now())
            revoked.append(_lease_row(row))
        if any(row.exclusive for row in revoked):
            # Отзыв эксклюзивной аренды отсекает её опоздавшие записи номером. Отзыв
            # неэксклюзивной номер не трогает: он выбил бы остальных держателей (D-355).
            await self.execute(
                update(IDENTITIES)
                .where(IDENTITIES.c.id == identity_id)
                .values(fencing_seq=IDENTITIES.c.fencing_seq + 1)
            )
        return revoked

    async def get_credentials(self, identity_id: UUID) -> dict[str, Any] | None:
        found = await self.get_credential(identity_id, "default", "default")
        return found[0] if found is not None else None

    async def get_session(self, identity_id: UUID, slot: str) -> tuple[dict[str, Any], str] | None:
        record = await self.get_session_record(identity_id, slot)
        return None if record is None else (record[0], record[1])

    async def get_session_record(
        self, identity_id: UUID, slot: str
    ) -> tuple[dict[str, Any], str, int] | None:
        c = SESSIONS.c
        row = (
            (
                await self.execute(
                    select(c.payload, c.status, c.revision).where(
                        c.identity_id == identity_id,
                        c.slot == slot,
                        c.space_id == self.space.id,
                        c.status != SessionStatus.REVOKED,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return row["payload"], row["status"], int(row["revision"])

    async def access_metadata(
        self, identity_id: UUID
    ) -> tuple[CredentialMetadataRow, list[SessionMetadataRow]]:
        credential_row = (
            await self.execute(
                select(
                    CREDENTIALS.c.version,
                    CREDENTIALS.c.updated_at,
                    CREDENTIALS.c.last_verified_at,
                    CREDENTIALS.c.last_rejected_at,
                    CREDENTIALS.c.reject_code,
                ).where(
                    CREDENTIALS.c.identity_id == identity_id,
                    CREDENTIALS.c.space_id == self.space.id,
                    CREDENTIALS.c.kind == "default",
                    CREDENTIALS.c.name == "default",
                )
            )
        ).one_or_none()
        credential = CredentialMetadataRow(
            credential_row is not None,
            credential_row.version if credential_row is not None else None,
            credential_row.updated_at if credential_row is not None else None,
            credential_row.last_verified_at if credential_row is not None else None,
            credential_row.last_rejected_at if credential_row is not None else None,
            credential_row.reject_code if credential_row is not None else None,
        )
        rows = await self.execute(
            select(
                SESSIONS.c.slot,
                SESSIONS.c.status,
                SESSIONS.c.expires_at,
                SESSIONS.c.version,
                SESSIONS.c.written_by_fencing,
                SESSIONS.c.updated_at,
                SESSIONS.c.last_verified_at,
                SESSIONS.c.last_rejected_at,
                SESSIONS.c.reject_code,
            )
            .where(
                SESSIONS.c.identity_id == identity_id,
                SESSIONS.c.space_id == self.space.id,
                SESSIONS.c.status != SessionStatus.REVOKED,
            )
            .order_by(SESSIONS.c.slot)
        )
        return credential, [
            SessionMetadataRow(
                row.slot,
                row.status,
                row.expires_at,
                row.version,
                row.written_by_fencing,
                row.updated_at,
                row.last_verified_at,
                row.last_rejected_at,
                row.reject_code,
            )
            for row in rows
        ]

    # --------------------------------------------------------- квоты

    async def charge_quotas(
        self,
        identity_id: UUID,
        charges: Sequence[QuotaCharge],
        *,
        idempotency: IdempotencyRequest | None = None,
    ) -> ChargeOutcome:
        # I6.1: одна квота без ключа идемпотентности откатывать нечего — точка сохранения не нужна
        if idempotency is None and len(charges) <= 1:
            return await self._charge_single(identity_id, charges)
        savepoint = await self.session.begin_nested()
        try:
            claim: IdempotencyClaim | None = None
            if idempotency is not None:
                claim = await self.claim_idempotency_key(idempotency)
                if not claim.claimed:
                    await savepoint.rollback()
                    return ChargeOutcome(duplicate=True, claim=claim)
            reached: list[QuotaWindow] = []
            for charge in charges:
                window_start = func.date_bin(
                    timedelta(seconds=charge.window_seconds),
                    func.now(),
                    sa_cast(charge.origin, DateTime(timezone=True)),
                )
                stmt = insert(QUOTAS).values(
                    identity_id=identity_id,
                    kind=charge.kind,
                    window_seconds=charge.window_seconds,
                    window_start=window_start,
                    space_id=self.space.id,
                    used=1,
                )
                upsert = stmt.on_conflict_do_update(
                    index_elements=[
                        QUOTAS.c.identity_id,
                        QUOTAS.c.kind,
                        QUOTAS.c.window_seconds,
                        QUOTAS.c.window_start,
                    ],
                    set_={"used": QUOTAS.c.used + 1},
                    where=QUOTAS.c.used < charge.limit,
                ).returning(QUOTAS.c.used, QUOTAS.c.window_start)
                row = (await self.execute(upsert)).one_or_none()
                if row is None:
                    start = (await self.execute(select(window_start))).scalar_one()
                    await savepoint.rollback()
                    return ChargeOutcome(
                        exhausted=QuotaWindow(charge.kind, charge.window_seconds, start, charge.limit)
                    )
                if row.used >= charge.limit:
                    reached.append(
                        QuotaWindow(charge.kind, charge.window_seconds, row.window_start, row.used)
                    )
            await savepoint.commit()
            return ChargeOutcome(reached=tuple(reached), claim=claim)
        except BaseException:
            if savepoint.is_active:
                await savepoint.rollback()
            raise

    async def _charge_single(self, identity_id: UUID, charges: Sequence[QuotaCharge]) -> ChargeOutcome:
        """Списать не больше одной квоты без точки сохранения (`I6.1`): откатывать нечего."""
        if not charges:
            return ChargeOutcome()
        (charge,) = charges
        window_start = func.date_bin(
            timedelta(seconds=charge.window_seconds),
            func.now(),
            sa_cast(charge.origin, DateTime(timezone=True)),
        )
        upsert = (
            insert(QUOTAS)
            .values(
                identity_id=identity_id,
                kind=charge.kind,
                window_seconds=charge.window_seconds,
                window_start=window_start,
                space_id=self.space.id,
                used=1,
            )
            .on_conflict_do_update(
                index_elements=[
                    QUOTAS.c.identity_id,
                    QUOTAS.c.kind,
                    QUOTAS.c.window_seconds,
                    QUOTAS.c.window_start,
                ],
                set_={"used": QUOTAS.c.used + 1},
                where=QUOTAS.c.used < charge.limit,
            )
            .returning(QUOTAS.c.used, QUOTAS.c.window_start)
        )
        row = (await self.execute(upsert)).one_or_none()
        if row is None:  # окно исчерпано: списания не было, откатывать нечего
            start = (await self.execute(select(window_start))).scalar_one()
            return ChargeOutcome(
                exhausted=QuotaWindow(charge.kind, charge.window_seconds, start, charge.limit)
            )
        reached = (
            (QuotaWindow(charge.kind, charge.window_seconds, row.window_start, row.used),)
            if row.used >= charge.limit
            else ()
        )
        return ChargeOutcome(reached=reached)

    async def bump_pacing(self, identity_id: UUID, charge: QuotaCharge) -> bool:
        window_start = func.date_bin(
            timedelta(seconds=charge.window_seconds),
            func.now(),
            sa_cast(charge.origin, DateTime(timezone=True)),
        )
        stmt = insert(QUOTAS).values(
            identity_id=identity_id,
            kind=charge.kind,
            window_seconds=charge.window_seconds,
            window_start=window_start,
            space_id=self.space.id,
            used=1,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=[
                QUOTAS.c.identity_id,
                QUOTAS.c.kind,
                QUOTAS.c.window_seconds,
                QUOTAS.c.window_start,
            ],
            set_={"used": QUOTAS.c.used + 1},
        ).returning(QUOTAS.c.used, QUOTAS.c.window_start)
        row = (await self.execute(upsert)).one()
        if row.used < charge.limit:
            return False
        await self.execute(
            update(QUOTAS)
            .where(
                QUOTAS.c.identity_id == identity_id,
                QUOTAS.c.kind == charge.kind,
                QUOTAS.c.window_seconds == charge.window_seconds,
                QUOTAS.c.window_start == row.window_start,
            )
            .values(used=0)
        )
        return True

    async def quota_usage(self, identity_id: UUID) -> list[QuotaWindow]:
        rows = await self.execute(
            select(QUOTAS.c.kind, QUOTAS.c.window_seconds, QUOTAS.c.window_start, QUOTAS.c.used)
            .where(
                QUOTAS.c.identity_id == identity_id,
                QUOTAS.c.space_id == self.space.id,
                QUOTAS.c.window_start + func.make_interval(0, 0, 0, 0, 0, 0, QUOTAS.c.window_seconds)
                > func.now(),
            )
            .order_by(QUOTAS.c.kind, QUOTAS.c.window_seconds)
        )
        return [QuotaWindow(r.kind, r.window_seconds, r.window_start, r.used) for r in rows]

    # --------------------------------------------------------- идемпотентность (IMP-03)

    async def claim_idempotency_key(self, request: IdempotencyRequest) -> IdempotencyClaim:
        keys = OPERATION_KEYS.c
        stmt = insert(OPERATION_KEYS).values(
            namespace=request.namespace,
            key=request.key,
            identity_id=request.owner_identity_id,
            space_id=self.space.id,
            operation=request.operation,
            fingerprint_version=FINGERPRINT_VERSION,
            fingerprint=request.fingerprint,
            attempt=1,
            outcome=None,
            expires_at=func.now() + request.ttl,
        )
        expired = keys.expires_at <= func.now()
        same_command = and_(
            keys.operation == stmt.excluded.operation,
            or_(
                and_(keys.fingerprint_version == LEGACY_FINGERPRINT_VERSION, literal(request.allow_legacy)),
                and_(
                    keys.fingerprint_version != LEGACY_FINGERPRINT_VERSION,
                    keys.fingerprint == request.fingerprint,
                ),
            ),
        )
        # Конкурент с тем же ключом ждёт на конфликте до коммита победителя; его откат освобождает ключ.
        upsert = stmt.on_conflict_do_update(
            index_elements=[keys.namespace, keys.key],
            set_={
                "identity_id": stmt.excluded.identity_id,
                "space_id": stmt.excluded.space_id,
                "operation": stmt.excluded.operation,
                "fingerprint_version": stmt.excluded.fingerprint_version,
                "fingerprint": stmt.excluded.fingerprint,
                "attempt": case((expired, 1), else_=keys.attempt + 1),
                "outcome": None,
                "result_type": None,
                "result_version": None,
                "result": None,
                "created_at": case((expired, func.now()), else_=keys.created_at),
                "expires_at": stmt.excluded.expires_at,
            },
            where=or_(expired, and_(keys.outcome == "failed", same_command)),
        ).returning(keys.attempt)
        for _ in range(3):
            attempt = (await self.execute(upsert)).scalar_one_or_none()
            if attempt is not None:
                return IdempotencyClaim(
                    True, attempt, "failed" if attempt > 1 else None, request.owner_identity_id
                )
            row = (
                await self.execute(
                    select(
                        keys.operation,
                        keys.fingerprint_version,
                        keys.fingerprint,
                        keys.attempt,
                        keys.outcome,
                        keys.identity_id,
                        keys.result_type,
                        keys.result_version,
                        keys.result,
                    )
                    .where(keys.namespace == request.namespace, keys.key == request.key)
                    # повтор держит строку ключа до конца транзакции: команды с одним ключом идут по очереди
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:  # запись удалена чисткой между двумя запросами — занять заново
                continue
            if row.operation != request.operation or (
                (row.fingerprint_version == LEGACY_FINGERPRINT_VERSION and not request.allow_legacy)
                or (
                    row.fingerprint_version != LEGACY_FINGERPRINT_VERSION
                    and row.fingerprint != request.fingerprint
                )
            ):
                raise IdempotencyConflict(row.operation)
            return IdempotencyClaim(
                False,
                row.attempt,
                row.outcome,
                row.identity_id,
                row.result_type,
                row.result_version,
                row.result,
            )
        raise ConcurrentModification("idempotency_key", request.operation)

    async def complete_idempotency_key(
        self,
        namespace: str,
        key: str,
        outcome: str,
        *,
        result_type: str | None = None,
        result_version: int | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        await self.execute(
            update(OPERATION_KEYS)
            .where(
                OPERATION_KEYS.c.namespace == namespace,
                OPERATION_KEYS.c.key == key,
                OPERATION_KEYS.c.space_id == self.space.id,
            )
            .values(
                outcome=outcome,
                result_type=result_type,
                result_version=result_version,
                result=dict(result) if result is not None else None,
            )
        )

    # --------------------------------------------------------- здоровье аккаунта

    async def add_error_score(self, identity_id: UUID, delta: float) -> float:
        score: float = (
            await self.execute(
                update(IDENTITIES)
                .where(IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id)
                .values(error_score=func.greatest(0.0, IDENTITIES.c.error_score + delta))
                .returning(IDENTITIES.c.error_score)
            )
        ).scalar_one()
        return score

    async def decay_error_score(self, identity_id: UUID, factor: float) -> None:
        await self.execute(
            update(IDENTITIES)
            .where(
                IDENTITIES.c.id == identity_id,
                IDENTITIES.c.space_id == self.space.id,
                IDENTITIES.c.error_score > 0,
            )
            .values(
                error_score=case(
                    (IDENTITIES.c.error_score * factor < 0.01, 0.0), else_=IDENTITIES.c.error_score * factor
                )
            )
        )

    async def set_session_status(self, identity_id: UUID, slot: str, status: str) -> None:
        await self.execute(
            update(SESSIONS)
            .where(
                SESSIONS.c.identity_id == identity_id,
                SESSIONS.c.slot == slot,
                SESSIONS.c.space_id == self.space.id,
                SESSIONS.c.status != SessionStatus.REVOKED,
            )
            .values(status=status, updated_at=func.now())
        )

    # --------------------------------------------------------- прокси

    async def proxy_group(self, name: str) -> ProxyGroupRow | None:
        if name in self._proxy_group_cache:
            return self._proxy_group_cache[name]
        row = (
            (
                await self.execute(
                    select(PROXY_GROUPS).where(
                        PROXY_GROUPS.c.space_id == self.space.id, PROXY_GROUPS.c.name == name
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        result = _proxy_group_row(row) if row else None
        self._proxy_group_cache[name] = result
        return result

    async def proxy_store_group(self, row: ProxyGroupRow) -> None:
        if row.space_id != self.space.id:
            raise SpaceMismatch("proxy group belongs to another space")
        values = {f.name: getattr(row, f.name) for f in fields(row)}
        values.update(
            title=row.title or row.name,
            created_at=row.created_at or func.now(),
            updated_at=row.updated_at or func.now(),
        )
        stmt = insert(PROXY_GROUPS).values(**values)
        await self.execute(
            stmt.on_conflict_do_update(
                index_elements=[PROXY_GROUPS.c.space_id, PROXY_GROUPS.c.name],
                set_={
                    key: stmt.excluded[key] for key in values if key not in {"space_id", "name", "created_at"}
                },
            )
        )
        self._proxy_group_cache[row.name] = row

    async def proxy_list_groups(self) -> list[ProxyGroupRow]:
        rows = await self.execute(
            select(PROXY_GROUPS).where(PROXY_GROUPS.c.space_id == self.space.id).order_by(PROXY_GROUPS.c.name)
        )
        return [_proxy_group_row(row) for row in rows.mappings()]

    async def proxy_delete_group(self, name: str) -> bool:
        stmt = (
            delete(PROXY_GROUPS)
            .where(PROXY_GROUPS.c.space_id == self.space.id, PROXY_GROUPS.c.name == name)
            .where(
                ~select(PROXIES.c.id)
                .where(PROXIES.c.space_id == self.space.id, PROXIES.c.pool == name)
                .exists()
            )
            .returning(PROXY_GROUPS.c.name)
        )
        removed = (await self.execute(stmt)).scalar_one_or_none() is not None
        if removed:
            self._proxy_group_cache.pop(name, None)
        return removed

    async def get_service_proxy_policy(self, service: str) -> ServiceProxyPolicyRow | None:
        table = SERVICE_PROXY_POLICIES
        row = (await self.execute(select(table).where(table.c.service == service))).mappings().one_or_none()
        return ServiceProxyPolicyRow(**row) if row is not None else None

    async def put_service_proxy_policy(
        self, service: str, settings: dict[str, Any], *, expected_revision: int, actor: str
    ) -> ServiceProxyPolicyRow:
        if (
            await self.execute(select(ServiceRecord.name).where(ServiceRecord.name == service))
        ).scalar_one_or_none() is None:
            raise NotFound("service", service)
        table = SERVICE_PROXY_POLICIES
        values = dict(
            settings=settings, revision=expected_revision + 1, updated_by=actor, updated_at=func.now()
        )
        if expected_revision == 0:
            stmt = insert(table).values(service=service, **values).on_conflict_do_nothing()
            row = (await self.execute(stmt.returning(table))).mappings().one_or_none()
        else:
            change = update(table).where(table.c.service == service, table.c.revision == expected_revision)
            row = (await self.execute(change.values(**values).returning(table))).mappings().one_or_none()
        if row is None:
            raise ConcurrentModification("service_proxy_policy", service)
        return ServiceProxyPolicyRow(**row)

    async def proxy_group_proxies(self, group: str) -> list[ProxyRow]:
        rows = (
            await self.execute(
                select(PROXIES)
                .where(PROXIES.c.space_id == self.space.id, PROXIES.c.pool == group)
                .order_by(PROXIES.c.id)
            )
        ).mappings()
        return [_proxy_row(row) for row in rows]

    async def proxy_lock_rows(self, ids: Sequence[UUID]) -> None:
        if ids:
            await self.execute(
                select(PROXIES.c.id)
                .where(PROXIES.c.space_id == self.space.id, _any_of(PROXIES.c.id, sorted(set(ids))))
                .order_by(PROXIES.c.id)
                .with_for_update()
            )

    async def proxy_bindings(
        self, *, identity_id: UUID | None = None, proxy_id: UUID | None = None, group: str | None = None
    ) -> list[ProxyBindingRow]:
        stmt = select(
            BINDINGS.c.identity_id, BINDINGS.c.proxy_id, BINDINGS.c.bound_at, BINDINGS.c.allocation_id
        ).where(BINDINGS.c.space_id == self.space.id)
        if identity_id is not None:
            stmt = stmt.where(BINDINGS.c.identity_id == identity_id)
        if proxy_id is not None:
            stmt = stmt.where(BINDINGS.c.proxy_id == proxy_id)
        if group is not None:
            stmt = stmt.join(PROXIES, PROXIES.c.id == BINDINGS.c.proxy_id).where(PROXIES.c.pool == group)
        return [
            ProxyBindingRow(**row)
            for row in (await self.execute(stmt.order_by(BINDINGS.c.identity_id))).mappings()
        ]

    async def proxy_store_binding(self, identity_id: UUID, allocation: ProxyAllocationRow | None) -> None:
        if allocation is None:
            await self.execute(
                delete(BINDINGS).where(
                    BINDINGS.c.identity_id == identity_id, BINDINGS.c.space_id == self.space.id
                )
            )
            return
        if (
            allocation.identity_id != identity_id
            or allocation.space_id != self.space.id
            or allocation.state != "bound"
        ):
            raise ValidationFailed("invalid proxy binding allocation")
        stmt = insert(BINDINGS).values(
            identity_id=identity_id,
            space_id=self.space.id,
            proxy_id=allocation.proxy_id,
            allocation_id=allocation.id,
        )
        await self.execute(
            stmt.on_conflict_do_update(
                index_elements=[BINDINGS.c.identity_id],
                set_={
                    "proxy_id": allocation.proxy_id,
                    "allocation_id": allocation.id,
                    "bound_at": case(
                        (BINDINGS.c.proxy_id == allocation.proxy_id, BINDINGS.c.bound_at), else_=func.now()
                    ),
                },
                where=BINDINGS.c.space_id == self.space.id,
            )
        )

    async def proxy_allocation(self, allocation_id: UUID) -> ProxyAllocationRow | None:
        row = (
            (
                await self.execute(
                    select(PROXY_ALLOCATIONS).where(
                        PROXY_ALLOCATIONS.c.id == allocation_id, PROXY_ALLOCATIONS.c.space_id == self.space.id
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _proxy_allocation_row(row) if row else None

    async def proxy_allocations(
        self,
        *,
        identity_id: UUID | None = None,
        proxy_id: UUID | None = None,
        include_released: bool = False,
        limit: int | None = None,
    ) -> list[ProxyAllocationRow]:
        stmt = select(PROXY_ALLOCATIONS).where(PROXY_ALLOCATIONS.c.space_id == self.space.id)
        if not include_released:
            stmt = stmt.where(PROXY_ALLOCATIONS.c.state != "released")
        if identity_id is not None:
            stmt = stmt.where(PROXY_ALLOCATIONS.c.identity_id == identity_id)
        if proxy_id is not None:
            stmt = stmt.where(PROXY_ALLOCATIONS.c.proxy_id == proxy_id)
        stmt = stmt.order_by(PROXY_ALLOCATIONS.c.id)
        if limit is not None:
            stmt = stmt.limit(limit)
        return [_proxy_allocation_row(row) for row in (await self.execute(stmt)).mappings()]

    async def proxy_cleanup_page(
        self, limit: int, *, after: UUID | None = None, until: UUID | None = None
    ) -> tuple[list[ProxyAllocationRow], UUID | None]:
        a = PROXY_ALLOCATIONS.c
        conditions = [
            a.space_id == self.space.id,
            a.state.in_(
                [
                    literal("reserved", literal_execute=True),
                    literal("draining", literal_execute=True),
                ]
            ),
        ]
        if until is None:
            until = (
                await self.execute(select(a.id).where(*conditions).order_by(a.id.desc()).limit(1))
            ).scalar_one_or_none()
        if until is None:
            return [], None
        conditions.append(a.id <= until)
        if after is not None:
            conditions.append(a.id > after)
        rows = (
            await self.execute(select(PROXY_ALLOCATIONS).where(*conditions).order_by(a.id).limit(limit))
        ).mappings()
        return [_proxy_allocation_row(row) for row in rows], until

    async def proxy_cleanup_lock_rows(self, rows: Sequence[ProxyAllocationRow]) -> set[UUID]:
        if not rows:
            return set()
        identities = set(
            (
                await self.execute(
                    select(IDENTITIES.c.id)
                    .where(
                        IDENTITIES.c.space_id == self.space.id,
                        _any_of(IDENTITIES.c.id, sorted({row.identity_id for row in rows})),
                    )
                    .order_by(IDENTITIES.c.id)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        proxies = await self.proxy_lock_rows_skip_locked(
            sorted({row.proxy_id for row in rows if row.identity_id in identities})
        )
        return {row.id for row in rows if row.identity_id in identities and row.proxy_id in proxies}

    async def proxy_history_page(
        self, limit: int, *, after: UUID | None = None, until: UUID | None = None
    ) -> tuple[list[LeaseHistoryRow], UUID | None]:
        h = HISTORY.c
        conditions = [h.space_id == self.space.id, h.released_at.is_(None)]
        if until is None:
            until = (
                await self.execute(select(h.lease_id).where(*conditions).order_by(h.lease_id.desc()).limit(1))
            ).scalar_one_or_none()
        if until is None:
            return [], None
        conditions.append(h.lease_id <= until)
        if after is not None:
            conditions.append(h.lease_id > after)
        rows = (
            await self.execute(
                select(*(h[f] for f in LEASE_HISTORY_FIELDS))
                .where(*conditions)
                .order_by(h.lease_id)
                .limit(limit)
            )
        ).mappings()
        return [LeaseHistoryRow(**{f: row[f] for f in LEASE_HISTORY_FIELDS}) for row in rows], until

    async def proxy_close_orphan_history(
        self, rows: Sequence[LeaseHistoryRow]
    ) -> list[tuple[LeaseHistoryRow, bool]]:
        if not rows:
            return []
        ids = sorted({row.identity_id for row in rows})
        present = set(
            (
                await self.execute(
                    select(IDENTITIES.c.id).where(
                        IDENTITIES.c.space_id == self.space.id, _any_of(IDENTITIES.c.id, ids)
                    )
                )
            ).scalars()
        )
        locked = set(
            (
                await self.execute(
                    select(IDENTITIES.c.id)
                    .where(IDENTITIES.c.space_id == self.space.id, _any_of(IDENTITIES.c.id, ids))
                    .order_by(IDENTITIES.c.id)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        # Удалённая identity не владеет canonical lease; занятая существующая пропускается.
        eligible = [
            row.lease_id for row in rows if row.identity_id in locked or row.identity_id not in present
        ]
        if not eligible:
            return []
        h, lease = HISTORY.c, LEASES.c
        canonical = (
            select(lease.lease_id)
            .where(
                lease.space_id == h.space_id, lease.identity_id == h.identity_id, lease.lease_id == h.lease_id
            )
            .correlate(HISTORY)
            .exists()
        )
        candidates = list(
            (
                await self.execute(
                    select(h.lease_id)
                    .where(
                        h.space_id == self.space.id,
                        _any_of(h.lease_id, eligible),
                        h.proxy_allocation_id.is_not(None),
                        h.released_at.is_(None),
                        ~canonical,
                    )
                    .order_by(h.lease_id)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        if not candidates:
            return []
        closed = (
            await self.execute(
                update(HISTORY)
                .where(
                    h.space_id == self.space.id,
                    _any_of(h.lease_id, candidates),
                    h.released_at.is_(None),
                    ~canonical,
                )
                .values(released_at=func.now(), end_reason=LeaseEndReason.LOST)
                .returning(*(h[f] for f in LEASE_HISTORY_FIELDS))
            )
        ).mappings()
        return [
            (LeaseHistoryRow(**{f: row[f] for f in LEASE_HISTORY_FIELDS}), row["identity_id"] in locked)
            for row in closed
        ]

    async def proxy_counter_page(
        self, limit: int, *, after: UUID | None = None, until: UUID | None = None
    ) -> tuple[list[tuple[UUID, str]], UUID | None]:
        p = PROXIES.c
        conditions = [p.space_id == self.space.id]
        if until is None:
            until = (
                await self.execute(select(p.id).where(*conditions).order_by(p.id.desc()).limit(1))
            ).scalar_one_or_none()
        if until is None:
            return [], None
        conditions.append(p.id <= until)
        if after is not None:
            conditions.append(p.id > after)
        rows = await self.execute(select(p.id, p.pool).where(*conditions).order_by(p.id).limit(limit))
        return [(row.id, row.pool) for row in rows], until

    async def proxy_lock_rows_skip_locked(self, ids: Sequence[UUID]) -> set[UUID]:
        if not ids:
            return set()
        return set(
            (
                await self.execute(
                    select(PROXIES.c.id)
                    .where(PROXIES.c.space_id == self.space.id, _any_of(PROXIES.c.id, sorted(set(ids))))
                    .order_by(PROXIES.c.id)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )

    async def proxy_store_allocation(self, row: ProxyAllocationRow) -> None:
        if row.space_id != self.space.id:
            raise SpaceMismatch("proxy allocation belongs to another space")
        values = {f.name: getattr(row, f.name) for f in fields(row)}
        mutable = {
            key: value
            for key, value in values.items()
            if key not in {"id", "space_id", "identity_id", "proxy_id", "created_at"}
        }
        stmt = insert(PROXY_ALLOCATIONS).values(**values)
        result = await self.execute(
            stmt.on_conflict_do_update(
                index_elements=[PROXY_ALLOCATIONS.c.id],
                set_=mutable,
                where=and_(
                    PROXY_ALLOCATIONS.c.space_id == self.space.id,
                    PROXY_ALLOCATIONS.c.identity_id == row.identity_id,
                    PROXY_ALLOCATIONS.c.proxy_id == row.proxy_id,
                ),
            )
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            raise ValidationFailed("invalid proxy allocation scope")

    async def proxy_set_counters(self, proxy_id: UUID, *, bound: int, reserved: int, draining: int) -> None:
        if not await self.update_proxy(
            proxy_id, {"bound_count": bound, "reserved_count": reserved, "draining_count": draining}
        ):
            raise NotFound("proxy", proxy_id)

    async def proxy_allocation_in_use(
        self, allocation_id: UUID, *, excluding_lease_id: UUID | None = None
    ) -> bool:
        stmt = (
            select(LEASES.c.lease_id)
            .join(PROXY_ALLOCATIONS, PROXY_ALLOCATIONS.c.identity_id == LEASES.c.identity_id)
            .where(
                LEASES.c.space_id == self.space.id,
                PROXY_ALLOCATIONS.c.space_id == self.space.id,
                PROXY_ALLOCATIONS.c.id == allocation_id,
                LEASES.c.expires_at > func.now(),
                or_(
                    LEASES.c.proxy_allocation_id == allocation_id,
                    LEASES.c.lease_id == PROXY_ALLOCATIONS.c.owner_lease_id,
                ),
            )
        )
        if excluding_lease_id is not None:
            stmt = stmt.where(LEASES.c.lease_id != excluding_lease_id)
        return bool((await self.execute(select(stmt.exists()))).scalar_one())

    async def proxy_use_leases(self, allocation: ProxyAllocationRow) -> list[LeaseRow]:
        if allocation.space_id != self.space.id:
            return []
        rows = await self.execute(
            select(LEASES)
            .where(
                LEASES.c.space_id == self.space.id,
                LEASES.c.identity_id == allocation.identity_id,
                or_(
                    LEASES.c.proxy_allocation_id == allocation.id,
                    LEASES.c.lease_id == allocation.owner_lease_id,
                ),
            )
            .order_by(LEASES.c.expires_at, LEASES.c.lease_id)
        )
        return [_lease_row(row) for row in rows.mappings()]

    async def proxy_attach_lease(
        self, fence: LeaseFence, allocation: ProxyAllocationRow, *, request: dict[str, Any] | None = None
    ) -> None:
        await self.check_fence(fence)
        if allocation.identity_id != fence.identity_id or allocation.space_id != self.space.id:
            raise ValidationFailed("invalid allocation lease")
        values = {
            "proxy_id": allocation.proxy_id,
            "proxy_allocation_id": allocation.id,
            "proxy_request": request,
        }
        attached = await self.execute(
            update(LEASES)
            .where(
                LEASES.c.space_id == self.space.id,
                LEASES.c.lease_id == fence.lease_id,
                LEASES.c.token == fence.token,
            )
            .values(**values)
        )
        if not attached.rowcount:  # type: ignore[attr-defined]
            raise ValidationFailed("invalid allocation lease")
        await self.execute(
            update(HISTORY)
            .where(HISTORY.c.space_id == self.space.id, HISTORY.c.lease_id == fence.lease_id)
            .values(**values)
        )

    async def proxy_has_live_leases(self) -> bool:
        stmt = (
            select(HISTORY.c.lease_id)
            .join(LEASES, LEASES.c.lease_id == HISTORY.c.lease_id)
            .where(
                HISTORY.c.space_id == self.space.id,
                HISTORY.c.released_at.is_(None),
                # открытая история без строки аренды — потерянная запись, а не живая аренда (D-355)
                LEASES.c.expires_at > func.now(),
            )
        )
        return bool((await self.execute(select(stmt.exists()))).scalar_one())

    async def insert_proxy(self, row: NewProxy) -> tuple[UUID, bool]:
        await self._proxy_ensure_groups([row.pool])
        stmt = (
            insert(PROXIES)
            .values(
                id=row.id,
                space_id=self.space.id,
                pool=row.pool,
                scheme=row.scheme,
                host=row.host,
                port=row.port,
                fingerprint=row.fingerprint,
                max_identities=row.max_identities,
                kind=self._proxy_insert_kind(row),
                country=row.country,
                country_source=row.country_source,
                payload=row.secret,
            )
            .on_conflict_do_nothing(index_elements=[PROXIES.c.space_id, PROXIES.c.fingerprint])
            .returning(PROXIES.c.id)
        )
        created: UUID | None = (await self.execute(stmt)).scalar_one_or_none()
        if created is not None:
            return created, True
        existing: UUID = (
            await self.execute(
                select(PROXIES.c.id).where(
                    PROXIES.c.space_id == self.space.id, PROXIES.c.fingerprint == row.fingerprint
                )
            )
        ).scalar_one()
        return existing, False

    async def insert_proxies(self, rows: Sequence[NewProxy]) -> list[tuple[ProxyRow, bool]]:
        await self._proxy_ensure_groups(sorted({row.pool for row in rows}))
        if not rows:
            return []
        known = await self._proxies_by_fingerprint({row.fingerprint for row in rows})
        pending: dict[str, NewProxy] = {}
        for row in rows:
            if row.fingerprint not in known:
                pending.setdefault(row.fingerprint, row)  # повтор адреса в пачке: первая запись
        inserted: dict[str, ProxyRow] = {}
        if pending:
            stmt = (
                insert(PROXIES)
                .values(
                    [
                        {
                            "id": row.id,
                            "space_id": self.space.id,
                            "pool": row.pool,
                            "scheme": row.scheme,
                            "host": row.host,
                            "port": row.port,
                            "fingerprint": row.fingerprint,
                            "max_identities": row.max_identities,
                            "kind": self._proxy_insert_kind(row),
                            "country": row.country,
                            "country_source": row.country_source,
                            "payload": row.secret,
                        }
                        for row in pending.values()
                    ]
                )
                .on_conflict_do_nothing(index_elements=[PROXIES.c.space_id, PROXIES.c.fingerprint])
                .returning(PROXIES)
            )
            inserted = {r["fingerprint"]: _proxy_row(r) for r in (await self.execute(stmt)).mappings()}
            raced = pending.keys() - inserted.keys()
            if raced:  # адрес вставила параллельная транзакция между чтением и вставкой
                known.update(await self._proxies_by_fingerprint(raced))
        results: list[tuple[ProxyRow, bool]] = []
        for row in rows:
            created = inserted.get(row.fingerprint)
            if created is not None:
                results.append((created, pending[row.fingerprint] is row))
            else:
                found = known[row.fingerprint]
                results.append((found, False))
        return results

    async def _proxies_by_fingerprint(self, fingerprints: Iterable[str]) -> dict[str, ProxyRow]:
        stmt = select(PROXIES).where(
            PROXIES.c.space_id == self.space.id, _any_of(PROXIES.c.fingerprint, sorted(fingerprints))
        )
        return {r["fingerprint"]: _proxy_row(r) for r in (await self.execute(stmt)).mappings()}

    def _proxy_insert_kind(self, row: NewProxy) -> Any:
        if row.kind is not None:
            return row.kind
        return (
            select(PROXY_GROUPS.c.default_kind)
            .where(PROXY_GROUPS.c.space_id == self.space.id, PROXY_GROUPS.c.name == row.pool)
            .scalar_subquery()
        )

    async def _proxy_ensure_groups(self, names: Sequence[str]) -> None:
        if names:
            for name in names:
                self._proxy_group_cache.pop(name, None)
            await self.execute(
                insert(PROXY_GROUPS)
                .values(
                    [{"space_id": self.space.id, "name": name, "title": name} for name in sorted(set(names))]
                )
                .on_conflict_do_nothing(index_elements=[PROXY_GROUPS.c.space_id, PROXY_GROUPS.c.name])
            )

    async def get_proxy(self, proxy_id: UUID) -> ProxyRow | None:
        row = (
            (
                await self.execute(
                    select(PROXIES).where(PROXIES.c.id == proxy_id, PROXIES.c.space_id == self.space.id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return _proxy_row(row) if row else None

    async def update_proxy(
        self, proxy_id: UUID, values: dict[str, Any], expected: dict[str, Any] | None = None
    ) -> bool:
        if {"scheme", "host", "port", "pool", "max_identities"} & values.keys():
            await validate_proxy_change(self, proxy_id, values)
        if "pool" in values:
            target = await self.proxy_group(values["pool"])
            if target is None:
                await self._proxy_ensure_groups([values["pool"]])
        stmt = (
            update(PROXIES)
            .where(PROXIES.c.id == proxy_id, PROXIES.c.space_id == self.space.id)
            .values(**values)
        )
        for column, value in (expected or {}).items():
            stmt = stmt.where(PROXIES.c[column].is_not_distinct_from(value))
        return bool((await self.execute(stmt)).rowcount)  # type: ignore[attr-defined]

    async def add_proxy_error(self, proxy_id: UUID, weight: float) -> float | None:
        score = (
            await self.execute(
                update(PROXIES)
                .where(
                    PROXIES.c.id == proxy_id,
                    PROXIES.c.space_id == self.space.id,
                    PROXIES.c.status == ProxyStatus.ALIVE,
                    PROXIES.c.enabled.is_(True),
                )
                # сложение в SQL: параллельные сообщения об ошибках не затирают друг друга (R2-F23)
                .values(
                    error_score=PROXIES.c.error_score + weight,
                    checked_at=func.coalesce(PROXIES.c.checked_at, func.now()),
                )
                .returning(PROXIES.c.error_score)
            )
        ).scalar_one_or_none()
        return float(score) if score is not None else None

    async def proxy_by_fingerprint(self, fingerprints: Sequence[str]) -> UUID | None:
        if not fingerprints:
            return None
        found: UUID | None = (
            await self.execute(
                select(PROXIES.c.id)
                .where(
                    PROXIES.c.space_id == self.space.id, _any_of(PROXIES.c.fingerprint, list(fingerprints))
                )
                .order_by(PROXIES.c.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return found

    async def proxy_matches(self, fingerprints: Sequence[str]) -> dict[str, tuple[UUID, str]]:
        stmt = select(PROXIES.c.fingerprint, PROXIES.c.id, PROXIES.c.pool).where(
            PROXIES.c.space_id == self.space.id, _any_of(PROXIES.c.fingerprint, list(fingerprints))
        )
        return {row.fingerprint: (row.id, row.pool) for row in await self.execute(stmt)}

    async def set_proxy_secret(self, proxy_id: UUID, fingerprint: str, secret: dict[str, Any]) -> bool:
        await validate_proxy_change(self, proxy_id, {"credentials": True})
        result = await self.execute(
            update(PROXIES)
            .where(PROXIES.c.id == proxy_id, PROXIES.c.space_id == self.space.id)
            .values(
                fingerprint=fingerprint,
                payload=secret,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def unbind_identity(self, identity_id: UUID) -> UUID | None:
        binding = await self.get_binding(identity_id)
        if binding is not None:
            await require_legacy(self, binding.id)
        proxy_id: UUID | None = (
            await self.execute(
                delete(BINDINGS)
                .where(BINDINGS.c.identity_id == identity_id, BINDINGS.c.space_id == self.space.id)
                .returning(BINDINGS.c.proxy_id)
            )
        ).scalar_one_or_none()
        if proxy_id is not None:
            await self.adjust_proxy_load(proxy_id, -1)
        return proxy_id

    async def unbind_proxy(self, proxy_id: UUID) -> list[UUID]:
        from identity_hub.proxy_allocator import unbind_proxy

        return await unbind_proxy(self, proxy_id)

    async def delete_proxy(self, proxy_id: UUID) -> list[UUID] | None:
        if await self.proxy_allocations(proxy_id=proxy_id, limit=1):
            raise ValidationFailed("proxy allocation cleanup required before delete")
        owned = (
            await self.execute(
                select(PROXIES.c.id)
                .where(PROXIES.c.id == proxy_id, PROXIES.c.space_id == self.space.id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if owned is None:
            return None
        unbound = list(
            (
                await self.execute(
                    delete(BINDINGS)
                    .where(BINDINGS.c.proxy_id == proxy_id, BINDINGS.c.space_id == self.space.id)
                    .returning(BINDINGS.c.identity_id)
                )
            ).scalars()
        )
        await self.execute(delete(PROXIES).where(PROXIES.c.id == proxy_id))
        return unbound

    async def get_binding(self, identity_id: UUID) -> ProxyRow | None:
        row = (
            (
                await self.execute(
                    select(PROXIES)
                    .join(BINDINGS, BINDINGS.c.proxy_id == PROXIES.c.id)
                    .where(BINDINGS.c.identity_id == identity_id, BINDINGS.c.space_id == self.space.id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return _proxy_row(row) if row else None

    async def choose_proxy(
        self,
        pool: str,
        max_identities: int | None,
        *,
        claim: bool,
        proxy_id: UUID | None = None,
        selection: ProxySelection | None = None,
    ) -> ProxyRow | None:
        group = await self.proxy_group(pool)
        managed = group is not None and group.capacity_accounting == "allocations"
        if claim and managed:
            raise ValidationFailed("managed proxy requires allocator")
        if claim and selection is not None and selection.service_limit is not None:
            if proxy_id is None:
                raise ValidationFailed("claim с лимитом сервиса требует proxy_id")
            await self.proxy_lock_rows([proxy_id])
        load = PROXIES.c.bound_count + PROXIES.c.reserved_count + PROXIES.c.draining_count
        alive = [free > 0 for free in self._proxy_free_terms(pool, max_identities, selection, managed, load)]
        alive.extend(self._proxy_choice_conditions(pool, selection))
        if proxy_id is not None:
            alive.append(PROXIES.c.id == proxy_id)
        candidates = list(
            (
                await self.execute(
                    select(PROXIES.c.id)
                    .where(*alive)
                    .order_by(
                        load,
                        PROXIES.c.error_score,
                        PROXIES.c.id,
                    )
                    .limit(20)
                )
            ).scalars()
        )
        for proxy_id in candidates:
            if not claim:
                return await self.get_proxy(proxy_id)
            row = (
                (
                    await self.execute(
                        update(PROXIES)
                        .where(PROXIES.c.id == proxy_id, *alive)
                        .values(bound_count=PROXIES.c.bound_count + 1)
                        .returning(*PROXIES.c)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is not None:
                return _proxy_row(row)
        return None

    async def proxy_free_slots(
        self, pool: str, max_identities: int | None, *, selection: ProxySelection | None = None
    ) -> int | None:
        group = await self.proxy_group(pool)
        managed = group is not None and group.capacity_accounting == "allocations"
        load = PROXIES.c.bound_count + PROXIES.c.reserved_count + PROXIES.c.draining_count
        terms = self._proxy_free_terms(pool, max_identities, selection, managed, load)
        free = func.least(*terms) if len(terms) > 1 else terms[0]
        row = (
            await self.execute(
                select(
                    func.coalesce(func.sum(free), 0).label("free"),
                    func.coalesce(func.bool_or(free >= _UNLIMITED_SLOTS), False).label("unlimited"),
                ).where(*(term > 0 for term in terms), *self._proxy_choice_conditions(pool, selection))
            )
        ).one()
        return None if row.unlimited else int(row.free)

    def _proxy_choice_conditions(self, pool: str, selection: ProxySelection | None) -> list[Any]:
        """Условия выбора прокси без ёмкости: группа, здоровье, включён, не отдыхает, фильтры."""
        conditions: list[Any] = [
            PROXIES.c.space_id == self.space.id,
            PROXIES.c.pool == pool,
            PROXIES.c.status == ProxyStatus.ALIVE,
            PROXIES.c.enabled.is_(True),
            or_(PROXIES.c.resting_until.is_(None), PROXIES.c.resting_until <= func.now()),
        ]
        if selection is not None:
            for column, values in (
                (PROXIES.c.kind, selection.kinds),
                (PROXIES.c.country, selection.countries),
                (PROXIES.c.scheme, selection.schemes),
            ):
                if values:
                    conditions.append(column.in_(values))
        return conditions

    def _proxy_free_terms(
        self,
        pool: str,
        max_identities: int | None,
        selection: ProxySelection | None,
        managed: bool,
        load: ColumnElement[int],
    ) -> list[ColumnElement[int]]:
        """Свободные места по каждому действующему пределу; NULL у прокси без общего предела."""
        service_limit = selection.service_limit if selection is not None else None
        terms: list[ColumnElement[int]] = []
        # В bindings прежний max_identities политики заменяет предел прокси. Новый лимит
        # сервиса считается поверх обоих ограничений.
        if max_identities is None or service_limit is not None:
            terms.append(func.coalesce(PROXIES.c.max_identities - load, _UNLIMITED_SLOTS))
        if max_identities is not None:
            terms.append(literal(max_identities) - load)
        if selection is not None and service_limit is not None:
            occupied = PROXY_ALLOCATIONS if managed else BINDINGS
            proxy_key = occupied.c.active_proxy_id if managed else occupied.c.proxy_id
            service_load = (
                select(func.count(func.distinct(occupied.c.identity_id)))
                .select_from(occupied.join(IDENTITIES, IDENTITIES.c.id == occupied.c.identity_id))
                .where(
                    proxy_key == PROXIES.c.id,
                    occupied.c.space_id == self.space.id,
                    IDENTITIES.c.service == selection.service,
                )
                .correlate(PROXIES)
                .scalar_subquery()
            )
            terms.append(literal(service_limit) - service_load)
        return terms

    async def proxy_down_bindings(self, service: str) -> list[ProxyDownBindingRow]:
        stmt = (
            select(
                BINDINGS.c.identity_id,
                BINDINGS.c.proxy_id,
                PROXIES.c.down_since,
                BINDINGS.c.allocation_id,
            )
            .select_from(
                BINDINGS.join(PROXIES, PROXIES.c.id == BINDINGS.c.proxy_id).join(
                    IDENTITIES, IDENTITIES.c.id == BINDINGS.c.identity_id
                )
            )
            .where(
                BINDINGS.c.space_id == self.space.id,
                IDENTITIES.c.service == service,
                PROXIES.c.enabled.is_(True),
                PROXIES.c.status != ProxyStatus.ALIVE,
            )
            .order_by(BINDINGS.c.identity_id)
        )
        return [ProxyDownBindingRow(**row) for row in (await self.execute(stmt)).mappings()]

    async def bind_proxy(self, identity_id: UUID, proxy_id: UUID, previous: UUID | None) -> None:
        await require_legacy(self, proxy_id)
        if previous is not None:
            await require_legacy(self, previous)
        stmt = insert(BINDINGS).values(identity_id=identity_id, space_id=self.space.id, proxy_id=proxy_id)
        stmt = stmt.on_conflict_do_update(
            index_elements=[BINDINGS.c.identity_id], set_={"proxy_id": proxy_id, "bound_at": func.now()}
        )
        await self.execute(stmt)
        if previous is not None and previous != proxy_id:
            await self.execute(
                update(PROXIES)
                .where(PROXIES.c.id == previous, PROXIES.c.bound_count > 0)
                .values(bound_count=PROXIES.c.bound_count - 1)
            )

    async def rebind_proxy(self, identity_id: UUID, proxy_id: UUID) -> tuple[UUID | None, ProxyRow] | None:
        await require_legacy(self, proxy_id)
        binding = await self.get_binding(identity_id)
        if binding is not None:
            await require_legacy(self, binding.id)
        owned = (
            await self.execute(
                select(IDENTITIES.c.id)
                .where(IDENTITIES.c.id == identity_id, IDENTITIES.c.space_id == self.space.id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if owned is None:
            return None
        previous = (
            await self.execute(
                select(BINDINGS.c.proxy_id).where(
                    BINDINGS.c.identity_id == identity_id,
                    BINDINGS.c.space_id == self.space.id,
                )
            )
        ).scalar_one_or_none()
        if previous == proxy_id:
            current = await self.get_proxy(proxy_id)
            return (previous, current) if current is not None else None
        claimed = (
            (
                await self.execute(
                    update(PROXIES)
                    .where(
                        PROXIES.c.id == proxy_id,
                        PROXIES.c.space_id == self.space.id,
                        PROXIES.c.status == ProxyStatus.ALIVE,
                        PROXIES.c.enabled.is_(True),
                        or_(
                            PROXIES.c.max_identities.is_(None),
                            PROXIES.c.bound_count < PROXIES.c.max_identities,
                        ),
                    )
                    .values(bound_count=PROXIES.c.bound_count + 1)
                    .returning(*PROXIES.c)
                )
            )
            .mappings()
            .one_or_none()
        )
        if claimed is None:
            return None
        await self.bind_proxy(identity_id, proxy_id, previous)
        return previous, _proxy_row(claimed)

    async def adjust_proxy_load(self, proxy_id: UUID, delta: int) -> None:
        await require_legacy(self, proxy_id)
        await self.execute(
            update(PROXIES)
            .where(PROXIES.c.id == proxy_id)
            .values(bound_count=func.greatest(0, PROXIES.c.bound_count + delta))
        )

    async def due_proxies(self, limit: int, *, pool: str | None = None) -> list[UUID]:
        p = PROXIES.c
        conditions = [
            p.space_id == self.space.id,
            or_(
                and_(p.status == ProxyStatus.QUARANTINED, p.next_check_at <= func.now()),
                # dead возвращается на редкую автоматическую перепроверку (R2-F04)
                and_(
                    p.status == ProxyStatus.DEAD,
                    or_(p.next_check_at.is_(None), p.next_check_at <= func.now()),
                ),
            ),
            or_(p.pinned_until.is_(None), p.pinned_until <= func.now()),
            p.enabled.is_(True),  # выключенный прокси автоматика не проверяет (D-224)
        ]
        if pool is not None:
            conditions.append(p.pool == pool)
        rows = await self.execute(
            select(p.id).where(*conditions).order_by(p.next_check_at.asc().nulls_first(), p.id).limit(limit)
        )
        return list(rows.scalars())

    def _proxy_cleanup_counts(self) -> Any:
        a, lease = PROXY_ALLOCATIONS.c, LEASES.c
        live = (
            select(lease.lease_id)
            .where(
                lease.space_id == a.space_id,
                lease.identity_id == a.identity_id,
                lease.expires_at > func.now(),
                or_(lease.proxy_allocation_id == a.id, lease.lease_id == a.owner_lease_id),
            )
            .correlate(PROXY_ALLOCATIONS)
            .exists()
        )
        return (
            select(a.proxy_id, func.count().label("cleanup_pending_count"))
            .where(
                a.space_id == self.space.id,
                a.state.in_(
                    [literal("reserved", literal_execute=True), literal("draining", literal_execute=True)]
                ),
                ~live,
            )
            .group_by(a.proxy_id)
            .subquery()
        )

    async def proxy_read_page(
        self,
        *,
        limit: int,
        before: tuple[datetime, UUID] | None,
        pool: str | None,
        status: str | None,
        capacity: str | None,
        enabled: bool | None = None,
        kind: str | None = None,
        country: str | None = None,
        scheme: str | None = None,
    ) -> list[ProxyReadRow]:
        binding_counts = (
            select(BINDINGS.c.proxy_id, func.count().label("bound_count"))
            .where(BINDINGS.c.space_id == self.space.id)
            .group_by(BINDINGS.c.proxy_id)
            .subquery()
        )
        lease_counts = (
            select(HISTORY.c.proxy_id, func.count().label("in_lease_count"))
            .where(
                HISTORY.c.space_id == self.space.id,
                HISTORY.c.proxy_id.is_not(None),
                HISTORY.c.released_at.is_(None),
            )
            .group_by(HISTORY.c.proxy_id)
            .subquery()
        )
        pending = self._proxy_cleanup_counts()
        mode = func.coalesce(PROXY_GROUPS.c.capacity_accounting, "bindings")
        bound = case(
            (mode == "allocations", PROXIES.c.bound_count),
            else_=func.coalesce(binding_counts.c.bound_count, 0),
        )
        occupied = bound + PROXIES.c.reserved_count + PROXIES.c.draining_count
        stmt = (
            select(
                PROXIES.c.id,
                PROXIES.c.pool,
                PROXIES.c.scheme,
                PROXIES.c.host,
                PROXIES.c.port,
                PROXIES.c.status,
                PROXIES.c.error_score,
                PROXIES.c.fail_streak,
                PROXIES.c.next_check_at,
                PROXIES.c.status_changed_at,
                PROXIES.c.status_source,
                PROXIES.c.checked_at,
                PROXIES.c.pinned_until,
                PROXIES.c.pending_observation,
                PROXIES.c.kind,
                PROXIES.c.country,
                PROXIES.c.country_source,
                PROXIES.c.down_since,
                PROXIES.c.resting_until,
                PROXIES.c.max_identities,
                bound.label("bound_count"),
                PROXIES.c.reserved_count,
                PROXIES.c.draining_count,
                mode.label("capacity_accounting"),
                func.coalesce(pending.c.cleanup_pending_count, 0).label("cleanup_pending_count"),
                func.coalesce(lease_counts.c.in_lease_count, 0).label("in_lease_count"),
                PROXIES.c.created_at,
                PROXIES.c.enabled,
                PROXIES.c.disabled_reason,
                PROXIES.c.disabled_by,
                PROXIES.c.disabled_at,
            )
            .outerjoin(binding_counts, binding_counts.c.proxy_id == PROXIES.c.id)
            .outerjoin(lease_counts, lease_counts.c.proxy_id == PROXIES.c.id)
            .outerjoin(pending, pending.c.proxy_id == PROXIES.c.id)
            .outerjoin(
                PROXY_GROUPS,
                and_(PROXY_GROUPS.c.space_id == PROXIES.c.space_id, PROXY_GROUPS.c.name == PROXIES.c.pool),
            )
            .where(PROXIES.c.space_id == self.space.id)
        )
        if pool is not None:
            stmt = stmt.where(PROXIES.c.pool == pool)
        if status is not None:
            stmt = stmt.where(PROXIES.c.status == status)
        if enabled is not None:
            stmt = stmt.where(PROXIES.c.enabled.is_(enabled))
        if country is not None:
            stmt = stmt.where(PROXIES.c.country == country)
        if kind is not None:
            stmt = stmt.where(PROXIES.c.kind == kind)
        if scheme is not None:
            stmt = stmt.where(PROXIES.c.scheme == scheme)
        if capacity == "available":
            stmt = stmt.where(or_(PROXIES.c.max_identities.is_(None), occupied < PROXIES.c.max_identities))
        elif capacity == "full":
            stmt = stmt.where(occupied >= PROXIES.c.max_identities)
        elif capacity == "unbound":
            stmt = stmt.where(bound == 0)
        if before is not None:
            created_at, proxy_id = before
            stmt = stmt.where(
                or_(
                    PROXIES.c.created_at < created_at,
                    and_(PROXIES.c.created_at == created_at, PROXIES.c.id < proxy_id),
                )
            )
        rows = (
            await self.execute(stmt.order_by(PROXIES.c.created_at.desc(), PROXIES.c.id.desc()).limit(limit))
        ).mappings()
        return [ProxyReadRow(**dict(row)) for row in rows]

    async def proxy_bound_identities(self, proxy_id: UUID) -> list[ProxyBoundIdentityRow]:
        rows = (
            await self.execute(
                select(
                    BINDINGS.c.identity_id,
                    IDENTITIES.c.service,
                    IDENTITIES.c.external_ref,
                    BINDINGS.c.bound_at,
                )
                .join(
                    IDENTITIES,
                    and_(
                        IDENTITIES.c.id == BINDINGS.c.identity_id,
                        IDENTITIES.c.space_id == BINDINGS.c.space_id,
                    ),
                )
                .where(BINDINGS.c.space_id == self.space.id, BINDINGS.c.proxy_id == proxy_id)
                .order_by(BINDINGS.c.bound_at.desc(), BINDINGS.c.identity_id.desc())
            )
        ).mappings()
        return [ProxyBoundIdentityRow(**dict(row)) for row in rows]

    async def proxy_read_one(self, proxy_id: UUID) -> ProxyReadRow | None:
        bound_count = (
            select(func.count())
            .where(BINDINGS.c.space_id == self.space.id, BINDINGS.c.proxy_id == PROXIES.c.id)
            .scalar_subquery()
        )
        in_lease_count = (
            select(func.count())
            .where(
                HISTORY.c.space_id == self.space.id,
                HISTORY.c.proxy_id == PROXIES.c.id,
                HISTORY.c.released_at.is_(None),
            )
            .scalar_subquery()
        )
        pending = self._proxy_cleanup_counts()
        mode = func.coalesce(PROXY_GROUPS.c.capacity_accounting, "bindings")
        bound = case((mode == "allocations", PROXIES.c.bound_count), else_=bound_count)
        row = (
            (
                await self.execute(
                    select(
                        PROXIES.c.id,
                        PROXIES.c.pool,
                        PROXIES.c.scheme,
                        PROXIES.c.host,
                        PROXIES.c.port,
                        PROXIES.c.status,
                        PROXIES.c.error_score,
                        PROXIES.c.fail_streak,
                        PROXIES.c.next_check_at,
                        PROXIES.c.status_changed_at,
                        PROXIES.c.status_source,
                        PROXIES.c.checked_at,
                        PROXIES.c.pinned_until,
                        PROXIES.c.pending_observation,
                        PROXIES.c.kind,
                        PROXIES.c.country,
                        PROXIES.c.country_source,
                        PROXIES.c.down_since,
                        PROXIES.c.resting_until,
                        PROXIES.c.max_identities,
                        bound.label("bound_count"),
                        PROXIES.c.reserved_count,
                        PROXIES.c.draining_count,
                        mode.label("capacity_accounting"),
                        func.coalesce(pending.c.cleanup_pending_count, 0).label("cleanup_pending_count"),
                        in_lease_count.label("in_lease_count"),
                        PROXIES.c.created_at,
                        PROXIES.c.enabled,
                        PROXIES.c.disabled_reason,
                        PROXIES.c.disabled_by,
                        PROXIES.c.disabled_at,
                    )
                    .outerjoin(pending, pending.c.proxy_id == PROXIES.c.id)
                    .outerjoin(
                        PROXY_GROUPS,
                        and_(
                            PROXY_GROUPS.c.space_id == PROXIES.c.space_id,
                            PROXY_GROUPS.c.name == PROXIES.c.pool,
                        ),
                    )
                    .where(PROXIES.c.space_id == self.space.id, PROXIES.c.id == proxy_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return ProxyReadRow(**dict(row)) if row is not None else None

    async def proxy_pool_capacities(self) -> list[ProxyPoolCapacityRow]:
        binding_counts = (
            select(BINDINGS.c.proxy_id, func.count().label("bound_count"))
            .where(BINDINGS.c.space_id == self.space.id)
            .group_by(BINDINGS.c.proxy_id)
            .subquery()
        )
        lease_counts = (
            select(HISTORY.c.proxy_id, func.count().label("in_lease_count"))
            .where(
                HISTORY.c.space_id == self.space.id,
                HISTORY.c.proxy_id.is_not(None),
                HISTORY.c.released_at.is_(None),
            )
            .group_by(HISTORY.c.proxy_id)
            .subquery()
        )
        pending = self._proxy_cleanup_counts()
        mode = func.coalesce(PROXY_GROUPS.c.capacity_accounting, "bindings")
        bound = case(
            (mode == "allocations", PROXIES.c.bound_count),
            else_=func.coalesce(binding_counts.c.bound_count, 0),
        )
        rows = (
            await self.execute(
                select(
                    PROXIES.c.pool,
                    func.count().label("proxies"),
                    func.count().filter(PROXIES.c.status == "alive").label("alive"),
                    func.count().filter(PROXIES.c.status == "quarantined").label("quarantined"),
                    func.count().filter(PROXIES.c.status == "dead").label("dead"),
                    func.count()
                    .filter(PROXIES.c.status.not_in(("alive", "quarantined", "dead")))
                    .label("other"),
                    case(
                        (
                            func.count(PROXIES.c.max_identities) == func.count(),
                            func.sum(PROXIES.c.max_identities),
                        ),
                    ).label("max_identities"),
                    func.sum(bound).label("bound_count"),
                    func.sum(PROXIES.c.reserved_count).label("reserved_count"),
                    func.sum(PROXIES.c.draining_count).label("draining_count"),
                    mode.label("capacity_accounting"),
                    func.sum(func.coalesce(pending.c.cleanup_pending_count, 0)).label(
                        "cleanup_pending_count"
                    ),
                    func.sum(func.coalesce(lease_counts.c.in_lease_count, 0)).label("in_lease_count"),
                    func.count().filter(PROXIES.c.enabled.is_(False)).label("disabled"),
                )
                .outerjoin(binding_counts, binding_counts.c.proxy_id == PROXIES.c.id)
                .outerjoin(lease_counts, lease_counts.c.proxy_id == PROXIES.c.id)
                .outerjoin(pending, pending.c.proxy_id == PROXIES.c.id)
                .outerjoin(
                    PROXY_GROUPS,
                    and_(
                        PROXY_GROUPS.c.space_id == PROXIES.c.space_id, PROXY_GROUPS.c.name == PROXIES.c.pool
                    ),
                )
                .where(PROXIES.c.space_id == self.space.id)
                .group_by(PROXIES.c.pool, mode)
                .order_by(PROXIES.c.pool)
            )
        ).mappings()
        return [ProxyPoolCapacityRow(**dict(row)) for row in rows]

    async def proxy_binding_history(
        self,
        proxy_id: UUID,
        *,
        limit: int,
        before: tuple[datetime, UUID] | None,
    ) -> list[ProxyBindingHistoryRow]:
        stmt = (
            select(
                EVENTS.c.event_id,
                EVENTS.c.identity_id,
                EVENTS.c.service,
                IDENTITIES.c.external_ref,
                EVENTS.c.data,
                EVENTS.c.actor,
                EVENTS.c.occurred_at,
            )
            .outerjoin(
                IDENTITIES,
                and_(
                    IDENTITIES.c.id == EVENTS.c.identity_id,
                    IDENTITIES.c.space_id == EVENTS.c.space_id,
                ),
            )
            .where(
                EVENTS.c.space_id == self.space.id,
                EVENTS.c.type == "proxy.binding.changed",
                or_(
                    EVENTS.c.proxy_id == proxy_id,
                    EVENTS.c.data["from_proxy_id"].astext == str(proxy_id),
                    EVENTS.c.data["to_proxy_id"].astext == str(proxy_id),
                ),
            )
        )
        if before is not None:
            occurred_at, event_id = before
            stmt = stmt.where(
                or_(
                    EVENTS.c.occurred_at < occurred_at,
                    and_(EVENTS.c.occurred_at == occurred_at, EVENTS.c.event_id < event_id),
                )
            )
        rows = (
            await self.execute(
                stmt.order_by(EVENTS.c.occurred_at.desc(), EVENTS.c.event_id.desc()).limit(limit)
            )
        ).mappings()
        result = []
        for row in rows:
            data = row["data"]
            result.append(
                ProxyBindingHistoryRow(
                    event_id=row["event_id"],
                    identity_id=row["identity_id"],
                    service=row["service"],
                    external_ref=row["external_ref"],
                    from_proxy_id=_optional_uuid(data.get("from_proxy_id")),
                    to_proxy_id=_optional_uuid(data.get("to_proxy_id")),
                    reason=str(data.get("reason") or "unknown"),
                    pool=str(data.get("pool") or ""),
                    actor=row["actor"],
                    occurred_at=row["occurred_at"],
                )
            )
        return result

    async def event_read_page(
        self,
        filters: EventReadFilter,
        *,
        limit: int,
        before: tuple[datetime, UUID] | None,
    ) -> list[EventReadRow]:
        stmt = select(
            EVENTS.c.event_id,
            EVENTS.c.type,
            EVENTS.c.severity,
            EVENTS.c.service,
            EVENTS.c.identity_id,
            EVENTS.c.proxy_id,
            EVENTS.c.lease_id,
            EVENTS.c.sequence,
            EVENTS.c.actor,
            EVENTS.c.data,
            EVENTS.c.external,
            EVENTS.c.occurred_at,
            EVENTS.c.revision,
        ).where(
            EVENTS.c.space_id == self.space.id,
            EVENTS.c.type.in_(filters.allowed_types),
        )
        if filters.severities:
            stmt = stmt.where(EVENTS.c.severity.in_(filters.severities))
        if filters.service is not None:
            stmt = stmt.where(EVENTS.c.service == filters.service)
        if filters.identity_id is not None:
            stmt = stmt.where(EVENTS.c.identity_id == filters.identity_id)
        if filters.proxy_id is not None:
            stmt = stmt.where(EVENTS.c.proxy_id == filters.proxy_id)
        if filters.lease_id is not None:
            stmt = stmt.where(EVENTS.c.lease_id == filters.lease_id)
        if filters.actor is not None:
            stmt = stmt.where(EVENTS.c.actor.contains(filters.actor, autoescape=True))
        if filters.occurred_from is not None:
            stmt = stmt.where(EVENTS.c.occurred_at >= filters.occurred_from)
        if filters.occurred_to is not None:
            stmt = stmt.where(EVENTS.c.occurred_at <= filters.occurred_to)
        if before is not None:
            occurred_at, event_id = before
            stmt = stmt.where(
                or_(
                    EVENTS.c.occurred_at < occurred_at,
                    and_(EVENTS.c.occurred_at == occurred_at, EVENTS.c.event_id < event_id),
                )
            )
        rows = (
            await self.execute(
                stmt.order_by(EVENTS.c.occurred_at.desc(), EVENTS.c.event_id.desc()).limit(limit)
            )
        ).mappings()
        return [EventReadRow(**dict(row)) for row in rows]

    async def event_read_one(self, event_id: UUID) -> EventReadRow | None:
        row = (
            (
                await self.execute(
                    select(
                        EVENTS.c.event_id,
                        EVENTS.c.type,
                        EVENTS.c.severity,
                        EVENTS.c.service,
                        EVENTS.c.identity_id,
                        EVENTS.c.proxy_id,
                        EVENTS.c.lease_id,
                        EVENTS.c.sequence,
                        EVENTS.c.actor,
                        EVENTS.c.data,
                        EVENTS.c.external,
                        EVENTS.c.occurred_at,
                        EVENTS.c.revision,
                    ).where(EVENTS.c.space_id == self.space.id, EVENTS.c.event_id == event_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return EventReadRow(**dict(row)) if row is not None else None

    # --------------------------------------------------------- challenge

    async def open_challenge(
        self,
        challenge_id: UUID,
        identity_id: UUID,
        kind: str,
        hint: str,
        context: dict[str, Any],
        expires_at: datetime | None,
    ) -> bool:
        stmt = (
            insert(CHALLENGES)
            .values(
                id=challenge_id,
                identity_id=identity_id,
                space_id=self.space.id,
                kind=kind,
                hint=hint,
                expires_at=expires_at,
                context_payload=context,
            )
            .on_conflict_do_nothing()
        )
        return bool((await self.execute(stmt)).rowcount)  # type: ignore[attr-defined]

    async def get_challenge(self, challenge_id: UUID) -> ChallengeRow | None:
        row = (
            (
                await self.execute(
                    select(CHALLENGES).where(
                        CHALLENGES.c.id == challenge_id, CHALLENGES.c.space_id == self.space.id
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _challenge_row(row) if row else None

    async def open_challenge_of(self, identity_id: UUID) -> ChallengeRow | None:
        row = (
            (
                await self.execute(
                    select(CHALLENGES).where(
                        CHALLENGES.c.identity_id == identity_id,
                        CHALLENGES.c.space_id == self.space.id,
                        CHALLENGES.c.resolved_at.is_(None),
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _challenge_row(row) if row else None

    async def answer_challenge(
        self,
        challenge_id: UUID,
        answer: str,
    ) -> bool:
        result = await self.execute(
            update(CHALLENGES)
            .where(
                CHALLENGES.c.id == challenge_id,
                CHALLENGES.c.space_id == self.space.id,
                CHALLENGES.c.resolved_at.is_(None),
            )
            .values(
                answer_payload=answer,
                answered_at=func.now(),
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def resolve_challenge(self, challenge_id: UUID) -> bool:
        result = await self.execute(
            update(CHALLENGES)
            .where(CHALLENGES.c.id == challenge_id, CHALLENGES.c.resolved_at.is_(None))
            # ответ (SMS-код, пароль 2FA) после закрытия не нужен: значение стирается (R2-F20)
            .values(resolved_at=func.now(), answer_payload=None)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def expired_challenges(self, limit: int) -> list[ChallengeRow]:
        rows = await self.execute(
            select(CHALLENGES)
            .where(
                CHALLENGES.c.space_id == self.space.id,
                CHALLENGES.c.resolved_at.is_(None),
                CHALLENGES.c.expires_at <= func.now(),
            )
            .order_by(CHALLENGES.c.expires_at)
            .limit(limit)
        )
        return [_challenge_row(r) for r in rows.mappings()]

    # --------------------------------------------------------- верификации

    async def load_verification(self, identity_id: UUID, factor: str) -> VerificationRow | None:
        row = (
            (
                await self.execute(
                    select(VERIFICATIONS).where(
                        VERIFICATIONS.c.identity_id == identity_id,
                        VERIFICATIONS.c.factor == factor,
                        VERIFICATIONS.c.space_id == self.space.id,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        evidence = row["evidence_payload"]
        return VerificationRow(
            attempts=row["attempts"],
            started_at=row["started_at"],
            submitted_at=row["submitted_at"],
            verified_at=row["verified_at"],
            expires_at=row["expires_at"],
            evidence=evidence,
            via_identity_id=row["via_identity_id"],
            details=dict(row["details"]),
        )

    async def save_verification(
        self, identity_id: UUID, factor: str, values: dict[str, Any], evidence: dict[str, Any] | None = None
    ) -> None:
        data = dict(values)
        if evidence is not None:
            data["evidence_payload"] = evidence
        stmt = insert(VERIFICATIONS).values(
            identity_id=identity_id, factor=factor, space_id=self.space.id, **data
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[VERIFICATIONS.c.identity_id, VERIFICATIONS.c.factor],
            set_=data or {"factor": factor},
        )
        await self.execute(stmt)

    async def due_regions(self, region: str, limit: int) -> list[tuple[UUID, str]]:
        rows = await self.execute(
            select(REGION_STATES.c.identity_id, REGION_STATES.c.key)
            .where(
                REGION_STATES.c.space_id == self.space.id,
                REGION_STATES.c.region == region,
                REGION_STATES.c.until <= func.now(),
            )
            .order_by(REGION_STATES.c.until)
            .limit(limit)
        )
        return [(r.identity_id, r.key) for r in rows]

    async def expired_factors(self, identity_id: UUID) -> list[str]:
        rs = REGION_STATES.c
        rows = await self.execute(
            select(rs.key).where(
                rs.identity_id == identity_id,
                rs.space_id == self.space.id,
                rs.region == "verification",
                rs.state == VerificationState.VERIFIED,
                rs.until <= func.now(),
            )
        )
        return sorted(rows.scalars())

    async def stale_identities(
        self, service: str, region: str, key: str, older_than_seconds: float, limit: int
    ) -> list[UUID]:
        rs = REGION_STATES.c
        synced = (
            select(rs.synced_at)
            .where(rs.identity_id == IDENTITIES.c.id, rs.region == region, rs.key == key)
            .correlate(IDENTITIES)
            .scalar_subquery()
        )
        threshold = func.now() - timedelta(seconds=older_than_seconds)
        rows = await self.execute(
            select(IDENTITIES.c.id)
            .where(
                IDENTITIES.c.space_id == self.space.id,
                IDENTITIES.c.service == service,
                # provisioning и retired пробу пройти не могут и только занимали бы очередь (R2-F02)
                IDENTITIES.c.lifecycle == Lifecycle.READY,
                or_(synced.is_(None), synced < threshold),
            )
            .order_by(
                IDENTITIES.c.probe_attempted_at.asc().nulls_first(),
                synced.asc().nulls_first(),
                IDENTITIES.c.id,
            )
            .limit(limit)
        )
        return list(rows.scalars())

    async def mark_probe_attempts(self, identity_ids: Sequence[UUID]) -> None:
        if not identity_ids:
            return
        await self.execute(
            update(IDENTITIES)
            .where(_any_of(IDENTITIES.c.id, identity_ids), IDENTITIES.c.space_id == self.space.id)
            # clock_timestamp: попытки одной транзакции получают то же время, разных — растущее
            .values(probe_attempted_at=func.clock_timestamp())
        )

    # --------------------------------------------------------- поиск

    async def tag_counts(self, *, service: str | None, limit: int) -> list[tuple[str, int]]:
        conditions = [IDENTITIES.c.space_id == self.space.id]
        if service is not None:
            conditions.append(IDENTITIES.c.service == service)
        tags = select(func.unnest(IDENTITIES.c.tags).label("tag")).where(*conditions).subquery()
        total = func.count().label("total")
        rows = await self.execute(
            select(tags.c.tag, total).group_by(tags.c.tag).order_by(total.desc(), tags.c.tag).limit(limit)
        )
        return [(str(row["tag"]), int(row["total"])) for row in rows.mappings()]

    @staticmethod
    def _search_live_lease(now: ColumnElement[datetime]) -> ColumnElement[bool]:
        return (
            select(literal(1))
            .where(LEASES.c.identity_id == IDENTITIES.c.id, LEASES.c.expires_at > now)
            .exists()
        )

    @staticmethod
    def _search_active_override(now: ColumnElement[datetime]) -> ColumnElement[bool]:
        return (
            select(literal(1))
            .where(
                REGION_STATES.c.identity_id == IDENTITIES.c.id,
                REGION_STATES.c.pinned_until.is_not(None),
                REGION_STATES.c.pinned_until > now,
            )
            .exists()
        )

    @staticmethod
    def _search_eligible(now: ColumnElement[datetime]) -> ColumnElement[bool]:
        i = IDENTITIES.c
        currently_available = or_(
            i.availability == Availability.AVAILABLE,
            and_(
                i.availability.in_([Availability.PAUSED, Availability.COOLING]),
                i.availability_until.is_not(None),
                i.availability_until <= now,
            ),
        )
        return and_(
            i.lifecycle == Lifecycle.READY,
            i.standing.in_(["good", "limited"]),
            i.auth_state == AuthState.AUTHENTICATED,
            currently_available,
        )

    def _search_conditions(
        self,
        flt: SearchFilter,
        now: ColumnElement[datetime],
        facet_columns: ColumnCollection[str, ColumnElement[Any]] | None = None,
    ) -> list[Any]:
        i = IDENTITIES.c if facet_columns is None else facet_columns
        conditions: list[Any] = []
        if flt.exact_id is not None:
            conditions.append(i.id == flt.exact_id)
        if flt.short_id is not None:
            # окончание id без дефисов: как `UUID.hex` в MemoryStore, длина окончания любая
            conditions.append(func.replace(sa_cast(i.id, Text), "-", "").endswith(flt.short_id))
        if flt.services:
            conditions.append(i.service.in_(sorted(flt.services)))
        for column, values in flt.regions.items():
            conditions.append(i[column].in_(sorted(values)))
        if flt.account_status:
            conditions.append(_account_status(i).in_(sorted(flt.account_status)))
        if flt.any_region:
            wanted = sorted(flt.any_region)
            conditions.append(
                or_(*(i[c].in_(wanted) for c in ("lifecycle", "standing", "auth_state", "availability")))
            )
        if flt.tags:
            conditions.append(i.tags.contains(sorted(flt.tags)))
        for column, variants in flt.contains:
            conditions.append(or_(*(i[column].contains(v) for v in variants)))
        if flt.profile_conditions is not None:
            conditions.append(
                or_(
                    false(),
                    *(
                        and_(
                            i.service == service,
                            *(
                                or_(*(_profile_condition(i.profile, variant) for variant in group))
                                for group in groups
                            ),
                        )
                        for service, groups in flt.profile_conditions.items()
                    ),
                )
            )
        for term in flt.terms:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(i.search_text.ilike(f"%{escaped}%", escape="\\"))
        if flt.leased is not None:
            live_lease = self._search_live_lease(now) if facet_columns is None else facet_columns.live_lease
            conditions.append(live_lease if flt.leased else ~live_lease)
        if flt.attention is not None:
            open_challenge = (
                select(literal(1))
                .where(CHALLENGES.c.identity_id == i.id, CHALLENGES.c.resolved_at.is_(None))
                .exists()
            )
            attention = or_(
                i.auth_state == AuthState.CHALLENGE,
                func.jsonb_array_length(i.requirements) > 0,
                open_challenge,
            )
            conditions.append(attention if flt.attention else ~attention)
        if flt.eligible is not None:
            eligible = self._search_eligible(now)
            conditions.append(eligible if flt.eligible else ~eligible)
        if flt.has_override is not None:
            override = (
                self._search_active_override(now) if facet_columns is None else facet_columns.active_override
            )
            conditions.append(override if flt.has_override else ~override)
        if flt.requirement is not None:
            conditions.append(i.requirements.contains([{"code": flt.requirement}]))
        if flt.factor is not None:
            conditions.append(i.verified_factors.contains([flt.factor]))
        if flt.factor_state is not None:
            factor_state = select(literal(1)).where(
                REGION_STATES.c.identity_id == i.id,
                REGION_STATES.c.region == "verification",
                REGION_STATES.c.state == flt.factor_state,
            )
            if flt.factor is not None:
                factor_state = factor_state.where(REGION_STATES.c.key == flt.factor)
            conditions.append(factor_state.exists())
        if flt.tier_factors:
            conditions.append(
                or_(
                    *(
                        and_(i.service == service, i.verified_factors.contains(sorted(factors)))
                        for service, factors in sorted(flt.tier_factors.items())
                    )
                )
            )
        if flt.proxy is not None:
            escaped_proxy = flt.proxy.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            proxy_match = (
                select(literal(1))
                .select_from(BINDINGS.join(PROXIES, BINDINGS.c.proxy_id == PROXIES.c.id))
                .where(
                    BINDINGS.c.identity_id == i.id,
                    or_(
                        PROXIES.c.host.ilike(f"%{escaped_proxy}%", escape="\\"),
                        sa_cast(PROXIES.c.id, Text).ilike(f"{escaped_proxy}%", escape="\\"),
                    ),
                )
                .exists()
            )
            conditions.append(proxy_match)
        if flt.has_proxy is not None or flt.proxy_status:
            assigned = (
                select(literal(1)).where(BINDINGS.c.identity_id == i.id).exists()
                if facet_columns is None
                else facet_columns.proxy_status.is_not(None)
            )
            if flt.proxy_status:
                statuses = sorted(flt.proxy_status)
                status_match = (
                    select(literal(1))
                    .select_from(BINDINGS.join(PROXIES, BINDINGS.c.proxy_id == PROXIES.c.id))
                    .where(BINDINGS.c.identity_id == i.id, PROXIES.c.status.in_(statuses))
                    .exists()
                    if facet_columns is None
                    else facet_columns.proxy_status.in_(statuses)
                )
                conditions.append(or_(~assigned, status_match) if flt.has_proxy is False else status_match)
            else:
                conditions.append(assigned if flt.has_proxy else ~assigned)
        if flt.proxy_country:
            country = (
                select(PROXIES.c.country)
                .select_from(BINDINGS.join(PROXIES, BINDINGS.c.proxy_id == PROXIES.c.id))
                .where(BINDINGS.c.identity_id == i.id)
                .correlate(IDENTITIES)
                .scalar_subquery()
                if facet_columns is None
                else facet_columns.proxy_country
            )
            conditions.append(func.coalesce(country, "none").in_(sorted(flt.proxy_country)))
        if flt.linked is not None:
            linked = (
                select(literal(1))
                .where(or_(LINKS.c.identity_id == i.id, LINKS.c.linked_identity_id == i.id))
                .exists()
            )
            conditions.append(linked if flt.linked else ~linked)
        if flt.credential_unverified is not None:
            waiting = (
                select(literal(1))
                .where(
                    CREDENTIALS.c.identity_id == i.id,
                    CREDENTIALS.c.space_id == self.space.id,
                    CREDENTIALS.c.lifecycle == "active",
                    or_(
                        CREDENTIALS.c.expires_at.is_(None),
                        CREDENTIALS.c.expires_at > now,
                    ),
                    CREDENTIALS.c.last_verified_at.is_(None),
                    CREDENTIALS.c.last_rejected_at.is_(None),
                )
                .exists()
            )
            conditions.append(waiting if flt.credential_unverified else ~waiting)
        if flt.credentials_rejected is not None:
            # Приоритет состояний совпадает с domain.credentials.access_state.
            rejected = (
                select(literal(1))
                .where(
                    CREDENTIALS.c.identity_id == i.id,
                    CREDENTIALS.c.space_id == self.space.id,
                    CREDENTIALS.c.lifecycle.not_in(("disabled", "revoked", "invalidated")),
                    or_(CREDENTIALS.c.expires_at.is_(None), CREDENTIALS.c.expires_at > now),
                    CREDENTIALS.c.last_rejected_at.is_not(None),
                )
                .exists()
            )
            conditions.append(rejected if flt.credentials_rejected else ~rejected)
        if flt.verified:
            credential_verified = (
                select(func.max(CREDENTIALS.c.last_verified_at))
                .where(
                    CREDENTIALS.c.identity_id == i.id,
                    CREDENTIALS.c.space_id == self.space.id,
                    CREDENTIALS.c.lifecycle != "revoked",
                )
                .scalar_subquery()
            )
            session_verified = (
                select(func.max(SESSIONS.c.last_verified_at))
                .where(
                    SESSIONS.c.identity_id == i.id,
                    SESSIONS.c.space_id == self.space.id,
                    SESSIONS.c.status != SessionStatus.REVOKED,
                )
                .scalar_subquery()
            )
            latest = func.greatest(credential_verified, session_verified)
            day = now - func.make_interval(0, 0, 0, 0, 24, type_=Interval())
            week = now - func.make_interval(0, 0, 0, 0, 168, type_=Interval())
            buckets = {
                "day": latest >= day,
                "week": and_(latest < day, latest >= week),
                "older": latest < week,
                "never": latest.is_(None),
            }
            conditions.append(or_(*(buckets[value] for value in sorted(flt.verified))))
        if flt.session_unverified is not None:
            pending = (
                select(literal(1))
                .where(
                    SESSIONS.c.identity_id == i.id,
                    SESSIONS.c.space_id == self.space.id,
                    SESSIONS.c.status != SessionStatus.REVOKED,
                    SESSIONS.c.last_verified_at.is_(None),
                    SESSIONS.c.last_rejected_at.is_(None),
                )
                .exists()
            )
            conditions.append(pending if flt.session_unverified else ~pending)
        if flt.without_link:
            outgoing = select(literal(1)).where(
                LINKS.c.space_id == self.space.id,
                LINKS.c.identity_id == i.id,
                LINKS.c.role.in_(sorted(flt.without_link)),
            )
            conditions.append(~outgoing.exists())
        if flt.not_target_of is not None:
            conditions.append(~self._incoming_link_exists(i.id, flt.not_target_of))
        if flt.is_target_of is not None:
            conditions.append(self._incoming_link_exists(i.id, flt.is_target_of))
        if flt.created_from is not None:
            conditions.append(i.created_at >= flt.created_from)
        if flt.created_to is not None:
            conditions.append(i.created_at < flt.created_to)
        if flt.last_leased_from is not None or flt.last_leased_to is not None:
            last_lease = select(literal(1)).where(HISTORY.c.identity_id == i.id)
            if flt.last_leased_from is not None:
                last_lease = last_lease.where(HISTORY.c.acquired_at >= flt.last_leased_from)
            if flt.last_leased_to is not None:
                last_lease = last_lease.where(HISTORY.c.acquired_at < flt.last_leased_to)
            conditions.append(last_lease.exists())
        if flt.synced_from is not None or flt.synced_to is not None:
            synced = select(literal(1)).where(
                REGION_STATES.c.identity_id == i.id,
                REGION_STATES.c.synced_at.is_not(None),
            )
            if flt.synced_from is not None:
                synced = synced.where(REGION_STATES.c.synced_at >= flt.synced_from)
            if flt.synced_to is not None:
                synced = synced.where(REGION_STATES.c.synced_at < flt.synced_to)
            conditions.append(synced.exists())
        if flt.standing_changed_from is not None or flt.standing_changed_to is not None:
            standing_changed = select(literal(1)).where(
                REGION_STATES.c.identity_id == i.id,
                REGION_STATES.c.region == "standing",
            )
            if flt.standing_changed_from is not None:
                standing_changed = standing_changed.where(
                    REGION_STATES.c.changed_at >= flt.standing_changed_from
                )
            if flt.standing_changed_to is not None:
                standing_changed = standing_changed.where(
                    REGION_STATES.c.changed_at < flt.standing_changed_to
                )
            conditions.append(standing_changed.exists())
        if flt.auth_lost_from is not None or flt.auth_lost_to is not None:
            auth_changed = select(literal(1)).where(
                REGION_STATES.c.identity_id == i.id,
                REGION_STATES.c.region == "auth",
                REGION_STATES.c.key == "default",
            )
            if flt.auth_lost_from is not None:
                auth_changed = auth_changed.where(REGION_STATES.c.changed_at >= flt.auth_lost_from)
            if flt.auth_lost_to is not None:
                auth_changed = auth_changed.where(REGION_STATES.c.changed_at < flt.auth_lost_to)
            conditions.extend((i.auth_state != AuthState.AUTHENTICATED, auth_changed.exists()))
        return conditions

    def _account_facets_statement(self, facets: FacetFilters) -> Select[Any]:
        now = func.now()
        i = IDENTITIES.c
        in_space = i.space_id == self.space.id
        common = self._search_conditions(facets.common, now)
        if not facets.choices:
            return (
                select(func.count().label("account_total")).select_from(IDENTITIES).where(in_space, *common)
            )

        by_country = "proxy_country" in facets.choices
        accounts = select(*(i[column] for column in REGION_COLUMNS.values())).where(in_space, *common)
        if "proxy" in facets.choices or by_country:
            # PK привязки — identity_id, а внешний ключ гарантирует наличие прокси.
            bound_proxies = BINDINGS.join(PROXIES, BINDINGS.c.proxy_id == PROXIES.c.id)
            accounts = accounts.select_from(
                IDENTITIES.outerjoin(bound_proxies, i.id == BINDINGS.c.identity_id)
            )
            if "proxy" in facets.choices:
                accounts = accounts.add_columns(PROXIES.c.status.label("proxy_status"))
            if by_country:
                accounts = accounts.add_columns(PROXIES.c.country.label("proxy_country"))
        if "leased" in facets.choices:
            accounts = accounts.add_columns(self._search_live_lease(now).label("live_lease"))
        if "has_override" in facets.choices:
            accounts = accounts.add_columns(self._search_active_override(now).label("active_override"))
        if "leased" in facets.choices or "has_override" in facets.choices:
            # OFFSET 0 мешает PostgreSQL подставить EXISTS обратно в каждый FILTER агрегата.
            accounts = accounts.offset(0)
        rows = accounts.subquery("facet_accounts")

        selected = {name: self._search_conditions(flt, now, rows.c) for name, flt in facets.selected.items()}
        total_conditions = [condition for group in selected.values() for condition in group]
        total = func.count().filter(*total_conditions) if total_conditions else func.count()
        counts = [total.label("account_total")]
        for name, choices in facets.choices.items():
            others = [condition for block, group in selected.items() if block != name for condition in group]
            if name == "proxy_country":
                country_count = func.count().filter(*others) if others else func.count()
                continue
            for value, flt in choices.items():
                counts.append(
                    func.count()
                    .filter(*others, *self._search_conditions(flt, now, rows.c))
                    .label(f"{name}_{value}")
                )
        statement = select().add_columns(*counts).select_from(rows)
        if not by_country:
            return statement
        grouped = (
            statement.add_columns(rows.c.proxy_country, country_count.label("country_count"))
            .group_by(rows.c.proxy_country)
            .subquery("facet_countries")
        )
        countries = (
            select(func.array_agg(PROXIES.c.country.distinct()))
            .where(PROXIES.c.space_id == self.space.id, PROXIES.c.country.is_not(None))
            .scalar_subquery()
        )
        return select(
            *(func.coalesce(func.sum(grouped.c[count.name]), 0).label(count.name) for count in counts),
            countries.label("space_proxy_countries"),
            func.jsonb_object_agg(
                func.coalesce(grouped.c.proxy_country, "none"), grouped.c.country_count
            ).label("proxy_country_counts"),
        )

    async def aggregate_fields(self, service: str, flt: SearchFilter, spec: AggregateSpec) -> FieldAggregate:
        i = IDENTITIES.c
        source: FromClause = IDENTITIES
        documents = {}
        for index, namespace in enumerate(spec.namespaces):
            data = DATA.alias(f"aggregate_data_{index}")
            source = source.outerjoin(
                data,
                and_(
                    data.c.identity_id == i.id, data.c.space_id == i.space_id, data.c.namespace == namespace
                ),
            )
            documents[namespace] = data.c.data

        def raw_field(field: FieldInfo) -> Any:
            document = documents[field.namespace] if field.namespace is not None else i[field.source]
            return document[field.path]

        group_by = spec.group_by
        if isinstance(group_by, FieldInfo):
            key = _aggregate_group_expression(raw_field(group_by), group_by)
        elif group_by is not None:
            key = i[SYSTEM_GROUP_COLUMNS[group_by]].collate("C")
        else:
            key = literal(None, Integer)

        columns = [key.label("group_key")]
        for index, (field, action) in enumerate(spec.measures):
            raw = raw_field(field)
            columns.append(
                (raw.astext if action == "count" else _typed_json_scalar(raw, field.kind)).label(
                    f"value_{index}"
                )
            )
            if action != "count":
                columns.append(raw.astext.is_not(None).label(f"present_{index}"))
        accounts = (
            select(*columns)
            .select_from(source)
            .where(
                i.space_id == self.space.id, i.service == service, *self._search_conditions(flt, func.now())
            )
            .subquery()
        )
        rows = accounts
        if group_by is not None:
            sizes = select(
                *accounts.c, func.count().over(partition_by=accounts.c.group_key).label("group_size")
            ).subquery()
            # Пустая группа получает место в пределах лимита, если она присутствует.
            ranked = select(
                *sizes.c,
                func.dense_rank()
                .over(order_by=(sizes.c.group_key.is_not(None), sizes.c.group_size.desc(), sizes.c.group_key))
                .label("group_rank"),
            ).subquery()
            other = ranked.c.group_rank > GROUP_LIMIT
            rows = select(
                *(col for col in ranked.c if col.key != "group_key"),
                case((~other, ranked.c.group_key)).label("group_key"),
                other.label("other"),
            ).subquery()

        counts = func.count().label("accounts")
        summary = [counts]
        for index, (_, action) in enumerate(spec.measures):
            value = rows.c[f"value_{index}"]
            present = func.count(value)
            result = (
                present if action == "count" else getattr(func, "sum" if action == "avg" else action)(value)
            )
            summary.extend(
                (
                    result.label(f"value_{index}"),
                    present.label(f"with_value_{index}"),
                    (
                        func.count().filter(rows.c[f"present_{index}"], value.is_(None))
                        if action != "count"
                        else literal(0)
                    ).label(f"invalid_{index}"),
                )
            )

        stmt = select(*summary).select_from(rows)
        if group_by is not None:
            keys = (rows.c.group_key, rows.c.other)
            is_total = func.grouping(*keys).label("is_total")
            stmt = (
                stmt.add_columns(*keys, is_total)
                .group_by(func.grouping_sets(tuple_(*keys), tuple_()))
                .order_by(is_total.desc(), rows.c.other, counts.desc(), rows.c.group_key.nulls_last())
            )
        groups = [
            AggregateGroup(
                key=spec.group_key(row.get("group_key")),
                accounts=row["accounts"],
                measures=tuple(
                    measure_result(
                        action, row[f"value_{index}"], row[f"with_value_{index}"], row[f"invalid_{index}"]
                    )
                    for index, (_, action) in enumerate(spec.measures)
                ),
                other=bool(row.get("other")),
            )
            for row in (await self.execute(stmt)).mappings()
        ]
        return FieldAggregate(groups[0], tuple(groups[1:]))

    async def search_identities(
        self,
        flt: SearchFilter,
        *,
        limit: int,
        after: tuple[Any, UUID] | None,
        count_limit: int | Literal["exact"] | None,
    ) -> tuple[list[IdentityRow], int | None]:
        i = IDENTITIES.c
        now = literal(await self.now(), type_=DateTime(timezone=True))
        conditions = [i.space_id == self.space.id, *self._search_conditions(flt, now)]
        # строки сравниваются по кодам символов (COLLATE "C"): порядок не зависит от локали базы
        # и совпадает с MemoryStore (R2-P16)
        direct_sort = {
            "auth_state": i.auth_state.collate("C"),
            "availability": i.availability.collate("C"),
            "created_at": i.created_at,
            "error_score": i.error_score,
            "external_ref": i.external_ref.collate("C"),
            "lifecycle": i.lifecycle.collate("C"),
            "service": i.service.collate("C"),
            "standing": i.standing.collate("C"),
        }
        if flt.profile_sort is not None:
            sort_expr = _profile_sort_expression(i.profile, i.service, flt.profile_sort)
        elif flt.sort_by == "eligible":
            sort_expr = case((self._search_eligible(now), 1), else_=0)
        elif flt.sort_by == "leased":
            sort_expr = case((self._search_live_lease(now), 1), else_=0)
        elif flt.sort_by == "last_leased_at":
            sort_expr = (
                select(func.max(HISTORY.c.acquired_at)).where(HISTORY.c.identity_id == i.id).scalar_subquery()
            )
        elif flt.sort_by == "synced_at":
            sort_expr = (
                select(func.max(REGION_STATES.c.synced_at))
                .where(REGION_STATES.c.identity_id == i.id)
                .scalar_subquery()
            )
        elif flt.sort_by == "verification_tier":
            tier_cases = [
                (
                    and_(i.service == service, i.verified_factors.contains(sorted(factors))),
                    index,
                )
                for service, tiers in sorted(flt.sort_tiers.items())
                for index, factors in reversed(tuple(enumerate(tiers)))
            ]
            sort_expr = case(*tier_cases, else_=None) if tier_cases else literal(None)
        else:
            sort_expr = direct_sort[flt.sort_by]
        page = select(IDENTITIES).where(*conditions)
        # I6.2 (R2-D09): по колонке NOT NULL курсор сравнивается кортежем, а NULLS LAST не
        # добавляется — иначе планировщик не берёт индекс (space_id, created_at, id)
        nullable_sort = flt.sort_by not in NOT_NULL_SORTS
        if after is not None:
            after_value, after_id = after
            if not nullable_sort:
                pair = tuple_(sort_expr, i.id)
                boundary = tuple_(literal(after_value), literal(after_id))
                page = page.where(pair < boundary if flt.sort_desc else pair > boundary)
            elif after_value is None:
                page = page.where(sort_expr.is_(None), i.id < after_id)
            else:
                comparison = sort_expr < after_value if flt.sort_desc else sort_expr > after_value
                page = page.where(
                    or_(
                        sort_expr.is_(None),
                        comparison,
                        and_(sort_expr == after_value, i.id < after_id),
                    )
                )
        if nullable_sort:
            ordering = sort_expr.desc().nulls_last() if flt.sort_desc else sort_expr.asc().nulls_last()
        else:
            ordering = sort_expr.desc() if flt.sort_desc else sort_expr.asc()
        page = page.order_by(ordering, i.id.desc()).limit(limit)
        if flt.profile_sort is not None:
            page = page.add_columns(sort_expr.label("profile_sort_value"))
        rows = [
            IdentityRow(**{f: r[f] for f in IDENTITY_FIELDS}, profile_sort_value=r.get("profile_sort_value"))
            for r in (await self.execute(page)).mappings()
        ]
        total = None
        if count_limit is not None:
            matching = select(i.id).where(*conditions)
            if isinstance(count_limit, int):
                matching = matching.limit(count_limit + 1)
            total = int(
                (await self.execute(select(func.count()).select_from(matching.subquery()))).scalar_one()
            )
        return rows, total

    # --------------------------------------------------------- логи аренды

    async def insert_lease_logs(self, rows: Sequence[dict[str, Any]]) -> None:
        if rows:
            await self.execute(insert(LEASE_LOGS).values([{**r, "space_id": self.space.id} for r in rows]))

    async def lease_log_page(
        self,
        lease_id: UUID,
        *,
        limit: int,
        after: int | None,
        min_level: int | None,
        since: datetime | None,
        until: datetime | None,
    ) -> list[LeaseLogRow]:
        # индекс ix_ih_lease_logs_lease (lease_id, id) даёт и отбор, и порядок
        stmt = select(
            LEASE_LOGS.c.id,
            LEASE_LOGS.c.lease_id,
            LEASE_LOGS.c.identity_id,
            LEASE_LOGS.c.ts,
            LEASE_LOGS.c.level,
            LEASE_LOGS.c.message,
            LEASE_LOGS.c.fields,
        ).where(LEASE_LOGS.c.lease_id == lease_id, LEASE_LOGS.c.space_id == self.space.id)
        if after is not None:
            stmt = stmt.where(LEASE_LOGS.c.id > after)
        if min_level is not None:
            stmt = stmt.where(LEASE_LOGS.c.level >= min_level)
        if since is not None:
            stmt = stmt.where(LEASE_LOGS.c.ts >= since)
        if until is not None:
            stmt = stmt.where(LEASE_LOGS.c.ts < until)
        rows = (await self.execute(stmt.order_by(LEASE_LOGS.c.id).limit(limit))).mappings()
        return [LeaseLogRow(**{**row, "fields": dict(row["fields"] or {})}) for row in rows]

    # --------------------------------------------------------- read-модели

    async def regions_for(self, ids: Sequence[UUID]) -> dict[UUID, list[tuple[str, str, RegionState]]]:
        """I6.2: регионы страницы одним запросом вместо запроса на строку."""
        if not ids:
            return {}
        rows = await self.execute(
            select(REGION_STATES)
            .where(
                _any_of(REGION_STATES.c.identity_id, list(ids)),
                REGION_STATES.c.space_id == self.space.id,
            )
            .order_by(REGION_STATES.c.identity_id, REGION_STATES.c.region, REGION_STATES.c.key)
        )
        found: dict[UUID, list[tuple[str, str, RegionState]]] = {}
        for r in rows.mappings():
            values = {f: r[f] for f in REGION_FIELDS}
            values["change_source"] = ChangeSource(values["change_source"])
            found.setdefault(r["identity_id"], []).append((r["region"], r["key"], RegionState(**values)))
        return found

    async def live_leases_for(self, ids: Sequence[UUID]) -> dict[UUID, list[LeaseRow]]:
        if not ids:
            return {}
        rows = await self.execute(
            select(LEASES)
            .where(
                _any_of(LEASES.c.identity_id, list(ids)),
                LEASES.c.space_id == self.space.id,
                LEASES.c.expires_at > func.now(),
            )
            .order_by(LEASES.c.acquired_at, LEASES.c.lease_id)
        )
        found: dict[UUID, list[LeaseRow]] = {}
        for row in rows.mappings():
            found.setdefault(row["identity_id"], []).append(_lease_row(row))
        return found

    async def bindings_for(self, ids: Sequence[UUID]) -> dict[UUID, ProxyRow]:
        if not ids:
            return {}
        rows = await self.execute(
            select(PROXIES, BINDINGS.c.identity_id.label("bound_identity_id"))
            .join(BINDINGS, BINDINGS.c.proxy_id == PROXIES.c.id)
            .where(
                _any_of(BINDINGS.c.identity_id, list(ids)),
                BINDINGS.c.space_id == self.space.id,
            )
        )
        return {row["bound_identity_id"]: _proxy_row(row) for row in rows.mappings()}

    async def last_lease_for(self, ids: Sequence[UUID]) -> dict[UUID, LeaseHistoryRow]:
        if not ids:
            return {}
        ranked = (
            select(
                HISTORY,
                func.row_number()
                .over(
                    partition_by=HISTORY.c.identity_id,
                    order_by=HISTORY.c.acquired_at.desc(),
                )
                .label("rank"),
            )
            .where(
                _any_of(HISTORY.c.identity_id, list(ids)),
                HISTORY.c.space_id == self.space.id,
            )
            .subquery()
        )
        rows = await self.execute(select(ranked).where(ranked.c.rank == 1))
        return {
            r["identity_id"]: LeaseHistoryRow(**{f: r[f] for f in LEASE_HISTORY_FIELDS})
            for r in rows.mappings()
        }

    async def quota_usage_for(self, ids: Sequence[UUID]) -> dict[UUID, list[QuotaWindow]]:
        if not ids:
            return {}
        rows = await self.execute(
            select(
                QUOTAS.c.identity_id,
                QUOTAS.c.kind,
                QUOTAS.c.window_seconds,
                QUOTAS.c.window_start,
                QUOTAS.c.used,
            )
            .where(
                _any_of(QUOTAS.c.identity_id, list(ids)),
                QUOTAS.c.space_id == self.space.id,
                QUOTAS.c.window_start + func.make_interval(0, 0, 0, 0, 0, 0, QUOTAS.c.window_seconds)
                > func.now(),
            )
            .order_by(QUOTAS.c.identity_id, QUOTAS.c.kind, QUOTAS.c.window_seconds)
        )
        found: dict[UUID, list[QuotaWindow]] = {}
        for r in rows:
            found.setdefault(r.identity_id, []).append(
                QuotaWindow(r.kind, r.window_seconds, r.window_start, r.used)
            )
        return found

    async def list_regions(self, identity_id: UUID) -> list[tuple[str, str, RegionState]]:
        rows = await self.execute(
            select(REGION_STATES)
            .where(REGION_STATES.c.identity_id == identity_id, REGION_STATES.c.space_id == self.space.id)
            .order_by(REGION_STATES.c.region, REGION_STATES.c.key)
        )
        result = []
        for r in rows.mappings():
            values = {f: r[f] for f in REGION_FIELDS}
            values["change_source"] = ChangeSource(values["change_source"])
            result.append((r["region"], r["key"], RegionState(**values)))
        return result

    async def current_lease(self, identity_id: UUID) -> LeaseRow | None:
        live = await self.live_leases(identity_id)
        return live[0] if live else None

    async def lease_by_id(self, lease_id: UUID) -> LeaseRow | None:
        row = (
            (
                await self.execute(
                    select(LEASES).where(
                        LEASES.c.lease_id == lease_id,
                        LEASES.c.space_id == self.space.id,
                        LEASES.c.expires_at > func.now(),
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _lease_row(row) if row else None

    async def live_leases(self, identity_id: UUID) -> list[LeaseRow]:
        rows = await self.execute(
            select(LEASES)
            .where(
                LEASES.c.identity_id == identity_id,
                LEASES.c.space_id == self.space.id,
                LEASES.c.expires_at > func.now(),
            )
            .order_by(LEASES.c.acquired_at, LEASES.c.lease_id)
        )
        return [_lease_row(row) for row in rows.mappings()]

    async def data_namespaces(self, identity_id: UUID) -> list[tuple[str, int, int, datetime]]:
        rows = await self.execute(
            select(DATA.c.namespace, DATA.c.schema_version, DATA.c.version, DATA.c.updated_at)
            .where(DATA.c.identity_id == identity_id, DATA.c.space_id == self.space.id)
            .order_by(DATA.c.namespace)
        )
        return [(r.namespace, r.schema_version, r.version, r.updated_at) for r in rows]

    async def region_counts(self, service: str | None) -> list[tuple[str, str, str, int]]:
        result: list[tuple[str, str, str, int]] = []
        for column in ("lifecycle", "standing", "auth_state", "availability"):
            col = IDENTITIES.c[column]
            stmt = select(IDENTITIES.c.service, col, func.count()).where(
                IDENTITIES.c.space_id == self.space.id
            )
            if service is not None:
                stmt = stmt.where(IDENTITIES.c.service == service)
            grouped: list[Any] = list(await self.execute(stmt.group_by(IDENTITIES.c.service, col)))
            result.extend((str(r[0]), column, str(r[1]), int(r[2])) for r in grouped)
        return result

    async def overview_snapshot(self) -> OverviewSnapshot:
        i = IDENTITIES.c
        now = await self.now()
        # некоррелированные подзапросы: множество считается один раз, а не на каждую строку (R2-D15)
        live_lease = i.id.in_(
            select(LEASES.c.identity_id).where(LEASES.c.space_id == self.space.id, LEASES.c.expires_at > now)
        )
        open_challenge = i.id.in_(
            select(CHALLENGES.c.identity_id).where(
                CHALLENGES.c.space_id == self.space.id, CHALLENGES.c.resolved_at.is_(None)
            )
        )
        currently_available = or_(
            i.availability == Availability.AVAILABLE,
            and_(
                i.availability.in_([Availability.PAUSED, Availability.COOLING]),
                i.availability_until.is_not(None),
                i.availability_until <= now,
            ),
        )
        eligible = and_(
            i.lifecycle == Lifecycle.READY,
            i.standing.in_(["good", "limited"]),
            i.auth_state == AuthState.AUTHENTICATED,
            currently_available,
        )
        heavy = or_(
            i.standing.in_(["frozen", "banned", "deleted"]),
            i.auth_state == AuthState.SESSION_INVALID,
            i.availability == Availability.QUARANTINED,
        )
        action_required = or_(
            i.auth_state == AuthState.CHALLENGE,
            func.jsonb_array_length(i.requirements) > 0,
            open_challenge,
        )
        summary_rows = (
            await self.execute(
                select(
                    i.service,
                    func.count().label("total"),
                    func.count().filter(eligible).label("eligible"),
                    func.count().filter(live_lease).label("leased"),
                    func.count().filter(heavy).label("heavy"),
                    func.count().filter(open_challenge).label("open_challenges"),
                    func.count().filter(action_required).label("action_required"),
                    func.count().filter(i.created_at >= now - timedelta(days=1)).label("added_24h"),
                    func.count().filter(i.created_at >= now - timedelta(days=7)).label("added_7d"),
                )
                .where(i.space_id == self.space.id)
                .group_by(i.service)
                .order_by(i.service)
            )
        ).mappings()
        services = tuple(
            OverviewServiceRow(
                service=str(row["service"]),
                total=int(row["total"]),
                eligible=int(row["eligible"]),
                leased=int(row["leased"]),
                heavy=int(row["heavy"]),
                open_challenges=int(row["open_challenges"]),
                action_required=int(row["action_required"]),
                added_24h=int(row["added_24h"]),
                added_7d=int(row["added_7d"]),
            )
            for row in summary_rows
        )

        factor_rows = await self.execute(
            select(i.service, i.verified_factors, func.count().label("count"))
            .where(i.space_id == self.space.id)
            .group_by(i.service, i.verified_factors)
            .order_by(i.service, i.verified_factors)
        )
        factor_sets = tuple(
            (
                str(row["service"]),
                tuple(sorted(row["verified_factors"])),
                int(row["count"]),
            )
            for row in factor_rows.mappings()
        )

        verification_rows = await self.execute(
            select(
                i.service,
                REGION_STATES.c.key,
                REGION_STATES.c.state,
                func.count().label("count"),
            )
            .select_from(REGION_STATES.join(IDENTITIES, i.id == REGION_STATES.c.identity_id))
            .where(i.space_id == self.space.id, REGION_STATES.c.region == "verification")
            .group_by(i.service, REGION_STATES.c.key, REGION_STATES.c.state)
            .order_by(i.service, REGION_STATES.c.key, REGION_STATES.c.state)
        )
        verification_states = tuple(
            (str(row["service"]), str(row["key"]), str(row["state"]), int(row["count"]))
            for row in verification_rows.mappings()
        )

        requirement_rows = await self.execute(
            select(i.service, i.requirements).where(
                i.space_id == self.space.id, func.jsonb_array_length(i.requirements) > 0
            )
        )
        requirement_counts: dict[tuple[str, str], int] = {}
        requirement_deadlines: dict[tuple[str, str], datetime] = {}
        for row in requirement_rows.mappings():
            service = row["service"]
            requirements = row["requirements"]
            seen: set[str] = set()
            for requirement in requirements:
                if not isinstance(requirement, dict) or not isinstance(requirement.get("code"), str):
                    continue
                code = requirement["code"]
                key = (str(service), code)
                if code not in seen:
                    requirement_counts[key] = requirement_counts.get(key, 0) + 1
                    seen.add(code)
                deadline = _requirement_deadline(requirement.get("deadline"))
                if deadline is not None and (
                    key not in requirement_deadlines or deadline < requirement_deadlines[key]
                ):
                    requirement_deadlines[key] = deadline

        return OverviewSnapshot(
            services=services,
            factor_sets=factor_sets,
            verification_states=verification_states,
            requirements=tuple(
                OverviewRequirementRow(service, code, count, requirement_deadlines.get((service, code)))
                for (service, code), count in sorted(requirement_counts.items())
            ),
        )

    async def attention_rows(self) -> list[AttentionIdentityRow]:
        identity = IDENTITIES
        open_challenge = (
            select(literal(1))
            .where(
                CHALLENGES.c.identity_id == identity.c.id,
                CHALLENGES.c.space_id == self.space.id,
                CHALLENGES.c.resolved_at.is_(None),
            )
            .exists()
        )
        attention_region = (
            select(literal(1))
            .where(
                REGION_STATES.c.identity_id == identity.c.id,
                REGION_STATES.c.space_id == self.space.id,
                or_(
                    and_(
                        REGION_STATES.c.region == "verification",
                        REGION_STATES.c.state == "under_review",
                    ),
                    and_(
                        REGION_STATES.c.pinned_until.is_not(None),
                        REGION_STATES.c.pinned_until > func.now(),
                        REGION_STATES.c.raw_status.is_not(None),
                        REGION_STATES.c.raw_status != REGION_STATES.c.state,
                    ),
                ),
            )
            .exists()
        )
        identities = list(
            (
                await self.execute(
                    select(
                        identity.c.id,
                        identity.c.service,
                        identity.c.external_ref,
                        identity.c.availability,
                        identity.c.error_score,
                        identity.c.requirements,
                        identity.c.updated_at,
                    ).where(
                        identity.c.space_id == self.space.id,
                        or_(
                            func.jsonb_array_length(identity.c.requirements) > 0,
                            identity.c.availability == Availability.QUARANTINED,
                            open_challenge,
                            attention_region,
                        ),
                    )
                )
            ).mappings()
        )
        if not identities:
            return []
        identity_ids = [row["id"] for row in identities]
        region_rows = await self.execute(
            select(REGION_STATES).where(
                REGION_STATES.c.space_id == self.space.id,
                _any_of(REGION_STATES.c.identity_id, identity_ids),
            )
        )
        regions: dict[UUID, list[tuple[str, str, RegionState]]] = {}
        for row in region_rows.mappings():
            values = {field: row[field] for field in REGION_FIELDS}
            values["change_source"] = ChangeSource(values["change_source"])
            regions.setdefault(row["identity_id"], []).append(
                (row["region"], row["key"], RegionState(**values))
            )
        challenge_rows = await self.execute(
            select(
                CHALLENGES.c.id,
                CHALLENGES.c.identity_id,
                CHALLENGES.c.kind,
                CHALLENGES.c.hint,
                CHALLENGES.c.created_at,
                CHALLENGES.c.expires_at,
            ).where(
                CHALLENGES.c.space_id == self.space.id,
                _any_of(CHALLENGES.c.identity_id, identity_ids),
                CHALLENGES.c.resolved_at.is_(None),
            )
        )
        challenges = {
            row.identity_id: AttentionChallengeRow(row.id, row.kind, row.hint, row.created_at, row.expires_at)
            for row in challenge_rows
        }
        return [
            AttentionIdentityRow(
                id=row["id"],
                service=row["service"],
                external_ref=row["external_ref"],
                availability=row["availability"],
                error_score=row["error_score"],
                requirements=tuple(item for item in row["requirements"] if isinstance(item, dict)),
                regions=tuple(regions.get(row["id"], [])),
                challenge=challenges.get(row["id"]),
                updated_at=row["updated_at"],
            )
            for row in identities
        ]

    async def lease_history(
        self, identity_id: UUID, *, limit: int, before: datetime | None
    ) -> list[LeaseHistoryRow]:
        stmt = select(HISTORY).where(
            HISTORY.c.identity_id == identity_id, HISTORY.c.space_id == self.space.id
        )
        if before is not None:
            stmt = stmt.where(HISTORY.c.acquired_at < before)
        rows = await self.execute(stmt.order_by(HISTORY.c.acquired_at.desc()).limit(limit))
        return [LeaseHistoryRow(**{f: r[f] for f in LEASE_HISTORY_FIELDS}) for r in rows.mappings()]

    async def lease_stats(self, identity_id: UUID, since: datetime) -> LeaseStatsRow:
        base = [
            HISTORY.c.identity_id == identity_id,
            HISTORY.c.space_id == self.space.id,
            HISTORY.c.acquired_at >= since,
        ]
        held = func.coalesce(HISTORY.c.duration, func.now() - HISTORY.c.acquired_at)
        agg: Any = (
            await self.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(held), timedelta(0)),
                    func.avg(held),
                    func.max(held),
                    func.coalesce(func.sum(HISTORY.c.succeeded), 0),
                    func.coalesce(func.sum(HISTORY.c.failed), 0),
                ).where(*base)
            )
        ).one()
        reasons: list[Any] = list(
            await self.execute(
                select(func.coalesce(HISTORY.c.end_reason, "active"), func.count())
                .where(*base)
                .group_by(HISTORY.c.end_reason)
            )
        )
        ops: list[Any] = list(
            await self.execute(
                select(text("key"), func.sum(text("value::bigint")))
                .select_from(
                    HISTORY.join(
                        func.jsonb_each_text(HISTORY.c.operations).table_valued("key", "value"), literal(True)
                    )
                )
                .where(*base)
                .group_by(text("key"))
            )
        )
        return LeaseStatsRow(
            count=int(agg[0]),
            total=agg[1],
            average=agg[2],
            longest=agg[3],
            by_reason={str(r[0]): int(r[1]) for r in reasons},
            operations={str(r[0]): int(r[1]) for r in ops},
            succeeded=int(agg[4]),
            failed=int(agg[5]),
        )

    def _lease_read_statement(self) -> Select[Any]:
        # heartbeat эксклюзивной аренды пишется в ih_leases, в историю — раз в stats_flush (D-210)
        columns = [
            func.coalesce(LEASES.c.heartbeat_at, HISTORY.c.last_heartbeat_at).label(field)
            if field == "last_heartbeat_at"
            else HISTORY.c[field]
            for field in LEASE_READ_HISTORY_FIELDS
        ]
        return select(
            *columns,
            IDENTITIES.c.service,
            IDENTITIES.c.external_ref,
            LEASES.c.expires_at,
        ).select_from(
            HISTORY.join(
                IDENTITIES,
                and_(
                    IDENTITIES.c.id == HISTORY.c.identity_id,
                    IDENTITIES.c.space_id == HISTORY.c.space_id,
                ),
            ).outerjoin(
                LEASES,
                and_(
                    LEASES.c.lease_id == HISTORY.c.lease_id,
                    LEASES.c.space_id == HISTORY.c.space_id,
                ),
            )
        )

    @staticmethod
    def _lease_read_row(row: Any) -> LeaseReadRow:
        return LeaseReadRow(
            **{field: row[field] for field in LEASE_READ_HISTORY_FIELDS},
            service=row["service"],
            external_ref=row["external_ref"],
            expires_at=row["expires_at"],
        )

    async def lease_read_rows(self, since: datetime) -> list[LeaseReadRow]:
        stmt = self._lease_read_statement().where(
            HISTORY.c.space_id == self.space.id,
            or_(
                HISTORY.c.acquired_at >= since,
                HISTORY.c.released_at.is_(None),
                HISTORY.c.released_at >= since,
            ),
        )
        rows = (await self.execute(stmt.order_by(HISTORY.c.acquired_at.desc()))).mappings()
        return [self._lease_read_row(row) for row in rows]

    async def lease_read_page(
        self,
        *,
        limit: int,
        before: tuple[datetime, UUID] | None,
        pool: str | None,
        service: str | None,
        holder: str | None,
    ) -> list[LeaseReadRow]:
        stmt = self._lease_read_statement().where(HISTORY.c.space_id == self.space.id)
        if pool is not None:
            stmt = stmt.where(HISTORY.c.pool == pool)
        if service is not None:
            stmt = stmt.where(IDENTITIES.c.service == service)
        if holder is not None:
            stmt = stmt.where(HISTORY.c.holder == holder)
        if before is not None:
            stmt = stmt.where(tuple_(HISTORY.c.acquired_at, HISTORY.c.lease_id) < before)
        rows = (
            await self.execute(
                stmt.order_by(HISTORY.c.acquired_at.desc(), HISTORY.c.lease_id.desc()).limit(limit)
            )
        ).mappings()
        return [self._lease_read_row(row) for row in rows]

    async def lease_pool_rows(self, since: datetime) -> list[LeasePoolRow]:
        stmt = (
            select(
                HISTORY.c.pool,
                IDENTITIES.c.service,
                func.count().filter(HISTORY.c.released_at.is_(None)).label("active"),
                func.count().filter(HISTORY.c.acquired_at >= since).label("acquired"),
                func.max(HISTORY.c.acquired_at).label("last_acquired_at"),
            )
            .select_from(
                HISTORY.join(
                    IDENTITIES,
                    and_(
                        IDENTITIES.c.id == HISTORY.c.identity_id,
                        IDENTITIES.c.space_id == HISTORY.c.space_id,
                    ),
                )
            )
            .where(
                HISTORY.c.space_id == self.space.id,
                or_(
                    HISTORY.c.acquired_at >= since,
                    HISTORY.c.released_at.is_(None),
                    HISTORY.c.released_at >= since,
                ),
            )
            .group_by(HISTORY.c.pool, IDENTITIES.c.service)
            .order_by(HISTORY.c.pool.collate("C"), IDENTITIES.c.service.collate("C"))
        )
        rows = (await self.execute(stmt)).mappings()
        return [LeasePoolRow(**row) for row in rows]

    async def update_space(self, *, title: str | None, timezone: str | None) -> tuple[SpaceRef, SpaceRef]:
        columns = (SPACES.c.id, SPACES.c.slug, SPACES.c.title, SPACES.c.timezone)
        locked = (
            await self.execute(select(*columns).where(SPACES.c.id == self.space.id).with_for_update())
        ).one_or_none()
        if locked is None:
            raise NotFound("space", self.space.slug)
        before = SpaceRef(locked.id, locked.slug, locked.title, locked.timezone)
        after = replace(
            before,
            title=before.title if title is None else title,
            timezone=before.timezone if timezone is None else timezone,
        )
        if after != before:
            await self.execute(
                update(SPACES)
                .where(SPACES.c.id == self.space.id)
                .values(title=after.title, timezone=after.timezone)
            )
        return before, after

    async def identities_page(self, service: str, after: UUID | None, limit: int) -> list[IdentityRow]:
        stmt = select(IDENTITIES).where(
            IDENTITIES.c.space_id == self.space.id, IDENTITIES.c.service == service
        )
        if after is not None:
            stmt = stmt.where(IDENTITIES.c.id > after)
        rows = await self.execute(stmt.order_by(IDENTITIES.c.id).limit(limit))
        return [IdentityRow(**{f: r[f] for f in IDENTITY_FIELDS}) for r in rows.mappings()]

    # --------------------------------------------------------- исходящие вебхуки

    async def insert_webhook_endpoint(self, row: NewWebhookEndpoint) -> WebhookEndpointRow:
        values = {
            "id": row.id,
            "space_id": self.space.id,
            "url": row.url,
            "description": row.description,
            "event_types": row.event_types,
            "filter": row.filter,
            "min_severity": row.min_severity,
            "ordered": row.ordered,
            "payload": row.secret,
        }
        stored = (
            (await self.execute(insert(WEBHOOK_ENDPOINTS).values(**values).returning(WEBHOOK_ENDPOINTS)))
            .mappings()
            .one()
        )
        return _webhook_endpoint_row(stored, self.space.slug)

    async def get_webhook_endpoint(self, endpoint_id: UUID) -> WebhookEndpointRow | None:
        row = (
            (
                await self.execute(
                    select(WEBHOOK_ENDPOINTS).where(
                        WEBHOOK_ENDPOINTS.c.id == endpoint_id,
                        WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return _webhook_endpoint_row(row, self.space.slug) if row else None

    async def update_webhook_secret(self, endpoint_id: UUID, secret: dict[str, Any]) -> bool:
        result = await self.execute(
            update(WEBHOOK_ENDPOINTS)
            .where(
                WEBHOOK_ENDPOINTS.c.id == endpoint_id,
                WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
            )
            .values(payload=secret)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def update_webhook_endpoint(
        self,
        endpoint_id: UUID,
        *,
        url: str,
        description: str | None,
        event_types: list[str],
        filter: dict[str, Any],
        min_severity: str,
        ordered: bool | None = None,
    ) -> bool:
        values: dict[str, Any] = {
            "url": url,
            "description": description,
            "event_types": event_types,
            "filter": filter,
            "min_severity": min_severity,
        }
        if ordered is not None:
            values["ordered"] = ordered
        result = await self.execute(
            update(WEBHOOK_ENDPOINTS)
            .where(
                WEBHOOK_ENDPOINTS.c.id == endpoint_id,
                WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
            )
            .values(**values)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def delete_webhook_endpoint(self, endpoint_id: UUID) -> bool:
        result = await self.execute(
            delete(WEBHOOK_ENDPOINTS).where(
                WEBHOOK_ENDPOINTS.c.id == endpoint_id,
                WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def set_webhook_enabled(self, endpoint_id: UUID, enabled: bool, reason: str | None) -> bool:
        values: dict[str, Any] = {
            "enabled": enabled,
            "disabled_reason": None if enabled else reason,
        }
        if enabled:
            values["failure_streak"] = 0
        result = await self.execute(
            update(WEBHOOK_ENDPOINTS)
            .where(
                WEBHOOK_ENDPOINTS.c.id == endpoint_id,
                WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
            )
            .values(**values)
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            return False
        await self.execute(_resume_deliveries(endpoint_id) if enabled else _pause_deliveries(endpoint_id))
        return True

    async def retry_webhook_delivery(self, delivery_id: int) -> bool:
        row = (
            await self.execute(
                select(WEBHOOK_DELIVERIES.c.endpoint_id)
                .join(
                    WEBHOOK_ENDPOINTS,
                    WEBHOOK_ENDPOINTS.c.id == WEBHOOK_DELIVERIES.c.endpoint_id,
                )
                .where(
                    WEBHOOK_DELIVERIES.c.id == delivery_id,
                    WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
                )
                .with_for_update(of=WEBHOOK_DELIVERIES)
            )
        ).one_or_none()
        if row is None:
            return False
        await self.execute(
            update(WEBHOOK_DELIVERIES)
            .where(WEBHOOK_DELIVERIES.c.id == delivery_id)
            .values(
                status=DeliveryStatus.PENDING,
                attempt=0,
                next_attempt_at=func.now(),
                response_code=None,
                response_ms=None,
                error=None,
                delivered_at=None,
            )
        )
        await self.execute(
            update(WEBHOOK_ENDPOINTS)
            .where(WEBHOOK_ENDPOINTS.c.id == row.endpoint_id)
            .values(enabled=True, disabled_reason=None, failure_streak=0)
        )
        await self.execute(_resume_deliveries(row.endpoint_id))
        return True

    async def webhook_deliveries(self, endpoint_id: UUID, limit: int) -> list[WebhookDeliveryRow]:
        rows = (
            await self.execute(
                select(WEBHOOK_DELIVERIES)
                .join(
                    WEBHOOK_ENDPOINTS,
                    WEBHOOK_ENDPOINTS.c.id == WEBHOOK_DELIVERIES.c.endpoint_id,
                )
                .where(
                    WEBHOOK_DELIVERIES.c.endpoint_id == endpoint_id,
                    WEBHOOK_ENDPOINTS.c.space_id == self.space.id,
                )
                .order_by(WEBHOOK_DELIVERIES.c.created_at.desc(), WEBHOOK_DELIVERIES.c.id.desc())
                .limit(limit)
            )
        ).mappings()
        return [_webhook_delivery_row(row) for row in rows]

    async def webhook_endpoint_reads(self) -> list[WebhookEndpointReadRow]:
        e = WEBHOOK_ENDPOINTS.c
        rows = (
            await self.execute(
                select(
                    e.id,
                    e.url,
                    e.description,
                    e.event_types,
                    e.filter,
                    e.min_severity,
                    e.enabled,
                    e.disabled_reason,
                    e.failure_streak,
                    e.created_at,
                    e.ordered,
                )
                .where(e.space_id == self.space.id)
                .order_by(e.created_at.desc(), e.id.desc())
            )
        ).mappings()
        return [WebhookEndpointReadRow(**dict(row)) for row in rows]

    async def blocked_webhook_deliveries(self) -> dict[UUID, int]:
        d, ep = WEBHOOK_DELIVERIES.c, WEBHOOK_ENDPOINTS.c
        rows = (
            await self.execute(
                select(d.endpoint_id, func.count().label("blocked"))
                .select_from(WEBHOOK_DELIVERIES)
                .join(WEBHOOK_ENDPOINTS, ep.id == d.endpoint_id)
                .where(
                    ep.space_id == self.space.id,
                    d.status != DeliveryStatus.SUCCEEDED,
                    _blocked_by_earlier_delivery(d, ep),
                )
                .group_by(d.endpoint_id)
            )
        ).all()
        return {row.endpoint_id: int(row.blocked) for row in rows}

    async def webhook_delivery_read_page(
        self, *, limit: int, before: tuple[datetime, int] | None = None
    ) -> list[WebhookDeliveryRow]:
        d, e = WEBHOOK_DELIVERIES.c, WEBHOOK_ENDPOINTS.c
        query = (
            select(WEBHOOK_DELIVERIES)
            .join(WEBHOOK_ENDPOINTS, e.id == d.endpoint_id)
            .where(e.space_id == self.space.id)
        )
        if before is not None:
            query = query.where(tuple_(d.created_at, d.id) < before)
        rows = (await self.execute(query.order_by(d.created_at.desc(), d.id.desc()).limit(limit))).mappings()
        return [_webhook_delivery_row(row) for row in rows]

    # --------------------------------------------------------- Telegram-уведомления

    async def insert_notification_channel(self, row: NewNotificationChannel) -> NotificationChannelRow:
        stored = (
            (
                await self.execute(
                    insert(NOTIFICATION_CHANNELS)
                    .values(
                        id=row.id,
                        space_id=self.space.id,
                        kind="telegram",
                        title=row.title,
                        config=row.config,
                        payload=row.secret,
                    )
                    .returning(NOTIFICATION_CHANNELS)
                )
            )
            .mappings()
            .one()
        )
        return _notification_channel_row(stored)

    async def notification_channels(self) -> list[NotificationChannelRow]:
        rows = (
            await self.execute(
                select(NOTIFICATION_CHANNELS)
                .where(NOTIFICATION_CHANNELS.c.space_id == self.space.id)
                .order_by(NOTIFICATION_CHANNELS.c.created_at, NOTIFICATION_CHANNELS.c.id)
            )
        ).mappings()
        return [_notification_channel_row(row) for row in rows]

    async def get_notification_channel_secret(self, channel_id: UUID) -> NotificationChannelSecretRow | None:
        row = (
            (
                await self.execute(
                    select(NOTIFICATION_CHANNELS).where(
                        NOTIFICATION_CHANNELS.c.id == channel_id,
                        NOTIFICATION_CHANNELS.c.space_id == self.space.id,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return NotificationChannelSecretRow(
            id=row["id"],
            config=dict(row["config"]),
            secret=row["payload"],
        )

    async def update_notification_channel(
        self, channel_id: UUID, values: dict[str, Any], secret: dict[str, Any] | None
    ) -> bool:
        changes = dict(values)
        if secret is not None:
            changes["payload"] = secret
        if not changes:
            return await self._notification_channel_exists(channel_id)
        result = await self.execute(
            update(NOTIFICATION_CHANNELS)
            .where(
                NOTIFICATION_CHANNELS.c.id == channel_id,
                NOTIFICATION_CHANNELS.c.space_id == self.space.id,
            )
            .values(**changes)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def _notification_channel_exists(self, channel_id: UUID) -> bool:
        return (
            await self.execute(
                select(NOTIFICATION_CHANNELS.c.id).where(
                    NOTIFICATION_CHANNELS.c.id == channel_id,
                    NOTIFICATION_CHANNELS.c.space_id == self.space.id,
                )
            )
        ).scalar_one_or_none() is not None

    async def delete_notification_channel(self, channel_id: UUID) -> bool:
        result = await self.execute(
            delete(NOTIFICATION_CHANNELS).where(
                NOTIFICATION_CHANNELS.c.id == channel_id,
                NOTIFICATION_CHANNELS.c.space_id == self.space.id,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def insert_notification_rule(self, row: NewNotificationRule) -> NotificationRuleRow:
        if not await self._notification_channel_exists(row.channel_id):
            from identity_hub.errors import NotFound

            raise NotFound("notification channel", row.channel_id)
        stored = (
            (
                await self.execute(
                    insert(NOTIFICATION_RULES)
                    .values(
                        id=row.id,
                        space_id=self.space.id,
                        channel_id=row.channel_id,
                        name=row.name,
                        event_types=row.event_types,
                        min_severity=row.min_severity,
                        filter=row.filter,
                        digest_seconds=row.digest_seconds,
                        template=row.template,
                        created_by=row.created_by,
                    )
                    .returning(NOTIFICATION_RULES)
                )
            )
            .mappings()
            .one()
        )
        return _notification_rule_row(stored)

    async def notification_rules(self) -> list[NotificationRuleRow]:
        rows = (
            await self.execute(
                select(NOTIFICATION_RULES)
                .where(NOTIFICATION_RULES.c.space_id == self.space.id)
                # по имени: порядок не меняется от правки правила и совпадает с MemoryStore
                .order_by(NOTIFICATION_RULES.c.name, NOTIFICATION_RULES.c.id)
            )
        ).mappings()
        return [_notification_rule_row(row) for row in rows]

    async def notification_delivery_read_page(
        self, *, limit: int, before: tuple[datetime, int] | None = None
    ) -> list[NotificationDeliveryReadRow]:
        n, r, c = NOTIFICATIONS.c, NOTIFICATION_RULES.c, NOTIFICATION_CHANNELS.c
        query = (
            select(
                n.id,
                n.rule_id,
                r.name.label("rule_name"),
                n.channel_id,
                c.title.label("channel_title"),
                n.event_ids,
                n.status,
                n.attempt,
                n.scheduled_at,
                n.sent_at,
                n.error,
            )
            .join(NOTIFICATION_RULES, r.id == n.rule_id)
            .join(NOTIFICATION_CHANNELS, c.id == n.channel_id)
            .where(r.space_id == self.space.id, c.space_id == self.space.id)
        )
        if before is not None:
            query = query.where(tuple_(n.scheduled_at, n.id) < before)
        rows = (
            await self.execute(query.order_by(n.scheduled_at.desc(), n.id.desc()).limit(limit))
        ).mappings()
        return [NotificationDeliveryReadRow(**dict(row)) for row in rows]

    async def retry_notification_delivery(self, delivery_id: int) -> bool:
        n, r = NOTIFICATIONS.c, NOTIFICATION_RULES.c
        owned = (
            await self.execute(
                select(n.id)
                .join(NOTIFICATION_RULES, r.id == n.rule_id)
                .where(n.id == delivery_id, r.space_id == self.space.id)
                .with_for_update(of=NOTIFICATIONS)
            )
        ).scalar_one_or_none()
        if owned is None:
            return False
        await self.execute(
            update(NOTIFICATIONS)
            .where(n.id == delivery_id)
            .values(
                status=DeliveryStatus.PENDING,
                attempt=0,
                scheduled_at=func.now(),
                sent_at=None,
                error=None,
            )
        )
        return True

    async def update_notification_rule(self, rule_id: UUID, values: dict[str, Any]) -> bool:
        changes = {**values, "updated_at": func.now()}
        result = await self.execute(
            update(NOTIFICATION_RULES)
            .where(
                NOTIFICATION_RULES.c.id == rule_id,
                NOTIFICATION_RULES.c.space_id == self.space.id,
            )
            .values(**changes)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def delete_notification_rule(self, rule_id: UUID) -> bool:
        result = await self.execute(
            delete(NOTIFICATION_RULES).where(
                NOTIFICATION_RULES.c.id == rule_id,
                NOTIFICATION_RULES.c.space_id == self.space.id,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    # --------------------------------------------------------- обслуживание

    # --------------------------------------------------------- admin durable state (A4.1)

    @staticmethod
    def _import_run_row(row: Any) -> ImportRunRow:
        values = row._mapping if hasattr(row, "_mapping") else row
        return ImportRunRow(**{name: values[name] for name in IMPORT_RUN_FIELDS})

    async def get_import_run(self, run_id: UUID) -> ImportRunRow | None:
        row = (
            await self.execute(
                select(*(IMPORT_RUNS.c[name] for name in IMPORT_RUN_FIELDS)).where(
                    IMPORT_RUNS.c.id == run_id,
                    IMPORT_RUNS.c.space_id == self.space.id,
                )
            )
        ).one_or_none()
        return self._import_run_row(row) if row is not None else None

    async def list_import_runs(self, *, limit: int = 100) -> list[ImportRunRow]:
        rows = (
            await self.execute(
                select(*(IMPORT_RUNS.c[name] for name in IMPORT_RUN_FIELDS))
                .where(IMPORT_RUNS.c.space_id == self.space.id)
                .order_by(IMPORT_RUNS.c.started_at.desc(), IMPORT_RUNS.c.id.desc())
                .limit(limit)
            )
        ).all()
        return [self._import_run_row(row) for row in rows]

    async def create_import_run(self, run: NewImportRun, items: Sequence[NewImportItem]) -> bool:
        inserted = await self.execute(
            insert(IMPORT_RUNS)
            .values(
                id=run.id,
                space_id=self.space.id,
                service=run.service,
                actor=run.actor,
                source=run.source,
                on_existing=run.on_existing,
                verify_sessions=run.verify_sessions,
                labels=run.labels,
                total=run.total,
            )
            .on_conflict_do_nothing(index_elements=[IMPORT_RUNS.c.id])
        )
        if not inserted.rowcount:  # type: ignore[attr-defined]
            return False
        if items:
            await self.execute(
                insert(IMPORT_ITEMS).values(
                    [
                        {
                            "run_id": run.id,
                            "position": item.position,
                            "space_id": self.space.id,
                            "payload": item.payload,
                        }
                        for item in items
                    ]
                )
            )
        return True

    async def active_import_runs(self, *, limit: int = 10) -> list[ImportRunRow]:
        rows = (
            await self.execute(
                select(*(IMPORT_RUNS.c[name] for name in IMPORT_RUN_FIELDS))
                .where(
                    IMPORT_RUNS.c.space_id == self.space.id,
                    IMPORT_RUNS.c.state.in_(("pending", "running", "cancelling")),
                )
                .order_by(IMPORT_RUNS.c.started_at, IMPORT_RUNS.c.id)
                .limit(limit)
            )
        ).all()
        return [self._import_run_row(row) for row in rows]

    async def claim_import_items(
        self,
        run_id: UUID,
        *,
        worker: str,
        limit: int,
        claim_for: timedelta,
    ) -> list[ImportItemRow]:
        run = (
            await self.execute(
                select(IMPORT_RUNS.c.state, IMPORT_RUNS.c.cancel_requested_at)
                .where(
                    IMPORT_RUNS.c.id == run_id,
                    IMPORT_RUNS.c.space_id == self.space.id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if run is None or run.cancel_requested_at is not None or run.state not in {"pending", "running"}:
            return []
        await self.execute(
            update(IMPORT_ITEMS)
            .where(
                IMPORT_ITEMS.c.run_id == run_id,
                IMPORT_ITEMS.c.space_id == self.space.id,
                IMPORT_ITEMS.c.state == "running",
                IMPORT_ITEMS.c.claim_expires_at <= func.now(),
            )
            .values(state="pending", claimed_by=None, claim_expires_at=None)
        )
        candidates = (
            (
                await self.execute(
                    select(IMPORT_ITEMS.c.position)
                    .where(
                        IMPORT_ITEMS.c.run_id == run_id,
                        IMPORT_ITEMS.c.space_id == self.space.id,
                        IMPORT_ITEMS.c.state == "pending",
                    )
                    .order_by(IMPORT_ITEMS.c.position)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not candidates:
            return []
        rows = (
            await self.execute(
                update(IMPORT_ITEMS)
                .where(
                    IMPORT_ITEMS.c.run_id == run_id,
                    IMPORT_ITEMS.c.space_id == self.space.id,
                    IMPORT_ITEMS.c.position.in_(candidates),
                    IMPORT_ITEMS.c.state == "pending",
                )
                .values(
                    state="running",
                    claim_token=IMPORT_ITEMS.c.claim_token + 1,
                    claimed_by=worker,
                    claim_expires_at=func.now() + claim_for,
                )
                .returning(
                    IMPORT_ITEMS.c.run_id,
                    IMPORT_ITEMS.c.position,
                    IMPORT_ITEMS.c.claim_token,
                    IMPORT_ITEMS.c.payload,
                )
            )
        ).all()
        await self.execute(
            update(IMPORT_RUNS)
            .where(IMPORT_RUNS.c.id == run_id)
            .values(state="running", updated_at=func.now())
        )
        return [
            ImportItemRow(
                run_id=row.run_id,
                position=row.position,
                claim_token=row.claim_token,
                payload=row._mapping["payload"],
            )
            for row in sorted(rows, key=lambda item: item.position)
        ]

    async def finish_import_items(
        self, run_id: UUID, results: Sequence[ImportItemResult]
    ) -> ImportRunRow | None:
        run = (
            await self.execute(
                select(*(IMPORT_RUNS.c[name] for name in IMPORT_RUN_FIELDS))
                .where(
                    IMPORT_RUNS.c.id == run_id,
                    IMPORT_RUNS.c.space_id == self.space.id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if run is None:
            return None
        counts = {"created": 0, "updated": 0, "skipped": 0, "failed": 0}
        report = dict(run.report)
        report.setdefault("created_ids", [])
        report.setdefault("skipped", [])
        report.setdefault("failed", [])
        accepted = 0
        for item in results:
            item_state = "succeeded" if item.outcome in {"created", "updated"} else item.outcome
            updated_item = await self.execute(
                update(IMPORT_ITEMS)
                .where(
                    IMPORT_ITEMS.c.run_id == run_id,
                    IMPORT_ITEMS.c.position == item.position,
                    IMPORT_ITEMS.c.space_id == self.space.id,
                    IMPORT_ITEMS.c.state == "running",
                    IMPORT_ITEMS.c.claim_token == item.claim_token,
                )
                .values(
                    state=item_state,
                    claimed_by=None,
                    claim_expires_at=None,
                    error_code=item.error_code,
                    error=item.error[:500] if item.error else None,
                )
            )
            if not updated_item.rowcount:  # type: ignore[attr-defined]
                continue
            accepted += 1
            counts[item.outcome] += 1
            if item.outcome == "created" and item.identity_id is not None:
                report["created_ids"] = [*report["created_ids"][-4999:], str(item.identity_id)]
            elif item.outcome in {"skipped", "failed"}:
                entry = {
                    "position": item.position,
                    "external_ref": item.external_ref,
                    "code": item.error_code,
                    "reason": item.error,
                }
                report[item.outcome] = [*report[item.outcome][-999:], entry]
        remaining_running = (
            await self.execute(
                select(func.count())
                .select_from(IMPORT_ITEMS)
                .where(
                    IMPORT_ITEMS.c.run_id == run_id,
                    IMPORT_ITEMS.c.space_id == self.space.id,
                    IMPORT_ITEMS.c.state == "running",
                )
            )
        ).scalar_one()
        remaining_open = (
            await self.execute(
                select(func.count())
                .select_from(IMPORT_ITEMS)
                .where(
                    IMPORT_ITEMS.c.run_id == run_id,
                    IMPORT_ITEMS.c.space_id == self.space.id,
                    IMPORT_ITEMS.c.state.in_(("pending", "running")),
                )
            )
        ).scalar_one()
        terminal: str | None = None
        if run.cancel_requested_at is not None and remaining_running == 0:
            terminal = "cancelled"
        elif remaining_open == 0:
            terminal = "succeeded"
        values: dict[str, Any] = {
            "processed": IMPORT_RUNS.c.processed + accepted,
            "created": IMPORT_RUNS.c.created + counts["created"],
            "updated": IMPORT_RUNS.c.updated + counts["updated"],
            "skipped": IMPORT_RUNS.c.skipped + counts["skipped"],
            "failed": IMPORT_RUNS.c.failed + counts["failed"],
            "report": report,
            "updated_at": func.now(),
        }
        if terminal is not None:
            values.update(state=terminal, finished_at=func.now())
        await self.execute(update(IMPORT_RUNS).where(IMPORT_RUNS.c.id == run_id).values(**values))
        if terminal is not None:
            finished = delete(IMPORT_ITEMS).where(IMPORT_ITEMS.c.run_id == run_id)
            await self.execute(finished)
        return await self.get_import_run(run_id)

    async def request_import_cancel(self, run_id: UUID) -> ImportRunRow | None:
        run = (
            await self.execute(
                select(IMPORT_RUNS.c.state)
                .where(
                    IMPORT_RUNS.c.id == run_id,
                    IMPORT_RUNS.c.space_id == self.space.id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if run is None:
            return None
        if run.state in {"succeeded", "failed", "cancelled"}:
            return await self.get_import_run(run_id)
        await self.execute(
            update(IMPORT_ITEMS)
            .where(
                IMPORT_ITEMS.c.run_id == run_id,
                IMPORT_ITEMS.c.state == "running",
                IMPORT_ITEMS.c.claim_expires_at <= func.now(),
            )
            .values(state="pending", claimed_by=None, claim_expires_at=None)
        )
        running = (
            await self.execute(
                select(func.count())
                .select_from(IMPORT_ITEMS)
                .where(IMPORT_ITEMS.c.run_id == run_id, IMPORT_ITEMS.c.state == "running")
            )
        ).scalar_one()
        state = "cancelling" if running else "cancelled"
        await self.execute(
            update(IMPORT_RUNS)
            .where(IMPORT_RUNS.c.id == run_id)
            .values(
                state=state,
                cancel_requested_at=func.now(),
                finished_at=func.now() if state == "cancelled" else None,
                updated_at=func.now(),
            )
        )
        if state == "cancelled":
            await self.execute(delete(IMPORT_ITEMS).where(IMPORT_ITEMS.c.run_id == run_id))
        return await self.get_import_run(run_id)

    async def enqueue_acceptance(self, identity_ids: Sequence[UUID], policy: dict[str, Any]) -> int:
        if not identity_ids:
            return 0
        result = await self.execute(
            insert(ACCEPTANCE)
            .values(
                [
                    {"identity_id": identity_id, "space_id": self.space.id, "policy": policy}
                    for identity_id in identity_ids
                ]
            )
            .on_conflict_do_nothing(index_elements=[ACCEPTANCE.c.identity_id])
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def list_acceptance(self, *, limit: int = 100) -> list[AcceptanceRow]:
        rows = (
            await self.execute(
                select(ACCEPTANCE)
                .where(ACCEPTANCE.c.space_id == self.space.id)
                .order_by(ACCEPTANCE.c.created_at, ACCEPTANCE.c.identity_id)
                .limit(limit)
            )
        ).mappings()
        return [
            AcceptanceRow(
                identity_id=row["identity_id"],
                space_id=row["space_id"],
                policy=dict(row["policy"]),
                attempts=row["attempts"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    async def update_acceptance(
        self, identity_id: UUID, *, attempts: int | None = None, done: bool = False
    ) -> bool:
        condition = and_(
            ACCEPTANCE.c.identity_id == identity_id,
            ACCEPTANCE.c.space_id == self.space.id,
        )
        if done:
            result = await self.execute(delete(ACCEPTANCE).where(condition))
        else:
            values: dict[str, Any] = {"updated_at": func.now()}
            if attempts is not None:
                values["attempts"] = attempts
            result = await self.execute(update(ACCEPTANCE).where(condition).values(**values))
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def enqueue_provider_operation(
        self,
        identity_id: UUID,
        kind: str,
        *,
        available_at: datetime | None = None,
        deadline_at: datetime | None = None,
        request_key: str | None = None,
    ) -> ProviderOperationRow:
        values: dict[str, Any] = {
            "id": new_id(),
            "space_id": self.space.id,
            "identity_id": identity_id,
            "kind": kind,
            "deadline_at": deadline_at,
            "request_key": request_key,
        }
        if available_at is not None:
            values["available_at"] = available_at
        p = PROVIDER_OPERATIONS.c
        insertion = insert(PROVIDER_OPERATIONS).values(**values)
        if request_key is None:
            insertion = insertion.on_conflict_do_nothing(
                index_elements=[p.identity_id, p.kind],
                index_where=text("state IN ('pending', 'running')"),
            )
        else:  # конфликт и по живой операции вида, и по ключу запроса (0040)
            insertion = insertion.on_conflict_do_nothing()
        operation_id = (await self.execute(insertion.returning(p.id))).scalar_one_or_none()
        if operation_id is None:
            raise AlreadyExists("provider_operation", f"{identity_id}/{kind}")
        (row,) = [
            r for r in await self.list_provider_operations(identity_id=identity_id) if r.id == operation_id
        ]
        return row

    async def get_request_operation(
        self, identity_id: UUID, kind: str, request_key: str
    ) -> ProviderOperationRow | None:
        p = PROVIDER_OPERATIONS.c
        found = (
            await self.execute(
                select(p.id).where(
                    p.space_id == self.space.id,
                    p.identity_id == identity_id,
                    p.kind == kind,
                    p.request_key == request_key,
                    p.state.in_(["pending", "running", "succeeded"]),
                )
            )
        ).scalar_one_or_none()
        if found is None:
            return None
        (row,) = [r for r in await self.list_provider_operations(identity_id=identity_id) if r.id == found]
        return row

    async def claim_provider_operations(
        self,
        worker: str,
        *,
        limit: int,
        claim_for: timedelta,
        kinds: frozenset[str] | None = None,
        operation_ids: Sequence[UUID] | None = None,
    ) -> list[ProviderClaim]:
        p = PROVIDER_OPERATIONS.c
        due = (
            select(p.id)
            .where(
                p.space_id == self.space.id,
                p.state.in_(sorted(CLAIMABLE_OPERATIONS)),
                p.available_at <= func.now(),
            )
            .order_by(p.available_at, p.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if kinds is not None:
            due = due.where(p.kind.in_(sorted(kinds)))
        if operation_ids is not None:
            due = due.where(_any_of(p.id, list(operation_ids)))
        ids = list((await self.execute(due)).scalars())
        if not ids:
            return []
        rows = await self.execute(
            update(PROVIDER_OPERATIONS)
            .where(_any_of(p.id, ids))
            .values(
                state="running",
                attempt=p.attempt + 1,
                claim_id=func.gen_random_uuid(),
                claim_token=p.claim_token + 1,
                claimed_by=worker,
                claim_expires_at=func.now() + claim_for,
                updated_at=func.now(),
                revision=p.revision + 1,
            )
            .returning(
                p.id,
                p.identity_id,
                p.kind,
                p.attempt,
                p.claim_id,
                p.claim_token,
                p.claim_expires_at,
                p.deadline_at,
            )
        )
        claims = [
            ProviderClaim(
                row.id,
                row.identity_id,
                row.kind,
                row.attempt,
                row.claim_id,
                row.claim_token,
                row.claim_expires_at,
                row.deadline_at,
            )
            for row in rows
        ]
        return sorted(claims, key=lambda claim: ids.index(claim.operation_id))

    async def apply_provider_operation(
        self,
        claim: ProviderClaim,
        outcome: str,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        policy: Any = None,
        fence: LeaseFence | None = None,
    ) -> bool:
        p = PROVIDER_OPERATIONS.c
        state, available_at = resolve_outcome(
            outcome, attempt=claim.attempt, deadline_at=claim.deadline_at, now=await self.now(), policy=policy
        )
        if fence is not None:
            await self.check_fence(fence)
        values: dict[str, Any] = {
            "state": state,
            "error_code": error_code,
            "claim_expires_at": None,
            "updated_at": func.now(),
            "revision": p.revision + 1,
        }
        if result is not None:
            values["result"] = result
        if available_at is not None:
            values["available_at"] = available_at
        if state in TERMINAL_OPERATIONS:
            values["finished_at"] = func.now()
        applied = await self.execute(
            update(PROVIDER_OPERATIONS)
            .where(
                p.id == claim.operation_id,
                p.space_id == self.space.id,
                p.claim_id == claim.claim_id,
                p.claim_token == claim.claim_token,
                p.state == "running",
                p.claim_expires_at > func.now(),
            )
            .values(**values)
        )
        return bool(applied.rowcount)  # type: ignore[attr-defined]

    async def recover_provider_operations(self, *, limit: int, policy: Any = None) -> int:
        p = PROVIDER_OPERATIONS.c
        rows = list(
            await self.execute(
                select(p.id, p.attempt, p.deadline_at, p.result)
                .where(p.space_id == self.space.id, p.state == "running", p.claim_expires_at <= func.now())
                .order_by(p.claim_expires_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        now = await self.now()
        for row in rows:
            state, available_at = resolve_recovery(
                attempt=row.attempt, deadline_at=row.deadline_at, now=now, policy=policy
            )
            values: dict[str, Any] = {
                "state": state,
                "error_code": "claim_expired",
                "result": {**row.result, "outcome": "unknown"},  # ответ провайдера потерян (AR1.2)
                "claim_expires_at": None,
                "updated_at": func.now(),
                "revision": p.revision + 1,
            }
            if available_at is not None:
                values["available_at"] = available_at
            if state in TERMINAL_OPERATIONS:
                values["finished_at"] = func.now()
            await self.execute(update(PROVIDER_OPERATIONS).where(p.id == row.id).values(**values))
        return len(rows)

    async def cancel_provider_operation(self, operation_id: UUID) -> bool:
        p = PROVIDER_OPERATIONS.c
        cancelled = await self.execute(
            update(PROVIDER_OPERATIONS)
            .where(
                p.id == operation_id,
                p.space_id == self.space.id,
                p.state.in_(sorted(CLAIMABLE_OPERATIONS)),
            )
            .values(state="cancelled", finished_at=func.now(), updated_at=func.now(), revision=p.revision + 1)
        )
        return bool(cancelled.rowcount)  # type: ignore[attr-defined]

    async def list_provider_operations(
        self,
        *,
        identity_id: UUID | None = None,
        states: frozenset[str] | None = None,
        limit: int = 100,
    ) -> list[ProviderOperationRow]:
        stmt = select(*(PROVIDER_OPERATIONS.c[name] for name in PROVIDER_OPERATION_FIELDS)).where(
            PROVIDER_OPERATIONS.c.space_id == self.space.id
        )
        if identity_id is not None:
            stmt = stmt.where(PROVIDER_OPERATIONS.c.identity_id == identity_id)
        if states is not None:
            if not states:
                return []
            stmt = stmt.where(PROVIDER_OPERATIONS.c.state.in_(sorted(states)))
        rows = (
            await self.execute(
                stmt.order_by(
                    PROVIDER_OPERATIONS.c.created_at.desc(),
                    PROVIDER_OPERATIONS.c.id.desc(),
                ).limit(limit)
            )
        ).all()
        return [
            ProviderOperationRow(
                id=row.id,
                space_id=row.space_id,
                identity_id=row.identity_id,
                kind=row.kind,
                state=row.state,
                attempt=row.attempt,
                claim_id=row.claim_id,
                claim_token=row.claim_token,
                claimed_by=row.claimed_by,
                claim_expires_at=row.claim_expires_at,
                available_at=row.available_at,
                deadline_at=row.deadline_at,
                result=dict(row.result),
                error_code=row.error_code,
                created_at=row.created_at,
                updated_at=row.updated_at,
                finished_at=row.finished_at,
                revision=row.revision,
                request_key=row.request_key,
            )
            for row in rows
        ]

    async def due_identity_timers(self, limit: int) -> list[tuple[UUID, str]]:
        i = IDENTITIES.c
        # Только состояния с переходом по таймеру: строка `frozen` с истёкшим `until` иначе вечно
        # стояла бы первой в выборке и заслоняла остальные (R2-F06).
        availability_due = and_(
            i.availability.in_(sorted(AVAILABILITY.on_expire)), i.availability_until <= func.now()
        )
        pinned = (
            select(REGION_STATES.c.identity_id)
            .where(
                REGION_STATES.c.identity_id == i.id,
                REGION_STATES.c.region == "standing",
                REGION_STATES.c.key == "",
                REGION_STATES.c.pinned_until > func.now(),
            )
            .exists()
        )
        # закреплённый standing таймер не трогает: строка не должна занимать очередь (R2-F14)
        standing_due = and_(
            i.standing.in_(sorted(STANDING.on_expire)), i.standing_until <= func.now(), ~pinned
        )
        first_due = func.least(
            case((availability_due, i.availability_until)), case((standing_due, i.standing_until))
        )
        rows = (
            await self.execute(
                select(
                    i.id,
                    availability_due.label("availability_due"),
                    standing_due.label("standing_due"),
                )
                .where(i.space_id == self.space.id, or_(availability_due, standing_due))
                .order_by(first_due.asc().nulls_last(), i.id)
                .limit(limit)
            )
        ).mappings()
        result: list[tuple[UUID, str]] = []
        for row in rows:
            if row["availability_due"]:
                result.append((row["id"], "availability"))
            if row["standing_due"]:
                result.append((row["id"], "standing"))
        return result

    async def stuck_logins(self, limit: int) -> list[tuple[UUID, datetime]]:
        i, r = IDENTITIES.c, REGION_STATES.c
        since = func.coalesce(r.changed_at, i.updated_at).label("since")
        live = (
            select(LEASES.c.identity_id)
            .where(LEASES.c.identity_id == i.id, LEASES.c.expires_at > func.now())
            .exists()
        )
        rows = await self.execute(
            select(i.id, since)
            .select_from(
                IDENTITIES.outerjoin(
                    REGION_STATES,
                    and_(r.identity_id == i.id, r.region == "auth", r.key == "default"),
                )
            )
            .where(i.space_id == self.space.id, i.auth_state == AuthState.LOGGING_IN, ~live)
            .order_by(since, i.id)
            .limit(limit)
        )
        return [(row.id, row.since) for row in rows]

    async def expire_leases(self, limit: int) -> int:
        # Отбор идёт от открытой истории пространства (частичный индекс
        # ix_ih_lease_history_open_space): у ih_leases нет индекса по сроку, heartbeat остаётся HOT.
        # Строка есть у любой аренды, поэтому уборка закрывает и неэксклюзивные (D-354).
        rows = list(
            (
                await self.execute(
                    select(LEASES, IDENTITIES.c.service)
                    .join(HISTORY, HISTORY.c.lease_id == LEASES.c.lease_id)
                    .join(IDENTITIES, IDENTITIES.c.id == LEASES.c.identity_id)
                    .where(
                        HISTORY.c.space_id == self.space.id,
                        HISTORY.c.released_at.is_(None),
                        LEASES.c.space_id == self.space.id,
                        LEASES.c.expires_at <= func.now(),
                    )
                    .order_by(LEASES.c.expires_at)
                    .limit(limit)
                    .with_for_update(of=IDENTITIES, skip_locked=True)
                )
            ).mappings()
        )
        drafts: list[EventDraft] = []
        # Весь набор proxy блокируется до первого изменения lease/history пачки.
        # Иначе две разные identity с общими proxy допускают обратный захват.
        await lock_identity_proxy_rows(self, [row["identity_id"] for row in rows])
        for candidate in rows:
            # Identity захвачена при отборе; heartbeat не оживляет истёкшую аренду.
            await close_lease_use(self, _lease_row(candidate))
            row = (
                (
                    await self.execute(
                        delete(LEASES)
                        .where(
                            LEASES.c.lease_id == candidate["lease_id"],
                            LEASES.c.expires_at <= func.now(),
                        )
                        .returning(*LEASES.c)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                continue
            closed = await self.execute(
                update(HISTORY)
                .where(HISTORY.c.lease_id == row["lease_id"], HISTORY.c.released_at.is_(None))
                .values(released_at=row["expires_at"], end_reason=_expiry_reason(row["expires_at"]))
            )
            if not closed.rowcount:  # type: ignore[attr-defined]
                continue
            if row["exclusive"]:
                await self._record_throttle_recovery_end(row["identity_id"], row["expires_at"])
            drafts.append(
                EventDraft(
                    "lease.expired",
                    actor="maintenance",
                    service=candidate["service"],
                    identity_id=row["identity_id"],
                    lease_id=row["lease_id"],
                    data={
                        "pool": row["pool"],
                        "holder": row["holder"],
                        "fencing": row["fencing"],
                        "reason": str(expiry_reason(row["hold_deadline"], row["expires_at"])),
                        "expired_at": row["expires_at"].isoformat(),
                    },
                )
            )
        await self.emit(drafts)
        return len(drafts)


_CREDENTIAL_FIELDS = tuple(f.name for f in fields(CredentialRow))
_CREDENTIAL_COLUMNS = tuple(CREDENTIALS.c[name] for name in _CREDENTIAL_FIELDS)


def _credential_row(row: Any) -> CredentialRow:
    return CredentialRow(**{name: row[name] for name in _CREDENTIAL_FIELDS})


def _event(row: Any) -> Event:
    return Event(
        id=row["id"],
        event_id=row["event_id"],
        type=row["type"],
        severity=Severity(row["severity"]),
        occurred_at=row["occurred_at"],
        space=row["slug"],
        service=row["service"],
        identity_id=row["identity_id"],
        proxy_id=row["proxy_id"],
        lease_id=row["lease_id"],
        sequence=row["sequence"],
        actor=row["actor"],
        data=row["data"],
        revision=row["revision"],
    )


def _blocked_by_earlier_delivery(d: Any, ep: Any) -> Any:
    """Условие head-of-line для `ordered`-получателя (`IMP-21`, `D-328`).

    Доставка ждёт, если у того же endpoint для того же потока (`resource_key`) есть доставка с
    меньшей парой `(resource_revision, id)` и статусом, отличным от `succeeded`. Блокируют и
    `dead`, и `paused`: пропуск нарушил бы порядок молча. Неупорядоченные получатели и события
    без потока (`resource_key IS NULL`) условие не затрагивает.
    """
    earlier = WEBHOOK_DELIVERIES.alias("earlier")
    p = earlier.c
    return and_(
        ep.ordered.is_(True),
        d.resource_key.is_not(None),
        select(literal(1))
        .where(
            p.endpoint_id == d.endpoint_id,
            p.resource_key == d.resource_key,
            p.status != DeliveryStatus.SUCCEEDED,
            p.id != d.id,
            tuple_(p.resource_revision, p.id) < tuple_(d.resource_revision, d.id),
        )
        .exists(),
    )


def _service_view_row(row: Any) -> ServiceViewRow:
    return ServiceViewRow(
        row["service"], row["owner"], row["config"], row["revision"], row["updated_by"], row["updated_at"]
    )


def _webhook_endpoint_row(row: Any, space_slug: str) -> WebhookEndpointRow:
    return WebhookEndpointRow(
        id=row["id"],
        space_id=row["space_id"],
        space_slug=space_slug,
        url=row["url"],
        description=row["description"],
        event_types=list(row["event_types"]),
        filter=dict(row["filter"]),
        min_severity=row["min_severity"],
        enabled=row["enabled"],
        disabled_reason=row["disabled_reason"],
        failure_streak=row["failure_streak"],
        created_at=row["created_at"],
        secret=row["payload"],
        ordered=bool(row["ordered"]),
    )


def _webhook_delivery_row(row: Any) -> WebhookDeliveryRow:
    return WebhookDeliveryRow(
        id=row["id"],
        endpoint_id=row["endpoint_id"],
        event_id=row["event_id"],
        status=row["status"],
        attempt=row["attempt"],
        next_attempt_at=row["next_attempt_at"],
        response_code=row["response_code"],
        response_ms=row["response_ms"],
        error=row["error"],
        created_at=row["created_at"],
        delivered_at=row["delivered_at"],
        resource_key=row["resource_key"],
        resource_revision=row["resource_revision"],
    )


def _notification_channel_row(row: Any) -> NotificationChannelRow:
    return NotificationChannelRow(
        id=row["id"],
        title=row["title"],
        config=dict(row["config"]),
        enabled=row["enabled"],
        created_at=row["created_at"],
    )


def _notification_rule_row(row: Any) -> NotificationRuleRow:
    return NotificationRuleRow(
        id=row["id"],
        channel_id=row["channel_id"],
        name=row["name"],
        enabled=row["enabled"],
        event_types=list(row["event_types"]),
        min_severity=row["min_severity"],
        filter=dict(row["filter"]),
        digest_seconds=row["digest_seconds"],
        template=row["template"],
        created_by=row["created_by"],
        updated_at=row["updated_at"],
    )


def _challenge_row(row: Any) -> ChallengeRow:
    return ChallengeRow(
        id=row["id"],
        identity_id=row["identity_id"],
        kind=row["kind"],
        hint=row["hint"],
        context=row["context_payload"],
        answer_payload=row["answer_payload"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        answered_at=row["answered_at"],
        resolved_at=row["resolved_at"],
    )


def _new_cursor(consumer: str, start_now: bool) -> dict[str, Any]:
    """Начальная позиция потребителя: начало журнала или текущий горизонт видимости.

    Горизонт — `pg_snapshot_xmin`: всё с меньшим `tx_id` уже зафиксировано и считается историей,
    транзакции с `tx_id` не меньше горизонта (в том числе ещё открытые) потребитель получит.
    """
    if not start_now:
        return {"consumer": consumer, "last_id": 0}
    horizon = text("((pg_snapshot_xmin(pg_current_snapshot())::text::bigint - 1)::text)::xid8")
    return {"consumer": consumer, "last_tx_id": horizon, "last_id": _CURSOR_TX_END}


def _proxy_allocation_row(row: Any) -> ProxyAllocationRow:
    return ProxyAllocationRow(**{field.name: row[field.name] for field in fields(ProxyAllocationRow)})


def _proxy_group_row(row: Any) -> ProxyGroupRow:
    return ProxyGroupRow(
        **(dict(row) | {"access": tuple(row["access"]) if row["access"] is not None else None})
    )


def _proxy_row(row: Any) -> ProxyRow:
    values = {f: row[f] for f in PROXY_FIELDS if f != "secret"}
    return ProxyRow(**values, secret=row["payload"])


def _counter_values(counters: LeaseCounters) -> dict[str, Any]:
    if counters.is_empty:
        return {}
    values: dict[str, Any] = {
        "succeeded": HISTORY.c.succeeded + counters.succeeded,
        "failed": HISTORY.c.failed + counters.failed,
    }
    if counters.operations:
        values["operations"] = _merge_operations(counters.operations)
    if counters.last_error is not None:
        values["last_error"] = counters.last_error
    return values


def _merge_operations(delta: dict[str, int]) -> Any:
    """operations = operations || {k: operations[k] + delta[k]} для каждого вида операции."""
    expr: Any = HISTORY.c.operations
    for kind, n in sorted(delta.items()):
        current = func.coalesce(HISTORY.c.operations[kind].astext.cast(BigInteger), 0)
        expr = expr.op("||")(func.jsonb_build_object(kind, current + n))
    return expr


def _end_reasons(tokens: Sequence[UUID]) -> Any:
    """Чем кончились аренды с этими token: причина из истории и жива ли ещё строка с тем же token."""
    return (
        select(
            HISTORY.c.token,
            HISTORY.c.released_at,
            HISTORY.c.end_reason,
            HISTORY.c.hold_deadline,
            LEASES.c.token.label("held"),
            LEASES.c.expires_at,
        )
        .select_from(
            HISTORY.outerjoin(
                LEASES,
                and_(LEASES.c.lease_id == HISTORY.c.lease_id, LEASES.c.token == HISTORY.c.token),
            )
        )
        .where(_any_of(HISTORY.c.token, list(tokens)))
    )


def _renewals_of_gone(tokens: Sequence[UUID], rows: Any) -> dict[UUID, LeaseRenewal]:
    gone = dict.fromkeys(tokens, LeaseRenewal(None))
    for row in rows:
        if row.released_at is not None:
            gone[row.token] = LeaseRenewal(None, LeaseEndReason(row.end_reason))
        elif row.held is not None:  # строка наша, но срок вышел: её ещё никто не забрал
            gone[row.token] = LeaseRenewal(None, expiry_reason(row.hold_deadline, row.expires_at))
    return gone


def _window_start_sql(charge: QuotaCharge) -> Any:
    """Начало текущего окна квоты — то же выражение, что при списании."""
    return func.date_bin(
        timedelta(seconds=charge.window_seconds),
        func.now(),
        sa_cast(charge.origin, DateTime(timezone=True)),
        type_=DateTime(timezone=True),
    )


def _exhausted_window(charge: QuotaCharge, identity_id: Any = IDENTITIES.c.id) -> Any:
    """Строка счётчика аккаунта из внешнего запроса, если текущее окно квоты исчерпано."""
    return select(QUOTAS.c.identity_id).where(
        QUOTAS.c.identity_id == identity_id,
        QUOTAS.c.kind == charge.kind,
        QUOTAS.c.window_seconds == charge.window_seconds,
        QUOTAS.c.window_start == _window_start_sql(charge),
        QUOTAS.c.used >= charge.limit,
    )


def _renewed_until(ttl_seconds: float) -> Any:
    """Новый `expires_at` при продлении: не короче прежнего (D-213) и не позже потолка удержания.

    `least` в PostgreSQL пропускает NULL: аренда без `hold_deadline` продлевается как раньше.
    """
    return func.least(
        func.greatest(LEASES.c.expires_at, func.now() + timedelta(seconds=ttl_seconds)),
        LEASES.c.hold_deadline,
    )


def _expiry_reason(expired_at: Any) -> Any:
    """SQL-причина закрытия истёкшей аренды: `max_hold`, если срок вышел на её потолке удержания."""
    return case(
        (HISTORY.c.hold_deadline <= expired_at, LeaseEndReason.MAX_HOLD.value),
        else_=LeaseEndReason.EXPIRED.value,
    )


def _lease_row(row: Any) -> LeaseRow:
    return LeaseRow(
        lease_id=row["lease_id"],
        token=row["token"],
        identity_id=row["identity_id"],
        fencing=row["fencing"],
        pool=row["pool"],
        holder=row["holder"],
        acquired_at=row["acquired_at"],
        expires_at=row["expires_at"],
        idempotency_key=row["idempotency_key"],
        proxy_id=row.get("proxy_id"),
        heartbeat_at=row.get("heartbeat_at", row["acquired_at"]),
        purpose=row.get("purpose"),
        ref=row.get("ref"),
        hold_deadline=row.get("hold_deadline"),
        priority=row.get("priority", 0),
        yield_requested_at=row.get("yield_requested_at"),
        yield_requested_priority=row.get("yield_requested_priority"),
        proxy_allocation_id=row.get("proxy_allocation_id"),
        proxy_request=row.get("proxy_request"),
        exclusive=row.get("exclusive", True),
    )


def cast_uuid_array(ids: list[UUID]) -> Any:
    return sa_cast(ids, ARRAY(PGUUID(as_uuid=True)))


# Сколько захват ждёт строку аккаунта, занятую соседним захватом (D-360).
PICK_LOCK_WAIT_MS = 1000

_BUSY_SQLSTATES = frozenset(
    {
        "55P03",  # lock_not_available (lock_timeout)
        "57014",  # query_canceled (statement_timeout)
        "40P01",  # deadlock_detected
        "40001",  # serialization_failure
    }
)


def _translate(exc: DBAPIError) -> IdentityHubError:
    """Ошибка драйвера → ошибка библиотеки без SQL и параметров (S-8, R2-S03).

    Текст `DBAPIError` содержит `[parameters: ...]`: среди них `token` аренды и значения доступов.
    """
    sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    sqlstate = str(sqlstate) if sqlstate else None
    if sqlstate in _BUSY_SQLSTATES:
        return DatabaseBusy(sqlstate=sqlstate)
    return StorageError(sqlstate)


async def _execute(session: AsyncSession, stmt: Any, *args: Any, **kwargs: Any) -> Result[Any]:
    """`session.execute` с переводом ошибки драйвера; исходное исключение не остаётся в цепочке."""
    try:
        result: Result[Any] = await session.execute(stmt, *args, **kwargs)
        return result
    except DBAPIError as exc:
        failure = _translate(exc)
    raise failure  # вне except: у ошибки нет ни __cause__, ни __context__ с параметрами запроса


class PgStore(Store):
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], db_schema: str | None = None) -> None:
        self.sessionmaker = sessionmaker
        self.db_schema = db_schema
        self.options: dict[str, Any] = schema_options(db_schema)

    @asynccontextmanager
    async def _own(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self.sessionmaker() as session, session.begin():
                yield session
        except DBAPIError as exc:  # ошибка вне отдельного запроса: connect, commit, savepoint
            raise _translate(exc) from None

    async def account_facet_counts(
        self,
        space: SpaceRef,
        facets: FacetFilters,
        *,
        timeout_ms: int,
    ) -> tuple[int, dict[str, dict[str, int]] | None]:
        row = await self._read_account_facet_counts(space, facets, timeout_ms)
        if row is not None:
            counts = {
                name: {value: int(row[f"{name}_{value}"]) for value in choices}
                for name, choices in facets.choices.items()
            }
            if "proxy_country" in counts:
                countries = facets.proxy_country_keys.union(row["space_proxy_countries"] or ())
                counts["proxy_country"] = dict.fromkeys(countries, 0) | (row["proxy_country_counts"] or {})
            return int(row["account_total"]), counts
        if facets.choices:
            # После отмены запроса транзакция прервана. Повторяем только total в новой транзакции.
            row = await self._read_account_facet_counts(
                space, FacetFilters.split(facets.full, ()), timeout_ms
            )
        return (int(row["account_total"]) if row is not None else 0), None

    async def _read_account_facet_counts(
        self, space: SpaceRef, facets: FacetFilters, timeout_ms: int
    ) -> RowMapping | None:
        try:
            async with self._own() as session:
                await _execute(session, text("SET TRANSACTION READ ONLY"))
                await _execute(session, text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))
                await _execute(session, text("SET LOCAL jit = off"))
                await self._bind(session, space)
                tx = PgTx(self, session, space)
                return (await tx.execute(tx._account_facets_statement(facets))).mappings().one()
        except DatabaseBusy as exc:
            if exc.sqlstate != "57014":
                raise
            return None

    @asynccontextmanager
    async def transaction(
        self, space: SpaceRef, *, session: Any | None = None, proxy_configuration: bool = False
    ) -> AsyncIterator[PgTx]:
        if proxy_configuration and session is not None:
            raise ValidationFailed("proxy group configuration requires its own transaction")
        if session is None:
            async with self._own() as own:
                await self._bind(own, space, proxy_configuration=proxy_configuration)
                tx = PgTx(self, own, space)
                yield tx
                await tx.flush_deferred_events()
            return
        if not isinstance(session, AsyncSession):
            raise TypeError("using() принимает sqlalchemy.ext.asyncio.AsyncSession")
        bound = session.info.get(SESSION_SPACE_KEY)
        if bound is not None and bound != space.id:
            raise SpaceMismatch(f"сессия уже связана с другим пространством, а не {space.slug!r}")
        session.info[SESSION_SPACE_KEY] = space.id
        try:
            async with session.begin_nested():
                await self._bind(session, space, proxy_configuration=False)
                tx = PgTx(self, session, space)
                yield tx
                await tx.flush_deferred_events()
        except DBAPIError as exc:
            raise _translate(exc) from None

    @staticmethod
    async def _bind(
        session: AsyncSession, space: SpaceRef, *, proxy_configuration: bool | None = None
    ) -> None:
        query = "SELECT set_config('ih.space', :slug, true)"
        params: dict[str, Any] = {"slug": space.slug}
        if proxy_configuration is not None:
            gate = "pg_advisory_xact_lock" if proxy_configuration else "pg_advisory_xact_lock_shared"
            query += f", {gate}(hashtextextended(:proxy_gate, 0))"
            params["proxy_gate"] = f"identity_hub:proxy_configuration:{space.id}"
        await _execute(session, text(query), params)

    # --------------------------------------------------------- реестр и пространства

    async def current_time(self) -> datetime:
        async with self.sessionmaker() as session:
            value: datetime = (await _execute(session, select(func.now()))).scalar_one()
        return value

    async def schema_revisions(self) -> tuple[str, list[str]]:
        version = Table(VERSION_TABLE, MetaData(), Column("version_num", String(32)))
        async with self.sessionmaker() as session:
            try:
                rows = await session.execute(
                    select(version.c.version_num).order_by(version.c.version_num),
                    execution_options=self.options,
                )
            except ProgrammingError:  # таблицы версий нет — схема не создана
                return SCHEMA_HEAD, []
            revisions = [str(row[0]) for row in rows]
            return SCHEMA_HEAD, revisions

    def compatible_revisions(self, expected: str) -> frozenset[str]:
        return SCHEMA_COMPATIBLE

    async def sync_services(self, services: Sequence[ServiceRow]) -> None:
        if not services:
            return
        names = [service.name for service in services]
        async with self.sessionmaker() as session:
            conflict = (
                await _execute(
                    session,
                    select(ServiceRecord.name)
                    .where(ServiceRecord.name.in_(names), ServiceRecord.origin == "runtime")
                    .limit(1),
                    execution_options=self.options,
                )
            ).scalar_one_or_none()
        if conflict is not None:
            raise AlreadyExists("service", conflict)
        stmt = insert(ServiceRecord).values(
            [{"name": s.name, "title": s.title, "url": s.url, "origin": "static"} for s in services]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ServiceRecord.name],
            set_={"title": stmt.excluded.title, "url": stmt.excluded.url, "synced_at": func.now()},
            where=ServiceRecord.origin == "static",
        )
        async with self._own() as session:
            await _execute(session, stmt, execution_options=self.options)
            for service in services:
                factors = IdentityRecord.verified_factors
                ranked = [
                    (factors.contains(list(required)), index)
                    for index, required in reversed(tuple(enumerate(service.verification_tiers)))
                ]
                expression = case(*ranked, else_=None) if ranked else None
                await _execute(
                    session,
                    update(IdentityRecord)
                    .where(IdentityRecord.service == service.name)
                    .values(verification_tier_rank=expression),
                    execution_options=self.options,
                )

    @staticmethod
    def _runtime_service_row(record: ServiceRecord) -> RuntimeServiceRow:
        assert record.template is not None and record.config is not None
        return RuntimeServiceRow(
            record.name,
            record.title,
            record.url,
            record.template,
            dict(record.config),
            record.enabled,
            record.revision,
            record.created_at,
            record.updated_at,
            record.idempotency_key,
            record.idempotency_fingerprint,
        )

    async def _emit_service_definition_event(
        self,
        session: AsyncSession,
        event_type: str,
        row: RuntimeServiceRow,
        *,
        actor: str,
        changed_fields: Sequence[str],
        reason: str | None = None,
    ) -> None:
        data: dict[str, Any] = {
            "name": row.name,
            "template": row.template,
            "revision": row.revision,
            "changed_fields": list(changed_fields),
        }
        if reason is not None:
            data["reason"] = reason
        await _execute(
            session,
            insert(EventRecord).values(
                event_id=new_id(),
                type=event_type,
                severity=str(Severity.WARNING if event_type.endswith("disabled") else Severity.INFO),
                space_id=None,
                service=row.name,
                identity_id=None,
                proxy_id=None,
                lease_id=None,
                sequence=None,
                revision=row.revision,
                actor=actor,
                data=data,
                external=True,
            ),
            execution_options=self.options,
        )
        await _execute(
            session,
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": NOTIFY_CHANNEL, "payload": "__global__"},
        )

    async def create_service_definition(
        self,
        definition: RuntimeServiceRow,
        *,
        idempotency_key: str | None,
        fingerprint: str | None,
        actor: str,
    ) -> tuple[RuntimeServiceRow, bool]:
        values = {
            "name": definition.name,
            "title": definition.title,
            "url": definition.url,
            "origin": "runtime",
            "template": definition.template,
            "config": definition.config,
            "enabled": definition.enabled,
            "revision": 1,
            "created_at": definition.created_at,
            "updated_at": definition.updated_at,
            "idempotency_key": idempotency_key,
            "idempotency_fingerprint": fingerprint,
        }
        stmt = insert(ServiceRecord).values(**values).on_conflict_do_nothing().returning(ServiceRecord.name)
        async with self._own() as session:
            inserted = (await _execute(session, stmt, execution_options=self.options)).scalar_one_or_none()
            if inserted is not None:
                record = (
                    await _execute(
                        session,
                        select(ServiceRecord).where(ServiceRecord.name == definition.name),
                        execution_options=self.options,
                    )
                ).scalar_one()
                row = self._runtime_service_row(record)
                await self._emit_service_definition_event(
                    session,
                    "service.definition.created",
                    row,
                    actor=actor,
                    changed_fields=("title", "url", "template", "config", "enabled"),
                )
                return row, True
            record = None
            if idempotency_key is not None:
                record = (
                    await _execute(
                        session,
                        select(ServiceRecord)
                        .where(ServiceRecord.idempotency_key == idempotency_key)
                        .with_for_update(),
                        execution_options=self.options,
                    )
                ).scalar_one_or_none()
            if record is None:
                record = (
                    await _execute(
                        session,
                        select(ServiceRecord).where(ServiceRecord.name == definition.name),
                        execution_options=self.options,
                    )
                ).scalar_one_or_none()
            if record is None or record.origin != "runtime":
                raise AlreadyExists("service", definition.name)
            if (
                idempotency_key is not None
                and record.idempotency_key == idempotency_key
                and record.idempotency_fingerprint is None
            ):
                await _execute(
                    session,
                    update(ServiceRecord)
                    .where(ServiceRecord.name == record.name)
                    .values(idempotency_fingerprint=fingerprint),
                    execution_options=self.options,
                )
            return self._runtime_service_row(record), False

    async def get_service_definition(self, name: str) -> RuntimeServiceRow | None:
        async with self.sessionmaker() as session:
            record = (
                await _execute(
                    session,
                    select(ServiceRecord).where(
                        ServiceRecord.name == name, ServiceRecord.origin == "runtime"
                    ),
                    execution_options=self.options,
                )
            ).scalar_one_or_none()
        return self._runtime_service_row(record) if record is not None else None

    async def get_service_view(self, service: str, owner: str | None) -> ServiceViewRow | None:
        table = SERVICE_VIEWS
        stmt = select(table).where(table.c.service == service, table.c.owner.is_not_distinct_from(owner))
        async with self.sessionmaker() as session:
            row = (await _execute(session, stmt, execution_options=self.options)).mappings().one_or_none()
        return _service_view_row(row) if row is not None else None

    async def put_service_view(
        self, service: str, owner: str | None, config: dict[str, Any], *, expected_revision: int, actor: str
    ) -> ServiceViewRow:
        table = SERVICE_VIEWS
        values = dict(config=config, revision=expected_revision + 1, updated_by=actor, updated_at=func.now())
        async with self._own() as session:
            exists = select(ServiceRecord.name).where(ServiceRecord.name == service)
            if (await _execute(session, exists, execution_options=self.options)).scalar_one_or_none() is None:
                raise NotFound("service", service)
            if expected_revision == 0:
                stmt: Any = (
                    insert(table)
                    .values(id=new_id(), service=service, owner=owner, **values)
                    .on_conflict_do_nothing()
                )
            else:
                stmt = (
                    update(table)
                    .where(
                        table.c.service == service,
                        table.c.owner.is_not_distinct_from(owner),
                        table.c.revision == expected_revision,
                    )
                    .values(**values)
                )
            result = await _execute(session, stmt.returning(table), execution_options=self.options)
            row = result.mappings().one_or_none()
        if row is None:
            raise ConcurrentModification("service_view", service if owner is None else f"{service}:{owner}")
        return _service_view_row(row)

    async def list_service_definitions(
        self, *, template: str | None = None, enabled: bool | None = None
    ) -> list[RuntimeServiceRow]:
        stmt = select(ServiceRecord).where(ServiceRecord.origin == "runtime")
        if template is not None:
            stmt = stmt.where(ServiceRecord.template == template)
        if enabled is not None:
            stmt = stmt.where(ServiceRecord.enabled == enabled)
        stmt = stmt.order_by(ServiceRecord.name)
        async with self.sessionmaker() as session:
            records = (await _execute(session, stmt, execution_options=self.options)).scalars().all()
        return [self._runtime_service_row(record) for record in records]

    async def update_service_definition(
        self,
        definition: RuntimeServiceRow,
        *,
        expected_revision: int,
        actor: str,
        changed_fields: Sequence[str],
    ) -> RuntimeServiceRow:
        stmt = (
            update(ServiceRecord)
            .where(
                ServiceRecord.name == definition.name,
                ServiceRecord.origin == "runtime",
                ServiceRecord.revision == expected_revision,
            )
            .values(
                title=definition.title,
                url=definition.url,
                template=definition.template,
                config=definition.config,
                revision=ServiceRecord.revision + 1,
                updated_at=func.now(),
            )
            .returning(ServiceRecord)
        )
        async with self._own() as session:
            record = (await _execute(session, stmt, execution_options=self.options)).scalar_one_or_none()
            if record is None:
                current = (
                    await _execute(
                        session,
                        select(ServiceRecord).where(
                            ServiceRecord.name == definition.name, ServiceRecord.origin == "runtime"
                        ),
                        execution_options=self.options,
                    )
                ).scalar_one_or_none()
                if current is None:
                    raise NotFound("service", definition.name)
                raise RevisionConflict("service", definition.name, expected_revision, current.revision)
            row = self._runtime_service_row(record)
            await self._emit_service_definition_event(
                session,
                "service.definition.updated",
                row,
                actor=actor,
                changed_fields=changed_fields,
            )
            return row

    async def set_service_definition_enabled(
        self,
        name: str,
        *,
        enabled: bool,
        expected_revision: int,
        actor: str,
        reason: str | None,
    ) -> RuntimeServiceRow:
        stmt = (
            update(ServiceRecord)
            .where(
                ServiceRecord.name == name,
                ServiceRecord.origin == "runtime",
                ServiceRecord.revision == expected_revision,
            )
            .values(enabled=enabled, revision=ServiceRecord.revision + 1, updated_at=func.now())
            .returning(ServiceRecord)
        )
        async with self._own() as session:
            record = (await _execute(session, stmt, execution_options=self.options)).scalar_one_or_none()
            if record is None:
                current = (
                    await _execute(
                        session,
                        select(ServiceRecord).where(
                            ServiceRecord.name == name, ServiceRecord.origin == "runtime"
                        ),
                        execution_options=self.options,
                    )
                ).scalar_one_or_none()
                if current is None:
                    raise NotFound("service", name)
                raise RevisionConflict("service", name, expected_revision, current.revision)
            row = self._runtime_service_row(record)
            await self._emit_service_definition_event(
                session,
                f"service.definition.{'enabled' if enabled else 'disabled'}",
                row,
                actor=actor,
                changed_fields=("enabled",),
                reason=reason,
            )
            return row

    async def get_space(self, slug: str) -> SpaceRef | None:
        async with self.sessionmaker() as session:
            row = (
                await _execute(
                    session,
                    select(SpaceRecord.id, SpaceRecord.slug, SpaceRecord.title, SpaceRecord.timezone).where(
                        SpaceRecord.slug == slug
                    ),
                    execution_options=self.options,
                )
            ).one_or_none()
        return SpaceRef(row.id, row.slug, row.title, row.timezone) if row else None

    async def list_spaces(self, slugs: frozenset[str] | None = None) -> list[SpaceRef]:
        stmt = select(SpaceRecord.id, SpaceRecord.slug, SpaceRecord.title, SpaceRecord.timezone).order_by(
            SpaceRecord.slug
        )
        if slugs is not None:
            if not slugs:
                return []
            stmt = stmt.where(SpaceRecord.slug.in_(sorted(slugs)))
        async with self.sessionmaker() as session:
            rows = await _execute(session, stmt, execution_options=self.options)
        return [SpaceRef(row.id, row.slug, row.title, row.timezone) for row in rows]

    # --------------------------------------------------------- журнал событий

    async def process_events(
        self,
        consumer: str,
        handler: Callable[[list[Event]], Awaitable[int | None]],
        *,
        limit: int,
        external_only: bool = True,
        start_now: bool = False,
    ) -> int | None:
        opts = self.options
        async with self._own() as session:
            created = (
                await _execute(
                    session,
                    insert(CURSORS)
                    .values(**_new_cursor(consumer, start_now))
                    .on_conflict_do_nothing()
                    .returning(CURSORS.c.consumer),
                    execution_options=opts,
                )
            ).scalar_one_or_none() is not None
        async with self._own() as session:
            locked = (
                await _execute(
                    session,
                    select(CURSORS.c.consumer, CURSORS.c.last_tx_id, CURSORS.c.last_id)
                    .where(CURSORS.c.consumer == consumer)
                    .with_for_update(skip_locked=True),
                    execution_options=opts,
                )
            ).first()
            if locked is None:
                return None  # пачку этого потребителя обрабатывает другой экземпляр (G-5.5)
            e = EVENTS.c
            # ровно предикат ix_ih_events_cursor: `external IS TRUE` индекс не использует
            oldest_conditions = [e.external] if external_only else []
            oldest = (
                await _execute(
                    session,
                    select(e.tx_id, e.id).where(*oldest_conditions).order_by(e.tx_id, e.id).limit(1),
                    execution_options=opts,
                )
            ).first()
            cursor_position = (int(str(locked.last_tx_id)), int(locked.last_id))
            if (
                not created
                and cursor_position != (0, 0)
                and cursor_position[1] != _CURSOR_TX_END
                and oldest is not None
            ):
                oldest_position = (int(str(oldest.tx_id)), int(oldest.id))
                if cursor_position < oldest_position:
                    raise ConsumerCursorExpired(
                        consumer,
                        f"{cursor_position[0]}:{cursor_position[1]}",
                        f"{oldest_position[0]}:{oldest_position[1]}",
                    )
            horizon = func.pg_snapshot_xmin(func.pg_current_snapshot())
            # позиция курсора — константами: через JOIN она не ограничивает поиск по индексу
            after = tuple_(sa_cast(literal(str(locked.last_tx_id)), XID8()), literal(locked.last_id))
            conditions = [e.tx_id < horizon, tuple_(e.tx_id, e.id) > after]
            if external_only:
                conditions.append(e.external)
            stmt = (
                select(
                    *e,
                    func.coalesce(SPACES.c.slug, literal("__global__")).label("slug"),
                )
                .outerjoin(SPACES, SPACES.c.id == e.space_id)
                .where(*conditions)
                .order_by(e.tx_id, e.id)
                .limit(limit)
            )
            rows = list((await _execute(session, stmt, execution_options=opts)).mappings())
            if not rows:
                return 0
            events = [_event(r) for r in rows]
            done = await handler(events)
            handled = len(events) if done is None else max(0, min(done, len(events)))
            if handled == 0:
                return 0
            last_id = rows[handled - 1]["id"]
            await _execute(
                session,
                update(CURSORS)
                .where(CURSORS.c.consumer == consumer)
                .values(
                    last_tx_id=select(e.tx_id).where(e.id == last_id).scalar_subquery(),
                    last_id=last_id,
                    updated_at=func.now(),
                ),
                execution_options=opts,
            )
            return handled

    async def rollup_source_events(self, space_slug: str, start: datetime, end: datetime) -> list[Event]:
        async with self.sessionmaker() as session:
            rows = (
                await _execute(
                    session,
                    select(EVENTS, SPACES.c.slug)
                    .join(SPACES, SPACES.c.id == EVENTS.c.space_id)
                    .where(
                        SPACES.c.slug == space_slug,
                        EVENTS.c.occurred_at >= start,
                        EVENTS.c.occurred_at < end,
                    )
                    .order_by(EVENTS.c.occurred_at, EVENTS.c.id),
                    execution_options=self.options,
                )
            ).mappings()
            return [_event(row) for row in rows]

    async def replace_rollups(self, rows: Sequence[RollupRow]) -> None:
        if not rows:
            return
        values = [
            {
                "space_id": row.key.space_id,
                "service": row.key.service,
                "metric": row.key.metric,
                "dims": row.key.dimensions,
                "bucket_start": row.key.bucket_start,
                "bucket_size": str(row.key.bucket_size),
                "value": row.value,
            }
            for row in rows
        ]
        stmt = insert(ROLLUPS).values(values)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_ih_stats_rollup_key",
            set_={"value": stmt.excluded.value, "updated_at": func.now()},
        )
        async with self._own() as session:
            await _execute(session, stmt, execution_options=self.options)

    async def apply_metric_rollup_batch(self, batch_id: UUID, rows: Sequence[RollupDelta]) -> bool:
        async with self._own() as session:
            inserted = (
                await _execute(
                    session,
                    insert(METRIC_BATCHES)
                    .values(id=batch_id)
                    .on_conflict_do_nothing()
                    .returning(METRIC_BATCHES.c.id),
                    execution_options=self.options,
                )
            ).scalar_one_or_none()
            if inserted is None:
                return False
            for delta in rows:
                row = delta.row
                stmt = insert(ROLLUPS).values(
                    space_id=row.key.space_id,
                    service=row.key.service,
                    metric=row.key.metric,
                    dims=row.key.dimensions,
                    bucket_start=row.key.bucket_start,
                    bucket_size=str(row.key.bucket_size),
                    value=row.value,
                )
                value = ROLLUPS.c.value + stmt.excluded.value if delta.additive else stmt.excluded.value
                await _execute(
                    session,
                    stmt.on_conflict_do_update(
                        constraint="uq_ih_stats_rollup_key",
                        set_={"value": value, "updated_at": func.now()},
                    ),
                    execution_options=self.options,
                )
            return True

    async def event_rollup_rows(
        self, space_id: UUID, bucket_size: BucketSize, start: datetime, end: datetime
    ) -> list[RollupRow]:
        async with self.sessionmaker() as session:
            rows = (
                await _execute(
                    session,
                    select(ROLLUPS).where(
                        ROLLUPS.c.space_id == space_id,
                        ROLLUPS.c.bucket_size == str(bucket_size),
                        ROLLUPS.c.bucket_start >= start,
                        ROLLUPS.c.bucket_start < end,
                        ROLLUPS.c.metric.not_like("telemetry.%"),
                    ),
                    execution_options=self.options,
                )
            ).mappings()
            return [_rollup_row(row) for row in rows]

    async def clear_rollups(self, space_id: UUID, start: datetime, end: datetime) -> int:
        async with self._own() as session:
            result: Any = await _execute(
                session,
                delete(ROLLUPS).where(
                    ROLLUPS.c.space_id == space_id,
                    ROLLUPS.c.bucket_start >= start,
                    ROLLUPS.c.bucket_start < end,
                    # телеметрия приходит из буфера метрик, по журналу событий её не восстановить
                    ROLLUPS.c.metric.not_like("telemetry.%"),
                ),
                execution_options=self.options,
            )
            return int(result.rowcount or 0)

    async def purge_minute_rollups(self, before: datetime) -> int:
        async with self._own() as session:
            result: Any = await _execute(
                session,
                delete(ROLLUPS).where(
                    ROLLUPS.c.bucket_size == str(BucketSize.MINUTE),
                    ROLLUPS.c.bucket_start < before,
                ),
                execution_options=self.options,
            )
            return int(result.rowcount or 0)

    async def read_rollups(
        self,
        space_slug: str,
        *,
        metric: str,
        bucket_size: BucketSize,
        start: datetime,
        end: datetime,
        service: str | None,
        dims: tuple[tuple[str, str], ...] | None,
    ) -> list[RollupRow]:
        stmt = (
            select(ROLLUPS)
            .join(SPACES, SPACES.c.id == ROLLUPS.c.space_id)
            .where(
                SPACES.c.slug == space_slug,
                ROLLUPS.c.metric == metric,
                ROLLUPS.c.bucket_size == str(bucket_size),
                ROLLUPS.c.bucket_start >= start,
                ROLLUPS.c.bucket_start < end,
            )
            .order_by(ROLLUPS.c.bucket_start, ROLLUPS.c.service, ROLLUPS.c.dims)
        )
        if service is not None:
            stmt = stmt.where(ROLLUPS.c.service == service)
        if dims is not None:
            stmt = stmt.where(ROLLUPS.c.dims == dict(dims))
        async with self.sessionmaker() as session:
            records = (await _execute(session, stmt, execution_options=self.options)).mappings()
            return [_rollup_row(row) for row in records]

    async def capture_state_snapshot(self, taken_at: datetime, *, source: str) -> int:
        async with self._own() as session:
            space_ids: list[UUID] = list(
                (
                    await _execute(
                        session,
                        select(SPACES.c.id).order_by(SPACES.c.id),
                        execution_options=self.options,
                    )
                ).scalars()
            )
            if not space_ids:
                return 0
            await _execute(
                session,
                insert(SNAPSHOT_COVERAGE)
                .values(
                    [
                        {
                            "space_id": space_id,
                            "taken_at": taken_at,
                            "source": source,
                            "complete": True,
                        }
                        for space_id in space_ids
                    ]
                )
                .on_conflict_do_nothing(),
                execution_options=self.options,
            )
            await _execute(
                session,
                select(SNAPSHOT_COVERAGE.c.space_id)
                .where(SNAPSHOT_COVERAGE.c.taken_at == taken_at)
                .order_by(SNAPSHOT_COVERAGE.c.space_id)
                .with_for_update(),
                execution_options=self.options,
            )
            await _execute(
                session,
                update(SNAPSHOT_COVERAGE)
                .where(SNAPSHOT_COVERAGE.c.taken_at == taken_at)
                .values(captured_at=func.now(), source=source, complete=True),
                execution_options=self.options,
            )
            await _execute(
                session,
                delete(STATE_SNAPSHOTS).where(STATE_SNAPSHOTS.c.taken_at == taken_at),
                execution_options=self.options,
            )
            region_name = case(
                (
                    REGION_STATES.c.key != "",
                    func.concat(REGION_STATES.c.region, literal(":"), REGION_STATES.c.key),
                ),
                else_=REGION_STATES.c.region,
            )
            grouped = list(
                (
                    await _execute(
                        session,
                        select(
                            IDENTITIES.c.space_id,
                            IDENTITIES.c.service,
                            region_name.label("region"),
                            REGION_STATES.c.state,
                            func.count().label("count"),
                        )
                        .join(REGION_STATES, REGION_STATES.c.identity_id == IDENTITIES.c.id)
                        .group_by(
                            IDENTITIES.c.space_id,
                            IDENTITIES.c.service,
                            region_name,
                            REGION_STATES.c.state,
                        ),
                        execution_options=self.options,
                    )
                ).mappings()
            )
            if grouped:
                await _execute(
                    session,
                    insert(STATE_SNAPSHOTS).values(
                        [
                            {
                                "space_id": row["space_id"],
                                "service": row["service"],
                                "region": row["region"],
                                "state": row["state"],
                                "taken_at": taken_at,
                                "count": row["count"],
                            }
                            for row in grouped
                        ]
                    ),
                    execution_options=self.options,
                )
            return len(grouped)

    async def read_state_snapshots(
        self, space_slug: str, start: datetime, end: datetime
    ) -> list[StateSnapshotFrame]:
        async with self.sessionmaker() as session:
            coverage = list(
                (
                    await _execute(
                        session,
                        select(SNAPSHOT_COVERAGE)
                        .join(SPACES, SPACES.c.id == SNAPSHOT_COVERAGE.c.space_id)
                        .where(
                            SPACES.c.slug == space_slug,
                            SNAPSHOT_COVERAGE.c.taken_at >= start,
                            SNAPSHOT_COVERAGE.c.taken_at < end,
                        )
                        .order_by(SNAPSHOT_COVERAGE.c.taken_at),
                        execution_options=self.options,
                    )
                ).mappings()
            )
            if not coverage:
                return []
            space_id = coverage[0]["space_id"]
            rows = list(
                (
                    await _execute(
                        session,
                        select(STATE_SNAPSHOTS)
                        .where(
                            STATE_SNAPSHOTS.c.space_id == space_id,
                            STATE_SNAPSHOTS.c.taken_at >= start,
                            STATE_SNAPSHOTS.c.taken_at < end,
                        )
                        .order_by(
                            STATE_SNAPSHOTS.c.taken_at,
                            STATE_SNAPSHOTS.c.service,
                            STATE_SNAPSHOTS.c.region,
                            STATE_SNAPSHOTS.c.state,
                        ),
                        execution_options=self.options,
                    )
                ).mappings()
            )
        by_hour: defaultdict[datetime, list[StateSnapshotRow]] = defaultdict(list)
        for row in rows:
            by_hour[row["taken_at"]].append(
                StateSnapshotRow(
                    row["space_id"],
                    row["service"],
                    row["region"],
                    row["state"],
                    row["taken_at"],
                    row["count"],
                )
            )
        return [
            StateSnapshotFrame(
                row["taken_at"],
                row["captured_at"],
                row["source"],
                row["complete"],
                tuple(by_hour[row["taken_at"]]),
            )
            for row in coverage
        ]

    async def purge_state_snapshots(self, before: datetime) -> int:
        async with self._own() as session:
            result: Any = await _execute(
                session,
                delete(SNAPSHOT_COVERAGE).where(SNAPSHOT_COVERAGE.c.taken_at < before),
                execution_options=self.options,
            )
            return int(result.rowcount or 0)

    # --------------------------------------------------------- исходящие вебхуки

    async def enabled_webhook_endpoints(self) -> list[WebhookEndpointRow]:
        async with self.sessionmaker() as session:
            rows = (
                await _execute(
                    session,
                    select(WEBHOOK_ENDPOINTS, SPACES.c.slug.label("space_slug"))
                    .join(SPACES, SPACES.c.id == WEBHOOK_ENDPOINTS.c.space_id)
                    .where(WEBHOOK_ENDPOINTS.c.enabled.is_(True)),
                    execution_options=self.options,
                )
            ).mappings()
            return [_webhook_endpoint_row(row, row["space_slug"]) for row in rows]

    async def identity_labels(self, identity_ids: Sequence[UUID]) -> dict[UUID, dict[str, Any]]:
        if not identity_ids:
            return {}
        async with self.sessionmaker() as session:
            rows = await _execute(
                session,
                select(IDENTITIES.c.id, IDENTITIES.c.labels).where(
                    _any_of(IDENTITIES.c.id, set(identity_ids))
                ),
                execution_options=self.options,
            )
        return {row.id: dict(row.labels) for row in rows}

    async def enqueue_webhook_deliveries(self, deliveries: Sequence[DeliveryEnqueue]) -> int:
        unique = sorted(set(deliveries), key=lambda item: (item.endpoint_id.bytes, item.event_id.bytes))
        if not unique:
            return 0
        stmt = (
            insert(WEBHOOK_DELIVERIES)
            .values(
                [
                    {
                        "endpoint_id": item.endpoint_id,
                        "event_id": item.event_id,
                        "status": DeliveryStatus.PENDING,
                        "attempt": 0,
                        "resource_key": item.resource_key,
                        "resource_revision": item.resource_revision,
                    }
                    for item in unique
                ]
            )
            .on_conflict_do_nothing(constraint="uq_ih_webhook_deliveries_endpoint_event")
        )
        async with self._own() as session:
            result = await _execute(session, stmt, execution_options=self.options)
            return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def claim_webhook_deliveries(self, *, limit: int, claim_for: timedelta) -> list[WebhookAttempt]:
        d, ep, e = WEBHOOK_DELIVERIES.c, WEBHOOK_ENDPOINTS.c, EVENTS.c
        async with self._own() as session:
            locked: list[int] = list(
                (
                    await _execute(
                        session,
                        select(d.id)
                        .join(WEBHOOK_ENDPOINTS, ep.id == d.endpoint_id)
                        .where(
                            d.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED]),
                            d.next_attempt_at <= func.now(),
                            ep.enabled.is_(True),
                            # доставка без события не отправится никогда: её удалит retention
                            select(literal(1)).where(e.event_id == d.event_id).exists(),
                            # ordered: ждём, пока прежняя ревизия того же аккаунта не доставлена
                            ~_blocked_by_earlier_delivery(d, ep),
                        )
                        .order_by(d.next_attempt_at, d.id)
                        .limit(limit)
                        .with_for_update(of=WEBHOOK_DELIVERIES, skip_locked=True),
                        execution_options=self.options,
                    )
                ).scalars()
            )
            if not locked:
                return []
            await _execute(
                session,
                update(WEBHOOK_DELIVERIES)
                .where(d.id.in_(locked))
                .values(attempt=d.attempt + 1, next_attempt_at=func.now() + claim_for),
                execution_options=self.options,
            )
            rows = (
                await _execute(
                    session,
                    select(
                        EVENTS,
                        SPACES.c.slug,
                        d.id.label("delivery_id"),
                        d.attempt.label("delivery_attempt"),
                        ep.id.label("endpoint_id"),
                        ep.url.label("endpoint_url"),
                        ep.payload,
                    )
                    .select_from(WEBHOOK_DELIVERIES)
                    .join(WEBHOOK_ENDPOINTS, ep.id == d.endpoint_id)
                    .join(EVENTS, e.event_id == d.event_id)
                    .join(SPACES, SPACES.c.id == e.space_id)
                    .where(d.id.in_(locked))
                    .order_by(d.id),
                    execution_options=self.options,
                )
            ).mappings()
            return [
                WebhookAttempt(
                    delivery_id=row["delivery_id"],
                    attempt=row["delivery_attempt"],
                    endpoint_id=row["endpoint_id"],
                    url=row["endpoint_url"],
                    secret=row["payload"],
                    event=_event(row),
                )
                for row in rows
            ]

    async def release_webhook_deliveries(
        self, claims: Sequence[tuple[int, int]], *, retry_after: timedelta
    ) -> int:
        if not claims:
            return 0
        d = WEBHOOK_DELIVERIES.c
        async with self._own() as session:
            result = await _execute(
                session,
                update(WEBHOOK_DELIVERIES)
                .where(
                    tuple_(d.id, d.attempt).in_([(delivery_id, attempt) for delivery_id, attempt in claims]),
                    d.status.in_(_FINISHABLE_DELIVERY),
                    d.attempt > 0,
                )
                .values(attempt=d.attempt - 1, next_attempt_at=func.now() + retry_after),
                execution_options=self.options,
            )
            return int(result.rowcount)  # type: ignore[attr-defined]

    async def finish_webhook_delivery(
        self,
        delivery_id: int,
        attempt: int,
        *,
        succeeded: bool,
        response_code: int | None,
        response_ms: int,
        error: str | None,
        retry_after: timedelta,
        max_failures: int,
    ) -> bool:
        d, ep = WEBHOOK_DELIVERIES.c, WEBHOOK_ENDPOINTS.c
        async with self._own() as session:
            row = (
                await _execute(
                    session,
                    select(
                        d.endpoint_id,
                        d.attempt,
                        d.status,
                        ep.space_id,
                        ep.failure_streak,
                        ep.enabled,
                        SPACES.c.slug,
                    )
                    .join(WEBHOOK_ENDPOINTS, ep.id == d.endpoint_id)
                    .join(SPACES, SPACES.c.id == ep.space_id)
                    .where(d.id == delivery_id)
                    .with_for_update(of=(WEBHOOK_DELIVERIES, WEBHOOK_ENDPOINTS)),
                    execution_options=self.options,
                )
            ).one_or_none()
            if row is None or row.attempt != attempt or row.status not in _FINISHABLE_DELIVERY:
                return False
            common = {
                "response_code": response_code,
                "response_ms": response_ms,
                "error": error[:2000] if error else None,
            }
            if succeeded:
                await _execute(
                    session,
                    update(WEBHOOK_DELIVERIES)
                    .where(d.id == delivery_id)
                    .values(**common, status=DeliveryStatus.SUCCEEDED, delivered_at=func.now()),
                    execution_options=self.options,
                )
                await _execute(
                    session,
                    update(WEBHOOK_ENDPOINTS).where(ep.id == row.endpoint_id).values(failure_streak=0),
                    execution_options=self.options,
                )
                return True

            streak = row.failure_streak + 1
            exhausted = streak >= max_failures
            # endpoint, уже отключённый вручную, не отключается повторно: его причина сохраняется
            disabled = exhausted and row.enabled
            if exhausted:
                status = DeliveryStatus.DEAD
            elif row.status == DeliveryStatus.PAUSED:
                status = DeliveryStatus.PAUSED  # endpoint отключён: повтор — после включения
            else:
                status = DeliveryStatus.FAILED
            await _execute(
                session,
                update(WEBHOOK_DELIVERIES)
                .where(d.id == delivery_id)
                .values(**common, status=status, next_attempt_at=func.now() + retry_after),
                execution_options=self.options,
            )
            endpoint_values: dict[str, Any] = {"failure_streak": streak}
            if disabled:
                endpoint_values.update(enabled=False, disabled_reason="consecutive_failures")
            await _execute(
                session,
                update(WEBHOOK_ENDPOINTS).where(ep.id == row.endpoint_id).values(**endpoint_values),
                execution_options=self.options,
            )
            if disabled:
                await _execute(session, _pause_deliveries(row.endpoint_id), execution_options=self.options)
                await _execute(
                    session,
                    insert(EVENTS).values(
                        event_id=new_id(),
                        type="webhook.endpoint.disabled",
                        severity=Severity.CRITICAL,
                        space_id=row.space_id,
                        actor="system:webhooks",
                        data={"endpoint_id": str(row.endpoint_id), "failure_streak": streak},
                        external=True,
                    ),
                    execution_options=self.options,
                )
                await _execute(
                    session,
                    text("SELECT pg_notify(:channel, :payload)"),
                    {"channel": NOTIFY_CHANNEL, "payload": row.slug},
                )
            return True

    # --------------------------------------------------------- Telegram-уведомления

    async def enabled_notification_targets(self) -> list[NotificationTargetRow]:
        r, c = NOTIFICATION_RULES.c, NOTIFICATION_CHANNELS.c
        async with self.sessionmaker() as session:
            rows = (
                await _execute(
                    session,
                    select(
                        NOTIFICATION_RULES,
                        SPACES.c.slug.label("space_slug"),
                        c.config.label("channel_config"),
                        c.payload,
                    )
                    .join(NOTIFICATION_CHANNELS, c.id == r.channel_id)
                    .join(SPACES, SPACES.c.id == r.space_id)
                    .where(r.enabled.is_(True), c.enabled.is_(True)),
                    execution_options=self.options,
                )
            ).mappings()
            return [
                NotificationTargetRow(
                    rule=_notification_rule_row(row),
                    space_slug=row["space_slug"],
                    channel_config=dict(row["channel_config"]),
                    channel_secret=row["payload"],
                )
                for row in rows
            ]

    async def enqueue_notifications(self, items: Sequence[NotificationEnqueue]) -> int:
        if not items:
            return 0
        total = 0
        async with self._own() as session:
            for item in items:
                values = {
                    "rule_id": item.rule_id,
                    "channel_id": item.channel_id,
                    "digest_key": item.digest_key,
                    "event_ids": [item.event_id],
                    "status": DeliveryStatus.PENDING,
                    "attempt": 0,
                    "scheduled_at": item.scheduled_at,
                }
                stmt = insert(NOTIFICATIONS).values(**values)
                if item.digest_key is not None:
                    event_ids = case(
                        (
                            func.array_position(NOTIFICATIONS.c.event_ids, item.event_id).is_(None),
                            func.array_append(NOTIFICATIONS.c.event_ids, item.event_id),
                        ),
                        else_=NOTIFICATIONS.c.event_ids,
                    )
                    stmt = stmt.on_conflict_do_update(
                        index_elements=[NOTIFICATIONS.c.digest_key],
                        index_where=and_(
                            NOTIFICATIONS.c.digest_key.is_not(None),
                            NOTIFICATIONS.c.status == DeliveryStatus.PENDING,
                        ),
                        set_={"event_ids": event_ids},
                    )
                else:
                    # повтор пачки потребителем: уведомление по этому правилу и событию уже есть
                    stmt = stmt.on_conflict_do_nothing()
                result = await _execute(session, stmt, execution_options=self.options)
                total += int(result.rowcount or 0)  # type: ignore[attr-defined]
        return total

    async def claim_notifications(self, *, limit: int, claim_for: timedelta) -> list[NotificationAttempt]:
        n, r, c = NOTIFICATIONS.c, NOTIFICATION_RULES.c, NOTIFICATION_CHANNELS.c
        async with self._own() as session:
            locked: list[int] = list(
                (
                    await _execute(
                        session,
                        select(n.id)
                        .join(NOTIFICATION_RULES, r.id == n.rule_id)
                        .join(NOTIFICATION_CHANNELS, c.id == n.channel_id)
                        .where(
                            n.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED]),
                            n.scheduled_at <= func.now(),
                            r.enabled.is_(True),
                            c.enabled.is_(True),
                            or_(c.paused_until.is_(None), c.paused_until <= func.now()),
                        )
                        .order_by(n.scheduled_at, n.id)
                        .limit(limit)
                        .with_for_update(of=NOTIFICATIONS, skip_locked=True),
                        execution_options=self.options,
                    )
                ).scalars()
            )
            if not locked:
                return []
            await _execute(
                session,
                update(NOTIFICATIONS)
                .where(n.id.in_(locked))
                # `failed` закрывает partial unique «open digest»: событие, пришедшее во время
                # сетевого I/O, создаст новое pending-уведомление и не потеряется.
                .values(
                    status=DeliveryStatus.FAILED,
                    attempt=n.attempt + 1,
                    scheduled_at=func.now() + claim_for,
                ),
                execution_options=self.options,
            )
            rows = list(
                (
                    await _execute(
                        session,
                        select(
                            n.id.label("notification_id"),
                            n.attempt,
                            n.rule_id,
                            n.channel_id,
                            n.event_ids,
                            r.template,
                            c.config.label("channel_config"),
                            c.payload,
                        )
                        .join(NOTIFICATION_RULES, r.id == n.rule_id)
                        .join(NOTIFICATION_CHANNELS, c.id == n.channel_id)
                        .where(n.id.in_(locked))
                        .order_by(n.id),
                        execution_options=self.options,
                    )
                ).mappings()
            )
            event_ids = {event_id for row in rows for event_id in row["event_ids"]}
            event_rows = (
                await _execute(
                    session,
                    select(EVENTS, SPACES.c.slug)
                    .join(SPACES, SPACES.c.id == EVENTS.c.space_id)
                    .where(EVENTS.c.event_id.in_(event_ids)),
                    execution_options=self.options,
                )
            ).mappings()
            events = {row["event_id"]: _event(row) for row in event_rows}
            return [
                NotificationAttempt(
                    notification_id=row["notification_id"],
                    attempt=row["attempt"],
                    rule_id=row["rule_id"],
                    channel_id=row["channel_id"],
                    template=row["template"],
                    channel_config=dict(row["channel_config"]),
                    channel_secret=row["payload"],
                    events=tuple(events[event_id] for event_id in row["event_ids"] if event_id in events),
                )
                for row in rows
            ]

    async def finish_notification(
        self,
        notification_id: int,
        attempt: int,
        *,
        succeeded: bool,
        error: str | None,
        retry_after: timedelta,
        max_attempts: int,
        pause_channel: timedelta | None = None,
    ) -> bool:
        n = NOTIFICATIONS.c
        async with self._own() as session:
            row = (
                await _execute(
                    session,
                    select(n.attempt, n.status, n.channel_id)
                    .where(n.id == notification_id)
                    .with_for_update(),
                    execution_options=self.options,
                )
            ).one_or_none()
            if (
                row is None
                or row.attempt != attempt
                or row.status not in (DeliveryStatus.PENDING, DeliveryStatus.FAILED)
            ):
                return False
            values: dict[str, Any]
            if succeeded:
                values = {"status": DeliveryStatus.SUCCEEDED, "sent_at": func.now(), "error": None}
            elif pause_channel is not None:
                # 429: попытка не засчитывается, канал ждёт до конца паузы (R2-F03)
                values = {
                    "attempt": n.attempt - 1,
                    "scheduled_at": func.now() + pause_channel,
                    "error": error[:2000] if error else None,
                }
                c = NOTIFICATION_CHANNELS.c
                await _execute(
                    session,
                    update(NOTIFICATION_CHANNELS)
                    .where(c.id == row.channel_id)
                    .values(
                        paused_until=func.greatest(
                            func.coalesce(c.paused_until, func.now()), func.now() + pause_channel
                        )
                    ),
                    execution_options=self.options,
                )
            else:
                values = {
                    "status": DeliveryStatus.DEAD if attempt >= max_attempts else DeliveryStatus.FAILED,
                    "scheduled_at": func.now() + retry_after,
                    "error": error[:2000] if error else None,
                }
            await _execute(
                session,
                update(NOTIFICATIONS).where(n.id == notification_id).values(**values),
                execution_options=self.options,
            )
            return True

    # --------------------------------------------------------- обслуживание

    async def maintenance_spaces(self) -> list[SpaceRef]:
        async with self.sessionmaker() as session:
            rows = await _execute(
                session,
                select(SPACES.c.id, SPACES.c.slug, SPACES.c.title, SPACES.c.timezone).order_by(SPACES.c.slug),
                execution_options=self.options,
            )
        return [SpaceRef(row.id, row.slug, row.title, row.timezone) for row in rows]

    async def cleanup_maintenance(
        self, retention: Mapping[str, timedelta], names: frozenset[str], *, batch_size: int = 1000
    ) -> dict[str, int]:
        now = func.now()
        counts: dict[str, int] = {}

        def older(column: Any, name: str) -> Any:
            return column < now - retention[name]

        if "quota_windows" in names:
            counts["quota_windows"] = 0
            for seconds in await self._quota_window_sizes():
                # отдельно на каждый размер окна: так условие ложится на индекс (window_seconds, window_start)
                counts["quota_windows"] += await self._delete_batches(
                    QUOTAS,
                    [
                        QUOTAS.c.window_seconds == seconds,
                        QUOTAS.c.window_start <= now - timedelta(seconds=seconds),
                    ],
                    batch_size,
                )
        simple: dict[str, Callable[[], tuple[Table, list[Any]]]] = {
            "operation_keys": lambda: (OPERATION_KEYS, [OPERATION_KEYS.c.expires_at <= now]),
            "lease_logs": lambda: (LEASE_LOGS, [older(LEASE_LOGS.c.ts, "lease_logs")]),
            "webhook_deliveries": lambda: (
                WEBHOOK_DELIVERIES,
                [older(WEBHOOK_DELIVERIES.c.created_at, "deliveries")],
            ),
            "notifications": lambda: (
                NOTIFICATIONS,
                [older(func.coalesce(NOTIFICATIONS.c.sent_at, NOTIFICATIONS.c.scheduled_at), "deliveries")],
            ),
            "import_runs": lambda: (IMPORT_RUNS, [older(IMPORT_RUNS.c.finished_at, "import_runs")]),
            "provider_operations": lambda: (
                PROVIDER_OPERATIONS,
                [older(PROVIDER_OPERATIONS.c.finished_at, "provider_operations")],
            ),
            "metric_batches": lambda: (
                METRIC_BATCHES,
                [older(METRIC_BATCHES.c.created_at, "metric_batches")],
            ),
            "closed_challenges": lambda: (CHALLENGES, [older(CHALLENGES.c.resolved_at, "closed_challenges")]),
            "rollup_hours": lambda: (
                ROLLUPS,
                [
                    ROLLUPS.c.bucket_size == str(BucketSize.HOUR),
                    older(ROLLUPS.c.bucket_start, "rollup_hours"),
                ],
            ),
            "rollup_days": lambda: (
                ROLLUPS,
                [ROLLUPS.c.bucket_size == str(BucketSize.DAY), older(ROLLUPS.c.bucket_start, "rollup_days")],
            ),
        }
        for name, build in simple.items():
            if name in names:
                table, conditions = build()
                counts[name] = await self._delete_batches(table, conditions, batch_size)
        if names & {"lease_history", "events", "field_changes", "field_hours", "field_samples"}:
            # по пространствам: условие ложится на индексы (space_id, released_at) и (space_id, occurred_at)
            spaces = [space.id for space in await self.maintenance_spaces()]
            # итоги часов и строки срезов уходят каскадом вместе с покрытием; ключи покрытия
            # начинаются с space_id
            for name, table, moment in (
                ("field_hours", FIELD_HOUR_COVERAGE, FIELD_HOUR_COVERAGE.c.hour),
                ("field_samples", FIELD_SAMPLE_COVERAGE, FIELD_SAMPLE_COVERAGE.c.taken_at),
            ):
                if name in names:
                    counts[name] = 0
                    for space_id in spaces:
                        counts[name] += await self._delete_batches(
                            table, [table.c.space_id == space_id, older(moment, name)], batch_size
                        )
            if "field_changes" in names:
                counts["field_changes"] = 0
                change, newer = FIELD_CHANGES.c, FIELD_CHANGES.alias("newer").c
                for space_id in spaces:
                    # по каждому полю: условие ложится на индекс (space_id, service, field, changed_at)
                    for service, field in await self._field_change_series(space_id):
                        counts["field_changes"] += await self._delete_batches(
                            FIELD_CHANGES,
                            [
                                change.space_id == space_id,
                                change.service == service,
                                change.field == field,
                                older(change.changed_at, "field_changes"),
                                # последняя строка поля аккаунта остаётся: без неё неизвестен остаток
                                exists().where(
                                    newer.identity_id == change.identity_id,
                                    newer.field == change.field,
                                    tuple_(newer.changed_at, newer.id) > tuple_(change.changed_at, change.id),
                                ),
                            ],
                            batch_size,
                        )
            if "lease_history" in names:
                counts["lease_history"] = 0
                for space_id in spaces:
                    counts["lease_history"] += await self._delete_batches(
                        HISTORY,
                        [
                            HISTORY.c.space_id == space_id,
                            older(HISTORY.c.released_at, "lease_history"),
                            # Отсечь владельцев до FOR UPDATE истории: FK-проверка после
                            # блокировки создаёт цикл с allocator (proxy -> history).
                            select(PROXY_ALLOCATIONS.c.owner_lease_id)
                            .where(
                                PROXY_ALLOCATIONS.c.owner_lease_id == HISTORY.c.lease_id,
                                PROXY_ALLOCATIONS.c.space_id == HISTORY.c.space_id,
                            )
                            .limit(1)
                            .scalar_subquery()
                            .is_(None),
                        ],
                        batch_size,
                    )
            if "events" in names:
                events = deliveries = 0
                cursor_floor: tuple[str, int] | None = None
                cursor_holders: tuple[str, ...] = ()
                async with self.sessionmaker() as session:
                    first_cursor = (
                        await _execute(
                            session,
                            select(CURSORS.c.last_tx_id, CURSORS.c.last_id)
                            .order_by(CURSORS.c.last_tx_id, CURSORS.c.last_id)
                            .limit(1),
                            execution_options=self.options,
                        )
                    ).first()
                    if first_cursor is not None:
                        cursor_floor = (str(first_cursor.last_tx_id), int(first_cursor.last_id))
                        cursor_holders = tuple(
                            (
                                await _execute(
                                    session,
                                    select(CURSORS.c.consumer)
                                    .where(
                                        CURSORS.c.last_tx_id == sa_cast(literal(cursor_floor[0]), XID8()),
                                        CURSORS.c.last_id == cursor_floor[1],
                                    )
                                    .order_by(CURSORS.c.consumer),
                                    execution_options=self.options,
                                )
                            ).scalars()
                        )
                retained = 0
                for space_id in spaces:
                    conditions = [EVENTS.c.space_id == space_id, older(EVENTS.c.occurred_at, "events")]
                    if cursor_floor is not None:
                        floor = tuple_(sa_cast(literal(cursor_floor[0]), XID8()), cursor_floor[1])
                        async with self.sessionmaker() as session:
                            retained += int(
                                (
                                    await _execute(
                                        session,
                                        select(func.count())
                                        .select_from(EVENTS)
                                        .where(*conditions, tuple_(EVENTS.c.tx_id, EVENTS.c.id) >= floor),
                                        execution_options=self.options,
                                    )
                                ).scalar_one()
                            )
                        conditions.append(tuple_(EVENTS.c.tx_id, EVENTS.c.id) < floor)
                    removed = await self._delete_event_batches(conditions, batch_size)
                    events += removed[0]
                    deliveries += removed[1]
                counts["events"] = events
                counts["webhook_deliveries"] = counts.get("webhook_deliveries", 0) + deliveries
                if retained:
                    counts["events_retained"] = retained
                    for consumer in cursor_holders:
                        counts[f"events_held_by:{consumer}"] = retained
        if "proxy_allocations" in names:
            # Closed ih_leases может хранить старый pointer бесконечно; лишь живой use
            # удерживает tombstone. Сохранённая history удерживает его независимо от TTL.
            a, h, lease, binding = PROXY_ALLOCATIONS.c, HISTORY.c, LEASES.c, BINDINGS.c
            held_history = (
                select(h.lease_id)
                .where(
                    h.space_id == a.space_id,
                    h.proxy_allocation_id == a.id,
                )
                .limit(1)
                .scalar_subquery()
            )
            live = (
                select(lease.lease_id)
                .where(
                    lease.space_id == a.space_id,
                    lease.identity_id == a.identity_id,
                    lease.proxy_allocation_id == a.id,
                    lease.expires_at > now,
                )
                .limit(1)
                .scalar_subquery()
            )
            bound = (
                select(binding.allocation_id)
                .where(
                    binding.space_id == a.space_id,
                    binding.identity_id == a.identity_id,
                    binding.allocation_id == a.id,
                )
                .limit(1)
                .scalar_subquery()
            )
            counts["proxy_allocations"] = 0
            for space in await self.maintenance_spaces():
                counts["proxy_allocations"] += await self._delete_batches(
                    PROXY_ALLOCATIONS,
                    [
                        a.space_id == space.id,
                        a.state == literal("released", literal_execute=True),
                        a.ended_at < now - max(retention["lease_history"], retention["operation_keys"]),
                        held_history.is_(None),
                        live.is_(None),
                        bound.is_(None),
                    ],
                    batch_size,
                )
        return counts

    async def _quota_window_sizes(self) -> list[int]:
        """Разные `window_seconds` в таблице квот: обход по индексу без чтения всех строк."""
        q = QUOTAS.c
        sizes = select(func.min(q.window_seconds).label("seconds")).cte("sizes", recursive=True)
        following = select(func.min(q.window_seconds)).where(q.window_seconds > sizes.c.seconds)
        sizes = sizes.union_all(select(following.scalar_subquery()).where(sizes.c.seconds.is_not(None)))
        async with self.sessionmaker() as session:
            rows = await _execute(
                session,
                select(sizes.c.seconds).where(sizes.c.seconds.is_not(None)),
                execution_options=self.options,
            )
            return [int(seconds) for seconds in rows.scalars()]

    @staticmethod
    def _batch(table: Table, conditions: Sequence[Any], batch_size: int) -> Any:
        """`DELETE` не больше `batch_size` строк, подходящих под `conditions`."""
        keys = list(table.primary_key.columns)
        key: Any = keys[0] if len(keys) == 1 else tuple_(*keys)
        if table is PROXY_ALLOCATIONS:
            # IN(subquery) может превратиться в semi-join с полным scan DELETE-цели.
            # Ограниченный массив остаётся initplan и даёт PK lookup даже generic plan.
            batch = select(*keys).where(*conditions).limit(batch_size).subquery()
            ids = sa_cast(select(func.array_agg(batch.c.id)).scalar_subquery(), ARRAY(PGUUID()))
            return delete(table).where(key == any_(ids))
        return delete(table).where(key.in_(select(*keys).where(*conditions).limit(batch_size)))

    async def _field_change_series(self, space_id: UUID) -> list[tuple[str, str]]:
        """Пары (сервис, поле) журнала пространства: обход индекса скачками, без чтения всех строк."""
        pairs = _field_change_pairs(space_id)
        async with self.sessionmaker() as session:
            rows = await _execute(
                session, select(pairs.c.service, pairs.c.field), execution_options=self.options
            )
            return [(row.service, row.field) for row in rows]

    async def _delete_batches(self, table: Table, conditions: Sequence[Any], batch_size: int) -> int:
        """Удалять пачками, каждая в своей транзакции, пока подходящие строки не кончатся."""
        total = 0
        while True:
            async with self._own() as session:
                result: Any = await _execute(
                    session, self._batch(table, conditions, batch_size), execution_options=self.options
                )
                deleted = int(result.rowcount or 0)
            total += deleted
            if deleted < batch_size:
                return total

    async def _delete_event_batches(self, conditions: Sequence[Any], batch_size: int) -> tuple[int, int]:
        """События вместе с их доставками вебхуков: (удалено событий, удалено доставок)."""
        events = deliveries = 0
        while True:
            async with self._own() as session:
                event_ids = list(
                    (
                        await _execute(
                            session,
                            self._batch(EVENTS, conditions, batch_size).returning(EVENTS.c.event_id),
                            execution_options=self.options,
                        )
                    ).scalars()
                )
                if event_ids:
                    result: Any = await _execute(
                        session,
                        delete(WEBHOOK_DELIVERIES).where(WEBHOOK_DELIVERIES.c.event_id.in_(event_ids)),
                        execution_options=self.options,
                    )
                    deliveries += int(result.rowcount or 0)
            events += len(event_ids)
            if len(event_ids) < batch_size:
                return events, deliveries

    # --------------------------------------------------------- doctor / rotate-key

    async def renew_leases(self, tokens: Sequence[UUID], ttl_seconds: float) -> dict[UUID, LeaseRenewal]:
        if not tokens:
            return {}
        async with self._own() as session:
            rows = await _execute(
                session,
                update(LEASES)
                .where(_any_of(LEASES.c.token, list(tokens)), LEASES.c.expires_at > func.now())
                .values(heartbeat_at=func.now(), expires_at=_renewed_until(ttl_seconds))
                .returning(LEASES.c.token, LEASES.c.expires_at, LEASES.c.yield_requested_at),
                execution_options=self.options,
            )
            renewed = {
                row.token: LeaseRenewal(row.expires_at, yield_requested=row.yield_requested_at is not None)
                for row in rows
            }
            gone = [token for token in tokens if token not in renewed]
            if gone:  # редкий путь: причина нужна держателю, чтобы отличить отзыв от истечения
                reasons = await _execute(session, _end_reasons(gone), execution_options=self.options)
                renewed.update(_renewals_of_gone(gone, reasons))
            return renewed

    async def stale_normalizations(self, service: str, version: int, limit: int) -> list[tuple[UUID, str]]:
        i = IDENTITIES.c
        async with self.sessionmaker() as session:
            rows = await _execute(
                session,
                select(i.id, i.external_ref)
                .where(i.service == service, i.normalize_version != version)
                .order_by(i.id)
                .limit(limit),
                execution_options=self.options,
            )
            return [(row.id, row.external_ref) for row in rows]

    async def apply_normalizations(
        self, service: str, version: int, updates: Sequence[tuple[UUID, str]]
    ) -> list[list[UUID]]:
        if not updates:
            return []
        i = IDENTITIES.c
        ids = sorted(identity_id for identity_id, _ref in updates)
        async with self._own() as session:
            await _execute(
                session,
                select(i.id).where(_any_of(i.id, ids)).order_by(i.id).with_for_update(key_share=True),
                execution_options=self.options,
            )
            others = await _execute(
                session,
                select(i.id, i.normalized_ref).where(
                    i.service == service,
                    _any_of(i.normalized_ref, {ref for _id, ref in updates}),
                    i.id.not_in(ids),
                ),
                execution_options=self.options,
            )
            collisions = _normalization_collisions(updates, [(row.id, row.normalized_ref) for row in others])
            if collisions:
                return collisions
            # временные значения снимают конфликт уникальности при обмене ref между строками
            await _execute(
                session,
                update(IDENTITIES)
                .where(_any_of(i.id, ids))
                .values(normalized_ref=func.concat("~renormalize:", sa_cast(i.id, Text))),
                execution_options=self.options,
            )
            for identity_id, ref in updates:
                await _execute(
                    session,
                    update(IDENTITIES)
                    .where(i.id == identity_id)
                    .values(normalized_ref=ref, normalize_version=version),
                    execution_options=self.options,
                )
        return []

    async def doctor(self, *, fix: bool, event_retention: timedelta | None = None) -> list[DoctorIssue]:
        issues: list[DoctorIssue] = []
        after: UUID | None = None
        while True:
            # страницами по id: память и время линейны по числу аккаунтов (R2-D07)
            async with self._own() as session:
                page = select(IDENTITIES, SPACES.c.slug).join(SPACES, SPACES.c.id == IDENTITIES.c.space_id)
                if after is not None:
                    page = page.where(IDENTITIES.c.id > after)
                identities = list(
                    (
                        await _execute(
                            session,
                            page.order_by(IDENTITIES.c.id).limit(DOCTOR_PAGE),
                            execution_options=self.options,
                        )
                    ).mappings()
                )
                if not identities:
                    break
                after = identities[-1]["id"]
                issues += await self._doctor_page(session, identities, fix=fix)
            if len(identities) < DOCTOR_PAGE:
                break
        async with self._own() as session:
            proxies = (
                await _execute(
                    session,
                    select(
                        PROXIES.c.id,
                        PROXIES.c.space_id,
                        SPACES.c.slug,
                        SPACES.c.title,
                    ).join(SPACES, SPACES.c.id == PROXIES.c.space_id),
                    execution_options=self.options,
                )
            ).mappings()
            for row in proxies:
                ref = SpaceRef(row["space_id"], row["slug"], row["title"])
                async with self.transaction(ref) as tx:
                    issues.extend(
                        DoctorIssue(kind, ref.slug, row["id"], expected, actual)
                        for kind, expected, actual in await reconcile_counters(tx, row["id"], fix=fix)
                    )
            oldest = (
                await _execute(
                    session,
                    select(EVENTS.c.tx_id, EVENTS.c.id, EVENTS.c.occurred_at)
                    .order_by(EVENTS.c.tx_id, EVENTS.c.id)
                    .limit(1),
                    execution_options=self.options,
                )
            ).first()
            if oldest is not None:
                oldest_position = (int(str(oldest.tx_id)), int(oldest.id))
                now = (
                    await _execute(session, select(func.now()), execution_options=self.options)
                ).scalar_one()
                horizon_warning_at = now - event_retention * 0.9 if event_retention is not None else None
                cursor_rows = await _execute(
                    session,
                    select(CURSORS.c.consumer, CURSORS.c.last_tx_id, CURSORS.c.last_id),
                    execution_options=self.options,
                )
                for cursor in cursor_rows:
                    position = (int(str(cursor.last_tx_id)), int(cursor.last_id))
                    if position == (0, 0) or position > oldest_position:
                        continue
                    if position < oldest_position:
                        kind = "consumer_cursor_expired"
                    elif horizon_warning_at is not None and oldest.occurred_at <= horizon_warning_at:
                        kind = "consumer_cursor_at_retention_horizon"
                    else:
                        continue
                    issues.append(
                        DoctorIssue(
                            kind,
                            "-",
                            str(cursor.consumer),
                            f">={oldest_position[0]}:{oldest_position[1]}",
                            f"{position[0]}:{position[1]}",
                        )
                    )
        return issues

    async def _doctor_page(
        self, session: AsyncSession, identities: list[Any], *, fix: bool
    ) -> list[DoctorIssue]:
        """Сверить денормализованные поля страницы аккаунтов с регионами и журналом событий."""
        ids = [row["id"] for row in identities]
        regions: dict[UUID, dict[tuple[str, str], Any]] = defaultdict(dict)
        region_rows = await _execute(
            session,
            select(REGION_STATES).where(_any_of(REGION_STATES.c.identity_id, ids)),
            execution_options=self.options,
        )
        for region in region_rows.mappings():
            regions[region["identity_id"]][(region["region"], region["key"])] = region
        event_rows = await _execute(
            session,
            select(
                EVENTS.c.identity_id,
                func.max(EVENTS.c.sequence).label("last_sequence"),
                func.max(EVENTS.c.revision).label("last_revision"),
            )
            .where(_any_of(EVENTS.c.identity_id, ids), EVENTS.c.sequence.is_not(None))
            .group_by(EVENTS.c.identity_id),
            execution_options=self.options,
        )
        event_seq: dict[UUID, int] = {}
        event_revision: dict[UUID, int] = {}
        for event_row in event_rows:
            event_seq[event_row.identity_id] = int(event_row.last_sequence)
            event_revision[event_row.identity_id] = int(event_row.last_revision or 0)
        issues: list[DoctorIssue] = []
        for row in identities:
            identity_id = row["id"]
            own = regions.get(identity_id, {})
            changes: dict[str, Any] = {}
            standing = own.get(("standing", ""))
            if standing is not None:
                expected = (standing["state"], standing["code"], standing["until"])
                actual = (row["standing"], row["standing_code"], row["standing_until"])
                if actual != expected:
                    issues.append(DoctorIssue("standing", row["slug"], identity_id, expected, actual))
                    changes.update(
                        standing=expected[0], standing_code=expected[1], standing_until=expected[2]
                    )
            auth = own.get(("auth", "default"))
            if auth is not None and row["auth_state"] != auth["state"]:
                issues.append(
                    DoctorIssue("auth_state", row["slug"], identity_id, auth["state"], row["auth_state"])
                )
                changes["auth_state"] = auth["state"]
            verified = sorted(
                key
                for (region, key), state in own.items()
                if region == "verification" and state["state"] == "verified"
            )
            if sorted(row["verified_factors"]) != verified:
                issues.append(
                    DoctorIssue(
                        "verified_factors", row["slug"], identity_id, verified, list(row["verified_factors"])
                    )
                )
                changes["verified_factors"] = verified
            expected_seq = event_seq.get(identity_id, 0)
            # После retention старые события отсутствуют, поэтому доказуем только нижнюю границу.
            if row["event_seq"] < expected_seq:
                issues.append(
                    DoctorIssue("event_seq", row["slug"], identity_id, expected_seq, row["event_seq"])
                )
                changes["event_seq"] = expected_seq
            expected_revision = event_revision.get(identity_id, 0)
            if row["revision"] < expected_revision:
                issues.append(
                    DoctorIssue("revision", row["slug"], identity_id, expected_revision, row["revision"])
                )
                changes["revision"] = expected_revision
            if fix and changes:
                await _execute(
                    session,
                    update(IDENTITIES).where(IDENTITIES.c.id == identity_id).values(**changes),
                    execution_options=self.options,
                )
        return issues

    async def metrics_snapshot(self, slugs: frozenset[str] | None = None) -> MetricsSnapshot:
        cursor_lag: dict[str, int] = {}
        cursor_updated_at: dict[str, datetime] = {}
        async with self.sessionmaker() as session:
            cursors = await _execute(
                session,
                select(CURSORS.c.consumer, CURSORS.c.last_tx_id, CURSORS.c.last_id, CURSORS.c.updated_at),
                execution_options=self.options,
            )
            horizon = func.pg_snapshot_xmin(func.pg_current_snapshot())
            for cursor in cursors:
                lag = await _execute(
                    session,
                    select(func.count())
                    .select_from(EVENTS)
                    .where(
                        EVENTS.c.external,
                        *(
                            [EVENTS.c.space_id.in_(select(SPACES.c.id).where(SPACES.c.slug.in_(slugs)))]
                            if slugs is not None
                            else []
                        ),
                        EVENTS.c.tx_id < horizon,
                        tuple_(EVENTS.c.tx_id, EVENTS.c.id)
                        > tuple_(sa_cast(literal(str(cursor.last_tx_id)), XID8()), cursor.last_id),
                    ),
                    execution_options=self.options,
                )
                cursor_lag[cursor.consumer] = int(lag.scalar_one())
                cursor_updated_at[cursor.consumer] = cursor.updated_at
            webhook_scope = [WEBHOOK_ENDPOINTS.c.space_id == SPACES.c.id]
            notification_scope = [NOTIFICATION_RULES.c.space_id == SPACES.c.id]
            if slugs is not None:
                webhook_scope.append(SPACES.c.slug.in_(slugs))
                notification_scope.append(SPACES.c.slug.in_(slugs))
            webhook = (
                await _execute(
                    session,
                    select(
                        func.count()
                        .filter(
                            WEBHOOK_DELIVERIES.c.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED])
                        )
                        .label("queued"),
                        func.count()
                        .filter(WEBHOOK_DELIVERIES.c.status == DeliveryStatus.FAILED)
                        .label("failed"),
                        func.min(WEBHOOK_DELIVERIES.c.next_attempt_at)
                        .filter(
                            WEBHOOK_DELIVERIES.c.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED])
                        )
                        .label("next_attempt_at"),
                        func.max(WEBHOOK_DELIVERIES.c.delivered_at).label("last_success_at"),
                        func.count().filter(WEBHOOK_DELIVERIES.c.error.is_not(None)).label("errors"),
                    )
                    .select_from(WEBHOOK_DELIVERIES)
                    .join(WEBHOOK_ENDPOINTS, WEBHOOK_ENDPOINTS.c.id == WEBHOOK_DELIVERIES.c.endpoint_id)
                    .join(SPACES, and_(*webhook_scope)),
                    execution_options=self.options,
                )
            ).one()
            notification = (
                await _execute(
                    session,
                    select(
                        func.count()
                        .filter(NOTIFICATIONS.c.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED]))
                        .label("queued"),
                        func.count().filter(NOTIFICATIONS.c.status == DeliveryStatus.FAILED).label("failed"),
                        func.min(NOTIFICATIONS.c.scheduled_at)
                        .filter(NOTIFICATIONS.c.status.in_([DeliveryStatus.PENDING, DeliveryStatus.FAILED]))
                        .label("next_attempt_at"),
                        func.max(NOTIFICATIONS.c.sent_at).label("last_success_at"),
                        func.count().filter(NOTIFICATIONS.c.error.is_not(None)).label("errors"),
                    )
                    .select_from(NOTIFICATIONS)
                    .join(NOTIFICATION_RULES, NOTIFICATION_RULES.c.id == NOTIFICATIONS.c.rule_id)
                    .join(SPACES, and_(*notification_scope)),
                    execution_options=self.options,
                )
            ).one()
        return MetricsSnapshot(
            cursor_lag,
            {"webhooks": int(webhook.queued), "notifications": int(notification.queued)},
            cursor_updated_at,
            {"webhooks": int(webhook.failed), "notifications": int(notification.failed)},
            {"webhooks": webhook.next_attempt_at, "notifications": notification.next_attempt_at},
            {"webhooks": webhook.last_success_at, "notifications": notification.last_success_at},
            {"webhooks": bool(webhook.errors), "notifications": bool(notification.errors)},
        )

    @asynccontextmanager
    async def listen(self, channel: str) -> AsyncIterator[asyncio.Event | None]:
        """LISTEN на отдельном соединении; `None` — уведомлений нет, вызывающий работает опросом.

        Подписка проверяется пробным NOTIFY с другого соединения: через PgBouncer в режиме
        транзакций LISTEN «проходит», но уведомления не доходят (R2-D21). Тогда соединение
        сразу возвращается в пул, а в лог пишется, что диспетчер работает в режиме опроса.
        """
        engine = self.sessionmaker.kw.get("bind")
        if engine is None:
            yield None
            return
        signal = asyncio.Event()

        def notified(*_: Any) -> None:
            signal.set()

        conn: Any = None
        driver: Any = None
        reason = "драйвер не поддерживает LISTEN"
        try:
            conn = await engine.connect()
            raw = await conn.get_raw_connection()
            candidate = raw.driver_connection
            if candidate is not None and hasattr(candidate, "add_listener"):
                if await self._notifications_arrive(engine, candidate):
                    await candidate.add_listener(channel, notified)
                    driver = candidate
                else:
                    reason = "пробное уведомление не дошло (PgBouncer в режиме транзакций?)"
        except Exception as exc:
            reason = describe_error(exc)
        if driver is None:
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.close()
            _logger.info("LISTEN недоступен: %s; диспетчер работает в режиме опроса", reason)
            yield None
            return
        try:
            yield signal
        finally:
            with contextlib.suppress(Exception):
                await driver.remove_listener(channel, notified)
            await conn.close()

    @staticmethod
    async def _notifications_arrive(engine: Any, driver: Any) -> bool:
        """Доходит ли до этого соединения NOTIFY, отправленный с другого соединения пула."""
        probe = f"ih_listen_probe_{uuid4().hex}"
        arrived = asyncio.Event()

        def got(*_: Any) -> None:
            arrived.set()

        await driver.add_listener(probe, got)
        try:
            async with engine.begin() as other:
                await other.execute(text("SELECT pg_notify(:channel, '')"), {"channel": probe})
            try:
                await asyncio.wait_for(arrived.wait(), timeout=LISTEN_PROBE_TIMEOUT)
            except TimeoutError:
                return False
            return True
        finally:
            with contextlib.suppress(Exception):
                await driver.remove_listener(probe, got)

    async def ensure_space(
        self,
        slug: str,
        title: str | None = None,
        space_id: UUID | None = None,
        *,
        timezone: str = "UTC",
    ) -> SpaceRef:
        stmt = (
            insert(SpaceRecord)
            .values(id=space_id or new_id(), slug=slug, title=title or slug, timezone=timezone)
            .on_conflict_do_nothing(index_elements=[SpaceRecord.slug])
        )
        async with self._own() as session:
            await _execute(session, stmt, execution_options=self.options)
        found = await self.get_space(slug)
        if found is None:  # pragma: no cover - вставка или существующая строка гарантированы
            raise RuntimeError(f"пространство {slug} не создано")
        if space_id is not None and found.id != space_id:
            raise SpaceMismatch(f"пространство {slug!r} уже существует с другим id")
        return found


def _normalization_collisions(
    updates: Sequence[tuple[UUID, str]], others: Sequence[tuple[UUID, str]]
) -> list[list[UUID]]:
    """Группы id, которые после перенормализации получили бы один ref (IMP-08)."""
    groups: dict[str, list[UUID]] = {}
    for identity_id, ref in [*others, *updates]:
        groups.setdefault(ref, []).append(identity_id)
    return [sorted(ids) for _ref, ids in sorted(groups.items()) if len(ids) > 1]


def _rollup_row(row: Any) -> RollupRow:
    return RollupRow(
        RollupKey(
            row["space_id"],
            row["service"],
            row["metric"],
            tuple(sorted(row["dims"].items())),
            row["bucket_start"],
            BucketSize(row["bucket_size"]),
        ),
        float(row["value"]),
    )
