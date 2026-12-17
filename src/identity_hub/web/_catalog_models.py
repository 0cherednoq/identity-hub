"""Модели ответов каталога версии v1."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from identity_hub import FieldInfo
from identity_hub.read import ServiceDescriptor, SpaceInfo


@dataclass(frozen=True, slots=True)
class SpaceResponse:
    id: UUID
    slug: str
    title: str
    timezone: str

    @classmethod
    def from_info(cls, space: SpaceInfo) -> "SpaceResponse":
        return cls(id=space.id, slug=space.slug, title=space.title, timezone=space.timezone)


@dataclass(frozen=True, slots=True)
class CatalogFieldResponse:
    key: str
    source: Literal["system", "profile", "attributes", "data"]
    namespace: str | None
    path: tuple[str, ...]
    kind: Literal[
        "integer", "number", "decimal", "text", "enum", "bool", "date", "datetime", "list", "object"
    ]
    title: str
    unit: str | None
    description: str | None
    choices: tuple[Any, ...]
    filterable: bool
    sortable: bool
    aggregate: list[str]
    history: bool

    @classmethod
    def from_info(cls, info: FieldInfo) -> "CatalogFieldResponse":
        return cls(
            key=info.key,
            source=info.source,
            namespace=info.namespace,
            path=info.path,
            kind=info.kind,
            title=info.title,
            unit=info.unit,
            description=info.description,
            choices=info.choices,
            filterable=info.filterable,
            sortable=info.sortable,
            aggregate=sorted(info.aggregate),
            history=info.history,
        )


@dataclass(frozen=True, slots=True)
class ServiceFieldResponse:
    name: str
    kind: str
    required: bool
    sensitive: bool
    filterable: bool
    searchable: bool


@dataclass(frozen=True, slots=True)
class ServiceSchemaResponse:
    category: str
    fields: list[ServiceFieldResponse]


@dataclass(frozen=True, slots=True)
class ServiceQuotaResponse:
    limit: int
    window_seconds: int
    origin: datetime


@dataclass(frozen=True, slots=True)
class ServiceOperationResponse:
    kind: str
    standing: tuple[str, ...]
    needs_auth: bool
    verified: tuple[str, ...]
    tiers: tuple[str, ...]
    quotas: list[ServiceQuotaResponse]


@dataclass(frozen=True, slots=True)
class ServiceVerificationResponse:
    name: str
    requires: tuple[str, ...]
    mode: str
    valid_for_seconds: int | None
    max_attempts: int | None
    reject_codes: tuple[str, ...]
    evidence_required: bool
    pending_timeout_seconds: int | None


@dataclass(frozen=True, slots=True)
class ServiceTierResponse:
    name: str
    factors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ServiceCodeResponse:
    code: str
    standing: str


@dataclass(frozen=True, slots=True)
class ServiceProxyPolicyResponse:
    supported: bool
    pool: str | None
    sticky: bool | None
    max_identities: int | None
    on_proxy_down: str | None


@dataclass(frozen=True, slots=True)
class ServiceCapabilitiesResponse:
    authenticator: bool
    probes: bool
    error_classifier: bool
    importers: bool
    importer_count: int
    normalizers: tuple[str, ...]
    max_holders: int | None


@dataclass(frozen=True, slots=True)
class ServiceSpaceCountResponse:
    space_slug: str
    count: int


@dataclass(frozen=True, slots=True)
class ServiceResponse:
    name: str
    title: str
    url: str | None
    total: int
    spaces: list[ServiceSpaceCountResponse]
    schemas: list[ServiceSchemaResponse]
    operations: list[ServiceOperationResponse]
    verifications: list[ServiceVerificationResponse]
    tiers: list[ServiceTierResponse]
    standing_codes: list[ServiceCodeResponse]
    proxy_policy: ServiceProxyPolicyResponse
    capabilities: ServiceCapabilitiesResponse
    fields: list[CatalogFieldResponse]

    @classmethod
    def from_descriptor(cls, item: ServiceDescriptor, space: str) -> "ServiceResponse":
        proxy = item.proxy_policy
        caps = item.capabilities
        spaces = [
            ServiceSpaceCountResponse(count.space_slug, count.count)
            for count in item.spaces
            if count.space_slug == space
        ]
        return cls(
            name=item.name,
            title=item.title,
            url=item.url,
            total=sum(entry.count for entry in spaces),
            spaces=spaces,
            fields=[CatalogFieldResponse.from_info(info) for info in item.fields],
            schemas=[
                ServiceSchemaResponse(
                    category=schema.category,
                    fields=[
                        ServiceFieldResponse(
                            name=field.name,
                            kind=field.kind,
                            required=field.required,
                            sensitive=field.sensitive,
                            filterable=field.filterable,
                            searchable=field.searchable,
                        )
                        for field in schema.fields
                    ],
                )
                for schema in item.schemas
            ],
            operations=[
                ServiceOperationResponse(
                    kind=op.kind,
                    standing=op.standing,
                    needs_auth=op.needs_auth,
                    verified=op.verified,
                    tiers=op.tiers,
                    quotas=[ServiceQuotaResponse(q.limit, q.window_seconds, q.origin) for q in op.quotas],
                )
                for op in item.operations
            ],
            verifications=[
                ServiceVerificationResponse(
                    name=spec.name,
                    requires=spec.requires,
                    mode=spec.mode,
                    valid_for_seconds=spec.valid_for_seconds,
                    max_attempts=spec.max_attempts,
                    reject_codes=spec.reject_codes,
                    evidence_required=spec.evidence_required,
                    pending_timeout_seconds=spec.pending_timeout_seconds,
                )
                for spec in item.verifications
            ],
            tiers=[ServiceTierResponse(tier.name, tier.factors) for tier in item.tiers],
            standing_codes=[ServiceCodeResponse(code.code, code.standing) for code in item.standing_codes],
            proxy_policy=ServiceProxyPolicyResponse(
                supported=proxy.supported,
                pool=proxy.pool,
                sticky=proxy.sticky,
                max_identities=proxy.max_identities,
                on_proxy_down=proxy.on_proxy_down,
            ),
            capabilities=ServiceCapabilitiesResponse(
                authenticator=caps.authenticator,
                probes=caps.probes,
                error_classifier=caps.error_classifier,
                importers=caps.importers,
                importer_count=caps.importer_count,
                normalizers=caps.normalizers,
                max_holders=caps.max_holders,
            ),
        )
