"""Cầu nối Dropo landing -> Pancake POS.

Luồng: khách đặt hàng trên vayxath.com/vxvNNN -> Dropo thu lead -> Dropo đổ
sang Google Sheet tab "Leads" -> service này đọc dòng chưa đồng bộ và tạo đơn
trong Pancake POS, rồi ghi order id ngược lại Sheet.

Vì sao mốc chống trùng nằm ở Sheet chứ không phải file state:
    Service này chạy được cả trên máy local lẫn GitHub Actions / Render, nơi
    ổ đĩa là ephemeral. File state sẽ mất sau mỗi lần chạy và đơn sẽ bị tạo
    trùng. Cột "Pancake Order ID" trong Sheet là nguồn sự thật duy nhất, bền
    qua mọi lần deploy.

Cấu hình theo profile giống phần còn lại của app: biến môi trường có tiền tố
(vd ADS2_) được ưu tiên, không có thì rơi về biến không tiền tố.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests

from app.exceptions import PancakeApiError, ValidationError
from app.pancake_pos_client import PancakePosClient
from app.settings import Settings

SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

COL_ORDER_ID = "Pancake Order ID"
COL_SYNC_STATUS = "Sync status"

SKIP_PREFIX = "BỎ QUA"
HANOI_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

# Giá SALE legacy của các nguồn Dropo/VAYXA cũ: tính theo từng sản phẩm,
# giảm 15%. Storefront JC hiện tại đã trả về giá gốc nên không được tự áp sale
# khi link đơn sang Pancake.
SALE_PERCENT = 15
WEB_SALE_PERCENT = 0
SALE_PRODUCT_CODES = frozenset({
    "JC-A-146", "JC-A-158", "JC-Q-158",
    "JC-V-145", "JC-V-123", "JC-V-236",
})

# Bắt mã dạng VXV002-DEN-M / VXV008-XANH MINT-XL, chấp nhận hậu tố lô "-B1".
SKU_PATTERN = re.compile(
    r"VXV\d{3}-[^()·|,]+?-(?:XXL|XL|L|M)(?=-B\d+|[\s)·|,]|$)",
    re.IGNORECASE,
)


def _env(name: str, prefix: str, default: str = "") -> str:
    """Đọc biến môi trường theo profile, cùng quy ước với _profile_env trong settings.

    prefix là tên profile viết hoa KHÔNG kèm gạch dưới (vd "ADS2"); hàm tự nối
    thành ADS2_TEN_BIEN. Không có biến theo profile thì rơi về biến không tiền tố.
    """
    if prefix:
        scoped = os.getenv(f"{prefix}_{name}")
        if scoped is not None and scoped.strip():
            return scoped.strip()
    return (os.getenv(name) or default).strip()


def _env_flag(name: str, prefix: str, default: str = "0") -> bool:
    return _env(name, prefix, default).lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, prefix: str, default: int) -> int:
    raw = _env(name, prefix, str(default))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@dataclass
class BridgeConfig:
    enabled: bool = False
    dry_run: bool = True
    spreadsheet_id: str = ""
    sheet_tab: str = "Leads"
    sku_map_path: str = ""
    max_rows: int = 500
    batch_limit: int = 25
    poll_seconds: int = 300
    warehouse_id: str = ""
    order_status: int = 0
    order_source_name: str = "Dropo"
    order_source_id: str = ""
    # Pancake lưu giá ở đơn vị nhỏ (minor unit): 849 THB -> 84900.
    # Bảng map SKU đọc từ chính Pancake cho retail_price_minor = 84900 với
    # sản phẩm bán 849 THB, nên hệ số mặc định là 100. Tách ra thành biến môi
    # trường để nếu shop cấu hình khác thì đổi được mà không phải sửa code.
    price_scale: int = 100
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_refresh_token: str = ""
    oauth_token_uri: str = DEFAULT_TOKEN_URI

    @classmethod
    def from_env(cls, prefix: str = "") -> "BridgeConfig":
        return cls(
            enabled=_env_flag("DROPO_PANCAKE_BRIDGE_ENABLED", prefix, "0"),
            dry_run=_env_flag("DROPO_PANCAKE_BRIDGE_DRY_RUN", prefix, "1"),
            spreadsheet_id=_env("DROPO_PANCAKE_SHEET_ID", prefix),
            sheet_tab=_env("DROPO_PANCAKE_SHEET_TAB", prefix, "Leads"),
            sku_map_path=_env("DROPO_PANCAKE_SKU_MAP_PATH", prefix),
            max_rows=_env_int("DROPO_PANCAKE_MAX_ROWS", prefix, 500),
            batch_limit=_env_int("DROPO_PANCAKE_BATCH_LIMIT", prefix, 25),
            poll_seconds=_env_int("DROPO_PANCAKE_POLL_SECONDS", prefix, 300),
            warehouse_id=_env("DROPO_PANCAKE_WAREHOUSE_ID", prefix),
            order_status=_env_int("DROPO_PANCAKE_ORDER_STATUS", prefix, 0),
            order_source_name=_env("DROPO_PANCAKE_ORDER_SOURCE_NAME", prefix, "Dropo"),
            order_source_id=_env("DROPO_PANCAKE_ORDER_SOURCE_ID", prefix),
            price_scale=_env_int("DROPO_PANCAKE_PRICE_SCALE", prefix, 100),
            # Dùng chung OAuth Google đã có sẵn của app; ưu tiên biến riêng nếu khai.
            oauth_client_id=(
                _env("DROPO_PANCAKE_OAUTH_CLIENT_ID", prefix)
                or _env("RECONCILE_COD_SHEET_OAUTH_CLIENT_ID", prefix)
                or _env("BOT3_GOOGLE_OAUTH_CLIENT_ID", prefix)
            ),
            oauth_client_secret=(
                _env("DROPO_PANCAKE_OAUTH_CLIENT_SECRET", prefix)
                or _env("RECONCILE_COD_SHEET_OAUTH_CLIENT_SECRET", prefix)
                or _env("BOT3_GOOGLE_OAUTH_CLIENT_SECRET", prefix)
            ),
            oauth_refresh_token=(
                _env("DROPO_PANCAKE_OAUTH_REFRESH_TOKEN", prefix)
                or _env("RECONCILE_COD_SHEET_OAUTH_REFRESH_TOKEN", prefix)
                or _env("BOT3_GOOGLE_OAUTH_REFRESH_TOKEN", prefix)
            ),
            oauth_token_uri=(
                _env("DROPO_PANCAKE_OAUTH_TOKEN_URI", prefix)
                or _env("RECONCILE_COD_SHEET_OAUTH_TOKEN_URI", prefix)
                or DEFAULT_TOKEN_URI
            ),
        )

    def missing_fields(self) -> list[str]:
        missing: list[str] = []
        if not self.spreadsheet_id:
            missing.append("DROPO_PANCAKE_SHEET_ID")
        if not self.oauth_client_id:
            missing.append("OAUTH_CLIENT_ID")
        if not self.oauth_client_secret:
            missing.append("OAUTH_CLIENT_SECRET")
        if not self.oauth_refresh_token:
            missing.append("OAUTH_REFRESH_TOKEN")
        return missing


@dataclass
class RowResult:
    row_index: int
    status: str  # created | dry_run | skipped | failed
    order_id: str = ""
    message: str = ""


@dataclass
class BridgeReport:
    scanned: int = 0
    pending: int = 0
    created: int = 0
    dry_run: int = 0
    skipped: int = 0
    failed: int = 0
    rows: list[RowResult] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "pending": self.pending,
            "created": self.created,
            "dry_run": self.dry_run,
            "skipped": self.skipped,
            "failed": self.failed,
            "rows": [
                {
                    "row": r.row_index,
                    "status": r.status,
                    "order_id": r.order_id,
                    "message": r.message,
                }
                for r in self.rows
            ],
        }


class DropoPancakeBridge:
    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        *,
        config: BridgeConfig | None = None,
        pancake_client: PancakePosClient | None = None,
        session: Any | None = None,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.config = config or BridgeConfig.from_env(
            os.getenv("ADS_PROFILE_PREFIX", os.getenv("ADS_PROFILE", "")).strip().upper()
        )
        self.pancake = pancake_client or PancakePosClient(settings, logger)
        self.session = session or requests
        self._sku_map: dict[str, dict[str, Any]] | None = None
        self._pancake_catalog: dict[str, list[dict[str, Any]]] = {}
        self._access_token: str = ""
        self._geo_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}

    # ───────────────────────────── public ─────────────────────────────

    def is_configured(self) -> tuple[bool, str]:
        missing = self.config.missing_fields()
        if missing:
            return False, "Thiếu cấu hình: " + ", ".join(missing)
        if not self.pancake.is_configured():
            return False, "Thiếu PANCAKE_SHOP_ID hoặc PANCAKE_ACCESS_TOKEN/PANCAKE_API_KEY."
        if not self.sku_map:
            return False, f"Không đọc được SKU map tại {self.config.sku_map_path!r}."
        return True, ""

    def run_once(self) -> BridgeReport:
        report = BridgeReport()
        ok, reason = self.is_configured()
        if not ok:
            raise ValidationError(reason)

        values = self._fetch_sheet_values()
        if not values:
            return report

        header = [str(c).strip() for c in values[0]]
        columns = self._ensure_tracking_columns(header)
        data_rows = values[1:]
        self._normalize_sheet_timestamps(data_rows, header)
        report.scanned = len(data_rows)

        processed = 0
        for offset, raw_row in enumerate(data_rows):
            row_index = offset + 2  # 1-based, +1 cho header
            row = self._pad(raw_row, len(header))
            existing_id = str(row[columns[COL_ORDER_ID]] or "").strip()
            if existing_id:
                continue
            status_note = str(row[columns[COL_SYNC_STATUS]] or "").strip()
            if status_note.startswith(SKIP_PREFIX):
                # BỎ QUA chỉ là lỗi dữ liệu tạm thời, không phải trạng thái
                # hoàn tất. Địa chỉ/SKU có thể được Dropo cập nhật sau đó;
                # nếu chặn vĩnh viễn ở đây thì đơn sẽ không bao giờ tự link
                # lại dù dữ liệu đã đúng. Lần chạy này sẽ thử lại và ghi đè
                # lý do mới nếu dữ liệu vẫn chưa đủ.
                self.logger.info("Dòng %s đang ở trạng thái BỎ QUA; thử lại dữ liệu đã cập nhật.", row_index)
            phone = self._clean_phone(
                self._cell(
                    row,
                    header,
                    "เบอร์โทรศัพท์ / Phone",
                    "Số điện thoại",
                    "SĐT",
                    "Điện thoại",
                    "sdt",
                    "c_sdt",
                )
            )
            if not phone:
                continue
            if self._is_invalid_phone(phone):
                message = "SĐT không hợp lệ sau khi chuẩn hóa; sửa lại SĐT rồi xóa Sync status để thử lại."
                if status_note.startswith(SKIP_PREFIX) and "sđt không hợp lệ" in status_note.lower():
                    continue
                report.skipped += 1
                report.rows.append(RowResult(row_index, "skipped", message=message))
                try:
                    self._write_updates(
                        [self._cell_update(columns[COL_SYNC_STATUS], row_index, f"{SKIP_PREFIX}: {message}")]
                    )
                except Exception as write_exc:  # noqa: BLE001
                    self.logger.error(
                        "Không ghi được trạng thái SĐT không hợp lệ của dòng %s vào Sheet: %s",
                        row_index,
                        write_exc,
                    )
                continue

            if processed >= self.config.batch_limit:
                self.logger.info(
                    "Đạt batch_limit=%s, còn dòng chờ ở lần chạy sau.", self.config.batch_limit
                )
                break
            report.pending += 1
            processed += 1

            try:
                payload = self.build_order_payload(
                    row,
                    header,
                    bundle_rows=self._bundle_detail_rows(data_rows, offset, header, row),
                )
            except ValidationError as exc:
                report.skipped += 1
                report.rows.append(RowResult(row_index, "skipped", message=str(exc)))
                self._write_updates(
                    [self._cell_update(columns[COL_SYNC_STATUS], row_index, f"{SKIP_PREFIX}: {exc}")]
                )
                continue

            if self.config.dry_run:
                report.dry_run += 1
                report.rows.append(
                    RowResult(row_index, "dry_run", message=json.dumps(payload, ensure_ascii=False))
                )
                continue

            try:
                self._attach_order_source(payload)
            except ValidationError as exc:
                # Không tạo đơn không có nguồn Dropo: nếu nguồn bị xóa/đổi
                # tên trên Pancake, dừng riêng dòng này để không rơi về
                # Facebook hoặc nguồn mặc định.
                report.failed += 1
                report.rows.append(RowResult(row_index, "failed", message=str(exc)))
                try:
                    self._write_updates(
                        [
                            self._cell_update(
                                columns[COL_SYNC_STATUS], row_index, f"LỖI: {str(exc)[:200]}"
                            )
                        ]
                    )
                except Exception as write_exc:  # noqa: BLE001
                    self.logger.error(
                        "Không ghi được lỗi nguồn đơn của dòng %s vào Sheet: %s",
                        row_index,
                        write_exc,
                    )
                continue

            try:
                created = self.pancake.create_order(payload)
            except (PancakeApiError, ValidationError) as exc:
                report.failed += 1
                report.rows.append(RowResult(row_index, "failed", message=str(exc)))
                try:
                    self._write_updates(
                        [self._cell_update(columns[COL_SYNC_STATUS], row_index, f"LỖI: {str(exc)[:200]}")]
                    )
                except Exception as write_exc:  # noqa: BLE001
                    # Lỗi dữ liệu của một dòng không được biến thành lỗi hạ tầng
                    # của cả phiên; phiên 10 phút sau sẽ quét lại dòng này.
                    self.logger.error(
                        "Không ghi được lỗi của dòng %s vào Sheet: %s",
                        row_index,
                        write_exc,
                    )
                continue

            order_id = self._extract_order_id(created)
            if not order_id:
                # Pancake đã nhận đơn nhưng không trả về id nào nhận ra được.
                # Ghi ô trống = lần chạy sau coi như chưa xử lý = tạo đơn TRÙNG.
                # Nên vẫn phải đánh dấu dòng, kèm custom_id để tra lại trong Pancake.
                order_id = f"?{payload.get('custom_id', 'DA-TAO-KHONG-RO-ID')}"
                self.logger.error(
                    "Dòng %s: Pancake nhận đơn nhưng không trả order id. "
                    "Đánh dấu %r để không tạo trùng; anh tra trong Pancake theo custom_id rồi sửa lại ô này.",
                    row_index,
                    order_id,
                )
            report.created += 1
            report.rows.append(RowResult(row_index, "created", order_id=order_id))

            # Ghi ngược NGAY sau từng đơn, không gom cuối vòng lặp.
            # Nếu tiến trình chết giữa chừng mà chưa ghi, lần chạy sau sẽ thấy
            # ô trống và tạo đơn TRÙNG - khách nhận hai kiện COD.
            try:
                self._write_updates(
                    [
                        self._cell_update(columns[COL_ORDER_ID], row_index, order_id),
                        self._cell_update(columns[COL_SYNC_STATUS], row_index, "OK"),
                    ]
                )
            except Exception:  # noqa: BLE001
                self.logger.critical(
                    "ĐÃ TẠO đơn Pancake %s cho dòng %s NHƯNG ghi ngược Sheet thất bại. "
                    "Điền tay order id vào cột %r trước lần chạy sau, nếu không sẽ tạo đơn trùng. "
                    "Đơn mang custom_id=%s.",
                    order_id,
                    row_index,
                    COL_ORDER_ID,
                    payload.get("custom_id", ""),
                )
                raise

        return report

    # ─────────────────────────── payload ────────────────────────────

    @property
    def sku_map(self) -> dict[str, dict[str, Any]]:
        if self._sku_map is None:
            self._sku_map = self._load_sku_map()
        return self._sku_map

    @property
    def _uses_pancake_catalog(self) -> bool:
        return self.config.sku_map_path.strip().lower().startswith("pancake:")

    def resolve_jennie_items(
        self,
        row: list[Any],
        header: list[str],
        *,
        bundle_rows: list[list[Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Map mã sản phẩm + màu + size Jennie sang biến thể Pancake."""
        if not self._pancake_catalog:
            _ = self.sku_map
        get = lambda *names: self._cell(row, header, *names)  # noqa: E731
        raw_codes = get("SKU Code", "sku_code", "sku_codes")
        codes = self._split_order_values(raw_codes)
        if not codes:
            codes = self._split_order_values(
                get("Mã SP", "Mã sản phẩm", "ma_sp", "SKU", "sku", "san_pham")
            )
        if not codes:
            raise ValidationError("thiếu SKU sản phẩm Jennie trong lead")

        # Landing dùng một cột Màu/Size chung khi khách chọn cùng một lựa
        # chọn cho cả bundle. Nếu chỉ đọc các cột theo từng sản phẩm (mau1,
        # size1...), đơn nhiều sản phẩm sẽ rơi xuống biến thể đầu tiên trong
        # catalog và làm sai size/màu khách đặt.
        shared_color = str(get("Màu", "mau", "color") or "").strip()
        shared_size = str(get("Size", "size") or "").strip()
        summary_options = self._parse_jennie_summary(
            get(
                "Tóm tắt đơn",
                "Tóm tắt",
                "tom_tat",
                "summary",
                "san_pham",
                "Selected SKUs",
                "selected_skus",
                "Item choices in combo",
                "item_choices",
            )
        )
        summary_sequence = summary_options.get("__sequence__", [])
        detail_rows = [row] + list(bundle_rows or [])

        # The JC sheet stores only the first SKU in the main row.  The full
        # order is represented by the checkout summary and by one ``jcpost``
        # row per following item.  Treat the summary sequence as the
        # authoritative order when it contains explicit product codes; using
        # only the main-row SKU silently drops the remaining products.
        summary_codes = [
            self._normalize_jennie_code(option.get("code"))
            for option in summary_sequence
        ]
        if summary_sequence and all(summary_codes):
            if len(summary_codes) < len(codes):
                raise ValidationError(
                    "tóm tắt đơn không đủ mã để đối chiếu bundle sản phẩm"
                )
            # Equal-length lists still need order validation below; only use
            # the summary to expand the main-row list when the sheet stored
            # just the first SKU there.
            if len(summary_codes) > len(codes):
                codes = summary_codes
        elif bundle_rows:
            detail_codes = [
                self._normalize_jennie_code(
                    self._cell(detail, header, "Mã SP", "Mã sản phẩm", "ma_sp", "SKU", "sku", "san_pham")
                )
                for detail in bundle_rows
            ]
            detail_codes = [code for code in detail_codes if code]
            if detail_codes:
                codes = codes[:1] + detail_codes

        if summary_sequence and len(summary_sequence) != len(codes):
            raise ValidationError(
                "tóm tắt đơn không đủ dòng để đối chiếu mã sản phẩm trong bundle"
            )
        summary_occurrences: dict[str, int] = {}
        items: list[dict[str, Any]] = []
        for index, raw_code in enumerate(codes, start=1):
            code = self._normalize_jennie_code(raw_code)
            detail_row = detail_rows[index - 1] if index <= len(detail_rows) else []
            detail_get = lambda *names: self._cell(detail_row, header, *names)  # noqa: E731
            detail_code = self._normalize_jennie_code(
                detail_get("Mã SP", "Mã sản phẩm", "ma_sp", "SKU", "sku", "san_pham")
            )
            if detail_code != code:
                detail_row = next(
                    (
                        candidate
                        for candidate in detail_rows[index:]
                        if self._normalize_jennie_code(
                            self._cell(candidate, header, "Mã SP", "Mã sản phẩm", "ma_sp", "SKU", "sku", "san_pham")
                        )
                        == code
                    ),
                    detail_row,
                )
                detail_get = lambda *names: self._cell(detail_row, header, *names)  # noqa: E731
            occurrence = summary_occurrences.get(code, 0)
            summary_candidates = summary_options.get(code, [])
            summary_option = (
                summary_candidates[occurrence]
                if occurrence < len(summary_candidates)
                else {}
            )
            summary_occurrences[code] = occurrence + 1
            # A bundle must carry an explicit product code on every summary
            # line. Without it, the shared color/size columns are ambiguous:
            # they often contain the first product's choice and can silently
            # map a later black item to the cream variation.
            if summary_sequence:
                sequential_option = summary_sequence[index - 1]
                sequential_code = self._normalize_jennie_code(
                    sequential_option.get("code")
                )
                if sequential_code and sequential_code != code:
                    raise ValidationError(
                        f"tóm tắt đơn lệch thứ tự/mã sản phẩm tại item {index}: "
                        f"cần {code}, nhận {sequential_code or '?'}"
                    )
                if len(codes) > 1 and not sequential_code:
                    raise ValidationError(
                        f"tóm tắt đơn thiếu mã sản phẩm tại item {index} ({code})"
                    )
                summary_option = sequential_option
            # Tóm tắt đơn là snapshot lựa chọn theo từng sản phẩm tại lúc
            # checkout. Ưu tiên nó trước các cột Màu/Size dùng chung của dòng
            # chính; các cột dùng chung có thể còn giữ lựa chọn của sản phẩm
            # đầu tiên và làm sản phẩm màu Đen bị map nhầm sang Kem.
            column_color = str(
                get(f"mau{index}", f"color{index}", f"Màu {index}") or ""
            ).strip()
            detail_color = str(detail_get("Màu", "mau", "color") or "").strip()
            column_size = str(get(f"size{index}", f"Size {index}") or "").strip()
            detail_size = str(detail_get("Size", "size") or "").strip()
            if len(codes) > 1 and not summary_option and not (
                (column_color or detail_color) and (column_size or detail_size)
            ):
                raise ValidationError(
                    f"thiếu màu/size riêng cho item {index} ({code}); "
                    "không dùng màu/size dùng chung để tránh map nhầm"
                )
            color = str(
                summary_option.get("color") or column_color or detail_color or shared_color
            ).strip()
            size = str(
                summary_option.get("size") or column_size or detail_size or shared_size
            ).strip()
            quantity_raw = get(f"sl{index}", f"qty{index}", f"Quantity {index}")
            if not quantity_raw:
                quantity_raw = detail_get("Số lượng", "sl", "quantity", "qty")
            # The independent JC sheet stores the bundle total on the main
            # row. Use the per-item quantity from the checkout summary when
            # it is available, otherwise the first SKU incorrectly receives
            # the total quantity (e.g. 156 x2 + 154 x1).
            if summary_option.get("quantity") is not None:
                quantity_raw = summary_option["quantity"]
            if not quantity_raw and len(codes) == 1:
                quantity_raw = get("Số lượng", "sl", "quantity", "qty")
            quantity = self._to_int(quantity_raw) or 1

            chosen = self._choose_jennie_variation(
                self._pancake_catalog.get(code, []), color=color, size=size
            )
            if not chosen:
                raise ValidationError(
                    f"không map được biến thể Jennie {code} / màu {color or '?'} / size {size or '?'}"
                )
            retail = self._to_int(chosen.get("retail_price"))
            item: dict[str, Any] = {
                "variation_id": chosen["variation_id"],
                "quantity": quantity,
                "variation_info": {
                    "sku": chosen.get("variation_sku") or code,
                    "product_code": code,
                },
            }
            if retail > 0:
                item["variation_info"]["retail_price"] = retail
            # The Sheet is the source of truth for the amount the customer
            # actually saw on the storefront.  Keep the per-line web price
            # temporarily so build_order_payload can send Pancake an exact
            # item discount instead of proportionally redistributing the
            # order-level difference across variants.
            sheet_price_raw = ""
            for price_name in (
                "Unit price",
                "unit_price",
                "Đơn giá",
                "Gia don",
                "Giá",
                "Giá bán",
                "price",
            ):
                candidate_price = detail_get(price_name)
                if str(candidate_price or "").strip():
                    sheet_price_raw = candidate_price
                    break
            if not sheet_price_raw:
                for price_name in (
                    f"unit_price{index}",
                    f"gia{index}",
                    f"Giá {index}",
                    f"Đơn giá {index}",
                ):
                    candidate_price = get(price_name)
                    if str(candidate_price or "").strip():
                        sheet_price_raw = candidate_price
                        break
            if not sheet_price_raw and len(codes) == 1:
                for price_name in (
                    "Unit price",
                    "unit_price",
                    "Đơn giá",
                    "Gia don",
                    "Giá",
                    "Giá bán",
                    "price",
                ):
                    candidate_price = get(price_name)
                    if str(candidate_price or "").strip():
                        sheet_price_raw = candidate_price
                        break
            sheet_price_minor = self._to_minor(
                sheet_price_raw,
                self.config.price_scale if self.config.price_scale > 0 else 1,
            )
            if sheet_price_minor > 0:
                item["variation_info"]["web_unit_price"] = sheet_price_minor
            items.append(item)
        return items

    @classmethod
    def _parse_jennie_summary(cls, value: Any) -> dict[str, list[dict[str, Any]]]:
        """Parse per-item color, size and quantity from a JC checkout summary.

        The main row can be written before hidden ``jcpost`` rows arrive. The
        summary is written atomically with that row, so it is the reliable
        fallback for mixed bundles and for the first run of the bridge.
        Repeated product codes remain occurrence-aware so two sizes of the
        same code do not get merged accidentally.
        """
        text = str(value or "").strip()
        if not text:
            return {}
        result: dict[str, list[dict[str, Any]]] = {}
        choice_pattern = re.compile(
            r"\((?P<color>[^()/|]+)\s*/\s*(?P<size>[^()|]+)\)"
            r"\s*x\s*(?P<quantity>\d+)",
            re.IGNORECASE,
        )
        code_pattern = re.compile(r"JC(?:-[A-Z]+-\d+|[A-Z]+-?\d+)", re.IGNORECASE)
        sequence: list[dict[str, Any]] = []
        for segment in re.split(r"\s*\|\s*", text):
            match = choice_pattern.search(segment)
            if not match:
                continue
            code_matches = list(code_pattern.finditer(segment[: match.start()]))
            code = (
                cls._normalize_jennie_code(code_matches[-1].group(0))
                if code_matches
                else ""
            )
            item = {
                "code": code,
                "color": match.group("color").strip(),
                "size": match.group("size").strip(),
                "quantity": int(match.group("quantity")),
            }
            sequence.append(item)
            if code:
                result.setdefault(code, []).append(item)
        if sequence:
            result["__sequence__"] = sequence
        return result

    def resolve_items(self, selected_skus: str, fallback_sku: str = "") -> list[dict[str, Any]]:
        """Tách chuỗi Selected SKUs thành danh sách item Pancake, gộp số lượng.

        Mỗi item mang retail_price = giá niêm yết gốc trong Pancake. Phần khuyến
        mãi được tính ở cấp đơn rồi phân bổ sang ``discount_each_product`` vì
        Pancake POS bỏ qua ``total_discount`` nếu chỉ gửi ở cấp đơn.
        """
        found = SKU_PATTERN.findall(str(selected_skus or ""))
        if not found and fallback_sku:
            candidate = " ".join(str(fallback_sku).upper().split())
            if candidate in self.sku_map:
                found = [candidate]

        counts: dict[str, int] = {}
        for raw in found:
            key = " ".join(str(raw).upper().split())
            if key in self.sku_map:
                counts[key] = counts.get(key, 0) + 1
            else:
                self.logger.warning("SKU không có trong map, bỏ qua: %s", key)

        items: list[dict[str, Any]] = []
        for sku, qty in counts.items():
            entry = self.sku_map[sku]
            retail = self._to_int(entry.get("retail_price_minor"))
            item: dict[str, Any] = {
                "variation_id": entry["variation_id"],
                "quantity": qty,
                "variation_info": {"sku": sku},
            }
            product_code = self._normalize_jennie_code(entry.get("product_code"))
            if product_code in SALE_PRODUCT_CODES:
                item["variation_info"]["product_code"] = product_code
            if retail > 0:
                item["variation_info"]["retail_price"] = retail
            items.append(item)
        return items

    @classmethod
    def _item_product_code(cls, item: dict[str, Any]) -> str:
        info = item.get("variation_info") or {}
        direct = cls._normalize_jennie_code(info.get("product_code") or info.get("product_id"))
        if re.fullmatch(r"JC-[A-Z]+-\d+[A-Z]*", direct):
            return direct
        raw_sku = str(info.get("sku") or "").upper().strip()
        match = re.match(r"(JC-[A-Z]+-\d+)(?:-|$)", raw_sku)
        return match.group(1) if match else ""

    @classmethod
    def _sale_discount_minor(cls, items: list[dict[str, Any]]) -> int:
        """Tính giảm SALE theo từng dòng hàng, đơn vị Pancake là minor."""
        total = 0
        for item in items:
            info = item.get("variation_info") or {}
            retail_minor = cls._to_int(info.get("retail_price"))
            quantity = cls._to_int(item.get("quantity"))
            if retail_minor <= 0 or quantity <= 0:
                continue
            if cls._item_product_code(item) not in SALE_PRODUCT_CODES:
                continue
            # Retail price của Pancake là THB × 100. Cắt phần lẻ ở THB trước
            # khi nhân 15%, đúng với storefront đã hiển thị số nguyên.
            retail_thb = retail_minor // 100
            discount_thb = retail_thb * SALE_PERCENT // 100
            total += discount_thb * 100 * quantity
        return total

    @classmethod
    def _percent_discount_minor(cls, items: list[dict[str, Any]], percent: int) -> int:
        """Tính giảm theo một tỷ lệ cố định trên mọi mã của storefront JC."""
        total = 0
        for item in items:
            info = item.get("variation_info") or {}
            retail_minor = cls._to_int(info.get("retail_price"))
            quantity = cls._to_int(item.get("quantity"))
            if retail_minor <= 0 or quantity <= 0:
                continue
            retail_thb = retail_minor // 100
            discount_thb = retail_thb * int(percent) // 100
            total += discount_thb * 100 * quantity
        return total

    def _order_discount_minor(self, items: list[dict[str, Any]], total_minor: int) -> int:
        """Tính tổng giảm giá: tổng giá niêm yết trừ đi số khách trả.

        Không đọc chữ "Bundle 2 ลด 10%" để suy ra 10% — lấy thẳng hiệu số giữa
        giá gốc và cột Order value mà landing đã tính sẵn. Cách này ăn theo đúng
        phép làm tròn của landing và tự đúng cả khi anh đổi mức giảm sau này,
        không phải sửa code.
        """
        subtotal = sum(
            self._to_int(i.get("variation_info", {}).get("retail_price")) * self._to_int(i.get("quantity"))
            for i in items
        )
        if subtotal <= 0 or total_minor <= 0:
            return 0
        inferred = subtotal - total_minor
        sale_discount = self._sale_discount_minor(items)
        if inferred <= 0:
            return sale_discount
        discount = max(sale_discount, inferred)
        if discount >= subtotal:
            # Giảm bằng cả đơn = biếu không. Gần như chắc chắn dữ liệu sai.
            self.logger.error(
                "Bỏ qua giảm giá bất thường: giá gốc %s, khách trả %s", subtotal, total_minor
            )
            return 0
        return discount

    def _apply_item_discounts(
        self,
        items: list[dict[str, Any]],
        total_discount: int,
        *,
        fixed_percent: int | None = None,
    ) -> None:
        """Gắn giảm giá vào từng item để Pancake thực sự tính vào đơn.

        ``total_discount`` vẫn được giữ ở cấp đơn để audit, nhưng Pancake POS
        tính tiền theo ``discount_each_product``. SALE được ưu tiên theo đúng
        15% từng sản phẩm; phần giảm còn lại (ví dụ Bundle) được phân bổ theo
        giá trị từng dòng.
        """
        target = max(0, self._to_int(total_discount))
        if target <= 0:
            return

        if fixed_percent is not None:
            for item in items:
                info = item.get("variation_info") or {}
                retail_minor = self._to_int(info.get("retail_price"))
                quantity = self._to_int(item.get("quantity"))
                if retail_minor <= 0 or quantity <= 0:
                    continue
                retail_thb = retail_minor // 100
                unit_discount = retail_thb * int(fixed_percent) // 100 * 100
                if unit_discount > 0:
                    item["discount_each_product"] = unit_discount
                    item["is_discount_percent"] = False
            return

        line_data: list[dict[str, int | dict[str, Any]]] = []
        sale_total = 0
        for item in items:
            info = item.get("variation_info") or {}
            retail_minor = self._to_int(info.get("retail_price"))
            quantity = self._to_int(item.get("quantity"))
            if retail_minor <= 0 or quantity <= 0:
                continue
            sale_unit = 0
            web_unit_price = self._to_int(info.get("web_unit_price"))
            if web_unit_price > 0 and web_unit_price <= retail_minor:
                # Exact Sheet line price wins over the legacy sale fallback.
                # Pancake receives the difference per unit, preserving the
                # selected color/size line price without rounding drift.
                sale_unit = retail_minor - web_unit_price
            elif self._item_product_code(item) in SALE_PRODUCT_CODES:
                sale_unit = (retail_minor // 100) * SALE_PERCENT // 100 * 100
            sale_line = min(retail_minor * quantity, sale_unit * quantity)
            sale_total += sale_line
            line_data.append({
                "item": item,
                "retail": retail_minor,
                "quantity": quantity,
                "base_unit": sale_unit,
                "line_discount": sale_line,
                "capacity": retail_minor * quantity - sale_line,
            })

        if not line_data:
            return
        remaining = max(0, target - sale_total)
        capacity_total = sum(int(line["capacity"]) for line in line_data)
        if capacity_total > 0 and remaining > 0:
            remaining = min(remaining, capacity_total)
            allocated = 0
            for index, line in enumerate(line_data):
                capacity = int(line["capacity"])
                if index == len(line_data) - 1:
                    extra_line = remaining - allocated
                else:
                    extra_line = remaining * capacity // capacity_total
                quantity = int(line["quantity"])
                extra_unit = extra_line // quantity
                line["line_discount"] = int(line["line_discount"]) + extra_unit * quantity
                allocated += extra_unit * quantity
            # Bù phần dư nhỏ vào các dòng đơn chiếc để tổng giảm luôn khớp.
            remainder = remaining - allocated
            for line in line_data:
                if remainder <= 0:
                    break
                if int(line["quantity"]) == 1:
                    line["line_discount"] = int(line["line_discount"]) + remainder
                    remainder = 0

        for line in line_data:
            item = line["item"]
            quantity = int(line["quantity"])
            line_discount = int(line["line_discount"])
            unit_discount = line_discount // quantity
            if unit_discount > 0:
                item["discount_each_product"] = unit_discount
                item["is_discount_percent"] = False

    def build_order_payload(
        self,
        row: list[Any],
        header: list[str],
        *,
        bundle_rows: list[list[Any]] | None = None,
    ) -> dict[str, Any]:
        get = lambda *names: self._cell(row, header, *names)  # noqa: E731

        scale = self.config.price_scale if self.config.price_scale > 0 else 1
        if self._uses_pancake_catalog:
            items = self.resolve_jennie_items(row, header, bundle_rows=bundle_rows)
        else:
            items = self.resolve_items(
                get("Selected SKUs", "selected_skus"), get("SKU Code", "sku_code")
            )
        if not items:
            raise ValidationError(
                f"không map được SKU nào từ {get('Selected SKUs', 'selected_skus')!r}"
            )

        source_value = self._first_nonempty_cell(
            row,
            header,
            "Nguồn",
            "source",
            "landing_url",
            "Data source",
            "Nguồn dữ liệu",
            "nguon_du_lieu",
        )
        is_web_storefront = self._is_web_storefront_source(source_value)

        total_minor = self._to_minor(
            self._first_nonempty_cell(
                row,
                header,
                "Order value",
                "Giá trị đơn",
                "Tổng đơn",
                "tong_don",
                "value",
            ),
            scale,
        )
        name = str(
            self._first_nonempty_cell(
                row,
                header,
                "ชื่อผู้รับ / Recipient",
                "Tên người nhận",
                "Tên khách",
                "nguoi_nhan",
                "ten_nguoi_nhan",
                "c_ten",
            )
        ).strip()
        phone = self._clean_phone(
            get("เบอร์โทรศัพท์ / Phone", "Số điện thoại", "SĐT", "Điện thoại", "sdt", "c_sdt")
        )
        if not phone:
            raise ValidationError("thiếu số điện thoại")

        note = " | ".join(
            str(part)
            for part in (
                get("ชื่อสินค้า / Product Name", "Tên sản phẩm", "san_pham", "ten_san_pham"),
                get("Combo", "combo"),
                get("Item choices in combo", "SP trong combo", "item_choices"),
                get("Note", "Ghi chú", "ghi_chu", "c_ghichu"),
                f"Nguồn: {self._first_nonempty_cell(row, header, 'Nguồn', 'source', 'landing_url', 'Data source', 'Nguồn dữ liệu', 'nguon_du_lieu') or 'https://th.jcdejc.com/'}",
            )
            if part
        )

        address = str(get("ที่อยู่เต็ม / Address + ZIP", "Địa chỉ", "Địa chỉ giao hàng", "dia_chi_zip", "c_diachi")).strip()
        raw_address = address
        province = str(get("จังหวัด / Province", "Tỉnh/Thành", "Tỉnh thành", "tinh", "c_tinh")).strip()
        post_code = str(get("รหัสไปรษณีย์ / ZIP", "ZIP", "Mã ZIP", "zip", "c_zip")).strip()
        shipping_address = self._enrich_thai_shipping_address(
            {
                "full_name": name,
                "phone_number": phone,
                "address": address,
                "post_code": post_code,
                "country_code": "66",
            },
            raw_address=raw_address,
            province=province,
            post_code=post_code,
            district=str(get("Quận/Huyện", "district_name", "quan_huyen", "c_quan_huyen")).strip(),
            commune=str(get("Phường/Xã", "commune_name", "phuong_xa", "c_phuong_xa")).strip(),
        )
        # The JC order-book has both the source `ma_don` and a separate
        # `Order ID` column populated later with the Pancake numeric ID. Pick
        # the first valid source code instead of treating a blank/legacy alias
        # as authoritative and falling back to DROPO-<timestamp>-<phone>.
        source_order_id = ""
        for source_name in ("ma_don", "Order ID", "order_id"):
            candidate = str(self._cell(row, header, source_name) or "").strip()
            if re.fullmatch(r"(?:JC|DROPO)[A-Z0-9_-]{4,}", candidate, re.IGNORECASE):
                source_order_id = self._public_order_id(candidate)
                break
        # Một số tab Dropo cũ giữ header `ma_don` nhưng dữ liệu thực tế ở ô đó
        # lại là tóm tắt sản phẩm. Chỉ dùng mã đơn có hình dạng JC/DROPO làm
        # custom_id; nếu không thì quay về timestamp + 4 số điện thoại.
        if source_order_id and not re.fullmatch(r"(?:JC|DROPO)[A-Z0-9_-]{4,}", source_order_id, re.IGNORECASE):
            source_order_id = ""
        custom_id = (
            source_order_id
            if source_order_id
            else self._build_custom_id(get("Thời gian", "created_at", "time"), phone)
        )

        subtotal = sum(
            self._to_int(i.get("variation_info", {}).get("retail_price"))
            * self._to_int(i.get("quantity"))
            for i in items
        )
        if is_web_storefront:
            # The Sheet total is the source of truth for the price the
            # customer actually saw. Preserve a historical web sale only when
            # that total is below the catalog subtotal; full-price web orders
            # therefore arrive in Pancake without a stale forced discount.
            web_prices = [
                self._to_int(i.get("variation_info", {}).get("web_unit_price"))
                for i in items
            ]
            if web_prices and all(price > 0 for price in web_prices):
                sheet_total = sum(
                    price * self._to_int(item.get("quantity"))
                    for price, item in zip(web_prices, items)
                )
                total_discount = max(0, subtotal - sheet_total)
                total_minor = sheet_total
            else:
                total_discount = (
                    subtotal - total_minor
                    if subtotal > 0 and 0 < total_minor < subtotal
                    else 0
                )
        else:
            total_discount = self._order_discount_minor(items, total_minor)
        self._apply_item_discounts(
            items,
            total_discount,
            fixed_percent=None,
        )
        for item in items:
            (item.get("variation_info") or {}).pop("web_unit_price", None)
        # Nếu landing cũ chưa biết SALE hoặc khách sửa tổng tiền, vẫn ép giá
        # phải thu về đúng mức giảm tối thiểu của các mã SALE.
        effective_total = total_minor
        if subtotal > 0 and total_discount > 0:
            effective_total = subtotal - total_discount

        payload: dict[str, Any] = {
            # Khoá định danh suy ra từ chính dữ liệu lead (thời gian + đuôi SĐT),
            # ổn định qua mọi lần chạy. Nếu có đơn trùng lọt vào Pancake thì vẫn
            # tra ra được bằng custom_id thay vì phải dò tay.
            "custom_id": custom_id,
            "items": items,
            "shipping_address": shipping_address,
            "bill_full_name": name,
            "bill_phone_number": phone,
            "note": note,
            "status": self.config.order_status,
            "is_free_shipping": True,
            "shipping_fee": 0,
            # Pancake dùng đơn vị nhỏ (849 THB -> 84900). Gửi số thô 849 thì đơn
            # sẽ mang giá trị 8,49 THB.
            "total_price": effective_total,
            "total_discount": total_discount,
            "currency": str(get("Currency", "Tiền tệ", "currency_code") or "THB").strip(),
        }
        # Pancake keeps the amount still phải thu (`cod`) separate from the
        # amount already received by card (`charged_by_card`).  The JC web
        # checkout only forwards an online order after PayPal capture has
        # completed, so mark that amount as card-paid at creation time.  COD
        # rows remain collect-on-delivery.  Only activate this block for a
        # sheet carrying the JC payment columns (or an older row whose note
        # explicitly says PayPal), so legacy VAYXA/Dropo payloads stay intact.
        payment_headers = {
            "Phương thức thanh toán",
            "payment_method",
            "paymentType",
            "Trạng thái thanh toán",
            "payment_status",
            "paymentStatus",
        }
        if payment_headers.intersection(header) or self._is_online_paid_order(row, header):
            payload.update(self._payment_fields(row, header, effective_total))
        if self.config.warehouse_id:
            payload["warehouse_id"] = self.config.warehouse_id
        # Tên hiển thị giúp dry-run dễ kiểm tra. Khi chạy live, _attach_order_source
        # sẽ thay bằng ID nguồn đơn thật trong trường order_sources.
        payload["ads_source"] = str(self.config.order_source_name or "Dropo").strip() or "Dropo"
        return payload

    @staticmethod
    def _is_web_storefront_source(value: Any) -> bool:
        raw = str(value or "").strip()
        return bool(re.match(r"^https?://th\.jcdejc\.com(?:/|$)", raw, re.IGNORECASE))

    @classmethod
    def _is_online_paid_order(cls, row: list[Any], header: list[str]) -> bool:
        """Return whether a JC row represents a successfully paid online order.

        New rows have explicit payment columns written by the JC Apps Script.
        The note fallback keeps rows created by the earlier deployed receiver
        compatible while still requiring an online/paid signal; a plain COD
        note can never be promoted to paid by this fallback.
        """
        status = cls._normalize_payment_text(
            cls._first_nonempty_cell(
                row,
                header,
                "Trạng thái thanh toán",
                "payment_status",
                "paymentStatus",
            )
        )
        method = cls._normalize_payment_text(
            cls._first_nonempty_cell(
                row,
                header,
                "Phương thức thanh toán",
                "payment_method",
                "paymentType",
            )
        )
        note = cls._normalize_payment_text(
            cls._first_nonempty_cell(row, header, "Ghi chú", "ghi_chu", "note", "c_ghichu")
        )
        if status in {"paid", "completed", "success", "da thanh toan"}:
            return True
        if method in {
            "paypal",
            "online",
            "online card",
            "online_card",
            "thanh toán online",
            "thanh toan online",
            "card",
            "paid",
        }:
            return True
        return "paypal" in note and "cod" not in note

    @classmethod
    def _payment_fields(
        cls,
        row: list[Any],
        header: list[str],
        total_minor: int,
    ) -> dict[str, int]:
        amount = max(0, cls._to_int(total_minor))
        if cls._is_online_paid_order(row, header):
            return {
                "cash": 0,
                "cod": 0,
                "charged_by_card": amount,
                "transfer_money": 0,
            }
        return {
            "cash": 0,
            "cod": amount,
            "charged_by_card": 0,
            "transfer_money": 0,
        }

    @staticmethod
    def _normalize_payment_text(value: Any) -> str:
        raw = unicodedata.normalize("NFKD", str(value or "")).casefold()
        return "".join(char for char in raw if not unicodedata.combining(char)).strip()

    @staticmethod
    def _public_order_id(value: Any) -> str:
        """Bỏ hậu tố ngẫu nhiên khỏi mã JC hiển thị trong Pancake."""
        candidate = str(value or "").strip()
        if re.fullmatch(r"JC\d{6}-\d{6}-[A-Z0-9]{6}", candidate, re.IGNORECASE):
            return candidate[:-7]
        return candidate

    def _attach_order_source(self, payload: dict[str, Any]) -> None:
        """Gắn ID nguồn đơn Pancake ``Dropo`` vào payload tạo đơn."""
        name = str(self.config.order_source_name or "Dropo").strip() or "Dropo"
        source_id = str(self.config.order_source_id or "").strip()
        list_sources = getattr(self.pancake, "list_order_sources", None)
        if not source_id and callable(list_sources):
            sources = list_sources()
            wanted = name.casefold()
            matches = [
                item
                for item in sources
                if isinstance(item, dict)
                and not item.get("is_removed")
                and str(item.get("name") or "").strip().casefold() == wanted
            ]
            if matches:
                source_id = str(matches[0].get("id") or "").strip()
        if callable(list_sources) and not source_id:
            raise ValidationError(
                f"Pancake chưa có nguồn đơn {name!r}; chưa tạo đơn để tránh rơi về nguồn mặc định."
            )
        if source_id:
            payload["order_sources"] = (
                int(source_id) if re.fullmatch(r"-?\d+", source_id) else source_id
            )
            payload["ads_source"] = name

    def _enrich_thai_shipping_address(
        self,
        shipping_address: dict[str, Any],
        *,
        raw_address: str,
        province: str,
        post_code: str,
        district: str = "",
        commune: str = "",
    ) -> dict[str, Any]:
        """Bổ sung ID địa chỉ Pancake để đơn không bị báo thiếu địa chỉ.

        Landing chỉ thu địa chỉ tự do + tỉnh + ZIP. Pancake vẫn nhận được chuỗi
        tự do nhưng không coi đó là địa chỉ giao vận hợp lệ nếu thiếu
        province_id/district_id/commune_id. Geo API được gọi ở đây để map các
        tên tỉnh/quận/phường có trong địa chỉ về đúng ID của Pancake.

        Fake client trong unit test không có các geo methods nên vẫn giữ payload
        cũ; client thật luôn có các methods này.
        """
        if not all(
            hasattr(self.pancake, method)
            for method in ("list_geo_provinces", "list_geo_districts", "list_geo_communes")
        ):
            return shipping_address

        postcode = re.sub(r"\D", "", str(post_code or ""))
        # Some JC sheet rows contain the ZIP only at the end of the free-text
        # address (or arrive with a header variant that is not mapped). Keep
        # the geo lookup deterministic by recovering a Thai 5-digit postcode
        # from that address instead of discarding an otherwise valid order.
        if not postcode:
            postcode_candidates = re.findall(r"(?<!\d)\d{5}(?!\d)", str(raw_address or ""))
            if postcode_candidates:
                postcode = postcode_candidates[-1]
                shipping_address["post_code"] = postcode
        address_key = self._norm_geo_match(raw_address)
        province_rows = self._geo_rows("provinces", "", "")
        province_from_address = self._choose_geo_row(
            province_rows,
            "",
            address_key,
            postcode=postcode,
        )
        province_row = province_from_address or self._choose_geo_row(
            province_rows,
            province,
            address_key,
            postcode=postcode,
        )
        if not province_row:
            raise ValidationError(
                "không chuẩn hóa được tỉnh/thành địa chỉ Thái theo Pancake; "
                "kiểm tra lại tỉnh và mã ZIP"
            )

        province_id = str(province_row.get("id") or "").strip()
        province_name = str(province_row.get("name") or province).strip()
        shipping_address.update(
            {
                "province_id": province_id,
                "province_name": province_name,
                "render_type": "old",
            }
        )

        district_rows = self._geo_rows("districts", province_id, "")
        # Checkout data can carry the administrative values in the wrong
        # legacy columns (for example a khwaeng in ``Quận/Huyện``). Prefer
        # values explicitly labelled in the free-text address, then fall back
        # to the sheet columns for older rows that have no labels.
        address_district = self._extract_address_admin_value(
            raw_address,
            ("อำเภอ/เขต", "อำเภอ", "เขต", "khet", "amphoe", "district"),
        )
        district_candidates = self._unique_nonempty(address_district, district) or [""]
        district_row = None
        for district_candidate in district_candidates:
            district_row = self._choose_geo_row(
                district_rows,
                district_candidate,
                address_key,
                postcode=postcode,
                administrative_markers=("เขต", "อำเภอ", "อ.", "khet", "amphoe", "district"),
            )
            if district_row:
                break
        if not district_row:
            raise ValidationError(
                "không chuẩn hóa được quận/huyện địa chỉ Thái từ địa chỉ tự do; "
                "bổ sung tên quận/huyện trong ô địa chỉ"
            )

        district_id = str(district_row.get("id") or "").strip()
        district_name = str(district_row.get("name") or "").strip()
        shipping_address.update(
            {
                "district_id": district_id,
                "district_name": district_name,
            }
        )

        commune_rows = self._geo_rows("communes", province_id, district_id)
        address_commune = self._extract_address_admin_value(
            raw_address,
            ("ตำบล/แขวง", "ตำบล", "แขวง", "khwaeng", "tambon", "subdistrict"),
        )
        commune_candidates = self._unique_nonempty(address_commune, commune) or [""]
        commune_row = None
        for commune_candidate in commune_candidates:
            commune_row = self._choose_geo_row(
                commune_rows,
                commune_candidate,
                address_key,
                postcode=postcode,
                administrative_markers=("แขวง", "ตำบล", "ต.", "khwaeng", "tambon", "subdistrict"),
            )
            if commune_row:
                break
        if not commune_row:
            self.logger.warning(
                "Không map được phường/xã Pancake: province=%s district=%s postcode=%s "
                "rows=%s sample=%s",
                province_id,
                district_id,
                postcode,
                len(commune_rows),
                json.dumps(
                    [
                        {
                            "id": row.get("id"),
                            "name": row.get("name"),
                            "name_en": row.get("name_en"),
                            "keys": sorted(str(key) for key in row.keys()),
                        }
                        for row in commune_rows[:20]
                    ],
                    ensure_ascii=False,
                    default=str,
                ),
            )
            raise ValidationError(
                "không chuẩn hóa được phường/xã địa chỉ Thái từ địa chỉ tự do; "
                "bổ sung tên phường/xã trong ô địa chỉ"
            )

        commune_id = str(commune_row.get("id") or "").strip()
        commune_name = str(commune_row.get("name") or "").strip()
        shipping_address.update(
            {
                "commune_id": commune_id,
                "commnue_name": commune_name,
                "full_address": ", ".join(
                    part
                    for part in (raw_address, commune_name, district_name, province_name, postcode)
                    if part
                ),
            }
        )
        self.logger.info(
            "Chuẩn hóa địa chỉ Pancake: province=%s district=%s commune=%s postcode=%s",
            province_id,
            district_id,
            commune_id,
            postcode,
        )
        return shipping_address

    @staticmethod
    def _unique_nonempty(*values: Any) -> list[str]:
        """Return non-empty text candidates without retrying the same value."""
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            candidate = str(value or "").strip()
            key = candidate.casefold()
            if candidate and key not in seen:
                result.append(candidate)
                seen.add(key)
        return result

    @staticmethod
    def _extract_address_admin_value(address: Any, markers: tuple[str, ...]) -> str:
        """Extract the value following an explicit Thai/English geo marker.

        JC checkout addresses may contain both a free-form location sequence
        and labelled fragments such as ``ตำบล/แขวง Khlong Tan Nuea`` and
        ``อำเภอ/เขต Watthana``. The labelled fragment is more reliable than a
        legacy spreadsheet column, so use it as the first geo lookup input.
        """
        text = str(address or "")
        marker_values = sorted(
            {str(marker).strip() for marker in markers if str(marker).strip()},
            key=len,
            reverse=True,
        )
        if not marker_values:
            return ""
        marker_pattern = "|".join(re.escape(marker) for marker in marker_values)
        match = re.search(
            rf"(?:{marker_pattern})\s*[:\-]?\s*([^,;|]+)",
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            return ""
        return re.sub(r"\s+", " ", match.group(1)).strip()

    def _geo_rows(self, kind: str, province_id: str, district_id: str) -> list[dict[str, Any]]:
        key = (kind, f"{province_id}:{district_id}")
        if key not in self._geo_cache:
            if kind == "provinces":
                rows = self.pancake.list_geo_provinces(country_code="66")
            elif kind == "districts":
                rows = self.pancake.list_geo_districts(province_id, country_code="66")
            else:
                rows = self.pancake.list_geo_communes(province_id, district_id, country_code="66")
            self._geo_cache[key] = rows
        return self._geo_cache[key]

    @classmethod
    def _choose_geo_row(
        cls,
        rows: list[dict[str, Any]],
        preferred_name: str,
        address_key: str,
        *,
        postcode: str = "",
        administrative_markers: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        if not rows:
            return None

        def names(row: dict[str, Any]) -> list[str]:
            raw: list[Any] = []
            # Pancake documents ``name``/``name_en``. Some Thailand geo rows
            # also expose a level-specific alias, so accept those aliases
            # instead of silently missing a valid commune.
            for key in (
                "name",
                "name_en",
                "name_th",
                "province_name",
                "district_name",
                "commune_name",
                "commnue_name",
                "ward_name",
                "subdistrict_name",
                "label",
                "title",
            ):
                value = row.get(key)
                if isinstance(value, dict):
                    raw.extend(value.values())
                elif isinstance(value, (list, tuple, set)):
                    raw.extend(value)
                elif value is not None:
                    raw.append(value)
            raw = [part for value in raw for part in str(value).split("/")]
            result: list[str] = []
            for value in raw:
                value_key = cls._norm_geo_match(value)
                if value_key:
                    result.append(value_key)
                    # Pancake sometimes returns Thai administrative prefixes
                    # in the name itself (e.g. ``ตำบลคลองสอง``), while the
                    # checkout address commonly uses the marker separately
                    # (``ตำบล/แขวง คลองสอง``). Keep both forms so the same
                    # location can be matched in either representation.
                    for prefix in (
                        "จังหวัด",
                        "อำเภอ",
                        "เขต",
                        "ตำบล",
                        "แขวง",
                        "จ.",
                        "อ.",
                        "ต.",
                    ):
                        prefix_key = cls._norm_geo_match(prefix)
                        if value_key.startswith(prefix_key) and len(value_key) > len(prefix_key):
                            result.append(value_key[len(prefix_key) :])
                            break
            return result

        preferred_key = cls._norm_geo_match(preferred_name)
        if preferred_key:
            exact = [row for row in rows if preferred_key in names(row)]
            if exact:
                return exact[0]
            contains = [row for row in rows if any(preferred_key in value for value in names(row))]
            if len(contains) == 1:
                return contains[0]

        postcode_rows = [
            row
            for row in rows
            if postcode
            and postcode
            in {
                str(code).strip()
                for code in cls._geo_postcode_values(row)
                if str(code).strip()
            }
        ]
        address_hits = [
            row
            for row in rows
            if any(value and value in address_key for value in names(row) if len(value) >= 3)
        ]

        def marked_hits(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not administrative_markers:
                return []
            marker_keys = sorted(
                {cls._norm_geo_match(marker) for marker in administrative_markers if marker},
                key=len,
                reverse=True,
            )
            # Ưu tiên marker đầy đủ (แขวง/เขต/อำเภอ) trước marker viết tắt
            # (ต./อ.). Nếu xét marker ngắn trước, ký tự ต trong เขต có thể
            # bị hiểu nhầm là tiền tố của tên quận.
            for marker_key in marker_keys:
                hits = [
                    row
                    for row in candidates
                    if any(
                        marker_key + value in address_key
                        for value in names(row)
                        if len(value) >= 3
                    )
                ]
                if hits:
                    return hits
            return []

        # Giữ ưu tiên postcode khi postcode và tên cùng chỉ đúng một dòng;
        # nếu postcode bị nhập lệch, vẫn phải cho tên hành chính trong địa chỉ
        # thắng (ví dụ อ.สังขะ nhưng ZIP lại trỏ sang กาบเชิง).
        postcode_address_hits = [row for row in postcode_rows if row in address_hits]
        for candidates in (postcode_address_hits, address_hits):
            if len(candidates) > 1:
                marked = marked_hits(candidates)
                if len(marked) == 1:
                    return marked[0]
            if len(candidates) == 1:
                return candidates[0]
        if len(postcode_rows) == 1:
            return postcode_rows[0]
        return None

    @staticmethod
    def _geo_postcode_values(row: dict[str, Any]) -> list[Any]:
        """Return postcode values from current and legacy geo response shapes."""
        for key in ("postcode", "post_code", "postal_code", "zip_code"):
            value = row.get(key)
            if isinstance(value, (list, tuple, set)):
                return list(value)
            if value not in (None, ""):
                return [value]
        return []

    # ──────────────────────────── sheet ─────────────────────────────

    def _bundle_detail_rows(
        self,
        data_rows: list[list[Any]],
        main_offset: int,
        header: list[str],
        main_row: list[Any],
    ) -> list[list[Any]]:
        """Collect the hidden ``jcpost=1..N`` rows belonging to one bundle.

        The web form submits the customer/address and combined SKU list only
        on the first row. Each following iframe submit carries the individual
        product code, color, and size but no phone number. Keep those detail
        rows attached to the main row so mixed-color bundles map correctly.
        """
        codes = self._split_order_values(
            self._cell(main_row, header, "SKU Code", "sku_code", "sku_codes")
        )
        summary = self._parse_jennie_summary(
            self._cell(
                main_row,
                header,
                "Tóm tắt đơn",
                "Tóm tắt",
                "tom_tat",
                "summary",
                "san_pham",
                "Selected SKUs",
                "selected_skus",
                "Item choices in combo",
                "item_choices",
            )
        )
        summary_sequence = summary.get("__sequence__", [])
        expected_items = max(len(codes), len(summary_sequence))
        # A single SKU in the main row is normal for the JC sheet: the other
        # items are in the summary/detail rows.  Do not return early here.
        if expected_items <= 1 and not summary_sequence:
            expected_items = 1

        main_source = str(
            self._cell(main_row, header, "Nguồn", "source", "landing_url", "Link", "URL") or ""
        ).strip()
        main_source_family = self._source_family(main_source)

        details: list[list[Any]] = []
        for candidate in data_rows[main_offset + 1 :]:
            candidate_row = self._pad(candidate, len(header))
            candidate_phone = self._clean_phone(
                self._cell(
                    candidate_row,
                    header,
                    "เบอร์โทรศัพท์ / Phone",
                    "Số điện thoại",
                    "SĐT",
                    "Điện thoại",
                    "sdt",
                    "c_sdt",
                )
            )
            if candidate_phone or self._cell(candidate_row, header, "Order ID", "ma_don", "order_id"):
                break
            source = str(
                self._cell(candidate_row, header, "Nguồn", "source", "landing_url", "Link", "URL") or ""
            ).strip()
            raw_code = self._cell(
                candidate_row,
                header,
                "Mã SP",
                "Mã sản phẩm",
                "ma_sp",
                "SKU",
                "sku",
                "san_pham",
            )
            if not raw_code:
                break
            has_jcpost_marker = bool(re.search(r"[?&]jcpost=\d+", source, re.IGNORECASE))
            candidate_family = self._source_family(source)
            # Do not require the literal jcpost query: the JC export may
            # normalize it away while keeping the item rows contiguous.  The
            # row is still safe to attach because it has no customer/order
            # identity and has an explicit product code.
            if source and main_source_family and candidate_family != main_source_family and not has_jcpost_marker:
                break
            details.append(candidate_row)
            if expected_items > 1 and len(details) >= expected_items - 1:
                break
            if expected_items <= 1 and not has_jcpost_marker:
                break
        return details

    @staticmethod
    def _source_family(value: Any) -> str:
        """Normalize a lead URL for grouping main/detail sheet rows.

        ``jcpost=1``/``jcpost=2`` are row markers, not different orders.  A
        few Sheet exports also omit that marker, so grouping uses the URL
        without it and leaves all other query parameters intact.
        """
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            parts = urlsplit(text)
            query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True) if key.lower() != "jcpost"]
            return urlunsplit(
                (
                    parts.scheme.lower(),
                    parts.netloc.lower(),
                    parts.path.rstrip("/"),
                    urlencode(query),
                    "",
                )
            ).rstrip("/")
        except ValueError:
            return re.sub(r"([?&])jcpost=\d+", "", text, flags=re.IGNORECASE).rstrip("/?&")

    def _fetch_sheet_values(self) -> list[list[Any]]:
        """Đọc TOÀN BỘ dòng có dữ liệu của tab.

        Dải phải mở (A:BZ), không được chốt số dòng. Dropo ghi lead mới xuống
        cuối sheet, nên một dải kiểu A1:AZ500 sẽ khiến mọi lead sau dòng 500
        rơi ra ngoài vùng đọc và KHÔNG BAO GIỜ được đồng bộ — im lặng, không
        báo lỗi, đơn chỉ đơn giản là ngừng chảy sang Pancake.
        """
        rng = f"{self._escape_tab(self.config.sheet_tab)}!A:BZ"
        url = f"{SHEETS_API_BASE}/{self.config.spreadsheet_id}/values/{rng}"
        payload = self._sheets_request("GET", url)
        values = payload.get("values")
        if not isinstance(values, list):
            return []
        if self.config.max_rows > 0 and len(values) > self.config.max_rows + 1:
            # Cảnh báo chứ không cắt: cắt là quay lại đúng cái bug ở trên.
            self.logger.warning(
                "Sheet có %s dòng, vượt DROPO_PANCAKE_MAX_ROWS=%s. Vẫn quét hết; "
                "cân nhắc tách bớt dòng cũ sang tab lưu trữ cho nhẹ.",
                len(values) - 1,
                self.config.max_rows,
            )
        return values

    def _normalize_sheet_timestamps(self, rows: list[list[Any]], header: list[str]) -> None:
        """Đổi timestamp ISO UTC do Dropo ghi thành giờ Hà Nội (+07:00).

        Dropo hiện ghi chuỗi ISO có hậu tố ``+00:00`` vào Sheet. Vì đó là
        text, timezone của Google Sheet (Asia/Saigon) không tự chuyển giờ.
        Đầu ra luôn là text có offset tường minh ``+07:00`` để không còn
        phụ thuộc timezone hiển thị của từng trình đọc Sheet. Các timestamp
        đã là giờ địa phương hoặc giá trị không hợp lệ được giữ nguyên.
        """
        time_index = next(
            (header.index(name) for name in ("Thời gian", "created_at", "time") if name in header),
            None,
        )
        if time_index is None:
            return

        updates: list[dict[str, Any]] = []
        changed = 0
        for row_index, row in enumerate(rows, start=2):
            if time_index >= len(row):
                continue
            raw = str(row[time_index] or "").strip()
            if not raw or ("T" not in raw and "Z" not in raw and "+" not in raw[10:]):
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            local_time = parsed.astimezone(HANOI_TZ)
            offset = local_time.strftime("%z")
            offset = offset[:3] + ":" + offset[3:] if len(offset) == 5 else "+07:00"
            normalized = f"{local_time.strftime('%Y-%m-%d %H:%M:%S')}{offset}"
            if raw == normalized:
                continue
            updates.append(self._cell_update(time_index, row_index, normalized))
            changed += 1

        if updates:
            self._write_updates(updates)
            self.logger.info("Đã chuẩn hóa %s timestamp Dropo sang giờ Hà Nội (+07:00).", changed)

    def _ensure_tracking_columns(self, header: list[str]) -> dict[str, int]:
        """Trả về map tên cột -> index, tự thêm cột theo dõi nếu Sheet chưa có."""
        columns: dict[str, int] = {}
        appended: list[tuple[int, str]] = []
        for label in (COL_ORDER_ID, COL_SYNC_STATUS):
            if label in header:
                columns[label] = header.index(label)
                continue
            index = len(header)
            header.append(label)
            columns[label] = index
            appended.append((index, label))

        for index, label in appended:
            self._write_updates([self._cell_update(index, 1, label)])
            self.logger.info("Đã thêm cột %r vào Sheet tại cột %s", label, self._a1_col(index))
        return columns

    def _write_updates(self, updates: list[dict[str, Any]]) -> None:
        if not updates:
            return
        url = f"{SHEETS_API_BASE}/{self.config.spreadsheet_id}/values:batchUpdate"
        body = {"valueInputOption": "RAW", "data": updates}
        self._sheets_request("POST", url, data=body)

    def _cell_update(self, col_index: int, row_index: int, value: Any) -> dict[str, Any]:
        cell = f"{self._escape_tab(self.config.sheet_tab)}!{self._a1_col(col_index)}{row_index}"
        return {"range": cell, "values": [[value]]}

    def _sheets_request(
        self, method: str, url: str, *, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._google_access_token()}",
            "Accept": "application/json",
        }
        response = self._sheets_http_request(method, url, headers=headers, data=data)
        if response.status_code == 401:
            # token hết hạn giữa chừng -> refresh 1 lần rồi thử lại
            self._access_token = ""
            headers["Authorization"] = f"Bearer {self._google_access_token()}"
            response = self._sheets_http_request(method, url, headers=headers, data=data)
        if response.status_code >= 400:
            raise RuntimeError(
                f"Google Sheets API lỗi ({response.status_code}): {str(response.text)[:300]}"
            )
        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Google Sheets API trả JSON không hợp lệ: {str(response.text)[:200]}") from exc
        return payload if isinstance(payload, dict) else {}

    def _sheets_http_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        data: dict[str, Any] | None,
    ) -> Any:
        """Retry transient Google Sheets transport/API failures."""
        configured_delays = getattr(self.settings, "retry_backoff_seconds", None)
        delays = [int(delay) for delay in (configured_delays or [2, 5, 10]) if int(delay) >= 0]
        for attempt in range(len(delays) + 1):
            try:
                response = self.session.request(
                    method=method.upper(), url=url, headers=headers, json=data, timeout=30
                )
            except requests.RequestException as exc:
                if attempt >= len(delays):
                    raise
                delay = delays[attempt]
                self.logger.warning(
                    "Google Sheets kết nối lỗi (%s), thử lại sau %ss (%s/%s).",
                    str(exc)[:180], delay, attempt + 1, len(delays)
                )
                time.sleep(delay)
                continue

            if response.status_code not in {408, 429} and response.status_code < 500:
                return response
            if attempt >= len(delays):
                return response
            delay = delays[attempt]
            self.logger.warning(
                "Google Sheets trả HTTP %s, thử lại sau %ss (%s/%s).",
                response.status_code, delay, attempt + 1, len(delays)
            )
            time.sleep(delay)
        raise RuntimeError("Google Sheets request thất bại sau khi retry.")  # pragma: no cover

    def _google_access_token(self) -> str:
        if self._access_token:
            return self._access_token
        response = self.session.request(
            method="POST",
            url=self.config.oauth_token_uri or DEFAULT_TOKEN_URI,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            data={
                "client_id": self.config.oauth_client_id,
                "client_secret": self.config.oauth_client_secret,
                "refresh_token": self.config.oauth_refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"OAuth Google lỗi ({response.status_code}): {str(response.text)[:200]}")
        payload = response.json()
        token = str((payload or {}).get("access_token", "")).strip()
        if not token:
            raise RuntimeError("Không lấy được access_token từ Google.")
        self._access_token = token
        return token

    # ──────────────────────────── helpers ───────────────────────────

    def _load_sku_map(self) -> dict[str, dict[str, Any]]:
        raw_path = self.config.sku_map_path
        if not raw_path:
            return {}
        if raw_path.strip().lower().startswith("pancake:"):
            return self._load_pancake_sku_map()
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent / raw_path
        if not path.exists():
            self.logger.error("Không thấy SKU map tại %s", path)
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.logger.error("SKU map hỏng (%s): %s", path, exc)
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            " ".join(str(k).upper().split()): v
            for k, v in data.items()
            if isinstance(v, dict) and v.get("variation_id")
        }

    def _load_pancake_sku_map(self) -> dict[str, dict[str, Any]]:
        """Đọc catalog thật của shop Pancake và lập map theo mã sản phẩm."""
        try:
            products = self.pancake.list_products(page_size=500)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Không đọc được catalog Pancake Jennie: %s", exc)
            return {}

        result: dict[str, dict[str, Any]] = {}
        catalog: dict[str, list[dict[str, Any]]] = {}
        for product in products:
            code = self._normalize_jennie_code(product.get("custom_id", ""))
            if not code:
                continue
            for variation in product.get("variations", []) or []:
                if not isinstance(variation, dict):
                    continue
                variation_id = str(variation.get("id", "")).strip()
                if not variation_id or variation.get("is_removed"):
                    continue
                fields = variation.get("fields") or []
                field_values: list[str] = []
                size = ""
                for field in fields:
                    if not isinstance(field, dict):
                        continue
                    value = str(field.get("value", "")).strip()
                    key_value = str(field.get("keyValue", "")).strip()
                    field_values.extend([value, key_value])
                    if str(field.get("name", "")).strip().lower() in {"size", "ไซซ์"}:
                        size = value or key_value
                entry = {
                    "variation_id": variation_id,
                    "variation_sku": str(variation.get("custom_id", "")).strip(),
                    "retail_price": variation.get("retail_price")
                    or variation.get("retail_price_currency_original")
                    or variation.get("retail_price_after_discount")
                    or 0,
                    "size": size,
                    "field_values": field_values,
                }
                # Một số catalog Pancake không trả field Màu trong endpoint
                # products nhưng vẫn giữ màu trong SKU biến thể (ví dụ
                # ...-DEN-M / ...-KEM-M). Đưa SKU vào haystack để không rơi
                # về biến thể đầu tiên, vốn thường là màu Kem.
                if entry["variation_sku"]:
                    entry["field_values"].append(entry["variation_sku"])
                catalog.setdefault(code, []).append(entry)
                result[entry["variation_sku"] or variation_id] = entry
        self._pancake_catalog = catalog
        self.logger.info(
            "Đã đọc %s sản phẩm và %s biến thể từ catalog Pancake.",
            len(catalog),
            len(result),
        )
        return result

    @staticmethod
    def _split_order_values(value: Any) -> list[str]:
        return [part.strip() for part in re.split(r"[,;|]", str(value or "")) if part.strip()]

    @staticmethod
    def _normalize_jennie_code(value: Any) -> str:
        raw = "".join(str(value or "").upper().split()).replace("_", "-")
        # Dropo storefront giữ hậu tố T cho mẫu tay dài (JCV123T), trong khi
        # Pancake đặt tên product là JCV123-Tay dài. Chuẩn hóa cả hai về cùng
        # một mã logic để không bị lệ thuộc cách từng hệ thống đặt tên.
        ascii_raw = unicodedata.normalize("NFKD", raw)
        ascii_raw = "".join(ch for ch in ascii_raw if not unicodedata.combining(ch))
        match = re.fullmatch(
            r"JC-?(CV|[VAQ])-?(\d+)(?:-?(T|TAYDAI))?",
            ascii_raw,
        )
        if match:
            suffix = "T" if match.group(3) else ""
            return f"JC-{match.group(1)}-{match.group(2)}{suffix}"
        return raw

    @staticmethod
    def _norm_match(value: Any) -> str:
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        return re.sub(r"[^A-Z0-9]", "", text.upper())

    @staticmethod
    def _color_tokens(value: Any) -> set[str]:
        """Return accent-safe color tokens without substring false positives."""
        text = str(value or "").replace("Đ", "D").replace("đ", "d")
        text = unicodedata.normalize("NFKD", text)
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        return {token for token in re.findall(r"[A-Z0-9]+", text.upper()) if token}

    @classmethod
    def _color_match_tokens(cls, value: Any) -> set[str]:
        """Add catalog abbreviations used by the JC/Pancake color SKUs."""
        tokens = cls._color_tokens(value)
        aliases = {
            "DEN": {"DEN", "BLACK"},
            "KEM": {"KEM", "BE", "CREAM", "IVORY"},
            "TRANG": {"TRANG", "WHITE"},
            "XANH": {"XANH", "BLUE", "GREEN"},
        }
        expanded = set(tokens)
        for token in tokens:
            expanded.update(aliases.get(token, set()))
        return expanded

    @staticmethod
    def _norm_geo_match(value: Any) -> str:
        """Chuẩn hóa tên địa danh nhưng giữ chữ Thái để còn match được.

        Một số form/mobile keyboard trả về các ký tự Thái cổ thay cho ký tự
        chuẩn (ví dụ หนอฃแขม thay vì หนองแขม). Chuẩn hóa hai biến thể này
        trước khi đối chiếu geo để không bỏ qua đơn hợp lệ chỉ vì lỗi ký tự
        trong địa chỉ tự do. Với địa chỉ tiếng Anh, checkout có thể gửi cách
        viết rút gọn/không dấu cách như ``Klongtoey Nu`` trong khi catalog
        Pancake dùng ``Khlong Toei Nuea``; đưa hai cách viết này về cùng một
        khóa để không chặn đơn hợp lệ ở bước map phường/xã.
        """
        text = str(value or "").replace("ฃ", "ง").replace("ฅ", "ค")
        text = unicodedata.normalize("NFKC", text).casefold()
        normalized = "".join(ch for ch in text if ch.isalnum())
        # Common legacy romanization from JC checkout / Thai address forms:
        # ``Klongtoey Nu`` / ``Klong Toei Nua`` == ``Khlong Toei Nuea``.
        # Keep this deliberately narrow so unrelated place names are not
        # silently rewritten.
        normalized = normalized.replace("klongtoey", "khlongtoei")
        normalized = re.sub(r"(khlongtoei)(?:nu|nua)$", r"\1nuea", normalized)
        # Common English spellings used by the checkout and Pancake geo
        # catalog are equivalent for these Bangkok locations.
        normalized = normalized.replace("วัฒนา", "watthana")
        normalized = normalized.replace("คลองตันเหนือ", "khlongtannuea")
        normalized = normalized.replace("wattana", "watthana")
        normalized = normalized.replace("klongtan", "khlongtan")
        normalized = re.sub(r"(khlongtan)(?:nu|nua)$", r"\1nuea", normalized)
        return normalized

    @classmethod
    def _choose_jennie_variation(
        cls,
        candidates: list[dict[str, Any]],
        *,
        color: str,
        size: str,
    ) -> dict[str, Any] | None:
        size_key = cls._norm_match(size)
        color_key = cls._norm_match(color)
        sized = [c for c in candidates if not size_key or cls._norm_match(c.get("size")) == size_key]
        if not sized:
            return None
        if not color_key:
            return sized[0]
        scored: list[tuple[int, dict[str, Any]]] = []
        target_color_tokens = cls._color_match_tokens(color)
        for candidate in sized:
            raw_values = " ".join(candidate.get("field_values", []))
            haystack = cls._norm_match(raw_values)
            if not haystack:
                continue
            candidate_color_tokens = cls._color_tokens(raw_values)
            exact_color_tokens = target_color_tokens & candidate_color_tokens
            if exact_color_tokens:
                # Explicit SKU/field tokens beat fuzzy text matches. This
                # prevents Đen -> EN from matching REN in a cream SKU.
                score = 100 + len(exact_color_tokens)
            elif color_key == haystack:
                score = 3
            elif color_key in haystack:
                score = 2
            elif haystack in color_key:
                score = 1
            else:
                continue
            scored.append((score, candidate))
        if not scored:
            # Một số sản phẩm Pancake (ví dụ Classic Dress tay dài) chỉ khai
            # size, không khai màu vì sản phẩm thực tế chỉ có một màu. Khi
            # size đã lọc ra đúng một biến thể thì vẫn map được theo catalog,
            # thay vì từ chối đơn chỉ vì landing gửi thêm màu hiển thị.
            if len(sized) == 1:
                return sized[0]
            return None
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[0][1]

    @staticmethod
    def _pad(row: list[Any], width: int) -> list[Any]:
        padded = list(row)
        while len(padded) < width:
            padded.append("")
        return padded

    @staticmethod
    def _cell(row: list[Any], header: list[str], *names: str) -> Any:
        for name in names:
            if name in header:
                index = header.index(name)
                if index < len(row):
                    return row[index]
        return ""

    @classmethod
    def _first_nonempty_cell(cls, row: list[Any], header: list[str], *names: str) -> Any:
        for name in names:
            value = cls._cell(row, header, name)
            if str(value or "").strip():
                return value
        return ""

    @staticmethod
    def _build_custom_id(timestamp: Any, phone: str) -> str:
        """Khoá định danh ổn định: DROPO-<chữ số của thời gian>-<4 số cuối SĐT>."""
        stamp = re.sub(r"[^\d]", "", str(timestamp or ""))[:14]
        tail = re.sub(r"[^\d]", "", str(phone or ""))[-4:]
        if not stamp:
            return f"DROPO-{tail}" if tail else "DROPO"
        return f"DROPO-{stamp}-{tail}" if tail else f"DROPO-{stamp}"

    @staticmethod
    def _clean_phone(value: Any) -> str:
        return re.sub(r"[^\d+]", "", str(value or "")).strip()

    @staticmethod
    def _is_invalid_phone(phone: str) -> bool:
        digits = re.sub(r"[^\d]", "", str(phone or ""))
        # Thai local/country-format numbers are normally 9–15 digits. Do not
        # call Pancake with an 8-digit typo; it only creates a red retry loop.
        return not 9 <= len(digits) <= 15

    @staticmethod
    def _to_int(value: Any) -> int:
        digits = re.sub(r"[^\d]", "", str(value or ""))
        return int(digits) if digits else 0

    @staticmethod
    def _to_minor(value: Any, scale: int) -> int:
        """Đổi số tiền người đọc được (849 / '1,299' / '2338.00') sang đơn vị nhỏ.

        Ô trong Sheet có thể lẫn dấu phân cách nghìn hoặc phần thập phân, nên
        không dùng _to_int (nó gộp hết chữ số lại: '1,299' -> 1299 đúng, nhưng
        '2338.00' -> 233800 sai).
        """
        raw = str(value or "").strip()
        if not raw:
            return 0
        cleaned = re.sub(r"[^\d.,\-]", "", raw)
        if not cleaned:
            return 0
        # Dấu phẩy đứng trước đúng 3 chữ số cuối là phân cách nghìn -> bỏ.
        cleaned = re.sub(r",(?=\d{3}\b)", "", cleaned)
        cleaned = cleaned.replace(",", ".")
        # Còn nhiều dấu chấm thì tất cả trừ cái cuối là phân cách nghìn.
        if cleaned.count(".") > 1:
            head, _, tail = cleaned.rpartition(".")
            cleaned = head.replace(".", "") + "." + tail
        try:
            amount = float(cleaned)
        except ValueError:
            return 0
        if amount <= 0:
            return 0
        return int(round(amount * (scale if scale > 0 else 1)))

    @staticmethod
    def _extract_order_id(created: dict[str, Any]) -> str:
        for key in ("id", "order_id", "custom_id"):
            raw = created.get(key)
            if raw not in (None, ""):
                return str(raw)
        return ""

    @staticmethod
    def _escape_tab(title: str) -> str:
        safe = str(title or "Leads")
        if re.fullmatch(r"[A-Za-z0-9_]+", safe):
            return safe
        return "'" + safe.replace("'", "''") + "'"

    @staticmethod
    def _a1_col(index: int) -> str:
        """0 -> A, 25 -> Z, 26 -> AA."""
        if index < 0:
            raise ValueError("Chỉ số cột không hợp lệ.")
        letters = ""
        current = index
        while True:
            letters = chr(ord("A") + current % 26) + letters
            current = current // 26 - 1
            if current < 0:
                break
        return letters
