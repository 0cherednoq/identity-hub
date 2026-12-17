# 2. Сервисы: как описать платформу

`Service` — описание одной платформы в коде. Статический сервис объявляют один раз и передают в
`IdentityHub(services=[...])`. Runtime-сервис создают из установленного `ServiceTemplate` и
долговечного JSON-описания. Схемы, authenticator, probes и функции всегда берутся из кода.
**База не является источником исполняемого кода.**

Назначение прокси задаётся в `Service.proxy_policy`: группа выбирает адреса, `ProxyBindingPolicy`
задаёт независимые bind_when/unbind_when через RegionIn/AllOf/AnyOf. Deferred требует эксклюзивный
сервис и opt-in группы `capacity_accounting="allocations"`. Библиотека не определяет валидность
аккаунта по сетевой ошибке: адаптер сообщает факты, приложение выбирает критерии. Пулы сохраняют
сервисные условия и могут их усилить. Runtime template может собрать эти же декларации из
проверенного JSON через `ProxyBindingPolicy.from_dict`; код authenticator/probes остаётся в template.
Полный сценарий и переход существующих групп описаны в [прокси](09-proxies.md#проверка-перед-закреплением).

## Создание runtime-сервиса без перезапуска

Этот сценарий подходит интеграции, которая получает новые сайты или поставщиков во время работы.
Сначала установите Python-шаблон во все процессы. После deploy создавайте любое число definitions
этого шаблона без перезапуска.

```python
from pydantic import BaseModel, ConfigDict
from identity_hub import (
    IdentityHub,
    RuntimeServiceCreate,
    Service,
)


class BrowserCheckerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str | None = None


class BrowserCheckerTemplate:
    name = "browser_account_checker/v1"
    config_schema = BrowserCheckerConfig

    def build(self, definition):
        return Service(
            name=definition.name,
            title=definition.title,
            url=definition.url,
            # credentials, session, authenticator и probes задаёт приложение
        )


hub = IdentityHub(
    sessionmaker=sessions,
    service_templates=[BrowserCheckerTemplate()],
)
await hub.start()

definition, created = await hub.service_definitions.ensure(
    RuntimeServiceCreate(
        name="supplier_a_site_421",
        title="Example Shop",
        url="https://example.com",
        template="browser_account_checker/v1",
        config={"country": "DE"},
    ),
    actor="supplier-sync",
    idempotency_key="supplier-a:site:421",
)

report = await space.imports.run(
    service=definition.name,
    records=records,
    on_existing="merge",
    actor="ingest:supplier-a",
)
```

`ensure` возвращает `(definition, created)`. Повтор того же ключа и payload возвращает прежний
результат. Тот же ключ с другим payload даёт `IdempotencyConflict`. Существующее имя не обновляется
скрыто: используйте `update(..., expected_revision=...)`.

Другой уже запущенный процесс разрешает сервис при первой async-операции или явно:

```python
service = await hub.resolve_service("supplier_a_site_421")
```

Resolver читает текущую revision, валидирует config, вызывает template и обновляет локальный кеш.
`hub.service(name)` остаётся синхронным cache-only API. Он подходит для static или уже разрешённого
runtime-сервиса.

### Управление definition

| Метод | Результат |
|---|---|
| `create(spec, actor=...)` | Создаёт definition revision 1; занятое имя даёт `AlreadyExists` |
| `ensure(spec, actor=..., idempotency_key=...)` | Идемпотентное создание для supplier sync |
| `get(name)` / `list(template=..., enabled=...)` | Читает definitions без материализации сервиса |
| `update(name, ..., expected_revision=..., actor=...)` | Меняет только указанную revision; stale revision даёт `RevisionConflict` |
| `disable(...)` / `enable(...)` | Блокирует или разрешает новые операции, не удаляя identity и историю |

Template registry фиксируется после успешного `hub.start()`. Новый template требует deploy и restart.
Новая definition уже установленного template этого не требует.

Runtime `config` обязан быть JSON-объектом размером не более 64 KiB. Он проходит `config_schema`
до записи. Не храните в config пароли, токены или исполняемый код. Для секретов используйте
`SecretsProvider` и секретные хранилища Identity Hub.

## Минимальный сервис

```python
from pydantic import BaseModel, SecretStr
from identity_hub import Service


class TgCredentials(BaseModel):
    phone: str
    api_id: int
    api_hash: SecretStr


class TgSession(BaseModel):
    auth_key: SecretStr
    dc_id: int = 2


TELEGRAM = Service(
    name="telegram",          # ^[a-z][a-z0-9_]{0,63}$, уникально в хабе
    title="Telegram",
    credentials=TgCredentials,
    session=TgSession,
)
```

Ошибки объявления (неизвестный фактор, фильтр по несуществующему полю профиля, цикл
зависимостей) собираются все сразу и бросаются одним `ValidationFailed` при создании `Service`.

## Все поля `Service`

| Поле | По умолчанию | Назначение |
|---|---|---|
| `name`, `title` | обязательны | Имя (идентификатор) и заголовок для админки |
| `credentials` | пустая модель | Схема данных для входа: пароль, телефон, API-ключи. |
| `session` | пустая модель | Схема сессии одного слота: токен, cookie, auth_key. |
| `session_slots` | `{}` | Схемы отдельных слотов (`{"api": TokenSession}`); остальные слоты используют `session`. |
| `session_auth_cookies` | `∅` | Имена cookie, по минимальному сроку которых автоматически задаётся `expires_at` у `BrowserSession`. |
| `profile` | пустая модель | Персона аккаунта: имя, страна, пол, возраст. Хранится открыто. |
| `attributes` | пустая модель | Технические параметры: device_id, user-agent, версия приложения. Открыто. |
| `filterable_profile` | `∅` | Поля профиля для фильтра пулов, включая вложенные пути (`country`, `fingerprint.browser`) |
| `searchable_profile` | `∅` | Поля профиля, попадающие в полнотекстовый поиск |
| `login_field` | `None` | Имя поля схемы credentials для логина в списке доступов |
| `password_field` | `None` | Имя поля схемы credentials для пароля в списке доступов |
| `operations` | `{}` | Виды операций и их правила допуска и квоты → [лимиты](08-limits.md) |
| `throttles` | `{}` | Именованные GCRA-лимиты частоты запросов → [лимиты](08-limits.md#троттлинг-частоты) |
| `max_holders` | `1` | Сколько воркеров могут держать аккаунт одновременно: `None` (без лимита) или `N` — для платформ, где сессией пользуются несколько процессов (обычный случай); `1` — где сессия живёт в одном месте, как в Telegram. Умолчание `1` — безопасное, а не рекомендуемое → [аренда](07-leases.md#несколько-держателей-одного-аккаунта) |
| `proxy_policy` | `None` | Как выдавать прокси аккаунтам → [прокси](09-proxies.md) |
| `authenticator` | `None` | Ваша реализация входа → [вход](05-login.md) |
| `probes` | `None` | Ваши проверки статуса на платформе → [синхронизация](04-states.md#синхронизация-статусов-с-платформой) |
| `error_classifier` | `None` | Перевод исключений платформы в последствия для аккаунта → [лимиты](08-limits.md#классификатор-ошибок) |
| `standing_codes` | `{}` | Коды статусов платформы → `Standing` (`{"USER_DEACTIVATED": "banned"}`) |
| `normalizers` | `{}` | Функции нормализации наблюдений для синхронизируемых регионов |
| `verifications`, `tiers` | `()` | Факторы и уровни верификации → [верификация](06-verification.md) |
| `quarantine_threshold` | `5.0` | Порог `error_score` для автоматического карантина |
| `importers` | `()` | Ваши читатели файлов для `imports.run_files` |
| `sources` | `()` | Источники аккаунтов для `imports.read_source`. Именованный параметр |
| `default_accept` | `None` | Политика проверки новых импортированных аккаунтов через `hub.workers.acceptance` |
| `disable_rejected_credentials` | `False` | Сразу переводить отмеченную адаптером отклонённую пару credentials в `disabled` |

Пустая модель запрещает лишние поля: если сервис не объявил `session`, передать сессию нельзя.

Разные виды авторизации одного аккаунта можно типизировать независимо:

```python
service = Service(
    "shop",
    "Shop",
    session=BrowserSession,
    session_slots={"api": TokenSession},
)
```

`default` в этом примере проверяется как `BrowserSession`, `api` — как `TokenSession`; любой
необъявленный слот сохраняет совместимое прежнее поведение и использует общую `session`.

## Каталог полей и данные сервиса

`Service.data` сопоставляет имя неймспейса с Pydantic-моделью или с `DataNamespace(model, version=...)`.
Краткая форма с моделью использует версию 1.

```python
from typing import Annotated

from pydantic import BaseModel

from identity_hub import DataField, DataNamespace, Service


class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монетки", unit="шт.", aggregate={"sum"}, history=True)]


farm = Service(name="farm", title="Ферма", data={"farm.wallet": DataNamespace(Wallet, version=2)})
```

`Service.fields` строится при создании сервиса и включает системные поля, профиль, атрибуты и
объявленные данные. `DataField` задаёт подпись, единицу, описание, агрегаты и признак истории.
Подпись без `DataField` берётся из `Field(title=...)` или из имени поля.
Каталог ищет поле по полному ключу, например `data.farm.wallet.coins`. Путь внутри документа
хранится отдельно.

Схемы credentials, сессий, профиля, атрибутов и `Service.data` поддерживают поля `bytes` и
`Base64Bytes`. При чтении из Python API такие поля возвращают байты. Для `Base64Bytes` на входе
действуют правила Pydantic: поле принимает закодированное значение. Хранимый JSON представляет байты
объектом вида `{"$identity_hub.base64": "AP/+"}` со стандартным Base64. Эта форма объекта зарезервирована
для двоичных значений. Каталог показывает такие поля как `binary` без фильтрации и сортировки.
Размер считается по хранимому JSON с учётом Base64: до 512 KiB для секретов и до 64 KiB для профиля,
атрибутов и данных. Для больших файлов в схеме можно хранить ссылку.

### Итоги по полям

```python
from identity_hub import Measure

result = await space.fields.aggregate(
    "farm",
    measures=(Measure("data.farm.wallet.coins", "sum"),),
    group_by="standing",
    query="tag:daily",
)
print(result.total.accounts, result.total.measures[0].value)
```

Передайте строку поиска или `SearchQuery` в `query` и те же `AccountSearchOptions` в `options`,
что и для списка аккаунтов. Условия действуют на один сервис, заданный первым аргументом.
Противоречащий ему фильтр `service:` оставляет выборку пустой.

Числовые поля из профиля, атрибутов и объявленных данных поддерживают `sum`, `avg`, `min` и `max`,
если операция указана в `DataField(aggregate=...)`. Для дат и времени так же доступны `min` и `max`.
`count` доступен для любого поля этих источников и считает все значения, отличные от `NULL`.
Числовые итоги возвращаются как `Decimal`, среднее округляется до 34 значащих цифр по правилу
half-even. Даты возвращаются как `date`, время как `datetime` в UTC, при отсутствии смещения
в хранимом значении используется UTC.

У каждой меры `with_value` содержит число прочитанных значений, `invalid` — число непустых
значений, которые не удалось прочитать в нужном типе. Для `count` значение `invalid` всегда равно
нулю. При отсутствии значений `count` равен нулю, остальные меры возвращают `None`.

Группировать можно по `lifecycle`, `standing`, `auth`, `availability`, `service` и полям каталога
типов `enum`, `text`, `bool`, `integer`, `date` из профиля, атрибутов и объявленных данных.
Пропущенные, пустые (`NULL`) и битые ключи попадают в группу с `key=None` и `other=False`.
Среди максимум 50 отдельных групп для неё резервируется место. Группы идут по убыванию числа
аккаунтов, при равенстве — по ключу (для `enum` по порядку объявления, `None` в конце).
Последняя группа «прочие» имеет `key=None` и `other=True`, если остались группы за пределом 50.
Без `group_by` список групп пуст. Один запрос может использовать до пяти неймспейсов.

## Стандартные форматы

Модели из `identity_hub.formats` необязательны: сервис может по-прежнему объявить свою
Pydantic-модель. Для браузерного аккаунта обычно достаточно:

```python
class ShopProfile(BaseModel):
    fingerprint: BrowserFingerprint

SHOP = Service(
    name="shop",
    title="Shop",
    credentials=PasswordCredentials,
    session=BrowserSession,
    session_slots={"api": TokenSession},
    session_auth_cookies=frozenset({"sessionid"}),
    profile=ShopProfile,
    filterable_profile=frozenset({"fingerprint.browser"}),
)
```

`session_auth_cookies` применяется при регистрации, импорте, `lease.save_session()` и
`secrets.replace_session()`. Если передан свой `expires_at`, он имеет приоритет. Сессионная
auth-cookie или отсутствие подходящих cookie оставляет срок пустым. Вложенный фильтр задаётся
так: `pool.lease(profile={"fingerprint.browser": "chrome"})`.

| Модель и формат | Выгрузка / загрузка | Явные потери |
|---|---|---|
| Канонический JSON | `dump.json()` / `load.json()` | нет |
| Playwright | `Cookies.dump/load.playwright()`, `BrowserSession.dump/load.playwright()` | `sessionStorage`; Chromium может нормализовать незаданный SameSite |
| eazy_sdk | `Cookies.dump/load.eazy()`, `BrowserSession.dump/load.eazy_state()` | `partition_key`; `CookieState` хранит только cookies |
| CDP / Puppeteer | `dump/load.cdp()`, `dump.puppeteer()` | Puppeteer — только выгрузка |
| Selenium | `dump/load.selenium()` | partitioned cookie пропускаются |
| Chrome extensions | `dump/load.chrome_extension()` | служебные поля расширений не канонизируются |
| Crawlee Python / JS | `dump/load.crawlee()`, `dump/load.tough_cookie()` | поля вне cookie-схемы Crawlee |
| stdlib / HTTP | `dump/load.cookiejar()`, `dump.aiohttp()`, `load.set_cookie()`, `dump.scrapy()` | Scrapy теряет срок, HttpOnly и SameSite; partitioned не поддерживаются |
| Netscape / curl | `dump/load.netscape()` | SameSite и partition key |
| HAR | `load.har()` | только загрузка; HAR 1.2 не задаёт SameSite |
| Автоопределение | `Cookies.load(data)`, `BrowserSession.load(data)` | принимает только перечисленные безопасные формы |
| Отпечаток | `BrowserFingerprint.load.browserforge/fingerprint_suite()`, `dump.playwright_context/camoufox/adspower/gologin/impersonate()` | несовпадение UA и TLS-цели, не-Firefox для Camoufox |

Потеря выдаёт `FormatLossWarning`; `strict=True` превращает её в `ValidationFailed`. Значения
cookie, токенов, паролей и URL прокси скрыты в `repr`. Pickle и Chrome `Cookies` SQLite не
загружаются. Конвертеры не требуют установки Playwright, Selenium или HTTP-клиентов.

## Операции и правила допуска

Операция — вид действия на платформе, для которого нужны свои условия: «прочитать канал»,
«отправить сообщение», «вывести средства».

```python
from datetime import timedelta
from identity_hub import OperationRule, Quota, Standing

TELEGRAM = Service(
    name="telegram",
    title="Telegram",
    credentials=TgCredentials,
    session=TgSession,
    operations={
        # чтение разрешено и аккаунтам с ограничениями
        "read_channel": OperationRule(quotas=(Quota(300, timedelta(hours=1)),)),
        # отправка — только полностью здоровым, не больше 20 в час и 100 в сутки
        "send_message": OperationRule(
            standing=frozenset({Standing.GOOD}),
            quotas=(Quota(20, timedelta(hours=1)), Quota(100, timedelta(days=1))),
        ),
    },
)
```

`OperationRule`:

| Поле | По умолчанию | Смысл |
|---|---|---|
| `standing` | `{good, limited}` | Допустимые значения standing |
| `needs_auth` | `True` | Требуется `auth = authenticated` |
| `verified` | `∅` | Обязательные факторы верификации |
| `tiers` | `∅` | Обязательные уровни верификации |
| `quotas` | `()` | Лимиты на аккаунт в фиксированных окнах |

Любая операция дополнительно требует `lifecycle = ready` и доступности (`availability`). В
каждый сервис автоматически добавляется служебная операция `probe`: она не требует
авторизации и допускает любой standing — её используют пробы.

## Протоколы, которые реализует ваш код

Сервис связывает библиотеку с платформой через три необязательных протокола. Все —
обычные классы с нужными методами, наследоваться ни от чего не требуется.

```python
from identity_hub import Blame, Fault, LoginChallenge, LoginContext, ProbeContext, ProbeResult


class TgAuthenticator:
    async def login(self, ctx: LoginContext):    # вход; вернуть сессию или бросить LoginChallenge
        ...


class TgProbes:                                  # любое подмножество auth / standing / verification
    async def auth(self, ctx: ProbeContext):     # жива ли сессия; None — «не знаю»
        ...
    async def standing(self, ctx: ProbeContext): # не забанен ли аккаунт
        ...


class TgErrors:
    def classify(self, exc):                 # исключение платформы → Fault или None
        ...


TELEGRAM = Service(
    name="telegram", title="Telegram",
    credentials=TgCredentials, session=TgSession,
    authenticator=TgAuthenticator(),
    probes=TgProbes(),
    error_classifier=TgErrors(),
    standing_codes={"USER_DEACTIVATED": "banned", "PEER_FLOOD": "limited"},
)
```

Требования к адаптерам проверяются при объявлении `Service` — ошибка сразу, а не на первом входе:

- `authenticator` — объект с `async def login(ctx)` или сама функция `async def login(ctx)`;
  `refresh` не нужен (необязательный протокол `SessionRefresher` библиотека пока не вызывает);
- `probes` — объект с любым подмножеством `async def auth/standing/verification`: регион без пробы
  не сверяется;
- `error_classifier` — объект с `classify(exc)` или словарь `{TimeoutError: Fault(Blame.PROXY)}`
  (подходящий тип ищется по MRO исключения); если `classify` принимает именованный `kind`, туда
  приходит вид операции. Невалидный `Fault` (например, наивный `until` или срок у `frozen`)
  считается ошибкой классификатора: она логируется, а исход обрабатывается как `Blame.REQUEST`;
- `importers` — объекты с `can_import(path)` и `read(path)`: async-генератор с `yield ImportRecord`,
  обычная функция или `async def`, возвращающие список записей.

Что адаптер получает в `ctx`:

| `LoginContext` | `ProbeContext` |
|---|---|
| `identity_id`, `external_ref`, `proxy_url` | `identity_id`, `external_ref`, `proxy_url` |
| `await ctx.credentials()` | `await ctx.credentials()` |
| `await ctx.session(slot)` — прежняя сессия, в том числе недействительная | `await ctx.session(slot)` — действующая сессия |
| `challenge_answer`, `challenge_context`, `await ctx.linked(role)` | — |

Подробно: [вход](05-login.md), [пробы](04-states.md#синхронизация-статусов-с-платформой),
[классификатор ошибок](08-limits.md#классификатор-ошибок).

## Источники аккаунтов

`Service.sources` перечисляет способы прочитать аккаунты. Источник реализует `AccountSource`:
`title` — название в интерфейсе, `accepts` — подсказки выбора файла (например, `(".zip",)`),
`options` — схема Pydantic для параметров или `None`. Метод `read(upload, options)` асинхронно
отдаёт `ImportRecord` и `ImportProblem`. `Upload.files` хранит пути с исходными именами,
в том числе путь к целому архиву. Пустой кортеж подходит для источника, которому достаточно
параметров. Последним в списке появляется источник «Файлы», если объявлены `Service.importers`.
Его подсказки форматов пусты, потому что прежний интерфейс определяет поддержку по самому пути.

Тяжёлую синхронную работу источник передаёт в `await run_source_sync(функция, *аргументы)`.
Этот вызов выполняет один шаг в рабочем потоке. Для постепенной выдачи записей выполняйте
отдельный шаг на запись или файл. После отмены уже начавшийся синхронный шаг может закончиться
в потоке, поэтому открывайте ресурсы для такого шага внутри рабочей функции.

```python
from collections.abc import AsyncIterator

from pydantic import BaseModel

from identity_hub import ImportRecord, Service, Upload


class Selection(BaseModel):
    ref: str


class ExampleSource:
    title = "Один аккаунт"
    accepts = ()
    options = Selection

    async def read(self, upload: Upload, options: BaseModel | None) -> AsyncIterator[ImportRecord]:
        assert isinstance(options, Selection)
        yield ImportRecord(external_ref=options.ref)


example = Service(name="example", title="Example", sources=(ExampleSource(),))
```

## Регистрация в хабе и изменение сервиса

```python
hub = IdentityHub(sessionmaker=sessions, services=[TELEGRAM, MAIL])
await hub.start()   # upsert имён сервисов в БД — вызвать до первой регистрации аккаунта
```

Что происходит при изменении объявления в коде:

- **Схемы** применяются при каждой записи и чтении. Старые данные не мигрируются: если новая
  схема несовместима, `identities.update` бросит `ValidationFailed`, а `lease.session()` —
  ошибку валидации pydantic. Добавляйте новые поля со значениями по умолчанию.
- **`searchable_profile` / `filterable_profile`** — после изменения вызовите
  `await space.maintenance.reindex_search(TELEGRAM)`.
- **Правила операций и квоты** действуют сразу для новых операций.
- **Удалённые факторы верификации** правилами игнорируются.
- **Удалённый из кода сервис** остаётся в БД, но операции с его аккаунтами падают `NotFound`.

Дальше: [аккаунты](03-accounts.md).
