# Фильтры и сортировка списка аккаунтов по полям профиля

Записано 2026-12-16. Статус: исправлено в `next`, BN1.7.

Найдено при проектировании настраиваемых полей
([архитектура](../admin/CONFIGURABLE-FIELDS.md)). Все три случая касаются списка аккаунтов:
`identities.list()`, `count()`, `search()` и `admin.identity_page()`. Выдача аккаунтов из пула
(`pool.lease(profile=...)`) первой ошибки не имеет: там путь разворачивается правильно.

| № | Что не так | Ожидалось | Получено |
|---|---|---|---|
| 1 | Фильтр по вложенному полю `fingerprint.browser` | 3 аккаунта | 0 |
| 2 | Фильтр по числовому полю `age = 25` | 1 аккаунт | 0 |
| 3 | Сортировка по числу `profile:age`, по убыванию | 100, 25, 9 | 9, 25, 100 |

**Как проверено.** Запуском на `MemoryStore` (тест ниже). PostgreSQL отдельно не запускался, но
получает те же условия: `SearchFilter.contains` превращается в `profile @> ...`
(`postgres/store.py:4196`), а сортировка идёт по `profile ->> 'key'` с `COLLATE "C"`
(`postgres/store.py:4383`).

Ошибки 1 и 2 молчаливые: вместо отказа возвращается пустой список.

## 1. Фильтр по вложенному полю ничего не находит

`Service.filterable_profile` разрешает пути вида `fingerprint.browser` (`D-316`). Пул
разворачивает такой путь во вложенный объект функцией `_expand_profile_filter` (`pool.py:561`).
Поиск этого не делает и строит условие с точкой в имени ключа (`read/search.py:489`):

```text
сейчас:  profile @> {"fingerprint.browser": "chrome"}
нужно:   profile @> {"fingerprint": {"browser": "chrome"}}
```

**Что сделать.** Вынести разворачивание пути в общую функцию домена и вызывать её из пула и из
поиска.

Сортировка по вложенному полю сломана по той же причине: `profile -> 'fingerprint.browser'`
всегда `NULL`. Отдельным запуском не проверялось, видно по `postgres/store.py:4384` и
`read/search.py:578`.

## 2. Фильтр по числу или bool ничего не находит

`IdentityFilter.to_query` приводит любое значение к строке (`api/identities.py:250`), строка поиска
тоже даёт текст. В JSON лежит число, и сравнение не срабатывает:

```text
сейчас:  profile @> {"age": "25"}
нужно:   profile @> {"age": 25}
```

Для меток это решено функцией `_label_variants` (`read/search.py:271`): она проверяет и `"3"`, и
`3`. Для профиля перебор вариантов не нужен, тип известен из Pydantic-модели `Service.profile`.

**Что сделать.** Приводить значение к типу поля из схемы. Если значение не подходит, возвращать
`ValidationFailed`, а не пустой список. Когда выбрано несколько сервисов с разными типами одного
поля, условие строится для каждого сервиса отдельно.

## 3. Числа сортируются как текст

Это не случайность, а решение `D-184`: «Числовая сортировка не вводится: тип поля профиля
хранилищу неизвестен». Для возраста, уровня или баланса такой порядок бесполезен.

**Что сделать.** Решение пересмотреть вместе с каталогом полей: он знает тип, и выражение
сортировки строится по нему. Курсор страницы должен хранить значение того же типа
(`_CURSOR_KINDS`, `read/search.py`). Чинить отдельно от каталога не стоит, работа будет сделана
дважды.

## Тест для воспроизведения

Запускается с плагином `identity_hub.testing`, база не нужна. Регрессионные проверки перенесены в `tests/conformance/test_profile_filters.py` и запускаются на обоих хранилищах.

```python
import pytest
from pydantic import BaseModel

from identity_hub import IdentityCreate
from identity_hub.api.identities import IdentityFilter
from identity_hub.read.search import AccountSearchOptions
from identity_hub.service import Service


class Fingerprint(BaseModel):
    browser: str | None = None


class Profile(BaseModel):
    age: int | None = None
    fingerprint: Fingerprint | None = None


@pytest.fixture
def identity_hub_services(identity_hub_service):
    shop = Service(
        name="shop",
        title="Shop",
        profile=Profile,
        filterable_profile=frozenset({"age", "fingerprint.browser"}),
    )
    return [identity_hub_service, shop]


@pytest.fixture
async def space(identity_hub_space):
    for ref, age in (("a", 9), ("b", 100), ("c", 25)):
        await identity_hub_space.identities.create(
            IdentityCreate(
                service="shop",
                external_ref=ref,
                profile={"age": age, "fingerprint": {"browser": "chrome"}},
            ),
            actor="test",
        )
    return identity_hub_space


async def test_nested_filter(space):
    where = IdentityFilter(service="shop", profile={"fingerprint.browser": "chrome"})
    assert await space.identities.count(where) == 3


async def test_numeric_filter(space):
    assert await space.identities.count(IdentityFilter(service="shop", profile={"age": 25})) == 1
    assert len((await space.identities.search("service:shop age:25")).items) == 1


async def test_numeric_sort(space):
    options = AccountSearchOptions(sort_by="profile:age", sort_desc=True)
    page = await space.admin.identity_page("service:shop", options=options)
    assert [item.profile["age"] for item in page.items] == [100, 25, 9]
```
