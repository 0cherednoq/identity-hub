# Проект на Litestar с Identity Hub

В примере одна ручка проекта (`/api/hello`) и готовое API Identity Hub (`/api/identity`).
Нужен Python 3.12 или новее. Все команды запуска выполняются из корня репозитория.

## Запуск

Если у вас есть `uv`, он установит зависимости и запустит сервер одной командой.

```bash
uv run --extra litestar --with uvicorn uvicorn examples.litestar_project.app:create_app --factory
```

С `pip` сначала установите зависимости в своё виртуальное окружение, затем запустите сервер.
Чтобы установить библиотеку из текущего репозитория, замените первую команду на
`pip install -e ".[litestar]" uvicorn`.

```bash
pip install "identity-hub[litestar]" uvicorn
python -m uvicorn examples.litestar_project.app:create_app --factory
```

По умолчанию данные хранятся в памяти и появляются заново при каждом запуске. Чтобы сохранять их
в PostgreSQL, установите дополнительные зависимости `pip install "identity-hub[postgres,alembic]"`
или добавьте `--extra postgres --extra alembic` к параметрам `uv run`. Перед запуском задайте
`DATABASE_URL`, например `postgresql://user:password@localhost:5432/identity_demo`.
База должна существовать. При запуске приложение применяет миграции и заполняет пространство `demo`,
если в нём ещё нет аккаунтов.

## Три запроса

Выполните команды в другом терминале, пока сервер работает. На Windows подойдёт Git Bash.
Токен `demo-reader` даёт право чтения в пространстве `demo`, а `demo-editor` также разрешает изменения.
Оба учебных токена заданы в `app.py`. Без заголовка `Authorization` эти запросы вернут 401.

1. Приветствие от проекта. В ответе будет `{"message":"Привет, reader!"}`.

   ```bash
   curl -H 'Authorization: Bearer demo-reader' http://127.0.0.1:8000/api/hello
   ```

2. Список сервисов. В ответе будет сервис `mailbox` с тремя аккаунтами.

   ```bash
   curl -H 'Authorization: Bearer demo-reader' http://127.0.0.1:8000/api/identity/v1/spaces/demo/services
   ```

3. Список аккаунтов. В `rows` будут `mailbox-1`, `mailbox-2` и `mailbox-3` со значениями `score` 10, 20 и 30.
   Этот запрос использует `POST`, чтобы передать в JSON параметры списка.

   ```bash
   curl -X POST -H 'Authorization: Bearer demo-reader' -H 'Content-Type: application/json' \
     -d '{"service":"mailbox","columns":["external_ref","profile.score"],"sort":"external_ref","desc":false}' \
     http://127.0.0.1:8000/api/identity/v1/spaces/demo/accounts/query
   ```

Описание Identity Hub в формате OpenAPI открывается в браузере по адресу
[http://127.0.0.1:8000/api/identity/schema](http://127.0.0.1:8000/api/identity/schema).
Ручки и их параметры также перечислены в [руководстве по HTTP API](../../docs/guide/web-api.md).

## Как добавить свою ручку

В `app.py` скопируйте функцию `hello` вместе с декоратором `@get`, дайте ей новое имя, например `status`,
и укажите в декораторе новый путь, например `/api/status`. В `create_app()` добавьте функцию в список
обработчиков `Litestar([hello, status, mount], ...)`. Перезапустите сервер и обратитесь к новому пути
с тем же заголовком `Authorization`. Вызов `auth(request)` в функции проверяет токен проекта.
