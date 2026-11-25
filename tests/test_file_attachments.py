from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from httpx import Response
from starlette.testclient import TestClient

from app.api.deps import get_current_user
from app.main import app
from app.models.user import User, UserRole
from app.services.file_service import file_service
from app.services.haravan_order_service import haravan_order_service


@pytest.fixture
def mock_admin_user():
    return User(
        id="user-superadmin",
        username="admin",
        email="admin@naman.com",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )


def test_file_service_validate_file():
    """Kiểm tra validation định dạng và dung lượng file đính kèm."""
    # Hợp lệ
    valid, err = file_service.validate_file("invoice.pdf", 1024)
    assert valid is True
    assert err == ""

    valid, err = file_service.validate_file("bill_scan.PNG", 2048)
    assert valid is True

    # Định dạng không hỗ trợ
    valid, err = file_service.validate_file("malicious.exe", 1024)
    assert valid is False
    assert "không được hỗ trợ" in err

    # Rỗng
    valid, err = file_service.validate_file("empty.pdf", 0)
    assert valid is False
    assert "rỗng" in err

    # Quá dung lượng cho phép (> 15MB)
    valid, err = file_service.validate_file("huge.pdf", 20 * 1024 * 1024)
    assert valid is False
    assert "vượt quá giới hạn" in err


def test_file_service_clean_file_url():
    """Kiểm tra chuẩn hóa URL tương thích 100% với pmdonhang."""
    # URL rỗng
    assert file_service.clean_file_url(None) == ""
    assert file_service.clean_file_url("") == ""

    # URL tuyệt đối
    url = "https://namanapi.namanmarket.com/orders/2026/10/test.pdf"
    assert file_service.clean_file_url(url) == url

    # Windows path chứa /orders/
    win_path = "C:\\uploadIMG\\orders\\2026\\10\\invoice.pdf"
    cleaned = file_service.clean_file_url(win_path)
    assert "https://namanapi.namanmarket.com/orders/invoice.pdf?image_path=invoice.pdf" in cleaned

    # Path chứa /uploadIMG/
    img_path = "/uploadIMG/sample.png"
    assert file_service.clean_file_url(img_path) == "https://namanapi.namanmarket.com/images/sample.png"

    # Path tương đối trong whitelist (/files/, /orders/, /images/) và chặn path lạ + ép HTTPS
    assert file_service.clean_file_url("/files/file.pdf") == "https://namanapi.namanmarket.com/files/file.pdf"
    assert file_service.clean_file_url("/custom/file.pdf") == ""
    assert file_service.clean_file_url("http://namanapi.namanmarket.com/orders/test.pdf") == "https://namanapi.namanmarket.com/orders/test.pdf"


@pytest.mark.asyncio
async def test_file_service_upload_file_mocked():
    """Kiểm tra upload file lên server lưu trữ."""
    mock_resp = Response(
        200,
        json={"status": "success", "order_url": "https://namanapi.namanmarket.com/orders/2026/10/mock.pdf"},
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp
        success, url, err = await file_service.upload_file(b"%PDF-1.4 test", "mock.pdf", "order")
        assert success is True
        assert url == "https://namanapi.namanmarket.com/orders/2026/10/mock.pdf"
        assert err == ""


@pytest.mark.asyncio
async def test_file_service_download_bytes_mocked():
    """Kiểm tra proxy download file bytes qua streaming giới hạn dung lượng."""
    class _FakeStreamResp:
        status_code = 200
        headers = {"content-type": "application/pdf", "content-length": "23"}

        async def aiter_bytes(self):
            yield b"%PDF-1.4 "
            yield b"sample content"

    class _FakeStreamCM:
        async def __aenter__(self):
            return _FakeStreamResp()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch("httpx.AsyncClient.stream", return_value=_FakeStreamCM()) as mock_stream:
        success, content, ctype, fname = await file_service.download_file_bytes(
            "https://namanapi.namanmarket.com/orders/sample.pdf"
        )
        assert success is True
        assert content == b"%PDF-1.4 sample content"
        assert ctype == "application/pdf"
        assert fname == "sample.pdf"
        assert mock_stream.call_args.kwargs.get("follow_redirects") is False


@pytest.mark.asyncio
async def test_haravan_order_service_attach_and_remove_file(mock_admin_user):
    """Kiểm tra HaravanOrderService cập nhật đúng trường internal và lịch sử audit trên PostgreSQL."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder
    from app.services.haravan_order_service import HaravanOrderService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            db.add(
                HaravanOrder(
                    id="999111",
                    order_number="#NA999111",
                    order_processing_status="Đã phân tuyến",
                    payload={"id": "999111", "order_number": "#NA999111"},
                    internal={"order_processing_status": "Đã phân tuyến", "history": []},
                )
            )
            await db.commit()

        svc = HaravanOrderService(session_factory=session_local)
        with patch("app.services.haravan_order_service.arito_service.get_inventory_by_skus", new_callable=AsyncMock, return_value={}):
            # 1. Attach file đơn hàng
            updated = await svc.attach_order_file(
                order_id_or_sn="999111",
                file_type="order",
                file_url="https://namanapi.namanmarket.com/orders/2026/10/invoice.pdf",
                file_name="invoice.pdf",
                current_user=mock_admin_user,
            )
            assert updated["internal"]["order_file"] == "https://namanapi.namanmarket.com/orders/2026/10/invoice.pdf"
            assert updated["internal"]["order_file_name"] == "invoice.pdf"
            assert updated["internal"]["order_file_uploaded_by"] == "admin"
            assert updated["internal"]["history"][-1]["action"] == "Upload file đơn hàng"

            # 2. Attach file vận đơn
            updated_track = await svc.attach_order_file(
                order_id_or_sn="999111",
                file_type="tracking",
                file_url="https://namanapi.namanmarket.com/orders/2026/10/tracking.pdf",
                file_name="tracking.pdf",
                current_user=mock_admin_user,
            )
            assert updated_track["internal"]["tracking_file"] == "https://namanapi.namanmarket.com/orders/2026/10/tracking.pdf"
            assert updated_track["internal"]["history"][-1]["action"] == "Upload file vận đơn"

            # 3. Remove file
            removed = await svc.remove_order_file(
                order_id_or_sn="999111",
                file_type="order",
                current_user=mock_admin_user,
            )
            assert "order_file" not in removed["internal"]
            assert removed["internal"]["history"][-1]["action"] == "Xóa file đơn hàng"
    finally:
        await engine.dispose()


def test_api_upload_order_file_endpoint(mock_admin_user):
    """Kiểm tra API POST /api/v1/haravan/orders/{order_id}/files/upload."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    client = TestClient(app)

    sample_order = {
        "id": 999111,
        "order_number": "#NA999111",
        "internal": {},
    }

    with (
        patch.object(haravan_order_service, "get_order_detail", new_callable=AsyncMock, return_value=sample_order),
        patch.object(file_service, "upload_file", new_callable=AsyncMock) as mock_upload,
    ):
        mock_upload.return_value = (True, "https://namanapi.namanmarket.com/orders/test.pdf", "")
        with patch.object(haravan_order_service, "attach_order_file", new_callable=AsyncMock) as mock_attach:
            mock_attach.return_value = sample_order

            response = client.post(
                "/api/v1/haravan/orders/999111/files/upload",
                files={"file": ("test.pdf", b"%PDF-1.4 test", "application/pdf")},
                data={"file_type": "order"},
            )

            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["data"]["file_info"]["name"] == "test.pdf"
            assert data["data"]["file_info"]["url"] == "https://namanapi.namanmarket.com/orders/test.pdf"

    app.dependency_overrides.clear()


def test_api_delete_order_file_endpoint(mock_admin_user):
    """Kiểm tra API DELETE /api/v1/haravan/orders/{order_id}/files/{file_type}."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    client = TestClient(app)

    sample_order = {"id": 999111, "order_number": "#NA999111", "internal": {}}

    with patch.object(haravan_order_service, "remove_order_file", new_callable=AsyncMock) as mock_remove:
        mock_remove.return_value = sample_order

        response = client.delete("/api/v1/haravan/orders/999111/files/order")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "gỡ bỏ" in data["message"].lower()

    app.dependency_overrides.clear()


def test_api_download_proxy_endpoint(mock_admin_user):
    """Kiểm tra API GET /api/v1/haravan/orders/{order_id}/files/{file_type}/download."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    client = TestClient(app)

    sample_order = {
        "id": 999111,
        "order_number": "#NA999111",
        "internal": {
            "order_file": "https://namanapi.namanmarket.com/orders/test.pdf",
        },
    }

    with patch.object(haravan_order_service, "get_order_detail", new_callable=AsyncMock) as mock_detail:
        mock_detail.return_value = sample_order
        with patch.object(file_service, "download_file_bytes", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = (True, b"%PDF-1.4 binary content", "application/pdf", "test.pdf")

            response = client.get("/api/v1/haravan/orders/999111/files/order/download")
            assert response.status_code == 200
            assert response.content == b"%PDF-1.4 binary content"
            assert response.headers["content-type"] == "application/pdf"
            assert "test.pdf" in response.headers["content-disposition"]

    app.dependency_overrides.clear()
