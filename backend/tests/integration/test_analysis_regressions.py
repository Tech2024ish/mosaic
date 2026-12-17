"""Regression tests for ingestion, auth and export defects found during project analysis."""

import hashlib
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.logging import request_id_middleware
from app.core.rate_limit import SlidingWindowLimiter
from app.core.security import hash_password
from app.domain.ingestion.contracts import NormalizedSale
from app.domain.ingestion.fingerprint import canonical_decimal, sale_identity
from app.infrastructure.storage.local import LocalFileStorage
from app.models.base import Base
from app.models.email_verification_token import EmailVerificationToken
from app.models.import_job import ImportJob, ImportStatus
from app.models.import_processing_attempt import ImportProcessingAttempt
from app.models.organization import Organization
from app.models.product import Product
from app.models.sales_history import SalesHistory
from app.models.user import User
from app.schemas.analytics import TrendPeriod
from app.services import google_auth_service, import_service
from app.services.analytics_service import sales_analytics, sales_trend
from app.services.csv_safety import spreadsheet_safe
from app.services.import_service import (
    DuplicateImportError,
    cancel_import_job,
    create_import_job,
    fail_stale_imports,
    process_import_job,
    retry_import_job,
)

SALES_HEADER = "SKU,Date,Qty,Price,Warehouse\n"


class Env:
    def __init__(self, root: Path) -> None:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.factory = sessionmaker(bind=engine)
        self.db = self.factory()
        self.storage = LocalFileStorage(str(root), 1_000_000)
        self.orgs: list[Organization] = []
        self.users: list[User] = []
        for name in ("a", "b"):
            org = Organization(name=name, slug=f"org-{name}")
            self.db.add(org)
            self.db.flush()
            user = User(organization_id=org.id, email=f"{name}@example.com", name=name)
            self.db.add(user)
            self.db.flush()
            self.orgs.append(org)
            self.users.append(user)
        self.db.commit()

    def submit(self, index: int, content: str, dataset: str = "sales_history") -> ImportJob:
        key = f"{uuid.uuid4()}.upload"
        (self.storage.root / key).write_text(content, encoding="utf-8")
        org, user = self.orgs[index], self.users[index]
        return create_import_job(
            self.db,
            org.id,
            user.id,
            dataset,
            f"{dataset}.csv",
            key,
            hashlib.sha256(content.encode()).hexdigest(),
            len(content),
        )

    def run(self, job: ImportJob) -> ImportJob:
        process_import_job(job.id, self.storage, self.factory)
        self.db.expire_all()
        stored = self.db.get(ImportJob, job.id)
        assert stored is not None
        return stored

    def import_csv(self, index: int, content: str, dataset: str = "sales_history") -> ImportJob:
        return self.run(self.submit(index, content, dataset))

    def sales_count(self, index: int) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(SalesHistory)
                .where(SalesHistory.organization_id == self.orgs[index].id)
            )
            or 0
        )


@pytest.fixture
def env() -> Iterator[Env]:
    root = Path(f".regression-storage-{uuid.uuid4().hex}")
    environment = Env(root)
    try:
        yield environment
    finally:
        environment.db.close()
        shutil.rmtree(root, ignore_errors=True)


def test_identical_sales_in_different_tenants_are_both_stored(env: Env) -> None:
    rows = SALES_HEADER + "P-1,2026-01-02,2,10,JHB\n"
    first = env.import_csv(0, rows)
    second = env.import_csv(1, rows)

    assert (first.successful_rows, first.failed_rows) == (1, 0)
    assert (second.successful_rows, second.failed_rows) == (1, 0)
    assert env.sales_count(0) == env.sales_count(1) == 1


def test_repeated_sales_are_kept_and_reimports_are_still_deduplicated(env: Env) -> None:
    two_sales = SALES_HEADER + "P-1,2026-01-02,1,10,JHB\nP-1,2026-01-02,1,10,JHB\n"
    assert env.import_csv(0, two_sales).successful_rows == 2
    assert env.sales_count(0) == 2

    # Same rows in a differently formatted file: still recognized as already imported.
    reformatted = SALES_HEADER + "p-1,2026-01-02,1.00,10.0,jhb\np-1,2026-01-02,1,10,JHB\n"
    again = env.import_csv(0, reformatted)
    assert (again.successful_rows, again.failed_rows) == (0, 2)

    # An overlapping export that contains one more identical sale adds exactly one row.
    three_sales = two_sales + "P-1,2026-01-02,1,10,JHB\n"
    overlap = env.import_csv(0, three_sales)
    assert (overlap.successful_rows, overlap.failed_rows) == (1, 2)
    assert env.sales_count(0) == 3


def test_duplicate_lookup_works_across_batches(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(import_service, "FINGERPRINT_LOOKUP_BATCH", 2)
    rows = SALES_HEADER + "".join(f"P-{i},2026-01-02,1,10,JHB\n" for i in range(7))
    assert env.import_csv(0, rows).successful_rows == 7
    again = env.import_csv(0, rows + "P-99,2026-01-02,1,10,JHB\n")
    assert (again.successful_rows, again.failed_rows) == (1, 7)


def test_failed_rows_count_rows_not_issues(env: Env) -> None:
    job = env.import_csv(0, SALES_HEADER + ",,,,\nP-1,bad,-1,x,JHB\nP-2,2026-01-02,1,10,JHB\n")

    assert (job.total_rows, job.successful_rows, job.failed_rows) == (3, 1, 2)
    assert job.error_summary is not None
    assert job.error_summary["error_count"] == 8


def test_sales_codes_are_normalized_so_filters_and_joins_match(env: Env) -> None:
    env.db.add(Product(organization_id=env.orgs[0].id, product_code="P-1", name="Widget"))
    env.db.commit()
    env.import_csv(0, SALES_HEADER + " p-1 ,2026-01-02,2,10, jhb \n")

    stored = env.db.scalar(select(SalesHistory))
    assert stored is not None
    assert (stored.product_code, stored.warehouse_code) == ("P-1", "JHB")
    filtered = sales_analytics(env.db, env.orgs[0].id, product_code="p-1", warehouse_code="jhb")
    assert filtered.sales_count == 1


def test_cancelled_master_import_persists_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = env.submit(0, "product_code,product_name\nP-1,Widget\nP-2,Gadget\n", "products")
    original = import_service.normalize_master_row

    def cancel_during_processing(row: Any, dataset_type: str) -> Any:
        with env.factory() as other:
            stored = other.get(ImportJob, job.id)
            assert stored is not None
            if stored.status == ImportStatus.PROCESSING.value:
                cancel_import_job(other, stored, env.users[0].id)
        return original(row, dataset_type)

    monkeypatch.setattr(import_service, "normalize_master_row", cancel_during_processing)
    stored = env.run(job)

    assert stored.status == ImportStatus.CANCELLED.value
    assert env.db.scalar(select(func.count()).select_from(Product)) == 0
    attempt = env.db.scalar(select(ImportProcessingAttempt))
    assert attempt is not None
    assert attempt.status == ImportStatus.CANCELLED.value
    assert attempt.duration_seconds is not None


def test_master_import_records_attempt_duration(env: Env) -> None:
    env.import_csv(0, "product_code,product_name\nP-1,Widget\n", "products")
    attempt = env.db.scalar(select(ImportProcessingAttempt))
    assert attempt is not None
    assert attempt.status == ImportStatus.COMPLETED.value
    assert attempt.duration_seconds is not None


def test_cancelled_file_can_be_uploaded_again(env: Env) -> None:
    content = SALES_HEADER + "P-1,2026-01-02,1,10,JHB\n"
    first = env.submit(0, content)
    cancel_import_job(env.db, first, env.users[0].id)

    second = env.submit(0, content)
    assert second.id != first.id
    with pytest.raises(DuplicateImportError):
        env.submit(0, content)


def test_stale_imports_are_failed_and_recent_ones_are_left_alone(env: Env) -> None:
    stale = env.submit(0, SALES_HEADER + "P-1,2026-01-02,1,10,JHB\n")
    recent = env.submit(0, SALES_HEADER + "P-2,2026-01-02,1,10,JHB\n")
    stale.updated_at = datetime.now(UTC) - timedelta(hours=3)
    env.db.commit()

    assert fail_stale_imports(env.db, timedelta(hours=1)) == 1
    env.db.expire_all()
    assert env.db.get(ImportJob, stale.id).status == ImportStatus.FAILED.value  # type: ignore[union-attr]
    assert env.db.get(ImportJob, recent.id).status == ImportStatus.PENDING.value  # type: ignore[union-attr]


def test_retried_old_import_is_not_treated_as_stale(env: Env) -> None:
    job = env.submit(0, SALES_HEADER + "P-1,2026-01-02,1,10,JHB\n")
    job.status = ImportStatus.FAILED.value
    job.created_at = job.updated_at = datetime.now(UTC) - timedelta(hours=3)
    env.db.commit()

    retried = retry_import_job(env.db, job, env.users[0].id)
    assert retried.status == ImportStatus.PENDING.value
    assert fail_stale_imports(env.db, timedelta(hours=1)) == 0


def test_weekly_trend_keys_start_on_monday_like_postgresql(env: Env) -> None:
    # 2026-01-07 is a Wednesday and 2026-01-11 a Sunday: both in the week of Monday 5th.
    env.import_csv(0, SALES_HEADER + "P-1,2026-01-07,1,10,JHB\nP-1,2026-01-11,1,10,JHB\n")
    trend = sales_trend(env.db, env.orgs[0].id, TrendPeriod.WEEK)
    assert [(item.period, item.sales_count) for item in trend.data] == [("2026-01-05", 2)]


def test_google_sign_in_cannot_inherit_an_unverified_password(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "google_client_id", "client")
    monkeypatch.setattr(settings, "google_client_secret", "secret")
    squatter = env.users[0]
    squatter.password_hash = hash_password("attacker-known-password")
    squatter.email_verified_at = None
    env.db.add(
        EmailVerificationToken(
            user_id=squatter.id,
            token_hash="0" * 64,
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
    )
    env.db.commit()
    monkeypatch.setattr(
        google_auth_service, "_post_form", lambda url, values: {"access_token": "token"}
    )
    monkeypatch.setattr(
        google_auth_service,
        "_get_json",
        lambda url, token: {
            "sub": "google-subject",
            "email": squatter.email,
            "email_verified": True,
            "name": "Real Owner",
        },
    )

    google_auth_service.authenticate_google_callback(env.db, "code")
    env.db.expire_all()
    owner = env.db.get(User, squatter.id)
    assert owner is not None
    assert owner.google_subject == "google-subject"
    assert owner.password_hash is None
    assert all(token.used_at is not None for token in owner.email_verification_tokens)


def test_rate_limiter_blocks_after_limit_and_recovers() -> None:
    limiter = SlidingWindowLimiter(window_seconds=60)
    assert limiter.check({"login:1.2.3.4": 2}, now=0) is None
    assert limiter.check({"login:1.2.3.4": 2}, now=1) is None
    assert limiter.check({"login:1.2.3.4": 2}, now=2) == pytest.approx(58)
    assert limiter.check({"login:5.6.7.8": 2}, now=2) is None
    assert limiter.check({"login:1.2.3.4": 2}, now=61) is None


def test_rate_limiter_bounds_an_account_across_many_ips() -> None:
    limiter = SlidingWindowLimiter(window_seconds=60)
    for ip in range(3):
        assert limiter.check({"login:subject:victim": 3, f"login:ip:{ip}": 100}, now=ip) is None
    blocked = limiter.check({"login:subject:victim": 3, "login:ip:new": 100}, now=5)
    assert blocked == pytest.approx(55)
    # A rejected attempt is not charged to the other bucket.
    assert limiter.check({"login:ip:new": 1}, now=5) is None


def test_rate_limiter_memory_is_bounded() -> None:
    limiter = SlidingWindowLimiter(window_seconds=60, max_keys=50)
    for index in range(500):
        limiter.check({f"login:subject:user{index}": 1}, now=0)
    assert len(limiter) == 50


def test_unhandled_errors_return_request_id() -> None:
    app = FastAPI()
    app.middleware("http")(request_id_middleware)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("unexpected")

    response = TestClient(app).get("/boom", headers={"X-Request-ID": "trace-123"})
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "trace-123"
    assert response.json() == {
        "code": "internal_error",
        "message": "Internal server error",
        "request_id": "trace-123",
    }


def test_spreadsheet_formulas_are_neutralized() -> None:
    assert spreadsheet_safe('=HYPERLINK("http://x")') == '\'=HYPERLINK("http://x")'
    assert spreadsheet_safe("@SUM(A1)") == "'@SUM(A1)"
    assert spreadsheet_safe("Widget") == "Widget"
    assert spreadsheet_safe(-5) == -5
    assert spreadsheet_safe("-12.5") == "-12.5"
    assert spreadsheet_safe("+44 20 7946 0000") == "+44 20 7946 0000"
    assert spreadsheet_safe("-X1") == "'-X1"
    assert spreadsheet_safe("+1+cmd|' /C calc'!A0") == "'+1+cmd|' /C calc'!A0"


def test_canonical_decimals_match_database_scale() -> None:
    sale = NormalizedSale(2, "P-1", date(2026, 1, 2), Decimal("2"), Decimal("10.5"), "JHB")
    assert canonical_decimal(Decimal("2")) == canonical_decimal(Decimal("2.0000")) == "2.0000"
    assert sale_identity(sale) == "P-1|2026-01-02|2.0000|10.5000|JHB"
