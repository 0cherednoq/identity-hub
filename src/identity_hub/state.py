"""Регионы состояния в хранилище: команды, наблюдения, ручные правки (ТЗ FR-9, G-4.1, G-6.1).

Изменение региона, денормализованные колонки ih_identities и события пишутся одной транзакцией.
Синхронизируемые регионы — строки ih_region_states с оптимистической блокировкой по `version`;
lifecycle и availability — только колонки ih_identities с compare-and-set (D-107).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from identity_hub._space import SpaceBase, logger
from identity_hub.domain import regions as machine
from identity_hub.domain.regions import Change, Command, RegionDecision, RegionState, Timer
from identity_hub.domain.verification import VERIFICATION
from identity_hub.enums import AuthState, Availability, ChangeSource, Lifecycle, Standing
from identity_hub.errors import ConcurrentModification, TransitionNotAllowed, ValidationFailed
from identity_hub.events import EventDraft
from identity_hub.store.base import IdentityRow, StoreTx

__all__ = [
    "COLUMN_REGIONS",
    "DEFAULT_SLOT",
    "Observation",
    "Override",
    "StateMixin",
    "apply_region_change",
]

DEFAULT_SLOT = "default"
MAX_RETRIES = 5

# регионы без строки ih_region_states: колонка состояния и колонка срока
COLUMN_REGIONS: dict[str, tuple[str, str | None]] = {
    "lifecycle": ("lifecycle", None),
    "availability": ("availability", "availability_until"),
}


@dataclass(frozen=True, slots=True)
class Override:
    """Ручная правка региона из админки (ТЗ §11): причина и автор обязательны, `pin_for` — закрепление.

    `key` — ключ региона: для `standing`, `availability`, `lifecycle` его нет (`None` или `""`);
    для `auth` — слот сессии, `None` означает `"default"`; для `verification` — объявленный
    сервисом фактор. Другое значение — `ValidationFailed`.
    """

    region: str
    key: str | None
    state: str
    reason: str
    actor: str
    pin_for: timedelta | None = None
    code: str | None = None
    until: datetime | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    """Публичный факт о состоянии платформы; происхождение задаёт `identities.observe()`.

    `key` имеет тот же смысл, что у :class:`Override`. Если `observed_at` не задан,
    точка входа использует время хранилища.
    """

    region: str
    key: str | None
    state: str | None
    observed_at: datetime | None = None
    raw_status: str | None = None
    code: str | None = None
    until: datetime | None = None


def _denormalized(region: str, key: str, state: RegionState) -> dict[str, Any]:
    """Колонки ih_identities, производные от синхронизируемого региона (G-6.1)."""
    if region == "standing":
        return {"standing": state.state, "standing_code": state.code, "standing_until": state.until}
    if region == "auth" and key == DEFAULT_SLOT:
        return {"auth_state": state.state}
    return {}


def _initial(region: str, key: str, identity: IdentityRow) -> RegionState:
    """Состояние синхронизируемого региона, у которого ещё нет строки (из колонок аккаунта)."""
    if region == "standing":
        return RegionState(
            state=identity.standing,
            code=identity.standing_code,
            until=identity.standing_until,
            changed_at=identity.created_at,
        )
    if region == "auth":
        state = identity.auth_state if key == DEFAULT_SLOT else "no_session"
        return RegionState(state=state, changed_at=identity.created_at)
    if region == "verification":
        return RegionState(state="missing", changed_at=identity.created_at)
    raise ValidationFailed(f"регион {region!r} не хранится в ih_region_states")


async def apply_region_change(
    space: SpaceBase,
    tx: StoreTx,
    identity_id: UUID,
    region: str,
    key: str,
    change: Change,
    *,
    lease_id: UUID | None = None,
    extra_columns: dict[str, Any] | None = None,
) -> RegionDecision:
    """Применить изменение к региону в транзакции `tx`: машина → запись → денормализация → события.

    Гонка с параллельной записью — повтор с перечитыванием (D-108).
    """
    now = await tx.now()
    for _ in range(MAX_RETRIES):
        identity = await space._identity(tx, identity_id)
        service = await space.hub.resolve_service(identity.service)
        spec = service.region_spec(region)
        if region in COLUMN_REGIONS:
            column, until_column = COLUMN_REGIONS[region]
            current = RegionState(
                state=getattr(identity, column),
                until=getattr(identity, until_column) if until_column else None,
                changed_at=(
                    identity.lifecycle_changed_at
                    if region == "lifecycle"
                    else identity.availability_changed_at
                )
                or identity.created_at,
            )
            decision = machine.apply(spec, current, change, now, key)
            if not decision.changed:
                return decision
            values: dict[str, Any] = {column: decision.state.state, **(extra_columns or {})}
            expected: dict[str, Any] = {column: current.state}
            if until_column:
                values[until_column] = decision.state.until
                expected[until_column] = current.until
            saved = await tx.update_identity(identity_id, values, expected)
        else:
            previous = await tx.load_region(identity_id, region, key)
            current = previous or _initial(region, key, identity)
            decision = machine.apply(spec, current, change, now, key)
            if not decision.changed:
                return decision
            saved = await tx.save_region(identity_id, region, key, previous, decision.state)
            columns = {**_denormalized(region, key, decision.state), **(extra_columns or {})}
            if saved and columns:
                await tx.update_identity(identity_id, columns)
        if not saved:
            continue
        if (
            region == "auth"
            and key == DEFAULT_SLOT
            and decision.state.state not in (AuthState.CHALLENGE, AuthState.LOGGING_IN)
        ):
            # Вход закончен или сброшен (в том числе override): открытый challenge закрывается,
            # иначе новый вход не смог бы задать вопрос, а ответ на старый не прошёл бы (R2-F01).
            pending = await tx.open_challenge_of(identity_id)
            if pending is not None:
                await tx.resolve_challenge(pending.id)
        if decision.warning:
            logger.warning(
                "%s",
                decision.warning,
                extra={"identity_id": str(identity_id), "raw_status": decision.state.raw_status},
            )
        if decision.events:
            await space._emit(
                tx,
                *(
                    EventDraft(
                        type=e.type,
                        actor=decision.state.changed_by or _actor(change),
                        data=e.data,
                        severity=e.severity,
                        service=identity.service,
                        identity_id=identity_id,
                        lease_id=lease_id,
                    )
                    for e in decision.events
                ),
            )
        return decision
    raise ConcurrentModification("region", f"{identity_id}/{region}/{key}")


def _override_key(service: Any, region: str, key: str | None) -> str:
    """Ключ региона для override: значение по умолчанию и проверка (R1-08, R2-F10)."""
    if region == VERIFICATION.name:
        if not key:
            raise ValidationFailed("override верификации: укажите фактор в key")
        service.verification(key)  # ValidationFailed для необъявленного фактора
        return key
    if region == "auth":
        return key or DEFAULT_SLOT
    if key:
        # опечатка в ключе меняла бы денормализованное поле мимо строки региона
        raise ValidationFailed(f"регион {region} не имеет ключа: key должен быть пустым")
    return ""


def _actor(change: Change) -> str:
    return change.actor if not isinstance(change, Timer) else "timer"


async def _apply_state_command(
    space: SpaceBase,
    tx: StoreTx,
    identity_id: UUID,
    region: str,
    key: str,
    change: Change,
    *,
    lease_id: UUID | None = None,
) -> RegionDecision:
    """Граница одношаговой команды; составные проекции используют свой общий finalizer."""
    from identity_hub.proxy_finalization import accepted, finalize, prepare

    await prepare(tx, identity_id)
    decision = await apply_region_change(space, tx, identity_id, region, key, change, lease_id=lease_id)
    await finalize(
        space,
        tx,
        identity_id,
        actor=_actor(change),
        reason="state_command",
        state_accepted=accepted(decision),
    )
    return decision


class StateMixin(SpaceBase):
    """Регионы состояния аккаунта (ТЗ §3, FR-9)."""

    async def _set_lifecycle(
        self, identity_id: UUID, state: Lifecycle | str, *, actor: str, reason: str | None = None
    ) -> RegionDecision:
        """Решение владельца (команда lifecycle). Выполняется в транзакции пользователя, если она передана."""
        async with self._tx() as tx:
            return await _apply_state_command(
                self, tx, identity_id, "lifecycle", "", Command(str(state), actor=actor, reason=reason)
            )

    async def _retire(self, identity_id: UUID, *, actor: str, reason: str | None = None) -> RegionDecision:
        return await self._set_lifecycle(identity_id, Lifecycle.RETIRED, actor=actor, reason=reason)

    async def _restore_standing(self, identity_id: UUID, *, actor: str, reason: str) -> RegionDecision:
        """Restore a sticky banned account through the guarded domain transition."""
        async with self._tx() as tx:
            identity = await self._identity(tx, identity_id)
            if identity.standing != Standing.BANNED:
                raise TransitionNotAllowed(
                    "standing", identity.standing, Standing.GOOD, "restore разрешён только из banned"
                )
            return await _apply_state_command(
                self,
                tx,
                identity_id,
                "standing",
                "",
                Command(Standing.GOOD, actor=actor, reason=reason),
            )

    async def _override(self, identity_id: UUID, override: Override) -> RegionDecision:
        """Ручная правка из админки (FR-9.1, 9.3). Для lifecycle/availability закрепления нет."""
        if override.pin_for is not None and override.region in COLUMN_REGIONS:
            raise ValidationFailed(f"регион {override.region} не синхронизируется: pin_for бессмыслен")
        change = machine.Override(
            to=override.state,
            reason=override.reason,
            actor=override.actor,
            pin_for=override.pin_for,
            code=override.code,
            until=override.until,
        )
        async with self._tx() as tx:
            from identity_hub.proxy_finalization import accepted, finalize, prepare

            await prepare(tx, identity_id)
            identity = await self._identity(tx, identity_id)
            service = await self.hub.resolve_service(identity.service)
            key = _override_key(service, override.region, override.key)
            if override.region == VERIFICATION.name:
                # через машину фактора: строка ih_verifications и verified_factors согласованы,
                # иначе override в verified не давал бы допуска (R2-F10)
                from identity_hub.verifications import apply_verification

                decision = await apply_verification(
                    self,
                    tx,
                    identity_id,
                    key,
                    lambda flow, status, verified, now: flow.override(status, change, now),
                    actor=override.actor,
                )
                assert decision.region is not None
                await finalize(
                    self,
                    tx,
                    identity_id,
                    actor=override.actor,
                    reason="state_override",
                    state_accepted=accepted(decision.region),
                )
                return decision.region
            return await _apply_state_command(self, tx, identity_id, override.region, key, change)

    async def _cool_down(
        self,
        identity_id: UUID,
        *,
        until: datetime | None,
        for_: timedelta | None,
        actor: str,
        reason: str | None,
    ) -> RegionDecision:
        """Перевести availability в cooling, вычислив относительный срок по времени хранилища."""
        if (until is None) == (for_ is None):
            raise ValidationFailed("cool_down требует ровно один из until и for_")
        if for_ is not None and for_ <= timedelta(0):
            raise ValidationFailed("cool_down: for_ должен быть положительным")
        if until is not None and until.tzinfo is None:
            raise ValidationFailed("cool_down: until должен содержать часовой пояс")
        async with self._tx() as tx:
            deadline = until if until is not None else await tx.now() + for_  # type: ignore[operator]
            return await _apply_state_command(
                self,
                tx,
                identity_id,
                "availability",
                "",
                Command(Availability.COOLING, actor=actor, reason=reason, until=deadline),
            )

    async def _unpin(
        self, identity_id: UUID, region: str, key: str, *, actor: str, reason: str
    ) -> RegionDecision:
        """Remove an override pin without changing the region state."""
        if region in COLUMN_REGIONS:
            raise ValidationFailed(f"регион {region} не поддерживает закрепление")
        async with self._tx() as tx:
            return await _apply_state_command(
                self,
                tx,
                identity_id,
                region,
                key,
                machine.Unpin(reason=reason, actor=actor),
            )

    # --------------------------------------------------------- внутреннее: факты внешнего мира

    async def _observe(
        self,
        identity_id: UUID,
        region: str,
        observation: machine.Observation,
        *,
        key: str = "",
        lease_id: UUID | None = None,
    ) -> RegionDecision:
        """Наблюдение (проба, ошибка, вебхук) — всегда своя транзакция (ТЗ §7.2)."""
        async with self._tx(own=True) as tx:
            return await _apply_state_command(
                self, tx, identity_id, region, key, observation, lease_id=lease_id
            )

    async def _public_observe(
        self,
        identity_id: UUID,
        observation: Observation,
        *,
        actor: str,
        source: ChangeSource,
    ) -> RegionDecision:
        """Проверить публичный DTO и применить его существующей машиной наблюдений."""
        if not actor or not actor.strip():
            raise ValidationFailed("observe требует автора")
        try:
            source = ChangeSource(source)
        except ValueError as exc:
            raise ValidationFailed(f"недопустимый источник наблюдения: {source}") from exc
        if source not in machine.OBSERVATION_SOURCES:
            raise ValidationFailed(f"недопустимый источник наблюдения: {source}")
        if observation.observed_at is not None and observation.observed_at.tzinfo is None:
            raise ValidationFailed("observe: observed_at должен содержать часовой пояс")
        if observation.until is not None and observation.until.tzinfo is None:
            raise ValidationFailed("observe: until должен содержать часовой пояс")
        # Явная команда приложения участвует в using(session), в том числе вместе
        # с lease.confirm_proxy. Внутренние сетевые наблюдения сохраняют own=True.
        async with self._tx() as tx:
            identity = await self._identity(tx, identity_id)
            service = await self.hub.resolve_service(identity.service)
            key = _override_key(service, observation.region, observation.key)
            observed_at = observation.observed_at or await tx.now()
            change = machine.Observation(
                state=observation.state,
                observed_at=observed_at,
                source=source,
                raw_status=observation.raw_status,
                code=observation.code,
                until=observation.until,
                actor=actor,
            )
            return await _apply_state_command(self, tx, identity_id, observation.region, key, change)

    async def _command(
        self,
        identity_id: UUID,
        region: str,
        command: Command,
        *,
        key: str = "",
        lease_id: UUID | None = None,
        own: bool = True,
    ) -> RegionDecision:
        async with self._tx(own=own) as tx:
            return await _apply_state_command(self, tx, identity_id, region, key, command, lease_id=lease_id)

    async def _expire(self, identity_id: UUID, region: str, *, key: str = "") -> RegionDecision:
        async with self._tx(own=True) as tx:
            return await _apply_state_command(self, tx, identity_id, region, key, Timer())
