from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import math
import re
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from app.core.exceptions import ValidationError
from app.interfaces.channel_adapter import BaseChannelAdapter
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, Product
from app.models.store import Store, StoreChannelMapping
from app.schemas.order import OrderStatusUpdateSchema
from app.schemas.sync import SyncResult
from app.services.channel_service import channel_service
from app.services.error_service import error_service
from app.services.order_service import OrderService
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    apply_channel_governance_to_stock_items,
    compute_channel_sale_price,
    compute_channel_sellable_stock,
    is_anomalous_channel_price,
    load_channel_governance_for_products,
    log_price_anomalies_blocked,
    resolve_channel_product_names,
)
from app.services.poppies_channels import (
    get_channel_family_codes,
    resolve_channel_from_db_result,
)
from app.services.poppies_kit_service import is_marketplace_blocked_kit
from app.modules.grabmart.schemas import (
    GrabCategory,
    GrabCurrency,
    GrabDaySchedule,
    GrabMenuItem,
    GrabMartMenuPayload,
    GrabOrderPrice,
    GrabSection,
    GrabPushOrderStateWebhook,
    GrabSellingPeriod,
    GrabSellingTime,
    GrabServiceHours,
    GrabSubcategory,
    GrabSubmitOrderWebhook,
)
from app.modules.grabmart.service import grabmart_client

logger = logging.getLogger("naman_portal.modules.grabmart.adapter")

# In-memory store menu cache for GrabMart pull requests (with short TTL so workers stay fresh)
_store_menu_cache: Dict[str, Dict[str, Any]] = {}
_store_menu_cache_ts: Dict[str, float] = {}
MENU_CACHE_TTL_SECONDS: float = 120.0

DEFAULT_MENU_NOTIFY_COOLDOWN_SECONDS: float = 310.0
_menu_notify_cooldown_until: Dict[str, float] = {}
_RETRY_AFTER_RE = re.compile(r"retry\s+after\s+(\d+)\s*seconds?", re.IGNORECASE)


def clear_menu_notify_cooldown() -> None:
    """Reset per-outlet GrabMart 409 notification cooldown state (for tests/admin reset)."""
    _menu_notify_cooldown_until.clear()

# Canonical GrabMart Merchant IDs <-> Nam An Store Codes (verified from Production GrabMart webhooks)
GRAB_MERCHANT_BY_STORE_CODE: Dict[str, str] = {
    "10001": "5-C4AWPFN3T4AUSA",
    "10004": "5-C4AWPFN3TNUTKE",
    "10005": "5-C4CBEVB1TJLWRX",
    "10006": "5-C4AWPFN3TKNKCJ",
}
STORE_CODE_BY_GRAB_MERCHANT: Dict[str, str] = {
    v: k for k, v in GRAB_MERCHANT_BY_STORE_CODE.items()
}


def resolve_grab_outlet_ids(partner_store_id: str) -> Tuple[str, str]:
    """
    Resolve `(grab_merchant_id, partner_merchant_id)` safely whether caller passes
    Nam An store code (`10001`..`10006`), real Grab `merchantID` (`5-C4...`), or custom/test ID.
    """
    raw = str(partner_store_id or "").strip()
    if raw in GRAB_MERCHANT_BY_STORE_CODE:
        return GRAB_MERCHANT_BY_STORE_CODE[raw], raw
    if raw in STORE_CODE_BY_GRAB_MERCHANT:
        return raw, STORE_CODE_BY_GRAB_MERCHANT[raw]
    return raw, raw


GRAB_ORDER_STATE_MAP: Dict[str, UnifiedOrderStatus] = {
    "ACCEPTED": UnifiedOrderStatus.ACCEPTED,
    "READY": UnifiedOrderStatus.READY,
    "COLLECTED": UnifiedOrderStatus.PICKED_UP,
    "DELIVERED": UnifiedOrderStatus.DELIVERED,
    "COMPLETED": UnifiedOrderStatus.DELIVERED,
    "CANCELLED": UnifiedOrderStatus.CANCELLED,
    "FAILED": UnifiedOrderStatus.CANCELLED,
    "REJECTED": UnifiedOrderStatus.CANCELLED,
}


def _parse_grab_iso_datetime(value: Any) -> Optional[datetime]:
    """Parse GrabMart ISO-8601 timestamps (including 9-digit nanosecond UTC strings)."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


GRAB_CATEGORY_MAPPING = {
    "SEAFOOD_MEAT": {
        "cat_id": "VNITEDP20200727031357010717",
        "cat_name": "Thịt, cá, trứng, hải sản",
        "sub_id": "VNITEDP20200727081116016865",
        "sub_name": "Thịt tươi",
    },
    "SEAFOOD": {
        "cat_id": "VNITEDP20200727031357010717",
        "cat_name": "Thịt, cá, trứng, hải sản",
        "sub_id": "VNITEDP20200727081452018059",
        "sub_name": "Hải sản tươi",
    },
    "EGGS": {
        "cat_id": "VNITEDP20200727031357010717",
        "cat_name": "Thịt, cá, trứng, hải sản",
        "sub_id": "VNITEDP20200710074423010768",
        "sub_name": "Trứng",
    },
    "FRUITS_VEGGIES": {
        "cat_id": "VNITEDP20200727031221010048",
        "cat_name": "Rau củ trái cây",
        "sub_id": "VNITEDP20200727045036014942",
        "sub_name": "Rau tươi",
    },
    "FRUITS": {
        "cat_id": "VNITEDP20200727031221010048",
        "cat_name": "Rau củ trái cây",
        "sub_id": "VNITEDP20200727044841017463",
        "sub_name": "Trái cây tươi",
    },
    "DAIRY_DELI": {
        "cat_id": "VNITEDP20200708074635013756",
        "cat_name": "Sữa và các chế phẩm từ sữa",
        "sub_id": "VNITEDP20200727043627011817",
        "sub_name": "Bơ các loại",
    },
    "CHEESE": {
        "cat_id": "VNITEDP20200708074635013756",
        "cat_name": "Sữa và các chế phẩm từ sữa",
        "sub_id": "VNITEDP20200727043516014913",
        "sub_name": "Phô mai",
    },
    "MILK_YOGURT": {
        "cat_id": "VNITEDP20200708074635013756",
        "cat_name": "Sữa và các chế phẩm từ sữa",
        "sub_id": "VNITEDP20200727043455012404",
        "sub_name": "Sữa chua",
    },
    "PLANT_MILK": {
        "cat_id": "VNITEDP20200708074635013756",
        "cat_name": "Sữa và các chế phẩm từ sữa",
        "sub_id": "VNITEDP20200727043031018461",
        "sub_name": "Sữa hạt",
    },
    "FROZEN": {
        "cat_id": "VNITEDP20200727031208017828",
        "cat_name": "Thực phẩm đông lạnh và đã sơ chế",
        "sub_id": "VNITEDP20200727065352019258",
        "sub_name": "Thực phẩm chế biến sẵn đông lạnh (Chưa được nấu chín)",
    },
    "ICE_CREAM": {
        "cat_id": "VNITEDP20200727031208017828",
        "cat_name": "Thực phẩm đông lạnh và đã sơ chế",
        "sub_id": "VNITEDP20200727044159015182",
        "sub_name": "Kem cây, kem hộp đông lạnh",
    },
    "OILS_VINEGAR": {
        "cat_id": "VNITEDP20200727031420018742",
        "cat_name": "Dầu ăn, nước chấm, gia vị",
        "sub_id": "VNITEDP20200727083021017605",
        "sub_name": "Dầu ăn, dấm",
    },
    "SAUCES": {
        "cat_id": "VNITEDP20200727031420018742",
        "cat_name": "Dầu ăn, nước chấm, gia vị",
        "sub_id": "VNITEDP20200727083257018507",
        "sub_name": "Sốt",
    },
    "SEASONINGS": {
        "cat_id": "VNITEDP20200727031420018742",
        "cat_name": "Dầu ăn, nước chấm, gia vị",
        "sub_id": "VNITEDP20200727083223016683",
        "sub_name": "Gia vị",
    },
    "HONEY_JAM": {
        "cat_id": "VNITEDP20200727031420018742",
        "cat_name": "Dầu ăn, nước chấm, gia vị",
        "sub_id": "VNITEDP20200727083347012228",
        "sub_name": "Mật ong",
    },
    "BAKING_INGREDIENTS": {
        "cat_id": "VNITEDP20200727031420018742",
        "cat_name": "Dầu ăn, nước chấm, gia vị",
        "sub_id": "VNITEDP20200727083428018745",
        "sub_name": "Nguyên liệu làm bánh",
    },
    "SNACKS_DRIED": {
        "cat_id": "VNITEDP20200708074509017555",
        "cat_name": "Bánh kẹo, đồ ăn vặt các loại",
        "sub_id": "VNITEDP20200708074525015003",
        "sub_name": "Trái cây sấy, hạt khô (có thể ăn liền)",
    },
    "BAKERY_CAKES": {
        "cat_id": "VNITEDP20200708074509017555",
        "cat_name": "Bánh kẹo, đồ ăn vặt các loại",
        "sub_id": "VNITEDP20200727034630017026",
        "sub_name": "Bánh mềm, bánh tươi",
    },
    "CHOCOLATE_CANDY": {
        "cat_id": "VNITEDP20200708074509017555",
        "cat_name": "Bánh kẹo, đồ ăn vặt các loại",
        "sub_id": "VNITEDP20200727035000019257",
        "sub_name": "Bánh/thanh ngũ cốc",
    },
    "CEREAL_GRAINS": {
        "cat_id": "VNITEDP20200727031233013595",
        "cat_name": "Đồ khô & Thực phẩm đóng gói",
        "sub_id": "VNITEDP20200727055549017148",
        "sub_name": "Hạt/Bột ngũ cốc",
    },
    "BEANS_NUTS": {
        "cat_id": "VNITEDP20200727031233013595",
        "cat_name": "Đồ khô & Thực phẩm đóng gói",
        "sub_id": "VNITEDP20200727064603013582",
        "sub_name": "Các loại đậu hạt khô",
    },
    "RICE": {
        "cat_id": "VNITEDP20200727031233013595",
        "cat_name": "Đồ khô & Thực phẩm đóng gói",
        "sub_id": "VNITEDP20200727062609010032",
        "sub_name": "Gạo",
    },
    "BAKERY_PANTRY": {
        "cat_id": "VNITEDP20200727031233013595",
        "cat_name": "Đồ khô & Thực phẩm đóng gói",
        "sub_id": "VNITEDP20200727065551016731",
        "sub_name": "Mì, nui, bún khô",
    },
    "CANNED": {
        "cat_id": "VNITEDP20200727031246011958",
        "cat_name": "Đồ hộp",
        "sub_id": "VNITEDP20200727070223017359",
        "sub_name": "Rau củ đóng hộp",
    },
    "WINE_BEVERAGES": {
        "cat_id": "VNITEDP20200724103117010195",
        "cat_name": "Đồ uống",
        "sub_id": "VNITEDP20200727042952015426",
        "sub_name": "Nước",
    },
    "COFFEE": {
        "cat_id": "VNITEDP20200724103117010195",
        "cat_name": "Đồ uống",
        "sub_id": "VNITEDP20200727035916012077",
        "sub_name": "Bột cà phê",
    },
    "TEA": {
        "cat_id": "VNITEDP20200724103117010195",
        "cat_name": "Đồ uống",
        "sub_id": "VNITEDP20200727040113011363",
        "sub_name": "Bột/gói trà",
    },
    "WINE_ALCOHOL": {
        "cat_id": "VNITEDP20200727030918015871",
        "cat_name": "Đồ uống có cồn",
        "sub_id": "VNITEDP20200727033535017419",
        "sub_name": "Rượu vang",
    },
    "BEER": {
        "cat_id": "VNITEDP20200727030918015871",
        "cat_name": "Đồ uống có cồn",
        "sub_id": "VNITEDP20200727032928012154",
        "sub_name": "Bia",
    },
    "PERSONAL_CARE": {
        "cat_id": "VNITEDP20200727031432011829",
        "cat_name": "Chăm sóc cá nhân & Làm đẹp",
        "sub_id": "VNITEDP20200727072354012262",
        "sub_name": "Chăm sóc da mặt",
    },
    "HOME_CARE": {
        "cat_id": "VNITEDP20200727031312017742",
        "cat_name": "Chăm sóc nhà cửa và đời sống",
        "sub_id": "VNITEDP20200727073721016828",
        "sub_name": "Dụng cụ và dung dịch vệ sinh chén bát",
    },
    "KITCHEN": {
        "cat_id": "VNITEDP20240428074503014889",
        "cat_name": "Bếp & Phòng ăn",
        "sub_id": "VNITEDP20240502070453010756",
        "sub_name": "Dụng cụ nấu ăn",
    },
    "HEALTH": {
        "cat_id": "VNITEDP20200727031258019981",
        "cat_name": "Chăm sóc sức khỏe",
        "sub_id": "VNITEDP20200727073022012673",
        "sub_name": "Dinh dưỡng cho thể thao",
    },
    "BABY_MOM": {
        "cat_id": "VNITEDP20200727031010014569",
        "cat_name": "Sản phẩm cho mẹ và bé",
        "sub_id": "VNITEDP20200727034414013268",
        "sub_name": "Dinh dưỡng cho mẹ bầu",
    },
    "PET_CARE": {
        "cat_id": "VNITEDP20200727030936016985",
        "cat_name": "Chăm sóc thú cưng",
        "sub_id": "VNITEDP20200727033833018416",
        "sub_name": "Thức ăn cho chó",
    },
    "DEFAULT": {
        "cat_id": "VNITEDP20200727031233013595",
        "cat_name": "Đồ khô & Thực phẩm đóng gói",
        "sub_id": "VNITEDP20200727065551016731",
        "sub_name": "Mì, nui, bún khô",
    },
}


def _classify_grab_category_by_name(product_name: Optional[str]) -> Optional[Dict[str, str]]:
    """Fallback classifier using Vietnamese & English product name when ERP category is generic."""
    nm = str(product_name or "").strip().lower()
    if not nm:
        return None

    name_rules = [
        (("bia ", "lager", "ale ", "ipa ", "stout", "cider", "heineken", "tiger", "budweiser", "corona", "hoegaarden", "edelweiss", "sapporo", "blanche"), "BEER"),
        (("rượu", "wine", "whisky", "whiskey", "vodka", "gin ", "tequila", "rum ", "brandy", "cognac", "sake", "soju", "champagne", "prosecco", "merlot", "cabernet", "chardonnay", "sauvignon", "shiraz", "riesling", "pinot", "jagermeister"), "WINE_ALCOHOL"),
        (("phô mai", "pho mai", "cheese", "cheddar", "mozzarella", "parmesan", "brie", "camembert", "emmental", "provolone", "burrata", "ricotta", "mascarpone", "cream cheese"), "CHEESE"),
        (("sữa hạt", "sữa hạnh nhân", "sữa yến mạch", "sữa óc chó", "sữa đậu nành", "sữa dừa", "almond milk", "oat milk", "soy milk"), "PLANT_MILK"),
        (("sữa chua", "yogurt", "yoghurt", "kefir", "sữa tươi", "sữa đặc", "milk"), "MILK_YOGURT"),
        (("bơ lạt", "bơ mặn", "whipping", "kem sữa", "kem tươi", "butter", "margarine", "ghee"), "DAIRY_DELI"),
        (("kem cây", "kem hộp", "kem ly", "gelato", "sorbet", "ice cream"), "ICE_CREAM"),
        (("đông lạnh", "cấp đông", "frozen", "iqf"), "FROZEN"),
        (("trứng gà", "trứng vịt", "trứng cút", "trứng muối", "egg"), "EGGS"),
        (("cá hồi", "cá ngừ", "cá tuyết", "cá thu", "cá vược", "hải sản", "tôm", "cua", "mực", "bạch tuộc", "hàu", "sò", "ngao", "lươn", "cá cơm", "salmon", "shrimp", "seafood", "fish"), "SEAFOOD"),
        (("thịt bò", "thăn bò", "bắp bò", "nạm bò", "ba chỉ", "thịt heo", "thịt gà", "ức gà", "đùi gà", "thịt cừu", "vịt", "xúc xích", "salami", "jambon", "giăm bông", "bacon", "pate", "chả lụa", "giò ", "beef", "pork", "chicken", "lamb", "sausage"), "SEAFOOD_MEAT"),
        (("táo ", "cam ", "quýt", "bưởi", "nho ", "dâu", "chuối", "xoài", "dưa ", "bơ ", "ổi", "lựu", "kiwi", "cherry", "việt quất", "mận tươi", "lê ", "thanh long", "sầu riêng", "chôm chôm", "dứa", "thơm ", "trái cây"), "FRUITS"),
        (("rau ", "cải ", "xà lách", "nấm ", "cà chua", "bí ", "khoai", "hành", "tỏi", "gừng", "lá ", "ngò", "đậu bắp", "củ cải", "măng", "cà rốt", "bông cải", "hữu cơ"), "FRUITS_VEGGIES"),
        (("dầu ăn", "dầu oliu", "olive", "dầu mè", "dầu dừa", "giấm", "dấm", "vinegar"), "OILS_VINEGAR"),
        (("sốt ", "sauce", "tương ", "nước tương", "nước mắm", "mayonnaise", "mù tạt", "ketchup", "pesto", "cà ri", "mắm ", "tương ớt"), "SAUCES"),
        (("gia vị", "muối", "tiêu", "bột nêm", "hạt nêm", "bột quế", "quế ", "thảo mộc", "húng", "xạ hương", "hương thảo", "lá nguyệt quế", "spice", "seasoning"), "SEASONINGS"),
        (("mật ong", "manuka", "mứt ", "jam ", "siro", "syrup", "tổ yến", "yến sào", "yến chưng", "yến tươi"), "HONEY_JAM"),
        (("ngũ cốc", "yến mạch", "oat", "granola", "muesli", "hạt chia", "cereal"), "CEREAL_GRAINS"),
        (("bột mì", "bột nở", "gelatine", "đường ", "vani", "vanilla", "tinh bột", "bột cacao", "men nở"), "BAKING_INGREDIENTS"),
        (("socola", "chocolate", "cacao", "kẹo", "candy", "gummy", "marshmallow", "kinder", "ferrero"), "CHOCOLATE_CANDY"),
        (("bánh mì", "bánh bông lan", "bánh quy", "bánh rán", "bánh flan", "bánh phồng", "cookie", "biscuit", "cracker", "wafer", "croissant", "pizza"), "BAKERY_CAKES"),
        (("snack", "khô bò", "trái cây sấy", "nho khô", "mận khô", "mận sấy", "hạt điều", "hạnh nhân", "óc chó", "mắc ca", "maca", "hạt dẻ", "hồ trăn", "hồ đào", "kỷ tử", "kỉ tử", "rong biển"), "SNACKS_DRIED"),
        (("gạo ", "nếp "), "RICE"),
        (("đậu tây", "đậu gà", "đậu lăng", "đậu nành", "đậu đen", "đậu đỏ", "đậu xanh", "lúa mì"), "BEANS_NUTS"),
        (("đóng hộp", "đồ hộp", "canned"), "CANNED"),
        (("cà phê", "coffee", "espresso", "arabica", "robusta", "latte"), "COFFEE"),
        (("trà ", "tea", "matcha", "olong", "oolong", "kombucha"), "TEA"),
        (("nước khoáng", "nước suối", "nước ép", "nước trái cây", "nước ngọt", "soda", "tonic", "sprite", "coca", "pepsi", "juice", "drink", "thức uống", "trái dừa"), "WINE_BEVERAGES"),
        (("dầu gội", "sữa tắm", "kem đánh răng", "bàn chải", "xà phòng", "khử mùi", "dưỡng da", "son ", "mặt nạ", "tẩy trang", "sữa rửa mặt", "lăn khử mùi", "chống nắng"), "PERSONAL_CARE"),
        (("nước giặt", "nước xả", "nước rửa chén", "lau sàn", "khăn giấy", "giấy vệ sinh", "túi rác", "túi đựng thực phẩm", "tẩy rửa", "earth choice"), "HOME_CARE"),
        (("nồi", "chảo", "ly ", "cốc", "hộp đựng", "giấy nến", "màng bọc", "đũa", "muỗng", "thìa", "dao ", "thớt", "khay xốp"), "KITCHEN"),
        (("vitamin", "collagen", "protein", "supplement", "thực phẩm chức năng", "bột nghệ"), "HEALTH"),
        (("tã ", "bỉm ", "sữa bột cho bé", "ăn dặm", "mẹ bầu"), "BABY_MOM"),
        (("thức ăn cho chó", "thức ăn cho mèo", "thú cưng", "pate mèo", "pate chó"), "PET_CARE"),
    ]
    for keywords, mapping_key in name_rules:
        if any(kw in nm for kw in keywords):
            return GRAB_CATEGORY_MAPPING[mapping_key]
    return None


def _resolve_grab_category(
    raw_code: Optional[str],
    product_name: Optional[str] = None,
) -> Dict[str, str]:
    """Map internal / Poppies ERP category code (and fallback product name) to official GrabMart VN category."""
    if raw_code and raw_code in GRAB_CATEGORY_MAPPING:
        return GRAB_CATEGORY_MAPPING[raw_code]

    u = str(raw_code or "").strip().upper()
    if u and u not in ("POPPIES_MASTER", "DEFAULT"):
        if any(k in u for k in ("BEER", "CIDER")):
            return GRAB_CATEGORY_MAPPING["BEER"]
        if any(k in u for k in ("WINE", "SPIRIT", "LIQUOR", "ALCOHOL")):
            return GRAB_CATEGORY_MAPPING["WINE_ALCOHOL"]
        if any(k in u for k in ("CHEESE",)):
            return GRAB_CATEGORY_MAPPING["CHEESE"]
        if any(k in u for k in ("YOGURT", "MILK")):
            return GRAB_CATEGORY_MAPPING["MILK_YOGURT"]
        if any(k in u for k in ("BUTTER", "CREAM", "DAIRY")):
            return GRAB_CATEGORY_MAPPING["DAIRY_DELI"]
        if "ICE_CREAM" in u:
            return GRAB_CATEGORY_MAPPING["ICE_CREAM"]
        if "FROZEN" in u:
            return GRAB_CATEGORY_MAPPING["FROZEN"]
        if "CANNED" in u:
            return GRAB_CATEGORY_MAPPING["CANNED"]
        if "EGG" in u:
            return GRAB_CATEGORY_MAPPING["EGGS"]
        if any(k in u for k in ("SEAFOOD", "FISH", "SHRIMP")):
            return GRAB_CATEGORY_MAPPING["SEAFOOD"]
        if any(k in u for k in ("MEAT", "BEEF", "PORK", "POULTRY", "CHICKEN", "HAM", "SAUSAGE", "PATE")):
            return GRAB_CATEGORY_MAPPING["SEAFOOD_MEAT"]
        if any(k in u for k in ("FRUIT",)) and "VEGETABLE" not in u and "VEGGIE" not in u and "SNACK" not in u:
            return GRAB_CATEGORY_MAPPING["FRUITS"]
        if any(k in u for k in ("VEGETABLE", "VEGGIE", "FRESH_PRODUCE", "SALAD", "MUSHROOM", "LEAF_VEG")):
            return GRAB_CATEGORY_MAPPING["FRUITS_VEGGIES"]
        if any(k in u for k in ("OIL", "VINEGAR")):
            return GRAB_CATEGORY_MAPPING["OILS_VINEGAR"]
        if any(k in u for k in ("CHILI", "KETCHUP", "SAUCE", "PICKLED")):
            return GRAB_CATEGORY_MAPPING["SAUCES"]
        if any(k in u for k in ("HERB", "SEASONING", "SPICE")):
            return GRAB_CATEGORY_MAPPING["SEASONINGS"]
        if any(k in u for k in ("JAM", "HONEY", "SYRUP", "BIRDS_NEST")):
            return GRAB_CATEGORY_MAPPING["HONEY_JAM"]
        if any(k in u for k in ("FLOUR", "SUGAR", "CAKE_DECOR")):
            return GRAB_CATEGORY_MAPPING["BAKING_INGREDIENTS"]
        if any(k in u for k in ("CHOCOLATE", "CACAO", "CANDY", "CANDIES")):
            return GRAB_CATEGORY_MAPPING["CHOCOLATE_CANDY"]
        if any(k in u for k in ("CAKE", "CRACKER", "BAKERY", "DESSERT")):
            return GRAB_CATEGORY_MAPPING["BAKERY_CAKES"]
        if any(k in u for k in ("SNACK",)):
            return GRAB_CATEGORY_MAPPING["SNACKS_DRIED"]
        if any(k in u for k in ("CEREAL", "OAT")):
            return GRAB_CATEGORY_MAPPING["CEREAL_GRAINS"]
        if any(k in u for k in ("BEAN", "NUT")):
            return GRAB_CATEGORY_MAPPING["BEANS_NUTS"]
        if "RICE" in u:
            return GRAB_CATEGORY_MAPPING["RICE"]
        if "COFFEE" in u:
            return GRAB_CATEGORY_MAPPING["COFFEE"]
        if "TEA" in u and "KOMBUCHA" not in u:
            return GRAB_CATEGORY_MAPPING["TEA"]
        if any(k in u for k in ("DRINK", "BEVERAGE", "SODA", "JUICE", "WATER", "COLA", "KOMBUCHA")):
            return GRAB_CATEGORY_MAPPING["WINE_BEVERAGES"]
        if any(k in u for k in ("PERSONALCARE", "PERSONAL_CARE", "COSMETIC", "BEAUTY")):
            return GRAB_CATEGORY_MAPPING["PERSONAL_CARE"]
        if any(k in u for k in ("CLEANER", "PAPER", "LAUNDRY", "WASHING", "HOUSEHOLD")):
            return GRAB_CATEGORY_MAPPING["HOME_CARE"]
        if any(k in u for k in ("KITCHEN", "TABLEWARE")):
            return GRAB_CATEGORY_MAPPING["KITCHEN"]
        if any(k in u for k in ("SUPER_FOOD", "SUPPLEMENT", "PROTEIN", "HEALTH")):
            return GRAB_CATEGORY_MAPPING["HEALTH"]
        if any(k in u for k in ("BABY", "MOM")):
            return GRAB_CATEGORY_MAPPING["BABY_MOM"]
        if "PET" in u:
            return GRAB_CATEGORY_MAPPING["PET_CARE"]
        if any(k in u for k in ("NOODLE", "PASTA")):
            return GRAB_CATEGORY_MAPPING["BAKERY_PANTRY"]

    by_name = _classify_grab_category_by_name(product_name)
    if by_name is not None:
        return by_name
    return GRAB_CATEGORY_MAPPING["DEFAULT"]


class GrabMartChannelAdapter(BaseChannelAdapter):
    """
    Channel Adapter implementation for GrabMart Vietnam Partner POS API (v1.1.3).
    Decoupled architecture conforming to Development SOP and ChannelRegistry.
    """

    @property
    def channel_code(self) -> str:
        return "GRABMART"

    @property
    def display_name(self) -> str:
        return "GrabMart VN"

    # ==========================================================================
    # 1. Menu & Catalog Synchronization (v1.1.3)
    # ==========================================================================

    async def build_catalog_menu(
        self,
        store_id: str,
        partner_store_id: str,
        partner_merchant_id: Optional[Any] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """
        Build GrabMart Menu v1.1.3 catalog payload from local database.
        Conforms strictly to GrabMart specifications:
        - partnerMerchantID matches the partner store ID (e.g. 10001)
        - categories and subCategories conform to List Mart Categories
        - sellingTimes, sequence, availableStatus, photos in VND minor units.
        """
        # Handle flexible argument order if db was passed positionally as 3rd arg
        if isinstance(partner_merchant_id, AsyncSession):
            db = partner_merchant_id
            partner_merchant_id = str(partner_store_id or "10001")
        elif not partner_merchant_id or not isinstance(partner_merchant_id, str):
            partner_merchant_id = str(partner_store_id or "10001")

        query = (
            select(Product, StoreInventory)
            .join(
                StoreInventory,
                (StoreInventory.product_id == Product.id) & (StoreInventory.store_id == store_id),
                isouter=True,
            )
            .options(selectinload(Product.category), defer(Product.metadata_json))
            .where(Product.is_active == True)
        )
        rows = []
        is_ch_active = True
        has_partner_pricing = True
        map_by_pid: Dict[str, Any] = {}
        if db:
            try:
                res = await db.execute(query)
                rows = res.all()
                is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
                    db=db,
                    raw_channel_code="GRAB",
                    product_ids=[str(r[0].id) for r in rows] if rows else None,
                )
            except Exception as ex:
                logger.error(f"Error querying DB for GrabMart catalog: {ex}")
                raise

        # Build category map: category -> subcategory -> items
        category_map: Dict[str, Dict[str, Any]] = {}
        seq = 1

        blocked_anomalies: List[Dict[str, Any]] = []
        if rows:
            # Sort enabled & real-photo online items first so curated online products always appear within GrabMart's 1,400/subCategory cap
            sorted_rows = sorted(
                rows,
                key=lambda r: (
                    0 if (not ((not is_ch_active) or (map_by_pid.get(str(r[0].id)) is not None and not map_by_pid[str(r[0].id)].is_enabled))) else 1,
                    0 if (r[0].image_url or "").strip() else 1,
                    0 if (r[1] and not r[1].is_out_of_stock and compute_channel_sellable_stock(r[1].available_stock, getattr(r[0], "conversion_rate", 1.0)) >= 1) else 1,
                    str(r[0].sku),
                ),
            )
            for product, inv in sorted_rows:
                if is_marketplace_blocked_kit(product, "GRAB"):
                    continue
                ch_map = map_by_pid.get(str(product.id))
                erp_price = (
                    float(ch_map.custom_price)
                    if (
                        has_partner_pricing
                        and ch_map is not None
                        and ch_map.custom_price is not None
                        and float(ch_map.custom_price) > 0
                    )
                    else float(product.base_price or 0)
                )
                conv_rate = getattr(product, "conversion_rate", 1.0)
                eff_price = compute_channel_sale_price(erp_price, conv_rate)
                price_int = int(round(eff_price))
                if price_int <= 0:
                    continue
                is_disabled_on_grab = (not is_ch_active) or (ch_map is not None and not ch_map.is_enabled)
                anomalous, anomaly_reason = is_anomalous_channel_price(
                    price_int, erp_price, conv_rate
                )
                if anomalous:
                    if not is_disabled_on_grab:
                        blocked_anomalies.append({
                            "sku": str(product.sku),
                            "blocked_price": price_int,
                            "raw_erp_price": erp_price,
                            "conversion_rate": float(conv_rate or 1.0),
                            "reason": anomaly_reason,
                        })
                    continue

                raw_code = product.category.code if product.category else "DEFAULT"
                mapping = _resolve_grab_category(raw_code, product.name)
                cat_id = mapping["cat_id"]
                cat_name = mapping["cat_name"]
                sub_id = mapping["sub_id"]
                sub_name = mapping["sub_name"]

                if cat_id not in category_map:
                    category_map[cat_id] = {
                        "id": cat_id,
                        "name": cat_name,
                        "sequence": len(category_map) + 1,
                        "availableStatus": "AVAILABLE",
                        "sellingTimeID": "standard_schedule",
                        "subCategories": {},
                    }
                if sub_id not in category_map[cat_id]["subCategories"]:
                    category_map[cat_id]["subCategories"][sub_id] = {
                        "id": sub_id,
                        "name": sub_name,
                        "sequence": len(category_map[cat_id]["subCategories"]) + 1,
                        "availableStatus": "AVAILABLE",
                        "sellingTimeID": "standard_schedule",
                        "items": [],
                    }

                if len(category_map[cat_id]["subCategories"][sub_id]["items"]) >= 1400:
                    continue

                raw_stock = (
                    compute_channel_sellable_stock(inv.available_stock, conv_rate)
                    if (inv and inv.available_stock is not None)
                    else 0
                )
                is_available = (
                    "AVAILABLE"
                    if (inv and not inv.is_out_of_stock and raw_stock > 0 and not is_disabled_on_grab)
                    else "UNAVAILABLE"
                )
                stock_qty = raw_stock if is_available == "AVAILABLE" else 0

                img_url = (product.image_url or "").strip()
                if img_url.startswith("http://product.hstatic.net/"):
                    img_url = "https://" + img_url[len("http://"):]
                photos = [img_url] if img_url.startswith("https://") else [
                    "https://ump.namanmarket.com/static/images/product-placeholder.jpg"
                ]

                eff_name_vi, eff_name_en = resolve_channel_product_names(product, ch_map)
                clean_name = eff_name_vi.strip()[:80]
                clean_name_en = eff_name_en.strip()[:80] if eff_name_en else None
                clean_desc = (product.description or product.name or clean_name).strip()[:2000]

                clean_barcode = str(product.barcode).strip() if product.barcode else ""
                item = GrabMenuItem(
                    id=str(product.sku),
                    name=clean_name,
                    nameTranslation={"en": clean_name_en} if clean_name_en else None,
                    sequence=seq,
                    price=price_int,
                    availableStatus=is_available,
                    maxStock=max(0, stock_qty),
                    photos=photos,
                    barcodes=[clean_barcode] if clean_barcode else [],
                    description=clean_desc,
                    sellingTimeID="standard_schedule",
                )
                seq += 1
                category_map[cat_id]["subCategories"][sub_id]["items"].append(item)


        # Assemble Categories
        categories_output: List[GrabCategory] = []
        for cat in category_map.values():
            sub_list: List[GrabSubcategory] = []
            for sub in cat["subCategories"].values():
                sub_list.append(
                    GrabSubcategory(
                        id=sub["id"],
                        name=sub["name"],
                        sequence=sub["sequence"],
                        availableStatus=sub["availableStatus"],
                        sellingTimeID=sub["sellingTimeID"],
                        items=sub["items"],
                    )
                )
            categories_output.append(
                GrabCategory(
                    id=cat["id"],
                    name=cat["name"],
                    sequence=cat["sequence"],
                    availableStatus=cat["availableStatus"],
                    sellingTimeID=cat["sellingTimeID"],
                    subCategories=sub_list,
                )
            )

        # Define Standard Selling Time (06:00 to 22:00 local time daily)
        service_hours = GrabServiceHours(
            mon=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            tue=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            wed=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            thu=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            fri=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            sat=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
            sun=GrabDaySchedule(openPeriodType="OpenPeriod", periods=[GrabSellingPeriod()]),
        )
        selling_times = [
            GrabSellingTime(
                id="standard_schedule",
                name="Nam An Daily Schedule",
                startTime="2024-01-01 00:00:00",
                endTime="2030-12-31 23:59:59",
                serviceHours=service_hours,
            )
        ]

        payload = GrabMartMenuPayload(
            merchantID=partner_store_id,
            partnerMerchantID=partner_merchant_id or "10001",
            currency=GrabCurrency(code="VND", symbol="₫", exponent=0),
            sellingTimes=selling_times,
            categories=categories_output,
        )

        menu_dict = payload.model_dump(exclude_none=True)
        if blocked_anomalies and db is not None:
            await log_price_anomalies_blocked(
                db=db,
                module="GRABMART",
                endpoint="/partner/v1/merchant/menu",
                http_method="GET",
                anomalies=blocked_anomalies,
                store_id=store_id,
                log_fn=error_service.log_error,
            )
        if rows:
            _store_menu_cache[partner_store_id] = menu_dict
            _store_menu_cache_ts[partner_store_id] = time.time()
        return menu_dict

    async def sync_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession,
    ) -> SyncResult:
        """
        Generate GrabMart v1.1.3 menu and notify GrabMart to pull/update menu.
        Endpoint: POST /partner/v1/merchant/menu/notification
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "menu_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ thực đơn {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message="Tính năng 'Đồng bộ thực đơn' cho GrabMart hiện đang TẮT trong cài đặt quản trị.",
            )

        grab_merchant_id, partner_merchant_id = resolve_grab_outlet_ids(partner_store_id)
        try:
            menu_data = await self.build_catalog_menu(
                store_id=store_id,
                partner_store_id=grab_merchant_id,
                partner_merchant_id=partner_merchant_id,
                db=db,
            )
            total_items = sum(
                len(sub.get("items", []))
                for cat in menu_data.get("categories", [])
                for sub in cat.get("subCategories", [])
            )

            if total_items == 0:
                logger.warning(f"GrabMart menu sync aborted for store {store_id}: no catalog items found.")
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="MENU",
                    success=False,
                    total_synced=0,
                    message=f"Không có sản phẩm nào trong danh mục cho chi nhánh {store_id}; hủy đồng bộ menu.",
                )

            # Notify GrabMart that new menu is ready using real Grab merchantID (respecting 409 cooldown)
            now_mono = time.monotonic()
            remaining_cooldown = _menu_notify_cooldown_until.get(grab_merchant_id, 0.0) - now_mono
            if remaining_cooldown > 0:
                retry_sec = int(math.ceil(remaining_cooldown))
                logger.info(
                    f"Bỏ qua gửi notify menu GrabMart cho {grab_merchant_id} do đang trong thời gian chờ 409 ({retry_sec}s)."
                )
                notify_resp = {
                    "status": "cooldown_skipped",
                    "retry_after_seconds": retry_sec,
                }
            else:
                try:
                    notify_resp = await grabmart_client.notify_menu_update(merchant_id=grab_merchant_id)
                except Exception as notify_ex:
                    err_txt = str(notify_ex)
                    err_lower = err_txt.lower()
                    if "409" in err_txt or "too frequently" in err_lower or "retry after" in err_lower:
                        match = _RETRY_AFTER_RE.search(err_txt)
                        parsed_retry = int(match.group(1)) if match else int(DEFAULT_MENU_NOTIFY_COOLDOWN_SECONDS)
                        clamped_retry = max(60, min(600, parsed_retry))
                        _menu_notify_cooldown_until[grab_merchant_id] = time.monotonic() + float(clamped_retry)
                    logger.warning(
                        f"Outbound notification to GrabMart returned: {notify_ex}. "
                        f"Menu is cached in NAM-UMP and ready for GrabMart pull."
                    )
                    notify_resp = {
                        "status": "cached_and_ready_for_pull",
                        "note": str(notify_ex),
                    }

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=True,
                total_synced=total_items,
                message=f"Đã chuẩn bị {total_items} sản phẩm và gửi thông báo đồng bộ cho GrabMart (Outlet: {grab_merchant_id})",
                details={"notification_response": notify_resp, "grab_merchant_id": grab_merchant_id, "partner_merchant_id": partner_merchant_id},
            )
        except Exception as ex:
            err_detail = f"{type(ex).__name__}: {ex}" if str(ex).strip() else type(ex).__name__
            logger.error(f"Lỗi khi đồng bộ menu GrabMart (Store {store_id}): {err_detail}")
            if db is not None:
                try:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await error_service.log_error(
                        db=db,
                        error_code="GRABMART_SYNC_MENU_ERROR",
                        message=f"Lỗi khi đồng bộ menu GrabMart chi nhánh {store_id}: {err_detail}",
                        severity=ErrorSeverity.ERROR,
                        module="GRABMART",
                        stack_trace=traceback.format_exc(),
                        endpoint="/partner/v1/merchant/menu/notification",
                        http_method="POST",
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message=f"Lỗi đồng bộ menu GrabMart: {err_detail}",
            )

    def get_cached_menu(self, merchant_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve pre-built menu from cache for GrabMart GET webhook (respecting TTL if timestamped)."""
        cached = _store_menu_cache.get(merchant_id)
        if cached is None:
            return None
        cached_at = _store_menu_cache_ts.get(merchant_id)
        if cached_at is not None and (time.time() - cached_at) > MENU_CACHE_TTL_SECONDS:
            _store_menu_cache.pop(merchant_id, None)
            _store_menu_cache_ts.pop(merchant_id, None)
            return None
        return cached

    def invalidate_cached_menu(self, *keys: str) -> None:
        """Evict cached menus when prices or inventory change."""
        for k in keys:
            if k:
                _store_menu_cache.pop(k, None)
                _store_menu_cache_ts.pop(k, None)

    # ==========================================================================
    # 2. Inventory / Stock Synchronization
    # ==========================================================================

    async def sync_inventory(
        self,
        store_id: str,
        partner_store_id: str,
        stock_items: List[Dict[str, Any]],
        db: AsyncSession,
    ) -> SyncResult:
        """
        Batch update item stock and availability status on GrabMart.
        Conforms to GrabMart rule: maxStock must be 0 if UNAVAILABLE, > 0 if AVAILABLE.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "stock_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ tồn kho {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message="Tính năng 'Đồng bộ tồn kho' cho GrabMart hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            governed_items = await apply_channel_governance_to_stock_items(
                db=db, raw_channel_code="GRAB", stock_items=stock_items
            )
            blocked_anomalies: List[Dict[str, Any]] = []
            items_payload = []
            for itm in governed_items:
                anom = itm.pop("_price_anomaly", None)
                if isinstance(anom, dict):
                    blocked_anomalies.append(anom)
                sku_id = str(itm.get("sku") or itm.get("product_id"))
                is_out = itm.get("is_out_of_stock", False)
                stock_qty = max(0, int(itm.get("available_stock", 10)))
                raw_price = itm.get("price")
                price_val: Optional[int] = None
                if raw_price is not None:
                    rounded_p = int(round(float(raw_price)))
                    if rounded_p >= int(MIN_SAFE_CHANNEL_PRICE_VND):
                        price_val = rounded_p
                    elif rounded_p > 0:
                        blocked_anomalies.append({
                            "sku": sku_id,
                            "blocked_price": rounded_p,
                            "reason": "below_min_channel_price",
                        })
                items_payload.append({
                    "id": sku_id,
                    "price": price_val,
                    "availableStatus": "UNAVAILABLE" if is_out or stock_qty <= 0 else "AVAILABLE",
                    "maxStock": 0 if is_out or stock_qty <= 0 else stock_qty,
                })

            grab_merchant_id, partner_merchant_id = resolve_grab_outlet_ids(partner_store_id)
            self.invalidate_cached_menu(grab_merchant_id, partner_merchant_id, partner_store_id)

            response = await grabmart_client.batch_update_items(
                merchant_id=grab_merchant_id,
                items=items_payload,
            )

            if blocked_anomalies and db is not None:
                await log_price_anomalies_blocked(
                    db=db,
                    module="GRABMART",
                    endpoint="/partner/v1/menu",
                    http_method="PUT",
                    anomalies=blocked_anomalies,
                    store_id=store_id,
                    log_fn=error_service.log_error,
                )

            if db is not None:
                try:
                    await error_service.auto_resolve_by_code(
                        db=db,
                        module="GRABMART",
                        error_code="GRABMART_SYNC_STOCK_ERROR",
                        resolution_notes=f"Đồng bộ tồn kho GrabMart ({grab_merchant_id}) đã hoạt động bình thường trở lại.",
                    )
                except Exception as rec_ex:
                    logger.debug(f"Auto-resolve skipped for GRABMART_SYNC_STOCK_ERROR: {rec_ex}")

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=True,
                total_synced=len(items_payload),
                message=f"Đã cập nhật tồn kho/giá {len(items_payload)} sản phẩm lên GrabMart ({grab_merchant_id})",
                details={"api_response": response, "grab_merchant_id": grab_merchant_id},
            )
        except Exception as ex:
            err_str = str(ex)
            if "404 Not Found" in err_str or "409 Conflict" in err_str:
                logger.warning(
                    f"GrabMart item update skipped ({'SKU chưa có trên menu Grab' if '404' in err_str else 'GrabMart đang xử lý bản cập nhật trước (409)'}) "
                    f"cho Store {store_id}: {err_str}"
                )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=0,
                    message=f"GrabMart bỏ qua cập nhật tức thời ({'404 SKU không thuộc menu' if '404' in err_str else '409 đang đồng bộ'}).",
                )
            logger.error(f"Lỗi khi cập nhật tồn kho GrabMart: {err_str}")
            if db is not None:
                try:
                    await error_service.log_error(
                        db=db,
                        error_code="GRABMART_SYNC_STOCK_ERROR",
                        message=f"Lỗi khi cập nhật tồn kho GrabMart (Store {store_id}): {err_str}",
                        severity=ErrorSeverity.ERROR,
                        module="GRABMART",
                        stack_trace=traceback.format_exc(),
                        endpoint="/partner/v1/menu",
                        http_method="PUT",
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message=f"Lỗi cập nhật tồn kho GrabMart: {err_str}",
            )

    # ==========================================================================
    # 3. Inbound Webhook Handling (Submit Order & Order State)
    # ==========================================================================

    async def handle_order_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """
        Process GrabMart Submit Order Webhook.
        Converts GrabMart schema into UnifiedOrder and stores in PostgreSQL.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "order_webhook_enabled", db)
        if not enabled:
            logger.warning("Nhận webhook đơn hàng GrabMart nhưng tính năng 'Nhận đơn qua Webhook' đang TẮT.")
            return {
                "status": "REJECTED",
                "message": "Tính năng nhận webhook đơn hàng GrabMart hiện đang tạm dừng bởi Quản trị viên."
            }

        payload_dict = json.loads(raw_body.decode("utf-8"))
        webhook = GrabSubmitOrderWebhook(**payload_dict)

        channel_order_id = webhook.orderID
        partner_store_id = webhook.partnerMerchantID or webhook.merchantID

        receiver = webhook.receiver
        full_address = None
        cust_name = None
        cust_phone = None

        if receiver:
            if isinstance(receiver, dict):
                cust_name = receiver.get("name")
                cust_phone = receiver.get("phones")
                address_info = receiver.get("address")
            else:
                cust_name = getattr(receiver, "name", None)
                cust_phone = getattr(receiver, "phones", None)
                address_info = getattr(receiver, "address", None)

            if address_info:
                if isinstance(address_info, dict):
                    addr_str = address_info.get("address")
                    instr = address_info.get("deliveryInstruction")
                else:
                    addr_str = getattr(address_info, "address", None)
                    instr = getattr(address_info, "deliveryInstruction", None)
                full_address = addr_str
                if instr:
                    full_address = f"{addr_str} (Ghi chú giao: {instr})" if addr_str else f"Ghi chú giao: {instr}"

        auto_confirm = await channel_service.is_feature_enabled(self.channel_code, "auto_confirm_enabled", db)
        accepted_type = (
            webhook.orderAcceptedType
            or (webhook.featureFlags.orderAcceptedType if webhook.featureFlags else None)
            or "AUTO"
        )
        is_auto = auto_confirm or (accepted_type == "AUTO")
        initial_status = UnifiedOrderStatus.ACCEPTED if is_auto else UnifiedOrderStatus.PENDING

        exponent = (
            int(webhook.currency.exponent)
            if (webhook.currency and webhook.currency.exponent and int(webhook.currency.exponent) > 0)
            else 0
        )
        divisor = float(10 ** exponent) if exponent > 0 else 1.0

        price_obj = webhook.price or GrabOrderPrice()
        order_data = {
            "display_order_id": webhook.shortOrderNumber or channel_order_id[-6:],
            "initial_status": initial_status,
            "subtotal_amount": float(price_obj.subtotal or 0) / divisor,
            "discount_amount": float(price_obj.merchantFundPromo or 0) / divisor,
            "delivery_fee": float(price_obj.deliveryFee or 0) / divisor,
            "total_amount": float(price_obj.total or 0) / divisor,
            "customer_name": cust_name,
            "customer_phone": cust_phone,
            "delivery_address": full_address,
            "raw_payload": payload_dict,
        }

        items_data = []
        for itm in (webhook.items or []):
            raw_qty = 0 if itm.quantity is None else int(itm.quantity)
            if raw_qty <= 0:
                continue
            mods = list(itm.modifiers or [])
            mod_price = sum(
                float(getattr(m, "price", 0) or 0) * int(getattr(m, "quantity", 1) or 1)
                for m in mods
            )
            unit_price = (float(itm.price or 0) + mod_price) / divisor
            qty = raw_qty
            serialized_mods = [
                m.model_dump(exclude_none=True) if hasattr(m, "model_dump") else dict(m)
                for m in mods
            ] if mods else None
            item_entry: Dict[str, Any] = {
                "sku": itm.id,
                "item_name": itm.name or f"GrabMart Product {itm.id}",
                "quantity": qty,
                "unit_price": unit_price,
                "total_price": unit_price * qty,
                "notes": itm.specifications,
            }
            if serialized_mods:
                item_entry["modifiers"] = serialized_mods
            items_data.append(item_entry)

        order, created = await OrderService.create_or_get_inbound_order(
            channel_code=self.channel_code,
            partner_store_id=partner_store_id,
            channel_order_id=channel_order_id,
            order_data=order_data,
            items_data=items_data,
            db=db,
        )

        is_mex_edit = bool(webhook.featureFlags and webhook.featureFlags.isMexEditOrder)
        if not created and is_mex_edit:
            order = await OrderService.reconcile_edited_inbound_order(
                order_id=order.id,
                order_data=order_data,
                items_data=items_data,
                db=db,
                changed_by="GRABMART_WEBHOOK",
                note="Đơn hàng đã được cập nhật lại từ GrabMart (isMexEditOrder=true)",
            )

        if auto_confirm and initial_status == UnifiedOrderStatus.ACCEPTED and accepted_type == "MANUAL":
            try:
                await grabmart_client.accept_or_reject_order(
                    order_id=webhook.orderID,
                    to_state="Accepted",
                )
            except Exception as acc_ex:
                logger.warning(f"Failed to send auto-accept to GrabMart for manual order {webhook.orderID}: {acc_ex}")

        return {
            "status": "ACCEPTED",
            "orderID": order.channel_order_id,
            "shortOrderNumber": webhook.shortOrderNumber,
            "internal_order_code": order.order_code,
            "created": created,
        }

    async def handle_order_state_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """
        Process GrabMart Push Order State Webhook.
        Maps Grab states (DRIVER_ALLOCATED, COLLECTED, DELIVERED, CANCELLED) to UnifiedOrderStatus.
        """
        payload_dict = json.loads(raw_body.decode("utf-8"))
        state_webhook = GrabPushOrderStateWebhook(**payload_dict)

        # 1. Resolve Channel (Canonical GRAB + Legacy GRABMART aware)
        channel_stmt = select(Channel).where(
            Channel.code.in_(get_channel_family_codes(self.channel_code))
        )
        channel_res = await db.execute(channel_stmt)
        channel = await resolve_channel_from_db_result(channel_res, self.channel_code)
        if not channel:
            return {"status": "ERROR", "message": "GrabMart channel not registered"}

        # 2. Find Order by channel_order_id
        order_stmt = select(UnifiedOrder).where(
            UnifiedOrder.channel_id == channel.id,
            UnifiedOrder.channel_order_id == state_webhook.orderID,
        )
        order_res = await db.execute(order_stmt)
        order = order_res.scalar_one_or_none()

        if not order:
            logger.warning(f"GrabMart state update received for unknown order: {state_webhook.orderID}")
            return {"status": "ORDER_NOT_FOUND", "orderID": state_webhook.orderID}

        # 3. Map GrabMart state to UnifiedOrderStatus
        state_str = (state_webhook.state or "").strip().upper()
        state_map = {
            "ACCEPTED": UnifiedOrderStatus.ACCEPTED,
            "DRIVER_ALLOCATED": order.status,  # Order remains in current status; track driver ETA
            "DRIVER_ARRIVED": order.status,
            "COLLECTED": UnifiedOrderStatus.PICKED_UP,
            "DELIVERED": UnifiedOrderStatus.DELIVERED,
            "CANCELLED": UnifiedOrderStatus.CANCELLED,
            "FAILED": UnifiedOrderStatus.CANCELLED,
        }
        target_status = state_map.get(state_str, order.status)
        reason_note = state_webhook.message or state_webhook.code or f"GrabMart state: {state_webhook.state}"

        if state_webhook.driverETA:
            reason_note += f" (Tài xế đến trong {state_webhook.driverETA}s)"

        if state_str in ("DRIVER_ALLOCATED", "DRIVER_ARRIVED"):
            raw_payload = dict(order.raw_payload) if isinstance(getattr(order, "raw_payload", None), dict) else {}
            raw_payload["last_grab_state"] = state_str
            raw_payload["last_state_note"] = reason_note
            if state_webhook.driverETA is not None:
                raw_payload["driverETA"] = state_webhook.driverETA
            order.raw_payload = raw_payload
            if target_status == order.status and db is not None:
                await db.commit()

        if target_status != order.status:
            if OrderService.is_valid_transition(order.status, target_status):
                await OrderService.update_order_status(
                    order_id=order.id,
                    payload=OrderStatusUpdateSchema(
                        new_status=target_status,
                        note=reason_note,
                        changed_by="GRABMART_WEBHOOK",
                        cancellation_reason=reason_note if target_status == UnifiedOrderStatus.CANCELLED else None,
                    ),
                    db=db,
                    sync_to_channel=False,  # Already from channel
                )
            else:
                logger.info(
                    f"Bỏ qua webhook trạng thái GrabMart cũ/ngoài thứ tự cho đơn {state_webhook.orderID}: "
                    f"{order.status.value} -> {target_status.value}"
                )

        return {
            "status": "OK",
            "orderID": state_webhook.orderID,
            "internal_order_code": order.order_code,
            "state": state_webhook.state,
        }

    # ==========================================================================
    # 4. Outbound Order Lifecycle Operations
    # ==========================================================================

    @staticmethod
    def _parse_cancel_code(reason: Optional[str]) -> int:
        """Extract GrabMart cancelCode (1001..1004) from reason string if present, defaulting to 1001."""
        if not reason:
            return 1001
        m = re.search(r"\b(100[1-4])\b", str(reason))
        if m:
            return int(m.group(1))
        return 1001

    async def update_order_status(
        self,
        channel_order_id: str,
        partner_store_id: str,
        new_status: UnifiedOrderStatus,
        db: AsyncSession,
        reason: Optional[str] = None,
        order: Optional[UnifiedOrder] = None,
    ) -> bool:
        """
        Send state transition from Nam An Merchant Portal to GrabMart.
        - ACCEPTED -> POST /partner/v1/order/prepare (Accepted)
        - READY -> POST /partner/v1/orders/mark (markStatus: 1)
        - CANCELLED (from PENDING) -> POST /partner/v1/order/prepare (Rejected), fallback to PUT /partner/v1/order/cancel
        - CANCELLED -> PUT /partner/v1/order/cancel (cancelCode: 1001..1004)
        """
        try:
            if new_status == UnifiedOrderStatus.ACCEPTED:
                await grabmart_client.accept_or_reject_order(channel_order_id, to_state="Accepted")
            elif new_status == UnifiedOrderStatus.READY:
                await grabmart_client.mark_order_ready(channel_order_id)
            elif new_status == UnifiedOrderStatus.CANCELLED:
                grab_merchant_id, _ = resolve_grab_outlet_ids(partner_store_id)
                cancel_code = self._parse_cancel_code(reason)

                ord_obj = order
                if ord_obj is None and db is not None:
                    try:
                        ord_res = await db.execute(
                            select(UnifiedOrder).where(UnifiedOrder.channel_order_id == channel_order_id)
                        )
                        ord_obj = ord_res.scalar_one_or_none()
                        if inspect.iscoroutine(ord_obj):
                            ord_obj = await ord_obj
                    except Exception:
                        ord_obj = None

                is_pending = (
                    (ord_obj is not None and getattr(ord_obj, "status", None) == UnifiedOrderStatus.PENDING)
                    or (reason is not None and "rejected" in str(reason).lower())
                )
                if is_pending:
                    try:
                        await grabmart_client.accept_or_reject_order(
                            order_id=channel_order_id,
                            to_state="Rejected",
                        )
                    except Exception:
                        await grabmart_client.cancel_order(
                            order_id=channel_order_id,
                            merchant_id=grab_merchant_id,
                            cancel_code=cancel_code,
                        )
                else:
                    await grabmart_client.cancel_order(
                        order_id=channel_order_id,
                        merchant_id=grab_merchant_id,
                        cancel_code=cancel_code,
                    )
            return True
        except Exception as ex:
            logger.error(f"Lỗi khi gửi cập nhật trạng thái lên GrabMart: {str(ex)}")
            if db is not None:
                try:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await error_service.log_error(
                        db=db,
                        error_code="GRABMART_SYNC_ORDER_STATUS_ERROR",
                        message=f"Lỗi gửi cập nhật trạng thái đơn {channel_order_id} sang '{new_status.value}' lên GrabMart: {str(ex)}",
                        severity=ErrorSeverity.ERROR,
                        module="GRABMART",
                        stack_trace=traceback.format_exc(),
                        endpoint="/partner/v1/orders/mark" if new_status == UnifiedOrderStatus.READY else "/partner/v1/order/prepare",
                        http_method="POST",
                        request_payload={"order_id": channel_order_id, "partner_store_id": partner_store_id, "new_status": new_status.value, "error": str(ex)},
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return False

    async def edit_order(
        self,
        channel_order_id: str,
        partner_store_id: str,
        items: List[Dict[str, Any]],
        db: AsyncSession,
        only_recalculate: bool = False,
    ) -> Dict[str, Any]:
        """
        Translate internal OrderService item edit directives into GrabMart
        `PUT /partner/v1/orders/{orderID}` payload and invoke GrabMartClient.
        """
        if not items:
            raise ValidationError("Danh sách món gửi GrabMart không được để trống.")

        existing_items: List[Dict[str, Any]] = []
        added_items: List[Dict[str, Any]] = []
        non_deleted_count = 0

        for entry in items:
            status_val = str(entry.get("status") or "UNCHANGED").strip().upper()
            if status_val not in ("UNCHANGED", "UPDATED", "DELETED", "ADDED"):
                raise ValidationError(f"Trạng thái chỉnh sửa món '{status_val}' không hợp lệ cho GrabMart.")

            qty_val = 0 if status_val == "DELETED" else int(entry.get("quantity") or 1)
            if status_val != "DELETED":
                if qty_val < 1:
                    raise ValidationError("Số lượng món không bị xóa phải >= 1.")
                non_deleted_count += 1

            is_ext = bool(entry.get("is_external_item_id")) or (status_val == "ADDED")
            item_id = (
                str(entry.get("sku") or "").strip()
                if is_ext
                else str(entry.get("grab_item_id") or entry.get("sku") or "").strip()
            )
            if not item_id:
                raise ValidationError("Thiếu itemID/SKU để gửi yêu cầu chỉnh sửa lên GrabMart.")

            grab_item: Dict[str, Any] = {
                "itemID": item_id,
                "status": "UPDATED" if status_val == "UNCHANGED" else status_val,
                "quantity": qty_val,
                "isExternalItemID": is_ext,
            }
            if status_val != "ADDED":
                adj_price = entry.get("adjusted_price_in_min")
                adj_weight = entry.get("adjusted_weight")
                if adj_price is not None or adj_weight is not None:
                    if not entry.get("sold_by_weight"):
                        raise ValidationError(f"Chỉ món cân ký (soldByWeight=true) mới được sửa giá/khối lượng: {item_id}")
                    if adj_price is not None:
                        grab_item["adjustedPriceInMin"] = int(adj_price)
                    if adj_weight is not None:
                        grab_item["adjustedWeight"] = float(adj_weight)

            if status_val == "ADDED":
                added_items.append(grab_item)
            else:
                existing_items.append(grab_item)

        if non_deleted_count == 0:
            raise ValidationError("Không thể xóa toàn bộ sản phẩm trong đơn GrabMart (cần ít nhất 1 món).")

        grab_payload_items = [*existing_items, *added_items]
        return await grabmart_client.edit_order(
            order_id=channel_order_id,
            items=grab_payload_items,
            only_recalculate=only_recalculate,
        )

    # ==========================================================================
    # 5. Stale Order State Reconciliation (GrabMart Partner API Catch-Up)
    # ==========================================================================

    async def reconcile_stale_orders(
        self,
        db: AsyncSession,
        min_age_minutes: int = 15,
        limit: int = 100,
        store_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query GrabMart Partner API for non-terminal GrabMart orders older than `min_age_minutes`
        and reconcile their local status when webhooks were missed or delayed.
        Preserves GrabMart's historical `completeTime` on `completed_at`.
        """
        channel_res = await db.execute(
            select(Channel).where(Channel.code.in_(get_channel_family_codes(self.channel_code)))
        )
        channel_ids = [ch.id for ch in channel_res.scalars().all() if getattr(ch, "id", None)]
        if not channel_ids:
            return {"checked": 0, "updated": 0, "unchanged": 0, "errors": [], "details": []}

        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(minutes=max(0, int(min_age_minutes)))
        safe_limit = max(1, int(limit))

        order_stmt = (
            select(UnifiedOrder)
            .options(selectinload(UnifiedOrder.store), selectinload(UnifiedOrder.channel))
            .where(
                UnifiedOrder.channel_id.in_(channel_ids),
                UnifiedOrder.status.not_in([UnifiedOrderStatus.DELIVERED, UnifiedOrderStatus.CANCELLED]),
                UnifiedOrder.created_at <= cutoff,
            )
        )
        if store_id:
            order_stmt = order_stmt.where(UnifiedOrder.store_id == store_id)
        order_stmt = order_stmt.order_by(UnifiedOrder.created_at.asc()).limit(safe_limit)
        orders = list((await db.execute(order_stmt)).scalars().all())
        if not orders:
            return {"checked": 0, "updated": 0, "unchanged": 0, "errors": [], "details": []}

        mapping_res = await db.execute(
            select(StoreChannelMapping).where(
                StoreChannelMapping.channel_id.in_(channel_ids),
                StoreChannelMapping.is_active == True,
            )
        )
        mapping_by_store_id: Dict[str, str] = {}
        for mapping in mapping_res.scalars().all():
            if mapping.store_id and mapping.partner_store_id and mapping.store_id not in mapping_by_store_id:
                mapping_by_store_id[mapping.store_id] = str(mapping.partner_store_id).strip()

        orders_by_merchant: Dict[str, List[UnifiedOrder]] = {}
        errors: List[Dict[str, Any]] = []
        details: List[Dict[str, Any]] = []
        checked = 0
        updated = 0
        unchanged = 0

        for order in orders:
            ch_order_id = str(getattr(order, "channel_order_id", "") or "").strip()
            if not ch_order_id:
                errors.append({
                    "order_id": order.id,
                    "order_code": order.order_code,
                    "error": "missing_channel_order_id",
                })
                continue

            merchant_id = ""
            raw_payload = getattr(order, "raw_payload", None)
            if isinstance(raw_payload, dict):
                raw_mid = str(raw_payload.get("merchantID") or "").strip()
                if raw_mid:
                    merchant_id = resolve_grab_outlet_ids(raw_mid)[0]

            if not merchant_id and order.store_id in mapping_by_store_id:
                merchant_id = resolve_grab_outlet_ids(mapping_by_store_id[order.store_id])[0]

            if not merchant_id and order.store is not None:
                store_code = str(getattr(order.store, "code", "") or "").strip()
                if store_code in GRAB_MERCHANT_BY_STORE_CODE:
                    merchant_id = GRAB_MERCHANT_BY_STORE_CODE[store_code]

            if not merchant_id:
                errors.append({
                    "order_id": order.id,
                    "order_code": order.order_code,
                    "channel_order_id": ch_order_id,
                    "error": "unresolved_grab_merchant_id",
                })
                continue

            orders_by_merchant.setdefault(merchant_id, []).append(order)

        for merchant_id, orders_group in orders_by_merchant.items():
            order_snapshots = [
                (
                    o.id,
                    o.order_code,
                    str(o.channel_order_id).strip(),
                    o.status,
                    o.created_at,
                )
                for o in orders_group
            ]
            try:
                grab_orders = await grabmart_client.get_orders_by_ids(
                    merchant_id=merchant_id,
                    order_ids=[snap[2] for snap in order_snapshots],
                )
            except Exception as ex:
                logger.warning(f"GrabMart batch lookup failed for merchant {merchant_id}: {ex}")
                errors.append({
                    "merchant_id": merchant_id,
                    "order_ids": [snap[2] for snap in order_snapshots],
                    "error": str(ex),
                })
                continue

            grab_by_id: Dict[str, Dict[str, Any]] = {}
            for item in grab_orders:
                if isinstance(item, dict):
                    gid = str(item.get("orderID") or "").strip()
                    if gid:
                        grab_by_id[gid] = item

            for oid, ocode, ch_oid, current_status, created_at in order_snapshots:
                checked += 1
                grab_order = grab_by_id.get(ch_oid)
                if not grab_order:
                    unchanged += 1
                    continue

                grab_state = str(grab_order.get("orderState") or grab_order.get("state") or "").strip().upper()
                target_status = GRAB_ORDER_STATE_MAP.get(grab_state)
                if (
                    target_status is None
                    or target_status == current_status
                    or not OrderService.is_valid_transition(current_status, target_status)
                ):
                    unchanged += 1
                    continue

                completed_at_override: Optional[datetime] = None
                if target_status == UnifiedOrderStatus.DELIVERED:
                    completed_at_override = _parse_grab_iso_datetime(grab_order.get("completeTime"))
                    created_dt = _parse_grab_iso_datetime(created_at)
                    if (
                        completed_at_override is None
                        and created_dt is not None
                        and created_dt < (now_utc - timedelta(hours=12))
                    ):
                        completed_at_override = created_dt

                reason_note = f"Đối soát tự động GrabMart API (orderState={grab_state})"
                cancel_reason = (
                    f"GrabMart đối soát: {grab_state}"
                    if target_status == UnifiedOrderStatus.CANCELLED
                    else None
                )
                try:
                    await OrderService.update_order_status(
                        order_id=oid,
                        payload=OrderStatusUpdateSchema(
                            new_status=target_status,
                            note=reason_note,
                            changed_by="GRABMART_RECONCILER",
                            cancellation_reason=cancel_reason,
                        ),
                        db=db,
                        sync_to_channel=False,
                        completed_at_override=completed_at_override,
                    )
                    updated += 1
                    details.append({
                        "order_id": oid,
                        "order_code": ocode,
                        "channel_order_id": ch_oid,
                        "merchant_id": merchant_id,
                        "from_status": current_status.value,
                        "to_status": target_status.value,
                        "grab_state": grab_state,
                        "complete_time": completed_at_override.isoformat() if completed_at_override else None,
                    })
                except Exception as ex:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    logger.warning(f"GrabMart reconcile update failed for {ocode} ({ch_oid}): {ex}")
                    errors.append({
                        "order_id": oid,
                        "order_code": ocode,
                        "channel_order_id": ch_oid,
                        "merchant_id": merchant_id,
                        "error": str(ex),
                    })

        return {
            "checked": checked,
            "updated": updated,
            "unchanged": unchanged,
            "errors": errors,
            "details": details,
        }

