"""JWT auth (access + refresh), roles viewer < analyst < admin, per-principal rate limits.

``AUTH_MODE=disabled`` (local/dev/test only) treats every caller as ``admin``.

Create users with::

    python -m services.api.v1.auth create-user alice --role analyst
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, Field

from services.api.v1.config import ApiSettings, get_api_settings
from services.api.v1.db import fetch_one, get_conn

Role = Literal["viewer", "analyst", "admin"]
ROLE_RANK: dict[str, int] = {"viewer": 0, "analyst": 1, "admin": 2}

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


# -- passwords ---------------------------------------------------------------
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), dklen=32, **_SCRYPT)
    return hmac.compare_digest(digest.hex(), digest_hex)


# -- tokens ------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    role: Role
    auth: Literal["jwt", "service_token", "disabled"]


def _secret(settings: ApiSettings) -> str:
    assert settings.jwt_secret is not None
    return settings.jwt_secret.get_secret_value()


def issue_token(settings: ApiSettings, subject: str, role: Role, kind: Literal["access", "refresh"]) -> str:
    now = datetime.now(UTC)
    ttl = settings.access_token_ttl_s if kind == "access" else settings.refresh_token_ttl_s
    payload = {
        "sub": subject, "role": role, "typ": kind, "iat": now, "nbf": now,
        "exp": now + timedelta(seconds=ttl), "jti": uuid.uuid4().hex, "iss": "aquatrace",
    }
    return jwt.encode(payload, _secret(settings), algorithm=settings.jwt_algorithm)


def decode_token(settings: ApiSettings, token: str, kind: Literal["access", "refresh"]) -> dict[str, Any]:
    try:
        claims: dict[str, Any] = jwt.decode(
            token, _secret(settings), algorithms=[settings.jwt_algorithm], issuer="aquatrace",
            options={"require": ["exp", "sub", "role", "typ"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="invalid or expired token") from exc
    if claims.get("typ") != kind or claims.get("role") not in ROLE_RANK:
        raise HTTPException(status_code=401, detail="invalid token type")
    return claims


def principal_from_token(settings: ApiSettings, token: str | None) -> Principal:
    if settings.auth_mode == "disabled":
        return Principal("anonymous", "admin", "disabled")
    if not token:
        raise HTTPException(status_code=401, detail="authentication required")
    if settings.service_token and secrets.compare_digest(token, settings.service_token.get_secret_value()):
        return Principal("service", "admin", "service_token")
    claims = decode_token(settings, token, "access")
    return Principal(str(claims["sub"]), claims["role"], "jwt")


# -- rate limiting -------------------------------------------------------------
class TokenBucket:
    def __init__(self, rate: float, burst: int) -> None:
        self.rate, self.burst = rate, burst
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        now = time.monotonic() if now is None else now
        tokens, last = self._state.get(key, (float(self.burst), now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens < 1:
            self._state[key] = (tokens, now)
            return False, (1 - tokens) / self.rate
        self._state[key] = (tokens - 1, now)
        if len(self._state) > 50_000:  # bound memory under many distinct clients
            self._state.clear()
        return True, 0.0


_buckets: dict[tuple[float, int], TokenBucket] = {}


def _bucket(settings: ApiSettings) -> TokenBucket:
    key = (settings.rate_limit_per_s, settings.rate_limit_burst)
    if key not in _buckets:
        _buckets[key] = TokenBucket(*key)
    return _buckets[key]


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


async def current_principal(request: Request) -> Principal:
    settings = get_api_settings()
    principal = principal_from_token(settings, _bearer(request))
    key = principal.subject if principal.auth != "disabled" else (
        request.client.host if request.client else "anonymous"
    )
    allowed, retry = _bucket(settings).allow(key)
    if not allowed:
        raise HTTPException(status_code=429, detail="rate limit exceeded",
                            headers={"Retry-After": f"{max(1, round(retry))}"})
    request.state.principal = principal
    return principal


def require(role: Role) -> Any:
    async def dep(principal: Annotated[Principal, Depends(current_principal)]) -> Principal:
        if ROLE_RANK[principal.role] < ROLE_RANK[role]:
            raise HTTPException(status_code=403, detail=f"requires role {role}")
        return principal

    return Depends(dep)


Viewer = Annotated[Principal, require("viewer")]
Analyst = Annotated[Principal, require("analyst")]


# -- routes --------------------------------------------------------------------
class TokenRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    role: Role


Conn = Annotated[AsyncConnection[dict[str, Any]], Depends(get_conn)]


async def _user(conn: AsyncConnection[dict[str, Any]], username: str) -> dict[str, Any] | None:
    return await fetch_one(conn, "SELECT username, password_hash, role, disabled FROM api_users "
                                 "WHERE username = %s", (username,))


def _tokens(settings: ApiSettings, username: str, role: Role) -> TokenResponse:
    return TokenResponse(
        access_token=issue_token(settings, username, role, "access"),
        refresh_token=issue_token(settings, username, role, "refresh"),
        expires_in=settings.access_token_ttl_s, role=role,
    )


@router.post("/token", response_model=TokenResponse, summary="Exchange username/password for tokens",
             responses={401: {"description": "Bad credentials"}})
async def login(body: TokenRequest, conn: Conn) -> TokenResponse:
    settings = get_api_settings()
    if settings.auth_mode == "disabled":
        raise HTTPException(status_code=400, detail="auth is disabled (AUTH_MODE=disabled)")
    user = await _user(conn, body.username)
    # Hash even when the user is unknown so timing does not reveal valid usernames.
    stored = user["password_hash"] if user else hash_password(secrets.token_hex(8))
    if not verify_password(body.password, stored) or not user or user["disabled"]:
        raise HTTPException(status_code=401, detail="invalid credentials")
    return _tokens(settings, user["username"], user["role"])


@router.post("/refresh", response_model=TokenResponse, summary="Rotate tokens using a refresh token")
async def refresh(body: RefreshRequest, conn: Conn) -> TokenResponse:
    settings = get_api_settings()
    if settings.auth_mode == "disabled":
        raise HTTPException(status_code=400, detail="auth is disabled (AUTH_MODE=disabled)")
    claims = decode_token(settings, body.refresh_token, "refresh")
    user = await _user(conn, str(claims["sub"]))
    if not user or user["disabled"]:
        raise HTTPException(status_code=401, detail="user disabled or removed")
    return _tokens(settings, user["username"], user["role"])  # role re-read from DB


class WhoAmI(BaseModel):
    subject: str
    role: Role
    auth: str


@router.get("/me", response_model=WhoAmI, summary="Current principal")
async def me(principal: Viewer) -> WhoAmI:
    return WhoAmI(subject=principal.subject, role=principal.role, auth=principal.auth)


# -- CLI -----------------------------------------------------------------------
def _cli(argv: list[str] | None = None) -> None:
    import argparse
    import getpass
    import os

    import psycopg

    parser = argparse.ArgumentParser(description="Manage API users")
    sub = parser.add_subparsers(dest="cmd", required=True)
    create = sub.add_parser("create-user")
    create.add_argument("username")
    create.add_argument("--role", choices=list(ROLE_RANK), default="viewer")
    create.add_argument("--password-env", help="read password from this environment variable")
    args = parser.parse_args(argv)
    password = os.environ[args.password_env] if args.password_env else getpass.getpass("Password: ")
    if len(password) < 12:
        raise SystemExit("password must be at least 12 characters")
    with psycopg.connect(get_api_settings().database_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO api_users (username, password_hash, role) VALUES (%s, %s, %s) "
            "ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, "
            "role = EXCLUDED.role, disabled = false",
            (args.username, hash_password(password), args.role),
        )
    print(f"user {args.username} ({args.role}) saved")


if __name__ == "__main__":
    _cli()
