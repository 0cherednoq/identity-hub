# Changelog

Значимые пользовательские изменения Identity Hub фиксируются в этом файле.
Формат основан на Keep a Changelog; до первого стабильного релиза API может
меняться без периода совместимости.

## [Unreleased]

### Added

- BN6.4: чего не хватало экранам админки. `hub.spaces.update(slug, title=..., timezone=...,
  actor=...)` переименовывает пространство и меняет часовой пояс IANA; slug не меняется,
  изменение пишет новое событие `space.updated` (группа `space`). `space.admin.lease_logs`
  читает журнал воркера `ih_lease_logs` одной аренды с курсором `after`, уровнем и временем.
  `space.admin.pool_activity` перечисляет пулы по живым арендам и истории за период (7 дней по
  умолчанию). HTTP: `PATCH /v1/spaces/{space}`, `GET /v1/spaces/{space}/leases/{lease_id}/logs`,
  `GET /v1/spaces/{space}/overview/pools`.
- BN6.2: страна прокси по скачанной базе IP. Модуль `identity_hub.geo` ставится дополнением
  `identity-hub[geo]` (`maxminddb`) и не входит в ядро. `GeoDatabase` определяет страну по
  файлу MMDB без сети, скачивает DB-IP Lite только явной командой, принимает свой файл и
  заменяет прежний только после проверки. `with_countries` и `assign_countries` дают страну
  с источником `proxy_ip`, ручная страна не перезаписывается. `ProxyCheckItem` показывает
  `country` и `country_source`. HTTP-раздел `geo` и параметр `create_identity_api(geo=...)`.
- HTTP API подключается к проекту на FastAPI через `app.mount`. Ответы, ошибки, загрузка файлов
  и описание API совпадают с отдельным приложением и подключением к Litestar. Раздел «FastAPI»
  в руководстве по HTTP API описывает ограничения, пример `examples/fastapi_project` показывает
  свою ручку проекта, вход по токену и запуск хаба в `lifespan`.
- Журнал ведут и поля профиля и атрибутов с `history=True`: создание, `create_many`, правки,
  замена и импорт (первые значения пачки одним запросом). `space.fields.history` читает историю
  поля страницами (`FieldHistoryEntry`), `hub.read.field_changes` открывает журнал для своих
  запросов. `Retention.field_changes` (365 дней) чистит старые строки, оставляя последнюю
  строку каждого поля. `space.fields.init_history` и `identity-hub fields init-history`
  записывают текущие значения как `initial`, повтор не создаёт дублей.
- `space.data.patch` и `space.data.increment` изменяют объявленные документы атомарно;
  прибавки поддерживают `Decimal`, ограничения модели и повтор по ключу идемпотентности.
  `lease.data` выполняет те же команды с проверкой владения арендой. Ревизия `0054`
  добавляет журнал скалярных полей с `history=True`, в том числе для `space.data.save`.
  Документ и история сохраняются одной транзакцией.
- HTTP-разделы `leases`, `events`, `notifications`, `webhooks`, `overview` и `analytics`
  для чтения сводок и журналов, отзыва аренд, настройки интеграций и создания пространств.
  Матрица пространств и счётчики фоновых процессов учитывают права пользователя.
- `space.proxies.check` разбирает список прокси и показывает новые строки, совпадения, повторы
  и ошибки без сохранения данных.
- `space.proxies.create_many(..., on_existing="update")` обновляет переданные пароль, тип и страну
  существующего прокси с учётом точности источника страны.
- Фильтр и счётчики аккаунтов по стране назначенного прокси в Python API и HTTP.
- BN4.4: правила прокси сервиса из шести блоков, источники итоговых значений и сохранение по ревизии.
- BN4.5: выбор по порядку групп, доступу, метаданным и отдыху прокси. Предел аккаунтов одного
  сервиса проверяется независимо от общего предела прокси.
- BN4.6: срок замены неработающего прокси (`ProxyReplacementRule.after_hours`) применяется при
  выдаче; без подходящих прокси аккаунт остаётся на прежнем. `space.proxies.replace_down` меняет
  неработающие пары сейчас, `dry_run=True` показывает ровно тот же результат без записи.
  `space.proxies.delete_down` удаляет неработающие прокси без аккаунтов. `get_rules(impact=True)`
  и `save_rules(dry_run=True)` считают последствия правил (`ProxyRulesImpact`).
- BN4.7: единый статус аккаунта `AccountStatus` (`working`, `needs_login`, `paused`, `banned`,
  `retired`) в списке, карточке (в том числе HTTP), фильтре и блоке чисел `account_status`.
  Блок правил прокси `account_status` снимает и подтверждает пары по статусу вместе с
  `bind_when` и `unbind_when` из кода; блок `after_unbind` возвращает прокси в группу, даёт отдых
  или выключает его. Для групп без строгого учёта мест `save_rules` объясняет, какой шаг сделать.

- `space.fields.aggregate` считает итоги по полям одного сервиса с условиями поиска аккаунтов
  и группировкой по значениям поля.
- Поля типа, страны и источника страны у прокси, метаданные и команды управления группами.
  Миграция `0053` добавляет эти данные, поля простоя и отдыха и хранилище блоков правил сервиса.
- HTTP-раздел `imports` для чтения источников, проверки клиентского черновика, синхронного и фонового
  импорта, просмотра отчётов и отмены прогонов. Предел тела запроса задаёт `max_upload_bytes`.
- Фоновый импорт поддерживает `merge_sessions`. Миграция `0052` разрешает режим `merge` в PostgreSQL.

- `OnExisting.UPDATE` для частичного обновления при импорте, `ImportRecord.clear` для явной
  очистки и `ImportCheckRecord.changed_fields` для превью. Миграция `0051` поддерживает
  этот режим в фоновых прогонах.

- Поля `bytes` и `Base64Bytes` в схемах credentials, сессий, профиля, атрибутов и данных сервиса.

- `Service.sources` и `space.imports.read_source` читают источники приложения с параметрами Pydantic,
  пределом времени и частичным успехом. Старые файловые импортёры доступны как источник «Файлы».

- `space.imports.check` проверяет записи и совпадения без записи. `ImportProblem` передаёт ошибку
  чтения в `imports.check` и `imports.run` вместе с записями.

- Пример проекта на Litestar со своей ручкой, общим входом по токену и встроенным HTTP API Identity Hub.
- HTTP API списка аккаунтов, настройки вида и счётчики выбранных фильтров.
- HTTP API карточки аккаунта с данными, доступами и сессиями, одиночных команд и действий с выбранными аккаунтами.

- Встраиваемое HTTP API на Litestar с входом проекта и каталогом пространств, сервисов и полей.
  Устанавливается через `identity-hub[litestar]`.
- Каталог полей сервисов в `Service.fields`, `space.fields.catalog()` и `ServiceDescriptor.fields`.
  Объявленные в `Service.data` схемы и их версии проверяются в `space.data.save()` и `load()`.
- `space.secrets.access_page` и `space.secrets.access` — доступы для списка и карточки аккаунта.
- Фильтры аккаунтов по назначенному прокси, отклонённым доступам, давности проверки и дате потери входа.
- `space.admin.account_facets` возвращает точное число аккаунтов и счётчики выбранных блоков фильтров.

### Changed

- BN4.3: по умолчанию аренда сохраняет закреплённый прокси при сетевых сбоях.
  Успешная операция сбрасывает ошибки и восстанавливает здоровье прокси.

- При создании и импорте прокси явное `max_identities=None` снимает общий лимит аккаунтов.
  Значение по умолчанию по-прежнему равно 3. Числовые лимиты существующих прокси действуют.

- Значения доступов хранятся открыто, отпечатки вычисляются с SHA-256.
- Миграция `0050` требует предварительного перевода данных на версии 1.x. Порядок описан в
  [руководстве по обновлению](docs/upgrade.md#переход-на-20).
- Вырезание секретов применяется только в исходящих вебхуках и уведомлениях Telegram.

### Removed

- Ключи запуска, шифрование и команды его обслуживания.
- Старая админка (папка `admin/`, пакет `identity-hub-admin`) в ветке 2.x. HTTP API теперь в самой
  библиотеке: `identity-hub[litestar]`, `identity_hub.web.create_identity_api`.

### Fixed

- Прокси с адресом IPv6 в `ProxyCreate` и в URL прокси пишется в квадратных скобках.

- Поиск и структурированные фильтры учитывают вложенные пути и типы полей профиля.
  Сортировка профиля по числам, `Decimal`, датам и времени использует тип поля и типизированный курсор.

## [1.0.0a13] - 2026-12-10

Ревизия схемы — `0049`, новых миграций нет. Обновление с `1.0.0a12` — обычная замена пакета.

### Fixed

- Потребители журнала событий (`process_events`, диспетчер, метрики отставания) снова читают по
  индексу `ix_ih_events_cursor`. Раньше каждый опрос полностью сканировал `ih_events`: на журнале
  в миллионы строк это перегружало диск. Миграция не нужна.

## [1.0.0a12] - 2026-12-09

Ревизия схемы — `0049`. Обновление **только с остановкой**: остановите все процессы,
использующие библиотеку, примените миграции, затем запускайте новый код. Поэтапный выкат
через эту ревизию не поддерживается (`D-356`).

### Added

- `Service(max_holders=…)` — сколько живых аренд аккаунт допускает одновременно: `1` (по
  умолчанию, эксклюзивная аренда), `N` или `None` (без лимита). Механизм один при любом
  значении: срок аренды в БД, продление, отзыв, уборка после падения воркера (`D-354`).
- `Pool.exclusive` и `Lease.exclusive`; в данных события `lease.acquired` — поле `exclusive`.
- `pools.revoke_lease(lease_id, …)` — отзыв одной аренды; остальные держатели аккаунта
  продолжают работу. `pools.revoke(identity_id, …)` отзывает все аренды аккаунта.
- `idempotency_key` при захвате работает при любом лимите держателей.
- Чтение при нескольких держателях: `IdentityCard.leases` — все живые аренды аккаунта
  (`lease` остаётся старейшей из них), `LeaseInfo.exclusive`, `AccountLeaseInfo.holders` в поиске
  админки, `ServiceCapabilities.max_holders`. `pool_capacity().free` для сервиса с несколькими
  держателями — число аккаунтов, которые ещё допускают аренду этого пула.
- Строгий учёт назначений прокси (`capacity_accounting="allocations"`) и политика привязки
  работают при любом лимите держателей. У аккаунта одно незавершённое назначение: следующая
  аренда присоединяется к нему, ёмкость прокси занимается один раз; владение резервом переходит
  к живой аренде, подтвердить назначение может любая присоединённая (`D-359`).
- `Lease.adopt_session(slot, activate=…)` и `Lease.verify_session(slot)` — те же операции, что
  `space.auth.adopt_session` / `verify_session`, но под уже взятой арендой: несколько слотов
  проверяются подряд без вложенных захватов, цепочка работает при любом лимите держателей.
- `pools.define(..., max_holders=…)` — лимит держателей аккаунта в пределах пула: считаются только
  аренды этого пула, не больше лимита сервиса. Пул с `max_holders=1` даёт «одну проверку на
  аккаунт» без самодельных замков и не мешает остальным держателям (`D-358`).
- Условная запись сессии: `lease.save_session(..., expected_revision=…)` сравнивает ревизию под
  блокировкой записи слота, `expected_revision=0` означает «создать, если записи нет».
  `Lease.session_with_revision(slot)` читает значение и ревизию одним запросом.
  `secrets.replace_session(..., expected_session_revision=…)` — то же вне аренды (`D-357`).

### Removed

- `Service(lease_mode=…)`, перечисление `LeaseMode` и свойство `Pool.shared` удалены без периода
  совместимости (`D-363`): вместо `SHARED` — `max_holders=None`, вместо `EXCLUSIVE` — `max_holders=1`
  (значение по умолчанию), вместо `pool.shared` — `not pool.exclusive`.
- Поле `shared` в данных события `lease.acquired`: его заменяет `exclusive` с обратным значением.
- `ServiceCapabilities.lease_mode` в описании сервиса: его заменяет `max_holders`. В админке
  поле ответа `capabilities.lease_mode` заменено на `capabilities.max_holders`.

### Fixed

- Аренда упавшего воркера у сервиса с несколькими держателями закрывается уборкой: раньше её
  запись истории оставалась открытой навсегда и мешала `configure_group` дождаться drain.
- `save_session(expected_revision=…)` сверял ревизию до блокировки записи: два держателя с одной
  прочитанной ревизией проходили проверку оба. `expected_revision=0` при одновременном создании
  слота перезаписывал запись конкурента.
- `pool_capacity().leased` в PostgreSQL считал аренды, а не аккаунты: при нескольких держателях
  одного аккаунта значение завышалось.
- `async with pool.lease()` отдавал `CancelledError` вместо `LeaseLost`, если потерю аренды
  одновременно замечали тело (`lease.check()`) и heartbeat: отмена попадала в освобождение аренды.
- Одновременные захваты одного аккаунта при нескольких держателях больше не дают ложный
  `LeaseUnavailable`: захват ждёт строку аккаунта, а не пропускает её (`D-360`).

### Changed

- Контракт `Store`: `acquire_lease` принимает `max_holders` вместо `shared` и возвращает кортеж
  перехваченных просроченных аренд; `extend_lease`, `release_lease` и `LeaseFence` без `shared`;
  `revoke_lease` заменён на `revoke_leases`; добавлены `live_leases` и `lease_by_id`. Владение
  арендой проверяется только по её строке (`D-355`).
- `reserve`, `priority`, `yield_grace`, `keep_free` доступны только при `max_holders=1`;
  текст ошибки изменён.
- Аренда сервиса с `max_holders` ≠ 1 пишет слот сессии только условно: от ревизии, которую она
  прочитала или записала последней. Запись слота, который аренда не читала, без
  `expected_revision` — `ValidationFailed`; расхождение ревизии — `RevisionConflict`.
  Эксклюзивная аренда ведёт себя как раньше.
- Контракт `Store`: `put_session` принимает `expected_revision`, добавлен `get_session_record`.
- Контракт `Store`: `current_leases_for` заменён на `live_leases_for` (список аренд на аккаунт).
- Контракт `Store`: `proxy_use_lease` заменён на `proxy_use_leases` (список аренд назначения);
  код назначений прокси ищет аренду по `lease_id`, а не «аренду аккаунта» (`D-359`).
- Внутренние пулы входа и сверки допускают одного держателя на аккаунт при любом лимите
  сервиса: два одновременных `auth.login` или две сверки одного аккаунта сервиса с несколькими
  держателями дают `LeaseUnavailable(BUSY)`. `Store.acquire_lease` принимает `pool_max_holders`.
- `HubSessionStore` (eazy) читает значение и ревизию одним запросом; при устаревшей ревизии
  `save` сообщает `session revision changed concurrently`.
- `ih_leases` хранит строку на держателя: первичный ключ — `lease_id`, добавлена колонка
  `exclusive`. Read-схема — версия 7: у `leases` появилась `exclusive`, строк на аккаунт
  может быть несколько. Запросы, рассчитанные на одну строку аренды на аккаунт, нужно
  перевести на агрегат.
- Миграция `0049` закрывает открытые записи истории аренд, у которых нет строки аренды,
  с причиной `lost`: это shared-аренды прежней модели, включая брошенные упавшими воркерами.

## [1.0.0a11] - 2026-11-24

Ревизия схемы — `0048`. До запуска этого кода остановите старые процессы
и примените миграции. Миграция сохраняет прежний режим групп и существующие привязки.

### Added

- Декларации `ProxyBindingPolicy`, `RegionIn`, `AllOf`, `AnyOf` для независимых правил
  закрепления и отвязки прокси. Проверяются факторы/слоты сервиса; пул не может ослабить его правила.
  Публичная выдача резервов требует opt-in группы; массовое применение новых правил выполняется явно.
- Основа хранения назначений: группы прокси, журнал назначений, отдельные счётчики резервов/освобождения
  и ссылки lease/binding на назначение. Миграция восстанавливает выданный proxy аренды из её истории.
  Откат миграции с активными назначениями запрещён до их освобождения.
- Общий внутренний allocator для MemoryStore/PostgreSQL: резерв, подтверждение в том же слоте,
  поколения привязки, draining до завершения использования и идемпотентное освобождение.
  `proxies.configure_group` / `get_group` сохраняют общий режим учёта и требуют drain при переключении.
  Публичная выдача managed-прокси проходит через allocator; старые команды не обходят ledger.
- Административные rebind/unbind в строгих группах учитывают `reserved`/`draining` и принимают
  `expected_binding_id`; замена не освобождает используемый старый прокси. Disable с отвязкой
  отменяет резервы. Изменение адреса/credentials строгого прокси требует drain; `move` сохраняет
  режим учёта. Обычный импорт deferred-сервиса с proxy отклоняется `confirmation_required`.
- Миграция `0045` проверяет владельца резерва по lease/space/identity, откладывает FK до commit
  и сохраняет декларативный снимок политики. Перед откатом все группы должны быть переведены в bindings.
- Импорт через allocator учитывает фактическую группу proxy, резервы и draining. Режим
  `proxy_binding="trusted"` с обязательными actor/reason переносит проверенные привязки;
  он доступен также в файловом и фоновом импорте. Отказ ёмкости не отменяет независимые записи пачки.
- Миграция `0046` сохраняет завершённые назначения после удаления аккаунта/proxy. Активные
  назначения защищены FK, терминальные сохраняют ID поколения до retention. Удаление proxy
  требует drain; удаление аккаунта с revoke закрывает назначения атомарно. Downgrade блокируется,
  если сохранённая история ссылается на удалённые ресурсы.
- Doctor согласует bound/reserved/draining через общий allocator под блокировкой proxy.
- Orphan managed history закрывается и при потерянной canonical lease-строке: постоянная пара
  сохраняется, диагностика использования не зависает. Отдельный ограниченный проход пропускает
  занятые строки и не трогает новое использование того же binding.
- Чтение proxy/admin разделяет постоянные пары, резервы, draining и полную занятость;
  фильтры ёмкости учитывают все занятые места, отдельно доступно число ожидающих cleanup.
  Read-схема v6 добавляет `proxy_groups`, `proxy_allocations`, ID поколения binding и ссылки use.
- События `proxy.reservation.created/confirmed/released`, `proxy.allocation.draining/released`
  фиксируются с ledger/counters и откатываются с savepoint или внешней SQL-транзакцией.
  Метрики текущей занятости доступны через MetricsHook; длительности и expiry — через event rollups.
- Maintenance освобождает брошенные reserved/draining ограниченными пачками и сверяет счётчики
  строгих групп. Занятые identity/proxy пропускаются и обходятся снова; heartbeat остаётся владельцем TTL.
  При нехватке места acquire делает одну ограниченную попытку recovery в отдельных транзакциях.
  `space.maintenance.cleanup_proxy_allocations(limit=100, group=None)` запускает проход вручную.
  Миграция `0048` добавляет индексы keyset-обхода и retention; released сохраняется до окончания
  обоих сроков lease_history/operation_keys и исчезновения ссылок сохранённой истории/живого use.
- Публичный acquire атомарно связывает reserve, lease и history. Deferred не создаёт раннюю
  постоянную пару, immediate и существующий binding используют один слот; transient не создаёт
  новой постоянной привязки. Обычный release возвращает временное место и сохраняет постоянное.
- Replay восстанавливает исходные proxy/allocation после admin rebind и проверяет policy/group
  revision. Снимок Service/policy принадлежит выдаче; долгоживущий Pool заново компонует исходный override.
  Миграция `0047` хранит proxy_request в lease/history; короткий TTL ключа не теряет проверку живой аренды.
  Downgrade требует drain живых аренд со снимком. Добавлены Lease.proxy_allocation_id/proxy_assignment_state.
- `Lease.confirm_proxy(reason=...)` проверяет полный fence, актуальность политики и принятые факты,
  возвращает безопасный `ProxyAssignment`. Повтор сохраняет один слот и одно событие.
  `lease.using(session).confirm_proxy()` и `space.using(session).identities.observe()` позволяют
  принять результат checker и назначение общей транзакцией без раннего обновления snapshot Lease.
- Revoke/expiry/max_hold/reclaim/forced yield согласуют временные назначения до lease/history-lock.
  Подтверждённая пара сохраняется; поздний release не закрывает новое использование.
  Retention сохраняет историю, на которую ссылается активное назначение.
- Встроенные login/verify/adopt/revalidate/sync согласуют назначение после полной принятой проекции
  до release. `bind_when` требует нового принятого результата под владельцем; `unbind_when` имеет
  приоритет и отменяет резерв замены. State/verification/import/timer и fault/cooling/pacing используют
  общий finalizer. Конфликт поколения сохраняет verdict, потеря fence/claim откатывает всё.
- Автоматическое подтверждение требует нового принятого факта в удовлетворённой ветке bind_when:
  технический cooling не подтверждает резерв по прежнему auth. AllOf сохраняет исторические
  предусловия, AnyOf проверяет доказательство в совпавшей ветке; pin/stale не дают права promotion.
- `proxies.reconcile_bindings` применяет текущую Service/pool policy к выбранным назначениям,
  поддерживает expected revision/generation, atomic batch и транзакцию приложения. Не создаёт
  пару и не подтверждает резерв. Смена политики устаревает доказательство прежнего use, включая
  A → B → A; replay не обновляет права. Аудит — `proxy.binding.policy_reconciled`.
- Inner request proxy использует version=2 с отдельным снимком ledger fingerprint. Схема остаётся
  `0047`; перед обновлением strict-писателей требуется drain. Старые live request v1 можно
  завершить, но подтверждение требует новой аренды. Уже сохранённые bound с policy v1 сохранены.

### Fixed

- Release сохраняет переходы capacity low/empty/ok при обновлении снимка Service у пула.
- При потере выбранного proxy в гонке за ёмкость acquire ограниченно повторяет выбор в новой
  транзакции и может использовать другой свободный адрес.
- Пакетный импорт свежих аккаунтов без proxy сохраняет SQL-бюджет, независимый от числа строк.

## [1.0.0a10] - 2026-11-23

Ревизия схемы — `0043`. Остановите писателей перед обновлением, выполните миграции и запустите
новую версию. Порядок и проверка описаны в [руководстве по обновлению](docs/upgrade.md#7-обновление-расписания-входа-и-throttle).

### Fixed

- `auth.login_many()` отбирает пригодные аккаунты до аренды. `limit` учитывает выбранных
  кандидатов, включая конфликты захвата. Временные отказы получают сохраняемую задержку повторов.
- Эксклюзивная аренда загружает GCRA при первом вызове `Lease.throttle(name)`.
  Восстановление после аварийного завершения использует отдельное состояние. Очистка истории аренд
  больше не влияет на расчёт лимита.

## [1.0.0a9] - 2026-11-17

Девятый альфа-релиз добавляет долговечные runtime-описания сервисов. Приложение может создать
сервис после `IdentityHub.start()`, а уже запущенные процессы разрешат его без перезапуска.
Ревизия схемы — `0041`: перед обновлением примените миграцию (`SCHEMA_COMPATIBLE = {"0041"}`).

### Added

- `ServiceTemplate`, `RuntimeServiceCreate` и `RuntimeServiceDefinition` для безопасной материализации
  runtime-сервиса из установленного Python-кода и JSON-конфигурации.
- `hub.service_definitions` с `create`, идемпотентным `ensure`, `get`, `list`, optimistic `update`,
  `enable` и `disable`.
- `await hub.resolve_service(name)`: revision-aware разрешение runtime-сервиса между процессами.
  Импорт, создание identity, auth, sync, verification и операции с секретами используют resolver.
- Миграция `0041` расширяет `ih_services` полями origin, template, config, enabled, revision,
  timestamps и данными идемпотентности. Startup sync изменяет только static-строки.

### Security

- Runtime `config` обязан быть JSON-объектом до 64 KiB и проходит Pydantic-схему template.
  Core не загружает исполняемый код из базы. Идемпотентность использует HMAC-отпечаток payload.
- Disabled definition сохраняет FK и историю, но блокирует новые операции через `OperationNotAllowed`.

## [1.0.0a8] - 2026-11-02

Восьмой альфа-релиз добавляет явную перепроверку аккаунта `auth.revalidate` из любого допустимого состояния,
применяет вердикт провайдера как наблюдение и делает результат проверки устойчивым к отказам проекции.
Ревизия схемы — `0040`: перед обновлением примените миграцию (`SCHEMA_COMPATIBLE = {"0040"}`).

### Added

- `DiagnosticPolicy` и `Service(diagnostics=...)`: сервис объявляет, какие `lifecycle`, `availability` и
  `standing` допускают явную диагностическую проверку аккаунта (по умолчанию `retired`, пауза и охлаждение
  допущены, карантин и `deleted` нет). Словарь кодов отказа — `BlockerKind`. Поведение существующих
  операций не меняется (D-335).

- `space.auth.revalidate(identity_id, actor=, reason=, request_id=)` (шаг сессии): явная перепроверка из
  `banned`, `retired`, паузы и охлаждения без предварительных `restore_standing`/`activate`. Структурный
  `AuthRevalidationResult` (`status`, `session_verdict`, `applied`, `blockers`, `operation_ids`,
  `retryable`); вердикт применяется наблюдением, активный challenge не затирается (D-335).
- `auth.revalidate(..., credential=(kind, name))`: шаг credential без `logging_in` и без `Command`. Успех
  пишет сессию и помечает запись проверенной; отказ помечает именно её; технический сбой не меняет `auth`;
  активный challenge возвращается без вызова провайдера; `disabled`/`revoked`/истёкшая/отсутствующая запись —
  `blocked` с типизированным `Blocker`. Новый вердикт `CredentialVerdict.INCONCLUSIVE` (D-335).
- Идемпотентность `auth.revalidate` по `request_id` (миграция `0040`, колонка `request_key` у операций
  провайдера): повтор завершённого запроса возвращает сохранённый результат без вызова провайдера, живая
  операция даёт `in_progress`, тот же `request_id` с другим `credential` — `IdempotencyConflict`, новый
  `request_id` — новая попытка. Технический сбой и `claim_expired` повтор с тем же `request_id` не блокируют;
  определённый отказ провайдера (`credentials_rejected`) теперь завершает операцию входа ревалидации как
  `succeeded` с вердиктом в `result` (D-335).
- Внутренний диагностический допуск (`space._diagnostic_lease`, публичный вход — `auth.revalidate`):
  обходит допуск нагрузки только для операции `probe` по `DiagnosticPolicy` сервиса, не меняет
  `lifecycle`/`availability`/`standing`, сохраняет fencing, TTL, квоты и эксклюзивность аренды. Отказ —
  `OperationNotAllowed` с типизированными `Blocker`. Новое событие `identity.diagnostic.started`
  (`reason`). `CandidateQuery.availability` задаёт точное множество допустимых availability (D-335).

### Fixed

- Вердикт провайдера в `auth.verify_session`/`auth.adopt_session` применяется как `Observation`, а не
  как `Command`. Раньше `TransitionNotAllowed` (например, `challenge → session_invalid`) откатывал
  запись результата операции после вызова провайдера: `probe:auth` оставалась `running`, повтор получал
  `LeaseUnavailable`. Граф `auth` под внешние факты не расширяется (D-335).
- Операция провайдера, восстановленная после истечения claim, получает в `result` `{"outcome": "unknown"}`
  (ответ провайдера потерян, исход неизвестен); `error_code` по-прежнему `claim_expired` (D-335).
- Отказ проекции результата (проба, `verify_session`, `adopt_session`, `login`, открытие challenge) больше
  не оставляет провайдерную операцию в `running`: она становится `failed/projection_failed` с безопасным
  вердиктом в `result`, повтор не получает `LeaseUnavailable` (D-335).
- Наблюдение (проба, `verify_session`) больше не затирает `challenge` и `logging_in`: исход региона
  `sticky`, событие `identity.state.drift`. `Observation` получил необязательное поле `retryable`.

## [1.0.0a7] - 2026-10-30

Седьмой альфа-релиз добавляет атомарную session-first аутентификацию конкретного session-slot.
Ревизия схемы — `0039`; миграций относительно `1.0.0a6` нет.

### Added

- `space.auth.verify_session(identity_id, slot, actor=..., expected_revision=...)` выполняет
  сетевую проверку конкретного session-slot через `Service.probes.auth` и сохраняет validity
  metadata, не раскрывая payload вызывающему коду.
- `space.auth.adopt_session(..., activate=False)` одним provider call проверяет слот и атомарно
  принимает его как канонический `default`: копирует payload, выставляет глобальный
  `auth=authenticated` и при `activate=True` переводит `provisioning` в `ready`. Добавлены
  `SessionVerificationOutcome/Result` и `SessionAdoptionOutcome/Result`.

### Changed

- Lifecycle стал частью `OperationRule`. Обычные операции по умолчанию разрешены только для
  `ready`; автоматическое правило `probe` разрешает `provisioning` и `ready`, но не `retired`.
- `ProbeContext.session_slot` называет проверяемый слот, а `session()` без аргумента читает его.
  Явный `session("other")` сохраняет прежнюю возможность прочитать другой слот.
- Невалидный non-default session-slot не меняет глобальный auth. Невалидный `default` переводит
  auth в `session_invalid`; технический сбой проверки не меняет session/auth/lifecycle.
- Ожидавший lease вызов с `expected_revision` повторно проверяет ревизию до provider call:
  конкурентный stale worker завершается без второго сетевого запроса и без verdict.

## [1.0.0a6] - 2026-10-25

### Added

- `space.auth.login(identity_id, credential=(kind, name))` — проверить КОНКРЕТНУЮ запись credentials,
  а не «первую пригодную» (`active_credential`). Целевая запись доступна аутентификатору как
  `ctx.requested_credential`, читается по имени через `ctx.credential(kind, name)`; на отказе он
  помечает именно её (`LoginFailure(credential=…)`). `None` (по умолчанию) — прежнее поведение.
  Нужна для per-credential проверки: один аккаунт с несколькими паролями, плохой пароль не роняет
  аккаунт. Изменений схемы БД нет.

- `space.secrets.verify_credential` / `reject_credential` и `verify_session` / `reject_session`:
  исход ручной проверки записывается вне входа одной транзакцией вместе с событием аудита
  (`last_verified_at`, `last_rejected_at`, `reject_code`). Жизненный цикл записи и состояние
  `auth` аккаунта не меняются; выключение отклонённой записи остаётся за
  `Service.disable_rejected_credentials` или явным `disable=`. Изменений схемы БД нет.
- Read-схема содержит `credentials` и `sessions` — метаданные записей без секретов, для плоской
  таблицы админки одним join и для отбора в `among=`. `READ_SCHEMA_VERSION` не изменился:
  добавление таблиц совместимо.
- `AccountSearchOptions(credential_unverified=..., session_unverified=...)` отбирает аккаунты, чьи
  действующие credentials или сессии ещё не проверены. Работает на обоих бэкендах.
- `hub.workers` — единое ядро фоновых работ (`IMP-20`): `dispatch`, `maintenance`, `reconcile`,
  `provider_operations` и `acceptance`, у каждой `run_once(limit) -> WorkerRun` (имя работы,
  `limit`, `processed`, `counts`, `truncated`, `dump()` для логов и метрик). `limit` — бюджет
  прохода, он ограничивает выборку на уровне SQL, `limit=0` не обращается к базе,
  отрицательный — `ValidationFailed`. `Dispatcher.run_once(limit=None)` и
  `Maintenance.run_due(limit=None)` принимают бюджет; `hub.dispatcher.run()`/`running()` и
  команды CLI остаются циклами поверх `run_once`. Ни импорт пакета, ни создание хаба, ни
  `hub.start()` не создают фоновых задач и потоков.

- Необязательный порядок исходящих доставок (`IMP-21`): `space.webhooks.create(..., ordered=True)`
  и `update(..., ordered=...)`. У такого получателя событие следующей ревизии одного аккаунта не
  отправляется, пока предыдущее не доставлено; другие аккаунты и получатели не ждут. События без
  аккаунта и без ревизии в порядок не входят. Head-of-line блокировка видна в
  `space.admin.delivery_center()` (`ordered`, `blocked`) и снимается повтором доставки,
  retention или выключением флага. Ревизия схемы — `0039`: перед обновлением примените
  `identity-hub migrate`; прежние получатели остаются неупорядоченными.

### Performance

- Успешная `lease.operation` выполняет 3 запроса к базе вместо 11 (`PERF-1`, `D-329`): проверка
  fence, строка аккаунта, истёкшие факторы и время базы снимаются одним запросом
  (`StoreTx.operation_snapshot`), списание одной квоты без ключа идемпотентности идёт без точки
  сохранения, а учёт успеха не открывает транзакцию при нулевом счётчике ошибок и отсутствии
  ключа. Атомарность, порядок «квота до вызова платформы», fault-ветки, ревизия, полный fence и
  MetricsHook не изменились. Замер сценария §10.1 на машине разработчика: p95 79.4 → 5.7 мс.

- Страница аккаунтов админки (`space.admin.identity_page`) читает регионы, аренды, прокси,
  историю и окна квот пачкой: число запросов больше не растёт со числом строк (`R2-D08`,
  `D-330`). Окна квот запрашиваются только при фильтре `quota_kind`.
- Курсор списка по колонке `NOT NULL` (`created_at`, `error_score`) сравнивается кортежем и
  выдаётся без `NULLS LAST`, поэтому страница идёт по индексу `(space_id, created_at, id)`
  (`R2-D09`, `D-330`). Планы ключевых форм поиска закреплены тестами.

- Импорт пишет пачку серией пакетных `INSERT` вместо запроса на запись, а счётчики событий и
  ревизии поднимаются одним запросом на пачку (`PERF-1`, `D-331`). Отчёт по записям,
  `on_existing`, идемпотентность и хуки не изменились; пачка остаётся одной транзакцией. Замер
  §10.1 на машине разработчика: 10 000 записей 107.5 → 26.2 с.

- `docs/upgrade.md` — переход с выпуска `1.0.0a1`: preflight (ревизия схемы, коллизии
  нормализации, кольцо ключей отпечатков), миграция `0007 → 0039` с таблицей ревизий, список
  изменений публичного API, границы откатов и проверка после обновления.

### Changed

- **Ломающее (`D-327`):** `hub.workers.acceptance.run_once(limit)` возвращает `WorkerRun`, а не
  `int`. Прежнее число — `run.processed`; класс `AcceptanceWorker` остался движком и по-прежнему
  возвращает `int`.

## [1.0.0a5] - 2026-10-19

Пятый альфа-релиз добавляет безопасную внешнюю проекцию состояния и полный контракт ёмкости
пулов для resource governor. Ревизия схемы — `0038`: перед обновлением примените
`identity-hub migrate`.

### Added

- Документирован и проверен интеграционными тестами рецепт внешней read-модели:
  durable-подписка до snapshot, keyset-проход по `hub.read`, revision-guarded UPSERT,
  восстановление после остановки и rebuild после истечения курсора.
- Публичная read-схема v5 содержит `verification_tier_rank`; `ImportReport` и новый вариант
  `on_batch` отдают ревизии созданных и обновлённых identity. Миграция схемы — `0038`.
- `Pool.eligible_count()` и `EligibleCapacity(eligible, free, leased, reserved, allocatable)`
  дают resource governor полную пригодную ёмкость, включая identity под живой арендой.
  Поддерживаются те же `among`, `for_operation` и `require_quota`, что при аренде. Изменений
  схемы БД и интерфейса Store нет.
- Событие `pool.capacity.ok` уровня INFO публикуется один раз при восстановлении пула из
  `low`/`empty` в `ok`. Освобождение аренды запускает best-effort проверку немедленно;
  периодический tick остаётся fallback для остальных способов восстановления.

### Fixed

- Строгий потребитель событий может выбрать `failure_policy="block"`: сбойное событие не
  пропускается. Retention учитывает durable-курсоры, а утрата их горизонта завершается явной
  ошибкой `ConsumerCursorExpired` и диагностируется через doctor.
- `IdentityCreate(service=SERVICE)` теперь принимается mypy для конкретного generic-типа
  `Service[Credentials, Session]`; строковое имя сервиса остаётся поддерживаемым.
- Руководство по арендам покрывает все значения `LeaseUnavailableReason` и различает
  относительный `LeaseUnavailable.retry_after` и абсолютный `QuotaExhausted.retry_at`.

## [1.0.0a4] - 2026-10-16

Четвёртый альфа-релиз исправляет контракты server-admins и распространяет управляемый режим
plaintext/encrypted на все секретные хранилища. Ревизия схемы — `0037`: перед обновлением
примените `identity-hub migrate`.

### Changed

- `secret_storage="plaintext"` теперь используется по умолчанию и распространяется на все
  секретные хранилища: credentials, сессии, прокси, закрытый профиль, evidence, challenge,
  staged-импорт и токены интеграций. Явный `secret_storage="encrypted"` сохраняет прежнее
  envelope-шифрование; `secrets convert` переводит все наборы. Миграция схемы — `0037`.
- `Lease.active_credential()` и `LoginContext.active_credential()` теперь возвращают
  `CredentialCandidate(kind, name, value)`, чтобы адаптер мог атомарно пометить именно выбранную
  запись через `reject_credential(...)` или `LoginFailure(credential=candidate.key)`. Для доступа
  к прежней модели используйте `candidate.value`.
- `IdentityCard.regions` показывает nullable-признак `retryable` для последнего состояния
  региона. Для `auth` он отличает временный отказ входа от окончательного.
- `secrets.put_credential(..., reset_auth=True)` может атомарно снять прежний окончательный
  отказ `auth` после точечной замены credentials; по умолчанию отказ сохраняется.

## [1.0.0a3] - 2026-10-16

Третий альфа-релиз: инструменты для интеграции с server-admins, стандартные форматы
credentials и сессий, управляемая приёмка импортированных аккаунтов и точечная проверка
секретов. Ревизия схемы — `0036`: перед обновлением примените `identity-hub migrate`.

### Added

- `await lease.session_revision(slot)` и опциональный
  `identity_hub.integrations.eazy.HubSessionStore`: eazy_sdk хранит значение сессии и cookies в
  зашифрованном слоте уже взятой аренды, с проверкой ревизии и fencing. Модель
  `EazySession[T]` задаёт форму такого слота.
- Конвертер `Cookies.dump/load.eazy()` и мост `BrowserSession.dump/load.eazy_state()` для
  `eazy_sdk.CookieState`, включая timezone-aware сроки и предупреждение о потере CHIPS
  `partition_key`.
- `Lease.active_credential()` и `LoginContext.active_credential()` выбирают первую по имени
  пригодную запись credentials, исключая истёкшие и ранее отклонённые. `Service`, `Pool`,
  `Lease`, `LoginContext` и `Authenticator` теперь сохраняют generic-типы схем credentials и
  сессии; `schema=` даёт типизированный доступ к именованным видам и слотам с рантайм-проверкой.
- Выборки по связям аккаунтов: `IdentityFilter` и аренда поддерживают `without_link`,
  `not_target_of=(role, from_service)` и `is_target_of=(role, from_service)`. Публичная
  PostgreSQL read-схема получила таблицу `hub.read.identity_links` без повышения версии.
- Точечная валидность credentials и сессий: карточки показывают последнюю успешную проверку
  или отказ, а `LoginContext.verify_credential`/`reject_credential` и
  `LoginFailure(credential=...)` атомарно отмечают конкретную пару. Миграция `0035` хранит
  HMAC-отпечатки значений и метаданные проверки.
- `imports.run(..., on_existing="merge")` накапливает новые пары credentials и сессии без
  изменения состояния аккаунта; дубликаты определяются по HMAC, активная сессия защищена
  режимом `merge_sessions="keep"`.
- Импорт пишет `identity.registered` для каждого созданного аккаунта перед сводным
  `identity.imported`; подписчики на регистрацию теперь одинаково видят одиночное,
  пакетное и импортированное создание.
- `AcceptPolicy`, `Service.default_accept` и `hub.workers.acceptance`: импорт может поставить
  новые аккаунты в durable-очередь проверки, активировать успешные, вывести окончательно
  отклонённые и повторить временные ошибки. Миграция `0034` хранит очередь и `retryable` auth.

- `IdentityHub(secret_storage="encrypted" | "plaintext")` и миграция `0033`: credentials и
  сессии можно хранить читаемым JSON; чтение поддерживает смешанную базу, остальные секреты
  остаются зашифрованными.
- `hub.doctor.convert_secrets()` и `identity-hub secrets convert --to plaintext|encrypted`
  переводят хранилище атомарными пачками без изменения ревизий; старт и `doctor` предупреждают
  об открытых строках, а `admin.secrets.converted` фиксирует число в аудите.
- `identity_hub.formats`: канонические модели cookie, браузерных/API-сессий, credentials и
  browser fingerprint; типизированные неймспейсы `dump`/`load` с JSON round-trip, RFC-векторы
  TOTP/HOTP и `Service.session_slots` для отдельной схемы каждого слота.
- Браузерные конвертеры `Cookies.dump/load` для Playwright, CDP/Puppeteer, Selenium,
  Chrome extensions, Crawlee и tough-cookie; `Lease.playwright_context()` и
  `Lease.selenium_apply()` применяют сессию без обязательных зависимостей от этих библиотек.
- HTTP-конвертеры cookie для `http.cookiejar`, aiohttp, `Set-Cookie` и Scrapy, включая строгую
  host-only политику; маскированный `ProxyUrl` формирует аргументы Playwright, httpx, requests
  и aiohttp через `lease.proxy.dump.*`.
- Netscape/curl и HAR, безопасное автоопределение JSON/Netscape/Cookie/base64 в
  `Cookies.load(...)` и Playwright/canonical JSON в `BrowserSession.load(...)`; pickle и Chrome
  Cookies SQLite явно отвергаются. Строки продавцов разбираются только по заданному шаблону.
- `BrowserFingerprint.load` принимает browserforge и fingerprint-suite, а `dump` формирует
  настройки Playwright, Camoufox, AdsPower, GoLogin и версионированные impersonation-цели для
  curl_cffi, tls-client, primp и rnet.
- `Service.session_auth_cookies` выводит срок `BrowserSession` из auth-cookie при любой записи;
  импорт принимает `BrowserSession` и `Cookies` напрямую, а `filterable_profile` поддерживает
  вложенные пути наподобие `fingerprint.browser`.
- `LoginFailure(code, retryable=, fault=, raw_status=)` и `LoginFailureCode`: адаптер входа
  сообщает безопасный машинный отказ, видимый в карточке, событии и durable operation.
- `Fault.until` для временных `limited` и `banned`; бан со сроком автоматически снимается
  обслуживанием, бессрочный бан остаётся sticky.
- `secrets.replace_credentials(..., reset_auth=True)` атомарно очищает старый код отказа в
  `no_session`/`session_invalid`, не отзывая сессию.

### Fixed

- `identity.login.failed` всегда содержит `code`, а пересчёт `logins.failed` использует прежнее
  поле `error` для старых событий без кода.
- Наблюдения и ошибки операций больше не выводят standing из терминального `deleted`; выйти
  можно только явным override с причиной.

### Changed

- Пробы `sync.refresh`/`refresh_many` идут через долговечные операции `probe:<region>`
  (`IMP-11`, `D-223`, миграция `0032`): claim фиксируется до вызова адаптера, итог и наблюдение
  применяются атомарно, поздний ответ отклоняется, а параллельная живая проба возвращает `busy`.
  Maintenance завершает истёкшие claim без повторного сетевого вызова.

## [1.0.0a2] - 2026-10-12

Второй альфа-релиз: доработки по итогам встраивания в приложение (очереди `N` и `C`). Ревизия
схемы — `0031`: перед обновлением примените `identity-hub migrate`.

### Added

- Админка: массовые операции (`C2.2b`). Ревизии пачки сверяются одним запросом
  (`identities.get_many`) вместо карточки на каждый аккаунт; массовая смена жизненного цикла в
  `ready` и `retired` идёт пакетной командой ядра одной транзакцией. Формат отчёта прежний.
- Админка: выключение прокси (`C1.4b`). В карточке и списке прокси — `enabled`, причина, автор и
  время выключения; фильтр `enabled` в `GET /proxies`; число выключенных в ёмкости групп;
  команды `POST /proxies/{id}/commands/disable` (с подтверждением) и `/commands/enable` для
  ролей operator и admin. `space.admin.proxy_overview(filters=ProxyFilters(enabled=...))`.
- CLI (`C6.2`): `identity-hub keygen [--key-id k1]` печатает мастер-ключ для
  `IDENTITY_HUB_KEK`; `identity-hub migrate` берёт адрес из
  `IDENTITY_HUB_MIGRATE_DATABASE_URL` раньше общего — для миграций в обход PgBouncer. Ошибка
  создания хаба без мастер-ключа называет команду и переменную окружения.
- Режим миграций при старте (`C6.1`): `IdentityHub(..., migrate="check" | "auto" | "off")`.
  `"check"` (по умолчанию) — прежняя сверка ревизии; `"auto"` — `hub.start()` сам применяет
  миграции под блокировкой миграции; `"off"` — без сверки.
- Хук импорта внутри транзакции пачки (`C5.1`): `imports.run(..., on_batch=hook)` и
  `run_files`. `hook(session, created)` вызывается перед фиксацией пачки; строки приложения,
  записанные через `session`, фиксируются вместе с аккаунтами, исключение хука откатывает
  пачку и кладёт её записи в `report.failed`. `on_batch_committed` работает как раньше.
- Руководство: состав `data` каждого типа события — таблица в `docs/guide/10-events.md`
  (`C4.3`). Тесты сверяют её с событиями, которые пишет библиотека: новый ключ без правки
  документации роняет прогон.
- Параметр `start="now"` у `hub.events.subscribe` и `subscribe_batch` (`C4.2`): новый
  подписчик начинает с текущего момента, а не с начала хранимого журнала. У подписчика с
  существующим курсором параметр ничего не меняет.
- `hub.events.subscribe_batch(name, handler, types=, space=, service=, max_attempts=)` —
  подписка, которая отдаёт события пачкой (`C4.1`). При сбое обработчика пачка делится
  пополам до одного события; сбойное событие после `max_attempts` неудач пропускается с
  записью `dispatcher.event.skipped`, как у `subscribe`. Фильтры `space` и `service` получила
  и `subscribe`.
- `identities.get_many(ids)` → `{id: Identity}` одним запросом, до 1000 аккаунтов (`C3.5`):
  состояния пачки без read-схемы, одинаково на PostgreSQL и `MemoryStore`. В руководстве по
  тестированию описано, что `hub.read.*` работает только с PostgreSQL.
- Карточка аккаунта: у окна квоты появился `limit` — лимит из правила операции сервиса рядом
  с расходом `used` (`C3.4`). `None` — правила с таким окном в описании сервиса нет.
- `identities.tags(service=None, limit=1000)` → список `TagCount` (`tag`, `count`): теги
  пространства с числом аккаунтов, по убыванию числа (`C3.3`).
- Пакетные команды аккаунтов (`C2.1`, `C2.2a`): `identities.activate_many`, `retire_many`,
  `restore_standing_many`, `override_many`, `delete_many` → `BatchResult`. Пачка до 1000 аккаунтов идёт одной
  транзакцией (под `space.using(session)` — в транзакции приложения); событие и ревизия — на
  каждый аккаунт; отказ одного не отменяет остальные, `atomic=True` отменяет всю пачку.
- `proxies.unbind(identity_id, reason=, actor=)` — снять привязку аккаунта к прокси, и
  `proxies.rebind_many({identity_id: proxy_id}, reason=, actor=, atomic=)` → `BatchResult` с
  отказами по аккаунтам: нет места, прокси не `alive` или выключен (`C1.5`). Событие
  `proxy.binding.changed` — на каждый аккаунт.
- Выключение прокси оператором (`C1.4a`, `D-224`, миграция `0025`): `proxies.disable(proxy_id,
  reason=, actor=, unbind=)`, `proxies.enable(proxy_id, actor=)`, `proxies.set_enabled_many(ids,
  enabled, actor=, reason=)`, фильтр `proxies.list(enabled=)`. Флаг `enabled` независим от
  здоровья: выдаётся только включённый и живой прокси, автоматика выключенный не трогает,
  статус при включении сохраняется. Привязанные аккаунты остаются привязанными и не выдаются
  при любой `on_proxy_down`; `unbind=True` отвязывает их. Поля `enabled`, `disabled_reason`,
  `disabled_by`, `disabled_at` — в `Proxy` и `hub.read.proxies`; события `proxy.disabled` и
  `proxy.enabled`. `hub.start()` требует ревизию схемы `0025`.
- `proxies.update(proxy_id, scheme=, host=, port=, username=, password=, actor=)` — смена адреса
  прокси без удаления (`C1.3`): привязки, статус, счётчики и группа сохраняются, отпечаток
  пересчитывается, занятый адрес — `AlreadyExists`. Событие `proxy.updated` несёт прежний адрес.
- Пакетные команды прокси (`C1.2`): `proxies.delete_many(ids, actor=, unbind=, atomic=)` →
  `ProxyDeleteManyResult` (`applied`, `rejected`, `unbound`), `proxies.override_many({id: статус},
  reason=, actor=, pin_for=, atomic=)` → `BatchResult`, `proxies.report_many({id: True | False |
  вес}, actor=)` → статусы после отчёта. Удаление и смена статуса идут одной транзакцией (под
  `space.using(session)` — в транзакции приложения); события те же, что у одиночных команд.
- `proxies.create_many` принимает структурные записи `ProxyCreate` (адрес по частям, свой `id`,
  своя ёмкость) вперемешку с URL и возвращает `result.items` — исход каждой записи в порядке
  входа (`ProxyCreated`: `index`, `id`, `created`) (`C1.1`). Вставка и чтение идут пачкой: число
  запросов не зависит от размера, потолок — 1000 записей. Первый параметр переименован из
  `urls` в `items`.
- Пакетный контракт (`C0.2`, `D-224`): `BatchResult` (`applied`, `rejected`) и `BatchRejection`
  (`key`, `code`, `message`) — общий результат команд над множеством сущностей. Пачка идёт одной
  транзакцией (под `space.using(session)` — в транзакции приложения), ключи блокируются по
  возрастанию, потолок — 1000. По умолчанию отказ одной сущности откатывает только её точку
  сохранения; `atomic=True` отменяет всю пачку. Команды на этом контракте появляются в
  следующих изменениях.
- Read-схема: `hub.read.proxy_bindings` (`identity_id`, `proxy_id`, `space_id`, `bound_at`) —
  sticky-привязки аккаунт ↔ прокси для join со списком аккаунтов (`C3.1`). Версия read-схемы
  не меняется.
- GCRA-троттлинг (`N4.1`): `Service(throttles={"api": Throttle(...)})` и
  `await lease.throttle(name, wait=...)`; эксклюзивный держатель считает без запроса на вызов,
  а миграция `0031` сохраняет TAT между арендами.
- Надёжность троттлинга (`N4.2`): после падения держателя TAT восстанавливается консервативной
  верхней границей; `SHARED`-аренды используют один атомарный GCRA-счётчик в БД на вызов.
- Приоритет аренды (`N3.2a`): `pools.define(priority=)` и разовый `pool.lease(priority=)`;
  более приоритетный запрос атомарно помечает одну низкоприоритетную аренду, а держатель получает
  `lease.yield_requested` через `renew()`/heartbeat. Миграция `0029` хранит приоритет и запрос.
- Кооперативная уступка (`N3.2b`): `on_yield_requested`, причина истории `yielded` и опциональный
  `pools.define(yield_grace=)` с принудительной уступкой и короткой приоритетной бронью. Миграция
  `0030` хранит бронь на identity.
- Резерв ёмкости пула (`N3.1`, задача 2 из `ISSUES-INTEGRATION.md`):
  `pools.define(reserve=, reserve_strict=)`, разовый `pool.lease(keep_free=)`, атомарная выборка
  `N + 1` кандидатов и `LeaseUnavailable(reason="reserve")`. `pool.capacity_detail()` возвращает
  точные `free`, `reserved` и `available`; `SHARED` резерв не поддерживает.
- Атомарные массовые изменения (`N2.3`, задача 7 из `ISSUES-INTEGRATION.md`):
  `identities.update_many()` меняет теги, метки и lifecycle по `IdentityFilter` или списку UUID,
  ограничивает охват через `limit`, блокирует строки в порядке id и откатывает всю пачку при
  любой ошибке. Админские bulk-команды lifecycle/тегов используют этот метод.
- Команды состояния и публичные наблюдения (`N2.2`, задача 7 из `ISSUES-INTEGRATION.md`):
  `identities.ban()`, `freeze()` и `cool_down()` дают именованные операции поверх существующей
  машины регионов; `identities.observe()` принимает экспортируемый из корня `Observation` и
  проводит внешние факты через те же правила stale/pin/sticky/confirmation, что операции и пробы.
- Ручное продление аренды (`N2.1`, задача 7 из `ISSUES-INTEGRATION.md`): `await lease.renew()`
  продлевает аренду из `pool.acquire()`, возвращает новый `expires_at`, соблюдает `max_hold` и
  `stats_flush`, а при потере бросает `LeaseLost` с причиной. В управляемой аренде работает как
  внеочередной heartbeat.
- Стабильная стоимость выборки с квотами (`N1.3b`): отдельный `pick_order_at` сохраняет смысл
  публичного `last_leased_at`, а ограниченный перенос исчерпанной головы LRU не даёт десяткам
  тысяч исчерпанных аккаунтов замедлять `require_quota`. Миграция `0028` переводит индекс
  `ix_ih_identities_pick` на новый порядок.
- Учёт квот при выборе аккаунта (`N1.3`, задача 5 из `ISSUES-INTEGRATION.md`):
  `pool.lease(for_operation=..., require_quota=True)` и то же у `pool.acquire()` не выдают аккаунты
  с исчерпанным окном квоты операции. Если мешает только квота — `LeaseUnavailable` с
  `reason="quota"` и `retry_after` до ближайшего открытия окна. По умолчанию поведение прежнее.
- Потолок удержания аренды (`N1.2`, задача 4 из `ISSUES-INTEGRATION.md`): `pools.define(max_hold=)`,
  `pool.lease(max_hold=)`, `pool.acquire(max_hold=)` и `lease.hold_deadline`. Продление не ставит
  срок позже дедлайна; держатель получает `LeaseLost` с причиной `max_hold`, в истории —
  `LeaseEndReason.MAX_HOLD`. Дедлайн есть в списке живых аренд и read-схеме (версия 4). Миграция
  `0027` добавляет `hold_deadline` в `ih_leases` и `ih_lease_history`.
- Назначение аренды (`N1.1`, задача 6 из `ISSUES-INTEGRATION.md`): `pool.lease(purpose=, ref=)`,
  `pool.acquire(purpose=, ref=)` и значение по умолчанию `pools.define(purpose=)`. Поля видны как
  `lease.purpose` и `lease.ref`, в истории, событиях `lease.*`, read-схеме (версия 3) и админке;
  `lease_dashboard(group_by="purpose")`. Миграция `0026` добавляет колонки в `ih_leases` и
  `ih_lease_history`.
- Причина отказа и причина потери аренды (`N0.1`, задачи 1, 4, 5 из `ISSUES-INTEGRATION.md`):
  `LeaseUnavailable.reason` — `busy`, `no_candidates` или `no_proxy` (`LeaseUnavailableReason`);
  держатель, чья аренда истекла до heartbeat, получает `LeaseExpired` с причиной `expired`, а не
  `LeaseRevoked`. Контракт хранилища: `StoreTx.extend_lease` и `Store.renew_leases` возвращают
  `LeaseRenewal(expires_at, end_reason)` вместо `datetime | None`.

### Changed

- Теги принимают буквы и цифры любого письма, в том числе кириллицу, и знаки `_ . : -`
  (`C3.2`); раньше — только латиница. Длина — до 64 символов, регистр значим. Теги приводятся к
  форме Unicode NFC при записи, в фильтрах поиска и в отборе пула. Прежние теги остаются
  допустимыми.

### Fixed

- Команды прокси под `space.using(session)` (`C0.1`): `proxies.create`, `ensure`, `create_many`,
  `replace_credentials` и `move` возвращают строку, прочитанную в транзакции записи. Раньше
  результат читался отдельной транзакцией: `create` до фиксации падал с `NotFound`, `move`
  возвращал прежнюю группу.

## [1.0.0a1] - 2026-10-12

Первый публичный альфа-релиз. API может меняться между альфа-версиями. Изменения ниже
описаны относительно внутреннего среза от 2026-09-30.

Исправлены 118 из 125 находок предрелизного ревью; что чем закреплено — раздел «Статус
исправлений» в `docs/review/PRE-RELEASE-REVIEW.md`, оставшиеся 7 описаны в
[ограничениях](docs/guide/limitations.md#известные-дефекты).

### Added

- Очередь операций провайдера (`IMP-11`, `D-220`, миграция `0024`): машина состояний и
  `RetryPolicy` в `identity_hub.domain.provider_operations`; Store `enqueue_provider_operation`,
  `claim_provider_operations`, `apply_provider_operation`, `recover_provider_operations`,
  `cancel_provider_operation`. Гарантия — at-least-once попытка. `hub.start()` требует ревизию
  схемы `0024`.
- Режимы записи сессии (`IMP-10`, `D-219`): `lease.save_session(..., mode=)` и
  `secrets.replace_session(..., mode=)` — `in_place` (по умолчанию) или `replace` (новая запись,
  прежняя в истории); `secrets.revoke_session` — отзыв без замены. Вход сохраняет сессию в режиме
  `replace`. События `session.saved` и `identity.session.updated` несут `mode`, `session_id`,
  `replaced_id`, `session_revision` — без данных сессии.
- `CredentialInput` и `credential_records` у `IdentityCreate`, `ImportRecord` (в том числе
  отложенного импорта) и `make_identity`; `AccessCard.credential_records` — все записи без
  секретов (`IMP-09`, `D-217`).
- `lease.credential(kind, name)`, `lease.active_credentials()`, `ctx.credential(kind, name)` в
  контекстах входа и проб, `SecretRef.credential(kind, name)` для раскрытия с аудитом
  (`IMP-09`, `D-216`). `lease.credentials()` остаётся доступом к записи `default` и, как и
  `credential()`, не отдаёт выключенную, отозванную или истёкшую запись.
- Команды нескольких credentials (`IMP-09`, `D-215`): `space.secrets.put_credential`,
  `credentials` (метаданные без секрета, `Credential` с `expired` по времени),
  `disable_credential`, `enable_credential`, `revoke_credential`; `revoked` — конечное состояние.
- `idempotency_key` у `secrets.replace_credentials` и `secrets.replace_session`: секрет входит в
  отпечаток команды только HMAC-тегом ключом отпечатков, после ротации повтор сверяется прежним
  ключом (`IMP-04`, `D-208`, миграция `0019`). `hub.equivalence_tag(value)` — HMAC-тег значения
  для сравнения чувствительных данных без их хранения.
- Кольцо ключей отпечатков (`IMP-04`, `D-207`): HMAC-SHA-256 отдельными ключами, не KEK.
  `StaticSecretsProvider(fingerprint_keys=, fingerprint_active=)`, переменная
  `IDENTITY_HUB_FINGERPRINT_KEYS`, `FileSecretsProvider(fingerprint_path=)`; без них ключи
  выводятся из KEK через HKDF. `hub.doctor.rekey_fingerprints()` и
  `identity-hub doctor rekey-fingerprints` пересчитывают отпечатки прокси.
- `expected_revision` у команд изменения аккаунта (`space.identities`, `space.secrets`,
  `space.links`, `space.verifications`): устаревшая ревизия — `RevisionConflict` без изменений,
  в том числе для параллельной команды в другой сессии (`IMP-07`, `D-206`). Руководство —
  [«Аккаунты»](docs/guide/03-accounts.md#параллельные-правки-expected_revision).
- Раздел «Что входит в публичный контракт» и таблица значений по умолчанию в
  [«Карте API»](docs/guide/api.md) (тест сверяет таблицу с кодом); краткий раздел README на
  английском: назначение, установка, статус альфа, язык документации.
- `SecretValue`: секрет со скрытым `repr`/`str`, без JSON и pickle; scrubber событий его отвергает.
- Ресурсные неймспейсы пространства (`space.identities`, `space.imports`, `space.secrets`,
  `space.proxies`, `space.pools`, `space.auth`, `space.sync`, `space.links`, `space.data`,
  `space.verifications`, `space.admin`, `space.analytics`, `space.maintenance`) с единой
  конвенцией глаголов; карта — [«Карта API»](docs/guide/api.md).
- `LoginOutcome` (`StrEnum`, значения прежних строк), `LoginReport`, `ReconcileReport` в корне пакета.
- `hub.read`: публичная read-схема на SQLAlchemy Core (`identities`, `leases`, `lease_history`,
  `region_states`, `events`, `proxies`) без секретов для join с таблицами приложения и `among=`;
  версия `READ_SCHEMA_VERSION`.
- Руководство на новом API и страница [«Карта API»](docs/guide/api.md): точка входа, неймспейсы,
  типовые операции по сущностям, изменение состояний и лимиты.
- `Identity`, `IdentityCreate`, `IdentityFilter`, `Page`, `CreateManyResult`, `SecretRef`, `Proxy`.
- Стабильные коды ошибок `IdentityHubError.code` и безопасный `context`; функции `http_status()`
  и `exit_code()`; новые типы `RevisionConflict`, `IdempotencyConflict`, `LeaseOwnershipLost`,
  `LeaseRevoked`, `LeaseExpired`, `DatabaseBusy`, `SchemaIncompatible`,
  `SecretConfigurationError`. CLI печатает `error[<code>]` и возвращает код выхода по таблице.

- `IdentityHub(redact_refs_in_events=True)`: `external_ref` и `labels` не попадают в события и
  вебхуки. `LeaseLogPolicy.max_field_chars`, `max_entry_bytes`, `buffer_ttl`.
- `await hub.aclose()` и `async with hub:` — штатное завершение: запись накопленных метрик и
  потерь аренд, закрытие HTTP-клиента Telegram, созданного хабом. `hub.flush_metrics()` — запись
  телеметрии операций в процессе без dispatcher.
- `identity-hub rollups --rebuild --force` — перестроить диапазон старше срока хранения событий.
- `identity-hub doctor renormalize --service <имя>` — пересчёт `normalized_ref` из командной строки.
- `verifications.review(..., "reset_attempts")` — обнулить счётчик попыток фактора.
- `imports.run(..., max_identities=3)` — ёмкость прокси, создаваемых импортом.
- `space.proxies.replace_credentials()`, `move()`, `delete(unbind=)`; события `proxy.updated`
  и `proxy.deleted`.
- `space.proxies.recheck_group(group, checker, actor=...)`; `ProxyHealthPolicy.jitter`,
  `check_timeout`, `check_concurrency`; событие `proxy.checker.failed`.
- `Service(probe_timeout=...)` (по умолчанию 60 с) и `ReconcileReport.skipped_unavailable`.
- `Service(login_timeout=...)` (по умолчанию 120 с) и `space.maintenance.expire_logins()`:
  `logging_in` без живой аренды возвращается в `no_session`.
- Пауза канала уведомлений после ответа 429 (`ih_notification_channels.paused_until`,
  миграция `0012`).
- `WebhookPolicy.concurrency` (по умолчанию 8) — число endpoint'ов, обслуживаемых одновременно.
- `hub.events.subscribe(..., max_attempts=5)` и журнальное событие `dispatcher.event.skipped`.
- `Clock.sleep()` и `Clock.idle()`: ожидание аренды, heartbeat и опрос диспетчера идут по часам
  хаба. Под `FakeClock` `wait=` истекает, а `advance()` будит heartbeat активных аренд.
- `hub.doctor.inactive_keys()` и поля `RotationReport.remaining`, `unreadable`,
  `unreadable_total`, `complete`.
- `FileSecretsProvider.reload()` — перечитать файл мастер-ключей без перезапуска процесса.
- Событие `proxy.secret.revealed` (аудит `space.proxies.url`).
- `WebhookPolicy.proxy` — явный исходящий прокси доставки вебхуков; ошибка доставки
  `ForbiddenTarget`, если получатель резолвится в приватный или служебный адрес.
- `StorageError` (код `storage_error`): ошибка хранилища без SQL и параметров запроса;
  `DatabaseBusy.sqlstate`.
- `Operation.previous_outcome` — исход прошлой попытки с тем же `key`
  (`"succeeded"`, `"failed"` или `None`).

### Changed

- Вход идёт через очередь операций провайдера (`IMP-11`, `D-222`): claim коммитится до вызова
  `Authenticator`, итог — одной транзакцией с проверкой claim и fence; поздний ответ зависшего
  воркера ничего не пишет. `ctx.attempt_id` — ключ идемпотентности попытки,
  `LoginReport.operations` — операции попыток. Store: `claim_provider_operations(operation_ids=)`.
- Сессии хранят историю (`IMP-10`, `D-218`, миграция `0023`): у записи есть `id` и ревизия, в
  слоте одна не отозванная запись. `SessionStatus`: `created`, `active`, `invalidated`,
  `revoked` (`VALID`/`INVALID` — псевдонимы `ACTIVE`/`INVALIDATED`, `EXPIRED` удалён; прежние
  строки переведены миграцией). Store: `put_session(..., mode="in_place"|"replace")` возвращает
  `SessionWrite` или `None`, `revoke_session`, `session_history`. `hub.start()` требует ревизию
  схемы `0023`.
- `ih_credentials` хранит несколько записей на аккаунт (`IMP-09`, `D-214`, миграция `0022`): вид
  (`kind`), имя (`name`), открытая часть, жизненный цикл, срок и ревизия; прежняя запись стала
  `default`/`default` без перешифрования. `Service.credential_kinds` объявляет виды кроме `default`
  (`credential_schema`, `credential_key`); Store: `put_credential`, `get_credential`,
  `list_credentials`; `credential_associated_data` в `identity_hub.crypto`. `hub.start()` требует
  ревизию схемы `0022`.
- Семантика renew/release/revoke (`IMP-06`, `D-213`): heartbeat не укорачивает срок
  (`GREATEST`); `release()` отозванной аренды бросает `LeaseRevoked`, освобождение после
  естественного истечения закрывает историю как `expired`; `pools.revoke()` сразу будит аренду
  этого же процесса. Store: `release_lease` возвращает исход (`released`/`expired`/`closed`/
  `revoked`) вместо `bool` — собственные реализации Store нужно обновить.
- `LeaseLost.body_completed`: потеря аренды после успешного тела `async with pool.lease()`
  (`R1-16`).
- Heartbeat аренд процесса продлевается пачкой: одновременные продления уходят одним
  `UPDATE ... WHERE token = ANY(...)` (`IMP-02`, `D-211`, Store `renew_leases`). Отзыв или потеря
  касается только своей аренды. Замер: 272 продления/с поштучно, 21 тыс./с пачками по 100,
  58 тыс./с по 500.
- Heartbeat эксклюзивной аренды — HOT-обновление (`IMP-02`, `D-210`): миграция `0021` удаляет
  индексы `ix_ih_leases_expires_at` и `ix_ih_lease_history_open`, у `ih_leases` — `fillfactor = 70`.
  История аренды получает время heartbeat и счётчики раз в `LeaseTiming.stats_flush` (по
  умолчанию 5 мин, `pools.define(stats_flush=)`) и при освобождении; список живых аренд берёт
  heartbeat из строки аренды. Store: `extend_lease(..., flush=)`.
- Выборка аренды — по времени последнего захвата в строке аккаунта (`last_leased_at`, миграция
  `0020`) и индексу в том же порядке (`IMP-01`, `D-209`): занятые аккаунты не перебираются, ротация
  равномерная и для разделяемых аренд. Раньше порядок шёл по строке живой аренды и после
  освобождения терялся. `hub.start()` требует ревизию схемы `0020`.
- `Identity.revision`, `IdentityCard.revision` и `hub.read.identities.c.revision` — ревизия
  агрегата: растёт на 1 за команду, изменившую аккаунт, а не на каждое событие (`IMP-07`,
  `D-205`). Аренда, операции, прокси и раскрытие секрета её больше не меняют. Миграция `0017`
  переносит прежние значения (`GREATEST(event_seq, 1)`), `READ_SCHEMA_VERSION` — 2 (`R2-D23`).
  `hub.start()` требует ревизию схемы `0017`.
- В событии — поле `revision` (ревизия аккаунта после команды): `Event.revision`, тело вебхука,
  журнал админки, колонка `hub.read.events.c.revision`. `StoreTx.lock_identity_revision` при
  расхождении бросает `RevisionConflict` (наследник `ConcurrentModification`); `doctor`
  проверяет ревизию по последнему событию.

- `ProbeContext.external_ref`; `LoginContext.session(slot)` — прежняя сессия при повторном входе,
  в том числе признанная недействительной. `FileImporter.read` может быть async-генератором,
  обычной функцией или `async def`, возвращающими список. `imports.run_files(base_dir=,
  max_bytes=)`: путь вне каталога и файл больше лимита попадают в `failed`. Примеры и руководство
  типизируют `ctx: LoginContext` / `ctx: ProbeContext` и обходятся без заглушек.
- Адаптеры сервиса проверяются при объявлении `Service`: метод на месте, `async def`, у
  `FileImporter.read` — async-генератор; сообщение называет адаптер и нужную сигнатуру.
  `Authenticator` требует только `login` (`refresh` — необязательный `SessionRefresher`);
  `probes` — любое подмножество `auth`/`standing`/`verification` (`AuthProbe`, `StandingProbe`,
  `VerificationProbe`). `Service(authenticator=login_fn)` и
  `Service(error_classifier={TimeoutError: Fault(...)})`; классификатор получает вид операции,
  если `classify` принимает `kind`. Протокол `EventConsumer` удалён: `subscribe` принимает
  `Callable[[Event], Awaitable[None]]`.
- **Несовместимо:** `actor` — обязательный именованный параметр во всех методах неймспейсов,
  которые записывают, кто выполнил действие: `identities.create/ensure/create_many/update/delete`,
  работа с тегами, профилем, атрибутами, метками и заметкой, `links.add/remove`,
  `imports.run/run_files/stage`, `proxies.report_failure`, `verifications.requirements.add/resolve`,
  `auth.answer_challenge`. Молчаливых `"system"`, `"platform"`, `"worker"` больше нет.
- **Несовместимо:** `sync.refresh` возвращает `RefreshResult` (`outcomes` — исход по региону),
  `proxies.recheck_due` и `proxies.recheck_group` — `RecheckReport` (`statuses` — новый статус
  каждого прокси).
- **Несовместимо:** `IdentityCreate.auth` вместо `auth_state` — как в `Identity` и `IdentityFilter`.
- `LeaseUnavailable` отображается в HTTP 503 (временная недоступность) вместо 404; необязательный
  `retry_after` попадает в `context`.
- `proxies.create_many(on_conflict=...)` принимает `OnConflict`; `imports.run_files` — явные
  параметры, как у `imports.run`, вместо `**options`; `among` в пулах типизирован:
  `Select | Iterable[UUID] | Callable[[Identity], bool]`.
- `space.webhooks` и `space.notifications` — неймспейсы, как остальные: один объект на пространство.
- **Несовместимо:** `hub.space(slug)` больше не создаёт пространство. Если его нет, первая
  операция даёт `NotFound` — опечатка в slug не превращается в пустое пространство. Создание —
  `hub.spaces.create(slug, title)` (уже есть — `AlreadyExists`), `hub.spaces.ensure(slug, title)`
  или `hub.space(slug, title, create=True)`; поиск — `hub.spaces.get(slug)`.
- CI проверяет, что тесты вызывают каждый метод контракта `Store` на `MemoryStore` и PostgreSQL
  (`IH_STORE_COVERAGE=1` для полного прогона).
- `StoreConformanceSuite` проверяет изоляцию пространств, учёт живой аренды при выборке, отзыв
  аренды и fencing, атомарность квот, полный откат транзакции, курсор поиска и доставку только
  внешних событий с соблюдением `limit`. Контракт `Store` объявлен внутренним и нестабильным до
  1.0 (руководство, раздел «Свой адаптер хранилища»).
- Тестовый инструментарий: `TestingModel` (модели сервиса из `make_service` по умолчанию)
  отвергает неизвестные поля; `make_identity(authenticated=False, session=...)` —
  `ValidationFailed`. `pool.lease(among=...)` принимает предикат от `Identity`.
- Поиск аккаунтов: строки сортируются по кодам символов (`COLLATE "C"`), а не по локали базы;
  поле профиля (`profile:<key>`) сортируется как текст на обоих хранилищах; строка запроса
  длиннее 1000 символов или с более чем 50 условиями — `ValidationFailed`.
- `hub.start()` принимает схему любой ревизии из `SCHEMA_COMPATIBLE` (сейчас `0014`–`0016`), а не
  только последней: новый код можно выкатить до `migrate`, обновление идёт без простоя.
  Сообщение `SchemaIncompatible` говорит, что делать: `identity-hub migrate` или обновить пакет.
- `migrate`: каждая ревизия применяется отдельной транзакцией (сбой не откатывает предыдущие),
  блокировка от параллельного запуска держится на сессии — запускайте миграции через прямое
  подключение, не через PgBouncer в режиме транзакций. Имя `db_schema` проверяется как
  идентификатор (`ValidationFailed`). Миграция `0016` пересчитывает `ih_proxies.bound_count`
  из привязок.
- Миграция `0015` и чистка по срокам хранения. Обслуживание теперь удаляет квитанции записи
  метрик, закрытые вопросы платформы, часовые и суточные корзины аналитики — новые поля
  `Retention.metric_batches` (7 дней), `closed_challenges` (30 дней), `rollup_hours` (90 дней),
  `rollup_days` (730 дней). После обновления первое суточное обслуживание удалит часовые корзины
  старше 90 дней и суточные старше двух лет: если они нужны дольше, задайте сроки явно.
  Удаление идёт пачками по `MaintenanceSchedule.cleanup_batch_size` строк в отдельных
  транзакциях. Вместе с событием удаляются его доставки вебхуков.
  `Store.cleanup_maintenance` получил параметр `batch_size`.
- Миграция `0014`. Доставки вебхуков отключённого endpoint'а получают статус `paused`
  (`DeliveryStatus.PAUSED`) и возвращаются в `pending` при включении endpoint'а или `retry`.
  Добавлены внешние ключи `ih_notifications.channel_id` и `ih_verifications.via_identity_id`,
  ограничения на числа прокси (`port` 1–65535, `max_identities >= 1`, `bound_count >= 0`) и индексы
  под внешние ключи. Прокси с портом вне диапазона остановит миграцию — исправьте порт заранее.
  URL прокси с портом 0 отклоняется с `ValidationFailed`.
- Ключ операции `lease.operation(kind, key=...)` действует в пределах пространства, а не всей
  базы (миграция `0009`). Повтор после неуспешной попытки — новая попытка со списанием квоты
  (`duplicate=False`, `previous_outcome="failed"`); после успешной — `duplicate=True`. Тот же
  ключ с другим видом операции — `IdempotencyConflict`. Запись ключа переживает удаление
  аккаунта и хранится `Retention.operation_keys` с момента последней попытки.
- В `last_error` истории аренды и в `data.error` событий `lease.*` сохраняется только имя типа
  исключения, а не его текст. `raw_status`, `code`, `hint` и причины команд обрезаются и очищаются
  от URL с учётными данными, query-строк и `Bearer …`.
- `scrub` событий сравнивает главное слово имени поля (`tokens_used`, `password_changed_at` больше
  не вырезаются; `api_key`, `authorization`, `jwt`, `otp`, `passphrase`, `proxy` — вырезаются),
  проверяет строки в списках и заменяет объект неизвестного типа его именем. Те же правила и лимит
  размера действуют для полей `extra` в `ih_lease_logs`.
- `MemoryStore()` без `clock` принимает часы хаба, хаб без `clock` — часы хранилища; разные
  часы — `ValidationFailed`. Свой `Clock` должен реализовать `sleep()` и `idle()`.
- `space.identities.delete()` при живой аренде бросает `ValidationFailed`; `revoke=True` отзывает
  аренду и закрывает её историю в той же транзакции.
- `lease.expired` от обслуживания несёт одинаковые поля на обоих хранилищах: `pool`, `holder`,
  `fencing`, `expired_at`.
- `lease.release(reason=...)` принимает только значения `LeaseEndReason`; другая строка —
  `ValidationFailed` до остановки heartbeat. После `release()` `lease.check()` бросает `LeaseLost`,
  даже если запись об освобождении не прошла.
- `proxy.pool.exhausted` пишется один раз на вызов `acquire` и не чаще раза в минуту на пул в
  процессе.
- `hub.doctor.rotate_key()` проходит все наборы до конца за один вызов (`limit` — размер пачки)
  и переоборачивает незавершённые фоновые импорты. CLI `rotate-key` печатает остаток и
  нечитаемые строки и возвращает 1, если под прежним ключом что-то осталось; `doctor`
  сообщает о строках под неактивным ключом.
- CLI: `rollups --rebuild`, `rollups --purge-minutes` и `snapshots --purge` требуют `--yes`;
  без него — код 2 без подключения к базе. Сбой фабрики и непредвиденная ошибка команды —
  код 1 и `error[factory_failed]` / `error[internal]` с именем типа исключения (раньше
  `ValueError`/`TypeError` печатались текстом как ошибка аргументов с кодом 2). `migrate`
  предупреждает о пароле в `--url`.
- Rollups: `rebuild` диапазона старше `Retention.events` — `ValidationFailed` без `force=True`
  (в CLI — `--force`); телеметрию (`telemetry.*`) перестройка больше не удаляет. Буфер метрик
  ограничен 10 000 ключей: при переполнении отбрасываются самые старые минуты. Контракт `Store`:
  новый `event_rollup_rows(space_id, bucket_size, start, end)`.
- `Override`: ключ региона проверяется — для `standing`, `availability`, `lifecycle` он пуст,
  для `auth` по умолчанию `"default"`, для `verification` — объявленный фактор; иначе
  `ValidationFailed`. `key` может быть `None`.
- Верификации: `approve` в режиме `MANUAL` — только из `under_review`; снятие `verified` по
  наблюдению требует двух наблюдений подряд; фактор с вышедшим сроком действия не даёт допуска
  до прогона обслуживания. Контракт `Store`: новый `expired_factors(identity_id)`.
- Импорт: несуществующая связь и переполненный прокси отклоняют только свою запись; фоновый
  `update_session` учитывает `verify_sessions` и для существующих аккаунтов (`auth → no_session`);
  `identity.imported` пишется и для пачки из одних обновлений; `run_files` кладёт ошибку файла
  или импортёра в `failed`; причина `ValidationFailed` схемы называет поля.
- Контракт `Store`: новые `add_proxy_error`, `proxy_by_fingerprint`, `set_proxy_secret`,
  `delete_proxy`.
- Прокси: `dead` автоматически перепроверяется раз в `max_backoff`; `recheck_due` проверяет
  параллельно; закрепление (`pin_for`) защищает от плановых перепроверок, перехода в `dead` и
  таймера региона. Контракт `Store`: `due_proxies(limit, pool=)` отдаёт и `dead`, без
  закреплённых.
- Таймеры обслуживания берут только состояния с переходом по истечении (`limited`, `paused`,
  `cooling`); `until` у `frozen`, `banned` и `quarantined` — справочный. `MemoryStore` больше не
  выдаёт в аренду `quarantined` с истёкшим `until`.
- `sync.refresh_many` сверяет только `ready`-аккаунты, очередь идёт по времени последней
  попытки (колонка `ih_identities.probe_attempted_at`, миграция `0013`); недоступные аккаунты —
  в `skipped_unavailable`, без расхода `limit`. `ProbeResult` отклоняет время без таймзоны.
- Контракт `Store`: новый `mark_probe_attempts(ids)`; `stale_identities` отдаёт только `ready`.
- Вход: `auth.login` занятого аккаунта сразу бросает `LeaseUnavailable` (раньше ждал TTL);
  `logging_in → session_invalid` — допустимый переход; ответ на challenge стирается при его
  закрытии; override или команда из `challenge`/`logging_in` закрывает открытый challenge.
- Контракт `Store`: новый `stuck_logins(limit)`; `resolve_challenge` стирает шифртекст ответа.
- Уведомления: ответ 429 не увеличивает номер попытки; дайджест отправляется частями до 4096
  символов, одиночное сообщение обрезается с «…»; шаблон с вложенным полем в формате
  отклоняется; `update_telegram_channel(thread_id=None)` сбрасывает тему; `rules()` отсортированы
  по имени.
- Контракт `Store`: `finish_notification(..., pause_channel=)`.
- `WebhookPolicy`: `timeout` обязан быть меньше `claim_for`. Pump-ы диспетчера (вебхуки,
  уведомления, импорт, обслуживание) выполняются одновременно.
- Контракт `Store`: новый `release_webhook_deliveries(claims, retry_after=)`.
- Контракт `Store`: обработчик `process_events` может вернуть число обработанных событий —
  курсор встаёт за последним из них.
- Контракт `Store`: `rotate_key(envelope, table=, limit=, after=)` → `RotationBatch`,
  новый `inactive_key_usage(active)`.
- Мастер-ключи: `key_id` — `[A-Za-z0-9_.-]{1,64}`; ключ из одинаковых байтов в
  `IDENTITY_HUB_KEK` и файле отклоняется; BOM игнорируется; `keys()` провайдера — отображение
  только для чтения; провайдер нельзя сериализовать `pickle`.
- Публичный контракт `IdentityHub` зафиксирован ([карта API](docs/guide/api.md#контракт-хаба)):
  `store`, `envelope`, `import_runner`, `metric_rollups`, `rollups`, `state_snapshots`,
  `webhook_dispatcher`, `notification_dispatcher`, `metrics_reporter` стали приватными. Добавлены
  `hub.sessionmaker` и `hub.webhook_policy`.
- `Lease.proxy` возвращает `SecretValue`; строка URL — `lease.proxy.reveal()`. `LoginContext.proxy_url`
  и `ProbeContext.proxy_url` остаются строкой.
- `space.proxies.url(proxy_id, *, actor, reason)` и `space.secrets.reveal(..., actor, reason)`:
  автор и причина обязательны и непусты.
- `lease.check()`, `credentials()`, `session()`, `save_session()` и `lease.proxy` после освобождения
  аренды бросают `LeaseLost`; чтение секретов сверяет fencing и замечает отзыв до heartbeat.
- `repr` `ImportRecord`, `ParsedProxy` и `LeaseRow` не содержит credentials, сессий, URL и пароля
  прокси, `token` аренды.
- `WebhookEndpoint.url` — `scheme://host/***`: путь и query URL вебхука наружу не отдаются.
  Имя получателя без точки (`redis`, `metadata`) отклоняется при создании endpoint'а.
- HTTP-клиенты библиотеки (вебхуки, Telegram) не читают `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`.
- `idempotency_key` аренды действует в пределах пространства и принадлежит одной команде: пулу,
  сервису и `holder`. Повтор от другого пула или `holder` — `IdempotencyConflict` (миграция `0010`).
- Сбой записи результата после успешно выполненной операции не выходит к вызывающему:
  предупреждение в лог и метрика `identity_hub_failures_total{scope="operation_bookkeeping"}`.
- Контракт `Store`: `charge_quotas(..., idempotency=IdempotencyRequest)`,
  `claim_idempotency_key`, `complete_idempotency_key` вместо `operation_key`/`finish_operation_key`.
- Уникальность identity — `(service, normalized_ref)`: `Service.normalize_ref` и
  `normalize_ref_version`, миграция `0008`, `hub.doctor.renormalize()` для смены нормализатора.
- `hub.start()` проверяет ревизию схемы и бросает `SchemaIncompatible`, если она не та, что
  ожидает код; `identity-hub migrate` берёт advisory lock на схему.
- Associated data шифрования в формате `identity-hub:v1:…`; записи среза от 2026-09-30 читаются,
  `rotate-key` переводит их в новый формат. Лимиты: JSON до 64 KiB и 16 уровней, секрет до 512 KiB.
- Единый порядок блокировок ([`docs/lock-order.md`](docs/lock-order.md)) и
  `StoreTx.lock_identities()`; проверка границ импортов `lint-imports` в `scripts/check.sh`.
- `Pool.lease()` и `Pool.acquire()` принимают явные параметры: опечатка в имени — `TypeError`.
- `DecryptionFailed` наследует `SecretConfigurationError` (код `decryption_failed`).

### Fixed

- `MemoryStore` ведёт `version` и `updated_at` credentials и сессий так же, как PostgreSQL
  (`R2-P08`).
- Полный fence аренды (`IMP-05`, `D-212`, `R1-15`): запись и чтение секретов от имени аренды
  сверяют `lease_id`, `token`, точное равенство fencing и живую аренду под блокировкой строки
  аккаунта. Истёкшая аренда, которую ещё никто не перехватил, больше не пишет; отказ —
  `LeaseOwnershipLost` (наследует `LeaseLost` и `StaleFencing`). `lease.fence` и `LeaseFence` в
  корне пакета, Store `check_fence`.
- Админка: отпечаток идемпотентности чувствительных команд (токен канала уведомлений, ответ на
  challenge) считался по значениям, уже замаскированным `SecretStr`, поэтому
  повтор с тем же `Idempotency-Key` и другим секретом отдавал прежний результат вместо 409.
  Теперь секрет входит в отпечаток HMAC-тегом `hub.equivalence_tag` (`D-208`).
- Отпечаток прокси — HMAC ключом отпечатков вместо SHA-256 без ключа: логин прокси больше не
  подбирается перебором по известному хосту (`R2-S16`). Миграция `0018` добавляет
  `ih_proxies.fingerprint_key_id`; прежние отпечатки находятся до пересчёта
  `identity-hub doctor rekey-fingerprints`. `hub.start()` требует ревизию схемы `0018`.
  `identity_hub.proxies.fingerprint` заменён на `fingerprint_value` и `legacy_fingerprint`.
- `Page.total` у `identities.list`/`search` описан верно: точное число до 1000, больше — 1001;
  точное число до 1 000 000 — `identities.count()` (`R1-28`).
- Транзакция `MemoryStore` больше не копирует всё состояние: цикл аренды с операцией при 1000
  аккаунтах — около 5 мс вместо 600.
- `MemoryStore` ведёт себя как PostgreSQL: удаление аккаунта освобождает место на прокси;
  доказательства верификации читаются после `submit`; события и аренды одного момента
  упорядочены (UUIDv7); фильтр профиля `{"key": None}` не совпадает с отсутствующим полем;
  связи идут в том же порядке и с временем связи, путь `links.impact` — от исходного аккаунта;
  открытая аренда учитывается в `lease_stats` как `active`.
- Фикстура `identity_hub` pytest-плагина работает в strict-режиме pytest-asyncio (режим по
  умолчанию), а без pytest-asyncio тест останавливается с понятной ошибкой.
- `among=select(...)` на `MemoryStore` — `ValidationFailed` с подсказкой вместо `TypeError`.
- Один `MemoryStore` работает в нескольких `asyncio.run()` подряд и при конкурентных транзакциях.
- `AlreadyExists` при совпадении ref с аккаунтом другого пространства больше не содержит его id
  (`existing_id` пуст): раньше это было утечкой между пространствами.
- Границы очистки минутных корзин и снимков, час снимка и минуты метрик считаются по времени
  базы, как и корзины событий; расхождение часов процесса и базы больше не сдвигает их.
- `new_id()` строго растёт в пределах процесса при любой реализации UUIDv7; минимальная версия
  `uuid-utils` (Python до 3.14) — 1.0.
- Рецепт подключения через PgBouncer в режиме транзакций в `docs/integrations.md` исправлен:
  прежний (`prepared_statement_cache_size: 0`) давал ошибки `prepared statement … does not
  exist` под нагрузкой. Рецепт проверяется в CI.
- `dispatcher` за PgBouncer больше не держит соединение под LISTEN, на который уведомления не
  приходят: подписка проверяется пробным уведомлением, при неудаче диспетчер освобождает
  соединение, работает опросом и пишет об этом в лог.
- `hub.background_snapshot(allowed_spaces=[...])` больше не падает на PostgreSQL с `TypeError`.
- Очередь оператора открывается при любом числе аккаунтов «на внимание»: раньше после 32 767
  запрос упирался в предел параметров asyncpg. Списки id передаются в запросы одним
  параметром-массивом.
- `doctor.check` читает аккаунты страницами по 1000 и сверяет их с регионами за линейное время;
  раньше грузил всю базу в память и работал квадратично (14 000 аккаунтов — 139 с).
- Вторая страница списка аккаунтов при сортировке по числовому или булеву полю профиля больше
  не падает; изменённый курсор даёт `ValidationFailed`, а не ошибку базы.
- `id:<hex>` длиннее 12 символов находит аккаунт и на PostgreSQL.
- `migrate` работает без права `CREATE` на базу, если схему заранее создал DBA, и с `pg_trgm`,
  установленным в схему вне `search_path` (например, `extensions`).
- Миграция `0008` заполняет `normalized_ref` одним запросом вместо построчного обновления.
- Чистка по срокам хранения больше не читает таблицы целиком и не удаляет всё одной
  транзакцией. Доставка вебхука, событие которой уже удалено, больше не захватывается
  диспетчером на каждом круге.
- Фоновые запросы на большом парке: выбор кандидатов сверки и снятие временных состояний идут
  по индексам, сводка обзора считает аренды и открытые вопросы одним проходом. На 300 000
  аккаунтов выбор кандидатов сверки — 0,01 с вместо 3,9 с, обзор — 0,4–0,9 с вместо 2,6–3,2 с.
  Очередь отключённого вебхук-endpoint'а больше не перебирается при каждом захвате доставок.
- Повтор операции с тем же `key` после сетевой ошибки больше не выглядит как «уже выполнено»:
  раньше `op.duplicate` был `True` и действие не повторялось никогда.
- `pool.lease(idempotency_key=...)` из пула другого сервиса больше не возвращает чужую аренду
  вместе с её credentials; тот же ключ в другом пространстве не даёт `IntegrityError`.
- Ошибки драйвера БД больше не выходят из библиотеки: lock/statement timeout, deadlock и конфликт
  сериализации дают `DatabaseBusy`, остальное — `StorageError`. `token` аренды и параметры
  запросов не попадают в тексты исключений, предупреждения heartbeat/release и отчёт импорта.
- SSRF через вебхуки: URL с IPv4 в десятичной, шестнадцатеричной, восьмеричной и сокращённой
  записи (`2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`) отклоняется; имя резолвится перед
  соединением, каждый адрес проверяется, соединение идёт с проверенным IP (DNS rebinding).
- Токен бота Telegram и путь URL вебхука больше не попадают в лог `httpx`; у
  `TelegramUnavailable` и ошибки `webhooks.send_test` нет исключения `httpx` в цепочке.
- Процессы `identity-hub maintenance` и `identity-hub dispatcher` больше не завершаются от
  ошибки базы на очередном тике: ошибка логируется, повтор идёт с паузой от 1 до 60 секунд.
- Диспетчер больше не перечитывает события целых суток на каждую пачку: пересчитываются
  только затронутые минутные корзины. `rollups --rebuild` не стирает телеметрию операций.
  Процесс без dispatcher не копит буфер метрик бесконечно.
- Override верификации в `verified` теперь даёт допуск: `verified_factors` согласуется.
  `Override("standing", "typo", "banned")` больше не банит аккаунт мимо строки региона, а
  override `auth` без ключа обновляет `auth_state`.
- Одна запись больше не роняет импорт: негодный URL прокси давал сырой `ValueError` с фрагментом
  пароля, обрывал `imports.run` без отчёта, а в фоновом режиме навсегда блокировал очередь
  импорта пространства и задерживал остальные пространства.
- Фоновый импорт с `update_session` больше не показывает обновлённые записи как `failed`.
- Импорт больше не привязывает к прокси аккаунты сверх `max_identities`.
- Параллельные `proxies.report_failure` больше не теряют приращения `error_score`: сложение
  выполняется в хранилище одной командой.
- Простой провайдера прокси или контрольного адреса чекера больше не переводит всю группу в
  `dead`: исключение чекера и одновременный отказ всех прокси группы отказом прокси не считаются.
- Обслуживание больше не останавливается из-за одного аккаунта: строки с `until` без перехода
  не заслоняют очередь таймеров, аккаунт незарегистрированного сервиса пропускается с метрикой,
  сбой одной группы задач не мешает остальным.
- `sync.refresh_many` больше не тратит весь лимит на `provisioning`-аккаунты и на аккаунты со
  стабильно падающей пробой; `refresh_many(["verification"])` для сервиса без факторов не падает
  с `IndexError`; `MemoryStore` больше не отдаёт `retired`-аккаунты на сверку.
- Вход больше не застревает в `logging_in`: сессия не по схеме, сбой записи и отмена задачи
  возвращают `auth` в состояние до входа. Вход дольше 40 с больше не теряет сессию — аренда
  продлевается heartbeat'ом.
- Массовое событие больше не теряет уведомления Telegram из-за лимита Bot API, большой
  дайджест не умирает целиком с HTTP 400.
- Повтор пачки событий диспетчером больше не дублирует уведомления без дайджеста: уникальность
  `(rule_id, событие)`, миграция `0012` (накопленные дубли удаляются).
- `MemoryStore`: `sent_at` уведомления, `NotFound` для правила с несуществующим каналом,
  доставки отключённого канала не заслоняют живые.
- Медленный получатель вебхука больше не блокирует диспетчер: доставка идёт параллельно, а
  пачка, не уложившаяся в срок захвата, не доставляется повторно другим экземпляром.
- Результат доставки больше не стирает ручную причину отключения endpoint'а; в `MemoryStore`
  доставки отключённого endpoint'а не заслоняют живые.
- «Ядовитое» событие больше не останавливает подписчика навсегда: курсор колбэка сдвигается
  по одному событию, обработанные события не повторяются, после лимита попыток событие
  пропускается с записью в журнал.
- Параллельные изменения одной identity (`add_tags`, слияние меток и профиля, заметка,
  требования, `verified_factors`) больше не затирают друг друга: строка блокируется до чтения.
- `pool.lease(wait=...)` и `space.sync.refresh()` под `FakeClock` больше не зависают; сдвиг
  `FakeClock` внутри аренды больше не даёт ложный `LeaseLost("heartbeat")`.
- Чистильщик истёкших аренд отбирает аренды с открытой историей (миграция `0011`, индекс
  `ix_ih_lease_history_open_space`): раньше более 500 давно освобождённых аренд заслоняли
  брошенную, и она оставалась открытой навсегда.
- Удаление аккаунта закрывает историю его истёкшей, но ещё не обработанной аренды.
- Один неудачный heartbeat больше не отменяет аренду: продление повторяется с коротким backoff
  в пределах дедлайна `ttl − safety_margin`.
- Повторная отмена задачи во время освобождения больше не оставляет аренду висеть до TTL:
  запись идёт под `asyncio.shield` с таймаутом, а неудавшееся освобождение можно повторить.
- `rotate-key` больше не завершается «успешно», оставив строки под старым ключом (пропуск
  заблокированных строк и выход по неполной пачке); одна нечитаемая строка не обрывает пачку.
- Фоновый импорт после удаления старого ключа: прогон завершается `failed`, а не `succeeded`,
  и нерасшифрованные записи не удаляются.
- Ошибка формата мастер-ключа больше не печатает материал ключа (перепутанный порядок
  `base64:key_id`) в исключении и stderr CLI.
- Deadlock двух параллельных импортов с `on_existing="update_session"` и общими ref.

### Removed

- **Несовместимо:** 84 плоских метода `SpaceHandle` (`register`, `search`, `identity_card`,
  `import_many`, `reveal_secret`, `add_proxy`, `pool`, `proxy_health` и другие) удалены без
  периода совместимости: API ещё не публиковался. Вместо них — неймспейсы (`space.identities.ensure`,
  `space.identities.search`, `space.secrets.reveal`, `space.proxies.ensure`, `space.pools.define`,
  `space.proxies.health`…), см. [«Карта API»](docs/guide/api.md). У `SpaceHandle` публичны только
  неймспейсы, `using` и `ref`.
- `ProxyPolicy(pool=...)` — используйте `ProxyPolicy(group=...)`; `Pool.check_capacity()` —
  `Pool.capacity()`. Таблица миграции `docs/api-migration.md` и `identity_hub.api.warn_deprecated`
  удалены.

## Внутренний срез 1.0.0a1 - 2026-09-30

Не публиковался: под этим номером версии на PyPI вышел раздел выше.

### Added

- Полное руководство по установке, быстрому старту, CLI и production-интеграции.
- Исполняемый Telegram-подобный пример на `MemoryStore`.
- Руководство `docs/guide`: сервисы, аккаунты, машины состояний, вход, верификация,
  аренды, лимиты, прокси, события, тестирование, рецепты и ограничения альфа-версии;
  диаграммы архитектуры и состояний; исполняемый сценарий `examples/account_lifecycle.py`.

### Fixed

- `LeaseMode.SHARED`: параллельные shared-аренды одного аккаунта больше не получают
  `StaleFencing` — shared-захват не увеличивает fencing; в PostgreSQL shared-аккаунты
  выдаются по давности последнего захвата, а не всегда один и тот же; `idempotency_key`
  для shared-пула даёт `ValidationFailed` вместо молчаливого игнорирования (D-140).
- `identity-hub rollups --purge-minutes` ничего не делал из-за недостижимого кода.
- Стабильная корневая поверхность импортов для сценария публичного API.
- Матрица трассировки всех требований FR/G/T/S на исполняемые тесты.
- Публичные read-модели (overview, аренды, прокси, события, доставки, очередь
  ручных действий), аналитические rollups и почасовые снимки состояния;
  миграции `0005`–`0007`.

### Changed

- Extra `telegram` больше не тянет `aiogram`: уведомления отправляются прямым
  вызовом Bot API `sendMessage` через `httpx` (`HttpTelegramTransport`).
  Протокол `TelegramTransport` не изменился.
- Ответы Bot API 400/401/403/404 (`TelegramRejected`) сразу переводят уведомление
  в `dead` без исчерпания ретраев; сеть и 5xx (`TelegramUnavailable`) повторяются.
- Sdist содержит только библиотеку, тесты, примеры и пользовательскую документацию;
  веб-админка в пакет не входит.

## [0.1.0.dev0] - 2026-09-27

### Added

- Декларативные сервисы, пространства, аккаунты, регионы состояний и связи.
- Конкурентно безопасные аренды с heartbeat, fencing, квотами и pacing.
- Зашифрованные credentials, сессии, прокси и управляемая ротация KEK.
- PostgreSQL-хранилище, встроенные миграции Alembic и отдельные схемы.
- Прокси, вход, challenge, верификации, пробы, импорт и полнотекстовый поиск.
- Outbox, dispatcher, вебхуки, Telegram-уведомления, maintenance и метрики.
- CLI `migrate`, `dispatcher`, `maintenance`, `doctor` и `rotate-key`.
- `MemoryStore`, pytest-плагин, фабрики и общий conformance-набор для адаптеров.
