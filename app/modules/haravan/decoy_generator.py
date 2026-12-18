from datetime import datetime, timedelta, timezone
import random
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

VN_TZ = timezone(timedelta(hours=7))

FIRST_NAMES_LAST = [
    "Nguyễn", "Trần", "Lê", "Phạm", "Hoàng", "Huỳnh", "Phan", "Vũ", "Võ",
    "Đặng", "Bùi", "Đỗ", "Hồ", "Ngô", "Dương", "Lý", "Đinh", "Đoàn", "Trương",
]

MIDDLE_NAMES = [
    "Minh", "Hoàng", "Thanh", "Ngọc", "Thị", "Văn", "Quốc", "Gia", "Khánh",
    "Anh", "Bảo", "Phương", "Thùy", "Hữu", "Đức", "Quang", "Nhật", "Kim", "Mỹ",
    "Xuân", "Thu", "Hồng", "Cẩm", "Thảo",
]

GIVEN_NAMES = [
    "An", "Bình", "Châu", "Dũng", "Duy", "Giang", "Hà", "Hải", "Hân", "Hiếu",
    "Hòa", "Hùng", "Huy", "Hương", "Khang", "Khoa", "Kiên", "Lan", "Linh", "Long",
    "Mai", "My", "Nam", "Nga", "Ngân", "Nghĩa", "Nhung", "Nhi", "Phong", "Phúc",
    "Phượng", "Quân", "Quỳnh", "Sơn", "Tâm", "Tân", "Thảo", "Thắng", "Thịnh",
    "Thu", "Thư", "Tiến", "Trang", "Trinh", "Trung", "Tú", "Tuấn", "Tùng", "Uyên",
    "Vân", "Việt", "Vinh", "Vy", "Yến",
]

# Realistic HCMC apartment complexes / residences popular with Nam An Market customers
# Tuple: (district, ward, building_name, street_address, block_prefixes)
HCMC_APARTMENTS: List[Tuple[str, str, str, str, List[str]]] = [
    ("Thành phố Thủ Đức", "Phường Thảo Điền", "Masteri Thảo Điền", "159 Xa Lộ Hà Nội", ["T1", "T2", "T3", "T4", "T5"]),
    ("Thành phố Thủ Đức", "Phường Thảo Điền", "Gateway Thảo Điền", "2 Lê Thước", ["Aspen", "Madison"]),
    ("Thành phố Thủ Đức", "Phường Thảo Điền", "Xi Riverview Palace", "190 Nguyễn Văn Hưởng", ["Tòa 1", "Tòa 2", "Tòa 3"]),
    ("Thành phố Thủ Đức", "Phường Thảo Điền", "The Nassim Thảo Điền", "30 Đường số 11", ["Block A", "Block B", "Block C", "Block D"]),
    ("Thành phố Thủ Đức", "Phường Thảo Điền", "Q2 Thảo Điền", "21 Võ Trường Toản", ["Tháp A", "Tháp B"]),
    ("Thành phố Thủ Đức", "Phường An Phú", "Estella Heights", "88 Song Hành", ["T1", "T2", "T3", "T4"]),
    ("Thành phố Thủ Đức", "Phường An Phú", "The Vista An Phú", "628C Xa Lộ Hà Nội", ["T1", "T2", "T3", "T4", "T5"]),
    ("Thành phố Thủ Đức", "Phường An Phú", "Masteri An Phú", "179 Xa Lộ Hà Nội", ["Rio", "Sol"]),
    ("Thành phố Thủ Đức", "Phường An Phú", "Lexington Residence", "67 Mai Chí Thọ", ["Block A", "Block B", "Block C", "Block D"]),
    ("Thành phố Thủ Đức", "Phường Thủ Thiêm", "Empire City Linden", "Khu chức năng 2B Mai Chí Thọ", ["T1A", "T1B", "T2A", "T2B"]),
    ("Quận Bình Thạnh", "Phường 22", "Vinhomes Central Park", "208 Nguyễn Hữu Cảnh", ["Landmark 1", "Landmark 2", "Landmark 4", "Landmark 5", "Central 2", "Park 6"]),
    ("Quận Bình Thạnh", "Phường 22", "Saigon Pearl", "92 Nguyễn Hữu Cảnh", ["Ruby 1", "Ruby 2", "Topaz 1", "Sapphire 2"]),
    ("Quận Bình Thạnh", "Phường 22", "Sunwah Pearl", "90 Nguyễn Hữu Cảnh", ["White House", "Silver House", "Golden House"]),
    ("Quận 7", "Phường Tân Phong", "Scenic Valley 2", "800 Nguyễn Văn Linh", ["Block A", "Block B", "Block C"]),
    ("Quận 7", "Phường Tân Phú", "Midtown Phú Mỹ Hưng", "Đường số 16", ["M5", "M6", "M7", "M8"]),
    ("Quận 7", "Phường Tân Phú", "Riviera Point", "584 Huỳnh Tấn Phát", ["Tháp 3", "Tháp 4", "Tháp 5", "Tháp 6"]),
    ("Quận 7", "Phường Tân Hưng", "Sunrise Cityview", "33 Nguyễn Hữu Thọ", ["Tháp A", "Tháp B"]),
    ("Quận 1", "Phường Bến Nghé", "Vinhomes Golden River", "2 Tôn Đức Thắng", ["Aqua 1", "Aqua 2", "Aqua 3", "Aqua 4"]),
    ("Quận 1", "Phường Đa Kao", "The Marq", "29B Nguyễn Đình Chiểu", ["Block A", "Block B"]),
    ("Quận 3", "Phường Võ Thị Sáu", "Leman Luxury", "117 Nguyễn Đình Chiểu", ["Tháp A", "Tháp B"]),
    ("Quận Phú Nhuận", "Phường 15", "Kingston Residence", "146 Nguyễn Văn Trỗi", ["Tháp A", "Tháp B"]),
    ("Quận Phú Nhuận", "Phường 09", "Orchard Garden", "128 Hồng Hà", ["Tháp A", "Tháp B"]),
    ("Quận Tân Bình", "Phường 02", "Botanica Premier", "108 Hồng Hà", ["Block A", "Block B", "Block C"]),
]

# Official Haravan HCMC (district, ward) -> (district_code, ward_code)
HARAVAN_HCMC_CODES: Dict[Tuple[str, str], Tuple[str, str]] = {
    ("Thành phố Thủ Đức", "Phường Thảo Điền"): ("HC2670", "92131"),
    ("Thành phố Thủ Đức", "Phường An Phú"): ("HC2670", "92130"),
    ("Thành phố Thủ Đức", "Phường Thủ Thiêm"): ("HC2670", "92145"),
    ("Quận Bình Thạnh", "Phường 22"): ("HC480", "26956"),
    ("Quận Bình Thạnh", "Phường 25"): ("HC480", "26920"),
    ("Quận 7", "Phường Tân Phong"): ("HC472", "27490"),
    ("Quận 7", "Phường Tân Phú"): ("HC472", "27487"),
    ("Quận 7", "Phường Tân Hưng"): ("HC472", "27475"),
    ("Quận 1", "Phường Bến Nghé"): ("HC466", "26740"),
    ("Quận 1", "Phường Đa Kao"): ("HC466", "26737"),
    ("Quận 3", "Phường Võ Thị Sáu"): ("HC468", "92125"),
    ("Quận Phú Nhuận", "Phường 15"): ("HC481", "27067"),
    ("Quận Phú Nhuận", "Phường 09"): ("HC481", "27049"),
    ("Quận Tân Bình", "Phường 02"): ("HC479", "26965"),
    ("Quận Tân Bình", "Phường 13"): ("HC479", "26974"),
    ("Quận 6", "Phường 13"): ("HC471", "27349"),
}

# Realistic HCMC street/alley/compound addresses
HCMC_STREETS: List[Tuple[str, str, List[str]]] = [
    ("Thành phố Thủ Đức", "Phường Thảo Điền", ["Xuân Thủy", "Quốc Hương", "Nguyễn Văn Hưởng", "Thảo Điền", "Trần Ngọc Diện", "Đường số 41", "Đường số 66"]),
    ("Thành phố Thủ Đức", "Phường An Phú", ["Song Hành", "Lương Định Của", "Vũ Tông Phan", "Đường số 19", "Nguyễn Hoàng"]),
    ("Quận 1", "Phường Bến Nghé", ["Lê Thánh Tôn", "Hai Bà Trưng", "Nguyễn Du", "Pasteur", "Thi Sách"]),
    ("Quận 1", "Phường Đa Kao", ["Nguyễn Đình Chiểu", "Đinh Tiên Hoàng", "Mạc Đĩnh Chi", "Nguyễn Bỉnh Khiêm"]),
    ("Quận 3", "Phường Võ Thị Sáu", ["Nam Kỳ Khởi Nghĩa", "Võ Văn Tần", "Nguyễn Thị Minh Khai", "Trần Quốc Thảo", "Tú Xương"]),
    ("Quận 7", "Phường Tân Phong", ["Nguyễn Đức Cảnh", "Tôn Dật Tiên", "Phạm Văn Nghị", "Hưng Gia 3", "Nội khu Mỹ Kim 2"]),
    ("Quận 7", "Phường Tân Phú", ["Nguyễn Lương Bằng", "Hoàng Văn Thái", "Trần Văn Trà", "Đường số 15"]),
    ("Quận Bình Thạnh", "Phường 25", ["Điện Biên Phủ", "Nguyễn Gia Trí", "Ung Văn Khiêm", "Xô Viết Nghệ Tĩnh"]),
    ("Quận Phú Nhuận", "Phường 15", ["Nguyễn Văn Trỗi", "Phan Xích Long", "Huỳnh Văn Bánh", "Nguyễn Trọng Tuyển"]),
    ("Quận Tân Bình", "Phường 13", ["Cộng Hòa", "Hoàng Hoa Thám", "Bàu Cát", "Trường Chinh"]),
    ("Quận 6", "Phường 13", ["Kinh Dương Vương", "An Dương Vương", "Hậu Giang", "Cư xá Phú Lâm B"]),
]

DELIVERY_REMARKS = [
    "Nhờ shop chọn hàng date mới nhất giúp mình nhé.",
    "Giao trong khung giờ trên, gọi trước 15 phút giúp em ạ.",
    "Gửi lễ tân tòa nhà giúp mình, nhắn tin báo khi tới nơi.",
    "Nhờ bọc kỹ đá gel cho đồ lạnh giúp shop nha.",
    "Không cần lấy túi nilon, giao tới sảnh gọi mình xuống lấy.",
    "Nhờ tài xế gọi trước khi giao khoảng 10 phút giúp em.",
    "Gói riêng đồ tươi sống và đồ khô giúp mình nhé.",
    "Để ở quầy bảo vệ sảnh rồi nhắn tin báo giúp mình ạ.",
    "Nếu hết món nào nhờ shop nhắn xác nhận trước khi giao giúp em.",
    "Giao giờ hành chính, gọi không nghe máy thì nhắn tin giúp mình nhé.",
    "Khách ở nhà buổi chiều, nhờ giao đúng khung giờ đã chọn ạ.",
    "Nhớ kiểm tra kỹ hạn sử dụng trước khi đóng gói giúp mình nha.",
    "Tới cổng gọi chuông hoặc gọi điện thoại mình ra nhận liền.",
    "Đơn có đồ dễ vỡ/dễ dập, nhờ đóng gói cẩn thận giúp shop.",
]

DELIVERY_SLOTS = [
    (9, 10),
    (10, 11),
    (11, 12),
    (13, 14),
    (14, 15),
    (15, 16),
    (16, 17),
    (17, 18),
    (18, 19),
    (19, 20),
]

EMAIL_DOMAINS = ["gmail.com", "yahoo.com", "icloud.com", "outlook.com"]
EMAIL_DOMAIN_WEIGHTS = [76, 11, 8, 5]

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


def _build_realistic_address(r: random.Random) -> Tuple[str, str, str]:
    """Return `(district, ward, address1)` matching real HCMC apartment, compound, and alley formats."""
    roll = r.random()
    if roll < 0.58:
        # High-rise apartment / residence (most common among Nam An Market customers)
        district, ward, building, street_addr, blocks = r.choice(HCMC_APARTMENTS)
        block = r.choice(blocks)
        floor = r.randint(3, 32)
        unit = r.randint(1, 14)
        style = r.randint(1, 3)
        if style == 1:
            addr1 = f"Căn hộ {block}-{floor:02d}.{unit:02d}, {building}, {street_addr}"
        elif style == 2:
            addr1 = f"Tòa {block}, tầng {floor}, căn {floor:02d}.{unit:02d}, {building}, {street_addr}"
        else:
            addr1 = f"Căn {floor:02d}{chr(64 + min(8, unit))}, {block} {building}, {street_addr}"
        return district, ward, addr1

    district, ward, streets = r.choice(HCMC_STREETS)
    street = r.choice(streets)
    if roll < 0.85:
        # Alley townhouse (hẻm xẹt)
        main_no = r.randint(12, 420)
        alley1 = r.randint(1, 68)
        if r.random() < 0.45:
            alley2 = r.randint(1, 24)
            addr1 = f"{main_no}/{alley1}/{alley2} {street}"
        else:
            suffix = r.choice(["", "A", "B", "C", ""])
            addr1 = f"{main_no}/{alley1}{suffix} {street}"
        return district, ward, addr1

    # Office floor or villa compound
    if r.random() < 0.5:
        floor = r.randint(2, 12)
        main_no = r.randint(18, 320)
        addr1 = f"Lầu {floor}, {main_no} {street} (giao giờ hành chính)"
    else:
        villa_no = r.randint(2, 45)
        addr1 = f"Số {villa_no} đường {street}, khu nhà phố"
    return district, ward, addr1


def _build_realistic_email(
    r: random.Random,
    last_name: str,
    middle_name: str,
    given_name: str,
) -> str:
    """Build a natural Vietnamese email format with high-entropy numeric suffix."""
    ln = _strip_accents_ascii(last_name) or "nguyen"
    mn = _strip_accents_ascii(middle_name) or "minh"
    gn = _strip_accents_ascii(given_name) or "an"
    domain = r.choices(EMAIL_DOMAINS, weights=EMAIL_DOMAIN_WEIGHTS, k=1)[0]
    digits = r.randint(1000, 99999)
    year_short = r.randint(78, 99)
    style = r.randint(1, 5)
    if style == 1:
        local = f"{gn}.{ln}{year_short}{digits % 1000}"
    elif style == 2:
        local = f"{ln}{mn}{gn}.{digits}"
    elif style == 3:
        local = f"{gn}{mn}.{ln}{digits % 10000}"
    elif style == 4:
        local = f"{ln}.{gn}.hcm{digits % 10000}"
    else:
        local = f"{mn}{gn}_{ln}{year_short}{digits % 100}"
    return f"{local}@{domain}"


def _build_realistic_note(r: random.Random, now_utc: Optional[datetime] = None) -> str:
    """
    Match Nam An Market's real Haravan storefront note format:
      `HH:00 - HH+1:00 ngày MM/DD/YYYY`
      optional natural customer grocery delivery remark on line 2.
    """
    now_vn = (now_utc or datetime.now(timezone.utc)).astimezone(VN_TZ)
    upcoming = [slot for slot in DELIVERY_SLOTS if slot[0] >= now_vn.hour + 1]
    if upcoming:
        target_date = now_vn.date()
        start_h, end_h = r.choice(upcoming[:4])
    else:
        target_date = now_vn.date() + timedelta(days=1)
        start_h, end_h = r.choice(DELIVERY_SLOTS[:5])

    date_str = target_date.strftime("%m/%d/%Y")
    line1 = f"{start_h:02d}:00 - {end_h:02d}:00 ngày {date_str}"
    if r.random() < 0.72:
        return f"{line1}\n{r.choice(DELIVERY_REMARKS)}"
    return line1


def build_decoy_order_payload(
    *,
    owned_phone_pool: Sequence[str],
    catalog_variants: Sequence[Dict[str, Any]],
    dry_run: bool = False,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    """
    Build a realistic Haravan order payload using ONLY SuperAdmin-supplied phone numbers
    (`owned_phone_pool`) and natural Nam An Market HCMC address, email, and delivery note formats.

    Safety invariants (hard-enforced):
    - Live mode (`dry_run=False`) refuses to run if `owned_phone_pool` is empty.
    - `inventory_behaviour` is always `"bypass"` so real Haravan stock is NEVER decremented.
    - `send_receipt` and `send_fulfillment_receipt` are always `False`.
    - No obvious decoy tags are written to Haravan (UMP tracks decoys privately by ID).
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

    email = _build_realistic_email(r, last_name, middle_name, given_name)
    district, ward, address1 = _build_realistic_address(r)
    order_note = _build_realistic_note(r)

    max_items = min(5, len(catalog_variants))
    weights = [25, 30, 22, 15, 8][:max_items]
    num_items = r.choices(list(range(1, max_items + 1)), weights=weights, k=1)[0]
    chosen_variants = r.sample(list(catalog_variants), k=num_items)

    line_items: List[Dict[str, Any]] = []
    for v in chosen_variants:
        qty = r.choices([1, 2, 3], weights=[76, 19, 5], k=1)[0]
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

    district_code, ward_code = HARAVAN_HCMC_CODES.get((district, ward), ("HC2670", "92131"))
    address_obj = {
        "first_name": first_name,
        "last_name": last_name,
        "name": full_name,
        "phone": phone,
        "address1": address1,
        "ward": ward,
        "ward_code": ward_code,
        "district": district,
        "district_code": district_code,
        "province": "Hồ Chí Minh",
        "province_code": "HC",
        "city": "Hồ Chí Minh",
        "country": "Vietnam",
        "country_code": "VN",
    }

    is_bank_transfer = r.random() < 0.18
    gateway = "Chuyển khoản qua ngân hàng" if is_bank_transfer else "Thanh toán khi giao hàng (Cash On Delivery)"
    gateway_code = "BANK_TRANSFER" if is_bank_transfer else "COD"

    return {
        "email": email,
        "note": order_note,
        "financial_status": "pending",
        "gateway": gateway,
        "gateway_code": gateway_code,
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
