import os
import typing

import fastapi
import httpx

from src.config.manager import settings
from src.models.db.account import Account
from src.models.enums.role import Role

ADMIN_ROLES = {Role.ADMIN.value, Role.SUPER_ADMIN.value}


def actor_from(account: Account | None) -> dict[str, str]:
    if account is None:
        return {"email": "service", "name": "API key"}
    return {"email": account.email, "name": account.username}


def with_actor(body: dict[str, typing.Any], account: Account | None) -> dict[str, typing.Any]:
    """Copy of `body` with server-side `actor`/`actor_is_admin`; client-sent values are dropped."""
    out = {k: v for k, v in body.items() if k not in ("actor", "actor_is_admin")}
    out["actor"] = actor_from(account)
    out["actor_is_admin"] = account is not None and account.role in ADMIN_ROLES
    return out


def _is_business_forbidden(response: httpx.Response) -> bool:
    """A bot 403 `{code: FORBIDDEN}` is a business rule for the client, not a backend/bot key mismatch."""
    if response.status_code != fastapi.status.HTTP_403_FORBIDDEN:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("code") == "FORBIDDEN"


class AcademyService:
    def _overrides(self, method_name: str) -> bool:
        return getattr(type(self), method_name) is not getattr(AcademyService, method_name)

    async def _send(self, method: str, path: str, **kwargs: typing.Any) -> httpx.Response:
        base_url = settings.BOT_URL
        if not base_url:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
                detail="BOT_URL is not configured.",
            )

        url = base_url.rstrip("/") + path
        headers = {
            "Accept": "application/json",
            "X-API-Key": os.getenv("MANAGER_API_KEY") or settings.MANAGER_API_KEY or "",
        }

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                response = await client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                raise fastapi.HTTPException(
                    status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
                    detail="Failed to reach the bot service.",
                ) from exc

        if response.status_code in (
            fastapi.status.HTTP_401_UNAUTHORIZED,
            fastapi.status.HTTP_403_FORBIDDEN,
        ) and not _is_business_forbidden(response):
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
                detail="Bot service authentication failed. Check MANAGER_API_KEY between backend and bot.",
            )
        return response

    async def _request(
        self,
        method: str,
        path: str,
        json: typing.Any | None = None,
        params: dict[str, typing.Any] | None = None,
    ) -> tuple[int, typing.Any]:
        response = await self._send(method, path, json=json, params=params)
        if not response.content:
            return response.status_code, None
        try:
            payload = response.json()
        except ValueError as exc:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
                detail="Bot service returned a non-JSON response.",
            ) from exc
        return response.status_code, payload

    async def proxy(
        self,
        method: str,
        path: str,
        *,
        json: typing.Any | None = None,
        params: dict[str, typing.Any] | None = None,
    ) -> tuple[int, typing.Any]:
        return await self._request(method, path, json=json, params=params)

    async def proxy_bytes(self, path: str) -> tuple[int, bytes, dict[str, str]]:
        response = await self._send("GET", path)
        passed = {k: v for k, v in response.headers.items() if k in ("content-type", "content-disposition")}
        return response.status_code, response.content, passed

    async def list_groups(self) -> tuple[int, typing.Any]:
        return await self._request("GET", "/api/manager/academy_groups")

    async def create_group(self, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request("POST", "/api/manager/academy_groups", json=payload)

    async def list_academy_users(self, group_type: str | None = None) -> tuple[int, typing.Any]:
        params = {"group_type": group_type} if group_type is not None else None
        return await self._request("GET", "/api/manager/academy_users", params=params)

    async def create_academy_user(self, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request("POST", "/api/manager/academy_users", json=payload)

    async def update_academy_user(self, user_id: int, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request("PATCH", f"/api/manager/academy_users/{user_id}", json=payload)

    async def assign_academy_user(self, user_id: int, group_id: int) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/manager/academy_users/{user_id}/assignment",
            json={"group_id": group_id},
        )

    async def deassign_academy_user(
        self,
        user_id: int,
        group_type: str | None = None,
    ) -> tuple[int, typing.Any]:
        params = {"group_type": group_type} if group_type is not None else None
        return await self._request("DELETE", f"/api/manager/academy_users/{user_id}/assignment", params=params)

    async def list_sport_groups(self, sport: str, trainer_id: int | None = None) -> tuple[int, typing.Any]:
        if self._overrides("list_groups"):
            return await self.list_groups()
        params = {"trainer_id": trainer_id} if trainer_id is not None else None
        return await self._request("GET", f"/api/{sport}/groups", params=params)

    async def create_sport_group(self, sport: str, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request("POST", f"/api/{sport}/groups", json=payload)

    async def update_sport_group(
        self,
        sport: str,
        group_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request("PATCH", f"/api/{sport}/groups/{group_id}", json=payload)

    async def delete_sport_group(self, sport: str, group_id: int) -> tuple[int, typing.Any]:
        return await self._request("DELETE", f"/api/{sport}/groups/{group_id}")

    async def assign_sport_student_to_group(
        self,
        sport: str,
        group_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request("POST", f"/api/{sport}/groups/{group_id}/students", json=payload)

    async def create_sport_student(self, sport: str, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request("POST", f"/api/{sport}/students", json=payload)

    async def update_sport_student(
        self,
        sport: str,
        student_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request("PATCH", f"/api/{sport}/students/{student_id}", json=payload)

    async def assign_sport_student(
        self,
        sport: str,
        student_id: int,
        group_id: int,
    ) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/{sport}/students/{student_id}/assignment",
            json={"group_id": group_id},
        )

    async def deassign_sport_student(self, sport: str, student_id: int) -> tuple[int, typing.Any]:
        return await self._request("DELETE", f"/api/{sport}/students/{student_id}/assignment")

    async def list_sport_trials(
        self,
        sport: str,
        subscribed: bool | None = None,
    ) -> tuple[int, typing.Any]:
        if self._overrides("list_groups") and self._overrides("get_group_trials"):
            return await self.list_groups()
        params = {"subscribed": subscribed} if subscribed is not None else None
        return await self._request("GET", f"/api/{sport}/trials", params=params)

    async def list_sport_students(
        self,
        sport: str,
        subscribed: bool | None = None,
        archived: bool = False,
    ) -> tuple[int, typing.Any]:
        if self._overrides("list_groups") and self._overrides("get_group_trials"):
            return await self.list_groups()
        params: dict[str, typing.Any] = {"archived": archived}
        if subscribed is not None:
            params["subscribed"] = subscribed
        return await self._request("GET", f"/api/{sport}/students", params=params)

    async def set_sport_trial_attended(
        self,
        sport: str,
        trial_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        if self._overrides("set_trial_attended"):
            if "attended" in payload:
                return await self.set_trial_attended(trial_id=trial_id, attended=payload["attended"])
            if payload.get("attendance_state") in {"attended", "missed"}:
                return await self.set_trial_attended(
                    trial_id=trial_id,
                    attended=payload["attendance_state"] == "attended",
                )
        return await self._request(
            "PATCH",
            f"/api/{sport}/trials/{trial_id}/attended",
            json=payload,
        )

    async def set_sport_trial_subscribed(
        self,
        sport: str,
        trial_id: int,
        subscribed: bool,
    ) -> tuple[int, typing.Any]:
        if self._overrides("set_trial_subscribed"):
            return await self.set_trial_subscribed(trial_id=trial_id, subscribed=subscribed)
        return await self._request(
            "PATCH",
            f"/api/{sport}/trials/{trial_id}/subscribed",
            json={"subscribed": subscribed},
        )

    async def set_sport_student_subscribed(
        self,
        sport: str,
        student_id: int,
        subscribed: bool,
    ) -> tuple[int, typing.Any]:
        if self._overrides("set_student_subscribed"):
            return await self.set_student_subscribed(student_id=student_id, subscribed=subscribed)
        return await self._request(
            "PATCH",
            f"/api/{sport}/students/{student_id}/subscribed",
            json={"subscribed": subscribed},
        )

    async def list_sport_payments(self, sport: str) -> tuple[int, typing.Any]:
        return await self._request("GET", f"/api/{sport}/payments")

    async def set_sport_payment_confirmed(
        self,
        sport: str,
        payment_id: int,
        confirmed: bool,
    ) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/{sport}/payments/{payment_id}/confirmed",
            json={"confirmed": confirmed},
        )

    async def update_sport_payment(
        self,
        sport: str,
        payment_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/{sport}/payments/{payment_id}",
            json=payload,
        )

    async def get_sport_bot_content(self, sport: str) -> tuple[int, typing.Any]:
        return await self._request("GET", f"/api/{sport}/bot-content")

    async def save_sport_bot_content(
        self,
        sport: str,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request("PUT", f"/api/{sport}/bot-content", json=payload)

    async def get_group_trials(self, group_id: int) -> tuple[int, typing.Any]:
        return await self._request("GET", f"/api/manager/academy_groups/{group_id}/trials")

    async def update_group(self, group_id: int, payload: dict[str, typing.Any]) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/manager/academy_groups/{group_id}",
            json=payload,
        )

    async def delete_group(self, group_id: int) -> tuple[int, typing.Any]:
        return await self._request("DELETE", f"/api/manager/academy_groups/{group_id}")

    async def assign_student_to_group(
        self,
        group_id: int,
        payload: dict[str, typing.Any],
    ) -> tuple[int, typing.Any]:
        return await self._request(
            "POST",
            f"/api/manager/academy_groups/{group_id}/students",
            json=payload,
        )

    async def set_trial_attended(self, trial_id: int, attended: bool) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/manager/academy_trials/{trial_id}/attended",
            json={"attended": attended},
        )

    async def set_trial_subscribed(self, trial_id: int, subscribed: bool) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/manager/academy_trials/{trial_id}/subscribed",
            json={"subscribed": subscribed},
        )

    async def set_student_subscribed(self, student_id: int, subscribed: bool) -> tuple[int, typing.Any]:
        return await self._request(
            "PATCH",
            f"/api/manager/academy_users/{student_id}/subscribed",
            json={"subscribed": subscribed},
        )

    def extract_group_rows(self, payload: typing.Any, group_type: str | None = None) -> list[dict[str, typing.Any]]:
        if not isinstance(payload, dict):
            return []

        groups_by_type = payload.get("data", {}).get("groups", {})
        if not isinstance(groups_by_type, dict):
            return []

        rows: list[dict[str, typing.Any]] = []
        for current_type, group_rows in groups_by_type.items():
            if group_type is not None and current_type != group_type:
                continue
            if isinstance(group_rows, list):
                rows.extend(row for row in group_rows if isinstance(row, dict))
        return rows

    def normalize_group(
        self,
        row: dict[str, typing.Any],
        group_type: str = "boxing",
    ) -> dict[str, typing.Any]:
        group_id = row.get("group_id") or row.get("id")
        training_day = row.get("training_day_label") or row.get("training_day")
        return {
            "id": str(group_id) if group_id is not None else "",
            "group_id": group_id,
            "group_type": row.get("group_type") or group_type,
            "group_name": row.get("group_name") or "",
            "max_cap": row.get("max_cap"),
            "curr_cap": row.get("curr_cap"),
            "training_day": str(training_day) if training_day is not None else "",
            "training_day_value": row.get("training_day"),
            "training_day_label": row.get("training_day_label") or "",
            "start_time": row.get("start_time") or "",
            "end_time": row.get("end_time") or "",
            "age_min": row.get("age_min"),
            "age_max": row.get("age_max"),
            "shift": row.get("shift"),
            "is_active": row.get("is_active"),
        }

    def normalize_trial(
        self,
        trial: dict[str, typing.Any],
        groups_by_id: dict[int, dict[str, typing.Any]],
    ) -> dict[str, typing.Any]:
        raw_group_id = trial.get("group_id")
        group_id = int(raw_group_id) if raw_group_id is not None else None
        group = groups_by_id.get(group_id) if group_id is not None else None
        user = trial.get("user") if isinstance(trial.get("user"), dict) else None

        return {
            "id": str(trial.get("trial_id") or trial.get("id") or ""),
            "trial_id": trial.get("trial_id") or trial.get("id"),
            "group_id": str(raw_group_id) if raw_group_id is not None else "",
            "assigned_group_id": str(raw_group_id) if raw_group_id is not None else None,
            "assigned_group_name": group.get("group_name") if group else None,
            "child_name": trial.get("child_name") or "",
            "child_age": trial.get("child_age"),
            "birthdate": user.get("birthdate") if user else "",
            "language": trial.get("language") or "",
            "phone": trial.get("phone") or "",
            "trial_day": trial.get("trial_day") or "",
            "start_time": trial.get("start_time") or "",
            "end_time": trial.get("end_time") or "",
            "state": trial.get("state") or "",
            "state_label": trial.get("state_label") or "",
            "notes": trial.get("notes") or "",
            "attended": bool(trial.get("attended")),
            "attendance_state": trial.get("attendance_state") or ("attended" if trial.get("attended") else "pending"),
            "child_birth_year": trial.get("child_birth_year"),
            "shift": trial.get("shift"),
            "school_time": trial.get("school_time"),
            "created_at": trial.get("created_at"),
            "subscribed": bool(trial.get("subscribed")),
            "user": user,
        }

    def normalize_student(
        self,
        user: dict[str, typing.Any],
        group: dict[str, typing.Any] | None,
        subscribed: bool,
    ) -> dict[str, typing.Any]:
        group_id = user.get("assigned_group_id")
        return {
            "id": str(user.get("id") or ""),
            "name": user.get("name") or user.get("child_name") or "",
            "age": user.get("age"),
            "birthdate": user.get("birthdate") or "",
            "parent_phone": user.get("parent_phone") or "",
            "total_trials": user.get("total_trials") or 0,
            "assigned_group": group.get("group_name") if group else "",
            "assigned_group_id": str(group_id) if group_id is not None else None,
            "assigned_group_name": group.get("group_name") if group else None,
            "subscribed": subscribed,
            "parent_name": user.get("parent_name"),
            "child_birth_date": user.get("child_birth_date"),
            "archived_at": user.get("archived_at"),
            "current_subscription": user.get("current_subscription"),
        }
