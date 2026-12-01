"""Tenant-admin endpoints: API keys and users. Everything runs under RLS."""

from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.db import tenant_tx
from app.deps import Principal, require_admin, require_user
from app.schemas import ApiKeyCreate, UserCreate
from app.security import generate_api_key, hash_password

router = APIRouter(prefix="/v1", tags=["tenant admin"])


@router.post("/api-keys", status_code=status.HTTP_201_CREATED)
async def create_api_key(body: ApiKeyCreate, p: Principal = Depends(require_admin)) -> dict:
    key, prefix, key_hash = generate_api_key()
    async with tenant_tx(p.tenant_id) as conn:
        row = await conn.fetchrow(
            "INSERT INTO api_keys (name, prefix, key_hash, created_by) VALUES ($1, $2, $3, $4) "
            "RETURNING id, name, prefix, created_at",
            body.name, prefix, key_hash, p.user_id,
        )
    # The full key is shown exactly once; only its hash is stored.
    return {**dict(row), "key": key}


@router.get("/api-keys")
async def list_api_keys(p: Principal = Depends(require_user)) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            "SELECT id, name, prefix, created_at, revoked_at FROM api_keys ORDER BY created_at DESC"
        )
    return [dict(r) for r in rows]


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: UUID, p: Principal = Depends(require_admin)) -> None:
    async with tenant_tx(p.tenant_id) as conn:
        # Another tenant's key id matches no row under RLS, so it is a 404.
        result = await conn.execute(
            "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL", key_id
        )
    if result == "UPDATE 0":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(body: UserCreate, p: Principal = Depends(require_admin)) -> dict:
    try:
        async with tenant_tx(p.tenant_id) as conn:
            row = await conn.fetchrow(
                "INSERT INTO users (email, password_hash, role) VALUES ($1, $2, $3) "
                "RETURNING id, email, role, created_at",
                body.email.lower(), hash_password(body.password), body.role,
            )
    except asyncpg.UniqueViolationError:
        raise HTTPException(status.HTTP_409_CONFLICT, "A user with that email already exists") from None
    return dict(row)


@router.get("/users")
async def list_users(p: Principal = Depends(require_admin)) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch("SELECT id, email, role, created_at FROM users ORDER BY created_at")
    return [dict(r) for r in rows]
