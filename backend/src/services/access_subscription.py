"""Turnstile access follows the subscription status kept by the bot service.

A person is linked to the bot's students by normalized parent phone + child name, so one person enrolled in
several sports is one identity: they pass while any of those subscriptions is active.
"""

import typing

import fastapi
import loguru

from src.services.academy import AcademyService
from src.utilities.phone import normalize_kz_phone

SPORTS = ("football", "boxing")

RefKey = tuple[str, str]


def name_key(name: str) -> str:
    """Case-, whitespace- and ё/е-insensitive form of a child's name."""
    return " ".join(name.casefold().replace("ё", "е").split())[:128]


def ref_key(phone: str, name: str) -> RefKey:
    return normalize_kz_phone(phone), name_key(name)


def _students(payload: typing.Any) -> list[dict[str, typing.Any]]:
    """Bot reply: {"ok": true, "data": {"students": [...]}}."""
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raise ValueError("bot reply is not ok")
    data = payload.get("data")
    students = data.get("students") if isinstance(data, dict) else None
    if not isinstance(students, list):
        raise ValueError("bot reply has no students list")
    return [s for s in students if isinstance(s, dict)]


async def fetch_subscribed_keys(academy: AcademyService) -> set[RefKey] | None:
    """Keys of every student with an active subscription in any sport, or None if any sport could not be read.

    None means "unknown": callers must then change nothing, so a bot outage never blocks everyone.
    """
    keys: set[RefKey] = set()
    for sport in SPORTS:
        try:
            status_code, payload = await academy.list_sport_students(sport, subscribed=True)
            if status_code != 200:
                raise ValueError(f"HTTP {status_code}")
            students = _students(payload)
        except (fastapi.HTTPException, ValueError) as exc:
            detail = exc.detail if isinstance(exc, fastapi.HTTPException) else exc
            loguru.logger.warning(f"Access: could not read {sport} subscriptions from the bot: {detail}")
            return None
        for student in students:
            phone, name = student.get("parent_phone"), student.get("child_name") or student.get("name")
            if student.get("subscribed") is True and isinstance(phone, str) and isinstance(name, str) and phone:
                keys.add(ref_key(phone, name))
    return keys
