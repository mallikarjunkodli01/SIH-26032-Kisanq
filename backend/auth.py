"""Stateless HS256 JWT authentication and role guards for KisanQ."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Callable

from fastapi import Depends, Header, HTTPException

JWT_SECRET = os.getenv("KISANQ_JWT_SECRET", "kisanq-dev-jwt-secret-change-in-production")
JWT_TTL_SECONDS = int(os.getenv("KISANQ_JWT_TTL_SECONDS", str(60 * 60 * 12)))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def create_access_token(subject: str, role: str, extra: dict | None = None) -> str:
    """Create a signed HS256 JWT token for a farmer, staff, or admin user."""
    now = int(time.time())
    payload = {
        "sub": subject,
        "role": role,
        "iat": now,
        "exp": now + JWT_TTL_SECONDS,
    }
    if extra:
        payload.update(extra)
    header_b64 = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def decode_access_token(token: str) -> dict:
    """Verify and decode an HS256 JWT token."""
    try:
        header_b64, payload_b64, sig_b64 = token.split(".", 2)
    except ValueError as exc:
        raise HTTPException(401, "Invalid authentication token") from exc

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise HTTPException(401, "Malformed authentication token") from exc

    if not hmac.compare_digest(expected_sig, actual_sig):
        raise HTTPException(401, "Invalid token signature")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(401, "Corrupted token payload") from exc

    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(401, "Session expired. Please login again.")
    return payload


def get_current_claims(authorization: str | None = Header(default=None)) -> dict:
    """Extract and validate Bearer JWT claims from the Authorization header."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required. Please login.")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(401, "Authentication required. Please login.")
    return decode_access_token(token)


def require_role(*roles: str) -> Callable:
    """FastAPI dependency enforcing that the authenticated user has one of the given roles."""
    allowed = set(roles)

    def _checker(claims: dict = Depends(get_current_claims)) -> dict:
        if claims.get("role") not in allowed:
            raise HTTPException(403, "You do not have permission for this action")
        return claims

    return _checker

