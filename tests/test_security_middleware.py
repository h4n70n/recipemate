"""Tests for app-factory security middleware (TASK-8.8 OWASP audit).

Covers three pieces wired in :func:`app.create_app`:

* **CORS** (A05) — an explicit allow-list (no wildcard); a disallowed origin
  gets no ``Access-Control-Allow-Origin`` header, an allowed one does.
* **ProxyFix** (A02) — ``X-Forwarded-Proto: https`` from the trusted proxy hop
  makes ``request.is_secure`` true even though the test client talks plain
  HTTP to the app.
* **Request-id logging** (A09) — every response carries a per-request
  ``X-Request-Id`` header, and it differs between requests.
"""

from __future__ import annotations


def test_allowed_origin_gets_cors_header(client):
    """A configured origin (recipemate.me) is echoed back as allowed."""
    response = client.get(
        "/health", headers={"Origin": "https://recipemate.me"}
    )
    assert response.headers.get("Access-Control-Allow-Origin") == (
        "https://recipemate.me"
    )


def test_disallowed_origin_gets_no_cors_header(client):
    """An origin outside the allow-list is not granted CORS access."""
    response = client.get(
        "/health", headers={"Origin": "https://evil.example"}
    )
    assert "Access-Control-Allow-Origin" not in response.headers


def test_localhost_dev_origin_is_allowed(client):
    """The local Vite dev server origin is in the default allow-list."""
    response = client.get(
        "/health", headers={"Origin": "http://localhost:5173"}
    )
    assert response.headers.get("Access-Control-Allow-Origin") == (
        "http://localhost:5173"
    )


def test_proxy_fix_honors_forwarded_proto(app, client):
    """X-Forwarded-Proto from the (trusted, single-hop) proxy marks is_secure.

    ``ProxyFix`` wraps ``app.wsgi_app`` itself, so the header only takes effect
    on a real WSGI call (the test client) — a bare ``test_request_context``
    bypasses that wrapper and would not exercise it.
    """
    captured: dict[str, bool] = {}

    @app.get("/__proxy_probe")
    def _probe():  # type: ignore[return-value]
        from flask import request

        captured["is_secure"] = request.is_secure
        return "", 204

    client.get("/__proxy_probe", headers={"X-Forwarded-Proto": "https"})

    assert captured["is_secure"] is True


def test_response_carries_request_id_header(client):
    """Every response carries a non-empty, per-request X-Request-Id header."""
    first = client.get("/health")
    second = client.get("/health")

    assert first.headers.get("X-Request-Id")
    assert second.headers.get("X-Request-Id")
    assert first.headers["X-Request-Id"] != second.headers["X-Request-Id"]
