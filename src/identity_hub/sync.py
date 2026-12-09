"""Синхронизация регионов с платформой через пробы сервиса (ТЗ FR-9.7, 9.8, 9.6).

`resync(id, regions)` — внеочередная проба под арендой; `reconcile(...)` — фоновая сверка давно
не сверявшихся аккаунтов с `wait=False` (занятые пропускаются). Пробы тратят квоту вида `probe`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from identity_hub._space import SpaceBase, logger
from identity_hub.domain.admissibility import compile_rule
from identity_hub.domain.provider_operations import safe_error_code
from identity_hub.domain.redaction import sanitize_text
from identity_hub.domain.regions import Observation, Outcome
from identity_hub.enums import Availability, ChangeSource
from identity_hub.errors import (
    AlreadyExists,
    Blocker,
    LeaseOwnershipLost,
    LeaseUnavailable,
    NotFound,
    OperationNotAllowed,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import EventDraft
from identity_hub.protocols import ProbeResult
from identity_hub.provider_worker import NO_RETRY
from identity_hub.proxy_finalization import accepted as proxy_accepted
from identity_hub.proxy_finalization import finalize as finalize_proxy
from identity_hub.proxy_finalization import prepare as prepare_proxy
from identity_hub.proxy_finalization import projection_proof, with_assignment
from identity_hub.service import PROBE_OPERATION, Service
from identity_hub.state import DEFAULT_SLOT, apply_region_change
from identity_hub.store.base import CandidateQuery, ProviderClaim, StoreTx
from identity_hub.verifications import apply_verification

if TYPE_CHECKING:
    from identity_hub.lease import Lease
    from identity_hub.pool import Pool

PROJECTION_FAILED = "projection_failed"
"""Код операции, итог которой не удалось применить к состоянию identity (AR1.1)."""

__all__ = ["PROJECTION_FAILED", "SYNC_POOL", "ReconcileReport", "SyncMixin"]

SYNC_POOL = "identity-hub:sync"
REFRESH_ROUNDS = 5
"""Сколько раз `refresh_many` добирает кандидатов взамен пропущенных и неудачных."""


@dataclass
class ReconcileReport:
    probed: dict[UUID, dict[str, str]] = field(default_factory=dict)
    skipped_busy: list[UUID] = field(default_factory=list)
    # на паузе, в охлаждении или карантине: пробу не запускали, лимит не потрачен
    skipped_unavailable: list[UUID] = field(default_factory=list)
    failed: dict[UUID, str] = field(default_factory=dict)


class _ProbeContext:
    def __init__(self, lease: Lease, session_slot: str = DEFAULT_SLOT) -> None:
        self._lease = lease
        self._session_slot = session_slot

    @property
    def identity_id(self) -> UUID:
        return self._lease.identity_id

    @property
    def external_ref(self) -> str:
        return self._lease.identity.external_ref

    @property
    def proxy_url(self) -> str | None:
        return self._lease._proxy_url()

    @property
    def session_slot(self) -> str:
        return self._session_slot

    async def credentials(self) -> BaseModel | None:
        return await self._lease.credentials()

    async def credential(self, kind: str = "default", name: str = "default") -> BaseModel | None:
        return await self._lease.credential(kind, name)

    async def session(self, slot: str | None = None) -> BaseModel | None:
        return await self._lease.session(self._session_slot if slot is None else slot)


def _parse_regions(service: Service, regions: Iterable[str]) -> list[tuple[str, str]]:
    """`auth`, `standing`, `verification:<factor>` или `verification` (все факторы сервиса)."""
    parsed: list[tuple[str, str]] = []
    for item in regions:
        name, _, key = item.partition(":")
        if name == "verification":
            factors = [key] if key else sorted(service.factor_names)
            for factor in factors:
                service.verification(factor)
                parsed.append(("verification", factor))
        elif name in ("auth", "standing") and not key:
            parsed.append((name, DEFAULT_SLOT if name == "auth" else ""))
        else:
            raise ValidationFailed(f"регион {item!r} не синхронизируется пробами")
    return parsed


class SyncMixin(SpaceBase):
    async def _resync(
        self, identity_id: UUID, regions: Iterable[str] = ("auth", "standing")
    ) -> dict[str, str]:
        """Внеочередная проба регионов аккаунта (FR-9.7). Возвращает исход по региону."""
        async with self._tx(own=True) as tx:
            identity = await self._identity(tx, identity_id)
        service = await self.hub.resolve_service(identity.service)
        targets = _parse_regions(service, regions)
        lease = await self._probe_pool(service).acquire(
            query=self._probe_query(service, [identity_id]), wait=30
        )
        try:
            return await self._probe(lease, service, targets)
        finally:
            await lease.release()

    async def _reconcile(
        self,
        regions: Iterable[str] = ("auth", "standing"),
        *,
        service: Service | str | None = None,
        not_synced_for: timedelta = timedelta(hours=6),
        limit: int = 50,
    ) -> ReconcileReport:
        """Фоновая сверка: аккаунты, чей регион не сверялся дольше `not_synced_for` (FR-9.7)."""
        if service is not None:
            services = [await self.hub.resolve_service(service)]
        else:
            services = list(await self.hub._active_services())
        report = ReconcileReport()
        region_list = list(regions)
        for svc in services:
            if svc.probes is None:
                continue
            targets = _parse_regions(svc, region_list)
            if not targets:  # например, `verification` для сервиса без факторов
                continue
            region, key = targets[0]
            seen: set[UUID] = set()
            for _ in range(REFRESH_ROUNDS):
                want = limit - len(report.probed)
                if want <= 0:
                    break
                async with self._tx(own=True) as tx:
                    found = await tx.stale_identities(
                        svc.name, region, key, not_synced_for.total_seconds(), want
                    )
                    candidates = [identity_id for identity_id in found if identity_id not in seen]
                    # попытка отмечается при любом исходе: следующая выборка начнётся с других
                    await tx.mark_probe_attempts(candidates)
                    unavailable = {
                        identity_id
                        for identity_id in candidates
                        if (row := await tx.get_identity(identity_id)) is not None
                        and row.availability != Availability.AVAILABLE
                    }
                if not candidates:
                    break
                seen.update(candidates)
                for identity_id in candidates:
                    if identity_id in unavailable:
                        report.skipped_unavailable.append(identity_id)
                        continue
                    await self._reconcile_one(svc, identity_id, targets, report)
            if len(report.probed) >= limit:
                break
        return report

    async def _reconcile_one(
        self, svc: Service, identity_id: UUID, targets: list[tuple[str, str]], report: ReconcileReport
    ) -> None:
        try:
            lease = await self._probe_pool(svc).acquire(query=self._probe_query(svc, [identity_id]))
        except LeaseUnavailable:
            report.skipped_busy.append(identity_id)  # wait=False: занят воркером
            return
        try:
            report.probed[identity_id] = await self._probe(lease, svc, targets)
        except TimeoutError:
            logger.warning("сверка аккаунта %s не уложилась в probe_timeout", identity_id)
            report.failed[identity_id] = "ProbeTimeout"
        except Exception as exc:
            # без traceback: текст исключения пробы бывает с URL и токенами платформы
            logger.warning("сверка аккаунта %s не удалась: %s", identity_id, describe_error(exc))
            report.failed[identity_id] = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            await lease.release()

    # --------------------------------------------------------- внутреннее

    def _probe_pool(self, service: Service) -> Pool:
        pool: Pool = self._pool(SYNC_POOL, service=service, max_holders=1)  # type: ignore[attr-defined]
        return pool

    @staticmethod
    def _probe_query(service: Service, among: list[UUID]) -> CandidateQuery:
        rule = compile_rule(service, PROBE_OPERATION)
        return CandidateQuery(
            service=service.name,
            standing=rule.standing,
            needs_auth=rule.needs_auth,
            required_factors=rule.required_factors,
            among=among,
            lifecycles=rule.lifecycles,
        )

    async def _probe(
        self,
        lease: Lease,
        service: Service,
        targets: list[tuple[str, str]],
        *,
        session_slot: str = DEFAULT_SLOT,
        request_id: str | None = None,
    ) -> dict[str, str]:
        probes = service.probes
        if probes is None:
            raise ValidationFailed(f"у сервиса {service.name} нет Probes")
        ctx = _ProbeContext(lease, session_slot)
        results: dict[str, str] = {}
        # квота пробы списывается здесь, один раз на сверку аккаунта — до первой пробы (D-223)
        async with lease.operation(PROBE_OPERATION):
            for region, key in targets:
                label = f"{region}:{key}" if region == "verification" else region
                method: Any = getattr(probes, region, None)
                if method is None:
                    results[label] = "not_probed"
                    continue
                request_key = (
                    f"{request_id}:{region}"
                    if request_id is not None and region in ("auth", "standing")
                    else None
                )
                claim = await self._claim_probe(lease, service, f"probe:{label}", request_key)
                if claim is None:
                    results[label] = "busy"  # живая операция того же вида — у другой сверки
                    continue
                try:
                    async with asyncio.timeout(service.probe_timeout.total_seconds()):
                        result: ProbeResult | None = await (
                            method(ctx, key) if region == "verification" else method(ctx)
                        )
                except Exception as exc:
                    code = "ProbeTimeout" if isinstance(exc, TimeoutError) else safe_error_code(exc)
                    await self._finish_probe(lease, claim, "failed", error_code=code)
                    raise
                if result is None:
                    await self._finish_probe(lease, claim, "succeeded", result={"outcome": "not_probed"})
                    results[label] = "not_probed"
                    continue
                results[label] = await self._apply_probe(lease, service, region, key, result, claim)
        return results

    async def _claim_probe(
        self, lease: Lease, service: Service, kind: str, request_key: str | None = None
    ) -> ProviderClaim | None:
        """Операция пробы: claim коммитится до вызова; живая операция того же вида — None (D-223).

        `request_key` (AR3.3): повтор того же логического запроса, пока операция жива или завершена
        успешно, тоже даёт None."""
        claim_for = service.probe_timeout + timedelta(minutes=1)
        try:
            async with self._tx(own=True) as tx:
                await lease._check_ownership(tx)
                operation = await tx.enqueue_provider_operation(
                    lease.identity_id, kind, request_key=request_key
                )
                (claim,) = await tx.claim_provider_operations(
                    lease.holder, limit=1, claim_for=claim_for, operation_ids=[operation.id]
                )
        except AlreadyExists:
            return None
        return claim

    @staticmethod
    async def _apply_operation(
        tx: StoreTx,
        lease: Lease,
        claim: ProviderClaim,
        outcome: str,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> None:
        applied = await tx.apply_provider_operation(
            claim, outcome, result=result, error_code=error_code, fence=lease.fence, policy=NO_RETRY
        )
        if not applied:  # claim истёк и операцию восстановили: поздний ответ ничего не пишет
            raise LeaseOwnershipLost(
                lease.lease_id, "late", identity_id=lease.identity_id, fencing=lease.fencing
            )

    async def _diagnostic_lease(self, identity_id: UUID, *, actor: str, reason: str) -> Lease:
        """Аренда для явной диагностики конкретного аккаунта (AR2.2, D-335).

        Обходит допуск нагрузки (lifecycle, availability, standing) по `DiagnosticPolicy` сервиса и
        только для операции `probe`: lease хранит политику, гейт `lease.operation()` применяет её вместо
        правила нагрузки. Сохраняются fencing, TTL, квоты и эксклюзивность аренды; состояние аккаунта не
        меняется. Отказ — `OperationNotAllowed` с типизированными `Blocker`, занятый аккаунт —
        `LeaseUnavailable(BUSY)`.
        """
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationFailed("diagnostic: actor обязателен")
        text = sanitize_text(reason) if isinstance(reason, str) else None
        if not text or not text.strip():
            raise ValidationFailed("diagnostic: reason обязателен")
        async with self._tx(own=True) as tx:
            try:
                identity = await self._identity(tx, identity_id)
            except NotFound:
                raise OperationNotAllowed("diagnostic", [Blocker("not_found", str(identity_id))]) from None
        service = await self.hub.resolve_service(identity.service)
        policy = service.diagnostic_policy()
        blockers = policy.blockers(identity.lifecycle, identity.availability, identity.standing)
        if blockers:
            raise OperationNotAllowed("diagnostic", list(blockers))
        query = CandidateQuery(
            service=service.name,
            standing=policy.standing,
            needs_auth=False,
            among=[identity_id],
            lifecycles=policy.lifecycles,
            availability=policy.availability,
        )
        lease = await self._probe_pool(service).acquire(query=query)
        lease.diagnostic = policy
        try:
            async with self._tx(own=True) as tx:
                await lease._check_fencing(tx)
                await self._emit(
                    tx,
                    EventDraft(
                        "identity.diagnostic.started",
                        actor=actor,
                        service=service.name,
                        identity_id=identity_id,
                        lease_id=lease.lease_id,
                        data={"reason": text},
                    ),
                )
        except BaseException:
            await lease.release()
            raise
        return lease

    @asynccontextmanager
    async def _projection_guard(
        self, lease: Lease, claim: ProviderClaim | None, verdict: str
    ) -> AsyncIterator[None]:
        """Отказ проекции не оставляет операцию в `running` (AR1.1, D-335).

        Оборачивает транзакцию, в которой итог операции и проекция на identity пишутся вместе. При
        исключении транзакция уже откатилась, claim остаётся действующим, поэтому операция
        терминализуется отдельной короткой транзакцией: `failed/projection_failed` с безопасным
        вердиктом в `result`. Исключение пробрасывается прежним; сбой самой терминализации его не
        подменяет.
        """
        try:
            yield
        except Exception as exc:
            if claim is not None:
                await self._fail_projection(lease, claim, verdict, exc)
            raise

    async def _fail_projection(
        self, lease: Lease, claim: ProviderClaim, verdict: str, cause: Exception
    ) -> None:
        try:
            async with self._tx(own=True) as tx:
                await tx.apply_provider_operation(
                    claim,
                    "failed",
                    result={"outcome": verdict, "projection": "failed", "cause": safe_error_code(cause)},
                    error_code=PROJECTION_FAILED,
                    fence=lease.fence,
                    policy=NO_RETRY,
                )
        except Exception:
            logger.warning(
                "не удалось терминализовать операцию аккаунта %s после отказа проекции", lease.identity_id
            )

    async def _finish_probe(
        self,
        lease: Lease,
        claim: ProviderClaim,
        outcome: str,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> None:
        async with self._tx(own=True) as tx:
            await self._apply_operation(tx, lease, claim, outcome, result=result, error_code=error_code)

    async def _apply_probe(
        self, lease: Lease, service: Service, region: str, key: str, result: ProbeResult, claim: ProviderClaim
    ) -> str:
        if region == "verification":

            def step(flow: Any, status: Any, verified: frozenset[str], now: Any) -> Any:
                observation = Observation(
                    result.state,
                    observed_at=result.observed_at or now,
                    source=ChangeSource.PROBE,
                    raw_status=result.raw_status,
                    code=result.code,
                    until=result.until,
                    actor=lease.holder,
                )
                return flow.reconcile(status, observation, now)

            async with (
                self._projection_guard(lease, claim, str(result.state)),
                self._tx(own=True) as tx,
            ):
                await lease._check_fencing(tx)
                await prepare_proxy(tx, lease.identity_id)
                verification_decision = await apply_verification(
                    self,
                    tx,
                    lease.identity_id,
                    key,
                    step,
                    actor=lease.holder,
                    lease_id=lease.lease_id,
                )
                assignment = await finalize_proxy(
                    self,
                    tx,
                    lease.identity_id,
                    lease=lease,
                    actor=lease.holder,
                    reason="verification_probe",
                    proof=projection_proof("verification", key, verification_decision.region),
                    state_accepted=proxy_accepted(verification_decision.region),
                    allow_bind=True,
                )
                await self._apply_operation(
                    tx,
                    lease,
                    claim,
                    "succeeded",
                    result=with_assignment({"outcome": verification_decision.status.state}, assignment),
                )
            return verification_decision.status.state
        state = result.state
        if region == "standing" and state is None and result.code is not None:
            state = service.standing_for_code(result.code)  # коды платформы объявляет сервис (§3.2)
        # итог операции и наблюдение — одна транзакция с проверкой claim и lease fence (D-223)
        async with (
            self._projection_guard(lease, claim, str(state)),
            self._tx(own=True) as tx,
        ):
            await lease._check_fencing(tx)
            await prepare_proxy(tx, lease.identity_id)
            observed_at = result.observed_at or await tx.now()
            region_decision = await apply_region_change(
                self,
                tx,
                lease.identity_id,
                region,
                key,
                Observation(
                    state,
                    observed_at=observed_at,
                    source=ChangeSource.PROBE,
                    raw_status=result.raw_status,
                    code=result.code,
                    until=result.until,
                    actor=lease.holder,
                ),
                lease_id=lease.lease_id,
            )
            outcome: Outcome = region_decision.outcome
            assignment = await finalize_proxy(
                self,
                tx,
                lease.identity_id,
                lease=lease,
                actor=lease.holder,
                reason="region_probe",
                proof=projection_proof(region, key, region_decision),
                state_accepted=proxy_accepted(region_decision),
                allow_bind=True,
            )
            await self._apply_operation(
                tx, lease, claim, "succeeded", result=with_assignment({"outcome": str(outcome)}, assignment)
            )
        return str(outcome)
