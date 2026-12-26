"""Independent tester, round 4: remaining trust-boundary and pass-through cases."""

import typing

import httpx
import pytest

from src.models.enums.role import Role
from src.services.academy import AcademyService
from src.utilities.exceptions.database import EntityDoesNotExist
from tests.unit_tests.test_academy_subscriptions_routes import (  # noqa: F401  (fixture import)
    bot_fixture,
    call,
    FakeBot,
    SUB_BODY,
)
from tests.unit_tests.test_account_permissions import build_app, call as account_call, FakeAccountRepo, make_account


@pytest.mark.parametrize("path", ["/api/football/subscriptions", "/api/football/subscriptions/quote"])
async def test_api_key_custom_discount_forbidden(bot: FakeBot, path: str) -> None:
    # The service key is not an admin: it must not unlock a manual price either.
    response = await call(bot, "POST", path, "key", json={**SUB_BODY, "custom_discount_amount": 1})

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert bot.calls == []


async def test_attachment_through_real_proxy_bytes(bot: FakeBot, monkeypatch: pytest.MonkeyPatch) -> None:
    disposition = "inline; filename=spravka.pdf; filename*=UTF-8''%D1%81%D0%BF%D1%80%D0%B0%D0%B2%D0%BA%D0%B0.pdf"

    async def send(method: str, path: str, **_: typing.Any) -> httpx.Response:
        if path.endswith("/7/attachment"):
            return httpx.Response(
                200,
                content=b"%PDF-1.7",
                headers={"Content-Type": "application/pdf", "Content-Disposition": disposition, "Set-Cookie": "s=1"},
            )
        return httpx.Response(404, content=b"<html>not found</html>", headers={"Content-Type": "text/html"})

    monkeypatch.setattr(bot, "_send", send)
    monkeypatch.setattr(bot, "proxy_bytes", AcademyService.proxy_bytes.__get__(bot))  # real header filter

    ok = await call(bot, "GET", "/api/football/comments/7/attachment", "fm")
    missing = await call(bot, "GET", "/api/football/comments/8/attachment", "fm")

    assert ok.status_code == 200
    assert ok.content == b"%PDF-1.7"
    assert ok.headers["content-type"] == "application/pdf"
    assert ok.headers["content-disposition"] == disposition
    assert "set-cookie" not in ok.headers
    assert missing.status_code == 404  # non-JSON bot error keeps its status, no 500


@pytest.mark.parametrize(("query", "expected"), [("archived=1", True), ("archived=false", False), ("", False)])
async def test_students_archived_flag_parsing(bot: FakeBot, query: str, expected: bool) -> None:
    bot.reply = (200, {"ok": True, "data": {"students": []}})
    assert (await call(bot, "GET", f"/api/football/students?{query}", "fm")).status_code == 200
    assert bot.calls[0]["params"]["archived"] is expected


@pytest.mark.parametrize("path", ["/api/football/students?archived=maybe", "/api/boxing/groups?trainer_id=abc"])
async def test_bad_query_values_rejected_before_bot(bot: FakeBot, path: str) -> None:
    who = "bm" if "boxing" in path else "fm"
    assert (await call(bot, "GET", path, who)).status_code == 422
    assert bot.calls == []


async def test_client_phone_with_spaces_and_parens_is_one_quoted_segment(bot: FakeBot) -> None:
    await call(bot, "PATCH", "/api/boxing/clients/8 (701) 123-45-67", "bm", json={"new_phone": "+77011234567"})

    assert bot.calls[0]["path"] == "/api/boxing/clients/8%20%28701%29%20123-45-67"
    assert bot.calls[0]["json"]["new_phone"] == "+77011234567"


async def test_super_admin_toggles_permission() -> None:
    root = make_account(Role.SUPER_ADMIN, account_id=1)
    manager = make_account(Role.BOXING_MANAGER, account_id=2)
    app = build_app(FakeAccountRepo([root, manager]), current=root)

    response = await account_call(
        app, "PATCH", "/accounts/2/permissions", json={"can_manage_subscription_terms": True}
    )

    assert response.status_code == 200
    assert manager.can_manage_subscription_terms is True


async def test_permission_toggle_unknown_account_404() -> None:
    class Repo(FakeAccountRepo):
        async def read_account_by_id(self, id: int) -> typing.Any:
            raise EntityDoesNotExist(f"Account with id `{id}` does not exist!")

    admin = make_account(Role.ADMIN, account_id=1)
    app = build_app(Repo([admin]), current=admin)

    response = await account_call(
        app, "PATCH", "/accounts/999/permissions", json={"can_manage_subscription_terms": True}
    )

    assert response.status_code == 404


async def test_me_without_token_rejected() -> None:
    app = build_app(FakeAccountRepo([make_account(Role.FOOTBALL_MANAGER)]))
    assert (await account_call(app, "GET", "/accounts/me")).status_code in (401, 403)


def test_account_permission_column_defaults_false() -> None:
    account = make_account(Role.FOOTBALL_MANAGER)
    column = type(account).__table__.c.can_manage_subscription_terms
    assert column.nullable is False
    assert column.server_default is not None or column.default is not None
