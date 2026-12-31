from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.pancake_td_sync_service import PancakeToThaiDuongSyncService
from app.settings import Settings
from app.utils import dump_json, load_json


def _dummy_settings(tmp_path: Path, **overrides) -> Settings:
    base = Settings(
        project_root=tmp_path,
        storage_root=tmp_path / "storage",
        logs_root=tmp_path / "logs",
        state_root=tmp_path / "state",
        config_root=tmp_path / "config",
        telegram_bot_token="dummy",
        telegram_allowed_user_id=1,
        meta_access_token="dummy",
        meta_page_access_token="page_dummy",
        meta_ad_account_id="act_1",
        meta_page_id="61581440236157",
        meta_api_version="v21.0",
        app_timezone="Asia/Ho_Chi_Minh",
        app_currency="VND",
        retry_max=3,
        retry_backoff_seconds=[1, 2, 3],
        token_healthcheck_enabled=False,
        token_healthcheck_hour=9,
        token_healthcheck_minute=0,
        token_healthcheck_startup_alert_only_on_failure=True,
        daily_report_enabled=False,
        daily_report_hour=8,
        daily_report_minute=0,
        daily_report_history_days=90,
        daily_report_startup_alert_only_on_failure=True,
        pancake_api_base_url="https://pos.pancake.vn/api/v1",
        pancake_api_key="api_key_dummy",
        pancake_access_token="",
        pancake_shop_id=123,
        pancake_page_size=200,
        report_thb_to_vnd_rate=815.0,
        report_thb_minor_unit_factor=100,
        pancake_td_sync_enabled=True,
        pancake_td_sync_batch_limit=50,
        pancake_td_sync_poll_seconds=30,
        pancake_td_sync_product_refresh_minutes=30,
    )
    payload = {**base.__dict__, **overrides}
    return Settings(**payload)


class FakePancakeClient:
    def __init__(
        self,
        orders: list[dict],
        *,
        fetch_error: Exception | None = None,
        note_update_error: Exception | None = None,
        status_update_error: Exception | None = None,
        details: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.orders = orders
        self.fetch_error = fetch_error
        self.note_update_error = note_update_error
        self.status_update_error = status_update_error
        self.details = {str(key): dict(value) for key, value in (details or {}).items()}
        self.calls: list[tuple[int, int]] = []
        self.note_updates: list[dict[str, Any]] = []
        self.status_updates: list[dict[str, Any]] = []
        self.detail_calls: list[str] = []

    def fetch_orders_by_timestamp_range(self, start_ts: int, end_ts: int) -> list[dict]:
        self.calls.append((start_ts, end_ts))
        if self.fetch_error is not None:
            raise self.fetch_error
        return list(self.orders)

    def update_order_note_print(
        self,
        order_id: str,
        note_text: str,
        *,
        update_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.note_update_error is not None:
            raise self.note_update_error
        self.note_updates.append(
            {
                "order_id": order_id,
                "note_text": note_text,
                "update_cfg": dict(update_cfg or {}),
            }
        )
        return {"success": True}

    def get_order_detail(self, order_id: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG002
        normalized = str(order_id)
        self.detail_calls.append(normalized)
        return dict(self.details.get(normalized, {}))

    def update_order_status(
        self,
        order_id: str,
        status: int,
        *,
        update_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.status_update_error is not None:
            raise self.status_update_error
        self.status_updates.append(
            {
                "order_id": str(order_id),
                "status": int(status),
                "update_cfg": dict(update_cfg or {}),
            }
        )
        for order in self.orders:
            if str(order.get("id")) == str(order_id):
                order["status"] = int(status)
        return {"success": True}


class FakeThaiDuongClient:
    def __init__(
        self,
        *,
        product_rows: list[dict] | None = None,
        existing_refs: set[str] | None = None,
        lookup_rows_by_reference: dict[str, list[dict[str, Any]]] | None = None,
        lookup_miss_counts: dict[str, int] | None = None,
        fail_create_attempts: int = 0,
        lookup_error: Exception | None = None,
        create_response: dict[str, Any] | None = None,
        status_update_error: Exception | None = None,
        field_update_error: Exception | None = None,
    ) -> None:
        self.product_rows = product_rows or []
        self.existing_refs = set(existing_refs or set())
        self.lookup_rows_by_reference = {
            str(key): [dict(row) for row in rows]
            for key, rows in (lookup_rows_by_reference or {}).items()
        }
        self.lookup_miss_counts = {
            str(key): max(0, int(value))
            for key, value in (lookup_miss_counts or {}).items()
        }
        self.fail_create_attempts = fail_create_attempts
        self.lookup_error = lookup_error
        self.status_update_error = status_update_error
        self.field_update_error = field_update_error
        self.create_response = create_response or {"ok": True, "data": {"id": "td_1"}}
        self.create_calls: list[dict] = []
        self.lookup_calls: list[str] = []
        self.status_update_calls: list[dict[str, Any]] = []
        self.field_update_calls: list[dict[str, Any]] = []

    def fetch_products_for_sync(self, endpoint_cfg: dict) -> list[dict]:  # noqa: ARG002
        return list(self.product_rows)

    def find_orders_by_reference_for_sync(
        self,
        *,
        endpoint_cfg: dict,  # noqa: ARG002
        reference_value: str,
        reference_filter_field: str = "",  # noqa: ARG002
        extra_filters: dict | None = None,  # noqa: ARG002
    ) -> list[dict]:
        self.lookup_calls.append(reference_value)
        if self.lookup_error is not None:
            raise self.lookup_error
        miss_count = self.lookup_miss_counts.get(reference_value, 0)
        if miss_count > 0:
            self.lookup_miss_counts[reference_value] = miss_count - 1
            return []
        mapped_rows = self.lookup_rows_by_reference.get(reference_value)
        if isinstance(mapped_rows, list):
            return [dict(row) for row in mapped_rows]
        if reference_value in self.existing_refs:
            return [{"orderUID": reference_value}]
        return []

    def create_order_for_sync(self, payload: dict, endpoint_cfg: dict | None = None) -> dict:  # noqa: ARG002
        self.create_calls.append(payload)
        if self.fail_create_attempts > 0:
            self.fail_create_attempts -= 1
            raise RuntimeError("temporary error")
        return dict(self.create_response)

    def update_order_status_for_sync(
        self,
        *,
        order_id: str,
        payload: dict[str, Any] | None = None,
        endpoint_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.status_update_error is not None:
            raise self.status_update_error
        self.status_update_calls.append(
            {
                "order_id": order_id,
                "payload": dict(payload or {}),
                "endpoint_cfg": dict(endpoint_cfg or {}),
            }
        )
        return {"success": True}

    def update_order_fields_for_sync(
        self,
        *,
        order_id: str,
        payload: dict[str, Any] | None = None,
        endpoint_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.field_update_error is not None:
            raise self.field_update_error
        self.field_update_calls.append(
            {
                "order_id": order_id,
                "payload": dict(payload or {}),
                "endpoint_cfg": dict(endpoint_cfg or {}),
            }
        )
        return {"success": True}


def _write_basic_sync_config(settings: Settings, **override: dict) -> None:
    settings.config_root.mkdir(parents=True, exist_ok=True)
    payload = {
        "poll": {
            "cursor_overlap_seconds": 120,
            # Keep fixture state valid across calendar years; production
            # retention is configured separately in config/pancake_td_sync.json.
            "state_retention_days": 3650,
            "max_lookback_hours": 0,
            "today_only_local": False,
            "auth_error_pause_minutes": 20,
            "failed_order_retry_minutes": 5,
            "pancake_fetch_error_pause_seconds": 300,
            "post_create_lookup_retry_attempts": 3,
            "post_create_lookup_retry_delay_seconds": [0, 0, 0],
        },
        "retry": {"max_attempts": 3, "backoff_seconds": [0, 0, 0]},
        "notify": {
            "notify_on_created": True,
            "notify_on_error": True,
            "notify_on_empty_poll": False,
            "max_error_lines": 10,
            "pancake_fetch_error_notify_cooldown_minutes": 15,
        },
        "pancake": {
            "order_id_paths": ["id"],
            "order_code_paths": ["custom_id"],
            "order_created_ts_paths": ["inserted_at_timestamp"],
            "items_paths": ["items[]"],
            "item_code_paths": ["variation_info.sku"],
            "item_color_paths": ["variation_info.color"],
            "item_quantity_paths": ["quantity"],
            "item_price_paths": ["variation_info.retail_price"],
            "item_name_paths": ["variation_info.name"],
            "payment_method_paths": ["payment_method"],
            "transferred_amount_paths": ["transferred_amount", "transfer_money"],
            "deposit_amount_paths": ["deposit_amount"],
            "exchange_original_amount_paths": [
                "payment_from_customers_exchange_order",
                "order_returned.order_to_returned.cod",
            ],
            "exchange_remaining_amount_paths": ["cod"],
            "exchange_marker_paths": ["exchanged_returned_order_ids", "order_returned"],
            "total_amount_paths": ["total_price"],
            "money_minor_unit_factor": 100,
            "payment_method_transfer_keywords": ["chuyen khoan", "transfer", "prepaid"],
            "payment_method_deposit_keywords": ["coc", "deposit"],
            "payment_method_cod_keywords": ["cod", "thu ho", "cash on delivery"],
            "dropo_landing_rule": {
                "enabled": True,
                "note_paths": ["note", "note_internal", "internal_note", "noteInternal"],
                "source_markers": ["Dropo landing"],
                "order_status_value": "DRAFT",
                "need_sale_value": True,
                "config_fee_value": 1,
            },
            "auto_confirm_after_stock": {
                "enabled": True,
                "from_status": 17,
                "target_status": 1,
                "update_endpoint": {
                    "method": "PUT",
                    "path": "/shops/{shop_id}/orders/{order_id}",
                    "status_field": "status",
                    "verify_after_update": True,
                    "extra_payload": {},
                },
            },
        },
        "thai_duong": {
            "product_endpoint": {
                "base_url_env": "THAI_DUONG_API_BASE_URL",
                "token_env": "THAI_DUONG_API_TOKEN",
                "token_header": "Authorization",
                "token_prefix": "Bearer ",
                "method": "GET",
                "path": "/api/v1/products",
                "request_mode": "query",
                "page_field": "page",
                "page_size_field": "limit",
                "page_size": 200,
                "result_path": "data.data",
                "total_pages_path": "data.total",
                "has_next_page_path": "data.hasNextPage",
                "search_field": "searchText",
                "filters_field": "filters",
                "body_template": {"searchText": "", "filters": {}, "orderBy": {}},
            },
            "order_lookup_endpoint": {
                "base_url_env": "THAI_DUONG_API_BASE_URL",
                "token_env": "THAI_DUONG_API_TOKEN",
                "token_header": "Authorization",
                "token_prefix": "Bearer ",
                "method": "POST",
                "path": "/api/v1/orders/list",
                "request_mode": "json_body",
                "page_field": "page",
                "page_size_field": "limit",
                "page_size": 50,
                "result_path": "data.data",
                "total_pages_path": "data.total",
                "has_next_page_path": "data.hasNextPage",
                "search_field": "searchText",
                "filters_field": "filters",
                "body_template": {"searchText": "", "filters": {}, "orderBy": {}},
            },
            "create_order_endpoint": {
                "base_url_env": "THAI_DUONG_API_BASE_URL",
                "token_env": "THAI_DUONG_API_TOKEN",
                "token_header": "Authorization",
                "token_prefix": "Bearer ",
                "method": "POST",
                "path": "/api/v1/orders",
            },
            "reference_filter_field": "",
            "order_reference_paths": ["orderUID", "pancakeOrderId", "note"],
            "product_mapping": {
                "product_code_paths": ["sku"],
                "product_color_paths": ["color"],
                "product_name_paths": ["name"],
                "product_id_paths": ["id"],
                "variant_list_paths": [],
                "variant_code_paths": ["sku"],
                "variant_color_paths": ["color"],
                "variant_id_paths": ["id"],
                "variant_name_paths": ["name"],
            },
            "payload_fields": {
                "reference_order_id_path": "orderUID",
                "pancake_order_id_path": "pancakeOrderId",
                "customer_code_path": "customerCode",
                "payment_type_path": "paymentType",
                "deposit_amount_path": "codTransferred",
                "cod_amount_path": "cod",
                "need_sale_confirm_path": "isNeedSale",
                "need_sale_confirm_value": False,
                "config_fee_path": "configFee",
                "order_status_path": "orderStatus",
                "order_status_value": "SALE_CONFIRM",
                "items_path": "products",
                "note_path": "note",
                "copy_from_order": {
                    "buyerName": "bill_full_name",
                    "buyerPhone": "bill_phone_number",
                    "buyerAddress": "shipping_address.address",
                    "province": "shipping_address.province_name",
                    "district": "shipping_address.district_name",
                    "ward": "shipping_address.commnue_name",
                    "postalCode": "shipping_address.post_code",
                }
            },
            "item_payload_keys": {
                "quantity": "quantity",
                "sku": "sku"
            }
        }
    }
    payload.update(override)
    dump_json(settings.pancake_td_sync_config_path, payload)
    dump_json(settings.pancake_td_color_alias_config_path, {"kem": "trắng"})
    dump_json(
        settings.thai_duong_order_payload_template_path,
        {
            "orderUID": "",
            "pancakeOrderId": "",
            "customerCode": "",
            "paymentType": "",
            "orderStatus": "",
            "cod": 0,
            "codTransferred": 0,
            "buyInsurance": False,
            "isNeedSale": False,
            "configFee": 0,
            "products": [],
        },
    )


def _enable_print_note_sync(settings: Settings) -> None:
    cfg = load_json(settings.pancake_td_sync_config_path)
    if not isinstance(cfg, dict):
        cfg = {}
    pancake_cfg = cfg.get("pancake", {})
    if not isinstance(pancake_cfg, dict):
        pancake_cfg = {}
        cfg["pancake"] = pancake_cfg
    print_cfg = pancake_cfg.get("print_note_sync", {})
    if not isinstance(print_cfg, dict):
        print_cfg = {}
    print_cfg["enabled"] = True
    pancake_cfg["print_note_sync"] = print_cfg
    dump_json(settings.pancake_td_sync_config_path, cfg)


def _enable_order_content_sync(settings: Settings) -> None:
    cfg = load_json(settings.pancake_td_sync_config_path)
    if not isinstance(cfg, dict):
        cfg = {}
    thai_duong_cfg = cfg.get("thai_duong", {})
    if not isinstance(thai_duong_cfg, dict):
        thai_duong_cfg = {}
        cfg["thai_duong"] = thai_duong_cfg
    thai_duong_cfg["order_content_sync"] = {
        "enabled": True,
        "products_path": "products",
        "remote_products_path": "products",
        "item_payload_keys": {"sku": "sku", "quantity": "quantity"},
        "update_endpoint": {
            "method": "PUT",
            "path": "/api/v1/orders/{order_id}",
            "use_session_login": False,
        },
    }
    dump_json(settings.pancake_td_sync_config_path, cfg)


def _enable_payment_product_payload(settings: Settings) -> None:
    cfg = load_json(settings.pancake_td_sync_config_path)
    if not isinstance(cfg, dict):
        cfg = {}
    thai_duong_cfg = cfg.get("thai_duong", {})
    if not isinstance(thai_duong_cfg, dict):
        thai_duong_cfg = {}
        cfg["thai_duong"] = thai_duong_cfg
    payment_cfg = thai_duong_cfg.get("payment_sync", {})
    if not isinstance(payment_cfg, dict):
        payment_cfg = {}
    payment_cfg["include_products"] = True
    thai_duong_cfg["payment_sync"] = payment_cfg
    dump_json(settings.pancake_td_sync_config_path, cfg)


def _enable_post_create_payment_sync(settings: Settings) -> None:
    cfg = load_json(settings.pancake_td_sync_config_path)
    if not isinstance(cfg, dict):
        cfg = {}
    thai_duong_cfg = cfg.get("thai_duong", {})
    if not isinstance(thai_duong_cfg, dict):
        thai_duong_cfg = {}
        cfg["thai_duong"] = thai_duong_cfg
    payment_cfg = thai_duong_cfg.get("payment_sync", {})
    if not isinstance(payment_cfg, dict):
        payment_cfg = {}
    payment_cfg["post_create_enabled"] = True
    payment_cfg["include_products"] = True
    thai_duong_cfg["payment_sync"] = payment_cfg
    pancake_cfg = cfg.get("pancake", {})
    if not isinstance(pancake_cfg, dict):
        pancake_cfg = {}
        cfg["pancake"] = pancake_cfg
    pancake_cfg["total_amount_paths"] = ["money_to_collect", "total_price"]
    dump_json(settings.pancake_td_sync_config_path, cfg)


def test_new_order_reapplies_pancake_discounted_total_after_create(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_post_create_payment_sync(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_discounted_new",
                "custom_id": "JC261207-160332",
                "inserted_at_timestamp": 1_796_000_000,
                "payment_method": "cod",
                "total_price": 365000,
                "money_to_collect": 273800,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 365000,
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_miss_counts={"JC261207-160332": 1},
        lookup_rows_by_reference={
            "JC261207-160332": [
                {
                    "id": "td_discounted_new",
                    "orderUID": "THA356_20261207_3",
                    "pancakeOrderId": "pc_discounted_new",
                    "orderStatus": "DRAFT",
                    "paymentType": "COD",
                    "cod": 3650,
                    "codTransferred": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )

    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)
    report = service.sync_once()

    assert report["created"] == 1
    assert report["payment_synced"] == 1
    assert thai_duong.field_update_calls[0]["payload"] == {
        "paymentType": "COD",
        "codTransferred": 0,
        "cod": 2738,
        "products": [{"sku": "SP01", "quantity": 1}],
    }


def test_permission_denied_payment_update_is_skipped_once(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient([])
    thai_duong = FakeThaiDuongClient(
        field_update_error=RuntimeError(
            '{"status":400,"errors":"You do not have permission to update order"}'
        ),
        lookup_rows_by_reference={
            "JCTLOCKED": [
                {
                    "id": "td_locked",
                    "orderUID": "THA356_LOCKED",
                    "pancakeOrderId": "pc_locked",
                    "orderStatus": "SALE_CONFIRM",
                    "paymentType": "COD",
                    "cod": 1000,
                    "codTransferred": 0,
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)
    cfg = service._load_sync_config()
    payment_fingerprints: dict[str, Any] = {}
    payment_errors: dict[str, Any] = {}
    first = {"payment_skipped": 0, "payment_failed": 0, "skipped_repeated_error": 0, "errors": []}
    service._sync_existing_order_payment_if_changed(
        order={"payment_method": "cod", "total_price": 100000},
        order_id="pc_locked",
        order_code="JCTLOCKED",
        cfg=cfg,
        payment_fingerprint_store=payment_fingerprints,
        payment_error_store=payment_errors,
        summary=first,
    )
    second = {"payment_skipped": 0, "payment_failed": 0, "skipped_repeated_error": 0, "errors": []}
    service._sync_existing_order_payment_if_changed(
        order={"payment_method": "cod", "total_price": 100000},
        order_id="pc_locked",
        order_code="JCTLOCKED",
        cfg=cfg,
        payment_fingerprint_store=payment_fingerprints,
        payment_error_store=payment_errors,
        summary=second,
    )

    assert first["payment_skipped"] == 1
    assert first["payment_failed"] == 0
    assert first["errors"] == []
    assert second["payment_skipped"] == 1
    assert thai_duong.field_update_calls == []


def test_sync_transfer_order_sets_transfer_and_full_cod(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_1",
                "custom_id": "JCT001",
                "inserted_at_timestamp": 1_714_000_001,
                "payment_method": "chuyển khoản",
                "transferred_amount": 500000,
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 500000,
                            "name": "Ao thun",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    assert len(thai_duong.create_calls) == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "TRANSFER"
    assert payload["codTransferred"] == 5000
    assert payload["cod"] == 5000
    assert payload["buyInsurance"] is False
    assert payload["isNeedSale"] is False
    assert payload["configFee"] == 0
    assert payload["buyerAddress"] == ""
    assert payload["province"] == ""
    assert payload["district"] == ""
    assert payload["ward"] == ""
    assert payload["postalCode"] == ""
    assert payload["orderStatus"] == "SALE_CONFIRM"
    assert payload["products"][0]["sku"] == "SP01"
    assert payload["products"][0]["quantity"] == 1
    assert len(thai_duong.status_update_calls) == 1
    assert thai_duong.status_update_calls[0]["order_id"] == "td_1"
    assert thai_duong.status_update_calls[0]["payload"]["orderStatus"] == "SALE_CONFIRM"
    assert thai_duong.status_update_calls[0]["payload"]["isNeedSale"] is False
    assert thai_duong.status_update_calls[0]["payload"]["configFee"] == 0


def test_sync_auto_confirms_pancake_order_waiting_confirmation(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_waiting_confirm",
                "custom_id": "JCTWAIT01",
                "status": 17,
                "inserted_at_timestamp": 1_714_000_003,
                "payment_method": "cod",
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                            "name": "Ao thun",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["pancake_auto_confirmed"] == 1
    assert report["pancake_auto_confirm_failed"] == 0
    assert pancake.status_updates[0]["order_id"] == "pc_waiting_confirm"
    assert pancake.status_updates[0]["status"] == 1
    assert pancake.orders[0]["status"] == 1


def test_sync_auto_confirm_error_is_reported_once_until_recovered(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_auto_confirm_error",
                "custom_id": "JCT678",
                "status": 17,
                "inserted_at_timestamp": 1_714_000_003,
                "payment_method": "cod",
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                            "name": "Ao thun",
                        },
                    }
                ],
            }
        ],
        status_update_error=RuntimeError(
            'Pancake API lỗi (422): {"message":"[status]: Chưa có thông tin sản phẩm","success":false}'
        ),
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    first = service.sync_once()
    second = service.sync_once()

    assert first["pancake_auto_confirm_failed"] == 1
    assert len(first["errors"]) == 1
    assert first["notify"] is True
    assert second["pancake_auto_confirm_failed"] == 0
    assert second["errors"] == []
    assert second["skipped_repeated_error"] == 1
    assert second["notify"] is False
    assert "PCAUTOCONFIRMERROR" in load_json(settings.pancake_td_sync_state_file)[
        "pancake_auto_confirm_errors"
    ]

    pancake.status_update_error = None
    recovered = service.sync_once()
    assert recovered["pancake_auto_confirmed"] == 1
    assert recovered["pancake_auto_confirm_failed"] == 0
    assert "PCAUTOCONFIRMERROR" in load_json(settings.pancake_td_sync_state_file)[
        "pancake_auto_confirm_errors"
    ]

    pancake.orders[0]["status"] = 17
    pancake.status_update_error = RuntimeError("another Pancake API error")
    after_recovery_failure = service.sync_once()
    assert after_recovery_failure["pancake_auto_confirm_failed"] == 0
    assert after_recovery_failure["errors"] == []
    assert after_recovery_failure["notify"] is False


def test_sync_reports_thai_duong_order_link_when_created(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_link_1",
                "custom_id": "JCTLINK01",
                "inserted_at_timestamp": 1_714_000_004,
                "payment_method": "cod",
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
        create_response={"ok": True, "data": {"id": "td_link_1", "orderUID": "THA356_20260925_1"}},
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()
    message = service.build_message(report)

    expected_link = "https://tdffm.com/orders/list?orderUID=THA356_20260925_1"
    assert report["created_order_links"] == [expected_link]
    assert "JCTLINK01" in message
    assert expected_link not in message


def test_sync_keeps_one_pancake_code_per_created_order(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["pancake"]["order_code_paths"] = ["custom_id", "display_id", "code"]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    orders = [
        {"id": 101, "system_id": 99999999999999},
        {"id": 102, "custom_id": "JC240501-120000"},
        {"id": 103, "custom_id": "-", "display_id": "JCT103"},
        {"id": 104},
        {"id": "JCT105", "display_id": 105},
        {"id": "JCT106", "system_id": 99999999999998},
        {"id": "JCT107"},
    ]
    for index, order in enumerate(orders):
        order.update(
            inserted_at_timestamp=1_714_000_004 + index,
            payment_method="cod",
            total_price=250000,
            items=[{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 250000}}],
        )
    pancake = FakePancakeClient(
        orders,
        details={"102": {"custom_id": "", "display_id": 102}, "104": {"custom_id": "JCT104"}},
    )
    thai_duong = FakeThaiDuongClient(
        existing_refs={"JCT107"},
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 6
    assert report["skipped_remote_duplicate"] == 1
    expected = ["101", "JC240501-120000", "JCT103", "JCT104", "JCT105", "JCT106"]
    assert report["created_order_codes"] == expected
    assert service.build_message(report).splitlines()[3] == "Mã đơn đã đồng bộ: " + ", ".join(expected)


def test_sync_pancake_cancelled_order_moves_thai_duong_to_draft_then_cancel(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_cancelled",
                "custom_id": "JCTCANCEL01",
                "status": 6,
                "inserted_at_timestamp": 1_714_000_005,
                "items": [],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        lookup_rows_by_reference={
            "pc_cancelled": [
                {
                    "id": "td_cancelled",
                    "pancakeOrderId": "pc_cancelled",
                    "orderStatus": "PACKAGED",
                }
            ]
        }
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 0
    assert report["pancake_cancelled_processed"] == 1
    assert report["cancel_status_synced"] == 1
    assert report["cancel_status_failed"] == 0
    assert thai_duong.create_calls == []
    assert [call["payload"] for call in thai_duong.status_update_calls] == [
        {"orderStatus": "DRAFT"},
        {"orderStatus": "CANCEL"},
    ]
    assert all(call["order_id"] == "td_cancelled" for call in thai_duong.status_update_calls)


def test_sync_pancake_cancelled_order_skips_already_cancelled_thai_duong_order(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_cancelled_done",
                "custom_id": "JCTCANCEL02",
                "status": 6,
                "inserted_at_timestamp": 1_714_000_006,
                "items": [],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        lookup_rows_by_reference={
            "pc_cancelled_done": [
                {
                    "id": "td_cancelled_done",
                    "pancakeOrderId": "pc_cancelled_done",
                    "orderStatus": "CANCEL",
                }
            ]
        }
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["pancake_cancelled_processed"] == 1
    assert report["cancel_status_synced"] == 0
    assert report["cancel_status_skipped"] == 1
    assert thai_duong.status_update_calls == []


def test_cancel_watch_checks_only_tracked_order_details_without_historical_list_scan(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 0,
            "processed_order_ids": {"pc_old": "2026-09-10T00:00:00+00:00"},
            "cancel_watch_order_ids": {"pc_old": {"order_code": "JCTOLD"}},
            "cancel_watch_cursor": 0,
        },
    )
    pancake = FakePancakeClient([])

    def get_order_detail(order_id: str, *, path_template: str) -> dict[str, Any]:  # noqa: ARG001
        return {"id": order_id, "custom_id": "JCTOLD", "status": 6}

    pancake.get_order_detail = get_order_detail  # type: ignore[attr-defined,method-assign]
    thai_duong = FakeThaiDuongClient(
        lookup_rows_by_reference={
            "pc_old": [
                {
                    "id": "td_old",
                    "pancakeOrderId": "pc_old",
                    "orderStatus": "STOCK_PACKAGED",
                }
            ]
        }
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["fetched"] == 0
    assert len(pancake.calls) == 1
    assert report["cancel_watch_checked"] == 1
    assert report["cancel_watch_detected"] == 1
    assert report["cancel_status_synced"] == 1
    assert [call["payload"] for call in thai_duong.status_update_calls] == [
        {"orderStatus": "DRAFT"},
        {"orderStatus": "CANCEL"},
    ]


def test_sku_base_key_maps_pancake_tay_coc_variant(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_tay_coc",
                "custom_id": "JC260820-150754",
                "status": 1,
                "inserted_at_timestamp": 1_714_000_004,
                "payment_method": "cod",
                "total_price": 300000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-V-123-DEN COC-S",
                            "color": "Đen cộc",
                            "retail_price": 300000,
                            "name": "JCV123 Tay cộc",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 123, "sku": "THA356-JC-V-123_TAY_COC-Đen-S", "color": "Đen", "name": "JCV123 Tay cộc"}
        ]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["skipped_unmapped"] == 0
    assert report["created"] == 1
    assert thai_duong.create_calls[0]["products"][0]["sku"] == "THA356-JC-V-123_TAY_COC-Đen-S"


def test_sku_mapping_keeps_style_descriptor_and_embedded_size(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_style_size",
                "custom_id": "JC_STYLE_SIZE",
                "status": 1,
                "inserted_at_timestamp": 1_714_000_005,
                "payment_method": "cod",
                "total_price": 530000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-V-123-DEN COC-S",
                            "color": "Đen cộc",
                            "retail_price": 300000,
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-158-S-NAU",
                            "color": "Nâu",
                            "retail_price": 230000,
                        },
                    },
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JCV123-Đen-S", "color": "Đen", "name": "JCV123 Tay Dài"},
            {"id": 2, "sku": "THA356-JC-V-123_TAY_COC-Đen-S", "color": "Đen", "name": "JCV123 Tay cộc"},
            {"id": 3, "sku": "THA356-JC-A-158-Nâu-S", "color": "Nâu", "name": "Ivy Chemise JCA158"},
            {"id": 4, "sku": "THA356-JC-A-158-Nâu-L", "color": "Nâu", "name": "Ivy Chemise JCA158"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert [item["sku"] for item in thai_duong.create_calls[0]["products"]] == [
        "THA356-JC-V-123_TAY_COC-Đen-S",
        "THA356-JC-A-158-Nâu-S",
    ]


def _jc_size_case(tmp_path: Path, sizes: tuple[str, ...] = ("L", "S")):
    settings = _dummy_settings(tmp_path, pancake_shop_id=407330767)
    _write_basic_sync_config(settings)
    _enable_order_content_sync(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    production = load_json(Path(__file__).resolve().parents[1] / "config/pancake_td_sync.json")
    cfg["pancake"].update(production["pancake"])
    cfg["thai_duong"]["product_mapping"] = production["thai_duong"]["product_mapping"]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    info = {
        "display_id": "JC-AD-777AODAIXANHS",
        "product_display_id": "JC-AD-777",
        "name": "JCAD777",
        "fields": [
            {"name": "MÀU", "value": "ÁO DÀI XANH", "keyValue": "AO DAI XANH"},
            {"name": "SIZE", "value": "S", "keyValue": "S"},
        ],
    }
    order = {
        "id": "JCT101",
        "inserted_at_timestamp": 1_714_000_900,
        "total_price": 250000,
        "payment_method": "cod",
        "items": [{"quantity": 1, "variation_info": info}],
    }
    td = FakeThaiDuongClient(product_rows=[
        {"id": i, "sku": f"THA356-JC-AD-777-Xanh-{size}"} for i, size in enumerate(sizes, 1)
    ])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), FakePancakeClient([order]), td)
    return service, td, order, info


@pytest.mark.parametrize("sizes", [("L", "S"), ("S", "L")])
def test_jc_size_from_fields_beats_catalog_order(tmp_path: Path, sizes: tuple[str, ...]) -> None:
    service, td, _, _ = _jc_size_case(tmp_path, sizes)
    assert service.sync_once()["created"] == 1
    assert td.create_calls[0]["products"] == [{"sku": "THA356-JC-AD-777-Xanh-S", "quantity": 1}]


@pytest.mark.parametrize(
    "reason", ["missing", "unknown", "no_source", "conflict", "wrong_color", "mixed", "td_conflict", "tie"]
)
def test_jc_unverified_size_never_creates_or_confirms(tmp_path: Path, reason: str) -> None:
    service, td, order, info = _jc_size_case(tmp_path, ("L",) if reason == "missing" else ("L", "S"))
    if reason == "unknown":
        td.product_rows[1]["sku"] = "THA356-JC-AD-777-Xanh"
    elif reason == "no_source":
        info["fields"].pop()
        info["display_id"] = "JC-AD-777"
    elif reason == "conflict":
        info["custom_id"] = "JC-AD-777-XANH-L"
    elif reason == "wrong_color":
        td.product_rows[1]["sku"] = "THA356-JC-AD-777-Đen-S"
    elif reason == "td_conflict":
        td.product_rows[1]["size"] = "L"
    elif reason == "tie":
        td.product_rows.append({"id": 3, "sku": "THA356-JC-AD-777-Xanh-B-S"})
    elif reason == "mixed":
        order["items"].append({"quantity": 1, "variation_info": {"sku": "JC-AD-777-Xanh-XL"}})
    report = service.sync_once()
    assert report["created"] == 0 and report["skipped_unmapped"] == 1
    assert not td.create_calls and not td.status_update_calls


@pytest.mark.parametrize("size", ["XS", "S", "M", "L", "XL", "XXL", "S/M", "L/XL", "FreeSize"])
def test_jc_size_reads_fields_when_code_has_no_size(tmp_path: Path, size: str) -> None:
    service, td, _, info = _jc_size_case(tmp_path, ("XXXL", size))
    info["display_id"] = "JC-AD-777"
    info["fields"][1] = {"name": "Kích thước", "keyValue": size.lower()}
    assert service.sync_once()["created"] == 1
    assert td.create_calls[0]["products"][0]["sku"] == f"THA356-JC-AD-777-Xanh-{size}"


def test_jc_size_rejects_contradictory_compact_code(tmp_path: Path) -> None:
    service, td, _, info = _jc_size_case(tmp_path)
    info["display_id"] = "JC-AD-777AODAIXANHL"
    assert service.sync_once()["skipped_unmapped"] == 1
    assert not td.create_calls


def test_jc_size_never_confirms_failed_manual_product_update(tmp_path: Path) -> None:
    service, td, order, _ = _jc_size_case(tmp_path, ("L",))
    td.lookup_rows_by_reference[order["id"]] = [{
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": "DRAFT",
        "paymentType": "COD", "cod": 2500, "codTransferred": 0,
        "products": [{"sku": "THA356-JC-AD-777-Xanh-L", "quantity": 1}],
    }]
    first = service.sync_order_code_manual(order["id"])
    assert first["products_failed"] == 1
    assert service.sync_order_code_manual(order["id"])["products_failed"] == 0
    assert not td.field_update_calls and not td.status_update_calls and not td.create_calls


@pytest.mark.parametrize("status", ["DRAFT", "SALE_CONFIRM"])
def test_jc_size_sync_corrects_only_unlocked_products(tmp_path: Path, status: str) -> None:
    service, td, order, _ = _jc_size_case(tmp_path)
    row = {
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": status,
        "paymentType": "COD", "cod": 2500, "codTransferred": 0,
        "products": [{"sku": "THA356-JC-AD-777-Xanh-L", "quantity": 1}],
    }
    td.lookup_rows_by_reference[order["id"]] = [row]
    report = service.sync_once()
    assert not td.create_calls and not td.status_update_calls
    if status == "SALE_CONFIRM":
        assert report["products_synced"] == 0 and not td.field_update_calls
        return
    assert report["products_synced"] == 1
    assert td.field_update_calls[0]["payload"] == {
        "products": [{"sku": "THA356-JC-AD-777-Xanh-S", "quantity": 1}]
    }


def test_accessory_product_id_is_used_without_losing_other_item_size(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["pancake"]["item_code_paths"] = [
        "variation_info.product_id",
        "variation_info.custom_id",
        "variation_info.id",
        "variation_info.sku",
    ]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    pancake_order = {
        "id": "pc_accessory",
        "custom_id": "JCT545",
        "items": [
            {
                "quantity": 1,
                "variation_info": {
                    "product_id": "JCA146",
                    "custom_id": "JC-A-146-DEN-M",
                    "detail": "MÀU: Đen, SIZE: M",
                },
            },
            {
                "quantity": 1,
                "variation_info": {
                    "product_id": "JC-PHỤ KIỆN",
                    "custom_id": "JC-PHUKIENDAYDAIDEN",
                    "detail": "PHỤ LIỆU: DÂY ĐAI, Màu: Đen",
                },
            },
        ],
    }
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-146-Đen-M", "color": "Đen", "name": "JCA146"},
            {"id": 2, "sku": "THA356-JC-A-146-Đen-L", "color": "Đen", "name": "JCA146"},
            {"id": 3, "sku": "THA356-JC-PHUKIEN-Đen", "color": "Đen", "name": "Phụ kiện"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), FakePancakeClient([]), thai_duong)

    mapped = service._map_order_items(pancake_order, service._load_sync_config(), service._load_color_alias())

    assert [item["sku"] for item in mapped] == [
        "THA356-JC-A-146-Đen-M",
        "THA356-JC-PHUKIEN-Đen",
    ]


def test_strict_thai_sku_catalog_maps_brand_code_to_canonical_sku(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["sku_catalog"] = {
        "enabled": True,
        "mapping_path": "config/thai_sku_mapping.json",
    }
    dump_json(settings.pancake_td_sync_config_path, cfg)
    mapping_path = settings.project_root / "config/thai_sku_mapping.json"
    mapping_path.parent.mkdir(parents=True, exist_ok=True)
    dump_json(
        mapping_path,
        {
            "mappings": [
                {
                    "brand": "Example Brand",
                    "brand_variant_code": "9689-2",
                    "product_code": "9689",
                    "product_name": "Example",
                    "source_color": "Đen",
                    "color_en": "Black",
                    "size": "M",
                }
            ]
        },
    )
    pancake_order = {
        "id": "pc_canonical_sku",
        "items": [
            {
                "quantity": 1,
                "variation_info": {"sku": "9689-2", "color": "Đen"},
            }
        ],
    }
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "9689-Black-M", "color": "Black", "name": "Example"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings, logging.getLogger("test"), FakePancakeClient([]), thai_duong
    )

    mapped = service._map_order_items(
        pancake_order, service._load_sync_config(), service._load_color_alias()
    )

    assert mapped[0]["sku"] == "9689-Black-M"
    assert mapped[0]["brand_variant_code"] == "9689-2"
    assert mapped[0]["color"] == "Black"


def test_strict_thai_sku_catalog_rejects_remote_catalog_without_canonical_variant(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["sku_catalog"] = {
        "enabled": True,
        "mapping_path": "config/thai_sku_mapping.json",
    }
    dump_json(settings.pancake_td_sync_config_path, cfg)
    mapping_path = settings.project_root / "config/thai_sku_mapping.json"
    mapping_path.parent.mkdir(parents=True, exist_ok=True)
    dump_json(
        mapping_path,
        {
            "mappings": [
                {
                    "brand": "Example Brand",
                    "brand_variant_code": "9689-2",
                    "product_code": "9689",
                    "product_name": "Example",
                    "source_color": "Đen",
                    "color_en": "Black",
                    "size": "M",
                }
            ]
        },
    )
    pancake_order = {
        "id": "pc_missing_canonical_sku",
        "items": [{"quantity": 1, "variation_info": {"sku": "9689-2"}}],
    }
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "9689-2", "color": "Đen", "name": "Example"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings, logging.getLogger("test"), FakePancakeClient([]), thai_duong
    )

    with pytest.raises(ValueError, match="chưa có biến thể SKU chuẩn"):
        service._map_order_items(
            pancake_order, service._load_sync_config(), service._load_color_alias()
        )


@pytest.mark.parametrize(
    ("source", "needs_sale"),
    [
        (
            {"id": "JCT101", "creator": {"name": "Staff"}, "order_sources": "1022160", "order_sources_name": "Dropo"},
            False,
        ),
        ({"id": "JCT102", "creator": None, "order_sources_name": "Dropo"}, False),
        ({"id": "103", "custom_id": "JCT103", "ads_source": "Dropo"}, False),
        ({"id": "104", "creator": {"name": "Staff"}, "order_sources": 1022160}, False),
        ({"id": "105", "creator": None, "note": "Khách hỏi giá web và Dropo"}, False),
        ({"id": "106", "creator": None, "note": "Nguồn: https://th.jcdejc.com.example.org/"}, False),
        ({"id": "107", "creator": None, "order_sources": "-1", "ads_source": "Dropo"}, False),
        ({"id": "POS108", "order_sources_name": "Facebook", "ads_source": "Website"}, False),
        ({"id": "POS109", "creator": "Staff", "order_sources_name": "Dropo"}, False),
        ({"id": "POS110"}, False),
        ({"id": "JC240501-120002", "creator": None, "order_sources": [{"id": "1022160"}]}, True),
        ({"id": "108", "creator": None, "order_sources": [1022160], "assigning_seller": {"name": "Staff"}}, True),
        ({"id": "JC240501-120000", "creator": {"name": "API"}, "order_sources_name": "Dropo"}, True),
        ({"id": "JC240501-120001", "creator": None, "note": "Item | Nguồn: https://th.jcdejc.com/?utm_source=ig"}, True),
    ],
)
def test_jc_sale_routing_on_create_and_status_update(tmp_path: Path, source: dict, needs_sale: bool) -> None:
    settings = _dummy_settings(tmp_path, pancake_shop_id=407330767)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    live_cfg = load_json(Path(__file__).resolve().parents[1] / "config/pancake_td_sync.json")
    cfg["pancake"]["dropo_landing_rule"] = live_cfg["pancake"]["dropo_landing_rule"]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    order = {
        "id": source["id"],
        "inserted_at_timestamp": 1_714_000_004,
        "payment_method": "cod",
        "total_price": 250000,
        "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 250000}}],
    }
    pancake = FakePancakeClient([order], details={source["id"]: source})
    td = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, td)

    report = service.sync_once()

    assert report["created"] == report["sale_status_synced"] == 1
    for payload in (td.create_calls[0], td.status_update_calls[0]["payload"]):
        assert payload["isNeedSale"] is needs_sale
        assert payload["orderStatus"] == ("DRAFT" if needs_sale else "SALE_CONFIRM")
        assert payload["configFee"] == int(needs_sale)
    assert td.create_calls[0].get("orderConfirmStatus") == ("DRAFT" if needs_sale else None)
    assert td.create_calls[0]["cod"] == 2500
    assert service.sync_once()["created"] == 0
    assert len(td.status_update_calls) == 1


def test_sync_dropon_landing_order_keeps_draft_and_needs_sale(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_dropo_1",
                "custom_id": "JC260817-132106",
                "inserted_at_timestamp": 1_714_000_002,
                "payment_method": "cod",
                "total_price": 250000,
                "note": "Áo Morning Veil | Nguồn: Dropo landing",
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                            "name": "Ao Morning Veil",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao Morning Veil"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["orderStatus"] == "DRAFT"
    assert payload["isNeedSale"] is True
    assert payload["configFee"] == 1
    assert payload["paymentType"] == "COD"
    assert payload["codTransferred"] == 0
    assert payload["cod"] == 2500
    assert payload["note"] == (
        "Pancake order JC260817-132106 | Pancake ID: pc_dropo_1 | "
        "Ghi chú: Áo Morning Veil | Nguồn: Dropo landing"
    )
    assert len(thai_duong.status_update_calls) == 1
    assert thai_duong.status_update_calls[0]["payload"] == {
        "orderStatus": "DRAFT",
        "isNeedSale": True,
        "configFee": 1,
    }


def test_sync_paid_web_order_sets_cod_and_deposit_to_zero(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_dropo_paid",
                "custom_id": "JC260928-120000",
                "inserted_at_timestamp": 1_714_000_004,
                "payment_method": "online_card",
                "payment_status": "paid",
                "charged_by_card": 500000,
                "cod": 0,
                "total_price": 500000,
                "ads_source": "Website",
                "note": "Đơn thanh toán web",
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 500000,
                            "name": "Ao web da thanh toan",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao web da thanh toan"}]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "TRANSFER"
    assert payload["codTransferred"] == 0
    assert payload["cod"] == 0


def test_sync_dropon_source_field_keeps_draft_and_needs_sale(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["pancake"]["dropo_landing_rule"]["source_markers"] = ["Dropo", "jcdejc.com"]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_dropo_source_1",
                "custom_id": "JC260922-172950",
                "inserted_at_timestamp": 1_714_000_003,
                "ads_source": "Dropo",
                "note": "Nguồn: https://th.jcdejc.com/?utm_source=ig",
                "payment_method": "cod",
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                            "name": "Ao web",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao web"}]
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["orderStatus"] == "DRAFT"
    assert payload["isNeedSale"] is True
    assert payload["configFee"] == 1


def test_sync_does_not_repair_existing_web_order_status(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["payment_sync"] = {"enabled": False}
    cfg["pancake"]["dropo_landing_rule"]["source_markers"] = ["Dropo landing", "jcdejc.com"]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_web_detail": "2026-09-22T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_web_detail",
                "custom_id": "JC260922-130000",
                "inserted_at_timestamp": 1_714_000_901,
                "payment_method": "cod",
                "total_price": 250000,
                "items": [],
            }
        ],
        details={
            "pc_web_detail": {
                "id": "pc_web_detail",
                "landing_url": "https://th.jcdejc.com/",
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                        },
                    }
                ],
            }
        },
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao web"}],
        lookup_rows_by_reference={
            "JC260922-130000": [
                {
                    "id": "td_web_detail",
                    "pancakeOrderId": "pc_web_detail",
                    "orderStatus": "SALE_CONFIRM",
                    "orderConfirmStatus": "SALE_CONFIRM",
                    "isNeedSale": False,
                    "configFee": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["skipped_local_duplicate"] == 1
    assert report["dropo_status_synced"] == 0
    assert pancake.detail_calls == ["pc_web_detail"]
    assert thai_duong.field_update_calls == []
    assert thai_duong.status_update_calls == []


def test_sync_does_not_report_active_dropo_status_errors(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["payment_sync"] = {"enabled": False}
    dump_json(settings.pancake_td_sync_config_path, cfg)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_dropo_status_error": "2026-09-22T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_dropo_status_error",
                "custom_id": "JC260922-150248",
                "inserted_at_timestamp": 1_714_000_901,
                "note": "Nguồn: Dropo landing",
                "payment_method": "cod",
                "total_price": 250000,
                "items": [],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        field_update_error=RuntimeError("permission to update order"),
        lookup_rows_by_reference={
            "JC260922-150248": [
                {
                    "id": "td_dropo_status_error",
                    "pancakeOrderId": "pc_dropo_status_error",
                    "orderStatus": "SALE_CONFIRM",
                    "orderConfirmStatus": "DRAFT",
                    "isNeedSale": True,
                    "configFee": 1,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()

    assert first["dropo_status_failed"] == 0
    assert first["errors"] == []
    assert first["notify"] is False
    assert second["dropo_status_failed"] == 0
    assert second["errors"] == []
    assert second["notify"] is False
    assert thai_duong.field_update_calls == []


def test_sync_writes_thai_duong_order_uid_to_pancake_print_note(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_print_note_sync(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_note_1",
                "custom_id": "JCTNOTE01",
                "inserted_at_timestamp": 1_714_000_050,
                "payment_method": "cod",
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 500000,
                            "name": "Ao note",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
        create_response={"ok": True, "orderUID": "THA356_20260526_2"},
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    assert report["print_note_synced"] == 1
    assert report["print_note_failed"] == 0
    assert len(pancake.note_updates) == 1
    assert pancake.note_updates[0]["order_id"] == "pc_note_1"
    assert pancake.note_updates[0]["note_text"] == "THA356_20260526_2"


def test_sync_print_note_update_error_does_not_fail_create(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_print_note_sync(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_note_2",
                "custom_id": "JCTNOTE02",
                "inserted_at_timestamp": 1_714_000_051,
                "payment_method": "cod",
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 500000,
                            "name": "Ao note",
                        },
                    }
                ],
            }
        ],
        note_update_error=RuntimeError("Pancake update error"),
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
        create_response={"ok": True, "orderUID": "THA356_20260526_3"},
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    assert report["failed"] == 0
    assert report["print_note_synced"] == 0
    assert report["print_note_failed"] == 1
    assert any("Ghi chú in Pancake lỗi" in str(item) for item in report.get("errors", []))


def test_sync_sale_status_update_error_is_reported_but_create_kept(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_sale_status_1",
                "custom_id": "JCTSALE01",
                "inserted_at_timestamp": 1_714_000_052,
                "payment_method": "cod",
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 500000,
                            "name": "Ao sale",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
        create_response={"ok": True, "data": {"id": "td_sale_1", "orderUID": "THA356_20260529_99"}},
        status_update_error=RuntimeError("status update unauthorized"),
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    assert report["failed"] == 0
    assert report["sale_status_synced"] == 0
    assert report["sale_status_failed"] == 1
    assert any("Cập nhật Sale xác nhận lỗi" in str(item) for item in report.get("errors", []))


def test_sync_retries_lookup_after_create_to_update_sale_and_print_note(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_print_note_sync(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_delay_1",
                "custom_id": "JCTDELAY01",
                "inserted_at_timestamp": 1_714_000_053,
                "payment_method": "chuyển khoản",
                "transfer_money": 250000,
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                            "name": "Ao delay",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 101, "sku": "SP01", "color": "trắng", "name": "Ao thun TD"}],
        create_response={"ok": True},
        lookup_rows_by_reference={
            "JCTDELAY01": [
                {
                    "id": "td_delay_1",
                    "orderUID": "THA356_20260601_1",
                    "pancakeOrderId": "pc_delay_1",
                    "note": "Pancake order JCTDELAY01",
                }
            ]
        },
        lookup_miss_counts={"JCTDELAY01": 1},
    )
    service = PancakeToThaiDuongSyncService(
        settings=settings,
        logger=logging.getLogger("test"),
        pancake_client=pancake,
        thai_duong_client=thai_duong,
    )

    report = service.sync_once()

    assert report["created"] == 1
    assert report["sale_status_synced"] == 1
    assert report["sale_status_failed"] == 0
    assert report["print_note_synced"] == 1
    assert report["print_note_failed"] == 0
    assert report["created_order_links"] == [
        "https://tdffm.com/orders/list?orderUID=THA356_20260601_1"
    ]
    assert len(thai_duong.status_update_calls) == 1
    assert thai_duong.status_update_calls[0]["order_id"] == "td_delay_1"
    assert len(pancake.note_updates) == 1
    assert pancake.note_updates[0]["note_text"] == "THA356_20260601_1"


def test_sync_deposit_and_cod_rules(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    product_rows = [{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}]
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_deposit",
                "custom_id": "JCT002",
                "inserted_at_timestamp": 1_714_000_002,
                "payment_method": "đơn cọc",
                "deposit_amount": 200000,
                "total_price": 700000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 700000, "name": "A"},
                    }
                ],
            },
            {
                "id": "pc_cod",
                "custom_id": "JCT003",
                "inserted_at_timestamp": 1_714_000_003,
                "payment_method": "cod",
                "total_price": 400000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 400000, "name": "A"},
                    }
                ],
            },
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=product_rows)
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 2
    first = thai_duong.create_calls[0]
    second = thai_duong.create_calls[1]
    assert first["paymentType"] == "TRANSFER"
    assert first["codTransferred"] == 2000
    assert first["cod"] == 7000
    assert second["paymentType"] == "COD"
    assert second["codTransferred"] == 0
    assert second["cod"] == 4000


def test_sync_partial_transfer_keeps_total_cod_and_sets_deposit(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_transfer_partial",
                "custom_id": "JCTX01",
                "inserted_at_timestamp": 1_714_000_100,
                "payment_method": "chuyển khoản",
                "transfer_money": 1000000,
                "total_price": 3025000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 3025000, "name": "A"},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "TRANSFER"
    assert payload["cod"] == 30250
    assert payload["codTransferred"] == 10000


class RefundTestClient(FakeThaiDuongClient):
    clamp_cod = False

    def update_order_fields_for_sync(self, **kwargs: Any) -> dict[str, Any]:
        result = super().update_order_fields_for_sync(**kwargs)
        for rows in self.lookup_rows_by_reference.values():
            for row in rows:
                if row["id"] == kwargs["order_id"]:
                    row.update(kwargs["payload"])
                    if self.clamp_cod:
                        row["cod"] = 0
        return result


def _refund_case(tmp_path: Path, shop: int = 407330767):
    settings = _dummy_settings(tmp_path, pancake_shop_id=shop)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    production = load_json(Path(__file__).resolve().parents[1] / "config/pancake_td_sync.json")
    cfg["pancake"].update(production["pancake"])
    cfg["thai_duong"]["payment_sync"] = {"enabled": True, "post_create_enabled": False, "include_products": False}
    dump_json(settings.pancake_td_sync_config_path, cfg)
    order = {
        "id": "JCT101", "inserted_at_timestamp": 1_781_088_781, "payment_method": "cod",
        "total_price": 200000, "exchange_payment": 213500, "transfer_money": 0,
        "order_returned": {"order_to_returned": {"cod": 400000}},
        "money_to_collect": -13500, "cod": -13500,
        "note": "Giao buổi chiều",
        "items": [{"quantity": 1, "variation_info": {"sku": "JC-A-777-KEM-L", "retail_price": 200000}}],
    }
    td = RefundTestClient(product_rows=[{"id": 1, "sku": "THA356-JC-A-777-Kem-L"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), FakePancakeClient([order]), td)
    return service, td, order


@pytest.mark.parametrize(("due", "amount"), [(-13500, "135"), (-12525, "125.25"), (-70, "0.70")])
def test_jc_negative_exchange_keeps_signed_cod_and_notes_refund(tmp_path: Path, due: int, amount: str) -> None:
    service, td, order = _refund_case(tmp_path)
    order["money_to_collect"] = order["cod"] = due
    assert service.sync_once()["created"] == 1
    payload = td.create_calls[0]
    assert payload["cod"] == due / 100
    assert payload["codTransferred"] == 0
    assert payload["orderStatus"] == "SALE_CONFIRM"
    assert payload["note"] == (
        f"Hoàn khách {amount} THB (đơn đổi Pancake) | Pancake order JCT101 | Pancake ID: JCT101 | Ghi chú: Giao buổi chiều"
    )


@pytest.mark.parametrize(
    "case", ["zero", "positive", "missing", "ordinary", "refunded", "other_shop", "currency", "conflict", "paid_note"]
)
def test_no_unverified_refund_instruction(tmp_path: Path, case: str) -> None:
    service, td, order = _refund_case(tmp_path, shop=123 if case == "other_shop" else 407330767)
    if case == "zero":
        order["money_to_collect"] = 0
    elif case == "positive":
        order["cod"] = order["money_to_collect"] = 10000
    elif case == "missing":
        del order["money_to_collect"], order["cod"]
    elif case == "ordinary":
        del order["order_returned"], order["exchange_payment"]
    elif case == "refunded":
        order["is_refunded"] = True
    elif case == "currency":
        order["currency"] = "VND"
    elif case == "conflict":
        order["cod"] = 10000
    elif case == "paid_note":
        order["note"] = "Đã hoàn tiền cho khách"
    assert service.sync_once()["created"] == 1
    assert "Hoàn khách" not in td.create_calls[0]["note"]
    if case == "ordinary":
        assert td.create_calls[0]["cod"] == -135  # normal COD already follows money_to_collect
    else:
        assert td.create_calls[0]["cod"] >= 0


def _confirmed_refund_case(tmp_path: Path):
    service, td, order = _refund_case(tmp_path)
    order["note_print"] = "TEST_20260601_1"
    row = {
        "id": "td_test", "orderUID": order["note_print"], "pancakeOrderId": order["id"],
        "orderStatus": "SALE_CONFIRM", "paymentType": "COD", "cod": 0, "codTransferred": 0,
        "note": "Ghi chú của sale", "products": [{"sku": "THA356-JC-A-777-Kem-L", "quantity": 1}],
    }
    td.lookup_rows_by_reference[order["id"]] = [row]
    return service, td, order, row


@pytest.mark.parametrize("denied", [False, True])
def test_confirmed_exchange_only_corrects_linked_zero_cod_once(tmp_path: Path, denied: bool) -> None:
    service, td, order, row = _confirmed_refund_case(tmp_path)
    cfg = load_json(service.settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["payment_sync"]["include_products"] = True
    dump_json(service.settings.pancake_td_sync_config_path, cfg)
    if denied:
        td.field_update_error = RuntimeError("You do not have permission to update order")
    with patch.object(td, "update_order_fields_for_sync", wraps=td.update_order_fields_for_sync) as update:
        result = service.sync_once()
        service.sync_once()
        assert update.call_count == 1
        assert update.call_args.kwargs["order_id"] == "td_test"
        assert update.call_args.kwargs["payload"] == {
            "cod": -135, "note": "Hoàn khách 135 THB (đơn đổi Pancake) | Ghi chú của sale",
            "products": row["products"],
        }
    assert result["payment_synced"] == int(not denied)
    assert row["cod"] == (0 if denied else -135)
    assert row["orderStatus"] == "SALE_CONFIRM" and not td.status_update_calls and not td.create_calls


@pytest.mark.parametrize("change", [
    {"cod": -135}, {"cod": -130}, {"cod": 25}, {"cod": None}, {"codTransferred": 10},
    {"paymentType": "TRANSFER"}, {"isLocked": True}, {"canEdit": False}, {"trackingCode": "sent"},
    {"orderUID": "OTHER"}, {"pancakeOrderId": "OTHER", "note": "JCT101"}, {"orderStatus": "CANCEL"},
    {"note": "Đã hoàn tiền cho khách"},
])
def test_confirmed_exchange_respects_manual_edits_and_locks(tmp_path: Path, change: dict) -> None:
    service, td, order, row = _confirmed_refund_case(tmp_path)
    row.update(change)
    service.sync_once()
    assert not td.field_update_calls and not td.status_update_calls and not td.create_calls


@pytest.mark.parametrize("change", [
    {"note_print": ""}, {"print_note": "OTHER"}, {"transfer_money": 100}, {"transfer_money": None},
    {"money_to_collect": None}, {"cod": 0}, {"is_refunded": True}, {"currency": "VND"},
])
def test_confirmed_exchange_requires_verified_source(tmp_path: Path, change: dict) -> None:
    service, td, order, row = _confirmed_refund_case(tmp_path)
    order.update(change)
    service.sync_once()
    assert row["cod"] == 0 and not td.field_update_calls and not td.status_update_calls and not td.create_calls


def test_jc_exchange_repairs_zero_cod_even_with_existing_note(tmp_path: Path) -> None:
    service, td, order = _refund_case(tmp_path)
    order["cod"] = 0
    row = {
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": "DRAFT",
        "paymentType": "COD", "cod": 0, "codTransferred": 0,
        "note": "Hoàn khách 135 THB (đơn đổi Pancake) | Ghi chú của sale",
    }
    td.lookup_rows_by_reference[order["id"]] = [row]
    service.sync_once()
    assert len(td.field_update_calls) == 1
    assert td.field_update_calls[0]["payload"] == {"paymentType": "COD", "cod": -135, "codTransferred": 0}
    assert row["cod"] == -135
    service.sync_once()
    assert len(td.field_update_calls) == 1
    assert not td.status_update_calls and not td.create_calls


@pytest.mark.parametrize("locked", [True, False])
def test_exchange_refund_detects_server_replacing_negative_cod_with_zero(tmp_path: Path, locked: bool) -> None:
    service, td, order = _refund_case(tmp_path)
    cfg = load_json(service.settings.pancake_td_sync_config_path)
    cfg["thai_duong"]["payment_sync"]["post_create_enabled"] = True
    dump_json(service.settings.pancake_td_sync_config_path, cfg)
    td.clamp_cod = True
    td.lookup_miss_counts[order["id"]] = 1
    td.lookup_rows_by_reference[order["id"]] = [{
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": "SALE_CONFIRM" if locked else "DRAFT",
        "paymentType": "COD", "cod": 0, "codTransferred": 0, "note": "",
    }]
    report = service.sync_once()
    assert report["created"] == 1
    assert report["payment_failed"] == 1 and not report["payment_synced"]
    assert any("COD -135 THB" in error for error in report["errors"])
    assert len(td.field_update_calls) == (0 if locked else 1)
    assert [call["payload"]["orderStatus"] for call in td.status_update_calls] == ["SALE_CONFIRM"]
    retry = service.sync_once()
    assert not retry["payment_failed"] and not retry["created"]
    assert len(td.status_update_calls) == len(td.create_calls) == 1


def test_jc_exchange_refund_note_tracks_changes_without_touching_sale_notes(tmp_path: Path) -> None:
    service, td, order = _refund_case(tmp_path)
    row = {
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": "DRAFT",
        "paymentType": "COD", "cod": 0, "codTransferred": 0, "note": "Ghi chú của sale | Giữ nguyên",
    }
    td.lookup_rows_by_reference[order["id"]] = [row]
    original = row["note"]
    del order["money_to_collect"]
    for due, expected in [(-13500, "135"), (-9950, "99.50"), (0, "")]:
        order["cod"] = due
        service.sync_once()
        prefix = f"Hoàn khách {expected} THB (đơn đổi Pancake) | " if expected else ""
        assert td.field_update_calls[-1]["payload"] == {
            "paymentType": "COD", "cod": due / 100, "codTransferred": 0, "note": prefix + original,
        }
        assert row["cod"] == due / 100 and row["note"] == prefix + original
        service.sync_once()
    assert len(td.field_update_calls) == 3
    assert not td.status_update_calls and not td.create_calls


@pytest.mark.parametrize("case", ["locked", "ambiguous", "already_noted", "unknown_note", "settled"])
def test_exchange_refund_does_not_blindly_overwrite_a_remote_order(tmp_path: Path, case: str) -> None:
    service, td, order = _refund_case(tmp_path)
    row = {
        "id": "td_test", "pancakeOrderId": order["id"], "orderStatus": "DRAFT",
        "paymentType": "COD", "cod": 0, "codTransferred": 0, "note": "Ghi chú của sale",
    }
    rows = [row]
    if case == "locked":
        row["orderStatus"] = "SALE_CONFIRM"
    elif case == "ambiguous":
        rows.append(dict(row, id="td_other"))
    elif case == "already_noted":
        row["cod"] = -135
        row["note"] = "Hoàn khách 135 THB (đơn đổi Pancake) | Ghi chú của sale"
    elif case == "settled":
        row["note"] = "Đã hoàn tiền cho khách"
    elif case == "unknown_note":
        del row["note"]
    td.lookup_rows_by_reference[order["id"]] = rows
    service.sync_once()
    assert not td.field_update_calls and not td.status_update_calls and not td.create_calls


def test_sync_exchange_order_uses_remaining_cod_from_pancake(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "270229035762216",
                "custom_id": "JCT382",
                "inserted_at_timestamp": 1_781_088_781,
                "payment_method": "cod",
                "payment_from_customers_exchange_order": 530000,
                "cod": 122000,
                "exchanged_returned_order_ids": [90085089709494],
                "order_returned": {
                    "order_to_returned": {
                        "custom_id": "JCT334",
                        "cod": 530000,
                    }
                },
                "total_price": 652000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-V-238-TRANG-S",
                            "color": "trắng",
                            "retail_price": 640000,
                            "name": "Lily of the Valley Dress JCV238",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {
                "id": 1,
                "sku": "JCV238WHITES",
                "color": "trắng",
                "name": "Lily of the Valley Dress JCV238",
            }
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "COD"
    assert payload["cod"] == 1220
    assert payload["codTransferred"] == 0


def test_sync_paid_exchange_with_zero_transfer_uses_cod_amount_due(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_exchange_paid_zero_transfer",
                "custom_id": "JCT740",
                "inserted_at_timestamp": 1_791_000_000,
                "payment_method": "online_card",
                "payment_status": "paid",
                "charged_by_card": 250000,
                "payment_from_customers_exchange_order": 250000,
                "transfer_money": 0,
                "cod": 0,
                "exchanged_returned_order_ids": [90085142459895],
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-250-DEN-L",
                            "color": "đen",
                            "retail_price": 250000,
                            "name": "Falling Cloud JC-A250",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {
                "id": 1,
                "sku": "JCA250BLACKL",
                "color": "đen",
                "name": "Falling Cloud JC-A250",
            }
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "COD"
    assert payload["cod"] == 0
    assert payload["codTransferred"] == 0


def test_sync_exchange_order_computes_remaining_cod_when_missing(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_exchange_compute",
                "custom_id": "JCTEX02",
                "inserted_at_timestamp": 1_781_088_782,
                "payment_method": "cod",
                "payment_from_customers_exchange_order": 530000,
                "exchanged_returned_order_ids": [90085089709494],
                "total_price": 652000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-V-238-TRANG-S",
                            "color": "trắng",
                            "retail_price": 640000,
                            "name": "Lily of the Valley Dress JCV238",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {
                "id": 1,
                "sku": "JCV238WHITES",
                "color": "trắng",
                "name": "Lily of the Valley Dress JCV238",
            }
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "COD"
    assert payload["cod"] == 1220
    assert payload["codTransferred"] == 0


def test_sync_transfer_amount_without_method_text_still_marks_transfer(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_transfer_signal",
                "custom_id": "JCTX02",
                "inserted_at_timestamp": 1_714_000_110,
                "payment_method": None,
                "transfer_money": 340000,
                "total_price": 340000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 340000, "name": "A"},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["paymentType"] == "TRANSFER"
    assert payload["cod"] == 3400
    assert payload["codTransferred"] == 3400


def test_sync_local_and_remote_idempotency(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    orders = [
        {
            "id": "pc_1",
            "custom_id": "JCT001",
            "inserted_at_timestamp": 1_714_000_001,
            "payment_method": "cod",
            "total_price": 100000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
        },
        {
            "id": "pc_2",
            "custom_id": "JCT002",
            "inserted_at_timestamp": 1_714_000_002,
            "payment_method": "cod",
            "total_price": 100000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "pc_2": [{"orderUID": "THA356_20260601_2", "pancakeOrderId": "pc_2"}],
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()

    assert first["created"] == 1
    assert first["skipped_remote_duplicate"] == 1
    assert second["created"] == 0
    assert second["skipped_local_duplicate"] >= 2
    assert len(thai_duong.create_calls) == 1


def test_sync_remote_duplicate_does_not_skip_same_display_code_from_other_shop(tmp_path: Path) -> None:
    settings = _dummy_settings(
        tmp_path,
        profile_name="ads2",
        storage_root=tmp_path / "storage" / "ads2",
        state_root=tmp_path / "state" / "ads2",
        logs_root=tmp_path / "logs" / "ads2",
        pancake_td_sync_state_path="storage/ads2/pancake_td_sync/state.json",
    )
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_ads2_429",
                "custom_id": "JCT429",
                "inserted_at_timestamp": 1_714_000_004,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCT429": [
                {
                    "orderUID": "THA356_20260702_1",
                    "pancakeOrderId": "pc_main_429",
                    "note": "Pancake order JCT429",
                }
            ],
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert report["skipped_remote_duplicate"] == 0
    assert thai_duong.lookup_calls[:2] == ["pc_ads2_429", "JCT429"]
    assert thai_duong.create_calls[0]["pancakeOrderId"] == "pc_ads2_429"
    assert thai_duong.create_calls[0]["note"] == "Pancake ads2 order JCT429 | Pancake ID: pc_ads2_429"


def test_sync_retry_create_succeeds_on_third_attempt(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_retry",
                "custom_id": "JCT004",
                "inserted_at_timestamp": 1_714_000_004,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        fail_create_attempts=2,
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert len(thai_duong.create_calls) == 3


def test_sync_updates_cursor_and_state(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_1",
                "custom_id": "JCT001",
                "inserted_at_timestamp": 1_714_000_005,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)

    assert report["cursor_to"] >= 1_714_000_005
    assert state["cursor_ts"] >= 1_714_000_005
    assert "pc_1" in state["processed_order_ids"]


def test_sync_notify_false_when_no_activity(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient([])
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 0
    assert report["failed"] == 0
    assert report["notify"] is False


def test_sync_auth_error_sets_pause_and_stops_batch(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_auth_1",
                "custom_id": "JCT001",
                "inserted_at_timestamp": 1_714_000_010,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
            },
            {
                "id": "pc_auth_2",
                "custom_id": "JCT002",
                "inserted_at_timestamp": 1_714_000_011,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
            },
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_error=RuntimeError("API Thai Duong loi (401): Unauthorized"),
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)

    assert report["failed"] == 1
    assert report["created"] == 0
    assert report["considered"] == 1
    assert "auth_pause_until_ts" in report
    assert state.get("td_auth_pause_until_ts", 0) > 0
    assert thai_duong.create_calls == []


def test_sync_pause_window_skips_fetch(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    future_pause = int(datetime.now(timezone.utc).timestamp()) + 1200
    dump_json(
        settings.pancake_td_sync_state_file,
        {"cursor_ts": 0, "processed_order_ids": {}, "td_auth_pause_until_ts": future_pause},
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_1",
                "custom_id": "JCT001",
                "inserted_at_timestamp": 1_714_000_001,
                "payment_method": "cod",
                "total_price": 100000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["notify"] is False
    assert report.get("paused_until_ts", 0) == future_pause
    assert report["fetched"] == 0
    assert pancake.calls == []


def test_sync_pancake_fetch_error_backoff_and_cooldown(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(
        settings,
        poll={
            "cursor_overlap_seconds": 120,
            "state_retention_days": 60,
            "max_lookback_hours": 0,
            "today_only_local": False,
            "auth_error_pause_minutes": 20,
            "failed_order_retry_minutes": 5,
            "pancake_fetch_error_pause_seconds": 60,
        },
        notify={
            "notify_on_created": True,
            "notify_on_error": True,
            "notify_on_empty_poll": False,
            "max_error_lines": 10,
            "pancake_fetch_error_notify_cooldown_minutes": 15,
        },
    )
    pancake = FakePancakeClient([], fetch_error=RuntimeError('Pancake API lỗi (500): "Server internal error"'))
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)

    assert first["failed"] == 1
    assert first["notify"] is True
    assert len(first["errors"]) == 1
    assert state.get("pancake_fetch_pause_until_ts", 0) > 0
    assert len(pancake.calls) == 1

    second = service.sync_once()
    assert second["notify"] is False
    assert second["failed"] == 0
    assert second.get("pause_reason") == "pancake_fetch_error_backoff"
    assert len(pancake.calls) == 1

    state = load_json(settings.pancake_td_sync_state_file)
    state["pancake_fetch_pause_until_ts"] = 0
    dump_json(settings.pancake_td_sync_state_file, state)
    third = service.sync_once()

    assert third["failed"] == 1
    assert third["notify"] is False
    assert third["skipped_repeated_error"] == 1
    assert len(third["errors"]) == 0
    assert len(pancake.calls) == 2

    state = load_json(settings.pancake_td_sync_state_file)
    state["pancake_fetch_pause_until_ts"] = 0
    if isinstance(state.get("last_pancake_fetch_error"), dict):
        state["last_pancake_fetch_error"]["notified_at"] = "2020-01-01T00:00:00+00:00"
    dump_json(settings.pancake_td_sync_state_file, state)
    fourth = service.sync_once()

    assert fourth["failed"] == 1
    assert fourth["notify"] is True
    assert len(fourth["errors"]) == 1
    assert len(pancake.calls) == 3


def test_sync_sku_mapping_handles_kem_nude_variant(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_kemnude",
                "custom_id": "JCT341",
                "inserted_at_timestamp": 1_714_000_200,
                "payment_method": "cod",
                "total_price": 780000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JCV237-KEM NUDE-L",
                            "retail_price": 780000,
                            "name": "Selene's Light Dress JCV237",
                            "fields": [
                                {"name": "Màu", "value": "Kem Nude", "keyValue": "KEM NUDE"},
                                {"name": "Size", "value": "L", "keyValue": "L"},
                            ],
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "THA356-JC-V-237-NUDE-L", "color": "", "name": "JCV237"}],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-V-237-NUDE-L"


def test_sync_sku_mapping_handles_kem_ao_kem_tone_alias(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_kem_tone",
                "custom_id": "JCT342",
                "inserted_at_timestamp": 1_714_000_250,
                "payment_method": "cod",
                "total_price": 340000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-244-KEM: AO KEM-M",
                            "color": "Kem: Áo Kem",
                            "retail_price": 340000,
                            "name": "Ao kem",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "THA356-JC-A-244-Trắng-M", "color": "trắng", "name": "A244"}],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-A-244-Trắng-M"


def test_sync_sku_mapping_handles_be_ao_ren_to_kem_variant(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "be": "kem",
            "beige": "kem",
            "kem": "trắng",
            "cream": "trắng",
            "trang": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jca250",
                "custom_id": "JCT346",
                "inserted_at_timestamp": 1_714_000_400,
                "payment_method": "cod",
                "total_price": 190000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-250-BE: AO REN MAU BE-S",
                            "color": "Be: Áo ren màu be",
                            "retail_price": 190000,
                            "name": "Falling Cloud JCA250",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-250-Kem-S", "color": None, "name": "Falling Cloud JCA250"},
            {"id": 2, "sku": "THA356-JC-A-250-Kem-M", "color": None, "name": "Falling Cloud JCA250"},
        ],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-A-250-Kem-S"


def test_sync_sku_mapping_selects_distinct_colors_for_jct383(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "be": "kem",
            "kem": "trắng",
            "trang": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "180157110313921",
                "custom_id": "JCT383",
                "inserted_at_timestamp": 1_781_094_546,
                "transfer_money": 690000,
                "total_price": 690000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-253-BE: AO BE-L",
                            "color": "Be: Áo be",
                            "retail_price": 190000,
                            "name": "Oreo Latte Tanktop JCA253",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-250-BE: AO REN MAU BE-L",
                            "color": "Áo Kem",
                            "retail_price": 250000,
                            "name": "Falling Cloud JCA250",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-250-AO DEN-L",
                            "color": "Áo Đen",
                            "retail_price": 250000,
                            "name": "Falling Cloud JCA250",
                        },
                    },
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-250-Cam-L", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 2, "sku": "THA356-JC-A-250-Đen-L", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 3, "sku": "THA356-JC-A-250-Kem-L", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 4, "sku": "THA356-JC-A-253-Áo_be-L", "color": "", "name": "Oreo Latte Tanktop JCA253"},
            {"id": 5, "sku": "THA356-JC-A-253-Áo_đen-L", "color": "", "name": "Oreo Latte Tanktop JCA253"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert [item["sku"] for item in thai_duong.create_calls[0]["products"]] == [
        "THA356-JC-A-253-Áo_be-L",
        "THA356-JC-A-250-Kem-L",
        "THA356-JC-A-250-Đen-L",
    ]


def test_sync_sku_mapping_handles_jca250_cam_dao_as_cam(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "cam đào": "cam",
            "kem": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "10862084881",
                "custom_id": "JCT388",
                "inserted_at_timestamp": 1_781_342_087,
                "payment_method": "cod",
                "total_price": 250000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-250-AO CAM DAO-M",
                            "color": "Áo Cam Đào",
                            "retail_price": 250000,
                            "name": "Falling Cloud JCA250",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-250-Cam-S", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 2, "sku": "THA356-JC-A-250-Cam-M", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 3, "sku": "THA356-JC-A-250-Cam-L", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 4, "sku": "THA356-JC-A-250-Đen-M", "color": "", "name": "Falling Cloud JCA250"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert thai_duong.create_calls[0]["products"][0]["sku"] == "THA356-JC-A-250-Cam-M"


def test_sync_sku_mapping_keeps_jca248_be_and_cam_dao_distinct(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "be": "kem",
            "cam đào": "cam",
            "kem": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "jct388-jca248",
                "custom_id": "JCT388A",
                "inserted_at_timestamp": 1_781_342_087,
                "payment_method": "cod",
                "total_price": 440000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-248-BE: AO BE-M",
                            "color": "Áo Kem",
                            "retail_price": 220000,
                            "name": "Falling Cloud Set JCA248",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-248-AO CAM DAO-M",
                            "color": "Áo Cam Đào",
                            "retail_price": 220000,
                            "name": "Falling Cloud Set JCA248",
                        },
                    },
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-248-Áo_be-M", "color": "", "name": "Falling Cloud Set JCA248"},
            {"id": 2, "sku": "THA356-JC-A-248-Cam_Đào-M", "color": "", "name": "Falling Cloud Set JCA248"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert [item["sku"] for item in thai_duong.create_calls[0]["products"]] == [
        "THA356-JC-A-248-Áo_be-M",
        "THA356-JC-A-248-Cam_Đào-M",
    ]


def test_sync_sku_mapping_handles_vxv002_xanh_la_as_green(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "xanh lá": "green",
            "xanh la": "green",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "ads2_order_126",
                "custom_id": "126",
                "inserted_at_timestamp": 1_781_342_088,
                "payment_method": "cod",
                "total_price": 390000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV002-XANH LA-XL",
                            "color": "Xanh lá",
                            "retail_price": 390000,
                            "name": "VXV002",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-VXV002-Green-L", "color": "", "name": "VXV002"},
            {"id": 2, "sku": "THA356-VXV002-Green-XL", "color": "", "name": "VXV002"},
            {"id": 3, "sku": "THA356-VXV002-Blue-XL", "color": "", "name": "VXV002"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert thai_duong.create_calls[0]["products"][0]["sku"] == "THA356-VXV002-Green-XL"


def test_sync_sku_mapping_handles_vxv010_tim_as_purple(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "tím": "purple",
            "tim": "purple",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "ads2_order_126",
                "custom_id": "126",
                "inserted_at_timestamp": 1_781_342_088,
                "payment_method": "cod",
                "total_price": 114900,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV010-TIM-XL",
                            "color": "Tím",
                            "retail_price": 114900,
                            "name": "Velour Contrast",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-VXV010-White-XL", "color": "", "name": "VXV010"},
            {"id": 2, "sku": "THA356-VXV010-Purple-M", "color": "", "name": "VXV010"},
            {"id": 3, "sku": "THA356-VXV010-Purple-XL", "color": "", "name": "VXV010"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert thai_duong.create_calls[0]["products"][0]["sku"] == "THA356-VXV010-Purple-XL"


def test_sync_sku_mapping_handles_vxv006_tim_pastel_as_purple(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "tím": "purple",
            "tim": "purple",
            "tím pastel": "purple",
            "tim pastel": "purple",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "ads2_order_130",
                "custom_id": "130",
                "inserted_at_timestamp": 1_783_926_656,
                "payment_method": "cod",
                "total_price": 129900,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV006-TIM PASTEL-M",
                            "color": "Tím Pastel",
                            "retail_price": 129900,
                            "name": "VXV006",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-VXV006-White-M", "color": "", "name": "VXV006"},
            {"id": 2, "sku": "THA356-VXV006-Purple-L", "color": "", "name": "VXV006"},
            {"id": 3, "sku": "THA356-VXV006-Purple-M", "color": "", "name": "VXV006"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert thai_duong.create_calls[0]["products"][0]["sku"] == "THA356-VXV006-Purple-M"


def test_sync_sku_mapping_handles_vayxa_vxv_color_table(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(settings.pancake_td_color_alias_config_path, {})
    pancake = FakePancakeClient(
        [
            {
                "id": "ads2_vxv_color_table",
                "custom_id": "131",
                "inserted_at_timestamp": 1_783_926_700,
                "payment_method": "cod",
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV001-DEN-M",
                            "color": "Đen",
                            "retail_price": 100000,
                            "name": "VXV001",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV002-XANH MINT-L",
                            "color": "Xanh mint",
                            "retail_price": 100000,
                            "name": "VXV002",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV003-XANH LA-XL",
                            "color": "Xanh lá",
                            "retail_price": 100000,
                            "name": "VXV003",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV004-KEM-S",
                            "color": "Kem",
                            "retail_price": 100000,
                            "name": "VXV004",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV005-TRANG-M",
                            "color": "Trắng",
                            "retail_price": 100000,
                            "name": "VXV005",
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "VXV006-DO-L",
                            "color": "Đỏ",
                            "retail_price": 100000,
                            "name": "VXV006",
                        },
                    },
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-VXV001-White-M", "color": "", "name": "VXV001"},
            {"id": 2, "sku": "THA356-VXV001-Black-M", "color": "", "name": "VXV001"},
            {"id": 3, "sku": "THA356-VXV002-Green-L", "color": "", "name": "VXV002"},
            {"id": 4, "sku": "THA356-VXV002-Blue-L", "color": "", "name": "VXV002"},
            {"id": 5, "sku": "THA356-VXV003-Blue-XL", "color": "", "name": "VXV003"},
            {"id": 6, "sku": "THA356-VXV003-Green-XL", "color": "", "name": "VXV003"},
            {"id": 7, "sku": "THA356-VXV004-Purple-S", "color": "", "name": "VXV004"},
            {"id": 8, "sku": "THA356-VXV004-White-S", "color": "", "name": "VXV004"},
            {"id": 9, "sku": "THA356-VXV005-Black-M", "color": "", "name": "VXV005"},
            {"id": 10, "sku": "THA356-VXV005-White-M", "color": "", "name": "VXV005"},
            {"id": 11, "sku": "THA356-VXV006-Black-L", "color": "", "name": "VXV006"},
            {"id": 12, "sku": "THA356-VXV006-Red-L", "color": "", "name": "VXV006"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert [item["sku"] for item in thai_duong.create_calls[0]["products"]] == [
        "THA356-VXV001-Black-M",
        "THA356-VXV002-Blue-L",
        "THA356-VXV003-Green-XL",
        "THA356-VXV004-White-S",
        "THA356-VXV005-White-M",
        "THA356-VXV006-Red-L",
    ]


def test_sync_sku_mapping_handles_nude_beige_to_hong_variant(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "nude beige": "hồng",
            "hong": "hồng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jcv239",
                "custom_id": "JCT310",
                "inserted_at_timestamp": 1_714_000_450,
                "payment_method": "cod",
                "total_price": 520000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-V-239-NUDE BEIGE-M",
                            "retail_price": 520000,
                            "name": "Artemis Cape Dress JCV239",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-V-239-Hồng-S", "color": "", "name": "Artemis Cape Dress JCV239"},
            {"id": 2, "sku": "THA356-JC-V-239-Hồng-M", "color": "", "name": "Artemis Cape Dress JCV239"},
            {"id": 3, "sku": "THA356-JC-V-239-Hồng-L", "color": "", "name": "Artemis Cape Dress JCV239"},
        ],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-V-239-Hồng-M"


def test_sync_sku_mapping_handles_compound_sku_for_jca250_be_to_kem(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "be": "kem",
            "beige": "kem",
            "kem": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jca250_compound",
                "custom_id": "JCT350",
                "inserted_at_timestamp": 1_714_000_451,
                "payment_method": "cod",
                "total_price": 520000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JCV250-BE: AO REN MAU BE-MJC-A-250-BE: AO REN MAU BE-M",
                            "color": "Be: Áo ren màu be",
                            "retail_price": 520000,
                            "name": "Ao ren JCA250",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-A-250-Kem-M", "color": "", "name": "Falling Cloud JCA250"},
            {"id": 2, "sku": "THA356-JC-A-250-Kem-S", "color": "", "name": "Falling Cloud JCA250"},
        ],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-A-250-Kem-M"


def test_sync_sku_mapping_handles_embedded_kem_token_in_sku(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_color_alias_config_path,
        {
            "kem": "trắng",
            "white": "trắng",
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jcq221",
                "custom_id": "JCTX221",
                "inserted_at_timestamp": 1_714_000_452,
                "payment_method": "cod",
                "total_price": 385000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-Q-221KEMM",
                            "color": "Kem",
                            "retail_price": 385000,
                            "name": "Luminous Ease Trousers JCQ221",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-Q-221-White-M", "color": "", "name": "Luminous Ease Trousers JCQ221"},
        ],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-Q-221-White-M"


def test_sync_prefers_white_variant_over_black_for_kem_source(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jcq221_l",
                "custom_id": "JCTX221L",
                "inserted_at_timestamp": 1_714_000_453,
                "payment_method": "cod",
                "total_price": 385000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-Q-221-KEM-L",
                            "color": "Kem",
                            "retail_price": 385000,
                            "name": "Luminous Ease Trousers JCQ221",
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "THA356-JC-Q-221-Black-L", "color": "", "name": "Luminous Ease Trousers JCQ221"},
            {"id": 2, "sku": "THA356-JC-Q-221-White-L", "color": "", "name": "Luminous Ease Trousers JCQ221"},
        ],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-Q-221-White-L"


def test_sync_retries_mapping_after_product_cache_refresh(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_jca246",
                "custom_id": "JCT353",
                "inserted_at_timestamp": 1_714_000_453,
                "payment_method": "cod",
                "total_price": 530000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "JC-A-246-KEM: AO KEM-L",
                            "color": "Kem: Áo Kem",
                            "retail_price": 530000,
                            "name": "Venus Sway JCA246",
                        },
                    }
                ],
            }
        ]
    )

    class RefreshOnSecondFetchThaiDuongClient(FakeThaiDuongClient):
        def __init__(self) -> None:
            super().__init__(product_rows=[])
            self.fetch_count = 0

        def fetch_products_for_sync(self, endpoint_cfg: dict) -> list[dict]:  # noqa: ARG002
            self.fetch_count += 1
            if self.fetch_count == 1:
                return [{"id": 1, "sku": "THA356-JC-A-999-White-M", "color": "", "name": "Dummy"}]
            return [{"id": 2, "sku": "THA356-JC-A-246-Kem-L", "color": "", "name": "Venus Sway JCA246"}]

    thai_duong = RefreshOnSecondFetchThaiDuongClient()
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["created"] == 1
    assert report["failed"] == 0
    assert thai_duong.fetch_count == 2
    payload = thai_duong.create_calls[0]
    assert payload["products"][0]["sku"] == "THA356-JC-A-246-Kem-L"


def test_sync_unmapped_error_not_spam_until_order_changes(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_unmapped_1",
                "custom_id": "JCTX99",
                "inserted_at_timestamp": 1_714_000_300,
                "updated_at": "2026-05-23T08:00:00",
                "payment_method": "cod",
                "total_price": 340000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "MISS-01", "retail_price": 340000, "name": "Missing SKU"},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()

    assert first["failed"] == 1
    assert first["notify"] is True
    assert second["failed"] == 0
    assert second["skipped_repeated_error"] == 1
    assert second["notify"] is False

    pancake.orders[0]["updated_at"] = "2026-05-23T08:05:00"
    pancake.orders[0]["items"][0]["variation_info"]["sku"] = "SP-01"
    third = service.sync_once()

    assert third["created"] == 1


def test_sync_uses_detail_display_id_when_list_item_omits_sku(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["pancake"]["item_code_paths"] = [
        "variation_info.sku",
        "variation_info.display_id",
    ]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_detail_display_id",
                "custom_id": "JCTDETAILSKU",
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "name": "P1",
                            "retail_price": 100000,
                        },
                    }
                ],
            }
        ],
        details={
            "pc_detail_display_id": {
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "display_id": "SP-01",
                            "name": "P1",
                            "retail_price": 100000,
                            "fields": [
                                {"name": "Màu sắc", "value": "Kem"},
                                {"name": "SIZE", "value": "S"},
                            ],
                        },
                    }
                ]
            }
        },
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    hydrated = service._hydrate_pancake_order_for_sync(order=pancake.orders[0], cfg=cfg)
    mapped = service._map_order_items(hydrated, cfg, {})

    assert pancake.detail_calls == ["pc_detail_display_id"]
    assert mapped[0]["sku"] == "SP01"
    assert mapped[0]["quantity"] == 1


def test_resolve_payment_uses_pancake_amount_due_after_discount(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    cfg = load_json(settings.pancake_td_sync_config_path)
    cfg["pancake"]["total_amount_paths"] = [
        "money_to_collect",
        "total_price_after_sub_discount",
        "total_price",
    ]
    dump_json(settings.pancake_td_sync_config_path, cfg)
    order = {
        "id": "pc_discounted_1",
        "custom_id": "JC-DISCOUNT-1",
        "payment_method": "cod",
        "total_price": 370000,
        "total_price_after_sub_discount": 277500,
        "money_to_collect": 277500,
    }
    service = PancakeToThaiDuongSyncService(
        settings,
        logging.getLogger("test"),
        FakePancakeClient([]),
        FakeThaiDuongClient(),
    )

    payment = service._resolve_payment(order, cfg, mapped_items=[])

    assert payment == {
        "payment_type": "COD",
        "deposit_amount": 0.0,
        "cod_amount": 2775.0,
        "rule": "cod",
    }


def test_locked_thai_duong_order_skips_payment_update_without_error(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {"cursor_ts": 1_714_000_900, "processed_order_ids": {"pc_locked": "2026-08-12T02:00:00+00:00"}},
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_locked",
                "custom_id": "JCLOCKED",
                "inserted_at_timestamp": 1_714_000_900,
                "payment_method": "cod",
                "total_price": 370000,
                "money_to_collect": 277500,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem"}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCLOCKED": [
                {
                    "id": "td_locked",
                    "orderUID": "THA356_LOCKED",
                    "pancakeOrderId": "pc_locked",
                    "orderStatus": "REJECT",
                    "paymentType": "COD",
                    "cod": 3700,
                    "codTransferred": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["failed"] == 0
    assert report["errors"] == []
    assert report["payment_skipped"] == 1
    assert thai_duong.field_update_calls == []


def test_sync_failed_order_is_retried_after_window_without_resending_error(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(
        settings,
        poll={
            "cursor_overlap_seconds": 120,
            "state_retention_days": 60,
            "max_lookback_hours": 0,
            "today_only_local": False,
            "auth_error_pause_minutes": 20,
            "failed_order_retry_minutes": 1,
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_retry_window",
                "custom_id": "JCTX98",
                "inserted_at_timestamp": 1_714_000_350,
                "updated_at": "2026-05-23T08:00:00",
                "payment_method": "cod",
                "total_price": 340000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "MISS-02", "retail_price": 340000, "name": "Missing SKU"},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)
    state["failed_order_ids"]["pc_retry_window"]["at"] = "2020-01-01T00:00:00+00:00"
    dump_json(settings.pancake_td_sync_state_file, state)
    second = service.sync_once()

    assert first["failed"] == 1
    assert first["notify"] is True
    assert second["failed"] == 0
    assert second["skipped_repeated_error"] == 1
    assert second["notify"] is False


def test_sync_today_manual_ignores_pause_and_forces_day_start(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    future_pause = int(datetime.now(timezone.utc).timestamp()) + 1200
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_900_000_000,
            "processed_order_ids": {},
            "td_auth_pause_until_ts": future_pause,
            "pancake_fetch_pause_until_ts": future_pause,
        },
    )
    pancake = FakePancakeClient([])
    thai_duong = FakeThaiDuongClient(product_rows=[])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_today_manual()

    assert len(pancake.calls) == 1
    fetch_start_ts, fetch_end_ts = pancake.calls[0]
    expected_day_start = service._day_start_local_unix(datetime.fromtimestamp(fetch_end_ts, timezone.utc))
    assert fetch_start_ts == expected_day_start
    assert report["fetch_start_ts"] == expected_day_start


def test_sync_once_recovers_corrupt_state_file(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    settings.pancake_td_sync_state_file.parent.mkdir(parents=True, exist_ok=True)
    settings.pancake_td_sync_state_file.write_bytes(b"\x00" * 128)
    pancake = FakePancakeClient([])
    thai_duong = FakeThaiDuongClient(product_rows=[])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["ok"] is True
    assert report["fetched"] == 0
    assert load_json(settings.pancake_td_sync_state_file)["cursor_ts"] >= 0
    backups = list(settings.pancake_td_sync_state_file.parent.glob("state.corrupt-*.json.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"\x00" * 128


def test_sync_today_manual_keeps_duplicate_filters(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    orders = [
        {
            "id": "pc_manual_1",
            "custom_id": "JCTM001",
            "inserted_at_timestamp": 1_714_000_601,
            "payment_method": "cod",
            "total_price": 100000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
        },
        {
            "id": "pc_manual_2",
            "custom_id": "JCTM002",
            "inserted_at_timestamp": 1_714_000_602,
            "payment_method": "cod",
            "total_price": 100000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 100000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "pc_manual_2": [{"orderUID": "THA356_20260601_3", "pancakeOrderId": "pc_manual_2"}],
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_today_manual()
    second = service.sync_today_manual()

    assert first["created"] == 1
    assert first["skipped_remote_duplicate"] == 1
    assert second["created"] == 0
    assert second["skipped_local_duplicate"] >= 2


def test_sync_order_code_manual_filters_by_order_code(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    orders = [
        {
            "id": "pc_310",
            "custom_id": "JCT310",
            "inserted_at_timestamp": 1_714_000_710,
            "payment_method": "cod",
            "total_price": 120000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 120000}}],
        },
        {
            "id": "pc_311",
            "custom_id": "JCT311",
            "inserted_at_timestamp": 1_714_000_711,
            "payment_method": "cod",
            "total_price": 120000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 120000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_order_code_manual("jct310")

    assert report["created"] == 1
    assert report["failed"] == 0
    assert report["manual_order_code"] == "JCT310"
    assert report["fetched_matched"] == 1
    assert report["created_order_ids"] == ["pc_310"]


def test_sync_order_code_manual_returns_error_when_not_found(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    orders = [
        {
            "id": "pc_311",
            "custom_id": "JCT311",
            "inserted_at_timestamp": 1_714_000_711,
            "payment_method": "cod",
            "total_price": 120000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 120000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_order_code_manual("JCT310")

    assert report["created"] == 0
    assert report["failed"] == 1
    assert report["fetched_matched"] == 0
    assert any("Không tìm thấy đơn Pancake mã JCT310" in str(item) for item in report.get("errors", []))


def test_sync_order_code_manual_fetches_detail_when_list_is_stale(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    pancake = FakePancakeClient(
        [],
        details={
            "90085142459895": {
                "id": 90085142459895,
                "custom_id": "JCT687",
                "status": 0,
                "payment_method": "chuyen khoan",
                "transfer_money": 500000,
                "total_price": 500000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 250000,
                        },
                    },
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-02",
                            "color": "đen",
                            "retail_price": 250000,
                        },
                    },
                ],
            }
        },
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[
            {"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"},
            {"id": 2, "sku": "SP02", "color": "đen", "name": "P2"},
        ]
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_order_code_manual("90085142459895")

    assert report["fetched_matched"] == 1
    assert report["created"] == 1
    assert report["failed"] == 0
    assert report["created_order_ids"] == ["90085142459895"]
    assert pancake.detail_calls == ["90085142459895", "90085142459895"]


def test_sync_order_code_manual_retries_failed_order_without_suppressing_error(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    orders = [
        {
            "id": "pc_310",
            "custom_id": "JCT310",
            "inserted_at_timestamp": 1_714_000_710,
            "payment_method": "cod",
            "total_price": 120000,
            "items": [
                {"quantity": 1, "variation_info": {"sku": "MISS-01", "color": "kem", "retail_price": 120000}}
            ],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}])
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_order_code_manual("JCT310")
    second = service.sync_order_code_manual("JCT310")

    assert first["failed"] == 1
    assert first["skipped_repeated_error"] == 0
    assert second["failed"] == 1
    assert second["skipped_repeated_error"] == 0
    assert any("Map sản phẩm lỗi cho đơn JCT310" in str(item) for item in second.get("errors", []))


def test_sync_order_code_manual_backfills_note_and_sale_for_local_duplicate(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_print_note_sync(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_362": "2026-06-01T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    orders = [
        {
            "id": "pc_362",
            "custom_id": "JCT362",
            "inserted_at_timestamp": 1_714_000_900,
            "payment_method": "cod",
            "total_price": 190000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 190000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCT362": [
                {
                    "id": "td_362",
                    "orderUID": "THA356_20260531_4",
                    "pancakeOrderId": "pc_362",
                    "note": "Pancake order JCT362",
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_order_code_manual("JCT362")

    assert report["created"] == 0
    assert report["skipped_local_duplicate"] == 1
    assert report["sale_status_synced"] == 1
    assert report["print_note_synced"] == 1
    assert report["failed"] == 0
    assert len(thai_duong.status_update_calls) == 1
    assert thai_duong.status_update_calls[0]["order_id"] == "td_362"
    assert len(pancake.note_updates) == 1
    assert pancake.note_updates[0]["order_id"] == "pc_362"
    assert pancake.note_updates[0]["note_text"] == "THA356_20260531_4"


def test_sync_order_code_manual_reapplies_dropo_sale_flag_for_existing_order(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_dropo_existing": "2026-08-17T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_dropo_existing",
                "custom_id": "JC260817-190339",
                "inserted_at_timestamp": 1_714_000_900,
                "payment_method": "cod",
                "total_price": 470000,
                "note": "Morning Veil | Nguồn: Dropo landing",
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {
                            "sku": "SP-01",
                            "color": "kem",
                            "retail_price": 470000,
                        },
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "Morning Veil"}],
        lookup_rows_by_reference={
            "JC260817-190339": [
                {
                    "id": "td_dropo_existing",
                    "orderUID": "THA356_20260817_7",
                    "pancakeOrderId": "pc_dropo_existing",
                    "orderStatus": "DRAFT",
                    "isNeedSale": False,
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_order_code_manual("JC260817-190339")

    assert report["created"] == 0
    assert report["skipped_local_duplicate"] == 1
    assert report["sale_status_synced"] == 1
    assert thai_duong.status_update_calls[0]["payload"] == {
        "orderStatus": "DRAFT",
        "isNeedSale": True,
        "configFee": 1,
    }


def test_sync_local_duplicate_updates_thai_duong_payment_when_pos_changes_to_transfer(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_pay_1": "2026-08-12T02:00:00+00:00"},
            "processed_order_payment_fingerprints": {},
            "failed_order_ids": {},
        },
    )
    orders = [
        {
            "id": "pc_pay_1",
            "custom_id": "JCTPAY1",
            "inserted_at_timestamp": 1_714_000_900,
            "payment_method": "chuyen khoan",
            "transfer_money": 50000,
            "total_price": 190000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 190000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCTPAY1": [
                {
                    "id": "td_pay_1",
                    "orderUID": "THA356_20260601_5",
                    "pancakeOrderId": "pc_pay_1",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()

    assert first["created"] == 0
    assert first["skipped_local_duplicate"] == 1
    assert first["payment_synced"] == 1
    assert len(thai_duong.field_update_calls) == 1
    assert thai_duong.field_update_calls[0]["order_id"] == "td_pay_1"
    assert thai_duong.field_update_calls[0]["payload"] == {
        "paymentType": "TRANSFER",
        "codTransferred": 500,
        "cod": 1900,
    }
    assert second["payment_skipped"] == 1
    assert len(thai_duong.field_update_calls) == 1


def test_sync_existing_paid_web_order_clears_cod_and_deposit(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_paid_web_existing": "2026-08-12T02:00:00+00:00"},
            "processed_order_payment_fingerprints": {},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_paid_web_existing",
                "custom_id": "JC260928-120001",
                "inserted_at_timestamp": 1_714_000_901,
                "payment_method": "online_card",
                "payment_status": "paid",
                "charged_by_card": 500000,
                "cod": 0,
                "total_price": 500000,
                "note": "Nguồn: Dropo landing",
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem"}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JC260928-120001": [
                {
                    "id": "td_paid_web_existing",
                    "orderUID": "THA356_20260928_1",
                    "pancakeOrderId": "pc_paid_web_existing",
                    "paymentType": "COD",
                    "cod": 5000,
                    "codTransferred": 2500,
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["payment_synced"] == 1
    assert thai_duong.field_update_calls[0]["payload"] == {
        "paymentType": "TRANSFER",
        "codTransferred": 0,
        "cod": 0,
    }


def test_sync_existing_order_payment_does_not_update_when_remote_already_matches(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_pay_2": "2026-08-12T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    orders = [
        {
            "id": "pc_pay_2",
            "custom_id": "JCTPAY2",
            "inserted_at_timestamp": 1_714_000_900,
            "payment_method": "cod",
            "total_price": 190000,
            "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 190000}}],
        },
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCTPAY2": [
                {
                    "id": "td_pay_2",
                    "orderUID": "THA356_20260601_6",
                    "pancakeOrderId": "pc_pay_2",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)

    assert report["payment_synced"] == 0
    assert report["payment_skipped"] == 1
    assert thai_duong.field_update_calls == []
    assert "pc_pay_2" in state["processed_order_payment_fingerprints"]


def test_sync_payment_update_includes_existing_products_when_endpoint_validates_items(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_payment_product_payload(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_pay_products": "2026-08-12T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_pay_products",
                "custom_id": "JCTPAYPRODUCTS",
                "inserted_at_timestamp": 1_714_000_900,
                "payment_method": "chuyen khoan",
                "transfer_money": 50000,
                "total_price": 190000,
                "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem"}}],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        lookup_rows_by_reference={
            "JCTPAYPRODUCTS": [
                {
                    "id": "td_pay_products",
                    "orderUID": "THA356_20260801_3",
                    "pancakeOrderId": "pc_pay_products",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        }
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["payment_synced"] == 1
    assert thai_duong.field_update_calls[0]["payload"] == {
        "paymentType": "TRANSFER",
        "codTransferred": 500,
        "cod": 1900,
        "products": [{"sku": "SP01", "quantity": 1}],
    }


def test_sync_payment_error_is_not_reported_again_for_same_order(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_payment_product_payload(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_pay_error": "2026-08-12T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    order = {
        "id": "pc_pay_error",
        "custom_id": "JCTPAYERROR",
        "inserted_at_timestamp": 1_714_000_900,
        "payment_method": "chuyen khoan",
        "transfer_money": 50000,
        "total_price": 190000,
        "items": [{"quantity": 1, "variation_info": {"sku": "SP-01", "color": "kem"}}],
    }
    pancake = FakePancakeClient([order])
    thai_duong = FakeThaiDuongClient(
        field_update_error=RuntimeError("Not found products with sku in order or not active"),
        lookup_rows_by_reference={
            "JCTPAYERROR": [
                {
                    "id": "td_pay_error",
                    "orderUID": "THA356_20260801_4",
                    "pancakeOrderId": "pc_pay_error",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()

    assert first["payment_failed"] == 1
    assert first["notify"] is True
    assert second["payment_failed"] == 0
    assert second["skipped_repeated_error"] == 1
    assert second["notify"] is False


def test_sync_product_errors_with_different_text_are_not_reported_again(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    service = PancakeToThaiDuongSyncService(
        settings,
        logging.getLogger("test"),
        FakePancakeClient([]),
        FakeThaiDuongClient(),
    )
    content_errors: dict[str, Any] = {}
    first = {"products_failed": 0, "skipped_repeated_error": 0, "errors": []}
    second = {"products_failed": 0, "skipped_repeated_error": 0, "errors": []}

    service._record_product_sync_error(
        order_id="pc_product_alert",
        error="Cập nhật sản phẩm lỗi: ConnectionResetError",
        content_error_store=content_errors,
        summary=first,
    )
    service._record_product_sync_error(
        order_id="pc_product_alert",
        error="Cập nhật sản phẩm lỗi: You do not have permission to update order",
        content_error_store=content_errors,
        summary=second,
    )

    assert first["products_failed"] == 1
    assert first["errors"]
    assert second["products_failed"] == 0
    assert second["errors"] == []
    assert second["skipped_repeated_error"] == 1


def test_sync_existing_order_updates_products_when_pancake_items_change(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_order_content_sync(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_products_1": "2026-08-12T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    orders = [
        {
            "id": "pc_products_1",
            "custom_id": "JCTPRODUCTS1",
            "inserted_at_timestamp": 1_714_000_900,
            "payment_method": "cod",
            "total_price": 190000,
            "items": [
                {
                    "quantity": 2,
                    "variation_info": {
                        "sku": "SP-01",
                        "color": "kem",
                        "retail_price": 95000,
                    },
                }
            ],
        }
    ]
    pancake = FakePancakeClient(orders)
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCTPRODUCTS1": [
                {
                    "id": "td_products_1",
                    "orderUID": "THA356_20260801_1",
                    "pancakeOrderId": "pc_products_1",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                    "products": [{"sku": "OLD-SKU", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    first = service.sync_once()
    second = service.sync_once()
    state = load_json(settings.pancake_td_sync_state_file)

    assert first["created"] == 0
    assert first["products_synced"] == 1
    assert thai_duong.field_update_calls[0]["order_id"] == "td_products_1"
    assert thai_duong.field_update_calls[0]["payload"] == {
        "products": [{"sku": "SP01", "quantity": 2}]
    }
    assert second["products_skipped"] == 1
    assert len(thai_duong.field_update_calls) == 1
    assert "pc_products_1" in state["processed_order_content_fingerprints"]


def test_sync_existing_order_skips_product_update_when_items_match(tmp_path: Path) -> None:
    settings = _dummy_settings(tmp_path)
    _write_basic_sync_config(settings)
    _enable_order_content_sync(settings)
    dump_json(
        settings.pancake_td_sync_state_file,
        {
            "cursor_ts": 1_714_000_900,
            "processed_order_ids": {"pc_products_2": "2026-08-12T02:00:00+00:00"},
            "failed_order_ids": {},
        },
    )
    pancake = FakePancakeClient(
        [
            {
                "id": "pc_products_2",
                "custom_id": "JCTPRODUCTS2",
                "inserted_at_timestamp": 1_714_000_900,
                "payment_method": "cod",
                "total_price": 190000,
                "items": [
                    {
                        "quantity": 1,
                        "variation_info": {"sku": "SP-01", "color": "kem", "retail_price": 190000},
                    }
                ],
            }
        ]
    )
    thai_duong = FakeThaiDuongClient(
        product_rows=[{"id": 1, "sku": "SP01", "color": "trắng", "name": "P1"}],
        lookup_rows_by_reference={
            "JCTPRODUCTS2": [
                {
                    "id": "td_products_2",
                    "orderUID": "THA356_20260801_2",
                    "pancakeOrderId": "pc_products_2",
                    "paymentType": "COD",
                    "cod": 1900,
                    "codTransferred": 0,
                    "products": [{"sku": "SP01", "quantity": 1}],
                }
            ]
        },
    )
    service = PancakeToThaiDuongSyncService(settings, logging.getLogger("test"), pancake, thai_duong)

    report = service.sync_once()

    assert report["products_synced"] == 0
    assert report["products_skipped"] == 1
    assert thai_duong.field_update_calls == []
