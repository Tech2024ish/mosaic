import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.session import sessionmaker

from app.domain.ingestion.audit_policy import ImportEventType
from app.domain.ingestion.contracts import NormalizedSale, ValidationIssue
from app.domain.ingestion.failure import FailureCategory, classify_failure
from app.domain.ingestion.fingerprint import file_fingerprint, row_fingerprint, sale_identity
from app.domain.ingestion.registry import get_dataset_parser
from app.domain.ingestion.retry_policy import can_cancel, can_retry
from app.domain.ingestion.sales import normalize_and_validate
from app.domain.master_data.normalization import normalize_master_row
from app.infrastructure.storage.local import LocalFileStorage
from app.models.import_error import ImportError
from app.models.import_event import ImportEvent
from app.models.import_job import DatasetType, ImportJob, ImportStatus
from app.models.import_processing_attempt import ImportProcessingAttempt
from app.models.inventory_snapshot import InventorySnapshot
from app.models.product import Product
from app.models.sales_history import SalesHistory
from app.models.staging_sales_record import StagingSalesRecord
from app.models.supplier import Supplier
from app.models.warehouse import Warehouse

logger = logging.getLogger(__name__)


class DuplicateImportError(ValueError):
    def __init__(self, existing_job_id: str) -> None:
        super().__init__("This file has already been imported for this organization")
        self.existing_job_id = existing_job_id


class ImportNotRetryableError(ValueError):
    pass


class ImportNotCancellableError(ValueError):
    pass


def create_import_job(
    db: Session,
    organization_id: uuid.UUID,
    created_by: uuid.UUID,
    dataset_type: str,
    original_filename: str,
    storage_key: str,
    content_sha256: str,
    file_size_bytes: int,
) -> ImportJob:
    fingerprint = file_fingerprint(content_sha256, dataset_type, str(organization_id))
    # Cancelled jobs cannot be retried, so they must not block re-uploading the same file.
    existing = db.scalar(
        select(ImportJob).where(
            ImportJob.organization_id == organization_id,
            ImportJob.dataset_type == dataset_type,
            ImportJob.content_sha256 == content_sha256,
            ImportJob.status != ImportStatus.CANCELLED.value,
        )
    )
    if existing:
        raise DuplicateImportError(str(existing.id))
    job = ImportJob(
        organization_id=organization_id,
        created_by=created_by,
        dataset_type=dataset_type,
        original_filename=Path(original_filename).name[:255],
        storage_key=storage_key,
        content_sha256=content_sha256,
        file_size_bytes=file_size_bytes,
        status=ImportStatus.PENDING.value,
        processing_metadata={"import_fingerprint": fingerprint},
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise DuplicateImportError("unknown") from exc
    db.refresh(job)
    record_import_event(db, job, ImportEventType.CREATED, created_by)
    logger.info(
        "Import accepted",
        extra={
            "import_id": str(job.id),
            "organization_id": str(organization_id),
            "user_id": str(created_by),
            "dataset_type": dataset_type,
            "status": job.status,
        },
    )
    return job


def record_import_event(
    db: Session,
    job: ImportJob,
    event_type: ImportEventType,
    actor_id: uuid.UUID | None = None,
    metadata: dict[str, object] | None = None,
) -> ImportEvent:
    event = ImportEvent(
        import_job_id=job.id,
        organization_id=job.organization_id,
        event_type=event_type.value,
        actor_id=actor_id,
        event_metadata=metadata,
        created_at=datetime.now(UTC),
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


def start_processing_attempt(db: Session, job: ImportJob, started_at: datetime) -> uuid.UUID:
    latest = db.scalar(
        select(func.max(ImportProcessingAttempt.attempt_number)).where(
            ImportProcessingAttempt.import_job_id == job.id
        )
    )
    attempt = ImportProcessingAttempt(
        import_job_id=job.id,
        organization_id=job.organization_id,
        attempt_number=(latest or 0) + 1,
        started_at=started_at,
        status=ImportStatus.PROCESSING.value,
    )
    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return attempt.id


def finish_processing_attempt(
    db: Session,
    attempt_id: uuid.UUID,
    status: str,
    finished_at: datetime,
    failure_category: FailureCategory | None = None,
    started_at: datetime | None = None,
) -> None:
    attempt = db.get(ImportProcessingAttempt, attempt_id)
    if attempt is None:
        return
    attempt.status = status
    attempt.finished_at = finished_at
    attempt.failure_category = failure_category.value if failure_category else None
    if started_at is not None:
        attempt.duration_seconds = Decimal(str((finished_at - started_at).total_seconds()))
    db.commit()


CANCELLATION_CHECK_INTERVAL = 100
FINGERPRINT_LOOKUP_BATCH = 1000
HEARTBEAT_INTERVAL = timedelta(minutes=1)


class _Heartbeat:
    """Refresh a running job's ``updated_at`` so startup recovery leaves it alone.

    Import work runs in one long transaction, so the heartbeat commits through its own
    short session. SQLite allows only one writer and the import transaction already
    holds the write lock, so the heartbeat is skipped there (SQLite is development-only).
    """

    def __init__(
        self, session_factory: sessionmaker[Session], job_id: uuid.UUID, enabled: bool
    ) -> None:
        self._session_factory = session_factory
        self._job_id = job_id
        self._enabled = enabled
        self._last = datetime.now(UTC)

    def beat(self) -> None:
        now = datetime.now(UTC)
        if not self._enabled or now - self._last < HEARTBEAT_INTERVAL:
            return
        self._last = now
        try:
            with self._session_factory() as db:
                db.execute(
                    update(ImportJob)
                    .where(
                        ImportJob.id == self._job_id,
                        ImportJob.status == ImportStatus.PROCESSING.value,
                    )
                    .values(updated_at=now)
                    .execution_options(synchronize_session=False)
                )
                db.commit()
        except SQLAlchemyError:
            logger.warning(
                "Import heartbeat failed",
                extra={"import_id": str(self._job_id), "event_name": "import_heartbeat_failed"},
            )


def _is_cancelled(db: Session, job_id: uuid.UUID) -> bool:
    return (
        db.scalar(select(ImportJob.status).where(ImportJob.id == job_id))
        == ImportStatus.CANCELLED.value
    )


def _failed_row_count(issues: list[ValidationIssue]) -> int:
    """A row with several validation issues is still one failed row."""
    return len({issue.row_number for issue in issues})


def _abandon_cancelled(
    db: Session, job: ImportJob, attempt_id: uuid.UUID | None, started: datetime
) -> None:
    """Discard uncommitted work for a cancelled job, then record the attempt outcome."""
    db.rollback()
    logger.info(
        "Import cancelled",
        extra={"import_id": str(job.id), "organization_id": str(job.organization_id)},
    )
    if attempt_id is not None:
        finish_processing_attempt(
            db,
            attempt_id,
            ImportStatus.CANCELLED.value,
            datetime.now(UTC),
            FailureCategory.CANCELLATION,
            started,
        )


def _existing_sales_fingerprints(
    db: Session, organization_id: uuid.UUID, fingerprints: set[str]
) -> set[str]:
    ordered = sorted(fingerprints)
    existing: set[str] = set()
    for start in range(0, len(ordered), FINGERPRINT_LOOKUP_BATCH):
        chunk = ordered[start : start + FINGERPRINT_LOOKUP_BATCH]
        existing.update(
            db.scalars(
                select(SalesHistory.row_fingerprint).where(
                    SalesHistory.organization_id == organization_id,
                    SalesHistory.row_fingerprint.in_(chunk),
                )
            )
        )
    return existing


def _complete_job(
    db: Session,
    job: ImportJob,
    attempt_id: uuid.UUID | None,
    started: datetime,
    total: int,
    issues: list[ValidationIssue],
) -> bool:
    """Conditionally complete a processing job; False when it was cancelled meanwhile."""
    failed_rows = _failed_row_count(issues)
    error_summary: dict[str, object] = {
        "error_count": len(issues),
        "codes": sorted({issue.error_code for issue in issues}),
    }
    completed_at = datetime.now(UTC)
    completed = cast(
        CursorResult[Any],
        db.execute(
            update(ImportJob)
            .where(ImportJob.id == job.id, ImportJob.status == ImportStatus.PROCESSING.value)
            .values(
                status=ImportStatus.COMPLETED.value,
                completed_at=completed_at,
                total_rows=total,
                successful_rows=total - failed_rows,
                failed_rows=failed_rows,
                error_summary=error_summary,
            )
            .execution_options(synchronize_session=False)
        ),
    )
    if completed.rowcount != 1:
        # The job left `processing` meanwhile: cancelled by a user, or failed by stale-import
        # recovery (which already finalized the attempt). Discard the work either way.
        db.rollback()
        if _is_cancelled(db, job.id):
            _abandon_cancelled(db, job, attempt_id, started)
        return False
    if attempt_id is not None:
        attempt = db.get(ImportProcessingAttempt, attempt_id)
        if attempt is not None:
            attempt.status = ImportStatus.COMPLETED.value
            attempt.finished_at = completed_at
            attempt.duration_seconds = Decimal(str((completed_at - started).total_seconds()))
    db.commit()
    db.refresh(job)
    record_import_event(
        db,
        job,
        ImportEventType.COMPLETED,
        metadata={"total_rows": total, "failed_rows": failed_rows},
    )
    logger.info(
        "Import completed",
        extra={
            "import_id": str(job.id),
            "organization_id": str(job.organization_id),
            "dataset_type": job.dataset_type,
            "status": job.status,
            "total_rows": total,
            "successful_rows": total - failed_rows,
            "failed_rows": failed_rows,
            "duration_seconds": (completed_at - started).total_seconds(),
        },
    )
    return True


def process_import_job(
    job_id: uuid.UUID, storage: LocalFileStorage, session_factory: sessionmaker[Session]
) -> None:
    db = session_factory()
    job = None
    attempt_id: uuid.UUID | None = None
    started = datetime.now(UTC)
    try:
        job = db.scalar(select(ImportJob).where(ImportJob.id == job_id))
        if job is None or job.status != ImportStatus.PENDING.value:
            return
        started_result = cast(
            CursorResult[Any],
            db.execute(
                update(ImportJob)
                .where(ImportJob.id == job.id, ImportJob.status == ImportStatus.PENDING.value)
                .values(status=ImportStatus.PROCESSING.value, started_at=started)
            ),
        )
        if started_result.rowcount != 1:
            db.rollback()
            return
        db.commit()
        db.refresh(job)
        record_import_event(db, job, ImportEventType.PROCESSING_STARTED)
        attempt_id = start_processing_attempt(db, job, started)
        heartbeat = _Heartbeat(
            session_factory, job.id, enabled=db.get_bind().dialect.name != "sqlite"
        )
        if job.dataset_type != DatasetType.SALES_HISTORY.value:
            _process_master_import(db, job, storage, attempt_id, started, heartbeat)
            return
        parser, required_columns, aliases = get_dataset_parser(job.dataset_type)
        valid_rows: list[NormalizedSale] = []
        issues: list[ValidationIssue] = []
        total = 0
        with storage.open(job.storage_key) as stream:
            for parsed in parser(stream, required_columns, aliases):
                total += 1
                if total % CANCELLATION_CHECK_INTERVAL == 0:
                    heartbeat.beat()
                    if _is_cancelled(db, job.id):
                        _abandon_cancelled(db, job, attempt_id, started)
                        return
                normalized, row_issues = normalize_and_validate(parsed)
                if normalized is not None:
                    valid_rows.append(normalized)
                    db.add(
                        StagingSalesRecord(
                            import_job_id=job.id,
                            organization_id=job.organization_id,
                            row_number=parsed.row_number,
                            raw_payload=parsed.values,
                            product_code=normalized.product_code,
                            sale_date=normalized.sale_date,
                            quantity=normalized.quantity,
                            unit_price=normalized.unit_price,
                            warehouse_code=normalized.warehouse_code,
                            is_valid=True,
                        )
                    )
                else:
                    db.add(
                        StagingSalesRecord(
                            import_job_id=job.id,
                            organization_id=job.organization_id,
                            row_number=parsed.row_number,
                            raw_payload=parsed.values,
                            is_valid=False,
                        )
                    )
                issues.extend(row_issues)
        organization = str(job.organization_id)
        occurrences: dict[str, int] = defaultdict(int)
        fingerprinted: list[tuple[NormalizedSale, str]] = []
        for normalized in valid_rows:
            identity = sale_identity(normalized)
            occurrences[identity] += 1
            fingerprinted.append(
                (normalized, row_fingerprint(organization, normalized, occurrences[identity]))
            )
        existing = _existing_sales_fingerprints(
            db, job.organization_id, {fingerprint for _, fingerprint in fingerprinted}
        )
        for normalized, fingerprint in fingerprinted:
            if fingerprint in existing:
                issues.append(
                    ValidationIssue(
                        normalized.row_number, "duplicate_record", "Duplicate sales record"
                    )
                )
                continue
            db.add(
                SalesHistory(
                    organization_id=job.organization_id,
                    import_job_id=job.id,
                    source_row_number=normalized.row_number,
                    product_code=normalized.product_code,
                    sale_date=normalized.sale_date,
                    quantity=normalized.quantity,
                    unit_price=normalized.unit_price,
                    warehouse_code=normalized.warehouse_code,
                    row_fingerprint=fingerprint,
                )
            )
        heartbeat.beat()
        if _is_cancelled(db, job.id):
            _abandon_cancelled(db, job, attempt_id, started)
            return
        _add_import_errors(db, job, issues)
        _complete_job(db, job, attempt_id, started, total, issues)
    except Exception as exc:
        db.rollback()
        if job is not None:
            job = db.scalar(select(ImportJob).where(ImportJob.id == job_id))
            if job and job.status != ImportStatus.CANCELLED.value:
                job.status = ImportStatus.FAILED.value
                job.completed_at = datetime.now(UTC)
                job.error_summary = {
                    "error_count": 1,
                    "codes": ["processing_failure"],
                    "message": "Import processing failed",
                }
                db.commit()
                if attempt_id is not None:
                    finish_processing_attempt(
                        db,
                        attempt_id,
                        ImportStatus.FAILED.value,
                        datetime.now(UTC),
                        classify_failure(exc),
                        started,
                    )
                record_import_event(
                    db,
                    job,
                    ImportEventType.FAILED,
                    metadata={"failure_category": classify_failure(exc).value},
                )
            elif attempt_id is not None:
                finish_processing_attempt(
                    db,
                    attempt_id,
                    ImportStatus.CANCELLED.value,
                    datetime.now(UTC),
                    FailureCategory.CANCELLATION,
                    started,
                )
        logger.exception(
            "Import failed", extra={"import_id": str(job_id), "failure_reason": type(exc).__name__}
        )
    finally:
        db.close()


def _add_import_errors(db: Session, job: ImportJob, issues: list[ValidationIssue]) -> None:
    for issue in issues:
        db.add(
            ImportError(
                import_job_id=job.id,
                row_number=issue.row_number,
                field_name=issue.field_name,
                error_code=issue.error_code,
                message=issue.message,
                raw_value=issue.raw_value,
            )
        )


def _process_master_import(
    db: Session,
    job: ImportJob,
    storage: LocalFileStorage,
    attempt_id: uuid.UUID | None,
    started: datetime,
    heartbeat: _Heartbeat,
) -> None:
    parser, required_columns, aliases = get_dataset_parser(job.dataset_type)
    valid_rows: list[dict[str, object]] = []
    errors: list[ValidationIssue] = []
    total = 0
    with storage.open(job.storage_key) as stream:
        for parsed in parser(stream, required_columns, aliases):
            total += 1
            if total % CANCELLATION_CHECK_INTERVAL == 0:
                heartbeat.beat()
                if _is_cancelled(db, job.id):
                    _abandon_cancelled(db, job, attempt_id, started)
                    return
            normalized, issues = normalize_master_row(parsed, job.dataset_type)
            if normalized is None:
                errors.extend(issues)
            else:
                valid_rows.append(normalized)
    seen: set[tuple[object, ...]] = set()
    for index, row in enumerate(valid_rows, start=1):
        if index % CANCELLATION_CHECK_INTERVAL == 0:
            heartbeat.beat()
        model: Product | Warehouse | Supplier | InventorySnapshot
        key: tuple[object, ...]
        row_number = int(cast(int, row["row_number"]))
        if job.dataset_type == "products":
            key = (row["product_code"],)
            exists = (
                db.scalar(
                    select(Product.id).where(
                        Product.organization_id == job.organization_id,
                        Product.product_code == row["product_code"],
                    )
                )
                is not None
            )
            model = Product(
                organization_id=job.organization_id,
                **{k: v for k, v in row.items() if k != "row_number"},
            )
        elif job.dataset_type == "warehouses":
            key = (row["warehouse_code"],)
            exists = (
                db.scalar(
                    select(Warehouse.id).where(
                        Warehouse.organization_id == job.organization_id,
                        Warehouse.warehouse_code == row["warehouse_code"],
                    )
                )
                is not None
            )
            model = Warehouse(
                organization_id=job.organization_id,
                **{k: v for k, v in row.items() if k != "row_number"},
            )
        elif job.dataset_type == "suppliers":
            key = (row["supplier_code"],)
            exists = (
                db.scalar(
                    select(Supplier.id).where(
                        Supplier.organization_id == job.organization_id,
                        Supplier.supplier_code == row["supplier_code"],
                    )
                )
                is not None
            )
            model = Supplier(
                organization_id=job.organization_id,
                **{k: v for k, v in row.items() if k != "row_number"},
            )
        else:
            product_record = db.scalar(
                select(Product).where(
                    Product.organization_id == job.organization_id,
                    Product.product_code == row["product_code"],
                )
            )
            warehouse_record = db.scalar(
                select(Warehouse).where(
                    Warehouse.organization_id == job.organization_id,
                    Warehouse.warehouse_code == row["warehouse_code"],
                )
            )
            if product_record is None or warehouse_record is None:
                errors.append(
                    ValidationIssue(
                        row_number,
                        "invalid_reference",
                        "product_code and warehouse_code must exist in this organization",
                    )
                )
                continue
            key = (product_record.id, warehouse_record.id, row["snapshot_date"])
            exists = (
                db.scalar(
                    select(InventorySnapshot.id).where(
                        InventorySnapshot.organization_id == job.organization_id,
                        InventorySnapshot.product_id == product_record.id,
                        InventorySnapshot.warehouse_id == warehouse_record.id,
                        InventorySnapshot.snapshot_date == row["snapshot_date"],
                    )
                )
                is not None
            )
            model = InventorySnapshot(
                organization_id=job.organization_id,
                product_id=product_record.id,
                warehouse_id=warehouse_record.id,
                **{
                    k: v
                    for k, v in row.items()
                    if k not in {"row_number", "product_code", "warehouse_code"}
                },
            )
        if exists or key in seen:
            errors.append(
                ValidationIssue(
                    row_number,
                    "duplicate_record",
                    "Record already exists for this organization or appears earlier in the file",
                )
            )
            continue
        seen.add(key)
        db.add(model)
    # Discard pending records *before* recording the cancelled attempt; committing the
    # attempt first would also commit the cancelled import's master-data rows.
    if _is_cancelled(db, job.id):
        _abandon_cancelled(db, job, attempt_id, started)
        return
    _add_import_errors(db, job, errors)
    _complete_job(db, job, attempt_id, started, total, errors)


def list_imports(
    db: Session, organization_id: uuid.UUID, offset: int, limit: int
) -> list[ImportJob]:
    return list(
        db.scalars(
            select(ImportJob)
            .where(ImportJob.organization_id == organization_id)
            .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )


def get_import_for_organization(
    db: Session, import_id: uuid.UUID, organization_id: uuid.UUID
) -> ImportJob | None:
    return db.scalar(
        select(ImportJob).where(
            ImportJob.id == import_id, ImportJob.organization_id == organization_id
        )
    )


def list_import_errors(
    db: Session, import_id: uuid.UUID, offset: int, limit: int
) -> list[ImportError]:
    return list(
        db.scalars(
            select(ImportError)
            .where(ImportError.import_job_id == import_id)
            .order_by(ImportError.row_number, ImportError.id)
            .offset(offset)
            .limit(limit)
        )
    )


def retry_import_job(db: Session, job: ImportJob, actor_id: uuid.UUID) -> ImportJob:
    if not can_retry(job.status):
        raise ImportNotRetryableError("Only failed imports can be retried")
    transitioned = cast(
        CursorResult[Any],
        db.execute(
            update(ImportJob)
            .where(ImportJob.id == job.id, ImportJob.status == ImportStatus.FAILED.value)
            .values(
                status=ImportStatus.PENDING.value,
                started_at=None,
                completed_at=None,
                total_rows=0,
                successful_rows=0,
                failed_rows=0,
                error_summary=None,
            )
        ),
    )
    if transitioned.rowcount != 1:
        db.rollback()
        raise ImportNotRetryableError("Import state changed; retry it again if it is still failed")
    db.execute(delete(ImportError).where(ImportError.import_job_id == job.id))
    db.execute(delete(StagingSalesRecord).where(StagingSalesRecord.import_job_id == job.id))
    db.commit()
    db.refresh(job)
    record_import_event(db, job, ImportEventType.RETRY_REQUESTED, actor_id)
    logger.info(
        "Import retry requested",
        extra={
            "import_id": str(job.id),
            "organization_id": str(job.organization_id),
            "user_id": str(actor_id),
            "status": job.status,
        },
    )
    return job


def cancel_import_job(db: Session, job: ImportJob, actor_id: uuid.UUID) -> ImportJob:
    if not can_cancel(job.status):
        raise ImportNotCancellableError("Only pending or processing imports can be cancelled")
    transitioned = cast(
        CursorResult[Any],
        db.execute(
            update(ImportJob)
            .where(
                ImportJob.id == job.id,
                ImportJob.organization_id == job.organization_id,
                ImportJob.status.in_((ImportStatus.PENDING.value, ImportStatus.PROCESSING.value)),
            )
            .values(status=ImportStatus.CANCELLED.value, completed_at=datetime.now(UTC))
        ),
    )
    if transitioned.rowcount != 1:
        db.rollback()
        raise ImportNotCancellableError("Import state changed; it can no longer be cancelled")
    db.commit()
    db.refresh(job)
    record_import_event(db, job, ImportEventType.CANCELLED, actor_id)
    logger.info(
        "Import cancelled",
        extra={
            "import_id": str(job.id),
            "organization_id": str(job.organization_id),
            "user_id": str(actor_id),
            "status": job.status,
        },
    )
    return job


def list_import_events(
    db: Session, import_id: uuid.UUID, offset: int, limit: int
) -> list[ImportEvent]:
    return list(
        db.scalars(
            select(ImportEvent)
            .where(ImportEvent.import_job_id == import_id)
            .order_by(ImportEvent.created_at, ImportEvent.id)
            .offset(offset)
            .limit(limit)
        )
    )


def list_import_attempts(
    db: Session, import_id: uuid.UUID, organization_id: uuid.UUID, offset: int, limit: int
) -> list[ImportProcessingAttempt]:
    return list(
        db.scalars(
            select(ImportProcessingAttempt)
            .where(
                ImportProcessingAttempt.import_job_id == import_id,
                ImportProcessingAttempt.organization_id == organization_id,
            )
            .order_by(ImportProcessingAttempt.attempt_number, ImportProcessingAttempt.id)
            .offset(offset)
            .limit(limit)
        )
    )


def import_statistics(db: Session, organization_id: uuid.UUID) -> dict[str, object]:
    row = db.execute(
        select(
            func.count(ImportJob.id),
            func.count(ImportJob.id).filter(ImportJob.status == ImportStatus.COMPLETED.value),
            func.count(ImportJob.id).filter(ImportJob.status == ImportStatus.FAILED.value),
            func.count(ImportJob.id).filter(
                ImportJob.status.in_((ImportStatus.PENDING.value, ImportStatus.PROCESSING.value))
            ),
            func.count(ImportJob.id).filter(ImportJob.status == ImportStatus.CANCELLED.value),
            func.coalesce(func.sum(ImportJob.total_rows), 0),
            func.coalesce(func.sum(ImportJob.successful_rows), 0),
            func.coalesce(func.sum(ImportJob.failed_rows), 0),
        ).where(ImportJob.organization_id == organization_id)
    ).one()
    retry_count = db.scalar(
        select(func.count(ImportEvent.id)).where(
            ImportEvent.organization_id == organization_id,
            ImportEvent.event_type == ImportEventType.RETRY_REQUESTED.value,
        )
    )
    attempts = db.execute(
        select(
            func.count(ImportProcessingAttempt.id),
            func.count(ImportProcessingAttempt.id).filter(
                ImportProcessingAttempt.status == ImportStatus.COMPLETED.value
            ),
            func.count(ImportProcessingAttempt.id).filter(
                ImportProcessingAttempt.status == ImportStatus.FAILED.value
            ),
            func.avg(ImportProcessingAttempt.duration_seconds),
        ).where(ImportProcessingAttempt.organization_id == organization_id)
    ).one()
    return {
        "total_imports": int(row[0]),
        "successful_imports": int(row[1]),
        "failed_imports": int(row[2]),
        "processing_imports": int(row[3]),
        "cancelled_imports": int(row[4]),
        "retry_count": int(retry_count or 0),
        "total_rows": int(row[5]),
        "successful_rows": int(row[6]),
        "failed_rows": int(row[7]),
        "total_processing_attempts": int(attempts[0]),
        "successful_attempts": int(attempts[1]),
        "failed_attempts": int(attempts[2]),
        "average_processing_duration_seconds": (
            float(attempts[3]) if attempts[3] is not None else None
        ),
    }


def fail_stale_imports(db: Session, stale_after: timedelta) -> int:
    """Mark imports orphaned by a process restart as failed so they can be retried.

    The in-process executor is not durable: a restart leaves jobs ``pending`` or
    ``processing`` forever. Staleness is measured from ``updated_at``, which is bumped
    when a job is queued, retried or started and refreshed by the processing heartbeat,
    so jobs still running in another worker process are left alone.
    """
    cutoff = datetime.now(UTC) - stale_after
    stale_jobs = list(
        db.scalars(
            select(ImportJob).where(
                ImportJob.status.in_((ImportStatus.PENDING.value, ImportStatus.PROCESSING.value)),
                ImportJob.updated_at < cutoff,
            )
        )
    )
    recovered = 0
    for job in stale_jobs:
        transitioned = cast(
            CursorResult[Any],
            db.execute(
                update(ImportJob)
                .where(ImportJob.id == job.id, ImportJob.status == job.status)
                .values(
                    status=ImportStatus.FAILED.value,
                    completed_at=datetime.now(UTC),
                    error_summary={
                        "error_count": 1,
                        "codes": ["processing_interrupted"],
                        "message": "Import processing was interrupted; retry the import",
                    },
                )
                .execution_options(synchronize_session=False)
            ),
        )
        if transitioned.rowcount != 1:
            db.rollback()
            continue
        db.execute(
            update(ImportProcessingAttempt)
            .where(
                ImportProcessingAttempt.import_job_id == job.id,
                ImportProcessingAttempt.status == ImportStatus.PROCESSING.value,
            )
            .values(
                status=ImportStatus.FAILED.value,
                finished_at=datetime.now(UTC),
                failure_category=FailureCategory.PROCESSING_ERROR.value,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        db.refresh(job)
        record_import_event(
            db,
            job,
            ImportEventType.FAILED,
            metadata={"failure_category": FailureCategory.PROCESSING_ERROR.value},
        )
        recovered += 1
    if recovered:
        logger.warning(
            "Recovered interrupted imports",
            extra={"event_name": "stale_imports_recovered", "recovered_jobs": recovered},
        )
    return recovered
