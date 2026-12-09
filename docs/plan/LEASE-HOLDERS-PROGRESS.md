# Прогресс очереди «аренда с лимитом держателей» (lease holders)

> Единственный источник правды о статусе очереди `LH` (решение `D-353`).
> Обновляется в том же коммите, что и код задачи.
> Статусы: `todo` · `in_progress` · `done` · `blocked` · `cancelled`.
> Спецификация: [`LEASE-HOLDERS-PLAN.md`](LEASE-HOLDERS-PLAN.md).
> Протокол: [`CLAUDE.md`](../../CLAUDE.md).
> Задачи приложений-потребителей ведутся в их репозиториях и в эту таблицу не входят.

## Текущая задача

<!-- Заполняется при взятии задачи и очищается при завершении. Это checkpoint для продолжения после обрыва. -->

- **Задача:** —
- **Начата:** —
- **Шаги:**
  - [ ] —
- **Заметки для следующей сессии:** Сделано 15 из 17, LH7.1 отменена (D-364). Открыта только LH6.2 — замер времени под нагрузкой (tests/load) на свободной машине; детерминированная часть есть. Проект admin/ переведён на max_holders: его проверки — uv run poe check-backend, test-contract, check-openapi в admin/ и npm run api:check, npm run check в admin/frontend; check.sh их не запускает. Полный check.sh удобно гонять в отдельном git worktree, не блокируя основное дерево.

## Статус задач

| ID | Задача | Зависит от | Статус | Коммит | Примечание |
|---|---|---|---|---|---|
| LH0.1 | Контракт: решения `D-353`+, файл прогресса, очередь в `CLAUDE.md`, раздел в `lock-order.md` | — | done |  |  |
| LH0.2 | Тесты на четыре дефекта текущего `SHARED` (MemoryStore и PostgreSQL) | LH0.1 | done |  | тесты входят строгими `xfail`, снимаются задачами-исправлениями |
| LH1.1 | Миграция 0049, модель, read-схема v7 | LH0.2 | done |  |  |
| LH1.2 | Захват, продление, завершение по строке; без параметра `shared` в Store; MemoryStore | LH1.1 | done |  | включила владение по строке и отзыв одной аренды в Store |
| LH1.3 | Владение по строке; отзыв по `lease_id`; уборка; выбор кандидата; ожидание вместо пропуска | LH1.2 | done |  | плюс поле Service.max_holders; закрывает дефект 4 |
| LH1.4 | Публичный API: `max_holders`, устаревший `lease_mode`, `Pool.exclusive`, `revoke_lease`, `exclusive` в событиях | LH1.3 | done |  | поле max_holders введено в LH1.3 |
| LH2.1 | Условная запись сессии; правила `save_session`; `expected_session_revision`; `session_with_revision` | LH1.4 | done |  | закрывает дефекты 2 и 3 |
| LH2.2 | `Lease.adopt_session`, `Lease.verify_session`; прежние функции — обёртки | LH1.4 | done |  | цепочка проверок под одной арендой |
| LH3.1 | Лимит пула; внутренние пулы `LOGIN_POOL` / `SYNC_POOL` с лимитом 1 | LH1.4 | done |  |  |
| LH4.1 | Прокси: поиск аренды по `lease_id`, `proxy_use_leases` | LH1.3 | done |  |  |
| LH4.2 | Присоединение к назначению и передача владения | LH4.1 | done |  | гонки `LH-R06`–`LH-R09` |
| LH4.3 | Снять запреты для лимита ≠ 1; сверка счётчиков и recovery | LH4.2 | done |  |  |
| LH5.1 | Чтение: карточка, поиск, обзор, список аренд; админка и OpenAPI | LH1.4 | done |  | проект admin/ переводится на max_holders отдельным коммитом |
| LH5.2 | Руководства, `upgrade.md`, `CHANGELOG.md` | LH5.1 | done |  |  |
| LH6.1 | Матрица гонок `LH-R01`–`LH-R16` на PostgreSQL | LH3.1, LH4.3 | done |  |  |
| LH6.2 | Нагрузка: захват и heartbeat при лимите `None`, раздувание `ih_leases` | LH6.1 | todo |  | детерминированная часть сделана (3ef862c): бюджет запросов 9/9, HOT, без остатка строк; замер времени tests/load не выполнялся |
| LH7.1 | Пауза перед повторной выдачей (`Service.reissue_delay`, только лимит 1) | LH1.3 | cancelled |  | отменена по указанию владельца (D-364): запроса от сервисов нет |

**Итого:** 15 / 17 done

## Журнал сессий
2026-12-09 · LH0.1 · done · очередь LH заведена: решения D-353–D-361, прогресс, утилита, раздел lock-order; базовая линия check.sh 3068 passed · дальше LH0.2
2026-12-09 · LH0.2 · done · четыре дефекта SHARED воспроизведены: 5 тестов xfail(strict), причины подтверждены --runxfail; полный check.sh 3068 passed на том же коде до добавления файлов, затем ruff/mypy/lint-imports и новые файлы отдельно · дальше LH1.1
2026-12-09 · LH1.1 · done · миграция 0049 (PK lease_id, exclusive, индексы, autovacuum), захват без ON CONFLICT, read-схема v7, SCHEMA_HEAD 0049; check.sh 3071 passed, 5 xfailed · дальше LH1.2
2026-12-09 · LH1.2 · done · строка ih_leases у любой аренды, удаляется при завершении; Store без shared (LeaseRow.exclusive, max_holders, revoke_leases, live_leases); владение только по строке; дефект 1 закрыт; MemoryStore по lease_id; check.sh 3091 passed, 3 xfailed · дальше LH1.3
2026-12-09 · LH1.3 · done · Service.max_holders (lease_mode — аргумент конструктора), Pool.exclusive, Lease.exclusive; выбор кандидата по лимиту в обоих хранилищах; ожидание строки аккаунта вместо пропуска (D-360), дефект 4 закрыт; гонки LH-R01–R03 три прогона; check.sh 3112 passed, 2 xfailed · дальше LH1.4
2026-12-09 · LH1.4 · done · lease_mode и Pool.shared устарели (DeprecationWarning); reserve/priority/yield_grace/keep_free только при лимите 1; idempotency_key при любом лимите; pools.revoke_lease и Store.lease_by_id; exclusive в lease.acquired; D-362; тесты переведены на max_holders · дальше LH2.1
2026-12-09 · LH2.1 · done · put_session(expected_revision) под блокировкой записи, get_session_record; Lease запоминает ревизию, save_session условна при нескольких держателях, session_with_revision; secrets.replace_session(expected_session_revision); HubSessionStore на одном чтении; дефекты 2 и 3 закрыты; check.sh 3147 passed в worktree ../identity-hub-check · дальше LH3.1, LH2.2
2026-12-09 · LH3.1 · done · Pool(max_holders) в пределах пула, проверка при захвате и в выборе кандидата, LOGIN_POOL/SYNC_POOL с лимитом 1, гонка LH-R04; check.sh 3180 passed (общий прогон с LH2.2 в worktree) · дальше LH2.2
2026-12-09 · LH2.2 · done · прежние auth.adopt_session/verify_session — обёртки над методами под арендой; Lease.adopt_session/verify_session; существующие тесты session-first без изменений; check.sh 3180 passed (общий прогон с LH3.1) · дальше LH4.1
2026-12-09 · LH4.1 · done · attach_use/confirm/подтверждение/финализация через lease_by_id; proxy_use_leases; наборы прокси 447 passed; check.sh зелёный в worktree · дальше LH4.2
2026-12-09 · LH4.2 · done · reserve присоединяет аренду к живому резерву, _transfer_ownership при завершении и истечении владельца, confirm любой присоединённой арендой; гонки LH-R06–R09; check.sh зелёный на 5a5d907 · дальше LH4.3
2026-12-09 · LH4.3 · done · сняты запреты строгого учёта и политики привязки; сверка счётчиков без расхождений в тестах; исправлено удаление аккаунта с несколькими арендами (e9d05ef); check.sh зелёный на 5a5d907
2026-12-09 · LH5.1 · done · IdentityCard.leases, LeaseInfo.exclusive, AccountLeaseInfo.holders, ServiceCapabilities.max_holders, free от лимита, count_live_candidates считает аккаунты; check.sh зелёный на 5a5d907
2026-12-09 · LH5.2 · done · раздел «Несколько держателей одного аккаунта», upgrade.md п. 9, справочник API, ограничения; check.sh зелёный на 5a5d907
2026-12-09 · LH6.1 · done · LH-R01–R16 и LH-I01–I10 в docs/lease-holders-traceability.md, тест полноты; три прогона подряд зелёные; check.sh зелёный на 5a5d907
