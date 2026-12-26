import hmac
import os
import typing

import fastapi
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.api.dependencies.repository import get_repository
from src.config.manager import settings
from src.models.db.account import Account
from src.models.enums.role import Role
from src.repository.crud.account import AccountCRUDRepository
from src.securities.authorizations.jwt import jwt_generator

bearer_scheme = HTTPBearer()
optional_bearer_scheme = HTTPBearer(auto_error=False)


class CurrentUser:
    async def get_current_user(
        self,
        credentials: HTTPAuthorizationCredentials = fastapi.Depends(bearer_scheme),
        account_repo: AccountCRUDRepository = fastapi.Depends(get_repository(repo_type=AccountCRUDRepository)),
    ) -> Account:
        return await self._get_user(credentials, account_repo)

    async def get_current_user_optional(
        self,
        credentials: HTTPAuthorizationCredentials | None = fastapi.Depends(optional_bearer_scheme),
        account_repo: AccountCRUDRepository = fastapi.Depends(get_repository(repo_type=AccountCRUDRepository)),
    ) -> Account | None:
        if credentials is None:
            return None

        return await self._get_user(credentials, account_repo)

    @staticmethod
    async def _get_user(credentials, account_repo) -> Account:
        token = credentials.credentials
        try:
            details = jwt_generator.retrieve_details_from_token(token=token, secret_key=settings.JWT_SECRET_KEY)
            email = details[1]
        except ValueError:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
            )

        account = await account_repo.read_account_by_email(email=email)
        if not account:
            raise fastapi.HTTPException(status_code=fastapi.status.HTTP_404_NOT_FOUND, detail="Account not found")
        if not getattr(account, "is_active", True):
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Account is inactive",
            )

        return account  # type: ignore


current_user_dependency = CurrentUser()
get_current_user = current_user_dependency.get_current_user
get_current_user_optional = current_user_dependency.get_current_user_optional


def require_roles(*roles: Role) -> typing.Callable[..., typing.Awaitable[Account]]:
    async def _check_role(current_user: Account = fastapi.Depends(get_current_user)) -> Account:
        allowed_roles = _role_values_with_super_admin(roles)
        if current_user.role not in allowed_roles:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return _check_role


def require_roles_or_manager_api_key(
    *roles: Role, prefer_jwt: bool = False
) -> typing.Callable[..., typing.Awaitable[Account | None]]:
    """JWT with one of `roles`, or the manager API key. With `prefer_jwt`, a Bearer token wins over X-API-Key."""

    async def _check_role_or_key(
        x_api_key: str | None = fastapi.Header(default=None, alias="X-API-Key"),
        credentials: HTTPAuthorizationCredentials | None = fastapi.Depends(optional_bearer_scheme),
        account_repo: AccountCRUDRepository = fastapi.Depends(get_repository(repo_type=AccountCRUDRepository)),
    ) -> Account | None:
        expected_key = os.getenv("X_SERVICE_TOKEN") or os.getenv("MANAGER_API_KEY") or settings.MANAGER_API_KEY or ""
        if expected_key and x_api_key == expected_key and not (prefer_jwt and credentials is not None):
            return None

        if credentials is None:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        token = credentials.credentials
        if expected_key and token == expected_key:
            return None

        try:
            details = jwt_generator.retrieve_details_from_token(token=token, secret_key=settings.JWT_SECRET_KEY)
            email = details[1]
        except ValueError:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            )

        account = await account_repo.read_account_by_email(email=email)
        if not account:
            raise fastapi.HTTPException(status_code=fastapi.status.HTTP_404_NOT_FOUND, detail="Account not found")
        if not getattr(account, "is_active", True):
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Account is inactive",
            )

        allowed_roles = _role_values_with_super_admin(roles)
        if account.role not in allowed_roles:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return account  # type: ignore

    return _check_role_or_key


def require_admin_jwt() -> typing.Callable[..., typing.Awaitable[Account]]:
    """ADMIN or SUPER_ADMIN, JWT only: the manager API key is not accepted."""
    return require_roles(Role.ADMIN)


SPORT_MANAGER_ROLES = {"football": Role.FOOTBALL_MANAGER, "boxing": Role.BOXING_MANAGER}


def require_subscription_terms(sport: str) -> typing.Callable[..., typing.Awaitable[Account]]:
    """Extend/freeze: admins always; the sport's manager only with `can_manage_subscription_terms`. JWT only."""
    manager_role = SPORT_MANAGER_ROLES[sport].value

    async def _check(current_user: Account = fastapi.Depends(get_current_user)) -> Account:
        if current_user.role in _role_values_with_super_admin((Role.ADMIN,)):
            return current_user
        if current_user.role == manager_role and current_user.can_manage_subscription_terms:
            return current_user
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    return _check


async def require_bot_prefill_key(x_api_key: str | None = fastapi.Header(default=None, alias="X-API-Key")) -> None:
    """Bot -> backend auth for the prefill API (dedicated key, falling back to the manager key)."""
    expected_key = settings.BOT_PREFILL_API_KEY or settings.MANAGER_API_KEY
    if not expected_key:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_503_SERVICE_UNAVAILABLE, detail="Prefill API is not configured."
        )
    if not x_api_key or not hmac.compare_digest(x_api_key.encode(), expected_key.encode()):
        raise fastapi.HTTPException(status_code=fastapi.status.HTTP_401_UNAUTHORIZED, detail="Invalid API key.")


def _role_values_with_super_admin(roles: tuple[Role, ...]) -> set[str]:
    allowed_roles = {role.value for role in roles}
    allowed_roles.add(Role.SUPER_ADMIN.value)
    return allowed_roles
