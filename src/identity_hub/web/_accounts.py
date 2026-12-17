"""HTTP раздел аккаунтов."""

from dataclasses import replace
from typing import Any

from litestar import Request, Router, get, post
from litestar.params import FromPath, JSONBody

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.web._account_list_models import (
    AccountFacetsRequest,
    AccountFacetsResponse,
    AccountQueryRequest,
    AccountQueryResponse,
    AccountViewOptionsResponse,
)
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs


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

    @post("/{space:str}/accounts/query", status_code=200, responses=error_specs(400, 401, 403, 404, 422, 500))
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

    return Router("/v1/spaces", route_handlers=[view_options, query, facets], tags=["accounts"])
