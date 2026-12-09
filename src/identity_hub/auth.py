"""Оркестрация входа через аутентификатор сервиса (ТЗ FR-5.4–5.6, FR-4.3, §3.3).

Вход выполняется только в явных точках — `space.auth.login/login_many` и `space.auth.answer_challenge`;
внутри обычной аренды библиотека вход не делает. Связанные аккаунты (почта для рекавери и т.п.)
берутся в аренду по запросу аутентификатора в порядке «зависимый → связанный».
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from pydantic import BaseModel

from identity_hub._ids import new_id
from identity_hub._space import SpaceBase, logger
from identity_hub.crypto import PlaintextPayload, associated_data
from identity_hub.domain.credentials import is_login_candidate
from identity_hub.domain.provider_operations import RetryPolicy, safe_error_code
from identity_hub.domain.redaction import sanitize_text
from identity_hub.domain.regions import Command, Observation, RegionDecision
from identity_hub.enums import AuthState, ChangeSource, LeaseUnavailableReason, Lifecycle, Standing
from identity_hub.errors import (
    Blocker,
    ConcurrentModification,
    IdentityHubError,
    LeaseOwnershipLost,
    LeaseUnavailable,
    NotFound,
    OperationNotAllowed,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import EventDraft
from identity_hub.lease import _CandidateBudget, acquire
from identity_hub.operation import apply_fault_effects
from identity_hub.protocols import (
    Authenticator,
    Blame,
    CredentialCandidate,
    Fault,
    LinkedIdentity,
    LoginChallenge,
    LoginContext,
    LoginFailure,
    ProbeResult,
)
from identity_hub.proxy_finalization import accepted as proxy_accepted
from identity_hub.proxy_finalization import finalize as finalize_proxy
from identity_hub.proxy_finalization import prepare as prepare_proxy
from identity_hub.proxy_finalization import projection_proof, with_assignment
from identity_hub.service import Service
from identity_hub.state import DEFAULT_SLOT, apply_region_change
from identity_hub.store.base import CandidateQuery, ChallengeRow, LoginRetryRow, ProviderClaim, StoreTx

if TYPE_CHECKING:
    from identity_hub.lease import Lease
    from identity_hub.pool import Pool

__all__ = [
    "LOGIN_POOL",
    "LoginMixin",
    "LoginOutcome",
    "LoginReport",
    "SessionAdoptionOutcome",
    "SessionAdoptionResult",
    "SessionVerificationOutcome",
    "SessionVerificationResult",
]

LOGIN_POOL = "identity-hub:login"
LOGIN_AUTH_STATES = frozenset({AuthState.NO_SESSION, AuthState.SESSION_INVALID})
ALL_LIFECYCLES = frozenset({Lifecycle.PROVISIONING, Lifecycle.READY})
LOGIN_STANDING = frozenset({Standing.GOOD, Standing.LIMITED, Standing.APPEALING})
LOGIN_ABANDONED_GRACE = timedelta(seconds=60)
"""Запас сверх `Service.login_timeout`, после которого `logging_in` без аренды считается брошенным."""
LOGIN_RETRY_BASE_SECONDS = 30
LOGIN_RETRY_MAX_SECONDS = 600


class LoginOutcome(StrEnum):
    """Исход одной попытки входа; значения совпадают со строками до IMP-23."""

    SUCCEEDED = "succeeded"
    CHALLENGED = "challenged"  # платформа ждёт ответа человека — см. `answer_challenge`
    FAILED = "failed"


class SessionVerificationOutcome(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    CHALLENGED = "challenged"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SessionVerificationResult:
    identity_id: UUID
    slot: str
    outcome: SessionVerificationOutcome
    state: AuthState
    code: str | None = None
    retryable: bool = False


class SessionAdoptionOutcome(StrEnum):
    ADOPTED = "adopted"
    INVALID = "invalid"
    CHALLENGED = "challenged"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SessionAdoptionResult:
    identity_id: UUID
    source_slot: str
    active_slot: str
    outcome: SessionAdoptionOutcome
    auth: AuthState
    lifecycle: Lifecycle
    code: str | None = None
    retryable: bool = False


@dataclass
class LoginReport:
    succeeded: list[UUID] = field(default_factory=list)
    challenged: list[UUID] = field(default_factory=list)
    failed: dict[UUID, str] = field(default_factory=dict)
    # identity → операция провайдера попытки (D-222): незавершённые видны в admin.provider_operations
    operations: dict[UUID, UUID] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CredentialMark:
    kind: str
    name: str
    rejected: bool
    code: str | None = None


@dataclass(frozen=True, slots=True)
class _SessionProbeCall:
    claim: ProviderClaim
    result: ProbeResult | None = None
    error_code: str | None = None


class _LinkedIdentity:
    def __init__(self, lease: Lease) -> None:
        self._lease = lease

    @property
    def identity_id(self) -> UUID:
        return self._lease.identity_id

    @property
    def external_ref(self) -> str:
        return self._lease.identity.external_ref

    async def credentials(self, *, schema: type[BaseModel] | None = None) -> BaseModel | None:
        return await self.credential(schema=schema)

    async def credential(
        self,
        kind: str = "default",
        name: str = "default",
        *,
        schema: type[BaseModel] | None = None,
    ) -> BaseModel | None:
        return await self._lease.credential(kind, name, schema=schema)

    async def active_credential(
        self, kind: str = "default", *, schema: type[BaseModel] | None = None
    ) -> CredentialCandidate[BaseModel] | None:
        return await self._lease.active_credential(kind, schema=schema)

    async def session(
        self, slot: str = DEFAULT_SLOT, *, schema: type[BaseModel] | None = None
    ) -> BaseModel | None:
        return await self._lease.session(slot, schema=schema)


@dataclass(frozen=True, slots=True)
class _LoginCredentials:
    versions: dict[tuple[str, str], tuple[UUID, int]]
    candidates: dict[str, int]


async def _login_credentials(tx: StoreTx, identity_id: UUID) -> _LoginCredentials:
    rows = await tx.list_credentials(identity_id)
    now = await tx.now()
    return _LoginCredentials(
        {(row.kind, row.name): (row.id, row.login_version) for row in rows},
        {
            str(row.id): row.login_version
            for row in rows
            if is_login_candidate(row.lifecycle, row.expires_at, row.last_rejected_at, now)
        },
    )


async def _schedule_login_retry(
    tx: StoreTx, identity_id: UUID, candidates: dict[str, int], *, retryable: bool
) -> None:
    if not retryable:
        await tx.save_login_retry(identity_id, LoginRetryRow(None, 0, candidates))
        return
    previous = await tx.get_login_retry(identity_id)
    failures = 1
    if previous is not None and all(
        previous.credentials.get(key) == value for key, value in candidates.items()
    ):
        failures += previous.failures
    base = LOGIN_RETRY_BASE_SECONDS * 2 ** min(failures - 1, 5)
    delay = min(LOGIN_RETRY_MAX_SECONDS, base * (1 + random.random() * 0.2))
    retry_at = await tx.now() + timedelta(seconds=delay)
    await tx.save_login_retry(identity_id, LoginRetryRow(retry_at, failures, candidates))


class _LoginContext:
    def __init__(
        self,
        space: LoginMixin,
        lease: Lease,
        answer: str | None,
        context: Mapping[str, Any] | None,
        *,
        requested_credential: tuple[str, str] | None = None,
    ) -> None:
        self._space = space
        self._lease = lease
        self._answer = answer
        self._context = context
        self._requested_credential = requested_credential
        self._linked: dict[str, Lease] = {}
        self._credential_marks: list[_CredentialMark] = []
        self.attempt_id: UUID | None = None  # claim_id операции: ключ идемпотентности для платформы

    @property
    def identity_id(self) -> UUID:
        return self._lease.identity_id

    @property
    def requested_credential(self) -> tuple[str, str] | None:
        """Запись credentials (kind, name), которую просили проверить (`auth.login(credential=…)`),
        или `None` — аутентификатор выбирает сам (`active_credential`)."""
        return self._requested_credential

    @property
    def external_ref(self) -> str:
        return self._lease.identity.external_ref

    @property
    def proxy_url(self) -> str | None:
        return self._lease._proxy_url()

    @property
    def challenge_answer(self) -> str | None:
        return self._answer

    @property
    def challenge_context(self) -> Mapping[str, Any] | None:
        return self._context

    async def credentials(self, *, schema: type[BaseModel] | None = None) -> BaseModel | None:
        return await self.credential(schema=schema)

    async def credential(
        self,
        kind: str = "default",
        name: str = "default",
        *,
        schema: type[BaseModel] | None = None,
    ) -> BaseModel | None:
        return await self._lease.credential(kind, name, schema=schema)

    async def active_credential(
        self, kind: str = "default", *, schema: type[BaseModel] | None = None
    ) -> CredentialCandidate[BaseModel] | None:
        rejected = frozenset(
            mark.name for mark in self._credential_marks if mark.kind == kind and mark.rejected
        )
        return await self._lease._active_credential(kind, schema=schema, excluded=rejected)

    async def reject_credential(self, kind: str, *, name: str = "default", code: str) -> None:
        kind, name = self._lease.pool.service.credential_key(kind, name)
        checked = LoginFailure(code, credential=(kind, name))
        self._credential_marks.append(_CredentialMark(kind, name, True, checked.code))

    async def verify_credential(self, kind: str, *, name: str = "default") -> None:
        kind, name = self._lease.pool.service.credential_key(kind, name)
        self._credential_marks.append(_CredentialMark(kind, name, False))

    async def session(
        self, slot: str = DEFAULT_SLOT, *, schema: type[BaseModel] | None = None
    ) -> BaseModel | None:
        """Последняя сохранённая сессия слота, в том числе признанная недействительной: при повторном
        входе из неё берут параметры устройства и т.п. (R2-F27). Нет сессии — None."""
        model_schema = self._lease._session_schema(slot, schema)
        return await self._lease._stored_session(slot, valid_only=False, schema=model_schema)

    async def linked(self, role: str) -> LinkedIdentity | None:
        """Связанный аккаунт по роли, взятый в аренду (FR-4.3). Нет связи — None."""
        if role in self._linked:
            return _LinkedIdentity(self._linked[role])
        links = await self._space._links_of(self.identity_id)  # type: ignore[attr-defined]
        link = links.linked(role)
        if link is None:
            return None
        pool: Pool = self._space._pool(LOGIN_POOL, service=link.service, max_holders=1)  # type: ignore[attr-defined]
        query = CandidateQuery(
            service=link.service,
            standing=frozenset(Standing),
            needs_auth=False,
            among=[link.identity_id],
            lifecycles=ALL_LIFECYCLES,
            max_holders=pool.service.max_holders,
        )
        # занятый связанный аккаунт ждём не дольше остатка основной аренды (R2-F22)
        clock = self._space.hub.clock
        remaining = max(0.0, self._lease._deadline() - clock.monotonic())
        lease = await pool.acquire(query=query, wait=min(pool.timing.ttl.total_seconds(), remaining))
        lease._start(None)  # вход бывает долгим: связанная аренда тоже продлевается
        self._linked[role] = lease
        return _LinkedIdentity(lease)

    @property
    def lost(self) -> bool:
        """Основная или связанная аренда потеряна: heartbeat отменил задачу входа."""
        return self._lease._cancelled_by_us or any(lease._cancelled_by_us for lease in self._linked.values())

    async def close(self) -> None:
        linked, self._linked = self._linked, {}
        for lease in linked.values():
            try:  # сбой освобождения одной аренды не оставляет остальные до TTL
                await lease.release()
            except Exception as exc:
                logger.warning(
                    "не удалось освободить связанную аренду %s: %s", lease.lease_id, describe_error(exc)
                )


# вход повторяет человек или login_many: временная ошибка попытки — failed, без автоповтора
_NO_RETRY = RetryPolicy(max_attempts=1)


class LoginMixin(SpaceBase):
    async def _targeted_session_probe(
        self,
        lease: Lease,
        service: Service,
        slot: str,
        request_key: str | None = None,
    ) -> _SessionProbeCall:
        """Один auth probe выбранного slot под общими lease/provider-operation гарантиями."""
        sync: Any = self
        claim = await sync._claim_probe(lease, service, "probe:auth", request_key)
        if claim is None:
            raise LeaseUnavailable(
                f"проверка session {lease.identity_id}/{slot} уже выполняется",
                reason=LeaseUnavailableReason.BUSY,
            )
        probes = service.probes
        method: Any = getattr(probes, "auth", None) if probes is not None else None
        if method is None:  # до lease это уже проверяет preflight; защита внутреннего вызова
            raise ValidationFailed(f"у сервиса {service.name} нет auth probe")
        from identity_hub.sync import _ProbeContext

        try:
            async with lease.operation("probe"):
                async with asyncio.timeout(service.probe_timeout.total_seconds()):
                    result: ProbeResult | None = await method(_ProbeContext(lease, slot))
        except (LeaseOwnershipLost, asyncio.CancelledError):
            raise
        except Exception as exc:
            error_code = "probe_timeout" if isinstance(exc, TimeoutError) else safe_error_code(exc)
            await sync._finish_probe(lease, claim, "failed", error_code=error_code)
            return _SessionProbeCall(claim, error_code=error_code)
        return _SessionProbeCall(claim, result=result)

    async def _verify_session(
        self,
        identity_id: UUID,
        slot: str,
        *,
        actor: str,
    ) -> SessionVerificationResult:
        """Проверить slot без adoption; invalid `default` переводит глобальный auth в invalid."""
        service, current_auth, early = await self._verify_session_preflight(identity_id, slot, actor)
        if early is not None:
            return early
        sync: Any = self
        lease = await sync._probe_pool(service).acquire(
            query=sync._probe_query(service, [identity_id]), wait=30
        )
        try:
            return await self._verify_session_under(
                lease, service, slot, actor=actor, current_auth=current_auth
            )
        finally:
            await lease.release()

    async def _verify_session_on_lease(
        self, lease: Lease, slot: str, *, actor: str
    ) -> SessionVerificationResult:
        """Та же проверка slot под арендой вызывающего (LH2.2); аренда не отпускается."""
        lease.check()
        service, current_auth, early = await self._verify_session_preflight(lease.identity_id, slot, actor)
        if early is not None:
            return early
        return await self._verify_session_under(lease, service, slot, actor=actor, current_auth=current_auth)

    async def _verify_session_preflight(
        self, identity_id: UUID, slot: str, actor: str
    ) -> tuple[Service, AuthState, SessionVerificationResult | None]:
        """Проверки до сети: схема слота, жизненный цикл, наличие пробы и активной записи слота."""
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationFailed("actor должен быть непустой строкой")
        async with self._tx(own=True) as tx:
            identity = await self._identity(tx, identity_id)
            service = await self.hub.resolve_service(identity.service)
            service.session_schema(slot)
            if identity.lifecycle == Lifecycle.RETIRED:
                raise OperationNotAllowed("verify_session", [Blocker("lifecycle", identity.lifecycle)])
            probes = service.probes
            if probes is None or getattr(probes, "auth", None) is None:
                raise ValidationFailed(f"у сервиса {service.name} нет auth probe")
            _credentials, sessions = await tx.access_metadata(identity_id)
            now = await tx.now()
            metadata = next((item for item in sessions if item.slot == slot), None)
            current_auth = AuthState(identity.auth_state)
        if (
            metadata is None
            or metadata.status != "active"
            or (metadata.expires_at is not None and metadata.expires_at <= now)
        ):
            return (
                service,
                current_auth,
                SessionVerificationResult(
                    identity_id,
                    slot,
                    SessionVerificationOutcome.INVALID,
                    AuthState.SESSION_INVALID,
                    code="session_unavailable",
                ),
            )

        return service, current_auth, None

    async def _verify_session_under(
        self,
        lease: Lease,
        service: Service,
        slot: str,
        *,
        actor: str,
        current_auth: AuthState,
    ) -> SessionVerificationResult:
        """Сетевая проверка slot и запись вердикта под живой арендой `lease`."""
        identity_id = lease.identity_id
        sync: Any = self
        # Ожидавший lease конкурент мог изменить агрегат до нашего захвата. Повторяем
        # expected_revision до provider call, чтобы stale batch не делал лишний сетевой вызов.
        async with self._tx(own=True):
            pass
        source_revision = await lease.session_revision(slot)
        if source_revision == 0:
            return SessionVerificationResult(
                identity_id,
                slot,
                SessionVerificationOutcome.INVALID,
                AuthState.SESSION_INVALID,
                code="session_unavailable",
            )
        call = await self._targeted_session_probe(lease, service, slot)
        claim = call.claim
        if call.error_code is not None:
            return SessionVerificationResult(
                identity_id,
                slot,
                SessionVerificationOutcome.FAILED,
                current_auth,
                code=call.error_code,
                retryable=True,
            )
        result = call.result

        try:
            state = None if result is None or result.state is None else AuthState(result.state)
        except ValueError:
            state = None
        if state is AuthState.AUTHENTICATED:
            outcome = SessionVerificationOutcome.VALID
        elif state in {AuthState.NO_SESSION, AuthState.SESSION_INVALID}:
            outcome = SessionVerificationOutcome.INVALID
        elif state is AuthState.CHALLENGE:
            outcome = SessionVerificationOutcome.CHALLENGED
        else:
            outcome = SessionVerificationOutcome.FAILED
        result_code: str | None = None if result is None else result.code
        async with (
            sync._projection_guard(lease, claim, str(outcome)),
            self._tx(own=True) as tx,
        ):
            await lease._check_fencing(tx)
            await prepare_proxy(tx, identity_id)
            auth_decision = None
            actual_revision = await lease._session_revision(tx, slot)
            if actual_revision != source_revision:
                raise ConcurrentModification(
                    "session", f"{identity_id}/{slot}", source_revision, actual_revision
                )
            if outcome in {
                SessionVerificationOutcome.VALID,
                SessionVerificationOutcome.INVALID,
            }:
                rejected = outcome is SessionVerificationOutcome.INVALID
                await tx.mark_session_validity(
                    identity_id,
                    slot,
                    rejected=rejected,
                    code="session_invalid" if rejected else None,
                )
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.session.updated",
                        actor=actor,
                        service=service.name,
                        identity_id=identity_id,
                        lease_id=lease.lease_id,
                        data={"slot": slot, "mode": "reject" if rejected else "verify"},
                    ),
                )
                if rejected and slot == DEFAULT_SLOT:
                    auth_decision = await apply_region_change(
                        self,
                        tx,
                        identity_id,
                        "auth",
                        DEFAULT_SLOT,
                        # AR0.1, D-335: вердикт провайдера — внешний факт, а не наша команда
                        Observation(
                            AuthState.SESSION_INVALID,
                            observed_at=await tx.now(),
                            source=ChangeSource.PROBE,
                            code="session_invalid",
                            actor=actor,
                            retryable=False,
                        ),
                        lease_id=lease.lease_id,
                    )
            assignment = await finalize_proxy(
                self,
                tx,
                identity_id,
                lease=lease,
                actor=actor,
                reason="session_verification",
                proof={("auth", slot): str(AuthState.AUTHENTICATED)}
                if outcome is SessionVerificationOutcome.VALID
                else projection_proof("auth", DEFAULT_SLOT, auth_decision),
                state_accepted=(
                    outcome in {SessionVerificationOutcome.VALID, SessionVerificationOutcome.INVALID}
                    and (auth_decision is None or proxy_accepted(auth_decision))
                ),
                allow_bind=True,
            )
            await sync._apply_operation(
                tx,
                lease,
                claim,
                "succeeded",
                result=with_assignment({"outcome": str(outcome)}, assignment),
            )
        return SessionVerificationResult(
            identity_id,
            slot,
            outcome,
            state or current_auth,
            code=result_code,
            retryable=outcome is SessionVerificationOutcome.FAILED,
        )

    async def _adopt_session(
        self,
        identity_id: UUID,
        slot: str,
        *,
        actor: str,
        activate: bool,
    ) -> SessionAdoptionResult:
        """Проверить slot и атомарно сделать его canonical `default` с глобальным auth."""
        service, current_auth, current_lifecycle, early = await self._adopt_session_preflight(
            identity_id, slot, actor
        )
        if early is not None:
            return early
        sync: Any = self
        lease = await sync._probe_pool(service).acquire(
            query=sync._probe_query(service, [identity_id]), wait=30
        )
        try:
            return await self._adopt_session_under(
                lease,
                service,
                slot,
                actor=actor,
                activate=activate,
                current_auth=current_auth,
                current_lifecycle=current_lifecycle,
            )
        finally:
            await lease.release()

    async def _adopt_session_on_lease(
        self, lease: Lease, slot: str, *, actor: str, activate: bool
    ) -> SessionAdoptionResult:
        """Та же проверка и принятие slot под арендой вызывающего (LH2.2); аренда не отпускается.

        Цепочка «принять один из слотов, затем сверить» идёт под одной арендой и поэтому
        работает при любом лимите держателей: вложенного захвата нет.
        """
        lease.check()
        service, current_auth, current_lifecycle, early = await self._adopt_session_preflight(
            lease.identity_id, slot, actor
        )
        if early is not None:
            return early
        return await self._adopt_session_under(
            lease,
            service,
            slot,
            actor=actor,
            activate=activate,
            current_auth=current_auth,
            current_lifecycle=current_lifecycle,
        )

    async def _adopt_session_preflight(
        self, identity_id: UUID, slot: str, actor: str
    ) -> tuple[Service, AuthState, Lifecycle, SessionAdoptionResult | None]:
        """Проверки до сети: схема слота, жизненный цикл, наличие пробы и активной записи слота."""
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationFailed("actor должен быть непустой строкой")
        async with self._tx(own=True) as tx:
            identity = await self._identity(tx, identity_id)
            service = await self.hub.resolve_service(identity.service)
            service.session_schema(slot)
            if identity.lifecycle == Lifecycle.RETIRED:
                raise OperationNotAllowed("adopt_session", [Blocker("lifecycle", identity.lifecycle)])
            probes = service.probes
            if probes is None or getattr(probes, "auth", None) is None:
                raise ValidationFailed(f"у сервиса {service.name} нет auth probe")
            _credentials, sessions = await tx.access_metadata(identity_id)
            now = await tx.now()
            metadata = next((item for item in sessions if item.slot == slot), None)
            current_auth = AuthState(identity.auth_state)
            current_lifecycle = Lifecycle(identity.lifecycle)
        if (
            metadata is None
            or metadata.status != "active"
            or (metadata.expires_at is not None and metadata.expires_at <= now)
        ):
            return (
                service,
                current_auth,
                current_lifecycle,
                SessionAdoptionResult(
                    identity_id,
                    slot,
                    DEFAULT_SLOT,
                    SessionAdoptionOutcome.INVALID,
                    current_auth,
                    current_lifecycle,
                    code="session_unavailable",
                ),
            )

        return service, current_auth, current_lifecycle, None

    async def _adopt_session_under(
        self,
        lease: Lease,
        service: Service,
        slot: str,
        *,
        actor: str,
        activate: bool,
        current_auth: AuthState,
        current_lifecycle: Lifecycle,
    ) -> SessionAdoptionResult:
        """Сетевая проверка slot и атомарное принятие под живой арендой `lease`."""
        identity_id = lease.identity_id
        sync: Any = self
        # То же optimistic предусловие, что в финальной транзакции, но до сети: второй
        # ожидавший worker получает RevisionConflict без повторной проверки provider-а.
        async with self._tx(own=True):
            pass
        source_revision = await lease.session_revision(slot)
        source_session = await lease.session(slot)
        if source_revision == 0 or source_session is None:
            return SessionAdoptionResult(
                identity_id,
                slot,
                DEFAULT_SLOT,
                SessionAdoptionOutcome.INVALID,
                current_auth,
                current_lifecycle,
                code="session_unavailable",
            )
        call = await self._targeted_session_probe(lease, service, slot)
        claim = call.claim
        if call.error_code is not None:
            return SessionAdoptionResult(
                identity_id,
                slot,
                DEFAULT_SLOT,
                SessionAdoptionOutcome.FAILED,
                current_auth,
                current_lifecycle,
                code=call.error_code,
                retryable=True,
            )
        result = call.result

        try:
            state = None if result is None or result.state is None else AuthState(result.state)
        except ValueError:
            state = None
        result_code: str | None = None if result is None else result.code
        if state is AuthState.AUTHENTICATED:
            outcome = SessionAdoptionOutcome.ADOPTED
        elif state in {AuthState.NO_SESSION, AuthState.SESSION_INVALID}:
            outcome = SessionAdoptionOutcome.INVALID
        elif state is AuthState.CHALLENGE:
            outcome = SessionAdoptionOutcome.CHALLENGED
        else:
            outcome = SessionAdoptionOutcome.FAILED

        default_payload: Any = None
        default_expires_at: datetime | None = None
        default_fingerprint: str | None = None
        if outcome is SessionAdoptionOutcome.ADOPTED and slot != DEFAULT_SLOT:
            default_payload, default_expires_at, default_fingerprint = lease._seal_session_with_expiry(
                source_session, DEFAULT_SLOT
            )

        final_auth = current_auth
        final_lifecycle = current_lifecycle
        async with (
            sync._projection_guard(lease, claim, str(outcome)),
            self._tx(own=True) as tx,
        ):
            await lease._check_fencing(tx)
            await prepare_proxy(tx, identity_id)
            auth_decision = None
            lifecycle_decision = None
            actual_revision = await lease._session_revision(tx, slot)
            if actual_revision != source_revision:
                raise ConcurrentModification(
                    "session", f"{identity_id}/{slot}", source_revision, actual_revision
                )
            if outcome is SessionAdoptionOutcome.INVALID:
                await tx.mark_session_validity(identity_id, slot, rejected=True, code="session_invalid")
                if slot == DEFAULT_SLOT:
                    auth_decision = await apply_region_change(
                        self,
                        tx,
                        identity_id,
                        "auth",
                        DEFAULT_SLOT,
                        # AR0.1, D-335: вердикт провайдера — внешний факт, а не наша команда
                        Observation(
                            AuthState.SESSION_INVALID,
                            observed_at=await tx.now(),
                            source=ChangeSource.PROBE,
                            code="session_invalid",
                            actor=actor,
                            retryable=False,
                        ),
                        lease_id=lease.lease_id,
                    )
                    final_auth = AuthState.SESSION_INVALID
            elif outcome is SessionAdoptionOutcome.ADOPTED:
                await tx.mark_session_validity(identity_id, slot, rejected=False)
                if slot != DEFAULT_SLOT:
                    default_history = await tx.session_history(identity_id, DEFAULT_SLOT)
                    current_default = next(
                        (row for row in reversed(default_history) if row.status != "revoked"),
                        None,
                    )
                    if (
                        current_default is None
                        or current_default.status != "active"
                        or current_default.value_fingerprint != default_fingerprint
                    ):
                        await lease._write_session(
                            tx,
                            default_payload,
                            DEFAULT_SLOT,
                            mode="replace",
                            expires_at=default_expires_at,
                            value_fingerprint=default_fingerprint,
                        )
                    await tx.mark_session_validity(identity_id, DEFAULT_SLOT, rejected=False)
                auth_decision = await apply_region_change(
                    self,
                    tx,
                    identity_id,
                    "auth",
                    DEFAULT_SLOT,
                    Command(AuthState.AUTHENTICATED, actor=actor),
                    lease_id=lease.lease_id,
                )
                final_auth = AuthState.AUTHENTICATED
                if activate:
                    lifecycle_decision = await apply_region_change(
                        self,
                        tx,
                        identity_id,
                        "lifecycle",
                        "",
                        Command(Lifecycle.READY, actor=actor),
                        lease_id=lease.lease_id,
                    )
                    final_lifecycle = Lifecycle.READY
            if outcome in {SessionAdoptionOutcome.INVALID, SessionAdoptionOutcome.ADOPTED}:
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.session.updated",
                        actor=actor,
                        service=service.name,
                        identity_id=identity_id,
                        lease_id=lease.lease_id,
                        data={
                            "slot": slot,
                            "mode": ("verify" if outcome is SessionAdoptionOutcome.ADOPTED else "reject"),
                        },
                    ),
                )
            assignment = await finalize_proxy(
                self,
                tx,
                identity_id,
                lease=lease,
                actor=actor,
                reason="session_adoption",
                proof={
                    **projection_proof("auth", DEFAULT_SLOT, auth_decision),
                    **projection_proof("lifecycle", "", lifecycle_decision),
                },
                state_accepted=(
                    outcome in {SessionAdoptionOutcome.INVALID, SessionAdoptionOutcome.ADOPTED}
                    and (auth_decision is None or proxy_accepted(auth_decision))
                ),
                allow_bind=True,
            )
            await sync._apply_operation(
                tx,
                lease,
                claim,
                "succeeded",
                result=with_assignment({"outcome": str(outcome)}, assignment),
            )
        return SessionAdoptionResult(
            identity_id,
            slot,
            DEFAULT_SLOT,
            outcome,
            final_auth,
            final_lifecycle,
            code=result_code,
            retryable=outcome is SessionAdoptionOutcome.FAILED,
        )

    async def _run_login(
        self, identity_id: UUID, *, credential: tuple[str, str] | None = None
    ) -> LoginOutcome:
        """Run one explicit login attempt for a selected identity."""
        async with self._tx(own=True) as tx:
            identity = await self._identity(tx, identity_id)
        service = await self.hub.resolve_service(identity.service)
        if service.authenticator is None:
            raise ValidationFailed(f"у сервиса {service.name} нет Authenticator")
        if identity.auth_state == AuthState.LOGGING_IN:
            # вход уже идёт в другой задаче или процессе; брошенный вход сбросит обслуживание
            raise LeaseUnavailable(
                f"аккаунт {identity_id} уже выполняет вход", reason=LeaseUnavailableReason.BUSY
            )
        if identity.auth_state not in LOGIN_AUTH_STATES:
            raise ValidationFailed(f"вход недоступен из состояния auth={identity.auth_state}")
        pool: Pool = self._pool(LOGIN_POOL, service=service, max_holders=1)  # type: ignore[attr-defined]
        query = replace(
            pool.candidate_query(for_operation="probe"),
            standing=LOGIN_STANDING,
            lifecycles=ALL_LIFECYCLES,
            auth_states=LOGIN_AUTH_STATES,
            among=[identity_id],
        )
        lease = await pool.acquire(query=query)  # занят — сразу LeaseUnavailable (R2-F21)
        outcome, _error = await self._login(lease, service, None, None, None, requested_credential=credential)
        return outcome

    async def _run_logins(self, *, service: Service | str | None = None, limit: int = 10) -> LoginReport:
        """Войти в аккаунты `no_session`/`session_invalid` сервисов с Authenticator (FR-5.4)."""
        if service is not None:
            services = [await self.hub.resolve_service(service)]
        else:
            services = list(await self.hub._active_services())
        report = LoginReport()
        budget = _CandidateBudget(limit)
        for svc in services:
            if svc.authenticator is None:
                if service is not None:
                    raise ValidationFailed(f"у сервиса {svc.name} нет Authenticator")
                continue
            pool: Pool = self._pool(LOGIN_POOL, service=svc, max_holders=1)  # type: ignore[attr-defined]
            query = replace(
                pool.candidate_query(for_operation="probe"),
                standing=LOGIN_STANDING,
                lifecycles=ALL_LIFECYCLES,
                auth_states=LOGIN_AUTH_STATES,
                automatic_login=True,
            )
            while budget.remaining > 0:
                try:
                    lease = await acquire(pool, query=query, candidate_budget=budget)
                except LeaseUnavailable:
                    break
                outcome, error = await self._login(lease, svc, None, None, None, report.operations)
                _record(report, lease.identity_id, outcome, error)
        return report

    async def _answer_challenge(
        self,
        challenge_id: UUID,
        answer: str,
        *,
        actor: str = "admin",
        expected_identity_id: UUID | None = None,
    ) -> LoginOutcome:
        """Ответ человека на challenge (FR-5.5): сохраняется зашифрованным, вход продолжается сразу.

        Возвращает `LoginOutcome`: `SUCCEEDED`, `CHALLENGED` (платформа спросила ещё) или `FAILED`.
        """
        if not answer:
            raise ValidationFailed("пустой ответ на challenge")
        envelope = self.hub._envelope
        async with self._tx(own=True) as tx:
            challenge = await tx.get_challenge(challenge_id)
            if challenge is None:
                raise NotFound("challenge", challenge_id)
            if challenge.resolved_at is not None:
                raise ValidationFailed("challenge уже закрыт")
            if expected_identity_id is not None and challenge.identity_id != expected_identity_id:
                raise NotFound("challenge", challenge_id)
            now = await tx.now()
            if challenge.expires_at is not None and challenge.expires_at <= now:
                raise ValidationFailed("challenge истёк")
            identity = await self._identity(tx, challenge.identity_id)
            aad = associated_data("ih_challenges", challenge.identity_id, str(challenge.id))
            if isinstance(challenge.context, PlaintextPayload):
                answered = await tx.answer_challenge(challenge_id, plaintext=answer)
            else:
                nonce, ciphertext = envelope.seal_sibling(challenge.context, aad, answer.encode(), "answer")
                answered = await tx.answer_challenge(challenge_id, nonce, ciphertext)
            if not answered:
                raise ValidationFailed("challenge уже закрыт")
            await self._emit(
                tx,
                EventDraft(
                    "identity.challenge.answered",
                    actor=actor,
                    service=identity.service,
                    identity_id=identity.id,
                    data={"challenge_id": str(challenge_id), "kind": challenge.kind},
                ),
            )
        svc = await self.hub.resolve_service(identity.service)
        if svc.authenticator is None:
            raise ValidationFailed(f"у сервиса {svc.name} нет Authenticator")
        context = self.hub._open_stored_json(challenge.context, aad)
        pool: Pool = self._pool(LOGIN_POOL, service=svc, max_holders=1)  # type: ignore[attr-defined]
        query = CandidateQuery(
            service=svc.name,
            standing=LOGIN_STANDING,
            needs_auth=False,
            among=[identity.id],
            lifecycles=ALL_LIFECYCLES,
            auth_states=frozenset({AuthState.CHALLENGE}),
            max_holders=pool.service.max_holders,
        )
        lease = await pool.acquire(query=query, wait=pool.timing.ttl)
        outcome, _ = await self._login(lease, svc, challenge, answer, context or None)
        return outcome

    async def _expire_challenges(self, *, limit: int = 100) -> int:
        """Закрыть просроченные challenge: auth → no_session, событие `identity.challenge.expired`."""
        async with self._tx(own=True) as tx:
            expired = await tx.expired_challenges(limit)
        count = 0
        known = {service.name for service in await self.hub._active_services()}
        for challenge in expired:
            async with self._tx(own=True) as tx:
                await prepare_proxy(tx, challenge.identity_id)
                if not await tx.resolve_challenge(challenge.id):
                    continue
                identity = await self._identity(tx, challenge.identity_id)
                # сервис убран из кода: вопрос закрывается, состояние аккаунта не трогаем (R2-F06)
                if identity.auth_state == AuthState.CHALLENGE and identity.service in known:
                    decision = await apply_region_change(
                        self,
                        tx,
                        identity.id,
                        "auth",
                        DEFAULT_SLOT,
                        Command(AuthState.NO_SESSION, actor="timer"),
                    )
                    await finalize_proxy(
                        self,
                        tx,
                        identity.id,
                        actor="timer",
                        reason="challenge_expired",
                        state_accepted=proxy_accepted(decision),
                    )
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.challenge.expired",
                        actor="timer",
                        service=identity.service,
                        identity_id=identity.id,
                        data={"challenge_id": str(challenge.id), "kind": challenge.kind},
                    ),
                )
                count += 1
        return count

    async def _expire_logins(self, *, limit: int = 100) -> int:
        """`logging_in` без живой аренды дольше срока входа → `no_session` (процесс упал во время входа)."""
        async with self._tx(own=True) as tx:
            stuck = await tx.stuck_logins(limit)
        count = 0
        for identity_id, since in stuck:
            async with self._tx(own=True) as tx:
                await prepare_proxy(tx, identity_id)
                identity = await tx.get_identity(identity_id)
                if identity is None or identity.auth_state != AuthState.LOGGING_IN:
                    continue
                try:
                    service = await self.hub.resolve_service(identity.service)
                except IdentityHubError:
                    continue
                timeout = service.login_timeout + LOGIN_ABANDONED_GRACE
                auth = await tx.load_region(identity_id, "auth", DEFAULT_SLOT)
                current_since = auth.changed_at if auth is not None else identity.updated_at
                if (
                    current_since != since
                    or since + timeout > await tx.now()
                    or await tx.current_lease(identity_id) is not None
                ):
                    continue
                credentials = await _login_credentials(tx, identity_id)
                await _schedule_login_retry(tx, identity_id, credentials.candidates, retryable=True)
                decision = await apply_region_change(
                    self, tx, identity_id, "auth", DEFAULT_SLOT, Command(AuthState.NO_SESSION, actor="timer")
                )
                await finalize_proxy(
                    self,
                    tx,
                    identity_id,
                    actor="timer",
                    reason="login_abandoned",
                    state_accepted=proxy_accepted(decision),
                )
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.login.failed",
                        actor="timer",
                        service=identity.service,
                        identity_id=identity_id,
                        data={"error": "LoginAbandoned", "code": "LoginAbandoned"},
                    ),
                )
                count += 1
        return count

    # --------------------------------------------------------- внутреннее

    async def _login(
        self,
        lease: Lease,
        svc: Service,
        challenge: ChallengeRow | None,
        answer: str | None,
        context: Mapping[str, Any] | None,
        operations: dict[UUID, UUID] | None = None,
        *,
        requested_credential: tuple[str, str] | None = None,
    ) -> tuple[LoginOutcome, str | None]:
        """Один вход под арендой `lease`; аренда и связанные аренды освобождаются здесь.

        После перевода в `logging_in` любое завершение, кроме успеха и нового challenge, возвращает
        `auth` в состояние до входа — в том числе при отмене задачи (под `shield`). Сбой самого
        аутентификатора — `no_session`, как и раньше.
        """
        assert svc.authenticator is not None
        ctx = _LoginContext(self, lease, answer, context, requested_credential=requested_credential)
        initial = AuthState(lease.identity.auth_state)
        entered = False
        lease._start(None)  # heartbeat: вход с SMS-кодом легко длится дольше ttl − safety_margin
        try:
            # D-222: операция login — claim коммитится до вызова адаптера, итог — одной транзакцией
            claim = await self._claim_login(lease, svc)
            ctx.attempt_id = claim.claim_id
            if operations is not None:
                operations[lease.identity_id] = claim.operation_id
            await self._set_auth(lease, AuthState.LOGGING_IN)
            entered = True
            async with self._tx(own=True) as tx:
                credentials = await _login_credentials(tx, lease.identity_id)
            try:
                async with asyncio.timeout(svc.login_timeout.total_seconds()):
                    # функция входа приведена к объекту протокола в Service.__post_init__
                    authenticator = cast(Authenticator[BaseModel, BaseModel], svc.authenticator)
                    login_ctx = cast(LoginContext[BaseModel, BaseModel], ctx)
                    session = await authenticator.login(login_ctx)
            except LoginChallenge as asked:
                await self._open_challenge(
                    lease,
                    asked,
                    claim=claim,
                    previous=challenge,
                    credential_marks=ctx._credential_marks,
                    login_credentials=credentials,
                )
                entered = False
                return LoginOutcome.CHALLENGED, None
            except LoginFailure as failure:
                if failure.credential is not None:
                    kind, name = svc.credential_key(*failure.credential)
                    ctx._credential_marks.append(_CredentialMark(kind, name, True, failure.code))
                fault = failure.fault
                if fault is not None and failure.raw_status is not None and fault.raw_status is None:
                    fault = replace(fault, raw_status=failure.raw_status)
                if fault is not None and fault.blame is Blame.SESSION_INVALID:
                    # auth-код отказа принадлежит LoginFailure; Observation сохраняет raw_status
                    # и сразу делает единственный переход logging_in → session_invalid.
                    fault = replace(fault, code=failure.code)
                target = (
                    AuthState.SESSION_INVALID
                    if fault is not None and fault.blame is Blame.SESSION_INVALID
                    else AuthState.NO_SESSION
                )
                await self._set_auth(
                    lease,
                    target,
                    "identity.login.failed",
                    {
                        "error": "LoginFailure",
                        "code": failure.code,
                        "retryable": failure.retryable,
                    },
                    claim=claim,
                    outcome="failed",
                    result={"outcome": "failed", "retryable": failure.retryable},
                    error_code=failure.code,
                    auth_code=failure.code,
                    auth_retryable=failure.retryable,
                    fault=fault,
                    previous=challenge,
                    credential_marks=ctx._credential_marks,
                    login_credentials=credentials,
                    credential_specific_failure=failure.credential is not None,
                )
                if fault is not None and fault.blame is Blame.PROXY and lease.proxy_id is not None:
                    try:
                        await self._report_proxy_failure(  # type: ignore[attr-defined]
                            lease.proxy_id,
                            weight=fault.weight,
                            actor=lease.holder,
                            raw_status=fault.raw_status,
                        )
                    except Exception:
                        logger.exception("не удалось учесть ошибку прокси %s", lease.proxy_id)
                entered = False
                return LoginOutcome.FAILED, f"LoginFailure: {failure.code}"
            except Exception as exc:
                name = "LoginTimeout" if isinstance(exc, TimeoutError) else type(exc).__name__
                code = safe_error_code(exc) if name != "LoginTimeout" else name
                await self._set_auth(
                    lease,
                    AuthState.NO_SESSION,
                    "identity.login.failed",
                    {"error": name, "code": code},
                    claim=claim,
                    outcome="failed",
                    error_code=code,
                    previous=challenge,
                    credential_marks=ctx._credential_marks,
                    login_credentials=credentials,
                )
                entered = False
                return LoginOutcome.FAILED, name
            # новый вход — новая запись сессии, прежняя остаётся в истории отозванной (D-219)
            payload, session_expires_at, session_fingerprint = lease._seal_session_with_expiry(
                session, DEFAULT_SLOT
            )
            await self._set_auth(
                lease,
                AuthState.AUTHENTICATED,
                "identity.login.succeeded",
                {},
                claim=claim,
                outcome="succeeded",
                result={"outcome": "succeeded"},
                session=payload,
                session_expires_at=session_expires_at,
                session_fingerprint=session_fingerprint,
                previous=challenge,
                credential_marks=ctx._credential_marks,
                login_credentials=credentials,
            )
            entered = False
            return LoginOutcome.SUCCEEDED, None
        except asyncio.CancelledError:
            if entered:
                await asyncio.shield(self._restore_auth(lease, initial, challenge, "CancelledError"))
            if not ctx.lost:
                raise  # отмена вызывающего: состояние возвращено, отмена продолжается
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()  # задачу отменил heartbeat потерянной аренды — это исход входа
            return LoginOutcome.FAILED, "LeaseLost"
        except Exception as exc:
            logger.warning("вход аккаунта %s прерван: %s", lease.identity_id, describe_error(exc))
            if entered:
                await asyncio.shield(self._restore_auth(lease, initial, challenge, type(exc).__name__))
            return LoginOutcome.FAILED, type(exc).__name__
        finally:
            await ctx.close()
            await lease.release()

    async def _restore_auth(
        self, lease: Lease, initial: AuthState, challenge: ChallengeRow | None, error: str
    ) -> None:
        """Вернуть `auth` в состояние до входа. Не бросает: если аренда уже потеряна, сбросит обслуживание."""
        try:
            async with self._tx(own=True) as tx:
                await lease._check_fencing(tx)
                target = initial
                if initial is AuthState.CHALLENGE:
                    # ответ на challenge уже использован: без открытого вопроса возвращаться некуда
                    current = await tx.get_challenge(challenge.id) if challenge is not None else None
                    if current is None or current.resolved_at is not None:
                        target = AuthState.NO_SESSION
                await apply_region_change(
                    self,
                    tx,
                    lease.identity_id,
                    "auth",
                    DEFAULT_SLOT,
                    Command(target, actor=lease.holder),
                    lease_id=lease.lease_id,
                )
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.login.failed",
                        actor=lease.holder,
                        service=lease.service,
                        identity_id=lease.identity_id,
                        lease_id=lease.lease_id,
                        data={"error": error, "code": error},
                    ),
                )
        except Exception as exc:
            logger.warning(
                "не удалось вернуть auth аккаунта %s после прерванного входа: %s",
                lease.identity_id,
                describe_error(exc),
            )

    async def _claim_login(self, lease: Lease, svc: Service, request_key: str | None = None) -> ProviderClaim:
        """Поставить и взять операцию login одной короткой транзакцией — до вызова адаптера (D-222)."""
        claim_for = svc.login_timeout + timedelta(minutes=1)
        async with self._tx(own=True) as tx:
            await lease._check_fencing(tx)
            operation = await tx.enqueue_provider_operation(
                lease.identity_id, "login", request_key=request_key
            )
            (claim,) = await tx.claim_provider_operations(
                lease.holder, limit=1, claim_for=claim_for, operation_ids=[operation.id]
            )
        return claim

    @staticmethod
    async def _apply_login(
        tx: StoreTx,
        lease: Lease,
        claim: ProviderClaim | None,
        outcome: str,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> None:
        """Итог операции login в транзакции итога; поздний ответ — `LeaseOwnershipLost`, всё откатится."""
        if claim is None:
            return
        applied = await tx.apply_provider_operation(
            claim, outcome, result=result, error_code=error_code, fence=lease.fence, policy=_NO_RETRY
        )
        if not applied:
            raise LeaseOwnershipLost(
                lease.lease_id, "late", identity_id=lease.identity_id, fencing=lease.fencing
            )

    async def _set_auth(
        self,
        lease: Lease,
        state: AuthState,
        event: str | None = None,
        data: Mapping[str, Any] | None = None,
        *,
        claim: ProviderClaim | None = None,
        outcome: str = "succeeded",
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        auth_code: str | None = None,
        auth_retryable: bool | None = None,
        fault: Fault | None = None,
        observe: bool = False,
        session: Any = None,
        session_expires_at: datetime | None = None,
        session_fingerprint: str | None = None,
        previous: ChallengeRow | None = None,
        credential_marks: list[_CredentialMark] | None = None,
        login_credentials: _LoginCredentials | None = None,
        credential_specific_failure: bool = False,
    ) -> str:
        sync: Any = self
        async with (
            sync._projection_guard(lease, claim, outcome),
            self._tx(own=True) as tx,
        ):
            await lease._check_fencing(tx)
            await prepare_proxy(tx, lease.identity_id)
            fault_decisions: list[RegionDecision] = []
            proof: dict[tuple[str, str], str] = {}
            if fault is not None:
                await apply_fault_effects(lease, tx, fault, decisions=fault_decisions, projection_facts=proof)
            if session is not None:
                await lease._write_session(
                    tx,
                    session,
                    DEFAULT_SLOT,
                    mode="replace",
                    expires_at=session_expires_at,
                    value_fingerprint=session_fingerprint,
                )
                await tx.mark_session_validity(lease.identity_id, DEFAULT_SLOT, rejected=False)
            await self._apply_credential_marks(tx, lease, credential_marks or [], login_credentials)
            if state is AuthState.AUTHENTICATED or (credential_specific_failure and auth_retryable is False):
                await tx.save_login_retry(lease.identity_id, None)
            elif login_credentials is not None:
                await _schedule_login_retry(
                    tx, lease.identity_id, login_credentials.candidates, retryable=auth_retryable is not False
                )
            if state is AuthState.SESSION_INVALID and session is None:
                await tx.mark_session_validity(
                    lease.identity_id,
                    DEFAULT_SLOT,
                    rejected=True,
                    code=auth_code,
                )
            if previous is not None:
                await tx.resolve_challenge(previous.id)
            change: Command | Observation
            if observe:  # перепроверка (AR3.2): внешний факт, а не команда из logging_in
                change = Observation(
                    state,
                    observed_at=await tx.now(),
                    source=ChangeSource.PROBE,
                    code=auth_code,
                    actor=lease.holder,
                    retryable=auth_retryable,
                )
            else:
                change = Command(state, actor=lease.holder, code=auth_code, retryable=auth_retryable)
            decision = await apply_region_change(
                self, tx, lease.identity_id, "auth", DEFAULT_SLOT, change, lease_id=lease.lease_id
            )
            domain_result = (
                observe or outcome == "succeeded" or fault is not None or auth_retryable is not None
            )
            assignment = await finalize_proxy(
                self,
                tx,
                lease.identity_id,
                lease=lease,
                actor=lease.holder,
                reason="auth_result",
                proof={**proof, **projection_proof("auth", DEFAULT_SLOT, decision)},
                state_accepted=claim is not None
                and domain_result
                and (proxy_accepted(decision) or any(proxy_accepted(item) for item in fault_decisions)),
                allow_bind=True,
            )
            stored = result
            if observe and result is not None:
                stored = {**result, "applied": {"auth": str(decision.outcome)}}
            await self._apply_login(
                tx, lease, claim, outcome, result=with_assignment(stored, assignment), error_code=error_code
            )
            if event is not None:
                await self._emit(
                    tx,
                    EventDraft(
                        event,
                        actor=lease.holder,
                        service=lease.service,
                        identity_id=lease.identity_id,
                        lease_id=lease.lease_id,
                        data=dict(data or {}),
                    ),
                )
        return str(decision.outcome)

    async def _open_challenge(
        self,
        lease: Lease,
        asked: LoginChallenge,
        *,
        claim: ProviderClaim | None = None,
        previous: ChallengeRow | None = None,
        credential_marks: list[_CredentialMark] | None = None,
        login_credentials: _LoginCredentials | None = None,
        observe: bool = False,
        result_extra: Mapping[str, Any] | None = None,
    ) -> tuple[UUID, str]:
        """Открыть challenge; `(id вопроса, исход региона auth)`. `observe` — перепроверка без logging_in."""
        challenge_id = new_id()
        aad = associated_data("ih_challenges", lease.identity_id, str(challenge_id))
        context = asked.context if asked.context is not None else {}
        payload = self.hub._seal_stored_model(context, aad)
        hint = sanitize_text(asked.hint) or ""  # уходит во внешнее событие и очередь человека
        sync: Any = self
        async with (
            sync._projection_guard(lease, claim, "challenged"),
            self._tx(own=True) as tx,
        ):
            await lease._check_fencing(tx)
            await prepare_proxy(tx, lease.identity_id)
            await self._apply_credential_marks(tx, lease, credential_marks or [], login_credentials)
            await tx.save_login_retry(lease.identity_id, None)
            if previous is not None:
                await tx.resolve_challenge(previous.id)
            now = await tx.now()
            expires_at = now + asked.expires_in if asked.expires_in else now + timedelta(hours=1)
            opened = await tx.open_challenge(
                challenge_id, lease.identity_id, asked.kind, hint, payload, expires_at
            )
            if not opened:
                # у аккаунта уже открыт вопрос (FR-5.5): вход считается неудачным, состояние не трогаем
                raise ValidationFailed(f"у аккаунта {lease.identity_id} уже открыт challenge")
            asked_change: Command | Observation = (
                Observation(
                    AuthState.CHALLENGE,
                    observed_at=await tx.now(),
                    source=ChangeSource.PROBE,
                    actor=lease.holder,
                )
                if observe
                else Command(AuthState.CHALLENGE, actor=lease.holder)
            )
            decision = await apply_region_change(
                self, tx, lease.identity_id, "auth", DEFAULT_SLOT, asked_change, lease_id=lease.lease_id
            )
            stored: dict[str, Any] = {"outcome": "challenged"}
            if observe:
                stored = {
                    "outcome": "challenged",
                    "challenge_id": str(challenge_id),
                    "applied": {"auth": str(decision.outcome)},
                    **(result_extra or {}),
                }
            assignment = await finalize_proxy(
                self,
                tx,
                lease.identity_id,
                lease=lease,
                actor=lease.holder,
                reason="auth_challenge",
                state_accepted=proxy_accepted(decision),
                allow_bind=claim is not None,
            )
            await self._apply_login(tx, lease, claim, "succeeded", result=with_assignment(stored, assignment))
            await self._emit(
                tx,
                EventDraft(
                    "identity.challenge.opened",
                    actor=lease.holder,
                    service=lease.service,
                    identity_id=lease.identity_id,
                    lease_id=lease.lease_id,
                    data={
                        "challenge_id": str(challenge_id),
                        "kind": asked.kind,
                        "hint": hint,
                        "expires_at": expires_at,
                    },
                ),
            )
        return challenge_id, str(decision.outcome)

    async def _apply_credential_marks(
        self,
        tx: StoreTx,
        lease: Lease,
        marks: list[_CredentialMark],
        login_credentials: _LoginCredentials | None,
    ) -> None:
        disable = lease.pool.service.disable_rejected_credentials
        for mark in marks:
            version = None
            if login_credentials is not None:
                version = login_credentials.versions.get((mark.kind, mark.name))
                if version is None:
                    raise NotFound("credentials", f"{mark.kind}/{mark.name}")
            row = await tx.mark_credential_validity(
                lease.identity_id,
                mark.kind,
                mark.name,
                rejected=mark.rejected,
                code=mark.code,
                disable=disable and mark.rejected,
                expected_login_version=version,
            )
            if row is None and version is None:
                raise NotFound("credentials", f"{mark.kind}/{mark.name}")

    async def _resolve(self, challenge_id: UUID) -> None:
        async with self._tx(own=True) as tx:
            await tx.resolve_challenge(challenge_id)


def _record(report: LoginReport, identity_id: UUID, outcome: LoginOutcome, error: str | None) -> None:
    if outcome == "succeeded":
        report.succeeded.append(identity_id)
    elif outcome == "challenged":
        report.challenged.append(identity_id)
    else:
        report.failed[identity_id] = error or "unknown"
