import hashlib
from decimal import Decimal

from app.domain.ingestion.contracts import NormalizedSale

# Matches the Numeric(18, 4) scale of sales_history so fingerprints can be recomputed
# from stored rows and "2", "2.0" and "2.0000" identify the same value.
_DECIMAL_SCALE = Decimal("0.0001")


def canonical_decimal(value: Decimal) -> str:
    return format(value.quantize(_DECIMAL_SCALE), "f")


def sale_identity(sale: NormalizedSale) -> str:
    """Canonical business content of a sale, independent of tenant and position."""
    return "|".join(
        [
            sale.product_code,
            sale.sale_date.isoformat(),
            canonical_decimal(sale.quantity),
            canonical_decimal(sale.unit_price),
            sale.warehouse_code,
        ]
    )


def row_fingerprint(organization_id: str, sale: NormalizedSale, occurrence: int) -> str:
    """Tenant-scoped fingerprint of the ``occurrence``-th identical sale in a file.

    Identical sales are legitimate (two customers buying the same item on the same day),
    so the n-th repetition within a file gets its own identity. Re-importing the same or
    an overlapping export yields the same fingerprints and is still rejected as duplicate.
    """
    if occurrence < 1:
        raise ValueError("occurrence must be positive")
    payload = f"{organization_id}|{sale_identity(sale)}|{occurrence}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_fingerprint(content_sha256: str, dataset_type: str, organization_id: str) -> str:
    return hashlib.sha256(f"{organization_id}|{dataset_type}|{content_sha256}".encode()).hexdigest()
