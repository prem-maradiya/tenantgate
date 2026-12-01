from fastapi import APIRouter, Depends, HTTPException, status

from app.db import system_conn, tenant_tx
from app.deps import Principal, get_principal
from app.schemas import LoginRequest, TokenResponse
from app.security import DUMMY_PASSWORD_HASH, create_access_token, verify_password
from app.services.tenants import get_tenant

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest) -> TokenResponse:
    async with system_conn() as conn:
        row = await conn.fetchrow("SELECT * FROM auth_user_lookup($1, $2)", body.tenant, body.email)
    # Always run bcrypt, so response time does not reveal whether the user exists.
    ok = verify_password(body.password, row["password_hash"] if row else DUMMY_PASSWORD_HASH)
    if row is None or not ok:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid tenant, email or password")
    token, expires_in = create_access_token(row["user_id"], row["tenant_id"], row["role"])
    return TokenResponse(access_token=token, expires_in=expires_in)


@router.get("/me")
async def me(principal: Principal = Depends(get_principal)) -> dict:
    async with tenant_tx(principal.tenant_id) as conn:
        tenant = await get_tenant(conn)
        email = None
        if principal.user_id:
            email = await conn.fetchval("SELECT email FROM users WHERE id = $1", principal.user_id)
    return {
        "kind": principal.kind,
        "role": principal.role,
        "user_id": principal.user_id,
        "email": email,
        "tenant": {
            "id": tenant["id"],
            "name": tenant["name"],
            "slug": tenant["slug"],
            "rpm_limit": tenant["rpm_limit"],
            "monthly_token_budget": tenant["monthly_token_budget"],
            "allowed_models": tenant["allowed_models"],
            "fallback_models": tenant["fallback_models"],
            "eval_sample_rate": tenant["eval_sample_rate"],
        },
    }
