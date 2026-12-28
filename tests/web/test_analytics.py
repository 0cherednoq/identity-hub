"""HTTP-контракт рядов и отчётов аналитики."""

from datetime import timedelta

from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible/analytics"


async def test_analytics(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        await space.identities.create(
            IdentityCreate(service=FAKE_TG.name, external_ref="new", lifecycle="ready"), actor="test"
        )
        await hub.dispatcher.drain()
        now = hub.clock.now()
        period = {
            "start": (now - timedelta(hours=2)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        }
        api = create_identity_api(hub=hub, auth=auth, include={"analytics"})
        async with api_client(api) as client:
            series = BASE + "/series"
            series_data = period | {
                "metric": "identities.added",
                "bucket_size": "1h",
                "group_by": "service",
                "dimensions": {"service": FAKE_TG.name},
            }
            await assert_errors(
                client,
                "POST",
                series,
                json=series_data,
                invalid={"json": series_data | {"bucket_size": "2h"}},
            )
            response = await client.post(series, headers=READ, json=series_data)
            assert response.status_code == 200, response.text
            (group,) = response.json()["groups"]
            assert group["key"] == FAKE_TG.name and group["total"] == 1
            assert any(point["value"] == 1 for point in group["points"])

            for suffix, options, field in [
                ("funnel", {"service": FAKE_TG.name}, "stages"),
                ("time-to", {"metric": "added_to_banned"}, "samples"),
                ("cohorts", {"offsets": [1, 3]}, "rows"),
                ("ban-rate", {"group_by": "service"}, "items"),
                ("utilization", {}, "heatmap"),
                ("proxy-quality", {}, "failures"),
            ]:
                url = f"{BASE}/{suffix}"
                params = period | options
                await assert_errors(
                    client,
                    "GET",
                    url,
                    params=params,
                    invalid={"params": params | {"end": "2026-01-01T00:00:00"}},
                )
                report = await client.get(url, headers=READ, params=params)
                assert report.status_code == 200, report.text
                assert field in report.json() and report.json()["cache_tag"]
