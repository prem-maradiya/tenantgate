"""Platform-operator endpoints (whoever runs TenantGate), not tenant-facing."""

from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.db import system_conn, tenant_tx
from app.deps import require_platform_admin
from app.schemas import TenantCreate, TenantUpdate
from app.security import hash_password

router = APIRouter(
    prefix="/platform", tags=["platform"], dependencies=[Depends(require_platform_admin)]
)


@router.post("/tenants", status_code=status.HTTP_201_CREATED)
async def create_tenant(body: TenantCreate) -> dict:
    try:
        async with system_conn() as conn:
            tenant_id = await conn.fetchval(
                "SELECT platform_create_tenant($1, $2, $3, $4, $5, $6, $7)",
                body.name, body.slug, body.rpm_limit, body.monthly_token_budget,
                body.allowed_models, body.fallback_models, body.eval_sample_rate,
            )
    except asyncpg.UniqueViolationError:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Tenant slug '{body.slug}' is taken") from None

    # The first admin is created through the normal RLS path for the new tenant.
    async with tenant_tx(tenant_id) as conn:
        admin_id = await conn.fetchval(
            "INSERT INTO users (email, password_hash, role) VALUES ($1, $2, 'admin') RETURNING id",
            body.admin_email.lower(), hash_password(body.admin_password),
        )
    return {"id": tenant_id, "slug": body.slug, "admin_user_id": admin_id}


@router.get("/tenants")
async def list_tenants() -> list[dict]:
    async with system_conn() as conn:
        rows = await conn.fetch("SELECT * FROM platform_list_tenants()")
    return [dict(r) for r in rows]


@router.patch("/tenants/{tenant_id}")
async def update_tenant(tenant_id: UUID, body: TenantUpdate) -> dict:
    async with system_conn() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM platform_update_tenant($1, $2, $3, $4, $5, $6)",
            tenant_id, body.rpm_limit, body.monthly_token_budget,
            body.allowed_models, body.fallback_models, body.eval_sample_rate,
        )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    return dict(row)
