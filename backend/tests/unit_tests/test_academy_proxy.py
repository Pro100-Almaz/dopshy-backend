import types
import typing

import httpx
import pytest

from src.config.manager import settings
from src.services.academy import AcademyService, with_actor


def mock_bot(monkeypatch: pytest.MonkeyPatch, handler: typing.Callable[[httpx.Request], httpx.Response]) -> None:
    async_client = httpx.AsyncClient
    monkeypatch.setattr(settings, "BOT_URL", "https://bot.example")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: async_client(transport=httpx.MockTransport(handler)))


def test_with_actor_overrides_client_supplied_actor() -> None:
    manager = types.SimpleNamespace(email="m@example.com", username="Zarina", role="football_manager")
    admin = types.SimpleNamespace(email="a@example.com", username="Boss", role="admin")
    body = {"text": "hi", "actor": {"email": "evil", "name": "evil"}, "actor_is_admin": True}

    out = with_actor(body, manager)  # type: ignore[arg-type]

    assert out == {"text": "hi", "actor": {"email": "m@example.com", "name": "Zarina"}, "actor_is_admin": False}
    assert body["actor"] == {"email": "evil", "name": "evil"}  # input not mutated
    assert with_actor({}, admin)["actor_is_admin"] is True  # type: ignore[arg-type]
    assert with_actor({"actor_is_admin": True}, None) == {
        "actor": {"email": "service", "name": "API key"},
        "actor_is_admin": False,
    }


async def test_proxy_bytes_passes_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://bot.example/api/football/comments/7/attachment"
        return httpx.Response(
            200,
            content=b"\xff\xd8\xffJPEG",
            headers={
                "Content-Type": "image/jpeg",
                "Content-Disposition": 'inline; filename="a.jpg"',
                "X-Other": "dropped",
            },
        )

    mock_bot(monkeypatch, handler)

    status, content, headers = await AcademyService().proxy_bytes("/api/football/comments/7/attachment")

    assert status == 200
    assert content == b"\xff\xd8\xffJPEG"
    assert headers == {"content-type": "image/jpeg", "content-disposition": 'inline; filename="a.jpg"'}


async def test_proxy_returns_none_payload_for_empty_body(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_bot(monkeypatch, lambda request: httpx.Response(204))

    assert await AcademyService().proxy("DELETE", "/api/football/students/1", json={}) == (204, None)
