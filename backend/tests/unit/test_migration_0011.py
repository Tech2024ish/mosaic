"""Migration 0011 must recompute exactly the fingerprints the application generates.

Otherwise sales stored before the migration would not be recognized as duplicates when
the same export is imported again afterwards.
"""

import importlib.util
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType

from app.domain.ingestion.contracts import NormalizedSale
from app.domain.ingestion.fingerprint import row_fingerprint, sale_identity

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "0011_tenant_scoped_sales_fingerprints.py"
)


def load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0011", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migrated_fingerprints_match_application_fingerprints() -> None:
    migration = load_migration()
    organization = str(uuid.uuid4())
    # Stored values come back from Numeric(18, 4) with database scale.
    stored = ("P-1", date(2026, 1, 2), Decimal("2.0000"), Decimal("10.5000"), "JHB")
    # The same sale as parsed from a CSV, without trailing zeros.
    parsed = NormalizedSale(7, "P-1", date(2026, 1, 2), Decimal("2"), Decimal("10.5"), "JHB")

    identity = migration.sale_identity(*stored)
    assert identity == sale_identity(parsed)
    for occurrence in (1, 2):
        assert migration.fingerprint(organization, identity, occurrence) == row_fingerprint(
            organization, parsed, occurrence
        )


def test_migration_revision_chain() -> None:
    migration = load_migration()
    assert migration.down_revision == "0010_password_reset"
    assert len(migration.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
