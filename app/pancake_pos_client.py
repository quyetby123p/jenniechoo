from __future__ import annotations

import base64
import binascii
import copy
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.exceptions import PancakeApiError, ValidationError
from app.settings import Settings


def normalize_pancake_access_token(value: str) -> str:
    """Return the Pancake token from a raw token or a wrapped credential.

    The Pancake credential copied from the POS console can be an outer JSON/JWT
    envelope whose payload contains the actual API token in ``accessToken``.
    Sending that envelope to Pancake produces error 102 (``access_token is
    invalid``). Raw tokens remain unchanged for backwards compatibility.
    """

    def _unwrap(raw_value: str, depth: int = 0) -> str:
        raw = str(raw_value or "").strip()
        if not raw or depth > 2:
            return raw

        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("accessToken", "access_token", "token"):
                nested = parsed.get(key)
                if isinstance(nested, str) and nested.strip():
                    return _unwrap(nested, depth + 1)

        parts = raw.split(".")
        if len(parts) == 3:
            try:
                payload_segment = parts[1] + "=" * (-len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_segment).decode("utf-8"))
            except (ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                for key in ("accessToken", "access_token", "token"):
                    nested = payload.get(key)
                    if isinstance(nested, str) and nested.strip():
                        return _unwrap(nested, depth + 1)

        return raw

    return _unwrap(value)


class PancakePosClient:
    def __init__(self, settings: Settings, logger: logging.Logger) -> None:
        self.settings = settings
        self.logger = logger
        self.base_url = settings.pancake_api_base_url

    def is_configured(self) -> bool:
        has_credential = bool(self.settings.pancake_access_token or self.settings.pancake_api_key)
        return has_credential and self.settings.pancake_shop_id > 0

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.settings.pancake_access_token and not self.settings.pancake_api_key:
            raise ValidationError(
                "Chưa có mã truy cập Pancake POS. Anh điền PANCAKE_ACCESS_TOKEN hoặc PANCAKE_API_KEY."
            )

        credentials: list[tuple[str, str]] = []
        if self.settings.pancake_access_token:
            credentials.append(("access_token", self.settings.pancake_access_token))
        if self.settings.pancake_api_key:
            credentials.append(("api_key", self.settings.pancake_api_key))

        for index, (credential_name, credential_value) in enumerate(credentials):
            try:
                return self._request_with_credential(
                    method,
                    path,
                    params=params,
                    data=data,
                    credential_name=credential_name,
                    credential_value=credential_value,
                )
            except PancakeApiError as exc:
                has_fallback = index < len(credentials) - 1
                if credential_name == "access_token" and has_fallback and self._is_credential_error(exc):
                    self.logger.warning(
                        "Pancake access token khong hop le; chuyen sang API key du phong."
                    )
                    continue
                raise

        raise PancakeApiError("Pancake API không trả về kết quả.")

    def _request_with_credential(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        credential_name: str,
        credential_value: str,
    ) -> dict[str, Any]:
        """Gọi Pancake bằng một credential, không ghi credential ra log."""

        url = f"{self.base_url}{path}"
        request_params = dict(params or {})
        request_data = dict(data or {})
        request_params[credential_name] = (
            normalize_pancake_access_token(credential_value)
            if credential_name == "access_token"
            else credential_value
        )

        attempts = max(1, self.settings.retry_max)
        for attempt in range(1, attempts + 1):
            try:
                response = requests.request(
                    method=method.upper(),
                    url=url,
                    params=request_params,
                    json=request_data if request_data else None,
                    timeout=30,
                )
            except requests.RequestException as exc:
                if attempt >= attempts:
                    raise PancakeApiError(f"Lỗi kết nối Pancake API: {exc}") from exc
                self._sleep_for_retry(attempt)
                continue

            if response.status_code >= 400:
                retryable = response.status_code in {429, 500, 502, 503, 504}
                if retryable and attempt < attempts:
                    self._sleep_for_retry(attempt)
                    continue
                raise PancakeApiError(
                    f"Pancake API lỗi ({response.status_code}): {self._short_body(response.text)}"
                )

            payload = self._json_or_raise(response.text)
            if isinstance(payload, dict) and payload.get("success") is False:
                raise PancakeApiError(f"Pancake API báo lỗi nghiệp vụ: {self._short_body(response.text)}")
            return payload

        raise PancakeApiError("Pancake API lỗi không xác định.")

    @staticmethod
    def _is_credential_error(error: PancakeApiError) -> bool:
        """Chỉ fallback khi lỗi cho thấy credential hiện tại đã hết hạn/sai."""
        message = str(error).lower()
        markers = (
            "(401)",
            "(403)",
            "unauthorized",
            "forbidden",
            "access_token is invalid",
            "invalid access token",
            "access token is expired",
            "token is expired",
            "api key is invalid",
            "invalid api key",
        )
        return any(marker in message for marker in markers)

    def _sleep_for_retry(self, attempt: int) -> None:
        import time

        if attempt - 1 < len(self.settings.retry_backoff_seconds):
            delay = self.settings.retry_backoff_seconds[attempt - 1]
        else:
            delay = self.settings.retry_backoff_seconds[-1]
        time.sleep(max(0, delay))

    @staticmethod
    def _short_body(raw_text: str, max_len: int = 500) -> str:
        normalized = " ".join(str(raw_text).split())
        if len(normalized) <= max_len:
            return normalized
        return normalized[: max_len - 3] + "..."

    @staticmethod
    def _json_or_raise(raw_text: str) -> dict[str, Any]:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PancakeApiError(f"Pancake API trả về JSON không hợp lệ: {raw_text[:300]}") from exc
        if not isinstance(payload, dict):
            raise PancakeApiError("Pancake API trả về dữ liệu không hợp lệ.")
        return payload

    def list_shops(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/shops")
        shops = payload.get("shops", [])
        if isinstance(shops, list):
            return [item for item in shops if isinstance(item, dict)]
        return []

    def list_order_sources(self) -> list[dict[str, Any]]:
        """Đọc các nguồn đơn đã khai báo cho shop POS."""
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        payload = self._request(
            "GET", f"/shops/{self.settings.pancake_shop_id}/order_source"
        )
        data = payload.get("data", [])
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def create_order(
        self,
        order_payload: dict[str, Any],
        *,
        create_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Tạo đơn mới trong Pancake POS.

        Trả về dict đơn vừa tạo (đã bóc khỏi envelope nếu API bọc trong "data").
        Ném PancakeApiError nếu API từ chối, ValidationError nếu thiếu cấu hình.

        Endpoint mặc định POST /shops/{shop_id}/orders có thể đổi qua create_cfg
        để không phải sửa code khi Pancake đổi đường dẫn.
        """
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        if not isinstance(order_payload, dict) or not order_payload:
            raise ValidationError("order_payload rỗng, không tạo đơn Pancake được.")
        items = order_payload.get("items")
        if not isinstance(items, list) or not items:
            raise ValidationError("Đơn Pancake phải có ít nhất 1 item.")

        cfg = create_cfg if isinstance(create_cfg, dict) else {}
        method = str(cfg.get("method", "POST")).strip().upper() or "POST"
        path_template = str(cfg.get("path", "/shops/{shop_id}/orders")).strip()
        try:
            path = path_template.format(shop_id=self.settings.pancake_shop_id)
        except KeyError as exc:
            raise ValidationError(f"Cấu hình create endpoint Pancake thiếu placeholder: {exc}") from exc

        payload = self._request(method, path, data=order_payload)
        created = self._extract_order_payload(payload)
        if not isinstance(created, dict) or not created:
            raise PancakeApiError(
                f"Pancake không trả về đơn sau khi tạo: {self._short_body(json.dumps(payload, ensure_ascii=False))}"
            )
        return created

    def list_products(self, *, page_size: int = 500) -> list[dict[str, Any]]:
        """Đọc catalog sản phẩm/biến thể của shop hiện tại (GET, không sửa dữ liệu)."""
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        payload = self._request(
            "GET",
            f"/shops/{self.settings.pancake_shop_id}/products",
            params={
                "page_size": max(1, min(int(page_size), 500)),
                "page_number": 1,
            },
        )
        products = payload.get("data", [])
        if not isinstance(products, list):
            return []
        return [item for item in products if isinstance(item, dict)]

    def list_geo_provinces(self, *, country_code: str = "66") -> list[dict[str, Any]]:
        """Đọc danh sách tỉnh/thành Pancake dùng cho địa chỉ giao hàng."""
        payload = self._request("GET", "/geo/provinces", params={"country_code": country_code})
        data = payload.get("data", [])
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def list_geo_districts(
        self,
        province_id: str,
        *,
        country_code: str = "66",
    ) -> list[dict[str, Any]]:
        """Đọc quận/huyện theo tỉnh/thành Pancake."""
        normalized = str(province_id or "").strip()
        if not normalized:
            return []
        payload = self._request(
            "GET",
            "/geo/districts",
            params={"country_code": country_code, "province_id": normalized},
        )
        data = payload.get("data", [])
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def list_geo_communes(
        self,
        province_id: str,
        district_id: str,
        *,
        country_code: str = "66",
    ) -> list[dict[str, Any]]:
        """Đọc phường/xã theo tỉnh/thành và quận/huyện Pancake."""
        province = str(province_id or "").strip()
        district = str(district_id or "").strip()
        if not province or not district:
            return []
        payload = self._request(
            "GET",
            "/geo/communes",
            params={
                "country_code": country_code,
                "province_id": province,
                "district_id": district,
            },
        )
        data = payload.get("data", [])
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def fetch_all_orders_for_date(self, report_date: date, timezone_name: str) -> list[dict[str, Any]]:
        snapshot = self.fetch_daily_orders_snapshot(report_date, timezone_name)
        orders = snapshot.get("orders", [])
        if isinstance(orders, list):
            return [item for item in orders if isinstance(item, dict)]
        return []

    def fetch_daily_orders_snapshot(self, report_date: date, timezone_name: str) -> dict[str, Any]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")

        start_ts, end_ts = self._to_unix_day_range(report_date, timezone_name)
        orders, aggs = self._fetch_orders_by_timestamp_range_with_aggs(start_ts, end_ts)
        filtered_orders = self._filter_orders_by_local_date(orders, report_date, timezone_name)
        return {
            "orders": filtered_orders,
            "aggs": aggs if isinstance(aggs, dict) else {},
        }

    def fetch_all_orders_for_range(
        self,
        start_date: date,
        end_date: date,
        timezone_name: str,
    ) -> list[dict[str, Any]]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        if end_date < start_date:
            raise ValidationError("Khoảng ngày Pancake không hợp lệ.")
        start_ts, _ = self._to_unix_day_range(start_date, timezone_name)
        _, end_ts = self._to_unix_day_range(end_date, timezone_name)
        return self._fetch_orders_by_timestamp_range(start_ts, end_ts)

    def fetch_orders_snapshot_for_range(
        self,
        start_date: date,
        end_date: date,
        timezone_name: str,
        *,
        update_status: str = "inserted_at",
    ) -> dict[str, Any]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        if end_date < start_date:
            raise ValidationError("Khoảng ngày Pancake không hợp lệ.")
        start_ts, _ = self._to_unix_day_range(start_date, timezone_name)
        _, end_ts = self._to_unix_day_range(end_date, timezone_name)
        orders, aggs = self._fetch_orders_by_timestamp_range_with_aggs(
            start_ts,
            end_ts,
            update_status=update_status,
        )
        return {
            "orders": orders,
            "aggs": aggs if isinstance(aggs, dict) else {},
        }

    def fetch_orders_by_timestamp_range(
        self,
        start_ts: int,
        end_ts: int,
        *,
        update_status: str = "inserted_at",
    ) -> list[dict[str, Any]]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        if end_ts < start_ts:
            raise ValidationError("Khoảng thời gian Pancake không hợp lệ.")
        try:
            return self._fetch_orders_by_timestamp_range(start_ts, end_ts, update_status=update_status)
        except TypeError:
            # Keep compatibility with callers/tests monkeypatching the legacy
            # two-argument internal method.
            return self._fetch_orders_by_timestamp_range(start_ts, end_ts)

    def _fetch_orders_by_timestamp_range(
        self,
        start_ts: int,
        end_ts: int,
        *,
        update_status: str = "inserted_at",
    ) -> list[dict[str, Any]]:
        orders, _ = self._fetch_orders_by_timestamp_range_with_aggs(
            start_ts,
            end_ts,
            update_status=update_status,
        )
        return orders

    def _fetch_orders_by_timestamp_range_with_aggs(
        self,
        start_ts: int,
        end_ts: int,
        *,
        update_status: str = "inserted_at",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        shop_id = self.settings.pancake_shop_id
        page_number = 1
        total_pages = 1
        orders: list[dict[str, Any]] = []
        aggs: dict[str, Any] = {}

        while page_number <= max(total_pages, 1):
            params: dict[str, Any] = {
                "page_size": self.settings.pancake_page_size,
                "page_number": page_number,
                "startDateTime": start_ts,
                "endDateTime": end_ts,
            }
            normalized_update_status = str(update_status or "").strip()
            # Pancake defaults to inserted_at. Omitting the default keeps the
            # request compatible with the live orders endpoint; only the
            # status-change view needs an explicit updateStatus filter.
            if normalized_update_status and normalized_update_status != "inserted_at":
                params["updateStatus"] = normalized_update_status

            payload = self._request(
                "GET",
                f"/shops/{shop_id}/orders",
                params=params,
            )
            data = payload.get("data", [])
            if isinstance(data, list):
                orders.extend(item for item in data if isinstance(item, dict))
            payload_aggs = payload.get("aggs")
            if isinstance(payload_aggs, dict):
                aggs = payload_aggs

            total_pages = self._to_int(payload.get("total_pages"), fallback=page_number)
            if page_number >= total_pages or not data:
                break
            page_number += 1
        return orders, aggs

    def update_order_status(
        self,
        order_id: str,
        status: int,
        *,
        update_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        normalized_order_id = str(order_id).strip()
        if not normalized_order_id:
            raise ValidationError("Thiếu order_id để cập nhật trạng thái Pancake.")

        cfg = update_cfg if isinstance(update_cfg, dict) else {}
        method = str(cfg.get("method", "POST")).strip().upper() or "POST"
        path_template = str(cfg.get("path", "/shops/{shop_id}/orders/{order_id}")).strip()
        status_field = str(cfg.get("status_field", "status")).strip() or "status"
        verify_after_update = self._to_bool(cfg.get("verify_after_update"), default=False)
        safe_full_order_update = self._to_bool(cfg.get("safe_full_order_update"), default=False)
        expected_current_status = cfg.get("expected_current_status")
        extra_payload = cfg.get("extra_payload", {})

        try:
            path = path_template.format(
                shop_id=self.settings.pancake_shop_id,
                order_id=normalized_order_id,
                status=int(status),
            )
        except KeyError as exc:
            raise ValidationError(f"Cấu hình update endpoint Pancake thiếu placeholder: {exc}") from exc

        source_order: dict[str, Any] | None = None
        if safe_full_order_update:
            source_order = self.get_order_detail(
                normalized_order_id,
                path_template=path_template,
            )
            if expected_current_status is not None:
                current_status = self._to_int(
                    self._get_nested_value(source_order, status_field),
                    fallback=-1,
                )
                if current_status != int(expected_current_status):
                    return {
                        "success": True,
                        "skipped": True,
                        "reason": f"current_status={current_status}",
                    }
            payload = copy.deepcopy(source_order)
        else:
            payload = {}
        if isinstance(extra_payload, dict):
            payload.update(extra_payload)
        payload[status_field] = int(status)

        if safe_full_order_update and source_order is not None:
            self._assert_only_allowed_field_changes(
                source=source_order,
                target=payload,
                allowed_paths=[status_field],
            )

        result = self._request(method, path, data=payload)
        if verify_after_update:
            latest_order = self.get_order_detail(
                normalized_order_id,
                path_template=path_template,
            )
            latest_status = self._to_int(self._get_nested_value(latest_order, status_field), fallback=-1)
            if latest_status != int(status):
                if expected_current_status is not None:
                    return {
                        "success": False,
                        "skipped": True,
                        "reason": f"expected={int(status)}, actual={latest_status}",
                    }
                raise PancakeApiError(
                    f"Pancake không lưu trạng thái mong muốn cho order_id={normalized_order_id}: "
                    f"expected={int(status)}, actual={latest_status}."
                )
        return result

    def get_order_detail(
        self,
        order_id: str,
        *,
        path_template: str = "/shops/{shop_id}/orders/{order_id}",
    ) -> dict[str, Any]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        normalized_order_id = str(order_id).strip()
        if not normalized_order_id:
            raise ValidationError("Thiếu order_id để lấy chi tiết đơn Pancake.")

        path = self._format_order_path(path_template, normalized_order_id)
        payload = self._request("GET", path)
        order = self._extract_order_payload(payload)
        if not isinstance(order, dict):
            raise PancakeApiError(
                f"Không lấy được payload chi tiết đơn Pancake cho order_id={normalized_order_id}."
            )
        return order

    def update_order_shipping_address(
        self,
        order_id: str,
        shipping_address: dict[str, Any],
        *,
        verify_after_update: bool = True,
    ) -> dict[str, Any]:
        """Cập nhật riêng địa chỉ giao hàng, bảo toàn các phần còn lại của đơn.

        Pancake yêu cầu PUT toàn bộ order khi sửa địa chỉ. Hàm đọc bản hiện tại,
        thay đúng ``shipping_address`` rồi kiểm tra lại item/tổng tiền/trạng thái
        và địa chỉ sau khi API ghi xong để tránh sửa nhầm đơn.
        """
        normalized_order_id = str(order_id or "").strip()
        if not normalized_order_id:
            raise ValidationError("Thiếu order_id để cập nhật địa chỉ Pancake.")
        if not isinstance(shipping_address, dict) or not shipping_address:
            raise ValidationError("shipping_address rỗng, không cập nhật Pancake được.")

        path = self._format_order_path(
            "/shops/{shop_id}/orders/{order_id}", normalized_order_id
        )
        source_order = self.get_order_detail(normalized_order_id)
        payload = copy.deepcopy(source_order)
        payload["shipping_address"] = copy.deepcopy(shipping_address)

        guard_before = self._capture_paths(
            source_order,
            ["__items_signature__", "total_price", "total_quantity", "status", "is_empty_cart"],
        )
        self._request("PUT", path, data=payload)

        if not verify_after_update:
            return payload

        latest_order = self.get_order_detail(normalized_order_id)
        guard_after = self._capture_paths(
            latest_order,
            ["__items_signature__", "total_price", "total_quantity", "status", "is_empty_cart"],
        )
        if guard_before != guard_after:
            raise PancakeApiError(
                "Cập nhật địa chỉ đã làm thay đổi dữ liệu đơn ngoài phạm vi cho phép."
            )
        return latest_order

    def update_order_source(
        self,
        order_id: str,
        source_id: int,
        source_name: str,
        *,
        verify_after_update: bool = True,
    ) -> dict[str, Any]:
        """Gán nguồn đơn, bảo toàn toàn bộ nội dung đơn hiện tại.

        Pancake yêu cầu PUT toàn bộ order khi sửa trường nguồn. Vì vậy luôn
        đọc payload hiện tại, chỉ thay ``order_sources`` và ``ads_source``,
        rồi kiểm tra lại item/tổng tiền/trạng thái sau khi ghi.
        """
        normalized_order_id = str(order_id or "").strip()
        normalized_name = str(source_name or "").strip()
        if not normalized_order_id:
            raise ValidationError("Thiếu order_id để cập nhật nguồn đơn Pancake.")
        if int(source_id) <= 0:
            raise ValidationError("source_id không hợp lệ để cập nhật nguồn đơn Pancake.")
        if not normalized_name:
            raise ValidationError("Thiếu source_name để cập nhật nguồn đơn Pancake.")

        path = self._format_order_path(
            "/shops/{shop_id}/orders/{order_id}", normalized_order_id
        )
        source_order = self.get_order_detail(normalized_order_id)
        payload = copy.deepcopy(source_order)
        payload["order_sources"] = int(source_id)
        payload["ads_source"] = normalized_name

        guard_before = self._capture_paths(
            source_order,
            ["__items_signature__", "total_price", "total_quantity", "status", "is_empty_cart"],
        )
        self._request("PUT", path, data=payload)

        if not verify_after_update:
            return payload

        latest_order = self.get_order_detail(normalized_order_id)
        guard_after = self._capture_paths(
            latest_order,
            ["__items_signature__", "total_price", "total_quantity", "status", "is_empty_cart"],
        )
        if guard_before != guard_after:
            raise PancakeApiError(
                "Cập nhật nguồn đơn đã làm thay đổi dữ liệu đơn ngoài phạm vi cho phép."
            )
        persisted_name = str(latest_order.get("ads_source") or "").strip()
        # POS hiện lưu nguồn chuẩn ở order_sources và có thể trả ads_source
        # rỗng đối với nguồn tự tạo; chỉ bắt lỗi khi Pancake trả tên khác.
        if persisted_name and persisted_name != normalized_name:
            raise PancakeApiError(
                f"Pancake lưu sai ads_source cho order_id={normalized_order_id}."
            )
        persisted_source = latest_order.get("order_sources")
        if isinstance(persisted_source, list):
            persisted_ids = {str(item) for item in persisted_source}
        else:
            persisted_ids = {str(persisted_source)}
        if str(int(source_id)) not in persisted_ids:
            raise PancakeApiError(
                f"Pancake chưa lưu đúng order_sources cho order_id={normalized_order_id}."
            )
        return latest_order

    def update_order_note_print(
        self,
        order_id: str,
        note_text: str,
        *,
        update_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.settings.pancake_shop_id <= 0:
            raise ValidationError("Chưa có PANCAKE_SHOP_ID hợp lệ.")
        normalized_order_id = str(order_id).strip()
        if not normalized_order_id:
            raise ValidationError("Thiếu order_id để cập nhật ghi chú in Pancake.")

        cfg = update_cfg if isinstance(update_cfg, dict) else {}
        method = str(cfg.get("method", "PUT")).strip().upper() or "PUT"
        path_template = str(cfg.get("path", "/shops/{shop_id}/orders/{order_id}")).strip()
        note_print_field = str(cfg.get("note_print_field", "note_print")).strip() or "note_print"
        mirror_note_field = str(cfg.get("mirror_note_field", "")).strip()
        safe_full_order_update = self._to_bool(cfg.get("safe_full_order_update"), default=True)
        strict_note_only = self._to_bool(cfg.get("strict_note_only"), default=True)
        verify_after_update = self._to_bool(cfg.get("verify_after_update"), default=True)
        verify_unchanged_fields = self._as_list(cfg.get("verify_unchanged_fields")) or [
            "__items_signature__",
            "total_price",
            "total_quantity",
            "status",
            "is_empty_cart",
        ]
        extra_payload = cfg.get("extra_payload", {})
        path = self._format_order_path(path_template, normalized_order_id)
        normalized_note_text = str(note_text or "").strip()

        if safe_full_order_update:
            source_order = self.get_order_detail(
                normalized_order_id,
                path_template=path_template,
            )
            payload = copy.deepcopy(source_order)
            self._set_nested_value(payload, note_print_field, normalized_note_text)
            if mirror_note_field:
                self._set_nested_value(payload, mirror_note_field, normalized_note_text)

            if strict_note_only:
                allowed_fields = [note_print_field]
                if mirror_note_field:
                    allowed_fields.append(mirror_note_field)
                self._assert_only_allowed_field_changes(
                    source=source_order,
                    target=payload,
                    allowed_paths=allowed_fields,
                )

            if isinstance(extra_payload, dict) and extra_payload:
                # only allow extra fields when they are explicitly part of allowed note paths
                for key in extra_payload.keys():
                    if str(key).strip() not in {note_print_field, mirror_note_field}:
                        raise ValidationError(
                            "Cấu hình update ghi chú Pancake có extra_payload không an toàn. "
                            "Chỉ được sửa trường note_print."
                        )
                payload.update(extra_payload)

            guard_before = self._capture_paths(source_order, verify_unchanged_fields)
            result = self._request(method, path, data=payload)
            if verify_after_update:
                latest_order = self.get_order_detail(
                    normalized_order_id,
                    path_template=path_template,
                )
                guard_after = self._capture_paths(latest_order, verify_unchanged_fields)
                if guard_before != guard_after:
                    raise PancakeApiError(
                        "Cập nhật ghi chú in đã làm thay đổi dữ liệu đơn ngoài phạm vi cho phép; "
                        "đã chặn để tránh tác động thêm."
                    )
            return result

        payload: dict[str, Any] = {}
        if isinstance(extra_payload, dict):
            payload.update(extra_payload)
        payload[note_print_field] = normalized_note_text
        if mirror_note_field:
            payload[mirror_note_field] = normalized_note_text
        return self._request(method, path, data=payload)

    def _format_order_path(self, path_template: str, order_id: str) -> str:
        try:
            return path_template.format(
                shop_id=self.settings.pancake_shop_id,
                order_id=order_id,
            )
        except KeyError as exc:
            raise ValidationError(f"Cấu hình update ghi chú Pancake thiếu placeholder: {exc}") from exc

    def _extract_order_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(payload.get("order"), dict):
            return dict(payload.get("order") or {})
        data = payload.get("data")
        if isinstance(data, dict):
            if isinstance(data.get("order"), dict):
                return dict(data.get("order") or {})
            return dict(data)
        if isinstance(payload.get("result"), dict):
            return dict(payload.get("result") or {})
        return dict(payload)

    def _capture_paths(self, payload: dict[str, Any], paths: list[str]) -> dict[str, Any]:
        snapshot: dict[str, Any] = {}
        for raw_path in paths:
            path = str(raw_path or "").strip()
            if not path:
                continue
            if path == "__items_signature__":
                snapshot[path] = self._build_items_signature(payload)
                continue
            snapshot[path] = copy.deepcopy(self._get_nested_value(payload, path))
        return snapshot

    def _build_items_signature(self, payload: dict[str, Any]) -> list[tuple[str, int]]:
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return []
        signature: list[tuple[str, int]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            variation_info = item.get("variation_info")
            if not isinstance(variation_info, dict):
                variation_info = {}
            sku = str(
                variation_info.get("sku")
                or variation_info.get("custom_id")
                or variation_info.get("id")
                or item.get("sku")
                or item.get("variation_id")
                or item.get("product_id")
                or ""
            ).strip()
            quantity = self._to_int(item.get("quantity"), fallback=0)
            signature.append((sku, max(0, quantity)))
        signature.sort(key=lambda row: (row[0], row[1]))
        return signature

    def _assert_only_allowed_field_changes(
        self,
        *,
        source: dict[str, Any],
        target: dict[str, Any],
        allowed_paths: list[str],
    ) -> None:
        src = copy.deepcopy(source)
        dst = copy.deepcopy(target)
        for path in allowed_paths:
            normalized = str(path or "").strip()
            if not normalized:
                continue
            self._remove_nested_value(src, normalized)
            self._remove_nested_value(dst, normalized)
        if src != dst:
            raise ValidationError("Payload cập nhật đang làm thay đổi field ngoài phạm vi cho phép.")

    @staticmethod
    def _split_path(path: str) -> list[str]:
        normalized = str(path or "").replace("[", ".").replace("]", "")
        return [part.strip() for part in normalized.split(".") if part.strip()]

    def _set_nested_value(self, payload: dict[str, Any], path: str, value: Any) -> None:
        parts = self._split_path(path)
        if not parts:
            return
        current: dict[str, Any] = payload
        for part in parts[:-1]:
            child = current.get(part)
            if not isinstance(child, dict):
                child = {}
                current[part] = child
            current = child
        current[parts[-1]] = value

    def _remove_nested_value(self, payload: dict[str, Any], path: str) -> None:
        parts = self._split_path(path)
        if not parts:
            return
        current: Any = payload
        for part in parts[:-1]:
            if not isinstance(current, dict):
                return
            current = current.get(part)
            if current is None:
                return
        if isinstance(current, dict):
            current.pop(parts[-1], None)

    def _get_nested_value(self, payload: dict[str, Any], path: str) -> Any:
        parts = self._split_path(path)
        current: Any = payload
        for part in parts:
            if not isinstance(current, dict):
                return None
            if part not in current:
                return None
            current = current.get(part)
        return current

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []

    @staticmethod
    def _to_bool(value: Any, *, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        normalized = str(value).strip().lower()
        if not normalized:
            return default
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
        return default

    def _filter_orders_by_local_date(
        self,
        orders: list[dict[str, Any]],
        report_date: date,
        timezone_name: str,
    ) -> list[dict[str, Any]]:
        tzinfo = self._resolve_timezone(timezone_name)
        filtered: list[dict[str, Any]] = []
        for order in orders:
            inserted_at = str(order.get("inserted_at", "")).strip()
            if not inserted_at:
                filtered.append(order)
                continue
            order_dt = self._parse_datetime(inserted_at)
            if not order_dt:
                filtered.append(order)
                continue
            if order_dt.astimezone(tzinfo).date() == report_date:
                filtered.append(order)
        return filtered

    @staticmethod
    def _parse_datetime(value: str) -> datetime | None:
        raw = str(value).strip()
        if not raw:
            return None
        candidate = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    def _to_unix_day_range(self, report_date: date, timezone_name: str) -> tuple[int, int]:
        tzinfo = self._resolve_timezone(timezone_name)
        day_start = datetime(
            year=report_date.year,
            month=report_date.month,
            day=report_date.day,
            tzinfo=tzinfo,
        )
        day_end = day_start + timedelta(days=1, seconds=-1)
        return int(day_start.timestamp()), int(day_end.timestamp())

    @staticmethod
    def _to_int(value: Any, *, fallback: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _resolve_timezone(timezone_name: str) -> timezone | ZoneInfo:
        try:
            return ZoneInfo(timezone_name)
        except Exception:  # noqa: BLE001
            return timezone(timedelta(hours=7))
