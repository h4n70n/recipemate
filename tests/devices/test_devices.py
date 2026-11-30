"""Tests for the device-registration endpoints (TASK-8.10).

Covers the two device endpoints documented in ``docs/api.md`` under
*Devices*:

* ``POST /v1/devices``   — register/refresh an APNs token for a platform.
* ``DELETE /v1/devices`` — deregister the token for a platform.

Auth is stubbed exactly like the sibling tag/cook-log tests: ``validate_token``
is replaced with a trivial decoder and ``resolve_current_user`` is pointed at
a seeded user, so these tests never touch Cognito/JWKS. The DB-backed
``app``/``client`` fixtures come from :mod:`tests.conftest`.
"""

from __future__ import annotations

import uuid

import pytest

from app import db
from app.auth import decorators
from app.models.device import Device
from app.models.user import User


def _auth_headers() -> dict[str, str]:
    """A bearer header; the token value is irrelevant under the stub."""
    return {"Authorization": "Bearer test-token"}


def _make_user(email: str, cognito_sub: str) -> User:
    user = User(email=email, cognito_sub=cognito_sub)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture()
def two_users(app, monkeypatch):
    """Seed an owner and a second user; auth resolves to the owner."""
    with app.app_context():
        owner = _make_user("owner@example.com", "sub-owner")
        other = _make_user("other@example.com", "sub-other")
        owner_id = owner.id
        other_id = other.id

    monkeypatch.setattr(
        decorators, "validate_token", lambda token: {"sub": "sub-owner"}
    )
    monkeypatch.setattr(
        decorators,
        "resolve_current_user",
        lambda claims: User.query.get(owner_id),
    )

    return {"owner_id": owner_id, "other_id": other_id}


# ---------------------------------------------------------------------------
# POST /devices — register / refresh
# ---------------------------------------------------------------------------


def test_register_device_creates_row_returns_201(client, app, two_users):
    resp = client.post(
        "/v1/devices",
        json={"apns_token": "abc123"},
        headers=_auth_headers(),
    )
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["apns_token"] == "abc123"
    assert body["platform"] == "ios"

    with app.app_context():
        device = Device.query.filter_by(user_id=two_users["owner_id"]).first()
        assert device is not None
        assert device.apns_token == "abc123"
        assert device.platform == "ios"


def test_register_device_defaults_platform_to_ios(client, two_users):
    resp = client.post(
        "/v1/devices", json={"apns_token": "tok"}, headers=_auth_headers()
    )
    assert resp.status_code == 201
    assert resp.get_json()["platform"] == "ios"


def test_reregister_same_platform_refreshes_token_returns_200(
    client, app, two_users
):
    first = client.post(
        "/v1/devices",
        json={"apns_token": "old-token", "platform": "ios"},
        headers=_auth_headers(),
    )
    assert first.status_code == 201
    device_id = first.get_json()["id"]

    second = client.post(
        "/v1/devices",
        json={"apns_token": "new-token", "platform": "ios"},
        headers=_auth_headers(),
    )
    assert second.status_code == 200
    body = second.get_json()
    assert body["id"] == device_id
    assert body["apns_token"] == "new-token"

    with app.app_context():
        # Still exactly one row for this user+platform — no duplicate.
        assert (
            Device.query.filter_by(
                user_id=two_users["owner_id"], platform="ios"
            ).count()
            == 1
        )
        assert (
            Device.query.filter_by(user_id=two_users["owner_id"])
            .first()
            .apns_token
            == "new-token"
        )


def test_register_device_isolated_per_user(client, app, two_users, monkeypatch):
    """Two users each registering a token get two independent rows."""
    client.post(
        "/v1/devices", json={"apns_token": "owner-token"}, headers=_auth_headers()
    )

    # Switch auth to resolve as the other user and register again.
    monkeypatch.setattr(
        decorators, "validate_token", lambda token: {"sub": "sub-other"}
    )
    monkeypatch.setattr(
        decorators,
        "resolve_current_user",
        lambda claims: User.query.get(two_users["other_id"]),
    )
    client.post(
        "/v1/devices", json={"apns_token": "other-token"}, headers=_auth_headers()
    )

    with app.app_context():
        assert Device.query.count() == 2
        owner_device = Device.query.filter_by(
            user_id=two_users["owner_id"]
        ).first()
        other_device = Device.query.filter_by(
            user_id=two_users["other_id"]
        ).first()
        assert owner_device.apns_token == "owner-token"
        assert other_device.apns_token == "other-token"


@pytest.mark.parametrize(
    "payload",
    [
        {},  # missing apns_token
        {"apns_token": ""},  # empty token
        {"apns_token": "tok", "platform": "android"},  # unsupported platform
        {"apns_token": "tok", "extra_field": "nope"},  # unknown field
    ],
)
def test_register_device_invalid_body_returns_400(client, two_users, payload):
    resp = client.post(
        "/v1/devices", json=payload, headers=_auth_headers()
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_register_device_requires_auth(client):
    resp = client.post("/v1/devices", json={"apns_token": "tok"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# DELETE /devices — deregister
# ---------------------------------------------------------------------------


def test_deregister_device_removes_row_returns_204(client, app, two_users):
    client.post(
        "/v1/devices", json={"apns_token": "tok"}, headers=_auth_headers()
    )

    resp = client.delete("/v1/devices", headers=_auth_headers())
    assert resp.status_code == 204
    assert resp.data == b""

    with app.app_context():
        assert (
            Device.query.filter_by(user_id=two_users["owner_id"]).first() is None
        )


def test_deregister_device_with_explicit_platform(client, app, two_users):
    client.post(
        "/v1/devices",
        json={"apns_token": "tok", "platform": "ios"},
        headers=_auth_headers(),
    )

    resp = client.delete(
        "/v1/devices", json={"platform": "ios"}, headers=_auth_headers()
    )
    assert resp.status_code == 204

    with app.app_context():
        assert Device.query.filter_by(user_id=two_users["owner_id"]).count() == 0


def test_deregister_nonexistent_device_is_idempotent_204(client, two_users):
    resp = client.delete("/v1/devices", headers=_auth_headers())
    assert resp.status_code == 204


def test_deregister_device_only_affects_own_registration(
    client, app, two_users, monkeypatch
):
    """Deregistering never touches another user's device row."""
    client.post(
        "/v1/devices", json={"apns_token": "owner-token"}, headers=_auth_headers()
    )

    monkeypatch.setattr(
        decorators, "validate_token", lambda token: {"sub": "sub-other"}
    )
    monkeypatch.setattr(
        decorators,
        "resolve_current_user",
        lambda claims: User.query.get(two_users["other_id"]),
    )
    client.post(
        "/v1/devices", json={"apns_token": "other-token"}, headers=_auth_headers()
    )

    # Deregister as "other" — only their row should disappear.
    resp = client.delete("/v1/devices", headers=_auth_headers())
    assert resp.status_code == 204

    with app.app_context():
        assert Device.query.count() == 1
        remaining = Device.query.first()
        assert remaining.user_id == two_users["owner_id"]
        assert remaining.apns_token == "owner-token"


def test_deregister_device_invalid_body_returns_400(client, two_users):
    resp = client.delete(
        "/v1/devices",
        json={"platform": "android"},
        headers=_auth_headers(),
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_deregister_device_requires_auth(client):
    resp = client.delete("/v1/devices")
    assert resp.status_code == 401
