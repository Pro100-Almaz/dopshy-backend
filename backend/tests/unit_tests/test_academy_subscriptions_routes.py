import types
import typing

import fastapi
import httpx
import pytest

from src.api.dependencies.service import get_academy_service
from src.api.dependencies.session import get_async_session
from src.api.routes.academy_subscriptions import build_router
from src.api.routes.boxing import router as boxing_router
from src.api.routes.football import router as football_router
from src.repository.crud.account import AccountCRUDRepository
from src.securities.authorizations.jwt import jwt_generator
from src.services.academy import AcademyService

API_KEY = "service-key"

ACCOUNTS = {
    "admin": types.SimpleNamespace(
        email="admin", username="Admin", role="admin", is_active=True, can_manage_subscription_terms=False
    ),
    "fm": types.SimpleNamespace(
        email="fm", username="Zarina", role="football_manager", is_active=True, can_manage_subscription_terms=False
    ),
    "fm_terms": types.SimpleNamespace(
        email="fm_terms", username="Aigul", role="football_manager", is_active=True, can_manage_subscription_terms=True
    ),
    "bm": types.SimpleNamespace(
        email="bm", username="Boxer", role="boxing_manager", is_active=True, can_manage_subscription_terms=True
    ),
}


class FakeBot(AcademyService):
    def __init__(self) -> None:
        self.calls: list[dict[str, typing.Any]] = []
        self.reply: tuple[int, typing.Any] = (200, {"ok": True, "data": {}})

    async def _request(
        self,
        method: str,
        path: str,
        json: typing.Any | None = None,
        params: dict[str, typing.Any] | None = None,
    ) -> tuple[int, typing.Any]:
        self.calls.append({"method": method, "path": path, "json": json, "params": params})
        return self.reply

    async def proxy_bytes(self, path: str) -> tuple[int, bytes, dict[str, str]]:
        self.calls.append({"method": "GET", "path": path})
        return 200, b"%PDF-1.4", {"content-type": "application/pdf", "content-disposition": 'inline; filename="s.pdf"'}


@pytest.fixture(name="bot")
def bot_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeBot:
    monkeypatch.setenv("MANAGER_API_KEY", API_KEY)

    def details(token: str, secret_key: str) -> list[str]:
        if token not in ACCOUNTS:
            raise ValueError("bad token")
        return ["u", token, ACCOUNTS[token].role]

    async def read_account_by_email(self: typing.Any, email: str) -> typing.Any:
        return ACCOUNTS.get(email)

    monkeypatch.setattr(jwt_generator, "retrieve_details_from_token", details)
    monkeypatch.setattr(AccountCRUDRepository, "read_account_by_email", read_account_by_email)
    return FakeBot()


async def call(bot: FakeBot, method: str, path: str, who: str | None = None, **kwargs: typing.Any) -> httpx.Response:
    app = fastapi.FastAPI()
    for router in (build_router("football"), build_router("boxing"), football_router, boxing_router):
        app.include_router(router, prefix="/api")
    app.dependency_overrides[get_academy_service] = lambda: bot
    app.dependency_overrides[get_async_session] = lambda: None
    headers = {"X-API-Key": API_KEY} if who == "key" else {"Authorization": f"Bearer {who}"} if who else {}
    headers.update(kwargs.pop("headers", {}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kwargs)


SUB_BODY = {"student_id": 5, "group_id": 2, "type_id": 1, "start_date": "2027-01-10", "payment_method": "cash"}


async def test_football_manager_can_create_subscription(bot: FakeBot) -> None:
    bot.reply = (201, {"ok": True, "data": {"id": 9}})

    response = await call(bot, "POST", "/api/football/subscriptions", "fm", json=SUB_BODY)

    assert response.status_code == 201
    assert response.json() == {"ok": True, "data": {"id": 9}}
    assert bot.calls[0]["method"] == "POST"
    assert bot.calls[0]["path"] == "/api/football/subscriptions"
    assert bot.calls[0]["json"]["student_id"] == 5


async def test_boxing_manager_forbidden_on_football(bot: FakeBot) -> None:
    response = await call(bot, "POST", "/api/football/subscriptions", "bm", json=SUB_BODY)

    assert response.status_code == 403
    assert bot.calls == []


async def test_confirm_payment_admin_and_sport_manager_jwt_only(bot: FakeBot) -> None:
    path = "/api/football/subscriptions/9/confirm-payment"
    assert (await call(bot, "POST", path, "bm")).status_code == 403
    assert (await call(bot, "POST", path, "key")).status_code in (401, 403)
    # A Bearer token wins over the API key: the actor is the manager, never the key.
    both = await call(bot, "POST", path, "fm", headers={"X-API-Key": API_KEY}, json={"payment_method": "cash"})
    assert both.status_code == 200
    assert bot.calls == [
        {
            "method": "POST",
            "path": "/api/football/subscriptions/9/confirm-payment",
            "json": {"payment_method": "cash", "actor": {"email": "fm", "name": "Zarina"}, "actor_is_admin": False},
            "params": None,
        }
    ]

    assert (await call(bot, "POST", path, "admin")).status_code == 200
    assert bot.calls[1]["json"] == {"actor": {"email": "admin", "name": "Admin"}, "actor_is_admin": True}


async def test_cancel_stays_admin_only(bot: FakeBot) -> None:
    path = "/api/football/subscriptions/9/cancel"
    assert (await call(bot, "POST", path, "fm", json={"reason": "x"})).status_code == 403
    assert bot.calls == []


async def test_payments_log_admin_and_sport_manager(bot: FakeBot) -> None:
    path = "/api/football/payments-log?date=2027-01-14"
    assert (await call(bot, "GET", path, "bm")).status_code == 403
    assert (await call(bot, "GET", path, "key")).status_code in (401, 403)
    assert (await call(bot, "GET", path)).status_code in (401, 403)
    assert bot.calls == []
    for who in ("fm", "admin"):
        assert (await call(bot, "GET", path, who)).status_code == 200
    assert bot.calls[0] == {
        "method": "GET",
        "path": "/api/football/payments-log",
        "json": None,
        "params": {"date": "2027-01-14"},
    }


async def test_pending_queue_readable_by_sport_manager(bot: FakeBot) -> None:
    response = await call(bot, "GET", "/api/football/subscriptions?status=pending_payment", "fm")
    assert response.status_code == 200
    assert bot.calls[0]["params"] == {"status": "pending_payment"}
    assert (await call(bot, "GET", "/api/football/subscriptions?status=pending_payment", "bm")).status_code == 403


async def test_non_admin_dates_stripped_before_proxy(bot: FakeBot) -> None:
    dated = {**SUB_BODY, "end_date": "2027-03-01", "start_date_reason": "x"}
    for path in ("/api/football/subscriptions", "/api/football/subscriptions/quote"):
        await call(bot, "POST", path, "fm", json=dated)
        assert not {"start_date", "end_date", "start_date_reason"} & set(bot.calls[-1]["json"]), path
        await call(bot, "POST", path, "admin", json=dated)
        assert bot.calls[-1]["json"]["start_date"] == "2027-01-10" and bot.calls[-1]["json"]["end_date"]


async def test_terms_reject_api_key_and_other_sport_manager(bot: FakeBot) -> None:
    body = {"days": 2, "reason": "болел"}
    assert (await call(bot, "POST", "/api/football/subscriptions/9/freeze", "key", json=body)).status_code in (
        401,
        403,
    )
    # boxing manager (even with the legacy flag) may not touch football subscriptions
    for action in ("extend", "freeze"):
        assert (await call(bot, "POST", f"/api/football/subscriptions/9/{action}", "bm", json=body)).status_code == 403
    assert bot.calls == []


async def test_any_sport_manager_may_extend_and_freeze(bot: FakeBot) -> None:
    """Owner decision: no per-manager permission; the flag is ignored."""
    freeze = {"from_date": "2027-01-05", "to_date": "2027-01-08", "reason": "справка"}
    for account in ("fm", "fm_terms"):
        assert (
            await call(bot, "POST", "/api/football/subscriptions/9/extend", account, json={"days": 2, "reason": "r"})
        ).status_code == 200
        assert (
            await call(bot, "POST", "/api/football/subscriptions/9/freeze", account, json=freeze)
        ).status_code == 200
    assert [c["path"] for c in bot.calls] == [
        "/api/football/subscriptions/9/extend",
        "/api/football/subscriptions/9/freeze",
    ] * 2
    assert bot.calls[0]["json"] == {
        "days": 2,
        "reason": "r",
        "actor": {"email": "fm", "name": "Zarina"},
        "actor_is_admin": False,
    }
    assert bot.calls[1]["json"] == {**freeze, "actor": {"email": "fm", "name": "Zarina"}, "actor_is_admin": False}


async def test_unfreeze_route_removed(bot: FakeBot) -> None:
    response = await call(bot, "POST", "/api/football/subscriptions/9/unfreeze", "admin", json={"reason": "r"})
    assert response.status_code in (404, 405)
    assert bot.calls == []


async def test_manager_custom_discount_forbidden(bot: FakeBot) -> None:
    body = {**SUB_BODY, "custom_discount_amount": 10000, "custom_discount_reason": "друг"}

    response = await call(bot, "POST", "/api/football/subscriptions", "fm", json=body)

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert bot.calls == []

    assert (await call(bot, "POST", "/api/football/subscriptions", "admin", json=body)).status_code == 200
    assert bot.calls[0]["json"]["custom_discount_amount"] == 10000
    assert bot.calls[0]["json"]["actor_is_admin"] is True


async def test_actor_injected_from_jwt(bot: FakeBot) -> None:
    body = {"text": "справка", "actor": {"email": "spoof", "name": "spoof"}, "actor_is_admin": True}

    await call(bot, "POST", "/api/football/students/5/comments", "fm", json=body)
    await call(bot, "POST", "/api/football/students/5/archive", "key")
    await call(bot, "PATCH", "/api/football/students/5", "fm", json={"parent_name": "Айгерим"})

    assert bot.calls[0]["json"] == {
        "text": "справка",
        "actor": {"email": "fm", "name": "Zarina"},
        "actor_is_admin": False,
    }
    assert bot.calls[1]["json"] == {"actor": {"email": "service", "name": "API key"}, "actor_is_admin": False}
    assert bot.calls[2]["json"]["actor"] == {"email": "fm", "name": "Zarina"}


async def test_students_list_hides_archived_and_merges_subscription(bot: FakeBot) -> None:
    current = {"id": 3, "status": "active", "display_state": "expiring", "end_date": "2027-01-12"}
    bot.reply = (
        200,
        {
            "ok": True,
            "data": {
                "students": [
                    {"id": 1, "name": "Айдар", "current_subscription": current, "archived_at": None},
                    {"id": 2, "name": "Old", "current_subscription": None, "archived_at": "2026-12-01T10:00:00"},
                ]
            },
        },
    )

    active = (await call(bot, "GET", "/api/football/students", "fm")).json()["data"]["students"]
    archived = (await call(bot, "GET", "/api/football/students?archived=true", "fm")).json()["data"]["students"]

    assert [s["id"] for s in active] == [1]
    assert active[0]["current_subscription"] == current
    assert [s["id"] for s in archived] == [2]
    assert bot.calls[0]["params"]["archived"] is False
    assert bot.calls[1]["params"]["archived"] is True


async def test_attachment_streams_bytes(bot: FakeBot) -> None:
    response = await call(bot, "GET", "/api/boxing/comments/7/attachment", "bm")

    assert response.status_code == 200
    assert response.content == b"%PDF-1.4"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'inline; filename="s.pdf"'
    assert bot.calls == [{"method": "GET", "path": "/api/boxing/comments/7/attachment"}]


async def test_delete_student_passes_204_and_admin_flag(bot: FakeBot) -> None:
    bot.reply = (204, None)

    response = await call(bot, "DELETE", "/api/football/students/5", "admin")

    assert response.status_code == 204
    assert bot.calls[0]["json"]["actor_is_admin"] is True


async def test_include_inactive_only_for_admin_and_phone_is_quoted(bot: FakeBot) -> None:
    await call(bot, "GET", "/api/football/subscription-types?include_inactive=true", "fm")
    await call(bot, "GET", "/api/football/subscription-types?include_inactive=true", "admin")
    await call(bot, "PATCH", "/api/football/clients/+77011234567", "fm", json={"parent_name": "А"})

    assert bot.calls[0]["params"] == {}
    assert bot.calls[1]["params"] == {"include_inactive": "true"}
    assert bot.calls[2]["path"] == "/api/football/clients/%2B77011234567"


async def test_catalog_writes_admin_only(bot: FakeBot) -> None:
    for path in ("/api/football/trainers", "/api/football/subscription-types", "/api/football/discount-types"):
        assert (await call(bot, "POST", path, "fm", json={"name": "x"})).status_code == 403
        assert (await call(bot, "PATCH", f"{path}/1", "fm", json={"name": "x"})).status_code == 403
    assert bot.calls == []
    assert (await call(bot, "POST", "/api/football/trainers", "admin", json={"full_name": "T"})).status_code == 200
