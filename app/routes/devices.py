"""Device registration endpoints (TASK-8.10 / TASK-5.1).

Implements the top-level ``/v1/devices`` surface documented in
``docs/api.md`` under *Devices*:

* ``POST /devices``   — register (or refresh) the caller's APNs token for a
  platform.
* ``DELETE /devices``  — deregister the caller's token for a platform.

Design
------
A device registration is scoped to ``(user_id, platform)`` via the unique
constraint on :class:`~app.models.device.Device` — a user has at most one
token per platform. ``POST /devices`` is therefore idempotent in the same
sense ``POST /recipes/{id}/tags`` is: posting again for a platform the caller
already registered **updates** the existing row's ``apns_token`` in place
(token refresh) rather than erroring or creating a duplicate, and the HTTP
status reflects which happened (201 new, 200 refreshed).

This is the server-side half of TASK-5.1 (iOS push notifications) /
TASK-8.10 (iOS enablers): once a token is registered here, the extraction
Lambda's existing best-effort SNS publish (``lambda/extract_handler.py``)
can be fanned out to the registered device by an SNS subscription that maps
the notifications topic to the stored ``apns_token`` (see
``infra/stacks/queue_stack.py`` / the APNs platform application wiring).
Translating a stored token into a live SNS *platform endpoint ARN* (creating
one via ``CreatePlatformEndpoint`` and keeping it in sync) is deliberately
left out of this task — it requires a real Apple push certificate/key to
test against and is tracked as the remaining manual step in
``.kiro/specs/recipemate/tasks.md``.
"""

from __future__ import annotations

from flask import Blueprint, jsonify, request
from pydantic import ValidationError

from app import db
from app.auth import current_user, require_auth
from app.models.device import Device
from app.routes.recipes import _validation_error_message
from app.schemas.device import DeviceDeregister, DeviceRegister, DeviceResponse

devices_bp = Blueprint("devices", __name__, url_prefix="/v1/devices")


@devices_bp.post("")
@require_auth
def register_device():
    """Register (or refresh) the caller's device token for a platform.

    Implements ``POST /devices`` from ``docs/api.md``. The body is validated
    by :class:`~app.schemas.device.DeviceRegister` — ``apns_token`` required,
    ``platform`` optional (defaults to ``"ios"``), unknown fields rejected —
    with failures returned as a concise 400 via the shared
    :func:`~app.routes.recipes._validation_error_message` helper.

    Because a user may have only one token per platform (the
    ``uq_devices_user_platform`` constraint), a second registration for a
    platform the caller already has on file **updates** the existing row's
    ``apns_token`` instead of creating a duplicate — this is how token
    refresh is implemented, with no separate "refresh" endpoint needed.

    Returns:
        JSON of the :class:`~app.schemas.device.DeviceResponse` with HTTP 201
        when a new registration was created, or HTTP 200 when an existing
        registration's token was refreshed.
    """
    try:
        payload = DeviceRegister.model_validate(request.get_json(silent=True) or {})
    except ValidationError as validation_error:
        return jsonify({"error": _validation_error_message(validation_error)}), 400

    device = Device.query.filter_by(
        user_id=current_user.id, platform=payload.platform
    ).first()

    if device is None:
        device = Device(
            user_id=current_user.id,
            apns_token=payload.apns_token,
            platform=payload.platform,
        )
        db.session.add(device)
        status_code = 201
    else:
        device.apns_token = payload.apns_token
        status_code = 200

    db.session.commit()

    return jsonify(DeviceResponse.from_model(device).model_dump(mode="json")), status_code


@devices_bp.delete("")
@require_auth
def deregister_device():
    """Deregister the caller's device token for a platform.

    Implements ``DELETE /devices`` from ``docs/api.md``. The body is
    optional; when present it is validated by
    :class:`~app.schemas.device.DeviceDeregister` (``platform`` optional,
    defaults to ``"ios"``, unknown fields rejected).

    Deregistering a platform the caller has no registration for is treated
    as already-achieved rather than an error (mirrors the idempotent-delete
    style used elsewhere in the API), so this always returns 204 rather than
    404 — there is no per-device id in the URL for a client to get wrong.

    Returns:
        An empty body with HTTP 204.
    """
    try:
        payload = DeviceDeregister.model_validate(request.get_json(silent=True) or {})
    except ValidationError as validation_error:
        return jsonify({"error": _validation_error_message(validation_error)}), 400

    Device.query.filter_by(
        user_id=current_user.id, platform=payload.platform
    ).delete()
    db.session.commit()

    return "", 204
