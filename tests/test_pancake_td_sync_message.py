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


def test_build_message_falls_back_to_created_pancake_ids_only() -> None:
    for codes in ([], [None], [" - "]):
        message = _service().build_message(
            {
                "ok": True,
                "created": 1,
                "created_order_codes": codes,
                "created_order_ids": [102],
                "processed_order_ids": [101, 102],
                "created_order_links": ["https://example.org/orders/list?orderUID=TD_TEST"],
            }
        )

        assert message.splitlines()[3] == "Mã đơn đã đồng bộ: 102"


def test_build_message_does_not_pair_old_compacted_codes_with_wrong_ids() -> None:
    message = _service().build_message(
        {"ok": True, "created": 2, "created_order_codes": ["JCT102"], "created_order_ids": [101, 102]}
    )
    assert message.splitlines()[3] == "Mã đơn đã đồng bộ: 101, 102"


def test_build_message_keeps_codes_beyond_first_twenty() -> None:
    codes = [f"JCT{number}" for number in range(101, 122)]
    message = _service().build_message({"ok": True, "created": len(codes), "created_order_codes": codes})
    assert message.splitlines()[3] == "Mã đơn đã đồng bộ: " + ", ".join(codes)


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
