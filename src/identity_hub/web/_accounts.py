"""HTTP раздел аккаунтов."""

from dataclasses import replace
from typing import Any
from uuid import UUID

from litestar import Request, Router, get, post
from litestar.datastructures import ResponseHeader
from litestar.exceptions import ValidationException
from litestar.params import FromPath, JSONBody

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.web._account_card_models import AccountCardResponse
from identity_hub.web._account_commands import (
    AccountCommandRequest,
    AccountCommandResponse,
    BulkAccountRequest,
    BulkAccountResponse,
)
from identity_hub.web._account_list_models import (
    AccountFacetsRequest,
    AccountFacetsResponse,
    AccountQueryRequest,
    AccountQueryResponse,
    AccountViewOptionsResponse,
)
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response


def accounts_routes(hub: IdentityHub, auth: Auth) -> Router:
    async def readable_space(request: Request[Any, Any, Any], slug: str) -> SpaceHandle:
        await require_principal(auth, request, "read", space=slug)
        return await hub.spaces.get(slug)

    @get("/{space:str}/services/{service:str}/view-options", responses=error_specs(401, 403, 404, 500))
    async def view_options(
        request: Request[Any, Any, Any], space: FromPath[str], service: FromPath[str]
    ) -> AccountViewOptionsResponse:
        handle = await readable_space(request, space)
        return AccountViewOptionsResponse.from_options(await handle.admin.account_view_options(service))

    @post(
        "/{space:str}/accounts/query",
        status_code=200,
        response_headers=[ResponseHeader(name="Cache-Control", value="no-store")],
        responses=error_specs(400, 401, 403, 404, 422, 500),
    )
    async def query(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[AccountQueryRequest]
    ) -> AccountQueryResponse:
        handle = await readable_space(request, space)
        search, options = await data.parse(handle)
        options = replace(
            options,
            sort_by=data.sort if data.sort is not None else options.sort_by,
            sort_desc=data.desc if data.desc is not None else options.sort_desc,
        )
        page = await handle.admin.account_projection(
            search,
            options=options,
            columns=data.columns,
            limit=data.limit,
            after=data.cursor,
            count=data.count,
        )
        return AccountQueryResponse.from_page(page)

    @post(
        "/{space:str}/accounts/facets", status_code=200, responses=error_specs(400, 401, 403, 404, 422, 500)
    )
    async def facets(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[AccountFacetsRequest]
    ) -> AccountFacetsResponse:
        handle = await readable_space(request, space)
        search, options = await data.parse(handle)
        return AccountFacetsResponse.from_facets(
            await handle.admin.account_facets(
                search,
                options=options,
                blocks=data.blocks,
                timeout=data.timeout,
            )
        )

    @get(
        "/{space:str}/accounts/{id:uuid}",
        response_headers=[ResponseHeader(name="Cache-Control", value="no-store")],
        responses=error_specs(401, 403, 404, 422, 500),
    )
    async def card(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> AccountCardResponse:
        handle = await readable_space(request, space)
        result = await handle.identities.card(id)
        documents = await handle.data.load_declared(id)
        access = await handle.secrets.access(id)
        return AccountCardResponse.from_card(result, documents, access)

    @post(
        "/{space:str}/accounts/{id:uuid}/commands",
        status_code=200,
        responses=error_specs(400, 401, 403, 404, 409, 422, 500),
    )
    async def command(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[AccountCommandRequest],
    ) -> AccountCommandResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await data.to_command().apply(handle, id, actor=principal.name, revision=data.revision)
        return AccountCommandResponse(id)

    @post(
        "/{space:str}/accounts/bulk",
        status_code=200,
        responses=error_specs(400, 401, 403, 404, 409, 422, 500),
    )
    async def bulk(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        data: JSONBody[BulkAccountRequest],
    ) -> BulkAccountResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        operation = data.to_command()
        ids = await data.select_ids(handle)
        return BulkAccountResponse.from_result(await operation.apply_many(handle, ids, actor=principal.name))

    return Router(
        "/v1/spaces",
        route_handlers=[view_options, query, facets, card, command, bulk],
        tags=["accounts"],
        exception_handlers={ValidationException: validation_response},
    )
