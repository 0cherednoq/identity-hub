"""`space.secrets` — секреты identity вне аренды: метаданные, чтение и замена."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from pydantic import BaseModel

from identity_hub.api._base import Namespace
from identity_hub.domain.credentials import ACTIVE, DISABLED, REVOKED
from identity_hub.errors import ValidationFailed
from identity_hub.read.cards import Credential

if TYPE_CHECKING:
    from identity_hub.read.access import AccessDetail, AccessSummary
    from identity_hub.read.cards import AccessCard

__all__ = ["Credential", "SecretRef", "Secrets"]


@dataclass(frozen=True, slots=True)
class SecretRef:
    """Какой секрет раскрыть: `SecretRef.CREDENTIALS`, `SecretRef.session("web")`,
    `SecretRef.PROFILE`, `SecretRef.evidence("kyc")`."""

    kind: str
    key: str = ""

    CREDENTIALS: ClassVar[SecretRef]

    @classmethod
    def session(cls, slot: str = "default") -> SecretRef:
        return cls("session", slot)

    @classmethod
    def credential(cls, kind: str, name: str = "default") -> SecretRef:
        """Запись credentials по виду и имени (IMP-09, D-216): `credential:kind/name`."""
        if not kind or not name:
            raise ValidationFailed("credential: нужны вид и имя")
        return cls("credential", f"{kind}/{name}")

    @classmethod
    def evidence(cls, factor: str) -> SecretRef:
        if not factor:
            raise ValidationFailed("evidence: нужен фактор верификации")
        return cls("evidence", factor)

    @classmethod
    def parse(cls, value: SecretRef | str) -> SecretRef:
        """Строковая форма `credentials`, `session[:slot]`, `evidence:<factor>`."""
        if isinstance(value, SecretRef):
            return value
        kind, _, key = value.partition(":")
        return cls(kind, key)

    def __str__(self) -> str:
        return f"{self.kind}:{self.key}" if self.key else self.kind


SecretRef.CREDENTIALS = SecretRef("credentials")


class Secrets(Namespace):
    """Секреты identity: `space.secrets`. Под арендой — `lease.credentials()` / `lease.session()`."""

    __slots__ = ()

    async def access_page(self, ids: Sequence[UUID]) -> dict[UUID, AccessSummary]:
        """Доступы и сведения о текущих сессиях для страницы до 500 аккаунтов."""
        return await self._space._access_page(ids)

    async def access(self, identity_id: UUID) -> AccessDetail:
        """Все записи credentials и сессий аккаунта со значениями и состоянием."""
        return await self._space._access_detail(identity_id)

    async def describe(self, identity_id: UUID) -> AccessCard:
        """Метаданные credentials и сессий (есть ли, версия, срок, статус) — без значений."""
        return await self._space._access_card(identity_id)

    async def reveal(
        self,
        identity_id: UUID,
        secret: SecretRef | str,
        *,
        actor: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Прочитать значение доступа. Параметры actor и reason сохранены на время перехода."""
        return await self._space._reveal_secret(identity_id, str(SecretRef.parse(secret)))

    async def replace_credentials(
        self,
        identity_id: UUID,
        credentials: BaseModel | Mapping[str, Any],
        *,
        actor: str,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
        reset_auth: bool = False,
    ) -> None:
        """Заменить credentials целиком (валидация схемой сервиса до транзакции).

        `idempotency_key` — повтор с теми же данными ничего не пишет, с другими —
        `IdempotencyConflict`; отпечаток команды учитывает значение доступа.
        `reset_auth=True` очищает код отказа в `no_session`/`session_invalid`, не отзывает сессию.
        """
        space = self._at(identity_id, expected_revision)
        await space._update_credentials(
            identity_id,
            credentials,
            actor=actor,
            idempotency_key=idempotency_key,
            reset_auth=reset_auth,
        )

    async def replace_session(
        self,
        identity_id: UUID,
        session: BaseModel | Mapping[str, Any],
        *,
        actor: str,
        slot: str = "default",
        expires_at: datetime | None = None,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
        mode: str = "in_place",
        expected_session_revision: int | None = None,
    ) -> None:
        """Заменить сессию слота вне аренды на текущей границе fencing; под арендой — `lease.save_session`.

        `mode="replace"` создаёт новую запись и отзывает прежнюю — она остаётся в истории (D-219).

        `idempotency_key` — как у `replace_credentials` (D-208).

        `expected_session_revision` — ревизия записи **слота** (не аккаунта): запись проходит,
        только если она не изменилась, иначе `RevisionConflict`; `0` — «создать, если записи нет»
        (D-357). `expected_revision` по-прежнему сверяет ревизию аккаунта.
        """
        await self._at(identity_id, expected_revision)._update_session(
            identity_id,
            session,
            actor=actor,
            slot=slot,
            expires_at=expires_at,
            idempotency_key=idempotency_key,
            mode=mode,
            expected_session_revision=expected_session_revision,
        )

    # ------------------------------------------------------------------ несколько credentials (IMP-09)

    async def put_credential(
        self,
        identity_id: UUID,
        kind: str,
        value: BaseModel | Mapping[str, Any],
        *,
        name: str = "default",
        public_value: Mapping[str, Any] | None = None,
        expires_at: datetime | None = None,
        actor: str,
        expected_revision: int | None = None,
        reset_auth: bool = False,
    ) -> Credential:
        """Создать или заменить запись (kind, name): секрет по схеме `Service.credential_schema(kind)`,
        открытая часть и срок. Отозванную запись заменить нельзя — `TransitionNotAllowed` (D-215).

        `reset_auth=True` атомарно снимает прошлый отказ `no_session`/`session_invalid`, не
        отзывает сессию. По умолчанию состояние `auth` не меняется.
        """
        space = self._at(identity_id, expected_revision)
        row = await space._put_credential(
            identity_id,
            kind,
            value,
            name=name,
            public_value=public_value,
            expires_at=expires_at,
            actor=actor,
            reset_auth=reset_auth,
        )
        return Credential.from_row(row, row.updated_at)

    async def credentials(self, identity_id: UUID) -> list[Credential]:
        """Записи credentials аккаунта без секретов, по (kind, name)."""
        rows, now = await self._space._credential_list(identity_id)
        return [Credential.from_row(row, now) for row in rows]

    async def disable_credential(
        self,
        identity_id: UUID,
        kind: str,
        name: str = "default",
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> bool:
        """`active → disabled`; `False` — уже выключена."""
        space = self._at(identity_id, expected_revision)
        return await space._set_credential_lifecycle(identity_id, kind, name, DISABLED, actor=actor)

    async def enable_credential(
        self,
        identity_id: UUID,
        kind: str,
        name: str = "default",
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> bool:
        """`disabled → active`; `False` — уже включена; отозванную — `TransitionNotAllowed`."""
        space = self._at(identity_id, expected_revision)
        return await space._set_credential_lifecycle(identity_id, kind, name, ACTIVE, actor=actor)

    async def revoke_credential(
        self,
        identity_id: UUID,
        kind: str,
        name: str = "default",
        *,
        actor: str,
        reason: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        """Отозвать навсегда (`revoked` — конечное); `False` — уже отозвана."""
        space = self._at(identity_id, expected_revision)
        return await space._set_credential_lifecycle(
            identity_id, kind, name, REVOKED, actor=actor, reason=reason
        )

    # ------------------------------------------------------- пометка валидности (C8.1, `D-326`)

    async def verify_credential(
        self,
        identity_id: UUID,
        kind: str = "default",
        name: str = "default",
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> Credential | None:
        """Отметить запись проверенной: `last_verified_at = now`, прошлый отказ снят.

        Для оператора и для своей операции проверки вне входа: пометка и событие аудита — одной
        транзакцией. `None` — записи `(kind, name)` у аккаунта нет. Жизненный цикл записи и
        состояние `auth` аккаунта не меняются.
        """
        space = self._at(identity_id, expected_revision)
        row = await space._mark_credential_validity(identity_id, kind, name, rejected=False, actor=actor)
        return Credential.from_row(row, row.updated_at) if row is not None else None

    async def reject_credential(
        self,
        identity_id: UUID,
        kind: str = "default",
        name: str = "default",
        *,
        actor: str,
        code: str,
        disable: bool | None = None,
        expected_revision: int | None = None,
    ) -> Credential | None:
        """Отметить запись отклонённой: `last_rejected_at = now`, `reject_code = code`.

        `code` — как `LoginFailure.code`: `[a-z][a-z0-9_.-]{0,63}`. `disable=None` — выключать ли
        запись, решает `Service.disable_rejected_credentials`; `True`/`False` переопределяют это
        на один вызов. Отозванную запись выключение не поднимает и не меняет. `None` — записи нет.
        """
        space = self._at(identity_id, expected_revision)
        row = await space._mark_credential_validity(
            identity_id, kind, name, rejected=True, actor=actor, code=code, disable=disable
        )
        return Credential.from_row(row, row.updated_at) if row is not None else None

    async def verify_session(
        self,
        identity_id: UUID,
        slot: str = "default",
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> bool:
        """Отметить текущую запись слота проверенной; `False` — её нет.

        Статус записи и состояние `auth` аккаунта не меняются.
        """
        return await self._at(identity_id, expected_revision)._mark_session_validity(
            identity_id, slot, rejected=False, actor=actor
        )

    async def reject_session(
        self,
        identity_id: UUID,
        slot: str = "default",
        *,
        actor: str,
        code: str,
        expected_revision: int | None = None,
    ) -> bool:
        """Отметить текущую запись слота отклонённой; `False` — её нет.

        Пометка не отзывает запись и не переводит `auth` в `session_invalid`: это делает вход и
        классификатор ошибок операции. Для конечного отзыва — `revoke_session`.
        """
        return await self._at(identity_id, expected_revision)._mark_session_validity(
            identity_id, slot, rejected=True, actor=actor, code=code
        )

    async def revoke_session(
        self,
        identity_id: UUID,
        slot: str = "default",
        *,
        actor: str,
        reason: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        """Отозвать сессию слота навсегда, без замены; `False` — отзывать нечего (IMP-10, D-219)."""
        return await self._at(identity_id, expected_revision)._revoke_session(
            identity_id, slot, actor=actor, reason=reason
        )
