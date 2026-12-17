# HTTP API на Litestar

Установите библиотеку с дополнением для HTTP API.

```bash
pip install "identity-hub[litestar]"
```

Из `identity_hub.web` импортируйте `create_identity_api` и `Principal`.
Фабрика принимает уже созданный хаб. Запускайте и закрывайте его в жизненном цикле
приложения проекта. Ниже основное приложение подключает API по адресу `/api/identity`.

```python
import os
from contextlib import asynccontextmanager
from secrets import compare_digest

from litestar import Litestar, Request, asgi, get

from identity_hub import IdentityHub
from identity_hub.web import Principal, create_identity_api


def create_app(hub: IdentityHub) -> Litestar:
    token = f"Bearer {os.environ['IDENTITY_API_TOKEN']}".encode()

    def auth(request: Request) -> Principal | None:
        supplied = request.headers.get("authorization", "").encode()
        if compare_digest(supplied, token):
            return Principal("operator", spaces=frozenset({"main"}))
        return None

    @asynccontextmanager
    async def run_hub(app: Litestar):
        async with hub:
            await hub.spaces.ensure("main", "Основное")
            yield

    @get("/status", sync_to_thread=False)
    def status() -> dict[str, str]:
        return {"status": "ok"}

    identity_api = create_identity_api(hub=hub, auth=auth)
    mount = asgi("/api/identity", is_mount=True, copy_scope=True)(identity_api.__call__)
    return Litestar([status, mount], lifespan=[run_hub])
```

Функция `auth(request)` получает запрос Litestar. Подойдёт и обычная функция, и
`async def`. Верните `Principal` для принятого пользователя или `None` для ответа 401.
Подключённое приложение использует эту функцию для своих ручек. Вход для ручек проекта
настраивается в проекте. При подключении к FastAPI или Starlette передайте приложение в
`mount`. Зависимости FastAPI через `Depends` действуют только на ручках проекта.

В [запускаемом примере на Litestar](../../examples/litestar_project/README.md) есть своя ручка проекта,
общий вход по токену и тестовые аккаунты. Пример работает в памяти или с PostgreSQL.

## Права и пространства

- Чтение требует `read`, изменения требуют `write`. У `Principal("operator")`
  по умолчанию есть право `read`.
- `spaces=None` даёт доступ ко всем пространствам. Множество содержит точные имена,
  а пустое множество закрывает доступ ко всем пространствам.
- Список пространств учитывает разрешения пользователя. Запрос по имени вне его списка
  получает 403. Если имя разрешено, а пространства с таким именем нет, ответ будет 404.

## Ручки и разделы

| Ручка внутри приложения | Ответ | Раздел |
|---|---|---|
| `GET /v1/me` | Имя, права и разрешённые пространства текущего пользователя | Всегда включена |
| `GET /v1/spaces` | Список доступных пространств | `catalog` |
| `GET /v1/spaces/{space}/services` | Список активных сервисов и счётчики для указанного пространства | `catalog` |
| `GET /v1/spaces/{space}/services/{service}` | Описание сервиса, в том числе созданного во время работы | `catalog` |
| `GET /v1/spaces/{space}/services/{service}/fields` | Каталог полей сервиса | `catalog` |
| `GET /v1/spaces/{space}/services/{service}/view-options` | Колонки, фильтры и вид по умолчанию | `accounts` |
| `POST /v1/spaces/{space}/accounts/query` | Страница аккаунтов | `accounts` |
| `POST /v1/spaces/{space}/accounts/facets` | Числа по фильтрам | `accounts` |
| `GET /v1/spaces/{space}/accounts/{id}` | Карточка аккаунта | `accounts` |
| `POST /v1/spaces/{space}/accounts/{id}/commands` | Команда для одного аккаунта | `accounts` |
| `POST /v1/spaces/{space}/accounts/bulk` | Результаты по выбранным аккаунтам | `accounts` |

По умолчанию включены все разделы. Передайте `include={"catalog"}`, чтобы включить
только каталог, или `exclude={"catalog"}`, чтобы выключить его. `include=set()`
оставляет только `/v1/me`. Выключенные ручки отвечают 404 и исчезают из OpenAPI.
Неизвестное имя раздела или одновременная передача `include` и `exclude` вызывает
`ValueError` при создании приложения.

Описание OpenAPI открывается без входа и содержит только контракт HTTP API. В примере
оно доступно по адресу `/api/identity/schema`, а описание проекта остаётся у проекта.
Передайте `openapi=False`, чтобы отключить описание Identity Hub.

В пределах `/v1` существующие пути, методы и поля ответов сохраняются. Поля
сохраняют тип и смысл. Обязательные поля по-прежнему присутствуют, а поля,
которые исключали `null`, по-прежнему возвращают значение своего типа.
Клиенту следует игнорировать новые поля ответа и отображать незнакомые статусы
как обычный текст. Новые параметры и поля тела запроса необязательны, а принятые
значения перечислений остаются доступными. Ломающие изменения выходят в `/v2`.
Предыдущая версия остаётся доступной ещё один выпуск с предупреждением.

## Ошибки

Ошибки возвращаются как JSON с полями `code`, `message` и `details`.

```json
{"error": {"code": "forbidden", "message": "Доступ запрещён", "details": []}}
```

| Статус | Причина |
|---|---|
| 400 | Litestar не смог разобрать запрос, код `bad_request` |
| 401 | Проект не подтвердил вход, код `unauthorized` |
| 403 | Недостаточно прав или пространство недоступно, код `forbidden` |
| 404 | Объект или ручка не найдены, код `not_found` |
| 405 | Метод для ручки не поддерживается, код `method_not_allowed` |
| 409 | Конфликт, например `already_exists` или `concurrent_modification` |
| 422 | Ошибка проверки параметров или данных, код `validation_error`. В `details` передаются её подробности |
| 500 | Внутренняя ошибка, код `internal`. Подробности исключения остаются в журнале проекта |
## Список

Раздел `accounts` включён по умолчанию. Ручки списка и чисел требуют `read`.
Префикс ниже — `/v1/spaces/{space}`.

`GET /services/{service}/view-options` возвращает каталог `columns` с признаками
`sortable` и `filterable`, доступные `blocks` с признаком `has_counts` и
`defaults` с ключами колонок и блоков. Состав исходного вида зависит от описания
сервиса. Колонки `data.*` доступны в карточке.

`POST /accounts/query` возвращает `rows`, `next_cursor` и `total`. Пример тела:

```json
{
  "service": "telegram",
  "q": "tag:work",
  "filters": {"lifecycle": ["ready"], "profile.country": "UA"},
  "columns": ["external_ref", "profile.country", "access"],
  "sort": "external_ref",
  "desc": false,
  "limit": 50,
  "count": true
}
```

`service` и остальные поля необязательны. `q` использует синтаксис поиска
библиотеки. В `filters` передавайте условия `AccountSearchOptions` по их именам,
а для `auth`, `standing`, `availability`, `lifecycle` — списки значений.
Условия `profile.<key>` проверяют равенство типизированному значению. Для полей
дат указывайте часовой пояс. В строках всегда есть `id` и `revision`.
При пропуске `columns` используется исходный вид сервиса, а для нескольких
сервисов — основные системные колонки.
`limit` — от 1 до 500. Передайте `next_cursor` как `cursor` в запросе с той же
сортировкой. При `count: false` поле `total` равно `null`.

`access` содержит логин и пароль лучшей записи, её состояние, число записей и
сводки сессий без значений. Пароль передаётся открыто в JSON.

## Числа

`POST /v1/spaces/{space}/accounts/facets` принимает те же `service`, `q` и
`filters`, а также `blocks` (ключи блоков с `has_counts: true`) и `timeout`
в секундах (по умолчанию 2). В ответе `total` точный, а `blocks` содержит
числа по значениям выбранных блоков. Каждый блок учитывает условия остальных
блоков. Для значений прокси используйте `has_proxy: false` для `none` или
`proxy_status: ["<состояние>"]`. Значения `yes` и `no` блоков `leased` и
`has_override` соответствуют `true` и `false`. Если подсчёт блоков не уложился
в срок, `timed_out` равен `true`, а `blocks` — `null`.

## Карточка

`GET /v1/spaces/{space}/accounts/{id}` требует право `read`. Возвращаются
`revision`, профиль, атрибуты, метки, теги и заметка, а также состояния,
верификации, связи, аренды, прокси и прочие поля карточки. В `data` перечислены
все неймспейсы из `Service.data`. Каждый содержит `value`, `schema_version`,
`version` и `updated_at` или `null`, если запись ещё не сохранена.
`credentials` содержит все записи доступов, а `sessions` — записи сессий.
Оба массива включают исходные значения в поле `value`.

## Команды

`POST /v1/spaces/{space}/accounts/{id}/commands` требует `write`.
В теле передаются `action`, параметры в `params` и необязательная `revision`.
Хаб использует имя пользователя из `Principal` как автора. При устаревшей
ревизии возвращается 409 с кодом `revision_conflict`. Успешный ответ содержит
`id`, `ok: true` и `error: null`.

```json
{"action": "add_tags", "params": {"tags": ["checked"]}, "revision": 12}
```

| `action` | Поля `params` |
|---|---|
| `add_tags`, `remove_tags`, `set_tags` | `tags` |
| `update_labels`, `replace_labels` | `labels` |
| `set_note` | `note` (строка или `null`) |
| `update_profile`, `replace_profile` | `profile` |
| `replace_attributes` | `attributes` |
| `activate`, `retire` | `reason` по правилам перехода |
| `set_lifecycle` | `state`, `reason` по правилам перехода |
| `restore_standing`, `ban`, `freeze` | `reason` |
| `cool_down` | Одно из `until` или `for_`, необязательная `reason` |
| `override` | `region`, `state`, `reason`, необязательные `key`, `code`, `until`, `pin_for` |
| `unpin` | `region`, `reason`, необязательный `key` |
| `replace_credentials` | `credentials`, необязательный `reset_auth` |
| `replace_session` | `session`, необязательные `slot`, `expires_at`, `mode`, `expected_session_revision` |
| `delete` | Необязательный `revoke` для отзыва живой аренды |

Длительности `for_` и `pin_for` принимают секунды или строки ISO 8601.
Для `until` и `expires_at` указывайте часовой пояс. Параметры `update_labels`
и `update_profile` сливаются с текущими значениями, `null` в значении удаляет ключ.

## Действия с выбранными

`POST /v1/spaces/{space}/accounts/bulk` требует `write`. Передайте `action`
и `params` так же, как для одной команды. Укажите либо `ids` (до 500 UUID),
либо условия списка `service`, `q`, `filters`. Для выборки всех аккаунтов
передайте `q: ""`. Если условия отбирают больше 500 аккаунтов, запрос
получает 422 до выполнения команд.

Ответ содержит массив `results` с полями `id`, `ok` и `error`.
Ошибка одного аккаунта возвращается в общем формате `code`, `message`,
`details`; другие аккаунты могут быть успешно изменены. Повторяющиеся UUID
обрабатываются один раз.

`activate`, `retire`, `restore_standing`, `override` и `delete`
используют пакетные команды библиотеки с изоляцией отказов отдельных аккаунтов.
Остальные команды работают в отдельных транзакциях для каждого аккаунта.
При сбое хранилища запрос прерывается. В случае отдельных транзакций
ранее завершённые команды сохраняются. Команда по фильтрам фиксирует набор
UUID перед выполнением. Проверка ожидаемой ревизии доступна в одиночной команде.
