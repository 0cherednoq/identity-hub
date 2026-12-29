"""HTTP-модели карточки аккаунта."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from identity_hub.domain.payloads import json_value, model_payload
from identity_hub.identity_data import DataRecord
from identity_hub.read.access import AccessDetail
from identity_hub.read.cards import IdentityCard


@dataclass(frozen=True, slots=True)
class DataValueResponse:
    value: dict[str, Any]
    schema_version: int
    version: int
    updated_at: datetime

    @classmethod
    def from_record(cls, record: DataRecord[BaseModel]) -> DataValueResponse:
        return cls(model_payload(record.value), record.schema_version, record.version, record.updated_at)


@dataclass(frozen=True, slots=True)
class CredentialValueResponse:
    record: dict[str, Any]
    state: str
    value: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SessionValueResponse:
    id: UUID
    slot: str
    state: str
    expires_at: datetime | None
    value: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AccountCardResponse:
    id: UUID
    revision: int
    service: str
    external_ref: str
    lifecycle: str
    standing: str
    standing_code: str | None
    standing_until: datetime | None
    auth: str
    availability: str
    availability_until: datetime | None
    account_status: str
    profile: dict[str, Any]
    attributes: dict[str, Any]
    labels: dict[str, Any]
    tags: list[str]
    note: str | None
    requirements: list[Any]
    verified_factors: list[str]
    error_score: float
    created_at: datetime
    updated_at: datetime
    first_authenticated_at: datetime | None
    lifecycle_changed_at: datetime | None
    availability_changed_at: datetime | None
    last_leased_at: datetime | None
    regions: list[dict[str, Any]]
    verifications: list[dict[str, Any]]
    links: dict[str, Any]
    lease: dict[str, Any] | None
    leases: list[dict[str, Any]]
    proxy: dict[str, Any] | None
    quotas: list[dict[str, Any]]
    data_namespaces: list[dict[str, Any]]
    data: dict[str, DataValueResponse | None]
    open_challenge: dict[str, Any] | None
    admin_url: str | None
    eligible: bool
    blockers: tuple[str, ...]
    credentials: list[CredentialValueResponse]
    sessions: list[SessionValueResponse]

    @classmethod
    def from_card(
        cls, card: IdentityCard, data: dict[str, DataRecord[BaseModel] | None], access: AccessDetail
    ) -> AccountCardResponse:
        item = card.identity
        return cls(
            id=item.id,
            revision=card.revision,
            service=item.service,
            external_ref=item.external_ref,
            lifecycle=item.lifecycle,
            standing=item.standing,
            standing_code=item.standing_code,
            standing_until=item.standing_until,
            auth=item.auth_state,
            first_authenticated_at=item.first_authenticated_at,
            lifecycle_changed_at=item.lifecycle_changed_at,
            availability_changed_at=item.availability_changed_at,
            availability=item.availability,
            availability_until=item.availability_until,
            account_status=card.account_status.value,
            profile=json_value(item.profile),
            attributes=json_value(item.attributes),
            labels=item.labels,
            tags=item.tags,
            note=item.note,
            requirements=item.requirements,
            verified_factors=item.verified_factors,
            error_score=item.error_score,
            created_at=item.created_at,
            updated_at=item.updated_at,
            last_leased_at=item.last_leased_at,
            regions=[asdict(region) for region in card.regions],
            verifications=[asdict(check) for check in card.verifications],
            links=asdict(card.links),
            lease=asdict(card.lease) if card.lease is not None else None,
            leases=[asdict(lease) for lease in card.leases],
            proxy=asdict(card.proxy) if card.proxy is not None else None,
            quotas=[asdict(quota) for quota in card.quotas],
            data_namespaces=[asdict(namespace) for namespace in card.data_namespaces],
            data={
                name: DataValueResponse.from_record(record) if record is not None else None
                for name, record in data.items()
            },
            open_challenge=card.open_challenge,
            admin_url=card.admin_url,
            eligible=card.eligible,
            blockers=card.blockers,
            credentials=[
                CredentialValueResponse(asdict(entry.record), entry.state, json_value(entry.value))
                for entry in access.credentials
            ],
            sessions=[
                SessionValueResponse(
                    entry.id, entry.slot, entry.state, entry.expires_at, json_value(entry.value)
                )
                for entry in access.sessions
            ],
        )
