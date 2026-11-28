import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import User

SESSION_COOKIE_NAME = "parkpulse_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
_EPHEMERAL_SIGNING_KEY = secrets.token_bytes(32)


def _get_signing_key() -> bytes:
    configured = (os.environ.get("PARK_AUTH_SECRET") or "").strip()
    if configured:
        return configured.encode("utf-8")
    return _EPHEMERAL_SIGNING_KEY


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(derived).decode("ascii")
    return f"scrypt${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_b64, hash_b64 = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=16384,
            r=8,
            p=1,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_access_token(user: User, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    header_seg = _b64url_encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload_seg = _b64url_encode(
        json.dumps(
            {
                "sub": user.id,
                "role": user.role,
                "exp": int(time.time()) + ttl_seconds,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_seg}.{payload_seg}".encode("ascii")
    sig = hmac.new(_get_signing_key(), signing_input, hashlib.sha256).digest()
    return f"{header_seg}.{payload_seg}.{_b64url_encode(sig)}"


def verify_access_token(token: str) -> Optional[dict]:
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        header_seg, payload_seg, sig_seg = parts
        signing_input = f"{header_seg}.{payload_seg}".encode("ascii")
        expected_sig = hmac.new(_get_signing_key(), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_seg)
        if not hmac.compare_digest(actual_sig, expected_sig):
            return None
        payload = json.loads(_b64url_decode(payload_seg).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        return True
    if request.url.scheme == "https":
        return True
    origin = (request.headers.get("origin") or "").strip().lower()
    return origin.startswith("https://")


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    if _is_https_request(request):
        cookie_val = (
            f"{SESSION_COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_TTL_SECONDS}; "
            "HttpOnly; Secure; SameSite=None; Partitioned"
        )
    else:
        cookie_val = (
            f"{SESSION_COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_TTL_SECONDS}; "
            "HttpOnly; SameSite=Lax"
        )
    response.headers.append("set-cookie", cookie_val)


def clear_session_cookie(response: Response, request: Request) -> None:
    if _is_https_request(request):
        cookie_val = (
            f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; "
            "HttpOnly; Secure; SameSite=None; Partitioned"
        )
    else:
        cookie_val = f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
    response.headers.append("set-cookie", cookie_val)


def _extract_token(request: Request) -> tuple[Optional[str], bool]:
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token, False
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return cookie_token.strip(), True
    return None, False


def _verify_cookie_csrf(request: Request) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if request.headers.get("x-requested-with"):
        return
    expected_host = (
        (request.headers.get("x-forwarded-host") or request.headers.get("host") or "")
        .split(",")[0]
        .strip()
        .lower()
    )
    origin = (request.headers.get("origin") or "").strip()
    if origin and expected_host:
        parsed_origin = urlparse(origin)
        if parsed_origin.netloc.lower() == expected_host:
            return
    raise HTTPException(
        status_code=403,
        detail="Cross-site state-changing request rejected. Include Authorization header or same-origin headers.",
    )


def get_current_user_optional(
    request: Request,
    db: Session = Depends(get_db),
) -> Optional[User]:
    token, from_cookie = _extract_token(request)
    if not token:
        return None
    payload = verify_access_token(token)
    if not payload or "sub" not in payload:
        return None
    if from_cookie:
        _verify_cookie_csrf(request)
    user = db.query(User).filter(User.id == int(payload["sub"])).first()
    return user


def require_authenticated_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    token, from_cookie = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in.")
    payload = verify_access_token(token)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=401, detail="Your session has expired or is invalid. Please sign in again.")
    if from_cookie:
        _verify_cookie_csrf(request)
    user = db.query(User).filter(User.id == int(payload["sub"])).first()
    if not user:
        raise HTTPException(status_code=401, detail="Account no longer exists. Please sign in again.")
    return user


def require_owner_user(
    current_user: User = Depends(require_authenticated_user),
) -> User:
    if current_user.role != "owner":
        raise HTTPException(
            status_code=403,
            detail="Parking owner access required. Sign in with an owner account to manage facilities.",
        )
    return current_user
