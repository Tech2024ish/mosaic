import contextvars
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)
REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
request_id_context: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)


def get_request_id() -> str | None:
    return request_id_context.get()


def configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(OperationalFormatter())
        root.addHandler(handler)


class OperationalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = get_request_id()
        if request_id:
            payload["request_id"] = request_id
        for field in (
            "organization_id",
            "user_id",
            "import_id",
            "job_id",
            "dataset_type",
            "status",
            "event_name",
            "duration_seconds",
            "failure_category",
            "total_rows",
            "successful_rows",
            "failed_rows",
            "recovered_jobs",
        ):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        return json.dumps(payload, default=str)


def valid_request_id(value: str | None) -> str:
    if value and _SAFE_REQUEST_ID.fullmatch(value):
        return value
    return str(uuid.uuid4())


async def request_id_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    request_id = valid_request_id(request.headers.get(REQUEST_ID_HEADER))
    started = perf_counter()
    token = request_id_context.set(request_id)
    try:
        try:
            response = await call_next(request)
        except Exception as exc:
            # The single handler for unhandled errors: it runs while the request ID
            # context is still set, so the log line and response both carry the ID.
            logger.error(
                "Unhandled application exception",
                exc_info=exc,
                extra={"event_name": "unhandled_exception", "status": 500},
            )
            response = JSONResponse(
                status_code=500,
                content={
                    "code": "internal_error",
                    "message": "Internal server error",
                    "request_id": request_id,
                },
            )
        response.headers["Server-Timing"] = f"app;dur={(perf_counter() - started) * 1000:.2f}"
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
    finally:
        request_id_context.reset(token)
