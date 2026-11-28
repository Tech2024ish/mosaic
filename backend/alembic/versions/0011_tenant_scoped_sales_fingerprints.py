"""Scope sales row fingerprints to the tenant and normalize sales business codes.

Previously ``sales_history.row_fingerprint`` was globally unique and did not include the
organization, so an identical sale imported by one tenant was rejected for every other
tenant. Identical sales within a file were also collapsed into one.

This migration:
1. uppercases/trims stored product and warehouse codes to match master data;
2. recomputes every fingerprint as sha256(org | canonical sale | occurrence);
3. replaces the global unique constraint with (organization_id, row_fingerprint).

The code normalization in step 1 cannot be reversed by the downgrade.
"""

import hashlib
from collections import defaultdict
from datetime import date
from decimal import Decimal

import sqlalchemy as sa

from alembic import op

revision = "0011_tenant_sales_fingerprints"
down_revision = "0010_password_reset"
branch_labels = None
depends_on = None

_SCALE = Decimal("0.0001")
_BATCH = 1000


def _canonical(value: Decimal) -> str:
    return format(Decimal(value).quantize(_SCALE), "f")


def sale_identity(
    product_code: str, sale_date: date, quantity: Decimal, unit_price: Decimal, warehouse_code: str
) -> str:
    """Frozen copy of app.domain.ingestion.fingerprint.sale_identity at this revision."""
    return "|".join(
        [
            product_code,
            sale_date.isoformat(),
            _canonical(quantity),
            _canonical(unit_price),
            warehouse_code,
        ]
    )


def fingerprint(organization_id: str, identity: str, occurrence: int) -> str:
    """Frozen copy of app.domain.ingestion.fingerprint.row_fingerprint at this revision."""
    return hashlib.sha256(f"{organization_id}|{identity}|{occurrence}".encode()).hexdigest()


def upgrade() -> None:
    op.drop_constraint("uq_sales_history_row_fingerprint", "sales_history", type_="unique")
    op.execute(
        "UPDATE sales_history SET product_code = upper(trim(product_code)), "
        "warehouse_code = upper(trim(warehouse_code))"
    )

    connection = op.get_bind()
    sales = sa.table(
        "sales_history",
        sa.column("id", sa.Uuid()),
        sa.column("organization_id", sa.Uuid()),
        sa.column("product_code", sa.String()),
        sa.column("sale_date", sa.Date()),
        sa.column("quantity", sa.Numeric(18, 4)),
        sa.column("unit_price", sa.Numeric(18, 4)),
        sa.column("warehouse_code", sa.String()),
        sa.column("source_row_number", sa.Integer()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("row_fingerprint", sa.String(64)),
    )
    # Stream rows through a server-side cursor so memory stays flat on large tables;
    # the updates below run on the same connection and transaction while it is open.
    # The option is set on the statement: Connection.execution_options() would change
    # the connection itself, and executemany is not allowed on server-side cursors.
    rows = connection.execute(
        sa.select(
            sales.c.id,
            sales.c.organization_id,
            sales.c.product_code,
            sales.c.sale_date,
            sales.c.quantity,
            sales.c.unit_price,
            sales.c.warehouse_code,
        )
        .order_by(
            sales.c.organization_id,
            sales.c.created_at,
            sales.c.source_row_number,
            sales.c.id,
        )
        .execution_options(stream_results=True, yield_per=_BATCH)
    )

    occurrences: dict[tuple[str, str], int] = defaultdict(int)
    update = (
        sa.update(sales)
        .where(sales.c.id == sa.bindparam("row_id"))
        .values(row_fingerprint=sa.bindparam("fingerprint"))
    )
    batch: list[dict[str, object]] = []
    for row in rows:
        identity = sale_identity(
            row.product_code, row.sale_date, row.quantity, row.unit_price, row.warehouse_code
        )
        organization = str(row.organization_id)
        occurrences[(organization, identity)] += 1
        batch.append(
            {
                "row_id": row.id,
                "fingerprint": fingerprint(
                    organization, identity, occurrences[(organization, identity)]
                ),
            }
        )
        if len(batch) >= _BATCH:
            connection.execute(update, batch)
            batch = []
    if batch:
        connection.execute(update, batch)

    op.create_unique_constraint(
        "uq_sales_history_org_row_fingerprint",
        "sales_history",
        ["organization_id", "row_fingerprint"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_sales_history_org_row_fingerprint", "sales_history", type_="unique")
    # Tenant-scoped fingerprints include the organization ID, so they are globally unique.
    op.create_unique_constraint(
        "uq_sales_history_row_fingerprint", "sales_history", ["row_fingerprint"]
    )
