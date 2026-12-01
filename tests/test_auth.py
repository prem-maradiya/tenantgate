from datetime import UTC, datetime, timedelta

import jwt

from app.config import get_settings
from tests.conftest import PASSWORD, PLATFORM


async def test_login_and_me(client, make_tenant):
    t = await make_tenant()
    r = await client.get("/auth/me", headers=t.auth)
    assert r.status_code == 200
    body = r.json()
    assert body["tenant"]["slug"] == t.slug
    assert body["role"] == "admin"
    assert body["email"] == t.email


async def test_login_rejects_bad_credentials(client, make_tenant):
    t = await make_tenant()
    bad = [
        {"tenant": t.slug, "email": t.email, "password": "wrong-password"},
        {"tenant": "no-such-tenant", "email": t.email, "password": PASSWORD},
        {"tenant": t.slug, "email": "nobody@x.test", "password": PASSWORD},
    ]
    for body in bad:
        r = await client.post("/auth/login", json=body)
        assert r.status_code == 401, body
        assert r.json()["detail"] == "Invalid tenant, email or password"


async def test_login_is_scoped_to_the_tenant(client, make_tenant):
    a, b = await make_tenant(), await make_tenant()
    r = await client.post("/auth/login", json={"tenant": b.slug, "email": a.email, "password": PASSWORD})
    assert r.status_code == 401


def _forge(**claims) -> str:
    s = get_settings()
    now = datetime.now(UTC)
    base = {"sub": "00000000-0000-0000-0000-000000000001", "tid": "00000000-0000-0000-0000-000000000002",
            "role": "admin", "iss": s.jwt_issuer, "iat": now, "exp": now + timedelta(minutes=5),
            "typ": "access"}
    return jwt.encode({**base, **claims}, s.jwt_secret, algorithm="HS256")


async def test_rejects_bad_tokens(client, make_tenant):
    t = await make_tenant()
    claims = jwt.decode(t.token, options={"verify_signature": False})
    expired = _forge(**{**claims, "exp": datetime.now(UTC) - timedelta(seconds=1)})
    wrong_secret = jwt.encode(claims, "some-other-secret-some-other-secret", algorithm="HS256")
    alg_none = jwt.encode(claims, "", algorithm="none")
    tampered = t.token[:-4] + ("AAAA" if not t.token.endswith("AAAA") else "BBBB")
    wrong_issuer = _forge(**{**claims, "iss": "someone-else"})

    for token, detail in [
        (expired, "Token expired"),
        (wrong_secret, "Invalid token"),
        (alg_none, "Invalid token"),
        (tampered, "Invalid token"),
        (wrong_issuer, "Invalid token"),
        ("garbage", "Invalid token"),
    ]:
        r = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401
        assert r.json()["detail"] == detail

    assert (await client.get("/auth/me")).status_code == 401


async def test_api_key_lifecycle(client, make_tenant):
    t = await make_tenant()
    r = await client.post("/v1/api-keys", json={"name": "ci"}, headers=t.auth)
    assert r.status_code == 201
    key = r.json()["key"]
    assert key.startswith("tg_")
    api = {"Authorization": f"Bearer {key}"}

    assert (await client.get("/v1/models", headers=api)).status_code == 200
    listed = (await client.get("/v1/api-keys", headers=t.auth)).json()
    assert "key" not in listed[0] and "key_hash" not in listed[0]  # never returned again

    assert (await client.delete(f"/v1/api-keys/{r.json()['id']}", headers=t.auth)).status_code == 204
    r = await client.get("/v1/models", headers=api)
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid or revoked API key"


async def test_api_keys_are_tenant_scoped(client, make_tenant):
    a, b = await make_tenant(), await make_tenant()
    key_a = (await client.post("/v1/api-keys", json={"name": "a"}, headers=a.auth)).json()

    assert (await client.get("/v1/api-keys", headers=b.auth)).json() == []
    # B cannot revoke A's key even when it knows the id.
    assert (await client.delete(f"/v1/api-keys/{key_a['id']}", headers=b.auth)).status_code == 404
    me = (await client.get("/auth/me", headers={"Authorization": f"Bearer {key_a['key']}"})).json()
    assert me["tenant"]["slug"] == a.slug


async def test_roles(client, make_tenant):
    t = await make_tenant()
    r = await client.post("/v1/users", json={"email": "m@x.test", "password": "member-pass-1", "role": "member"},
                          headers=t.auth)
    assert r.status_code == 201
    login = await client.post("/auth/login", json={"tenant": t.slug, "email": "m@x.test", "password": "member-pass-1"})
    member = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.post("/v1/api-keys", json={"name": "x"}, headers=member)).status_code == 403
    assert (await client.get("/v1/users", headers=member)).status_code == 403

    key = (await client.post("/v1/api-keys", json={"name": "k"}, headers=t.auth)).json()["key"]
    api = {"Authorization": f"Bearer {key}"}
    # API keys are for calling models, not for managing the tenant.
    assert (await client.post("/v1/api-keys", json={"name": "x"}, headers=api)).status_code == 403


async def test_platform_endpoints_need_the_platform_key(client):
    assert (await client.get("/platform/tenants")).status_code == 401
    bad = {"X-Platform-Admin-Key": "nope"}
    assert (await client.get("/platform/tenants", headers=bad)).status_code == 401
    assert (await client.get("/platform/tenants", headers=PLATFORM)).status_code == 200


async def test_duplicate_slug_is_rejected(client, make_tenant):
    t = await make_tenant()
    r = await client.post(
        "/platform/tenants",
        json={"name": "x", "slug": t.slug, "admin_email": "x@x.test", "admin_password": "password123"},
        headers=PLATFORM,
    )
    assert r.status_code == 409
