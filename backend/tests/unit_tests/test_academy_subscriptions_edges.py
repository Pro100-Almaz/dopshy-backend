"""Tester edge cases for the academy subscription proxy: trust boundaries, pass-through and registration."""

import types
import typing

import httpx
import pytest

from src.config.manager import settings
from src.main import backend_app
from src.services.academy import AcademyService
from tests.unit_tests.test_academy_subscriptions_routes import (  # noqa: F401  (fixture import)
    ACCOUNTS,
    bot_fixture,
    call,
    FakeBot,
    SUB_BODY,
)


@pytest.fixture(name="sa_bot")
def sa_bot_fixture(bot: FakeBot, monkeypatch: pytest.MonkeyPatch) -> FakeBot:
    monkeypatch.setitem(
        ACCOUNTS,
        "sa",
        types.SimpleNamespace(
            email="sa", username="Root", role="super_admin", is_active=True, can_manage_subscription_terms=False
        ),
    )
    monkeypatch.setitem(
        ACCOUNTS,
        "fm_off",
        types.SimpleNamespace(
            email="fm_off",
            username="Off",
            role="football_manager",
            is_active=False,
            can_manage_subscription_terms=True,
        ),
    )
    return bot


async def test_super_admin_passes_admin_and_terms_rows(sa_bot: FakeBot) -> None:
    for path in (
        "/api/football/subscriptions/9/confirm-payment",
        "/api/football/subscriptions/9/cancel",
        "/api/boxing/subscriptions/9/extend",
        "/api/boxing/subscriptions/9/freeze",
        "/api/boxing/trainers",
    ):
        assert (await call(sa_bot, "POST", path, "sa", json={"reason": "r", "days": 1})).status_code == 200, path
    assert all(c["json"]["actor_is_admin"] is True for c in sa_bot.calls)
    assert sa_bot.calls[0]["json"]["actor"] == {"email": "sa", "name": "Root"}


async def test_inactive_manager_with_permission_rejected(sa_bot: FakeBot) -> None:
    response = await call(sa_bot, "POST", "/api/football/subscriptions/9/extend", "fm_off", json={"days": 1})
    assert response.status_code == 403
    assert sa_bot.calls == []


@pytest.mark.parametrize("amount", [0, "5000", -1])
async def test_manager_any_custom_discount_value_forbidden(bot: FakeBot, amount: typing.Any) -> None:
    body = {**SUB_BODY, "custom_discount_amount": amount}
    for path in ("/api/football/subscriptions", "/api/football/subscriptions/quote"):
        for who in ("fm", "fm_terms", "key"):
            response = await call(bot, "POST", path, who, json=body)
            assert response.status_code == 403, (path, who)
            assert response.json()["code"] == "FORBIDDEN"
    assert bot.calls == []


async def test_manager_spoofing_admin_flag_cannot_unlock_custom_discount(bot: FakeBot) -> None:
    body = {**SUB_BODY, "custom_discount_amount": 1000, "actor_is_admin": True, "actor": {"email": "admin"}}
    assert (await call(bot, "POST", "/api/football/subscriptions", "fm", json=body)).status_code == 403
    # quote with a spoofed flag reaches the bot with the server-side flag only
    await call(bot, "POST", "/api/football/subscriptions/quote", "fm", json={"type_id": 1, "actor_is_admin": True})
    assert bot.calls[0]["json"]["actor_is_admin"] is False
    assert bot.calls[0]["json"]["actor"] == {"email": "fm", "name": "Zarina"}


async def test_api_key_rejected_on_admin_rows_but_allowed_on_base_rows(bot: FakeBot) -> None:
    for path in ("/api/football/trainers", "/api/football/subscriptions/1/cancel"):
        assert (await call(bot, "POST", path, "key", json={})).status_code in (401, 403)
    assert bot.calls == []
    assert (await call(bot, "POST", "/api/football/students/5/restore", "key")).status_code == 200
    assert (await call(bot, "GET", "/api/football/subscriptions?status=pending_payment", "key")).status_code == 200
    assert bot.calls[1]["params"] == {"status": "pending_payment"}


async def test_unauthenticated_and_cross_sport_rejected_on_every_row(bot: FakeBot) -> None:
    rows = [
        ("GET", "/api/boxing/subscription-types"),
        ("POST", "/api/boxing/subscriptions/quote"),
        ("GET", "/api/boxing/students/1/subscriptions"),
        ("POST", "/api/boxing/trials/1/student"),
        ("POST", "/api/boxing/students/1/archive"),
        ("DELETE", "/api/boxing/students/1"),
        ("GET", "/api/boxing/students/1/comments"),
        ("POST", "/api/boxing/students/1/comments"),
        ("GET", "/api/boxing/comments/1/attachment"),
        ("PATCH", "/api/boxing/clients/87011234567"),
    ]
    for method, path in rows:
        assert (await call(bot, method, path, None)).status_code in (401, 403), path
        assert (await call(bot, method, path, "fm_terms")).status_code == 403, path
    assert bot.calls == []


@pytest.mark.parametrize(
    "reply",
    [
        (422, {"ok": False, "code": "VALIDATION", "message": "reason is required"}),
        (422, {"ok": False, "code": "VALIDATION", "message": "days must be 1..90"}),
        (409, {"ok": False, "code": "SUBSCRIPTION_OVERLAP", "message": "overlap"}),
        (404, {"ok": False, "code": "NOT_FOUND", "message": "nope"}),
    ],
)
async def test_bot_errors_pass_through_unchanged(bot: FakeBot, reply: tuple[int, typing.Any]) -> None:
    bot.reply = reply
    response = await call(bot, "POST", "/api/football/subscriptions/9/extend", "admin", json={"days": 91})
    assert (response.status_code, response.json()) == reply


async def test_delete_with_payments_and_phone_taken_pass_through(bot: FakeBot) -> None:
    bot.reply = (409, {"ok": False, "code": "STUDENT_HAS_PAYMENTS", "message": "x"})
    response = await call(bot, "DELETE", "/api/football/students/5", "fm")
    assert response.status_code == 409
    assert response.json()["code"] == "STUDENT_HAS_PAYMENTS"
    assert bot.calls[0]["json"]["actor_is_admin"] is False

    bot.reply = (409, {"ok": False, "code": "PHONE_TAKEN", "message": "x"})
    response = await call(bot, "PATCH", "/api/football/clients/87011234567", "fm", json={"new_phone": "+77011234567"})
    assert response.json()["code"] == "PHONE_TAKEN"
    assert bot.calls[1]["path"] == "/api/football/clients/87011234567"
    assert bot.calls[1]["json"]["new_phone"] == "+77011234567"


@pytest.mark.parametrize("raw", [b"[1, 2]", b"not json", b'"str"'])
async def test_non_object_body_is_422_and_bot_not_called(bot: FakeBot, raw: bytes) -> None:
    response = await call(bot, "POST", "/api/football/subscriptions", "admin", content=raw)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION"
    assert bot.calls == []


async def test_non_integer_ids_do_not_reach_bot(bot: FakeBot) -> None:
    for path in ("/api/football/subscriptions/abc/extend", "/api/football/subscriptions/1%2F..%2F2/cancel"):
        assert (await call(bot, "POST", path, "admin", json={})).status_code in (404, 422)
    assert bot.calls == []


async def test_attachment_error_json_passes_through(bot: FakeBot, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(path: str) -> tuple[int, bytes, dict[str, str]]:
        return 404, b'{"ok": false, "code": "NOT_FOUND", "message": "no file"}', {"content-type": "application/json"}

    monkeypatch.setattr(bot, "proxy_bytes", missing)
    response = await call(bot, "GET", "/api/football/comments/7/attachment", "fm")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


async def test_students_list_legacy_bot_without_archived_at_keeps_rows(bot: FakeBot) -> None:
    bot.reply = (200, {"ok": True, "data": {"students": [{"id": 1}, {"id": 2, "archived_at": ""}]}})
    rows = (await call(bot, "GET", "/api/boxing/students?subscribed=true", "bm")).json()["data"]["students"]
    assert [r["id"] for r in rows] == [1, 2]
    assert bot.calls[0]["params"] == {"archived": False, "subscribed": True}


def mock_bot(monkeypatch: pytest.MonkeyPatch, seen: list[httpx.Request]) -> None:
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "data": {"students": []}})

    monkeypatch.setattr(settings, "BOT_URL", "https://bot.example")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(handler)))


async def test_real_http_encoding_of_archived_flag_and_plus_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    mock_bot(monkeypatch, seen)
    service = AcademyService()

    await service.list_sport_students("football", archived=True)
    await service.proxy("PATCH", "/api/football/clients/%2B77011234567", json={"actor": {}})

    assert seen[0].url.params["archived"] == "true"  # bot's _flag accepts "true"
    assert seen[1].url.raw_path == b"/api/football/clients/%2B77011234567"


def test_every_spec_row_registered_for_both_sports() -> None:
    paths = backend_app.openapi()["paths"]
    registered = {(m.upper(), path) for path, ops in paths.items() for m in ops}
    rows = [
        ("GET", "/subscription-types"),
        ("POST", "/subscription-types"),
        ("PATCH", "/subscription-types/{id}"),
        ("GET", "/discount-types"),
        ("POST", "/discount-types"),
        ("PATCH", "/discount-types/{id}"),
        ("GET", "/trainers"),
        ("POST", "/trainers"),
        ("PATCH", "/trainers/{id}"),
        ("POST", "/subscriptions/quote"),
        ("POST", "/subscriptions"),
        ("GET", "/subscriptions"),
        ("GET", "/students/{id}/subscriptions"),
        ("POST", "/trials/{id}/student"),
        ("POST", "/subscriptions/{id}/confirm-payment"),
        ("POST", "/subscriptions/{id}/cancel"),
        ("POST", "/subscriptions/{id}/extend"),
        ("POST", "/subscriptions/{id}/freeze"),
        ("POST", "/subscriptions/{id}/unfreeze"),
        ("POST", "/students/{id}/archive"),
        ("POST", "/students/{id}/restore"),
        ("DELETE", "/students/{id}"),
        ("GET", "/students/{id}/comments"),
        ("POST", "/students/{id}/comments"),
        ("GET", "/comments/{id}/attachment"),
        ("PATCH", "/clients/{phone}"),
        ("GET", "/students"),
    ]
    for sport in ("football", "boxing"):
        for method, path in rows:
            assert (method, f"/api/{sport}{path}") in registered, (method, sport, path)
    assert ("GET", "/api/accounts/me") in registered
    assert ("PATCH", "/api/accounts/{id}/permissions") in registered
