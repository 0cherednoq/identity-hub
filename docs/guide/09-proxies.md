# 9. Прокси

Для закрепления после принятого результата проверки используйте `ProxyBindingPolicy` с
deferred-режимом и группу с `capacity_accounting="allocations"`. Правила `bind_when` и
`unbind_when` задаёт приложение через состояния сервиса. Сам Hub не определяет «валидный аккаунт»
по транспортной ошибке. Подробные сигнатуры — в [API](api.md#прокси).

В строгой группе reserved, bound и draining занимают физические места. Чтение `proxies.list()`
и `admin.proxy_detail/overview()` показывает эти счётчики, их сумму `occupied_count`, режим группы
и `cleanup_pending_count`. Последний — временные слоты без живой аренды, которые ещё нужно очистить.
До cleanup они не считаются свободными. Фильтр `capacity="unbound"` означает отсутствие постоянной
пары; прокси при этом может быть полностью занят резервами. Здоровье и `enabled` проверяются отдельно
от физической ёмкости.

Платформы связывают аккаунты по IP. Identity Hub хранит прокси, выдаёт их вместе с арендой,
закрепляет за аккаунтами и следит за их здоровьем. Сетевые запросы через прокси делает ваш код.

## Проверка перед закреплением

Группа задаёт общий учёт мест, Service — условия назначения, pool — выборку аккаунтов.
Настройте deferred на сервисе, чтобы его правила действовали для всех пулов этого сервиса:

```python
from identity_hub import AllOf, AnyOf, ProxyBindingPolicy, ProxyPolicy, RegionIn

proxy_policy = ProxyPolicy(
    group="site-egress",
    binding=ProxyBindingPolicy(
        bind_when=AllOf(
            RegionIn("auth", states={"authenticated"}),
            RegionIn("lifecycle", states={"ready"}),
        ),
        unbind_when=AnyOf(
            RegionIn("standing", states={"banned"}),
            RegionIn("auth", states={"session_invalid"}),
        ),
    ),
)
```

Это политика приложения: здесь invalid session выбрана основанием отвязки. В другом сервисе
допустимо сохранять proxy при потерянной сессии и снимать его только при терминальном standing.
Факторы verification и именованные auth-slot должны быть объявлены в Service. Правила состоят
из RegionIn/AllOf/AnyOf; они сериализуются через to_dict/from_dict и не выполняют callbacks.
Пул может усилить правила сервиса, сервисные ограничения сохраняются.

Добавьте адреса в группу и включите учёт allocations до возобновления выдачи:

```python
await space.proxies.configure_group(
    "site-egress", capacity_accounting="allocations", actor="operator", reason="enable deferred assignment"
)
```

Переключение требует drain живых аренд пространства. При acquire без binding получается reserved.
Новая принятая проверка, удовлетворяющая bind_when, переводит его в bound в том же слоте.
Обычный release до подтверждения возвращает слот, после подтверждения сохраняет пару.
Отвязка при живом use переводит его в draining; следующий аккаунт получит место после окончания use.

`auth.login`, `verify_session`, `adopt_session`, revalidate/sync и verification финализируют
принятый результат до освобождения своей аренды. Успех проверки оценивается вместе с итоговым
состоянием аккаунта. Прежний authenticated не подтверждает резерв по соседнему техническому cooling:
нужен новый принятый факт в совпавшей ветке bind_when. В AllOf остальные поля могут оставаться
прежними предусловиями; в AnyOf новая не совпавшая ветка не подтверждает другую ветку.
Результат, отклонённый pin/stale, не становится доказательством.

Для своего checker получите обычную аренду и вызовите `lease.confirm_proxy(reason=...)` только
после принятого приложением результата. UNKNOWN и CHALLENGED оставляйте без confirm. Если свой
checker решает явно снять пару, используйте proxies.unbind с expected_binding_id из проверенной
аренды. Пример сохраняет verdict у приложения и защищает новое поколение от позднего INVALID.
Если нужен именно новый факт состояния аккаунта, identities.observe запускает unbind_when;
это отдельная команда приложения без fence аренды. Для сетевых verdict с полной защитой владельца
используйте встроенные probe/auth пути. expected_revision аккаунта не заменяет binding generation.
Если тот же proxy нужен на протяжении всего интерактивного challenge, удерживайте свою живую
аренду с heartbeat и управляйте клиентом в приложении: отдельный вызов встроенного login
освобождает неподтверждённый резерв при возврате CHALLENGED.

Полный работающий пример — [proxy_assignment.py](../../examples/proxy_assignment.py): встроенный
authenticator, ручной checker, unknown/challenge и последующее снятие пары. Он запускается командой
`uv run python examples/proxy_assignment.py` без сети и PostgreSQL. Функция confirm_in_transaction
в том же файле показывает запись результата в таблицы приложения и confirm под одной внешней
SQL-транзакцией; её commit/rollback проверяется на PostgreSQL. Сетевой вызов завершайте до
session.begin(). `lease.using(session)` возвращает результат текущей транзакции, исходный snapshot
Lease не обновляет; используйте результат после внешнего commit.

При падении воркера резерв следует сроку canonical lease, включая heartbeat/hold_deadline.
Maintenance и ограниченный lazy recovery возвращают временное место; отдельного TTL прокси нет.
Подтверждённый binding переживает expiry. Для ручного прохода есть
`space.maintenance.cleanup_proxy_allocations(limit=100, group="site-egress")`; один нулевой результат
не означает конец keyset-цикла. История с потерянным canonical row закрывается отдельно как lost,
постоянная пара сохраняется.

Изменение Service не запускает массовый пересмотр прежних пар. Применяйте новую политику явно
через `proxies.reconcile_bindings` с actor/reason, ожидаемой revision и поколениями. Reconcile
снимает по отрицательному правилу, но не подтверждает прежние резервы по уже подходящему состоянию.

### Переход существующей группы

В обычном импорте deferred-сервиса `ImportRecord.proxy` не создаёт доверенную пару: такой запрос
отклоняется как confirmation_required. Импортируйте кандидата без proxy и проверяйте под lease.
Для переноса уже проверенных пар есть явный `imports.run(..., proxy_binding="trusted",
proxy_binding_reason=..., actor=...)`; он проходит общий лимит и оставляет аудит. Это решение
оператора о доверии источнику, оно не имитирует новый provider verdict.

1. Остановите выдачу и все старые процессы, пишущие в Hub, включая import/provider workers.
2. Обновите пакет во всех процессах и примените миграции до 0048 через `await migrate(engine)`.
   Существующие группы остаются в bindings; само обновление не меняет их режим.
3. Дождитесь живых аренд всего затрагиваемого пространства, проверьте существующие пары и ёмкость.
   Переполненную legacy-группу сначала приведите к физическому лимиту; Hub не удаляет пары автоматически.
4. Включите allocations, задайте политику Service и возобновите выдачу. Проверьте read/admin
   счётчики и recovery на пробной задаче.

Нужен coordinated rollout: уже запущенный старый процесс не получает новую проверку версии задним
числом. Сосуществование старых писателей со strict-группой не поддерживается. Guard при start
проверяет схему, а mode barrier сериализует только процессы нового runtime. Для отката сначала
остановите выдачу, завершите use и снимите строгие пары перед возвратом группы в bindings.
Downgrade миграций дополнительно проверяет активные назначения, историю и tombstones;
сохранённые ссылки удалённых ресурсов могут требовать завершения retention до отката.

## Добавление прокси

```python
proxy, created = await space.proxies.ensure(
    "socks5://user:pass@1.2.3.4:1080", group="residential-de", max_identities=3
)

result = await space.proxies.create_many(
    ["socks5://u:p@1.2.3.5:1080", "http://u:p@1.2.3.6:8080"],
    group="residential-de",
    max_identities=3,
    on_conflict="skip",          # уже добавленные — в result.skipped
)
page = await space.proxies.list(group="residential-de", status="alive")   # с числом привязанных identity
proxy = await space.proxies.get(proxy.id)                                  # без логина и пароля
```

- Схемы: `http`, `https`, `socks4`, `socks5`, `socks5h`, `mtproxy`.
- Логин, пароль, хост и порт хранятся открыто.
- Дубликаты определяются по `схема + хост + порт + логин` и не создаются повторно.
- `max_identities` — лимит постоянных пар в bindings, общий лимит bound/reserved/draining в
  allocations. При создании и импорте прокси предел по умолчанию равен 3. Чтобы создать
  прокси без общего предела, передайте `max_identities=None`.
- Прокси из `ImportRecord.proxy` при импорте добавляются в группу `proxy_policy.group` сервиса.

### Группы и метаданные

```python
await space.proxies.create_group(
    "mobile-de", title="Мобильные в Германии", access=["telegram"],
    provider_url="https://provider.example", default_kind="mobile",
)
proxy, _ = await space.proxies.ensure("http://gateway.example:8080", group="mobile-de")
await space.proxies.update(proxy.id, country="DE", country_source="exit_ip", actor="operator")
page = await space.proxies.list(group="mobile-de", kind="mobile", country="DE", status="alive")
```

Ключ группы используется в `ProxyPolicy.group`. Через `update_group` меняются название, доступ,
ссылка на поставщика и тип по умолчанию. `access=None` означает общую группу, пустой список
означает отсутствие разрешённых сервисов. Доступ учитывается при выборе прокси.
`list_groups()` включает пустые группы, `delete_group(name)` удаляет только
пустую группу. Создание через `create_group` сразу включает учёт allocations. Группы, которые
появляются автоматически при добавлении или переносе прокси, используют bindings.

Тип прокси может быть `residential`, `mobile`, `datacenter` или `None`. При добавлении прокси
без типа берётся текущий тип группы. Страна задаётся кодом ISO 3166-1 alpha-2. Источники
по убыванию точности — `manual`, `exit_ip`, `proxy_ip`. Если источник пропущен, явное указание
страны считается ручным. Менее точное значение пропускается. Смена схемы, хоста или порта
очищает страну и источник. При той же правке можно передать страну для нового адреса.

### Страна по базе IP

Страну по адресу прокси можно определить по скачанной базе стран без запросов в сеть.
Модуль `identity_hub.geo` живёт вне ядра и ставится дополнением `identity-hub[geo]`
(зависимость `maxminddb`). Ядро библиотеки его не импортирует, это проверяет import-linter.

```python
from identity_hub.geo import GeoDatabase, assign_countries, with_countries

geo = GeoDatabase()                          # каталог по умолчанию, файл country.mmdb в нём
await geo.ensure()                           # скачать DB-IP Lite, если файла нет
geo.country("8.8.8.8")                       # "US"; домен, частный адрес, нет базы -> None
geo.info()                                   # название, дата сборки, размер, stale

items = with_countries(["socks5://u:p@5.1.2.3:1080"], geo)
check = await space.proxies.check(items, group="residential-de")    # item.country, item.country_source
await space.proxies.create_many(items, group="residential-de", on_existing="update")
await assign_countries(space, geo, actor="operator")
```

- `GeoDatabase(directory)` — база в своём каталоге. Без аргумента каталог даёт
  `default_directory()`: переменная окружения `IDENTITY_HUB_GEO_DIR` (константа `GEO_DIR_ENV`),
  иначе кеш пользователя (`~/.cache/identity-hub/geo` в Linux). Файл один на машину,
  каталог создаётся при скачивании.
- `await geo.ensure()` скачивает базу, если файла нет; если файл есть, ничего не делает и в
  сеть не ходит. Одновременно идёт одно скачивание, в том числе из разных потоков и процессов.
  Ошибка не бросается: её текст в `info().last_error`, время попытки в `info().last_attempt_at`,
  повтор не раньше чем через час. Пока идёт скачивание, `info().fetching` истинно.
- `GeoDatabase.country(address)` — единственный интерфейс «адрес → код страны или `None`».
  Его же описывает протокол `CountryLookup`, вместо базы можно передать свою реализацию.
  Домены, частные и служебные адреса дают `None`, адреса IPv6 поддерживаются.
- Файл читается в память один раз и не держится открытым. Замена файла, в том числе ручная,
  подхватывается без перезапуска.
- `download()` скачивает DB-IP Lite за текущий месяц или за прошлый. `install(data)` принимает
  свой файл `.mmdb` или `.mmdb.gz`. Новый файл пишется рядом, проверяется (открывается, в нём
  страны, известные адреса находятся) и только потом заменяет прежний. Неверный файл —
  `ValidationFailed`, ошибка скачивания — `GeoDownloadFailed`, прежний файл не тронут.
  Загрузчик принимает функцию получения байтов `fetch`, в тестах её подменяют.
- `info().stale` — базе больше двух месяцев. Без файла `info().available` ложно, а страна
  «не определено»: проверка и запись прокси работают как обычно. Обновление базы само не
  запускается: свежий файл ставится `download()`, `install()` или командой
  `identity-hub geo fetch --force`.
- `with_countries(items, lookup)` дополняет строки страной по адресу с источником `proxy_ip`.
  Заданная в записи страна остаётся. Одна и та же функция готовит строки для
  `proxies.check` и `proxies.create_many`, поэтому записывается то, что показала проверка.
  `ProxyCheckItem.country` и `ProxyCheckItem.country_source` показывают страну строки
  в том виде, в каком её получит запись.
- `assign_countries(space, lookup, actor=...)` проходит по прокси без страны и с источником
  `proxy_ip` и пишет страну через `proxies.update` с источником `proxy_ip`. Ручная страна
  и страна по адресу выхода не перезаписываются. Если по новой базе страна не найдена,
  прежнее значение остаётся, прокси считается в `unknown`.
- Данные DB-IP Lite выходят по лицензии CC BY 4.0: рядом со страной нужна ссылка на
  [DB-IP](https://db-ip.com). Константы `DBIP_PAGE`, `DBIP_LICENSE` и `DBIP_LICENSE_URL`
  помогают её показать, `DBIP_URL` — шаблон адреса скачивания.
- `info()` возвращает `GeoInfo`, `assign_countries` — `CountryAssignment`. Функция
  `proxy_countries(items, lookup)` возвращает пары «страна, источник» без изменения строк.
  `Fetch` — тип функции загрузки: URL на входе, байты файла на выходе.

#### Установка и деплой

База стран не входит в пакет: это файл около 8 МБ, его выпускает DB-IP раз в месяц. Пакет
ставится с дополнением `geo`, а файл скачивается сам при первом запуске.

```bash
pip install "identity-hub[geo]"            # или "identity-hub[litestar,geo]" для HTTP API
```

```python
identity_api = create_identity_api(hub=hub, auth=auth, geo=True)
```

1. `geo=True` берёт каталог по умолчанию: `IDENTITY_HUB_GEO_DIR`, если переменная задана, иначе
   кеш пользователя. Можно передать и свой путь: `geo="/var/lib/project/geo"`.
2. Если файла нет, приложение скачивает его в фоне при запуске или при первом запросе к API.
   Запуск не ждёт скачивания: пока файла нет, страна «не определено», всё остальное работает.
   Без сети страна так и остаётся «не определено», а попытка повторяется не чаще раза в час.
   `create_identity_api(..., geo_auto_fetch=False)` автоскачивание отключает.
3. Без HTTP API базу скачивает одна строка в коде: `await GeoDatabase().ensure()`.

Скачать заранее, например при сборке образа или в скрипте деплоя, можно командой:

```bash
identity-hub geo fetch                 # скачать, если файла нет; --force — заново
identity-hub geo info                  # что лежит: название, дата, размер (без файла код 1)
identity-hub geo path                  # куда кладётся файл
identity-hub geo remove                # удалить файл
```

Все команды, кроме `path`, принимают `--dir PATH`. Без `identity-hub[geo]` команда пишет,
как его поставить, и выходит с кодом 1. Строка для Dockerfile:

```dockerfile
ENV IDENTITY_HUB_GEO_DIR=/var/lib/identity-hub/geo
RUN identity-hub geo fetch
```

В Docker каталог базы лучше держать на постоянном томе (`-v geo:/var/lib/identity-hub/geo`):
тогда файл не скачивается заново при каждом пересоздании контейнера. Если том подключён
поверх каталога, куда файл скачан при сборке, том его закроет, и база скачается при первом
запуске. Без доступа в интернет файл `country.mmdb` кладут в каталог вручную или загружают
через `POST /v1/geo/upload`.

### Пачка, проверка и изменение

Пачка из своей таблицы — структурными записями, со своим `id` и сопоставлением результата:

```python
from identity_hub import ProxyCreate

result = await space.using(db).proxies.create_many(
    [
        ProxyCreate("http", "gate.example.com", 8000, username="u1", password="p1", id=row1.id),
        ProxyCreate("http", "gate.example.com", 8000, username="u2", password="p2", id=row2.id),
        "socks5://u:p@1.2.3.7:1080",                      # URL и записи можно смешивать
    ],
    group="residential-de",
    on_conflict="skip",
)
for item in result.items:                                 # в порядке входа
    print(item.index, item.id, item.created)
```

- `result.items[i]` — исход записи `i`: id прокси и создан ли он этой записью. Адрес, который
  уже есть в пространстве или встретился в пачке раньше, даёт id существующего прокси и
  `created=False`; при `on_conflict="fail"` (по умолчанию) такая пачка откатывается целиком.
- `ProxyCreate.id` задаёт id прокси — удобно, когда источник правды о прокси — таблица
  приложения. Пропущенный `max_identities` записи наследует значение из `create_many`.
  Явно переданное значение, включая `None`, перекрывает лимит пачки.
- В пачке до 1000 записей. В режимах `on_conflict="fail"` и `on_conflict="skip"` число запросов к БД
  от размера пачки не зависит.

Перед записью можно передать ту же пачку в `await space.proxies.check(items, group="residential-de")`.
Проверка возвращает по одному результату на строку в исходном порядке. Совпадение ищется во всём
пространстве по схеме, хосту, порту и логину. `existing` содержит id и текущую группу,
`duplicate` указывает на первую строку с тем же отпечатком, `error` содержит сообщение
об ошибке, `new` обозначает новый прокси. Проверка не сохраняет данные и не подключается к прокси.

Чтобы при импорте применить новые данные к существующим прокси, передайте
`await space.proxies.create_many(items, group="residential-de", on_existing="update", actor="operator")`.
Первая строка для каждого отпечатка добавляет прокси или обновляет переданные пароль, тип и страну.
Пропущенные значения сохраняются, а страна меняется только при равной или большей точности источника.
Существующий прокси сохраняет id, группу, ёмкость и привязки. Для замены пароля действуют те же требования
к активным назначениям, что и в `update`. Операция атомарна.

Этот режим задаёт обработку совпадений и повторов вместо `on_conflict`. Изменённые прокси попадают
в `result.updated`. Идентификаторы повторов и строк, где изменений не было, попадают в `result.skipped`.
У обновлённых и пропущенных строк в `result.items` стоит `created=False`.

Изменить и удалить:

```python
await space.proxies.replace_credentials(proxy.id, username="user", password="new-pass", actor="ops:ivan")
await space.proxies.update(proxy.id, host="5.6.7.8", port=1081, actor="ops:ivan")   # смена адреса
await space.proxies.move(proxy.id, group="residential-fr", actor="ops:ivan")
await space.proxies.delete(proxy.id, actor="ops:ivan")                # с привязками — ValidationFailed
await space.proxies.delete(proxy.id, actor="ops:ivan", unbind=True)   # отвязать аккаунты и удалить
```

- `replace_credentials` меняет только логин и пароль: адрес, статус и привязки аккаунтов
  остаются. Если прокси с тем же адресом и новым логином уже есть — `AlreadyExists`.
  `ensure()` с другим паролем по-прежнему возвращает существующую запись и пароль не меняет.
- `update` меняет адрес — схему, хост, порт; незаданный параметр остаётся прежним. Привязки
  аккаунтов, статус, счётчики ошибок и группа сохраняются: привязанные аккаунты в следующей
  аренде получат новый адрес. Тем же вызовом можно сменить логин и пароль (`None` убирает
  значение). Если прокси с новым адресом и тем же логином уже есть — `AlreadyExists`. В событии
  `proxy.updated` — изменённые поля и прежний адрес (`from_scheme`, `from_host`, `from_port`).
- `move` переносит прокси в другую группу; уже привязанные аккаунты остаются на нём.
- `delete` возвращает число отвязанных аккаунтов. Отвязанный аккаунт при следующей аренде
  получит прокси по политике сервиса заново.
- Изменения пишут события `proxy.updated` и `proxy.deleted`; в них нет логина и пароля.

В allocations смена endpoint/credentials и перенос требуют отсутствия активного use и временных
назначений. Перенос допускается между группами одного режима; смена режима выполняется через
configure_group после drain. Уменьшить лимит ниже занятого числа мест нельзя. Удаление с живым use
отклоняется даже при unbind=True: сначала завершите аренды и очистите временные назначения.

Пачкой — одной транзакцией, до 1000 прокси:

```python
deleted = await space.proxies.delete_many(ids, actor="ops:ivan", unbind=True)
print(len(deleted.applied), deleted.unbound)          # удалено прокси, отвязано аккаунтов
for rejection in deleted.rejected:                    # отказ одной строки не отменяет остальные
    print(rejection.key, rejection.code, rejection.message)

changed = await space.proxies.override_many(
    {proxy_a: "dead", proxy_b: "alive"}, reason="проверка оператора", actor="ops:ivan"
)
statuses = await space.proxies.report_many({proxy_a: True, proxy_b: False}, actor="checker")
```

- `delete_many` и `override_many` возвращают `BatchResult`: `applied` — ключи применённых,
  `rejected` — отказы с кодом ошибки (`not_found`, `validation_error`, …). По умолчанию отказ
  одной строки откатывает только её; `atomic=True` отменяет всю пачку и бросает исходное
  исключение. События те же, что у одиночных команд, — на каждый прокси.
- Под `space.using(session)` пачка идёт в транзакции приложения и откатывается вместе с ней.
- `report_many` — результаты своих проверок: `True` — успех, `False` или вес — ошибка. Как и
  `report_failure`, это факты внешнего мира: каждый отчёт фиксируется своей транзакцией и не
  откатывается с транзакцией приложения. Неизвестный прокси в ответ не попадает.

## Как прокси выдаётся аккаунту

### Правила сервиса

`ProxyRules` содержит шесть независимых блоков:

| Блок | Значение |
|---|---|
| `assignment` | `unbound`, `one_to_one` либо `many_to_one` с `accounts_per_proxy`. Пропущенный предел оставляет общий предел прокси. |
| `groups` | Порядок групп в текущем пространстве. Пустой список отключает выдачу прокси для сервиса. |
| `filters` | Допустимые типы, страны и протоколы. Пустой набор допускает все значения. |
| `account_status` | `bind`, `hold` или `unbind` для каждого из пяти статусов аккаунта. |
| `replacement` | Срок замены в часах. `None` оставляет пару. Явные `WAIT` и `REBIND` сохраняют своё поведение. |
| `after_unbind` | `return`, `rest` с числом часов или `disable`. |

Передайте блоки в `ProxyPolicy(rules=...)` сервиса или пула. Код пула имеет приоритет перед
кодом сервиса, затем действуют сохранённые правила. Блок из `ProxyPolicy.initial` используется,
когда его не задал код без этой пометки и его нет в базе. Если таких начальных значений два,
используется значение пула. Остальные блоки берут значения библиотеки.

```python
from identity_hub import ProxyAssignmentRule, ProxyRules

snapshot = await space.proxies.get_rules("telegram")
saved = await space.proxies.save_rules(
    "telegram",
    ProxyRules(assignment=ProxyAssignmentRule(mode="one_to_one")),
    revision=snapshot.revision,
    actor="operator",
)
```

Сохранение меняет только переданные блоки и проверяет ревизию. Блок, закрытый кодом, отклоняется.
Для чтения с учётом переопределений конкретного пула передайте `pool=pool` в `get_rules`.
Сохранённые правила общие для сервиса во всех пространствах. Пулы с собственным правилом
для блока используют своё значение. Параметр `pool` в `save_rules` учитывает такие блоки при
проверке записи. Чтение API обращается к базе, воркеры кэшируют сохранённую ревизию на пять
секунд. Процесс, сохранивший правила, сразу обновляет свой кэш.

### Действия по статусу аккаунта и после отвязки

Блок `account_status` задаёт действие для каждого статуса аккаунта (`AccountStatus`,
[Аккаунты](03-accounts.md)): `working`, `needs_login`, `paused`, `banned`, `retired`.

| Действие | Что происходит |
|---|---|
| `hold` | Ничего не меняется. Значение по умолчанию. |
| `unbind` | Когда аккаунт переходит в этот статус, пара снимается. Аккаунт в аренде дорабатывает на прежнем прокси, место освобождается после аренды. |
| `bind` | Новая пара подтверждается после проверки, в которой аккаунт оказался в этом статусе (`ProxyBindingPolicy(mode="deferred")`). До подтверждения прокси выдаётся во временное пользование. |

Блок превращается в `ProxyBindingPolicy`: `unbind` даёт `unbind_when`, `bind` — `bind_when`
и отложенное подтверждение. Итог виден в `ProxyRuleSnapshot.binding`. `bind_when` и
`unbind_when` из `ProxyPolicy.binding` в коде продолжают работать: если код задаёт и
`binding`, и `rules.account_status`, условия снятия складываются по «или», условия подтверждения —
по «и». Действия, сохранённые в админке, применяются и к парам, выданным до сохранения: снятие
срабатывает при следующем принятом факте о статусе аккаунта.

Снятие и подтверждение пары работают только при строгом учёте мест
(`capacity_accounting="allocations"`). Новые группы (`create_group`) создаются с ним. Если
сохраняемые действия или группы затрагивают группу со старым учётом, `save_rules` отвечает
`ValidationFailed` с подсказкой: дождаться окончания аренд и выполнить
`space.proxies.configure_group(name, capacity_accounting="allocations", actor=..., reason=...)`.

Блок `after_unbind` решает, что делать с прокси после снятия пары по этим правилам:

- `ProxyAfterUnbindRule(action="return")` — прокси сразу свободен для новых аккаунтов
  (по умолчанию, D-378);
- `ProxyAfterUnbindRule(action="rest", rest_hours=N)` — прокси «отдыхает» N часов
  (`Proxy.resting_until`) и не достаётся новым аккаунтам. Аккаунты, которые уже на этом прокси,
  его не теряют: бан одного аккаунта при N к 1 не отнимает прокси у остальных. Событие
  `proxy.updated` с `fields=["resting_until"]`;
- `ProxyAfterUnbindRule(action="disable")` — прокси выключается, как `proxies.disable` без
  отвязки остальных. Событие `proxy.disabled`.

Отдых — не карантин: здоровье прокси он не меняет.

Чтобы увидеть последствия правил до сохранения, передайте `dry_run=True`: проверки те же, но
запись не выполняется, а в ответе заполнено `impact` (`ProxyRulesImpact`). Для действующих правил
то же даёт `get_rules(service, impact=True)`.

```python
planned = await space.proxies.save_rules(
    "telegram", ProxyRules(assignment=ProxyAssignmentRule(mode="one_to_one")),
    revision=snapshot.revision, actor="operator", dry_run=True,
)
impact = planned.impact
print(impact.gain, impact.lose, impact.waiting, impact.missing_proxies, impact.free_slots)
```

| Поле | Значение |
|---|---|
| `gain` | Получат прокси при следующей выдаче: аккаунты без пары в статусах `working`, `needs_login`, `paused` (кроме статусов с действием `unbind`) и аккаунты с неработающей парой после срока замены, пока хватает свободных мест. |
| `lose` | Потеряют пару: аккаунты с парой в статусах с действием `unbind`. В режиме `unbound` это все пары сервиса. |
| `waiting` | Будут ждать: аккаунтам без пары не хватило свободных подходящих мест. |
| `missing_proxies` | Сколько прокси не хватает ждущим: `waiting`, делённое на предел сервиса на прокси (без предела — на 3, общий предел нового прокси). |
| `free_slots` | Свободные подходящие места в группах правил. `None` — места не ограничены. |

### Неработающий прокси: срок замены

Аккаунт выдаётся со своим прокси, даже если тот не работает. Блок `replacement` решает, когда
пару менять:

- `ProxyReplacementRule()` (`after_hours=None`) — «не заменять». Пара меняется только командой
  человека. Так работает сервис без правил (D-378).
- `ProxyReplacementRule(after_hours=24)` — если прокси не работает дольше 24 часов (считается от
  `Proxy.down_since`), следующая выдача назначает другой подходящий прокси, как для нового
  аккаунта. Подходящих нет — аккаунт выдаётся с прежним.

Явные `ProxyDownPolicy.WAIT` и `REBIND` в коде работают как раньше и срок не используют.

### Заменить сейчас

```python
plan = await space.proxies.replace_down("telegram", actor="ops:ivan", dry_run=True)
print(plan.affected, plan.replaced, plan.kept, plan.free_slots, plan.oldest_down_since)
done = await space.proxies.replace_down("telegram", actor="ops:ivan")
```

Команда меняет неработающие пары сервиса, не дожидаясь срока. Срок в правилах не меняется.

- Затрагиваются аккаунты сервиса, у которых прокси включён и не `alive`. Рабочие пары не меняются.
- Аккаунты обходятся по `down_since` (раньше сломавшиеся первыми). Каждый получает свободный
  подходящий прокси по тем же правилам, что и при выдаче: группы, доступ, фильтры, пределы, отдых.
  Места кончились — остальные остаются на прежних прокси (`kept`), команду можно повторить.
- Аккаунт в аренде получает новую пару сразу. Текущая аренда дорабатывает на прежнем прокси
  (`lease.proxy_id` не меняется). В allocations прежнее место остаётся `draining` до конца
  аренды. Новый прокси получит следующая аренда.
- Аккаунт, у которого идёт проверка новой пары (резерв в allocations), пропускается: её исход
  решит аренда.
- `dry_run=True` выполняет ту же функцию в той же транзакции и откатывает её. Поэтому расчёт
  показывает ровно то, что сделала бы команда (`changes` — пары `identity_id`, прежний и новый
  прокси).
- Все аккаунты пачки блокируются до прокси, затем все прокси целевых групп
  ([порядок блокировок](../lock-order.md)). Параллельная выдача ждёт эти прокси и после фиксации
  видит занятые места, поэтому предел не превышается.
- Событие `proxy.binding.changed` с причиной команды на каждую пару.

Ожившие старые прокси остаются в группе свободными: аккаунты назад не возвращаются. Неработающие
прокси без аккаунтов удаляет отдельная команда:

```python
removed = await space.proxies.delete_down(actor="ops:ivan", group="residential-de")
print(removed.applied, removed.rejected)
```

`delete_down` удаляет до 1000 прокси со статусом `quarantined` или `dead`, у которых нет пары,
резерва и аренды. Без `group` — во всём пространстве. Прокси, получивший аккаунт во время
команды, попадает в `rejected`.

При новом назначении Hub перебирает доступные сервису группы по порядку. В первой группе
с подходящими прокси он выбирает наименее занятый включённый `alive`-прокси, который проходит
фильтры и у которого закончился отдых (`resting_until`). Отдых сохраняет существующие пары.
Сервисный предел считает только аккаунты выбранного сервиса. При `one_to_one` общий прокси
может принять по одному аккаунту каждого сервиса, пока хватает мест по общему
`Proxy.max_identities`. В allocations в сервисный предел входят reserved, bound и draining.
Прежний `ProxyPolicy.max_identities` работает с общей занятостью. В bindings без нового
сервисного предела он по-прежнему может заменять предел прокси.

### Привязка в коде

Следующие примеры описывают немедленную sticky-привязку. Отложенное подтверждение настраивается
в разделе выше. Политика задаётся в сервисе или уточняется в пуле:

```python
from identity_hub import ProxyDownPolicy, ProxyPolicy

TELEGRAM = Service(
    ...,
    proxy_policy=ProxyPolicy(
        group="residential-de",
        sticky=True,                              # аккаунт всегда ходит через один прокси
        max_identities=None,                      # None — брать max_identities самого прокси
        on_proxy_down=ProxyDownPolicy.WAIT,       # прокси упал: WAIT — не выдавать аккаунт, REBIND — перепривязать
    ),
)

async with pool.lease() as lease:
    proxy_url = lease.proxy   # строка с логином и паролем — не логировать
    client = make_client(proxy=proxy_url)
```

`lease.proxy` — URL с логином и паролем. Вне аренды его возвращает
`await space.proxies.url(proxy_id)`.

```mermaid
flowchart TD
    A(["аренда аккаунта"]) --> S{"sticky?"}
    S -- нет --> N["наименее загруженный alive-прокси<br/>на эту аренду"]
    S -- да --> B{"есть привязка?"}
    B -- нет --> C["привязать alive-прокси<br/>с свободной ёмкостью"]
    B -- да --> H{"прокси alive?"}
    H -- да --> U["использовать привязку"]
    H -- нет --> P{"on_proxy_down"}
    P -- "не указан" --> U
    P -- WAIT --> W["аккаунт не выдаётся,<br/>пока прокси не поднимется"]
    P -- REBIND --> C
    C -- "нет свободных" --> X["событие proxy.pool.exhausted,<br/>аккаунт не выдаётся"]
```

Событие `proxy.pool.exhausted` внешнее и `critical`, поэтому оно пишется экономно: одно на
вызов `lease()`/`acquire()`, сколько бы тот ни ждал, и не чаще одного в минуту на пул в
каждом процессе.

| Режим | Когда |
|---|---|
| `on_proxy_down` пропущен | Сохраняется включённый прокси с любым статусом здоровья |
| `sticky=True, WAIT` | Платформа чувствительна к смене IP (Telegram, соцсети). Лучше подождать, чем засветить аккаунт на новом IP |
| `sticky=True, REBIND` | Смена IP допустима, но постоянный IP предпочтителен |
| `sticky=False` | Постоянная пара не нужна; в bindings временные uses не занимают места, в allocations каждый use учитывается |

Ручная перепривязка и отвязка:

```python
await space.proxies.rebind(identity_id, new_proxy_id, reason="...", actor="admin")
await space.proxies.unbind(identity_id, reason="...", actor="admin")     # False — привязки не было
moved = await space.proxies.rebind_many(
    {identity_a: proxy_1, identity_b: proxy_1, identity_c: proxy_2}, reason="перенос пула", actor="admin"
)
```

- `unbind` снимает привязку; в allocations живое использование удерживает место в draining
  до закрытия use. При следующей аренде аккаунт получит proxy по политике сервиса заново.
- `rebind_many` — до 1000 пар одной транзакцией, результат — `BatchResult`. Отказ по аккаунту
  не отменяет остальные: `no_resource_available` — на прокси нет места, `validation_error` —
  прокси не `alive` или выключен, `not_found` — нет аккаунта или прокси. `atomic=True` отменяет
  всю пачку. Ёмкость прокси не превышается и при параллельных пачках.
- Все три команды пишут `proxy.binding.changed` на каждый аккаунт; у отвязки `to_proxy_id` —
  `null`.
- `assign(identity_id, reason=..., actor=...)` назначает прокси по правилам сервиса сейчас, тем же
  выбором, что выдача, и возвращает id прокси; `assign_many` и `unbind_many` — пачкой до 1000.
  Текущая пара считается занятой: при пределе аккаунтов сервиса на прокси аккаунт уходит на
  другой свободный. Мест нет — `LeaseUnavailable`, у сервиса нет правил или групп —
  `ValidationFailed`.

## Здоровье прокси

```mermaid
stateDiagram-v2
    [*] --> alive
    alive --> quarantined : error_score ≥ error_threshold
    quarantined --> alive : успешная операция / 2 успешные перепроверки
    quarantined --> dead : dead_after неудачных проверок
    dead --> alive : успешная операция / 2 успешные перепроверки / override
```

- Ошибки прокси приходят от классификатора ошибок (`Fault(Blame.PROXY)`) или напрямую:
  `await space.proxies.report_failure(proxy_id, weight=1.0, actor="operator")`.
- Успешная операция в `lease.operation(...)` сбрасывает счёт ошибок и `down_since` и возвращает
  прокси в `alive`. Вне операции сообщите об успехе через `await space.proxies.report_success(proxy_id)`.
  По умолчанию три последовательные ошибки с весом 1 переводят прокси в карантин. `down_since` хранит
  начало непрерывного периода недоступности.
- Порог и backoff задаёт `IdentityHub(proxy_health=ProxyHealthPolicy(error_threshold=3.0,
  base_backoff=timedelta(seconds=60), max_backoff=timedelta(hours=1), dead_after=5))`.
  К паузам добавляется случайная доля до `jitter` (20 %), чтобы прокси одной группы не
  проверялись залпом.
- `dead` — не навсегда: раз в `max_backoff` такой прокси снова попадает в `recheck_due` и
  возвращается в работу после двух успешных проверок.
- Один вызов чекера ограничен `check_timeout` (15 с); превышение — отказ прокси.
- **Сбой чекера — не отказ прокси.** Если чекер бросил исключение или в одной группе разом
  отказали все проверенные прокси (два и больше), библиотека считает это недоступностью
  контрольного адреса или провайдера: счётчик неудач не растёт, прокси не уходят в `dead`,
  перепроверка откладывается, пишется событие `proxy.checker.failed` (`pool`, `reason`:
  `checker_error` или `all_failed`, число прокси). Полчаса простоя провайдера больше не
  выводят из строя всю группу.
- Закрепление (`override(..., pin_for=...)`) защищает статус от всех автоматических изменений:
  закреплённый прокси не перепроверяется по расписанию и не уходит в `dead`. Ручные `recheck`
  и `override` действуют.

### Выключение оператором

У прокси два независимых измерения. `status` (`alive`, `quarantined`, `dead`) — наблюдаемое
здоровье, его меняют проверки и результаты операций. `enabled` — намерение оператора,
его меняет только команда. Новые пары получают включённый прокси в статусе `alive`.

```python
await space.proxies.disable(proxy.id, reason="работы у провайдера", actor="ops:ivan")
await space.proxies.enable(proxy.id, actor="ops:ivan")
await space.proxies.set_enabled_many(ids, False, reason="смена тарифа", actor="ops:ivan")
page = await space.proxies.list(enabled=False)        # причина, автор и время — в полях прокси
```

- Выключенный прокси не выбирается для новых привязок и аренд и не принимает `rebind`.
- Автоматика его не трогает: `recheck_due` пропускает, `report_failure`, `report_success` и
  `report_many` не меняют статус и счётчики. Ручные `recheck` и `recheck_group` работают и
  меняют только здоровье — так прокси проверяют перед включением.
- Включение возвращает прокси с тем же статусом здоровья. Недоступному (`quarantined`, `dead`)
  перепроверка назначается на текущий момент.
- **Привязанные аккаунты остаются привязанными** и не выдаются, пока прокси выключен, — при
  любой `on_proxy_down`, в том числе `REBIND`: выключение — не поломка, и пауза на время работ
  не должна разносить аккаунты по другим адресам. Увести их — явное действие:
  `disable(..., unbind=True)` отвязывает в той же транзакции (следующая аренда выберет прокси
  заново), `rebind` переносит на конкретный прокси.
- Закрепление (`pin_for`) решает другую задачу — запрещает автоматике менять статус до срока;
  на выдачу оно не влияет.
- «Не проверен» соответствует `status=alive` и `checked_at=None`. Поле `checked_at` доступно
  в результатах `proxies.get/list` и `hub.read.proxies`. Оно заполняется при первой выдаче,
  отчёте об ошибке или перепроверке.
- События: `proxy.disabled` (`reason`, при `unbind` — `unbound`) и `proxy.enabled`.

**Перепроверку запускает ваш код** — в обслуживание она не входит:

```python
async def check(url: str) -> bool:
    async with httpx.AsyncClient(proxy=url, timeout=10) as c:
        return (await c.get("https://api.ipify.org")).status_code == 200

async def proxy_loop(space):
    while True:
        await space.proxies.recheck_due(check, limit=50)     # quarantined и dead, которым пора; параллельно
        await asyncio.sleep(60)

await space.proxies.recheck(proxy_id, check, actor="admin")                              # в том числе dead
await space.proxies.recheck_group("residential", check, actor="admin")                   # вся группа сразу
await space.proxies.override(proxy_id, "alive", reason="заменили", actor="admin")       # вручную
```

Обзор: `await space.admin.proxy_overview()` — статусы, загрузка, ёмкость пулов; `ProxyFilters`
отбирает по группе, статусу, типу, стране, протоколу (`scheme`), занятости и включению.
`await space.admin.proxy_detail(proxy_id)` — привязанные аккаунты и история.
Те же список, карточка, правка, группы, импорт, правила, «Заменить сейчас», действия над
выбранными прокси, «проверить группу» и учёт мест доступны по HTTP: раздел `proxies` в
[HTTP API](web-api.md#прокси). Функцию проверки для HTTP передают в
`create_identity_api(proxy_checker=...)`, пример с пределом времени — в
[разделе «Проверка прокси»](web-api.md#проверка-прокси).

Действия над выбранными в коде — пакетные команды, до 1000 прокси одной транзакцией:

```python
ids = await space.admin.proxy_selection(filters=ProxyFilters(pool="residential", status="dead"))
await space.proxies.move_many(ids, group="archive", actor="ops:ivan")
await space.proxies.update_many(ids, kind="residential", country="DE", actor="ops:ivan")
await space.proxies.set_enabled_many(ids, False, reason="смена тарифа", unbind=True, actor="ops:ivan")
report = await space.proxies.recheck_many(ids, check, actor="ops:ivan")   # и рабочие тоже
await space.proxies.recheck_group("residential", check, actor="ops:ivan", include_alive=True)
```

`recheck_many` и `recheck_group(..., include_alive=True)` проверяют и рабочие прокси: успех ставит
`checked_at`, отказ сразу переводит рабочий прокси в `quarantined` — человек сам попросил
проверку, порог ошибок операций здесь не нужен.

Для своих списков — read-схема: `hub.read.proxies` (с `bound_count`) и `hub.read.proxy_bindings`
для join аккаунтов с прокси одним запросом, см. [интеграции](../integrations.md#read-схема-join-с-таблицами-приложения).

Дальше: [события и уведомления](10-events.md).
