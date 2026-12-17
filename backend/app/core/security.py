from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from pwdlib import PasswordHash

password_hash = PasswordHash.recommended()
# Interactive API docs load their UI assets from a CDN, so they keep the default policy.
_DOCS_PATHS = ("/docs", "/redoc")
API_CONTENT_SECURITY_POLICY = "default-src 'none'; frame-ancestors 'none'"


def hash_password(password: str) -> str:
    """Hash a password using the recommended pwdlib algorithm."""
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return password_hash.verify(password, hashed_password)


async def security_headers_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if not request.url.path.startswith(_DOCS_PATHS):
        response.headers.setdefault("Content-Security-Policy", API_CONTENT_SECURITY_POLICY)
    return response
