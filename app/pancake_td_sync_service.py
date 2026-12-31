from __future__ import annotations

import base64
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import unicodedata
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.pancake_pos_client import PancakePosClient
from app.settings import Settings
from app.thai_sku_catalog import ThaiSkuCatalog, ThaiSkuCatalogError, load_catalog
from app.thai_duong_cod_client import ThaiDuongCodClient
from app.utils import dump_json, load_json, now_utc_iso


_SYNC_CODE_PREFIX = "Mã đơn đã đồng bộ: "


def split_sync_message(text: str) -> list[str]:
    """Keep the summary once and split long Telegram lists between whole order codes."""
    limit = 3800
    if len(text) <= limit:
        return [text]
    header, prefix, remainder = text.partition(_SYNC_CODE_PREFIX)
    codes, newline, footer = remainder.partition("\n")
    if not prefix:
        return [text[i:i + limit] for i in range(0, len(text), limit)]
    # Leave room for the final skipped/error counts so they never get a separate alert.
    budget = limit - len(newline) - len(footer)
    parts: list[str] = []
    current = header + prefix
    separator = ""
    for code in codes.split(", "):
        if len(current) + len(separator) + len(code) > budget:
            parts.append(current)
            current = prefix
            separator = ""
        current += separator + code
        separator = ", "
    parts.append(current + newline + footer)
    return parts


class PancakeToThaiDuongSyncService:
    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        pancake_client: PancakePosClient,
        thai_duong_client: ThaiDuongCodClient,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.pancake = pancake_client
        self.thai_duong = thai_duong_client
        self._product_cache_at: datetime | None = None
        self._product_index: dict[str, list[dict[str, Any]]] = {}
        self._thai_sku_catalog_loaded = False
        self._thai_sku_catalog: ThaiSkuCatalog | None = None
        self._remote_order_lookup_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._ensure_layout()

    def _ensure_layout(self) -> None:
        for path in (
            self.settings.pancake_td_sync_runs_dir,
            self.settings.pancake_td_sync_state_file.parent,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def sync_once(
        self,
        *,
        force_today_local: bool = False,
        ignore_pause: bool = False,
        max_batch: int | None = None,
        manual_order_code: str | None = None,
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        state = self._load_state()
        cfg = self._load_sync_config()
        color_alias = self._load_color_alias()
        payload_template = self._load_payload_template()
        poll_cfg = cfg.get("poll", {}) if isinstance(cfg.get("poll"), dict) else {}
        notify_cfg = cfg.get("notify", {}) if isinstance(cfg.get("notify"), dict) else {}
        cancel_cfg = self._resolve_cancel_status_sync_cfg(cfg)
        overlap_seconds = self._to_int(poll_cfg.get("cursor_overlap_seconds"), fallback=120)
        max_lookback_hours = self._to_int(poll_cfg.get("max_lookback_hours"), fallback=24)
        manual_order_lookup_hours = max(1, self._to_int(poll_cfg.get("manual_order_lookup_hours"), fallback=24 * 30))
        today_only_local = bool(poll_cfg.get("today_only_local", False))
        auth_error_pause_minutes = self._to_int(poll_cfg.get("auth_error_pause_minutes"), fallback=20)
        failed_order_retry_minutes = max(1, self._to_int(poll_cfg.get("failed_order_retry_minutes"), fallback=5))
        pancake_fetch_error_pause_seconds = max(
            30,
            self._to_int(poll_cfg.get("pancake_fetch_error_pause_seconds"), fallback=300),
        )
        pancake_fetch_error_notify_cooldown_minutes = max(
            1,
            self._to_int(notify_cfg.get("pancake_fetch_error_notify_cooldown_minutes"), fallback=15),
        )
        configured_batch = max(1, int(self.settings.pancake_td_sync_batch_limit))
        max_batch = max(1, int(max_batch if max_batch is not None else configured_batch))
        end_ts = int(started_at.timestamp())
        pause_until_ts = self._to_int(state.get("td_auth_pause_until_ts"), fallback=0)
        if (not ignore_pause) and pause_until_ts > end_ts:
            return self._finalize_run(
                {
                    "ok": True,
                    "started_at": started_at.isoformat(),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "cursor_from": self._to_int(state.get("cursor_ts"), fallback=0),
                    "cursor_to": self._to_int(state.get("cursor_ts"), fallback=0),
                    "fetch_start_ts": 0,
                    "fetch_end_ts": end_ts,
                    "fetched": 0,
                    "considered": 0,
                    "created": 0,
                    "skipped_local_duplicate": 0,
                    "skipped_remote_duplicate": 0,
                    "skipped_unmapped": 0,
                    "skipped_repeated_error": 0,
                    "failed": 0,
                    "errors": [],
                    "created_order_ids": [],
                    "created_order_codes": [],
                    "created_order_links": [],
                    "skipped_before_cursor": 0,
                    "processed_order_ids": [],
                    "run_path": "",
                    "notify": False,
                    "notify_max_error_lines": self._to_int(notify_cfg.get("max_error_lines"), fallback=10),
                    "paused_until_ts": pause_until_ts,
                },
                state,
            )
        pancake_pause_until_ts = self._to_int(state.get("pancake_fetch_pause_until_ts"), fallback=0)
        if (not ignore_pause) and pancake_pause_until_ts > end_ts:
            return self._finalize_run(
                {
                    "ok": True,
                    "started_at": started_at.isoformat(),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "cursor_from": self._to_int(state.get("cursor_ts"), fallback=0),
                    "cursor_to": self._to_int(state.get("cursor_ts"), fallback=0),
                    "fetch_start_ts": 0,
                    "fetch_end_ts": end_ts,
                    "fetched": 0,
                    "considered": 0,
                    "created": 0,
                    "skipped_local_duplicate": 0,
                    "skipped_remote_duplicate": 0,
                    "skipped_unmapped": 0,
                    "skipped_repeated_error": 0,
                    "failed": 0,
                    "errors": [],
                    "created_order_ids": [],
                    "created_order_codes": [],
                    "processed_order_ids": [],
                    "skipped_before_cursor": 0,
                    "run_path": "",
                    "notify": False,
                    "notify_max_error_lines": self._to_int(notify_cfg.get("max_error_lines"), fallback=10),
                    "paused_until_ts": pancake_pause_until_ts,
                    "pause_reason": "pancake_fetch_error_backoff",
                },
                state,
            )
        cursor_ts = self._to_int(state.get("cursor_ts"), fallback=0)
        fetch_start_ts = max(0, cursor_ts - max(0, overlap_seconds))
        normalized_manual_order_code = self._normalize_reference(manual_order_code or "")
        if normalized_manual_order_code:
            fetch_start_ts = max(0, end_ts - (manual_order_lookup_hours * 3600))
        elif force_today_local:
            fetch_start_ts = self._day_start_local_unix(started_at)
        else:
            if max_lookback_hours > 0:
                fetch_start_ts = max(fetch_start_ts, end_ts - (max_lookback_hours * 3600))
            if today_only_local:
                fetch_start_ts = max(fetch_start_ts, self._day_start_local_unix(started_at))

        summary: dict[str, Any] = {
            "ok": True,
            "started_at": started_at.isoformat(),
            "finished_at": "",
            "cursor_from": cursor_ts,
            "cursor_to": cursor_ts,
            "fetch_start_ts": fetch_start_ts,
            "fetch_end_ts": end_ts,
            "fetched": 0,
            "considered": 0,
            "created": 0,
            "skipped_local_duplicate": 0,
            "skipped_remote_duplicate": 0,
            "skipped_unmapped": 0,
            "skipped_repeated_error": 0,
            "failed": 0,
            "errors": [],
            "created_order_ids": [],
            "created_order_codes": [],
            "created_order_links": [],
            "processed_order_ids": [],
            "skipped_before_cursor": 0,
            "print_note_synced": 0,
            "print_note_failed": 0,
            "sale_status_synced": 0,
            "sale_status_failed": 0,
            "payment_synced": 0,
            "payment_skipped": 0,
            "payment_failed": 0,
            "dropo_status_synced": 0,
            "dropo_status_failed": 0,
            "products_synced": 0,
            "products_skipped": 0,
                "products_failed": 0,
                "pancake_auto_confirmed": 0,
                "pancake_auto_confirm_failed": 0,
                "pancake_cancelled_processed": 0,
                "cancel_status_synced": 0,
                "cancel_status_skipped": 0,
                "cancel_status_not_found": 0,
                "cancel_status_failed": 0,
                "cancel_watch_checked": 0,
                "cancel_watch_detected": 0,
                "cancel_watch_failed": 0,
                "manual_order_code": normalized_manual_order_code,
            "run_path": "",
            "notify": False,
            "notify_max_error_lines": self._to_int(notify_cfg.get("max_error_lines"), fallback=10),
        }
        auth_error_blocked = False
        auth_error_text = ""

        try:
            orders = self.pancake.fetch_orders_by_timestamp_range(fetch_start_ts, end_ts)
        except Exception as exc:  # noqa: BLE001
            error_text = f"Lấy đơn Pancake thất bại: {exc}"
            fingerprint = self._hash_text(error_text)
            should_notify = self._should_notify_pancake_fetch_error(
                state=state,
                fingerprint=fingerprint,
                now=started_at,
                notify_cooldown_minutes=pancake_fetch_error_notify_cooldown_minutes,
            )
            summary["ok"] = False
            summary["failed"] = 1
            if should_notify:
                summary["errors"] = [error_text]
            else:
                summary["errors"] = []
                summary["skipped_repeated_error"] = 1
            notify_on_error = bool(notify_cfg.get("notify_on_error", True))
            summary["notify"] = bool(should_notify and notify_on_error)
            self._mark_pancake_fetch_error(
                state=state,
                fingerprint=fingerprint,
                error=error_text,
                now=started_at,
                notified=should_notify,
            )
            state["pancake_fetch_pause_until_ts"] = int(end_ts + pancake_fetch_error_pause_seconds)
            summary["pancake_fetch_pause_until_ts"] = state["pancake_fetch_pause_until_ts"]
            return self._finalize_run(summary, state)
        state.pop("pancake_fetch_pause_until_ts", None)
        state.pop("last_pancake_fetch_error", None)

        if not isinstance(orders, list):
            orders = []
        recent_orders = list(orders)
        summary["fetched"] = len(recent_orders)
        summary["cancel_scan_fetched"] = 0
        sorted_orders = self._sort_orders_by_created_at(recent_orders, cfg)
        if normalized_manual_order_code:
            filtered_orders: list[dict[str, Any]] = []
            for order in sorted_orders:
                if not isinstance(order, dict):
                    continue
                order_id = self._normalize_reference(self._extract_order_id(order, cfg))
                order_code = self._normalize_reference(self._extract_order_code(order, cfg))
                if normalized_manual_order_code in {order_id, order_code}:
                    filtered_orders.append(order)
            sorted_orders = filtered_orders
            summary["fetched_matched"] = len(filtered_orders)
            if not filtered_orders:
                # A newly created Pancake order can be visible in the UI while
                # the list endpoint has not indexed it yet. When the caller
                # provides the internal order_id, fetch the authoritative
                # detail payload directly before declaring it missing.
                detail_getter = getattr(self.pancake, "get_order_detail", None)
                if callable(detail_getter):
                    try:
                        detail_order = detail_getter(normalized_manual_order_code)
                    except Exception as exc:  # noqa: BLE001
                        self.logger.debug(
                            "Khong lay duoc chi tiet Pancake cho ma thu cong %s: %s",
                            normalized_manual_order_code,
                            exc,
                        )
                        detail_order = None
                    if isinstance(detail_order, dict) and detail_order:
                        filtered_orders = [detail_order]
                        sorted_orders = filtered_orders
                        summary["fetched_matched"] = 1
            if not filtered_orders:
                summary["ok"] = False
                summary["failed"] = 1
                summary["errors"] = [f"Không tìm thấy đơn Pancake mã {normalized_manual_order_code} trong dữ liệu gần đây."]
                summary["notify"] = True
                return self._finalize_run(summary, state)
        auto_confirm_error_store = state.get("pancake_auto_confirm_errors", {})
        if not isinstance(auto_confirm_error_store, dict):
            auto_confirm_error_store = {}
            state["pancake_auto_confirm_errors"] = auto_confirm_error_store
        self._auto_confirm_pancake_orders(
            orders=sorted_orders,
            cfg=cfg,
            summary=summary,
            error_store=auto_confirm_error_store,
        )
        processed_store = state.get("processed_order_ids", {})
        if not isinstance(processed_store, dict):
            processed_store = {}
        failed_store = state.get("failed_order_ids", {})
        if not isinstance(failed_store, dict):
            failed_store = {}
        payment_fingerprint_store = state.get("processed_order_payment_fingerprints", {})
        if not isinstance(payment_fingerprint_store, dict):
            payment_fingerprint_store = {}
        payment_error_store = state.get("processed_order_payment_errors", {})
        if not isinstance(payment_error_store, dict):
            payment_error_store = {}
        content_fingerprint_store = state.get("processed_order_content_fingerprints", {})
        if not isinstance(content_fingerprint_store, dict):
            content_fingerprint_store = {}
        content_error_store = state.get("processed_order_content_errors", {})
        if not isinstance(content_error_store, dict):
            content_error_store = {}
        cancel_error_store = state.get("processed_order_cancel_errors", {})
        if not isinstance(cancel_error_store, dict):
            cancel_error_store = {}
        cancel_watch_store = state.get("cancel_watch_order_ids", {})
        if not isinstance(cancel_watch_store, dict):
            cancel_watch_store = {}
        local_processed_ids = set(str(key).strip() for key in processed_store.keys() if str(key).strip())
        max_seen_ts = cursor_ts
        manual_force_retry_failed = bool(normalized_manual_order_code)
        check_sizes = self._strict_size_enabled(cfg)
        cancel_watch_orders = self._collect_cancel_watch_orders(
            state=state,
            cfg=cfg,
            excluded_order_ids={
                self._extract_order_id(item, cfg)
                for item in sorted_orders
                if isinstance(item, dict) and self._extract_order_id(item, cfg)
            },
            summary=summary,
        )
        sorted_orders.extend(cancel_watch_orders)
        max_processable_orders = max_batch + len(cancel_watch_orders)

        for order in sorted_orders:
            if summary["considered"] >= max_processable_orders:
                break
            if not isinstance(order, dict):
                continue
            summary["considered"] += 1

            order_id = self._extract_order_id(order, cfg)
            order_code = self._extract_order_code(order, cfg)
            listed_code = self._notification_order_code(order.get("custom_id"), order_code, order.get("display_id"))
            order_created_ts = self._extract_order_created_ts(order, cfg)
            if order_created_ts > max_seen_ts:
                max_seen_ts = order_created_ts

            if not order_id:
                summary["failed"] += 1
                summary["errors"].append("Bỏ qua đơn Pancake thiếu order_id.")
                continue

            # The orders list can omit Dropo source fields. Detail is the
            # source of truth before status decisions and SKU mapping.
            order = self._hydrate_pancake_order_for_sync(order=order, cfg=cfg)
            order_code = self._extract_order_code(order, cfg) or order_code

            order_fingerprint = self._order_fingerprint(order, cfg)
            if self._is_pancake_cancelled(order, cfg):
                known_cancel_error = cancel_error_store.get(order_id)
                suppress_repeated_cancel_error = False
                if isinstance(known_cancel_error, dict) and not manual_force_retry_failed:
                    known_fp = str(known_cancel_error.get("fingerprint") or "").strip()
                    if known_fp and known_fp == order_fingerprint:
                        if not self._should_retry_failed_order(
                            known_cancel_error,
                            retry_minutes=failed_order_retry_minutes,
                            now=started_at,
                        ):
                            summary["skipped_repeated_error"] += 1
                            continue
                        suppress_repeated_cancel_error = True
                try:
                    self._sync_cancelled_order_to_thai_duong(
                        order_id=order_id,
                        order_code=order_code,
                        cfg=cfg,
                        summary=summary,
                    )
                except Exception as exc:  # noqa: BLE001
                    if suppress_repeated_cancel_error:
                        summary["skipped_repeated_error"] += 1
                    else:
                        summary["cancel_status_failed"] += 1
                        self.logger.warning(
                            "Đồng bộ huỷ Thái Dương lỗi cho đơn %s: %s",
                            order_code or order_id,
                            exc,
                        )
                    self._mark_failed_order(
                        failed_store=cancel_error_store,
                        order_id=order_id,
                        order_code=order_code,
                        fingerprint=order_fingerprint,
                        error=str(exc),
                    )
                else:
                    cancel_error_store.pop(order_id, None)
                    # A cancelled Pancake order must never fall through to create/update content.
                    cancel_watch_store.pop(order_id, None)
                    local_processed_ids.add(order_id)
                    processed_store[order_id] = now_utc_iso()
                    summary["pancake_cancelled_processed"] += 1
                    summary["processed_order_ids"].append(order_id)
                continue
            if order_id in local_processed_ids:
                summary["skipped_local_duplicate"] += 1
                if not normalized_manual_order_code and order_created_ts <= cursor_ts:
                    summary["skipped_before_cursor"] += 1
                self._mark_cancel_watch_order(
                    cancel_watch_store=cancel_watch_store,
                    order_id=order_id,
                    order_code=order_code,
                )
                self._sync_existing_order_payment_if_changed(
                    order=order,
                    order_id=order_id,
                    order_code=order_code,
                    cfg=cfg,
                    payment_fingerprint_store=payment_fingerprint_store,
                    payment_error_store=payment_error_store,
                    summary=summary,
                )
                self._sync_existing_order_products_if_changed(
                    order=order,
                    order_id=order_id,
                    order_code=order_code,
                    cfg=cfg,
                    color_alias=color_alias,
                    content_fingerprint_store=content_fingerprint_store,
                    content_error_store=content_error_store,
                    summary=summary,
                )
                if manual_force_retry_failed and not (check_sizes and content_error_store.get(order_id)):
                    self._sync_existing_order_metadata_manual(
                        order=order,
                        order_id=order_id,
                        order_code=order_code,
                        cfg=cfg,
                        summary=summary,
                    )
                continue
            suppress_repeated_error_notify = False
            known_failed = failed_store.get(order_id)
            if isinstance(known_failed, dict) and not manual_force_retry_failed:
                known_fp = str(known_failed.get("fingerprint") or "").strip()
                if known_fp and known_fp == order_fingerprint:
                    if not self._should_retry_failed_order(
                        known_failed,
                        retry_minutes=failed_order_retry_minutes,
                        now=started_at,
                    ):
                        summary["skipped_repeated_error"] += 1
                        continue
                    suppress_repeated_error_notify = True

            try:
                if self._exists_remote_order(order_id=order_id, order_code=order_code, cfg=cfg):
                    summary["skipped_remote_duplicate"] += 1
                    self._sync_existing_order_payment_if_changed(
                        order=order,
                        order_id=order_id,
                        order_code=order_code,
                        cfg=cfg,
                        payment_fingerprint_store=payment_fingerprint_store,
                        payment_error_store=payment_error_store,
                        summary=summary,
                    )
                    self._sync_existing_order_products_if_changed(
                        order=order,
                        order_id=order_id,
                        order_code=order_code,
                        cfg=cfg,
                        color_alias=color_alias,
                        content_fingerprint_store=content_fingerprint_store,
                        content_error_store=content_error_store,
                        summary=summary,
                    )
                    if manual_force_retry_failed and not (check_sizes and content_error_store.get(order_id)):
                        self._sync_existing_order_metadata_manual(
                            order=order,
                            order_id=order_id,
                            order_code=order_code,
                            cfg=cfg,
                            summary=summary,
                        )
                    self._mark_cancel_watch_order(
                        cancel_watch_store=cancel_watch_store,
                        order_id=order_id,
                        order_code=order_code,
                    )
                    local_processed_ids.add(order_id)
                    processed_store[order_id] = now_utc_iso()
                    failed_store.pop(order_id, None)
                    summary["processed_order_ids"].append(order_id)
                    continue
            except Exception as exc:  # noqa: BLE001
                if self._is_auth_error(exc):
                    auth_error_blocked = True
                    auth_error_text = str(exc)
                    summary["failed"] += 1
                    summary["ok"] = False
                    summary["errors"].append(
                        "Tạm dừng sync vì token Thái Dương không hợp lệ/hết hạn (401 Unauthorized)."
                    )
                    break
                if suppress_repeated_error_notify:
                    summary["skipped_repeated_error"] += 1
                else:
                    summary["failed"] += 1
                    summary["errors"].append(f"Kiểm tra trùng từ Thái Dương thất bại cho đơn {order_id}: {exc}")
                self._mark_failed_order(
                    failed_store=failed_store,
                    order_id=order_id,
                    order_code=order_code,
                    fingerprint=order_fingerprint,
                    error=str(exc),
                )
                continue

            mapped_items: list[dict[str, Any]] = []
            map_error: Exception | None = None
            try:
                mapped_items = self._map_order_items(order, cfg, color_alias)
            except Exception as exc:  # noqa: BLE001
                map_error = exc
                if self._is_sku_not_found_map_error(exc):
                    self.logger.info(
                        "Map SKU that bai cho don %s, thu refresh danh muc Thai Duong va map lai 1 lan.",
                        order_code or order_id,
                    )
                    self._invalidate_product_cache()
                    try:
                        mapped_items = self._map_order_items(order, cfg, color_alias)
                        map_error = None
                    except Exception as retry_exc:  # noqa: BLE001
                        map_error = retry_exc
            if map_error is not None:
                exc = map_error
                if suppress_repeated_error_notify:
                    summary["skipped_repeated_error"] += 1
                else:
                    summary["failed"] += 1
                    summary["skipped_unmapped"] += 1
                    label = order_code or order_id
                    summary["errors"].append(f"Map sản phẩm lỗi cho đơn {label}: {exc}")
                self._mark_failed_order(
                    failed_store=failed_store,
                    order_id=order_id,
                    order_code=order_code,
                    fingerprint=order_fingerprint,
                    error=str(exc),
                )
                continue
            if not mapped_items:
                if suppress_repeated_error_notify:
                    summary["skipped_repeated_error"] += 1
                else:
                    summary["failed"] += 1
                    summary["skipped_unmapped"] += 1
                    label = order_code or order_id
                    summary["errors"].append(f"Không map được sản phẩm nào cho đơn {label}.")
                self._mark_failed_order(
                    failed_store=failed_store,
                    order_id=order_id,
                    order_code=order_code,
                    fingerprint=order_fingerprint,
                    error="Khong map duoc san pham nao",
                )
                continue

            payment = self._resolve_payment(order, cfg, mapped_items)
            payload = self._build_payload(
                order=order,
                order_id=order_id,
                order_code=order_code,
                mapped_items=mapped_items,
                payment=payment,
                cfg=cfg,
                payload_template=payload_template,
            )
            create_cfg = self._thai_duong_create_cfg(cfg)
            retry_cfg = cfg.get("retry", {}) if isinstance(cfg.get("retry"), dict) else {}
            create_result: dict[str, Any] = {}
            try:
                create_result = self._create_remote_order_with_retry(payload, create_cfg, retry_cfg)
            except Exception as exc:  # noqa: BLE001
                if self._is_auth_error(exc):
                    auth_error_blocked = True
                    auth_error_text = str(exc)
                    summary["failed"] += 1
                    summary["ok"] = False
                    label = order_code or order_id
                    summary["errors"].append(
                        f"Tạo đơn Thái Dương bị chặn vì token không hợp lệ/hết hạn cho đơn {label} (401 Unauthorized)."
                    )
                    break
                if suppress_repeated_error_notify:
                    summary["skipped_repeated_error"] += 1
                else:
                    summary["failed"] += 1
                    label = order_code or order_id
                    summary["errors"].append(f"Tạo đơn Thái Dương lỗi cho đơn {label}: {exc}")
                self._mark_failed_order(
                    failed_store=failed_store,
                    order_id=order_id,
                    order_code=order_code,
                    fingerprint=order_fingerprint,
                    error=str(exc),
                )
                continue

            # The create endpoint can recalculate COD from the catalog price,
            # ignoring Pancake's discounted total. Re-apply the authoritative
            # Pancake payment immediately while the new order is still editable.
            payment_sync_cfg = self._resolve_payment_sync_cfg(cfg)
            if payment_sync_cfg.get("post_create_enabled"):
                self._sync_existing_order_payment_if_changed(
                    post_create=True,
                    order=order,
                    order_id=order_id,
                    order_code=order_code,
                    cfg=cfg,
                    payment_fingerprint_store=payment_fingerprint_store,
                    payment_error_store=payment_error_store,
                    summary=summary,
                )
            self._sync_sale_status_to_thai_duong(
                order=order,
                order_id=order_id,
                order_code=order_code,
                create_result=create_result,
                cfg=cfg,
                summary=summary,
            )
            self._sync_print_note_to_pancake(
                order_id=order_id,
                order_code=order_code,
                create_result=create_result,
                cfg=cfg,
                summary=summary,
            )
            summary["created"] += 1
            summary["created_order_ids"].append(order_id)
            # Resolve each label here while its Pancake ID is unambiguous.
            summary["created_order_codes"].append(
                self._notification_order_code(
                    order.get("custom_id"), listed_code, order_code, order.get("display_id"), order_id
                )
            )
            order_uid_paths = list(dict.fromkeys(
                self._resolve_print_note_sync_cfg(cfg).get("order_uid_paths", [])
                + self._resolve_sale_status_sync_cfg(cfg).get("order_uid_paths", [])
            ))
            td_order_uid = self._extract_first_value(create_result, order_uid_paths)
            if not td_order_uid:
                # Some Thai Duong create responses return only the UUID. The
                # order UID is available immediately through the reference lookup.
                try:
                    linked_rows = self._lookup_thai_duong_orders_with_retry(
                        order_id=order_id,
                        order_code=order_code,
                        cfg=cfg,
                        reference_candidates=[order_code, order_id],
                    )
                except Exception as exc:  # noqa: BLE001
                    self.logger.debug(
                        "Khong lay duoc orderUID sau khi tao don %s: %s",
                        order_code or order_id,
                        exc,
                    )
                    linked_rows = []
                for linked_row in linked_rows:
                    if not isinstance(linked_row, dict):
                        continue
                    td_order_uid = self._extract_first_value(linked_row, order_uid_paths)
                    if td_order_uid:
                        break
            td_order_link = self._build_thai_duong_order_link(cfg, str(td_order_uid or "").strip())
            if td_order_link:
                summary["created_order_links"].append(td_order_link)
            self._mark_cancel_watch_order(
                cancel_watch_store=cancel_watch_store,
                order_id=order_id,
                order_code=order_code,
            )
            local_processed_ids.add(order_id)
            processed_store[order_id] = now_utc_iso()
            # A successful create alone does not prove the server kept a negative COD.
            if not (payment.get("refund_note") and payment_sync_cfg.get("post_create_enabled")):
                payment_fingerprint_store[order_id] = self._payment_fingerprint(payment)
            content_cfg = self._resolve_order_content_sync_cfg(cfg)
            content_items = [
                self._build_payload_item(item, content_cfg["item_payload_keys"])
                for item in mapped_items
            ]
            content_fingerprint_store[order_id] = self._products_fingerprint(content_items)
            content_error_store.pop(order_id, None)
            failed_store.pop(order_id, None)
            summary["processed_order_ids"].append(order_id)

        state_retention_days = self._to_int(
            poll_cfg.get("state_retention_days"),
            fallback=60,
        )
        pruned = self._prune_processed_ids(processed_store, retention_days=state_retention_days)
        state["processed_order_ids"] = pruned
        state["processed_order_payment_fingerprints"] = {
            order_id: str(payment_fingerprint_store.get(order_id) or "")
            for order_id in pruned.keys()
            if str(payment_fingerprint_store.get(order_id) or "").strip()
        }
        state["processed_order_payment_errors"] = {
            order_id: str(payment_error_store.get(order_id) or "")
            for order_id in pruned.keys()
            if str(payment_error_store.get(order_id) or "").strip()
        }
        state["processed_order_content_fingerprints"] = {
            order_id: str(content_fingerprint_store.get(order_id) or "")
            for order_id in pruned.keys()
            if str(content_fingerprint_store.get(order_id) or "").strip()
        }
        state["processed_order_content_errors"] = {
            order_id: str(content_error_store.get(order_id) or "")
            for order_id in pruned.keys()
            if str(content_error_store.get(order_id) or "").strip()
        }
        # Status repair is intentionally limited to the cancellation branch.
        # Clear the legacy store so old active-order errors cannot resurface.
        state["processed_order_dropo_status_errors"] = {}
        state["processed_order_cancel_errors"] = self._prune_failed_orders(
            cancel_error_store,
            retention_days=state_retention_days,
        )
        # This is a notification ledger, not a retry cooldown: once an
        # auto-confirm error is reported for an order, do not report it again.
        state["pancake_auto_confirm_errors"] = auto_confirm_error_store
        state["cancel_watch_order_ids"] = cancel_watch_store
        state["failed_order_ids"] = self._prune_failed_orders(failed_store, retention_days=state_retention_days)
        state["cursor_ts"] = max(cursor_ts, max_seen_ts)
        if auth_error_blocked:
            state["td_auth_pause_until_ts"] = int(end_ts + max(5, auth_error_pause_minutes) * 60)
            summary["auth_pause_until_ts"] = state["td_auth_pause_until_ts"]
            if auth_error_text:
                summary["auth_error"] = self._short_text(auth_error_text, limit=360)
        else:
            state.pop("td_auth_pause_until_ts", None)
        summary["cursor_to"] = int(state["cursor_ts"])
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        notify_on_created = bool(notify_cfg.get("notify_on_created", True))
        notify_on_error = bool(notify_cfg.get("notify_on_error", True))
        notify_on_empty_poll = bool(notify_cfg.get("notify_on_empty_poll", False))
        sync_error_fields = (
            "failed",
            "print_note_failed",
            "sale_status_failed",
            "payment_failed",
            "products_failed",
            "pancake_auto_confirm_failed",
        )
        has_sync_errors = any(self._to_int(summary.get(field)) > 0 for field in sync_error_fields)
        if has_sync_errors:
            summary["ok"] = False
        summary["notify"] = bool(
            (summary["created"] > 0 and notify_on_created)
            or (has_sync_errors and notify_on_error)
            or (
                summary["created"] <= 0
                and summary["failed"] <= 0
                and notify_on_empty_poll
            )
        )
        return self._finalize_run(summary, state)

    def sync_today_manual(self) -> dict[str, Any]:
        manual_batch = max(2000, int(self.settings.pancake_td_sync_batch_limit))
        return self.sync_once(
            force_today_local=True,
            ignore_pause=True,
            max_batch=manual_batch,
        )

    def sync_order_code_manual(self, order_code: str) -> dict[str, Any]:
        normalized_order_code = self._normalize_reference(order_code or "")
        if not normalized_order_code:
            started_at = datetime.now(timezone.utc)
            state = self._load_state()
            report = {
                "ok": False,
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "cursor_from": self._to_int(state.get("cursor_ts"), fallback=0),
                "cursor_to": self._to_int(state.get("cursor_ts"), fallback=0),
                "fetch_start_ts": 0,
                "fetch_end_ts": int(started_at.timestamp()),
                "fetched": 0,
                "fetched_matched": 0,
                "considered": 0,
                "created": 0,
                "skipped_local_duplicate": 0,
                "skipped_remote_duplicate": 0,
                "skipped_unmapped": 0,
                "skipped_repeated_error": 0,
                "failed": 1,
                "errors": ["Mã đơn Pancake không hợp lệ."],
                "created_order_ids": [],
                "processed_order_ids": [],
                "print_note_synced": 0,
                "print_note_failed": 0,
                "sale_status_synced": 0,
                "sale_status_failed": 0,
                "payment_synced": 0,
                "payment_skipped": 0,
                "payment_failed": 0,
                "manual_order_code": "",
                "run_path": "",
                "notify": True,
                "notify_max_error_lines": 10,
            }
            return self._finalize_run(report, state)
        manual_batch = max(2000, int(self.settings.pancake_td_sync_batch_limit))
        return self.sync_once(
            ignore_pause=True,
            max_batch=manual_batch,
            manual_order_code=normalized_order_code,
        )

    @staticmethod
    def _notification_order_code(*candidates: Any) -> str:
        fallback = ""
        for value in candidates:
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                continue
            code = str(value).strip()
            if code.casefold() in {"", "-", "none", "null"} or not code.isprintable() or len(code) > 256:
                continue
            # JC can expose the public order number as id while display_id is numeric.
            if re.fullmatch(r"JCT\d+|JC\d{6}-\d{6}", code, re.I):
                return code
            if not fallback:
                fallback = code
        return fallback

    def build_message(self, report: dict[str, Any], trigger_label: str = "") -> str:
        ok = bool(report.get("ok")) and self._to_int(report.get("failed")) == 0
        lines = [
            f"{'✅ Đã đồng bộ' if ok else '❌ Đồng bộ lỗi'} Pancake → Thái Dương",
            "Pancake → Thái Dương",
            f"Đơn đã tạo: {self._to_int(report.get('created')):,}",
        ]
        codes = report.get("created_order_codes")
        ids = report.get("created_order_ids")
        codes = codes if isinstance(codes, list) else []
        ids = ids if isinstance(ids, list) else []
        # Older reports omitted entries without a code, so positions can differ.
        if len(codes) < len(ids):
            codes = ids
        labels = [
            self._notification_order_code(code, ids[i] if i < len(ids) else None)
            for i, code in enumerate(codes)
        ]
        lines.append(_SYNC_CODE_PREFIX + (", ".join(filter(None, labels)) or "-"))
        skipped_before_cursor = self._to_int(
            report.get("skipped_before_cursor"),
            fallback=self._to_int(report.get("skipped_local_duplicate")),
        )
        lines.append(f"Đơn trước mốc bỏ qua: {skipped_before_cursor:,}")
        errors = report.get("errors", [])
        if isinstance(errors, list) and errors:
            lines.append(f"Lỗi: {self._short_text(str(errors[0]), limit=260)}")
        return "\n".join(lines)

    def _build_thai_duong_order_link(self, cfg: dict[str, Any], order_uid: str) -> str:
        normalized_uid = str(order_uid or "").strip()
        if not normalized_uid:
            return ""
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        template = str(
            td_cfg.get(
                "order_web_url_template",
                "https://tdffm.com/orders/list?orderUID={order_uid}",
            )
            or ""
        ).strip()
        if not template:
            return ""
        try:
            return template.format(order_uid=quote(normalized_uid, safe=""))
        except (KeyError, ValueError):
            self.logger.warning("Thai Duong order web URL template không hợp lệ: %s", template)
            return ""

    def _auto_confirm_pancake_orders(
        self,
        *,
        orders: list[dict[str, Any]],
        cfg: dict[str, Any],
        summary: dict[str, Any],
        error_store: dict[str, Any],
    ) -> None:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        auto_cfg = pancake_cfg.get("auto_confirm_after_stock", {})
        if not isinstance(auto_cfg, dict) or not bool(auto_cfg.get("enabled", True)):
            return

        from_status = self._to_int(auto_cfg.get("from_status"), fallback=17)
        target_status = self._to_int(auto_cfg.get("target_status"), fallback=1)
        update_cfg = auto_cfg.get("update_endpoint", {})
        if not isinstance(update_cfg, dict):
            update_cfg = {}

        for order in orders:
            if not isinstance(order, dict):
                continue
            current_status = self._to_int(order.get("status"), fallback=-1)
            if current_status != from_status:
                continue
            order_id = self._extract_order_id(order, cfg)
            order_code = self._extract_order_code(order, cfg) or order_id
            error_key = self._normalize_reference(order_id or order_code)
            if not order_id:
                error_text = f"Pancake tự chuyển Đã xác nhận lỗi cho đơn {order_code}: thiếu order_id."
                if error_key and error_key in error_store:
                    summary["skipped_repeated_error"] = self._to_int(
                        summary.get("skipped_repeated_error")
                    ) + 1
                else:
                    summary["pancake_auto_confirm_failed"] = self._to_int(
                        summary.get("pancake_auto_confirm_failed")
                    ) + 1
                    summary["errors"].append(error_text)
                    if error_key:
                        error_store[error_key] = {"at": now_utc_iso(), "error": error_text}
                continue
            try:
                self.pancake.update_order_status(
                    order_id,
                    target_status,
                    update_cfg=update_cfg,
                )
                # Keep the in-memory order aligned so the same poll can sync it onward.
                order["status"] = target_status
                summary["pancake_auto_confirmed"] = self._to_int(
                    summary.get("pancake_auto_confirmed")
                ) + 1
                # Keep the marker permanently. A later failure for this order
                # must not create another Telegram notification.
            except Exception as exc:  # noqa: BLE001
                error_text = f"Pancake tự chuyển Đã xác nhận lỗi cho đơn {order_code}: {exc}"
                if error_key and error_key in error_store:
                    summary["skipped_repeated_error"] = self._to_int(
                        summary.get("skipped_repeated_error")
                    ) + 1
                    continue
                summary["pancake_auto_confirm_failed"] = self._to_int(
                    summary.get("pancake_auto_confirm_failed")
                ) + 1
                summary["errors"].append(error_text)
                if error_key:
                    error_store[error_key] = {"at": now_utc_iso(), "error": error_text}

    def _sync_existing_order_metadata_manual(
        self,
        *,
        order: dict[str, Any] | None = None,
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_code, order_id],
        )
        if not rows:
            summary["failed"] += 1
            summary["errors"].append(
                f"Không tìm thấy đơn Thái Dương tương ứng để đồng bộ lại cho {order_code or order_id}."
            )
            return

        first_row = rows[0] if isinstance(rows[0], dict) else {}
        if not isinstance(first_row, dict) or not first_row:
            summary["failed"] += 1
            summary["errors"].append(
                f"Dữ liệu đơn Thái Dương không hợp lệ khi đồng bộ lại cho {order_code or order_id}."
            )
            return
        if self._strict_size_enabled(cfg) and self._is_remote_order_locked_for_edit(first_row, cfg):
            return

        create_result_like = {
            **first_row,
            "data": dict(first_row),
            "result": dict(first_row),
        }
        errors_before = len(summary.get("errors", [])) if isinstance(summary.get("errors"), list) else 0
        self._sync_sale_status_to_thai_duong(
            order=order,
            order_id=order_id,
            order_code=order_code,
            create_result=create_result_like,
            cfg=cfg,
            summary=summary,
        )
        self._sync_print_note_to_pancake(
            order_id=order_id,
            order_code=order_code,
            create_result=create_result_like,
            cfg=cfg,
            summary=summary,
        )
        errors_after = len(summary.get("errors", [])) if isinstance(summary.get("errors"), list) else 0
        if errors_after > errors_before:
            summary["failed"] += 1

    def _can_correct_confirmed_refund(
        self, order: dict[str, Any], order_id: str, payment: dict[str, Any], row: dict[str, Any],
    ) -> bool:
        # SALE_CONFIRM is a workflow state. For a verified exchange only, let
        # the normal update endpoint enforce its permissions without changing status.
        if not payment.get("refund_note") or payment["cod_amount"] >= 0 or payment["deposit_amount"] != 0:
            return False
        if row.get("orderStatus") != "SALE_CONFIRM" or row.get("paymentType") != "COD":
            return False
        if not row.get("id") or str(row.get("pancakeOrderId") or "").strip() != order_id:
            return False
        if str(order.get("id") or "").strip() != order_id:
            return False
        uid = str(row.get("orderUID") or "").strip()
        links = {str(v).strip() for v in self._extract_values(order, ["note_print", "print_note"]) if v}
        if not uid or links != {uid}:
            return False
        if any(self._has_meaningful_value(row.get(key)) for key in (
            "isLocked", "locked", "trackingCode", "trackingNumber", "shippingCode", "shippedAt", "isRefunded",
        )):
            return False
        if any(key in row and row[key] is not True for key in ("canEdit", "canUpdate")):
            return False
        # Never replace a manual non-zero value or infer a refund from missing data.
        try:
            return (
                Decimal(str(order.get("money_to_collect"))) == Decimal(str(order.get("cod"))) < 0
                and Decimal(str(order.get("transfer_money"))) == 0
                and Decimal(str(row.get("cod"))) == Decimal(str(row.get("codTransferred"))) == 0
            )
        except InvalidOperation:
            return False

    def _sync_existing_order_payment_if_changed(
        self,
        *,
        post_create: bool = False,
        order: dict[str, Any],
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        payment_fingerprint_store: dict[str, Any],
        payment_error_store: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        payment_cfg = self._resolve_payment_sync_cfg(cfg)
        if not payment_cfg.get("enabled"):
            return

        payment = self._resolve_payment(order, cfg, mapped_items=[])
        fingerprint = self._payment_fingerprint(payment)
        previous_fingerprint = str(payment_fingerprint_store.get(order_id) or "").strip()
        if previous_fingerprint and previous_fingerprint == fingerprint:
            summary["payment_skipped"] = self._to_int(summary.get("payment_skipped")) + 1
            return

        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_code, order_id],
        )
        if not rows:
            self._record_payment_sync_error(
                order_id=order_id,
                error=f"Không tìm thấy đơn Thái Dương để cập nhật thanh toán cho {order_code or order_id}.",
                payment_error_store=payment_error_store,
                summary=summary,
            )
            return

        first_row = rows[0] if isinstance(rows[0], dict) else {}
        if not isinstance(first_row, dict) or not first_row:
            self._record_payment_sync_error(
                order_id=order_id,
                error=f"Dữ liệu đơn Thái Dương không hợp lệ khi cập nhật thanh toán cho {order_code or order_id}.",
                payment_error_store=payment_error_store,
                summary=summary,
            )
            return

        confirmed_refund = len(rows) == 1 and self._can_correct_confirmed_refund(
            order, order_id, payment, first_row,
        )
        if self._is_remote_order_locked_for_edit(first_row, cfg) and not confirmed_refund:
            if post_create and payment.get("refund_note"):
                if (
                    str(first_row.get("pancakeOrderId") or "").strip() == order_id
                    and self._remote_payment_matches(first_row, {"cod": payment["cod_amount"]})
                ):
                    payment_fingerprint_store[order_id] = fingerprint
                    payment_error_store.pop(order_id, None)
                else:
                    self._record_payment_sync_error(
                        order_id=order_id,
                        error=f"Đơn {order_code or order_id} đã khóa, chưa xác minh được COD {payment['cod_amount']:g} THB.",
                        payment_error_store=payment_error_store,
                        summary=summary,
                    )
                    return
            summary["payment_skipped"] = self._to_int(summary.get("payment_skipped")) + 1
            return

        if confirmed_refund:
            payload = {"cod": payment["cod_amount"]}
        else:
            payload = self._build_payment_update_payload(payment=payment, cfg=cfg, payment_cfg=payment_cfg)
        if not payload:
            self._record_payment_sync_error(
                order_id=order_id,
                error=f"Thiếu mapping field thanh toán để cập nhật Thái Dương cho {order_code or order_id}.",
                payment_error_store=payment_error_store,
                summary=summary,
            )
            return

        payment_matches = self._remote_payment_matches(first_row, payload)
        old_note = str(first_row.get("note") or "")
        if payment.get("refund_note") or ("refund_note" in payment and old_note.startswith("Hoàn khách ")):
            # An order search can also return partial matches. Never send a
            # refund instruction unless the destination is unambiguous.
            matches = [
                row for row in rows if isinstance(row, dict)
                and str(row.get("pancakeOrderId") or "").strip() == order_id
            ]
            if len(matches) != 1 or matches[0] is not first_row or "note" not in first_row or not first_row.get("id"):
                self._record_payment_sync_error(
                    order_id=order_id,
                    error=f"Chưa xác minh được đơn và ghi chú hoàn khách trên Thái Dương cho {order_code or order_id}.",
                    payment_error_store=payment_error_store,
                    summary=summary,
                )
                return
            if payment.get("refund_note") and self._refund_already_paid(old_note):
                # Do not re-open a refund already settled by staff.
                summary["payment_skipped"] = self._to_int(summary.get("payment_skipped")) + 1
                return
            updated_note = self._with_refund_note(old_note, payment["refund_note"])
            if updated_note != old_note:
                if payment_matches:
                    payload = {}
                payload["note"] = updated_note

        if payment_matches and "note" not in payload:
            payment_fingerprint_store[order_id] = fingerprint
            payment_error_store.pop(order_id, None)
            summary["payment_skipped"] = self._to_int(summary.get("payment_skipped")) + 1
            return

        if bool(payment_cfg.get("include_products", False)):
            products = self._extract_values(first_row, ["products"])
            if products and all(isinstance(item, dict) for item in products):
                self._set_path(payload, "products", products)
            else:
                self._record_payment_sync_error(
                    order_id=order_id,
                    error=f"Không lấy được products của đơn Thái Dương để cập nhật thanh toán cho {order_code or order_id}.",
                    payment_error_store=payment_error_store,
                    summary=summary,
                )
                return

        create_result_like = {
            **first_row,
            "data": dict(first_row),
            "result": dict(first_row),
        }
        td_order_id = self._extract_thai_duong_order_id(
            create_result=create_result_like,
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            sale_cfg=self._resolve_sale_status_sync_cfg(cfg),
        )
        if not td_order_id:
            self._record_payment_sync_error(
                order_id=order_id,
                error=f"Không lấy được ID đơn Thái Dương để cập nhật thanh toán cho {order_code or order_id}.",
                payment_error_store=payment_error_store,
                summary=summary,
            )
            return

        endpoint_cfg = payment_cfg.get("update_endpoint")
        if not isinstance(endpoint_cfg, dict):
            endpoint_cfg = {}
        try:
            self.thai_duong.update_order_fields_for_sync(
                order_id=td_order_id,
                payload=payload,
                endpoint_cfg=endpoint_cfg,
            )
            if payment.get("refund_note"):
                # A successful PUT may still have normalised the signed balance to zero.
                saved = self._lookup_thai_duong_orders_with_retry(
                    order_id=order_id, order_code=order_code, cfg=cfg,
                )
                if not any(
                    row.get("id") == first_row["id"]
                    and str(row.get("pancakeOrderId") or "").strip() == order_id
                    and self._remote_payment_matches(row, {"cod": payment["cod_amount"]})
                    for row in saved if isinstance(row, dict)
                ):
                    self._record_payment_sync_error(
                        order_id=order_id,
                        error=f"Chưa xác minh được COD {payment['cod_amount']:g} THB trên Thái Dương cho {order_code or order_id}.",
                        payment_error_store=payment_error_store,
                        summary=summary,
                    )
                    return
            payment_fingerprint_store[order_id] = fingerprint
            payment_error_store.pop(order_id, None)
            summary["payment_synced"] = self._to_int(summary.get("payment_synced")) + 1
        except Exception as exc:  # noqa: BLE001
            if self._is_permission_error(exc):
                # A locked/owned Thai Duong order cannot be repaired by this
                # token. Mark this payment version handled so later polls do
                # not retry or notify forever, and never create a duplicate.
                payment_fingerprint_store[order_id] = fingerprint
                summary["payment_skipped"] = self._to_int(summary.get("payment_skipped")) + 1
                self.logger.info(
                    "Bo qua cap nhat thanh toan don %s do Thái Dương từ chối quyền sửa.",
                    order_code or order_id,
                )
                return
            self._record_payment_sync_error(
                order_id=order_id,
                error=f"Cập nhật thanh toán Thái Dương lỗi cho đơn {order_code or order_id}: {exc}",
                payment_error_store=payment_error_store,
                summary=summary,
            )

    def _record_payment_sync_error(
        self,
        *,
        order_id: str,
        error: str,
        payment_error_store: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        fingerprint = self._hash_text(error)
        if fingerprint and str(payment_error_store.get(order_id) or "") == fingerprint:
            summary["skipped_repeated_error"] = self._to_int(summary.get("skipped_repeated_error")) + 1
            return
        payment_error_store[order_id] = fingerprint
        summary["payment_failed"] = self._to_int(summary.get("payment_failed")) + 1
        summary["errors"].append(error)

    def _sync_existing_order_products_if_changed(
        self,
        *,
        order: dict[str, Any],
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        color_alias: dict[str, str],
        content_fingerprint_store: dict[str, Any],
        content_error_store: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        content_cfg = self._resolve_order_content_sync_cfg(cfg)
        if not content_cfg.get("enabled"):
            return

        mapped_items: list[dict[str, Any]] = []
        map_error: Exception | None = None
        try:
            mapped_items = self._map_order_items(order, cfg, color_alias)
        except Exception as exc:  # noqa: BLE001
            map_error = exc
            if self._is_sku_not_found_map_error(exc):
                self._invalidate_product_cache()
                try:
                    mapped_items = self._map_order_items(order, cfg, color_alias)
                    map_error = None
                except Exception as retry_exc:  # noqa: BLE001
                    map_error = retry_exc
        if map_error is not None:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Map sản phẩm để cập nhật lỗi cho đơn {order_code or order_id}: {map_error}",
                content_error_store=content_error_store,
                summary=summary,
            )
            return
        if not mapped_items:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Không map được sản phẩm để cập nhật cho đơn {order_code or order_id}.",
                content_error_store=content_error_store,
                summary=summary,
            )
            return

        desired_products = [
            self._build_payload_item(item, content_cfg["item_payload_keys"])
            for item in mapped_items
        ]
        desired_products = [
            item for item in desired_products if isinstance(item, dict) and item
        ]
        if not desired_products:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Không tạo được danh sách sản phẩm để cập nhật cho đơn {order_code or order_id}.",
                content_error_store=content_error_store,
                summary=summary,
            )
            return

        fingerprint = self._products_fingerprint(desired_products)
        previous_fingerprint = str(content_fingerprint_store.get(order_id) or "").strip()
        if previous_fingerprint and previous_fingerprint == fingerprint:
            # A corrected POS variant may resolve to the last verified product list.
            if self._strict_size_enabled(cfg):
                content_error_store.pop(order_id, None)
            summary["products_skipped"] = self._to_int(summary.get("products_skipped")) + 1
            return

        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_code, order_id],
        )
        if not rows:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Không tìm thấy đơn Thái Dương để cập nhật sản phẩm cho {order_code or order_id}.",
                content_error_store=content_error_store,
                summary=summary,
            )
            return

        first_row = rows[0] if isinstance(rows[0], dict) else {}
        if not first_row:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Dữ liệu đơn Thái Dương không hợp lệ khi cập nhật sản phẩm cho {order_code or order_id}.",
                content_error_store=content_error_store,
                summary=summary,
            )
            return

        if self._is_remote_order_locked_for_edit(first_row, cfg):
            summary["products_skipped"] = self._to_int(summary.get("products_skipped")) + 1
            return

        remote_products = self._extract_values(
            first_row,
            [content_cfg["remote_products_path"]],
        )
        if self._remote_products_match(
            remote_products,
            desired_products,
            item_payload_keys=content_cfg["item_payload_keys"],
        ):
            content_fingerprint_store[order_id] = fingerprint
            content_error_store.pop(order_id, None)
            summary["products_skipped"] = self._to_int(summary.get("products_skipped")) + 1
            return

        create_result_like = {
            **first_row,
            "data": dict(first_row),
            "result": dict(first_row),
        }
        td_order_id = self._extract_thai_duong_order_id(
            create_result=create_result_like,
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            sale_cfg=self._resolve_sale_status_sync_cfg(cfg),
        )
        if not td_order_id:
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Không lấy được ID đơn Thái Dương để cập nhật sản phẩm cho {order_code or order_id}.",
                content_error_store=content_error_store,
                summary=summary,
            )
            return

        payload: dict[str, Any] = {}
        self._set_path(payload, content_cfg["products_path"], desired_products)
        try:
            self.thai_duong.update_order_fields_for_sync(
                order_id=td_order_id,
                payload=payload,
                endpoint_cfg=content_cfg["update_endpoint"],
            )
            content_fingerprint_store[order_id] = fingerprint
            content_error_store.pop(order_id, None)
            summary["products_synced"] = self._to_int(summary.get("products_synced")) + 1
        except Exception as exc:  # noqa: BLE001
            if self._is_permission_error(exc):
                # Keep this product version handled when Thai Duong has locked
                # the order for this token; do not retry or create a duplicate.
                content_fingerprint_store[order_id] = fingerprint
                summary["products_skipped"] = self._to_int(summary.get("products_skipped")) + 1
                self.logger.info(
                    "Bo qua cap nhat san pham don %s do Thái Dương từ chối quyền sửa.",
                    order_code or order_id,
                )
                return
            self._record_product_sync_error(
                order_id=order_id,
                error=f"Cập nhật sản phẩm Thái Dương lỗi cho đơn {order_code or order_id}: {exc}",
                content_error_store=content_error_store,
                summary=summary,
            )

    def _record_product_sync_error(
        self,
        *,
        order_id: str,
        error: str,
        content_error_store: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        fingerprint = self._hash_text(error)
        # Keep a single unresolved product-sync alert per order. Transient
        # network errors and permanent permission errors can alternate text,
        # but they represent the same unresolved operation and must not spam.
        if str(content_error_store.get(order_id) or ""):
            summary["skipped_repeated_error"] = self._to_int(summary.get("skipped_repeated_error")) + 1
            return
        content_error_store[order_id] = fingerprint
        summary["products_failed"] = self._to_int(summary.get("products_failed")) + 1
        summary["errors"].append(error)

    def _resolve_order_content_sync_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        raw = td_cfg.get("order_content_sync", {})
        if not isinstance(raw, dict):
            raw = {}
        endpoint = raw.get("update_endpoint", {})
        if not isinstance(endpoint, dict):
            endpoint = {}
        item_payload_keys = raw.get("item_payload_keys")
        if not isinstance(item_payload_keys, dict):
            item_payload_keys = td_cfg.get("item_payload_keys", {})
        if not isinstance(item_payload_keys, dict):
            item_payload_keys = {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "products_path": str(
                raw.get("products_path")
                or (td_cfg.get("payload_fields", {}) or {}).get("items_path")
                or "products"
            ).strip() or "products",
            "remote_products_path": str(raw.get("remote_products_path") or "products").strip() or "products",
            "item_payload_keys": dict(item_payload_keys),
            "update_endpoint": {
                "base_url_env": str(endpoint.get("base_url_env", "THAI_DUONG_API_BASE_URL")).strip()
                or "THAI_DUONG_API_BASE_URL",
                "method": str(endpoint.get("method", "PUT")).strip().upper() or "PUT",
                "path": str(endpoint.get("path", "/api/v1/orders/{order_id}")).strip()
                or "/api/v1/orders/{order_id}",
                "use_session_login": bool(endpoint.get("use_session_login", True)),
                "login_path": str(endpoint.get("login_path", "/api/v1/auth/login")).strip()
                or "/api/v1/auth/login",
            },
        }

    def _products_fingerprint(self, products: list[dict[str, Any]]) -> str:
        canonical: list[dict[str, Any]] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            canonical.append({str(key): product[key] for key in sorted(product)})
        canonical.sort(key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
        return self._hash_text(json.dumps(canonical, ensure_ascii=False, sort_keys=True))

    def _remote_products_match(
        self,
        remote_products: list[Any],
        desired_products: list[dict[str, Any]],
        *,
        item_payload_keys: dict[str, Any],
    ) -> bool:
        if len(remote_products) != len(desired_products):
            return False

        sku_key = str(item_payload_keys.get("sku", "sku") or "sku").strip() or "sku"
        quantity_key = str(item_payload_keys.get("quantity", "quantity") or "quantity").strip() or "quantity"

        def canonical(product: Any) -> dict[str, Any] | None:
            if not isinstance(product, dict):
                return None
            result: dict[str, Any] = {}
            for key in (sku_key, quantity_key):
                if key not in product:
                    return None
                value = product.get(key)
                if key == sku_key:
                    result[key] = self._normalize_sku(value)
                elif key == quantity_key:
                    result[key] = self._to_int(value, fallback=-1)
                else:
                    result[key] = value
            return result

        remote = [canonical(item) for item in remote_products]
        desired = [canonical(item) for item in desired_products]
        if any(item is None for item in remote + desired):
            return False
        remote_json = sorted(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in remote if item)
        desired_json = sorted(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in desired if item)
        return remote_json == desired_json

    def _resolve_payment_sync_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        raw = td_cfg.get("payment_sync", {})
        if not isinstance(raw, dict):
            raw = {}
        endpoint = raw.get("update_endpoint", {})
        if not isinstance(endpoint, dict):
            endpoint = {}
        return {
            "enabled": bool(raw.get("enabled", True)),
            "post_create_enabled": bool(raw.get("post_create_enabled", False)),
            "include_products": bool(raw.get("include_products", False)),
            "update_endpoint": {
                "base_url_env": str(endpoint.get("base_url_env", "THAI_DUONG_API_BASE_URL")).strip()
                or "THAI_DUONG_API_BASE_URL",
                "method": str(endpoint.get("method", "PUT")).strip().upper() or "PUT",
                "path": str(endpoint.get("path", "/api/v1/orders/{order_id}")).strip()
                or "/api/v1/orders/{order_id}",
                "use_session_login": bool(endpoint.get("use_session_login", True)),
                "login_path": str(endpoint.get("login_path", "/api/v1/auth/login")).strip()
                or "/api/v1/auth/login",
            },
        }

    def _build_payment_update_payload(
        self,
        *,
        payment: dict[str, Any],
        cfg: dict[str, Any],
        payment_cfg: dict[str, Any],  # noqa: ARG002
    ) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        field_cfg = td_cfg.get("payload_fields", {})
        if not isinstance(field_cfg, dict):
            field_cfg = {}
        result: dict[str, Any] = {}
        mapping = {
            "payment_type_path": payment.get("payment_type"),
            "deposit_amount_path": payment.get("deposit_amount"),
            "cod_amount_path": payment.get("cod_amount"),
        }
        for cfg_key, value in mapping.items():
            path = str(field_cfg.get(cfg_key, "")).strip()
            if path:
                self._set_path(result, path, value)
        return result

    def _remote_payment_matches(self, remote_row: dict[str, Any], desired_payload: dict[str, Any]) -> bool:
        for key, desired_value in desired_payload.items():
            current_value = self._extract_first_value(remote_row, [key])
            if isinstance(desired_value, (int, float)):
                desired_number = self._to_payment_compare_float(desired_value)
                current_number = self._to_payment_compare_float(current_value)
                if desired_number is None or current_number is None:
                    return False
                if self._round_money(desired_number) != self._round_money(current_number):
                    return False
                continue
            if str(current_value or "").strip().upper() != str(desired_value or "").strip().upper():
                return False
        return True

    def _payment_fingerprint(self, payment: dict[str, Any]) -> str:
        payload = {
            "payment_type": str(payment.get("payment_type") or "").strip().upper(),
            "deposit_amount": self._round_money(self._to_optional_float(payment.get("deposit_amount")) or 0.0),
            "cod_amount": self._round_money(self._to_optional_float(payment.get("cod_amount")) or 0.0),
            "rule": str(payment.get("rule") or "").strip().lower(),
        }
        if payment.get("refund_note"):
            payload["refund_note"] = payment["refund_note"]
        return self._hash_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))

    def _is_remote_order_locked_for_edit(self, remote_row: dict[str, Any], cfg: dict[str, Any]) -> bool:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        configured = self._as_list(td_cfg.get("locked_edit_statuses"))
        locked_statuses = {
            str(value or "").strip().upper()
            for value in (configured or ["SALE_CONFIRM", "REJECT", "CANCEL", "CANCELED", "CANCELLED"])
            if str(value or "").strip()
        }
        status = str(self._extract_first_value(remote_row, ["orderStatus", "status"]) or "").strip().upper()
        return bool(status and status in locked_statuses)

    def _is_pancake_cancelled(self, order: dict[str, Any], cfg: dict[str, Any]) -> bool:
        cancel_cfg = self._resolve_cancel_status_sync_cfg(cfg)
        if not cancel_cfg["enabled"]:
            return False
        status = self._to_int(
            self._extract_first_value(order, cancel_cfg["pancake_status_paths"]),
            fallback=-1,
        )
        return status in cancel_cfg["pancake_cancelled_statuses"]

    @staticmethod
    def _mark_cancel_watch_order(
        *,
        cancel_watch_store: dict[str, Any],
        order_id: str,
        order_code: str,
    ) -> None:
        normalized_order_id = str(order_id or "").strip()
        if not normalized_order_id:
            return
        current = cancel_watch_store.get(normalized_order_id)
        if isinstance(current, dict):
            if str(order_code or "").strip():
                current["order_code"] = str(order_code).strip()
            return
        cancel_watch_store[normalized_order_id] = {
            "order_code": str(order_code or "").strip(),
            "added_at": now_utc_iso(),
        }

    def _collect_cancel_watch_orders(
        self,
        *,
        state: dict[str, Any],
        cfg: dict[str, Any],
        excluded_order_ids: set[str],
        summary: dict[str, Any],
    ) -> list[dict[str, Any]]:
        cancel_cfg = self._resolve_cancel_status_sync_cfg(cfg)
        if not cancel_cfg["enabled"] or not cancel_cfg["watch_enabled"]:
            return []
        watch_store = state.get("cancel_watch_order_ids", {})
        if not isinstance(watch_store, dict) or not watch_store:
            return []

        order_ids = sorted(
            str(order_id).strip()
            for order_id in watch_store.keys()
            if str(order_id).strip() and str(order_id).strip() not in excluded_order_ids
        )
        if not order_ids:
            return []
        batch_size = max(1, self._to_int(cancel_cfg.get("watch_batch_size"), fallback=25))
        cursor = self._to_int(state.get("cancel_watch_cursor"), fallback=0) % len(order_ids)
        selected_ids = [order_ids[(cursor + offset) % len(order_ids)] for offset in range(min(batch_size, len(order_ids)))]
        state["cancel_watch_cursor"] = (cursor + len(selected_ids)) % len(order_ids)

        detected: list[dict[str, Any]] = []
        detail_endpoint = cancel_cfg["detail_endpoint"]
        for order_id in selected_ids:
            summary["cancel_watch_checked"] += 1
            try:
                order = self.pancake.get_order_detail(
                    order_id,
                    path_template=detail_endpoint,
                )
            except Exception as exc:  # noqa: BLE001
                summary["cancel_watch_failed"] += 1
                self.logger.warning("Kiem tra trang thai huy Pancake loi cho order_id=%s: %s", order_id, exc)
                continue
            if not isinstance(order, dict) or not self._is_pancake_cancelled(order, cfg):
                continue
            if not self._extract_order_id(order, cfg):
                order = dict(order)
                order["id"] = order_id
            detected.append(order)
            summary["cancel_watch_detected"] += 1
        return detected

    def _sync_cancelled_order_to_thai_duong(
        self,
        *,
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        summary: dict[str, Any],
    ) -> str:
        cancel_cfg = self._resolve_cancel_status_sync_cfg(cfg)
        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_id, order_code],
            raise_last_error=True,
        )
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        reference_paths = self._as_list(td_cfg.get("order_reference_paths"))
        if not reference_paths:
            reference_paths = ["orderUID", "pancakeOrderId", "referenceCode", "reference", "note"]
        allow_order_code_match = bool(td_cfg.get("allow_order_code_remote_duplicate_match", False))
        matched_rows = [
            row
            for row in rows
            if self._remote_row_matches_order_identity(
                row=row,
                reference_paths=reference_paths,
                order_id=order_id,
                order_code=order_code,
                allow_order_code_match=allow_order_code_match,
            )
        ]
        if not matched_rows:
            summary["cancel_status_not_found"] += 1
            return "not_found"

        remote_row = matched_rows[0]
        td_order_id = str(
            self._extract_first_value(remote_row, cancel_cfg["order_id_paths"]) or ""
        ).strip()
        if not td_order_id:
            raise RuntimeError(
                f"Không lấy được ID đơn Thái Dương để đồng bộ huỷ cho đơn {order_code or order_id}."
            )

        current_status = str(
            self._extract_first_value(remote_row, cancel_cfg["order_status_paths"]) or ""
        ).strip().upper()
        if current_status in cancel_cfg["already_cancelled_values"]:
            summary["cancel_status_skipped"] += 1
            return "already_cancelled"

        endpoint_cfg = cancel_cfg["update_endpoint"]
        status_field = cancel_cfg["order_status_field"]
        intermediate_status = cancel_cfg["intermediate_status"]
        cancelled_status = cancel_cfg["cancelled_status"]
        if current_status != intermediate_status.upper():
            self.thai_duong.update_order_status_for_sync(
                order_id=td_order_id,
                payload={status_field: intermediate_status},
                endpoint_cfg=endpoint_cfg,
            )
        self.thai_duong.update_order_status_for_sync(
            order_id=td_order_id,
            payload={status_field: cancelled_status},
            endpoint_cfg=endpoint_cfg,
        )
        summary["cancel_status_synced"] += 1
        return "synced"

    def _resolve_cancel_status_sync_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        raw_pancake = pancake_cfg.get("cancel_status_sync", {})
        if not isinstance(raw_pancake, dict):
            raw_pancake = {}
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        raw_td = td_cfg.get("cancel_status_sync", {})
        if not isinstance(raw_td, dict):
            raw_td = {}
        endpoint = raw_td.get("update_endpoint")
        if not isinstance(endpoint, dict):
            endpoint = {}
        cancelled_statuses = {
            self._to_int(value, fallback=-1)
            for value in self._as_list(raw_pancake.get("cancelled_statuses"))
        }
        cancelled_statuses.discard(-1)
        if not cancelled_statuses:
            cancelled_statuses = {6}
        already_cancelled_values = {
            str(value or "").strip().upper()
            for value in self._as_list(raw_td.get("already_cancelled_values"))
            if str(value or "").strip()
        }
        if not already_cancelled_values:
            already_cancelled_values = {"CANCEL", "CANCELED", "CANCELLED"}
        return {
            "enabled": bool(raw_pancake.get("enabled", True)) and bool(raw_td.get("enabled", True)),
            "watch_enabled": bool(raw_pancake.get("watch_enabled", True)),
            "watch_batch_size": max(1, self._to_int(raw_pancake.get("watch_batch_size"), fallback=25)),
            "pancake_status_paths": self._as_list(raw_pancake.get("status_paths")) or ["status"],
            "pancake_cancelled_statuses": cancelled_statuses,
            "detail_endpoint": str(raw_pancake.get("detail_endpoint", "/shops/{shop_id}/orders/{order_id}")).strip()
            or "/shops/{shop_id}/orders/{order_id}",
            "order_id_paths": self._as_list(raw_td.get("order_id_paths"))
            or ["id", "data.id", "data.data.id", "data.order.id", "result.id"],
            "order_status_paths": self._as_list(raw_td.get("order_status_paths"))
            or ["orderStatus", "status", "data.orderStatus", "data.status"],
            "order_status_field": str(raw_td.get("order_status_field", "orderStatus")).strip()
            or "orderStatus",
            "intermediate_status": str(raw_td.get("intermediate_status", "DRAFT")).strip() or "DRAFT",
            "cancelled_status": str(raw_td.get("cancelled_status", "CANCEL")).strip() or "CANCEL",
            "already_cancelled_values": already_cancelled_values,
            "update_endpoint": {
                "base_url_env": str(endpoint.get("base_url_env", "THAI_DUONG_API_BASE_URL")).strip()
                or "THAI_DUONG_API_BASE_URL",
                "method": str(endpoint.get("method", "PUT")).strip().upper() or "PUT",
                "path": str(endpoint.get("path", "/api/v1/orders/update-status-order/{order_id}")).strip()
                or "/api/v1/orders/update-status-order/{order_id}",
                "use_session_login": bool(endpoint.get("use_session_login", True)),
                "login_path": str(endpoint.get("login_path", "")).strip(),
            },
        }

    @staticmethod
    def _to_payment_compare_float(value: Any) -> float | None:
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value or "").strip()
        if not text:
            return None
        cleaned = text.replace(",", "").replace(" ", "")
        cleaned = re.sub(r"[^\d\.\-]", "", cleaned)
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None

    def _finalize_run(self, summary: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        if not summary.get("finished_at"):
            summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        dump_json(self.settings.pancake_td_sync_state_file, state)
        run_id = datetime.now(timezone.utc).strftime("run_%Y%m%dT%H%M%SZ")
        run_path = self.settings.pancake_td_sync_runs_dir / f"{run_id}.json"
        dump_json(run_path, summary)
        summary["run_path"] = str(run_path)
        return summary

    def _hydrate_pancake_order_for_sync(
        self,
        *,
        order: dict[str, Any],
        cfg: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge Pancake detail data before source/status and SKU decisions.

        Pancake's list endpoint can omit Dropo source fields and variation
        details. The detail endpoint is the authoritative payload for sync.
        """
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        detail_cfg = pancake_cfg.get("detail_fetch", {})
        if isinstance(detail_cfg, dict) and not bool(detail_cfg.get("enabled", True)):
            return order
        getter = getattr(self.pancake, "get_order_detail", None)
        if not callable(getter):
            return order
        order_id = self._extract_order_id(order, cfg)
        if not order_id:
            return order
        try:
            detail = getter(order_id)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "Khong lay duoc chi tiet Pancake cho don %s, dung du lieu danh sach: %s",
                order_id,
                exc,
            )
            return order
        if not isinstance(detail, dict):
            return order
        merged = copy.deepcopy(order)
        merged.update(detail)
        return merged

    def _extract_order_id(self, order: dict[str, Any], cfg: dict[str, Any]) -> str:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        paths = self._as_list(pancake_cfg.get("order_id_paths"))
        if not paths:
            paths = ["id"]
        value = self._extract_first_value(order, paths)
        return str(value or "").strip()

    def _extract_order_code(self, order: dict[str, Any], cfg: dict[str, Any]) -> str:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        paths = self._as_list(pancake_cfg.get("order_code_paths"))
        if not paths:
            paths = [
                "custom_id",
                "display_id",
                "code",
                "order_code",
                "order_number",
                "orderNumber",
                "number",
                "reference",
                "order.custom_id",
                "order.display_id",
                "data.custom_id",
                "data.display_id",
                "data.order.custom_id",
                "data.order.display_id",
            ]
        value = self._extract_first_value(order, paths)
        return str(value or "").strip()

    def _extract_order_created_ts(self, order: dict[str, Any], cfg: dict[str, Any]) -> int:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        ts_paths = self._as_list(pancake_cfg.get("order_created_ts_paths"))
        dt_paths = self._as_list(pancake_cfg.get("order_created_at_paths"))
        if not ts_paths:
            ts_paths = ["inserted_at_timestamp", "created_at_timestamp"]
        if not dt_paths:
            dt_paths = ["inserted_at", "created_at"]
        raw_ts = self._extract_first_value(order, ts_paths)
        as_int = self._to_int(raw_ts, fallback=0)
        if as_int > 0:
            return as_int
        raw_dt = str(self._extract_first_value(order, dt_paths) or "").strip()
        dt_value = self._parse_datetime(raw_dt)
        if dt_value is None:
            return 0
        return int(dt_value.timestamp())

    def _sort_orders_by_created_at(self, orders: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
        enriched: list[tuple[int, str, dict[str, Any]]] = []
        for order in orders:
            if not isinstance(order, dict):
                continue
            created_ts = self._extract_order_created_ts(order, cfg)
            order_id = self._extract_order_id(order, cfg)
            enriched.append((created_ts, order_id, order))
        enriched.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in enriched]

    def _exists_remote_order(self, *, order_id: str, order_code: str, cfg: dict[str, Any]) -> bool:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        lookup_cfg = td_cfg.get("order_lookup_endpoint", {})
        if not isinstance(lookup_cfg, dict):
            return False
        lookup_values: list[str] = []
        for raw in (order_id, order_code):
            value = str(raw or "").strip()
            if value and value not in lookup_values:
                lookup_values.append(value)
        if not lookup_values:
            return False
        reference_filter_field = str(td_cfg.get("reference_filter_field", "")).strip()
        reference_paths = self._as_list(td_cfg.get("order_reference_paths"))
        if not reference_paths:
            reference_paths = ["orderUID", "pancakeOrderId", "referenceCode", "reference", "note"]
        allow_order_code_match = bool(td_cfg.get("allow_order_code_remote_duplicate_match", False))
        for lookup_value in lookup_values:
            rows = self.thai_duong.find_orders_by_reference_for_sync(
                endpoint_cfg=lookup_cfg,
                reference_value=lookup_value,
                reference_filter_field=reference_filter_field,
                extra_filters=self._lookup_filters(td_cfg),
            )
            if not rows:
                continue
            for row in rows:
                if self._remote_row_matches_order_identity(
                    row=row,
                    reference_paths=reference_paths,
                    order_id=order_id,
                    order_code=order_code,
                    allow_order_code_match=allow_order_code_match,
                ):
                    return True
        return False

    def _remote_row_matches_order_identity(
        self,
        *,
        row: Any,
        reference_paths: list[str],
        order_id: str,
        order_code: str,
        allow_order_code_match: bool = False,
    ) -> bool:
        if not isinstance(row, dict):
            return False
        normalized_order_id = self._normalize_reference(order_id)
        normalized_order_code = self._normalize_reference(order_code)
        for ref in self._extract_values(row, reference_paths):
            normalized_ref = self._normalize_reference(ref)
            if normalized_order_id and normalized_ref == normalized_order_id:
                return True
            if allow_order_code_match and normalized_order_code and normalized_ref == normalized_order_code:
                return True
        return False

    def _sync_dropo_status_to_thai_duong(
        self,
        *,
        order_id: str,
        order_code: str,
        pancake_order: dict[str, Any] | None,
        cfg: dict[str, Any],
        summary: dict[str, Any],
        create_result: dict[str, Any] | None = None,
        status_error_store: dict[str, Any] | None = None,
    ) -> None:
        """Keep every web order in Thai Duong's manual-sale queue.

        This is idempotent and repairs existing orders without recreating them.
        Products are included when available because Thai Duong's full-order
        update endpoint rejects a status-only PUT for some orders.
        """
        if not isinstance(pancake_order, dict):
            return
        sale_behavior = self._resolve_sale_behavior(pancake_order, cfg)
        if not sale_behavior.get("is_dropo_landing"):
            return

        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_code, order_id],
        )
        row = rows[0] if rows and isinstance(rows[0], dict) else {}
        if not row:
            if create_result:
                td_order_id = self._extract_thai_duong_order_id(
                    create_result=create_result,
                    order_id=order_id,
                    order_code=order_code,
                    cfg=cfg,
                    sale_cfg=self._resolve_sale_status_sync_cfg(cfg),
                )
                if not td_order_id:
                    return
                row = dict(create_result)
                row["id"] = td_order_id
            else:
                return

        td_order_id = str(
            row.get("id")
            or self._extract_thai_duong_order_id(
                create_result=row,
                order_id=order_id,
                order_code=order_code,
                cfg=cfg,
                sale_cfg=self._resolve_sale_status_sync_cfg(cfg),
            )
            or ""
        ).strip()
        if not td_order_id:
            summary["dropo_status_failed"] = self._to_int(summary.get("dropo_status_failed")) + 1
            self.logger.warning(
                "Không lấy được ID đơn Thái Dương để sửa trạng thái Dropo cho %s.",
                order_code or order_id,
            )
            return

        current_status = str(row.get("orderStatus") or "").strip().upper()
        current_confirm = str(row.get("orderConfirmStatus") or "").strip().upper()
        current_need_sale = row.get("isNeedSale") is True
        try:
            current_fee = int(float(row.get("configFee")))
        except (TypeError, ValueError):
            current_fee = 0
        if current_status == "DRAFT" and current_confirm == "DRAFT" and current_need_sale and current_fee == 1:
            if status_error_store is not None:
                status_error_store.pop(order_id, None)
            return

        payload: dict[str, Any] = {
            "orderStatus": "DRAFT",
            "isNeedSale": True,
            "configFee": 1,
        }
        raw_products = row.get("products") if isinstance(row.get("products"), list) else []
        products = [
            {
                "sku": str(item.get("sku") or "").strip(),
                "quantity": self._to_int(item.get("quantity"), fallback=0),
            }
            for item in raw_products
            if isinstance(item, dict)
            and str(item.get("sku") or "").strip()
            and self._to_int(item.get("quantity"), fallback=0) > 0
        ]
        if products:
            payload["orderConfirmStatus"] = "DRAFT"
            payload["products"] = products

        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        endpoint_cfg = td_cfg.get("order_update_endpoint", {})
        if not isinstance(endpoint_cfg, dict):
            endpoint_cfg = {}
        endpoint_cfg = {
            "base_url_env": str(endpoint_cfg.get("base_url_env", "THAI_DUONG_API_BASE_URL")).strip()
            or "THAI_DUONG_API_BASE_URL",
            "method": str(endpoint_cfg.get("method", "PUT")).strip().upper() or "PUT",
            "path": str(endpoint_cfg.get("path", "/api/v1/orders/{order_id}")).strip()
            or "/api/v1/orders/{order_id}",
            "use_session_login": bool(endpoint_cfg.get("use_session_login", True)),
            "login_path": str(endpoint_cfg.get("login_path", "/api/v1/auth/login")).strip()
            or "/api/v1/auth/login",
        }
        try:
            if products:
                updater = getattr(self.thai_duong, "update_order_fields_for_sync")
            else:
                updater = getattr(self.thai_duong, "update_order_status_for_sync")
                endpoint_cfg = self._resolve_sale_status_sync_cfg(cfg)["update_endpoint"]
            updater(order_id=td_order_id, payload=payload, endpoint_cfg=endpoint_cfg)
            if status_error_store is not None:
                status_error_store.pop(order_id, None)
            summary["dropo_status_synced"] = self._to_int(summary.get("dropo_status_synced")) + 1
        except Exception as exc:  # noqa: BLE001
            if status_error_store is not None and str(status_error_store.get(order_id) or "").strip():
                summary["skipped_repeated_error"] = self._to_int(summary.get("skipped_repeated_error")) + 1
                return
            if status_error_store is not None:
                status_error_store[order_id] = "dropo_status_update_failed"
            summary["dropo_status_failed"] = self._to_int(summary.get("dropo_status_failed")) + 1
            self.logger.warning(
                "Sửa trạng thái Dropo lỗi cho %s: %s",
                order_code or order_id,
                exc,
            )

    def _sync_sale_status_to_thai_duong(
        self,
        *,
        order: dict[str, Any] | None = None,
        order_id: str,
        order_code: str,
        create_result: dict[str, Any],
        cfg: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        sale_cfg = self._resolve_sale_status_sync_cfg(cfg)
        if not sale_cfg.get("enabled"):
            return

        td_order_id = self._extract_thai_duong_order_id(
            create_result=create_result,
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            sale_cfg=sale_cfg,
        )
        if not td_order_id:
            summary["sale_status_failed"] = self._to_int(summary.get("sale_status_failed")) + 1
            summary["errors"].append(
                f"Không lấy được ID đơn Thái Dương để chuyển trạng thái Sale xác nhận cho đơn {order_code or order_id}."
            )
            return

        sale_behavior = self._resolve_sale_behavior(order or {}, cfg)
        payload: dict[str, Any] = {}
        order_status_field = str(sale_cfg.get("order_status_field", "orderStatus")).strip()
        order_status_value = str(sale_behavior["order_status_value"]).strip() or "SALE_CONFIRM"
        if order_status_field:
            payload[order_status_field] = order_status_value
        order_confirm_status_field = str(sale_cfg.get("order_confirm_status_field", "orderConfirmStatus")).strip()
        order_confirm_status_value = str(sale_cfg.get("order_confirm_status_value", "")).strip()
        if order_confirm_status_field and order_confirm_status_value:
            payload[order_confirm_status_field] = order_confirm_status_value
        need_sale_field = str(sale_cfg.get("need_sale_field", "isNeedSale")).strip()
        if need_sale_field:
            payload[need_sale_field] = bool(sale_behavior["need_sale_value"])
        config_fee_field = str(sale_cfg.get("config_fee_field", "configFee")).strip()
        if config_fee_field:
            payload[config_fee_field] = int(sale_behavior["config_fee_value"])

        endpoint_cfg = sale_cfg.get("update_endpoint")
        if not isinstance(endpoint_cfg, dict):
            endpoint_cfg = {}
        try:
            self.thai_duong.update_order_status_for_sync(
                order_id=td_order_id,
                payload=payload,
                endpoint_cfg=endpoint_cfg,
            )
            summary["sale_status_synced"] = self._to_int(summary.get("sale_status_synced")) + 1
        except Exception as exc:  # noqa: BLE001
            summary["sale_status_failed"] = self._to_int(summary.get("sale_status_failed")) + 1
            summary["errors"].append(
                f"Cập nhật Sale xác nhận lỗi cho đơn {order_code or order_id}: {exc}"
            )

    def _is_storefront_sale(self, order: dict[str, Any], rule: dict[str, Any]) -> bool:
        # POS can retain the Dropo source when a seller creates an order by hand.
        # The creator is distinct from the seller assigned after checkout.
        prefix = str(rule.get("manual_prefix") or "").strip()
        codes = self._extract_values(order, ["id", "custom_id", "display_id", "order_code", "code"])
        if prefix and any(re.fullmatch(rf"{re.escape(prefix)}\d+", str(code).strip(), re.I) for code in codes):
            return False
        creator = order.get("creator")
        name = creator.get("name") if isinstance(creator, dict) else creator
        if str(name or "").strip().casefold() not in {"", "api"}:
            return False

        # An explicit POS source ID takes precedence over stale labels and notes.
        ids: set[str] = set()
        labels = self._extract_values(order, ["order_sources_name"])
        for source in self._extract_values(order, ["order_sources"]):
            if isinstance(source, dict):
                labels.append(source.get("name"))
                source = source.get("id")
            value = str(source or "").strip()
            if re.fullmatch(r"-?\d+", value):
                ids.add(value)
            elif value:
                labels.append(value)
        if ids:
            return str(rule.get("source_id") or "").strip() in ids

        names = {label.casefold() for label in self._as_list(rule.get("source_names"))}
        pos_names = {str(label).strip().casefold() for label in labels if str(label or "").strip()}
        if pos_names:
            return bool(pos_names & names)
        paths = ["order_source", "orderSource", "ads_source", "adsSource", "source_name", "sourceName", "source"]
        if any(str(value or "").strip().casefold() in names for value in self._extract_values(order, paths)):
            return True

        # The checkout bridge writes a structured source segment on older orders.
        host = str(rule.get("host") or "").strip()
        if not host:
            return False
        url = rf"https?://{re.escape(host)}(?=[/?#\s|]|$)"
        return any(
            re.match(url, str(value).strip(), re.I)
            for value in self._extract_values(order, ["landing_url", "source_url"])
        ) or bool(re.search(rf"(?:^|\|)\s*Nguồn:\s*{url}", str(order.get("note") or ""), re.I))

    def _resolve_sale_behavior(self, order: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        sale_cfg = td_cfg.get("sale_status_sync", {})
        if not isinstance(sale_cfg, dict):
            sale_cfg = {}
        default_status = str(sale_cfg.get("order_status_value", "SALE_CONFIRM")).strip() or "SALE_CONFIRM"
        default_need_sale = bool(sale_cfg.get("need_sale_value", False))
        default_config_fee = int(sale_cfg.get("config_fee_value", 0) or 0)

        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        dropo_cfg = pancake_cfg.get("dropo_landing_rule", {})
        if not isinstance(dropo_cfg, dict):
            dropo_cfg = {"enabled": False}
        rules = dropo_cfg.get("sale_sources_by_shop", {})
        rule = rules.get(str(self.settings.pancake_shop_id)) if isinstance(rules, dict) else None
        is_web = bool(dropo_cfg.get("enabled", True)) and (
            self._is_storefront_sale(order, rule)
            if isinstance(rule, dict)
            else self._matches_dropo_markers(order, dropo_cfg)
        )
        if not is_web:
            return {
                "is_dropo_landing": False,
                "order_status_value": default_status,
                "need_sale_value": default_need_sale,
                "config_fee_value": default_config_fee,
            }
        return {
            "is_dropo_landing": True,
            "order_status_value": str(dropo_cfg.get("order_status_value", "DRAFT")).strip() or "DRAFT",
            "need_sale_value": bool(dropo_cfg.get("need_sale_value", True)),
            "config_fee_value": int(dropo_cfg.get("config_fee_value", 1) or 1),
        }

    def _matches_dropo_markers(self, order: dict[str, Any], dropo_cfg: dict[str, Any]) -> bool:
        note_paths = self._as_list(dropo_cfg.get("note_paths")) or [
            "note",
            "note_internal",
            "internal_note",
            "noteInternal",
        ]
        source_paths = self._as_list(dropo_cfg.get("source_paths")) or [
            "ads_source",
            "adsSource",
            "source",
            "source_name",
            "sourceName",
            "order_source",
            "orderSource",
            "landing_url",
            "source_url",
            "url",
            "order_sources",
            "order_sources_name",
        ]
        markers = [
            str(value).strip().casefold()
            for value in self._as_list(dropo_cfg.get("source_markers"))
            if str(value).strip()
        ] or [
            "dropo landing",
            "dropo",
            "jcdejc.com",
            "vayxath.com",
            "dropo.io",
            "web",
            "ruza website",
        ]
        note_text = " ".join(
            str(value).strip().casefold()
            for value in self._extract_values(order, [*note_paths, *source_paths])
            if str(value).strip()
        )
        return any(marker in note_text for marker in markers)

    def _resolve_sale_status_sync_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        raw = td_cfg.get("sale_status_sync", {})
        if not isinstance(raw, dict):
            raw = {}
        endpoint = raw.get("update_endpoint", {})
        if not isinstance(endpoint, dict):
            endpoint = {}
        return {
            "enabled": bool(raw.get("enabled", True)),
            "order_id_paths": self._as_list(raw.get("order_id_paths"))
            or ["id", "data.id", "data.data.id", "data.order.id", "result.id"],
            "order_uid_paths": self._as_list(raw.get("order_uid_paths"))
            or ["orderUID", "data.orderUID", "data.data.orderUID", "data.order.orderUID", "result.orderUID"],
            "order_status_field": str(raw.get("order_status_field", "orderStatus")).strip() or "orderStatus",
            "order_status_value": str(raw.get("order_status_value", "SALE_CONFIRM")).strip() or "SALE_CONFIRM",
            "order_confirm_status_field": str(raw.get("order_confirm_status_field", "orderConfirmStatus")).strip(),
            "order_confirm_status_value": str(raw.get("order_confirm_status_value", "")).strip(),
            "need_sale_field": str(raw.get("need_sale_field", "isNeedSale")).strip() or "isNeedSale",
            "need_sale_value": bool(raw.get("need_sale_value", False)),
            "config_fee_field": str(raw.get("config_fee_field", "configFee")).strip() or "configFee",
            "config_fee_value": int(raw.get("config_fee_value", 0) or 0),
            "update_endpoint": {
                "base_url_env": str(endpoint.get("base_url_env", "THAI_DUONG_API_BASE_URL")).strip()
                or "THAI_DUONG_API_BASE_URL",
                "method": str(endpoint.get("method", "PUT")).strip().upper() or "PUT",
                "path": str(endpoint.get("path", "/api/v1/orders/update-status-order/{order_id}")).strip()
                or "/api/v1/orders/update-status-order/{order_id}",
                "use_session_login": bool(endpoint.get("use_session_login", True)),
                "login_path": str(endpoint.get("login_path", "")).strip(),
            },
        }

    def _extract_thai_duong_order_id(
        self,
        *,
        create_result: dict[str, Any],
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        sale_cfg: dict[str, Any],
    ) -> str:
        order_id_paths = self._as_list(sale_cfg.get("order_id_paths"))
        candidate = str(self._extract_first_value(create_result, order_id_paths) or "").strip()
        if candidate:
            return candidate

        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        reference_paths = self._as_list(td_cfg.get("order_reference_paths"))
        if not reference_paths:
            reference_paths = ["orderUID", "pancakeOrderId", "referenceCode", "reference", "note"]

        td_order_uid = str(
            self._extract_first_value(create_result, self._as_list(sale_cfg.get("order_uid_paths"))) or ""
        ).strip()
        if not td_order_uid:
            note_cfg = self._resolve_print_note_sync_cfg(cfg)
            td_order_uid = self._extract_thai_duong_order_uid(
                create_result=create_result,
                order_id=order_id,
                order_code=order_code,
                cfg=cfg,
                note_cfg=note_cfg,
            )

        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[td_order_uid, order_code, order_id],
        )
        if not rows:
            return ""

        normalized_targets = {
            self._normalize_reference(td_order_uid),
            self._normalize_reference(order_code),
            self._normalize_reference(order_id),
        }
        normalized_targets.discard("")
        for enforce_match in (True, False):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if enforce_match and normalized_targets:
                    if not any(
                        self._normalize_reference(ref) in normalized_targets
                        for ref in self._extract_values(row, reference_paths)
                    ):
                        continue
                candidate = str(self._extract_first_value(row, order_id_paths) or "").strip()
                if candidate:
                    return candidate
        return ""

    def _sync_print_note_to_pancake(
        self,
        *,
        order_id: str,
        order_code: str,
        create_result: dict[str, Any],
        cfg: dict[str, Any],
        summary: dict[str, Any],
    ) -> None:
        note_cfg = self._resolve_print_note_sync_cfg(cfg)
        if not note_cfg.get("enabled"):
            return

        td_order_uid = self._extract_thai_duong_order_uid(
            create_result=create_result,
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            note_cfg=note_cfg,
        )
        if not td_order_uid:
            summary["print_note_failed"] = self._to_int(summary.get("print_note_failed")) + 1
            summary["errors"].append(
                f"Không lấy được mã đơn Thái Dương để ghi chú in cho đơn {order_code or order_id}."
            )
            return

        note_text = self._render_print_note_text(
            template=str(note_cfg.get("template", "{thai_duong_order_uid}")),
            thai_duong_order_uid=td_order_uid,
            order_id=order_id,
            order_code=order_code,
        )
        update_endpoint_cfg = note_cfg.get("update_endpoint")
        if not isinstance(update_endpoint_cfg, dict):
            update_endpoint_cfg = {}
        try:
            self.pancake.update_order_note_print(
                order_id=order_id,
                note_text=note_text,
                update_cfg=update_endpoint_cfg,
            )
            summary["print_note_synced"] = self._to_int(summary.get("print_note_synced")) + 1
        except Exception as exc:  # noqa: BLE001
            summary["print_note_failed"] = self._to_int(summary.get("print_note_failed")) + 1
            summary["errors"].append(
                f"Ghi chú in Pancake lỗi cho đơn {order_code or order_id}: {exc}"
            )

    def _resolve_print_note_sync_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        raw = pancake_cfg.get("print_note_sync", {})
        if not isinstance(raw, dict):
            raw = {}
        update_endpoint = raw.get("update_endpoint", {})
        if not isinstance(update_endpoint, dict):
            update_endpoint = {}
        return {
            "enabled": bool(raw.get("enabled", True)),
            "template": str(raw.get("template", "{thai_duong_order_uid}")),
            "order_uid_paths": self._as_list(raw.get("order_uid_paths"))
            or [
                "orderUID",
                "data.orderUID",
                "data.data.orderUID",
                "data.order.orderUID",
                "result.orderUID",
            ],
            "update_endpoint": {
                "method": str(update_endpoint.get("method", "PUT")).strip().upper() or "PUT",
                "path": str(update_endpoint.get("path", "/shops/{shop_id}/orders/{order_id}")).strip()
                or "/shops/{shop_id}/orders/{order_id}",
                "note_print_field": str(update_endpoint.get("note_print_field", "note_print")).strip()
                or "note_print",
                "mirror_note_field": str(update_endpoint.get("mirror_note_field", "")).strip(),
                "safe_full_order_update": bool(update_endpoint.get("safe_full_order_update", True)),
                "strict_note_only": bool(update_endpoint.get("strict_note_only", True)),
                "verify_after_update": bool(update_endpoint.get("verify_after_update", True)),
                "verify_unchanged_fields": self._as_list(update_endpoint.get("verify_unchanged_fields"))
                or [
                    "__items_signature__",
                    "total_price",
                    "total_quantity",
                    "status",
                    "is_empty_cart",
                ],
                "extra_payload": update_endpoint.get("extra_payload", {})
                if isinstance(update_endpoint.get("extra_payload"), dict)
                else {},
            },
        }

    def _extract_thai_duong_order_uid(
        self,
        *,
        create_result: dict[str, Any],
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        note_cfg: dict[str, Any],
    ) -> str:
        order_uid_paths = self._as_list(note_cfg.get("order_uid_paths"))
        candidate = str(self._extract_first_value(create_result, order_uid_paths) or "").strip()
        if candidate:
            return candidate

        rows = self._lookup_thai_duong_orders_with_retry(
            order_id=order_id,
            order_code=order_code,
            cfg=cfg,
            reference_candidates=[order_code, order_id],
        )
        if not rows:
            return ""

        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        reference_paths = self._as_list(td_cfg.get("order_reference_paths"))
        if not reference_paths:
            reference_paths = ["orderUID", "pancakeOrderId", "referenceCode", "reference", "note"]
        normalized_targets = {
            self._normalize_reference(order_code),
            self._normalize_reference(order_id),
        }
        normalized_targets.discard("")
        for enforce_match in (True, False):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if enforce_match and normalized_targets:
                    if not any(
                        self._normalize_reference(ref) in normalized_targets
                        for ref in self._extract_values(row, reference_paths)
                    ):
                        continue
                candidate = str(self._extract_first_value(row, order_uid_paths) or "").strip()
                if candidate:
                    return candidate
        return ""

    def _lookup_thai_duong_orders_with_retry(
        self,
        *,
        order_id: str,
        order_code: str,
        cfg: dict[str, Any],
        reference_candidates: list[str] | None = None,
        raise_last_error: bool = False,
    ) -> list[dict[str, Any]]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        lookup_cfg = td_cfg.get("order_lookup_endpoint", {})
        if not isinstance(lookup_cfg, dict):
            return []

        references: list[str] = []
        for raw in reference_candidates or []:
            value = str(raw or "").strip()
            if value and value not in references:
                references.append(value)
        for raw in (order_code, order_id):
            value = str(raw or "").strip()
            if value and value not in references:
                references.append(value)
        if not references:
            return []

        reference_filter_field = str(td_cfg.get("reference_filter_field", "")).strip()
        extra_filters = self._lookup_filters(td_cfg)
        attempts, delays = self._resolve_post_create_lookup_retry_cfg(cfg)
        last_error: Exception | None = None
        for attempt in range(attempts):
            for reference in references:
                try:
                    rows = self.thai_duong.find_orders_by_reference_for_sync(
                        endpoint_cfg=lookup_cfg,
                        reference_value=reference,
                        reference_filter_field=reference_filter_field,
                        extra_filters=extra_filters,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    continue
                if rows:
                    return rows
            if attempt >= (attempts - 1):
                break
            delay = delays[min(attempt, len(delays) - 1)] if delays else 0.0
            if delay > 0:
                time.sleep(delay)
        if raise_last_error and last_error is not None:
            raise last_error
        return []

    def _resolve_post_create_lookup_retry_cfg(self, cfg: dict[str, Any]) -> tuple[int, list[float]]:
        poll_cfg = cfg.get("poll", {}) if isinstance(cfg.get("poll"), dict) else {}
        attempts = max(1, self._to_int(poll_cfg.get("post_create_lookup_retry_attempts"), fallback=4))
        delays = self._as_float_list(
            poll_cfg.get("post_create_lookup_retry_delay_seconds", [0.5, 1.0, 2.0]),
        )
        if not delays:
            delays = [0.5, 1.0, 2.0]
        return attempts, delays

    @staticmethod
    def _render_print_note_text(
        *,
        template: str,
        thai_duong_order_uid: str,
        order_id: str,
        order_code: str,
    ) -> str:
        raw_template = str(template or "").strip() or "{thai_duong_order_uid}"
        try:
            rendered = raw_template.format(
                thai_duong_order_uid=str(thai_duong_order_uid or "").strip(),
                pancake_order_id=str(order_id or "").strip(),
                pancake_order_code=str(order_code or "").strip(),
            )
        except Exception:  # noqa: BLE001
            rendered = str(thai_duong_order_uid or "").strip()
        rendered = str(rendered or "").strip()
        if rendered:
            return rendered
        return str(thai_duong_order_uid or "").strip()

    def _map_order_items(
        self,
        order: dict[str, Any],
        cfg: dict[str, Any],
        color_alias: dict[str, str],
    ) -> list[dict[str, Any]]:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        item_paths = self._as_list(pancake_cfg.get("items_paths"))
        if not item_paths:
            item_paths = ["items[]"]
        raw_items = self._extract_values(order, item_paths)
        items = [item for item in raw_items if isinstance(item, dict)]
        if not items:
            return []

        td_index = self._load_product_index(cfg, color_alias)
        thai_sku_catalog = self._load_thai_sku_catalog(cfg)
        strict_size = self._strict_size_enabled(cfg)
        code_paths = self._as_list(pancake_cfg.get("item_code_paths"))
        color_paths = self._as_list(pancake_cfg.get("item_color_paths"))
        qty_paths = self._as_list(pancake_cfg.get("item_quantity_paths"))
        price_paths = self._as_list(pancake_cfg.get("item_price_paths"))
        name_paths = self._as_list(pancake_cfg.get("item_name_paths"))
        if not code_paths:
                code_paths = [
                    "variation_info.sku",
                    "variation_info.code",
                    "variation_info.display_id",
                    "variation_info.product_display_id",
                    "sku",
                    "code",
                ]
        if not color_paths:
            color_paths = ["variation_info.color", "color", "variant.color"]
        if not qty_paths:
            qty_paths = ["quantity", "qty"]
        if not price_paths:
            price_paths = ["variation_info.retail_price", "price", "sale_price"]
        if not name_paths:
            name_paths = ["variation_info.name", "name", "product_name"]

        mapped_items: list[dict[str, Any]] = []
        for item in items:
            code_values = [
                str(value).strip()
                for value in self._extract_values(item, code_paths)
                if str(value or "").strip()
            ]
            code_raw = code_values[0] if code_values else ""
            selection_sku = code_raw
            # Product IDs identify the base item, while the variation custom ID
            # often carries the requested size/style (for example JCA146-M).
            for candidate_code in code_values[1:]:
                if self._extract_size_key(candidate_code):
                    selection_sku = candidate_code
                    break
            color_raw = self._extract_item_color(item, color_paths)
            thai_mapping = None
            if thai_sku_catalog is not None:
                thai_mapping = thai_sku_catalog.resolve_brand_variant_any(code_values)
                if thai_mapping is None:
                    thai_mapping = thai_sku_catalog.resolve(code_raw)
                if thai_mapping is None:
                    raise ValueError(
                        f"SKU nhãn '{code_raw}' chưa có mapping sang SKU POS Thái."
                    )
                selection_sku = thai_mapping.thai_sku
                color_raw = thai_mapping.color_en
            qty = self._to_int(self._extract_first_value(item, qty_paths), fallback=1)
            qty = max(1, qty)
            unit_price = self._to_optional_float(self._extract_first_value(item, price_paths))
            name = str(self._extract_first_value(item, name_paths) or "").strip()

            if not code_raw:
                raise ValueError("Thiếu mã SKU trong item Pancake.")
            code_keys: list[str] = []
            for code_value in code_values:
                for key in self._candidate_sku_keys(code_value):
                    if key not in code_keys:
                        code_keys.append(key)
            if thai_mapping is not None:
                for key in self._candidate_sku_keys(thai_mapping.thai_sku):
                    if key not in code_keys:
                        code_keys.append(key)
            if not code_keys:
                raise ValueError("SKU Pancake không hợp lệ.")
            color_keys = self._color_candidate_keys(color_raw, color_alias, sku=code_raw)

            candidates: list[dict[str, Any]] = []
            for code_key in code_keys:
                for color_key in color_keys:
                    candidates.extend(td_index.get(f"{code_key}|{color_key}", []))
            if not candidates:
                for code_key in code_keys:
                    candidates.extend(td_index.get(f"{code_key}|", []))
            if not candidates:
                raise ValueError(f"Không tìm thấy SKU '{code_raw}' màu '{color_raw or 'trống'}' trên Thái Dương.")
            if thai_mapping is not None:
                canonical_key = self._normalize_sku(thai_mapping.thai_sku)
                exact_candidates = [
                    candidate
                    for candidate in candidates
                    if self._normalize_sku(candidate.get("sku")) == canonical_key
                ]
                if not exact_candidates:
                    raise ValueError(
                        f"POS Thái chưa có biến thể SKU chuẩn '{thai_mapping.thai_sku}' "
                        f"cho mã nhãn '{thai_mapping.brand_variant_code}'."
                    )
                candidates = exact_candidates
            required_size = None
            if strict_size:
                if not color_raw:
                    # Some POS variants carry only the SKU, e.g. NUDE BEIGE -> Hồng.
                    normalized = self._normalize_compare_text(selection_sku)
                    color_keys.extend(alias for key, alias in color_alias.items() if key and key in normalized)
                required_size = self._pancake_item_size(item, code_raw, color_keys)
                if not required_size and thai_mapping is not None:
                    required_size = self._size_key(thai_mapping.size)
            pick = self._select_product_candidate(
                candidates,
                source_sku=selection_sku,
                color_keys=color_keys,
                required_size=required_size,
            )
            mapped_items.append(
                {
                    "product_id": pick.get("product_id"),
                    "variant_id": pick.get("variant_id"),
                    "sku": thai_mapping.thai_sku if thai_mapping is not None else pick.get("sku"),
                    "color": thai_mapping.color_en if thai_mapping is not None else pick.get("color"),
                    "quantity": qty,
                    "unit_price": unit_price,
                    "name": name or str(pick.get("name") or ""),
                    "brand_variant_code": (
                        thai_mapping.brand_variant_code if thai_mapping is not None else code_raw
                    ),
                    "mapping_version": thai_mapping.mapping_version if thai_mapping is not None else "",
                }
            )
        return mapped_items

    def _strict_size_enabled(self, cfg: dict[str, Any]) -> bool:
        pancake = cfg.get("pancake")
        if not isinstance(pancake, dict):
            return False
        return str(self.settings.pancake_shop_id) in self._as_list(pancake.get("strict_size_shop_ids"))

    @staticmethod
    def _size_key(token: str) -> str:
        token = token.upper()
        if token.startswith(("FREE", "ONE")):
            return "FS"
        if re.fullmatch(r"[2-5]XL", token):
            return "X" * int(token[0]) + "L"
        return token

    @classmethod
    def _size_tokens(cls, value: Any, color_keys: list[str] | None = None) -> set[str]:
        text = re.sub(r"\s*/\s*", "/", str(value or "").strip().upper())
        pattern = r"S/M|L/XL|X{0,3}S|M|X{0,5}L|[2-5]XL|FREE[ _-]?SIZE|ONE[ _-]?SIZE|FS"
        tokens = re.findall(rf"(?:^|[-_:,(/\s])({pattern})(?=$|[-_:,)/\s])", text)
        # Accept a compact suffix only after a product number and a complete,
        # known color. The last letter of an arbitrary word is not a size.
        if not tokens and color_keys:
            compact = cls._normalize_sku(text)
            for key in color_keys:
                color = cls._normalize_sku(key)
                if len(color) < 2:
                    continue
                match = re.search(rf"\d{re.escape(color)}({pattern})$", compact)
                if match:
                    tokens.append(match.group(1))
        return {cls._size_key(token) for token in tokens}

    def _pancake_item_size(self, item: dict[str, Any], sku: str, color_keys: list[str]) -> str:
        # POS may compact a whole variant into display_id. Its SIZE field still
        # identifies the selected item independently of the product name.
        values = self._extract_values(item, ["variation_info.size", "variant.size", "size"])
        for field in self._extract_values(item, ["variation_info.fields[]", "fields[]", "variant.fields[]"]):
            if not isinstance(field, dict):
                continue
            label = self._normalize_compare_text(str(field.get("name") or "")).rstrip(":")
            if label in {"size", "kichthuoc", "kichco", "ไซซ์", "ไซส์"}:
                values.extend(field.get(key) for key in ("value", "keyValue", "key_value"))
        for detail in self._extract_values(item, ["variation_info.detail", "detail"]):
            values.extend(re.findall(r"(?:^|[,;|])\s*(?:size|kích thước|kích cỡ)\s*:\s*([^,;|]+)", str(detail), re.I))
        sizes: set[str] = set()
        for value in values:
            if not str(value or "").strip():
                continue
            tokens = self._size_tokens(value)
            if not tokens:
                raise ValueError(f"Không xác định được size Pancake của SKU '{sku}'.")
            sizes.update(tokens)
        for code in self._extract_values(item, [
            "variation_info.custom_id", "variation_info.sku", "variation_info.code",
            "variation_info.display_id", "sku", "code",
        ]):
            sizes.update(self._size_tokens(code, color_keys))
        if len(sizes) > 1:
            raise ValueError(f"Size Pancake mâu thuẫn cho SKU '{sku}': {', '.join(sorted(sizes))}.")
        return next(iter(sizes), "")

    def _select_product_candidate(
        self,
        candidates: list[dict[str, Any]],
        *,
        source_sku: str,
        color_keys: list[str],
        required_size: str | None = None,
    ) -> dict[str, Any]:
        unique_candidates: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            signature = (
                str(candidate.get("product_id") or ""),
                str(candidate.get("variant_id") or ""),
                str(candidate.get("sku") or ""),
            )
            if signature in seen:
                continue
            seen.add(signature)
            unique_candidates.append(candidate)
        if not unique_candidates:
            raise ValueError(f"Không có biến thể Thái Dương hợp lệ cho SKU '{source_sku}'.")

        if required_size is not None:
            # The outgoing payload identifies a variant by SKU alone. A different
            # or unverified size cannot win on color, style, or catalog order.
            colors = self._sku_color_tokens(source_sku)
            for key in color_keys:
                colors.update(self._sku_color_tokens(key))
            compact_colors = [*color_keys, *colors]
            sized = []
            for row in unique_candidates:
                sku_sizes = self._size_tokens(row.get("sku"), compact_colors)
                declared = str(row.get("size") or "").strip()
                if declared and (not sku_sizes or self._size_tokens(declared) != sku_sizes):
                    # The API sends only the SKU, so a conflicting size cannot be disambiguated.
                    continue
                sized.append((row, sku_sizes))
            if required_size:
                unique_candidates = [row for row, sizes in sized if sizes == {required_size}]
            elif any(sizes - {"FS"} for _, sizes in sized):
                raise ValueError(f"Thiếu size Pancake cho SKU '{source_sku}' có biến thể size trên Thái Dương.")
            else:
                unique_candidates = [row for row, _ in sized]
            if not unique_candidates:
                raise ValueError(f"Không tìm thấy SKU '{source_sku}' đúng size {required_size} trên Thái Dương.")

            if colors:
                compatible = []
                for row in unique_candidates:
                    candidate_colors = self._sku_color_tokens(f"{row.get('sku', '')} {row.get('color', '')}")
                    if not candidate_colors or candidate_colors & colors:
                        compatible.append(row)
                if not compatible:
                    raise ValueError(f"Không tìm thấy SKU '{source_sku}' đúng cả màu và size trên Thái Dương.")
                unique_candidates = compatible

        source_size = self._extract_size_key(source_sku) if required_size is None else ""
        ignored_color_keys = {
            "ao",
            "vay",
            "dam",
            "quan",
            "chan",
            "mau",
            "ren",
            "color",
            "dress",
            "shirt",
            "skirt",
        }
        preferred_colors = sorted(
            {
                self._normalize_compare_text(key)
                for key in color_keys
                if self._normalize_compare_text(key)
                and self._normalize_compare_text(key) not in ignored_color_keys
            },
            key=len,
            reverse=True,
        )
        source_color_tokens = self._sku_color_tokens(source_sku)
        source_descriptor_tokens = self._sku_descriptor_tokens(source_sku)

        def _score(candidate: dict[str, Any]) -> tuple[int, int]:
            candidate_sku = str(candidate.get("sku") or "")
            normalized_sku = self._normalize_compare_text(candidate_sku)
            score = 0
            candidate_size = self._extract_size_key(candidate_sku)
            if source_size and candidate_size:
                score += 100 if source_size == candidate_size else -100
            matched_color_length = 0
            for color_key in preferred_colors:
                if len(color_key) < 2 or color_key not in normalized_sku:
                    continue
                matched_color_length = max(matched_color_length, len(color_key))
            if matched_color_length:
                score += 30 + matched_color_length
            candidate_color_tokens = self._sku_color_tokens(candidate_sku)
            shared_source_colors = source_color_tokens & candidate_color_tokens
            if shared_source_colors:
                score += 20 + sum(len(token) for token in shared_source_colors)
            for descriptor in source_descriptor_tokens:
                if descriptor in normalized_sku:
                    score += 40 + len(descriptor)
            return score, matched_color_length

        best = max(unique_candidates, key=_score)
        if required_size is not None and any(
            row.get("sku") != best.get("sku") and _score(row) == _score(best)
            for row in unique_candidates
        ):
            raise ValueError(f"Nhiều biến thể Thái Dương cùng khớp SKU '{source_sku}', cần kiểm tra màu và size.")
        return best

    @classmethod
    def _sku_color_tokens(cls, value: str) -> set[str]:
        known_colors = {
            "be",
            "beige",
            "black",
            "blue",
            "brown",
            "cam",
            "cream",
            "dao",
            "den",
            "do",
            "ghi",
            "green",
            "hong",
            "kem",
            "mint",
            "nau",
            "nude",
            "pink",
            "purple",
            "red",
            "tim",
            "trang",
            "vang",
            "white",
            "xam",
            "xanh",
            "yellow",
        }
        result: set[str] = set()
        normalized_value = cls._normalize_compare_text(str(value or ""))
        if "xanhla" in normalized_value or "xanhlacay" in normalized_value:
            result.update({"xanhla", "xanhlacay", "green"})
        for token in re.split(r"[-_:/\s]+", str(value or "")):
            normalized = cls._normalize_compare_text(token)
            if normalized in known_colors:
                result.add(normalized)
        equivalent_groups = (
            {"kem", "cream", "trang", "white"},
            {"den", "black"},
            {"do", "red"},
            {"xanhla", "xanhlacay", "green"},
            {"mint", "blue"},
            {"tim", "purple"},
        )
        for group in equivalent_groups:
            if result & group:
                result.update(group)
        return result

    @classmethod
    def _sku_descriptor_tokens(cls, value: str) -> set[str]:
        """Return non-color style tokens such as COC from a source SKU."""
        sizes = {"S", "M", "L", "XL", "XXL", "XXXL"}
        result: set[str] = set()
        for token in re.split(r"[-_:/\s]+", str(value or "")):
            normalized = cls._normalize_compare_text(token)
            if len(normalized) < 2 or normalized.upper() in sizes:
                continue
            if normalized in cls._sku_color_tokens(value):
                continue
            if re.fullmatch(r"[A-Z]*\d+", normalized.upper()):
                continue
            result.add(normalized)
        return result

    @staticmethod
    def _extract_size_key(value: str) -> str:
        text = str(value or "").strip().upper()
        match = re.search(r"(?:^|[-_:/\s])((?:XX?L)|[SML])\s*$", text)
        if match:
            return match.group(1)
        for token in re.split(r"[-_:/\s]+", text):
            if token in {"S", "M", "L", "XL", "XXL", "XXXL"}:
                return token
        return ""

    def _extract_item_color(self, item: dict[str, Any], color_paths: list[str]) -> str:
        direct = str(self._extract_first_value(item, color_paths) or "").strip()
        if direct:
            return direct
        for field in self._extract_values(item, ["variation_info.fields[]", "fields[]"]):
            if not isinstance(field, dict):
                continue
            field_name = self._normalize_compare_text(str(field.get("name") or ""))
            if "mau" not in field_name and "color" not in field_name:
                continue
            value = str(field.get("value") or field.get("keyValue") or "").strip()
            if value:
                return value
        return ""

    def _color_candidate_keys(
        self,
        color_raw: str,
        alias_map: dict[str, str],
        *,
        sku: str = "",
    ) -> list[str]:
        text = str(color_raw or "").strip()
        if not text:
            return [""]
        result: list[str] = []
        seen: set[str] = set()

        def _add(value: str) -> None:
            normalized = self._normalize_compare_text(value)
            if not normalized or normalized in seen:
                return
            seen.add(normalized)
            result.append(normalized)

        _add(text)
        normalized_text = self._normalize_compare_text(text)
        direct_alias = alias_map.get(normalized_text)
        if direct_alias:
            _add(direct_alias)

        normalized_sku = self._normalize_compare_text(sku)
        if "vxv" in normalized_sku:
            vxv_alias_map = {
                "den": "black",
                "black": "black",
                "do": "red",
                "red": "red",
                "tim": "purple",
                "timpastel": "purple",
                "purple": "purple",
                "xanhmint": "blue",
                "blue": "blue",
                "xanhla": "green",
                "xanhlacay": "green",
                "green": "green",
                "kem": "white",
                "trang": "white",
                "white": "white",
            }
            for alias_key, alias_value in vxv_alias_map.items():
                if alias_key and alias_key in normalized_text:
                    _add(alias_value)

        for alias_key, alias_value in alias_map.items():
            if alias_key and alias_key in normalized_text:
                _add(alias_value)

        for token in re.split(r"[\s,:;/\-_]+", text):
            normalized_token = self._normalize_compare_text(token)
            if not normalized_token:
                continue
            _add(normalized_token)
            alias_value = alias_map.get(normalized_token)
            if alias_value:
                _add(alias_value)

        if not result:
            return [""]
        return result

    @staticmethod
    def _refund_already_paid(note: str) -> bool:
        return bool(re.search(r"\b(?:đã hoàn (?:tiền|khách)|đã trả lại tiền|refunded)\b", note, re.I))

    @classmethod
    def _with_refund_note(cls, note: str, instruction: str) -> str:
        # Only replace the prefix generated by this integration.
        body = re.sub(r"^Hoàn khách \d+(?:\.\d{2})? THB \(đơn đổi Pancake\)(?: \| |$)", "", note)
        if cls._refund_already_paid(body):
            return body
        return " | ".join(part for part in (instruction, body) if part)

    def _exchange_refund_due(
        self, order: dict[str, Any], remaining_paths: list[str], factor: int, note_paths: list[str],
    ) -> Decimal | None:
        """Signed THB refund, zero to clear an instruction, or None if unverified."""
        # Never infer a refund by subtracting the original order's gross total.
        # A real zero is authoritative even if the COD field is stale.
        if str(order.get("currency") or "THB").strip().upper() != "THB":
            return None
        if self._has_meaningful_value(order.get("is_refunded")) or any(
            self._refund_already_paid(str(value)) for value in self._extract_values(order, note_paths)
        ):
            return Decimal(0)
        raw = self._extract_first_value(order, ["money_to_collect", *remaining_paths])
        if raw is None:
            return None
        try:
            due = Decimal(str(raw).strip()) / factor
            cod_value = self._extract_first_value(order, remaining_paths)
            cod = Decimal(str(cod_value).strip()) / factor if cod_value is not None else None
        except InvalidOperation:
            return None
        if not due.is_finite():
            return None
        if due >= 0:
            return Decimal(0)
        if cod is not None and cod not in (0, due):
            return None
        if due != round(due, 2):
            return None
        return due

    def _resolve_payment(
        self,
        order: dict[str, Any],
        cfg: dict[str, Any],
        mapped_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        method_paths = self._as_list(pancake_cfg.get("payment_method_paths"))
        paid_status_paths = self._as_list(pancake_cfg.get("paid_status_paths"))
        charged_by_card_paths = self._as_list(pancake_cfg.get("charged_by_card_paths"))
        payment_note_paths = self._as_list(pancake_cfg.get("payment_note_paths"))
        transferred_paths = self._as_list(pancake_cfg.get("transferred_amount_paths"))
        deposit_paths = self._as_list(pancake_cfg.get("deposit_amount_paths"))
        exchange_original_amount_paths = self._as_list(
            pancake_cfg.get("exchange_original_amount_paths")
        )
        exchange_remaining_amount_paths = self._as_list(
            pancake_cfg.get("exchange_remaining_amount_paths")
        )
        exchange_marker_paths = self._as_list(pancake_cfg.get("exchange_marker_paths"))
        total_paths = self._as_list(pancake_cfg.get("total_amount_paths"))
        transfer_keywords = self._to_keyword_set(pancake_cfg.get("payment_method_transfer_keywords"))
        deposit_keywords = self._to_keyword_set(pancake_cfg.get("payment_method_deposit_keywords"))
        cod_keywords = self._to_keyword_set(pancake_cfg.get("payment_method_cod_keywords"))
        money_minor_unit_factor = self._to_int(
            pancake_cfg.get("money_minor_unit_factor"),
            fallback=max(1, self._to_int(self.settings.report_thb_minor_unit_factor, fallback=1)),
        )
        if money_minor_unit_factor <= 0:
            money_minor_unit_factor = 1
        if not method_paths:
            method_paths = ["payment_method", "paymentType", "payment.type"]
        if not paid_status_paths:
            paid_status_paths = [
                "payment_status",
                "paymentStatus",
                "payment.status",
                "payment.payment_status",
                "payment.paymentStatus",
            ]
        if not charged_by_card_paths:
            charged_by_card_paths = [
                "charged_by_card",
                "chargedByCard",
                "payment.charged_by_card",
                "payment.chargedByCard",
            ]
        if not payment_note_paths:
            payment_note_paths = ["note", "note_internal", "internal_note", "noteInternal"]
        if not transferred_paths:
            transferred_paths = ["transferred_amount", "paid_amount", "codTransferred"]
        if not deposit_paths:
            deposit_paths = ["deposit_amount", "deposit", "codTransferred"]
        if not exchange_original_amount_paths:
            exchange_original_amount_paths = [
                "payment_from_customers_exchange_order",
                "order_returned.order_to_returned.payment_from_customers_order_returned",
                "order_returned.order_to_returned.cod",
            ]
        if not exchange_remaining_amount_paths:
            exchange_remaining_amount_paths = [
                "cod",
                "cod_amount",
                "payment.remaining_amount",
                "payment.cod",
            ]
        if not exchange_marker_paths:
            exchange_marker_paths = [
                "exchanged_returned_order_ids",
                "order_returned",
                "order_returned.order_id_to_returned",
            ]
        if not total_paths:
            # Pancake exposes both the list price and the amount actually due.
            # Use the discounted collection amount first so Thai Duong does not
            # ask the customer for the pre-discount total.
            total_paths = [
                "money_to_collect",
                "total_price_after_sub_discount",
                "cod",
                "total_price",
                "total",
            ]
        if not transfer_keywords:
            transfer_keywords = {"transfer", "chuyenkhoan", "prepaid", "thanhtoantruoc"}
        if not deposit_keywords:
            deposit_keywords = {"coc", "deposit"}
        if not cod_keywords:
            cod_keywords = {"cod", "cashondelivery", "thuho"}

        method_text = self._normalize_compare_text(str(self._extract_first_value(order, method_paths) or ""))
        transferred_amount = self._to_optional_float(self._extract_first_value(order, transferred_paths))
        deposit_amount = self._to_optional_float(self._extract_first_value(order, deposit_paths))
        exchange_original_amount = self._to_optional_float(
            self._extract_first_value(order, exchange_original_amount_paths)
        )
        exchange_remaining_amount = self._to_optional_float(
            self._extract_first_value(order, exchange_remaining_amount_paths)
        )
        exchange_marker = self._extract_first_value(order, exchange_marker_paths)
        total_amount = self._to_optional_float(self._extract_first_value(order, total_paths))
        transferred_amount = self._scale_money_to_major_unit(transferred_amount, money_minor_unit_factor)
        deposit_amount = self._scale_money_to_major_unit(deposit_amount, money_minor_unit_factor)
        exchange_original_amount = self._scale_money_to_major_unit(
            exchange_original_amount,
            money_minor_unit_factor,
        )
        exchange_remaining_amount = self._scale_money_to_major_unit(
            exchange_remaining_amount,
            money_minor_unit_factor,
        )
        total_amount = self._scale_money_to_major_unit(total_amount, money_minor_unit_factor)
        if total_amount is None:
            total_amount = self._scale_money_to_major_unit(
                self._sum_items(mapped_items),
                money_minor_unit_factor,
            )
        if total_amount is None:
            total_amount = 0.0

        charged_by_card_amount = self._scale_money_to_major_unit(
            self._to_optional_float(self._extract_first_value(order, charged_by_card_paths)),
            money_minor_unit_factor,
        )

        # Exchange orders have their own collection values.  Evaluate this
        # before the generic paid-online rule so a fully paid exchange with
        # zero transfer is still sent as COD using Pancake's amount due.
        has_exchange_marker = self._has_meaningful_value(exchange_marker)
        has_exchange_amount = exchange_original_amount is not None and exchange_original_amount > 0
        refund_shop = str(self.settings.pancake_shop_id) in self._as_list(
            pancake_cfg.get("exchange_refund_note_shop_ids")
        )
        exchange = has_exchange_marker or has_exchange_amount
        refund_due = None
        if refund_shop and (
            exchange or order.get("is_exchange_order") is True or self._to_int(order.get("exchange_payment")) > 0
        ):
            refund_due = self._exchange_refund_due(
                order, exchange_remaining_amount_paths, money_minor_unit_factor, payment_note_paths,
            )
        if exchange or refund_due:
            original_amount = max(0.0, exchange_original_amount or 0.0)
            remaining_amount = exchange_remaining_amount
            if refund_due is not None and refund_due < 0:
                # Keep the sign in COD. Only the human-readable note uses the magnitude.
                remaining_amount = float(refund_due)
            elif remaining_amount is None:
                remaining_amount = max(0.0, float(total_amount) - original_amount)
            else:
                remaining_amount = max(0.0, remaining_amount)
            exchange_transfer = max(0.0, transferred_amount or 0.0)
            payment = {
                "payment_type": "TRANSFER" if exchange_transfer > 0 else "COD",
                "deposit_amount": self._round_money(exchange_transfer),
                "cod_amount": self._round_money(float(remaining_amount)),
                "rule": "exchange_transfer" if exchange_transfer > 0 else "exchange",
            }
            if refund_due is not None:
                payment["refund_note"] = ""
                if refund_due < 0:
                    amount = f"{-refund_due:.2f}".removesuffix(".00")
                    payment["refund_note"] = f"Hoàn khách {amount} THB (đơn đổi Pancake)"
            return payment

        if self._is_paid_web_order(
            order=order,
            cfg=cfg,
            method_text=method_text,
            paid_status_paths=paid_status_paths,
            payment_note_paths=payment_note_paths,
            charged_by_card_amount=charged_by_card_amount,
            total_amount=total_amount,
            cod_amount=exchange_remaining_amount,
        ):
            return {
                "payment_type": "TRANSFER",
                "deposit_amount": 0.0,
                "cod_amount": 0.0,
                "rule": "web_paid",
            }

        has_transfer_keyword = any(keyword in method_text for keyword in transfer_keywords)
        has_deposit_keyword = any(keyword in method_text for keyword in deposit_keywords)
        has_cod_keyword = any(keyword in method_text for keyword in cod_keywords)
        has_transfer_amount = transferred_amount is not None and transferred_amount > 0
        has_transfer = has_transfer_keyword or (has_transfer_amount and not has_cod_keyword and not has_deposit_keyword)
        has_deposit = has_deposit_keyword
        if has_transfer:
            transferred = transferred_amount
            if transferred is None or transferred <= 0:
                transferred = deposit_amount if deposit_amount is not None else total_amount
            return {
                "payment_type": "TRANSFER",
                "deposit_amount": self._round_money(transferred),
                "cod_amount": self._round_money(float(total_amount)),
                "rule": "transfer",
            }
        if (deposit_amount is not None and deposit_amount > 0) or has_deposit:
            real_deposit = max(0.0, deposit_amount or 0.0)
            return {
                "payment_type": "TRANSFER",
                "deposit_amount": self._round_money(real_deposit),
                "cod_amount": self._round_money(float(total_amount)),
                "rule": "deposit",
            }
        return {
            "payment_type": "COD",
            "deposit_amount": 0.0,
            "cod_amount": self._round_money(float(total_amount)),
            "rule": "cod",
        }

    def _is_paid_web_order(
        self,
        *,
        order: dict[str, Any],
        cfg: dict[str, Any],
        method_text: str,
        paid_status_paths: list[str],
        payment_note_paths: list[str],
        charged_by_card_amount: float | None,
        total_amount: float,
        cod_amount: float | None,
    ) -> bool:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        # Sale routing must not recalculate COD or deposits on existing orders.
        dropo_cfg = pancake_cfg.get("dropo_landing_rule", {})
        is_web_source = (
            isinstance(dropo_cfg, dict)
            and bool(dropo_cfg.get("enabled", True))
            and self._matches_dropo_markers(order, dropo_cfg)
        )
        paid_status_values = self._to_keyword_set(pancake_cfg.get("paid_status_values")) or {
            "paid",
            "completed",
            "success",
            "dathanhtoan",
        }
        online_payment_keywords = self._to_keyword_set(
            pancake_cfg.get("online_payment_method_keywords")
        ) or {
            "paypal",
            "online",
            "onlinecard",
            "thanhtoanonline",
            "card",
            "paid",
        }
        status_text = self._normalize_compare_text(
            str(self._extract_first_value(order, paid_status_paths) or "")
        )
        has_paid_status = status_text in paid_status_values
        has_online_method = any(keyword in method_text for keyword in online_payment_keywords)
        payment_note = self._normalize_compare_text(
            " ".join(
                str(value).strip()
                for value in self._extract_values(order, payment_note_paths)
                if str(value).strip()
            )
        )
        has_paypal_note = "paypal" in payment_note and "cod" not in payment_note
        has_full_card_payment = (
            charged_by_card_amount is not None
            and charged_by_card_amount > 0
            and (cod_amount is None or cod_amount <= 0)
            and (total_amount <= 0 or charged_by_card_amount >= total_amount)
        )
        # Web orders normally carry the Dropo marker, but Pancake's order
        # detail can omit source/note fields. A complete card payment is an
        # explicit enough signal to preserve the paid-online payment state.
        return (
            (is_web_source and has_paid_status)
            or (has_online_method and (is_web_source or has_full_card_payment))
            or has_paypal_note
            or has_full_card_payment
        )

    def _build_payload(
        self,
        *,
        order: dict[str, Any],
        order_id: str,
        order_code: str,
        mapped_items: list[dict[str, Any]],
        payment: dict[str, Any],
        cfg: dict[str, Any],
        payload_template: dict[str, Any],
    ) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        field_cfg = td_cfg.get("payload_fields", {})
        if not isinstance(field_cfg, dict):
            field_cfg = {}
        item_key_cfg = td_cfg.get("item_payload_keys", {})
        if not isinstance(item_key_cfg, dict):
            item_key_cfg = {}

        payload = copy.deepcopy(payload_template)
        # Thai Duong validates this field as a JSON boolean on create-order.
        # Keep custom templates safe when they were captured before the field existed.
        buy_insurance = payload.get("buyInsurance", False)
        if isinstance(buy_insurance, str):
            buy_insurance = buy_insurance.strip().lower() in {"1", "true", "yes", "y"}
        elif not isinstance(buy_insurance, bool):
            buy_insurance = bool(buy_insurance)
        payload["buyInsurance"] = buy_insurance
        payload_items = [self._build_payload_item(item, item_key_cfg) for item in mapped_items]
        payload_items = [item for item in payload_items if isinstance(item, dict) and item]

        order_label = order_code or order_id
        note = self._build_thai_duong_note(
            order=order,
            order_id=order_id,
            order_label=order_label,
            cfg=cfg,
        )
        if payment.get("refund_note"):
            note = self._with_refund_note(note, payment["refund_note"])
        customer_code = self._resolve_td_customer_code()
        sale_behavior = self._resolve_sale_behavior(order, cfg)
        need_sale_confirm_value = bool(sale_behavior["need_sale_value"])
        order_status_value = str(sale_behavior["order_status_value"]).strip() or "SALE_CONFIRM"
        config_fee_value = int(sale_behavior["config_fee_value"])
        fields = {
            "reference_order_id_path": order_id,
            "pancake_order_id_path": order_id,
            "order_code_path": order_label,
            "customer_code_path": customer_code,
            "payment_type_path": payment.get("payment_type"),
            "deposit_amount_path": payment.get("deposit_amount"),
            "cod_amount_path": payment.get("cod_amount"),
            "need_sale_confirm_path": need_sale_confirm_value,
            "config_fee_path": config_fee_value,
            "order_status_path": order_status_value,
            "items_path": payload_items,
            "note_path": note,
        }
        for cfg_key, value in fields.items():
            path = str(field_cfg.get(cfg_key, "")).strip()
            if path:
                self._set_path(payload, path, value)
        if sale_behavior.get("is_dropo_landing"):
            payload["orderConfirmStatus"] = "DRAFT"

        extra_map = field_cfg.get("copy_from_order", {})
        if isinstance(extra_map, dict):
            for target_path, source_path_raw in extra_map.items():
                source_path = str(source_path_raw).strip()
                if not source_path:
                    continue
                value = self._extract_first_value(order, [source_path])
                # Thai Duong's order schema rejects null for string fields such as address.
                # Pancake may return an empty/missing shipping field for newly created orders.
                if value is None:
                    value = ""
                self._set_path(payload, str(target_path), value)
        return payload

    def _build_thai_duong_note(
        self,
        *,
        order: dict[str, Any],
        order_id: str,
        order_label: str,
        cfg: dict[str, Any],
    ) -> str:
        """Keep the sales note and both system references together.

        Pancake already stores the storefront/customer note in ``note``. The
        old Thai Duong payload replaced that context with only a generic
        ``Pancake order ...`` label, which made a note entered by sales or the
        customer disappear on the downstream order. Preserve the note while
        adding stable Pancake references so sales can search either system.
        """
        source_label = self._pancake_source_label()
        parts = [
            f"{source_label} order {order_label}",
            f"Pancake ID: {order_id}",
        ]
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        landing_rule = pancake_cfg.get("dropo_landing_rule", {})
        if not isinstance(landing_rule, dict):
            landing_rule = {}
        note_paths = self._as_list(landing_rule.get("note_paths")) or [
            "note",
            "note_internal",
            "internal_note",
            "noteInternal",
        ]
        source_note = str(self._extract_first_value(order, note_paths) or "").strip()
        generic_note = f"{source_label} order {order_label}".casefold()
        if source_note and source_note.casefold() != generic_note:
            parts.append(f"Ghi chú: {source_note[:1500]}")
        return " | ".join(parts)

    def _build_payload_item(self, item: dict[str, Any], item_key_cfg: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        mapping = [
            ("sku", "sku", "sku"),
            ("quantity", "quantity", "quantity"),
            ("product_id", "product_id", ""),
            ("variant_id", "variant_id", ""),
            ("unit_price", "unit_price", ""),
            ("color", "color", ""),
            ("name", "name", ""),
        ]
        for cfg_key, source_key, default_key in mapping:
            raw_path = item_key_cfg.get(cfg_key, default_key)
            path = str(raw_path or "").strip()
            if not path:
                continue
            value = item.get(source_key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            result[path] = value
        return result

    def _pancake_source_label(self) -> str:
        profile_name = str(getattr(self.settings, "profile_name", "main") or "main").strip().lower()
        if profile_name in {"", "main", "default"}:
            return "Pancake"
        return f"Pancake {profile_name}"

    def _profile_env(self, key: str, default: str = "") -> str:
        profile_name = str(getattr(self.settings, "profile_name", "main") or "main").strip().upper().replace("-", "_")
        if profile_name and profile_name not in {"MAIN", "DEFAULT"}:
            value = str(os.getenv(f"{profile_name}_{key}", "")).strip()
            if value:
                return value
        return str(os.getenv(key, default) or "").strip()

    def _resolve_td_customer_code(self) -> str:
        raw = self._profile_env("THAI_DUONG_CUSTOMER_CODE", "")
        if raw:
            return raw
        raw = self._profile_env("THAI_DUONG_AUTH_USERNAME", "")
        if raw:
            return raw
        token = self._profile_env("THAI_DUONG_API_TOKEN", "")
        claims = self._decode_jwt_payload(token)
        for key in ("userName", "customerCode", "username"):
            value = str(claims.get(key, "")).strip()
            if value:
                return value
        return ""

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict[str, Any]:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        payload_part = parts[1]
        padding = "=" * (-len(payload_part) % 4)
        try:
            decoded = base64.urlsafe_b64decode(payload_part + padding)
            payload = json.loads(decoded.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(payload, dict):
            return payload
        return {}

    def _create_remote_order_with_retry(
        self,
        payload: dict[str, Any],
        create_cfg: dict[str, Any],
        retry_cfg: dict[str, Any],
    ) -> dict[str, Any]:
        max_attempts = self._to_int(retry_cfg.get("max_attempts"), fallback=3)
        backoff = retry_cfg.get("backoff_seconds")
        backoff_seconds = [2, 5, 10]
        if isinstance(backoff, list):
            parsed = [self._to_int(item, fallback=0) for item in backoff]
            cleaned = [item for item in parsed if item >= 0]
            if cleaned:
                backoff_seconds = cleaned
        last_error: Exception | None = None
        for attempt in range(1, max(1, max_attempts) + 1):
            try:
                return self.thai_duong.create_order_for_sync(payload, endpoint_cfg=create_cfg)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt >= max_attempts:
                    break
                delay = backoff_seconds[min(attempt - 1, len(backoff_seconds) - 1)]
                if delay > 0:
                    time.sleep(delay)
        if last_error:
            raise last_error
        raise RuntimeError("Tạo đơn Thái Dương thất bại không rõ nguyên nhân.")

    def _load_product_index(
        self,
        cfg: dict[str, Any],
        color_alias: dict[str, str],
    ) -> dict[str, list[dict[str, Any]]]:
        now = datetime.now(timezone.utc)
        if self._product_cache_at and self._product_index:
            age_seconds = (now - self._product_cache_at).total_seconds()
            refresh_seconds = max(60, int(self.settings.pancake_td_sync_product_refresh_minutes) * 60)
            if age_seconds < refresh_seconds:
                return self._product_index

        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        endpoint_cfg = td_cfg.get("product_endpoint", {})
        if not isinstance(endpoint_cfg, dict):
            raise ValueError("Thiếu cấu hình thai_duong.product_endpoint.")
        rows = self.thai_duong.fetch_products_for_sync(endpoint_cfg)
        index = self._build_product_index(rows, cfg, color_alias)
        if not index:
            raise ValueError("Danh mục sản phẩm Thái Dương rỗng hoặc không parse được.")
        self._product_cache_at = now
        self._product_index = index
        return index

    def _invalidate_product_cache(self) -> None:
        self._product_cache_at = None
        self._product_index = {}

    def _build_product_index(
        self,
        rows: list[dict[str, Any]],
        cfg: dict[str, Any],
        color_alias: dict[str, str],
    ) -> dict[str, list[dict[str, Any]]]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        product_cfg = td_cfg.get("product_mapping", {})
        if not isinstance(product_cfg, dict):
            product_cfg = {}
        code_paths = self._as_list(product_cfg.get("product_code_paths"))
        color_paths = self._as_list(product_cfg.get("product_color_paths"))
        name_paths = self._as_list(product_cfg.get("product_name_paths"))
        product_id_paths = self._as_list(product_cfg.get("product_id_paths"))
        variant_list_paths = self._as_list(product_cfg.get("variant_list_paths"))
        variant_code_paths = self._as_list(product_cfg.get("variant_code_paths"))
        variant_color_paths = self._as_list(product_cfg.get("variant_color_paths"))
        variant_id_paths = self._as_list(product_cfg.get("variant_id_paths"))
        variant_name_paths = self._as_list(product_cfg.get("variant_name_paths"))
        if not code_paths:
            code_paths = ["sku", "code", "productCode", "productSKU", "productSku"]
        if not color_paths:
            color_paths = ["color", "colorName"]
        if not name_paths:
            name_paths = ["name", "productName"]
        if not product_id_paths:
            product_id_paths = ["id", "productId"]
        if not variant_list_paths:
            variant_list_paths = ["variants[]", "productVariants[]", "children[]"]
        if not variant_code_paths:
            variant_code_paths = ["sku", "code", "variantCode", "variantSKU", "variantSku"]
        if not variant_color_paths:
            variant_color_paths = ["color", "colorName"]
        if not variant_id_paths:
            variant_id_paths = ["id", "variantId"]
        if not variant_name_paths:
            variant_name_paths = ["name", "variantName"]

        index: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            base_code = str(self._extract_first_value(row, code_paths) or "").strip()
            base_color = str(self._extract_first_value(row, color_paths) or "").strip()
            base_name = str(self._extract_first_value(row, name_paths) or "").strip()
            base_product_id = self._extract_first_value(row, product_id_paths)
            variants = [item for item in self._extract_values(row, variant_list_paths) if isinstance(item, dict)]

            if variants:
                for variant in variants:
                    code = str(self._extract_first_value(variant, variant_code_paths) or base_code).strip()
                    color = str(self._extract_first_value(variant, variant_color_paths) or base_color).strip()
                    name = str(self._extract_first_value(variant, variant_name_paths) or base_name).strip()
                    product_id = self._extract_first_value(variant, product_id_paths)
                    if product_id in (None, ""):
                        product_id = base_product_id
                    variant_id = self._extract_first_value(variant, variant_id_paths)
                    self._index_variant(
                        index=index,
                        sku=code,
                        color=color,
                        color_alias=color_alias,
                        payload={
                            "product_id": product_id,
                            "variant_id": variant_id,
                            "sku": code,
                            "size": variant.get("size") or variant.get("sizeName"),
                            "color": color,
                            "name": name,
                        },
                    )
                continue

            self._index_variant(
                index=index,
                sku=base_code,
                color=base_color,
                color_alias=color_alias,
                payload={
                    "product_id": base_product_id,
                    "variant_id": self._extract_first_value(row, variant_id_paths),
                    "sku": base_code,
                    "size": row.get("size") or row.get("sizeName"),
                    "color": base_color,
                    "name": base_name,
                },
            )
        return index

    def _index_variant(
        self,
        *,
        index: dict[str, list[dict[str, Any]]],
        sku: str,
        color: str,
        color_alias: dict[str, str],
        payload: dict[str, Any],
    ) -> None:
        code_keys = self._candidate_sku_keys(sku)
        if not code_keys:
            return
        color_key = self._normalize_color(color, color_alias)
        for code_key in code_keys:
            exact_key = f"{code_key}|{color_key}"
            base_key = f"{code_key}|"
            index.setdefault(exact_key, []).append(payload)
            index.setdefault(base_key, []).append(payload)

    @staticmethod
    def _candidate_sku_keys(sku: str) -> list[str]:
        raw = str(sku or "").strip()
        if not raw:
            return []

        compound = re.sub(r"\s*\|\s*", "|", raw)
        compound = re.sub(r"(?<=[A-Za-z0-9])(?=JC[A-Za-z0-9-])", "|", compound)
        compound_parts = [
            part.strip()
            for part in re.split(r"[|;\r\n]+", compound)
            if str(part or "").strip()
        ]
        if len(compound_parts) > 1:
            merged: list[str] = []
            merged_seen: set[str] = set()
            for part in compound_parts:
                for key in PancakeToThaiDuongSyncService._candidate_sku_keys(part):
                    if key in merged_seen:
                        continue
                    merged_seen.add(key)
                    merged.append(key)
            if merged:
                return merged

        result: list[str] = []
        seen: set[str] = set()

        def _add(value: str) -> None:
            normalized = PancakeToThaiDuongSyncService._normalize_sku(value)
            if not normalized or normalized in seen:
                return
            seen.add(normalized)
            result.append(normalized)

        _add(raw)
        # Keep the stable product prefix as a fallback key. Some Pancake
        # variants put the style name before/after the color, while Thai
        # Duong stores that style inside the SKU (for example JCV123 COC vs
        # JCV123_TAY_COC). Color and size matching still disambiguate it.
        compact_raw = PancakeToThaiDuongSyncService._normalize_sku(raw)
        # Thai Duong SKUs can start with a warehouse/customer prefix such as
        # THA356 before the actual product code (JCV123). Keep every stable
        # letter+number code so either source layout can meet on JCV123.
        for base_match in re.finditer(r"[A-Z]{2,}\d+", compact_raw):
            _add(base_match.group(0))
        tokens = [token.strip() for token in raw.split("-") if token.strip()]
        if len(tokens) >= 2 and re.fullmatch(r"[A-Za-z]{2,}\d+", tokens[0]):
            _add("-".join(tokens[1:]))

        expanded_tokens: list[str] = []
        for token in tokens:
            expanded_tokens.extend(part.strip() for part in re.split(r"[:\s_/]+", token) if part.strip())
        if expanded_tokens:
            _add("".join(expanded_tokens))
            if re.fullmatch(r"[A-Za-z]{2,}\d+", expanded_tokens[0]):
                _add("".join(expanded_tokens[1:]))
                removable_tokens = {"kem", "mau", "color"}
                filtered_tail = [
                    token
                    for token in expanded_tokens[1:]
                    if PancakeToThaiDuongSyncService._normalize_compare_text(token) not in removable_tokens
                ]
                if filtered_tail and len(filtered_tail) != len(expanded_tokens[1:]):
                    _add("".join([expanded_tokens[0], *filtered_tail]))
            removable_desc_tokens = {
                "ao",
                "vay",
                "chan",
                "quan",
                "dam",
                "shirt",
                "skirt",
                "dress",
                "ren",
                "mau",
            }
            removable_color_tokens = {
                "kem",
                "trang",
                "white",
                "nude",
                "beige",
                "nau",
                "den",
                "be",
                "xanh",
                "xanhla",
                "xanhlacay",
                "la",
                "cay",
                "do",
                "hong",
                "vang",
                "cam",
                "dao",
                "tim",
                "pastel",
                "purple",
                "xam",
                "ghi",
                "mint",
                "brown",
                "black",
                "red",
                "pink",
                "yellow",
                "green",
                "blue",
            }
            cleaned = [
                token
                for token in expanded_tokens
                if PancakeToThaiDuongSyncService._normalize_compare_text(token) not in removable_desc_tokens
            ]
            if cleaned and len(cleaned) != len(expanded_tokens):
                _add("".join(cleaned))
                if re.fullmatch(r"[A-Za-z]{2,}\d+", cleaned[0]) and len(cleaned) > 1:
                    _add("".join(cleaned[1:]))
            cleaned_no_desc_or_color = [
                token
                for token in expanded_tokens
                if PancakeToThaiDuongSyncService._normalize_compare_text(token)
                not in (removable_desc_tokens | removable_color_tokens)
            ]
            if cleaned_no_desc_or_color and len(cleaned_no_desc_or_color) != len(expanded_tokens):
                _add("".join(cleaned_no_desc_or_color))
                if re.fullmatch(r"[A-Za-z]{2,}\d+", cleaned_no_desc_or_color[0]) and len(cleaned_no_desc_or_color) > 1:
                    _add("".join(cleaned_no_desc_or_color[1:]))
            color_tokens_for_compact = [
                token.upper()
                for token in removable_color_tokens
                if len(token) >= 3
            ]
            snapshot = list(result)
            for existing in snapshot:
                for color_token in color_tokens_for_compact:
                    if color_token and color_token in existing:
                        _add(existing.replace(color_token, ""))
        return result

    def _load_sync_config(self) -> dict[str, Any]:
        defaults = self._default_sync_config()
        path = self.settings.pancake_td_sync_config_path
        if not path.exists():
            return defaults
        payload = load_json(path)
        if not isinstance(payload, dict):
            return defaults
        return self._deep_merge(defaults, payload)

    def _load_thai_sku_catalog(self, cfg: dict[str, Any]) -> ThaiSkuCatalog | None:
        """Load the optional strict brand-code -> Thai POS SKU catalog."""

        if self._thai_sku_catalog_loaded:
            return self._thai_sku_catalog
        self._thai_sku_catalog_loaded = True
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        catalog_cfg = td_cfg.get("sku_catalog", {})
        if not isinstance(catalog_cfg, dict) or not bool(catalog_cfg.get("enabled", False)):
            return None
        raw_path = str(catalog_cfg.get("mapping_path") or "config/thai_sku_mapping.json").strip()
        path = Path(raw_path)
        if not path.is_absolute():
            path = self.settings.project_root / path
        try:
            self._thai_sku_catalog = load_catalog(path)
        except ThaiSkuCatalogError as exc:
            raise ValueError(f"SKU catalog Thái không hợp lệ: {exc}") from exc
        return self._thai_sku_catalog

    def _load_color_alias(self) -> dict[str, str]:
        path = self.settings.pancake_td_color_alias_config_path
        if not path.exists():
            return {"kem": "trắng"}
        payload = load_json(path)
        if not isinstance(payload, dict):
            return {"kem": "trắng"}
        result: dict[str, str] = {}
        for key, value in payload.items():
            normalized_key = self._normalize_compare_text(str(key))
            normalized_value = self._normalize_compare_text(str(value))
            if normalized_key and normalized_value:
                result[normalized_key] = normalized_value
        if "kem" not in result:
            result["kem"] = self._normalize_compare_text("trắng")
        return result

    def _load_payload_template(self) -> dict[str, Any]:
        path = self.settings.thai_duong_order_payload_template_path
        if not path.exists():
            return {}
        payload = load_json(path)
        if isinstance(payload, dict):
            return payload
        return {}

    def _load_state(self) -> dict[str, Any]:
        path = self.settings.pancake_td_sync_state_file
        if not path.exists():
            return {"cursor_ts": 0, "processed_order_ids": {}, "cancel_watch_order_ids": {}}
        try:
            payload = load_json(path)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            backup_path = path.with_name(
                f"{path.stem}.corrupt-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}{path.suffix}.bak"
            )
            try:
                path.replace(backup_path)
            except OSError:
                self.logger.warning("Cannot backup corrupt Pancake TD sync state file: %s", path, exc_info=True)
            else:
                self.logger.warning(
                    "Backed up corrupt Pancake TD sync state file %s to %s: %s",
                    path,
                    backup_path,
                    exc,
                )
            return {"cursor_ts": 0, "processed_order_ids": {}, "cancel_watch_order_ids": {}}
        if not isinstance(payload, dict):
            return {"cursor_ts": 0, "processed_order_ids": {}, "cancel_watch_order_ids": {}}
        payload.setdefault("cursor_ts", 0)
        payload.setdefault("processed_order_ids", {})
        if "cancel_watch_order_ids" not in payload:
            processed = payload.get("processed_order_ids", {})
            payload["cancel_watch_order_ids"] = {
                str(order_id).strip(): {"order_code": "", "added_at": ""}
                for order_id in processed
                if str(order_id).strip()
            }
        payload.setdefault("cancel_watch_cursor", 0)
        payload.setdefault("failed_order_ids", {})
        payload.setdefault("processed_order_cancel_errors", {})
        payload.setdefault("pancake_auto_confirm_errors", {})
        payload.setdefault("pancake_fetch_pause_until_ts", 0)
        payload.setdefault("last_pancake_fetch_error", {})
        return payload

    def _prune_processed_ids(self, values: dict[str, Any], retention_days: int) -> dict[str, Any]:
        if retention_days <= 0:
            return values
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        result: dict[str, Any] = {}
        for key, raw in values.items():
            item_key = str(key).strip()
            if not item_key:
                continue
            parsed = self._parse_datetime(str(raw))
            if parsed is None or parsed >= cutoff:
                result[item_key] = str(raw)
        return result

    def _prune_failed_orders(self, values: dict[str, Any], retention_days: int) -> dict[str, Any]:
        if retention_days <= 0:
            return values
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        result: dict[str, Any] = {}
        for key, raw in values.items():
            order_id = str(key).strip()
            if not order_id:
                continue
            if not isinstance(raw, dict):
                continue
            at_text = str(raw.get("at") or "").strip()
            parsed = self._parse_datetime(at_text)
            if parsed is None or parsed >= cutoff:
                result[order_id] = raw
        return result

    def _should_retry_failed_order(
        self,
        failed_entry: dict[str, Any],
        *,
        retry_minutes: int,
        now: datetime,
    ) -> bool:
        if retry_minutes <= 0:
            return True
        at_text = str(failed_entry.get("at") or "").strip()
        parsed = self._parse_datetime(at_text)
        if parsed is None:
            return True
        elapsed_seconds = (now - parsed).total_seconds()
        return elapsed_seconds >= (retry_minutes * 60)

    def _mark_failed_order(
        self,
        *,
        failed_store: dict[str, Any],
        order_id: str,
        order_code: str,
        fingerprint: str,
        error: str,
    ) -> None:
        if not order_id:
            return
        failed_store[order_id] = {
            "order_code": str(order_code or "").strip(),
            "fingerprint": str(fingerprint or "").strip(),
            "error": self._short_text(str(error or ""), limit=220),
            "at": now_utc_iso(),
        }

    def _should_notify_pancake_fetch_error(
        self,
        *,
        state: dict[str, Any],
        fingerprint: str,
        now: datetime,
        notify_cooldown_minutes: int,
    ) -> bool:
        if not fingerprint:
            return True
        info = state.get("last_pancake_fetch_error")
        if not isinstance(info, dict):
            return True
        if str(info.get("fingerprint") or "").strip() != fingerprint:
            return True
        notified_at = self._parse_datetime(str(info.get("notified_at") or ""))
        if notified_at is None:
            return True
        elapsed_seconds = (now - notified_at).total_seconds()
        return elapsed_seconds >= max(1, notify_cooldown_minutes) * 60

    def _mark_pancake_fetch_error(
        self,
        *,
        state: dict[str, Any],
        fingerprint: str,
        error: str,
        now: datetime,
        notified: bool,
    ) -> None:
        previous = state.get("last_pancake_fetch_error")
        previous_notified_at = ""
        previous_count = 0
        if isinstance(previous, dict):
            previous_notified_at = str(previous.get("notified_at") or "").strip()
            previous_count = self._to_int(previous.get("count"), fallback=0)
        state["last_pancake_fetch_error"] = {
            "fingerprint": str(fingerprint or "").strip(),
            "error": self._short_text(str(error or ""), limit=260),
            "at": now.isoformat(),
            "notified_at": now.isoformat() if notified else previous_notified_at,
            "count": max(0, previous_count) + 1,
        }

    def _order_fingerprint(self, order: dict[str, Any], cfg: dict[str, Any]) -> str:
        pancake_cfg = cfg.get("pancake", {}) if isinstance(cfg.get("pancake"), dict) else {}
        code_paths = self._as_list(pancake_cfg.get("item_code_paths"))
        qty_paths = self._as_list(pancake_cfg.get("item_quantity_paths"))
        item_paths = self._as_list(pancake_cfg.get("items_paths"))
        method_paths = self._as_list(pancake_cfg.get("payment_method_paths"))
        transferred_paths = self._as_list(pancake_cfg.get("transferred_amount_paths"))
        deposit_paths = self._as_list(pancake_cfg.get("deposit_amount_paths"))
        total_paths = self._as_list(pancake_cfg.get("total_amount_paths"))
        updated_paths = ["updated_at", "updatedAt", "last_update_status_at", "inserted_at", "created_at", "createdAt"]

        if not code_paths:
            code_paths = ["variation_info.custom_id", "variation_info.id", "variation_info.product_id", "sku", "code"]
        if not qty_paths:
            qty_paths = ["quantity", "qty"]
        if not item_paths:
            item_paths = ["items[]"]

        item_signatures: list[str] = []
        for item in self._extract_values(order, item_paths):
            if not isinstance(item, dict):
                continue
            code = str(self._extract_first_value(item, code_paths) or "").strip()
            qty = self._to_int(self._extract_first_value(item, qty_paths), fallback=1)
            if not code:
                continue
            item_signatures.append(f"{self._normalize_sku(code)}:{max(1, qty)}")
        item_signatures.sort()

        payload = {
            "updated_at": str(self._extract_first_value(order, updated_paths) or ""),
            "payment_method": str(self._extract_first_value(order, method_paths) or ""),
            "transferred_amount": str(self._extract_first_value(order, transferred_paths) or ""),
            "deposit_amount": str(self._extract_first_value(order, deposit_paths) or ""),
            "total_amount": str(self._extract_first_value(order, total_paths) or ""),
            "items": item_signatures,
        }
        fingerprint_src = json.dumps(payload, ensure_ascii=True, sort_keys=True)
        return hashlib.sha1(fingerprint_src.encode("utf-8")).hexdigest()

    def _lookup_filters(self, td_cfg: dict[str, Any]) -> dict[str, Any]:
        raw = td_cfg.get("order_lookup_filters", {})
        if isinstance(raw, dict):
            return dict(raw)
        return {}

    def _thai_duong_create_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        td_cfg = cfg.get("thai_duong", {}) if isinstance(cfg.get("thai_duong"), dict) else {}
        endpoint_cfg = td_cfg.get("create_order_endpoint", {})
        if isinstance(endpoint_cfg, dict):
            return endpoint_cfg
        return {"method": "POST", "path": "/api/v1/orders"}

    @staticmethod
    def _default_sync_config() -> dict[str, Any]:
        return {
            "poll": {
                "cursor_overlap_seconds": 120,
                "state_retention_days": 60,
                "max_lookback_hours": 24,
                "manual_order_lookup_hours": 8760,
                "today_only_local": True,
                "auth_error_pause_minutes": 20,
                "failed_order_retry_minutes": 5,
                "pancake_fetch_error_pause_seconds": 300,
                "post_create_lookup_retry_attempts": 4,
                "post_create_lookup_retry_delay_seconds": [0.5, 1.0, 2.0],
            },
            "retry": {
                "max_attempts": 3,
                "backoff_seconds": [2, 5, 10],
            },
            "notify": {
                "notify_on_created": True,
                "notify_on_error": True,
                "notify_on_empty_poll": False,
                "max_error_lines": 10,
                "pancake_fetch_error_notify_cooldown_minutes": 15,
            },
            "pancake": {
                "order_id_paths": ["id"],
                "order_code_paths": ["custom_id", "display_id", "code"],
                "order_created_ts_paths": ["inserted_at_timestamp", "created_at_timestamp"],
                "order_created_at_paths": ["inserted_at", "created_at"],
                "items_paths": ["items[]"],
                "item_code_paths": [
                    "variation_info.product_id",
                    "variation_info.custom_id",
                    "variation_info.id",
                    "variation_info.sku",
                    "variation_info.code",
                    "variation_info.display_id",
                    "variation_info.product_display_id",
                    "sku",
                    "code",
                ],
                "item_color_paths": ["variation_info.color", "color", "variant.color"],
                "item_quantity_paths": ["quantity", "qty"],
                "item_price_paths": ["variation_info.retail_price", "price", "sale_price"],
                "item_name_paths": ["variation_info.name", "name", "product_name"],
                "payment_method_paths": ["payment_method", "paymentType", "payment.type", "paymentMethod"],
                "paid_status_paths": [
                    "payment_status",
                    "paymentStatus",
                    "payment.status",
                    "payment.payment_status",
                    "payment.paymentStatus",
                ],
                "charged_by_card_paths": [
                    "charged_by_card",
                    "chargedByCard",
                    "payment.charged_by_card",
                    "payment.chargedByCard",
                ],
                "payment_note_paths": ["note", "note_internal", "internal_note", "noteInternal"],
                "transferred_amount_paths": [
                    "transferred_amount",
                    "transfer_money",
                    "paid_amount",
                    "codTransferred",
                ],
                "deposit_amount_paths": ["deposit_amount", "deposit", "codTransferred"],
                "exchange_original_amount_paths": [
                    "payment_from_customers_exchange_order",
                    "order_returned.order_to_returned.payment_from_customers_order_returned",
                    "order_returned.order_to_returned.cod",
                ],
                "exchange_remaining_amount_paths": [
                    "cod",
                    "cod_amount",
                    "payment.remaining_amount",
                    "payment.cod",
                ],
                "exchange_marker_paths": [
                    "exchanged_returned_order_ids",
                    "order_returned",
                    "order_returned.order_id_to_returned",
                ],
                "total_amount_paths": [
                    "money_to_collect",
                    "total_price_after_sub_discount",
                    "cod",
                    "total_price",
                    "total",
                ],
                "money_minor_unit_factor": 1,
                "payment_method_transfer_keywords": [
                    "transfer",
                    "chuyen khoan",
                    "thanh toan truoc",
                    "prepaid",
                ],
                "payment_method_deposit_keywords": ["coc", "deposit"],
                "payment_method_cod_keywords": ["cod", "thu ho", "cash on delivery"],
                "paid_status_values": ["paid", "completed", "success", "da thanh toan"],
                "online_payment_method_keywords": [
                    "paypal",
                    "online",
                    "online card",
                    "online_card",
                    "thanh toan online",
                    "card",
                    "paid",
                ],
                "detail_fetch": {
                    "enabled": True,
                },
                "dropo_landing_rule": {
                    "enabled": True,
                    "note_paths": ["note", "note_internal", "internal_note", "noteInternal"],
                    "source_paths": [
                        "ads_source",
                        "adsSource",
                        "source",
                        "source_name",
                        "sourceName",
                        "order_source",
                        "orderSource",
                        "landing_url",
                        "source_url",
                        "url",
                    ],
                    "source_markers": ["Dropo landing", "Dropo", "jcdejc.com", "vayxath.com", "dropo.io"],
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
                "cancel_status_sync": {
                    "enabled": True,
                    "watch_enabled": True,
                    "watch_batch_size": 25,
                    "status_paths": ["status"],
                    "cancelled_statuses": [6],
                    "detail_endpoint": "/shops/{shop_id}/orders/{order_id}",
                },
                "print_note_sync": {
                    "enabled": False,
                    "template": "{thai_duong_order_uid}",
                    "order_uid_paths": [
                        "orderUID",
                        "data.orderUID",
                        "data.data.orderUID",
                        "data.order.orderUID",
                        "result.orderUID",
                    ],
                    "update_endpoint": {
                        "method": "PUT",
                        "path": "/shops/{shop_id}/orders/{order_id}",
                        "note_print_field": "note_print",
                        "mirror_note_field": "",
                        "safe_full_order_update": True,
                        "strict_note_only": True,
                        "verify_after_update": True,
                        "verify_unchanged_fields": [
                            "__items_signature__",
                            "total_price",
                            "total_quantity",
                            "status",
                            "is_empty_cart",
                        ],
                        "extra_payload": {},
                    },
                },
            },
            "thai_duong": {
                "sku_catalog": {
                    "enabled": False,
                    "mapping_path": "config/thai_sku_mapping.json",
                },
                "product_endpoint": {
                    "base_url_env": "THAI_DUONG_API_BASE_URL",
                    "token_env": "THAI_DUONG_API_TOKEN",
                    "token_header": "Authorization",
                    "token_prefix": "Bearer ",
                    "method": "GET",
                    "path": "/api/v1/products/sku",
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
                "order_update_endpoint": {
                    "base_url_env": "THAI_DUONG_API_BASE_URL",
                    "method": "PUT",
                    "path": "/api/v1/orders/{order_id}",
                    "use_session_login": True,
                    "login_path": "/api/v1/auth/login",
                },
                "cancel_status_sync": {
                    "enabled": True,
                    "order_id_paths": ["id", "data.id", "data.data.id", "data.order.id", "result.id"],
                    "order_status_paths": ["orderStatus", "status", "data.orderStatus", "data.status"],
                    "order_status_field": "orderStatus",
                    "intermediate_status": "DRAFT",
                    "cancelled_status": "CANCEL",
                    "already_cancelled_values": ["CANCEL", "CANCELED", "CANCELLED"],
                    "update_endpoint": {
                        "base_url_env": "THAI_DUONG_API_BASE_URL",
                        "method": "PUT",
                        "path": "/api/v1/orders/update-status-order/{order_id}",
                        "use_session_login": True,
                        "login_path": "/api/v1/auth/login",
                    },
                },
                "sale_status_sync": {
                    "enabled": True,
                    "order_id_paths": ["id", "data.id", "data.data.id", "data.order.id", "result.id"],
                    "order_uid_paths": ["orderUID", "data.orderUID", "data.data.orderUID", "data.order.orderUID", "result.orderUID"],
                    "order_status_field": "orderStatus",
                    "order_status_value": "SALE_CONFIRM",
                    "order_confirm_status_field": "",
                    "order_confirm_status_value": "",
                    "need_sale_field": "isNeedSale",
                    "need_sale_value": False,
                    "config_fee_field": "configFee",
                    "config_fee_value": 0,
                    "update_endpoint": {
                        "base_url_env": "THAI_DUONG_API_BASE_URL",
                        "method": "PUT",
                        "path": "/api/v1/orders/update-status-order/{order_id}",
                        "use_session_login": True,
                        "login_path": "/api/v1/auth/login",
                    },
                },
                "payment_sync": {
                    "enabled": True,
                    "post_create_enabled": False,
                    "include_products": False,
                    "update_endpoint": {
                        "base_url_env": "THAI_DUONG_API_BASE_URL",
                        "method": "PUT",
                        "path": "/api/v1/orders/{order_id}",
                        "use_session_login": True,
                        "login_path": "/api/v1/auth/login",
                    },
                },
                "order_content_sync": {
                    "enabled": False,
                    "products_path": "products",
                    "remote_products_path": "products",
                    "item_payload_keys": {
                        "quantity": "quantity",
                        "sku": "sku",
                    },
                    "update_endpoint": {
                        "base_url_env": "THAI_DUONG_API_BASE_URL",
                        "method": "PUT",
                        "path": "/api/v1/orders/{order_id}",
                        "use_session_login": True,
                        "login_path": "/api/v1/auth/login",
                    },
                },
                "reference_filter_field": "",
                "order_reference_paths": ["orderUID", "pancakeOrderId", "referenceCode", "reference", "note"],
                "order_lookup_filters": {},
                "product_mapping": {
                    "product_code_paths": ["sku", "code", "name", "productName", "product.productName"],
                    "product_color_paths": ["color", "colorName"],
                    "product_name_paths": ["name", "productName"],
                    "product_id_paths": ["product.id", "productId", "id"],
                    "variant_list_paths": ["variants[]", "productVariants[]", "children[]"],
                    "variant_code_paths": ["sku", "code", "variantCode", "variantSKU", "variantSku"],
                    "variant_color_paths": ["color", "colorName"],
                    "variant_id_paths": ["id", "variantId"],
                    "variant_name_paths": ["name", "variantName"],
                },
                "payload_fields": {
                    "reference_order_id_path": "orderUID",
                    "pancake_order_id_path": "pancakeOrderId",
                    "order_code_path": "",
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
                    "copy_from_order": {},
                },
                "item_payload_keys": {
                    "quantity": "quantity",
                    "sku": "sku",
                },
            },
        }

    @staticmethod
    def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in patch.items():
            if (
                key in merged
                and isinstance(merged[key], dict)
                and isinstance(value, dict)
            ):
                merged[key] = PancakeToThaiDuongSyncService._deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _round_money(value: float) -> float:
        rounded = round(float(value), 2)
        if abs(rounded - round(rounded)) < 1e-9:
            return float(int(round(rounded)))
        return rounded

    @staticmethod
    def _sum_items(items: list[dict[str, Any]]) -> float | None:
        total = 0.0
        found = False
        for item in items:
            if not isinstance(item, dict):
                continue
            qty = PancakeToThaiDuongSyncService._to_int(item.get("quantity"), fallback=0)
            unit_price = PancakeToThaiDuongSyncService._to_optional_float(item.get("unit_price"))
            if qty <= 0 or unit_price is None:
                continue
            found = True
            total += float(qty) * float(unit_price)
        if not found:
            return None
        return total

    @staticmethod
    def _normalize_reference(value: Any) -> str:
        return re.sub(r"[^A-Za-z0-9]", "", str(value or "").strip()).upper()

    @staticmethod
    def _hash_text(value: str) -> str:
        normalized = " ".join(str(value or "").lower().split())
        if not normalized:
            return ""
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_sku(value: Any) -> str:
        folded = PancakeToThaiDuongSyncService._normalize_compare_text(str(value or ""))
        return re.sub(r"[^a-z0-9]", "", folded).upper()

    @staticmethod
    def _normalize_color(value: Any, alias_map: dict[str, str]) -> str:
        normalized = PancakeToThaiDuongSyncService._normalize_compare_text(str(value or ""))
        if not normalized:
            return ""
        return alias_map.get(normalized, normalized)

    @staticmethod
    def _normalize_compare_text(value: str) -> str:
        folded = unicodedata.normalize("NFD", str(value or "").lower())
        no_accents = "".join(ch for ch in folded if unicodedata.category(ch) != "Mn").replace("đ", "d")
        return re.sub(r"[\s\-_]+", "", no_accents).strip()

    @staticmethod
    def _is_permission_error(error: Exception) -> bool:
        text = str(error or "").casefold()
        return any(
            marker in text
            for marker in (
                "do not have permission",
                "permission to update",
                "không có quyền",
                "khong co quyen",
                "forbidden",
                '"status":403',
            )
        )

    @staticmethod
    def _is_sku_not_found_map_error(error: Exception) -> bool:
        text = PancakeToThaiDuongSyncService._normalize_compare_text(str(error or ""))
        return "khongtimthaysku" in text

    @staticmethod
    def _to_keyword_set(value: Any) -> set[str]:
        items: list[Any]
        if isinstance(value, list):
            items = list(value)
        elif value is None:
            items = []
        else:
            items = [value]
        result: set[str] = set()
        for item in items:
            normalized = PancakeToThaiDuongSyncService._normalize_compare_text(str(item))
            if normalized:
                result.add(normalized)
        return result

    @staticmethod
    def _to_int(value: Any, fallback: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _short_text(value: str, limit: int = 260) -> str:
        normalized = " ".join(str(value or "").split())
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3] + "..."

    @staticmethod
    def _to_optional_float(value: Any) -> float | None:
        text = str(value or "").strip()
        if not text:
            return None
        cleaned = text.replace(",", "").replace(" ", "")
        cleaned = re.sub(r"[^\d\.\-]", "", cleaned)
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None

    @staticmethod
    def _has_meaningful_value(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, (list, dict, tuple, set)):
            return bool(value)
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        return text not in {"", "0", "false", "none", "null"}

    @staticmethod
    def _scale_money_to_major_unit(value: float | None, factor: int) -> float | None:
        if value is None:
            return None
        if factor <= 1:
            return float(value)
        return float(value) / float(factor)

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []

    @staticmethod
    def _as_float_list(value: Any) -> list[float]:
        items: list[Any]
        if isinstance(value, list):
            items = list(value)
        elif isinstance(value, str) and value.strip():
            items = [part.strip() for part in value.split(",")]
        else:
            items = []
        result: list[float] = []
        for item in items:
            try:
                numeric = float(item)
            except (TypeError, ValueError):
                continue
            result.append(max(0.0, numeric))
        return result

    def _extract_first_value(self, payload: dict[str, Any], paths: list[str]) -> Any:
        for path in paths:
            for value in self._extract_values(payload, [path]):
                if value is None:
                    continue
                if isinstance(value, str) and not value.strip():
                    continue
                return value
        return None

    def _extract_values(self, payload: Any, paths: list[str]) -> list[Any]:
        results: list[Any] = []
        for path in paths:
            tokens = [token.strip() for token in str(path).split(".") if token.strip()]
            results.extend(self._walk_path(payload, tokens))
        compact: list[Any] = []
        for item in results:
            if isinstance(item, list):
                compact.extend(item)
            else:
                compact.append(item)
        return compact

    def _walk_path(self, current: Any, tokens: list[str]) -> list[Any]:
        if not tokens:
            return [current]
        token = tokens[0]
        is_list = token.endswith("[]")
        key = token[:-2] if is_list else token
        if isinstance(current, dict):
            if key not in current:
                return []
            next_value = current.get(key)
            if is_list:
                if not isinstance(next_value, list):
                    return []
                values: list[Any] = []
                for item in next_value:
                    values.extend(self._walk_path(item, tokens[1:]))
                return values
            return self._walk_path(next_value, tokens[1:])
        if isinstance(current, list):
            values: list[Any] = []
            for item in current:
                values.extend(self._walk_path(item, tokens))
            return values
        return []

    @staticmethod
    def _set_path(payload: dict[str, Any], path: str, value: Any) -> None:
        raw = str(path or "").strip()
        if not raw:
            return
        tokens: list[str] = []
        if "[" in raw and "]" in raw and "." not in raw:
            head = raw.split("[", 1)[0]
            tail = raw[len(head) :]
            if head:
                tokens.append(head)
            chunk = ""
            for ch in tail:
                if ch in "[]":
                    if chunk:
                        tokens.append(chunk)
                        chunk = ""
                    continue
                chunk += ch
            if chunk:
                tokens.append(chunk)
        else:
            tokens = [token.strip() for token in raw.split(".") if token.strip()]
        if not tokens:
            return
        current: dict[str, Any] = payload
        for token in tokens[:-1]:
            child = current.get(token)
            if not isinstance(child, dict):
                child = {}
                current[token] = child
            current = child
        current[tokens[-1]] = value

    @staticmethod
    def _parse_datetime(value: str) -> datetime | None:
        raw = str(value or "").strip()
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

    def _resolve_timezone(self) -> timezone | ZoneInfo:
        try:
            return ZoneInfo(self.settings.app_timezone)
        except Exception:  # noqa: BLE001
            return timezone(timedelta(hours=7))

    def _day_start_local_unix(self, now_utc: datetime) -> int:
        tzinfo = self._resolve_timezone()
        local_now = now_utc.astimezone(tzinfo)
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(day_start.timestamp())

    @staticmethod
    def _is_auth_error(error: Exception) -> bool:
        text = str(error or "").lower()
        return "(401)" in text or "unauthorized" in text or "statuscode\":401" in text
