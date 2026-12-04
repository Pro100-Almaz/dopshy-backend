import datetime
import typing

import fastapi

from src.api.dependencies.auth import require_roles
from src.api.dependencies.service import get_access_service
from src.models.enums.role import Role
from src.models.schemas.access import (
    DailyOut,
    DeviceIn,
    DeviceOut,
    DeviceUpdate,
    Direction,
    EventOut,
    PersonIn,
    PersonOut,
    PersonType,
    PersonUpdate,
    PhotoIn,
    PresenceOut,
    RejectedEventOut,
)
from src.services.access import AccessService

router = fastapi.APIRouter(prefix="/access", tags=["access"])

# Reads, reports and person create/update: ADMIN|MANAGER. Device registration and biometric/removal writes: ADMIN only
# (a manager must not be able to register a rogue SN and pull every face photo through getrequest).
_staff = [fastapi.Depends(require_roles(Role.ADMIN, Role.MANAGER))]
_admin = [fastapi.Depends(require_roles(Role.ADMIN))]

Service = typing.Annotated[AccessService, fastapi.Depends(get_access_service)]


@router.get("/presence", response_model=list[PresenceOut], dependencies=_staff)
async def presence(service: Service, state: typing.Literal["IN", "OUT"] | None = None) -> list[PresenceOut]:
    return await service.presence(state)


@router.get("/events", response_model=list[EventOut], dependencies=_staff)
async def events(
    service: Service,
    person_id: int | None = None,
    from_: datetime.datetime | None = fastapi.Query(default=None, alias="from"),
    to: datetime.datetime | None = None,
    direction: Direction | None = None,
    granted: bool | None = None,
    device_id: int | None = None,
    limit: int = fastapi.Query(default=100, ge=1, le=1000),
    offset: int = fastapi.Query(default=0, ge=0),
) -> list[EventOut]:
    """Pass feed, newest first. ``granted=false`` lists refusals with ``deny_reason`` for the admin screen."""
    return await service.events(person_id, from_, to, direction, limit, offset, granted, device_id)


@router.get("/rejected-events", response_model=list[RejectedEventOut], dependencies=_admin)
async def rejected_events(
    service: Service, limit: int = fastapi.Query(default=100, ge=1, le=1000)
) -> list[RejectedEventOut]:
    """Dead-letter: event lines that failed to parse or insert."""
    return await service.rejected_events(limit)


@router.get("/daily", response_model=DailyOut, dependencies=_staff)
async def daily(service: Service, date: datetime.date) -> DailyOut:
    return await service.daily(date)


@router.get("/devices", response_model=list[DeviceOut], dependencies=_staff)
async def list_devices(service: Service) -> list[DeviceOut]:
    return await service.list_devices()


@router.post("/devices", response_model=DeviceOut, status_code=fastapi.status.HTTP_201_CREATED, dependencies=_admin)
async def create_device(payload: DeviceIn, service: Service) -> DeviceOut:
    return await service.create_device(payload)


@router.patch("/devices/{device_id}", response_model=DeviceOut, dependencies=_admin)
async def update_device(device_id: int, payload: DeviceUpdate, service: Service) -> DeviceOut:
    return await service.update_device(device_id, payload)


@router.delete("/devices/{device_id}", status_code=fastapi.status.HTTP_204_NO_CONTENT, dependencies=_admin)
async def deactivate_device(device_id: int, service: Service) -> None:
    await service.deactivate_device(device_id)


@router.get("/persons", response_model=list[PersonOut], dependencies=_staff)
async def list_persons(
    service: Service,
    person_type: PersonType | None = None,
    status: typing.Literal["active", "revoked", "expired"] | None = None,
    limit: int = fastapi.Query(default=100, ge=1, le=1000),
    offset: int = fastapi.Query(default=0, ge=0),
) -> list[PersonOut]:
    return await service.list_persons(person_type, status, limit, offset)


@router.post("/persons", response_model=PersonOut, status_code=fastapi.status.HTTP_201_CREATED, dependencies=_staff)
async def create_person(payload: PersonIn, service: Service) -> PersonOut:
    return await service.create_person(payload)


@router.get("/persons/{person_id}", response_model=PersonOut, dependencies=_staff)
async def get_person(person_id: int, service: Service) -> PersonOut:
    return await service.get_person(person_id)


@router.patch("/persons/{person_id}", response_model=PersonOut, dependencies=_staff)
async def update_person(person_id: int, payload: PersonUpdate, service: Service) -> PersonOut:
    return await service.update_person(person_id, payload)


@router.put("/persons/{person_id}/photo", response_model=PersonOut, dependencies=_admin)
async def upload_photo(person_id: int, payload: PhotoIn, service: Service) -> PersonOut:
    """JSON body with a base64 JPEG (<= 200 KB); python-multipart is not installed, so no multipart upload."""
    return await service.set_photo(person_id, payload.photo_base64)


@router.delete("/persons/{person_id}", status_code=fastapi.status.HTTP_204_NO_CONTENT, dependencies=_admin)
async def revoke_person(person_id: int, service: Service) -> None:
    await service.revoke_person(person_id)
