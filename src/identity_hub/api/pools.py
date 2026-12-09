"""`space.pools` — пулы аренды: правила отбора identity и выдача их воркерам (IMP-23)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

from identity_hub.api._base import Namespace
from identity_hub.pool import Pool
from identity_hub.protocols import TCreds, TSession
from identity_hub.service import Pacing, ProxyPolicy, Service

__all__ = ["Pools"]


class Pools(Namespace):
    """Пулы аренды: `space.pools`."""

    __slots__ = ()

    def define(
        self,
        name: str,
        *,
        service: Service[TCreds, TSession] | str,
        tags: Iterable[str] = (),
        labels: Mapping[str, Any] | None = None,
        profile: Mapping[str, Any] | None = None,
        pacing: Pacing | None = None,
        proxy_policy: ProxyPolicy | None = None,
        ttl: timedelta | None = None,
        heartbeat: timedelta | None = None,
        safety_margin: timedelta | None = None,
        holder: str | None = None,
        capacity_low: int | None = None,
        stats_flush: timedelta | None = None,
        purpose: str | None = None,
        max_hold: timedelta | None = None,
        reserve: int = 0,
        reserve_strict: bool = False,
        priority: int = 0,
        yield_grace: timedelta | None = None,
        max_holders: int | None = None,
    ) -> Pool[TCreds, TSession]:
        """Объявить пул: фильтры отбора и политики аренды. В БД не хранится, создаётся дёшево.

        `max_holders` — сколько живых аренд этого пула допускает один аккаунт; не больше лимита
        сервиса. Аренды других пулов не считаются: пул с `max_holders=1` даёт «одну проверку на
        аккаунт» и не мешает остальным держателям. Отказ по лимиту — `LeaseUnavailable(BUSY)`.

        `purpose` — назначение аренд пула по умолчанию: метка вида работы для истории и сводок.
        `max_hold` — потолок удержания аренды: зависшая задача не держит аккаунт дольше.

        Сама выборка кандидата происходит при `pool.lease()` / `pool.acquire()`.
        """
        return self._space._pool(
            name,
            service=service,
            tags=tags,
            labels=labels,
            profile=profile,
            pacing=pacing,
            proxy_policy=proxy_policy,
            ttl=ttl,
            heartbeat=heartbeat,
            safety_margin=safety_margin,
            holder=holder,
            capacity_low=capacity_low,
            stats_flush=stats_flush,
            purpose=purpose,
            max_hold=max_hold,
            reserve=reserve,
            reserve_strict=reserve_strict,
            priority=priority,
            yield_grace=yield_grace,
            max_holders=max_holders,
        )

    async def revoke(self, identity_id: UUID, *, reason: str, actor: str) -> bool:
        """Отозвать все живые аренды identity: воркеры потеряют их на ближайшем heartbeat.

        `False` — живых аренд не было.
        """
        return await self._space._revoke_lease(identity_id, reason=reason, actor=actor)

    async def revoke_lease(self, lease_id: UUID, *, reason: str, actor: str) -> bool:
        """Отозвать одну аренду по её id; остальные держатели аккаунта продолжают работу.

        Отзыв неэксклюзивной аренды не меняет fencing аккаунта (`D-355`). `False` — аренды
        с таким id нет или она уже завершена.
        """
        return await self._space._revoke_lease(None, reason=reason, actor=actor, lease_id=lease_id)
