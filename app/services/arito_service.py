from contextlib import asynccontextmanager
import logging
from typing import Any, Dict, List, Optional
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models.inventory import StoreInventory
from app.models.store import Store

logger = logging.getLogger("naman_portal.arito_service")


class AritoInventoryService:
    """
    Dịch vụ tra cứu tồn kho thực tế từ dữ liệu Poppies ERP / CTTK được lưu trữ trong PostgreSQL (`store_inventories`).
    Hỗ trợ đối soát và kiểm tra tồn kho theo từng chi nhánh / kho:
      - 10001: Siêu thị 21 Thảo Điền, TP. Thủ Đức
      - 10004: Siêu thị 46 Hưng Phúc, Phú Mỹ Hưng, Q.7
      - 10005: Siêu thị 17 Mai Chí Thọ, TP. Thủ Đức
      - 10006: Siêu thị 303 Nguyễn Văn Trỗi, Q. Phú Nhuận
      - 10008: Kho Tổng / Ecom
    """

    STORE_BRANCH_NAMES = {
        "10001": "21 Thảo Điền, Thủ Đức",
        "10004": "46 Hưng Phúc, Phú Mỹ Hưng Q.7",
        "10005": "17 Mai Chí Thọ, Thủ Đức",
        "10006": "303 Nguyễn Văn Trỗi, Phú Nhuận",
        "10008": "Kho Tổng / Ecom",
    }

    RETAIL_BRANCHES = ("10001", "10004", "10005", "10006")
    DISPATCH_BRANCHES = ("10001", "10004", "10005", "10006", "10008")

    def __init__(self, session_factory=None):
        self.settings = get_settings()
        self._session_factory = session_factory

    def close(self):
        """No-op kept for clean application shutdown compatibility."""
        return None

    @asynccontextmanager
    async def _session_scope(self, db: Optional[AsyncSession] = None):
        if db is not None:
            yield db
            return
        factory = self._session_factory or AsyncSessionLocal
        async with factory() as session:
            yield session

    async def check_connection(self, db: Optional[AsyncSession] = None) -> Dict[str, Any]:
        """Kiểm tra kết nối PostgreSQL và tổng số bản ghi tồn kho store_inventories."""
        try:
            async with self._session_scope(db) as session:
                count = (await session.execute(select(func.count(StoreInventory.id)))).scalar() or 0
            count_int = int(count)
            return {
                "connected": True,
                "database": "postgresql",
                "collection": "store_inventories",
                "total_records": count_int,
                "message": f"Kết nối tồn kho ERP (PostgreSQL / Poppies CTTK) thành công. Hiện có {count_int:,} bản ghi tồn kho.",
            }
        except Exception as ex:
            logger.error(f"Lỗi kiểm tra tồn kho ERP PostgreSQL: {ex}")
            return {
                "connected": False,
                "database": "postgresql",
                "collection": "store_inventories",
                "total_records": 0,
                "message": "Không thể kết nối cơ sở dữ liệu tồn kho ERP.",
            }

    async def get_inventory_by_skus(
        self, skus: List[str], db: Optional[AsyncSession] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Truy vấn tồn kho thực tế từ bảng `store_inventories` trong PostgreSQL theo danh sách SKU.
        """
        if not skus:
            return {}

        clean_skus = [str(s).strip() for s in skus if str(s).strip()]
        if not clean_skus:
            return {}

        try:
            async with self._session_scope(db) as session:
                stmt = (
                    select(
                        StoreInventory.sku,
                        Store.code,
                        func.sum(StoreInventory.total_stock).label("total_qty"),
                        func.sum(StoreInventory.reserved_stock).label("reserved_qty"),
                        func.sum(StoreInventory.safety_stock).label("safety_qty"),
                        func.sum(StoreInventory.available_stock).label("available_qty"),
                    )
                    .join(Store, Store.id == StoreInventory.store_id)
                    .where(StoreInventory.sku.in_(clean_skus))
                    .group_by(StoreInventory.sku, Store.code)
                )
                rows = (await session.execute(stmt)).all()

            inventory_map: Dict[str, Dict[str, Any]] = {}
            for sku in clean_skus:
                inventory_map[sku] = {
                    "sku": sku,
                    "branches": {
                        code: {
                            "branch_name": name,
                            "stock": 0.0,
                            "total_stock": 0.0,
                            "reserved_stock": 0.0,
                            "safety_stock": 0.0,
                            "available_stock": 0.0,
                        }
                        for code, name in self.STORE_BRANCH_NAMES.items()
                    },
                    "total_stock_all_branches": 0.0,
                    "raw_locations": {},
                    "raw_location_details": {},
                }

            for sku_val, raw_code, total_qty, reserved_qty, safety_qty, available_qty in rows:
                sku = str(sku_val or "").strip()
                loc = str(raw_code or "").strip()
                t_qty = float(total_qty or 0.0)
                r_qty = float(reserved_qty or 0.0)
                s_qty = float(safety_qty or 0.0)
                a_qty = float(available_qty or 0.0)
                net_qty = max(0.0, t_qty - r_qty)
                if sku not in inventory_map:
                    continue

                inventory_map[sku]["raw_locations"][loc] = net_qty
                inventory_map[sku]["raw_location_details"][loc] = {
                    "stock": net_qty,
                    "total_stock": t_qty,
                    "reserved_stock": r_qty,
                    "safety_stock": s_qty,
                    "available_stock": a_qty,
                }
                clean_loc = loc.rstrip("AaBb")
                target_branch = (
                    loc
                    if loc in inventory_map[sku]["branches"]
                    else (clean_loc if clean_loc in inventory_map[sku]["branches"] else None)
                )
                if target_branch:
                    br = inventory_map[sku]["branches"][target_branch]
                    br["total_stock"] += t_qty
                    br["reserved_stock"] += r_qty
                    br["safety_stock"] += s_qty
                    br["available_stock"] += a_qty
                    br["stock"] = max(0.0, br["total_stock"] - br["reserved_stock"])

            for sku_entry in inventory_map.values():
                sku_entry["total_stock_all_branches"] = sum(
                    float(b.get("stock", 0.0) or 0.0)
                    for b in sku_entry["branches"].values()
                )

            return inventory_map
        except Exception as e:
            logger.error(f"Lỗi khi truy vấn tồn kho ERP PostgreSQL: {e}")
            return {}

    async def recommend_best_store_for_order(
        self, items: List[Dict[str, Any]], db: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """
        Gợi ý chi nhánh tối ưu nhất để phân tuyến dựa trên số lượng tồn kho đáp ứng của các sản phẩm.
        items: danh sách sản phẩm gồm [{"sku": "...", "quantity": 1}, ...]
        """
        sku_qty_map: Dict[str, float] = {}
        for it in items or []:
            sku = str(it.get("sku") or "").strip()
            if not sku:
                continue
            try:
                qty = max(0.0, float(it.get("quantity", 1) or 1))
            except (ValueError, TypeError):
                qty = 1.0
            sku_qty_map[sku] = sku_qty_map.get(sku, 0.0) + qty

        skus = list(sku_qty_map.keys())
        if not skus:
            return {"recommended_store": None, "reason": "Đơn hàng không có mã SKU"}

        stock_data = await self.get_inventory_by_skus(skus, db=db)
        store_scores: Dict[str, int] = {code: 0 for code in self.DISPATCH_BRANCHES}
        store_missing_skus: Dict[str, List[str]] = {
            code: [] for code in self.DISPATCH_BRANCHES
        }

        for sku, req_qty in sku_qty_map.items():
            sku_info = stock_data.get(sku, {})
            branches = sku_info.get("branches", {})

            for code in self.DISPATCH_BRANCHES:
                b_info = branches.get(code, {}) or {}
                if "total_stock" in b_info and "reserved_stock" in b_info:
                    curr_stock = max(
                        0.0,
                        float(b_info.get("total_stock") or 0.0)
                        - float(b_info.get("reserved_stock") or 0.0),
                    )
                else:
                    curr_stock = float(b_info.get("stock", 0.0) or 0.0)
                if curr_stock >= req_qty:
                    store_scores[code] += 1
                else:
                    store_missing_skus[code].append(sku)

        # Sắp xếp các chi nhánh (ưu tiên 4 siêu thị bán lẻ khi bằng điểm, fallback Kho 10008 khi thiếu hàng ở siêu thị)
        sorted_stores = sorted(
            store_scores.items(), key=lambda kv: kv[1], reverse=True
        )
        best_code, score = sorted_stores[0]
        recommended_store = best_code if score > 0 else None
        recommended_name = self.STORE_BRANCH_NAMES.get(best_code) if score > 0 else None

        return {
            "recommended_store": recommended_store,
            "store_name": recommended_name,
            "fulfilled_items_count": score,
            "total_items_count": len(sku_qty_map),
            "missing_items": store_missing_skus.get(best_code, []),
            "ranking": [
                {
                    "store_code": c,
                    "store_name": self.STORE_BRANCH_NAMES.get(c),
                    "fulfilled_items": s,
                    "missing_skus": store_missing_skus.get(c, []),
                }
                for c, s in sorted_stores
            ],
            "stock_details": stock_data,
        }


# Singleton instance
arito_service = AritoInventoryService()
