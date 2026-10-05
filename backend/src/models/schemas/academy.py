import typing

import pydantic


class TrialOut(pydantic.BaseModel):
    id: str
    trial_id: int | str | None
    group_id: str
    assigned_group_id: str | None
    assigned_group_name: str | None
    child_name: str
    child_age: int | None
    child_birth_year: int | None
    birthdate: str | None
    language: str
    phone: str
    trial_day: str
    start_time: str
    end_time: str
    state: str
    state_label: str
    notes: str
    attended: bool
    attendance_state: typing.Literal["pending", "attended", "missed"]
    shift: str | None
    school_time: str | None
    created_at: str | None
    subscribed: bool
    user: dict[str, typing.Any] | None


class TrialListData(pydantic.BaseModel):
    trials: list[TrialOut]


class TrialListResponse(pydantic.BaseModel):
    ok: bool
    data: TrialListData
