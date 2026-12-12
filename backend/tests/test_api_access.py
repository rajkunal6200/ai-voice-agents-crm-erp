from __future__ import annotations

from uuid import uuid4

import httpx
from httpx import ASGITransport

from app.db import execute
from app.main import app
from app.services import auth, companies


async def _create_company_and_user(role: str) -> tuple[str, dict[str, object]]:
    company_id = f"access-{uuid4().hex}"
    await companies.create_company(
        id=company_id, name="Access Test", slug=company_id
    )
    user = await auth.create_user(
        email=f"{role}-{uuid4().hex}@example.test",
        password="test-password-123",
        role=role,
        company_id=company_id,
    )
    return company_id, user


async def _cleanup(company_id: str, user: dict[str, object], token: str) -> None:
    await auth.revoke_session(token)
    await execute("DELETE FROM dashboard_users WHERE id=:id", id=user["id"])
    await execute("DELETE FROM companies WHERE id=:id", id=company_id)


def _client(token: str | None = None) -> httpx.AsyncClient:
    cookies = {"agent_dashboard_session": token} if token else {}
    return httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": "http://localhost:5175"},
        cookies=cookies,
    )


async def test_dashboard_api_rejects_unauthenticated_requests() -> None:
    async with _client() as client:
        assert (await client.get("/api/stats")).status_code == 401
        assert (await client.get("/api/health")).status_code == 200


async def test_login_sets_http_only_cookie_and_logout_revokes_it() -> None:
    company_id, user = await _create_company_and_user("support")
    try:
        async with _client() as client:
            response = await client.post(
                "/api/auth/login",
                json={"email": user["email"], "password": "test-password-123"},
            )
            assert response.status_code == 200
            cookie = response.cookies.get("agent_dashboard_session")
            assert cookie
            assert "httponly" in response.headers["set-cookie"].lower()
            assert "samesite=lax" in response.headers["set-cookie"].lower()
            assert "partitioned" not in response.headers["set-cookie"].lower()
            client.cookies.set("agent_dashboard_session", cookie)
            assert (await client.get("/api/auth/me")).json()["email"] == user["email"]

            assert (await client.post("/api/auth/logout")).status_code == 200
            assert (await client.get("/api/stats")).status_code == 401
    finally:
        await execute("DELETE FROM dashboard_users WHERE id=:id", id=user["id"])
        await execute("DELETE FROM companies WHERE id=:id", id=company_id)


async def test_support_user_cannot_read_or_write_another_company() -> None:
    company_id, user = await _create_company_and_user("support")
    other_id = f"other-{uuid4().hex}"
    await companies.create_company(id=other_id, name="Other Test", slug=other_id)
    token = await auth.create_session(int(user["id"]))
    try:
        async with _client(token) as client:
            assert (await client.get(f"/api/companies/{company_id}/products")).status_code == 200
            assert (await client.get(f"/api/companies/{other_id}/products")).status_code == 403
            denied = await client.post(
                f"/api/companies/{other_id}/products",
                json={"sku": "NOPE", "name": "Should not save", "price_cents": 1, "stock_qty": 1},
            )
            assert denied.status_code == 403
            read_only = await client.post(
                f"/api/companies/{company_id}/products",
                json={"sku": "NOPE", "name": "Should not save", "price_cents": 1, "stock_qty": 1},
            )
            assert read_only.status_code == 403
    finally:
        await _cleanup(company_id, user, token)
        await execute("DELETE FROM companies WHERE id=:id", id=other_id)


async def test_auditor_is_read_only_within_its_company() -> None:
    company_id, user = await _create_company_and_user("auditor")
    token = await auth.create_session(int(user["id"]))
    try:
        async with _client(token) as client:
            assert (await client.get(f"/api/companies/{company_id}/products")).status_code == 200
            response = await client.post(
                f"/api/companies/{company_id}/products",
                json={"sku": "AUDIT", "name": "Read only", "price_cents": 1, "stock_qty": 1},
            )
            assert response.status_code == 403
    finally:
        await _cleanup(company_id, user, token)


async def test_successful_dashboard_write_is_audited_without_body() -> None:
    company_id, user = await _create_company_and_user("manager")
    token = await auth.create_session(int(user["id"]))
    try:
        async with _client(token) as client:
            response = await client.post(
                f"/api/companies/{company_id}/products",
                json={"sku": "AUD-1", "name": "Test item", "price_cents": 250, "stock_qty": 3},
            )
            assert response.status_code == 200
        row = await fetch_audit(company_id)
        assert row is not None
        assert row["actor_email"] == user["email"]
        assert row["http_method"] == "POST"
        assert row["status_code"] == 200
        assert row["path"] == f"/api/companies/{company_id}/products"
        assert "body" not in row
    finally:
        await _cleanup(company_id, user, token)


async def fetch_audit(company_id: str) -> dict[str, object] | None:
    from app.db import fetch_one

    return await fetch_one(
        "SELECT actor_email, http_method, status_code, path FROM audit_events "
        "WHERE company_id=:company_id ORDER BY id DESC LIMIT 1",
        company_id=company_id,
    )
