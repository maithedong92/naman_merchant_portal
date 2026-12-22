from fastapi import APIRouter
from app.api.v1.auth import router as auth_router
from app.api.v1.channels import router as channels_router
from app.api.v1.health import router as health_router
from app.api.v1.inventory import router as inventory_router
from app.api.v1.orders import router as orders_router
from app.api.v1.pos_online_orders import router as pos_online_orders_router
from app.api.v1.pricing import (
    poppies_webhook_alias_router,
    router as pricing_router,
)
from app.api.v1.products import router as products_router
from app.api.v1.promotions import router as promotions_router
from app.api.v1.reports import router as reports_router
from app.api.v1.stores import router as stores_router
from app.api.v1.system import router as system_router
from app.api.v1.users import router as users_router
from app.api.v1.haravan import router as haravan_router
from app.api.v1.haravan_decoy import router as haravan_decoy_router
from app.api.v1.backup import router as backup_router
from app.api.v1.sync_monitor import router as sync_monitor_router

api_v1_router = APIRouter(prefix="/api/v1")

# Register Core routers
api_v1_router.include_router(health_router)
api_v1_router.include_router(system_router)
api_v1_router.include_router(auth_router)
api_v1_router.include_router(users_router)
api_v1_router.include_router(stores_router)
api_v1_router.include_router(channels_router)
api_v1_router.include_router(products_router)
api_v1_router.include_router(promotions_router)
api_v1_router.include_router(pricing_router)
api_v1_router.include_router(poppies_webhook_alias_router)
api_v1_router.include_router(inventory_router)
api_v1_router.include_router(orders_router)
api_v1_router.include_router(pos_online_orders_router)
api_v1_router.include_router(reports_router)
api_v1_router.include_router(haravan_router)
api_v1_router.include_router(haravan_decoy_router)
api_v1_router.include_router(backup_router)
api_v1_router.include_router(sync_monitor_router)


