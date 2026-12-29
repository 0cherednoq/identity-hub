"""Аренда: эксклюзивное право воркера работать с аккаунтом (ТЗ §3.6, FR-6, G-1).

Аренда держится записью с TTL и heartbeat (FR-6.2), а не открытой транзакцией или advisory lock.
Публичный `lease_id` (UUIDv7), приватный `token` (никогда не логируется, FR-6.4), монотонный `fencing`.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import random
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Generic, cast, overload
from uuid import UUID

from pydantic import BaseModel

from identity_hub._ids import new_id
from identity_hub._space import logger, require_actor_and_reason
from identity_hub.clock import FakeClock
from identity_hub.context import LeaseContext, _current
from identity_hub.diagnostics import DiagnosticPolicy
from identity_hub.domain.credentials import ACTIVE, is_expired, session_event_data, session_mode
from identity_hub.domain.data import validate_model
from identity_hub.domain.fingerprint import value_fingerprint as hash_payload
from identity_hub.domain.idempotency import LEASE_FAMILY, fingerprint, namespace
from identity_hub.domain.payloads import model_from_payload, payload_dict, restore_binary
from identity_hub.domain.redaction import sanitize_text
from identity_hub.domain.regions import Command
from identity_hub.domain.throttling import gcra_take
from identity_hub.enums import (
    AuthState,
    LeaseEndReason,
    LeaseUnavailableReason,
    SessionStatus,
)
from identity_hub.errors import (
    IdempotencyConflict,
    LeaseExpired,
    LeaseLost,
    LeaseRevoked,
    LeaseUnavailable,
    ProxyAssignmentConflict,
    RevisionConflict,
    StaleFencing,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import EventDraft
from identity_hub.formats.proxy import ProxyUrl
from identity_hub.metrics import record_metric
from identity_hub.protocols import CredentialCandidate, TCreds, TSession
from identity_hub.proxy_allocator import ProxyCapacityChanged
from identity_hub.proxy_assignment import ProxyAssignment
from identity_hub.proxy_issuance import (
    ProxyCandidateBlocked,
    ProxyIssuance,
    assignment_fingerprint,
    has_managed_group,
)
from identity_hub.proxy_issuance import (
    issue as issue_proxy,
)
from identity_hub.proxy_issuance import (
    managed as managed_proxy_group,
)
from identity_hub.proxy_issuance import (
    request_base as proxy_request_base,
)
from identity_hub.proxy_issuance import (
    validate_replay as validate_proxy_replay,
)
from identity_hub.state import DEFAULT_SLOT, apply_region_change
from identity_hub.store.base import (
    CandidateQuery,
    IdempotencyClaim,
    IdempotencyRequest,
    IdentityRow,
    LeaseCounters,
    LeaseFence,
    LeaseRenewal,
    LeaseRow,
    ProxyAllocationRow,
    ProxyGroupRow,
    ProxyRow,
    StoreTx,
    expiry_reason,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from identity_hub.api.data import LeaseData
    from identity_hub.auth import SessionAdoptionResult, SessionVerificationResult
    from identity_hub.operation import Operation
    from identity_hub.pool import Pool
    from identity_hub.service import Service
    from identity_hub.verifications import Verification

__all__ = ["Lease", "OnLost", "acquire", "lease_scope"]


OnLost = Callable[[], Any]
"""Колбэк потери аренды: синхронный или async (например, `client.disconnect`)."""
OnYieldRequested = Callable[[], Any]
"""Колбэк кооперативного запроса уступить аренду."""

HEARTBEAT_RETRY_BASE = 0.5
"""Пауза перед первым повтором неудачного heartbeat, секунды; дальше удваивается."""
HEARTBEAT_MIN_BUDGET = 1.0
"""Время, которое повтор heartbeat оставляет самой попытке, если дедлайн это позволяет."""
RELEASE_TIMEOUT = 10.0
"""Сколько освобождение аренды ждёт записи в БД, даже если владеющую задачу отменяют."""
PROXY_EXHAUSTED_INTERVAL = 60.0
"""Не чаще одного события `proxy.pool.exhausted` на пул в процессе за этот интервал, секунды."""


def _end_reason(reason: LeaseEndReason | str) -> LeaseEndReason:
    try:
        return LeaseEndReason(reason)
    except ValueError:
        allowed = ", ".join(item.value for item in LeaseEndReason)
        raise ValidationFailed(f"причина завершения аренды — одно из: {allowed}") from None


class Lease(Generic[TCreds, TSession]):  # noqa: UP046 - defaults preserve unparameterized API
    """Эксклюзивная аренда аккаунта.

    Внутри `async with pool.lease()` фоновая задача продлевает аренду каждые `heartbeat`
    на отдельной транзакции (T-2). Если продлить не удалось за `TTL − safety_margin`
    (по `time.monotonic()`), аренда считается потерянной раньше, чем её сможет взять другой
    воркер (G-1.2): вызывается `on_lost`, блок прерывается, наружу выходит `LeaseLost` (D-112).
    """

    def __init__(
        self,
        pool: Pool[TCreds, TSession],
        row: LeaseRow,
        identity: IdentityRow,
        proxy: ProxyRow | None = None,
        allocation: ProxyAllocationRow | None = None,
    ) -> None:
        self.pool = pool
        self.proxy_info = proxy
        self._proxy_allocation = allocation
        self._row = row
        self._token = row.token  # приватный: только для продления и освобождения
        self.identity = replace(
            identity, profile=restore_binary(identity.profile), attributes=restore_binary(identity.attributes)
        )
        self._counters = LeaseCounters.empty()
        self._lost: str | None = None
        self._revoked_on_release = False
        self._revoke_task: asyncio.Task[None] | None = None  # отзыв в этом же процессе (D-213)
        self._yield_task: asyncio.Task[None] | None = None
        self._closed = False
        self._last_ok = pool.space.hub.clock.monotonic()
        self._hold_cutoff = self._cutoff_of(row)
        self._last_flush = self._last_ok  # последняя запись времени и счётчиков в историю (D-210)
        self._started_at = self._last_ok
        self._owner: asyncio.Task[Any] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._on_lost: OnLost | None = None
        self._on_yield_requested: OnYieldRequested | None = None
        self._cancelled_by_us = False
        self._released = False
        self._on_lost_fired = False
        # диагностическая аренда (D-335): гейт пробы использует политику сервиса, а не правило нагрузки
        self.diagnostic: DiagnosticPolicy | None = None
        self._renew_lock = asyncio.Lock()
        self._throttle_initial: dict[str, datetime | None] = {}
        self._throttle_taken: dict[str, datetime] = {}
        self._throttle_locks: dict[str, asyncio.Lock] = {}
        # слот → ревизия записи, которую эта аренда прочитала или записала последней (D-357)
        self._session_revisions: dict[str, int] = {}

    # --------------------------------------------------------- свойства

    @property
    def lease_id(self) -> UUID:
        return self._row.lease_id

    @property
    def identity_id(self) -> UUID:
        return self._row.identity_id

    @property
    def fencing(self) -> int:
        return self._row.fencing

    @property
    def exclusive(self) -> bool:
        """Аренда выдана при лимите сервиса 1: других держателей у аккаунта нет (D-354).

        Признак зафиксирован при захвате и не меняется, если лимит сервиса сменили на лету.
        """
        return self._row.exclusive

    @property
    def expires_at(self) -> datetime:
        return self._row.expires_at

    @property
    def acquired_at(self) -> datetime:
        return self._row.acquired_at

    @property
    def hold_deadline(self) -> datetime | None:
        """Потолок удержания: позже этого момента аренда не продлевается. `None` — потолка нет."""
        return self._row.hold_deadline

    @property
    def purpose(self) -> str | None:
        """Метка вида работы, с которой взята аренда."""
        return self._row.purpose

    @property
    def ref(self) -> str | None:
        """Ссылка на задачу держателя."""
        return self._row.ref

    @property
    def priority(self) -> int:
        return self._row.priority

    @property
    def yield_requested(self) -> bool:
        """Запрошена ли кооперативная уступка более приоритетному арендатору."""
        return self._row.yield_requested_at is not None

    @property
    def service(self) -> str:
        return self.pool.service.name

    @property
    def holder(self) -> str:
        return self._row.holder

    @property
    def proxy_id(self) -> UUID | None:
        return self._row.proxy_id

    @property
    def proxy_allocation_id(self) -> UUID | None:
        return self._row.proxy_allocation_id

    @property
    def proxy_assignment_state(self) -> str | None:
        """Снимок назначения на момент выдачи/подтверждения; не live-запрос к БД."""
        return self._proxy_allocation.state if self._proxy_allocation else None

    async def confirm_proxy(self, *, reason: str) -> ProxyAssignment:
        """Подтвердить proxy текущей аренды по её fence и правилам; повтор не занимает второе место."""
        return await self._confirm_proxy(reason=reason)

    def using(self, session: AsyncSession) -> LeaseProxyConfirmation[TCreds, TSession]:
        """Связать только подтверждение с транзакцией приложения; результат не меняет snapshot Lease."""
        if session is None:
            raise ValidationFailed("confirm_proxy.using requires session")
        return LeaseProxyConfirmation(self, session)

    async def _confirm_proxy(self, *, reason: str, session: AsyncSession | None = None) -> ProxyAssignment:
        from identity_hub.proxy_confirmation import confirm_assignment

        self.check()
        actor, reason = require_actor_and_reason(self.holder, reason, "подтверждение proxy")
        allocation_id = self.proxy_allocation_id
        if allocation_id is None:
            raise ValidationFailed("lease has no managed proxy allocation")
        space = self.pool.space
        try:
            async with space.hub._store.transaction(await space.ref(), session=session) as tx:
                row = await confirm_assignment(
                    space, tx, self.pool, self.fence, allocation_id, actor=actor, reason=reason
                )
        except ProxyAssignmentConflict as exc:
            record_metric(
                space.hub.metrics,
                "counter",
                "identity_hub_failures_total",
                space=space.slug,
                service=self.pool.service.name,
                scope="proxy_confirm",
                reason=exc.reason,
            )
            raise
        if session is None:
            self._proxy_allocation = row  # Только после успешного commit собственной транзакции.
        return ProxyAssignment.from_row(row)

    @property
    def proxy(self) -> ProxyUrl | None:
        """URL прокси аренды с логином и паролем: строка для клиента платформы — `lease.proxy.reveal()`."""
        url = self._proxy_url()
        if url is None:
            return None
        return ProxyUrl(url)

    def _proxy_url(self) -> str | None:
        self.check()
        if self.proxy_info is None:
            return None
        return self.pool.space._proxy_url_of(self.proxy_info)  # type: ignore[attr-defined, no-any-return]

    @property
    def lost(self) -> bool:
        return self._lost is not None or self._deadline_passed()

    @property
    def context(self) -> LeaseContext:
        return LeaseContext(self.lease_id, self.identity_id, self.service, self.pool.name, self.holder)

    def check(self) -> None:
        """Бросить LeaseLost, если аренда потеряна или уже освобождена (для участков без await)."""
        if self._closed:  # release() вызван: работать под арендой нельзя, даже если запись не прошла
            raise LeaseLost(self.lease_id, self._lost or "released")
        if self._deadline_passed() and self._lost is None:
            self._lost = self._deadline_reason()
        if self._lost is not None:
            raise LeaseLost(self.lease_id, self._lost)

    def __repr__(self) -> str:
        return (
            f"Lease(lease_id={self.lease_id}, identity_id={self.identity_id}, "
            f"pool={self.pool.name!r}, fencing={self.fencing})"
        )

    # --------------------------------------------------------- heartbeat и самоограждение

    def _deadline(self) -> float:
        timing = self.pool.timing
        deadline = self._last_ok + (timing.ttl - timing.safety_margin).total_seconds()
        return deadline if self._hold_cutoff is None else min(deadline, self._hold_cutoff)

    def _cutoff_of(self, row: LeaseRow) -> float | None:
        """Момент по монотонным часам, когда держатель сам признаёт аренду потерянной по потолку.

        Это `hold_deadline − safety_margin`: раньше, чем аккаунт сможет взять другой (G-1.2). Остаток
        берётся меньший из двух — от времени захвата и от локальных часов: расхождение часов с БД
        сдвигает потерю только в безопасную сторону.
        """
        if row.hold_deadline is None:
            return None
        clock = self.pool.space.hub.clock
        left = min(row.hold_deadline - row.acquired_at, row.hold_deadline - clock.now())
        return clock.monotonic() + (left - self.pool.timing.safety_margin).total_seconds()

    def _hold_passed(self) -> bool:
        return self._hold_cutoff is not None and self.pool.space.hub.clock.monotonic() >= self._hold_cutoff

    def _deadline_reason(self) -> str:
        return str(LeaseEndReason.MAX_HOLD) if self._hold_passed() else "heartbeat"

    def _deadline_passed(self) -> bool:
        return self.pool.space.hub.clock.monotonic() >= self._deadline()

    async def renew(self) -> datetime:
        """Внеочередно продлить аренду и вернуть новый ``expires_at``.

        Для аренды из :meth:`Pool.acquire` этот метод заменяет фоновый heartbeat: вызывающий код
        должен повторять его чаще, чем истечёт локальный safety deadline. Внутри
        ``async with pool.lease()`` вызов допустим и использует тот же путь, что heartbeat.
        """
        self.check()
        renewal = await self._extend()
        if renewal.expires_at is None:
            reason = _lost_reason(renewal.end_reason)
            self._lost = reason
            await self._fire_on_lost()
            raise _lost_error(reason)(self.lease_id, reason)
        self._last_ok = self.pool.space.hub.clock.monotonic()
        self._row = replace(
            self._row,
            expires_at=renewal.expires_at,
            yield_requested_at=(self._row.yield_requested_at or self._row.acquired_at)
            if renewal.yield_requested
            else None,
        )
        if renewal.yield_requested:
            await self._fire_on_yield_requested()
        return renewal.expires_at

    def _start(self, on_lost: OnLost | None, on_yield_requested: OnYieldRequested | None = None) -> None:
        self._on_lost = on_lost
        self._on_yield_requested = on_yield_requested
        self._owner = asyncio.current_task()
        self.pool.space.hub._live_leases[self.lease_id] = self  # отзыв в этом процессе будит heartbeat
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"ih-heartbeat-{self.lease_id}"
        )

    async def _heartbeat_loop(self) -> None:
        clock = self.pool.space.hub.clock
        interval = self.pool.timing.heartbeat.total_seconds()
        failures = 0
        while not self._closed:
            remaining = self._deadline() - clock.monotonic()
            if failures == 0:
                # от последнего подтверждения, а не от запуска задачи: под FakeClock задача может
                # впервые получить ход уже после сдвига времени
                pause = min(self._last_ok + interval - clock.monotonic(), remaining)
            else:
                # После сбоя не ждём полный интервал: следующая попытка пришлась бы на сам дедлайн
                # и один короткий сбой БД отменял бы все аренды воркера (R1-03).
                backoff = min(interval, HEARTBEAT_RETRY_BASE * 2 ** (failures - 1))
                pause = min(backoff, remaining - min(HEARTBEAT_MIN_BUDGET, remaining / 2))
            await clock.idle(max(0.0, pause))  # под FakeClock будит advance(), а не реальное время
            if self._closed:
                return
            if self._hold_passed():  # потолок удержания: heartbeat идёт, но срок больше не растёт
                await self._mark_lost(str(LeaseEndReason.MAX_HOLD))
                return
            sent_at = clock.monotonic()
            confirmed = False
            try:
                # одна попытка не забирает весь остаток: зависший запрос оставляет время на повтор
                budget = min(self._deadline() - sent_at, max(interval, HEARTBEAT_MIN_BUDGET))
                # A jump of the virtual clock can consume the whole budget before the
                # task gets a turn. Keep a real I/O timeout above the Windows timer tick.
                if isinstance(clock, FakeClock):
                    budget = max(budget, HEARTBEAT_MIN_BUDGET)
                renewal = await asyncio.wait_for(self._extend(), timeout=max(0.001, budget))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # без traceback и текста: в ошибке БД бывают параметры запроса с token аренды (S-8)
                logger.warning("heartbeat аренды %s не прошёл: %s", self.lease_id, describe_error(exc))
                failures += 1
            else:
                if renewal.expires_at is None:  # аренды с нашим token больше нет
                    await self._mark_lost(_lost_reason(renewal.end_reason))
                    return
                confirmed = True
                failures = 0
                self._last_ok = max(self._last_ok, sent_at)
                self._row = replace(
                    self._row,
                    expires_at=renewal.expires_at,
                    yield_requested_at=(self._row.yield_requested_at or self._row.acquired_at)
                    if renewal.yield_requested
                    else None,
                )
                if renewal.yield_requested:
                    await self._fire_on_yield_requested()
            if not confirmed and self._deadline_passed():
                await self._mark_lost(self._deadline_reason())
                return

    def _revoked_elsewhere(self) -> None:
        """Аренду отозвали в этом же процессе: потеря сразу, как если бы её нашёл heartbeat (D-213)."""
        if asyncio.current_task() is self._owner:
            return  # отзыв изнутри своего же блока: владелец знает о нём, потерю найдёт heartbeat
        if self._lost is None and not self._closed:
            self._revoke_task = asyncio.create_task(
                self._mark_lost("revoked"), name=f"ih-revoked-{self.lease_id}"
            )

    def _yield_requested_elsewhere(self, *, forced: bool = False) -> None:
        """Немедленно доставить локальному держателю запрос или принудительный отзыв."""
        if self._closed:
            return
        if forced:
            self._revoke_task = asyncio.create_task(
                self._mark_lost("yielded"), name=f"ih-yielded-{self.lease_id}"
            )
            return
        if self._row.yield_requested_at is None:
            self._row = replace(self._row, yield_requested_at=self.pool.space.hub.clock.now())
        self._yield_task = asyncio.create_task(
            self._fire_on_yield_requested(), name=f"ih-yield-requested-{self.lease_id}"
        )

    async def _fire_on_yield_requested(self) -> None:
        callback, self._on_yield_requested = self._on_yield_requested, None
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("on_yield_requested аренды %s завершился ошибкой", self.lease_id)

    async def _flush_logs(self, *, final: bool = False) -> None:
        """Пачка логов аренды в ih_lease_logs (FR-12.2). Ошибка записи не влияет на аренду."""
        sink = self.pool.space.hub.lease_log_sink
        entries = sink.drain(self.lease_id, final=final)
        if not entries:
            return
        try:
            async with self.pool.space._tx(own=True) as tx:
                await tx.insert_lease_logs(
                    [
                        {
                            "lease_id": e.lease_id,
                            "identity_id": e.identity_id,
                            "ts": e.ts,
                            "level": e.level,
                            "message": e.message,
                            "fields": e.fields,
                        }
                        for e in entries
                    ]
                )
        except Exception:
            logging.getLogger("identity_hub.sink").debug("sink ih_lease_logs недоступен", exc_info=True)

    async def _extend(self) -> LeaseRenewal:
        async with self._renew_lock:
            return await self._extend_unlocked()

    async def _extend_unlocked(self) -> LeaseRenewal:
        await self._flush_logs()
        clock = self.pool.space.hub.clock
        started = clock.monotonic()
        # история и счётчики — раз в stats_flush: между ними heartbeat меняет только ih_leases (HOT)
        flush = started - self._last_flush >= self.pool.timing.stats_flush.total_seconds()
        if not flush:
            # продление без истории — пачкой вместе с другими арендами процесса (D-211)
            return await self.pool.space.hub._heartbeats.renew(
                self._row.token, self.pool.timing.ttl.total_seconds()
            )
        counters, self._counters = self._counters, LeaseCounters.empty()
        try:
            async with self.pool.space._tx(own=True) as tx:
                renewal = await tx.extend_lease(
                    self._row,
                    self.pool.timing.ttl.total_seconds(),
                    counters,
                    flush=flush,
                )
        except BaseException:
            self._merge_back(counters)
            raise
        if renewal.expires_at is not None:
            self._last_flush = started
        return renewal

    def _merge_back(self, counters: LeaseCounters) -> None:
        for kind, n in counters.operations.items():
            self._counters.operations[kind] = self._counters.operations.get(kind, 0) + n
        self._counters.succeeded += counters.succeeded
        self._counters.failed += counters.failed
        self._counters.last_error = self._counters.last_error or counters.last_error

    async def _mark_lost(self, reason: str) -> None:
        if self._lost is None:
            self._lost = reason
            logger.warning("аренда %s потеряна: %s", self.lease_id, reason)
        await self._fire_on_lost()
        # Отмена нужна, чтобы прервать тело `async with`. Если тело уже вышло и аренда
        # освобождается (`_closed`), отменять нечего: отмена попала бы в само освобождение, и
        # вызывающий получил бы CancelledError вместо LeaseLost.
        if self._owner is not None and not self._owner.done() and not self._closed:
            self._cancelled_by_us = True
            self._owner.cancel(f"identity_hub: аренда {self.lease_id} потеряна")

    async def _fire_on_lost(self) -> None:
        """Вызвать on_lost ровно один раз, каким бы путём ни обнаружилась потеря (heartbeat или check())."""
        if self._on_lost_fired:
            return
        self._on_lost_fired = True
        self.pool.space.hub._record_lease_loss(self.pool.space.slug, self.holder)
        if self._on_lost is None:
            return
        try:
            result = self._on_lost()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("on_lost аренды %s завершился ошибкой", self.lease_id)

    async def _stop_heartbeat(self) -> None:
        self._closed = True
        task = self._heartbeat_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # --------------------------------------------------------- счётчики (P4.2)

    def _count(self, kind: str, *, ok: bool, error: str | None = None) -> None:
        self._counters.operations[kind] = self._counters.operations.get(kind, 0) + 1
        if ok:
            self._counters.succeeded += 1
        else:
            self._counters.failed += 1
            self._counters.last_error = error

    # --------------------------------------------------------- операции (FR-7)

    def operation(
        self, kind: str, *, key: str | None = None
    ) -> contextlib.AbstractAsyncContextManager[Operation]:
        """`async with lease.operation("send") as op:` — проверка, квота до вызова платформы, результат."""
        from identity_hub.operation import operation_scope

        return operation_scope(self, kind, key)

    async def throttle(self, name: str, *, wait: bool = True) -> timedelta:
        """Занять GCRA-слот; при ``wait=False`` вернуть задержку, не занимая будущий слот."""
        try:
            limit = self.pool.service.throttles[name]
        except KeyError:
            raise ValidationFailed(f"сервис {self.service}: неизвестный троттлинг {name!r}") from None
        lock = self._throttle_locks.setdefault(name, asyncio.Lock())
        async with lock:
            while True:
                self.check()
                if not self.exclusive:  # держателей несколько: общий счётчик в БД
                    async with self.pool.space._tx(own=True) as tx:
                        seconds = await tx.take_shared_throttle(
                            self.identity_id,
                            name,
                            limit.interval.total_seconds(),
                            limit.burst,
                        )
                    delay = timedelta(seconds=seconds)
                    if delay <= timedelta(0):
                        return timedelta(0)
                    if not wait:
                        return delay
                    await self.pool.space.hub.clock.sleep(delay.total_seconds())
                    continue
                if name not in self._throttle_initial:
                    async with self.pool.space._tx(own=True) as tx:
                        await self._check_fencing(tx)
                        state = await tx.get_throttle_state(self.identity_id, (name,))
                        unclean = await tx.get_throttle_recovery_end(self.identity_id)
                    self.check()
                    initial = state.get(name)
                    if unclean is not None:
                        bound = unclean + limit.interval * limit.burst
                        initial = max(initial, bound) if initial is not None else bound
                    self._throttle_initial[name] = initial
                now = self.pool.space.hub.clock.now()
                delay, tat = gcra_take(
                    now, self._throttle_taken.get(name) or self._throttle_initial[name], limit
                )
                if delay <= timedelta(0):
                    self._throttle_taken[name] = tat
                    return timedelta(0)
                if not wait:
                    return delay
                await self.pool.space.hub.clock.sleep(delay.total_seconds())

    @property
    def data(self) -> LeaseData:
        """Данные аккаунта с проверкой владения арендой."""
        from identity_hub.api.data import LeaseData

        return LeaseData(self)

    def verification(self, factor: str) -> Verification:
        """Фактор верификации под арендой (FR-10): start/submit/reconcile/…."""
        from identity_hub.verifications import Verification

        return Verification(self, factor)

    # --------------------------------------------------------- секреты и сессии (FR-5.2, 5.3, 5.6)

    @overload
    async def credentials[M: BaseModel](self, *, schema: type[M]) -> M | None: ...

    @overload
    async def credentials(self, *, schema: None = None) -> TCreds | None: ...

    async def credentials(self, *, schema: type[BaseModel] | None = None) -> BaseModel | None:
        """Значение записи credentials `default` — только под арендой (FR-5.2, D-216)."""
        return await self.credential(schema=schema)

    @overload
    async def credential[M: BaseModel](
        self, kind: str = "default", name: str = "default", *, schema: type[M]
    ) -> M | None: ...

    @overload
    async def credential(
        self, kind: str = "default", name: str = "default", *, schema: None = None
    ) -> TCreds | None: ...

    async def credential(
        self,
        kind: str = "default",
        name: str = "default",
        *,
        schema: type[BaseModel] | None = None,
    ) -> BaseModel | None:
        """Запись credentials по виду и имени под полным fence (IMP-09, D-216).

        `None` — записи нет, она выключена, отозвана или её срок вышел.
        """
        self.check()
        model_schema = self._credential_schema(kind, schema)
        async with self.pool.space._tx(own=True) as tx:
            await self._check_ownership(tx)
            found = await tx.get_credential(self.identity_id, kind, name)
            now = await tx.now()
        if (
            found is None
            or found[1].lifecycle != ACTIVE
            or is_expired(found[1].lifecycle, found[1].expires_at, now)
        ):
            return None
        return model_from_payload(model_schema, found[0])

    @overload
    async def active_credential[M: BaseModel](
        self, kind: str = "default", *, schema: type[M]
    ) -> CredentialCandidate[M] | None: ...

    @overload
    async def active_credential(
        self, kind: str = "default", *, schema: None = None
    ) -> CredentialCandidate[TCreds] | None: ...

    async def active_credential(
        self, kind: str = "default", *, schema: type[BaseModel] | None = None
    ) -> CredentialCandidate[BaseModel] | None:
        """Первая пригодная запись вида с ключом: active, не истекла и не отклонена."""
        return await self._active_credential(kind, schema=schema, excluded=frozenset())

    async def _active_credential(
        self,
        kind: str,
        *,
        schema: type[BaseModel] | None,
        excluded: frozenset[str],
    ) -> CredentialCandidate[BaseModel] | None:
        self.check()
        model_schema = self._credential_schema(kind, schema)
        async with self.pool.space._tx(own=True) as tx:
            await self._check_ownership(tx)
            rows = await tx.list_credentials(self.identity_id)
            now = await tx.now()
            row = next(
                (
                    item
                    for item in sorted(rows, key=lambda candidate: candidate.name)
                    if item.kind == kind
                    and item.name not in excluded
                    and item.lifecycle == ACTIVE
                    and not is_expired(item.lifecycle, item.expires_at, now)
                    and item.last_rejected_at is None
                ),
                None,
            )
            found = await tx.get_credential(self.identity_id, row.kind, row.name) if row is not None else None
        if row is None or found is None:
            return None
        value = model_from_payload(model_schema, found[0])
        return CredentialCandidate(row.kind, row.name, value)

    def _credential_schema(self, kind: str, schema: type[BaseModel] | None) -> type[BaseModel]:
        expected = self.pool.service.credential_schema(kind)
        if schema is not None and schema is not expected:
            raise ValidationFailed(f"schema credentials {kind!r} не совпадает со схемой сервиса")
        return schema or expected

    async def active_credentials(self) -> dict[tuple[str, str], BaseModel]:
        """Все активные записи credentials с непрошедшим сроком: `(kind, name) → модель` (D-216)."""
        self.check()
        async with self.pool.space._tx(own=True) as tx:
            await self._check_ownership(tx)
            rows = await tx.list_credentials(self.identity_id)
            now = await tx.now()
            usable = [
                row
                for row in rows
                if row.lifecycle == ACTIVE
                and not is_expired(row.lifecycle, row.expires_at, now)
                and row.last_rejected_at is None
            ]
            payloads = [await tx.get_credential(self.identity_id, row.kind, row.name) for row in usable]
        result: dict[tuple[str, str], BaseModel] = {}
        for row, found in zip(usable, payloads, strict=True):
            if found is None:
                continue
            schema = self.pool.service.credential_schema(row.kind)
            result[(row.kind, row.name)] = model_from_payload(schema, found[0])
        return result

    @overload
    async def session[M: BaseModel](self, slot: str = DEFAULT_SLOT, *, schema: type[M]) -> M | None: ...

    @overload
    async def session(self, slot: str = DEFAULT_SLOT, *, schema: None = None) -> TSession | None: ...

    async def session(
        self, slot: str = DEFAULT_SLOT, *, schema: type[BaseModel] | None = None
    ) -> BaseModel | None:
        """Действующая сессия слота или None."""
        model_schema = self._session_schema(slot, schema)
        return await self._stored_session(slot, valid_only=True, schema=model_schema)

    def _session_schema(self, slot: str, schema: type[BaseModel] | None) -> type[BaseModel]:
        expected = self.pool.service.session_schema(slot)
        if schema is not None and schema is not expected:
            raise ValidationFailed(f"schema session {slot!r} не совпадает со схемой сервиса")
        return schema or expected

    async def _stored_session(
        self, slot: str, *, valid_only: bool, schema: type[BaseModel] | None = None
    ) -> BaseModel | None:
        """Сессия слота; `valid_only=False` — и признанная недействительной (для повторного входа)."""
        return (await self._read_session(slot, valid_only=valid_only, schema=schema))[0]

    async def _read_session(
        self, slot: str, *, valid_only: bool, schema: type[BaseModel] | None = None
    ) -> tuple[BaseModel | None, int]:
        """Значение и ревизия записи слота одним чтением; ревизия запоминается арендой (D-357)."""
        self.check()
        async with self.pool.space._tx(own=True) as tx:
            await self._check_ownership(tx)
            found = await tx.get_session_record(self.identity_id, slot)
        revision = found[2] if found is not None else 0
        self._session_revisions[slot] = revision
        if found is None or (valid_only and found[1] != SessionStatus.VALID):
            return None, revision
        model = model_from_payload(schema or self.pool.service.session_schema(slot), found[0])
        return model, revision

    async def session_with_revision(
        self, slot: str = DEFAULT_SLOT, *, schema: type[BaseModel] | None = None
    ) -> tuple[BaseModel | None, int]:
        """Действующая сессия слота и ревизия её записи — одним чтением.

        Ревизия `0` — записи нет. Значение `None` при ненулевой ревизии — запись есть, но
        признана недействительной. Пара согласована: `session()` и `session_revision()` двумя
        вызовами могут вернуть значение одной записи и ревизию другой.
        """
        return await self._read_session(slot, valid_only=True, schema=self._session_schema(slot, schema))

    async def session_revision(self, slot: str = DEFAULT_SLOT) -> int:
        """Ревизия текущей записи слота; ``0``, если текущей сессии нет."""
        self.check()
        async with self.pool.space._tx(own=True) as tx:
            await self._check_ownership(tx)
            return await self._session_revision(tx, slot)

    async def _session_revision(self, tx: StoreTx, slot: str) -> int:
        history = await tx.session_history(self.identity_id, slot)
        current = next(
            (row for row in reversed(history) if row.status != SessionStatus.REVOKED),
            None,
        )
        return 0 if current is None else current.revision

    async def save_session(
        self,
        session: BaseModel | Mapping[str, Any],
        slot: str = DEFAULT_SLOT,
        *,
        expires_at: datetime | None = None,
        mode: str = "in_place",
        expected_revision: int | None = None,
    ) -> None:
        """Сохранить сессию слота; запись устаревшей аренды — StaleFencing (FR-5.3, G-1.4).

        `mode="in_place"` обновляет текущую запись слота, `"replace"` создаёт новую и отзывает
        прежнюю — она остаётся в истории (IMP-10, D-219).

        `expected_revision` — записать, только если ревизия записи слота не изменилась; иначе
        `RevisionConflict`. `0` — «создать, если записи нет». Сравнение выполняется под
        блокировкой записи (D-357).

        Аренда, у которой могут быть соседи (`exclusive is False`), пишет только условно: без
        `expected_revision` берётся ревизия, которую она сама прочитала (`session()`,
        `session_with_revision()`) или записала последней. Слот не читался — `ValidationFailed`:
        запись вслепую затёрла бы сессию, обновлённую другим держателем. Эксклюзивная аренда
        без `expected_revision` ревизию не сверяет — соседей у неё нет.
        """
        self.check()
        mode = session_mode(mode)
        if expected_revision is None and not self.exclusive:
            if slot not in self._session_revisions:
                raise ValidationFailed(
                    f"session {slot!r}: аренда с несколькими держателями пишет слот только после "
                    "его чтения или с явным expected_revision"
                )
            expected_revision = self._session_revisions[slot]
        payload, inferred_expiry, value_fingerprint = self._prepare_session(
            session, slot
        )  # до открытия транзакции (T-5)
        if expires_at is None:
            expires_at = inferred_expiry
        async with self.pool.space._tx(own=True) as tx:
            await self._check_fencing(tx)
            await self._write_session(
                tx,
                payload,
                slot,
                mode=mode,
                expires_at=expires_at,
                value_fingerprint=value_fingerprint,
                expected_revision=expected_revision,
            )

    async def _invalidate_session(self, slot: str, *, expected_revision: int | None = None) -> bool:
        """Invalidate the current slot under this lease's fence (integration primitive)."""
        self.check()
        async with self.pool.space._tx(own=True) as tx:
            await self._check_fencing(tx)
            actual_revision = await self._session_revision(tx, slot)
            if expected_revision is not None and expected_revision != actual_revision:
                raise RevisionConflict(
                    "session",
                    f"{self.identity_id}/{slot}",
                    expected_revision,
                    actual_revision,
                )
            if actual_revision == 0:
                return False
            await tx.set_session_status(self.identity_id, slot, SessionStatus.INVALIDATED)
            await self.pool.space._emit(
                tx,
                EventDraft(
                    "identity.session.updated",
                    actor=self.holder,
                    service=self.service,
                    identity_id=self.identity_id,
                    lease_id=self.lease_id,
                    data={"slot": slot, "mode": "invalidate"},
                ),
            )
            return True

    @contextlib.asynccontextmanager
    async def playwright_context(self, browser: Any, **options: Any) -> AsyncIterator[Any]:
        """Открыть Playwright context с сессией/профилем/прокси и сохранить state при выходе."""
        from identity_hub.formats import BrowserFingerprint, BrowserSession

        stored: BaseModel | None = await self.session()
        if stored is None:
            stored = BrowserSession()
        if not isinstance(stored, BrowserSession):
            raise ValidationFailed("playwright_context требует BrowserSession в default slot")
        defaults: dict[str, Any] = {"storage_state": stored.dump.playwright()}
        fingerprint_data = self.identity.profile.get("fingerprint")
        if fingerprint_data is not None:
            fingerprint = BrowserFingerprint.model_validate(fingerprint_data)
        proxy = self.proxy
        if fingerprint_data is not None:
            defaults.update(fingerprint.dump.playwright_context(proxy=proxy))
        elif proxy is not None:
            defaults["proxy"] = proxy.dump.playwright()
        defaults.update(options)
        context = browser.new_context(**defaults)
        if inspect.isawaitable(context):
            context = await context
        try:
            yield context
        finally:
            try:
                try:
                    state = context.storage_state(indexed_db=True)
                except TypeError:  # Playwright до поддержки indexed_db
                    state = context.storage_state()
                if inspect.isawaitable(state):
                    state = await state
                await self.save_session(BrowserSession.load.playwright(state))
            finally:
                closed = context.close()
                if inspect.isawaitable(closed):
                    await closed

    async def selenium_apply(self, driver: Any) -> None:
        """Перейти на каждый host и добавить его cookie через WebDriver без зависимости Selenium."""
        from identity_hub.formats import BrowserSession, Cookies

        stored: BaseModel | None = await self.session()
        if stored is None:
            return
        if not isinstance(stored, BrowserSession):
            raise ValidationFailed("selenium_apply требует BrowserSession в default slot")
        by_domain: dict[str, list[Any]] = {}
        for cookie in stored.cookies:
            by_domain.setdefault(cookie.domain, []).append(cookie)
        for domain, cookies in by_domain.items():
            navigated = driver.get(f"https://{domain}/")
            if inspect.isawaitable(navigated):
                await navigated
            for row in Cookies(cookies).dump.selenium():
                added = driver.add_cookie(row)
                if inspect.isawaitable(added):
                    await added

    def _prepare_session(
        self, session: BaseModel | Mapping[str, Any], slot: str
    ) -> tuple[Any, datetime | None, str]:
        service = self.pool.service
        model = validate_model(
            service.session_schema(slot), service.session_input(slot, session), f"session {slot}"
        )
        return (
            payload_dict(model),
            service.session_expiry(model),
            hash_payload(model),
        )

    async def _write_session(
        self,
        tx: StoreTx,
        payload: Any,
        slot: str,
        *,
        mode: str,
        expires_at: datetime | None = None,
        value_fingerprint: str | None = None,
        expected_revision: int | None = None,
    ) -> None:
        """Запись сессии и событие `session.saved` в транзакции вызывающего (fence уже проверен).

        Без `expected_revision` запись безусловная: так пишут внутренние сценарии библиотеки
        (вход, принятие сессии), которые владеют слотом на время своей аренды.
        """
        written = await tx.put_session(
            self.identity_id,
            slot,
            payload,
            fencing=self.fencing,
            expires_at=expires_at,
            mode=mode,
            value_fingerprint=value_fingerprint,
            expected_revision=expected_revision,
        )
        if written is None:
            raise StaleFencing(self.identity_id, self.fencing)
        # Ревизия собственной записи — основа следующей. Запоминается до commit: при откате
        # транзакции следующая запись получит RevisionConflict и перечитает слот.
        self._session_revisions[slot] = written.revision
        await self.pool.space._emit(
            tx,
            EventDraft(
                "session.saved",
                actor=self.holder,
                service=self.service,
                identity_id=self.identity_id,
                lease_id=self.lease_id,
                data=session_event_data(slot, mode, written),
            ),
        )

    async def adopt_session(
        self, slot: str = DEFAULT_SLOT, *, activate: bool = False, actor: str | None = None
    ) -> SessionAdoptionResult:
        """Проверить slot и атомарно принять его как canonical `default` — под этой арендой.

        То же, что `space.auth.adopt_session`, но без собственного захвата: несколько слотов
        проверяются подряд под одной арендой, и цепочка работает при любом лимите держателей.
        `actor` по умолчанию — держатель аренды.
        """
        space: Any = self.pool.space
        result: SessionAdoptionResult = await space._adopt_session_on_lease(
            self, slot, actor=actor or self.holder, activate=activate
        )
        return result

    async def verify_session(
        self, slot: str = DEFAULT_SLOT, *, actor: str | None = None
    ) -> SessionVerificationResult:
        """Сетевой вердикт slot под этой арендой; то же, что `space.auth.verify_session`."""
        space: Any = self.pool.space
        result: SessionVerificationResult = await space._verify_session_on_lease(
            self, slot, actor=actor or self.holder
        )
        return result

    async def mark_authenticated(self, slot: str = DEFAULT_SLOT) -> None:
        """Вход выполнен пользователем сам (без Authenticator, FR-5.6): auth → authenticated."""
        from identity_hub.proxy_finalization import accepted, finalize, prepare, projection_proof

        self.check()
        async with self.pool.space._tx(own=True) as tx:
            await self._check_fencing(tx)
            await prepare(tx, self.identity_id)
            decision = await apply_region_change(
                self.pool.space,
                tx,
                self.identity_id,
                "auth",
                slot,
                Command(AuthState.AUTHENTICATED, actor=self.holder),
                lease_id=self.lease_id,
            )
            await finalize(
                self.pool.space,
                tx,
                self.identity_id,
                lease=self,
                actor=self.holder,
                reason="mark_authenticated",
                proof=projection_proof("auth", slot, decision),
                state_accepted=accepted(decision),
                allow_bind=True,
            )

    @property
    def fence(self) -> LeaseFence:
        """Кому принадлежит аренда: запись от её имени принимается при полном совпадении (IMP-05)."""
        row = self._row
        return LeaseFence(row.identity_id, row.lease_id, row.token, row.fencing)

    async def _check_ownership(self, tx: StoreTx) -> None:
        """Чтение секрета: аренда жива и наша (R2-S05), без блокировки строки."""
        await tx.check_fence(self.fence, lock=False)

    async def _check_fencing(self, tx: StoreTx) -> None:
        """Запись от имени аренды: полный fence под блокировкой identity (IMP-05, D-212)."""
        await tx.check_fence(self.fence)

    # --------------------------------------------------------- освобождение

    async def release(
        self, reason: LeaseEndReason | str = LeaseEndReason.RELEASED, error: str | None = None
    ) -> None:
        """Освободить аренду. Обычно вызывается выходом из `async with pool.lease()`.

        `reason` — `LeaseEndReason` или его строковое значение; другая строка — `ValidationFailed`,
        аренда при этом не тронута. Запись идёт под `asyncio.shield` с таймаутом
        `RELEASE_TIMEOUT`: отмена вызывающей задачи (в том числе повторная) не прерывает её и
        пробрасывается после завершения. Если запись не удалась, в лог пишется предупреждение,
        а повторный вызов пробует снова; после успеха повтор — no-op.
        """
        await self._release_quietly(reason, error)
        if self._revoked_on_release:
            # освобождение отозванной аренды: воркер должен узнать, что его сняли (IMP-06, D-213)
            self._revoked_on_release = False
            raise LeaseRevoked(self.lease_id, "revoked")

    async def _release_quietly(self, reason: LeaseEndReason | str, error: str | None = None) -> None:
        """Освобождение без `LeaseRevoked`: выход из `async with` сообщает потерю своей веткой."""
        end = _end_reason(reason)
        if end is LeaseEndReason.RELEASED and self.yield_requested:
            end = LeaseEndReason.YIELDED
        self._closed = True  # с этого момента check() бросает LeaseLost
        if self._released:
            return
        task = asyncio.ensure_future(self._release(end, error))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():  # запись ограничена RELEASE_TIMEOUT, ждём её при любой отмене
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(task)
            raise

    async def _release(self, end: LeaseEndReason, error: str | None) -> None:
        await self._stop_heartbeat()
        if self._released:
            return
        await self._flush_logs(final=True)
        counters, self._counters = self._counters, LeaseCounters.empty()
        if error is not None:
            counters.last_error = sanitize_text(error)
        event_type = {
            LeaseEndReason.FAILED: "lease.failed",
            LeaseEndReason.LOST: "lease.lost",
            LeaseEndReason.MAX_HOLD: "lease.expired",
        }.get(end)
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT), self.pool.space._tx(own=True) as tx:
                outcome = await tx.release_lease(self._row, str(end), counters)
                if outcome == "expired":
                    event_type, end = "lease.expired", LeaseEndReason.EXPIRED
                if outcome in ("released", "expired"):
                    if self._throttle_taken:
                        await tx.save_throttle_state(self.identity_id, self._throttle_taken)
                    if event_type is not None:
                        await self.pool.space._emit(
                            tx,
                            EventDraft(
                                event_type,
                                actor=self.holder,
                                service=self.service,
                                identity_id=self.identity_id,
                                lease_id=self.lease_id,
                                data={
                                    "pool": self.pool.name,
                                    "reason": str(end),
                                    "error": counters.last_error,
                                    "purpose": self._row.purpose,
                                    "ref": self._row.ref,
                                },
                            ),
                        )
        except Exception as exc:
            self._merge_back(counters)  # повторный release() допишет счётчики
            logger.warning("не удалось освободить аренду %s: %s", self.lease_id, describe_error(exc))
            return
        self._released = True  # только после успешной записи: иначе повтор был бы no-op (R1-14)
        self.pool.space.hub._live_leases.pop(self.lease_id, None)
        if outcome == "revoked":
            self._revoked_on_release = True
        if (self.pool._capacity_owner or self.pool)._capacity_state != "ok":
            try:
                async with asyncio.timeout(RELEASE_TIMEOUT):
                    await self.pool._check_capacity()
            except Exception as exc:
                # Сигнал восстановления best-effort: сбой подсчёта не отменяет уже записанный release.
                logger.warning(
                    "не удалось проверить ёмкость после освобождения аренды %s: %s",
                    self.lease_id,
                    describe_error(exc),
                )
        hub = self.pool.space.hub
        record_metric(
            hub.metrics,
            "histogram",
            "identity_hub_lease_duration_seconds",
            max(0.0, hub.clock.monotonic() - self._started_at),
            space=self.pool.space.slug,
            service=self.service,
            pool=self.pool.name,
            reason=str(end),
        )
        if end is not LeaseEndReason.RELEASED:
            record_metric(
                hub.metrics,
                "counter",
                "identity_hub_failures_total",
                space=self.pool.space.slug,
                service=self.service,
                scope="lease",
                reason=str(end),
            )


def _lost_reason(end_reason: LeaseEndReason | None) -> str:
    """Причина потери для держателя по ответу продления.

    Строки с нашим token нет, а история открыта или неизвестна (`None`) — аренду сняли: это
    прежнее «revoked». Истечение срока и закрытие с другой причиной называются своими именами.
    """
    return str(end_reason or LeaseEndReason.REVOKED)


def _lost_end(reason: str | None) -> LeaseEndReason:
    """Причина в истории для аренды, которую держатель сам признал потерянной."""
    return LeaseEndReason.MAX_HOLD if reason == LeaseEndReason.MAX_HOLD else LeaseEndReason.LOST


def _lost_error(reason: str | None) -> type[LeaseLost]:
    if reason == LeaseEndReason.REVOKED:
        return LeaseRevoked
    return LeaseExpired if reason == LeaseEndReason.EXPIRED else LeaseLost


class LeaseProxyConfirmation(Generic[TCreds, TSession]):  # noqa: UP046 - defaults preserve API
    """Подтверждение proxy в пользовательской сессии; commit принадлежит приложению."""

    __slots__ = ("_lease", "_session")

    def __init__(self, lease: Lease[TCreds, TSession], session: AsyncSession) -> None:
        self._lease = lease
        self._session = session

    async def confirm_proxy(self, *, reason: str) -> ProxyAssignment:
        return await self._lease._confirm_proxy(reason=reason, session=self._session)


@contextlib.asynccontextmanager
async def lease_scope(
    pool: Pool[TCreds, TSession],
    on_lost: OnLost | None,
    on_yield_requested: OnYieldRequested | None = None,
    **kwargs: Any,
) -> AsyncIterator[Lease[TCreds, TSession]]:
    """Тело `pool.lease()`: захват → heartbeat и контекст логов → освобождение с причиной."""
    lease = await acquire(pool, **kwargs)
    token = _current.set(lease.context)
    lease._start(on_lost, on_yield_requested)
    try:
        yield lease
    except asyncio.CancelledError as exc:
        if not lease._cancelled_by_us:
            await lease._release_quietly(LeaseEndReason.FAILED, "cancelled")
            raise
        owner = asyncio.current_task()
        if owner is not None:
            owner.uncancel()
        await lease._release_quietly(_lost_end(lease._lost), f"lost: {lease._lost}")
        raise _lost_error(lease._lost)(lease.lease_id, lease._lost or "heartbeat") from exc
    except LeaseLost:
        lease._closed = True  # тело вышло: heartbeat, заметивший потерю позже, задачу не отменяет
        await lease._fire_on_lost()
        await lease._release_quietly(_lost_end(lease._lost), f"lost: {lease._lost or 'heartbeat'}")
        raise
    except BaseException as exc:
        lease._closed = True
        # только имя типа: текст исключения пользователя бывает с URL, ключами и паролем прокси (S-8)
        await lease._release_quietly(LeaseEndReason.FAILED, type(exc).__name__)
        raise
    else:
        lease._closed = True
        if lease._lost is not None:
            await lease._fire_on_lost()
            await lease._release_quietly(_lost_end(lease._lost), f"lost: {lease._lost}")
            # R1-16: тело завершилось успешно, но аренду потеряли по пути — признак для вызывающего
            raise _lost_error(lease._lost)(lease.lease_id, lease._lost, body_completed=True)
        await lease._release_quietly(LeaseEndReason.RELEASED)
    finally:
        _current.reset(token)


class _PoolExhausted(Exception):
    """В пуле прокси нет живого прокси с запасом ёмкости."""


class _SkipCandidate(Exception):
    def __init__(self, identity_id: UUID) -> None:
        self.identity_id = identity_id


@dataclass(slots=True)
class _CandidateBudget:
    remaining: int
    inspected: set[UUID] = field(default_factory=set)


async def acquire(
    pool: Pool[TCreds, TSession],
    *,
    for_operation: str | None = None,
    tags: Iterable[str] = (),
    labels: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
    among: Any = None,
    exclude: Iterable[UUID] = (),
    without_link: str | Iterable[str] | None = None,
    not_target_of: tuple[str, str | None] | None = None,
    is_target_of: tuple[str, str | None] | None = None,
    wait: timedelta | float | None = None,
    idempotency_key: str | None = None,
    query: CandidateQuery | None = None,
    purpose: str | None = None,
    ref: str | None = None,
    max_hold: timedelta | None = None,
    require_quota: bool = False,
    keep_free: int | None = None,
    priority: int | None = None,
    candidate_budget: _CandidateBudget | None = None,
) -> Lease[TCreds, TSession]:
    """Выдать аккаунт в аренду (FR-6.1). Короткая транзакция: выбор SKIP LOCKED + прокси + аренда + история.

    `wait` — ждать освобождения подходящего аккаунта; по истечении — `LeaseUnavailable`.
    Повтор с тем же `idempotency_key`, пока аренда жива, возвращает ту же аренду (FR-6.5) — только
    тому же пулу, сервису и holder; иначе `IdempotencyConflict`. Ключ действует в пределах пространства
    и работает при любом лимите держателей: живая аренда всегда хранится строкой (D-354).
    """
    # Resolve at the async boundary so a long-lived Pool observes a runtime
    # definition being disabled or revised by another process.
    pool = await pool._for_service(
        cast(
            "Service[TCreds, TSession]",
            await pool.space.hub.resolve_service(pool.service.name),
        )
    )
    from identity_hub.pool import _matching_ids, check_reserve

    reserve = pool.reserve if keep_free is None else check_reserve(keep_free)
    if reserve and not pool.exclusive:
        raise ValidationFailed(
            "keep_free поддерживается только при лимите сервиса в одного держателя (max_holders=1)"
        )
    # формат проверяется до транзакции
    options = pool.lease_options(purpose=purpose, ref=ref, max_hold=max_hold, priority=priority)
    explicit_query = query
    if callable(among):  # предикат от Identity: заранее превращается в список id (F5.1)
        among = await _matching_ids(pool, among)
    if query is None:  # готовый запрос — внутренние выборки библиотеки (вход, сверка)
        query = pool.candidate_query(
            for_operation=for_operation,
            tags=tags,
            labels=labels,
            profile=profile,
            among=among,
            exclude=exclude,
            without_link=without_link,
            not_target_of=not_target_of,
            is_target_of=is_target_of,
            require_quota=require_quota,
        )
    elif require_quota:
        raise ValidationFailed("require_quota не сочетается с готовым запросом")
    # Лимиты берутся из пула и для готовых запросов внутренних сценариев: вход и сверка
    # объявляют запрос сами, а лимит их пула должен действовать (D-358).
    query = replace(
        query,
        priority=options.priority,
        max_holders=pool.service.max_holders,
        pool=pool.name,
        pool_max_holders=pool.max_holders,
    )
    if candidate_budget is not None:
        query = replace(query, exclude=query.exclude | candidate_budget.inspected)
    space = pool.space
    clock = space.hub.clock
    started = clock.monotonic()
    wait_seconds = wait.total_seconds() if isinstance(wait, timedelta) else float(wait or 0)
    deadline = clock.monotonic() + wait_seconds
    delay = 0.05
    exhausted_reported = False
    recovery_attempted = False
    proxy_selection_retries = 0
    reserve_blocked = False
    requested = query  # без кандидатов, пропущенных из-за гонки: они заняты, а не недопустимы

    while True:
        if candidate_budget is not None and candidate_budget.remaining <= 0:
            raise LeaseUnavailable(f"пул {pool.name}: исчерпан бюджет отбора")
        recovery_candidate: UUID | None = None
        try:
            async with space._tx(own=True) as tx:
                policy = pool.proxy_policy
                primary = await tx.proxy_group(policy.group) if policy else None
                groups = pool._proxy_rules.rules.groups or ()
                strict = len(groups) == 1 and managed_proxy_group(primary)
                if policy is not None and policy.binding is not None:
                    if not await has_managed_group(tx, groups, primary):
                        raise ValidationFailed(
                            "proxy binding policy requires allocations accounting: переключите группу "
                            "space.proxies.configure_group(..., capacity_accounting='allocations') "
                            "после окончания аренд"
                        )
                    strict = True
                key_claim = None
                if idempotency_key is not None:
                    # Ключ принадлежит одной команде (пул + сервис + holder) и блокируется первым:
                    # параллельный повтор ждёт здесь и затем получает уже выданную аренду.
                    key_namespace = namespace(tx.space.id, LEASE_FAMILY)
                    key_payload: dict[str, Any] = {
                        "pool": pool.name,
                        "service": pool.service.name,
                        "holder": pool.holder,
                    }
                    if strict:
                        key_payload["proxy_request"] = proxy_request_base(pool, primary)
                    key_claim = await tx.claim_idempotency_key(
                        IdempotencyRequest(
                            namespace=key_namespace,
                            key=idempotency_key,
                            operation=LEASE_FAMILY,
                            fingerprint=fingerprint(LEASE_FAMILY, key_payload),
                            ttl=space.hub.retention.operation_keys,
                            allow_legacy=not strict,
                        )
                    )
                    previous_request = _proxy_key_request(key_claim)
                    if not key_claim.claimed:
                        if isinstance(previous_request, dict):
                            await validate_proxy_replay(tx, pool, primary, previous_request)
                        elif strict:
                            raise IdempotencyConflict(LEASE_FAMILY)
                    existing = await tx.find_live_lease(idempotency_key)
                    if existing is not None:
                        identity = await space._identity(tx, existing.identity_id)
                        # запись ключа могла истечь раньше аренды: живую аренду сверяем напрямую
                        if (
                            existing.pool != pool.name
                            or existing.holder != pool.holder
                            or identity.service != pool.service.name
                        ):
                            raise IdempotencyConflict(LEASE_FAMILY)
                        await tx.check_fence(
                            LeaseFence(
                                existing.identity_id, existing.lease_id, existing.token, existing.fencing
                            )
                        )
                        if existing.proxy_request is not None:
                            if not key_claim.claimed and (
                                previous_request != existing.proxy_request
                                or (key_claim.result or {}).get("lease_id") != str(existing.lease_id)
                                or (key_claim.result or {}).get("identity_id") != str(existing.identity_id)
                            ):
                                raise IdempotencyConflict(LEASE_FAMILY)
                            await validate_proxy_replay(tx, pool, primary, existing.proxy_request)
                        elif strict or existing.proxy_allocation_id is not None:
                            raise IdempotencyConflict(LEASE_FAMILY)
                        proxy = await tx.get_proxy(existing.proxy_id) if existing.proxy_id else None
                        allocation = (
                            await tx.proxy_allocation(existing.proxy_allocation_id)
                            if existing.proxy_allocation_id
                            else None
                        )
                        if key_claim.claimed:
                            await _complete_lease_key(tx, idempotency_key, existing)
                        _observe_acquisition(pool, started, wait_seconds, "reused")
                        return Lease(pool, existing, identity, proxy, allocation)
                effective_reserve = await pool._effective_reserve(tx, query, reserve)
                candidate, blocked = await tx.pick_candidate_reserving(query, effective_reserve)
                reserve_blocked |= blocked
                if candidate is not None:
                    if candidate_budget is not None:
                        candidate_budget.remaining -= 1
                        candidate_budget.inspected.add(candidate.id)
                        recovery_candidate = candidate.id
                    if query.automatic_login and not await tx.login_candidate_eligible(candidate.id):
                        raise _SkipCandidate(candidate.id)
                    lease_id = new_id()
                    issuance = await _resolve_proxy(pool, tx, candidate, lease_id, primary)
                    proxy, drafts = issuance.proxy, issuance.drafts
                    if proxy is not None and proxy.checked_at is None:
                        await tx.update_proxy(proxy.id, {"checked_at": await tx.now()})
                    if (
                        issuance.allocation is not None
                        and key_claim is not None
                        and (not key_claim.claimed or (not strict and key_claim.attempt > 1))
                        and _proxy_key_request(key_claim) is None
                    ):
                        raise IdempotencyConflict(LEASE_FAMILY)
                    try:
                        row, reclaimed = await tx.acquire_lease(
                            candidate,
                            pool=pool.name,
                            holder=pool.holder,
                            ttl_seconds=pool.timing.ttl.total_seconds(),
                            idempotency_key=idempotency_key,
                            max_holders=pool.service.max_holders,
                            pool_max_holders=pool.max_holders,
                            proxy_id=proxy.id if proxy else None,
                            options=options,
                            lease_id=lease_id,
                        )
                    except LeaseUnavailable:
                        # JOIN с ih_leases читает снимок начала SELECT. Под высокой конкуренцией
                        # конкурент может успеть закоммитить аренду после снимка, но до INSERT;
                        # fencing/уникальный ключ сохраняют безопасность, а выбор нужно повторить.
                        raise _SkipCandidate(candidate.id) from None
                    if issuance.allocation is not None:
                        from identity_hub.proxy_allocator import attach_use, confirm

                        allocation = issuance.allocation
                        fence = LeaseFence(row.identity_id, row.lease_id, row.token, row.fencing)
                        await attach_use(tx, fence, allocation.id, request=issuance.request)
                        assert policy is not None
                        if policy.sticky is not False and (
                            policy.binding is None or policy.binding.mode == "immediate"
                        ):
                            previous = await tx.proxy_bindings(identity_id=candidate.id)
                            allocation, changed = await confirm(
                                tx,
                                fence,
                                allocation.id,
                                policy_fingerprint=assignment_fingerprint(issuance.request or {}),
                            )
                            if changed:
                                drafts.append(
                                    EventDraft(
                                        "proxy.binding.changed",
                                        actor=pool.holder,
                                        service=pool.service.name,
                                        identity_id=candidate.id,
                                        proxy_id=allocation.proxy_id,
                                        data={
                                            "from_proxy_id": str(previous[0].proxy_id) if previous else None,
                                            "to_proxy_id": str(allocation.proxy_id),
                                            "reason": "initial" if not previous else "rebind",
                                            "pool": proxy.pool if proxy else policy.group,
                                        },
                                    )
                                )
                        issuance.allocation = allocation
                        refreshed = await tx.lease_by_id(row.lease_id)
                        assert refreshed is not None
                        row = refreshed
                    drafts.extend(
                        _lease_event(
                            "lease.expired",
                            pool,
                            old,
                            {
                                "expired_at": old.expires_at,
                                "reason": str(expiry_reason(old.hold_deadline, old.expires_at)),
                            },
                        )
                        for old in reclaimed
                    )
                    await space._emit(tx, *drafts)
                    if idempotency_key is not None:
                        await _complete_lease_key(tx, idempotency_key, row)
                    _observe_acquisition(pool, started, wait_seconds, "acquired")
                    return Lease(pool, row, candidate, proxy, issuance.allocation)
                if pool.exclusive:
                    result = await tx.request_yield(
                        requested,
                        options.priority,
                        pool.yield_grace.total_seconds() if pool.yield_grace is not None else None,
                    )
                    if result is not None:
                        live = space.hub._live_leases.get(result.lease_id)
                        if live is not None:
                            live._yield_requested_elsewhere(forced=result.forced)
        except _SkipCandidate as skip:
            query = replace(query, exclude=query.exclude | {skip.identity_id})
            continue
        except (_PoolExhausted, ProxyCapacityChanged) as exhausted:
            if isinstance(exhausted, ProxyCapacityChanged) and proxy_selection_retries < 20:
                proxy_selection_retries += 1
                if candidate_budget is not None and recovery_candidate is not None:
                    candidate_budget.remaining += 1
                    candidate_budget.inspected.discard(recovery_candidate)
                continue  # Новая TX перечитывает свободные proxy без обратного захвата locks.
            if not recovery_attempted and pool.proxy_policy is not None:
                recovery_attempted = True
                retry = False
                for group in pool._proxy_rules.rules.groups or ():
                    recovered = await space.hub._proxy_recovery.run_and_repair(
                        space, group=group, limit=16, managed_only=True
                    )
                    retry |= any(recovered)
                if retry:
                    if candidate_budget is not None and recovery_candidate is not None:
                        candidate_budget.remaining += 1
                        candidate_budget.inspected.discard(recovery_candidate)
                    continue  # Основная TX откатилась до захвата чужих identity/proxy.
            if not exhausted_reported:  # одно событие на вызов, а не на каждую итерацию ожидания
                exhausted_reported = True
                await _pool_exhausted(pool)
        remaining = deadline - clock.monotonic()
        if remaining <= 0:
            elapsed = max(0.0, clock.monotonic() - started)
            record_metric(
                space.hub.metrics,
                "histogram",
                "identity_hub_lease_acquisition_seconds",
                elapsed,
                space=space.slug,
                service=pool.service.name,
                pool=pool.name,
                status="empty",
            )
            record_metric(
                space.hub.metrics,
                "counter",
                "identity_hub_lease_empty_total",
                space=space.slug,
                service=pool.service.name,
                pool=pool.name,
            )
            if wait_seconds > 0:
                record_metric(
                    space.hub.metrics,
                    "histogram",
                    "identity_hub_lease_wait_seconds",
                    elapsed,
                    space=space.slug,
                    service=pool.service.name,
                    pool=pool.name,
                    outcome="timeout",
                )
            if explicit_query is None:  # внутренние выборки (вход, сверка) ёмкость пула не оценивают
                with contextlib.suppress(Exception):
                    await pool._check_capacity()
            reason, retry_after = await _unavailable_reason(
                pool,
                requested,
                proxy_exhausted=exhausted_reported,
                reserve_blocked=reserve_blocked,
            )
            raise LeaseUnavailable(
                f"пул {pool.name}: нет свободного аккаунта", reason=reason, retry_after=retry_after
            )
        await clock.sleep(min(remaining, delay * (0.5 + random.random())))
        delay = min(delay * 2, 2.0)


async def _unavailable_reason(
    pool: Pool[Any, Any],
    query: CandidateQuery,
    *,
    proxy_exhausted: bool,
    reserve_blocked: bool,
) -> tuple[LeaseUnavailableReason | None, float | None]:
    """Почему аренда не выдана и через сколько секунд повторить, если это известно.

    Считается только на пути отказа; сбой подсчёта причину не даёт.
    """
    if proxy_exhausted:
        return LeaseUnavailableReason.NO_PROXY, None
    if reserve_blocked:
        return LeaseUnavailableReason.RESERVE, None
    try:
        async with pool.space._tx(own=True) as tx:
            if query.quotas:
                reopens_at = await tx.quota_reopens_at(query)
                if reopens_at is not None:  # свободные аккаунты есть, мешает только квота
                    wait = (reopens_at - await tx.now()).total_seconds()
                    return LeaseUnavailableReason.QUOTA, max(0.0, wait)
            busy = await tx.count_live_candidates(replace(query, quotas=()), 1)
    except Exception:
        return None, None
    return (LeaseUnavailableReason.BUSY if busy else LeaseUnavailableReason.NO_CANDIDATES), None


def _observe_acquisition(pool: Pool[Any, Any], started: float, wait_seconds: float, status: str) -> None:
    elapsed = max(0.0, pool.space.hub.clock.monotonic() - started)
    record_metric(
        pool.space.hub.metrics,
        "histogram",
        "identity_hub_lease_acquisition_seconds",
        elapsed,
        space=pool.space.slug,
        service=pool.service.name,
        pool=pool.name,
        status=status,
    )
    if wait_seconds > 0:
        record_metric(
            pool.space.hub.metrics,
            "histogram",
            "identity_hub_lease_wait_seconds",
            elapsed,
            space=pool.space.slug,
            service=pool.service.name,
            pool=pool.name,
            outcome="acquired",
        )


def _proxy_key_request(claim: IdempotencyClaim) -> dict[str, Any] | None:
    if claim.result_type != LEASE_FAMILY or claim.result_version != 2:
        return None
    request = (claim.result or {}).get("proxy_request")
    return request if isinstance(request, dict) else None


async def _complete_lease_key(tx: StoreTx, key: str, row: LeaseRow) -> None:
    result: dict[str, Any] = {"lease_id": str(row.lease_id), "identity_id": str(row.identity_id)}
    if row.proxy_request is not None:
        result["proxy_request"] = row.proxy_request
    await tx.complete_idempotency_key(
        namespace(tx.space.id, LEASE_FAMILY),
        key,
        "succeeded",
        result_type=LEASE_FAMILY,
        result_version=2 if row.proxy_request is not None else 1,
        result=result,
    )


async def _resolve_proxy(
    pool: Pool[Any, Any], tx: StoreTx, candidate: IdentityRow, lease_id: UUID, primary: ProxyGroupRow | None
) -> ProxyIssuance:
    try:
        return await issue_proxy(tx, pool, candidate, lease_id, primary)
    except ProxyCandidateBlocked:
        raise _SkipCandidate(candidate.id) from None
    except ProxyCapacityChanged:
        raise
    except LeaseUnavailable:
        raise _PoolExhausted from None


async def _pool_exhausted(pool: Pool[Any, Any]) -> None:
    policy = pool.proxy_policy
    assert policy is not None
    hub = pool.space.hub
    record_metric(
        hub.metrics,
        "counter",
        "identity_hub_failures_total",
        space=pool.space.slug,
        service=pool.service.name,
        scope="proxy_acquire",
        reason="no_proxy",
    )
    # событие внешнее и critical: каждый ждущий воркер не должен слать его в вебхуки и Telegram
    key = (pool.space.slug, pool.name, policy.group)
    now = hub.clock.monotonic()
    last = hub._proxy_exhausted_at.get(key)
    if last is not None and now - last < PROXY_EXHAUSTED_INTERVAL:
        return
    hub._proxy_exhausted_at[key] = now
    try:
        async with pool.space._tx(own=True) as tx:
            await pool.space._emit(
                tx,
                EventDraft(
                    "proxy.pool.exhausted",
                    actor=pool.holder,
                    service=pool.service.name,
                    data={"proxy_pool": policy.group, "pool": pool.name},
                ),
            )
    except Exception:
        logger.warning("не удалось записать proxy.pool.exhausted", exc_info=True)


def _lease_event(
    event_type: str, pool: Pool[Any, Any], row: LeaseRow, extra: Mapping[str, Any]
) -> EventDraft:
    return EventDraft(
        event_type,
        actor=row.holder,
        service=pool.service.name,
        identity_id=row.identity_id,
        lease_id=row.lease_id,
        data={
            "pool": row.pool,
            "holder": row.holder,
            "fencing": row.fencing,
            "purpose": row.purpose,
            "ref": row.ref,
            **extra,
        },
    )
