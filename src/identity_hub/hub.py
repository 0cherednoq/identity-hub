"""Точка входа: IdentityHub и пространства (ТЗ §5.1, §5.5, §11)."""

from __future__ import annotations

import warnings
import weakref
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self, overload
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from identity_hub._space import SpaceBase, logger
from identity_hub.acceptance import AcceptanceWorker
from identity_hub.admin_audit import AdminAuditMixin
from identity_hub.api.admin import Admin
from identity_hub.api.analytics import Analytics
from identity_hub.api.auth import Auth
from identity_hub.api.data import IdentityData
from identity_hub.api.fields import Fields
from identity_hub.api.identities import Identities
from identity_hub.api.imports import Imports
from identity_hub.api.links import IdentityLinks
from identity_hub.api.maintenance import SpaceMaintenance
from identity_hub.api.pools import Pools
from identity_hub.api.proxies import Proxies
from identity_hub.api.secrets import Secrets
from identity_hub.api.sync import Sync
from identity_hub.api.verifications import Verifications
from identity_hub.auth import LoginMixin
from identity_hub.clock import Clock, SystemClock
from identity_hub.dispatch.dispatcher import Dispatcher
from identity_hub.dispatch.notifications import NotificationDispatcher, TelegramTransport
from identity_hub.dispatch.webhooks import WebhookDispatcher, WebhookPolicy
from identity_hub.doctor import Doctor
from identity_hub.errors import (
    AlreadyExists,
    Blocker,
    NotFound,
    OperationNotAllowed,
    SchemaIncompatible,
    ServiceTemplateUnavailable,
    SpaceMismatch,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import EventDraft
from identity_hub.field_totals import FieldTotals
from identity_hub.heartbeat import HeartbeatBatcher
from identity_hub.identities import IdentitiesMixin
from identity_hub.identity_data import IdentityDataMixin
from identity_hub.importing import ImportingMixin, ImportRunner
from identity_hub.links import LinksMixin
from identity_hub.logging import LeaseLogPolicy, LeaseLogSink
from identity_hub.maintenance import Maintenance, MaintenanceSchedule
from identity_hub.metrics import (
    CompositeMetrics,
    MetricsHook,
    MetricsReporter,
    NullMetrics,
    RollupMetricsBuffer,
)
from identity_hub.pool import PoolsMixin
from identity_hub.protocols import TCreds, TSession
from identity_hub.provider_worker import ProviderOperationsWorker
from identity_hub.proxies import ProxiesMixin, ProxyHealthPolicy
from identity_hub.proxy_recovery import ProxyRecovery
from identity_hub.read.access import AccessMixin
from identity_hub.read.admin_state import AdminStateMixin
from identity_hub.read.analytics import AnalyticsMixin
from identity_hub.read.background import BackgroundSnapshot
from identity_hub.read.cards import CardsMixin
from identity_hub.read.deliveries import DeliveriesReadMixin
from identity_hub.read.events import EventsReadMixin
from identity_hub.read.human_queue import HumanQueueMixin
from identity_hub.read.leases import LeasesMixin
from identity_hub.read.overview import OverviewMixin
from identity_hub.read.proxies import ProxyReadMixin
from identity_hub.read.search import SearchMixin
from identity_hub.read.services import ServiceDescriptor
from identity_hub.revalidation import RevalidationMixin
from identity_hub.rollups import StatsRollups
from identity_hub.secrets_admin import CredentialsMixin, SecretsAdminMixin, SessionRevokeMixin
from identity_hub.service import Service
from identity_hub.service_definitions import (
    RuntimeServiceDefinition,
    ServiceDefinitions,
    ServiceTemplate,
    validate_template,
)
from identity_hub.service_views import ServiceViews
from identity_hub.snapshots import StateSnapshots
from identity_hub.state import StateMixin
from identity_hub.store.base import ServiceRow, SpaceRef, Store
from identity_hub.sync import SyncMixin
from identity_hub.verifications import RequirementsMixin, VerificationsMixin
from identity_hub.workers import Workers

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from identity_hub.lease import Lease
    from identity_hub.postgres.read_schema import ReadSchema
    from identity_hub.proxy_rules import SavedProxyRules
    from identity_hub.read.overview import SpaceInfo, SpacesMatrix

__all__ = ["IdentityHub", "Retention", "SpaceBase", "SpaceHandle", "Spaces"]

# длина `ih_spaces.title`
_MAX_SPACE_TITLE = 200


@dataclass(frozen=True)
class Retention:
    """Сроки хранения журналов (ТЗ §8.9, D-004)."""

    events: timedelta = timedelta(days=180)
    lease_history: timedelta = timedelta(days=90)
    lease_logs: timedelta = timedelta(days=30)
    deliveries: timedelta = timedelta(days=30)
    operation_keys: timedelta = timedelta(days=7)
    import_runs: timedelta = timedelta(days=90)
    provider_operations: timedelta = timedelta(days=30)
    rollup_minutes: timedelta = timedelta(hours=48)
    rollup_hours: timedelta = timedelta(days=90)
    rollup_days: timedelta = timedelta(days=730)
    state_snapshots: timedelta = timedelta(days=365)
    metric_batches: timedelta = timedelta(days=7)  # квитанции записи метрик (защита от повтора пачки)
    closed_challenges: timedelta = timedelta(days=30)  # закрытые вопросы платформы
    field_changes: timedelta = timedelta(days=365)  # журнал полей; последняя строка поля остаётся
    field_hours: timedelta = timedelta(days=730)  # приросты полей по часам
    field_samples: timedelta = timedelta(days=730)  # срезы остатков полей на начало часа


class IdentityHub:
    """Один на приложение (Dishka `Scope.APP`): хранилище, реестр сервисов."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        secrets: object = None,
        services: Iterable[Service[Any, Any]] = (),
        *,
        service_templates: Iterable[ServiceTemplate] = (),
        admin_base_url: str | None = None,
        retention: Retention | None = None,
        db_schema: str | None = None,
        clock: Clock | None = None,
        strict_events: bool | None = None,
        redact_refs_in_events: bool = False,
        store: Store | None = None,
        proxy_health: ProxyHealthPolicy | None = None,
        lease_logs: LeaseLogPolicy | None = None,
        webhooks: WebhookPolicy | None = None,
        webhook_dev_hosts: Iterable[str] = (),
        telegram_transport: TelegramTransport | None = None,
        maintenance: MaintenanceSchedule | None = None,
        metrics: MetricsHook | None = None,
        timezone: str = "UTC",
        migrate: str = "check",
        secret_storage: str | None = None,
    ) -> None:
        if migrate not in ("check", "auto", "off"):
            raise ValidationFailed("migrate: check, auto или off")
        if migrate == "auto" and store is not None:
            raise ValidationFailed("migrate='auto' работает только с PostgreSQL (sessionmaker), не со store")
        if secret_storage not in (None, "plaintext"):
            raise ValidationFailed(
                "шифрование удалено; уберите secret_storage и переведите базу на версии 1.x"
            )
        for option, value in (
            ("secrets", secrets),
            ("secret_storage", secret_storage),
            ("strict_events", strict_events),
        ):
            if value is not None:
                warnings.warn(f"{option} устарел; уберите этот параметр", DeprecationWarning, stacklevel=2)
        self._migrate = migrate
        if store is None:
            if sessionmaker is None:
                raise ValidationFailed("нужен sessionmaker (PostgreSQL) или store")
            from identity_hub.postgres.store import PgStore

            store = PgStore(sessionmaker, db_schema=db_schema)
        self._store = store
        self._heartbeats = HeartbeatBatcher(store)  # пакетный heartbeat аренд процесса (IMP-02, D-211)
        # живые аренды этого процесса по lease_id: отзыв будит их heartbeat сразу (D-213)
        self._live_leases: weakref.WeakValueDictionary[UUID, Lease[Any, Any]] = weakref.WeakValueDictionary()
        self.admin_base_url = admin_base_url.rstrip("/") if admin_base_url else None
        self.retention = retention or Retention()
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValidationFailed(f"unknown IANA timezone: {timezone}") from exc
        self.timezone = timezone
        # MemoryStore без своих часов принимает часы хаба, разные часы — ValidationFailed (R2-P21)
        self.clock: Clock = store.bind_clock(clock) or SystemClock()
        self.proxy_health = proxy_health or ProxyHealthPolicy()
        # sink ih_lease_logs (FR-12.2): подключить `logging.getLogger().addHandler(hub.lease_log_sink)`
        self.lease_log_sink = LeaseLogSink(lease_logs)
        self.dispatcher = Dispatcher(self)
        self.webhook_dev_hosts = frozenset(webhook_dev_hosts)
        self._webhook_dispatcher = WebhookDispatcher(self, webhooks)
        self.dispatcher.add_consumer("webhooks", self._webhook_dispatcher.handle_events)
        self.dispatcher.add_pump(self._webhook_dispatcher.deliver_due)
        self._owns_telegram_transport = telegram_transport is None
        if telegram_transport is None:
            from identity_hub import telegram_notify

            telegram_transport = telegram_notify.HttpTelegramTransport(
                timeout=self._webhook_dispatcher.policy.timeout
            )
        self._notification_dispatcher = NotificationDispatcher(
            self, telegram_transport, policy=self._webhook_dispatcher.policy
        )
        self.dispatcher.add_consumer("notifications", self._notification_dispatcher.handle_events)
        self.dispatcher.add_pump(self._notification_dispatcher.deliver_due)
        self._import_runner = ImportRunner(self)
        self._provider_worker = ProviderOperationsWorker(self)  # восстановление операций провайдера (D-223)
        self._acceptance = AcceptanceWorker(self)  # движок приёмки импорта (D-317)
        self.workers = Workers(self)  # фоновые работы: run_once(limit) (IMP-20, D-327)
        self.dispatcher.add_pump(self._import_runner.run_once)
        self.maintenance = Maintenance(self, maintenance)
        self.dispatcher.add_pump(self.maintenance.run_due)
        self.doctor = Doctor(self)
        self._metric_rollups = RollupMetricsBuffer(self)
        self.metrics: MetricsHook = CompositeMetrics(self._metric_rollups, metrics or NullMetrics())
        self.dispatcher.add_pump(self._metric_rollups.flush)
        self._metrics_reporter = MetricsReporter(self)
        self.dispatcher.add_pump(self._metrics_reporter.run_due)
        self._rollups = StatsRollups(self)
        self.dispatcher.add_consumer("stats-rollups", self._rollups.handle_events, include_internal=True)
        self.dispatcher.add_pump(self._rollups.run_due)
        self._state_snapshots = StateSnapshots(self)
        self.dispatcher.add_pump(self._state_snapshots.run_due)
        self._field_totals = FieldTotals(self)
        self.dispatcher.add_pump(self._field_totals.run_due)
        self.events = self.dispatcher  # hub.events.subscribe(name, fn, types=...) — ТЗ §11
        # external_ref и labels (телефон, email) не уходят в события и вебхуки (D-152)
        self.redact_refs_in_events = redact_refs_in_events
        self.db_schema = db_schema
        self._services: dict[str, Service[Any, Any]] = {}
        self._started = False
        for service in services:
            self.register_service(service)
        self._static_service_names = frozenset(self._services)
        self._service_templates: dict[str, ServiceTemplate] = {}
        for template in service_templates:
            self.register_service_template(template)
        self._runtime_service_revisions: dict[str, int] = {}
        self._proxy_rules_cache: dict[str, tuple[float, SavedProxyRules]] = {}
        self.service_definitions = ServiceDefinitions(self)
        self.views = ServiceViews(self)  # сохранённые виды списка аккаунтов (D-386)
        self._spaces: dict[str, SpaceRef] = {}
        self._lease_losses: Counter[tuple[str, str]] = Counter()
        self._closed = False
        # когда пул последний раз сообщал proxy.pool.exhausted (монотонные часы, R1-12)
        self._proxy_exhausted_at: dict[tuple[str, str, str], float] = {}
        self._proxy_recovery = ProxyRecovery(self)

    # --------------------------------------------------------- сервисы

    def register_service(self, service: Service[Any, Any]) -> None:
        if service.name in self._services and self._services[service.name] is not service:
            raise ValidationFailed(f"сервис {service.name} уже зарегистрирован")
        self._services[service.name] = service
        if hasattr(self, "_static_service_names"):
            self._static_service_names = self._static_service_names | {service.name}

    def register_service_template(self, template: ServiceTemplate) -> None:
        """Register application code used to materialize durable runtime definitions."""
        if self._started:
            raise ValidationFailed("service templates are frozen after IdentityHub.start()")
        validate_template(template)
        existing = self._service_templates.get(template.name)
        if existing is not None and existing is not template:
            raise ValidationFailed(f"service template {template.name} is already registered")
        self._service_templates[template.name] = template

    def _service_template(self, name: str) -> ServiceTemplate:
        try:
            return self._service_templates[name]
        except KeyError:
            raise ServiceTemplateUnavailable(name) from None

    def _build_runtime_service(self, definition: RuntimeServiceDefinition) -> Service[Any, Any]:
        template = self._service_template(definition.template)
        config = ServiceDefinitions._validated_config(template, definition.config)
        normalized = RuntimeServiceDefinition(
            definition.name,
            definition.title,
            definition.url,
            definition.template,
            config,
            definition.enabled,
            definition.revision,
            definition.created_at,
            definition.updated_at,
        )
        try:
            service = template.build(normalized)
        except ValidationFailed:
            raise
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                f"service template {definition.template} could not build {definition.name}"
            ) from exc
        if not isinstance(service, Service):
            raise ValidationFailed(f"service template {definition.template} did not return Service")
        if (service.name, service.title, service.url) != (
            definition.name,
            definition.title,
            definition.url,
        ):
            raise ValidationFailed("runtime Service name, title and url must match its definition")
        return service

    def _cache_runtime_service(
        self, definition: RuntimeServiceDefinition, service: Service[Any, Any]
    ) -> None:
        self._services[definition.name] = service
        self._runtime_service_revisions[definition.name] = definition.revision

    def _drop_runtime_service(self, name: str) -> None:
        self._runtime_service_revisions.pop(name, None)
        if name not in self._static_service_names:
            self._services.pop(name, None)

    async def resolve_service(self, name: str | Service[Any, Any]) -> Service[Any, Any]:
        """Resolve a static service or refresh a runtime service by durable revision."""
        key = name.name if isinstance(name, Service) else name
        return await self._resolve_service(key)

    async def _resolve_service(self, key: str, *, include_disabled: bool = False) -> Service[Any, Any]:
        if key in self._static_service_names:
            return self._services[key]
        row = await self._store.get_service_definition(key)
        if row is None:
            raise NotFound("service", key)
        if not row.enabled:
            self._drop_runtime_service(key)
            if include_disabled:
                return self._build_runtime_service(RuntimeServiceDefinition.from_row(row))
            raise OperationNotAllowed(
                "service", [Blocker("disabled", "runtime service definition is disabled")]
            )
        cached = self._services.get(key)
        if cached is not None and self._runtime_service_revisions.get(key) == row.revision:
            return cached
        definition = RuntimeServiceDefinition.from_row(row)
        service = self._build_runtime_service(definition)
        self._cache_runtime_service(definition, service)
        return service

    async def _active_services(self) -> tuple[Service[Any, Any], ...]:
        """Resolve every enabled service, including runtime definitions not cached locally yet."""
        resolved = [self._services[name] for name in sorted(self._static_service_names)]
        definitions = await self._store.list_service_definitions(enabled=True)
        for definition in definitions:
            resolved.append(await self.resolve_service(definition.name))
        return tuple(resolved)

    @overload
    def service(self, name: Service[TCreds, TSession]) -> Service[TCreds, TSession]: ...

    @overload
    def service(self, name: str) -> Service[Any, Any]: ...

    def service(self, name: str | Service[Any, Any]) -> Service[Any, Any]:
        key = name.name if isinstance(name, Service) else name
        try:
            return self._services[key]
        except KeyError:
            raise NotFound("service", key) from None

    @cached_property
    def read(self) -> ReadSchema:
        """Публичная read-схема Core (IMP-12): selectable без секретов для join и `among=`.

        Таблицы получают схему `db_schema` хаба явно; запросы приложения выполняйте как обычно.
        """
        from identity_hub.postgres.read_schema import ReadSchema

        return ReadSchema(self.db_schema)

    @property
    def services(self) -> tuple[Service[Any, Any], ...]:
        return tuple(self._services.values())

    @property
    def sessionmaker(self) -> async_sessionmaker[AsyncSession] | None:
        """Фабрика сессий PostgreSQL, на которой работает хаб; `None` для другого хранилища.

        Нужна, чтобы открыть свою транзакцию и передать её в `space.using(session)`.
        """
        maker: async_sessionmaker[AsyncSession] | None = getattr(self._store, "sessionmaker", None)
        return maker

    @property
    def webhook_policy(self) -> WebhookPolicy:
        """Политика повторов и таймаутов доставки вебхуков и уведомлений."""
        return self._webhook_dispatcher.policy

    async def start(self) -> None:
        """Проверить ревизию схемы и синхронизировать реестр сервисов (FR-1.3, IMP-15).

        Схема БД должна быть одной из ревизий, с которыми работает код (`SCHEMA_COMPATIBLE`):
        иначе `SchemaIncompatible` (без URL и SQL) с указанием, что делать.

        Режим задаёт `IdentityHub(migrate=...)`. `"check"` (по умолчанию) — только сверка,
        миграции применяет `identity-hub migrate`. `"auto"` — сначала применить миграции (под
        той же блокировкой, что у команды: одновременные старты ждут друг друга), затем сверить;
        для разработки и одиночного процесса. `"off"` — без сверки.
        """
        if self._migrate == "auto":
            from identity_hub.postgres.migrate import migrate

            maker = self.sessionmaker
            engine = maker.kw.get("bind") if maker is not None else None
            if engine is None:
                raise ValidationFailed("migrate='auto': у sessionmaker нет привязанного engine")
            await migrate(engine, db_schema=self.db_schema)
        if self._migrate != "off":
            expected, actual = await self._store.schema_revisions()
            if len(actual) != 1 or actual[0] not in self._store.compatible_revisions(expected):
                raise SchemaIncompatible(expected, ", ".join(actual) or None)
        await self._store.sync_services(
            [
                ServiceRow(
                    s.name,
                    s.title,
                    s.url,
                    tuple(tier.factors for tier in s.tiers),
                )
                for s in self._services.values()
            ]
        )
        self._started = True

    async def flush_metrics(self) -> int:
        """Записать накопленные метрики в rollups; возвращает число записанных значений.

        В процессе с диспетчером это делает он сам. Воркеру без диспетчера стоит вызывать метод
        периодически, иначе телеметрия остаётся в памяти (с пределом) и теряется при остановке.
        """
        total = 0
        for _ in range(self._metric_rollups.max_retries + 1):
            written = await self._metric_rollups.flush()
            total += written
            if not self._metric_rollups._retries:
                break
        return total

    async def aclose(self) -> None:
        """Штатно завершить работу хаба: сбросить буферы и закрыть созданный хабом HTTP-клиент.

        Записывает накопленные метрики и события `worker.leases_lost`, закрывает транспорт
        Telegram, если его создал хаб. Повторный вызов безопасен. Сессии БД и диспетчер,
        запущенный через `dispatcher.running()`, закрывает вызывающий.
        """
        for label, step in (("метрики", self.flush_metrics), ("потери аренд", self.flush_lease_losses)):
            try:
                await step()
            except Exception as exc:
                logger.warning("закрытие хаба: %s не записаны: %s", label, describe_error(exc))
        if self._owns_telegram_transport and not self._closed:
            close = getattr(self._notification_dispatcher.transport, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception as exc:
                    logger.warning("закрытие хаба: транспорт Telegram не закрыт: %s", describe_error(exc))
        self._closed = True

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    # --------------------------------------------------------- пространства

    def space(
        self, slug: str, title: str | None = None, *, space_id: UUID | None = None, create: bool = False
    ) -> SpaceHandle:
        """Пространство по slug. Обращения к БД нет до первой операции.

        Несуществующее пространство при первой операции даёт `NotFound`: опечатка в slug не создаёт
        пустое пространство (R1-07). `create=True` — создать его при первой операции, если его нет;
        явное создание — `hub.spaces.create(slug, title)` или `hub.spaces.ensure(slug, title)`.
        """
        return SpaceHandle(self, slug, title=title, space_id=space_id, create=create)

    @property
    def spaces(self) -> Spaces:
        """Создание и поиск пространств: `create`, `ensure`, `get`."""
        return Spaces(self)

    async def get_space(self, slug: str) -> SpaceHandle | None:
        """Вернуть существующее пространство, не создавая новое."""
        ref = self._spaces.get(slug)
        if ref is None:
            ref = await self._store.get_space(slug)
            if ref is None:
                return None
            self._spaces[slug] = ref
        return SpaceHandle(self, ref.slug, title=ref.title, space_id=ref.id)

    async def list_spaces(self, allowed_spaces: Collection[str] | None = None) -> tuple[SpaceInfo, ...]:
        """List safe space references, applying an optional authorization scope first."""
        from identity_hub.read.overview import list_spaces

        return await list_spaces(self, allowed_spaces)

    async def spaces_matrix(
        self,
        allowed_spaces: Collection[str] | None = None,
        *,
        service: str | None = None,
        literal_scope: bool = False,
    ) -> SpacesMatrix:
        """Return current overview rows for authorized spaces."""
        from identity_hub.read.overview import spaces_matrix

        return await spaces_matrix(self, allowed_spaces, service=service, literal_scope=literal_scope)

    async def service_catalog(
        self, allowed_spaces: Collection[str] | None = None
    ) -> tuple[ServiceDescriptor, ...]:
        """Return deterministic declarations and counts for authorized spaces."""
        from identity_hub.read.services import service_catalog

        return await service_catalog(self, allowed_spaces)

    async def background_snapshot(
        self, allowed_spaces: Collection[str] | None = None, *, literal_scope: bool = False
    ) -> BackgroundSnapshot:
        from identity_hub.read.background import background_snapshot

        return await background_snapshot(self, allowed_spaces, literal_scope=literal_scope)

    # --------------------------------------------------------- агрегаты событий

    def _record_lease_loss(self, space_slug: str, holder: str) -> None:
        self._lease_losses[(space_slug, holder)] += 1

    async def flush_lease_losses(self) -> int:
        """`worker.leases_lost`: одно событие на воркера за период (D-119). Возвращает число событий."""
        losses, self._lease_losses = self._lease_losses, Counter()
        for (slug, holder), count in losses.items():
            space = self.space(slug)
            async with space._tx(own=True) as tx:
                await space._emit(
                    tx,
                    EventDraft("worker.leases_lost", actor=holder, data={"holder": holder, "count": count}),
                )
        return len(losses)

    async def _space_ref(
        self, slug: str, title: str | None, space_id: UUID | None, *, create: bool = False
    ) -> SpaceRef:
        ref = self._spaces.get(slug)
        if ref is None:
            if create:
                ref = await self._store.ensure_space(slug, title, space_id, timezone=self.timezone)
            else:
                ref = await self._store.get_space(slug)
                if ref is None:
                    raise NotFound("space", slug)
                if space_id is not None and ref.id != space_id:
                    raise SpaceMismatch(f"пространство {slug!r} существует с другим id")
            self._spaces[slug] = ref
        return ref


class Spaces:
    """`hub.spaces`: явное создание и поиск пространств (R1-07)."""

    def __init__(self, hub: IdentityHub) -> None:
        self._hub = hub

    async def get(self, slug: str) -> SpaceHandle:
        """Существующее пространство; нет — `NotFound`."""
        space = self._hub.space(slug)
        await space.ref()
        return space

    async def ensure(self, slug: str, title: str | None = None) -> SpaceHandle:
        """Пространство, созданное при необходимости; у существующего название не меняется."""
        space = self._hub.space(slug, title, create=True)
        await space.ref()
        return space

    async def create(self, slug: str, title: str | None = None) -> SpaceHandle:
        """Новое пространство; уже есть — `AlreadyExists`."""
        if self._hub._spaces.get(slug) is not None or await self._hub._store.get_space(slug) is not None:
            raise AlreadyExists("space", slug)
        return await self.ensure(slug, title)

    async def update(
        self,
        slug: str,
        *,
        title: str | None = None,
        timezone: str | None = None,
        actor: str,
        reason: str | None = None,
    ) -> SpaceHandle:
        """Переименовать пространство и сменить его часовой пояс; `None` — оставить как есть.

        Slug не меняется. Пояс — имя IANA (`Europe/Moscow`). Изменение пишет событие
        `space.updated` с автором; без изменений событие не пишется. Нет пространства — `NotFound`.
        """
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationFailed("spaces.update требует автора")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValidationFailed("reason: непустая строка или None")
        if title is not None:
            if not isinstance(title, str) or not title.strip():
                raise ValidationFailed("title: непустая строка")
            title = title.strip()
            if len(title) > _MAX_SPACE_TITLE:
                raise ValidationFailed(f"title: не длиннее {_MAX_SPACE_TITLE} символов")
        if timezone is not None:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
                raise ValidationFailed(f"unknown IANA timezone: {timezone}") from exc
        space = self._hub.space(slug)
        async with space._tx(own=True) as tx:
            before, after = await tx.update_space(title=title, timezone=timezone)
            changed = [
                name for name in ("title", "timezone") if getattr(before, name) != getattr(after, name)
            ]
            if changed:
                await space._emit(
                    tx,
                    EventDraft(
                        "space.updated",
                        actor=actor.strip(),
                        data={
                            "changed_fields": changed,
                            "title": after.title,
                            "timezone": after.timezone,
                            "previous": {name: getattr(before, name) for name in changed},
                            **({"reason": reason.strip()} if reason is not None else {}),
                        },
                    ),
                )
        self._hub._spaces[slug] = after
        return self._hub.space(slug, after.title, space_id=after.id)


class SpaceHandle(
    AdminStateMixin,
    AnalyticsMixin,
    AdminAuditMixin,
    CardsMixin,
    AccessMixin,
    DeliveriesReadMixin,
    EventsReadMixin,
    HumanQueueMixin,
    LeasesMixin,
    OverviewMixin,
    ProxyReadMixin,
    IdentitiesMixin,
    IdentityDataMixin,
    ImportingMixin,
    LinksMixin,
    LoginMixin,
    PoolsMixin,
    ProxiesMixin,
    RequirementsMixin,
    RevalidationMixin,
    SearchMixin,
    SecretsAdminMixin,
    CredentialsMixin,
    SessionRevokeMixin,
    StateMixin,
    SyncMixin,
    VerificationsMixin,
):
    """Пространство (ТЗ §5.1). `.using(session)` — работа в общей транзакции пользователя.

    Операции разложены по миксинам: регионы — `state.StateMixin`, далее по задачам плана.
    """

    @cached_property
    def imports(self) -> Imports:
        """Импорт identity пачками с отчётом (IMP-23)."""
        return Imports(self)

    @cached_property
    def secrets(self) -> Secrets:
        """Секреты identity вне аренды: метаданные, замена, раскрытие с аудитом (IMP-23)."""
        return Secrets(self)

    @cached_property
    def proxies(self) -> Proxies:
        """Прокси пространства по группам (IMP-23)."""
        return Proxies(self)

    @cached_property
    def pools(self) -> Pools:
        """Пулы аренды: объявление и отзыв аренды (IMP-23)."""
        return Pools(self)

    @cached_property
    def identities(self) -> Identities:
        """Identity пространства: чтение, создание, изменение (IMP-23)."""
        return Identities(self)

    @cached_property
    def auth(self) -> Auth:
        """Вход через Authenticator сервиса и ответ на challenge (IMP-23)."""
        return Auth(self)

    @cached_property
    def sync(self) -> Sync:
        """Сверка регионов identity с платформой через пробы (IMP-23)."""
        return Sync(self)

    @cached_property
    def links(self) -> IdentityLinks:
        """Связи между identity пространства (IMP-23)."""
        return IdentityLinks(self)

    @cached_property
    def data(self) -> IdentityData:
        """Версионируемые данные приложения по неймспейсам identity (IMP-23)."""
        return IdentityData(self)

    @cached_property
    def fields(self) -> Fields:
        """Каталог полей сервиса."""
        return Fields(self)

    @cached_property
    def verifications(self) -> Verifications:
        """Статус факторов, решение человека и требования платформы (IMP-23)."""
        return Verifications(self)

    @cached_property
    def admin(self) -> Admin:
        """Read-модели админки и аудит её действий (IMP-23)."""
        return Admin(self)

    @cached_property
    def analytics(self) -> Analytics:
        """Аналитические отчёты из rollups и снимков состояния (IMP-23)."""
        return Analytics(self)

    @cached_property
    def maintenance(self) -> SpaceMaintenance:
        """Операции обслуживания: истечение challenge и верификаций, переиндексация (IMP-23)."""
        return SpaceMaintenance(self)
