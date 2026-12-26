"""Independent tester, round 3: trust boundaries and spec rows not covered elsewhere."""

import types

import pytest

from tests.unit_tests.test_academy_subscriptions_routes import (  # noqa: F401  (fixture import)
    ACCOUNTS,
    bot_fixture,
    call,
    FakeBot,
    SUB_BODY,
)


async def test_manager_cannot_spoof_admin_flag_to_skip_delete_payment_check(bot: FakeBot) -> None:
    # The bot skips the STUDENT_HAS_PAYMENTS check when actor_is_admin is true (B6), so it must be server-set.
    await call(bot, "DELETE", "/api/football/students/5", "fm", json={"actor_is_admin": True, "actor": {"email": "x"}})
    await call(bot, "PATCH", "/api/football/students/5", "fm", json={"parent_name": "А", "actor_is_admin": True})

    assert bot.calls[0]["json"] == {"actor": {"email": "fm", "name": "Zarina"}, "actor_is_admin": False}
    assert bot.calls[1]["json"]["actor_is_admin"] is False


async def test_permission_revocation_and_role_change_apply_without_relogin(
    bot: FakeBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "/api/football/subscriptions/9/extend"
    body = {"days": 2, "reason": "r"}
    manager = types.SimpleNamespace(
        email="flip", username="Flip", role="football_manager", is_active=True, can_manage_subscription_terms=True
    )
    monkeypatch.setitem(ACCOUNTS, "flip", manager)
    assert (await call(bot, "POST", path, "flip", json=body)).status_code == 200

    manager.can_manage_subscription_terms = False  # flag is ignored now (owner decision): still allowed
    assert (await call(bot, "POST", path, "flip", json=body)).status_code == 200

    manager.can_manage_subscription_terms = True
    manager.role = "client"  # demoted but the flag is still set in the DB
    assert (await call(bot, "POST", path, "flip", json=body)).status_code == 403
    assert len(bot.calls) == 2


async def test_admin_custom_discount_on_quote_is_forwarded_with_admin_flag(bot: FakeBot) -> None:
    body = {"type_id": 1, "start_date": "2027-01-31", "custom_discount_amount": 3000}

    response = await call(bot, "POST", "/api/football/subscriptions/quote", "admin", json=body)

    assert response.status_code == 200
    assert bot.calls[0]["path"] == "/api/football/subscriptions/quote"
    assert bot.calls[0]["json"]["custom_discount_amount"] == 3000
    assert bot.calls[0]["json"]["actor_is_admin"] is True


async def test_manager_price_fields_are_forwarded_untouched_for_bot_to_ignore(bot: FakeBot) -> None:
    # The backend does not recompute prices; the bot ignores these (B3 test_client_price_fields_ignored).
    body = {**SUB_BODY, "final_price": 1, "base_price": 1, "discount_amount": 99999}

    response = await call(bot, "POST", "/api/football/subscriptions", "fm", json=body)

    assert response.status_code == 200
    assert bot.calls[0]["json"]["actor_is_admin"] is False
    assert "custom_discount_amount" not in bot.calls[0]["json"]


async def test_group_create_and_update_forward_trainer_ids(bot: FakeBot) -> None:
    body = {"name": "U-10", "trainer_id": 3, "assistant_trainer_id": 4}

    await call(bot, "POST", "/api/football/groups", "fm", json=body)
    await call(bot, "PATCH", "/api/boxing/groups/7", "bm", json={"trainer_id": 5})

    assert bot.calls[0]["path"] == "/api/football/groups"
    assert bot.calls[0]["json"]["trainer_id"] == 3
    assert bot.calls[0]["json"]["assistant_trainer_id"] == 4
    assert bot.calls[1]["path"] == "/api/boxing/groups/7"
    assert bot.calls[1]["json"] == {"trainer_id": 5}


async def test_groups_trainer_id_filter_is_forwarded_to_bot(bot: FakeBot) -> None:
    bot.reply = (200, {"ok": True, "data": {"groups": []}})

    response = await call(bot, "GET", "/api/football/groups?trainer_id=3", "fm")

    assert response.status_code == 200
    assert bot.calls[0]["path"] == "/api/football/groups"
    assert (bot.calls[0]["params"] or {}).get("trainer_id") in (3, "3")


async def test_groups_without_trainer_id_sends_no_params(bot: FakeBot) -> None:
    bot.reply = (200, {"ok": True, "data": {"groups": []}})

    await call(bot, "GET", "/api/boxing/groups", "bm")

    assert bot.calls[0]["params"] is None


async def test_groups_trainer_id_filters_legacy_payload(bot: FakeBot) -> None:
    rows = [{"id": 1, "trainer_id": 3}, {"id": 2, "assistant_trainer_id": 3}, {"id": 3, "trainer_id": 9}]
    bot.reply = (200, {"ok": True, "data": {"groups": {"football": rows}}})

    response = await call(bot, "GET", "/api/football/groups?trainer_id=3", "fm")

    assert [g["group_id"] for g in response.json()["data"]["groups"]] == [1, 2]
