import random
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple


FIRST_NAMES_LAST = [
    "Nguyễn", "Trần", "Lê", "Phạm", "Hoàng", "Huỳnh", "Phan", "Vũ", "Võ",
    "Đặng", "Bùi", "Đỗ", "Hồ", "Ngô", "Dương", "Lý", "Đinh", "Đoàn", "Trương",
]

MIDDLE_NAMES = [
    "Minh", "Hoàng", "Thanh", "Ngọc", "Thị", "Văn", "Quốc", "Gia", "Khánh",
    "Anh", "Bảo", "Phương", "Thùy", "Hữu", "Đức", "Quang", "Nhật", "Kim", "Mỹ",
]

GIVEN_NAMES = [
    "An", "Bình", "Châu", "Dũng", "Duy", "Giang", "Hà", "Hải", "Hân", "Hiếu",
    "Hòa", "Hùng", "Huy", "Hương", "Khang", "Khoa", "Kiên", "Lan", "Linh", "Long",
    "Mai", "My", "Nam", "Nga", "Ngân", "Nghĩa", "Nhung", "Nhi", "Phong", "Phúc",
    "Phượng", "Quân", "Quỳnh", "Sơn", "Tâm", "Tân", "Thảo", "Thắng", "Thịnh",
    "Thu", "Thư", "Tiến", "Trang", "Trinh", "Trung", "Tú", "Tuấn", "Tùng", "Uyên",
    "Vân", "Việt", "Vinh", "Vy", "Yến",
]

HCMC_LOCATIONS: List[Tuple[str, str, List[str]]] = [
    ("Quận 1", "Phường Bến Nghé", ["Lê Thánh Tôn", "Hai Bà Trưng", "Nguyễn Du", "Pasteur", "Đồng Khởi"]),
    ("Quận 1", "Phường Đa Kao", ["Nguyễn Đình Chiểu", "Đinh Tiên Hoàng", "Mạc Đĩnh Chi", "Nguyễn Bỉnh Khiêm"]),
    ("Quận 3", "Phường Võ Thị Sáu", ["Nam Kỳ Khởi Nghĩa", "Võ Văn Tần", "Nguyễn Thị Minh Khai", "Trần Quốc Thảo"]),
    ("Thành phố Thủ Đức", "Phường Thảo Điền", ["Xuân Thủy", "Quốc Hương", "Nguyễn Văn Hưởng", "Thảo Điền", "Trần Ngọc Diện"]),
    ("Thành phố Thủ Đức", "Phường An Phú", ["Song Hành", "Mai Chí Thọ", "Lương Định Của", "Vũ Tông Phan"]),
    ("Quận 7", "Phường Tân Phong", ["Nguyễn Văn Linh", "Nguyễn Đức Cảnh", "Tôn Dật Tiên", "Phạm Văn Nghị"]),
    ("Quận 7", "Phường Tân Phú", ["Nguyễn Lương Bằng", "Hoàng Văn Thái", "Trần Văn Trà", "Phú Thuận"]),
    ("Quận Bình Thạnh", "Phường 22", ["Nguyễn Hữu Cảnh", "Điện Biên Phủ", "Ngô Tất Tố", "Xô Viết Nghệ Tĩnh"]),
    ("Quận Phú Nhuận", "Phường 15", ["Nguyễn Văn Trỗi", "Phan Xích Long", "Huỳnh Văn Bánh", "Trường Sa"]),
]

DRY_RUN_PLACEHOLDER_PHONE = "0000000000"


def _strip_accents_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    no_marks = no_marks.replace("đ", "d").replace("Đ", "D")
    return re.sub(r"[^a-z0-9]+", "", no_marks.lower())


def normalize_phone_number(raw: Any) -> Optional[str]:
    """Normalize a SuperAdmin-supplied phone number to clean digits (e.g. `09xxxxxxxx`)."""
    s = re.sub(r"[\s\.\-\(\)]+", "", str(raw or "").strip())
    if not s:
        return None
    if s.startswith("+84"):
        s = "0" + s[3:]
    elif s.startswith("84") and len(s) in (10, 11):
        s = "0" + s[2:]
    if not re.fullmatch(r"\d{8,15}", s):
        return None
    return s


def normalize_phone_pool(raw_phones: Sequence[Any]) -> List[str]:
    """Clean, validate, and deduplicate SuperAdmin-supplied owned phone numbers."""
    seen = set()
    cleaned: List[str] = []
    for item in raw_phones or []:
        norm = normalize_phone_number(item)
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def build_decoy_order_payload(
    *,
    owned_phone_pool: Sequence[str],
    catalog_variants: Sequence[Dict[str, Any]],
    dry_run: bool = False,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    """
    Build a realistic Haravan order payload using ONLY SuperAdmin-owned phone numbers
    (`owned_phone_pool`) and non-deliverable RFC 2606 `.invalid` synthetic emails.

    Safety invariants (hard-enforced):
    - Live mode (`dry_run=False`) refuses to run if `owned_phone_pool` is empty.
    - `inventory_behaviour` is always `"bypass"` so real Haravan stock is NEVER decremented.
    - `send_receipt` and `send_fulfillment_receipt` are always `False`.
    - No obvious decoy tags or notes are written to Haravan (UMP tracks decoys privately by ID).
    """
    r = rng or random.Random()
    clean_pool = normalize_phone_pool(owned_phone_pool)
    if not dry_run and not clean_pool:
        raise ValueError(
            "Danh sách SĐT sở hữu (owned_phone_pool) đang trống. "
            "Bắt buộc cung cấp danh sách SĐT trước khi tạo đơn live."
        )
    if not catalog_variants:
        raise ValueError("Không có biến thể sản phẩm Haravan hợp lệ để tạo đơn.")

    phone = r.choice(clean_pool) if clean_pool else DRY_RUN_PLACEHOLDER_PHONE

    last_name = r.choice(FIRST_NAMES_LAST)
    middle_name = r.choice(MIDDLE_NAMES)
    given_name = r.choice(GIVEN_NAMES)
    first_name = f"{middle_name} {given_name}"
    full_name = f"{last_name} {first_name}"

    email_slug = _strip_accents_ascii(f"{last_name}{given_name}") or "khachhang"
    email = f"{email_slug}.{r.randint(1000, 9999)}@naman-decoy.invalid"

    district, ward, streets = r.choice(HCMC_LOCATIONS)
    street = r.choice(streets)
    house_no = r.randint(12, 488)
    address1 = f"{house_no} {street}"

    max_items = min(3, len(catalog_variants))
    num_items = r.randint(1, max_items)
    chosen_variants = r.sample(list(catalog_variants), k=num_items)

    line_items: List[Dict[str, Any]] = []
    for v in chosen_variants:
        qty = r.choices([1, 2], weights=[80, 20], k=1)[0]
        price_val = round(max(1000.0, float(v.get("price") or 50000.0)), 0)
        line_items.append(
            {
                "variant_id": int(v["variant_id"]),
                "quantity": int(qty),
                "price": price_val,
                "sku": str(v.get("sku") or ""),
                "title": str(v.get("title") or v.get("sku") or "Sản phẩm"),
            }
        )

    address_obj = {
        "first_name": first_name,
        "last_name": last_name,
        "name": full_name,
        "phone": phone,
        "address1": address1,
        "ward": ward,
        "district": district,
        "province": "Hồ Chí Minh",
        "city": "Hồ Chí Minh",
        "country": "Vietnam",
        "country_code": "VN",
    }

    return {
        "email": email,
        "financial_status": "pending",
        "gateway": "Thanh toán khi giao hàng (COD)",
        "gateway_code": "COD",
        "source_name": "web",
        "inventory_behaviour": "bypass",
        "send_receipt": False,
        "send_fulfillment_receipt": False,
        "line_items": line_items,
        "customer": {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
        },
        "billing_address": dict(address_obj),
        "shipping_address": dict(address_obj),
    }
