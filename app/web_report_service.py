from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import re
from threading import Lock
import time
from typing import Any
from zoneinfo import ZoneInfo

from app.meta_ads_client import MetaAdsClient
from app.pancake_pos_client import PancakePosClient
from app.reconcile_cod_sheet_service import ReconcileCodSheetService
from app.settings import Settings
from app.thai_duong_cod_client import ThaiDuongCodClient
from app.utils import load_json, now_utc_iso


class WebReportService:
    """Aggregate order/reporting data for the web dashboard."""

    # Pancake's orders endpoint filters by creation time. A sale can be
    # confirmed after creation, so revenue needs a short history window to
    # find confirmations that happened inside the selected report period.
    REVENUE_LOOKBACK_DAYS = 30
    PNL_COGS_RATE = 0.16
    PNL_SALARY_VND = 16_700_000
    PNL_WAREHOUSE_SHIPPING_VND = 500_000
    PNL_SOFTWARE_VND = 530_000

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        pancake_client: PancakePosClient,
        meta_client: MetaAdsClient | None = None,
        thai_duong_client: ThaiDuongCodClient | None = None,
        *,
        use_reconcile_data: bool = True,
        include_boston_matrix: bool = False,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.pancake = pancake_client
        self.meta = meta_client
        self.thai_duong = thai_duong_client
        self.use_reconcile_data = bool(use_reconcile_data)
        self.include_boston_matrix = bool(include_boston_matrix)
        self._cache_lock = Lock()
        self._snapshot_build_lock = Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._cashflow_refs_cache: tuple[float, set[str]] | None = None
        self._thai_duong_orders_cache: tuple[float, list[dict[str, Any]] | None] | None = None
        self._last_ads_insight_rows: list[dict[str, Any]] | None = None

    def get_snapshot(self, start_date: date, end_date: date | None = None) -> dict[str, Any]:
        period_start, period_end = self._normalize_period(start_date, end_date)
        key = f"{period_start.isoformat()}::{period_end.isoformat()}"
        now_ts = time.time()
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                cached_ts, payload = cached
                if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                    return payload

        # Prevent concurrent tabs from multiplying live API calls for one period.
        with self._snapshot_build_lock:
            now_ts = time.time()
            with self._cache_lock:
                cached = self._cache.get(key)
                if cached is not None:
                    cached_ts, payload = cached
                    if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                        return payload
            payload = self._build_snapshot(period_start, period_end)
            with self._cache_lock:
                self._cache[key] = (time.time(), payload)
            return payload

    @staticmethod
    def _normalize_period(start_date: date, end_date: date | None) -> tuple[date, date]:
        if end_date is None:
            return start_date, start_date
        if end_date < start_date:
            return end_date, start_date
        return start_date, end_date

    def get_pnl(self, as_of_date: date | None = None) -> dict[str, Any]:
        """Build JC P&L from realtime ads cost and settled cash received."""
        as_of = as_of_date or datetime.now(self._resolve_timezone()).date()
        period_start, period_end = self._pnl_period(as_of)
        key = f"pnl::{period_start.isoformat()}::{period_end.isoformat()}"
        now_ts = time.time()
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                cached_ts, payload = cached
                if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                    return payload

        with self._snapshot_build_lock:
            now_ts = time.time()
            with self._cache_lock:
                cached = self._cache.get(key)
                if cached is not None:
                    cached_ts, payload = cached
                    if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                        return payload

            status_cfg = self._load_status_map_config()
            ads_spend_vnd, _fb_ig_spend_vnd, _dropo_spend_vnd, _dropo_configured = (
                self._fetch_ads_spend_breakdown_vnd(
                    start_date=period_start,
                    end_date=period_end,
                    status_cfg=status_cfg,
                )
            )
            cash_received = self._load_pnl_cash_received(
                start_date=period_start,
                end_date=period_end,
            )
            reconcile_costs = self._load_pnl_reconcile_costs(
                start_date=period_start,
                end_date=period_end,
            )
            received_vnd = max(0, int(round(float(cash_received.get("vnd_total") or 0))))
            received_thb = max(0.0, float(cash_received.get("thb_total") or 0.0))
            ads_spend_vnd = max(0, int(ads_spend_vnd))
            cogs_vnd = int(round(float(received_vnd) * self.PNL_COGS_RATE))
            reconcile_column_h_vnd = max(0, int(reconcile_costs.get("column_h_vnd") or 0))
            reconcile_column_j_vnd = max(0, int(reconcile_costs.get("column_j_vnd") or 0))
            total_fixed_costs_vnd = (
                cogs_vnd
                + self.PNL_SALARY_VND
                + ads_spend_vnd
                + reconcile_column_h_vnd
                + reconcile_column_j_vnd
                + self.PNL_WAREHOUSE_SHIPPING_VND
                + self.PNL_SOFTWARE_VND
            )
            pnl_vnd = received_vnd - total_fixed_costs_vnd
            ads_cost_percent = self._calculate_cost_percent(received_vnd, ads_spend_vnd)
            pnl_margin_percent = (
                round(float(pnl_vnd) / float(received_vnd) * 100.0, 2)
                if received_vnd > 0
                else 0.0
            )
            payload = {
                "ok": True,
                "as_of_date": as_of.isoformat(),
                "period": {
                    "start_date": period_start.isoformat(),
                    "end_date": period_end.isoformat(),
                    "label": f"{period_start.strftime('%d-%m-%Y')} → {period_end.strftime('%d-%m-%Y')}",
                },
                "actual_received_thb": round(received_thb, 2),
                "actual_received_thb_text": self._fmt_thb_amount(received_thb),
                "actual_received_vnd": received_vnd,
                "actual_received_vnd_text": self._fmt_vnd_amount(received_vnd),
                "ads_spend_vnd": ads_spend_vnd,
                "ads_spend_vnd_text": self._fmt_vnd_amount(ads_spend_vnd),
                "ads_cost_percent": ads_cost_percent,
                "ads_cost_percent_text": self._fmt_percent(ads_cost_percent),
                "cogs_rate": self.PNL_COGS_RATE,
                "cogs_vnd": cogs_vnd,
                "cogs_vnd_text": self._fmt_vnd_amount(cogs_vnd),
                "salary_vnd": self.PNL_SALARY_VND,
                "salary_vnd_text": self._fmt_vnd_amount(self.PNL_SALARY_VND),
                "reconcile_column_h_vnd": reconcile_column_h_vnd,
                "reconcile_column_h_vnd_text": self._fmt_vnd_amount(reconcile_column_h_vnd),
                "reconcile_column_j_vnd": reconcile_column_j_vnd,
                "reconcile_column_j_vnd_text": self._fmt_vnd_amount(reconcile_column_j_vnd),
                "warehouse_shipping_vnd": self.PNL_WAREHOUSE_SHIPPING_VND,
                "warehouse_shipping_vnd_text": self._fmt_vnd_amount(self.PNL_WAREHOUSE_SHIPPING_VND),
                "software_vnd": self.PNL_SOFTWARE_VND,
                "software_vnd_text": self._fmt_vnd_amount(self.PNL_SOFTWARE_VND),
                "total_costs_vnd": total_fixed_costs_vnd,
                "total_costs_vnd_text": self._fmt_vnd_amount(total_fixed_costs_vnd),
                "pnl_vnd": pnl_vnd,
                "pnl_vnd_text": self._fmt_vnd_amount(pnl_vnd),
                "pnl_margin_percent": pnl_margin_percent,
                "pnl_margin_percent_text": self._fmt_percent(pnl_margin_percent),
                "reconcile_session_count": int(cash_received.get("session_count") or 0),
            }
            with self._cache_lock:
                self._cache[key] = (time.time(), payload)
            return payload

    def _load_pnl_reconcile_costs(self, *, start_date: date, end_date: date) -> dict[str, Any]:
        """Read Doi-soat columns H/J for the P&L settlement period."""
        service = ReconcileCodSheetService(settings=self.settings, logger=self.logger)
        return service.load_doi_soat_cost_totals(start_date, end_date)

    @staticmethod
    def _pnl_period(as_of_date: date) -> tuple[date, date]:
        if as_of_date.month == 1:
            previous_year, previous_month = as_of_date.year - 1, 12
        else:
            previous_year, previous_month = as_of_date.year, as_of_date.month - 1
        period_start = date(previous_year, previous_month, 26)
        period_end = min(as_of_date, date(as_of_date.year, as_of_date.month, 25))
        return period_start, period_end

    def _load_pnl_cash_received(self, *, start_date: date, end_date: date) -> dict[str, Any]:
        """Sum the latest stored reconciliation session for each settlement date."""
        live_summary = self._load_pnl_cash_received_from_history(
            start_date=start_date,
            end_date=end_date,
        )
        if live_summary is not None:
            return live_summary

        thb_total = 0.0
        vnd_total = 0.0
        session_count = 0
        rate = max(0.0, float(self.settings.report_thb_to_vnd_rate))
        for settlement_date in self._iter_dates(start_date, end_date):
            run_payload = self._load_latest_reconcile_run_for_date(settlement_date)
            if not isinstance(run_payload, dict):
                continue
            totals = run_payload.get("conclusion_totals")
            if not isinstance(totals, dict):
                continue
            session_thb = self._to_optional_float(totals.get("thb_total"))
            session_vnd = self._to_optional_float(totals.get("vnd_total"))
            if session_thb is None and session_vnd is None:
                continue
            session_thb = float(session_thb or 0.0)
            session_vnd = float(session_vnd or 0.0)
            if session_thb <= 0 and session_vnd > 0 and rate > 0:
                session_thb = session_vnd / rate
            if session_vnd <= 0 and session_thb > 0 and rate > 0:
                session_vnd = session_thb * rate
            thb_total += session_thb
            vnd_total += session_vnd
            if abs(session_thb) > 1e-9 or abs(session_vnd) > 1e-9:
                session_count += 1
        return {
            "thb_total": round(thb_total, 2),
            "vnd_total": round(vnd_total, 2),
            "session_count": session_count,
        }

    def _load_pnl_cash_received_from_history(
        self,
        *,
        start_date: date,
        end_date: date,
    ) -> dict[str, Any] | None:
        if self.thai_duong is None or not hasattr(self.thai_duong, "fetch_settlement_history"):
            return None
        try:
            history, _source = self.thai_duong.fetch_settlement_history(start_date, end_date)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc lich su phien doi soat cho P&L: %s", exc)
            return None
        if not isinstance(history, list):
            return None

        thb_total = 0.0
        vnd_total = 0.0
        session_count = 0
        rate = max(0.0, float(self.settings.report_thb_to_vnd_rate))
        for settlement in history:
            if not isinstance(settlement, dict):
                continue
            settlement_date = self._extract_settlement_date(settlement)
            if settlement_date is None or not (start_date <= settlement_date <= end_date):
                continue
            session_thb = self._to_optional_float(
                self._extract_first_text(
                    settlement,
                    ("conclusion", "ket_luan_doi_soat_thb", "codRemain", "cod_remain"),
                )
            )
            session_vnd = self._to_optional_float(
                self._extract_first_text(
                    settlement,
                    ("conclusionVND", "conclusionVnd", "ket_luan_doi_soat_vnd"),
                )
            )
            if session_thb is None and session_vnd is None:
                continue
            session_thb = float(session_thb or 0.0)
            session_vnd = float(session_vnd or 0.0)
            if session_thb <= 0 and session_vnd > 0 and rate > 0:
                session_thb = session_vnd / rate
            if session_vnd <= 0 and session_thb > 0 and rate > 0:
                session_vnd = session_thb * rate
            thb_total += session_thb
            vnd_total += session_vnd
            if abs(session_thb) > 1e-9 or abs(session_vnd) > 1e-9:
                session_count += 1
        return {
            "thb_total": round(thb_total, 2),
            "vnd_total": round(vnd_total, 2),
            "session_count": session_count,
        }

    def _build_snapshot(self, start_date: date, end_date: date) -> dict[str, Any]:
        tz = self._resolve_timezone()
        status_cfg = self._load_status_map_config()
        waiting_codes = self._to_int_set(status_cfg.get("waiting_status_codes", []))
        waiting_labels = self._to_text_set(status_cfg.get("waiting_status_labels", ["chờ hàng", "cho hang"]))
        returning_codes = self._to_int_set(status_cfg.get("returning_status_codes", []))
        returning_labels = self._to_text_set(status_cfg.get("returning_status_labels", ["đang hoàn", "hoàn"]))
        shipping_codes = self._to_int_set(status_cfg.get("shipping_status_codes", [2]))
        shipping_labels = self._to_text_set(status_cfg.get("shipping_status_labels", ["đã gửi hàng", "dang giao"]))
        revenue_codes = self._to_int_set(status_cfg.get("revenue_status_codes", []))
        revenue_labels = self._to_text_set(status_cfg.get("revenue_status_labels", []))
        status_code_labels = self._build_status_code_label_map(status_cfg)
        brand_rules = status_cfg.get("brand_rules", [])

        orders, _aggs = self._fetch_orders_and_aggs(start_date=start_date, end_date=end_date)
        if not isinstance(orders, list):
            orders = []
        orders = [item for item in orders if isinstance(item, dict)]

        total_orders = 0
        confirmed_order_count = 0
        waiting_orders_count = 0
        returning_orders_count = 0
        shipping_orders_count = 0
        waiting_value_minor = 0
        returning_value_minor = 0
        shipping_value_minor = 0
        order_value_total_minor = 0
        missing_line_count = 0
        missing_quantity = 0
        size_totals: dict[str, int] = {}
        missing_products: set[str] = set()
        order_value_minor_by_ref: dict[str, int] = {}
        pancake_status_code_by_ref: dict[str, int] = {}
        revenue_order_keys: set[str] = set()

        waiting_orders: list[dict[str, Any]] = []
        returning_orders: list[dict[str, Any]] = []
        shipping_orders: list[dict[str, Any]] = []
        brands: dict[str, dict[str, Any]] = {}
        source_totals: dict[str, dict[str, int]] = {
            "fb_ig": {"order_count": 0, "revenue_total_minor": 0},
            "dropo": {"order_count": 0, "revenue_total_minor": 0},
            "other": {"order_count": 0, "revenue_total_minor": 0},
        }
        for order_index, order in enumerate(orders):
            order_ref = self._extract_order_ref(order)
            order_created_dt = self._extract_order_datetime(order, tz=tz)
            is_order_in_period = self._is_order_created_in_period(
                order_created_dt,
                start_date=start_date,
                end_date=end_date,
            )
            if is_order_in_period:
                total_orders += 1

            order_status_code = self._extract_status_code(order)
            order_status_label = self._extract_status_label(
                order,
                status_code=order_status_code,
                status_code_labels=status_code_labels,
            )
            order_confirmation_dt = self._extract_order_confirmation_datetime(
                order,
                tz=tz,
                revenue_codes=revenue_codes,
                revenue_labels=revenue_labels,
            )
            is_revenue_eligible = self._is_revenue_eligible_status(
                code=order_status_code,
                label=order_status_label,
                revenue_codes=revenue_codes,
                revenue_labels=revenue_labels,
            )
            if is_revenue_eligible and order_confirmation_dt is not None:
                is_revenue_eligible = start_date <= order_confirmation_dt.date() <= end_date
            elif is_revenue_eligible:
                # Live Pancake rows can omit status history. In that case the
                # order creation date is the only safe period fallback.
                is_revenue_eligible = is_order_in_period
            if is_order_in_period and order_status_code is not None:
                for ref in self._extract_order_identity_refs(order, fallback_ref=order_ref):
                    normalized_ref_key = self._normalize_text(ref)
                    if normalized_ref_key:
                        pancake_status_code_by_ref[normalized_ref_key] = order_status_code
            order_total_minor = self._extract_order_total_minor(order)
            source_key = self._classify_order_source(order)
            source_bucket = source_totals[source_key]
            revenue_order_key = self._order_dedupe_key(
                order,
                fallback_ref=order_ref,
                fallback_index=order_index,
            )
            # Pancake's revenue KPI does not count confirmed rows with no
            # collectible amount (for example prepaid/free orders with cod=0).
            is_new_revenue_order = (
                is_revenue_eligible
                and order_total_minor > 0
                and revenue_order_key not in revenue_order_keys
            )
            if is_new_revenue_order:
                revenue_order_keys.add(revenue_order_key)
                confirmed_order_count += 1
                order_value_total_minor += order_total_minor
                source_bucket["order_count"] += 1
                source_bucket["revenue_total_minor"] += order_total_minor
            normalized_order_ref = self._normalize_text(order_ref)
            if is_order_in_period and normalized_order_ref:
                existing_value = self._to_int(order_value_minor_by_ref.get(normalized_order_ref))
                if order_total_minor > existing_value:
                    order_value_minor_by_ref[normalized_order_ref] = order_total_minor
            brand_name, brand_slug = self._extract_brand(order, brand_rules=brand_rules)
            is_waiting = self._is_waiting_status(
                code=order_status_code,
                label=order_status_label,
                waiting_codes=waiting_codes,
                waiting_labels=waiting_labels,
            )
            is_returning = self._is_returning_status(
                code=order_status_code,
                label=order_status_label,
                returning_codes=returning_codes,
                returning_labels=returning_labels,
            )
            is_shipping = self._is_shipping_status(
                code=order_status_code,
                label=order_status_label,
                shipping_codes=shipping_codes,
                shipping_labels=shipping_labels,
            )
            if is_order_in_period and is_returning:
                returning_orders_count += 1
                returning_value_minor += order_total_minor
                returning_orders.append(
                    {
                        "order_ref": order_ref,
                        "brand_name": brand_name,
                        "brand_slug": brand_slug,
                        "status_code": order_status_code,
                        "status_label": order_status_label,
                        "created_at": self._format_dt(order_created_dt, tz=tz),
                        "created_ts": self._to_ts(order_created_dt),
                        "order_total_minor": order_total_minor,
                        "order_total_text": self._fmt_currency(order_total_minor),
                    }
                )
            if is_order_in_period and is_shipping:
                shipping_orders_count += 1
                shipping_value_minor += order_total_minor
                shipping_orders.append(
                    {
                        "order_ref": order_ref,
                        "brand_name": brand_name,
                        "brand_slug": brand_slug,
                        "status_code": order_status_code,
                        "status_label": order_status_label,
                        "created_at": self._format_dt(order_created_dt, tz=tz),
                        "created_ts": self._to_ts(order_created_dt),
                        "order_total_minor": order_total_minor,
                        "order_total_text": self._fmt_currency(order_total_minor),
                    }
                )
            if not is_order_in_period and not is_revenue_eligible:
                continue

            brand_bucket = brands.setdefault(
                brand_slug,
                {
                    "brand_name": brand_name,
                    "brand_slug": brand_slug,
                    "total_orders": 0,
                    "closed_orders": 0,
                    "total_value_minor": 0,
                    "waiting_orders": 0,
                    "waiting_value_minor": 0,
                    "missing_line_count": 0,
                    "missing_quantity": 0,
                    "size_totals": {},
                    "sku_rows": {},
                },
            )
            if is_order_in_period:
                brand_bucket["total_orders"] = self._to_int(brand_bucket.get("total_orders")) + 1
            if is_new_revenue_order:
                brand_bucket["total_value_minor"] = self._to_int(brand_bucket.get("total_value_minor")) + order_total_minor
            if is_new_revenue_order:
                brand_bucket["closed_orders"] = self._to_int(brand_bucket.get("closed_orders")) + 1
            if not is_order_in_period or not is_waiting:
                continue

            waiting_orders_count += 1
            waiting_value_minor += order_total_minor
            brand_bucket["waiting_orders"] = self._to_int(brand_bucket.get("waiting_orders")) + 1
            brand_bucket["waiting_value_minor"] = self._to_int(brand_bucket.get("waiting_value_minor")) + order_total_minor

            order_items = order.get("items", [])
            if not isinstance(order_items, list):
                order_items = []

            line_skus: list[str] = []
            for item in order_items:
                if not isinstance(item, dict):
                    continue
                quantity = max(1, self._to_int(item.get("quantity"), fallback=1))
                size = self._extract_item_size(item)
                color = self._extract_item_color(item)
                sku = self._extract_item_sku(item)
                unit_price_minor = self._extract_item_unit_price_minor(item)
                line_value_minor = max(0, quantity * unit_price_minor)
                normalized_sku = sku or "UNKNOWN"
                line_skus.append(normalized_sku)
                missing_products.add(normalized_sku)

                missing_line_count += 1
                missing_quantity += quantity
                size_totals[size] = self._to_int(size_totals.get(size)) + quantity

                brand_bucket["missing_line_count"] = self._to_int(brand_bucket.get("missing_line_count")) + 1
                brand_bucket["missing_quantity"] = self._to_int(brand_bucket.get("missing_quantity")) + quantity
                brand_sizes = brand_bucket.get("size_totals")
                if not isinstance(brand_sizes, dict):
                    brand_sizes = {}
                    brand_bucket["size_totals"] = brand_sizes
                brand_sizes[size] = self._to_int(brand_sizes.get(size)) + quantity

                row_key = f"{normalized_sku}|{color}"
                sku_rows = brand_bucket.get("sku_rows")
                if not isinstance(sku_rows, dict):
                    sku_rows = {}
                    brand_bucket["sku_rows"] = sku_rows
                row = sku_rows.get(row_key)
                if not isinstance(row, dict):
                    row = {
                        "sku": normalized_sku,
                        "color": color,
                        "sizes": {},
                        "missing_line_count": 0,
                        "missing_quantity": 0,
                        "value_minor": 0,
                        "order_refs": [],
                    }
                    sku_rows[row_key] = row
                row["missing_line_count"] = self._to_int(row.get("missing_line_count")) + 1
                row["missing_quantity"] = self._to_int(row.get("missing_quantity")) + quantity
                row["value_minor"] = self._to_int(row.get("value_minor")) + line_value_minor
                row_sizes = row.get("sizes")
                if not isinstance(row_sizes, dict):
                    row_sizes = {}
                    row["sizes"] = row_sizes
                row_sizes[size] = self._to_int(row_sizes.get(size)) + quantity
                refs = row.get("order_refs")
                if not isinstance(refs, list):
                    refs = []
                    row["order_refs"] = refs
                if order_ref and order_ref not in refs:
                    refs.append(order_ref)

            waiting_orders.append(
                {
                    "order_ref": order_ref,
                    "brand_name": brand_name,
                    "brand_slug": brand_slug,
                    "status_code": order_status_code,
                    "status_label": order_status_label,
                    "created_at": self._format_dt(order_created_dt, tz=tz),
                    "created_ts": self._to_ts(order_created_dt),
                    "order_total_minor": order_total_minor,
                    "order_total_text": self._fmt_currency(order_total_minor),
                    "item_count": len(order_items),
                    "missing_skus": sorted(set(line_skus)),
                }
            )

        waiting_orders.sort(key=lambda item: self._to_int(item.get("created_ts")), reverse=True)
        returning_orders.sort(key=lambda item: self._to_int(item.get("created_ts")), reverse=True)
        shipping_orders.sort(key=lambda item: self._to_int(item.get("created_ts")), reverse=True)
        if self.use_reconcile_data:
            reconcile_summary = self._load_reconcile_period_summary(
                start_date=start_date,
                end_date=end_date,
                status_cfg=status_cfg,
                pancake_status_code_by_ref=pancake_status_code_by_ref,
            )
            thai_duong_order_pending_reconcile = self._load_thai_duong_order_pending_reconcile_rows(
                start_date=start_date,
                end_date=end_date,
                status_cfg=status_cfg,
                pancake_status_code_by_ref=pancake_status_code_by_ref,
                order_value_minor_by_ref=order_value_minor_by_ref,
                tz=tz,
            )
            if thai_duong_order_pending_reconcile is None:
                pending_reconcile = reconcile_summary.get("pending_rows", [])
            else:
                pending_reconcile = thai_duong_order_pending_reconcile
            thai_duong_order_reconcile_received = self._load_thai_duong_order_reconcile_received_rows(
                start_date=start_date,
                end_date=end_date,
                status_cfg=status_cfg,
                order_value_minor_by_ref=order_value_minor_by_ref,
                tz=tz,
            )
            if thai_duong_order_reconcile_received is None:
                reconcile_received = reconcile_summary.get("received_rows", [])
            else:
                reconcile_received = thai_duong_order_reconcile_received
        else:
            # Ruza is a separate Pancake/Meta profile and does not flow through Thai Duong.
            pending_reconcile = []
            reconcile_received = []
        pending_reconcile_orders = self._count_unique_reconcile_order_refs(pending_reconcile)
        reconcile_received_orders = self._count_unique_reconcile_order_refs(reconcile_received)
        pending_reconcile_value_minor = self._sum_reconcile_rows_value_minor(
            pending_reconcile,
            order_value_minor_by_ref=order_value_minor_by_ref,
        )
        reconcile_received_value_minor = self._sum_reconcile_rows_value_minor(
            reconcile_received,
            order_value_minor_by_ref=order_value_minor_by_ref,
        )
        # Pancake aggs includes orders that are still "Mới" or "Chờ xác nhận".
        # Revenue must follow the confirmed-order rule used by Pancake's sales report.
        revenue_total_minor = max(0, order_value_total_minor)
        revenue_total_thb = self._minor_to_thb_major(revenue_total_minor)
        revenue_total_vnd = self._thb_to_vnd(revenue_total_thb)
        ads_spend_vnd, fb_ig_spend_vnd, dropo_spend_vnd, dropo_spend_configured = (
            self._fetch_ads_spend_breakdown_vnd(
                start_date=start_date,
                end_date=end_date,
                status_cfg=status_cfg,
            )
        )
        boston_matrix = (
            self._build_boston_matrix(self._last_ads_insight_rows or [])
            if self.include_boston_matrix
            else []
        )
        roas = self._calculate_roas(revenue_total_vnd, ads_spend_vnd)
        ads_cost_percent = self._calculate_cost_percent(revenue_total_vnd, ads_spend_vnd)
        source_breakdown = self._build_source_breakdown(
            source_totals=source_totals,
            fb_ig_spend_vnd=fb_ig_spend_vnd,
            dropo_spend_vnd=dropo_spend_vnd,
            dropo_spend_configured=dropo_spend_configured,
        )

        brand_overview: list[dict[str, Any]] = []
        brand_detail: dict[str, Any] = {}
        for bucket in sorted(brands.values(), key=lambda item: str(item.get("brand_name", "")).lower()):
            size_summary = self._serialize_size_totals(bucket.get("size_totals"))
            sku_rows_obj = bucket.get("sku_rows")
            sku_rows: list[dict[str, Any]] = []
            if isinstance(sku_rows_obj, dict):
                sku_rows = sorted(
                    (
                        {
                            "sku": str(row.get("sku", "")).strip() or "UNKNOWN",
                            "color": str(row.get("color", "")).strip() or "Khác",
                            "sizes": self._normalize_size_map(row.get("sizes")),
                            "missing_line_count": self._to_int(row.get("missing_line_count")),
                            "missing_quantity": self._to_int(row.get("missing_quantity")),
                            "value_minor": self._to_int(row.get("value_minor")),
                            "value_text": self._fmt_currency(self._to_int(row.get("value_minor"))),
                            "order_refs": sorted(
                                {
                                    str(ref).strip()
                                    for ref in (row.get("order_refs") if isinstance(row.get("order_refs"), list) else [])
                                    if str(ref).strip()
                                }
                            ),
                        }
                        for row in sku_rows_obj.values()
                        if isinstance(row, dict)
                    ),
                    key=lambda row: (self._to_int(row.get("missing_quantity")), str(row.get("sku", ""))),
                    reverse=True,
                )
            brand_record = {
                "brand_name": str(bucket.get("brand_name", "")).strip() or "Khác",
                "brand_slug": str(bucket.get("brand_slug", "")).strip() or "khac",
                "total_orders": self._to_int(bucket.get("total_orders")),
                "closed_orders": self._to_int(bucket.get("closed_orders")),
                "total_value_minor": self._to_int(bucket.get("total_value_minor")),
                "total_value_text": self._fmt_currency(self._to_int(bucket.get("total_value_minor"))),
                "waiting_orders": self._to_int(bucket.get("waiting_orders")),
                "waiting_value_minor": self._to_int(bucket.get("waiting_value_minor")),
                "waiting_value_text": self._fmt_currency(self._to_int(bucket.get("waiting_value_minor"))),
                "missing_line_count": self._to_int(bucket.get("missing_line_count")),
                "missing_quantity": self._to_int(bucket.get("missing_quantity")),
                "size_summary": size_summary,
                "top_skus": sku_rows[:10],
            }
            brand_overview.append(brand_record)
            brand_detail[brand_record["brand_slug"]] = {
                **brand_record,
                "sku_rows": sku_rows,
            }

        is_single_day = start_date == end_date
        period_label = (
            start_date.strftime("%d-%m-%Y")
            if is_single_day
            else f"{start_date.strftime('%d-%m-%Y')} → {end_date.strftime('%d-%m-%Y')}"
        )
        payload = {
            "ok": True,
            "report_date": start_date.isoformat() if is_single_day else f"{start_date.isoformat()}..{end_date.isoformat()}",
            "timezone": self.settings.app_timezone,
            "generated_at": now_utc_iso(),
            "period": {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "is_single_day": is_single_day,
                "label": period_label,
            },
            "currency": {
                "base": "THB",
                "quote": "VND",
                "rate": float(self.settings.report_thb_to_vnd_rate),
                "minor_unit_factor": int(self.settings.report_thb_minor_unit_factor),
            },
            "metrics": {
                "total_orders": total_orders,
                "closed_orders": confirmed_order_count,
                "revenue_total_minor": revenue_total_minor,
                "revenue_total_text": self._fmt_currency(revenue_total_minor),
                "revenue_total_thb": revenue_total_thb,
                "revenue_total_vnd": revenue_total_vnd,
                "revenue_total_thb_text": self._fmt_thb_amount(revenue_total_thb),
                "revenue_total_vnd_text": self._fmt_vnd_amount(revenue_total_vnd),
                "ads_spend_vnd": ads_spend_vnd,
                "ads_spend_vnd_text": self._fmt_vnd_amount(ads_spend_vnd),
                "ads_cost_percent": ads_cost_percent,
                "ads_cost_percent_text": self._fmt_percent(ads_cost_percent),
                "roas": roas,
                "roas_text": self._fmt_roas(roas),
                "exchange_rate_thb_to_vnd": float(self.settings.report_thb_to_vnd_rate),
                "waiting_orders": waiting_orders_count,
                "returning_orders": returning_orders_count,
                "shipping_orders": shipping_orders_count,
                "reconcile_received_orders": reconcile_received_orders,
                "pending_reconcile_orders": pending_reconcile_orders,
                "shipping_value_minor": shipping_value_minor,
                "shipping_value_text": self._fmt_currency(shipping_value_minor),
                "shipping_value_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(shipping_value_minor)),
                "shipping_value_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(self._minor_to_thb_major(shipping_value_minor))),
                "returning_value_minor": returning_value_minor,
                "returning_value_text": self._fmt_currency(returning_value_minor),
                "returning_value_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(returning_value_minor)),
                "returning_value_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(self._minor_to_thb_major(returning_value_minor))),
                "reconcile_received_value_minor": reconcile_received_value_minor,
                "reconcile_received_value_text": self._fmt_currency(reconcile_received_value_minor),
                "reconcile_received_value_thb_text": self._fmt_thb_amount(
                    self._minor_to_thb_major(reconcile_received_value_minor)
                ),
                "reconcile_received_value_vnd_text": self._fmt_vnd_amount(
                    self._thb_to_vnd(self._minor_to_thb_major(reconcile_received_value_minor))
                ),
                "pending_reconcile_value_minor": pending_reconcile_value_minor,
                "pending_reconcile_value_text": self._fmt_currency(pending_reconcile_value_minor),
                "pending_reconcile_value_thb_text": self._fmt_thb_amount(
                    self._minor_to_thb_major(pending_reconcile_value_minor)
                ),
                "pending_reconcile_value_vnd_text": self._fmt_vnd_amount(
                    self._thb_to_vnd(self._minor_to_thb_major(pending_reconcile_value_minor))
                ),
                "missing_line_count": missing_line_count,
                "missing_quantity": missing_quantity,
                "missing_product_count": len(missing_products),
                "waiting_value_minor": waiting_value_minor,
                "waiting_value_text": self._fmt_currency(waiting_value_minor),
                "waiting_value_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(waiting_value_minor)),
                "waiting_value_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(self._minor_to_thb_major(waiting_value_minor))),
            },
            "source_breakdown": source_breakdown,
            "boston_matrix": boston_matrix,
            "size_summary": self._serialize_size_totals(size_totals),
            "brands": brand_overview,
            "brand_detail": brand_detail,
            "status_lists": {
                "waiting": waiting_orders,
                "shipping": shipping_orders,
                "pending-reconcile": pending_reconcile,
                "reconcile-received": reconcile_received,
                "returning": returning_orders,
            },
        }
        return payload

    def _fetch_orders_and_aggs(self, *, start_date: date, end_date: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        query_start_date = start_date - timedelta(days=self.REVENUE_LOOKBACK_DAYS)
        if hasattr(self.pancake, "fetch_orders_snapshot_for_range"):
            created_orders, aggs = self._fetch_order_snapshot_for_range(
                query_start_date,
                end_date,
                update_status="inserted_at",
            )
            # Pancake's daily "Tổng hàng chốt" is based on the status-change
            # day, not the order creation day. Fetch that second view so an old
            # order confirmed today is included in revenue and closed-order KPIs.
            confirmed_orders, confirmed_aggs = self._fetch_order_snapshot_for_range(
                start_date,
                end_date,
                update_status="updated_at",
            )
            if not created_orders and not confirmed_orders and hasattr(self.pancake, "fetch_all_orders_for_range"):
                try:
                    fallback_orders = self.pancake.fetch_all_orders_for_range(  # type: ignore[attr-defined]
                        query_start_date,
                        end_date,
                        self.settings.app_timezone,
                    )
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("Khong lay duoc don Pancake fallback cho web report: %s", exc)
                    fallback_orders = []
                if isinstance(fallback_orders, list):
                    created_orders = [item for item in fallback_orders if isinstance(item, dict)]
            return self._merge_order_snapshots(created_orders, confirmed_orders), aggs or confirmed_aggs

        try:
            orders = self.pancake.fetch_all_orders_for_range(
                query_start_date,
                end_date,
                self.settings.app_timezone,
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc don Pancake cho web report: %s", exc)
            orders = []
        if not isinstance(orders, list):
            orders = []
        return [item for item in orders if isinstance(item, dict)], {}

    def _fetch_order_snapshot_for_range(
        self,
        start_date: date,
        end_date: date,
        *,
        update_status: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        try:
            try:
                payload = self.pancake.fetch_orders_snapshot_for_range(  # type: ignore[attr-defined]
                    start_date,
                    end_date,
                    self.settings.app_timezone,
                    update_status=update_status,
                )
            except TypeError:
                # Keep compatibility with older test doubles and clients that
                # have not adopted Pancake's updateStatus query yet.
                payload = self.pancake.fetch_orders_snapshot_for_range(  # type: ignore[attr-defined]
                    start_date,
                    end_date,
                    self.settings.app_timezone,
                )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "Khong lay duoc snapshot don Pancake (%s) cho web report: %s",
                update_status,
                exc,
            )
            return [], {}

        if not isinstance(payload, dict):
            return [], {}
        orders = payload.get("orders", [])
        aggs = payload.get("aggs", {})
        if not isinstance(orders, list):
            orders = []
        if not isinstance(aggs, dict):
            aggs = {}
        return [item for item in orders if isinstance(item, dict)], aggs

    def _merge_order_snapshots(
        self,
        *snapshots: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        index_by_ref: dict[str, int] = {}
        for snapshot in snapshots:
            for order in snapshot:
                refs = self._extract_order_identity_refs(order, fallback_ref=self._extract_order_ref(order))
                normalized_refs = [self._normalize_text(ref) for ref in refs if self._normalize_text(ref)]
                existing_index = next(
                    (index_by_ref[ref] for ref in normalized_refs if ref in index_by_ref),
                    None,
                )
                if existing_index is None:
                    existing_index = len(merged)
                    merged.append(dict(order))
                else:
                    merged[existing_index] = {**merged[existing_index], **order}
                for ref in normalized_refs:
                    index_by_ref[ref] = existing_index
        return merged

    @staticmethod
    def _is_order_created_in_period(
        created_dt: datetime | None,
        *,
        start_date: date,
        end_date: date,
    ) -> bool:
        """Keep operational counts scoped to creation date, not revenue lookback."""
        if created_dt is None:
            # Test doubles and legacy payloads may omit creation time. The API
            # query already scoped those rows, so keep the historical behavior.
            return True
        return start_date <= created_dt.date() <= end_date

    def _fetch_ads_spend_vnd(self, *, start_date: date, end_date: date) -> int:
        if self.meta is None:
            return 0
        try:
            if hasattr(self.meta, "get_spend_for_range"):
                payload = self.meta.get_spend_for_range(start_date, end_date, self.settings.app_timezone)
                return max(0, self._to_int(payload.get("spend_vnd")))

            total = 0
            for report_date in self._iter_dates(start_date, end_date):
                payload = self.meta.get_daily_spend(report_date, self.settings.app_timezone)
                total += max(0, self._to_int(payload.get("spend_vnd")))
            return total
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc chi phi Ads cho web report: %s", exc)
            return 0

    def _fetch_ads_spend_breakdown_vnd(
        self,
        *,
        start_date: date,
        end_date: date,
        status_cfg: dict[str, Any],
    ) -> tuple[int, int, int, bool]:
        """Return total, FB/IG, Dropo spend and whether the split is authoritative."""
        self._last_ads_insight_rows = None
        if self.meta is None:
            return 0, 0, 0, False

        dropo_markers = self._to_text_set(
            status_cfg.get("dropo_campaign_name_markers", ["web"])
        ) or {"web"}
        rows = self._fetch_ads_insight_rows(start_date=start_date, end_date=end_date)
        # An empty insights response is not authoritative: Meta can return no
        # ad-level rows while the account-level spend endpoint still has data.
        if rows:
            self._last_ads_insight_rows = rows
            fb_ig_spend_vnd = 0
            dropo_spend_vnd = 0
            for row in rows:
                campaign = row.get("campaign")
                campaign_name = (
                    str(campaign.get("name", "")).strip()
                    if isinstance(campaign, dict)
                    else str(row.get("campaign_name", "")).strip()
                )
                spend_vnd = max(0, self._to_int(row.get("spend")))
                if any(
                    marker in self._normalize_text(campaign_name)
                    for marker in dropo_markers
                ):
                    dropo_spend_vnd += spend_vnd
                else:
                    fb_ig_spend_vnd += spend_vnd
            return (
                fb_ig_spend_vnd + dropo_spend_vnd,
                fb_ig_spend_vnd,
                dropo_spend_vnd,
                True,
            )

        account_spend_vnd = self._fetch_ads_spend_vnd(start_date=start_date, end_date=end_date)
        dropo_spend_vnd, dropo_spend_configured = self._fetch_configured_source_spend_vnd(
            source_key="dropo",
            start_date=start_date,
            end_date=end_date,
        )
        return (
            account_spend_vnd + dropo_spend_vnd,
            account_spend_vnd,
            dropo_spend_vnd,
            dropo_spend_configured,
        )

    def _fetch_ads_insight_rows(
        self,
        *,
        start_date: date,
        end_date: date,
    ) -> list[dict[str, Any]] | None:
        if self.meta is None or not hasattr(self.meta, "get_ad_insights_for_range"):
            return None
        try:
            rows = self.meta.get_ad_insights_for_range(  # type: ignore[attr-defined]
                start_date,
                end_date,
                self.settings.app_timezone,
                max_rows=5000,
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc chi tiet campaign Ads cho web report: %s", exc)
            return None
        if not isinstance(rows, list):
            return None
        return [row for row in rows if isinstance(row, dict)]

    def _build_boston_matrix(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Group active ADS2 campaign codes into a practical Boston matrix.

        Meta does not expose market-growth/share dimensions for these product
        codes, so spend is used as the scale proxy and ROAS as the performance
        proxy. Campaign names remain the source of truth for which codes are
        currently running.
        """
        code_totals: dict[str, dict[str, Any]] = {}
        for row in rows:
            campaign_name = self._campaign_name_from_row(row)
            spend_vnd = max(0, self._to_int(row.get("spend")))
            if spend_vnd <= 0:
                continue
            codes = self._extract_campaign_product_codes(campaign_name)
            if not codes:
                continue
            order_count = self._action_count_by_types(
                row.get("actions"),
                (
                    "omni_purchase",
                    "onsite_conversion.purchase",
                    "onsite_web_purchase",
                    "onsite_app_purchase",
                    "onsite_web_app_purchase",
                    "onsite_conversion.messaging_order_created_v2",
                ),
            )
            revenue_vnd = self._action_money_by_types(
                row.get("action_values"),
                (
                    "omni_purchase",
                    "onsite_conversion.purchase",
                    "onsite_web_purchase",
                    "onsite_app_purchase",
                    "onsite_web_app_purchase",
                ),
            )
            allocation = 1.0 / float(len(codes))
            for code in codes:
                bucket = code_totals.setdefault(
                    code,
                    {
                        "code": code,
                        "spend_vnd": 0.0,
                        "revenue_vnd": 0.0,
                        "order_count": 0.0,
                        "campaigns": set(),
                    },
                )
                bucket["spend_vnd"] += spend_vnd * allocation
                bucket["revenue_vnd"] += revenue_vnd * allocation
                bucket["order_count"] += order_count * allocation
                bucket["campaigns"].add(campaign_name)

        if not code_totals:
            return {
                "title": "Ma trận Boston",
                "source_note": "Lấy mã từ tên campaign ADS2 đang có chi phí.",
                "criteria_note": "Chưa có campaign ADS2 chứa mã sản phẩm trong kỳ lọc.",
                "buckets": [],
                "total_codes": 0,
            }

        spend_values = sorted(float(item["spend_vnd"]) for item in code_totals.values())
        median_spend = spend_values[len(spend_values) // 2]
        for item in code_totals.values():
            spend = float(item["spend_vnd"])
            revenue = float(item["revenue_vnd"])
            roas = revenue / spend if spend > 0 else 0.0
            item["roas"] = round(roas, 2)
            item["spend_vnd"] = int(round(spend))
            item["revenue_vnd"] = int(round(revenue))
            item["order_count"] = int(round(float(item["order_count"])))
            item["campaigns"] = sorted(item["campaigns"])
            high_scale = spend >= median_spend
            high_performance = roas >= 1.0
            if high_scale and high_performance:
                item["bucket"] = "stars"
            elif high_scale:
                item["bucket"] = "cash_cows"
            elif high_performance:
                item["bucket"] = "question_marks"
            else:
                item["bucket"] = "dogs"

        bucket_specs = (
            ("stars", "Stars", "Chi phí cao, ROAS từ 1.00x trở lên."),
            ("cash_cows", "Cash Cows", "Chi phí cao, ROAS dưới 1.00x."),
            ("question_marks", "Question Marks", "Chi phí thấp, ROAS từ 1.00x trở lên."),
            ("dogs", "Dogs", "Chi phí thấp, ROAS dưới 1.00x."),
        )
        buckets = []
        for key, label, description in bucket_specs:
            codes = [item for item in code_totals.values() if item.get("bucket") == key]
            codes.sort(key=lambda item: (int(item.get("spend_vnd") or 0), float(item.get("roas") or 0)), reverse=True)
            buckets.append(
                {
                    "key": key,
                    "label": label,
                    "description": description,
                    "codes": codes,
                }
            )
        return {
            "title": "Ma trận Boston",
            "source_note": "Mã lấy trực tiếp từ tên campaign Meta ADS2 đang chạy.",
            "criteria_note": f"Phân nhóm theo median chi phí mã ({self._fmt_vnd_amount(int(round(median_spend)))} VNĐ) và ROAS.",
            "buckets": buckets,
            "total_codes": len(code_totals),
        }

    @staticmethod
    def _campaign_name_from_row(row: dict[str, Any]) -> str:
        campaign = row.get("campaign")
        if isinstance(campaign, dict):
            name = str(campaign.get("name", "")).strip()
            if name:
                return name
        return str(row.get("campaign_name", "")).strip()

    @classmethod
    def _extract_campaign_product_codes(cls, campaign_name: str) -> list[str]:
        stopwords = {
            "ADS", "AD", "MK", "QUYET", "THAILAN", "CODEX", "CAMP", "WEB",
            "FB", "IG", "META", "VIDEO", "ALL", "SKU", "RUZA", "CATALOG",
        }
        codes: list[str] = []
        seen: set[str] = set()
        for segment in re.split(r"[|;,/+]+", str(campaign_name or "").upper()):
            for token in re.findall(r"(?<![A-Z0-9])([A-Z][A-Z0-9-]*\d[A-Z0-9-]*)(?![A-Z0-9])", segment):
                normalized = token.strip("-")
                if normalized in stopwords or len(normalized) < 3 or normalized in seen:
                    continue
                seen.add(normalized)
                codes.append(normalized)
        return codes

    @classmethod
    def _action_count_by_types(cls, actions: Any, action_types: tuple[str, ...]) -> int:
        if not isinstance(actions, list):
            return 0
        values = cls._action_values_by_type(actions)
        for action_type in action_types:
            value = cls._to_int(values.get(action_type))
            if value:
                return value
        return 0

    @classmethod
    def _action_money_by_types(cls, action_values: Any, action_types: tuple[str, ...]) -> int:
        if not isinstance(action_values, list):
            return 0
        values = cls._action_values_by_type(action_values)
        for action_type in action_types:
            value = cls._to_int(values.get(action_type))
            if value:
                return value
        return 0

    @classmethod
    def _action_values_by_type(cls, values: Any) -> dict[str, Any]:
        if not isinstance(values, list):
            return {}
        result: dict[str, Any] = {}
        for item in values:
            if not isinstance(item, dict):
                continue
            action_type = str(item.get("action_type", "")).strip().lower()
            if action_type:
                result[action_type] = item.get("value")
        return result

    def _load_thai_duong_order_pending_reconcile_rows(
        self,
        *,
        start_date: date,
        end_date: date,
        status_cfg: dict[str, Any],
        pancake_status_code_by_ref: dict[str, int],
        order_value_minor_by_ref: dict[str, int],
        tz: timezone | ZoneInfo,
    ) -> list[dict[str, Any]] | None:
        if self.thai_duong is None or not hasattr(self.thai_duong, "fetch_orders_for_sync"):
            return None

        sync_cfg = self._load_pancake_td_sync_config()
        td_cfg = sync_cfg.get("thai_duong", {}) if isinstance(sync_cfg.get("thai_duong"), dict) else {}
        endpoint_cfg = td_cfg.get("order_lookup_endpoint", {}) if isinstance(td_cfg, dict) else {}
        if not isinstance(endpoint_cfg, dict) or not endpoint_cfg:
            return None

        rows = self._fetch_thai_duong_orders_for_web_report(
            endpoint_cfg,
            extra_filters=self._thai_duong_lookup_filters(td_cfg),
        )
        if rows is None:
            return None
        if not isinstance(rows, list):
            return []

        eligible_td_statuses = self._to_text_set(
            status_cfg.get(
                "pending_reconcile_td_order_shipping_statuses",
                ["SUCCESS", "BEING_RETURNED", "RETURNED"],
            )
        )
        if not eligible_td_statuses:
            eligible_td_statuses = self._to_text_set(["SUCCESS", "BEING_RETURNED", "RETURNED"])
        pending_pancake_status_codes = self._to_int_set(status_cfg.get("pending_reconcile_pancake_status_codes", [2]))
        cashflow_paid_statuses = self._to_text_set(
            status_cfg.get("pending_reconcile_cashflow_paid_statuses", ["PAID_TO_SENDER"])
        )
        cashflow_refs = self._load_reconcile_cashflow_refs(status_cfg=status_cfg)
        pancake_detail_status_cache: dict[str, int | None] = {}
        pending_rows: list[dict[str, Any]] = []

        for row in rows:
            if not isinstance(row, dict):
                continue
            created_dt = self._extract_thai_duong_order_datetime(row, tz=tz)
            if created_dt is None or not (start_date <= created_dt.date() <= end_date):
                continue

            td_status_raw = self._extract_first_text(row, self._thai_duong_shipping_status_fields())
            td_status = self._normalize_thai_duong_shipping_status(td_status_raw)
            if td_status not in eligible_td_statuses:
                continue

            if self._thai_duong_order_has_cashflow_ref(row, cashflow_refs=cashflow_refs):
                continue
            if self._is_thai_duong_order_cashflow_updated(row, paid_statuses=cashflow_paid_statuses):
                continue

            pancake_order_id = self._extract_first_text(
                row,
                ("pancakeOrderId", "pancake_order_id", "pancakeOrderID", "pancakeId", "pancake_id"),
            )
            if not pancake_order_id:
                continue
            pancake_status_code = self._resolve_thai_duong_order_pancake_status_code(
                pancake_order_id,
                pancake_status_code_by_ref=pancake_status_code_by_ref,
                pancake_detail_status_cache=pancake_detail_status_cache,
            )
            if not self._is_pending_reconcile_pancake_status(
                pancake_status_code,
                pending_pancake_status_codes=pending_pancake_status_codes,
            ):
                continue

            td_cod_minor = self._extract_thai_duong_order_cod_minor(
                row,
                order_value_minor_by_ref=order_value_minor_by_ref,
                pancake_order_id=pancake_order_id,
            )
            td_awb = self._extract_first_text(row, ("shippingOrderCode", "awb", "trackingCode", "tracking_code"))
            order_uid = self._extract_first_text(row, ("orderUID", "orderUid", "order_uid", "code", "id"))
            customer_name = self._extract_first_text(row, ("buyerName", "customerName", "name", "receiverName"))
            reconcile_ref = order_uid or td_awb or pancake_order_id
            pending_rows.append(
                {
                    "pancake_order_ref": pancake_order_id,
                    "reconcile_ref": reconcile_ref,
                    "display_ref": order_uid or pancake_order_id,
                    "match_result": "thai_duong_order_pending_cashflow",
                    "reason": "Thái Dương đã giao/đang hoàn, Pancake vẫn Đã gửi hàng và chưa có trong Dòng tiền.",
                    "td_awb": td_awb,
                    "td_status": td_status_raw,
                    "customer_name": customer_name,
                    "settlement_date": "",
                    "created_at": self._format_dt(created_dt, tz=tz),
                    "created_ts": self._to_ts(created_dt),
                    "td_cod_minor": td_cod_minor,
                    "td_cod_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(td_cod_minor)),
                    "td_cod_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(self._minor_to_thb_major(td_cod_minor))),
                }
            )

        return self._dedupe_reconcile_rows(
            sorted(
                pending_rows,
                key=lambda item: (
                    self._to_int(item.get("created_ts")),
                    str(item.get("display_ref", "")),
                ),
                reverse=True,
            )
        )

    def _load_thai_duong_order_reconcile_received_rows(
        self,
        *,
        start_date: date,
        end_date: date,
        status_cfg: dict[str, Any],
        order_value_minor_by_ref: dict[str, int],
        tz: timezone | ZoneInfo,
    ) -> list[dict[str, Any]] | None:
        """Load paid Dòng tiền rows that are mapped to Pancake orders."""
        if not self._config_bool(status_cfg.get("reconcile_received_live_enabled"), default=False):
            return None
        if self.thai_duong is None or not hasattr(self.thai_duong, "fetch_orders_for_sync"):
            return None

        sync_cfg = self._load_pancake_td_sync_config()
        td_cfg = sync_cfg.get("thai_duong", {}) if isinstance(sync_cfg.get("thai_duong"), dict) else {}
        endpoint_cfg = td_cfg.get("order_lookup_endpoint", {}) if isinstance(td_cfg, dict) else {}
        if not isinstance(endpoint_cfg, dict) or not endpoint_cfg:
            return None

        rows = self._fetch_thai_duong_orders_for_web_report(
            endpoint_cfg,
            extra_filters=self._thai_duong_lookup_filters(td_cfg),
        )
        if rows is None:
            return None

        eligible_td_statuses = self._to_text_set(
            status_cfg.get(
                "reconcile_received_live_td_statuses",
                ["SUCCESS", "BEING_RETURNED", "RETURNED"],
            )
        )
        if not eligible_td_statuses:
            eligible_td_statuses = self._to_text_set(["SUCCESS", "BEING_RETURNED", "RETURNED"])

        received_rows: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            payment_dt = self._extract_thai_duong_payment_datetime(row, tz=tz)
            if payment_dt is None or not (start_date <= payment_dt.date() <= end_date):
                continue

            td_status_raw = self._extract_first_text(row, self._thai_duong_shipping_status_fields())
            td_status = self._normalize_thai_duong_shipping_status(td_status_raw)
            if td_status not in eligible_td_statuses:
                continue

            pancake_order_id = self._extract_first_text(
                row,
                ("pancakeOrderId", "pancake_order_id", "pancakeOrderID", "pancakeId", "pancake_id"),
            )
            if not pancake_order_id:
                continue

            td_cod_minor = self._extract_thai_duong_order_cod_minor(
                row,
                order_value_minor_by_ref=order_value_minor_by_ref,
                pancake_order_id=pancake_order_id,
            )
            td_awb = self._extract_first_text(
                row,
                ("shippingOrderCode", "awb", "trackingCode", "tracking_code", "tracking_number"),
            )
            order_uid = self._extract_first_text(row, ("orderUID", "orderUid", "order_uid", "code", "id"))
            customer_name = self._extract_first_text(
                row,
                ("buyerName", "customerName", "customer_name", "name", "receiverName", "receiver_name"),
            )
            received_rows.append(
                {
                    "pancake_order_ref": pancake_order_id,
                    "reconcile_ref": pancake_order_id,
                    "display_ref": pancake_order_id or order_uid or td_awb,
                    "match_result": "thai_duong_cashflow_received",
                    "reason": "Đã có trong Dòng tiền Thái Dương và đã map Pancake.",
                    "td_awb": td_awb,
                    "td_status": td_status_raw,
                    "customer_name": customer_name,
                    "settlement_date": payment_dt.date().isoformat(),
                    "created_at": self._format_dt(payment_dt, tz=tz),
                    "created_ts": self._to_ts(payment_dt),
                    "td_cod_minor": td_cod_minor,
                    "td_cod_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(td_cod_minor)),
                    "td_cod_vnd_text": self._fmt_vnd_amount(
                        self._thb_to_vnd(self._minor_to_thb_major(td_cod_minor))
                    ),
                }
            )

        return self._dedupe_reconcile_rows(
            sorted(
                received_rows,
                key=lambda item: (
                    str(item.get("settlement_date", "")),
                    str(item.get("display_ref", "")),
                ),
                reverse=True,
            )
        )

    def _fetch_thai_duong_orders_for_web_report(
        self,
        endpoint_cfg: dict[str, Any],
        *,
        extra_filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Fetch live Thai Duong rows once per refresh window.

        The dashboard asks for both pending and received reconciliation views.
        Reusing the same bounded request prevents two slow upstream calls from
        exhausting the Render worker timeout.
        """
        now_ts = time.time()
        with self._cache_lock:
            cached = self._thai_duong_orders_cache
            if cached is not None:
                cached_ts, cached_rows = cached
                if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                    return list(cached_rows) if cached_rows is not None else None

        bounded_endpoint_cfg = {
            **endpoint_cfg,
            "timeout_seconds": getattr(self.settings, "web_report_thai_duong_timeout_seconds", 8),
        }
        try:
            rows = self.thai_duong.fetch_orders_for_sync(  # type: ignore[attr-defined]
                bounded_endpoint_cfg,
                search_text="",
                extra_filters=extra_filters or {},
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc danh sach don Thai Duong cho web report: %s", exc)
            with self._cache_lock:
                self._thai_duong_orders_cache = (time.time(), None)
            return None

        normalized_rows = [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
        with self._cache_lock:
            self._thai_duong_orders_cache = (time.time(), normalized_rows)
        return list(normalized_rows)

    def _load_pancake_td_sync_config(self) -> dict[str, Any]:
        payload = self._safe_read_json(self.settings.pancake_td_sync_config_path)
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _thai_duong_lookup_filters(td_cfg: dict[str, Any]) -> dict[str, Any]:
        filters = td_cfg.get("order_lookup_filters", {}) if isinstance(td_cfg, dict) else {}
        return filters if isinstance(filters, dict) else {}

    @staticmethod
    def _thai_duong_shipping_status_fields() -> tuple[str, ...]:
        return (
            "shippingOrderStatus",
            "shipping_order_status",
            "deliveryStatus",
            "delivery_status",
            "status",
        )

    def _normalize_thai_duong_shipping_status(self, raw: Any) -> str:
        """Map Thai Duong display labels to the reconciliation API vocabulary."""
        normalized = self._normalize_text(str(raw or "").strip())
        if normalized in {
            "success",
            "giao hang thanh cong",
            "giao thanh cong",
            "delivered",
            "delivery successful",
        }:
            return "success"
        if normalized in {
            "being_returned",
            "dang hoan hang",
            "dang hoan",
            "returning",
        }:
            return "being_returned"
        if normalized in {
            "returned",
            "hoan hang thanh cong",
            "da hoan",
            "return completed",
            "returned successfully",
        }:
            return "returned"
        return normalized

    def _extract_thai_duong_order_datetime(self, row: dict[str, Any], *, tz: timezone | ZoneInfo) -> datetime | None:
        for field in (
            "createdAt",
            "created_at",
            "createdDate",
            "created_date",
            "orderDate",
            "order_date",
            "insertedAt",
            "sendOrderDate",
        ):
            dt = self._parse_datetime(row.get(field))
            if dt is not None:
                return dt.astimezone(tz)
        return None

    def _extract_thai_duong_payment_datetime(self, row: dict[str, Any], *, tz: timezone | ZoneInfo) -> datetime | None:
        for field in (
            "codPaymentDate",
            "paymentCodDate",
            "cod_payment_date",
            "Ngay doi soat",
            "settlementDate",
            "settlement_date",
        ):
            dt = self._parse_datetime(row.get(field))
            if dt is not None:
                return dt.astimezone(tz)
        return None

    @staticmethod
    def _extract_first_text(row: dict[str, Any], fields: tuple[str, ...]) -> str:
        for field in fields:
            value = row.get(field)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return ""

    def _resolve_thai_duong_order_pancake_status_code(
        self,
        pancake_order_id: str,
        *,
        pancake_status_code_by_ref: dict[str, int],
        pancake_detail_status_cache: dict[str, int | None],
    ) -> int | None:
        normalized_order_id = self._normalize_text(pancake_order_id)
        if normalized_order_id in pancake_status_code_by_ref:
            return pancake_status_code_by_ref[normalized_order_id]
        if normalized_order_id not in pancake_detail_status_cache:
            pancake_detail_status_cache[normalized_order_id] = self._fetch_current_pancake_order_status(pancake_order_id)
        status_code = pancake_detail_status_cache.get(normalized_order_id)
        if status_code is not None:
            pancake_status_code_by_ref[normalized_order_id] = status_code
        return status_code

    def _is_thai_duong_order_cashflow_updated(self, row: dict[str, Any], *, paid_statuses: set[str]) -> bool:
        payment_date = self._extract_first_text(
            row,
            (
                "codPaymentDate",
                "paymentCodDate",
                "cod_payment_date",
                "settlementDate",
                "settlement_date",
            ),
        )
        if payment_date:
            return True
        cod_status = self._normalize_text(
            self._extract_first_text(row, ("codStatus", "cod_status", "paymentStatus", "payment_status"))
        )
        return bool(cod_status and cod_status in paid_statuses)

    def _thai_duong_order_has_cashflow_ref(self, row: dict[str, Any], *, cashflow_refs: set[str]) -> bool:
        if not cashflow_refs:
            return False
        refs = self._dedupe_text_refs(
            [
                row.get("shippingOrderCode"),
                row.get("awb"),
                row.get("trackingCode"),
                row.get("orderUID"),
                row.get("orderUid"),
                row.get("pancakeOrderId"),
            ]
        )
        return any(self._normalize_text(ref) in cashflow_refs for ref in refs)

    def _load_reconcile_cashflow_refs(self, *, status_cfg: dict[str, Any] | None = None) -> set[str]:
        now_ts = time.time()
        with self._cache_lock:
            cached = self._cashflow_refs_cache
            if cached is not None:
                cached_ts, cached_refs = cached
                if now_ts - cached_ts < float(self.settings.web_report_refresh_seconds):
                    return set(cached_refs)

        refs: set[str] = set()
        run_dir = self.settings.reconcile_cod_runs_dir
        if run_dir.exists():
            for path in sorted(run_dir.glob("run_*.json"), reverse=True):
                payload = self._safe_read_json(path)
                if not isinstance(payload, dict):
                    continue
                records = payload.get("records", [])
                if isinstance(records, list):
                    for record in records:
                        if isinstance(record, dict):
                            refs.update(self._extract_reconcile_record_refs(record))
        cfg = status_cfg if isinstance(status_cfg, dict) else {}
        live_refs_enabled = self._config_bool(cfg.get("pending_reconcile_live_cashflow_refs_enabled"), default=False)
        if live_refs_enabled:
            refs.update(self._fetch_live_reconcile_cashflow_refs())
        with self._cache_lock:
            self._cashflow_refs_cache = (time.time(), set(refs))
        return refs

    def _extract_reconcile_record_refs(self, record: dict[str, Any]) -> set[str]:
        refs: set[str] = set()
        for ref in self._extract_record_pancake_identity_refs(record):
            normalized = self._normalize_text(ref)
            if normalized:
                refs.add(normalized)
        for field in (
            "td_awb",
            "fingerprint",
            "td_order_uid",
            "thai_duong_order_uid",
            "shippingOrderCode",
            "shipping_order_code",
            "awb",
            "trackingCode",
            "tracking_code",
            "Mã vận đơn",
            "ma_van_don",
            "orderUID",
            "orderUid",
            "order_uid",
            "pancakeOrderId",
            "pancake_order_id",
        ):
            normalized = self._normalize_text(str(record.get(field, "")).strip())
            if normalized:
                refs.add(normalized)
        return refs

    def _fetch_live_reconcile_cashflow_refs(self) -> set[str]:
        if self.thai_duong is None:
            return set()
        if not hasattr(self.thai_duong, "fetch_settlement_history") or not hasattr(
            self.thai_duong,
            "fetch_settlement_details",
        ):
            return set()

        tz = self._resolve_timezone()
        start_date = date(2026, 2, 1)
        end_date = datetime.now(tz).date()
        try:
            history, _source = self.thai_duong.fetch_settlement_history(start_date, end_date)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Khong lay duoc history Dong tien Thai Duong cho web report: %s", exc)
            return set()
        if not isinstance(history, list):
            return set()

        refs: set[str] = set()
        for settlement in history:
            if not isinstance(settlement, dict):
                continue
            settlement_date = self._extract_settlement_date(settlement)
            if settlement_date is None:
                continue
            try:
                rows, _detail_source = self.thai_duong.fetch_settlement_details(  # type: ignore[attr-defined]
                    settlement_date,
                    settlement,
                )
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(
                    "Khong lay duoc chi tiet Dong tien Thai Duong ngay %s: %s",
                    settlement_date.isoformat(),
                    exc,
                )
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict):
                    refs.update(self._extract_reconcile_record_refs(row))
        return refs

    def _extract_settlement_date(self, settlement: dict[str, Any]) -> date | None:
        for field in (
            "settlement_date",
            "settlementDate",
            "paymentDate",
            "payment_date",
            "payDate",
            "paidDate",
            "codPaymentDate",
            "Ngày trả tiền COD",
            "Ngay tra tien COD",
            "Ngày đối soát",
            "Ngay doi soat",
            "date",
            "createdAt",
            "created_at",
        ):
            dt = self._parse_datetime(settlement.get(field))
            if dt is not None:
                return dt.date()
        return None

    def _extract_thai_duong_order_cod_minor(
        self,
        row: dict[str, Any],
        *,
        order_value_minor_by_ref: dict[str, int],
        pancake_order_id: str,
    ) -> int:
        for field in (
            "cod",
            "COD",
            "codAmount",
            "cod_amount",
            "Tien COD",
            "codFromCustomer",
            "codTransferred",
            "cod_transfered",
            "collectedCod",
            "collected_cod",
            "totalAmount",
            "amount",
            "orderTotal",
        ):
            value = row.get(field)
            if value is None:
                continue
            parsed = self._to_optional_float(value)
            if parsed is not None:
                factor = max(1, int(self.settings.report_thb_minor_unit_factor))
                return max(0, int(round(parsed * factor)))
        normalized_ref = self._normalize_text(pancake_order_id)
        return max(0, self._to_int(order_value_minor_by_ref.get(normalized_ref)))

    @staticmethod
    def _dedupe_reconcile_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_key = WebReportService._normalize_text(
                str(row.get("reconcile_ref") or row.get("pancake_order_ref") or row.get("td_awb") or "").strip()
            )
            if not row_key:
                row_key = f"row-{len(result)}"
            if row_key in seen:
                continue
            seen.add(row_key)
            result.append(row)
        return result

    @staticmethod
    def _iter_dates(start_date: date, end_date: date):
        cursor = start_date
        while cursor <= end_date:
            yield cursor
            cursor = cursor.fromordinal(cursor.toordinal() + 1)

    def _load_latest_reconcile_run_for_date(self, report_date: date) -> dict[str, Any] | None:
        run_dir = self.settings.reconcile_cod_runs_dir
        if not run_dir.exists():
            return None

        pattern = f"run_{report_date.isoformat()}_*.json"
        run_paths = sorted(run_dir.glob(pattern), reverse=True)
        if not run_paths:
            return None

        latest_payload = None
        latest_ts = -1.0
        for path in run_paths:
            payload = self._safe_read_json(path)
            if not isinstance(payload, dict):
                continue
            generated_ts = self._to_generated_ts(payload)
            if generated_ts > latest_ts:
                latest_ts = generated_ts
                latest_payload = payload
        if isinstance(latest_payload, dict):
            return latest_payload
        return None

    def _load_reconcile_period_summary(
        self,
        *,
        start_date: date,
        end_date: date,
        status_cfg: dict[str, Any],
        pancake_status_code_by_ref: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        pending_states = self._to_text_set(
            status_cfg.get("pending_reconcile_match_results", ["not_found", "ambiguous", "unmapped_status"])
        )
        pending_mode = self._normalize_text(str(status_cfg.get("pending_reconcile_mode", "match_result")))
        if pending_mode not in {"match_result", "td_success_not_in_cashflow"}:
            pending_mode = "match_result"
        pending_td_success_statuses = self._to_text_set(
            status_cfg.get("pending_reconcile_td_success_statuses", ["success"])
        )
        pending_pancake_status_codes = self._to_int_set(status_cfg.get("pending_reconcile_pancake_status_codes", [2]))
        pending_td_to_pancake_status_codes = self._normalize_td_to_pancake_status_map(
            status_cfg.get("pending_reconcile_td_to_pancake_status_codes")
        )
        received_results = self._to_text_set(
            status_cfg.get("reconcile_received_match_results", ["matched_unique", "already_correct"])
        )
        received_td_statuses = self._to_text_set(status_cfg.get("reconcile_received_td_statuses", ["success"]))
        received_mode = self._normalize_text(str(status_cfg.get("reconcile_received_mode", "matched_and_td_status")))
        if received_mode not in {"matched_and_td_status", "td_status_only"}:
            received_mode = "matched_and_td_status"

        pending_rows: list[dict[str, Any]] = []
        received_rows: list[dict[str, Any]] = []
        pending_refs: set[str] = set()
        received_refs: set[str] = set()
        pancake_detail_status_cache: dict[str, int | None] = {}
        current_pancake_status_by_ref = pancake_status_code_by_ref if isinstance(pancake_status_code_by_ref, dict) else {}

        for settlement_date in self._iter_dates(start_date, end_date):
            run_payload = self._load_latest_reconcile_run_for_date(settlement_date)
            if not isinstance(run_payload, dict):
                continue
            records = run_payload.get("records", [])
            if not isinstance(records, list):
                continue
            for record in records:
                if not isinstance(record, dict):
                    continue
                match_result = self._normalize_text(str(record.get("match_result", "")).strip())
                td_status = self._normalize_thai_duong_shipping_status(str(record.get("td_status", "")).strip())
                row = self._build_reconcile_row(record, match_result)
                order_ref = self._normalize_text(str(row.get("pancake_order_ref", "")).strip())
                fingerprint = self._normalize_text(str(record.get("fingerprint", "")).strip())
                reconcile_ref = self._normalize_text(str(row.get("reconcile_ref", "")).strip())
                dedupe_ref = reconcile_ref or order_ref or fingerprint or f"row-{len(pending_rows) + len(received_rows)}"
                if not str(row.get("reconcile_ref", "")).strip():
                    row["reconcile_ref"] = dedupe_ref

                is_pending = self._is_pending_reconcile_row(
                    record=record,
                    match_result=match_result,
                    td_status=td_status,
                    pending_states=pending_states,
                    pending_mode=pending_mode,
                    pending_td_success_statuses=pending_td_success_statuses,
                    pending_pancake_status_codes=pending_pancake_status_codes,
                    pending_td_to_pancake_status_codes=pending_td_to_pancake_status_codes,
                    pancake_status_code_by_ref=current_pancake_status_by_ref,
                    pancake_detail_status_cache=pancake_detail_status_cache,
                )
                if is_pending:
                    pending_rows.append(row)
                    pending_refs.add(dedupe_ref)

                is_received_status = not received_td_statuses or td_status in received_td_statuses
                if received_mode == "td_status_only":
                    is_received = is_received_status
                else:
                    is_received_match = not received_results or match_result in received_results
                    is_received = is_received_match and is_received_status
                if is_received:
                    received_rows.append(row)
                    received_refs.add(dedupe_ref)

        pending_rows.sort(
            key=lambda item: (
                str(item.get("settlement_date", "")),
                str(item.get("pancake_order_ref", "")),
            ),
            reverse=True,
        )
        received_rows.sort(
            key=lambda item: (
                str(item.get("settlement_date", "")),
                str(item.get("pancake_order_ref", "")),
            ),
            reverse=True,
        )
        return {
            "pending_rows": pending_rows,
            "received_rows": received_rows,
            "pending_order_count": len(pending_refs),
            "received_order_count": len(received_refs),
        }

    def _is_pending_reconcile_row(
        self,
        *,
        record: dict[str, Any],
        match_result: str,
        td_status: str,
        pending_states: set[str],
        pending_mode: str,
        pending_td_success_statuses: set[str],
        pending_pancake_status_codes: set[int],
        pending_td_to_pancake_status_codes: dict[str, set[int]],
        pancake_status_code_by_ref: dict[str, int],
        pancake_detail_status_cache: dict[str, int | None],
    ) -> bool:
        if pending_mode == "td_success_not_in_cashflow":
            if not self._has_pancake_mapping(record, match_result=match_result):
                return False
            is_success = not pending_td_success_statuses or td_status in pending_td_success_statuses
            if not is_success:
                return False
            # Legacy reconcile runs may miss cashflow columns; skip those rows to avoid false pending.
            if not self._has_cashflow_signal(record):
                return False
            if self._is_cashflow_updated(record, td_status=td_status):
                return False
            pancake_status_code = self._resolve_reconcile_pancake_status_code(
                record,
                pancake_status_code_by_ref=pancake_status_code_by_ref,
                pancake_detail_status_cache=pancake_detail_status_cache,
            )
            if not self._is_pending_reconcile_pancake_status(
                pancake_status_code,
                pending_pancake_status_codes=pending_pancake_status_codes,
            ):
                return False
            if self._is_td_pancake_status_code_aligned(
                pancake_status_code,
                td_status=td_status,
                td_to_pancake_status_codes=pending_td_to_pancake_status_codes,
            ):
                return False
            return True
        return match_result in pending_states

    def _has_cashflow_signal(self, record: dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            return False
        if "td_sheet_cod_minor" not in record:
            return False
        return record.get("td_sheet_cod_minor") is not None

    def _is_cashflow_updated(self, record: dict[str, Any], *, td_status: str = "") -> bool:
        value = record.get("td_sheet_cod_minor")
        if value is None:
            return False
        return self._to_int(value, fallback=0) > 0

    def _resolve_reconcile_pancake_status_code(
        self,
        record: dict[str, Any],
        *,
        pancake_status_code_by_ref: dict[str, int],
        pancake_detail_status_cache: dict[str, int | None],
    ) -> int | None:
        pancake_status_code = self._resolve_current_pancake_status_code(
            record,
            pancake_status_code_by_ref=pancake_status_code_by_ref,
            pancake_detail_status_cache=pancake_detail_status_cache,
        )
        if pancake_status_code is None:
            pancake_status_code = self._to_optional_int(record.get("pancake_status"))
        return pancake_status_code

    @staticmethod
    def _is_pending_reconcile_pancake_status(
        pancake_status_code: int | None,
        *,
        pending_pancake_status_codes: set[int],
    ) -> bool:
        if pancake_status_code is None:
            return False
        if not pending_pancake_status_codes:
            return True
        return pancake_status_code in pending_pancake_status_codes

    def _is_td_pancake_status_code_aligned(
        self,
        pancake_status_code: int | None,
        *,
        td_status: str,
        td_to_pancake_status_codes: dict[str, set[int]],
    ) -> bool:
        expected_status_codes = td_to_pancake_status_codes.get(td_status, set())
        if not expected_status_codes or pancake_status_code is None:
            return False
        return pancake_status_code in expected_status_codes

    def _resolve_current_pancake_status_code(
        self,
        record: dict[str, Any],
        *,
        pancake_status_code_by_ref: dict[str, int],
        pancake_detail_status_cache: dict[str, int | None],
    ) -> int | None:
        for ref in self._extract_record_pancake_identity_refs(record):
            normalized_ref = self._normalize_text(ref)
            if normalized_ref in pancake_status_code_by_ref:
                return pancake_status_code_by_ref[normalized_ref]

        order_id = str(record.get("pancake_order_id", "")).strip()
        normalized_order_id = self._normalize_text(order_id)
        if not normalized_order_id:
            return None
        if normalized_order_id not in pancake_detail_status_cache:
            pancake_detail_status_cache[normalized_order_id] = self._fetch_current_pancake_order_status(order_id)
        status_code = pancake_detail_status_cache.get(normalized_order_id)
        if status_code is not None:
            for ref in self._extract_record_pancake_identity_refs(record):
                normalized_ref = self._normalize_text(ref)
                if normalized_ref:
                    pancake_status_code_by_ref[normalized_ref] = status_code
        return status_code

    def _fetch_current_pancake_order_status(self, order_id: str) -> int | None:
        if not hasattr(self.pancake, "get_order_detail"):
            return None
        try:
            order = self.pancake.get_order_detail(order_id)  # type: ignore[attr-defined]
        except Exception as exc:  # pragma: no cover - defensive for live API hiccups.
            self.logger.warning("Không lấy được trạng thái Pancake hiện tại cho order_id=%s: %s", order_id, exc)
            return None
        if not isinstance(order, dict):
            return None
        return self._extract_status_code(order)

    def _normalize_td_to_pancake_status_map(self, value: Any) -> dict[str, set[int]]:
        default_map: dict[str, set[int]] = {
            self._normalize_text("SUCCESS"): {3},
            self._normalize_text("BEING_RETURNED"): {3, 4, 5},
            self._normalize_text("RETURNED"): {3, 4, 5},
        }
        if not isinstance(value, dict):
            return default_map

        normalized: dict[str, set[int]] = dict(default_map)
        for raw_td_status, raw_codes in value.items():
            td_status_key = self._normalize_text(str(raw_td_status).strip())
            if not td_status_key:
                continue
            codes: set[int] = set()
            if isinstance(raw_codes, list):
                for raw_code in raw_codes:
                    parsed = self._to_optional_int(raw_code)
                    if parsed is not None:
                        codes.add(parsed)
            else:
                parsed = self._to_optional_int(raw_codes)
                if parsed is not None:
                    codes.add(parsed)
            if codes:
                normalized[td_status_key] = codes
        return normalized

    def _has_pancake_mapping(self, record: dict[str, Any], *, match_result: str) -> bool:
        if match_result in {"not_found", "ambiguous", "unmapped_status"}:
            return False
        pancake_display_id = str(record.get("pancake_display_id", "")).strip()
        pancake_order_id = str(record.get("pancake_order_id", "")).strip()
        return bool(pancake_display_id or pancake_order_id)

    def _extract_record_pancake_identity_refs(self, record: dict[str, Any]) -> list[str]:
        return self._dedupe_text_refs(
            [
                record.get("pancake_display_id"),
                record.get("pancake_order_id"),
            ]
        )

    def _build_reconcile_row(self, record: dict[str, Any], match_result: str) -> dict[str, Any]:
        ref = str(record.get("pancake_display_id", "")).strip() or str(record.get("pancake_order_id", "")).strip()
        td_awb = str(record.get("td_awb", "")).strip()
        fingerprint = str(record.get("fingerprint", "")).strip()
        reconcile_ref = ref or td_awb or fingerprint
        td_cod_minor = max(0, self._to_int(record.get("td_cod_minor"), fallback=0))
        if td_cod_minor <= 0:
            td_cod_minor = max(0, self._to_int(record.get("td_amount_minor"), fallback=0))
        return {
            "pancake_order_ref": ref,
            "reconcile_ref": reconcile_ref,
            "display_ref": ref or td_awb or reconcile_ref,
            "match_result": match_result,
            "reason": str(record.get("reason", "")).strip(),
            "td_awb": td_awb,
            "td_status": str(record.get("td_status", "")).strip(),
            "customer_name": str(record.get("td_customer_name", "")).strip(),
            "settlement_date": str(record.get("settlement_date", "")).strip(),
            "td_cod_minor": td_cod_minor,
            "td_cod_thb_text": self._fmt_thb_amount(self._minor_to_thb_major(td_cod_minor)),
            "td_cod_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(self._minor_to_thb_major(td_cod_minor))),
        }

    def _reconcile_row_key(self, row: dict[str, Any]) -> str:
        for field in ("reconcile_ref", "pancake_order_ref", "td_awb"):
            normalized = self._normalize_text(str(row.get(field, "")).strip())
            if normalized:
                return normalized
        return ""

    def _count_unique_reconcile_order_refs(self, rows: Any) -> int:
        refs: set[str] = set()
        if not isinstance(rows, list):
            return 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            normalized_ref = self._reconcile_row_key(row)
            if normalized_ref:
                refs.add(normalized_ref)
        return len(refs)

    def _sum_reconcile_rows_value_minor(self, rows: Any, *, order_value_minor_by_ref: dict[str, int]) -> int:
        if not isinstance(rows, list):
            return 0
        unique_refs: set[str] = set()
        total_minor = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_key = self._reconcile_row_key(row)
            if not row_key or row_key in unique_refs:
                continue
            unique_refs.add(row_key)
            normalized_ref = self._normalize_text(str(row.get("pancake_order_ref", "")).strip())
            row_minor = max(0, self._to_int(row.get("td_cod_minor"), fallback=0))
            if row_minor <= 0 and normalized_ref:
                row_minor = max(0, self._to_int(order_value_minor_by_ref.get(normalized_ref)))
            total_minor += row_minor
        return total_minor

    def _classify_order_source(self, order: dict[str, Any]) -> str:
        """Classify an order from the source markers stored by Pancake/Dropo."""
        source_values: list[str] = []
        for field in (
            "source",
            "source_name",
            "ads_source",
            "account_source",
            "order_source",
            "order_sources",
            "page",
            "page_name",
            "p_utm_source",
            "utm_source",
            "utm_medium",
            "note",
            "note_internal",
            "internal_note",
            "custom_id",
            "order_code",
            "code",
            "display_id",
        ):
            value = order.get(field)
            if isinstance(value, (dict, list, tuple, set)):
                source_values.extend(str(item) for item in value)
            elif value is not None:
                source_values.append(str(value))

        normalized = self._normalize_text(" ".join(source_values))
        if any(marker in normalized for marker in ("dropo", "vayxa", "5qk38.dropo.io")):
            return "dropo"

        if (
            "facebook" in normalized
            or "instagram" in normalized
            or re.search(r"\bfb\b", normalized)
            or re.search(r"\big\b", normalized)
            or any(str(order.get(field) or "").strip() for field in ("page_id", "post_id", "ad_id", "adset_id", "campaign_id"))
        ):
            return "fb_ig"
        return "other"

    def _fetch_configured_source_spend_vnd(
        self,
        *,
        source_key: str,
        start_date: date,
        end_date: date,
    ) -> tuple[int, bool]:
        """Read optional non-Meta spend from a date-keyed JSON file."""
        config = self._safe_read_json(self.settings.web_report_source_costs_config_path)
        if not isinstance(config, dict):
            return 0, False
        source_config = config.get(source_key)
        if not isinstance(source_config, dict):
            return 0, False
        daily_costs = source_config.get("daily", source_config)
        if not isinstance(daily_costs, dict):
            return 0, False

        total = 0
        configured = False
        for report_date in self._iter_dates(start_date, end_date):
            raw_value = daily_costs.get(report_date.isoformat())
            if raw_value is None:
                continue
            configured = True
            total += max(0, self._to_int(raw_value))
        return total, configured

    def _build_source_breakdown(
        self,
        *,
        source_totals: dict[str, dict[str, int]],
        fb_ig_spend_vnd: int,
        dropo_spend_vnd: int,
        dropo_spend_configured: bool,
    ) -> list[dict[str, Any]]:
        source_specs = (
            (
                "fb_ig",
                "FB/IG",
                max(0, fb_ig_spend_vnd),
                True,
                "Chi phí Meta Ads của campaign không chứa 'web'",
            ),
            (
                "dropo",
                "Dropo",
                max(0, dropo_spend_vnd),
                dropo_spend_configured,
                "Chi phí Meta Ads của campaign chứa 'web'"
                if dropo_spend_configured
                else "Chưa lấy được chi phí campaign Dropo",
            ),
        )
        result: list[dict[str, Any]] = []
        for source_key, label, spend_vnd, spend_configured, spend_note in source_specs:
            totals = source_totals.get(source_key) or {}
            order_count = max(0, self._to_int(totals.get("order_count")))
            revenue_minor = max(0, self._to_int(totals.get("revenue_total_minor")))
            revenue_thb = self._minor_to_thb_major(revenue_minor)
            revenue_vnd = self._thb_to_vnd(revenue_thb)
            cost_percent = (float(spend_vnd) / float(revenue_vnd) * 100.0) if revenue_vnd > 0 else 0.0
            result.append(
                {
                    "key": source_key,
                    "label": label,
                    "order_count": order_count,
                    "revenue_total_minor": revenue_minor,
                    "revenue_thb_text": self._fmt_thb_amount(revenue_thb),
                    "revenue_vnd_text": self._fmt_vnd_amount(revenue_vnd),
                    "cost_vnd": spend_vnd,
                    "cost_vnd_text": self._fmt_vnd_amount(spend_vnd),
                    "cost_percent": round(cost_percent, 2),
                    "cost_percent_text": f"{cost_percent:,.2f}%",
                    "cost_configured": spend_configured,
                    "cost_note": spend_note,
                }
            )

        other_totals = source_totals.get("other") or {}
        other_order_count = max(0, self._to_int(other_totals.get("order_count")))
        if other_order_count > 0:
            revenue_minor = max(0, self._to_int(other_totals.get("revenue_total_minor")))
            revenue_thb = self._minor_to_thb_major(revenue_minor)
            result.append(
                {
                    "key": "other",
                    "label": "Khác / Chưa xác định",
                    "order_count": other_order_count,
                    "revenue_total_minor": revenue_minor,
                    "revenue_thb_text": self._fmt_thb_amount(revenue_thb),
                    "revenue_vnd_text": self._fmt_vnd_amount(self._thb_to_vnd(revenue_thb)),
                    "cost_vnd": 0,
                    "cost_vnd_text": "0",
                    "cost_percent": 0.0,
                    "cost_percent_text": "0.00%",
                    "cost_configured": False,
                    "cost_note": "Chưa có nguồn chi phí",
                }
            )
        return result

    def _extract_brand(self, order: dict[str, Any], *, brand_rules: Any) -> tuple[str, str]:
        candidate_fields = (
            "brand_name",
            "brand",
            "shop_name",
            "page_name",
            "source_name",
            "store_name",
        )
        for field in candidate_fields:
            value = str(order.get(field, "")).strip()
            if value:
                return value, self._slugify(value)

        item_codes: list[str] = []
        items = order.get("items", [])
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                sku = self._extract_item_sku(item)
                if sku:
                    item_codes.append(sku)
        order_ref = self._extract_order_ref(order)
        if order_ref:
            item_codes.append(order_ref)

        normalized_codes = [self._normalize_text(code) for code in item_codes if code]
        if isinstance(brand_rules, list):
            for rule in brand_rules:
                if not isinstance(rule, dict):
                    continue
                pattern = str(rule.get("pattern", "")).strip()
                brand_name = str(rule.get("brand_name", "")).strip()
                if not pattern or not brand_name:
                    continue
                try:
                    regex = re.compile(pattern, re.IGNORECASE)
                except re.error:
                    continue
                for code in normalized_codes:
                    if regex.search(code):
                        slug = str(rule.get("brand_slug", "")).strip() or self._slugify(brand_name)
                        return brand_name, slug

        for code in normalized_codes:
            if code.startswith("jc"):
                return "Jennie Choo", "jennie-choo"
            if code.startswith("lys") or code.startswith("l-") or code.startswith("l "):
                return "Lysilk", "lysilk"
            if code.startswith("sa") or code.startswith("s-") or code.startswith("s "):
                return "Say Studios", "say-studios"
        return "Khác", "khac"

    def _extract_order_ref(self, order: dict[str, Any]) -> str:
        candidates = (
            order.get("display_id"),
            order.get("code"),
            order.get("order_code"),
            order.get("order_id"),
            order.get("id"),
        )
        for candidate in candidates:
            text = str(candidate or "").strip()
            if text:
                return text
        return ""

    def _order_dedupe_key(
        self,
        order: dict[str, Any],
        *,
        fallback_ref: str = "",
        fallback_index: int = 0,
    ) -> str:
        refs = self._extract_order_identity_refs(order, fallback_ref=fallback_ref)
        if refs:
            return self._normalize_text(refs[0])
        return f"row-{fallback_index}"

    def _extract_order_identity_refs(self, order: dict[str, Any], *, fallback_ref: str = "") -> list[str]:
        return self._dedupe_text_refs(
            [
                fallback_ref,
                order.get("display_id"),
                order.get("code"),
                order.get("order_code"),
                order.get("order_id"),
                order.get("id"),
            ]
        )

    @staticmethod
    def _dedupe_text_refs(values: list[Any]) -> list[str]:
        refs: list[str] = []
        seen: set[str] = set()
        for value in values:
            text = str(value or "").strip()
            if not text:
                continue
            normalized = WebReportService._normalize_text(text)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            refs.append(text)
        return refs

    def _extract_status_code(self, order: dict[str, Any]) -> int | None:
        raw = order.get("status")
        if isinstance(raw, bool):
            return None
        try:
            if raw is None:
                return None
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return None

    def _extract_status_label(
        self,
        order: dict[str, Any],
        *,
        status_code: int | None = None,
        status_code_labels: dict[int, str] | None = None,
    ) -> str:
        for key in ("status_name", "status_text", "status_label", "order_status_name"):
            value = str(order.get(key, "")).strip()
            if value:
                return value
        if status_code is None:
            status_code = self._extract_status_code(order)
        if status_code is not None and isinstance(status_code_labels, dict):
            mapped = str(status_code_labels.get(status_code, "")).strip()
            if mapped:
                return mapped
        raw = order.get("status")
        if isinstance(raw, str):
            return raw.strip()
        return ""

    def _is_waiting_status(
        self,
        *,
        code: int | None,
        label: str,
        waiting_codes: set[int],
        waiting_labels: set[str],
    ) -> bool:
        if code is not None and code in waiting_codes:
            return True
        normalized_label = self._normalize_text(label)
        if normalized_label and normalized_label in waiting_labels:
            return True
        if "cho hang" in normalized_label:
            return True
        return False

    def _is_revenue_eligible_status(
        self,
        *,
        code: int | None,
        label: str,
        revenue_codes: set[int],
        revenue_labels: set[str],
    ) -> bool:
        if code is not None and code in revenue_codes:
            return True
        normalized_label = self._normalize_text(label)
        return bool(normalized_label and normalized_label in revenue_labels)

    def _is_returning_status(
        self,
        *,
        code: int | None,
        label: str,
        returning_codes: set[int],
        returning_labels: set[str],
    ) -> bool:
        normalized_label = self._normalize_text(label)
        # Always exclude partial return from "đơn hoàn/đang hoàn".
        if "hoan mot phan" in normalized_label or "partial return" in normalized_label:
            return False

        # When explicit status codes are configured, trust code first to avoid label ambiguity.
        if returning_codes:
            if code is not None:
                return code in returning_codes
            if normalized_label and normalized_label in returning_labels:
                return True
            if "dang hoan" in normalized_label or "da hoan" in normalized_label:
                return True
            if "being_returned" in normalized_label or normalized_label == "returned":
                return True
            return False

        if code is not None and code in returning_codes:
            return True
        if normalized_label and normalized_label in returning_labels:
            return True
        if "dang hoan" in normalized_label or "da hoan" in normalized_label:
            return True
        if "being_returned" in normalized_label or normalized_label == "returned":
            return True
        return False

    def _is_shipping_status(
        self,
        *,
        code: int | None,
        label: str,
        shipping_codes: set[int],
        shipping_labels: set[str],
    ) -> bool:
        if code is not None and code in shipping_codes:
            return True
        normalized_label = self._normalize_text(label)
        if normalized_label and normalized_label in shipping_labels:
            return True
        if "gui hang" in normalized_label or "dang giao" in normalized_label or "shipped" in normalized_label:
            return True
        return False

    def _is_closed_status(
        self,
        *,
        code: int | None,
        label: str,
        closed_codes: set[int],
        closed_labels: set[str],
        is_waiting: bool,
        is_returning: bool,
    ) -> bool:
        if code is not None and code in closed_codes:
            return True
        normalized_label = self._normalize_text(label)
        if normalized_label and normalized_label in closed_labels:
            return True

        has_explicit_closed_map = bool(closed_codes or closed_labels)
        if has_explicit_closed_map:
            return False

        return not is_waiting and not is_returning

    def _extract_order_total_minor(self, order: dict[str, Any]) -> int:
        # Pancake's highlighted "Doanh thu" metric is the amount to collect
        # (COD), not the order's gross or discounted sales value. This also
        # excludes confirmed orders whose COD is zero, matching Pancake's
        # revenue/order-count KPI.
        for key in (
            "cod",
            "money_to_collect",
            "total_price_after_sub_discount",
            "total_price",
            "total",
            "amount_total",
        ):
            value = order.get(key)
            if value is None:
                continue
            return self._to_int(value)
        return 0

    def _extract_item_sku(self, item: dict[str, Any]) -> str:
        variation_info = item.get("variation_info")
        if not isinstance(variation_info, dict):
            variation_info = {}
        candidates = (
            item.get("sku"),
            item.get("display_id"),
            variation_info.get("display_id"),
            variation_info.get("product_id"),
            variation_info.get("sku"),
            variation_info.get("name"),
            item.get("name"),
        )
        for candidate in candidates:
            text = str(candidate or "").strip()
            if text:
                return text
        return "UNKNOWN"

    def _extract_item_color(self, item: dict[str, Any]) -> str:
        variation_info = item.get("variation_info")
        if not isinstance(variation_info, dict):
            variation_info = {}
        for key in ("color", "colour"):
            value = str(variation_info.get(key, "")).strip()
            if value:
                return value
        fields = variation_info.get("fields")
        if isinstance(fields, list):
            for field in fields:
                if not isinstance(field, dict):
                    continue
                name = self._normalize_text(str(field.get("name", "")).strip())
                if "mau" not in name and "color" not in name and "colour" not in name:
                    continue
                value = str(field.get("value", "")).strip()
                if value:
                    return value
        variation_name = str(variation_info.get("name", "")).strip()
        if variation_name:
            parts = [part.strip() for part in re.split(r"[-|/]", variation_name) if part.strip()]
            if len(parts) >= 2:
                return parts[-2]
        return "Khác"

    def _extract_item_size(self, item: dict[str, Any]) -> str:
        variation_info = item.get("variation_info")
        if not isinstance(variation_info, dict):
            variation_info = {}
        raw_size = variation_info.get("size")
        if isinstance(raw_size, str):
            value = raw_size.strip()
            if value:
                return value.upper()
        if isinstance(raw_size, dict):
            for key in ("value", "name", "keyValue", "code"):
                value = str(raw_size.get(key, "")).strip()
                if value:
                    return value.upper()
        fields = variation_info.get("fields")
        if isinstance(fields, list):
            for field in fields:
                if not isinstance(field, dict):
                    continue
                name = self._normalize_text(str(field.get("name", "")).strip())
                if "size" not in name and "kich co" not in name and "kich thuoc" not in name:
                    continue
                value = str(field.get("value") or field.get("keyValue") or "").strip()
                if value:
                    return value.upper()
        candidates = [
            str(item.get("name", "")).strip(),
            str(variation_info.get("name", "")).strip(),
            str(self._extract_item_sku(item)).strip(),
        ]
        size_pattern = re.compile(r"\b(XXXL|XXL|XL|XS|S|M|L|2XL|3XL|4XL)\b", re.IGNORECASE)
        for candidate in candidates:
            match = size_pattern.search(candidate)
            if match:
                return match.group(1).upper()
        return "KHÁC"

    def _extract_item_unit_price_minor(self, item: dict[str, Any]) -> int:
        variation_info = item.get("variation_info")
        if not isinstance(variation_info, dict):
            variation_info = {}
        for key in ("retail_price", "price", "sale_price"):
            raw = variation_info.get(key, item.get(key))
            if raw is None:
                continue
            return max(0, self._to_int(raw))
        return 0

    def _extract_order_datetime(self, order: dict[str, Any], *, tz: timezone | ZoneInfo) -> datetime | None:
        ts_candidates = (
            order.get("inserted_at"),
            order.get("created_at"),
            order.get("created_time"),
            order.get("createdAt"),
            order.get("insertedAt"),
        )
        dt = None
        for raw in ts_candidates:
            dt = self._parse_datetime(raw)
            if dt is not None:
                break
        if dt is None:
            unix_candidates = (
                order.get("inserted_time"),
                order.get("created"),
                order.get("create_time"),
                order.get("created_timestamp"),
            )
            for raw in unix_candidates:
                dt = self._parse_unix_datetime(raw)
                if dt is not None:
                    break
        if dt is None:
            return None
        return dt.astimezone(tz)

    def _extract_order_confirmation_datetime(
        self,
        order: dict[str, Any],
        *,
        tz: timezone | ZoneInfo,
        revenue_codes: set[int],
        revenue_labels: set[str],
    ) -> datetime | None:
        history: list[Any] = []
        # Pancake exposes two different histories: `histories` contains every
        # order edit, while `status_history` contains the actual status timeline.
        # Prefer the latter so a later shipping/edit timestamp cannot move an
        # order's revenue into the wrong report day.
        for key in ("status_history", "status_histories", "histories"):
            candidate = order.get(key)
            if isinstance(candidate, list) and candidate:
                history = candidate
                break
        confirmation_dates: list[datetime] = []
        for event in history:
            if not isinstance(event, dict):
                continue
            event_code = self._extract_history_status_code(event)
            event_label = str(
                event.get("status_name")
                or event.get("status_text")
                or event.get("status_label")
                or ""
            ).strip()
            if not self._is_revenue_eligible_status(
                code=event_code,
                label=event_label,
                revenue_codes=revenue_codes,
                revenue_labels=revenue_labels,
            ):
                continue
            for key in (
                "updated_at",
                "updatedAt",
                "inserted_at",
                "created_at",
                "createdAt",
                "update_at",
                "updateAt",
                "timestamp",
            ):
                dt = self._parse_datetime(event.get(key)) or self._parse_unix_datetime(event.get(key))
                if dt is not None:
                    confirmation_dates.append(dt.astimezone(tz))
                    break
        if confirmation_dates:
            return min(confirmation_dates)

        for key in (
            "confirmed_at",
            "confirmedAt",
            "confirmation_at",
            "confirmationAt",
            "confirm_at",
            "confirmAt",
            "confirmed_time",
            "confirm_time",
            "last_update_status_at",
            "lastUpdateStatusAt",
            "updated_at",
            "updatedAt",
        ):
            dt = self._parse_datetime(order.get(key))
            if dt is not None:
                return dt.astimezone(tz)
            dt = self._parse_unix_datetime(order.get(key))
            if dt is not None:
                return dt.astimezone(tz)
        return None

    def _extract_history_status_code(self, event: dict[str, Any]) -> int | None:
        """Extract a new status from either Pancake history shape."""
        direct_code = self._extract_status_code(event)
        if direct_code is not None:
            return direct_code

        raw_status = event.get("status")
        if isinstance(raw_status, dict):
            for key in ("new", "status", "code", "value"):
                code = self._to_optional_int(raw_status.get(key))
                if code is not None:
                    return code

        for key in ("new_status", "status_code", "new", "code"):
            code = self._to_optional_int(event.get(key))
            if code is not None:
                return code
        return None

    def _load_status_map_config(self) -> dict[str, Any]:
        path = self.settings.web_report_status_map_config_path
        if not path.exists():
            return self._default_status_map_config()
        payload = self._safe_read_json(path)
        if not isinstance(payload, dict):
            return self._default_status_map_config()
        defaults = self._default_status_map_config()
        merged = {**defaults, **payload}
        if not isinstance(merged.get("brand_rules"), list):
            merged["brand_rules"] = defaults.get("brand_rules", [])
        if not isinstance(merged.get("status_code_labels"), dict):
            merged["status_code_labels"] = defaults.get("status_code_labels", {})
        return merged

    def _default_status_map_config(self) -> dict[str, Any]:
        return {
            "waiting_status_codes": [],
            "waiting_status_labels": ["chờ hàng", "cho hang", "waiting"],
            "closed_status_codes": [],
            "closed_status_labels": [],
            "returning_status_codes": [4, 5],
            "returning_status_labels": ["đang hoàn", "đã hoàn", "being_returned", "returned"],
            "shipping_status_codes": [2],
            "shipping_status_labels": ["đã gửi hàng", "dang giao", "shipping"],
            "revenue_status_codes": [11, 12, 13, 20, 1, 8, 9, 2, 3, 16, 4, 15, 5],
            "revenue_status_labels": [
                "đã xác nhận",
                "chờ hàng",
                "chờ in",
                "đã in",
                "đã đặt hàng",
                "đang đóng hàng",
                "chờ chuyển hàng",
                "đã gửi hàng",
                "đã nhận",
                "đã thu tiền",
                "đang hoàn",
                "hoàn một phần",
                "đã hoàn",
            ],
            "pending_reconcile_mode": "match_result",
            "pending_reconcile_td_success_statuses": ["success", "being_returned", "returned"],
            "pending_reconcile_td_order_shipping_statuses": ["SUCCESS", "BEING_RETURNED", "RETURNED"],
            "pending_reconcile_pancake_status_codes": [2],
            "pending_reconcile_cashflow_paid_statuses": ["PAID_TO_SENDER"],
            "pending_reconcile_live_cashflow_refs_enabled": False,
            "pending_reconcile_td_to_pancake_status_codes": {
                "SUCCESS": [3],
                "BEING_RETURNED": [3, 4, 5],
                "RETURNED": [3, 4, 5],
            },
            "status_code_labels": self._default_order_status_code_labels(),
            "pending_reconcile_match_results": ["not_found", "ambiguous", "unmapped_status"],
            "reconcile_received_match_results": ["matched_unique", "already_correct"],
            "reconcile_received_td_statuses": ["success"],
            "reconcile_received_mode": "matched_and_td_status",
            "reconcile_received_live_enabled": True,
            "reconcile_received_live_td_statuses": ["SUCCESS", "BEING_RETURNED", "RETURNED"],
            "brand_rules": [
                {"pattern": r"^JC", "brand_name": "Jennie Choo", "brand_slug": "jennie-choo"},
                {"pattern": r"^(LYS|L-)", "brand_name": "Lysilk", "brand_slug": "lysilk"},
                {"pattern": r"^(SA|S-)", "brand_name": "Say Studios", "brand_slug": "say-studios"},
            ],
        }

    @staticmethod
    def _safe_read_json(path: Path) -> Any:
        try:
            return load_json(path)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _to_int(value: Any, fallback: int = 0) -> int:
        try:
            if value is None:
                return fallback
            return int(float(str(value).replace(",", "").strip()))
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _to_optional_int(value: Any) -> int | None:
        try:
            if value is None:
                return None
            if isinstance(value, bool):
                return None
            return int(float(str(value).replace(",", "").strip()))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_optional_float(value: Any) -> float | None:
        try:
            if value is None:
                return None
            if isinstance(value, bool):
                return None
            return float(str(value).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_generated_ts(payload: dict[str, Any]) -> float:
        raw = str(payload.get("generated_at", "")).strip()
        dt = WebReportService._parse_datetime(raw)
        if dt is None:
            return 0.0
        return dt.timestamp()

    @staticmethod
    def _to_ts(value: datetime | None) -> int:
        if value is None:
            return 0
        return int(value.timestamp())

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        candidate = text.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    @staticmethod
    def _parse_unix_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        try:
            numeric = float(str(value).strip())
        except (TypeError, ValueError):
            return None
        if numeric > 2_000_000_000_000:
            numeric = numeric / 1000.0
        return datetime.fromtimestamp(numeric, tz=timezone.utc)

    @staticmethod
    def _normalize_text(raw: str) -> str:
        text = str(raw or "").strip().lower()
        if not text:
            return ""
        replacements = {
            "à": "a",
            "á": "a",
            "ạ": "a",
            "ả": "a",
            "ã": "a",
            "â": "a",
            "ầ": "a",
            "ấ": "a",
            "ậ": "a",
            "ẩ": "a",
            "ẫ": "a",
            "ă": "a",
            "ằ": "a",
            "ắ": "a",
            "ặ": "a",
            "ẳ": "a",
            "ẵ": "a",
            "è": "e",
            "é": "e",
            "ẹ": "e",
            "ẻ": "e",
            "ẽ": "e",
            "ê": "e",
            "ề": "e",
            "ế": "e",
            "ệ": "e",
            "ể": "e",
            "ễ": "e",
            "ì": "i",
            "í": "i",
            "ị": "i",
            "ỉ": "i",
            "ĩ": "i",
            "ò": "o",
            "ó": "o",
            "ọ": "o",
            "ỏ": "o",
            "õ": "o",
            "ô": "o",
            "ồ": "o",
            "ố": "o",
            "ộ": "o",
            "ổ": "o",
            "ỗ": "o",
            "ơ": "o",
            "ờ": "o",
            "ớ": "o",
            "ợ": "o",
            "ở": "o",
            "ỡ": "o",
            "ù": "u",
            "ú": "u",
            "ụ": "u",
            "ủ": "u",
            "ũ": "u",
            "ư": "u",
            "ừ": "u",
            "ứ": "u",
            "ự": "u",
            "ử": "u",
            "ữ": "u",
            "ỳ": "y",
            "ý": "y",
            "ỵ": "y",
            "ỷ": "y",
            "ỹ": "y",
            "đ": "d",
        }
        for src, dest in replacements.items():
            text = text.replace(src, dest)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def _slugify(value: str) -> str:
        normalized = WebReportService._normalize_text(value)
        normalized = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
        return normalized or "khac"

    def _fmt_currency(self, minor_value: int) -> str:
        thb_major = self._minor_to_thb_major(minor_value)
        vnd_value = self._thb_to_vnd(thb_major)
        return f"{self._fmt_thb_amount(thb_major)} THB (~ {self._fmt_vnd_amount(vnd_value)} VNĐ)"

    def _minor_to_thb_major(self, minor_value: int) -> float:
        factor = max(1, int(self.settings.report_thb_minor_unit_factor))
        return float(minor_value) / float(factor)

    def _thb_to_vnd(self, thb_major: float) -> int:
        rate = float(self.settings.report_thb_to_vnd_rate)
        return int(round(thb_major * rate))

    @staticmethod
    def _calculate_roas(revenue_vnd: int, ads_spend_vnd: int) -> float:
        if ads_spend_vnd <= 0:
            return 0.0
        return round(float(revenue_vnd) / float(ads_spend_vnd), 2)

    @staticmethod
    def _fmt_thb_amount(thb_major: float) -> str:
        rounded = round(float(thb_major), 2)
        if abs(rounded - round(rounded)) < 1e-9:
            return f"{int(round(rounded)):,}"
        return f"{rounded:,.2f}"

    @staticmethod
    def _fmt_vnd_amount(vnd_value: int) -> str:
        return f"{int(vnd_value):,}"

    @staticmethod
    def _fmt_roas(roas: float) -> str:
        return f"{float(roas):,.2f}x"

    @staticmethod
    def _calculate_cost_percent(revenue_vnd: int, spend_vnd: int) -> float:
        if revenue_vnd <= 0 or spend_vnd <= 0:
            return 0.0
        return round(float(spend_vnd) / float(revenue_vnd) * 100.0, 2)

    @staticmethod
    def _fmt_percent(value: float) -> str:
        return f"{float(value):,.2f}%"

    @staticmethod
    def _format_dt(value: datetime | None, *, tz: timezone | ZoneInfo) -> str:
        if value is None:
            return ""
        return value.astimezone(tz).strftime("%H:%M %d-%m-%Y")

    def _resolve_timezone(self) -> timezone | ZoneInfo:
        try:
            return ZoneInfo(self.settings.app_timezone)
        except Exception:  # noqa: BLE001
            return timezone.utc

    @staticmethod
    def _to_int_set(values: Any) -> set[int]:
        result: set[int] = set()
        if not isinstance(values, list):
            return result
        for item in values:
            try:
                result.add(int(str(item).strip()))
            except (TypeError, ValueError):
                continue
        return result

    @staticmethod
    def _to_text_set(values: Any) -> set[str]:
        result: set[str] = set()
        if not isinstance(values, list):
            return result
        for item in values:
            text = WebReportService._normalize_text(str(item).strip())
            if text:
                result.add(text)
        return result

    @staticmethod
    def _config_bool(value: Any, *, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        normalized = WebReportService._normalize_text(str(value))
        if normalized in {"1", "true", "yes", "y", "on", "bat", "enabled"}:
            return True
        if normalized in {"0", "false", "no", "n", "off", "tat", "disabled"}:
            return False
        return default

    @staticmethod
    def _serialize_size_totals(size_map: Any) -> list[dict[str, Any]]:
        normalized = WebReportService._normalize_size_map(size_map)
        return [
            {"size": size, "quantity": quantity}
            for size, quantity in sorted(
                normalized.items(),
                key=lambda item: (item[0] == "KHÁC", item[0]),
            )
        ]

    @staticmethod
    def _normalize_size_map(size_map: Any) -> dict[str, int]:
        if not isinstance(size_map, dict):
            return {}
        result: dict[str, int] = {}
        for key, value in size_map.items():
            size = str(key or "").strip().upper() or "KHÁC"
            result[size] = WebReportService._to_int(result.get(size)) + WebReportService._to_int(value)
        return result

    def _build_status_code_label_map(self, status_cfg: dict[str, Any]) -> dict[int, str]:
        result = self._default_order_status_code_labels()
        custom = status_cfg.get("status_code_labels", {})
        if not isinstance(custom, dict):
            return result
        for raw_code, raw_label in custom.items():
            label = str(raw_label or "").strip()
            if not label:
                continue
            try:
                code = int(str(raw_code).strip())
            except (TypeError, ValueError):
                continue
            result[code] = label
        return result

    @staticmethod
    def _default_order_status_code_labels() -> dict[int, str]:
        # Theo schema OpenAPI Pancake: components.schemas.OrderInfo.properties.status.x-enum-descriptions
        return {
            0: "Mới",
            17: "Chờ xác nhận",
            11: "Chờ hàng",
            12: "Chờ in",
            13: "Đã in",
            20: "Đã đặt hàng",
            1: "Đã xác nhận",
            8: "Đang đóng hàng",
            9: "Chờ chuyển hàng",
            2: "Đã gửi hàng",
            3: "Đã nhận",
            16: "Đã thu tiền",
            4: "Đang hoàn",
            15: "Hoàn một phần",
            5: "Đã hoàn",
            6: "Đã hủy",
            7: "Đã xóa",
        }
