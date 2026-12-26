import datetime
import typing

import fastapi
import httpx
import pytest

from src.api.dependencies.auth import get_current_user
from src.api.dependencies.service import get_account_service
from src.api.routes.account import router as account_router
from src.api.routes.authentication import router as auth_router
from src.models.db.account import Account
from src.models.enums.role import Role
from src.services.account import AccountService


def make_account(role: Role, account_id: int = 1, can_manage: bool = False) -> Account:
    return Account(
        id=account_id,
        username=f"user{account_id}",
        email=f"user{account_id}@example.com",
        role=role.value,
        is_verified=True,
        is_active=True,
        is_logged_in=False,
        can_manage_subscription_terms=can_manage,
        created_at=datetime.datetime(2026, 12, 26, tzinfo=datetime.timezone.utc),
        updated_at=None,
    )


class FakeAccountRepo:
    def __init__(self, accounts: list[Account]) -> None:
        self.accounts = {account.id: account for account in accounts}

    async def read_user_by_password_authentication(self, account_login: typing.Any) -> Account:
        return next(a for a in self.accounts.values() if a.email == account_login.email)

    async def read_account_by_id(self, id: int) -> Account:
        return self.accounts[id]

    async def read_accounts_by_roles(self, roles: typing.Iterable[str]) -> list[Account]:
        return [a for a in self.accounts.values() if a.role in set(roles)]

    async def set_subscription_terms_permission(self, account_id: int, value: bool) -> Account:
        account = self.accounts[account_id]
        account.can_manage_subscription_terms = value
        return account


def build_app(repo: FakeAccountRepo, current: Account | None = None) -> fastapi.FastAPI:
    app = fastapi.FastAPI()
    app.include_router(account_router)
    app.include_router(auth_router)
    app.dependency_overrides[get_account_service] = lambda: AccountService(account_repo=repo)  # type: ignore[arg-type]
    if current is not None:
        app.dependency_overrides[get_current_user] = lambda: current
    return app


async def call(app: fastapi.FastAPI, method: str, path: str, **kwargs: typing.Any) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


async def test_login_response_includes_permissions() -> None:
    manager = make_account(Role.FOOTBALL_MANAGER, can_manage=True)
    response = await call(
        build_app(FakeAccountRepo([manager])),
        "POST",
        "/auth/signin",
        json={"email": manager.email, "password": "x"},
    )

    assert response.status_code == 200
    assert response.json()["authorizedAccount"]["permissions"] == {"canManageSubscriptionTerms": True}


async def test_me_endpoint() -> None:
    manager = make_account(Role.BOXING_MANAGER)
    response = await call(build_app(FakeAccountRepo([manager]), current=manager), "GET", "/accounts/me")

    assert response.status_code == 200
    body = response.json()
    assert body["email"] == manager.email
    assert body["role"] == "boxing_manager"
    assert body["permissions"] == {"canManageSubscriptionTerms": False}
    assert body["token"]


async def test_admin_toggles_permission() -> None:
    admin = make_account(Role.ADMIN, account_id=1)
    manager = make_account(Role.FOOTBALL_MANAGER, account_id=2)
    app = build_app(FakeAccountRepo([admin, manager]), current=admin)

    response = await call(app, "PATCH", "/accounts/2/permissions", json={"can_manage_subscription_terms": True})

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 2
    assert body["permissions"] == {"canManageSubscriptionTerms": True}
    assert "token" not in str(body).lower()
    assert manager.can_manage_subscription_terms is True


@pytest.mark.parametrize("payload", [{}, {"canManageSubscriptionTerm": False}])
async def test_permissions_body_missing_field_rejected(payload: dict[str, bool]) -> None:
    admin = make_account(Role.ADMIN, account_id=1)
    manager = make_account(Role.FOOTBALL_MANAGER, account_id=2)
    manager.can_manage_subscription_terms = True
    app = build_app(FakeAccountRepo([admin, manager]), current=admin)

    response = await call(app, "PATCH", "/accounts/2/permissions", json=payload)

    assert response.status_code == 422
    assert manager.can_manage_subscription_terms is True


async def test_manager_cannot_toggle_permission() -> None:
    manager = make_account(Role.FOOTBALL_MANAGER, account_id=2)
    app = build_app(FakeAccountRepo([manager]), current=manager)

    response = await call(app, "PATCH", "/accounts/2/permissions", json={"canManageSubscriptionTerms": True})

    assert response.status_code == 403
    assert manager.can_manage_subscription_terms is False


async def test_academy_managers_lists_only_sport_managers() -> None:
    admin = make_account(Role.ADMIN, account_id=1)
    football = make_account(Role.FOOTBALL_MANAGER, account_id=2, can_manage=True)
    boxing = make_account(Role.BOXING_MANAGER, account_id=3)
    plain = make_account(Role.MANAGER, account_id=4)
    app = build_app(FakeAccountRepo([admin, football, boxing, plain]), current=admin)

    response = await call(app, "GET", "/accounts/academy-managers")

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": 2,
            "username": "user2",
            "email": "user2@example.com",
            "role": "football_manager",
            "permissions": {"canManageSubscriptionTerms": True},
        },
        {
            "id": 3,
            "username": "user3",
            "email": "user3@example.com",
            "role": "boxing_manager",
            "permissions": {"canManageSubscriptionTerms": False},
        },
    ]


async def test_academy_managers_admin_only() -> None:
    manager = make_account(Role.FOOTBALL_MANAGER, account_id=2)
    response = await call(build_app(FakeAccountRepo([manager]), current=manager), "GET", "/accounts/academy-managers")
    assert response.status_code == 403


@pytest.mark.parametrize("role", [Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER, Role.CLIENT])
async def test_permissions_only_for_academy_managers(role: Role) -> None:
    admin = make_account(Role.ADMIN, account_id=1)
    other = make_account(role, account_id=2)
    app = build_app(FakeAccountRepo([admin, other]), current=admin)

    response = await call(app, "PATCH", "/accounts/2/permissions", json={"canManageSubscriptionTerms": True})

    assert response.status_code == 422
    assert other.can_manage_subscription_terms is False
