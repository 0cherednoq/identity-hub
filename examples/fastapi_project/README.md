# Проект на FastAPI с Identity Hub

В примере одна ручка проекта (`/api/hello`) и готовое API Identity Hub (`/api/identity`).
Нужен Python 3.12 или новее. Все команды запуска выполняются из корня репозитория.

API Identity Hub написано на Litestar, поэтому Litestar ставится и в проекте на FastAPI.
Это обычная зависимость: отдельный сервер для него не нужен.

## Запуск

Если у вас есть `uv`, он установит зависимости и запустит сервер одной командой.

```bash
uv run --extra litestar --with fastapi --with uvicorn uvicorn examples.fastapi_project.app:create_app --factory
```

С `pip` сначала установите зависимости в своё виртуальное окружение, затем запустите сервер.
Чтобы установить библиотеку из текущего репозитория, замените первую команду на
`pip install -e ".[litestar]" fastapi uvicorn`.

```bash
pip install "identity-hub[litestar]" fastapi uvicorn
python -m uvicorn examples.fastapi_project.app:create_app --factory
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

У проекта и у Identity Hub разные описания API. Описание проекта открывается по адресу
[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs), в нём только ручка `/api/hello`.
Описание Identity Hub в формате OpenAPI открывается по адресу
[http://127.0.0.1:8000/api/identity/schema](http://127.0.0.1:8000/api/identity/schema).
Ручки и их параметры также перечислены в [руководстве по HTTP API](../../docs/guide/web-api.md).

## Вход

Токен проверяет одна функция `principal_from`. Ручки проекта вызывают её через `Depends(current_principal)`.
На ручки Identity Hub `Depends` не действует: они получают пользователя от функции `auth`,
которую проект передаёт в `create_identity_api`.

## Запуск и остановка хаба

FastAPI не запускает подключённые через `mount` приложения. Поэтому хаб запускает и закрывает
функция `run_hub`, переданная в `FastAPI(lifespan=...)`. Без неё хаб не запустится: миграции
не применятся, а пространства `demo` с тремя аккаунтами не будет.

## Как добавить свою ручку

В `create_app()` скопируйте функцию `hello` вместе с декоратором `@app.get`, дайте ей новое имя,
например `status`, и укажите в декораторе новый путь, например `/api/status`. Перезапустите сервер
и обратитесь к новому пути с тем же заголовком `Authorization`. Параметр
`principal: Annotated[Principal, Depends(current_principal)]` проверяет токен и передаёт пользователя.
