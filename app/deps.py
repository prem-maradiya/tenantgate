"""Request authentication: who is calling, and for which tenant."""

import secrets
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import jwt
from fastapi import Depends, Header, HTTPException, status

from app.config import get_settings
from app.db import system_conn
from app.security import API_KEY_PREFIX, decode_access_token, hash_api_key


@dataclass(frozen=True)
class Principal:
    tenant_id: UUID
    kind: Literal["user", "api_key"]
    role: Literal["admin", "member", "api_key"]
    user_id: UUID | None = None
    api_key_id: UUID | None = None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


async def get_principal(authorization: str | None = Header(default=None)) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("Missing bearer token")
    token = authorization[7:].strip()

    if token.startswith(API_KEY_PREFIX):
        async with system_conn() as conn:
            row = await conn.fetchrow("SELECT * FROM auth_api_key($1)", hash_api_key(token))
        if row is None:
            raise _unauthorized("Invalid or revoked API key")
        return Principal(
            tenant_id=row["tenant_id"], kind="api_key", role="api_key", api_key_id=row["key_id"]
        )

    try:
        claims = decode_access_token(token)
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Token expired") from None
    except jwt.PyJWTError:
        raise _unauthorized("Invalid token") from None
    return Principal(
        tenant_id=UUID(claims["tid"]),
        kind="user",
        role=claims["role"],
        user_id=UUID(claims["sub"]),
    )


async def require_user(principal: Principal = Depends(get_principal)) -> Principal:
    if principal.kind != "user":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This endpoint needs a user login, not an API key")
    return principal


async def require_admin(principal: Principal = Depends(require_user)) -> Principal:
    if principal.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tenant admin role required")
    return principal


async def require_platform_admin(x_platform_admin_key: str | None = Header(default=None)) -> None:
    expected = get_settings().platform_admin_key
    if not x_platform_admin_key or not secrets.compare_digest(x_platform_admin_key, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Platform admin key required")
