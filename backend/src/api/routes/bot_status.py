import typing

import fastapi
import loguru

from src.api.dependencies.auth import require_roles
from src.api.dependencies.service import get_bot_status_service
from src.models.db.account import Account
from src.models.enums.role import Role
from src.models.schemas.bot_status import (
    BotEnabledStatus,
    BotEnabledStatusIn,
    BotStatusBatchIn,
    BotStatusToggleOut,
    BotType,
    ContactFilter,
)
from src.services.bot_status import BotStatusService

router = fastapi.APIRouter(prefix="/bot-status", tags=["bot-status"])

# Each manager role may only switch its own bot; admins and super admins can switch every bot.
BOT_SWITCH_ROLES: dict[str, BotType] = {
    Role.ARENA_MANAGER.value: "arena",
    Role.FOOTBALL_MANAGER.value: "football_academy",
    Role.BOXING_MANAGER.value: "boxing_academy",
}

# Roles that see the contacts list and may hand a single dialog over to a human (pause/resume).
BOT_CONTACT_ROLES = (Role.MANAGER, Role.ADMIN, Role.ARENA_MANAGER, Role.FOOTBALL_MANAGER, Role.BOXING_MANAGER)


def _ensure_can_switch_bot(account: Account, bot_type: BotType) -> None:
    if account.role in (Role.SUPER_ADMIN.value, Role.ADMIN.value):
        return
    if BOT_SWITCH_ROLES.get(account.role) != bot_type:
        raise fastapi.HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )


@router.get(
    path="/enabled_status",
    name="bot-status:get-enabled-status",
    response_model=BotEnabledStatus,
    status_code=fastapi.status.HTTP_200_OK,
)
async def get_bot_enabled_status(
    bot_type: BotType = fastapi.Query(default="arena"),
    account: Account = fastapi.Depends(
        require_roles(Role.ADMIN, Role.ARENA_MANAGER, Role.FOOTBALL_MANAGER, Role.BOXING_MANAGER)
    ),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> BotEnabledStatus:
    _ensure_can_switch_bot(account=account, bot_type=bot_type)
    return await bot_status_service.get_bot_enabled_status(bot_type=bot_type)


@router.patch(
    path="/enabled_status",
    name="bot-status:set-enabled-status",
    response_model=BotEnabledStatus,
    status_code=fastapi.status.HTTP_200_OK,
)
async def patch_bot_enabled_status(
    payload: BotEnabledStatusIn,
    account: Account = fastapi.Depends(
        require_roles(Role.ADMIN, Role.ARENA_MANAGER, Role.FOOTBALL_MANAGER, Role.BOXING_MANAGER)
    ),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> BotEnabledStatus:
    _ensure_can_switch_bot(account=account, bot_type=payload.bot_type)
    enabled_status = await bot_status_service.set_bot_enabled_status(
        enabled=payload.enabled,
        bot_type=payload.bot_type,
    )
    loguru.logger.info(
        f"Bot switch for bot_type={payload.bot_type} set to is_enabled={enabled_status.is_enabled} "
        f"by account id={account.id} username={account.username}"
    )
    return enabled_status


@router.post(
    path="/batch",
    name="bot-status:batch",
    status_code=fastapi.status.HTTP_200_OK,
)
async def batch_bot_status(
    payload: BotStatusBatchIn,
    _: Account = fastapi.Depends(require_roles(*BOT_CONTACT_ROLES)),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> typing.Any:
    return await bot_status_service.batch_status(payload=payload)


@router.get(
    path="/contacts",
    name="bot-status:contacts",
    status_code=fastapi.status.HTTP_200_OK,
)
async def list_bot_contacts(
    page: str | None = fastapi.Query(default=None),
    page_size: str | None = fastapi.Query(default=None),
    bot_type: BotType = fastapi.Query(default="arena"),
    search: str | None = fastapi.Query(default=None, max_length=100),
    filter: ContactFilter = fastapi.Query(default="all"),
    _: Account = fastapi.Depends(require_roles(*BOT_CONTACT_ROLES)),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> typing.Any:
    return await bot_status_service.list_contacts(
        page=page, page_size=page_size, bot_type=bot_type, search=search, contact_filter=filter
    )


@router.get(
    path="/{phone}",
    name="bot-status:get",
    status_code=fastapi.status.HTTP_200_OK,
)
async def get_bot_status(
    phone: str,
    _: Account = fastapi.Depends(require_roles(*BOT_CONTACT_ROLES)),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> typing.Any:
    return await bot_status_service.get_status(phone=phone)


@router.post(
    path="/{phone}/pause",
    name="bot-status:pause",
    response_model=BotStatusToggleOut,
    status_code=fastapi.status.HTTP_200_OK,
)
async def pause_bot_status(
    phone: str,
    _: Account = fastapi.Depends(require_roles(*BOT_CONTACT_ROLES)),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> dict[str, typing.Any]:
    return await bot_status_service.pause(phone=phone)


@router.post(
    path="/{phone}/resume",
    name="bot-status:resume",
    response_model=BotStatusToggleOut,
    status_code=fastapi.status.HTTP_200_OK,
)
async def resume_bot_status(
    phone: str,
    _: Account = fastapi.Depends(require_roles(*BOT_CONTACT_ROLES)),
    bot_status_service: BotStatusService = fastapi.Depends(get_bot_status_service),
) -> dict[str, typing.Any]:
    return await bot_status_service.resume(phone=phone)
