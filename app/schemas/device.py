"""Pydantic v2 schemas for the device-registration endpoints (TASK-8.10).

Covers the request/response shapes for ``POST /devices`` and
``DELETE /devices`` documented in ``docs/api.md`` under *Devices*:

* :class:`DeviceRegister` — the ``POST`` body: ``apns_token`` required,
  ``platform`` optional (defaults to ``"ios"``, the only value accepted
  today).
* :class:`DeviceDeregister` — the ``DELETE`` body: ``platform`` optional
  (defaults to ``"ios"``), identifying which of the caller's registrations to
  remove.
* :class:`DeviceResponse` — the device object returned by ``POST``.

Only one token per ``(user_id, platform)`` is kept — see
``app/models/device.py``'s unique constraint — so re-POSTing updates the
existing row in place rather than creating a second one, which is how token
refresh is implemented.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: The only platform value accepted today. Modeled as a ``Literal`` (not a
#: free-form string) so an unsupported platform is rejected at validation
#: time with a 400, the same way an invalid ``origin`` is rejected on
#: ``POST /recipes``.
Platform = Literal["ios"]


class DeviceRegister(BaseModel):
    """Validated request body for ``POST /devices``.

    ``apns_token`` is required and non-empty. ``platform`` defaults to
    ``"ios"`` — the only supported value — so existing clients that do not yet
    send it keep working. Unknown fields are rejected (``extra="forbid"``),
    matching the convention used by ``CookLogCreate``/``CookLogUpdate``.
    """

    model_config = ConfigDict(extra="forbid")

    apns_token: str = Field(min_length=1, max_length=512)
    platform: Platform = "ios"


class DeviceDeregister(BaseModel):
    """Validated request body for ``DELETE /devices``.

    ``platform`` identifies which of the caller's device registrations to
    remove and defaults to ``"ios"``. The body may be omitted entirely (an
    empty JSON object), in which case the default applies.
    """

    model_config = ConfigDict(extra="forbid")

    platform: Platform = "ios"


class DeviceResponse(BaseModel):
    """The device object returned by ``POST /devices``.

    ``apns_token`` is echoed back (it is not a secret the server must hide
    from its own owner), matching how other write endpoints return the full
    stored object.
    """

    id: uuid.UUID
    platform: str
    apns_token: str
    created_at: datetime.datetime
    updated_at: datetime.datetime

    @classmethod
    def from_model(cls, device: object) -> "DeviceResponse":
        """Build a response from a :class:`~app.models.device.Device`."""
        return cls(
            id=device.id,  # type: ignore[attr-defined]
            platform=device.platform,  # type: ignore[attr-defined]
            apns_token=device.apns_token,  # type: ignore[attr-defined]
            created_at=device.created_at,  # type: ignore[attr-defined]
            updated_at=device.updated_at,  # type: ignore[attr-defined]
        )
