from __future__ import annotations

from app.pancake_td_sync_service import PancakeToThaiDuongSyncService


def _service() -> PancakeToThaiDuongSyncService:
    return PancakeToThaiDuongSyncService.__new__(PancakeToThaiDuongSyncService)


def test_extract_order_code_supports_pancake_order_code_field() -> None:
    service = _service()

    assert service._extract_order_code(
        {"id": "internal-id", "order_code": "JC261213-221834"},
        {"pancake": {}},
    ) == "JC261213-221834"


def test_build_message_uses_short_success_format() -> None:
    message = _service().build_message(
        {
            "ok": True,
            "failed": 0,
            "created": 1,
            "created_order_codes": ["RZ261213-221834"],
            "skipped_before_cursor": 1,
        }
    )

    assert message == (
        "✅ Đã đồng bộ Pancake → Thái Dương\n"
        "Pancake → Thái Dương\n"
        "Đơn đã tạo: 1\n"
        "Mã đơn đã đồng bộ: RZ261213-221834\n"
        "Đơn trước mốc bỏ qua: 1"
    )


def test_build_message_keeps_one_short_error_line() -> None:
    message = _service().build_message(
        {
            "ok": False,
            "failed": 1,
            "created": 0,
            "created_order_codes": [],
            "skipped_before_cursor": 0,
            "errors": ["Lỗi thử nghiệm"],
        }
    )

    assert message.endswith("\nLỗi: Lỗi thử nghiệm")
    assert "Run:" not in message
    assert "Lỗi chi tiết:" not in message
