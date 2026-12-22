from __future__ import annotations
"""Configuration for the WinVinaya MIS Claude MCP Server.

Reads settings directly from `app.core.config.settings` (which assembles
`DATABASE_URL` from `POSTGRES_*` environment variables).
"""

import os
import secrets
from typing import List
from urllib.parse import urlparse

from app.core.config import settings


class MCPSettings:
    """Runtime settings for the MCP server and OAuth 2.1 provider."""

    def __init__(self) -> None:
        self.SERVER_NAME: str = "winvinaya-mis-mcp"
        self.SERVER_VERSION: str = "1.5.2"

        self.MCP_ISSUER_URL: str = (
            os.getenv("MCP_ISSUER_URL") or settings.MCP_ISSUER_URL
        ).rstrip("/")

        self.MCP_TOKEN_SECRET: str = (
            os.getenv("MCP_TOKEN_SECRET")
            or settings.MCP_TOKEN_SECRET
            or settings.SECRET_KEY
        )
        self.MCP_ACCESS_TOKEN_EXPIRE_SECONDS: int = int(
            os.getenv(
                "MCP_ACCESS_TOKEN_EXPIRE_SECONDS",
                str(settings.MCP_ACCESS_TOKEN_EXPIRE_SECONDS),
            )
        )
        self.MCP_REFRESH_TOKEN_EXPIRE_SECONDS: int = int(
            os.getenv(
                "MCP_REFRESH_TOKEN_EXPIRE_SECONDS",
                str(settings.MCP_REFRESH_TOKEN_EXPIRE_SECONDS),
            )
        )
        self.MCP_AUTH_CODE_EXPIRE_SECONDS: int = int(
            os.getenv(
                "MCP_AUTH_CODE_EXPIRE_SECONDS",
                str(settings.MCP_AUTH_CODE_EXPIRE_SECONDS),
            )
        )

        raw_roles = os.getenv("MCP_ALLOWED_ROLES") or settings.MCP_ALLOWED_ROLES
        self.MCP_ALLOWED_ROLES: List[str] = [
            r.strip().lower() for r in raw_roles.split(",") if r.strip()
        ]

        # Uses the backend's configured DATABASE_URL from app.core.config.settings
        self.DATABASE_URL: str = settings.DATABASE_URL

        self.MCP_MAX_ROWS: int = int(
            os.getenv("MCP_MAX_ROWS", str(settings.MCP_MAX_ROWS))
        )

        raw_redirects = (
            os.getenv("MCP_ALLOWED_REDIRECT_URIS") or settings.MCP_ALLOWED_REDIRECT_URIS
        )
        raw_extra = (
            os.getenv("MCP_EXTRA_REDIRECT_URIS") or getattr(settings, "MCP_EXTRA_REDIRECT_URIS", "")
        )
        merged: List[str] = []
        for source in (raw_redirects, raw_extra):
            for u in str(source or "").split(","):
                item = u.strip()
                if item and item not in merged:
                    merged.append(item)
        self.MCP_ALLOWED_REDIRECT_URIS: List[str] = merged

        raw_static_id = (
            os.getenv("MCP_STATIC_CLIENT_ID")
            if os.getenv("MCP_STATIC_CLIENT_ID") is not None
            else getattr(settings, "MCP_STATIC_CLIENT_ID", None)
        )
        raw_static_secret = (
            os.getenv("MCP_STATIC_CLIENT_SECRET")
            if os.getenv("MCP_STATIC_CLIENT_SECRET") is not None
            else getattr(settings, "MCP_STATIC_CLIENT_SECRET", None)
        )
        raw_static_name = (
            os.getenv("MCP_STATIC_CLIENT_NAME")
            or getattr(settings, "MCP_STATIC_CLIENT_NAME", None)
            or "WinVinaya MIS Connector"
        )
        self.MCP_STATIC_CLIENT_ID: str | None = (
            raw_static_id.strip() if isinstance(raw_static_id, str) and raw_static_id.strip() else None
        )
        self.MCP_STATIC_CLIENT_SECRET: str | None = (
            raw_static_secret.strip()
            if isinstance(raw_static_secret, str) and raw_static_secret.strip()
            else None
        )
        self.MCP_STATIC_CLIENT_NAME: str = str(raw_static_name).strip()

    def is_static_client(self, client_id: str) -> bool:
        """Return True iff `client_id` matches the configured static OAuth client."""
        if not self.MCP_STATIC_CLIENT_ID or not client_id:
            return False
        return secrets.compare_digest(client_id, self.MCP_STATIC_CLIENT_ID)

    def has_static_client_secret(self) -> bool:
        """Return True iff both static client_id and client_secret are configured."""
        return bool(self.MCP_STATIC_CLIENT_ID and self.MCP_STATIC_CLIENT_SECRET)

    def verify_static_client_secret(self, client_id: str, client_secret: str) -> bool:
        """Verify credentials for the configured static OAuth client."""
        if not self.is_static_client(client_id):
            return False
        if self.MCP_STATIC_CLIENT_SECRET:
            return bool(client_secret) and secrets.compare_digest(
                client_secret,
                self.MCP_STATIC_CLIENT_SECRET,
            )
        return True

    def issuer_for_request(self, base_url: str | None = None) -> str:
        """Return issuer URL derived from incoming request host or configured MCP_ISSUER_URL."""
        if base_url:
            return f"{base_url.rstrip('/')}/mcp"
        return self.MCP_ISSUER_URL

    def is_redirect_uri_allowed(self, redirect_uri: str) -> bool:
        """Validate a client redirect URI against the allow-list.

        Supports:
        - Exact match against any configured entry.
        - Any port/path on `http://localhost` or `http://127.0.0.1`.
        - Safe HTTPS path-prefix match for entries ending with `/*` (exact host & port, no `..`).
        """
        if not redirect_uri:
            return False
        parsed = urlparse(redirect_uri)
        if parsed.scheme not in ("https", "http"):
            return False
        if ".." in parsed.path:
            return False
        for allowed in self.MCP_ALLOWED_REDIRECT_URIS:
            if redirect_uri == allowed:
                return True
            if allowed.endswith("/*"):
                allowed_parsed = urlparse(allowed[:-1])
                if (
                    parsed.scheme == "https"
                    and allowed_parsed.scheme == "https"
                    and parsed.hostname == allowed_parsed.hostname
                    and parsed.port == allowed_parsed.port
                    and parsed.path.startswith(allowed_parsed.path)
                ):
                    return True
                continue
            allowed_parsed = urlparse(allowed)
            if (
                allowed_parsed.hostname in ("localhost", "127.0.0.1")
                and parsed.hostname == allowed_parsed.hostname
                and parsed.scheme == allowed_parsed.scheme
            ):
                return True
        return False


mcp_settings = MCPSettings()
