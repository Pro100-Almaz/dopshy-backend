import datetime
import typing

import pydantic

Direction = typing.Literal["IN", "OUT"]
Protocol = typing.Literal["access_push", "ta_push"]
PersonType = typing.Literal["student", "guest", "staff"]


class _Out(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(from_attributes=True)


class DeviceIn(pydantic.BaseModel):
    sn: str = pydantic.Field(min_length=1, max_length=64)
    name: str = pydantic.Field(min_length=1, max_length=128)
    direction: Direction
    protocol: Protocol
    firmware: str | None = pydantic.Field(default=None, max_length=64)


class DeviceUpdate(pydantic.BaseModel):
    name: str | None = pydantic.Field(default=None, min_length=1, max_length=128)
    direction: Direction | None = None
    protocol: Protocol | None = None
    firmware: str | None = pydantic.Field(default=None, max_length=64)
    is_active: bool | None = None


class DeviceOut(_Out):
    id: int
    sn: str
    name: str
    direction: str
    protocol: str
    firmware: str | None
    last_seen_at: datetime.datetime | None
    is_active: bool
    online: bool = False
    pending_commands: int = 0
    failed_commands: int = 0


class PersonIn(pydantic.BaseModel):
    person_type: PersonType
    name: str = pydantic.Field(min_length=1, max_length=128)
    pin: int | None = pydantic.Field(default=None, ge=1, le=899_999_999)  # students/staff only; guests auto-allocated
    platform_ref_id: int | None = None
    valid_from: datetime.datetime | None = None
    valid_to: datetime.datetime | None = None
    consent_at: datetime.datetime | None = None
    # Link to the bot's students: access then follows their subscription (any sport). ref_name defaults to name.
    ref_phone: str | None = pydantic.Field(default=None, min_length=10, max_length=20)
    ref_name: str | None = pydantic.Field(default=None, min_length=1, max_length=128)


class PersonUpdate(pydantic.BaseModel):
    name: str | None = pydantic.Field(default=None, min_length=1, max_length=128)
    valid_from: datetime.datetime | None = None
    valid_to: datetime.datetime | None = None
    consent_at: datetime.datetime | None = None


class PhotoIn(pydantic.BaseModel):
    photo_base64: str = pydantic.Field(repr=False)  # never log or echo this


class SyncOut(_Out):
    device_id: int
    user_synced: bool
    face_synced: bool
    last_error: str | None


class PersonOut(_Out):
    id: int
    pin: int
    person_type: str
    platform_ref_id: int | None
    name: str
    card_no: int | None  # guest QR content: encode this number as the QR code
    valid_from: datetime.datetime | None
    valid_to: datetime.datetime | None
    has_photo: bool = False
    consent_at: datetime.datetime | None
    status: str
    ref_phone: str | None = None
    subscription_blocked: bool = False
    sync: list[SyncOut] = []


class EventOut(_Out):
    id: int
    device_id: int
    person_id: int | None
    pin: int
    event_time: datetime.datetime
    direction: str
    verify_type: int | None
    event_code: int
    granted: bool
    deny_reason: str | None = None  # subscription_blocked | expired | revoked | not_recognized | qr_invalid | ...
    person_name: str | None = None


class PresenceOut(pydantic.BaseModel):
    person_id: int
    pin: int
    name: str
    person_type: str
    state: str
    updated_at: datetime.datetime


class DailyEntryOut(pydantic.BaseModel):
    person_id: int
    pin: int
    name: str
    first_in: datetime.datetime | None
    last_out: datetime.datetime | None
    inside: bool


class AbsenteeOut(pydantic.BaseModel):
    person_id: int
    pin: int
    name: str


class DailyOut(pydantic.BaseModel):
    date: datetime.date
    attendance: list[DailyEntryOut]
    absentees: list[AbsenteeOut]


class RejectedEventOut(_Out):
    id: int
    device_id: int
    table_name: str
    raw: str
    error: str
    received_at: datetime.datetime
