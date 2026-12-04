from datetime import date
import logging

from app.fb_payment_reconcile_service import FbPaymentReconcileService


def test_import_card_payments_maps_pingpong_3036_and_airwallex_6278() -> None:
    class Settings:
        fb_card_payment_source_sheet_id = "source"
        fb_reconcile_sheet_id = "target"
        fb_card_payment_source_pingpong_sheet_name = "pingpong"
        fb_card_payment_source_airwallex_sheet_name = "airwallex"
        fb_card_payment_target_sheet_name = "ADS"
        fb_card_payment_start_date = "2026-10-27"

    ping_header = [""] * 21
    ping_header[2] = "Clearing date"
    ping_row = [""] * 21
    ping_row[2] = "10/27/2026 14:43"
    ping_row[4] = "100"
    ping_row[5] = "VND"
    ping_row[12] = "532959***3036"
    ping_row[19] = "FACEBK *3036"

    air_header = [""] * 26
    air_header[9] = "Status"
    air_row = [""] * 26
    air_row[8] = "28/10/2026 08:00:00"
    air_row[9] = "Settled"
    air_row[14] = "VND"
    air_row[15] = "200"
    air_row[19] = "Card: phan quang huy, **6278"
    air_row[25] = "FACEBK *6278"

    ads_header = ["Tháng", "Ngày", "", "VNĐ", "", "", "", "", "", "USD", "", "Card", "Merchant Name", "FB_label", "Nhan", "", ""]

    class FakeGoogle:
        def __init__(self) -> None:
            self.writes = []

        def fetch_sheet_values(self, *, spreadsheet_id, sheet_name, cell_range):  # noqa: ANN001
            if sheet_name == "pingpong":
                return {"values": [ping_header, ping_row]}
            if sheet_name == "airwallex":
                return {"values": [air_header, air_row]}
            assert spreadsheet_id == "target"
            return {"values": [[""] for _ in range(8)] + [ads_header]}

        def update_sheet_values(self, **kwargs):  # noqa: ANN003
            self.writes.append(kwargs)
            return {"ok": True}

    google = FakeGoogle()
    service = FbPaymentReconcileService(
        settings=Settings(), google=google, storage=None, logger=logging.getLogger("test")
    )
    result = service.import_card_payments()

    assert result["written_rows"] == 2
    assert result["counts_by_card"] == {"3036": 1, "6278": 1}
    assert google.writes[0]["cell_range"] == "A10:Q11"
    assert google.writes[0]["values"][0][11].endswith("3036")
    assert google.writes[0]["values"][1][11].endswith("6278")
