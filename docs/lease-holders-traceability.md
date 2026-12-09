# Трассировка контракта аренды с лимитом держателей

Матрица связывает инварианты и гонки очереди `LH` (строка аренды на держателя, лимит сервиса и
пула, условная запись сессии, общее назначение прокси) с тестами. Источник решений: `D-353`–`D-362`
в [`plan/DECISIONS.md`](plan/DECISIONS.md). План и статус:
[`plan/LEASE-HOLDERS-PLAN.md`](plan/LEASE-HOLDERS-PLAN.md) и
[`plan/LEASE-HOLDERS-PROGRESS.md`](plan/LEASE-HOLDERS-PROGRESS.md).

Тесты `tests/conformance/` идут на MemoryStore и PostgreSQL, `tests/pg/` — на реальных
параллельных транзакциях PostgreSQL.

## Инварианты

| ID | Гарантия | Pytest node |
|---|---|---|
| LH-I01 | У каждой живой аренды есть строка, при любом лимите | `tests/conformance/test_lease_holders_store.py::test_every_holder_has_a_row_and_shares_the_fencing` |
| LH-I02 | Число живых аренд аккаунта не превышает лимит сервиса | `tests/conformance/test_lease_holders_store.py::test_service_limit_is_enforced` |
| LH-I03 | Эксклюзивная аренда не сосуществует ни с одной живой | `tests/conformance/test_lease_holders_store.py::test_exclusive_lease_does_not_coexist_with_any_other` |
| LH-I04 | `fencing_seq` растёт только при захвате и отзыве эксклюзивной аренды | `tests/conformance/test_lease_holders_store.py::test_revoking_an_exclusive_lease_bumps_the_fencing` |
| LH-I05 | Владение проверяется по строке со сроком, история его не подтверждает | `tests/conformance/test_lease_holders_store.py::test_ownership_needs_a_live_row` |
| LH-I06 | Запись сессии неэксклюзивной арендой условна по ревизии слота | `tests/conformance/test_lease_holders_sessions.py::test_stale_holder_gets_a_conflict_and_recovers_by_reading` |
| LH-I07 | Завершение удаляет строку и закрывает историю в одной транзакции | `tests/conformance/test_lease_holders_store.py::test_release_removes_only_its_own_row` |
| LH-I08 | У аккаунта не больше одного незавершённого назначения прокси | `tests/conformance/test_lease_holders_proxy.py::test_second_lease_joins_the_reservation` |
| LH-I09 | Смена лимита сервиса на лету не меняет живые аренды | `tests/conformance/test_lease_holders_pick.py::test_limit_lifted_on_the_fly_does_not_join_an_exclusive_lease` |
| LH-I10 | Просроченная строка не занимает место с момента истечения | `tests/conformance/test_lease_holders_store.py::test_expired_row_does_not_occupy_a_place` |

## Гонки

| ID | Гарантия | Pytest node |
|---|---|---|
| LH-R01 | 20 захватов одного аккаунта при лимите 1 — ровно один успех | `tests/pg/test_lease_holders_races.py::test_r01_exclusive_account_serves_one_acquirer` |
| LH-R02 | 20 захватов при лимите `None` — 20 успехов, один fencing | `tests/pg/test_lease_holders_races.py::test_r02_unlimited_account_serves_every_acquirer` |
| LH-R03 | 20 захватов при лимите 3 — ровно три успеха | `tests/pg/test_lease_holders_races.py::test_r03_limited_account_serves_exactly_the_limit` |
| LH-R04 | Лимит пула 1 в двух пулах — по одному держателю на пул | `tests/pg/test_lease_holders_races.py::test_r04_pool_limit_serves_one_acquirer_per_pool` |
| LH-R05 | Лимит сняли при живой эксклюзивной аренде — новый держатель не выдаётся | `tests/conformance/test_lease_holders_pick.py::test_limit_lifted_on_the_fly_does_not_join_an_exclusive_lease` |
| LH-R06 | Одновременные захваты со строгим учётом прокси — одно назначение, ёмкость занята один раз | `tests/pg/test_lease_holders_races.py::test_r06_concurrent_acquirers_share_one_reservation` |
| LH-R07 | Владелец резерва завершается, сосед жив — владение передано | `tests/conformance/test_lease_holders_proxy.py::test_ownership_passes_to_a_live_neighbour` |
| LH-R08 | Два держателя подтверждают назначение одновременно — одна привязка | `tests/pg/test_lease_holders_races.py::test_r07_r08_owner_leaves_while_neighbours_confirm` |
| LH-R09 | Последний держатель истекает без подтверждения — резерв освобождён, счётчики сходятся | `tests/conformance/test_lease_holders_proxy.py::test_last_holder_expiry_releases_the_reservation` |
| LH-R10 | Два держателя пишут слот с одной прочитанной ревизии — один `RevisionConflict` | `tests/pg/test_lease_holders_defects.py::test_conditional_session_write_is_compared_under_the_slot_lock` |
| LH-R11 | Два создания слота с `expected_revision=0` — один `RevisionConflict` | `tests/pg/test_lease_holders_defects.py::test_create_only_session_write_does_not_overwrite_a_concurrent_insert` |
| LH-R12 | Аренда упавшего воркера закрывается уборкой при любом лимите | `tests/conformance/test_lease_holders_defects.py::test_abandoned_lease_of_many_holders_service_is_closed_by_cleanup` |
| LH-R13 | Отзыв одной из трёх аренд — остальные продолжают работу | `tests/conformance/test_lease_holders_api.py::test_revoking_one_lease_leaves_the_other_holders_working` |
| LH-R14 | Release и фоновая уборка одной аренды — история закрыта один раз, одно событие | `tests/pg/test_lease_holders_races.py::test_r14_release_and_cleanup_close_the_lease_once` |
| LH-R15 | Heartbeat и отзыв одновременно — аренда не оживает | `tests/pg/test_lease_holders_races.py::test_r15_heartbeat_does_not_revive_a_revoked_lease` |
| LH-R16 | `idempotency_key` при лимите `None` — та же аренда, чужой держатель получает конфликт | `tests/pg/test_lease_holders_races.py::test_r16_concurrent_acquires_with_one_key_get_one_lease` |
