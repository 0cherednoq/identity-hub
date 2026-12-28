"""Параметры команд аккаунтов и их перевод в вызовы библиотеки."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, ValidationError

from identity_hub import BatchResult, Lifecycle, Override, SpaceHandle
from identity_hub.domain.field_changes import NUMERIC_KINDS, is_explicit
from identity_hub.errors import ValidationFailed
from identity_hub.web._account_list_models import AccountConditions
from identity_hub.web._errors import ErrorBody

_MAX_BULK = 500
type Revision = Annotated[StrictInt, Field(ge=0)]
type Action = Literal[
    "add_tags",
    "remove_tags",
    "set_tags",
    "update_labels",
    "replace_labels",
    "set_note",
    "update_profile",
    "replace_profile",
    "replace_attributes",
    "activate",
    "retire",
    "set_lifecycle",
    "restore_standing",
    "ban",
    "freeze",
    "cool_down",
    "override",
    "unpin",
    "replace_credentials",
    "replace_session",
    "delete",
    "patch_data",
    "assign_proxy",
    "unbind_proxy",
]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Tags(_Params):
    tags: list[str]


class _Labels(_Params):
    labels: dict[str, Any]


class _Note(_Params):
    note: str | None


class _Profile(_Params):
    profile: dict[str, Any]


class _Attributes(_Params):
    attributes: dict[str, Any]


class _OptionalReason(_Params):
    reason: str | None = None


class _Lifecycle(_OptionalReason):
    state: Lifecycle


class _Reason(_Params):
    reason: str


class _CoolDown(_OptionalReason):
    until: AwareDatetime | None = None
    for_: timedelta | None = None


class _Override(_Reason):
    region: str
    key: str | None = None
    state: str
    code: str | None = None
    until: AwareDatetime | None = None
    pin_for: timedelta | None = None

    def to_override(self, actor: str) -> Override:
        return Override(
            self.region, self.key, self.state, self.reason, actor, self.pin_for, self.code, self.until
        )


class _Unpin(_Reason):
    region: str
    key: str = ""


class _Credentials(_Params):
    credentials: dict[str, Any]
    reset_auth: bool = False


class _Session(_Params):
    session: dict[str, Any]
    slot: str = "default"
    expires_at: AwareDatetime | None = None
    mode: Literal["in_place", "replace"] = "in_place"
    expected_session_revision: Revision | None = None


class _Delete(_Params):
    revoke: bool = False


class _DataPatch(_Params):
    """Ручная правка полей документа `Service.data` из карточки: пишется как `correction`."""

    namespace: str
    changes: dict[str, Any]
    reason: str | None = None
    expected_version: Revision | None = None

    async def apply(self, handle: SpaceHandle, identity_id: UUID, *, actor: str) -> None:
        if self.reason is None or not self.reason.strip():
            service = (await handle.identities.get(identity_id)).service
            for field in (await handle.fields.catalog(service)).values():
                if (
                    field.source == "data"
                    and field.namespace == self.namespace
                    and field.history
                    and field.kind in NUMERIC_KINDS
                    and is_explicit(self.changes, field.path)
                ):
                    raise ValidationFailed(f"{field.key}: правка числового поля с историей требует reason")
        await handle.data.patch(
            identity_id,
            self.namespace,
            self.changes,
            actor=actor,
            expected_version=self.expected_version,
            correction=True,
            reason=self.reason,
        )


class _AssignProxy(_Reason):
    """Без `proxy_id` прокси выбирается по правилам сервиса, как при выдаче (`proxies.assign`)."""

    proxy_id: UUID | None = None


class _UnbindProxy(_Reason):
    pass


_ACTION_PARAMS: dict[Action, type[_Params]] = {
    "add_tags": _Tags,
    "remove_tags": _Tags,
    "set_tags": _Tags,
    "update_labels": _Labels,
    "replace_labels": _Labels,
    "set_note": _Note,
    "update_profile": _Profile,
    "replace_profile": _Profile,
    "replace_attributes": _Attributes,
    "activate": _OptionalReason,
    "retire": _OptionalReason,
    "set_lifecycle": _Lifecycle,
    "restore_standing": _Reason,
    "ban": _Reason,
    "freeze": _Reason,
    "cool_down": _CoolDown,
    "override": _Override,
    "unpin": _Unpin,
    "replace_credentials": _Credentials,
    "replace_session": _Session,
    "delete": _Delete,
    "patch_data": _DataPatch,
    "assign_proxy": _AssignProxy,
    "unbind_proxy": _UnbindProxy,
}


class AccountCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Action
    params: dict[str, Any] = Field(default_factory=dict)
    revision: Revision | None = None

    def to_command(self) -> AccountCommand:
        if self.action == "patch_data" and self.revision is not None:
            raise ValidationFailed("patch_data: вместо revision передайте params.expected_version")
        if self.action in ("assign_proxy", "unbind_proxy") and self.revision is not None:
            raise ValidationFailed(f"{self.action}: revision аккаунта не принимается")
        return AccountCommand(self.action, _parse_params(self.action, self.params))


class BulkAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Action
    params: dict[str, Any] = Field(default_factory=dict)
    ids: Annotated[list[UUID], Field(max_length=_MAX_BULK)] | None = None
    service: str | None = None
    q: str = ""
    filters: dict[str, Any] = Field(default_factory=dict)

    def to_command(self) -> AccountCommand:
        return AccountCommand(self.action, _parse_params(self.action, self.params))

    async def select_ids(self, handle: SpaceHandle) -> list[UUID]:
        has_conditions = bool(self.model_fields_set & {"service", "q", "filters"})
        if (self.ids is not None) == has_conditions:
            raise ValidationFailed("передайте ids или условия выборки")
        if self.ids is not None:
            return self.ids
        query, options = await AccountConditions(self.service, self.q, self.filters).parse(handle)
        snapshot = await handle.admin.selection_snapshot(
            query,
            options=options,
            limit=_MAX_BULK,
            require_complete=True,
        )
        return [item.id for item in snapshot.entries]


def _parse_params(action: Action, params: dict[str, Any]) -> _Params:
    try:
        return _ACTION_PARAMS[action].model_validate(params)
    except ValidationError as exc:
        raise ValidationFailed(
            "Неверные параметры команды",
            [f"{'.'.join(map(str, issue['loc']))}: {issue['type']}" for issue in exc.errors()],
        ) from None


@dataclass(frozen=True, slots=True)
class AccountCommand:
    action: Action
    params: _Params

    async def apply(
        self,
        handle: SpaceHandle,
        identity_id: UUID,
        *,
        actor: str,
        revision: int | None = None,
    ) -> None:
        identities = handle.identities
        methods: dict[Action, Callable[..., Awaitable[object]]] = {
            "update_labels": identities.update,
            "update_profile": identities.update,
            "replace_credentials": handle.secrets.replace_credentials,
            "replace_session": handle.secrets.replace_session,
        }
        if isinstance(self.params, _Override):
            await identities.override(identity_id, self.params.to_override(actor), expected_revision=revision)
            return
        if isinstance(self.params, _DataPatch):
            await self.params.apply(handle, identity_id, actor=actor)
            return
        if isinstance(self.params, _AssignProxy):
            if self.params.proxy_id is None:
                await handle.proxies.assign(identity_id, reason=self.params.reason, actor=actor)
            else:
                await handle.proxies.rebind(
                    identity_id, self.params.proxy_id, reason=self.params.reason, actor=actor
                )
            return
        if isinstance(self.params, _UnbindProxy):
            await handle.proxies.unbind(identity_id, reason=self.params.reason, actor=actor)
            return
        method = methods.get(self.action) or getattr(identities, self.action)
        await method(identity_id, **dict(self.params), actor=actor, expected_revision=revision)

    async def apply_many(self, handle: SpaceHandle, ids: list[UUID], *, actor: str) -> BatchResult[UUID]:
        identities = handle.identities
        methods: dict[Action, Callable[..., Awaitable[BatchResult[UUID]]]] = {
            "activate": identities.activate_many,
            "retire": identities.retire_many,
            "restore_standing": identities.restore_standing_many,
            "delete": identities.delete_many,
        }
        if isinstance(self.params, _Override):
            return await identities.override_many(ids, self.params.to_override(actor))
        if isinstance(self.params, _AssignProxy):
            if self.params.proxy_id is None:
                return await handle.proxies.assign_many(ids, reason=self.params.reason, actor=actor)
            return await handle.proxies.rebind_many(
                dict.fromkeys(ids, self.params.proxy_id), reason=self.params.reason, actor=actor
            )
        if isinstance(self.params, _UnbindProxy):
            return await handle.proxies.unbind_many(ids, reason=self.params.reason, actor=actor)
        if self.action in methods:
            return await methods[self.action](ids, **dict(self.params), actor=actor)

        async def apply_one(identity_id: UUID) -> None:
            await self.apply(handle, identity_id, actor=actor)

        return await identities.apply_many(ids, apply_one)


@dataclass(frozen=True, slots=True)
class AccountCommandResponse:
    id: UUID
    ok: bool = True
    error: ErrorBody | None = None


@dataclass(frozen=True, slots=True)
class BulkAccountResponse:
    results: list[AccountCommandResponse]

    @classmethod
    def from_result(cls, result: BatchResult[UUID]) -> BulkAccountResponse:
        rows = [AccountCommandResponse(identity_id) for identity_id in result.applied]
        rows.extend(
            AccountCommandResponse(error.key, False, ErrorBody(error.code, error.message, []))
            for error in result.rejected
        )
        return cls(sorted(rows, key=lambda row: row.id))
