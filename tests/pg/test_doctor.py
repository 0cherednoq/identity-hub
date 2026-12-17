"""P9.2: doctor и постепенная ротация мастер-ключа (G-6.2, S-3)."""

from __future__ import annotations

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub.hub import IdentityHub, SpaceHandle
from identity_hub.postgres.models import (
    IdentityRecord,
)
from tests.fixtures.api import register

pytestmark = pytest.mark.pg


async def test_doctor_finds_and_fixes_denormalization(
    hub: IdentityHub,
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    registered = await register(
        space,
        service="fake_tg",
        external_ref="+doctor",
        lifecycle="ready",
        session={"auth_key": "doctor-key", "dc_id": 2},
    )
    identity_id = registered.identity_id
    async with sessionmaker() as session, session.begin():
        await session.execute(
            update(IdentityRecord)
            .where(IdentityRecord.id == identity_id)
            .values(
                standing="banned",
                auth_state="session_invalid",
                verified_factors=["ghost"],
                event_seq=0,
                revision=0,
            )
        )

    issues = await hub.doctor.check()
    assert {issue.kind for issue in issues} >= {
        "standing",
        "auth_state",
        "verified_factors",
        "event_seq",
        "revision",  # нижняя граница — ревизия последнего события (D-205)
    }
    fixed = await hub.doctor.check(fix=True)
    assert len(fixed) == len(issues)
    assert await hub.doctor.check() == []
