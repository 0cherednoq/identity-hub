# Карта API

Справочник по публичному API: с чего начать, где какая сущность и какие у неё операции.
Подробности и сценарии — в разделах руководства, ссылки в каждой таблице.

Термин: **identity**, или аккаунт, — учётная запись во внешнем сервисе (Telegram, почта, биржа).

## Переходный API ключей

`SecretsProvider` доступен в `identity_hub` и `identity_hub.protocols` для наследования в линии 2.0.
`IdentityHub(secrets=...)` выдаёт `DeprecationWarning` и игнорирует провайдер.

## Каталог полей

`await space.fields.catalog(service)` возвращает каталог сервиса. В `ServiceDescriptor.fields`
доступны те же записи. `ServiceDescriptor.schemas` сохраняет прежнее описание схем.

`DataField` задаёт подпись и метаданные через `Annotated`. `DataNamespace` связывает модель данных с
версией схемы. `Service.fields` возвращает `FieldCatalog`. Каталог по полному ключу возвращает
`FieldInfo`, а `to_json()` возвращает список записей, пригодный для передачи как JSON.
Для полей `bytes` и `Base64Bytes` каталог возвращает `kind="binary"`, `filterable=False` и `sortable=False`.

`space.fields.aggregate(service, measures=..., group_by=None, query="", options=None)`
считает итоги по всем аккаунтам одного сервиса, подходящим под условия `space.admin.account_page`.
`Measure` задаёт ключ каталога `field` и операцию `action`. Результат `FieldAggregate` содержит
`total` и `groups`. Каждый `AggregateGroup` содержит `key`, `accounts`, `other` и кортеж
`MeasureResult` в порядке запрошенных мер. У меры есть `value`, `with_value` и `invalid`.
[Операции, ключи групп и пример](02-services.md#итоги-по-полям).

`space.fields.history(identity_id, field, start=None, end=None, limit=100, after=None)` возвращает
`Page` записей `FieldHistoryEntry` от новых к старым. У записи есть `changed_at`, `kind`, `old`,
`new`, `delta`, `actor`, `lease_id` и `reason`. Числовые значения приходят как `Decimal`, остальные
как строка. Поле без `history=True` даёт `ValidationFailed`, аккаунт другого пространства `NotFound`.
`space.fields.init_history(service, batch_size=500, actor="init-history")` записывает текущие
значения полей с историей как `initial` и возвращает число строк; то же делает
`identity-hub fields init-history`. Журнал хранится `Retention.field_changes`.
[Подробности](03-accounts.md#журнал-изменений).

`space.fields.series(service, field, mode="increase", start=..., end=..., bucket="hour")` возвращает
ряд числового поля с историей: список `FieldSeriesPoint` от старых точек к новым, не больше 1000.
`mode="increase"` суммирует почасовые приросты (`value` — прирост минус убыль, есть `increase`,
`decrease`, `changes`), `mode="balance"` читает остатки на начало часа, у суток значение на их
конец (`value`, `accounts`, `taken_at` и разрез `standings` из `FieldBalance` с полями `standing`,
`accounts`, `total`, `minimum`, `maximum`). `bucket` — `hour` или `day` в часовом поясе
пространства. Интервал без данных даёт `value=None`, не ноль.
`space.fields.rebuild_hours(start=..., end=..., force=False)` пересчитывает приросты за период из
журнала, обычно это делает фон диспетчера. Хранение: `Retention.field_hours`,
`Retention.field_samples`. [Подробности](03-accounts.md#приросты-и-остатки).

## Точка входа

```mermaid
flowchart LR
    S["Service<br/>(объявление в коде)"] --> H["IdentityHub(...)"]
    H -->|"await hub.start()"| H2["хаб готов"]
    H2 -->|"hub.space(slug)"| SP["SpaceHandle"]
    SP --> I["space.identities"]
    SP --> PO["space.pools → Pool → Lease"]
    SP --> PR["space.proxies"]
    SP --> O["space.auth / sync / verifications<br/>links / data / secrets / imports"]
    SP --> AD["space.admin / analytics / maintenance"]
    SP --> EV["space.webhooks / notifications"]
```

```python
from identity_hub import IdentityHub

hub = IdentityHub(sessionmaker=sessions, services=[TELEGRAM])
await hub.start()                       # синхронизирует сервисы и проверяет схему БД
space = await hub.spaces.ensure("production", "Production")  # пространство: изоляция данных
```

Credentials, сессии и другие значения доступов хранятся открыто.


Один `IdentityHub` на процесс. Всё остальное — через пространство `space`: у него нет плоских
методов, только **неймспейсы** по сущностям.

| Неймспейс | Сущность | Ключевые методы | Раздел |
|---|---|---|---|
| `space.identities` | identity | `get`, `find`, `get_by_ref`, `card`, `search`, `list`, `count`, `create`, `ensure`, `create_many`, `update`, `update_many`, `replace_*`, `add_tags`, `remove_tags`, `set_tags`, `set_note`, `delete`, `activate`, `retire`, `set_lifecycle`, `restore_standing`, `ban`, `freeze`, `cool_down`, `observe`, `override`, `unpin` | [Аккаунты](03-accounts.md), [Состояния](04-states.md) |
| `space.imports` | импорт | `run`, `run_files`, `stage`, `get`, `cancel` | [Аккаунты](03-accounts.md#импорт) |
| `space.secrets` | credentials, сессии | `access_page`, `access`, `describe`, `reveal`, `replace_credentials`, `replace_session`, `verify_credential`, `reject_credential`, `verify_session`, `reject_session` | [Аккаунты](03-accounts.md#секреты) |
| `space.pools` | пул и аренда | `define` → `Pool.lease()` / `Pool.acquire()`; `revoke`, `revoke_lease` | [Аренда](07-leases.md) |
| `space.proxies` | прокси | `get`, `list`, `url`, `create`, `ensure`, `create_many`, `replace_credentials`, `move`, `delete`, `report_failure`, `report_success`, `recheck`, `recheck_group`, `recheck_many`, `recheck_due`, `override`, `rebind`, `assign`, `unbind` и пакетные `*_many` | [Прокси](09-proxies.md) |
| `space.auth` | вход и сетевой verdict сессии | `verify_session`, `adopt_session`, `login`, `login_many`, `answer_challenge` | [Вход](05-login.md) |
| `space.sync` | сверка с платформой | `refresh`, `refresh_many` | [Состояния](04-states.md#синхронизация-статусов-с-платформой) |
| `space.verifications` | верификация | `status`, `review`, `requirements.add`, `requirements.resolve` | [Верификация](06-verification.md) |
| `space.links` | связи identity | `add`, `remove`, `of`, `impact` | [Аккаунты](03-accounts.md#связи-между-аккаунтами) |
| `space.data` | данные приложения | `load`, `load_declared`, `save` | [Аккаунты](03-accounts.md#свои-данные-домена) |
| `space.fields` | каталог и журнал полей | `catalog`, `aggregate`, `history`, `init_history` | [Сервисы](02-services.md#итоги-по-полям), [Аккаунты](03-accounts.md#журнал-изменений) |
| `space.webhooks`, `space.notifications` | доставки | `create`, `create_rule`, `send_test`… | [События](10-events.md) |
| `space.admin` | read-модели UI | `overview`, `account_page` (`identity_page`), `account_facets`, `lease_dashboard`, `lease_logs`, `pool_activity`, `event_page`, `human_queue`… | для админок |
| `space.analytics` | отчёты | `series`, `funnel`, `cohorts`, `ban_rate`, `utilization`… | для админок |
| `hub.read` | read-схема Core | `identities`, `identity_links`, `leases`, `lease_history`, `region_states`, `events`, `proxies`, `proxy_bindings`, `credentials`, `sessions`, `field_changes` — для join и `among=` | [Интеграция](../integrations.md#read-схема-join-с-таблицами-приложения) |
| `space.maintenance` | обслуживание | `expire_challenges`, `expire_verifications`, `reindex_search`, `cleanup_proxy_allocations` | обычно вызывает диспетчер |

## Контракт хаба

Публичные члены `IdentityHub` перечислены ниже полностью. Всё остальное — имена с `_`:
хранилище и служебные объекты диспетчера могут меняться без предупреждения.

| Член | Назначение |
|---|---|
| `hub.start()` | проверить ревизию схемы и синхронизировать реестр сервисов |
| `hub.aclose()`, `async with hub:` | штатное завершение: записать накопленные метрики и потери аренд, закрыть HTTP-клиент, созданный хабом |
| `hub.register_service(service)`, `hub.service(name)`, `hub.services` | static и уже materialized runtime-сервисы; `service()` не выполняет I/O |
| `hub.register_service_template(template)` | pre-start регистрация Python-шаблона; registry фиксируется после `start()` |
| `hub.service_definitions` | runtime CRUD: `create`, `ensure`, `get`, `list`, `update`, `enable`, `disable` |
| `hub.views` | вид списка аккаунтов сервиса, общий и личный: `get`, `save`, `reset`, `resolve` (D-386) |
| `hub.resolve_service(name)` | async resolution runtime definition (`await`) с проверкой enabled и revision-aware кешем |
| `hub.spaces.create(slug, title)`, `hub.spaces.ensure(slug, title)`, `hub.spaces.get(slug)` | создать пространство (уже есть — `AlreadyExists`), создать при необходимости, найти существующее (`NotFound`) |
| `hub.spaces.update(slug, title=..., timezone=..., actor=..., reason=None)` | переименовать пространство и сменить часовой пояс IANA; slug не меняется, изменение пишет событие `space.updated` |
| `hub.space(slug)`, `hub.get_space(slug)` | пространство по slug без обращения к БД; несуществующее — `NotFound` при первой операции (`create=True` — создать); `get_space` возвращает `None` |
| `hub.list_spaces()`, `hub.spaces_matrix()`, `hub.service_catalog()`, `hub.background_snapshot()` | сводные read-модели по пространствам для админок. У матрицы и фонового снимка `literal_scope=True` трактует `*` как точное имя пространства |
| `hub.read` | read-схема Core для join и `among=` |
| `hub.events` | `subscribe(name, fn, types=..., space=..., service=...)` — подписчик по одному событию; `subscribe_batch(name, fn, ...)` — пачкой; см. [События](10-events.md) |
| `hub.dispatcher` | фоновый цикл: `running()`, `run_once(limit=None)`, `drain()` |
| `hub.maintenance` | обслуживание по расписанию: таймеры и retention |
| `hub.workers` | фоновые работы одним ядром: `dispatch`, `maintenance`, `reconcile`, `provider_operations`, `acceptance` — у каждой `run_once(limit) -> WorkerRun` |
| `hub.doctor` | диагностика и починка данных (`check`, `renormalize`; CLI `identity-hub doctor`) |
| `hub.metrics` | хук метрик, заданный параметром `metrics` |
| `hub.lease_log_sink` | обработчик `logging` для записи логов аренды в `ih_lease_logs` |
| `hub.flush_lease_losses()` | выпустить накопленные события `worker.leases_lost` |
| `hub.flush_metrics()` | записать накопленную телеметрию операций в rollups; нужен процессу без dispatcher |

## Стандартные модели форматов

`space.auth.revalidate(identity_id, actor=..., reason=..., request_id=...)` — явная перепроверка аккаунта
из любого допустимого состояния. Вердикт провайдера применяется как наблюдение, `lifecycle`,
`availability` и `standing` не меняются командой, `auth` не переводится в `logging_in`. Возвращает
`AuthRevalidationResult`: `status` (`completed`, `blocked`, `in_progress`, `failed`), `session_verdict`,
`credential_verdict`, `applied` (исход каждого региона: `applied`, `unchanged`, `sticky`, `pinned`),
`blockers`, `operation_ids`, `retryable`, `challenge_id`. Параметр `credential=(kind, name)` включает шаг
credential: если сессии нет или она невалидна, вызывается аутентификатор с этой записью без `logging_in`
(успех пишет сессию и помечает запись проверенной, отказ помечает именно её, технический сбой ничего
не меняет); `disabled`, `revoked`, истёкшая или отсутствующая запись — `status=blocked` без вызова
провайдера, активная, но ранее отвергнутая запись перепроверяется. `request_id` — ключ логической проверки: повтор завершённого запроса возвращает сохранённый результат без
вызова провайдера, пока операции не очищены по сроку хранения; живая операция даёт `status=in_progress`;
тот же `request_id` с другим `credential` — `IdempotencyConflict`; технический сбой и `claim_expired`
повтор не блокируют. Новый `request_id` — новая попытка. Это не exactly-once у провайдера: после падения
между ответом и коммитом исход неизвестен (`result.outcome = unknown`).
Активный `challenge` не затирается и не закрывается
(`applied["auth"] == "sticky"`). Если у сервиса объявлена проба `standing`, её исход тоже в `applied`.

Диагностический допуск объявляется сервисом: `Service(diagnostics=DiagnosticPolicy(...))`.
`DiagnosticPolicy` называет `lifecycles`, `availability` и `standing`, при которых явную проверку
конкретного аккаунта можно выполнять. По умолчанию это `provisioning`, `ready`, `retired`;
`available`, `paused`, `cooling`; любой `standing`, кроме `deleted`. Карантин и `deleted`
допускаются только если сервис перечислил их явно. `policy.blockers(...)` возвращает отказы как
`Blocker(code, detail)`; коды описывает `BlockerKind`. Политика не влияет на обычные операции,
`sync.refresh` и фоновую сверку (D-335).

Политика приёмки импорта экспортируется как `AcceptPolicy`; её задают в
`imports.run(..., accept=...)` или как `Service.default_accept`.
Публичные типы `OnExisting`, `ImportReport`, `LoginContext`, `CredentialCandidate` и
`LoginFailure` описывают этот
контракт: `OnExisting.MERGE` включает накопительный импорт, `ImportReport.merge_details`
объясняет дедупликацию и сохранение активной сессии, а `created_revisions` и
`updated_revisions` сопоставляют изменённые identity с их ревизией после импорта. Трёхаргументный
`on_batch(session, created_ids, revisions)` получает те же ревизии внутри транзакции пачки;
прежний двухаргументный хук совместим. Контекст предоставляет
`active_credential`, `verify_credential` и `reject_credential`. `active_credential()` возвращает
`CredentialCandidate(kind, name, value)`; короткая форма точечного отказа —
`LoginFailure(code, credential=candidate.key)`.

`Service[TCredentials, TSession]`, `Pool[...]`, `Lease[...]`, `LoginContext[...]` и
`Authenticator[...]` сохраняют типы схем до адаптера и воркера. Методы `credentials`,
`credential`, `active_credential` и `session` также принимают `schema=` для именованных схем;
рантайм сверяет её с декларацией сервиса.

Опциональный модуль `identity_hub.integrations.eazy` экспортирует `EazySession[T]` и
`HubSessionStore[T]`. Импорт модуля не требует eazy_sdk; пакет загружается только при создании
`SessionKey` или вызове store. `await lease.session_revision(slot)` возвращает текущую ревизию
сессии (`0` для пустого слота).

Модуль `identity_hub.formats` и корневой импорт `identity_hub` экспортируют модели:

- cookie и браузер: `Cookie`, `Cookies`, `SameSite`, `PartitionKey`, `BrowserSession`,
  `OriginStorage`, `BrowserFingerprint`, `Screen`, `Viewport`, `WebGl`, `Geolocation`,
  `UserAgentData`;
- сессии API: `TokenSession`, `OAuth1Session`, `HeaderSession`;
- credentials: `PasswordCredentials`, `OtpSecret`, `RecoveryCodes`, `ApiKey`, `SigningKey`,
  `OAuthClient`, `OAuth1Client`, `PrivateKeyCredentials`, `ClientCertificate`;
- инфраструктура конвертеров: `DumpNamespace`, `LoadNamespace`, `FormatLossWarning`.
- прокси: `ProxyUrl` — строка URL с клиентскими форматами в `dump`.

JSON — первый канонический формат: `cookies.dump.json()`, `Cookies.load.json(data)` и
`Cookies.load(data)`. `dump` и `load` — `ClassVar`, поэтому в сериализацию модели не попадают.
Значения cookie, токенов, паролей и ключей скрыты в `repr`.

Формат eazy_sdk доступен как `cookies.dump.eazy()` / `Cookies.load.eazy(data)`: срок переводится
между Unix epoch и timezone-aware ISO, а пустой `same_site` — в `None`. Мост
`BrowserSession.dump.eazy_state()` / `BrowserSession.load.eazy_state(state)` лениво импортирует
опциональный `eazy_sdk`; неподдерживаемый `partition_key` выдаёт `FormatLossWarning`.

Для браузеров доступны `playwright`, `cdp`, `puppeteer` (только dump), `selenium`,
`chrome_extension`, `crawlee` и `tough_cookie`, например
`cookies.dump.cdp()` и `Cookies.load.cdp(rows)`. `BrowserSession.dump/load.playwright()`
работает с полным `storage_state`; потеря `sessionStorage` выдаёт `FormatLossWarning`, а при
`strict=True` — `ValidationFailed`. Аренда с `BrowserSession` может создать и сохранить
контекст через `async with lease.playwright_context(browser)` либо применить cookie к уже
открытому WebDriver через `await lease.selenium_apply(driver)`.

Для HTTP-клиентов `cookies.dump.cookiejar()` возвращает строгий stdlib `CookieJar`, пригодный
для httpx, requests и curl_cffi; `cookies.dump.aiohttp()` — пары `(SimpleCookie,
response_url)`. Входящие заголовки разбираются как
`Cookies.load.set_cookie(headers, url=..., received_at=...)`, а
`cookies.dump.scrapy()` отдаёт список cookie без потери дублей имён. Строку заголовка для URL
формирует `cookies.header_for(url)`. `lease.proxy` возвращает `ProxyUrl | None`; сырой URL
доступен только явным `reveal()`, а клиентские формы — через `dump.playwright()`,
`dump.httpx()`, `dump.requests()` и `dump.aiohttp()`.

Файловые формы: `cookies.dump.netscape(session_expires="zero" | "empty")`,
`Cookies.load.netscape(text)` и `Cookies.load.har(har)`. Вызов `Cookies.load(data)` без имени
формата распознаёт поддерживаемые JSON-диалекты, Netscape, строку `Cookie` (для неё обязателен
`url=`) и base64 от них; `BrowserSession.load(data)` распознаёт `storage_state` и канонический
JSON. Неизвестный ввод завершается `ValidationFailed`; pickle и Chrome `Cookies` SQLite не
загружаются ни при каких условиях. Нестандартные строки принимают только явные шаблоны
`identity_hub.formats.lines.load_account(...)` и `load_proxy(...)`.

Отпечатки загружаются через `BrowserFingerprint.load.browserforge(data)` и
`load.fingerprint_suite(data)` с сохранением исходника в `raw`. Выходные формы:
`dump.playwright_context(proxy=...)`, `dump.camoufox()`, `dump.adspower()`,
`dump.gologin()` и `dump.impersonate(client)`. Для impersonation выбирается ближайшая цель того
же браузера, не новее major-версии UA; несовпадение версии считается явной потерей формата.

| `hub.sessionmaker` | фабрика сессий PostgreSQL для своей транзакции и `space.using(session)`; `None` для другого хранилища |
| `hub.clock`, `hub.retention`, `hub.timezone`, `hub.admin_base_url`, `hub.db_schema` | настройки конструктора, только для чтения |
| `hub.proxy_health`, `hub.webhook_policy`, `hub.webhook_dev_hosts` | политики прокси и доставки |
| `hub.redact_refs_in_events` | маскирование внешних идентификаторов и меток в событиях |

## Что входит в публичный контракт

Версия `1.0.0aN` — альфа: контракт ниже может меняться между альфа-выпусками, каждое
несовместимое изменение отмечается в CHANGELOG пометкой **Несовместимо**. Контракт — это:

| Часть | Где описано |
|---|---|
| Имена из корневого `identity_hub.__all__` (классы, DTO, перечисления, ошибки, протоколы адаптеров) | эта страница, [Сервисы](02-services.md) |
| Неймспейсы пространства (`space.identities`, `space.pools`, …), `space.using`, `space.ref` и члены `IdentityHub` из раздела «Контракт хаба» | эта страница |
| Типы событий и их поля `data` | [События](10-events.md) |
| Коды ошибок `IdentityHubError.code`, `context`, `http_status()` и `exit_code()` | модуль `identity_hub.errors`, коды выхода — [CLI](../cli.md#диагностика-cli) |
| Read-схема `hub.read` и её версия `READ_SCHEMA_VERSION` | [Интеграции](../integrations.md#read-схема-join-с-таблицами-приложения) |
| Durable-подписчики, `failure_policy`, `ConsumerCursorExpired` и рецепт внешней проекции | [События](10-events.md#внешняя-read-модель-состояния) |
| Команды и коды выхода CLI `identity-hub` | [CLI](../cli.md) |
| Встраиваемое HTTP API `identity_hub.web`: `create_identity_api`, `Principal` | [HTTP API](web-api.md), дополнение `identity-hub[litestar]`. Предел тела запросов импорта задаётся через `max_upload_bytes`. |
| Совместимость кода и схемы БД (`SCHEMA_COMPATIBLE`) | [Обновление без простоя](../integrations.md#обновление-без-простоя) |

Всё остальное внутреннее и меняется без предупреждения: модули и имена с `_`, подмодули, не
реэкспортированные из корня и не перечисленные в таблице, таблицы `ih_*` (кроме read-схемы),
тексты сообщений и логов.
Контракт `Store` (`identity_hub.store`) и `StoreConformanceSuite` — внутренние и нестабильные
до 1.0: своё хранилище писать можно, но его придётся обновлять вместе с библиотекой.

Сообщения ошибок, логи и документация — на русском; идентификаторы, коды ошибок, типы событий
и поля — на английском, их можно разбирать программно.

### Чтение доступов

`space.secrets.access_page(ids)` принимает до 500 уникальных идентификаторов и возвращает
`dict[UUID, AccessSummary]` для аккаунтов пространства. В `AccessSummary` поле `credential` — выбранный
`CredentialAccess` с метаданными `record`, состоянием `state` и JSON-значением `value`.
`login` и `password` берутся из этой записи по `Service.login_field` и `Service.password_field`.
`credential_count` учитывает все неотозванные записи. `SessionSummary` содержит слот, состояние,
срок и число cookie для `BrowserSession`.

`space.secrets.access(id)` возвращает `AccessDetail` со всеми `CredentialAccess` и `SessionAccess`,
включая историю. `SessionAccess` содержит идентификатор записи, слот, состояние, срок и JSON-значение.

### Список аккаунтов и числа по блокам

`space.admin.account_page(query, options=...)` возвращает `AccountPage`. Структурированные
условия задаются через `AccountSearchOptions` из `identity_hub.read.search`.
`AccountSearchOptions.proxy_country` принимает множество кодов стран назначенного прокси и значение
`none` для аккаунтов без прокси или с прокси без страны.
`space.admin.account_facets(query, options=..., blocks=..., timeout=2.0)` принимает те же условия
и возвращает `AccountFacets` с полями `total`, `blocks` и `timed_out`. Блок `proxy_country` включает
страны прокси пространства, выбранные коды и `none`, в том числе со счётчиком 0.
Тип `AccountFacets` импортируется из `identity_hub`.
Единый статус аккаунта `AccountStatus` (`working`, `needs_login`, `paused`, `banned`, `retired`)
доступен как `AccountListItem.account_status`, `IdentityCard.account_status`, колонка и фильтр
`account_status` (`AccountSearchOptions.account_status`) и блок чисел `account_status`. Поле
`account_status` есть и в HTTP-карточке аккаунта.
Семантика выбора и тайм-аута описана в [руководстве по аккаунтам](03-accounts.md#числа-по-блокам-фильтров).

Метод `account_view_options` в `space.admin` возвращает `AccountViewOptions` с колонками,
фильтрами и исходным видом для сервиса. Метод `account_projection` возвращает
`AccountProjectionPage` с выбранными колонками и обязательными `id`, `revision`.
Колонка `access` запрашивает сводки доступов одной пачкой для всей страницы.

### Сохранённый вид списка

Вид сервиса общий для всех пространств и состоит из частей `columns`, `filters`, `sort`, `card`,
`widgets` (`ViewPart`). Части описываются моделями `ViewConfig`, `ViewColumn`, `ViewFilterTab`,
`ViewSort`, `ViewCardBlock`, `TotalWidget` и `SeriesWidget`.

- `hub.views.get(service, owner=None)` возвращает `SavedServiceView` как есть: `owner=None` —
  общий вид, строка — личный вид пользователя. Несохранённый вид имеет ревизию 0.
- `hub.views.save(service, view, revision=..., actor=..., owner=None)` записывает переданные
  части поверх сохранённых. Неизвестное поле, блок фильтров или агрегат, которого нет в
  `DataField.aggregate`, дают `ValidationFailed` с именем; устаревшая ревизия —
  `ConcurrentModification`.
- `hub.views.reset(service, part=None, actor=..., owner=None, revision=None)` удаляет часть
  (`None` — все части), её снова даёт следующий источник.
- `hub.views.resolve(service, owner=None, code=None)` возвращает `ServiceView`: каждая часть
  берётся из первого источника, где она задана: личный, общий, `code` (вид в коде), автоматический
  (`ViewSource`). Части не смешиваются. Старый вид читается всегда: исчезнувшие поля и блоки,
  запрещённые агрегаты и графики без истории убираются из итога и попадают в `warnings`
  (`ViewWarning`, коды `ViewWarningCode`), поля списка вне сохранённых колонок отмечены
  `field_new`.

Тип `ServiceViews` — класс `hub.views`.

Метод `selection_snapshot` фиксирует идентификаторы и ревизии выбранных аккаунтов.
При `require_complete` со значением `True` превышение лимита вызывает `ValidationFailed`.

Метод `load_declared` в `space.data` читает все неймспейсы `Service.data` для аккаунта
и возвращает словарь имён с `DataRecord` либо `None`, если запись ещё не сохранена.

`space.data.patch` меняет переданные поля объявленного неймспейса, проверяет документ
его схемой и возвращает новую версию. Аргумент `actor` обязателен. С
`expected_version` проверяется версия документа, без него изменение выполняется под
блокировкой без проверки версии. `correction=True` и `reason` отмечают ручную правку.
`space.data.save` принимает необязательный `actor` (по умолчанию `"system"`).

`space.data.increment` атомарно прибавляет числа (в том числе отрицательные и `Decimal`) к
числовым полям объявленного неймспейса. Ключи словаря — имена полей, для вложенных моделей
путь внутри документа через точку. Возвращает новую версию, `actor` обязателен.
`idempotency_key` позволяет повторить команду и получить ту же версию в пределах срока
хранения ключа `Retention.operation_keys`.

`lease.data` (тип `LeaseData`) предоставляет `load`, `load_declared`, `save`, `patch` и
`increment` для аккаунта текущей аренды, поэтому идентификатор аккаунта передавать не нужно.
Автор по умолчанию — держатель, журнал сохраняет `lease_id`. Команды записи проверяют
полный fence под блокировкой аккаунта, включая повторы с ключом идемпотентности.

Метод `apply_many` в `space.identities` вызывает переданную асинхронную команду
для каждого уникального UUID и возвращает `BatchResult`. Команды используют свои
транзакции. Ошибка отдельного аккаунта попадает в результат, а сбой хранилища
прерывает обработку, сохраняя результаты уже выполненных команд.

## Значения по умолчанию

| Параметр | По умолчанию | Что задаёт |
|---|---|---|
| `LeaseTiming.ttl` | 1 мин | срок аренды без heartbeat |
| `LeaseTiming.heartbeat` | 20 с | период продления аренды (не больше TTL/3) |
| `LeaseTiming.safety_margin` | 20 с | запас до истечения, после которого клиент считает аренду потерянной |
| `LeaseTiming.stats_flush` | 5 мин | как часто heartbeat пишет в историю время и счётчики операций |
| `Service.login_timeout` | 2 мин | предел одного вызова `Authenticator.login` |
| `Service.probe_timeout` | 1 мин | предел одного вызова пробы |
| `OperationRule.lifecycles` | `{ready}` | lifecycle, в которых разрешена операция; автоматический `probe` использует `{provisioning, ready}` |
| `LoginChallenge.expires_in` | 1 ч | срок вопроса платформы, если `expires_in` не задан |
| `LoginFailure.code` | 1–64 символа | машинный код `[a-z][a-z0-9_.-]*`; рекомендуемые значения — `LoginFailureCode` |
| `Service.disable_rejected_credentials` | `False` | переводить отклонённую адаптером пару в `disabled` |
| `ProxyHealthPolicy.error_threshold` | 3.0 | счёт ошибок прокси до карантина |
| `ProxyHealthPolicy.check_timeout` | 15 с | предел одной проверки прокси |
| `ProxyHealthPolicy.max_backoff` | 1 ч | наибольшая пауза между перепроверками |
| `WebhookPolicy.timeout` | 10 с | предел одного HTTP-запроса вебхука |
| `WebhookPolicy.max_failures` | 10 | неудач подряд до отключения endpoint |
| `LeaseLogPolicy.max_per_lease` | 200 | записей лога на одну аренду |
| `MaintenanceSchedule.normalize_seconds` | 1 мин | период таймеров состояний |
| `Retention.events` | 180 дн | хранение событий |
| `Retention.lease_history` | 90 дн | хранение истории аренд |
| `Retention.operation_keys` | 7 дн | хранение ключей идемпотентности операций |
| `Retention.field_changes` | 365 дн | хранение журнала полей; последняя строка поля остаётся |
| `Retention.field_hours` | 730 дн | хранение приростов полей по часам |
| `Retention.field_samples` | 730 дн | хранение срезов остатков полей |
| `space.fields.series` | 1000 | точек в одном ряду |
| `identities.create_many` | 1000 | записей в одном атомарном вызове |
| `imports.stage` | 10000 | записей в одном фоновом импорте |
| `limit` | 500 | наибольшая страница `identities.list`/`search` (прокси — 200) |
| `data.save` | 64 КиБ | JSON записи данных приложения |
| `MAX_SECRET_BYTES` | 512 КиБ | открытый текст одного секрета |

Остальные сроки хранения — поля `Retention`.

## Конвенция глаголов

| Метод | Что делает |
|---|---|
| `get(id)` | объект или `NotFound` |
| `find(...)` | объект или `None` |
| `list(filter)` / `search(query)` | страница `Page[T]`: `items`, `next_cursor`, `total` (при `count=True`; точно до 1000, больше — 1001) |
| `create(spec)` | создать; уже есть — `AlreadyExists` |
| `ensure(spec)` | вернуть существующий без изменений или создать → `(obj, created)` |
| `create_many(specs, on_conflict=)` | массовое создание одной транзакцией: `"fail"` или `"skip"` |
| `update(id, ...)` | частичное изменение со слиянием |
| `update_many(target, ..., limit=1000)` | атомарно изменить теги, метки или lifecycle по фильтру/списку id |
| `replace_<часть>(id, ...)` | полная замена части |
| `delete(id)` | физическое удаление |
| `add` / `remove` | только для членства: теги, связи |

Объекты чтения — лёгкие DTO без секретов: `Identity`, `Proxy`. Тяжёлая карточка со
состоянием, квотами, арендой и блокерами — `identities.card(id)`.

## Типовые операции по сущностям

### Сервис

```python
TELEGRAM = Service(
    name="telegram", title="Telegram",
    credentials=TgCredentials, session=TgSession,
    operations={"send_message": OperationRule(quotas=(Quota(20, timedelta(hours=1)),))},
)
hub = IdentityHub(..., services=[TELEGRAM])     # или hub.register_service(TELEGRAM) до start()
await hub.start()
hub.service("telegram")                         # объявление по имени
```

Подробно — [Сервисы](02-services.md).

### Identity (аккаунт)

```python
from identity_hub import IdentityCreate, IdentityFilter, Lifecycle

identity = await space.identities.create(IdentityCreate(
    service=TELEGRAM, external_ref="+12025550123",
    credentials={"phone": "+12025550123"}, session={"auth_key": "..."},
    tags=["parser"], lifecycle=Lifecycle.READY,
), actor="operator")
identity, created = await space.identities.ensure(IdentityCreate(...), actor="operator")   # get-or-create
result = await space.identities.create_many([...], on_conflict="skip", actor="operator")   # атомарно, до 1000

identity = await space.identities.get(identity_id)
identity = await space.identities.get_by_ref("telegram", "+12025550123")
page = await space.identities.list(IdentityFilter(service="telegram", standing="banned"))
unlinked = await space.identities.find(IdentityFilter(
    service="twitter", not_target_of=("registered_from", "privy"),
))
page = await space.identities.search("tag:parser farm:eu-1")
card = await space.identities.card(identity_id)        # состояние, квоты, аренда, blockers

await space.identities.update(identity_id, profile={"city": "Berlin"}, labels={"farm": "eu-2"}, actor="operator")
await space.identities.add_tags(identity_id, ["vip"], actor="operator")
await space.identities.delete(identity_id, actor="operator")
```

`IdentityFilter.without_link` (`without_link`) исключает исходящие связи указанных ролей;
`not_target_of=(role, from_service)` и `is_target_of=(role, from_service)` проверяют входящие
связи (`from_service=None` — любой сервис). Такие же аргументы принимают
`pool.candidate_query()`, `pool.acquire()` и `pool.lease()`.

`Identity.auth_code` — безопасный машинный код последнего состояния `auth` (например,
`credentials_rejected`); `None` после успешного или нового входа. Полная история и `raw_status`
доступны в `card.regions`.

### Состояние identity

| Задача | Метод |
|---|---|
| ввести в работу | `identities.activate(id, actor=...)` |
| вывести из работы | `identities.retire(id, actor=..., reason=...)` |
| произвольный lifecycle | `identities.set_lifecycle(id, state, actor=...)` |
| разбанить | `identities.restore_standing(id, actor=..., reason=...)` |
| забанить / заморозить | `identities.ban(id, reason=..., actor=...)` / `identities.freeze(...)` |
| снять с выдачи на время | `identities.cool_down(id, until=... \| for_=..., actor=...)` |
| произвольная ручная правка | `identities.override(id, Override(region, key, state, reason=..., actor=...))` |
| закрепить статус от проб | `Override(..., pin_for=timedelta(hours=6))`, снять — `identities.unpin(...)` |
| сообщить факт от платформы | `identities.observe(id, Observation(...), actor=..., source=...)` |
| узнать статус у платформы | `sync.refresh(id)`, по расписанию — `sync.refresh_many(...)` |
| автоматически по ошибкам платформы | `Service(error_classifier=...)` |

Подробно — [Состояния](04-states.md).

### Аренда

```python
pool = space.pools.define("senders", service=TELEGRAM, tags=["sender"], reserve=2)
async with pool.lease(for_operation="send_message", wait=30) as lease:
    session = await lease.session()
    async with lease.operation("send_message", key=f"send:{job.id}"):
        await client.send(...)
await space.pools.revoke(identity_id, reason="зависший воркер", actor="admin")
await space.pools.revoke_lease(lease_id, reason="зависший воркер", actor="admin")  # одна аренда из нескольких
```

Метод `eligible_count` класса `Pool` возвращает полную пригодную ёмкость пула, включая аккаунты
под живой арендой:

```python
capacity = await pool.eligible_count(
    for_operation="send_message",
    among=eligible_ids,
    require_quota=True,
    limit=1_000_000,
)
```

| Поле `EligibleCapacity` | Значение |
|---|---|
| `eligible` | Все пригодные identity: `free + leased` |
| `free` | Identity, которые можно арендовать сейчас |
| `leased` | Пригодные identity под живой эксклюзивной арендой |
| `reserved` | Часть полной ёмкости, удерживаемая `reserve` пула |
| `allocatable` | Ёмкость для распределения внешним контуром: `eligible - reserved` |

`among` принимает коллекцию UUID, SQLAlchemy `Select` или callable от `Identity`. Используйте
одинаковый `among`, `for_operation` и `require_quota` при подсчёте и аренде. Callable сначала
читает identity постранично и подходит только для небольших парков. PostgreSQL-интеграциям
следует передавать SQL-подзапрос.

`limit` ограничивает отдельно счётчики `free` и `leased`. Если любое значение достигло `limit`,
результат насыщен и может быть меньше фактического размера парка. `require_quota=True` требует
`for_operation`, иначе метод бросает `ValidationFailed`.

Журнал воркера и список пулов для админки:

```python
page = await space.admin.lease_logs(lease_id, min_level=logging.WARNING, after=None, limit=100)
activity = await space.admin.pool_activity(period=timedelta(days=7))
```

`space.admin.lease_logs` читает записи `ih_lease_logs` одной аренды и возвращает
`LeaseLogPage(items, next_after)` из `identity_hub.read.leases`; запись — `LeaseLogItem` с `id`,
`ts`, `level`, `level_name`, `message` и `fields`. `space.admin.pool_activity` возвращает
`PoolActivity(generated_at, since, pools)` из `identity_hub.read.overview` с элементами
`PoolActivityItem`: `pool`, `service`, `active`, `acquired`, `last_acquired_at`. Пул без аренд за
период в списке не виден.

Подробно — [Аренда](07-leases.md).

### Лимиты на действия

| Лимит | Где | Как |
|---|---|---|
| квота N за окно | сервис | `OperationRule(quotas=(Quota(20, timedelta(hours=1)),))` |
| частота запросов | сервис/аренда | `Service(throttles={"api": Throttle(...)})`; `await lease.throttle("api")` |
| допуск по статусу и верификации | сервис | `OperationRule(standing=..., needs_auth=..., verified=..., tiers=...)` |
| отдых после серии операций | пул | `pools.define(..., pacing=Pacing(work=Quota(...), pause=(15, 40)))` |
| резерв для приоритетной работы | пул | `pools.define(..., reserve=N)`; разово `pool.lease(keep_free=N)` |
| кооперативная уступка срочной работе | пул | `pools.define(..., priority=N, yield_grace=...)`; разово `pool.lease(priority=N, on_yield_requested=...)`; флаг `lease.yield_requested` |
| пауза по требованию платформы | операция | `await op.cool_down(seconds)` или `Fault(retry_after=...)` |
| карантин за ошибки | сервис | `quarantine_threshold` + `ErrorClassifier` |

Подробно — [Лимиты](08-limits.md).

### Прокси

```python
proxy, created = await space.proxies.ensure("socks5://user:pass@1.2.3.4:1080", group="residential")
result = await space.proxies.create_many(urls, group="residential", on_conflict="skip")
page = await space.proxies.list(group="residential", status="alive")
TELEGRAM = Service(..., proxy_policy=ProxyPolicy(group="residential", sticky=True))
await space.proxies.recheck_due(checker)
```

Подробно — [Прокси](09-proxies.md).

`ProxyPolicy.binding` принимает `ProxyBindingPolicy(mode="deferred", bind_when=..., unbind_when=...)`.

При пропущенном `ProxyPolicy.on_proxy_down` закреплённый включённый прокси сохраняется независимо
от здоровья. `Proxy.checked_at` доступен при чтении прокси; `None` у нового прокси соответствует
отображаемому статусу «Не проверен».

`proxies.get_rules` принимает `service` и необязательный `pool`, возвращает `ProxyRuleSnapshot` с итоговыми
правилами, картой `sources` и ревизией сохранённых правил (0 до первого сохранения).
`proxies.save_rules` принимает `service`, `rules`, `revision`, `actor` и необязательный `pool`,
заменяет переданные блоки
целиком. Устаревшая ревизия даёт `ConcurrentModification`, блок из кода — `ValidationFailed`.
Указанный `pool` добавляет его переопределения к проверке и итоговому снимку.
`get_rules(..., impact=True)` и `save_rules(..., dry_run=True)` заполняют `ProxyRuleSnapshot.impact`
(`ProxyRulesImpact`: `gain`, `lose`, `waiting`, `missing_proxies`, `free_slots`); `dry_run` ничего
не сохраняет.

`proxies.replace_down(service, *, actor, reason=..., dry_run=False)` переводит аккаунты сервиса
с включённых неработающих прокси на свободные подходящие и возвращает `ProxyReplacement`
(`affected`, `replaced`, `kept`, `free_slots`, `after_hours`, `oldest_down_since`, `changes` из
`ProxyReplacementChange`, `dry_run`). Расчёт и выполнение — одна функция: `dry_run` откатывает её
транзакцию. `proxies.delete_down(*, actor, group=None)` удаляет до 1000 прокси `quarantined` и
`dead` без пар, резервов и аренд и возвращает `ProxyDeleteManyResult`.
Срок `ProxyReplacementRule.after_hours` применяется при выдаче: после него аккаунт получает
другой подходящий прокси, без подходящих — прежний.
`ProxyAccountStatusRules` задаёт `bind`, `hold` или `unbind` для каждого `AccountStatus` и
превращается в `ProxyRuleSnapshot.binding` вместе с `ProxyPolicy.binding` из кода.
`ProxyAfterUnbindRule` после снятия пары по этим правилам возвращает прокси в группу, даёт ему
отдых (`resting_until`) или выключает его. Действия по статусу на группе без строгого учёта мест
`save_rules` отклоняет с подсказкой о `configure_group`.

`ProxyRules` содержит блоки `ProxyRuleBlock` и принимает `ProxyAssignmentRule`, список
групп, `ProxyFilters`, `ProxyAccountStatusRules`, `ProxyReplacementRule` и `ProxyAfterUnbindRule`.
`ProxyPolicy.rules` объявляет блоки из кода. `ProxyPolicy.initial` перечисляет блоки, которые
можно переопределить сохранёнными значениями.
`ProxyRuleSource` принимает `pool`, `service`, `saved`, `pool_initial`, `service_initial`
и `default`. Сохранённая ревизия общая для сервиса во всех пространствах.
Блок `assignment` задаёт предел для аккаунтов одного сервиса. При новом назначении Hub
учитывает и общий предел прокси, доступ группы, фильтры, порядок групп и `resting_until`.
Условия строятся через `RegionIn(region, states={...}, key=...)`, `AllOf(*rules)`, `AnyOf(*rules)`.
Пустые композиции запрещены; неизвестный факт не удовлетворяет условию. У `auth` ключ по умолчанию
`default`, у `verification` обязателен объявленный фактор. Правила поддерживают строгий JSON roundtrip
через `ProxyBindingPolicy.to_dict()` / `ProxyBindingPolicy.from_dict()`; неизвестные поля отвергаются.
Для `immediate` нельзя задавать `bind_when`, а `binding` требует `sticky=True` и эксклюзивную аренду.

`await space.proxies.get_group(name)` возвращает `ProxyGroup` с полями `name`, `capacity_accounting`,
`revision`, `title`, `access`, `provider_url`, `default_kind`, `created_at` и `updated_at`.
`create_group` принимает ключ и необязательные `title`, `access`, `provider_url`, `default_kind`.
`update_group` принимает ключ и те же поля метаданных, оставляя пропущенные поля как есть.
`list_groups` возвращает группы пространства по ключу. `delete_group` удаляет пустую группу,
для непустой возвращает `ValidationFailed`. Команды изменения групп используют собственную
транзакцию. Ревизия группы отражает смену режима учёта.

`Proxy` и административная карточка прокси показывают `kind`, `country`, `country_source`,
`down_since`, `resting_until`. `create`, `ensure` и записи `ProxyCreate` принимают тип,
страну и источник. В `create`, `ensure` и `create_many` общий предел по умолчанию равен 3.
Запись `ProxyCreate` с пропущенным `max_identities` наследует предел пачки.
Явное `max_identities=None` создаёт прокси без общего предела.

Метод `proxies.check` принимает те же URL и записи `ProxyCreate`, что и `create_many`, и
возвращает `ProxyCheckResult` без сохранения данных. В `items` лежат `ProxyCheckItem` в порядке
входа с `index` от нуля и `match` из набора `new`, `existing`, `duplicate`, `error`.
Для `existing` заполнены `id` и `group`, для `duplicate` — `duplicate_of` (индекс первой
строки), для `error` — сообщение в `error`. Поля `country` и `country_source` показывают страну
строки в том виде, в каком её получит запись. Страну по базе IP добавляет модуль
`identity_hub.geo` (`GeoDatabase`, `with_countries`, `assign_countries`; база скачивается
сама, если файла нет: `await GeoDatabase().ensure()`), см.
[раздел о прокси](09-proxies.md#страна-по-базе-ip).

`proxies.create_many` с `on_existing="update"` обновляет переданные пароль, тип и страну
при совпадении отпечатка, учитывая точность источника страны. Первая строка с данным
отпечатком применяется, повторы пропускаются. В `ProxyCreateManyResult` изменённые
прокси доступны в `updated`. Событие `proxy.updated` использует переданный `actor`
(по умолчанию `"import"`).

`update` изменяет эти три поля, а также `max_identities`; для очистки поля
передайте `None`. При изменении адреса прежняя страна сбрасывается. `list` и `ProxyFilters`
фильтруют по `kind` и `country`, `ProxyFilters` также по протоколу `scheme`. Для неограниченного прокси `max_identities`,
`available_capacity` и `capacity_utilization` равны `None`. Ёмкость группы также
неограниченна, если в ней есть хотя бы один такой прокси.

`configure_group(name, capacity_accounting="bindings" | "allocations", actor=..., reason=...)`
сохраняет общий режим группы; изменение режима требует drain аренд пространства и собственной
транзакции. Вызов через `using(session)` запрещён. Повтор того же режима не меняет revision и
не создаёт повторного события. Режим `allocations` конвертирует существующие привязки в ledger
без увеличения занятой ёмкости; физически переполненная группа не переключается.
`wait=timedelta(...)` ждёт окончания живых аренд, повторяя попытку каждые 0,2 с; без `wait`
отказ приходит сразу (`ValidationFailed`). Выдачу на время ожидания стоит остановить: новые
аренды продолжают выдаваться.

`proxies.rebind(identity_id, proxy_id, actor=..., reason=..., expected_binding_id=None)` — явное
доверенное назначение администратора. Оно проходит общий allocator; заполненный proxy не меняет
старую привязку. `unbind(identity_id, actor=..., reason=..., expected_binding_id=None)` снимает пару.
В режиме allocations используемый proxy удерживает место в draining до завершения аренды.
`expected_binding_id` защищает новую пару от поздней команды с ID предыдущего назначения;
несовпадение даёт `ProxyAssignmentConflict(reason="assignment_changed")`.
`proxies.assign(identity_id, actor=..., reason=...)` выбирает прокси по правилам сервиса, как
выдача, и назначает его сейчас; возвращает id прокси, нет места — `LeaseUnavailable`.
`disable(..., unbind=True)` отменяет и резервы выключаемого proxy. Изменение endpoint/credentials
строгого proxy требует drain. `move` сохраняет режим учёта; для его смены используют configure_group.
Обычный импорт deferred-сервиса с `ImportRecord.proxy` отклоняется с `confirmation_required`;
аккаунт можно импортировать без proxy.

Для переноса уже проверенных привязок `imports.run`, `run_files` и `stage` принимают
`proxy_binding="trusted", proxy_binding_reason="причина доверия"` с непустым actor.
Это явная административная команда, которая не доказывает валидность аккаунта. Параметры задаёт
вызывающий код; поле из импортируемого файла не включает этот режим. Фоновый импорт сохраняет
решение в сохранённом задании. Дедупликация URL использует режим фактической группы proxy;
strict-импорт учитывает резервы и draining. Нехватка места отклоняет соответствующую запись и
зависимые от неё связи, сохраняя независимые записи пачки.

Удаление строгого proxy требует отсутствия живых uses, даже с `unbind=True`. Удаление аккаунта
с `revoke=True` завершает его назначения вместе с отзывом аренды в одной транзакции. Завершённые
назначения сохраняют поколения и исходные ID после удаления ресурсов до штатного retention.
Doctor сверяет три счётчика под proxy-lock по ledger; истёкший use сам по себе не обнуляет занятость.

В группе `allocations` публичный acquire создаёт lease и назначение одной транзакцией.
`ProxyBindingPolicy(mode="deferred")` выдаёт временный резерв, сохраняя постоянную пару до
подтверждения. Новая декларация требует явного opt-in группы; в `bindings` она отклоняется.
`binding=None` с `sticky=True` закрепляет сразу, `sticky=False` использует временное назначение.
Прежняя собственная привязка может использоваться без второго места, даже когда proxy заполнен.
Строгая выдача поддерживает только exclusive-аренды.

У Lease доступны `proxy_allocation_id` и `proxy_assignment_state` — снимок назначения при выдаче.
Обычный release закрывает reserved/draining и сохраняет bound. Snapshot Service/policy этой
аренды не меняется от другого acquire через тот же Pool. Replay возвращает выданные proxy/allocation
из аренды, включая draining после административной замены пары. Другая политика/revision под
тем же ключом даёт IdempotencyConflict; истечение ключа раньше живой аренды не снимает проверку.

`await lease.confirm_proxy(reason="application_check_accepted")` закрепляет только выданный proxy.
Метод проверяет живую аренду, поколение привязки, актуальность политики, здоровье proxy и правила.
Возвращает `ProxyAssignment(allocation_id, identity_id, proxy_id, state, updated_at)`; повтор сохраняет
тот же результат без второго места и события. `bind_when` ограничивает и ручное подтверждение,
совпавший `unbind_when` запрещает его. Потеря аренды или изменение поколения не обходятся повтором.

Для одной фиксации результата checker и назначения используйте явную транзакцию приложения:

```python
async with sessions() as db, db.begin():
    await space.using(db).identities.observe(identity_id, observation, actor="checker", source=source)
    assignment = await lease.using(db).confirm_proxy(reason="application_check_accepted")
```

Сетевая проверка завершается до входа в транзакцию. Адаптер `lease.using(db)` поддерживает только
подтверждение; acquire, heartbeat и release остаются самостоятельными. Он не обновляет snapshot
исходного Lease, даже после commit. Возвращённый DTO описывает результат внутри транзакции;
rollback отменяет состояние, назначение, счётчики и события вместе. Самостоятельный confirm
обновляет snapshot Lease после успешной фиксации.

Release, revoke и принудительный yield закрывают reserved/draining, сохраняя bound. Истечение
TTL или max_hold освобождает резерв при обработке expire либо повторном захвате аккаунта.
Heartbeat продлевает use через canonical lease и не выходит за max_hold. Смерть процесса не
превращает резерв в постоянную привязку. Групповой sweep вне выбранного аккаунта ещё не подключён.

Встроенные login/verify/adopt/revalidate/sync применяют `bind_when` после принятой проекции и до
освобождения своей аренды. Пин, устаревший факт или sticky-отказ не заменяются сырым verdict.
Правила видят итоговые session/auth/lifecycle составной команды. Совпавший `unbind_when` имеет
приоритет, снимает постоянную пару и отменяет резерв замены. Observe/override, импорт обновления,
timer-переходы и классифицированные ошибки применяют снятие по принятому состоянию.
Обычный acquire по уже хорошему состоянию не считается новой проверкой.

Конфликт поколения после административной замены сохраняет verdict без изменения новой пары.
В результате provider operation доступен безопасный `proxy_assignment` с outcome и allocation_id.
Потеря lease fence или provider claim отклоняет всю проекцию, включая подтверждение.

Смена правил сервиса не запускает массовую отвязку. Для выбранных аккаунтов выполните явное
согласование существующих назначений:

```python
result = await space.proxies.reconcile_bindings(
    identity_ids,
    service="site-a",
    actor="operator",
    reason="apply updated proxy rules",
    atomic=True,
)
```

Команда возвращает `BatchResult[UUID]`, поддерживает `using(session)` и ограничена 1000 identity.
Она сохраняет адрес, поколение пары и занятый слот; совпавший `unbind_when` снимает пару и отменяет
резерв замены, оставляя живое использование в draining. Reconcile не создаёт привязку и не подтверждает
резерв по уже подходящему состоянию. Повтор тех же правил и revision не меняет snapshot и не создаёт событие.

`proxy_policy=` задаёт новый override пула явно; он компонуется с текущим Service. Если его не передать,
применяются только текущие сервисные правила. Прежняя нормализованная композиция не подставляется
автоматически. `expected_service_revision=` проверяет revision runtime-сервиса; для static Service
параметр не нужен. `expected_bindings={identity_id: binding_id}` защищает от запоздалой команды и должен
покрывать все выбранные identity. Без него команда явно работает с текущими поколениями.

Новая политика устаревает доказательство проверки, начатой до reconcile. Её confirm возвращает
`policy_changed`; встроенная проекция сохраняет verdict с этим исходом без изменения назначения.
Replay acquire восстанавливает тот же ресурс и прежнее доказательство, не обновляет его права.
Даже смена A → B → A не восстанавливает старую проверку. После rollback внешней транзакции
прежняя политика и доказательство восстанавливаются вместе. Аудит — `proxy.binding.policy_reconciled`;
изменение самой пары дополнительно даёт `proxy.binding.changed`.

Статус реализации PA4.2: правила, reconcile, recovery и наблюдаемость подключены.
Итоговый аудит совместимости, гонок и нагрузки ещё в работе; фича целиком не завершена.
Группы `bindings` сохраняют прежний режим учёта.

Автоматический promotion требует нового принятого факта из удовлетворённой ветки `bind_when`.
В `AllOf` остальные факты могут служить прежними предусловиями; в `AnyOf` новая не совпавшая
ветка не подтверждает другую, совпавшую только по старому состоянию. Значение доказанного факта
должно сохраняться в итоговом снимке. Поэтому технический retry/cooling не подтверждает резерв
по прежнему `auth=authenticated`. Если приложение явно задаёт критерий по cooling или принятому
standing, такой факт может подтвердить резерв. `verify_session` доказывает проверенный слот;
`adopt_session` дополнительно принимает canonical auth/lifecycle. Pin/stale не дают доказательства.
Явный `confirm_proxy` остаётся доверенным решением приложения после собственной проверки.

### Очистка назначений прокси

```python
closed = await space.maintenance.cleanup_proxy_allocations(limit=100, group="checker")
```

Один вызов сверяет до `limit` прокси, рассматривает до `limit` незавершённых назначений
и до `limit` открытых записей истории.
`limit` — целое число от 1 до 1000; `group=None` охватывает пространство. Метод возвращает число
освобождённых назначений. Сверка счётчиков относится только к группам с учётом `allocations`.
Три короткие собственные транзакции не входят в `using(session)` вызывающего. Курсоры проходят
фиксированный диапазон ID; занятые строки пропускаются, а следующий цикл возвращается к ним.
Отсутствие закрытых строк в одном вызове не означает конец обхода.

Живой canonical lease удерживает reserved/draining; подтверждённый binding остаётся после expiry.
Очистка перепроверяет lease под блокировками: продление и confirm не теряются. Независимого TTL
резерва нет. Фоновый maintenance сначала завершает истёкшие lease/history, затем выполняет recovery
в новых транзакциях. При `no_proxy` acquire один раз пробует малую пачку recovery целевой группы
после отката неудачной выдачи. Если пачки недостаточно, возможен временный отказ до следующего прохода.

Retention удаляет released только после `max(lease_history, operation_keys)`, когда не осталось
сохранённой истории, binding или живого использования. Закрытый pointer `ih_leases` не удерживает
назначение бесконечно. Старый lease после удаления tombstone по-прежнему не проходит fence.

Если canonical row уже потерян или заменён другим lease ID, managed use в открытой истории
закрывается с `end_reason="lost"` и журнальным `lease.lost` с reason orphaned. Binding сохраняется.
Наличие той же canonical generation, даже expired, оставляет закрытие обычному expire. Время
orphan-закрытия — время обнаружения, а не восстановленный из heartbeat TTL. Метод возвращает число
освобождённых ledger-слотов; закрытая history отдельно учитывается как proxy_history в maintenance.

### Чтение занятости прокси

`proxies.list()` и `admin.proxy_detail/overview()` возвращают `bound_count`, `reserved_count`,
`draining_count`, `occupied_count`, `available_capacity`, `capacity_accounting`, `cleanup_pending_count`.
`occupied_count` — сумма трёх состояний; expired reserve продолжает занимать место до cleanup.
`cleanup_pending_count` считает reserved/draining без живого canonical use. Свободная физическая
ёмкость сама по себе не означает пригодность прокси: здоровье и `enabled` проверяются отдельно.
`proxies.get/create/ensure/update` сохраняют краткий DTO без счётчиков; для них новые поля — None.

В read-схеме v6 `hub.read.proxy_bindings` содержит только постоянные пары и nullable `binding_id`
(у legacy-пары поколения нет). `proxy_allocations` показывает reserved/bound/draining/released с
ID назначения, identity/proxy, owner lease ID и временем. `proxy_groups` содержит режим и revision;
у прежней группы без строки конфигурации подразумевается bindings. `leases` и `lease_history`
содержат `proxy_allocation_id`. Фильтр по space_id остаётся обязанностью SQL-запроса приложения.
Policy JSON, fingerprint, lease token и credentials в selectable не входят.

MetricsHook получает gauges `identity_hub_proxy_slots{space,group,state}` для bound/reserved/draining/
occupied и `identity_hub_proxy_cleanup_pending{space,group}`. Сбор выполняет dispatcher, его можно
вызвать через обычную работу диспетчера; на heartbeat новых запросов не добавляется. Gauge каждой
группы отражает снимок чтения, а не атомарный снимок всех пространств. Отказы попыток используют
`identity_hub_failures_total{space,service,scope,reason}` со scope proxy_acquire/proxy_confirm/
proxy_finalization; reason различает no_proxy/policy_changed/assignment_changed и прочие причины.
Этот счётчик описывает попытки и не откатывается с командой приложения.

Зафиксированные переходы дают идемпотентные аналитические ряды `proxy.reservations.created`,
`proxy.reservations.confirmed`, `proxy.reservations.released`, `proxy.allocations.draining`,
`proxy.allocations.released`, `proxy.expirations`. Пары `.sum`/`.count` для
`proxy.reservation_seconds` и `proxy.cleanup_delay_seconds` позволяют получить среднюю длительность
резерва и задержку очистки после canonical expiry. Доступ: `space.analytics.series`, измерения
service/group. Они строятся из committed outbox; повтор обработки не увеличивает значения.
Expiry-счётчик относится к освобождённым временным слотам; постоянный binding после expiry не снимается.

### Пакетные команды

Команды над множеством (`identities.activate_many`, `retire_many`, `restore_standing_many`,
`override_many`, `delete_many`; `proxies.delete_many`, `override_many`, `set_enabled_many`, `rebind_many`,
`proxies.move_many`, `proxies.update_many`, `proxies.unbind_many`, `proxies.assign_many`) возвращают
`BatchResult`: `applied` — ключи применённых сущностей, `rejected` — список `BatchRejection`
(`key`, `code`, `message`). Пачка — одна транзакция, до 1000 ключей; ключи блокируются по
возрастанию. Параметр `atomic=True` отменяет пачку при первом отказе.

`proxies.update_many(ids, kind=..., country=..., actor=...)` задаёт тип или страну (источник
`manual`), `set_enabled_many(..., unbind=True)` при выключении отвязывает аккаунты.
`proxies.recheck_many(ids, checker, actor=...)` проверяет выбранные прокси функцией проекта,
включая рабочие, и возвращает `RecheckReport`; `recheck_group(..., include_alive=True)` делает
то же для всей группы. Отбор id прокси по условиям списка для таких команд —
`admin.proxy_selection(filters=ProxyFilters(...), limit=1000)`: больше `limit` даёт
`ValidationFailed`.

### Вход, верификация, связи, данные, секреты, импорт

```python
verification = await space.auth.verify_session(
    identity_id,
    "cookie-1",
    actor="operator",
    expected_revision=identity.revision,
)
adoption = await space.auth.adopt_session(
    identity_id,
    "cookie-1",
    actor="operator",
    activate=True,
    expected_revision=identity.revision,
)
outcome = await space.auth.login(identity_id)             # LoginOutcome.SUCCEEDED / CHALLENGED / FAILED
await space.auth.answer_challenge(challenge_id, "12345", actor="operator")

await space.verifications.review(identity_id, "kyc_id", "approve", actor="admin", reason="ok")

await space.links.add(tg_id, "recovery_email", mail_id, actor="operator")
record = await space.data.load(identity_id, "farm.warmup", Warmup)

creds = await space.secrets.reveal(identity_id, SecretRef.CREDENTIALS)
report = await space.imports.run(service=TELEGRAM, records=records, actor="operator")
```

`ImportProblem` можно передавать вместе с `ImportRecord` в обычном или асинхронном потоке.
Проблема чтения попадает в `ImportReport.failed` как пара `(source, message)`.

`imports.check` принимает такой же поток и возвращает `ImportCheckReport` без записи в хранилище.

`imports.stage` принимает `merge_sessions="keep"` или `"replace"`, как и `imports.run`.
В `records` лежат `ImportCheckRecord` в порядке чтения, в `problems` — ошибки источника.
У записи есть `external_ref`, `match` (`new`, `existing`, `duplicate`, `other_space` или `None`
при отказе подготовки), `identity_id` для совпадения в этом пространстве, `reason` и `errors`.
При `on_existing="update"` поле `changed_fields` содержит кортеж имён полей верхнего уровня,
которые изменятся у существующего аккаунта. В остальных случаях кортеж пуст.
У каждого `ImportFieldError` есть `path` и `message`. Пустой путь обозначает ошибку всей записи.
Проверка ищет повторы и цели связей во всём входе. `run` делает это в пределах каждой пачки
и учитывает уже записанные аккаунты предыдущих пачек.

`OnExisting.UPDATE` (`"update"`) доступен в `run`, `run_files`, `check` и `stage`.
`ImportRecord.clear` — необязательное множество путей очистки, по умолчанию `frozenset()`.
Допустимы `note`, `profile.<ключ>`, `attributes.<ключ>`, `labels.<ключ>` и `tags.<тег>`.
Правила слияния и примеры описаны в [разделе об импорте](03-accounts.md#частичное-обновление-при-импорте).

`Service.sources` — кортеж источников `AccountSource`. `imports.read_source` принимает сервис,
индекс с нуля или точное название источника, `Upload` с путями к файлам, параметры Pydantic и
`timeout` в секундах (по умолчанию 60, `None` снимает предел). Ошибка параметров при начале
чтения поднимает `ValidationFailed`. Ошибка чтения или истечение времени даёт `ImportProblem`
с названием источника и местом последнего элемента, если он был. Место записи — её
`external_ref`, место проблемы — её `source`. Поток можно передать в `imports.check` или
`imports.run`. При досрочном выходе из собственного цикла закройте поток через
`contextlib.aclosing`. `run_source_sync` выполняет синхронный шаг источника в рабочем потоке.

`verify_session` возвращает `SessionVerificationResult`; его `outcome` — `VALID`, `INVALID`,
`CHALLENGED` или `FAILED`. `adopt_session` возвращает `SessionAdoptionResult` с исходами
`ADOPTED`, `INVALID`, `CHALLENGED`, `FAILED`, итоговыми `auth` и `lifecycle`. `retryable=True`
отличает технический сбой от доказанной невалидности. Оба метода выполняют сетевой
`Service.probes.auth`; одноимённые методы `space.secrets` сети не вызывают и вручную меняют
только validity metadata.
