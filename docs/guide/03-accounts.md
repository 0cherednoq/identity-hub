# 3. Аккаунты

Identity, или аккаунт, — учётная запись во внешнем сервисе. Все операции — в неймспейсе
`space.identities` (и соседних `space.imports`, `space.secrets`, `space.links`, `space.data`).
Пространство создаётся явно — `space = await hub.spaces.ensure("production", "Production")` — и
дальше берётся по slug: `hub.space("production")`. Если пространства нет, первая операция с
`hub.space(...)` даёт `NotFound`: опечатка в slug не создаёт пустое пространство.

Чтение возвращает лёгкий DTO `Identity` без секретов: `id`, `service`, `external_ref`,
регионы (`lifecycle`, `standing`, `auth`, `availability`), `verified_factors`, `tags`,
`labels`, `profile`, `attributes`, `note`, `revision`, `created_at`,
`updated_at`.

`revision` — число команд, изменивших аккаунт: у нового аккаунта 1, каждая команда изменения
добавляет 1, сколько бы событий она ни записала. Захват аренды и операции
ревизию не меняют, команда без реальных изменений — тоже. Ту же ревизию несут события команды
([События](10-events.md#событие)) и колонка `hub.read.identities.c.revision`.

### Повтор замены секрета: `idempotency_key`

`secrets.replace_credentials` и `secrets.replace_session` принимают `idempotency_key`. Повтор с
тем же ключом и теми же данными ничего не пишет (нет второго события и новой ревизии), с другими
данными — `IdempotencyConflict`. Отпечаток команды учитывает SHA-256 от значения доступа.
Ключ живёт `Retention.operation_keys`.

```python
await space.secrets.replace_credentials(
    identity_id, {"phone": "+1...", "password": new_password}, actor="ops", idempotency_key=request_id
)
```

### Параллельные правки: `expected_revision`

Каждая команда изменения аккаунта принимает `expected_revision` — ревизию, которую видел
оператор. Если аккаунт с тех пор изменили, команда ничего не пишет и бросает
`RevisionConflict` (`expected_version` — переданная ревизия, `actual_version` — текущая):

```python
card = await space.identities.get(identity_id)
try:
    await space.identities.update(
        identity_id, labels={"owner": "ops"}, actor="admin", expected_revision=card.revision
    )
except RevisionConflict:
    ...  # перечитать карточку и показать оператору свежее состояние
```

Параметр есть у `identities.update`, `replace_*`, `add_tags`/`remove_tags`/`set_tags`,
`set_note`, `delete`, `activate`, `retire`, `set_lifecycle`, `restore_standing`, `override`,
`unpin`, `secrets.replace_credentials`/`replace_session`, `links.add`/`remove` и
`verifications.requirements.add`/`resolve`, `verifications.review`. Без параметра (`None`) команда
применяется безусловно. Проверка идёт под блокировкой строки аккаунта в транзакции команды: из
двух команд с одной ревизией проходит одна. В `space.using(session)` конфликт откатывает только
savepoint команды, транзакция приложения продолжается.

## Получить

```python
identity = await space.identities.get(identity_id)                         # или NotFound
identity = await space.identities.find(identity_id)                        # или None
identity = await space.identities.get_by_ref("telegram", "+12025550123")   # по идентификатору платформы
identity = await space.identities.find(service="telegram", external_ref="+12025550123")

card = await space.identities.card(identity_id)
card.regions, card.verifications, card.lease, card.proxy, card.quotas, card.open_challenge

found = await space.identities.get_many(ids)        # {id: Identity} одним запросом, до 1000
found[identity_id].lifecycle, found[identity_id].standing, found[identity_id].auth
card.eligible, card.blockers        # можно ли сейчас работать и что мешает
```

`get` — для кода, который работает с полями identity; `card` — тяжёлая карточка со
состоянием, квотами, арендой и связями.

### Список и поиск

```python
from identity_hub import IdentityFilter

page = await space.identities.list(
    IdentityFilter(service="telegram", standing=["banned", "frozen"], tags=["parser"]),
    limit=100,
    count=True,
)
page.items, page.next_cursor, page.total   # total — точно до 1000, больше — 1001; точное — count()
page = await space.identities.list(IdentityFilter(service="telegram"), after=page.next_cursor)

total = await space.identities.count(IdentityFilter(lifecycle="ready"))
page = await space.identities.search("service:telegram standing:banned farm:eu-1")
```

`list` принимает структурированный фильтр (внутри поля со списком — ИЛИ, между полями — И),
`search` — строку запроса:

| Выражение | Что ищет |
|---|---|
| `service:telegram` | сервис |
| `lifecycle:ready`, `standing:banned`, `auth:session_invalid`, `availability:cooling` | значение региона; повтор ключа = ИЛИ |
| `status:active` | `ready` и standing `good`/`limited` |
| `tag:parser` | тег; несколько `tag:` — все сразу |
| `farm:eu-1` | метка или поле `filterable_profile` |
| UUID | точный id |
| `id:9f3c2a` | окончание id (шестнадцатеричные цифры без дефисов, от 3 символов) |
| слово от 3 символов | подстрока в `external_ref`, заметке, метках, `searchable_profile` |

Поля из `filterable_profile` могут иметь вложенные пути, например `fingerprint.browser`.
И `IdentityFilter(profile={"age": 25, "vip": True})`, и поиск `age:25 vip:true` приводят
значения к типам модели профиля. Каждый выбранный сервис проверяет значение по своей схеме.
Сервис, для которого значение неприменимо, не даёт результатов. Если значение не подходит
ни одному из выбранных сервисов, запрос возвращает `ValidationFailed`.

Строка запроса — не длиннее 1000 символов и не больше 50 условий; иначе `ValidationFailed`.

Страница для админки `space.admin.account_page(query, options=AccountSearchOptions(sort_by=...))`
сортирует по `created_at`, `external_ref`, `service`, регионам, `error_score`, `last_leased_at`,
`synced_at`, `eligible`, `leased`, `verification_tier` или по полю профиля — `profile:<key>` для
ключа из `filterable_profile`, в том числе вложенного. Числа и `Decimal` сортируются
по числовому значению, даты по календарю, дата и время по UTC. Остальные скалярные поля
сравниваются как текст по кодам символов. Аккаунты без значения и с некорректным значением идут в
конце. Если у выбранных сервисов поле имеет разные типы, запрос возвращает `ValidationFailed`.
Курсор `after` хранит значение в типе сортировки и идентификатор аккаунта. Курсор для другой
сортировки или с неподходящим типом значения даёт `ValidationFailed`.
При `count=True` счётчик `total` точный, в том числе для выборок больше 1000 аккаунтов.

Дополнительные условия передаются через `AccountSearchOptions`:

- `has_proxy` проверяет наличие назначения, `proxy_status` выбирает одно или несколько состояний
  назначенного прокси из `ProxyStatus`.
- `proxy_country` выбирает по «или» страны назначенного прокси. Например,
  `frozenset({"DE", "none"})` включает аккаунты с прокси из Германии, без прокси и с прокси без
  указанной страны. Каждый код должен состоять из двух заглавных латинских букв. Неверный формат
  даёт `ValidationFailed`. В HTTP-запросах `accounts/query` и `accounts/facets` передавайте массив
  `filters.proxy_country`, например `["DE", "none"]`.
- `account_status` выбирает по «или» единый статус аккаунта (раздел «Статус аккаунта» ниже).
  Неизвестный код даёт `ValidationFailed`. В HTTP — массив `filters.account_status`.
- `credentials_rejected` проверяет наличие записи credentials, для которой текущее состояние
  доступа — «отклонено». Отключённые, отозванные и просроченные записи исключаются.
- `verified` выбирает давность последней успешной проверки по всем неотозванным credentials
  и сессиям аккаунта. `day` — до 24 часов включительно, `week` — больше 24 часов и до 7 дней
  включительно, `older` — больше 7 дней, `never` — успешных проверок нет. Значения объединяются по «или».
- `auth_lost_from` и `auth_lost_to` ограничивают дату перехода в текущее состояние входа
  полуинтервалом `[from, to)`. Аккаунты с выполненным входом исключаются.

Неизвестные значения `proxy_status` и `verified` дают `ValidationFailed`.

### Числа по блокам фильтров

```python
from identity_hub.read.search import AccountSearchOptions

options = AccountSearchOptions(has_proxy=False, proxy_status=frozenset({"alive"}))
facets = await space.admin.account_facets(
    "auth:authenticated", options=options, blocks=["proxy", "auth", "leased"]
)
```

В примере выбраны аккаунты без прокси или с прокси в состоянии `alive`. Варианты внутри блока
объединяются по «или», условия разных блоков — по «и». Число варианта учитывает все условия
поиска, кроме текущего выбора в его блоке. Например, числа блока `auth` учитывают выбранные
прокси, а числа блока `proxy` — фильтр `auth:authenticated`. Поиск по адресу или ID прокси
(`options.proxy`) применяется ко всем блокам.

Допустимые блоки — `lifecycle`, `standing`, `auth`, `availability`, `proxy`, `leased`,
`has_override`, `proxy_country`, `account_status`. У `proxy` есть `none` и состояния из `ProxyStatus`,
у `account_status` — пять кодов `AccountStatus`,
у `leased` и `has_override` — `yes` и `no`. Блок `proxy_country` возвращает страны прокси
пространства, в том числе неназначенных, выбранные коды и `none`, включая значения с нулём.
В `view-options` этот блок доступен сервисам с политикой прокси. Пустой список
блоков даёт только точный `total` и пустой словарь `blocks`. Неизвестный блок даёт
`ValidationFailed`.

При тайм-ауте PostgreSQL (`timeout` в секундах, по умолчанию 2) результат содержит
`blocks=None` и `timed_out=True`. Библиотека пробует отдельно получить точный `total`
с тем же лимитом времени на запрос. Если и он истёк, `total` равен 0.

## Создать

```python
from identity_hub import IdentityCreate, Lifecycle

spec = IdentityCreate(
    service=TELEGRAM,
    external_ref="+12025550123",                  # идентификатор на платформе, 1–256 символов
    credentials={"phone": "+12025550123", "api_id": 1, "api_hash": "..."},
    session={"auth_key": "..."},                   # слот "default"; можно не передавать
    profile={"country": "US"},
    attributes={"device": "Pixel 7"},
    tags=["parser", "warm"],
    labels={"farm": "eu-1", "batch": 17},
    note="куплен у поставщика X",
    lifecycle=Lifecycle.READY,                     # по умолчанию PROVISIONING
)
identity = await space.identities.create(spec, actor="importer")        # уже есть → AlreadyExists
identity, created = await space.identities.ensure(spec, actor="importer")  # get-or-create
```

Что важно знать:

- **Уникальность.** Identity уникален по `(service, normalized_ref)` во всём хабе, а не только в
  пространстве: тот же номер в другом пространстве даёт `AlreadyExists`. `normalized_ref` — результат
  `Service.normalize_ref(external_ref)`; `external_ref` хранится как ввели. Подробнее — «Нормализация
  external_ref» ниже.
- **`ensure` ничего не обновляет.** Если identity уже есть, он возвращается как есть с
  `created=False`. Для изменений — раздел «Изменить».
- **По умолчанию identity создаётся в `provisioning` и в аренду не выдаётся.** Новый аккаунт
  сначала логинят и проверяют, потом вводят в работу `activate`. Если он готов сразу,
  передайте `lifecycle=Lifecycle.READY`.
- **`auth`** становится `authenticated`, если передана сессия, иначе `no_session`; явно —
  `auth=`.
- Данные проверяются схемами сервиса и подготавливаются в выбранном формате **до** обращения к базе. Секреты не попадают
  в `repr(spec)`.
- Несколько сессий: `sessions={"default": {...}, "web": {...}}`. Связи при создании:
  `links={"recovery_email": mail_id}`.

### Путь нового аккаунта

```mermaid
flowchart LR
    A["identities.create()<br/>provisioning"] --> B{"есть сессия?"}
    B -- нет --> C["auth.login()<br/>→ authenticated"]
    B -- да --> D
    C --> D["sync.refresh()<br/>(после activate)"]
    D --> E["identities.activate()"]
    E --> F["в работе:<br/>pool.lease()"]
```

```python
from identity_hub import LoginOutcome

identity = await space.identities.create(IdentityCreate(service=TELEGRAM, external_ref=phone, credentials=creds), actor="operator")
outcome = await space.auth.login(identity.id)            # LoginOutcome: SUCCEEDED / CHALLENGED / FAILED
if outcome is LoginOutcome.SUCCEEDED:
    await space.identities.activate(identity.id, actor="onboarding")
```

Проверить аккаунт пробой (`sync.refresh`) до `activate` в 1.0.0a3 нельзя — см.
[ограничения](limitations.md).


### Нормализация external_ref

Сервис задаёт, какие записи `external_ref` считаются одним аккаунтом. По умолчанию это
`str.strip` (версия `0`). Свою функцию объявляют вместе с версией `≥ 1`:

```python
def normalize_phone(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not 10 <= len(digits) <= 15:
        raise ValueError("invalid phone")
    return "+" + digits


TELEGRAM = Service(name="telegram", title="Telegram", normalize_ref=normalize_phone, normalize_ref_version=1)
```

Нормализация выполняется до поиска и вставки: `+380 (50) 123-45-67` и `380501234567` — один
identity, `identities.find(service=..., external_ref=...)` находит его по любой записи, импорт
считает дубли после нормализации и разрешает ссылки `links` так же. Если функция бросает
`ValueError`, запись отклоняется `ValidationFailed` без исходного значения в сообщении.

**Смена нормализатора** — это миграция данных. Увеличьте `normalize_ref_version`, выкатите код
и выполните `await hub.doctor.renormalize(TELEGRAM)`. Метод пересчитывает `normalized_ref`
пачками. Пачку, в которой появились бы дубли, он не применяет и возвращает их id в
`report.collisions`; записи, отвергнутые новой функцией, попадают в `report.invalid`. Разрешите
дубли (удалите или объедините identity) и запустите снова — уже пересчитанные строки не трогаются.

## Создать массово

```python
result = await space.identities.create_many(specs, on_conflict="skip", actor="importer")
result.created      # list[Identity] в порядке (service, external_ref)
result.skipped      # уже существовавшие (только при on_conflict="skip")
```

Одна транзакция, до 1000 записей: вся пачка проверяется до записи, ошибки собираются в один
`ValidationFailed`. `on_conflict="fail"` (по умолчанию) — при любом существующем identity
ничего не создаётся и бросается `AlreadyExists` со списком ref.

`create_many` — для своих данных, которые должны появиться целиком. Для внешних файлов
поставщика с частичным успехом — импорт.

## Импорт

```python
from identity_hub import AcceptPolicy, ImportRecord, OnExisting

records = [
    ImportRecord(
        external_ref="+12025550123",
        credentials={"phone": "+12025550123", "api_id": 1, "api_hash": "..."},
        sessions={"default": {"auth_key": "..."}},
        tags=frozenset({"parser"}),
        labels={"batch": 17},
        proxy="socks5://user:pass@1.2.3.4:1080",   # добавится в группу прокси сервиса
        links={"recovery_email": "mail:box@example.com"},
        verifications={"phone": "verified"},
    ),
    ...
]
report = await space.imports.run(
    service=TELEGRAM,
    records=records,                 # список, генератор или async-генератор
    batch_size=500,
    on_existing=OnExisting.SKIP,     # SKIP | UPDATE_SESSION | MERGE | FAIL | UPDATE
    accept=AcceptPolicy(activate_on_login=True, max_attempts=3),
    actor="operator",
)
report.created, report.updated, report.skipped, report.failed   # списки id / (ref, причина)
report.merge_details                  # что MERGE добавил или намеренно сохранил
```

| | `identities.create_many` | `imports.run` |
|---|---|---|
| Транзакция | одна на всё | одна на пачку |
| Ошибка записи | откат всего | запись в `failed`, пачка идёт дальше |
| Lifecycle | как в `IdentityCreate` | всегда `provisioning` |
| Существующие | `fail` или `skip` | `skip`, `update_session`, `merge`, `fail` или `update` |
| Связи | по id | по строковому ref, в том числе внутри пачки |
| Прокси и верификации | нет | да |

- **Одна негодная запись не роняет импорт.** Запись, которая не прошла проверку (схема
  credentials или сессии, негодный URL прокси, неизвестный фактор), попадает в `report.failed`
  с причиной; остальные записи пачки импортируются. Причина называет поле
  (`credentials.password`), но не содержит значений — ни пароля, ни URL, ни ref связанного
  аккаунта.
- **Связи.** Цель связи ищется в этой же пачке и в базе пространства. Если её нет, отклоняется
  только эта запись (`связь <роль>: связанный аккаунт не найден`).
- **Прокси.** Прокси из `ImportRecord.proxy` создаётся с ёмкостью `max_identities` (параметр
  `imports.run` и `imports.run_files`, по умолчанию 3). Явное `None` создаёт прокси без
  общего предела. Запись, которой на прокси уже не хватает места, отклоняется.
- `UPDATE_SESSION` обновляет сессии у уже существующих аккаунтов — когда поставщик прислал
  свежие. Запись сопоставляется с аккаунтом по нормализованному `external_ref`. С
  `verify_sessions=True` новая сессия не считается рабочей: `auth` аккаунта становится
  `no_session`, пока её не подтвердит вход или проба.
- `MERGE` добавляет недостающие значения, но не меняет `lifecycle`, `standing` и `auth`.
  Credentials дедуплицируются по `(kind, SHA-256 значения)`; если входное имя занято другой
  парой, импорт создаёт стабильное имя `import-…`. Для сессии дедуп — `(slot, SHA-256 значения)`.
  Другая активная сессия по умолчанию сохраняется (`merge_sessions="keep"`); `"replace"`
  всегда создаёт новую ревизию, а при `invalidated` замена выполняется и в режиме `keep`.
  Полный дубль попадает в `skipped`, аккаунт с добавленными данными — в `updated`.
- **Приёмка.** `accept=` ставит только созданные аккаунты в durable-очередь
  `hub.workers.acceptance`; `Service.default_accept` задаёт политику по умолчанию. При политике
  `verify_sessions` по умолчанию включён. Без политики импорт не запускает вход и сохраняет
  прежнее поведение.
- Пачка, в которой есть созданные или обновлённые аккаунты, порождает событие
  `identity.imported` (`count`, `updated`, `skipped`).
- `space.imports.check(service=..., records=..., on_existing="skip")` — проверка перед импортом.
  Возвращает ошибки с путями полей, новые и существующие аккаунты, повторы и совпадения с другим
  пространством. Проблемы чтения из `ImportProblem` доступны в `report.problems`. Проверка
  учитывает вход как один список. При импорте связи между ещё не созданными аккаунтами
  должны оказаться в одной пачке либо вести в уже записанную пачку.
- `space.imports.read_source(service=..., source=..., upload=..., options=..., timeout=...)`
  читает источник сервиса и отдаёт поток для `run` или `check`. Передайте индекс с нуля или
  название из `Service.sources`. При ошибке чтения или истечении времени поток заканчивается
  проблемой, а ранее отданные записи остаются доступны потребителю. Для проверки и последующего
  импорта создайте два потока либо сохраните выбранные записи между вызовами.

  ```python
  from identity_hub import Upload

  records = space.imports.read_source(
      service="example", source="Один аккаунт", upload=Upload(), options={"ref": "example-1"}
  )
  report = await space.imports.run(service="example", records=records, actor="operator")
  ```

- `space.imports.stage(...)` — фоновый импорт до 10 000 записей: данные сохраняются
  в JSON и обрабатываются диспетчером. Состояние — `imports.get(run_id)`, отмена —
  `imports.cancel(run_id)`.

  Прогоны пространств независимы: сбой одного не задерживает остальные. Запись, обработка
  которой падает с непредвиденной ошибкой, повторяется после истечения захвата и на третьей
  попытке помечается `failed` (`staged_item_failed`); прогон при этом доходит до конца.
- `space.imports.run_files(service=..., paths=[...], actor="operator")` — читает файлы вашими `FileImporter`
  из `Service.importers` (`can_import(path)`, `read(path)` → `ImportRecord`: async-генератор или
  список). Готовых импортёров `.session`/tdata в библиотеке нет. Файл без импортёра и файл,
  который импортёр не смог прочитать, попадают в `report.failed` под именем файла; остальные
  файлы импортируются. `base_dir=` — относительные пути считаются от каталога, путь за его
  пределами (через `..` или абсолютный) попадает в `failed`; пути из внешнего ввода (загрузка
  в админке, API) передавайте только так. `max_bytes=` — файл, а для каталога (tdata) суммарный
  размер, больше лимита не читается и попадает в `failed`.

### Частичное обновление при импорте

Передайте `on_existing="update"` в `imports.run`, `run_files` или `stage`.
`imports.check` с тем же режимом возвращает имена изменяемых полей в `changed_fields`.
Поток из `imports.read_source` можно передать в `check` или `run`.

```python
record = ImportRecord(
    external_ref="account-1",
    profile={"display_name": "Анна"},
    labels={"team": "support"},
    tags=frozenset({"active"}),
    clear=frozenset({"note", "profile.nickname", "tags.legacy"}),
)
preview = await space.imports.check(service="example", records=[record], on_existing="update")
report = await space.imports.run(
    service="example", records=[record], on_existing="update", actor="operator",
)
```

Профиль и атрибуты сливаются по ключам верхнего уровня, после чего проверяются схемами
сервиса. Метки сливаются по ключам, теги добавляются, заметка заменяется при непустом
значении. Пропуски, `None`, пустая строка, пустой словарь и пустой список сохраняют
прежнее значение. Для удаления используйте `clear` с путями `note`, `profile.<ключ>`,
`attributes.<ключ>`, `labels.<ключ>` и `tags.<тег>`. Очистка имеет приоритет, если
тот же ключ передан в записи. Обязательное поле схемы можно очистить только если схема
допускает его отсутствие. Неверный путь или `clear` в другом режиме отклоняет запись.
При создании аккаунта очистка отбрасывает переданные значения по этим путям перед применением
значений по умолчанию из схемы.

Новый пароль добавляется отдельной записью credentials, как в `merge`. Прежний пароль
остаётся доступен. Новое значение сессии записывается в её слот, как в `update_session`.
Ссылки, прокси и начальные верификации применяются при создании аккаунта, как в `merge`.
Совпадение только по явному `id` пропускается. Изменённый аккаунт попадает в `report.updated`,
а повтор без изменений — в `report.skipped` с причиной «нет изменений». При этом его
ревизия сохраняется.

## Изменить

| Что | Метод |
|---|---|
| Профиль, метки, заметка — частично, одним событием | `identities.update(id, profile={...}, labels={...}, note="...")` — слияние, `None` в значении удаляет ключ |
| Профиль целиком | `identities.replace_profile(id, {...})` |
| Метки целиком | `identities.replace_labels(id, {...})` |
| Атрибуты целиком | `identities.replace_attributes(id, {...})` |
| Теги | `identities.add_tags(id, ["vip"])`, `remove_tags(id, [...])`, `set_tags(id, [...])` |
| Заметка | `identities.set_note(id, "text")` |
| Credentials | `secrets.replace_credentials(id, {...}, actor="admin")` |
| Проверка credentials | `secrets.verify_credential(id, kind, name, actor="ops")`, `reject_credential(..., code="bad_password")` — исход проверки без смены жизненного цикла |
| Проверка сессии | `secrets.verify_session(id, slot, actor="ops")`, `reject_session(..., code="session_invalid")` |
| Сессия вне аренды | `secrets.replace_session(id, {...}, actor="admin", slot="default", mode="in_place")`; `mode="replace"` — новая запись, прежняя в истории; `secrets.revoke_session(id, slot, actor=...)` — отзыв без замены |
| Сессия в аренде | `await lease.save_session(session)` |

```python
identity = await space.identities.update(
    identity_id, profile={"city": "Berlin"}, labels={"farm": "eu-2", "old": None}, actor="ops"
)
```

### Изменить массово

```python
from identity_hub import IdentityFilter

result = await space.identities.update_many(
    IdentityFilter(service="telegram", tags=["batch-17"]),
    add_tags=["checked"],
    remove_tags=["pending"],
    set_labels={"owner": "ops", "old": None},
    lifecycle="ready",
    actor="operator",
    limit=500,
)
result.changed, result.skipped
```

Вместо фильтра можно передать список UUID. Вся выбранная пачка меняется одной транзакцией:
строки блокируются в порядке UUID, событие и ревизия создаются для каждой реально изменённой
identity. Если выборка больше `limit` (допустимо `1..1000`), один id отсутствует или хотя бы один
lifecycle-переход запрещён, метод бросает ошибку и не меняет ничего. `set_labels` сливает метки,
`None` удаляет ключ; если тег одновременно добавлен и удалён, удаление имеет приоритет.

Метки — плоский словарь: ключ `[A-Za-z0-9_.-]{1,64}`, значение `str/int/float/bool`. Тег — от 1 до
64 символов: буквы и цифры любого письма (в том числе кириллица) и знаки `_ . : -`; пробелы и
служебные символы не допускаются, регистр значим. Теги приводятся к форме Unicode NFC при
записи и в фильтрах, поэтому две записи одной буквы дают один тег. Каждое реальное изменение
пишет событие `identity.updated`.
Сменить `external_ref` нельзя.

Какие теги есть в пространстве и сколько аккаунтов у каждого:

```python
for item in await space.identities.tags(service=TELEGRAM):     # по убыванию числа аккаунтов
    print(item.tag, item.count)
```

**Теги или метки?** Теги — для отбора в пулы (`pools.define(..., tags=["parser"])` требует все
теги). Метки — для атрибутов со значением: поставщик, партия, ферма
(`pools.define(..., labels={"farm": "eu-1"})`).

## Статус аккаунта

Библиотека сводит четыре региона в один статус `AccountStatus`. Его показывают список
(`AccountListItem.account_status`, колонка `account_status`), карточка
(`IdentityCard.account_status`, поле `account_status` в HTTP), фильтр
`AccountSearchOptions.account_status` и блок чисел `account_status`. Все они считают статус одной
функцией, поэтому число в блоке совпадает с выборкой по фильтру. Тот же статус используют правила
прокси сервиса (блок `account_status`, [Прокси](09-proxies.md)).

Условия проверяются по порядку, первое совпавшее даёт статус:

| Код | Подпись | Условие |
|---|---|---|
| `retired` | Выведен из работы | `lifecycle` — `retired` |
| `banned` | Заблокирован | `standing` — `frozen`, `appealing`, `banned` или `deleted` |
| `needs_login` | Нужно войти | `auth` не `authenticated` |
| `paused` | Пауза | `lifecycle` — `provisioning` или `availability` не `available` |
| `working` | Работает | остальные |

Статус считается по сохранённым значениям регионов, время не учитывается. Охлаждение с истёкшим
сроком показывается как «Пауза», пока библиотека не снимет его при следующем обращении.

## Состояние

```python
await space.identities.activate(identity_id, actor="onboarding")                 # → ready
await space.identities.retire(identity_id, actor="ops", reason="продан")          # → retired

# пачкой, до 1000 аккаунтов одной транзакцией
result = await space.identities.retire_many(ids, actor="ops", reason="продан")
result.applied                                   # id изменённых
[(r.key, r.code) for r in result.rejected]       # отказы: not_found, invalid_transition, …
await space.identities.override_many(             # одна ручная правка на все аккаунты
    ids, Override("standing", "", "banned", reason="жалобы", actor="ops")
)
await space.identities.activate(identity_id, actor="ops", reason="вернули")       # retired → ready, причина обязательна
await space.identities.restore_standing(identity_id, actor="admin", reason="ложный бан")
await space.identities.override(identity_id, Override("standing", "", "banned", reason="жалоба", actor="admin"))
```

Все регионы, машины состояний, бан и синхронизация с платформой — в разделе
[Состояния](04-states.md).

## Удалить

```python
await space.identities.delete(identity_id, actor="ops")
```

`delete` удаляет identity физически; журнал событий сохраняется. Если на identity ссылаются
связи, сначала удалите их (`links.remove`). Для обратимого вывода из работы используйте
`retire`.

Identity с живой арендой не удаляется — `ValidationFailed`: воркер продолжал бы работать с
аккаунтом, которого уже нет. Дождитесь освобождения аренды либо передайте `revoke=True`:
аренда отзывается в той же транзакции (событие `lease.revoked`, история закрывается), воркер
получит `LeaseLost` на ближайшем heartbeat или обращении к секретам.

```python
await space.identities.delete(identity_id, actor="ops", revoke=True)
```

## Секреты

Credentials, сессии, профиль, прокси, evidence, challenge, данные импорта и токены интеграций
хранятся открыто. Доступом к PostgreSQL и резервным копиям управляет приложение. Кто может
читать эти таблицы или дамп, получает доступ к паролям, cookie и токенам.

```python
# 1. Под арендой — основной путь для воркеров
async with pool.lease() as lease:
    creds = await lease.credentials()
    session = await lease.session()          # None, если сессии нет или она невалидна

# 2. В Authenticator / Probes — через ctx.credentials(), ctx.session()

# 3. Вне аренды
from identity_hub import SecretRef

page = await space.secrets.access_page(identity_ids)
detail = await space.secrets.access(identity_id)
card = await space.secrets.describe(identity_id)
data = await space.secrets.reveal(identity_id, SecretRef.session("web"))
```

В списке до 500 аккаунтов `access_page` выбирает credentials вида `default`: сначала
годную проверенную запись, затем годную непроверенную, затем первую из оставшихся. В каждой
группе имя `default` идёт первым, затем записи упорядочены по времени создания и UUID.
Отозванные записи исключены. Логин и пароль берутся из выбранной записи. По текущим сессиям
возвращаются слот, состояние, срок и число cookie для браузерных сессий.

`access` возвращает каждую запись credentials и всю историю сессий со значениями.
Состояния записей — `valid`, `unverified`, `rejected`, `expired`, `disabled`; сессии
могут быть также `invalidated`. Отозванные записи в карточке имеют состояние `disabled`.

`secrets.replace_credentials()` по умолчанию меняет только credentials: регион `auth`, его код и
сохранённые сессии остаются прежними. После замены можно сразу запустить `auth.login()`. Если
карточка не должна продолжать показывать старый код вроде `credentials_rejected`, передайте
`reset_auth=True`: для `no_session`/`session_invalid` код очищается атомарно с заменой, но живая
сессия не отзывается; `authenticated`, `logging_in` и `challenge` не меняются.

Объект аренды отдаёт секреты, только пока аренда действует. После `release()`, выхода из
`async with`, потери или отзыва аренды, а также когда аккаунт уже взял другой воркер,
`lease.credentials()`, `lease.session()`, `lease.save_session()` и `lease.proxy` бросают `LeaseLost`.

### Несколько credentials

У аккаунта может быть несколько секретов: пароль, TOTP, API-ключи, коды восстановления — каждый
со своим сроком и отзывом (`D-214`, `D-215`). Вид (`kind`) объявляет сервис со своей схемой;
вид `default` — это прежние `credentials` сервиса. Записей одного вида может быть несколько —
их различает имя (`name`).

```python
class ApiKey(BaseModel):
    secret: SecretStr

EXCHANGE = Service("exchange", "Exchange", credentials=Login, credential_kinds={"api_key": ApiKey})

await space.secrets.put_credential(
    identity_id, "api_key", {"secret": key}, name="trading",
    public_value={"key_id": "AK-1"},        # открытая часть: видна в списке и админке
    expires_at=deadline, actor="ops",
    reset_auth=True,                          # явно снять старый окончательный отказ входа
)
for item in await space.secrets.credentials(identity_id):   # без секретов
    print(
        item.kind, item.name, item.lifecycle, item.expired, item.public_value,
        item.last_verified_at, item.last_rejected_at, item.reject_code,
    )
await space.secrets.disable_credential(identity_id, "api_key", "trading", actor="ops")
await space.secrets.enable_credential(identity_id, "api_key", "trading", actor="ops")
await space.secrets.revoke_credential(identity_id, "api_key", "trading", actor="ops", reason="утечка")
```

- Жизненный цикл: `active ↔ disabled`, `revoked` — конечное: включить или заменить отозванную
  запись нельзя (`TransitionNotAllowed`), повторный отзыв возвращает `False`.
- Срок считается по времени: `expired` — запись активна, но `expires_at` прошёл; отдельного
  перехода нет.
- Каждая команда пишет событие `identity.credentials.updated` с видом, именем и действием
  (`put`, `disable`, `enable`, `revoke`) — без секрета и без `public_value` — и поднимает ревизию
  аккаунта. Все команды принимают `expected_revision`.
- `put_credential(..., reset_auth=True)` атомарно очищает прежние `auth.code` и
  `auth.retryable` в `no_session`/`session_invalid`, не отзывает сохранённую сессию. Значение по
  умолчанию `False` сохраняет прежний отказ.

### Ручная проверка credentials и сессий

Оператор проверил запись вручную или её проверила своя операция вне входа — исход записывается
одной транзакцией вместе с событием аудита (`C8.1`):

```python
await space.secrets.verify_credential(identity_id, "api_key", "trading", actor="ops")
await space.secrets.reject_credential(
    identity_id, "api_key", "trading", actor="ops", code="bad_password", disable=True
)
await space.secrets.verify_session(identity_id, actor="ops")
await space.secrets.reject_session(identity_id, actor="ops", code="session_invalid")
```

- `verify_*` ставит `last_verified_at` и снимает прошлый отказ; `reject_*` ставит
  `last_rejected_at` и `reject_code`. Для credentials возвращается `Credential` (или `None`, если
  записи `(kind, name)` нет), для сессий — `bool` (`False` — у слота нет не отозванной записи).
- `code` — как `LoginFailure.code`: `[a-z][a-z0-9_.-]{0,63}`.
- `disable=None` (по умолчанию) — выключать ли отклонённую запись, решает
  `Service.disable_rejected_credentials`; `True`/`False` переопределяют это на один вызов.
  Отозванную запись выключение не поднимает и не меняет.
- **Жизненный цикл записи и состояние `auth` аккаунта пометка не меняет.** Перевод в
  `session_invalid` остаётся за входом и классификатором ошибок операции: иначе ручная отметка
  тихо выводила бы аккаунт из выборки аренды. Чтобы отозвать сессию — `revoke_session`.
- Действия видны в журнале: `identity.credentials.updated` с `action` `verify`/`reject` и
  `identity.session.updated` с `mode` `verify`/`reject`; у отказа в `data` есть `code`.
- Те же пометки внутри входа делает адаптер: `ctx.verify_credential` / `ctx.reject_credential`.

Под арендой и в `Authenticator`/пробах запись берут по виду и имени (`D-216`):

```python
key = await lease.credential("api_key", "trading")       # точечный доступ по имени
working = await lease.active_credential("api_key")        # CredentialCandidate(kind, name, value)
everything = await lease.active_credentials()             # {("api_key", "trading"): ApiKey(...), ...}
login = await ctx.active_credential("default")            # первая пригодная для входа
if login is not None:
    await ctx.reject_credential(login.kind, name=login.name, code="wrong_password")
value = await space.secrets.reveal(
    identity_id, SecretRef.credential("api_key", "trading"), actor="admin", reason="проверка"
)
```

`credential(kind, name)` читает конкретную запись и сохраняет смысл точечного доступа.
`active_credential(kind)` выбирает первую по `name` пригодную запись: активную, не истёкшую и
без последней отметки `reject`. Результат `CredentialCandidate` содержит `kind`, `name`,
`value` и короткий ключ `key`; передайте этот ключ в
`LoginFailure(credential=candidate.key)` или используйте имя в `reject_credential()`.
`active_credentials()` возвращает словарь всех пригодных значений. Если записей нет или все
непригодны, эти удобные аксессоры возвращают `None` или пустой словарь — это штатный результат;
адаптер сам решает, можно ли войти без credentials.
После `ctx.reject_credential(...)` следующий вызов `ctx.active_credential(...)` уже в той же
попытке выберет другую запись.

Основная схема выводится из generic-параметров сервиса:

```python
EXCHANGE: Service[Login, ExchangeSession] = Service(
    "exchange", "Exchange", credentials=Login, session=ExchangeSession,
)
async with space.pools.define("exchange", service=EXCHANGE).lease() as lease:
    candidate = await lease.active_credential()  # CredentialCandidate[Login] | None
    creds = candidate.value if candidate is not None else None
    session = await lease.session()           # ExchangeSession | None
```

Для именованного вида или слота используйте запасной `schema=`:
`await lease.credential("api_key", "trading", schema=ApiKey)`. Переданная схема должна в
точности совпадать со схемой из `Service.credential_schema(kind)` или
`Service.session_schema(slot)`, иначе будет `ValidationFailed`. Для сессий отдельного
`active_session` нет: у каждого слота уже одна текущая пригодная сессия, доступная через
`session(slot)`.

`lease.credentials()` отдаёт запись с именем `default` вида `default`.

Записи можно передать сразу при создании и импорте (`D-217`): они проверяются до
транзакции и пишутся вместе с аккаунтом. Обычный повтор импорта их не меняет; режим `merge`
добавляет только новое значение и не воскрешает отклонённую или отозванную запись-дубликат.
`secrets.describe(id).credential_records` перечисляет все записи и отметки валидности без
секретов и внутренних отпечатков. Замена значения сбрасывает прежний отказ.

```python
from identity_hub import CredentialInput

await space.identities.create(
    IdentityCreate(
        service=EXCHANGE, external_ref="trader-1", credentials={"login": "t1", "password": pw},
        credential_records=[CredentialInput("api_key", {"secret": key}, name="trading")],
    ),
    actor="ops",
)
ImportRecord(external_ref="trader-2", credential_records=[CredentialInput("api_key", {"secret": key2})])
```

## Связи между аккаунтами

Аккаунт может зависеть от другого: Telegram восстанавливается через почту, биржевой аккаунт
привязан к телефону.

```python
await space.links.add(tg_id, "recovery_email", mail_id, actor="operator")      # одна связь на роль
links = await space.links.of(tg_id)                           # outgoing / incoming
impact = await space.links.impact(mail_id)                    # кого затронет потеря почты
await space.links.remove(tg_id, "recovery_email", actor="operator")
```

Внутри `Authenticator.login` связанный аккаунт доступен через `await ctx.linked("recovery_email")`
— библиотека берёт его в аренду на время входа.

Связи можно использовать в наборных выборках:

```python
free = IdentityFilter(
    service="twitter",
    lifecycle="ready",
    without_link="recovery_email",
    not_target_of=("registered_from", "privy"),
)
page = await space.identities.list(free)
one = await space.identities.find(free)
total = await space.identities.count(free)
```

Пара `(role, from_service)` задаёт роль первой; `from_service=None` принимает любой сервис
источника. `is_target_of` задаётся так же, но требует наличие входящей связи. Эти же три
условия принимает `pool.lease()`/`pool.acquire()`; проверка выполняется в транзакции выдачи,
а эксклюзивная аренда защищает один аккаунт от двух параллельных воркеров.

## Свои данные домена

Для состояния вашего приложения (прогресс прогрева, курсоры, счётчики) есть версионируемое
хранилище по неймспейсам:

```python
class Warmup(BaseModel):
    day: int = 0

record = await space.data.load(identity_id, "farm.warmup", Warmup)   # None, если нет
version = await space.data.save(
    identity_id, "farm.warmup", Warmup(day=3),
    expected_version=record.version if record else None,              # защита от гонок
)
```

Если неймспейс объявлен в `Service.data`, передавайте модель из объявления. По умолчанию
`save` и `load` берут версию схемы из объявления. Другая модель или версия дают
`ValidationFailed`. Для необъявленного неймспейса приложение по-прежнему выбирает модель и
версию самостоятельно. Версия по умолчанию в этом случае равна 1.

Параллельная запись с устаревшей версией даёт `ConcurrentModification`. Данные открытые — не
храните в них секреты.

### Частичные изменения и счётчики

Объявите небольшой неймспейс со схемой счётчиков и включите историю нужных полей:

```python
from typing import Annotated
from decimal import Decimal
from pydantic import BaseModel, Field
from identity_hub import DataField, DataNamespace, Service

class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", history=True, aggregate={"sum"}), Field(ge=0)] = 0
    balance: Annotated[Decimal, DataField("Баланс", history=True)] = Decimal("0.00")

farm = Service(name="farm", title="Ферма", data={"farm.wallet": DataNamespace(Wallet)})

# Первое известное значение.
await space.data.patch(identity_id, "farm.wallet", {"coins": 1500}, actor="sync")

# Движение сразу по нескольким полям.
version = await space.data.increment(
    identity_id, "farm.wallet", {"coins": -50, "balance": Decimal("0.25")},
    actor="worker", idempotency_key="job-42",
)

# Сверка остатка вручную.
await space.data.patch(
    identity_id, "farm.wallet", {"coins": 1470}, actor="operator",
    expected_version=version, correction=True, reason="сверка с сервисом",
)
```

`patch` создаёт отсутствующий документ из переданных полей и умолчаний модели либо меняет
только переданные поля существующего документа, в том числе внутри вложенных моделей.
Значение `None` допустимо, если его допускает схема. Без `expected_version` команда читает
актуальный документ под блокировкой, с версией — отклоняет устаревшую запись.

`increment` прибавляет числа под блокировкой документа. Имена вложенных числовых полей
передаются как путь внутри неймспейса, например `"stats.coins"`. Можно прибавлять отрицательные
числа и `Decimal`. Если начальное значение неизвестно или новая модель не прошла проверку,
команда возвращает `ValidationFailed` и откатывает весь документ. Повтор с тем же
`idempotency_key` и теми же аргументами возвращает исходную версию без повторной прибавки
в течение срока хранения ключа. Другие аргументы с тем же ключом дают `IdempotencyConflict`.

Под арендой эти команды используют текущий аккаунт, а автором по умолчанию становится держатель:

```python
async with pool.lease() as lease:
    await lease.data.increment("farm.wallet", {"coins": 50}, idempotency_key="job-43")
    record = await lease.data.load("farm.wallet", Wallet)
```

`lease.data.save` и `lease.data.patch` принимают те же параметры, без идентификатора аккаунта.
После потери аренды команды записи отклоняются. Все держатели одного аккаунта работают с одним
документом; параллельные прибавки сохраняются.

### Журнал изменений

Для объявленных скалярных полей с `history=True` библиотека сохраняет старое и новое значения,
разницу для чисел, автора, время и идентификатор аренды при записи через `lease.data`.
Документ и журнал меняются в одной транзакции, в том числе при `space.using(session)`.

- `initial` — первое известное значение. Если ранее был только неявный ноль модели, первое
  явно сохранённое другое значение считается начальным. `increment` при отсутствии истории
  сначала записывает исходный остаток, затем фактическую прибавку.
- `change` — изменение значения, включая положительные и отрицательные прибавки.
- `correction` — ручная правка; разница сохраняется для сверки остатка, при расчёте
  заработанного прироста такие строки исключаются.
- `removed` — значение стёрто (стало `None`).

Числа сравниваются как `Decimal`: равные значения не создают новую строку. Счётчики лучше
держать в небольшом отдельном неймспейсе, так как каждая запись сохраняет весь документ.
Секретные поля и необъявленные неймспейсы исключены из журнала.
При удалении аккаунта его текстовая история удаляется вместе с ним, числовая история сохраняется.

Поля профиля и атрибутов с `history=True` ведут журнал по тем же правилам. Строки пишут
`space.identities.create`, `ensure`, `create_many`, `update`, `replace_profile`,
`replace_attributes` и импорт, в том числе `on_existing="update"`. При создании `initial`
получают только явно переданные значения, умолчания модели строк не дают. Импорт пишет первые
значения всей пачки одним запросом.

```python
class Profile(BaseModel):
    level: Annotated[int, DataField("Уровень", history=True)] = 0
    nickname: Annotated[str | None, DataField("Ник", history=True), Field(max_length=64)] = None

page = await space.fields.history(identity_id, "profile.level", limit=50)
for entry in page.items:
    print(entry.changed_at, entry.kind, entry.old, entry.new, entry.delta, entry.actor)
if page.next_cursor:
    page = await space.fields.history(identity_id, "profile.level", after=page.next_cursor)
```

`space.fields.history` читает историю одного поля аккаунта от новых записей к старым.
`start` и `end` ограничивают время (`start <= changed_at < end`), `limit` задаёт размер
страницы от 1 до 500. Курсор `next_cursor` учитывает и время, и номер строки, поэтому записи
с одинаковым временем не теряются между страницами. Числовые `old`, `new` и `delta` приходят
как `Decimal`, остальные значения как строка. Поле без `history=True` или вне каталога даёт
`ValidationFailed`, аккаунт другого пространства даёт `NotFound`. Для своих отчётов по многим
аккаунтам журнал доступен в read-схеме как `hub.read.field_changes`.

Журнал хранится `Retention.field_changes`, по умолчанию 365 дней. Ежедневное обслуживание
удаляет старые строки, но последняя строка каждого поля аккаунта остаётся, чтобы был известен
текущий остаток.

**Включение истории у существующих данных.** Прошлое не восстановить. После того как поле
получило `history=True`, один раз запишите текущие значения:

```python
written = await space.fields.init_history("farm")
```

или `identity-hub fields init-history` для всех пространств и сервисов
([командная строка](../cli.md#fields-init-history)). Команда идёт пачками по аккаунтам под их
блокировкой, пишет `initial` только полям без строк и пропускает `None` и умолчание модели.
Повторный запуск не создаёт дублей, а прерванный продолжается с места обрыва.

### Приросты и остатки

Для графиков по сервису библиотека держит две таблицы, по числовым полям с `history=True`:

- `ih_field_hours` — прирост и убыль поля за каждый час. Час пересчитывается из журнала целиком,
  поэтому повтор даёт тот же результат. В прирост входят только строки `change`: `initial` и
  `correction` не входят, у `removed` разницы нет.
- `ih_field_samples` — остаток поля на начало часа: число аккаунтов со значением, сумма, наименьшее
  и наибольшее, отдельно для каждого `standing`. Так видно, сколько монет лежит на забаненных
  аккаунтах. Срез снимается с текущих значений, прошлые остатки не восстанавливаются.

Обе таблицы заполняет фоновый насос диспетчера, рядом со снимками состояний: каждые пять минут
он пересчитывает последние два часа (транзакция могла начаться в прошлом часе, а закрепиться в
текущем) и пропущенные после простоя, раз в час снимает срез. Первый запуск начинает с первой
строки журнала.

```python
from datetime import UTC, datetime, timedelta

end = datetime.now(UTC)
earned = await space.fields.series(
    "farm", "data.wallet.coins", mode="increase", start=end - timedelta(days=30), end=end, bucket="day"
)
for point in earned:
    print(point.start, point.value, point.increase, point.decrease, point.changes)

balance = await space.fields.series(
    "farm", "data.wallet.coins", mode="balance", start=end - timedelta(days=7), end=end, bucket="day"
)
for point in balance:
    banned = sum(item.total for item in point.standings if item.standing == "banned")
    print(point.start, point.value, point.accounts, banned)
```

`space.fields.series` возвращает до 1000 точек от старых к новым, сутки считаются в часовом поясе
пространства.

- `mode="increase"`: `value` — прирост минус убыль за интервал, сумма часов. Отдельно есть
  `increase`, `decrease` (по модулю) и `changes`.
- `mode="balance"`: у часа это срез в его начале, у суток последний срез суток, то есть значение
  на их конец (срез в 00:00 следующих суток). `value` — сумма по всем аккаунтам, `standings` —
  разрез `FieldBalance` по `standing`, `taken_at` — время использованного среза.

Если за интервал нет ни одного пересчитанного часа или среза, `value` равно `None`, а не нулю:
так видно, что данных нет, а не что монеты кончились. Поле, вошедшее в срез без единого значения,
даёт ноль.

После сбоя или правки журнала часы за период пересчитываются вручную:

```python
rows = await space.fields.rebuild_hours(start=end - timedelta(days=3), end=end)
```

Границы расширяются до целых часов, будущие часы не трогаются. Период старше срока хранения
журнала требует `force=True`: строк за него уже нет, и пересчёт заменил бы прежние итоги меньшими.
Часы и срезы хранятся `Retention.field_hours` и `Retention.field_samples`, по умолчанию 730 дней.

Дальше: [состояния аккаунта](04-states.md).
