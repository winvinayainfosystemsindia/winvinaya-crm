"""Tests for multi-client MCP OAuth 2.1 compatibility (Claude, ChatGPT, Google Gemini)."""

from __future__ import annotations

import base64
import os
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("POSTGRES_SERVER", "localhost")
os.environ.setdefault("POSTGRES_USER", "postgres")
os.environ.setdefault("POSTGRES_PASSWORD", "password")
os.environ.setdefault("POSTGRES_DB", "testdb")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.security import get_password_hash
from app.mcp_server.auth.tokens import compute_pkce_s256_challenge
from app.mcp_server.config import mcp_settings
from app.mcp_server.db import get_mcp_auth_db, get_mcp_ro_db
from app.mcp_server.main import create_mcp_app
from app.models.mcp_oauth import MCPAuditLog, OAuthAuthCode, OAuthClient, OAuthToken
from app.models.user import User, UserRole

TEST_TABLES = [
    User.__table__,
    OAuthClient.__table__,
    OAuthAuthCode.__table__,
    OAuthToken.__table__,
    MCPAuditLog.__table__,
]


@pytest.fixture
async def mcp_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        for table in TEST_TABLES:
            await conn.run_sync(table.create)

    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as seed_db:
        admin = User(
            email="admin@winvinaya.com",
            username="admin_mcp",
            hashed_password=get_password_hash("AdminPass@123"),
            full_name="MIS Admin",
            role=UserRole.ADMIN,
            is_active=True,
            is_superuser=True,
        )
        seed_db.add(admin)
        await seed_db.commit()

    app = create_mcp_app()

    async def override_auth_db():
        async with SessionLocal() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def override_ro_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_mcp_auth_db] = override_auth_db
    app.dependency_overrides[get_mcp_ro_db] = override_ro_db

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://crm.winvinaya.com") as client:
        yield client

    app.dependency_overrides.clear()
    await engine.dispose()


def test_redirect_uri_allow_list_multi_client():
    allowed_cases = [
        # Claude (unchanged)
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        # ChatGPT / OpenAI
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/abc123",
        "https://chatgpt.com/aip/g-123/oauth/callback",
        "https://platform.openai.com/apps-manage/oauth",
        # Google Gemini (all 6+ DCR variants)
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
        "https://oauth-redirect.googleusercontent.com/a/app-123",
        "https://oauth-redirect-sandbox.googleusercontent.com/r/user-xyz",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/app-123",
        "https://oauth-redirect-test.googleusercontent.com/r/user-xyz",
        "https://oauth-redirect-test.googleusercontent.com/a/app-123",
        "https://oauth-redirect-testing.googleusercontent.com/r/user-xyz",
        "https://oauth-redirect-autopush.googleusercontent.com/a/app-123",
        "https://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://gemini.google.com/oauth/callback",
        # Local development
        "http://localhost:6274/oauth/callback",
        "http://127.0.0.1:8080/cb",
    ]
    for uri in allowed_cases:
        assert mcp_settings.is_redirect_uri_allowed(uri), f"Expected allowed: {uri}"

    rejected_cases = [
        "",
        "https://chatgpt.com.evil.com/connector/oauth/abc",
        "http://chatgpt.com/connector_platform_oauth_redirect",
        "https://evil.com/r/abc",
        "https://oauth-redirect.googleusercontent.com/r/../other",
        "https://oauth-redirect.googleusercontent.com/other/path",
        "http://gemini.google.com/oauth/callback",
        "javascript:alert(1)",
    ]
    for uri in rejected_cases:
        assert not mcp_settings.is_redirect_uri_allowed(uri), f"Expected rejected: {uri}"


@pytest.mark.asyncio
async def test_discovery_endpoints_and_protocol_negotiation(mcp_client: AsyncClient):
    for path in (
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server/mcp",
        "/.well-known/openid-configuration",
    ):
        resp = await mcp_client.get(path)
        assert resp.status_code == 200, f"Failed on {path}: {resp.text}"
        body = resp.json()
        assert "crm.winvinaya.com/mcp" in str(body)

    health = await mcp_client.get("/mcp/health")
    assert health.status_code == 200
    hbody = health.json()
    assert hbody["version"] == "1.5.2"
    assert "Google Gemini" in hbody["supported_clients"]
    assert "ChatGPT" in hbody["supported_clients"]

    # Register a public client & issue token to test initialize protocol negotiation
    reg = await mcp_client.post(
        "/mcp/register",
        json={
            "client_name": "Protocol Check",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert reg.status_code == 201
    cid = reg.json()["client_id"]
    verifier = "v" * 48
    challenge = compute_pkce_s256_challenge(verifier)

    auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": cid,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "state": "s1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    tok = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    access_token = tok.json()["access_token"]

    for ver in ("2025-11-25", "2025-03-26"):
        init = await mcp_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": ver},
            },
        )
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == ver


@pytest.mark.asyncio
async def test_claude_public_pkce_flow_unchanged(mcp_client: AsyncClient):
    redirect_uri = "https://claude.ai/api/mcp/auth_callback"
    reg = await mcp_client.post(
        "/mcp/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        },
    )
    assert reg.status_code == 201
    client_data = reg.json()
    assert "client_secret" not in client_data
    cid = client_data["client_id"]

    verifier = "claude_verifier_" + ("x" * 40)
    challenge = compute_pkce_s256_challenge(verifier)

    page = await mcp_client.get(
        "/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "state": "claude_state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200
    assert "Claude" in page.text

    auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "state": "claude_state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    tok = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    rt = tok.json()["refresh_token"]

    refreshed = await mcp_client.post(
        "/mcp/token",
        data={"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid},
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"]


@pytest.mark.asyncio
async def test_chatgpt_client_secret_basic_flow(mcp_client: AsyncClient):
    redirect_uri = "https://chatgpt.com/connector/oauth/abc123"
    reg = await mcp_client.post(
        "/mcp/register",
        json={
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "client_secret_basic",
        },
    )
    assert reg.status_code == 201
    cdata = reg.json()
    cid = cdata["client_id"]
    csec = cdata["client_secret"]
    assert cid and csec

    verifier = "chatgpt_verifier_" + ("y" * 40)
    challenge = compute_pkce_s256_challenge(verifier)

    page = await mcp_client.get(
        "/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "state": "gpt_state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200

    auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "state": "gpt_state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    # Wrong secret must return 401 invalid_client
    bad_b64 = base64.b64encode(f"{cid}:wrong_secret".encode("utf-8")).decode("ascii")
    bad_tok = await mcp_client.post(
        "/mcp/token",
        headers={"Authorization": f"Basic {bad_b64}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert bad_tok.status_code == 401
    assert bad_tok.json()["error"] == "invalid_client"

    # Correct Basic auth header (no client_id in form body) must succeed
    good_b64 = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
    tok = await mcp_client.post(
        "/mcp/token",
        headers={"Authorization": f"Basic {good_b64}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    assert tok.json()["token_type"] == "Bearer"


@pytest.mark.asyncio
async def test_gemini_client_secret_post_flow(mcp_client: AsyncClient):
    redirect_uri = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-9f7a7df7afd6f655c2014624"
    gemini_redirect_uris = [
        redirect_uri,
        "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
        "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
        "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
        "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-9f7a7df7afd6f655c2014624",
    ]
    reg = await mcp_client.post(
        "/mcp/register",
        json={
            "redirect_uris": gemini_redirect_uris,
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert reg.status_code == 201
    cdata = reg.json()
    cid = cdata["client_id"]
    csec = cdata["client_secret"]
    assert cid and csec

    verifier = "gemini_verifier_" + ("z" * 40)
    challenge = compute_pkce_s256_challenge(verifier)

    auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "state": "gem_state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    # Missing secret must return 401 invalid_client
    bad_tok = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert bad_tok.status_code == 401
    assert bad_tok.json()["error"] == "invalid_client"

    # Correct client_secret_post must succeed
    tok = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "client_secret": csec,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    assert tok.json()["access_token"]


@pytest.mark.asyncio
async def test_static_client_id_and_secret_gemini_with_and_without_pkce(
    mcp_client: AsyncClient,
    monkeypatch,
):
    static_id = "wvmcp_static_test_id"
    static_secret = "wvmcp_static_test_secret"
    monkeypatch.setattr(mcp_settings, "MCP_STATIC_CLIENT_ID", static_id)
    monkeypatch.setattr(mcp_settings, "MCP_STATIC_CLIENT_SECRET", static_secret)

    gemini_uri = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-9f7a7df7afd6f655c2014624"

    # 1. Static client WITH PKCE S256 + Basic Auth
    verifier = "static_pkce_verifier_" + ("k" * 35)
    challenge = compute_pkce_s256_challenge(verifier)

    page = await mcp_client.get(
        "/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": static_id,
            "redirect_uri": gemini_uri,
            "state": "st1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200
    assert "Google Gemini" in page.text

    auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": static_id,
            "redirect_uri": gemini_uri,
            "state": "st1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    bad_b64 = base64.b64encode(f"{static_id}:wrong".encode("utf-8")).decode("ascii")
    bad = await mcp_client.post(
        "/mcp/token",
        headers={"Authorization": f"Basic {bad_b64}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": gemini_uri,
            "code_verifier": verifier,
        },
    )
    assert bad.status_code == 401
    assert bad.json()["error"] == "invalid_client"

    good_b64 = base64.b64encode(f"{static_id}:{static_secret}".encode("utf-8")).decode("ascii")
    ok = await mcp_client.post(
        "/mcp/token",
        headers={"Authorization": f"Basic {good_b64}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": gemini_uri,
            "code_verifier": verifier,
        },
    )
    assert ok.status_code == 200
    assert ok.json()["access_token"]

    # 2. Static confidential client WITHOUT PKCE + form client_secret + refresh rotation
    no_pkce_page = await mcp_client.get(
        "/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": static_id,
            "redirect_uri": gemini_uri,
            "state": "st2",
        },
    )
    assert no_pkce_page.status_code == 200

    no_pkce_auth = await mcp_client.post(
        "/mcp/authorize",
        data={
            "email": "admin@winvinaya.com",
            "password": "AdminPass@123",
            "client_id": static_id,
            "redirect_uri": gemini_uri,
            "state": "st2",
        },
        follow_redirects=False,
    )
    assert no_pkce_auth.status_code == 302
    code2 = parse_qs(urlparse(no_pkce_auth.headers["location"]).query)["code"][0]

    missing_sec = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": static_id,
            "redirect_uri": gemini_uri,
        },
    )
    assert missing_sec.status_code == 401
    assert missing_sec.json()["error"] == "invalid_client"

    ok2 = await mcp_client.post(
        "/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": static_id,
            "client_secret": static_secret,
            "redirect_uri": gemini_uri,
        },
    )
    assert ok2.status_code == 200
    rt2 = ok2.json()["refresh_token"]

    refreshed = await mcp_client.post(
        "/mcp/token",
        headers={"Authorization": f"Basic {good_b64}"},
        data={"grant_type": "refresh_token", "refresh_token": rt2},
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"]

    # 3. Non-static public client WITHOUT PKCE must STILL be rejected
    public_reject = await mcp_client.get(
        "/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": "some_unknown_public_client",
            "redirect_uri": gemini_uri,
            "state": "st3",
        },
    )
    assert public_reject.status_code == 400
