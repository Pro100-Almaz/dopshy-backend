import datetime

import fastapi

from src.api.dependencies.auth import get_current_user, get_current_user_optional, require_roles
from src.api.dependencies.service import get_booking_service
from src.models.db.account import Account
from src.models.enums.role import Role
from src.models.schemas.booking import (
    BookingAvansReceivedIn,
    BookingBatchInCreate,
    BookingCloseIn,
    BookingDetailOut,
    BookingHoldPaymentIn,
    BookingInCreate,
    BookingInCreateAuthenticated,
    BookingInCreateByManager,
    BookingInUpdate,
    BookingOut,
    BookingRefundIn,
    BookingReopenIn,
    BookingStatusUpdate,
    BotBookedSlotOut,
    BotBookingRaw,
    KaspiCheckIn,
    PublicBookedSlotOut,
)
from src.services.booking import BookingService
from src.utilities.exceptions.database import EntityDoesNotExist
from src.utilities.exceptions.http.exc_404 import (
    http_404_exc_booking_not_found_request,
    http_404_exc_field_not_found_request,
)

router = fastapi.APIRouter(prefix="/bookings", tags=["bookings"])


@router.post(
    path="/anonymous",
    name="bookings:create-anonymous",
    response_model=BookingDetailOut,
    status_code=fastapi.status.HTTP_201_CREATED,
)
async def create_anonymous_booking(
    payload: BookingInCreate,
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> BookingDetailOut:
    try:
        return await booking_service.create_anonymous_booking(payload=payload)
    except EntityDoesNotExist:
        raise await http_404_exc_field_not_found_request(id=payload.field_id)


@router.post(
    path="/my",
    name="bookings:create-authenticated",
    response_model=BookingDetailOut,
    status_code=fastapi.status.HTTP_201_CREATED,
)
async def create_authenticated_booking(
    payload: BookingInCreateAuthenticated,
    current_user: Account = fastapi.Depends(get_current_user),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> BookingDetailOut:
    try:
        return await booking_service.create_authenticated_booking(payload=payload, current_account=current_user)
    except EntityDoesNotExist:
        raise await http_404_exc_field_not_found_request(id=payload.field_id)


@router.post(
    path="/staff",
    name="bookings:create-by-manager",
    response_model=BookingDetailOut,
    status_code=fastapi.status.HTTP_201_CREATED,
)
async def create_manager_booking(
    payload: BookingInCreateByManager,
    current_user: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> BookingDetailOut:
    try:
        return await booking_service.create_manager_booking(payload=payload, manager_account=current_user)
    except EntityDoesNotExist:
        raise await http_404_exc_field_not_found_request(id=payload.field_id)


@router.post(
    path="/batch",
    name="bookings:create-batch",
)
async def create_bookings_batch(
    payload: BookingBatchInCreate,
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    current_user: Account | None = fastapi.Depends(get_current_user_optional),
) -> fastapi.Response:
    status_code, data = await booking_service.create_bookings_batch(payload=payload, current_user=current_user)
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/kaspi-check",
    name="bookings:check-kaspi-number",
)
async def check_kaspi_number(
    payload: KaspiCheckIn,
    current_user: Account = fastapi.Depends(get_current_user),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.check_kaspi_number(payload=payload, current_user=current_user)
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/{id}/request-payment",
    name="bookings:request-payment-for-hold",
)
async def request_payment_for_hold(
    id: int,
    payload: BookingHoldPaymentIn,
    current_user: Account = fastapi.Depends(require_roles(Role.ADMIN)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.request_payment_for_hold(
        booking_id=id, payload=payload, current_user=current_user
    )
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.get(
    path="",
    name="bookings:list-all",
    response_model=list[BotBookingRaw | None],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_all_bookings(
    _: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    page: int | None = fastapi.Query(default=None, ge=1),
    search: str | None = fastapi.Query(default=None),
) -> list[BotBookingRaw] | None:
    return await booking_service.get_all_bookings(page=page, search=search)


@router.get(
    path="/range/{start_date}/{end_date}",
    name="bookings:list-range",
    response_model=list[BotBookingRaw | None],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_bookings_in_range(
    start_date: str,
    end_date: str,
    _: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    field: int | None = fastapi.Query(default=None, ge=1, le=3),
    page: int | None = fastapi.Query(default=None, ge=1),
    search: str | None = fastapi.Query(default=None),
) -> list[BotBookingRaw] | None:
    return await booking_service.get_bookings_in_range(
        start_date=start_date, end_date=end_date, field=field, page=page, search=search
    )


@router.get(
    path="/slots",
    name="bookings:list-booked-slots",
    response_model=list[BotBookedSlotOut | None],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_booked_slots(
    _: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    page: int | None = fastapi.Query(default=None, ge=1),
    search: str | None = fastapi.Query(default=None),
) -> list[BotBookedSlotOut] | None:
    return await booking_service.get_all_booked_slots(page=page, search=search)


@router.get(
    path="/slots/range/{start_date}/{end_date}",
    name="bookings:list-booked-slots-range",
    response_model=list[BotBookedSlotOut | None],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_booked_slots_in_range(
    start_date: str,
    end_date: str,
    _: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    field: int | None = fastapi.Query(default=None, ge=1, le=3),
    page: int | None = fastapi.Query(default=None, ge=1),
    search: str | None = fastapi.Query(default=None),
) -> list[BotBookedSlotOut] | None:
    return await booking_service.get_booked_slots_in_range(
        start_date=start_date, end_date=end_date, field=field, page=page, search=search
    )


# The landing's 4-week horizon fits easily; the cap keeps this open endpoint from dumping the whole calendar.
_PUBLIC_AVAILABILITY_MAX_DAYS = 31


@router.get(
    path="/availability/{start_date}/{end_date}",
    name="bookings:public-availability",
    response_model=list[PublicBookedSlotOut],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_public_availability(
    start_date: datetime.date,
    end_date: datetime.date,
    booking_service: BookingService = fastapi.Depends(get_booking_service),
    field: int | None = fastapi.Query(default=None, ge=1, le=3),
) -> list[PublicBookedSlotOut]:
    """Busy intervals for the public booking grid. No auth: returns times only, no customer data."""
    if end_date < start_date or (end_date - start_date).days > _PUBLIC_AVAILABILITY_MAX_DAYS:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Date range must be ascending and at most {_PUBLIC_AVAILABILITY_MAX_DAYS} days.",
        )
    return await booking_service.get_public_availability(
        start_date=start_date.isoformat(), end_date=end_date.isoformat(), field=field
    )


@router.get(
    path="/my",
    name="bookings:list-my",
    response_model=list[BookingOut],
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_my_bookings(
    current_user: Account = fastapi.Depends(get_current_user),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> list[BookingOut]:
    return await booking_service.get_my_bookings(current_account=current_user)


@router.get(
    path="/{id}",
    name="bookings:get-detail",
    status_code=fastapi.status.HTTP_200_OK,
)
async def get_booking_detail(
    id: int,
    _: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> dict:
    try:
        return await booking_service.get_booking_detail(booking_id=id)
    except EntityDoesNotExist:
        raise await http_404_exc_booking_not_found_request(id=id)


@router.patch(
    path="/{id}",
    name="bookings:update-detail",
    status_code=fastapi.status.HTTP_200_OK,
)
async def update_booking_detail(
    id: int,
    payload: BookingInUpdate,
    current_user: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    try:
        status_code, data = await booking_service.update_booking(
            booking_id=id, payload=payload, current_user=current_user
        )
        return fastapi.responses.JSONResponse(status_code=status_code, content=data)
    except EntityDoesNotExist:
        raise await http_404_exc_booking_not_found_request(id=id)


@router.get(
    path="/{id}/refunds",
    name="bookings:list-refunds",
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_booking_refunds(
    id: int,
    current_user: Account = fastapi.Depends(require_roles(Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.get_booking_refunds(booking_id=id, current_user=current_user)
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/{id}/refunds",
    name="bookings:create-refund",
)
async def create_booking_refund(
    id: int,
    payload: BookingRefundIn,
    current_user: Account = fastapi.Depends(require_roles(Role.ADMIN, Role.ARENA_MANAGER)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.create_booking_refund(
        booking_id=id, payload=payload, current_user=current_user
    )
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/{id}/close",
    name="bookings:close",
)
async def close_booking(
    id: int,
    payload: BookingCloseIn,
    current_user: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ARENA_MANAGER, Role.ADMIN)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.close_booking(booking_id=id, payload=payload, current_user=current_user)
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/{id}/reopen",
    name="bookings:reopen",
)
async def reopen_booking(
    id: int,
    payload: BookingReopenIn,
    current_user: Account = fastapi.Depends(require_roles(Role.ADMIN)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.reopen_booking(booking_id=id, payload=payload, current_user=current_user)
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.post(
    path="/{id}/avans-received",
    name="bookings:avans-received",
)
async def mark_avans_received(
    id: int,
    payload: BookingAvansReceivedIn,
    current_user: Account = fastapi.Depends(require_roles(Role.MANAGER, Role.ARENA_MANAGER, Role.ADMIN)),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> fastapi.Response:
    status_code, data = await booking_service.mark_avans_received(
        booking_id=id, payload=payload, current_user=current_user
    )
    return fastapi.responses.JSONResponse(status_code=status_code, content=data)


@router.patch(
    path="/{id}/status",
    name="bookings:update-status",
    response_model=BookingDetailOut,
    status_code=fastapi.status.HTTP_200_OK,
)
async def update_booking_status(
    id: int,
    payload: BookingStatusUpdate,
    current_user: Account = fastapi.Depends(get_current_user),
    booking_service: BookingService = fastapi.Depends(get_booking_service),
) -> BookingDetailOut:
    try:
        return await booking_service.change_booking_status(
            booking_id=id, payload=payload, current_account=current_user
        )
    except EntityDoesNotExist:
        raise await http_404_exc_booking_not_found_request(id=id)
