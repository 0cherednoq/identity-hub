"""Прокси: пулы, секреты, здоровье (ТЗ FR-8.1, 8.4, §3.7).

Адрес, логин и пароль хранятся открыто. Здоровье — регион
PROXY_HEALTH в колонках ih_proxies (D-116): ошибки → карантин, перепроверка с экспоненциальным
backoff, `dead` после предела, выход из тяжёлых состояний — по двум успешным проверкам подряд.
Сетевые проверки выполняются вне транзакций (T-5).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from pydantic import BaseModel, SecretStr

from identity_hub._ids import new_id
from identity_hub._space import SpaceBase, logger, require_actor_and_reason
from identity_hub.domain import regions as machine
from identity_hub.domain.fingerprint import fingerprint_value, sha256
from identity_hub.domain.payloads import payload_dict
from identity_hub.domain.region_specs import PROXY_HEALTH
from identity_hub.domain.regions import Change, Command, Observation, Outcome, RegionDecision, RegionState
from identity_hub.enums import ChangeSource, ProxyStatus
from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    NotFound,
    ValidationFailed,
    describe_error,
)
from identity_hub.events import EventDraft
from identity_hub.identities import UNSET, _Unset
from identity_hub.proxy_metadata import (
    COUNTRY_SOURCE_PRIORITY,
    SCHEMES,
    normalize_country,
    validate_country_source,
    validate_kind,
)
from identity_hub.store.base import NewProxy, ProxyRow, StoreTx

__all__ = [
    "SCHEMES",
    "ProxiesMixin",
    "ProxyChecker",
    "ProxyHealthPolicy",
    "ProxySecret",
    "fingerprint_value",
    "parse_proxy_url",
]

ProxyChecker = Callable[[str], Awaitable[bool]]
"""Проверка прокси пользователем: URL с логином и паролем → работает ли."""


@dataclass(frozen=True)
class ProxyHealthPolicy:
    error_threshold: float = 3.0
    base_backoff: timedelta = timedelta(seconds=60)
    max_backoff: timedelta = timedelta(hours=1)
    dead_after: int = 5  # неудачных перепроверок подряд
    jitter: float = 0.2  # доля случайной добавки к паузе: прокси одной группы не проверяются залпом
    check_timeout: float = 15.0  # секунд на один вызов чекера; превышение — отказ прокси
    check_concurrency: int = 8  # одновременных проверок в recheck_due и recheck_group

    def backoff(self, fail_streak: int) -> timedelta:
        grown: timedelta = self.base_backoff * (2 ** min(fail_streak, 30))
        return min(grown, self.max_backoff)

    def delay(self, fail_streak: int) -> timedelta:
        """Пауза до следующей перепроверки: `backoff` со случайной добавкой до `jitter`."""
        return self._jittered(self.backoff(fail_streak))

    def dead_delay(self) -> timedelta:
        """Как часто автоматически перепроверяется `dead`: раз в `max_backoff` (с jitter)."""
        return self._jittered(self.max_backoff)

    def _jittered(self, base: timedelta) -> timedelta:
        return base + base * random.uniform(0, max(0.0, self.jitter))


class ProxySecret(BaseModel):
    username: str | None = None
    password: SecretStr | None = None


@dataclass(frozen=True, slots=True)
class ParsedProxy:
    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None = field(repr=False)


def parse_proxy_url(url: str) -> ParsedProxy:
    """Разобрать URL прокси. Любая ошибка разбора — `ValidationFailed` без фрагментов URL."""
    parsed = _split_proxy_url(url)
    if parsed is None:  # вне except: ValueError урлсплита несёт кусок пароля и не идёт в цепочку
        raise ValidationFailed("прокси: некорректный URL")
    scheme, host, port, username, password = parsed
    if scheme not in SCHEMES:
        raise ValidationFailed(f"прокси: схема не поддерживается ({', '.join(sorted(SCHEMES))})")
    if not host or not port:  # порт 0 urlsplit принимает, но подключиться к нему нельзя
        raise ValidationFailed("прокси: нужны хост и порт")
    return ParsedProxy(scheme=scheme, host=host, port=port, username=username, password=password)


def _split_proxy_url(url: str) -> tuple[str, str | None, int | None, str | None, str | None] | None:
    try:
        parts = urlsplit(url)
        return (
            (parts.scheme or "").lower(),
            parts.hostname.lower() if parts.hostname else None,
            parts.port,
            unquote(parts.username) if parts.username else None,
            unquote(parts.password) if parts.password else None,
        )
    except ValueError:
        return None


def _url_host(host: str) -> str:
    """Адрес IPv6 в URL пишется в квадратных скобках."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _region_state(row: ProxyRow) -> RegionState:
    return RegionState(
        state=row.status,
        changed_at=row.status_changed_at,
        change_source=ChangeSource(row.status_source),
        pinned_until=row.pinned_until,
        pending_observation=row.pending_observation,
    )


def _validate_capacity(value: int | None) -> None:
    if value is not None and (type(value) is not int or value < 1):
        raise ValidationFailed("max_identities ≥ 1")


def _updated_country(
    row: ProxyRow, address_changed: bool, country: str | _Unset | None, source: str | _Unset | None
) -> tuple[str | None, str | None]:
    previous = (None, None) if address_changed else (row.country, row.country_source)
    if isinstance(country, _Unset) and isinstance(source, _Unset):
        return previous
    code = previous[0] if isinstance(country, _Unset) else normalize_country(country)
    if isinstance(source, _Unset):
        source = "manual" if code is not None else None
    validate_country_source(source)
    if (code is None) != (source is None):
        raise ValidationFailed("код и источник страны задаются и очищаются вместе")
    if (
        source is not None
        and previous[1] is not None
        and COUNTRY_SOURCE_PRIORITY[source] < COUNTRY_SOURCE_PRIORITY[previous[1]]
    ):
        return previous
    return code, source


class ProxiesMixin(SpaceBase):
    # --------------------------------------------------------- добавление

    async def _add_proxy(
        self,
        url: str | None = None,
        *,
        pool: str,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        max_identities: int | None = 3,
        id: UUID | None = None,
    ) -> tuple[UUID, bool]:
        """Добавить прокси в пул; повтор с тем же fingerprint возвращает существующий (id, False)."""
        (result,) = await self._insert_proxies(
            [self._prepare_proxy(url, pool, scheme, host, port, username, password, max_identities, id)]
        )
        return result

    async def _add_proxies(
        self, urls: Iterable[str], *, pool: str, max_identities: int | None = 3
    ) -> list[tuple[UUID, bool]]:
        rows = [
            self._prepare_proxy(u, pool, None, None, None, None, None, max_identities, None) for u in urls
        ]
        return await self._insert_proxies(rows)

    def _prepare_proxy(
        self,
        url: str | None,
        pool: str,
        scheme: str | None,
        host: str | None,
        port: int | None,
        username: str | None,
        password: str | None,
        max_identities: int | None,
        proxy_id: UUID | None,
        *,
        kind: str | None = None,
        country: str | None = None,
        country_source: str | None = None,
    ) -> NewProxy:
        if url is not None:
            parsed = parse_proxy_url(url)
        else:
            if not (scheme and host and port):
                raise ValidationFailed("прокси: нужен url или scheme/host/port")
            parsed = parse_proxy_url(f"{scheme}://{_url_host(host)}:{port}")
            parsed = replace(parsed, username=username, password=password)
        if not pool or len(pool) > 128:
            raise ValidationFailed("пул прокси: от 1 до 128 символов")
        _validate_capacity(max_identities)
        validate_kind(kind)
        country = normalize_country(country)
        validate_country_source(country_source)
        if country is None and country_source is not None:
            raise ValidationFailed("для источника страны нужен код страны")
        proxy_id = proxy_id or new_id()
        secret = ProxySecret(
            username=parsed.username, password=SecretStr(parsed.password) if parsed.password else None
        )
        payload = payload_dict(secret)
        fingerprint = sha256(fingerprint_value(parsed.scheme, parsed.host, parsed.port, parsed.username))
        return NewProxy(
            id=proxy_id,
            pool=pool,
            scheme=parsed.scheme,
            host=parsed.host,
            port=parsed.port,
            fingerprint=fingerprint,
            max_identities=max_identities,
            secret=payload,
            kind=kind,
            country=country,
            country_source=(country_source or "manual") if country is not None else None,
        )

    async def _insert_proxies(
        self, rows: list[NewProxy], *, fail_existing: bool = False
    ) -> list[tuple[UUID, bool]]:
        """Вставить одной транзакцией; `fail_existing` — любой существующий адрес откатывает всё."""
        async with self._tx() as tx:
            return await self._insert_into(tx, rows, fail_existing)

    async def _create_proxies(
        self, rows: list[NewProxy], *, fail_existing: bool = False
    ) -> list[tuple[ProxyRow, bool]]:
        """Вставить пачкой и вернуть строки из той же транзакции, в порядке входа.

        Своя транзакция чтения под `using(session)` незафиксированную вставку не видит (C0.1).
        Число запросов не зависит от размера пачки (C1.1).
        """
        async with self._tx() as tx:
            results = await tx.insert_proxies(rows)
            existing = [
                f"{row.scheme}://{row.host}:{row.port}"
                for row, (_found, created) in zip(rows, results, strict=True)
                if not created
            ]
            if fail_existing and existing:
                raise AlreadyExists("proxy", ", ".join(existing))
            return results

    async def _import_proxies(
        self, rows: list[NewProxy], *, actor: str
    ) -> list[tuple[ProxyRow, Literal["created", "updated", "skipped"]]]:
        first: dict[str, NewProxy] = {}
        for row in rows:
            first.setdefault(row.fingerprint, row)
        if not first:
            return []

        async with self._tx() as tx:
            matches = await tx.proxy_matches(list(first))
            existing = {fingerprint: proxy_id for fingerprint, (proxy_id, _group) in matches.items()}
            pending = [first[fingerprint] for fingerprint in sorted(first.keys() - existing.keys())]
            outcomes: dict[str, tuple[ProxyRow, Literal["created", "updated", "skipped"]]] = {}
            for row, (found, created) in zip(pending, await tx.insert_proxies(pending), strict=True):
                if created:
                    outcomes[row.fingerprint] = (found, "created")
                else:
                    existing[row.fingerprint] = found.id

            if existing:
                await tx.proxy_lock_rows(sorted(set(existing.values())))
            for fingerprint, proxy_id in existing.items():
                current = await tx.get_proxy(proxy_id)
                if current is None or current.fingerprint != fingerprint:
                    raise ConcurrentModification("proxy", proxy_id)
                updated = await self._apply_proxy_import(tx, current, first[fingerprint], actor=actor)
                outcomes[fingerprint] = (current, "skipped") if updated is None else (updated, "updated")

            results: list[tuple[ProxyRow, Literal["created", "updated", "skipped"]]] = []
            for row in rows:
                stored, outcome = outcomes[row.fingerprint]
                results.append((stored, outcome if first[row.fingerprint] is row else "skipped"))
            return results

    async def _apply_proxy_import(
        self, tx: StoreTx, current: ProxyRow, incoming: NewProxy, *, actor: str
    ) -> ProxyRow | None:
        values: dict[str, Any] = {}
        if incoming.kind is not None and incoming.kind != current.kind:
            values["kind"] = incoming.kind
        if incoming.country is not None:
            country, source = _updated_country(current, False, incoming.country, incoming.country_source)
            if country != current.country:
                values["country"] = country
            if source != current.country_source:
                values["country_source"] = source

        fields = list(values)
        password = incoming.secret.get("password")
        if password is not None and password != current.secret.get("password"):
            secret = current.secret | {"password": password}
            await tx.set_proxy_secret(current.id, current.fingerprint, secret)
            fields.insert(0, "credentials")
        if not fields:
            return None
        if values:
            await tx.update_proxy(current.id, values)
        await self._proxy_updated(tx, current, actor, fields)
        return await self._proxy(tx, current.id)

    @staticmethod
    async def _insert_into(tx: StoreTx, rows: list[NewProxy], fail_existing: bool) -> list[tuple[UUID, bool]]:
        results = [await tx.insert_proxy(row) for row in rows]
        existing = [
            f"{row.scheme}://{row.host}:{row.port}"
            for row, (_id, created) in zip(rows, results, strict=True)
            if not created
        ]
        if fail_existing and existing:
            raise AlreadyExists("proxy", ", ".join(existing))
        return results

    # --------------------------------------------------------- чтение

    async def _find_proxy_matches(self, fingerprints: Sequence[str]) -> dict[str, tuple[UUID, str]]:
        if self._batch_tx is not None:
            return await self._batch_tx.proxy_matches(fingerprints)
        try:
            ref = await self.hub._space_ref(self.slug, self._title, self._space_id)
        except NotFound:
            if not self._create:
                raise
            return {}  # Предварительная проверка не создаёт пространство.
        async with self.hub._store.transaction(ref, session=self._session) as tx:
            return await tx.proxy_matches(fingerprints)

    async def _get_proxy(self, proxy_id: UUID) -> ProxyRow:
        async with self._tx(own=True) as tx:
            return await self._proxy(tx, proxy_id)

    async def _proxy_url(self, proxy_id: UUID) -> str:
        """URL прокси с логином и паролем."""
        return self._proxy_url_of(await self._get_proxy(proxy_id))

    def _proxy_url_of(self, row: ProxyRow) -> str:
        secret = ProxySecret.model_validate(row.secret)
        auth = ""
        if secret.username:
            auth = quote(secret.username, safe="")
            if secret.password:
                auth += ":" + quote(secret.password.get_secret_value(), safe="")
            auth += "@"
        return f"{row.scheme}://{auth}{_url_host(row.host)}:{row.port}"

    @staticmethod
    async def _proxy(tx: StoreTx, proxy_id: UUID) -> ProxyRow:
        row = await tx.get_proxy(proxy_id)
        if row is None:
            raise NotFound("proxy", proxy_id)
        return row

    # --------------------------------------------------------- здоровье

    @property
    def _proxy_health(self) -> ProxyHealthPolicy:
        policy: ProxyHealthPolicy = self.hub.proxy_health
        return policy

    async def _report_proxy_failure(
        self, proxy_id: UUID, *, weight: float = 1.0, actor: str = "worker", raw_status: str | None = None
    ) -> str:
        """Ошибка по вине прокси (FR-8.4): счёт ошибок; при пороге — карантин с перепроверкой."""
        policy = self._proxy_health
        async with self._tx(own=True) as tx:
            known = await self._proxy(tx, proxy_id)
            if not known.enabled:
                return known.status  # выключенный прокси автоматика не трогает (D-224)
            # сложение выполняет хранилище одной командой: параллельные сообщения не теряются (R2-F23)
            score = await tx.add_proxy_error(proxy_id, weight)
            row = await self._proxy(tx, proxy_id)
            if score is None or score < policy.error_threshold:
                return row.status
            now = await tx.now()
            decision = await self._apply(
                tx,
                row,
                Observation(
                    ProxyStatus.QUARANTINED,
                    observed_at=now,
                    source=ChangeSource.ERROR,
                    raw_status=raw_status,
                    actor=actor,
                ),
                {"error_score": score, "fail_streak": 0, "next_check_at": now + policy.base_backoff},
            )
            return decision.state.state

    async def _report_proxy_success(self, proxy_id: UUID, *, actor: str = "worker") -> None:
        async with self._tx(own=True) as tx:
            row = await self._proxy(tx, proxy_id)
            if not row.enabled or (row.error_score == 0 and row.status == ProxyStatus.ALIVE):
                return
            await tx.proxy_lock_rows([proxy_id])
            row = await self._proxy(tx, proxy_id)
            if not row.enabled or (row.error_score == 0 and row.status == ProxyStatus.ALIVE):
                return
            now = await tx.now()
            if row.pinned_until is not None and row.pinned_until > now:
                return
            await self._apply(
                tx,
                row,
                Command(ProxyStatus.ALIVE, actor=actor, reason="успешная операция через прокси"),
                {"checked_at": now, "error_score": 0.0, "fail_streak": 0, "next_check_at": None},
            )

    async def _recheck_proxies(self, checker: ProxyChecker, *, limit: int = 50) -> dict[UUID, str]:
        """Плановая перепроверка: `quarantined` и (редко) `dead`, у которых наступил срок."""
        async with self._tx(own=True) as tx:
            due = await tx.due_proxies(limit)
        return await self._recheck_batch(due, checker, actor="maintenance", manual=False)

    async def _recheck_group(
        self,
        group: str,
        checker: ProxyChecker,
        *,
        actor: str,
        limit: int = 500,
        include_alive: bool = False,
    ) -> dict[UUID, str]:
        """Массовая ручная перепроверка недоступных (или всех) прокси группы, не дожидаясь срока."""
        async with self._tx(own=True) as tx:
            page = await tx.proxy_read_page(limit=limit, before=None, pool=group, status=None, capacity=None)
        selected = [row.id for row in page if include_alive or row.status != ProxyStatus.ALIVE]
        return await self._recheck_selected(selected, checker, actor=actor, include_alive=include_alive)

    async def _recheck_selected(
        self, proxy_ids: Sequence[UUID], checker: ProxyChecker, *, actor: str, include_alive: bool
    ) -> dict[UUID, str]:
        """Ручная перепроверка выбранных прокси: исчезнувший прокси пропускается."""
        results = await self._recheck_batch(
            list(proxy_ids), checker, actor=actor, manual=True, include_alive=include_alive
        )
        # выход из карантина требует двух успешных проверок подряд — как у recheck одного прокси
        again = [proxy_id for proxy_id in results if await self._awaits_confirmation(proxy_id)]
        results.update(await self._recheck_batch(again, checker, actor=actor, manual=True))
        return results

    async def _awaits_confirmation(self, proxy_id: UUID) -> bool:
        try:
            return (await self._get_proxy(proxy_id)).pending_observation == ProxyStatus.ALIVE
        except NotFound:
            return False  # удалён во время проверки

    async def _recheck_batch(
        self,
        proxy_ids: list[UUID],
        checker: ProxyChecker,
        *,
        actor: str,
        manual: bool,
        include_alive: bool = False,
    ) -> dict[UUID, str]:
        """Проверить прокси параллельно и применить исходы.

        Сбой чекера и одновременный отказ всех прокси группы не считаются отказом прокси: это
        почти всегда недоступность контрольного адреса или провайдера целиком (R2-F04). Такие
        прокси остаются как есть и проверяются позже; пишется событие `proxy.checker.failed`.
        `include_alive=True` проверяет и рабочие прокси (ручная проверка выбранных, D-390).
        """
        rows = []
        for proxy_id in proxy_ids:
            try:
                rows.append(await self._get_proxy(proxy_id))
            except NotFound:
                continue  # удалён после отбора
        rows = [
            row
            for row in rows
            if (include_alive or row.status != ProxyStatus.ALIVE)
            and (manual or (row.enabled and not self._is_pinned(row)))
        ]
        if not rows:
            return {}
        slots = asyncio.Semaphore(max(1, self._proxy_health.check_concurrency))

        async def probe(row: ProxyRow) -> bool | None:
            async with slots:
                return await self._check(row, checker)

        outcomes = await asyncio.gather(*(probe(row) for row in rows))
        by_group: dict[str, list[bool | None]] = {}
        for row, outcome in zip(rows, outcomes, strict=True):
            by_group.setdefault(row.pool, []).append(outcome)
        # отказ всех при двух и более проверенных — подозрение на общий сбой, а не на каждый прокси
        outage = {
            group
            for group, results in by_group.items()
            if len(results) >= 2 and all(result is False for result in results)
        }
        statuses: dict[UUID, str] = {}
        deferred: dict[tuple[str, str], int] = {}
        for row, outcome in zip(rows, outcomes, strict=True):
            if outcome is None or row.pool in outage:
                reason = "checker_error" if outcome is None else "all_failed"
                deferred[(row.pool, reason)] = deferred.get((row.pool, reason), 0) + 1
                # о рабочем прокси сбой чекера ничего не говорит: дата проверки не меняется
                statuses[row.id] = (
                    row.status if row.status == ProxyStatus.ALIVE else await self._defer_check(row)
                )
            elif row.status == ProxyStatus.ALIVE:
                statuses[row.id] = await self._apply_alive_check(row, outcome, actor=actor)
            else:
                statuses[row.id] = await self._apply_check(row, outcome, actor=actor, manual=manual)
        for (group, reason), count in deferred.items():
            await self._checker_failed(group, reason, count, actor)
        return statuses

    def _is_pinned(self, row: ProxyRow) -> bool:
        """Статус закреплён вручную. По часам хаба — быстрый отсев; точная проверка — в транзакции."""
        return row.pinned_until is not None and row.pinned_until > self.hub.clock.now()

    async def _check(self, row: ProxyRow, checker: ProxyChecker) -> bool | None:
        """Один вызов чекера: `True`/`False` — ответ о прокси, `None` — чекер упал сам."""
        url = self._proxy_url_of(row)
        try:
            return bool(await asyncio.wait_for(checker(url), timeout=self._proxy_health.check_timeout))
        except TimeoutError:
            return False  # прокси не ответил за отведённое время
        except Exception as exc:
            # без traceback: в тексте исключения сетевого клиента бывает URL с паролем прокси
            logger.warning("чекер прокси %s упал: %s", row.id, describe_error(exc))
            return None

    async def _defer_check(self, row: ProxyRow) -> str:
        """Отложить перепроверку, не засчитывая отказ."""
        policy = self._proxy_health
        async with self._tx(own=True) as tx:
            current = await self._proxy(tx, row.id)
            now = await tx.now()
            pause = policy.dead_delay() if current.status == ProxyStatus.DEAD else policy.delay(0)
            await tx.update_proxy(row.id, {"checked_at": now, "next_check_at": now + pause})
            return current.status

    async def _checker_failed(self, group: str, reason: str, count: int, actor: str) -> None:
        try:
            async with self._tx(own=True) as tx:
                await self._emit(
                    tx,
                    EventDraft(
                        "proxy.checker.failed",
                        actor=actor,
                        data={"pool": group, "reason": reason, "proxies": count},
                    ),
                )
        except Exception as exc:
            logger.warning("не удалось записать proxy.checker.failed: %s", describe_error(exc))

    async def _recheck_proxy(self, proxy_id: UUID, checker: ProxyChecker, *, actor: str) -> str:
        """Ручная перепроверка: до двух проверок подряд — выход из карантина или `dead` подтверждается."""
        status = await self._recheck_once(proxy_id, checker, actor=actor, manual=True)
        row = await self._get_proxy(proxy_id)
        if row.pending_observation == ProxyStatus.ALIVE:
            status = await self._recheck_once(proxy_id, checker, actor=actor, manual=True)
        return status

    async def _recheck_once(
        self, proxy_id: UUID, checker: ProxyChecker, *, actor: str, manual: bool = False
    ) -> str:
        row = await self._get_proxy(proxy_id)
        if row.status == ProxyStatus.ALIVE or (not manual and (self._is_pinned(row) or not row.enabled)):
            return row.status
        outcome = await self._check(row, checker)
        if outcome is None:
            return await self._defer_check(row)
        return await self._apply_check(row, outcome, actor=actor, manual=manual)

    async def _apply_alive_check(self, row: ProxyRow, ok: bool, *, actor: str) -> str:
        """Исход ручной проверки рабочего прокси (D-390).

        Успех отмечает дату проверки и сбрасывает счёт ошибок. Отказ — наблюдение карантина сразу:
        человек сам попросил проверить, порог ошибок операций здесь не нужен. Закреплённый статус
        не меняется.
        """
        policy = self._proxy_health
        try:
            async with self._tx(own=True) as tx:
                current = await self._proxy(tx, row.id)
                if current.status != row.status:
                    return current.status  # изменился параллельно
                now = await tx.now()
                if ok:
                    await tx.update_proxy(
                        row.id,
                        {
                            "checked_at": now,
                            "last_check_success_at": now,
                            "error_score": 0.0,
                            "fail_streak": 0,
                            "next_check_at": None,
                        },
                    )
                    return current.status
                decision = await self._apply(
                    tx,
                    current,
                    Observation(
                        ProxyStatus.QUARANTINED, observed_at=now, source=ChangeSource.PROBE, actor=actor
                    ),
                    {
                        "checked_at": now,
                        "last_check_failure_at": now,
                        "fail_streak": 1,
                        "next_check_at": now + policy.delay(1),
                    },
                )
                return decision.state.state
        except ConcurrentModification:
            return (await self._get_proxy(row.id)).status

    async def _apply_check(self, row: ProxyRow, ok: bool, *, actor: str, manual: bool) -> str:
        policy = self._proxy_health
        try:
            async with self._tx(own=True) as tx:
                current = await self._proxy(tx, row.id)
                if current.status != row.status:
                    return current.status  # изменился параллельно
                now = await tx.now()
                if not manual and current.pinned_until is not None and current.pinned_until > now:
                    return current.status  # закрепление защищает от автоматических переходов (R2-F14)
                if not manual and not current.enabled:
                    return current.status  # выключен во время проверки (D-224)
                if ok:
                    extra: dict[str, Any] = {
                        "checked_at": now,
                        "last_check_success_at": now,
                        "next_check_at": now + policy.base_backoff,
                    }
                    decision = await self._apply(
                        tx, current, Observation(ProxyStatus.ALIVE, observed_at=now, actor=actor), extra
                    )
                    if decision.state.state == ProxyStatus.ALIVE:
                        await tx.update_proxy(
                            row.id, {"fail_streak": 0, "error_score": 0.0, "next_check_at": None}
                        )
                    return decision.state.state
                streak = current.fail_streak + 1
                extra = {"checked_at": now, "last_check_failure_at": now, "fail_streak": streak}
                if current.status == ProxyStatus.QUARANTINED and streak >= policy.dead_after:
                    # dead не навсегда: редкая автоматическая перепроверка вернёт ожившую группу (R2-F04)
                    extra["next_check_at"] = now + policy.dead_delay()
                    change: Change = Command(
                        ProxyStatus.DEAD, actor=actor, reason=f"{streak} неудачных перепроверок"
                    )
                else:
                    pause = (
                        policy.dead_delay() if current.status == ProxyStatus.DEAD else policy.delay(streak)
                    )
                    extra["next_check_at"] = now + pause
                    change = Observation(
                        current.status, observed_at=now, actor=actor
                    )  # сбросить ожидание выхода
                return (await self._apply(tx, current, change, extra)).state.state
        except ConcurrentModification:
            return (await self._get_proxy(row.id)).status

    async def _override_proxy(
        self,
        proxy_id: UUID,
        status: ProxyStatus | str,
        *,
        reason: str,
        actor: str,
        pin_for: timedelta | None = None,
    ) -> str:
        """Ручная правка здоровья прокси (FR-9.1): причина и автор обязательны."""
        async with self._tx() as tx:
            row = await self._proxy(tx, proxy_id)
            extra: dict[str, Any] = {}
            if str(status) == ProxyStatus.ALIVE:
                extra = {"fail_streak": 0, "error_score": 0.0, "next_check_at": None}
            elif str(status) == ProxyStatus.QUARANTINED:
                extra = {"next_check_at": await tx.now() + self._proxy_health.base_backoff}
            change = machine.Override(to=str(status), reason=reason, actor=actor, pin_for=pin_for)
            return (await self._apply(tx, row, change, extra)).state.state

    async def _set_proxy_enabled(
        self, proxy_id: UUID, enabled: bool, *, actor: str, reason: str | None = None, unbind: bool = False
    ) -> ProxyRow:
        """Выключить или включить прокси (D-224). Здоровье не меняется; повтор — без события.

        Выключение требует причины; `unbind=True` отвязывает аккаунты в той же транзакции.
        Включение назначает перепроверку недоступному прокси на текущий момент.
        """
        if enabled:
            if not isinstance(actor, str) or not actor.strip():
                raise ValidationFailed("включение прокси требует автора")
            actor = actor.strip()
        else:
            actor, reason = require_actor_and_reason(actor, reason, "выключение прокси")
        async with self._tx() as tx:
            row = await self._proxy(tx, proxy_id)
            if row.enabled == enabled:
                return row
            now = await tx.now()
            data: dict[str, Any] = {"pool": row.pool, "host": row.host, "port": row.port}
            drafts: list[EventDraft] = []
            if enabled:
                values: dict[str, Any] = {
                    "enabled": True,
                    "disabled_reason": None,
                    "disabled_by": None,
                    "disabled_at": None,
                }
                if row.status != ProxyStatus.ALIVE:
                    values["next_check_at"] = now  # сведения о здоровье за время простоя устарели
            else:
                values = {
                    "enabled": False,
                    "disabled_reason": reason,
                    "disabled_by": actor,
                    "disabled_at": now,
                }
                data["reason"] = reason
                if unbind:
                    bound = {
                        item.identity_id: item.service for item in await tx.proxy_bound_identities(proxy_id)
                    }
                    unbound = await tx.unbind_proxy(proxy_id)
                    data["unbound"] = len(unbound)
                    drafts = [
                        EventDraft(
                            "proxy.binding.changed",
                            actor=actor,
                            service=bound.get(identity_id) or (await self._identity(tx, identity_id)).service,
                            identity_id=identity_id,
                            data={
                                "from_proxy_id": str(proxy_id),
                                "to_proxy_id": None,
                                "reason": "proxy disabled",
                                "pool": row.pool,
                            },
                        )
                        for identity_id in unbound
                    ]
            await tx.update_proxy(proxy_id, values)
            drafts.append(
                EventDraft(
                    "proxy.enabled" if enabled else "proxy.disabled",
                    actor=actor,
                    proxy_id=proxy_id,
                    data=data,
                )
            )
            await self._emit(tx, *drafts)
            return await self._proxy(tx, proxy_id)

    async def _delete_proxy(self, proxy_id: UUID, *, actor: str, unbind: bool = False) -> int:
        """Удалить прокси; с привязанными аккаунтами — только при unbind=True.

        Возвращает число отвязанных аккаунтов.
        """
        from identity_hub.proxy_allocator import prepare_proxy_delete

        async with self._tx() as tx:
            row = await self._proxy(tx, proxy_id)
            bound = await tx.proxy_bound_identities(proxy_id)
            if bound and not unbind:
                raise ValidationFailed(
                    f"к прокси привязано аккаунтов: {len(bound)}; перепривяжите их или удалите с unbind=True"
                )
            unbound = await prepare_proxy_delete(tx, proxy_id, unbind=unbind)
            row = await self._proxy(tx, proxy_id)
            services = {
                identity_id: (await self._identity(tx, identity_id)).service for identity_id in unbound
            }
            await tx.delete_proxy(proxy_id)
            drafts = [
                EventDraft(
                    "proxy.binding.changed",
                    actor=actor,
                    service=services.get(identity_id),
                    identity_id=identity_id,
                    data={
                        "from_proxy_id": str(proxy_id),
                        "to_proxy_id": None,
                        "reason": "proxy deleted",
                        "pool": row.pool,
                    },
                )
                for identity_id in unbound
            ]
            drafts.append(
                EventDraft(
                    "proxy.deleted",
                    actor=actor,
                    data={
                        "proxy_id": str(proxy_id),
                        "pool": row.pool,
                        "host": row.host,
                        "port": row.port,
                        "unbound": len(unbound),
                    },
                )
            )
            await self._emit(tx, *drafts)
            return len(unbound)

    async def _replace_proxy_credentials(
        self, proxy_id: UUID, *, username: str | None, password: str | None, actor: str
    ) -> ProxyRow:
        """Сменить логин и пароль прокси; адрес и привязки остаются. Возвращает строку после записи."""
        if password and not username:
            raise ValidationFailed("прокси: пароль без логина не задаётся")
        secret = ProxySecret(username=username, password=SecretStr(password) if password else None)
        payload = payload_dict(secret)
        async with self._tx() as tx:
            await tx.proxy_lock_rows([proxy_id])
            row = await self._proxy(tx, proxy_id)
            fingerprint = sha256(fingerprint_value(row.scheme, row.host, row.port, username))
            other = await tx.proxy_by_fingerprint([fingerprint])
            if other is not None and other != proxy_id:
                raise AlreadyExists("proxy", f"{row.scheme}://{row.host}:{row.port}")
            await tx.set_proxy_secret(proxy_id, fingerprint, payload)
            await self._proxy_updated(tx, row, actor, ["credentials"])
            return await self._proxy(tx, proxy_id)

    async def _update_proxy(
        self,
        proxy_id: UUID,
        *,
        scheme: str | None,
        host: str | None,
        port: int | None,
        username: str | _Unset | None,
        password: str | _Unset | None,
        kind: str | _Unset | None,
        country: str | _Unset | None,
        country_source: str | _Unset | None,
        max_identities: int | _Unset | None,
        actor: str,
    ) -> ProxyRow:
        """Сменить адрес и, если заданы, логин и пароль; привязки, статус и счётчики остаются.

        Отпечаток пересчитывается; та же пара «адрес, логин» у другого прокси — `AlreadyExists`.
        """
        if all(value is None for value in (scheme, host, port)) and all(
            value is UNSET for value in (username, password, kind, country, country_source, max_identities)
        ):
            raise ValidationFailed("прокси: укажите, что изменить")
        async with self._tx() as tx:
            await tx.proxy_lock_rows([proxy_id])
            row = await self._proxy(tx, proxy_id)
            current = ProxySecret.model_validate(row.secret)
            old_password = current.password.get_secret_value() if current.password else None
            new_username = current.username if isinstance(username, _Unset) else username
            new_password = old_password if isinstance(password, _Unset) else password
            if new_password and not new_username:
                raise ValidationFailed("прокси: пароль без логина не задаётся")
            new_host = row.host if host is None else host
            address = parse_proxy_url(
                f"{row.scheme if scheme is None else scheme}://"
                f"{f'[{new_host}]' if ':' in new_host else new_host}:{row.port if port is None else port}"
            )
            values = {
                name: getattr(address, name)
                for name in ("scheme", "host", "port")
                if getattr(address, name) != getattr(row, name)
            }
            address_changed = bool(values)
            credentials_changed = (new_username or None, new_password or None) != (
                current.username,
                old_password,
            )
            fields = list(values)
            if credentials_changed:
                fields.append("credentials")
            if not isinstance(kind, _Unset):
                validate_kind(kind)
                if kind != row.kind:
                    values["kind"] = kind
                    fields.append("kind")
            if not isinstance(max_identities, _Unset):
                _validate_capacity(max_identities)
                if max_identities != row.max_identities:
                    values["max_identities"] = max_identities
                    fields.append("max_identities")
            new_country, new_source = _updated_country(row, address_changed, country, country_source)
            for name, value in (("country", new_country), ("country_source", new_source)):
                if value != getattr(row, name):
                    values[name] = value
                    fields.append(name)
            if not fields:
                return row
            if address_changed or credentials_changed:
                fingerprint = sha256(
                    fingerprint_value(address.scheme, address.host, address.port, new_username)
                )
                other = await tx.proxy_by_fingerprint([fingerprint])
                if other is not None and other != proxy_id:
                    raise AlreadyExists("proxy", f"{address.scheme}://{address.host}:{address.port}")
                secret = ProxySecret(
                    username=new_username or None, password=SecretStr(new_password) if new_password else None
                )
                await tx.set_proxy_secret(proxy_id, fingerprint, payload_dict(secret))
            if values:
                await tx.update_proxy(proxy_id, values)
            data: dict[str, Any] = {
                "fields": fields,
                "pool": row.pool,
                "host": address.host,
                "port": address.port,
            }
            if address_changed:
                data |= {"from_scheme": row.scheme, "from_host": row.host, "from_port": row.port}
            await self._emit(tx, EventDraft("proxy.updated", actor=actor, proxy_id=proxy_id, data=data))
            return await self._proxy(tx, proxy_id)

    async def _move_proxy(self, proxy_id: UUID, *, group: str, actor: str) -> ProxyRow:
        """Перенести прокси в другую группу; привязки сохраняются. Возвращает строку после записи."""
        if not group or len(group) > 128:
            raise ValidationFailed("пул прокси: от 1 до 128 символов")
        async with self._tx() as tx:
            await tx.proxy_lock_rows([proxy_id])
            row = await self._proxy(tx, proxy_id)
            if row.pool == group:
                return row
            await tx.update_proxy(proxy_id, {"pool": group})
            await self._proxy_updated(tx, replace(row, pool=group), actor, ["group"], previous=row.pool)
            return await self._proxy(tx, proxy_id)

    async def _proxy_updated(
        self, tx: StoreTx, row: ProxyRow, actor: str, fields: list[str], *, previous: str | None = None
    ) -> None:
        data: dict[str, Any] = {"fields": fields, "pool": row.pool, "host": row.host, "port": row.port}
        if previous is not None:
            data["from_pool"] = previous
        await self._emit(tx, EventDraft("proxy.updated", actor=actor, proxy_id=row.id, data=data))

    async def _unbind_identity(
        self, identity_id: UUID, *, reason: str, actor: str, expected_binding_id: UUID | None = None
    ) -> bool:
        """Снять привязку/резерв; активное использование строгого proxy удерживает место."""
        from identity_hub.proxy_allocator import detach

        actor, reason = require_actor_and_reason(actor, reason, "отвязка прокси")
        async with self._tx() as tx:
            await tx.lock_identities([identity_id])
            identity = await self._identity(tx, identity_id)
            bindings = await tx.proxy_bindings(identity_id=identity_id)
            result = await detach(tx, identity_id, expected_binding_id=expected_binding_id)
            if result is None and not bindings:
                return False
            previous = bindings[0].proxy_id if bindings else None
            if previous is None:
                return True  # Только резерв: постоянная пара не менялась (аудит назначения — PA4.2).
            proxy = await tx.get_proxy(previous)
            await self._emit(
                tx,
                EventDraft(
                    "proxy.binding.changed",
                    actor=actor,
                    service=identity.service,
                    identity_id=identity_id,
                    data={
                        "from_proxy_id": str(previous),
                        "to_proxy_id": None,
                        "reason": reason,
                        "pool": proxy.pool if proxy else None,
                    },
                ),
            )
            return True

    async def _rebind_proxy(
        self,
        identity_id: UUID,
        proxy_id: UUID,
        *,
        reason: str,
        actor: str,
        expected_binding_id: UUID | None = None,
    ) -> bool:
        """Доверенное назначение с физическим лимитом и проверкой поколения."""
        from identity_hub.proxy_allocator import rebind

        actor, reason = require_actor_and_reason(actor, reason, "перепривязка прокси")
        async with self._tx() as tx:
            previous, claimed = await rebind(
                tx, identity_id, proxy_id, expected_binding_id=expected_binding_id
            )
            if previous == claimed:
                return False
            identity = await self._identity(tx, identity_id)
            target = await self._proxy(tx, claimed)
            await self._emit(
                tx,
                EventDraft(
                    "proxy.binding.changed",
                    actor=actor,
                    service=identity.service,
                    identity_id=identity_id,
                    proxy_id=claimed,
                    data={
                        "from_proxy_id": str(previous) if previous else None,
                        "to_proxy_id": str(claimed),
                        "reason": reason,
                        "pool": target.pool,
                    },
                ),
            )
            return True

    async def _apply(
        self, tx: StoreTx, row: ProxyRow, change: Change, extra: dict[str, Any]
    ) -> RegionDecision:
        now = await tx.now()
        current = _region_state(row)
        decision = machine.apply(PROXY_HEALTH, current, change, now)
        if decision.outcome is Outcome.STALE:
            return decision
        new = decision.state
        values = {
            **extra,
            "status": new.state,
            "status_changed_at": new.changed_at,
            "status_source": str(new.change_source),
            "pinned_until": new.pinned_until,
            "pending_observation": new.pending_observation,
            "down_since": None if new.state == ProxyStatus.ALIVE else row.down_since or new.changed_at,
        }
        if not await tx.update_proxy(row.id, values, {"status": row.status}):
            raise ConcurrentModification("proxy", row.id)
        if decision.events:
            await self._emit(
                tx,
                *(
                    EventDraft(
                        e.type,
                        actor=new.changed_by or "system",
                        data={**e.data, "pool": row.pool, "host": row.host, "port": row.port},
                        severity=e.severity,
                        proxy_id=row.id,
                    )
                    for e in decision.events
                ),
            )
        return decision
