import fastapi

from src.api.routes.academy import router as academy_router
from src.api.routes.academy_subscriptions import build_router as build_academy_subscriptions_router
from src.api.routes.access import router as access_router
from src.api.routes.account import router as account_router
from src.api.routes.agent_test import router as agent_test_router
from src.api.routes.authentication import router as auth_router
from src.api.routes.booking import router as booking_router
from src.api.routes.bot_status import router as bot_status_router
from src.api.routes.boxing import router as boxing_router
from src.api.routes.contract import router as contract_router
from src.api.routes.customer_discount import router as customer_discount_router
from src.api.routes.document import router as document_router
from src.api.routes.field import router as field_router
from src.api.routes.football import router as football_router
from src.api.routes.history import router as history_router
from src.api.routes.prefill import router as prefill_router

router = fastapi.APIRouter()

router.include_router(router=account_router)
router.include_router(router=auth_router)
router.include_router(router=field_router)
router.include_router(router=prefill_router)  # before booking_router: /bookings/prefill/* must not hit /bookings/{id}
router.include_router(router=booking_router)
router.include_router(router=bot_status_router)
router.include_router(router=document_router)
router.include_router(router=contract_router)
router.include_router(router=customer_discount_router)
router.include_router(router=academy_router)
router.include_router(router=boxing_router)
router.include_router(router=football_router)
router.include_router(router=build_academy_subscriptions_router("football"))
router.include_router(router=build_academy_subscriptions_router("boxing"))
router.include_router(router=history_router)
router.include_router(router=agent_test_router)
router.include_router(router=access_router)
