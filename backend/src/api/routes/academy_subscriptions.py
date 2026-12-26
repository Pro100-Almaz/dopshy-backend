"""Academy subscriptions, catalogs, comments, archive and clients: thin proxy to the bot (`/api/<sport>/...`).

Roles are checked here; the bot trusts `actor`/`actor_is_admin`, which only this module sets (see `with_actor`).
"""

import json
import typing
import urllib.parse

import fastapi

from src.api.dependencies.auth import (
    require_admin_jwt,
    require_roles_or_manager_api_key,
    require_subscription_terms,
    SPORT_MANAGER_ROLES,
)
from src.api.dependencies.service import get_academy_service
from src.models.db.account import Account
from src.models.enums.role import Role
from src.services.academy import AcademyService, ADMIN_ROLES, with_actor

Sport = typing.Literal["football", "boxing"]
Auth = typing.Callable[..., typing.Awaitable[Account | None]]


def _is_admin(account: Account | None) -> bool:
    return account is not None and account.role in ADMIN_ROLES


def _forbidden(message: str, field: str) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=fastapi.status.HTTP_403_FORBIDDEN,
        content={"ok": False, "code": "FORBIDDEN", "message": message, "field": field},
    )


def _invalid_body() -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"ok": False, "code": "VALIDATION", "message": "Body must be a JSON object."},
    )


def _respond(status_code: int, payload: typing.Any) -> fastapi.Response:
    if status_code == fastapi.status.HTTP_204_NO_CONTENT or payload is None:
        return fastapi.Response(status_code=status_code)
    return fastapi.responses.JSONResponse(status_code=status_code, content=payload)


async def _json_object(request: fastapi.Request) -> dict[str, typing.Any] | None:
    raw = await request.body()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


_ADMIN_ONLY_DATES = ("start_date", "end_date", "start_date_reason")


def build_router(sport: Sport) -> fastapi.APIRouter:
    router = fastapi.APIRouter(prefix=f"/{sport}", tags=[sport])
    base: Auth = require_roles_or_manager_api_key(Role.ADMIN, SPORT_MANAGER_ROLES[sport], prefer_jwt=True)
    admin: Auth = require_admin_jwt()
    terms: Auth = require_subscription_terms(sport)

    def bot_path(template: str, request: fastapi.Request) -> str:
        params = {k: urllib.parse.quote(str(v), safe="") for k, v in request.path_params.items()}
        return f"/api/{sport}" + template.replace(":int", "").format(**params)

    def add(method: str, path: str, auth: Auth) -> None:
        async def endpoint(
            request: fastapi.Request,
            account: Account | None = fastapi.Depends(auth),
            academy_service: AcademyService = fastapi.Depends(get_academy_service),
        ) -> fastapi.Response:
            target = bot_path(path, request)
            if method == "GET":
                params = dict(request.query_params)
                if not _is_admin(account):
                    params.pop("include_inactive", None)
                return _respond(*await academy_service.proxy("GET", target, params=params))

            body = await _json_object(request)
            if body is None:
                return _invalid_body()
            if (
                path in ("/subscriptions", "/subscriptions/quote")
                and body.get("custom_discount_amount") is not None
                and not _is_admin(account)
            ):
                return _forbidden("Only an admin can set a custom discount.", "custom_discount_amount")
            if path in ("/subscriptions", "/subscriptions/quote") and not _is_admin(account):
                # The term counts from the payment date (spec §5.2); only an admin may set the start.
                for key in _ADMIN_ONLY_DATES:
                    body.pop(key, None)
            return _respond(*await academy_service.proxy(method, target, json=with_actor(body, account)))

        router.add_api_route(path, endpoint, methods=[method], name=f"{sport}:{method.lower()}:{path}")

    # Catalogs: read for the sport's roles, write for admins (JWT).
    for catalog in ("/subscription-types", "/discount-types", "/trainers"):
        add("GET", catalog, base)
        add("POST", catalog, admin)
        add("PATCH", catalog + "/{id:int}", admin)

    add("POST", "/subscriptions/quote", base)
    add("POST", "/subscriptions", base)
    add("GET", "/subscriptions", base)
    add("GET", "/students/{id:int}/subscriptions", base)
    add("POST", "/trials/{id:int}/student", base)
    # The manager takes the cash/terminal payment and enters it; the admin checks the day's log (spec §5.2, §6).
    add("POST", "/subscriptions/{id:int}/confirm-payment", terms)
    add("GET", "/payments-log", terms)
    add("POST", "/subscriptions/{id:int}/cancel", admin)
    for action in ("extend", "freeze"):
        add("POST", "/subscriptions/{id:int}/" + action, terms)

    add("POST", "/students/{id:int}/archive", base)
    add("POST", "/students/{id:int}/restore", base)
    add("DELETE", "/students/{id:int}", base)
    add("GET", "/students/{id:int}/comments", base)
    add("POST", "/students/{id:int}/comments", base)
    add("PATCH", "/clients/{phone}", base)

    @router.get("/comments/{id:int}/attachment", name=f"{sport}:comment-attachment")
    async def comment_attachment(
        request: fastapi.Request,
        _: Account | None = fastapi.Depends(base),
        academy_service: AcademyService = fastapi.Depends(get_academy_service),
    ) -> fastapi.Response:
        status_code, content, headers = await academy_service.proxy_bytes(
            bot_path("/comments/{id:int}/attachment", request)
        )
        if status_code >= 400 and headers.get("content-type", "").startswith("application/json"):
            return _respond(status_code, json.loads(content or b"null"))
        return fastapi.Response(content=content, status_code=status_code, headers=headers)

    return router
