"""Contract follow-ups agreed with the frontend (JWT over API key, error `field`, archived users, bot 403)."""

import typing

import fastapi
import httpx
import pytest

from src.api.routes.academy import list_academy_users
from src.config.manager import settings
from src.services.academy import AcademyService
from tests.unit_tests.test_academy_subscriptions_routes import (  # noqa: F401  (fixture import)
    API_KEY,
    bot_fixture,
    call,
    FakeBot,
    SUB_BODY,
)


async def test_jwt_wins_over_api_key_on_academy_routes(bot: FakeBot) -> None:
    both = {"X-API-Key": API_KEY}

    ok = await call(bot, "POST", "/api/football/subscriptions", "fm", json=SUB_BODY, headers=both)
    cross = await call(bot, "POST", "/api/football/subscriptions", "bm", json=SUB_BODY, headers=both)

    assert ok.status_code == 200
    assert bot.calls[0]["json"]["actor"] == {"email": "fm", "name": "Zarina"}
    assert cross.status_code == 403
    assert len(bot.calls) == 1


@pytest.mark.parametrize("sport, who, name", [("football", "fm", "Zarina"), ("boxing", "bm", "Boxer")])
async def test_jwt_wins_over_api_key_on_student_patch(bot: FakeBot, sport: str, who: str, name: str) -> None:
    response = await call(
        bot, "PATCH", f"/api/{sport}/students/5", who, json={"child_name": "X"}, headers={"X-API-Key": API_KEY}
    )

    assert response.status_code == 200
    assert bot.calls[0]["path"] == f"/api/{sport}/students/5"
    assert bot.calls[0]["json"]["actor"] == {"email": who, "name": name}


async def test_api_key_alone_still_works_on_base_rows(bot: FakeBot) -> None:
    response = await call(bot, "GET", "/api/football/subscriptions", "key")
    assert response.status_code == 200
    assert bot.calls[0]["path"] == "/api/football/subscriptions"


@pytest.mark.parametrize("path", ["/api/football/subscriptions", "/api/football/subscriptions/quote"])
async def test_custom_discount_forbidden_names_the_field(bot: FakeBot, path: str) -> None:
    response = await call(bot, "POST", path, "fm", json={**SUB_BODY, "custom_discount_amount": 1000})
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert response.json()["field"] == "custom_discount_amount"
    assert bot.calls == []


@pytest.mark.parametrize(
    "reply",
    [
        (409, {"ok": False, "code": "SUBSCRIPTION_OVERLAP", "message": "x", "field": "start_date"}),
        (409, {"ok": False, "code": "PHONE_TAKEN", "message": "x", "field": "new_phone"}),
        (409, {"ok": False, "code": "ALREADY_CONFIRMED", "message": "Subscription is active; allowed from: x."}),
        (409, {"ok": False, "code": "INVALID_STATE", "message": "Subscription is active; allowed from: frozen."}),
        (409, {"ok": False, "code": "TRAINER_EXISTS", "message": "x", "field": "full_name"}),
        (422, {"ok": False, "code": "VALIDATION", "message": "x", "field": "days"}),
    ],
)
async def test_bot_error_field_passes_through(bot: FakeBot, reply: tuple[int, typing.Any]) -> None:
    bot.reply = reply
    response = await call(bot, "POST", "/api/football/subscriptions", "fm", json=SUB_BODY)
    assert (response.status_code, response.json()) == reply


def mock_bot_reply(monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, typing.Any]) -> None:
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    monkeypatch.setattr(settings, "BOT_URL", "https://bot.example")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: real_client(transport=transport))


async def test_bot_business_forbidden_is_not_reported_as_key_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"ok": False, "code": "FORBIDDEN", "message": "custom_discount_amount is admin-only."}
    mock_bot_reply(monkeypatch, 403, body)
    assert await AcademyService().proxy("POST", "/api/football/subscriptions", json={}) == (403, body)


@pytest.mark.parametrize("status", [401, 403])
async def test_bot_auth_failure_still_502(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    mock_bot_reply(monkeypatch, status, {"ok": False, "code": "UNAUTHORIZED", "message": "Bad API key."})
    with pytest.raises(fastapi.HTTPException) as exc:
        await AcademyService().proxy("GET", "/api/football/subscriptions")
    assert exc.value.status_code == 502


async def test_manager_academy_users_excludes_archived(bot: FakeBot) -> None:
    users = [{"id": 1}, {"id": 2, "archived_at": "2026-12-26T10:00:00+05:00"}, {"id": 3, "archived_at": None}]
    bot.reply = (200, {"ok": True, "data": {"user_fields": ["name"], "users": users}})

    response = await list_academy_users(group_type=None, academy_service=bot)

    body = response.body
    assert b'"id":2' not in body and b'"id":1' in body and b'"id":3' in body
    assert b'"user_fields"' in body


async def test_student_parent_phone_is_forwarded_and_bot_verdict_kept(bot: FakeBot) -> None:
    # #14: only the bot knows the current parent_phone (first phone allowed, change -> 422), so pass it through.
    bot.reply = (422, {"ok": False, "code": "VALIDATION", "message": "x", "field": "parent_phone"})

    response = await call(bot, "PATCH", "/api/football/students/5", "fm", json={"parent_phone": "+77011234567"})

    assert (response.status_code, response.json()) == bot.reply
    assert bot.calls[0]["json"]["parent_phone"] == "+77011234567"
    assert bot.calls[0]["json"]["actor"] == {"email": "fm", "name": "Zarina"}
