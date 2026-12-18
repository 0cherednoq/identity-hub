"""P10.5: стабильная корневая поверхность и версия release candidate."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path

from pydantic import BaseModel

import identity_hub
from identity_hub import (
    EnvSecretsProvider,
    IdentityHub,
    Observation,
    OperationRule,
    Override,
    Pacing,
    Quota,
    SecretsProvider,
    Service,
    Severity,
    Standing,
    UpdateManyResult,
)

ROOT = Path(__file__).parents[1]


def test_core_imports_without_litestar() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['litestar'] = None; import identity_hub; "
            "assert 'identity_hub.web' not in sys.modules",
        ],
        check=True,
    )


def test_optional_web_exports_are_documented() -> None:
    from identity_hub import web

    assert set(web.__all__) == {"Principal", "create_identity_api"}
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`identity_hub.web`" in guide
    assert all(f"`{name}`" in guide for name in web.__all__)


def test_release_candidate_version_is_consistent() -> None:
    assert version("identity-hub") == identity_hub.__version__
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == identity_hub.__version__


def test_all_exports_exist_are_unique_and_public() -> None:
    assert len(identity_hub.__all__) == len(set(identity_hub.__all__))
    assert all(hasattr(identity_hub, name) for name in identity_hub.__all__)
    assert all(not name.startswith("_") or name == "__version__" for name in identity_hub.__all__)


def test_section_11_types_are_importable_from_package_root() -> None:
    class Session(BaseModel):
        token: str

    service = Service(
        name="telegram",
        title="Telegram",
        session=Session,
        operations={"read_channel": OperationRule()},
    )
    pacing = Pacing(work=Quota(40, per=timedelta(hours=1)), pause=(15, 25))
    override = Override(
        "standing",
        "",
        Standing.GOOD,
        reason="ложная блокировка",
        actor="test",
    )
    observation = Observation("standing", "", Standing.LIMITED)
    bulk = UpdateManyResult(changed=2, skipped=1)

    assert service.rule("read_channel").needs_auth
    assert pacing.work.limit == 40
    assert override.state is Standing.GOOD
    assert observation.state is Standing.LIMITED
    assert (bulk.changed, bulk.skipped) == (2, 1)
    assert str(Severity.WARNING) == "warning"
    assert IdentityHub is identity_hub.IdentityHub
    assert EnvSecretsProvider is identity_hub.EnvSecretsProvider
    from identity_hub.protocols import SecretsProvider as LegacySecretsProvider

    assert "SecretsProvider" in identity_hub.__all__
    assert SecretsProvider is identity_hub.SecretsProvider is LegacySecretsProvider


def test_unsupported_quota_reset_is_not_public() -> None:
    assert "reset_quotas" not in identity_hub.__all__


def test_standard_format_exports_are_allowlisted_and_documented() -> None:
    names = {
        "ApiKey",
        "BrowserFingerprint",
        "BrowserSession",
        "ClientCertificate",
        "Cookie",
        "Cookies",
        "DumpNamespace",
        "FormatLossWarning",
        "Geolocation",
        "HeaderSession",
        "LoadNamespace",
        "OAuth1Client",
        "OAuth1Session",
        "OAuthClient",
        "OriginStorage",
        "OtpSecret",
        "PartitionKey",
        "PasswordCredentials",
        "PrivateKeyCredentials",
        "ProxyUrl",
        "RecoveryCodes",
        "SameSite",
        "Screen",
        "SigningKey",
        "TokenSession",
        "UserAgentData",
        "Viewport",
        "WebGl",
    }
    assert names <= set(identity_hub.__all__)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert [name for name in sorted(names) if f"`{name}`" not in guide] == []


def test_import_merge_and_credential_validity_contract_is_public_and_documented() -> None:
    from identity_hub import CredentialCandidate, ImportReport, LoginContext, OnExisting

    names = {"CredentialCandidate", "ImportReport", "LoginContext", "LoginFailure", "OnExisting"}
    assert names <= set(identity_hub.__all__)
    assert CredentialCandidate("api_key", "trading", object()).key == ("api_key", "trading")
    assert OnExisting.MERGE == "merge"
    assert "merge_details" in ImportReport.__dataclass_fields__
    assert {"created_revisions", "updated_revisions"} <= ImportReport.__dataclass_fields__.keys()
    assert {"active_credential", "verify_credential", "reject_credential"} <= set(LoginContext.__dict__)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert [name for name in sorted(names) if f"`{name}`" not in guide] == []


def test_consumer_cursor_expired_is_public_and_documented() -> None:
    from identity_hub import ConsumerCursorExpired

    error = ConsumerCursorExpired("projection", "1:1", "2:2")
    assert error.code == "consumer_cursor_expired"
    assert error.context == {"consumer": "projection", "cursor": "1:1", "oldest": "2:2"}
    guide = (ROOT / "docs" / "guide" / "10-events.md").read_text(encoding="utf-8")
    assert "`ConsumerCursorExpired`" in guide


def test_link_filter_contract_is_public_and_documented() -> None:
    from identity_hub import IdentityFilter

    fields = IdentityFilter.__dataclass_fields__
    assert {"without_link", "not_target_of", "is_target_of"} <= set(fields)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}" in guide for name in ("without_link", "not_target_of", "is_target_of"))


def test_eligible_capacity_contract_is_public_and_documented() -> None:
    from identity_hub import EligibleCapacity, Pool

    assert "EligibleCapacity" in identity_hub.__all__
    assert set(EligibleCapacity.__dataclass_fields__) == {
        "eligible",
        "free",
        "leased",
        "reserved",
        "allocatable",
    }
    assert hasattr(Pool, "eligible_count")

    api = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    leases = (ROOT / "docs" / "guide" / "07-leases.md").read_text(encoding="utf-8")
    for name in ("EligibleCapacity", "eligible_count", "allocatable", "require_quota", "limit"):
        assert f"`{name}" in api
        assert f"`{name}" in leases
    assert "SQLAlchemy `Select`" in api
    assert "worker_accounts.c.identity_id" in leases


def test_all_lease_unavailable_reasons_are_documented_with_defer_strategy() -> None:
    from identity_hub import LeaseUnavailableReason

    leases = (ROOT / "docs" / "guide" / "07-leases.md").read_text(encoding="utf-8")
    handoff = (ROOT / "docs" / "resource-management-tallyho-handoff.md").read_text(encoding="utf-8")
    for reason in LeaseUnavailableReason:
        assert f"| `{reason.value}` |" in leases
        assert f"| `{reason.value}` |" in handoff
    assert "LeaseUnavailable.retry_after" in leases
    assert "QuotaExhausted.retry_at" in leases
    assert "Defer-стратегия" in leases
    assert "IdentityCreate.service" in handoff
    assert "service=SERVICE" in handoff


def test_optional_eazy_integration_is_importable_and_documented() -> None:
    from identity_hub.integrations import eazy

    assert set(eazy.__all__) == {"EazySession", "HubSessionStore"}
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}" in guide for name in eazy.__all__)


HUB_PUBLIC = {
    # жизненный цикл и реестр сервисов
    "start",
    "aclose",
    "register_service",
    "register_service_template",
    "service",
    "services",
    "service_definitions",
    "views",
    "resolve_service",
    # пространства и сводные read-модели
    "space",
    "spaces",
    "get_space",
    "list_spaces",
    "spaces_matrix",
    "service_catalog",
    "background_snapshot",
    # события, фоновые процессы, диагностика
    "read",
    "events",
    "dispatcher",
    "maintenance",
    "workers",
    "doctor",
    "metrics",
    "lease_log_sink",
    "flush_lease_losses",
    "flush_metrics",
    # настройки, заданные конструктором
    "clock",
    "retention",
    "timezone",
    "admin_base_url",
    "db_schema",
    "proxy_health",
    "redact_refs_in_events",
    "webhook_dev_hosts",
    "webhook_policy",
    "sessionmaker",
}


def test_hub_public_surface_is_fixed_and_documented() -> None:
    """R1-29: Контракт хаба фиксирует публичные имена."""

    from identity_hub.testing import MemoryStore

    hub = IdentityHub(store=MemoryStore())
    public = {name for name in dir(hub) if not name.startswith("_")}

    assert public == HUB_PUBLIC
    for internal in ("store", "envelope", "import_runner", "metric_rollups", "rollups", "state_snapshots"):
        assert not hasattr(hub, internal)
    assert hub.sessionmaker is None and hub.webhook_policy.max_failures > 0

    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert [name for name in sorted(HUB_PUBLIC) if f"`hub.{name}" not in guide] == []


def test_field_catalog_types_are_public_and_documented() -> None:
    names = {"DataField", "DataNamespace", "FieldCatalog", "FieldInfo"}
    assert names <= set(identity_hub.__all__)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in names)


def test_access_exports_are_allowlisted_and_documented() -> None:
    names = {"AccessDetail", "AccessSummary", "CredentialAccess", "SessionAccess", "SessionSummary"}
    assert names <= set(identity_hub.__all__)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in names)


def test_field_aggregate_types_are_public_and_documented() -> None:
    from identity_hub.api.fields import Fields

    names = {"AggregateGroup", "FieldAggregate", "Measure", "MeasureResult"}
    assert names <= set(identity_hub.__all__)
    assert callable(Fields.aggregate)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in names)
    assert "`space.fields.aggregate(" in guide


def test_field_history_is_public_and_documented() -> None:
    from identity_hub.api.fields import Fields

    assert "FieldHistoryEntry" in identity_hub.__all__
    assert callable(Fields.history) and callable(Fields.init_history)
    assert identity_hub.Retention().field_changes == timedelta(days=365)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(
        name in guide
        for name in (
            "`FieldHistoryEntry`",
            "`space.fields.history(",
            "`space.fields.init_history(",
            "`Retention.field_changes`",
            "`identity-hub fields init-history`",
        )
    )


def test_field_series_is_public_and_documented() -> None:
    from identity_hub.api.fields import Fields

    assert {"FieldBalance", "FieldSeriesPoint"} <= set(identity_hub.__all__)
    assert callable(Fields.series) and callable(Fields.rebuild_hours)
    assert identity_hub.Retention().field_hours == timedelta(days=730)
    assert identity_hub.Retention().field_samples == timedelta(days=730)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(
        name in guide
        for name in (
            "`FieldSeriesPoint`",
            "`FieldBalance`",
            "`space.fields.series(",
            "`space.fields.rebuild_hours(",
            "| `Retention.field_hours` | 730 дн |",
            "| `Retention.field_samples` | 730 дн |",
        )
    )


def test_account_facets_api_is_public_and_documented() -> None:
    from identity_hub.api.admin import Admin
    from identity_hub.read.search import AccountFacets

    assert "AccountFacets" in identity_hub.__all__
    assert identity_hub.AccountFacets is AccountFacets
    assert Admin.account_page is Admin.identity_page
    assert callable(Admin.account_facets)
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in ("AccountFacets", "account_page", "account_facets"))


def test_account_proxy_country_filter_is_public_and_documented() -> None:
    from identity_hub.read.search import AccountSearchOptions

    assert AccountSearchOptions().proxy_country == frozenset()
    guide = (ROOT / "docs" / "guide" / "api.md").read_text(encoding="utf-8")
    assert "`AccountSearchOptions.proxy_country`" in guide


def test_account_view_api_is_public_and_documented() -> None:
    from identity_hub.api.admin import Admin

    assert {"AccountProjectionPage", "AccountViewOptions"} <= set(identity_hub.__all__)
    assert callable(Admin.account_view_options)
    assert callable(Admin.account_projection)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(
        f"`{name}`" in guide
        for name in (
            "AccountProjectionPage",
            "AccountViewOptions",
            "account_view_options",
            "account_projection",
        )
    )


def test_account_card_and_bulk_library_api_is_public_and_documented() -> None:
    from identity_hub.api.data import IdentityData
    from identity_hub.api.identities import Identities

    assert callable(IdentityData.load_declared)
    assert callable(Identities.apply_many)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in ("load_declared", "apply_many", "require_complete"))


def test_data_patch_is_public_and_documented() -> None:
    from identity_hub.api.data import IdentityData

    assert callable(IdentityData.patch)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`space.data.patch`" in guide


def test_data_increment_is_public_and_documented() -> None:
    from identity_hub.api.data import IdentityData

    assert callable(IdentityData.increment)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`space.data.increment`" in guide


def test_lease_data_is_public_and_documented() -> None:
    from identity_hub.api.data import LeaseData
    from identity_hub.lease import Lease

    assert isinstance(Lease.data, property)
    assert all(
        callable(getattr(LeaseData, name)) for name in ("load", "load_declared", "save", "patch", "increment")
    )
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`lease.data`" in guide and "`LeaseData`" in guide


def test_import_problem_is_public_and_documented() -> None:
    from identity_hub.importing import ImportProblem

    assert "ImportProblem" in identity_hub.__all__
    assert identity_hub.ImportProblem is ImportProblem
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`ImportProblem`" in guide


def test_import_check_is_public_and_documented() -> None:
    from identity_hub.api.imports import Imports

    names = {"ImportCheckReport", "ImportCheckRecord", "ImportFieldError"}
    assert names <= set(identity_hub.__all__)
    assert callable(Imports.check)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in (*names, "imports.check"))


def test_import_update_is_public_and_documented() -> None:
    assert identity_hub.OnExisting.UPDATE.value == "update"
    assert identity_hub.ImportRecord("example").clear == frozenset()
    assert identity_hub.ImportCheckRecord("example", "existing").changed_fields == ()
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in ("OnExisting.UPDATE", "ImportRecord.clear", "changed_fields"))


def test_account_sources_are_public_and_documented() -> None:
    import inspect

    from identity_hub.api.imports import Imports

    names = {"AccountSource", "Upload", "run_source_sync"}
    assert names <= set(identity_hub.__all__)
    assert callable(Imports.read_source)
    param = inspect.signature(identity_hub.Service).parameters["sources"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default == ()
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in (*names, "imports.read_source", "Service.sources"))


def test_proxy_group_commands_and_metadata_are_public_and_documented() -> None:
    from identity_hub.api.proxies import Proxies

    commands = ("create_group", "update_group", "delete_group", "list_groups")
    fields = ("kind", "country", "country_source", "down_since", "resting_until")
    assert all(callable(getattr(Proxies, name)) for name in commands)
    assert all(hasattr(identity_hub.Proxy, name) for name in fields)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in (*commands, *fields))


def test_proxy_import_check_is_public_and_documented() -> None:
    from identity_hub.api.proxies import Proxies

    names = {"ProxyCheckItem", "ProxyCheckResult"}
    assert names <= set(identity_hub.__all__)
    assert callable(Proxies.check)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in (*names, "proxies.check", 'on_existing="update"'))


def test_geo_module_is_public_and_documented() -> None:
    import identity_hub.geo as geo

    guide = (ROOT / "docs/guide/09-proxies.md").read_text(encoding="utf-8")
    assert all(f"`{name}" in guide for name in geo.__all__)
    assert {"country", "country_source"} <= set(identity_hub.ProxyCheckItem.__dataclass_fields__)
    api = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in api for name in ("identity_hub.geo", "GeoDatabase", "country_source"))


def test_proxy_check_time_is_public_and_documented() -> None:
    assert hasattr(identity_hub.Proxy, "checked_at")
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`Proxy.checked_at`" in guide


def test_service_proxy_rules_api_is_public_and_documented() -> None:
    from identity_hub.api.proxies import Proxies

    names = {
        "ProxyAccountStatusRules",
        "ProxyAfterUnbindRule",
        "ProxyAssignmentRule",
        "ProxyFilters",
        "ProxyReplacementRule",
        "ProxyRuleBlock",
        "ProxyRuleSnapshot",
        "ProxyRuleSource",
        "ProxyRules",
    }
    assert names <= set(identity_hub.__all__)
    assert callable(Proxies.get_rules) and callable(Proxies.save_rules)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in (*names, "proxies.get_rules", "proxies.save_rules"))


def test_account_status_is_public_and_documented() -> None:
    from identity_hub.read.cards import IdentityCard
    from identity_hub.read.search import AccountListItem, AccountSearchOptions

    assert "AccountStatus" in identity_hub.__all__
    assert {item.value for item in identity_hub.AccountStatus} == {
        "working",
        "needs_login",
        "paused",
        "banned",
        "retired",
    }
    assert "account_status" in AccountListItem.__dataclass_fields__
    assert "account_status" in AccountSearchOptions.__dataclass_fields__
    assert isinstance(IdentityCard.account_status, property)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert "`AccountStatus`" in guide and "`IdentityCard.account_status`" in guide


def test_proxy_bulk_actions_are_public_and_documented() -> None:
    import inspect

    from identity_hub.api.admin import Admin
    from identity_hub.api.proxies import Proxies

    names = ("move_many", "update_many", "recheck_many", "unbind_many", "assign_many")
    assert all(callable(getattr(Proxies, name)) for name in (*names, "assign")) and callable(
        Admin.proxy_selection
    )
    assert "include_alive" in inspect.signature(Proxies.recheck_group).parameters
    assert "wait" in inspect.signature(Proxies.configure_group).parameters
    assert "unbind" in inspect.signature(Proxies.set_enabled_many).parameters
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`proxies.{name}" in guide for name in (*names, "assign"))
    assert "`admin.proxy_selection(" in guide


def test_proxy_replacement_api_is_public_and_documented() -> None:
    from identity_hub.api.proxies import Proxies

    names = {"ProxyReplacement", "ProxyReplacementChange", "ProxyRulesImpact"}
    assert names <= set(identity_hub.__all__)
    assert callable(Proxies.replace_down) and callable(Proxies.delete_down)
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in names)
    assert "`proxies.replace_down(" in guide and "`proxies.delete_down(" in guide


def test_space_update_lease_logs_and_pool_activity_are_public_and_documented() -> None:
    from identity_hub.api.admin import Admin
    from identity_hub.hub import Spaces
    from identity_hub.read.leases import LeaseLogItem, LeaseLogPage
    from identity_hub.read.overview import PoolActivity, PoolActivityItem

    assert callable(Spaces.update) and callable(Admin.lease_logs) and callable(Admin.pool_activity)
    assert {"next_after", "items"} <= set(LeaseLogPage.__dataclass_fields__)
    assert "level_name" in LeaseLogItem.__dataclass_fields__
    assert {"generated_at", "since", "pools"} <= set(PoolActivity.__dataclass_fields__)
    assert "last_acquired_at" in PoolActivityItem.__dataclass_fields__
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    names = ("hub.spaces.update", "space.admin.lease_logs", "space.admin.pool_activity")
    assert all(f"`{name}" in guide for name in names)
    assert all(
        f"`{name}" in guide for name in ("LeaseLogPage", "LeaseLogItem", "PoolActivity", "PoolActivityItem")
    )


def test_service_views_are_public_and_documented() -> None:
    from identity_hub.service_views import ServiceViews

    names = {
        "SavedServiceView",
        "SeriesWidget",
        "ServiceView",
        "ServiceViews",
        "TotalWidget",
        "ViewCardBlock",
        "ViewColumn",
        "ViewConfig",
        "ViewFilterTab",
        "ViewPart",
        "ViewSort",
        "ViewSource",
        "ViewWarning",
        "ViewWarningCode",
    }
    assert names <= set(identity_hub.__all__)
    assert all(callable(getattr(ServiceViews, name)) for name in ("get", "save", "reset", "resolve"))
    guide = (ROOT / "docs/guide/api.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in names)
    assert all(f"`hub.views.{name}(" in guide for name in ("get", "save", "reset", "resolve"))
    web = (ROOT / "docs/guide/web-api.md").read_text(encoding="utf-8")
    assert "/v1/services/{service}/view" in web and "create_identity_api(views=" in web
