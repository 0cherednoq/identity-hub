"""Единый статус аккаунта: список, карточка, фильтр, числа и правила прокси (PROXY-RULES 4.3).

Статус выводится из четырёх регионов в порядке проверки: выведен, заблокирован, нужно войти,
пауза, работает. Время не учитывается: статус совпадает с сохранёнными значениями регионов.
"""

from __future__ import annotations

from identity_hub.enums import AccountStatus, AuthState, Availability, Lifecycle, Standing

__all__ = ["BLOCKED_STANDING", "STATUS_ORDER", "account_status"]

# Положение у платформы, при котором аккаунт «Заблокирован».
BLOCKED_STANDING = frozenset({Standing.FROZEN, Standing.APPEALING, Standing.BANNED, Standing.DELETED})
STATUS_ORDER = (
    AccountStatus.RETIRED,
    AccountStatus.BANNED,
    AccountStatus.NEEDS_LOGIN,
    AccountStatus.PAUSED,
    AccountStatus.WORKING,
)


def account_status(lifecycle: str, standing: str, auth_state: str, availability: str) -> AccountStatus:
    """Статус по lifecycle, standing, auth и availability.

    - `retired`: lifecycle `retired`;
    - `banned`: standing `frozen`, `appealing`, `banned` или `deleted`;
    - `needs_login`: auth не `authenticated`;
    - `paused`: lifecycle `provisioning` или availability не `available`;
    - `working`: остальные.
    """
    if lifecycle == Lifecycle.RETIRED:
        return AccountStatus.RETIRED
    if standing in BLOCKED_STANDING:
        return AccountStatus.BANNED
    if auth_state != AuthState.AUTHENTICATED:
        return AccountStatus.NEEDS_LOGIN
    if lifecycle != Lifecycle.READY or availability != Availability.AVAILABLE:
        return AccountStatus.PAUSED
    return AccountStatus.WORKING
