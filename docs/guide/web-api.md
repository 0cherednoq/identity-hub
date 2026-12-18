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
настраивается в проекте. Как подключить API к проекту на FastAPI, описано в разделе
[FastAPI](#fastapi).

В [запускаемом примере на Litestar](../../examples/litestar_project/README.md) есть своя ручка проекта,
общий вход по токену и тестовые аккаунты. Пример работает в памяти или с PostgreSQL.

## FastAPI

Приложение из `create_identity_api` подключается к FastAPI через `app.mount`. Ответы, ошибки и
описание API те же, что у отдельного приложения и внутри Litestar.

```bash
pip install "identity-hub[litestar]" fastapi
```

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI

from identity_hub import IdentityHub
from identity_hub.web import create_identity_api


def create_app(hub: IdentityHub) -> FastAPI:
    @asynccontextmanager
    async def run_hub(app: FastAPI):
        async with hub:
            await hub.spaces.ensure("main", "Основное")
            yield

    app = FastAPI(lifespan=run_hub)

    @app.get("/status")
    def status() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/api/identity", create_identity_api(hub=hub, auth=auth))
    return app
```

Функция `auth` здесь та же, что в примере выше: она получает запрос Litestar.

Ограничения:

- Litestar ставится как зависимость и в проекте на FastAPI. API Identity Hub написано на нём,
  отдельный сервер для Litestar не нужен.
- `Depends` из FastAPI на ручки библиотеки не действует. Пользователя для них определяет только `auth`.
  Если проект проверяет вход через `Depends`, вынесите проверку в функцию и вызывайте её из обоих мест.
- Обработчики исключений FastAPI на ручки библиотеки тоже не действуют. Ошибки приходят в формате
  из раздела [Ошибки](#ошибки). Промежуточные слои проекта, например CORS, оборачивают всё приложение
  и действуют на подключённое API.
- FastAPI не запускает подключённые приложения. Хаб запускайте в `lifespan` самого проекта.
- Описание проекта по адресу `/openapi.json` не содержит ручек Identity Hub. Их описание открывается
  по адресу `/api/identity/schema`.
- Префикс сервера за прокси (`uvicorn --root-path /proxy`) поддерживается: API отвечает по адресу
  `/proxy/api/identity/...`.
- В строгом режиме mypy сообщает о несовпадении типов в `app.mount`, потому что Litestar и Starlette
  описывают ASGI по-разному. Во время работы ошибки нет. Строку можно пометить `# type: ignore[arg-type]`.

В [запускаемом примере на FastAPI](../../examples/fastapi_project/README.md) ручка проекта проверяет
токен через `Depends`, а API Identity Hub использует ту же проверку через `auth`.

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
| `GET /v1/spaces/{space}/services/{service}/sources` | Источники импорта сервиса | `imports` |
| `POST /v1/spaces/{space}/services/{service}/sources/{index}/read` | Записи и проблемы чтения | `imports` |
| `POST /v1/spaces/{space}/imports/check` | Проверка записей без сохранения | `imports` |
| `POST /v1/spaces/{space}/imports/run` | Отчёт синхронного импорта | `imports` |
| `POST /v1/spaces/{space}/imports/stage` | UUID фонового прогона | `imports` |
| `GET /v1/spaces/{space}/imports/runs` | Последние фоновые прогоны | `imports` |
| `GET /v1/spaces/{space}/imports/runs/{id}` | Состояние и отчёт прогона | `imports` |
| `POST /v1/spaces/{space}/imports/runs/{id}/cancel` | Подтверждение запроса на отмену | `imports` |
| `GET /v1/spaces/{space}/leases` | Активные аренды, окна и срезы сводки | `leases` |
| `GET /v1/spaces/{space}/leases/history` | Страница истории аренд | `leases` |
| `GET /v1/spaces/{space}/leases/{lease_id}/logs` | Журнал воркера по аренде | `leases` |
| `POST /v1/spaces/{space}/leases/{lease_id}/revoke` | Отзыв одной аренды | `leases` |
| `POST /v1/spaces/{space}/leases/accounts/{id}/revoke` | Отзыв всех аренд аккаунта | `leases` |
| `GET /v1/spaces/{space}/events` | Страница журнала событий | `events` |
| `GET /v1/spaces/{space}/events/{id}` | Подробности события | `events` |
| `GET, POST /v1/spaces/{space}/notifications/channels` | Список и создание каналов Telegram | `notifications` |
| `PATCH /v1/spaces/{space}/notifications/channels/{id}` | Правка канала Telegram | `notifications` |
| `POST /v1/spaces/{space}/notifications/channels/{id}/enabled` | Включение или отключение канала | `notifications` |
| `POST /v1/spaces/{space}/notifications/channels/{id}/test` | Тестовое сообщение | `notifications` |
| `GET, POST /v1/spaces/{space}/notifications/rules` | Список и создание правил | `notifications` |
| `PATCH, DELETE /v1/spaces/{space}/notifications/rules/{id}` | Правка и удаление правила | `notifications` |
| `GET /v1/spaces/{space}/notifications/deliveries` | Журнал уведомлений | `notifications` |
| `POST /v1/spaces/{space}/notifications/deliveries/{id}/retry` | Повтор уведомления | `notifications` |
| `GET, POST /v1/spaces/{space}/webhooks/endpoints` | Список и создание получателей | `webhooks` |
| `PUT /v1/spaces/{space}/webhooks/endpoints/{id}` | Замена параметров получателя | `webhooks` |
| `POST /v1/spaces/{space}/webhooks/endpoints/{id}/enabled` | Включение или отключение получателя | `webhooks` |
| `POST /v1/spaces/{space}/webhooks/endpoints/{id}/test` | Тестовый запрос | `webhooks` |
| `POST /v1/spaces/{space}/webhooks/endpoints/{id}/rotate-secret` | Смена ключа подписи | `webhooks` |
| `GET /v1/spaces/{space}/webhooks/deliveries` | Журнал вебхуков | `webhooks` |
| `POST /v1/spaces/{space}/webhooks/deliveries/{id}/retry` | Повтор доставки вебхука | `webhooks` |
| `GET /v1/spaces/{space}/overview` | Счётчики пространства и сервисов | `overview` |
| `GET /v1/spaces/{space}/overview/pools` | Пулы по арендам за период | `overview` |
| `POST /v1/spaces/{space}/overview/pool-capacity` | Ёмкость пула по переданным условиям | `overview` |
| `GET /v1/spaces/matrix` | Сводка доступных пространств | `overview` |
| `POST /v1/spaces/create` | Создание пространства | `overview` |
| `PATCH /v1/spaces/{space}` | Название и часовой пояс пространства | `overview` |
| `GET /v1/background` | Снимок фоновых процессов | `overview` |
| `POST /v1/spaces/{space}/analytics/series` | Временной ряд с группировкой и фильтрами | `analytics` |
| `GET /v1/spaces/{space}/analytics/funnel` | Воронка | `analytics` |
| `GET /v1/spaces/{space}/analytics/time-to` | Время до события | `analytics` |
| `GET /v1/spaces/{space}/analytics/cohorts` | Когорты | `analytics` |
| `GET /v1/spaces/{space}/analytics/ban-rate` | Доля банов | `analytics` |
| `GET /v1/spaces/{space}/analytics/utilization` | Загрузка парка и тепловая карта | `analytics` |
| `GET /v1/spaces/{space}/analytics/proxy-quality` | Качество прокси | `analytics` |
| `GET /v1/geo` | Сведения о базе стран и ссылка на DB-IP | `geo` |
| `POST /v1/geo/download` | Скачивание DB-IP Lite и замена базы | `geo` |
| `POST /v1/geo/upload` | Загрузка своего файла базы | `geo` |
| `POST /v1/spaces/{space}/geo/assign` | Страна по базе для прокси пространства | `geo` |
| `POST /v1/spaces/{space}/geo/proxies/check` | Проверка списка прокси со страной по базе | `geo` |
| `POST /v1/spaces/{space}/geo/proxies/import` | Запись списка прокси со страной по базе | `geo` |
| `GET /v1/spaces/{space}/proxies` | Страница прокси с фильтрами и загрузка групп | `proxies` |
| `GET, PATCH /v1/spaces/{space}/proxies/{id}` | Карточка прокси с паролем и её правка | `proxies` |
| `POST /v1/spaces/{space}/proxies/{id}/enabled` | Включение или выключение прокси | `proxies` |
| `POST /v1/spaces/{space}/proxies/{id}/status` | Ручная смена статуса прокси | `proxies` |
| `GET, POST /v1/spaces/{space}/proxies/groups` | Список и создание групп прокси | `proxies` |
| `PATCH, DELETE /v1/spaces/{space}/proxies/groups/{name}` | Правка и удаление пустой группы | `proxies` |
| `POST /v1/spaces/{space}/proxies/check` | Проверка списка прокси без записи | `proxies` |
| `POST /v1/spaces/{space}/proxies/import` | Запись списка прокси | `proxies` |
| `POST /v1/spaces/{space}/proxies/delete-down` | Удаление неработающих прокси без аккаунтов | `proxies` |
| `POST /v1/spaces/{space}/proxies/bulk` | Действие над выбранными прокси, итог по каждому | `proxies` |
| `DELETE /v1/spaces/{space}/proxies/{id}` | Удаление прокси | `proxies` |
| `POST /v1/spaces/{space}/proxies/{id}/move` | Перенос прокси в другую группу | `proxies` |
| `GET /v1/spaces/{space}/proxies/{id}/accounts` | Страница аккаунтов, привязанных к прокси | `proxies` |
| `POST /v1/spaces/{space}/proxies/groups/{name}/check` | «Проверить группу» в фоне | `proxies` |
| `POST /v1/spaces/{space}/proxies/groups/{name}/places` | Учёт мест группы | `proxies` |
| `GET, POST /v1/spaces/{space}/services/{service}/proxy-rules` | Правила прокси сервиса: чтение, расчёт, сохранение | `proxies` |
| `POST /v1/spaces/{space}/services/{service}/proxies/replace-down` | «Заменить сейчас»: расчёт и выполнение | `proxies` |
| `POST /v1/spaces/{space}/services/{service}/accounts/aggregate` | Итоги полей по отобранным аккаунтам | `fields` |
| `GET /v1/spaces/{space}/accounts/{id}/fields/{key}/history` | Страница истории поля аккаунта | `fields` |
| `GET /v1/spaces/{space}/services/{service}/fields/{key}/series` | Ряд прироста или остатка поля | `fields` |
| `POST /v1/spaces/{space}/fields/rebuild-hours` | Ручной пересчёт приростов за период | `fields` |
| `GET, PUT, DELETE /v1/services/{service}/view` | Вид списка аккаунтов: итоговый, запись и сброс части | `views` |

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
| 413 | Тело запроса превышает предел, код `payload_too_large` |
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
| `patch_data` | `namespace`, `changes`, `reason`, необязательная `expected_version` |
| `assign_proxy` | `reason`, необязательный `proxy_id`: без него прокси выбирается по правилам сервиса |
| `unbind_proxy` | `reason` |

Длительности `for_` и `pin_for` принимают секунды или строки ISO 8601.
Для `until` и `expires_at` указывайте часовой пояс. Параметры `update_labels`
и `update_profile` сливаются с текущими значениями, `null` в значении удаляет ключ.

`patch_data` правит поля документа `Service.data` из карточки через `space.data.patch`:
`changes` меняет только переданные поля, в том числе внутри вложенных моделей. Правка
записывается в журнал как ручная (`correction`) с причиной `reason`. Для числового поля
с историей `reason` обязательна, иначе 422. Версию документа из `data.<неймспейс>.version`
карточки передавайте в `params.expected_version`: при устаревшей версии ответ 409
`concurrent_modification`. Поле `revision` для этой команды не принимается.

`assign_proxy` без `proxy_id` назначает прокси сейчас по правилам сервиса, как выдача
(`proxies.assign`): группы, доступ, фильтры, пределы. Текущая пара считается занятой, поэтому
при пределе «аккаунтов на прокси» аккаунт уходит на другой свободный. С `proxy_id` это
доверенное назначение администратора (`proxies.rebind`): проверяются только включение,
состояние `alive` и общий предел прокси. `unbind_proxy` снимает пару (`proxies.unbind`), следующая
аренда выберет прокси заново. Нет места — 409 `no_resource_available`, пара изменилась
параллельно — 409 `proxy_assignment_conflict`. `revision` для этих команд не принимается.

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

`activate`, `retire`, `restore_standing`, `override`, `delete`, `assign_proxy` и `unbind_proxy`
используют пакетные команды библиотеки с изоляцией отказов отдельных аккаунтов.
Остальные команды работают в отдельных транзакциях для каждого аккаунта.
При сбое хранилища запрос прерывается. В случае отдельных транзакций
ранее завершённые команды сохраняются. Команда по фильтрам фиксирует набор
UUID перед выполнением. Проверка ожидаемой ревизии доступна в одиночной команде.

## Импорт

Раздел `imports` включён по умолчанию. Префикс путей ниже — `/v1/spaces/{space}`.
Список источников, проверка и чтение прогонов требуют `read`. Выполнение кода
источника, синхронный и фоновый импорт и отмена требуют `write`.

1. Запросите `GET /services/{service}/sources`. Каждый источник содержит `index` с нуля,
   `title`, подсказку по форматам `accepts` и JSON-схему параметров `options` либо `null`.
   Прежние импортёры доступны через источник «Файлы».
2. Вызовите `POST /services/{service}/sources/{index}/read` с телом `multipart/form-data`.
   Повторите поле `files` для каждого файла и передайте параметры объекта JSON в текстовом поле
   `options`. Для источника с одними параметрами достаточно поля `options`. Файлы доступны
   источнику под исходными именами на время чтения. Параметр запроса `timeout` задаёт предел
   в секундах от значения строго больше 0 до 300 включительно. По умолчанию это 60 секунд.
3. Сохраните `records` в черновике клиента. Запись содержит все поля `ImportRecord` и номер `row`
   с единицы. Массив `problems` содержит место и описание каждой проблемы чтения.
   Если источник прервался или истёк таймаут, ответ включает записи, полученные к этому моменту.
4. Отправьте отредактированные `records` и имя `service` в `POST /imports/check`.
   Необязательный `on_existing` принимает режимы из `OnExisting`, по умолчанию `skip`.
   В режиме `update` можно указать пути очистки в поле записи `clear`.
   Массив ответа `records` соответствует порядку записей в запросе и содержит найденные
   совпадения и ошибки полей. Поле `row` можно оставить для сопоставления на клиенте.
5. Передайте тот же черновик в `POST /imports/run` или `POST /imports/stage`.
   Обе ручки используют имя из `Principal` как автора и принимают `merge_sessions`
   (`keep` по умолчанию или `replace`), `verify_login` и необязательный `run_id`.
   `run` возвращает отчёт библиотеки и принимает `batch_size` и `max_identities`.
   Предел для создаваемых прокси по умолчанию равен 3. Явное `null` снимает общий предел.
   `stage` принимает описание `source` (по умолчанию `http`) и общие `labels`.
   Ответ 202 содержит `id` фонового прогона, который обработает диспетчер хаба.

`verify_login` по умолчанию равен `true` и передаётся в библиотечный параметр
`verify_sessions`. При этом импортированная сессия ждёт проверки. Для `run` запуск
проверки входа определяется политикой `Service.default_accept`. Фоновый прогон
сохраняет флаг проверки сессий в своём состоянии.

Получите `GET /imports/runs` для списка прогонов от новых к старым.
Параметр `limit` принимает от 1 до 500, по умолчанию 100.
`GET /imports/runs/{id}` возвращает состояние, счётчики и отчёт прогона.
`POST /imports/runs/{id}/cancel` возвращает `{"cancelled": true}`, если библиотека
приняла запрос. Пачка в обработке успеет завершиться.

В записях байты передаются объектом вида `{"$identity_hub.base64": "AP8="}`
со стандартной строкой Base64 с заполнением. Сессии и доступы передаются в исходном виде,
включая значения секретов. Сохраняйте их в черновике без изменений, если клиент
редактирует только обычные поля.

`create_identity_api(max_upload_bytes=...)` задаёт предел тела запроса в байтах
для раздела `imports`. По умолчанию предел составляет 100 МиБ и включает весь JSON
или multipart вместе с его служебными полями.


## Аренды и события

Для журнала событий, истории аренд и обоих журналов доставок передайте `limit` от 1 до 200.
По умолчанию возвращается до 50 записей. Если ответ содержит `next_before`, передайте
его первый элемент в `before_at`, а второй в `before_id`. Используйте тот же набор фильтров.
Время курсора содержит часовой пояс. У аренды и события идентификатор — UUID, у доставки — целое число.

Сводка аренд возвращает `live` и `expired_unclosed`, окна за 15 минут, час, 6 и 24 часа,
срезы и точки графика. Сводка и история принимают `pool`, `service` и `holder`. Для сводки
`group_by` принимает `pool` (по умолчанию), `service`, `holder` или `purpose`.
Для отзыва требуется `write` и непустое поле `reason`. Автор берётся из `Principal.name`.
Отзыв по UUID аренды возвращает 404, если живой аренды нет. Для существующего аккаунта
без живых аренд массовый отзыв возвращает `{"revoked": false}`.

Журнал воркера по аренде возвращает `items` и `next_after`. Записи идут в порядке записи;
передайте `next_after` в `after`, чтобы получить следующую страницу. `limit` от 1 до 200, по
умолчанию 100. `min_level` принимает числовой уровень `logging` (`30` для `WARNING`), `since`
и `until` отбирают записи по времени на воркере и требуют часовой пояс. У записи есть `id`,
`lease_id`, `identity_id`, `ts`, `level`, `level_name`, `message` и `fields`. Аренда другого
пространства и аренда без записей дают пустой список.

Журнал событий принимает `type`, `group`, `severity`, `service`, `identity_id`, `proxy_id`,
`lease_id`, `actor`, `occurred_from` и `occurred_to` с часовым поясом. Передайте
`include_journal=true`, чтобы включить служебные события. Подробности по UUID содержат полные
данные события, доступные в библиотечном журнале.

## Уведомления и вебхуки

Списки и журналы требуют `read`. Создание, правка, включение, удаление, тест и повтор
доставки требуют `write`. Создание возвращает 201 с `id`. Правка, включение, удаление,
ротация ключа и повтор доставки возвращают 204. Автор успешной команды интеграции
записывается в аудит из `Principal.name`. Команда и запись аудита выполняются отдельными
вызовами библиотеки.

- Для канала Telegram передайте `title`, `chat_id`, `bot_token` и при наличии темы
  `thread_id`. В `PATCH` передаются изменяемые поля. `thread_id: null` сбрасывает тему.
  Ручка `/enabled` принимает `enabled`, а `/test` принимает `text` и возвращает 204.
- Для правила укажите `name`, `channel_id`, `event_types` и при необходимости
  `min_severity`, `filter`, `digest_seconds`, `template`. При правке можно также
  менять `enabled`. `digest_seconds: null` включает отправку без сводки, а
  `template: null` сбрасывает шаблон.
- Для нового вебхука передайте `url`, `secret` и `event_types`. Создание и правка
  принимают `min_severity`, `filter`, `description` и `ordered`. При правке укажите
  заново `url` и `event_types`. `ordered` можно пропустить, чтобы сохранить порядок.
  Ручка `/enabled` принимает `enabled` и необязательный `reason`.
- Ручка `/rotate-secret` принимает новый `secret` и `overlap` в секундах или
  формате ISO 8601. В течение этого периода обычные доставки подписываются обоими
  ключами. По умолчанию период длится час.
- Ручка `/test` вебхука возвращает `response_code` получателя. Тестовые отправки
  используют библиотечные пробы и проходят вне журнала доставок.

Списки и ответы команд скрывают ключи подписи и токены ботов. Для вебхука список
содержит `masked_target` без пути и параметров URL. Текущие библиотечные модели
каналов и вебхуков не содержат метаданных о наличии и времени смены секрета.

## Обзор и фоновые процессы

`GET /v1/spaces/{space}/overview` и `GET /v1/spaces/matrix` принимают необязательный
`service`. Матрица использует точные имена из `Principal.spaces`. `GET /v1/background`
доступен без выбора пространства и ограничивает счётчики очередей той же областью доступа.

Для запроса ёмкости нужны `name` и `service`. Можно указать `tags`, `labels`,
`profile`, `capacity_low`, `max_holders` и `proxy_policy` с полями `group`, `sticky`
и `on_proxy_down`. Вызов требует `read` и использует временное определение пула.

Создание пространства принимает `slug` и необязательный `title`. Требуется `write`
для переданного имени. При успехе ответ 201 содержит `id`, `slug`, `title` и
`timezone`. Занятое имя возвращает 409.

`PATCH /v1/spaces/{space}` принимает необязательные `title`, `timezone` (имя IANA, например
`Europe/Moscow`) и `reason`. Требуется `write` для этого пространства. Slug не меняется,
неизвестный пояс возвращает 422. Ответ 200 содержит `id`, `slug`, `title` и `timezone`.
Изменение записывает событие `space.updated` с автором из `Principal.name`. Пространства с
именами `matrix` и `create` этой ручкой не меняются: их пути заняты сводкой и созданием, ответ
405. Для них используйте `hub.spaces.update`.

`GET /v1/spaces/{space}/overview/pools` принимает `days` от 1 до 366, по умолчанию 7, и
возвращает `generated_at`, `since` и `pools`. У пула есть `pool`, `service`, `active` (открытые
аренды сейчас), `acquired` (взятые за период) и `last_acquired_at`. Пулы объявляет код воркеров,
поэтому пул, по которому за период не было аренд, в списке не виден.

## Аналитика

Все отчёты требуют `read`. Передайте `start` и `end` в ISO 8601 с часовым поясом.
Для `POST /series` в теле нужны также `metric` и `bucket_size` из `1m`, `1h`, `1d`.
`group_by` группирует ряд, а `dimensions` задаёт фильтры по измерениям. Пример метрики —
`identities.added` с группировкой по `service`. Ряды читаются из готовых rollups.

Для остальных отчётов передайте период и дополнительные параметры в URL.
`time-to` требует `metric`, например `added_to_banned`. Для `ban-rate` укажите
`group_by` из `service`, `batch`, `tag`, `proxy_pool`. Для `cohorts` повторяйте
параметр `offsets` для каждого смещения в днях. `funnel`, `time-to`, `cohorts`,
`ban-rate` и `utilization` принимают необязательный `service`.

## Поля: итоги, история и ряды

Раздел `fields` включён по умолчанию. Чтение требует `read`, пересчёт требует `write`.
Префикс ниже — `/v1/spaces/{space}`. Ключ поля в адресе пишется как в каталоге, например
`data.farm.wallet.coins`: точки входят в ключ и не делят путь.

`POST /services/{service}/accounts/aggregate` считает меры по всем аккаунтам сервиса, которые
отбирают `q` и `filters`. Условия разбираются той же функцией, что у `accounts/query` и
`accounts/facets`, поэтому итог относится к тем же аккаунтам, что и `total` списка, а не к
странице.

```json
{
  "measures": [{"field": "data.farm.wallet.coins", "action": "sum"}],
  "group_by": "standing",
  "q": "tag:daily",
  "filters": {"lifecycle": ["ready"]}
}
```

`action` принимает `sum`, `avg`, `min`, `max` и `count`, правила те же, что у
`space.fields.aggregate` ([итоги по полям](02-services.md#итоги-по-полям)). Ответ содержит
`total` и `groups`. У каждой группы есть `key`, `accounts`, `other` и `measures` в порядке
запроса: `value`, `with_value` и `invalid`. Числовые итоги приходят строкой, чтобы не терять
точность. Без `group_by` список `groups` пуст.

`GET /accounts/{id}/fields/{key}/history` возвращает `items` от новых записей к старым и
`next_cursor`. Передайте его в `cursor`, чтобы получить следующую страницу. `limit` от 1 до 500,
по умолчанию 100. `start` и `end` с часовым поясом ограничивают время: `start <= changed_at < end`.
У записи есть `changed_at`, `kind` (`initial`, `change`, `correction`, `removed`), `old`, `new`,
`delta`, `actor`, `lease_id` и `reason`. Числа приходят строкой. Поле без истории даёт 422,
аккаунт другого пространства 404.

`GET /services/{service}/fields/{key}/series` принимает `start` и `end` с часовым поясом,
`mode` (`increase` по умолчанию или `balance`) и `bucket` (`hour` по умолчанию или `day`).
Ответ содержит до 1000 точек `points` от старых к новым. У точки есть `start`, `value`,
`increase`, `decrease`, `changes` для прироста и `accounts`, `standings`, `taken_at` для
остатка. Если за интервал нет пересчитанного часа или среза, `value` равно `null`, а не нулю.
Сутки считаются в часовом поясе пространства, смысл режимов описан у
[`space.fields.series`](03-accounts.md#приросты-и-остатки).

`POST /fields/rebuild-hours` принимает `start`, `end` с часовым поясом и `force` (по умолчанию
`false`) и пересчитывает приросты полей пространства за период из журнала. Ответ содержит
число строк итогов `rows`. Период старше срока хранения журнала без `force: true` даёт 422.

## Прокси

Раздел `proxies` включён по умолчанию. Чтение требует `read`, изменения требуют `write`,
автор изменений берётся из `Principal.name`. Префикс ниже — `/v1/spaces/{space}`.

- `GET /proxies` принимает фильтры `group`, `status` (`alive`, `quarantined`, `dead`), `kind`,
  `country`, `scheme` (протокол), `capacity` (`available`, `full`, `unbound`) и `enabled`.
  Страницы идут от новых к старым: `limit` от 1 до 200, курсор `next_before` передаётся
  в `before_at` и `before_id`. В ответе `items` без логина и пароля и `groups` с загрузкой
  каждой группы. У нового прокси `checked_at` равен `null`: его ещё не проверяли.
- `GET /proxies/{id}` возвращает карточку `proxy`, привязанные аккаунты `bound_identities` и
  историю привязок `history` (`history_limit`, `history_before_at`, `history_before_id`).
  Как и пароли аккаунтов, адрес `url` с логином и паролем, `username` и `password` передаются
  открыто.
- `PATCH /proxies/{id}` меняет переданные `kind`, `country`, `username`, `password`; `null`
  очищает значение. Страна из правки получает источник `manual`. Ответ — карточка.
- `POST /proxies/{id}/enabled` принимает `enabled`. Для выключения нужна `reason`, `unbind: true`
  отвязывает аккаунты. `POST /proxies/{id}/status` принимает `status`, `reason` и необязательный
  `pin_for` в секундах или ISO 8601: на этот срок автоматика статус не меняет.
- `GET /proxies/groups` и `POST /proxies/groups` с `name`, `title`, `access` (список сервисов,
  `null` для общей группы), `provider_url` и `default_kind`. Ключ `name` постоянный,
  `PATCH /proxies/groups/{name}` меняет остальные поля. `DELETE` удаляет только пустую группу,
  иначе 422.
- `POST /proxies/check` (`read`) и `POST /proxies/import` (`write`) принимают `group`, `items`
  с `url` и необязательными `kind`, `country`, `country_source` и `max_identities`. Без поля
  `max_identities` действует прежний общий предел 3, явный `null` создаёт прокси без него.
  Запись принимает `on_conflict` (`fail` по умолчанию или `skip`) и `on_existing: "update"`:
  тогда совпавший прокси получает новые пароль, тип и страну. Страна по базе IP здесь не
  определяется, для этого есть те же ручки в разделе `geo`.
- `POST /proxies/delete-down` удаляет неработающие прокси без аккаунтов, необязательно только
  в группе `group`. Ответ содержит `deleted` и `rejected`.
- `DELETE /proxies/{id}` удаляет прокси. С привязанными аккаунтами нужен `?unbind=true`, иначе 422.
  Ответ — `id` и `unbound`, число отвязанных аккаунтов. `POST /proxies/{id}/move` с `group`
  переносит прокси, привязки сохраняются; ответ — карточка. Перенос между группами с разным
  учётом мест и прокси строгой группы с занятыми местами получают 422.
- `GET /proxies/{id}/accounts` — аккаунты, привязанные к прокси, страницами, в том же виде, что
  `accounts/query`: `rows`, `next_cursor`, `total`. Параметры `columns`, `limit` (1–500), `cursor`,
  `count`.

### Действия с выбранными прокси

`POST /proxies/bulk` требует `write`. Тело: `action`, `params` и выборка — либо `ids` (до 1000),
либо `filters` с теми же условиями, что у `GET /proxies` (`group`, `status`, `kind`, `country`,
`scheme`, `capacity`, `enabled`). Условия, которые отбирают больше 1000 прокси, получают 422 до
выполнения. Ответ: `results` с `id`, `ok` и `error` в общем виде по каждому прокси; отказ одного
не отменяет остальные.

| `action` | Поля `params` | Команда библиотеки |
|---|---|---|
| `enable` | — | `set_enabled_many(..., True)` |
| `disable` | `reason`, необязательный `unbind` | `set_enabled_many(..., False)` |
| `move` | `group` | `move_many` |
| `delete` | необязательный `unbind` | `delete_many` |
| `set_kind` | `kind` (`null` очищает) | `update_many` |
| `set_country` | `country` (`null` очищает), источник `manual` | `update_many` |
| `set_status` | `status`, `reason`, необязательный `pin_for` | `override_many` |
| `check` | — | `recheck_many` в фоне |

### Проверка прокси

Библиотека в сеть не ходит: прокси проверяет функция проекта, которую передают в
`create_identity_api(proxy_checker=...)`. Она получает URL прокси с логином и паролем и
возвращает `True`, если прокси работает. Исключение функции считается сбоем самой проверки, а
не прокси. Один вызов ограничен `ProxyHealthPolicy.check_timeout` (15 с), проверки идут
параллельно по `check_concurrency` (8).

```python
import httpx

async def check_proxy(url: str) -> bool:
    try:
        async with httpx.AsyncClient(proxy=url, timeout=httpx.Timeout(10.0)) as client:
            response = await client.get("https://api.ipify.org")
    except httpx.HTTPError:
        return False  # прокси не ответил или оборвал соединение
    return response.status_code == 200

app = create_identity_api(hub=hub, auth=auth, proxy_checker=check_proxy)
```

Свой предел времени держите меньше `check_timeout`: тогда отказ прокси приходит от функции, а не
от общего предела. Контрольный адрес выбирайте надёжный: если в группе разом отказали все
проверенные прокси (два и больше), библиотека считает это сбоем адреса, прокси не меняет и пишет
событие `proxy.checker.failed`. Не логируйте `url`, в нём пароль.

`action: "check"` в `/proxies/bulk` и `POST /proxies/groups/{name}/check` («проверить группу»)
ставят проверку в фон и отвечают сразу: `queued` — сколько прокси поставлено (у группы — не
больше 1000), `results` у `bulk` пустой. Результат виден в списке и карточке: `checked_at` и
`status`. Проверяются и рабочие прокси: успех ставит дату проверки, отказ переводит прокси в
`quarantined`; недоступный прокси возвращается в `alive` после двух успешных проверок подряд.
Выключенные прокси тоже проверяются, включение не меняется. Одна группа проверяется не больше
чем одной задачей: повтор, пока проверка идёт, получает 409 `proxy_check_running`. Без
`proxy_checker` обе ручки отвечают 409 `proxy_checker_not_configured`. Задачи живут в процессе
приложения и отменяются при его остановке.

### Учёт мест группы

`POST /proxies/groups/{name}/places` переключает учёт мест группы через
`proxies.configure_group`: `capacity_accounting` (`allocations` — строгий учёт, по умолчанию, или
`bindings`), `reason` и `wait` — сколько секунд ждать окончания живых аренд пространства (0–60,
по умолчанию 0). При `wait: 0` ответ приходит сразу: если аренды есть, 422 с сообщением о drain.
С `wait` запрос держится, пока аренды не закончатся или не выйдет срок, затем отвечает группой
или той же 422. Новые аренды на это время выдаются как обычно, поэтому выдачу лучше остановить.
Ответ — группа с `capacity_accounting` и новой `revision`.

Правила сервиса: `GET /services/{service}/proxy-rules` возвращает `rules`, источник каждого
блока в `sources`, `revision`, `updated_by` и `updated_at`. Источники `service` и `pool` значат,
что блок задан в коде: его изменение получает 422. С `impact=true` ответ содержит расчёт
`impact`: сколько аккаунтов получат и потеряют прокси, сколько будут ждать, скольких прокси
не хватает. `POST` на тот же адрес принимает `revision`, блоки `rules` и `dry_run`.
Устаревшая ревизия получает 409 `concurrent_modification`. `dry_run: true` проходит те же
проверки, ничего не сохраняет и возвращает расчёт. Сохранённые правила общие для сервиса
во всех пространствах, поэтому сохранение без `dry_run` требует `write` и `spaces=None`.

`POST /services/{service}/proxies/replace-down` с `dry_run: true` показывает, сколько аккаунтов
с неработающим прокси получат новый (`replaced`) и сколько останутся (`kept`), и сами пары
`changes`. Без `dry_run` команда выполняет тот же расчёт и записывает его, необязательная `reason` попадает в события.

## Вид списка

`GET /v1/services/{service}/view` возвращает итоговый вид текущего пользователя: части
`columns`, `filters`, `sort`, `card`, `widgets`, источник каждой части в `sources` (`personal`,
`shared`, `code`, `auto`), предупреждения `warnings`, записи каталога для полей вида в `fields`
(подпись, тип, агрегаты) и ревизии сохранённых видов `shared` и `personal`. Владелец личного
вида — `Principal.name`. Вид общий для сервиса во всех пространствах, поэтому адрес не содержит
пространства.

Каждая часть берётся из первого источника, где она задана: личный вид, общий вид, вид в коде,
автоматический. Вид в коде передаётся параметром `create_identity_api(views={"farm": {...}})`;
неверная форма даёт `ValueError` при создании приложения. Автоматический вид строится из
описания сервиса, как `view-options`: колонки и блоки по умолчанию, блок карточки на каждый
источник полей, итог каждого поля с `sum`, новые аккаунты сверху.

```json
{
  "columns": [{"field": "external_ref"}, {"field": "profile.country", "display": "flag"}],
  "filters": [{"tab": "Состояние", "blocks": ["auth", "standing"]}],
  "sort": {"field": "created_at", "desc": true},
  "card": [{"title": "Кошелёк", "fields": ["data.wallet.coins"]}],
  "widgets": [
    {"type": "total", "field": "data.wallet.coins", "aggregate": "sum"},
    {"type": "series", "field": "data.wallet.coins", "mode": "increase", "days": 30}
  ]
}
```

Предупреждения: `field_missing` — поля больше нет, `block_missing` — блока фильтров больше нет,
`aggregate_forbidden` — агрегат запрещён (итог не считается), `history_missing` — у поля
графика нет истории, `sort_forbidden` — по полю нельзя сортировать, `field_new` — поле списка, которого нет
в сохранённых колонках. Записи с первыми пятью предупреждениями убраны из итога, остальной вид
работает.

`PUT /v1/services/{service}/view?scope=personal|shared` принимает `revision` и одну или несколько
частей; незаданные части остаются сохранёнными. Неизвестное поле, блок или агрегат получает 422
с именем, устаревшая ревизия — 409 `concurrent_modification`. `DELETE` на тот же адрес с
`scope` и необязательными `part` и `revision` сбрасывает часть (без `part` — весь вид). Оба
запроса возвращают итоговый вид. По умолчанию `scope=personal`: личный вид — настройка
пользователя, ему хватает права `read`. Общий вид требует `write` и доступа ко всем
пространствам (`spaces=None`), как сохранение правил прокси.

## Страна прокси по базе IP

Страна прокси определяется по файлу базы стран в формате MMDB без запросов в сеть.
Для этого нужно дополнение `geo`: оно ставит `maxminddb`. Дополнение `litestar` его
не включает, потому что без базы HTTP API работает полностью.

```bash
pip install "identity-hub[litestar,geo]"
```

Включите базу стран. Файл скачается сам при первом запуске.

```python
identity_api = create_identity_api(hub=hub, auth=auth, geo=True)
```

Параметр `geo` принимает `True` (каталог по умолчанию: `IDENTITY_HUB_GEO_DIR` или кеш
пользователя), путь к каталогу или готовый `identity_hub.geo.GeoDatabase`. В контейнере
каталог лучше держать на постоянном томе. Без параметра раздел `geo` отвечает «не настроено»,
проверка и запись прокси проходят без страны, а скачивание, загрузка и `assign` возвращают
409 `operation_not_allowed`.

Если файла базы нет, приложение скачивает его в фоне: при запуске и, если приложение
подключено внутрь FastAPI (там жизненный цикл вложенного приложения не запускается), при
первом запросе. Ни запуск, ни запрос скачивания не ждут, пока файла нет, страна
«не определено». Неудача повторяется не чаще раза в час. `geo_auto_fetch=False` автоскачивание
отключает. Скачать заранее можно командой `identity-hub geo fetch`, подробнее в
[разделе о прокси](09-proxies.md#установка-и-деплой).

- `GET /v1/geo` (`read`) возвращает `configured`, `available`, название базы `name`,
  дату сборки `built_at`, время замены файла `updated_at`, размер `size` в байтах и
  `stale`. Признак `stale` означает, что базе больше двух месяцев. В поле `source` лежит
  ссылка на [DB-IP](https://db-ip.com) и лицензия CC BY 4.0: лицензия требует показать
  ссылку рядом со страной. Поля `fetching`, `last_error` и `last_attempt_at` показывают
  автоскачивание в этом процессе: идёт ли оно, текст последней неудачи и время попытки.
- `POST /v1/geo/download` скачивает DB-IP Lite (страны) за текущий месяц, а если его ещё
  нет, за прошлый. В сеть ходит только эта ручка. Адреса прокси никуда не отправляются.
- `POST /v1/geo/upload` принимает поле `file` в `multipart/form-data`: файл `.mmdb` или
  `.mmdb.gz`. Так базу обновляют на сервере без интернета. Можно и просто положить файл
  `country.mmdb` в каталог: замена подхватится без перезапуска.
- Скачанный и загруженный файл сначала проверяется: он открывается, в нём есть страны,
  несколько известных адресов находятся. Только потом он заменяет прежний. Неверный файл
  получает 422, ошибка скачивания 502 `geo_download_failed`, прежний файл остаётся.
  Обе ручки меняют базу для всех пространств, поэтому требуют `write` и `spaces=None`.
- `POST /v1/spaces/{space}/geo/proxies/check` (`read`) и `.../geo/proxies/import` (`write`)
  принимают `group`, необязательный `max_identities` и `items`. Каждая строка содержит `url`
  и необязательные `kind`, `country`, `country_source`. Если страна в строке не задана,
  она берётся из базы по адресу прокси с источником `proxy_ip`. Обе ручки берут страну
  из одной функции, поэтому записывается то, что показала проверка. Страна, которую
  человек задал сам, имеет источник `manual`. Проверка возвращает `items` из
  `space.proxies.check` с полями `country` и `country_source`. Запись вызывает
  `create_many(on_existing="update")` и возвращает числа `created`, `updated`, `skipped`
  и `items`.
- `POST /v1/spaces/{space}/geo/assign` (`write`) определяет страну прокси пространства без
  страны и с источником `proxy_ip`. Ручная страна и страна по адресу выхода не меняются.
  Ответ содержит `checked`, `updated` и `unknown`.

Домены, частные и служебные адреса дают «не определено». Адреса IPv6 поддерживаются.
