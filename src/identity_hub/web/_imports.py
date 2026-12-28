"""HTTP-раздел источников и прогонов импорта."""

import json
import ntpath
import shutil
from contextlib import aclosing
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Annotated, Any
from uuid import UUID

from litestar import Request, Router, get, post
from litestar.concurrency import sync_to_thread
from litestar.datastructures import ResponseHeader, UploadFile
from litestar.exceptions import ValidationException
from litestar.params import FromPath, JSONBody, MultipartBody, QueryParameter

from identity_hub import IdentityHub
from identity_hub.errors import NotFound, ValidationFailed
from identity_hub.importing import ImportCheckReport, ImportProblem, ImportReport
from identity_hub.read.admin_state import ImportRunInfo
from identity_hub.sources import Upload
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._import_models import (
    ImportCancelResponse,
    ImportCheckRequest,
    ImportRunRequest,
    ImportSourceInfo,
    ImportSourceRecord,
    ImportSourceResponse,
    ImportStageRequest,
    ImportStageResponse,
    ImportUpload,
)

_POST_ERRORS = (400, 401, 403, 404, 413, 422, 500)
_is_reserved = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())


def _options(value: str | None) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        raise ValidationFailed("options: ожидался объект JSON") from None
    if not isinstance(parsed, dict):
        raise ValidationFailed("options: ожидался объект JSON")
    return parsed


def _save_uploads(directory: Path, files: list[UploadFile]) -> Upload:
    paths: list[Path] = []
    for file in files:
        name = file.filename
        if (
            not name
            or name.endswith((" ", "."))
            or any(char in '/\\:*?"<>|' or ord(char) < 32 for char in name)
            or _is_reserved(name)
        ):
            raise ValidationFailed("files: недопустимое имя файла")
        path = directory / name
        try:
            with path.open("xb") as target:
                shutil.copyfileobj(file.file, target)
        except FileExistsError:
            raise ValidationFailed("files: имена файлов должны различаться") from None
        paths.append(path)
    return Upload(tuple(paths))


def imports_routes(hub: IdentityHub, auth: Auth, max_upload_bytes: int) -> Router:
    @get("/{space:str}/services/{service:str}/sources", responses=error_specs(401, 403, 404, 500))
    async def sources(
        request: Request[Any, Any, Any], space: FromPath[str], service: FromPath[str]
    ) -> list[ImportSourceInfo]:
        await require_principal(auth, request, "read", space=space)
        await hub.spaces.get(space)
        svc = await hub.resolve_service(service)
        return [ImportSourceInfo.from_source(index, source) for index, source in enumerate(svc.sources)]

    @post(
        "/{space:str}/services/{service:str}/sources/{index:int}/read",
        status_code=200,
        response_headers=[ResponseHeader(name="Cache-Control", value="no-store")],
        responses=error_specs(*_POST_ERRORS),
    )
    async def read_source(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        index: FromPath[int],
        data: MultipartBody[ImportUpload],
        read_timeout: Annotated[float, QueryParameter(name="timeout", gt=0, le=300)] = 60,
    ) -> ImportSourceResponse:
        await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        svc = await hub.resolve_service(service)
        if not 0 <= index < len(svc.sources):
            raise NotFound("source", index)
        options = _options(data.options)
        response = ImportSourceResponse([], [])
        with TemporaryDirectory(prefix="identity-hub-upload-") as directory:
            upload = await sync_to_thread(_save_uploads, Path(directory), data.files)
            stream = handle.imports.read_source(
                service=svc, source=index, upload=upload, options=options, timeout=read_timeout
            )
            async with aclosing(stream):
                async for item in stream:
                    if isinstance(item, ImportProblem):
                        response.problems.append(item)
                    else:
                        response.records.append(
                            ImportSourceRecord.from_record(svc, item, len(response.records) + 1)
                        )
        return response

    @post("/{space:str}/imports/check", status_code=200, responses=error_specs(*_POST_ERRORS))
    async def check(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ImportCheckRequest]
    ) -> ImportCheckReport:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        service = await hub.resolve_service(data.service)
        return await handle.imports.check(
            service=service, records=data.to_records(service), on_existing=data.on_existing
        )

    @post("/{space:str}/imports/run", status_code=200, responses=error_specs(*_POST_ERRORS, 409))
    async def run(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ImportRunRequest]
    ) -> ImportReport:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        service = await hub.resolve_service(data.service)
        return await handle.imports.run(
            service=service,
            records=data.to_records(service),
            on_existing=data.on_existing,
            merge_sessions=data.merge_sessions,
            verify_sessions=data.verify_login,
            batch_size=data.batch_size,
            max_identities=data.max_identities,
            run_id=data.run_id,
            actor=principal.name,
        )

    @post("/{space:str}/imports/stage", status_code=202, responses=error_specs(*_POST_ERRORS, 409))
    async def stage(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ImportStageRequest]
    ) -> ImportStageResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        service = await hub.resolve_service(data.service)
        return ImportStageResponse(
            await handle.imports.stage(
                service=service,
                records=data.to_records(service),
                source=data.source,
                on_existing=data.on_existing,
                merge_sessions=data.merge_sessions,
                verify_sessions=data.verify_login,
                labels=data.labels,
                run_id=data.run_id,
                actor=principal.name,
            )
        )

    @get("/{space:str}/imports/runs", responses=error_specs(401, 403, 404, 422, 500))
    async def runs(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        limit: Annotated[int, QueryParameter(ge=1, le=500)] = 100,
    ) -> tuple[ImportRunInfo, ...]:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return await handle.admin.import_runs(limit=limit)

    @get("/{space:str}/imports/runs/{id:uuid}", responses=error_specs(401, 403, 404, 500))
    async def get_run(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> ImportRunInfo:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return await handle.imports.get(id)

    @post("/{space:str}/imports/runs/{id:uuid}/cancel", status_code=200, responses=error_specs(*_POST_ERRORS))
    async def cancel(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> ImportCancelResponse:
        await require_principal(auth, request, "write", space=space)
        await request.body()
        handle = await hub.spaces.get(space)
        if not await handle.imports.cancel(id):
            raise NotFound("import_run", id)
        return ImportCancelResponse(True)

    return Router(
        "/v1/spaces",
        route_handlers=[sources, read_source, check, run, stage, runs, get_run, cancel],
        tags=["imports"],
        exception_handlers={ValidationException: validation_response},
        request_max_body_size=max_upload_bytes,
    )
