"""Canonical SKU mapping for the Thailand POS and fulfillment handoff.

The brand POS keeps its supplier/variation code (for example ``9689-2``).
The Thailand POS uses a stable, human-readable SKU built from product code,
English color and size (for example ``9689-Black-M``).  This module is the
small, side-effect-free boundary between those two identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import unicodedata
from typing import Any, Iterable, Mapping


# Keep grouped sizes as a single POS attribute when that is how the brand
# sells the variant. This preserves the one-to-one mapping to the supplier
# code and avoids creating duplicate inventory for a single source SKU.
ALLOWED_SIZES = frozenset(
    {"XS", "S", "M", "L", "XL", "XXL", "S/M", "L/XL", "FreeSize"}
)


class ThaiSkuCatalogError(ValueError):
    """Raised when a mapping cannot safely be used in production."""


def _required_text(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ThaiSkuCatalogError(f"Thiếu trường bắt buộc: {field}")
    return text


def normalize_product_code(value: Any) -> str:
    """Normalize a product code while retaining meaningful hyphens."""

    raw = _required_text(value, "product_code").upper()
    if any(char.isspace() for char in raw):
        raise ThaiSkuCatalogError(f"Mã sản phẩm không được có khoảng trắng: {raw!r}")
    if not re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", raw):
        raise ThaiSkuCatalogError(f"Mã sản phẩm chứa ký tự không hợp lệ: {raw!r}")
    return raw


def normalize_brand_variant_code(value: Any) -> str:
    """Keep the brand code readable; only trim surrounding whitespace."""

    raw = _required_text(value, "brand_variant_code")
    if any(char.isspace() for char in raw):
        raise ThaiSkuCatalogError(f"Mã biến thể nhãn không được có khoảng trắng: {raw!r}")
    return raw


def normalize_color_token(value: Any) -> str:
    """Return a compact English color token suitable for the SKU.

    The English value is intentionally explicit: this function does not
    translate Vietnamese input.  Multi-word colors become ``NudeBeige`` so
    the SKU still has exactly three logical parts separated by hyphens.
    """

    raw = unicodedata.normalize("NFKC", _required_text(value, "color_en"))
    if not raw.isascii():
        raise ThaiSkuCatalogError(
            f"Màu SKU phải là tiếng Anh không dấu ASCII: {value!r}"
        )
    words = re.findall(r"[A-Za-z0-9]+", raw)
    if not words or "".join(words) != re.sub(r"[ _-]+", "", raw):
        raise ThaiSkuCatalogError(f"Tên màu không hợp lệ: {value!r}")
    return "".join(word[:1].upper() + word[1:].lower() for word in words)


def normalize_size(value: Any) -> str:
    """Normalize the approved size vocabulary."""

    raw = _required_text(value, "size")
    compact = re.sub(r"[ _-]+", "", raw).upper()
    if compact == "FREESIZE" or compact == "ONESIZE":
        return "FreeSize"
    if compact not in ALLOWED_SIZES:
        raise ThaiSkuCatalogError(
            f"Size không nằm trong danh sách chuẩn {sorted(ALLOWED_SIZES)}: {value!r}"
        )
    return compact


def _lookup_key(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).upper()


def _sku_lookup_key(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def build_thai_sku(product_code: Any, color_en: Any, size: Any) -> str:
    """Build the canonical Thailand POS SKU."""

    return "-".join(
        (
            normalize_product_code(product_code),
            normalize_color_token(color_en),
            normalize_size(size),
        )
    )


@dataclass(frozen=True)
class SkuMapping:
    brand: str
    brand_variant_code: str
    product_code: str
    product_name: str
    source_color: str
    color_en: str
    size: str
    thai_sku: str
    mapping_version: str = "v1"
    active: bool = True

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "SkuMapping":
        if not isinstance(raw, Mapping):
            raise ThaiSkuCatalogError("Mỗi mapping phải là một object.")
        product_code = normalize_product_code(raw.get("product_code"))
        color_en = normalize_color_token(raw.get("color_en"))
        size = normalize_size(raw.get("size"))
        expected_sku = build_thai_sku(product_code, color_en, size)
        supplied_sku = str(raw.get("thai_sku") or "").strip()
        if supplied_sku and _sku_lookup_key(supplied_sku) != _sku_lookup_key(expected_sku):
            raise ThaiSkuCatalogError(
                f"thai_sku {supplied_sku!r} không khớp SKU chuẩn {expected_sku!r}."
            )
        return cls(
            brand=_required_text(raw.get("brand"), "brand"),
            brand_variant_code=normalize_brand_variant_code(raw.get("brand_variant_code")),
            product_code=product_code,
            product_name=str(raw.get("product_name") or "").strip(),
            source_color=str(raw.get("source_color") or "").strip(),
            color_en=color_en,
            size=size,
            thai_sku=expected_sku,
            mapping_version=str(raw.get("mapping_version") or "v1").strip() or "v1",
            active=bool(raw.get("active", True)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "brand": self.brand,
            "brand_variant_code": self.brand_variant_code,
            "product_code": self.product_code,
            "product_name": self.product_name,
            "source_color": self.source_color,
            "color_en": self.color_en,
            "size": self.size,
            "thai_sku": self.thai_sku,
            "mapping_version": self.mapping_version,
            "active": self.active,
        }


class ThaiSkuCatalog:
    """Validated, immutable in-memory catalog for one or more brands."""

    def __init__(self, mappings: Iterable[SkuMapping]) -> None:
        self.mappings = tuple(mappings)
        errors: list[str] = []
        active_by_brand_code: dict[str, SkuMapping] = {}
        active_by_sku: dict[str, SkuMapping] = {}
        for mapping in self.mappings:
            brand_key = f"{_lookup_key(mapping.brand)}:{_lookup_key(mapping.brand_variant_code)}"
            sku_key = _sku_lookup_key(mapping.thai_sku)
            if mapping.active and brand_key in active_by_brand_code:
                errors.append(
                    f"Trùng mã biến thể nhãn đang hoạt động: {mapping.brand_variant_code}"
                )
            if mapping.active and sku_key in active_by_sku:
                errors.append(f"Trùng SKU Thái đang hoạt động: {mapping.thai_sku}")
            if mapping.active:
                active_by_brand_code[brand_key] = mapping
                active_by_sku[sku_key] = mapping
        if errors:
            raise ThaiSkuCatalogError("\n".join(errors))
        self._by_brand_code = active_by_brand_code
        self._by_sku = active_by_sku

    def resolve_brand_variant(
        self, brand: Any, candidates: Iterable[Any]
    ) -> SkuMapping | None:
        brand_key = _lookup_key(brand)
        for candidate in candidates:
            mapping = self._by_brand_code.get(f"{brand_key}:{_lookup_key(candidate)}")
            if mapping is not None:
                return mapping
        return None

    def resolve_brand_variant_any(self, candidates: Iterable[Any]) -> SkuMapping | None:
        """Resolve a supplier code when the order does not carry brand name."""

        matches: dict[str, SkuMapping] = {}
        candidate_keys = {_lookup_key(candidate) for candidate in candidates if str(candidate or "").strip()}
        for key, mapping in self._by_brand_code.items():
            _, brand_code = key.split(":", 1)
            if brand_code in candidate_keys:
                matches[_sku_lookup_key(mapping.thai_sku)] = mapping
        if len(matches) > 1:
            brands = sorted({mapping.brand for mapping in matches.values()})
            raise ThaiSkuCatalogError(
                f"Mã biến thể nhãn dùng ở nhiều brand, cần thêm brand: {brands}"
            )
        return next(iter(matches.values()), None)

    def resolve(self, value: Any, *, brand: Any = "") -> SkuMapping | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        if brand:
            mapping = self.resolve_brand_variant(brand, [raw])
            if mapping is not None:
                return mapping
        return self._by_sku.get(_sku_lookup_key(raw))

    def pos_catalog_rows(self) -> list[dict[str, Any]]:
        """Rows ready for POS import or manual catalog update."""

        return [
            {
                "brand": mapping.brand,
                "product_code": mapping.product_code,
                "product_name": mapping.product_name,
                "color": mapping.color_en,
                "size": mapping.size,
                "sku": mapping.thai_sku,
                "supplier_sku": mapping.brand_variant_code,
                "active": mapping.active,
            }
            for mapping in self.mappings
            if mapping.active
        ]

    def fulfillment_rows(self, order_lines: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Expand order lines into dual-code rows for fulfillment receiving/picking."""

        rows: list[dict[str, Any]] = []
        for line in order_lines:
            brand = str(line.get("brand") or "").strip()
            thai_sku = str(line.get("thai_sku") or line.get("sku") or "").strip()
            brand_code = str(line.get("brand_variant_code") or "").strip()
            mapping = self.resolve(thai_sku, brand=brand) if thai_sku else None
            if mapping is None and brand_code:
                mapping = self.resolve_brand_variant(brand, [brand_code])
            if mapping is None:
                raise ThaiSkuCatalogError(
                    f"Không tìm thấy mapping cho dòng fulfillment: {dict(line)!r}"
                )
            try:
                quantity = int(line.get("quantity", 0))
            except (TypeError, ValueError) as exc:
                raise ThaiSkuCatalogError(f"Số lượng không hợp lệ: {line!r}") from exc
            if quantity <= 0:
                raise ThaiSkuCatalogError(f"Số lượng phải lớn hơn 0: {line!r}")
            rows.append(
                {
                    "inbound_id": str(line.get("inbound_id") or "").strip(),
                    "carton_id": str(line.get("carton_id") or "").strip(),
                    "order_id": str(line.get("order_id") or "").strip(),
                    "brand": mapping.brand,
                    "thai_sku": mapping.thai_sku,
                    "brand_variant_code": mapping.brand_variant_code,
                    "product_code": mapping.product_code,
                    "color": mapping.color_en,
                    "size": mapping.size,
                    "quantity": quantity,
                    "mapping_version": mapping.mapping_version,
                }
            )
        return rows


def load_catalog(path: str | Path) -> ThaiSkuCatalog:
    """Load and validate a JSON mapping file."""

    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ThaiSkuCatalogError(f"Không đọc được file mapping {source}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ThaiSkuCatalogError(f"JSON mapping hỏng {source}: {exc}") from exc
    raw_mappings = payload.get("mappings") if isinstance(payload, Mapping) else payload
    if not isinstance(raw_mappings, list):
        raise ThaiSkuCatalogError("File mapping phải có mảng 'mappings'.")
    mappings: list[SkuMapping] = []
    errors: list[str] = []
    for index, raw in enumerate(raw_mappings, start=1):
        try:
            mappings.append(SkuMapping.from_dict(raw))
        except ThaiSkuCatalogError as exc:
            errors.append(f"Dòng mapping {index}: {exc}")
    if errors:
        raise ThaiSkuCatalogError("\n".join(errors))
    return ThaiSkuCatalog(mappings)
