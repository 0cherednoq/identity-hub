"""Web only reads the explicitly configured store. No database required."""

from datetime import UTC, datetime

from identity_hub import IdentityHub
from identity_hub.analytics.model import report
from identity_hub.analytics.storage import ReportUnavailable
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, _hourly, create_identity_api

URL = "/v1/spaces/main/analytics/hourly/svc"


async def test_hourly_opt_in(api_client, monkeypatch):
    async with IdentityHub(store=MemoryStore()) as hub:
        space = await hub.spaces.ensure("main")

        def auth(request):
            return Principal("user", spaces=frozenset({"main"}))

        off = create_identity_api(hub=hub, auth=auth)
        async with api_client(off) as client:
            assert (await client.get(URL)).status_code == 404
            assert (await client.get("/v1/me")).json()["analytics"] == "off"

        async def snapshot(db, scope, window):
            assert scope.space_id == (await space.ref()).id
            return report(window, datetime(2026, 12, 29, tzinfo=UTC), [])

        async def unavailable(*args):
            raise ReportUnavailable()

        monkeypatch.setattr(_hourly, "read_report", snapshot)
        app = create_identity_api(
            hub=hub,
            auth=auth,
            analytics="hourly",
            analytics_window="7d",
            analytics_url="postgresql+asyncpg://localhost/unused",
        )
        async with api_client(app) as client:
            assert (await client.get(URL.replace("main", "other"))).status_code == 403
            ok = await client.get(URL)
            assert ok.status_code == 200
            assert len(ok.json()["points"]) == 168
            assert ok.json()["points"][0]["coverage"] == "missing"
            assert "etag" in ok.headers
            monkeypatch.setattr(_hourly, "read_report", unavailable)
            assert (await client.get(URL)).status_code == 503
            assert (await client.get("/v1/me")).status_code == 200
