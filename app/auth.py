from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Optional

import jwt
from fastapi import HTTPException, Request, status
from jwt import PyJWKClient

from app.config import Settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "pockettunes_parent_session"
SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
ACTIVE_FAMILY_COOKIE_NAME = "pockettunes_family_id"

_JWKS_CLIENT_CACHE: dict[str, PyJWKClient] = {}


def hash_pin(pin: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return (
        "scrypt$"
        + base64.urlsafe_b64encode(salt).decode("ascii")
        + "$"
        + base64.urlsafe_b64encode(digest).decode("ascii")
    )


def verify_pin(pin: str, stored_hash: str) -> bool:
    if not pin or not stored_hash:
        return False
    try:
        scheme, salt_b64, digest_b64 = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_b64.encode("ascii"))
        actual = hashlib.scrypt(
            pin.encode("utf-8"),
            salt=salt,
            n=2**14,
            r=8,
            p=1,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_session_token(
    secret: str,
    family_id: int,
    ttl_seconds: int = SESSION_TTL_SECONDS,
) -> str:
    payload = {
        "role": "parent",
        "family_id": int(family_id),
        "exp": int(time.time()) + ttl_seconds,
        "nonce": secrets.token_hex(8),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(
        secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload_b64}.{sig_b64}"


def decode_session_token(token: Optional[str], secret: str) -> Optional[dict]:
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        padded_sig = sig_b64 + "=" * (-len(sig_b64) % 4)
        actual_sig = base64.urlsafe_b64decode(padded_sig.encode("ascii"))
        if not hmac.compare_digest(actual_sig, expected_sig):
            return None
        padded_payload = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded_payload.encode("ascii")))
        if (
            payload.get("role") == "parent"
            and int(payload.get("exp", 0)) > int(time.time())
        ):
            return payload
        return None
    except Exception:
        return None


def verify_session_token(
    token: Optional[str],
    secret: str,
    family_id: Optional[int] = None,
) -> bool:
    payload = decode_session_token(token, secret)
    if payload is None:
        return False
    if family_id is not None and int(payload.get("family_id", -1)) != int(family_id):
        return False
    return True


def _get_jwks_client(cf_team_domain: str) -> PyJWKClient:
    base = cf_team_domain.strip().rstrip("/")
    jwks_url = f"{base}/cdn-cgi/access/certs"
    client = _JWKS_CLIENT_CACHE.get(jwks_url)
    if client is None:
        client = PyJWKClient(jwks_url, cache_keys=True, lifespan=600)
        _JWKS_CLIENT_CACHE[jwks_url] = client
    return client


def verify_cloudflare_jwt(
    token: str,
    *,
    cf_team_domain: str,
    cf_aud_tag: str,
    signing_key_override=None,
) -> Optional[str]:
    """Verify a Cloudflare Access RS256 JWT and return the normalized email claim."""
    if not token or not cf_team_domain or not cf_aud_tag:
        return None
    issuer = cf_team_domain.strip().rstrip("/")
    try:
        if signing_key_override is not None:
            key = signing_key_override
        else:
            jwks_client = _get_jwks_client(issuer)
            key = jwks_client.get_signing_key_from_jwt(token).key

        payload = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=cf_aud_tag.strip(),
            issuer=issuer,
            options={"require": ["exp", "aud", "iss"]},
        )
        email = payload.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip().lower()
        logger.warning("Cloudflare Access JWT missing email claim")
        return None
    except Exception as exc:
        logger.warning("Cloudflare Access JWT verification failed: %s", exc)
        return None


def extract_authenticated_email(request: Request, settings: Settings) -> Optional[str]:
    """Resolve authenticated user email from Cloudflare Access JWT or local dev mode."""
    if settings.auth_mode == "dev":
        override = request.headers.get("x-dev-user-email") or request.cookies.get(
            "pockettunes_dev_email"
        )
        if override and override.strip():
            return override.strip().lower()
        return settings.dev_user_email.strip().lower()

    header_token = request.headers.get("cf-access-jwt-assertion", "").strip()
    cookie_token = (request.cookies.get("CF_Authorization") or "").strip()
    token = header_token or cookie_token
    if not token:
        return None

    return verify_cloudflare_jwt(
        token,
        cf_team_domain=settings.cf_team_domain,
        cf_aud_tag=settings.cf_aud_tag,
    )


def parse_basic_auth(authorization: Optional[str]) -> Optional[tuple[str, str]]:
    if not authorization or not authorization.lower().startswith("basic "):
        return None
    encoded = authorization[6:].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
        if ":" not in decoded:
            return None
        username, password = decoded.split(":", 1)
        return username, password
    except Exception:
        return None


def is_parent_session_valid(request: Request, secret: str, family_id: int) -> bool:
    token = request.headers.get("x-parent-token") or request.cookies.get(
        SESSION_COOKIE_NAME
    )
    return verify_session_token(token, secret, family_id=family_id)


def require_parent_session(request: Request, secret: str, family_id: int) -> None:
    if not is_parent_session_valid(request, secret, family_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Parent PIN authentication required",
        )
