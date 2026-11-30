import fastapi

from src.api.dependencies.repository import get_repository
from src.repository.crud.access import AccessCRUDRepository
from src.repository.crud.account import AccountCRUDRepository
from src.repository.crud.booking import BookingCRUDRepository
from src.repository.crud.booking_prefill import BookingPrefillCRUDRepository
from src.repository.crud.field import FieldCRUDRepository
from src.services.academy import AcademyService
from src.services.access import AccessService
from src.services.account import AccountService
from src.services.agent_test import AgentTestService
from src.services.booking import BookingService
from src.services.booking_prefill import BookingPrefillService
from src.services.bot_status import BotStatusService
from src.services.contract import ContractService
from src.services.customer_discount import CustomerDiscountService
from src.services.document import DocumentService
from src.services.field import FieldService
from src.services.history import HistoryService
from src.services.iclock import IClockService


def get_account_service(
    account_repo: AccountCRUDRepository = fastapi.Depends(get_repository(repo_type=AccountCRUDRepository)),
) -> AccountService:
    return AccountService(account_repo=account_repo)


def get_field_service(
    field_repo: FieldCRUDRepository = fastapi.Depends(get_repository(repo_type=FieldCRUDRepository)),
) -> FieldService:
    return FieldService(field_repo=field_repo)


def get_booking_service(
    booking_repo: BookingCRUDRepository = fastapi.Depends(get_repository(repo_type=BookingCRUDRepository)),
    field_repo: FieldCRUDRepository = fastapi.Depends(get_repository(repo_type=FieldCRUDRepository)),
    prefill_repo: BookingPrefillCRUDRepository = fastapi.Depends(
        get_repository(repo_type=BookingPrefillCRUDRepository)
    ),
) -> BookingService:
    return BookingService(
        booking_repo=booking_repo, field_repo=field_repo, prefill_service=BookingPrefillService(prefill_repo)
    )


def get_booking_prefill_service(
    prefill_repo: BookingPrefillCRUDRepository = fastapi.Depends(
        get_repository(repo_type=BookingPrefillCRUDRepository)
    ),
) -> BookingPrefillService:
    return BookingPrefillService(prefill_repo=prefill_repo)


def get_bot_status_service() -> BotStatusService:
    return BotStatusService()


def get_contract_service() -> ContractService:
    return ContractService()


def get_customer_discount_service() -> CustomerDiscountService:
    return CustomerDiscountService()


def get_academy_service() -> AcademyService:
    return AcademyService()


def get_agent_test_service() -> AgentTestService:
    return AgentTestService()


def get_document_service() -> DocumentService:
    return DocumentService()


def get_history_service() -> HistoryService:
    return HistoryService()


def get_access_service(
    access_repo: AccessCRUDRepository = fastapi.Depends(get_repository(repo_type=AccessCRUDRepository)),
) -> AccessService:
    return AccessService(access_repo=access_repo)


def get_iclock_service(
    access_repo: AccessCRUDRepository = fastapi.Depends(get_repository(repo_type=AccessCRUDRepository)),
) -> IClockService:
    return IClockService(access_repo=access_repo)
