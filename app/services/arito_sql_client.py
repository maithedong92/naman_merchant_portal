import asyncio
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.core.config import get_settings

logger = logging.getLogger("naman_portal.arito_sql")


class AritoSQLError(RuntimeError):
    """Raised when direct read-only queries to Arito ERP SQL Server fail."""


class AritoSQLClient:
    """
    Direct read-only SQL Server client for Arito ERP stock queries (`dbo.cttk`)
    using pure-Python `pytds` (`python-tds`) offloaded via `asyncio.to_thread`.
    """

    MAX_SKU_CHUNK_SIZE = 1000

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        database: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        login_timeout_seconds: Optional[int] = None,
    ):
        self._enabled_override = enabled
        self._host_override = host
        self._port_override = port
        self._database_override = database
        self._user_override = user
        self._password_override = password
        self._timeout_override = timeout_seconds
        self._login_timeout_override = login_timeout_seconds

    @staticmethod
    def _normalize_host(raw_host: str, port: int) -> str:
        """
        Strip named SQL Server instance suffix (e.g. `host\\NAMAN2025`) when an
        explicit TCP port is configured so `pytds` connects straight over TCP
        without querying UDP 1434 SQL Browser.
        """
        cleaned = str(raw_host or "").strip()
        if port > 0 and "\\" in cleaned:
            return cleaned.split("\\", 1)[0].strip()
        return cleaned

    @staticmethod
    def _sanitize_error(exc: Exception, password: str = "") -> str:
        msg = str(exc) or exc.__class__.__name__
        if password:
            msg = msg.replace(password, "***")
        return msg

    def _resolve_config(self) -> Dict[str, Any]:
        settings = get_settings()
        enabled = (
            bool(self._enabled_override)
            if self._enabled_override is not None
            else bool(getattr(settings, "ARITO_SQL_ENABLED", False))
        )
        port = int(
            self._port_override
            if self._port_override is not None
            else getattr(settings, "ARITO_SQL_PORT", 55492)
        )
        raw_host = (
            self._host_override
            if self._host_override is not None
            else getattr(settings, "ARITO_SQL_HOST", "")
        )
        host = self._normalize_host(raw_host, port)
        database = str(
            self._database_override
            if self._database_override is not None
            else getattr(settings, "ARITO_SQL_DATABASE", "NAMAN2025")
        ).strip()
        user = str(
            self._user_override
            if self._user_override is not None
            else getattr(settings, "ARITO_SQL_USER", "")
        ).strip()
        password = str(
            self._password_override
            if self._password_override is not None
            else getattr(settings, "ARITO_SQL_PASSWORD", "")
        )
        timeout = int(
            self._timeout_override
            if self._timeout_override is not None
            else getattr(settings, "ARITO_SQL_TIMEOUT_SECONDS", 45)
        )
        login_timeout = int(
            self._login_timeout_override
            if self._login_timeout_override is not None
            else getattr(settings, "ARITO_SQL_LOGIN_TIMEOUT_SECONDS", 10)
        )
        return {
            "enabled": enabled,
            "host": host,
            "port": port,
            "database": database,
            "user": user,
            "password": password,
            "timeout": max(1, timeout),
            "login_timeout": max(1, login_timeout),
        }

    def is_configured(self) -> bool:
        cfg = self._resolve_config()
        return bool(
            cfg["enabled"]
            and cfg["host"]
            and cfg["database"]
            and cfg["user"]
            and cfg["password"]
        )

    def _connect_sync(self, cfg: Optional[Dict[str, Any]] = None) -> Any:
        resolved = cfg or self._resolve_config()
        if not (
            resolved["enabled"]
            and resolved["host"]
            and resolved["database"]
            and resolved["user"]
            and resolved["password"]
        ):
            raise AritoSQLError(
                "Arito SQL Server chưa được bật hoặc thiếu thông tin kết nối."
            )

        try:
            import pytds  # type: ignore[import-untyped]
        except ImportError as exc:
            raise AritoSQLError(
                "Thiếu thư viện python-tds (pytds) để kết nối Arito SQL Server."
            ) from exc

        try:
            return pytds.connect(
                dsn=resolved["host"],
                port=resolved["port"],
                database=resolved["database"],
                user=resolved["user"],
                password=resolved["password"],
                timeout=resolved["timeout"],
                login_timeout=resolved["login_timeout"],
                autocommit=True,
                as_dict=False,
                cafile=None,
            )
        except Exception as exc:
            safe_msg = self._sanitize_error(exc, resolved["password"])
            raise AritoSQLError(
                f"Không thể kết nối Arito SQL Server ({resolved['host']}:{resolved['port']}/{resolved['database']}): {safe_msg}"
            ) from exc

    async def check_connection(self) -> Dict[str, Any]:
        """Verify direct read-only connectivity to Arito SQL Server (`dbo.cttk`)."""
        cfg = self._resolve_config()
        enabled = bool(cfg["enabled"])
        configured = bool(
            enabled
            and cfg["host"]
            and cfg["database"]
            and cfg["user"]
            and cfg["password"]
        )
        base_info = {
            "enabled": enabled,
            "configured": configured,
            "host": cfg["host"],
            "port": cfg["port"],
            "database": cfg["database"],
        }

        if not enabled:
            return {
                "connected": False,
                **base_info,
                "cttk_rows": 0,
                "message": "Kết nối trực tiếp Arito SQL Server đang tắt (ARITO_SQL_ENABLED=False).",
            }

        if not configured:
            return {
                "connected": False,
                **base_info,
                "cttk_rows": 0,
                "message": "Thiếu cấu hình kết nối Arito SQL Server (host/database/user/password).",
            }

        def _check_sync() -> int:
            conn = self._connect_sync(cfg)
            cursor = None
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM dbo.cttk WITH (NOLOCK)")
                row = cursor.fetchone()
                return int(row[0]) if row and row[0] is not None else 0
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass

        try:
            cttk_rows = await asyncio.to_thread(_check_sync)
            return {
                "connected": True,
                **base_info,
                "cttk_rows": cttk_rows,
                "message": f"Kết nối Arito SQL Server thành công ({cttk_rows:,} dòng dbo.cttk).",
            }
        except Exception as exc:
            safe_msg = self._sanitize_error(exc, cfg["password"])
            logger.warning("Arito SQL Server health check failed: %s", safe_msg)
            return {
                "connected": False,
                **base_info,
                "cttk_rows": 0,
                "message": f"Lỗi kết nối Arito SQL Server: {safe_msg}",
            }

    @staticmethod
    def _dedupe_clean(values: Sequence[str]) -> List[str]:
        seen = set()
        cleaned: List[str] = []
        for raw in values:
            val = str(raw or "").strip()
            if val and val not in seen:
                seen.add(val)
                cleaned.append(val)
        return cleaned

    async def fetch_stock_by_branches(
        self,
        branch_codes: Sequence[str],
        skus: Optional[Sequence[str]] = None,
    ) -> Dict[Tuple[str, str], float]:
        """
        Read aggregated sellable on-hand stock per `(sku, ma_kho)` from `dbo.cttk WITH (NOLOCK)`.

        Aligned 100% with Poppies ERP SSOT (`INQ-20261218-0043`):
        - NEVER filter `ma_lo <> ''` because blank `ma_lo` rows represent `LOCHUNG`
          (positive/negative offset entries that net against lot rows).
        - NEVER filter `sl_ton > 0` before `SUM(...)`; sum all positive/negative rows first,
          then clamp `max(0.0, total)` at the `(sku, ma_kho)` level.
        - Exclude damaged / pending-exchange Position B rows (`ma_vi_tri` ending in `'B'`,
          e.g. `10001B`..`10008B`) from sellable stock (`avail_ton_a`).
        - Raises `AritoSQLError` on any connection or query error (never silently returns empty stock).
        """
        clean_branches = self._dedupe_clean(branch_codes)
        if not clean_branches:
            return {}

        if not self.is_configured():
            raise AritoSQLError(
                "Arito SQL Server chưa được bật hoặc thiếu thông tin kết nối."
            )

        clean_skus: Optional[List[str]] = None
        if skus is not None:
            clean_skus = self._dedupe_clean(skus)
            if not clean_skus:
                return {}

        cfg = self._resolve_config()

        def _query_sync() -> Dict[Tuple[str, str], float]:
            conn = self._connect_sync(cfg)
            cursor = None
            result: Dict[Tuple[str, str], float] = {}
            try:
                cursor = conn.cursor()
                branch_placeholders = ", ".join(["%s"] * len(clean_branches))
                # Exclude Position B (damaged/pending-exchange locations ending in 'B', e.g. 10001B)
                # Uses RIGHT(..., 1) <> 'B' (equivalent to NOT LIKE '%B') to avoid pytds pyformat '%' escaping pitfalls.
                avail_a_expr = (
                    "SUM(CASE WHEN RIGHT(UPPER(LTRIM(RTRIM(ISNULL(ma_vi_tri, '')))), 1) <> 'B' "
                    "THEN ISNULL(sl_ton, 0) ELSE 0 END) AS total_ton"
                )

                if clean_skus is None:
                    sql = (
                        "SELECT "
                        "LTRIM(RTRIM(ma_vt)) AS sku, "
                        "LTRIM(RTRIM(ma_kho)) AS ma_kho, "
                        f"{avail_a_expr} "
                        "FROM dbo.cttk WITH (NOLOCK) "
                        f"WHERE LTRIM(RTRIM(ma_kho)) IN ({branch_placeholders}) "
                        "GROUP BY LTRIM(RTRIM(ma_vt)), LTRIM(RTRIM(ma_kho))"
                    )
                    cursor.execute(sql, tuple(clean_branches))
                    for raw_sku, raw_kho, raw_qty in cursor.fetchall():
                        sku_str = str(raw_sku or "").strip()
                        kho_str = str(raw_kho or "").strip()
                        if sku_str and kho_str:
                            result[(sku_str, kho_str)] = max(0.0, float(raw_qty or 0.0))
                else:
                    chunk_size = min(
                        self.MAX_SKU_CHUNK_SIZE,
                        max(1, 2000 - len(clean_branches)),
                    )
                    for idx in range(0, len(clean_skus), chunk_size):
                        sku_chunk = clean_skus[idx : idx + chunk_size]
                        sku_placeholders = ", ".join(["%s"] * len(sku_chunk))
                        sql = (
                            "SELECT "
                            "LTRIM(RTRIM(ma_vt)) AS sku, "
                            "LTRIM(RTRIM(ma_kho)) AS ma_kho, "
                            f"{avail_a_expr} "
                            "FROM dbo.cttk WITH (NOLOCK) "
                            f"WHERE LTRIM(RTRIM(ma_kho)) IN ({branch_placeholders}) "
                            f"AND LTRIM(RTRIM(ma_vt)) IN ({sku_placeholders}) "
                            "GROUP BY LTRIM(RTRIM(ma_vt)), LTRIM(RTRIM(ma_kho))"
                        )
                        params = tuple(clean_branches) + tuple(sku_chunk)
                        cursor.execute(sql, params)
                        for raw_sku, raw_kho, raw_qty in cursor.fetchall():
                            sku_str = str(raw_sku or "").strip()
                            kho_str = str(raw_kho or "").strip()
                            if sku_str and kho_str:
                                result[(sku_str, kho_str)] = max(
                                    0.0, float(raw_qty or 0.0)
                                )
                return result
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass

        try:
            return await asyncio.to_thread(_query_sync)
        except AritoSQLError:
            raise
        except Exception as exc:
            safe_msg = self._sanitize_error(exc, cfg["password"])
            logger.error("Arito SQL Server stock query failed: %s", safe_msg)
            raise AritoSQLError(
                f"Lỗi truy vấn tồn kho Arito SQL Server: {safe_msg}"
            ) from exc


arito_sql_client = AritoSQLClient()
