"""SQLAlchemy model for the ``devices`` table (TASK-8.10).

Stores one APNs device token per ``(user_id, platform)`` pair so the
extraction Lambda's SNS publish (``lambda/extract_handler.py``) can be routed
to a specific device once SNS mobile push is wired up (TASK-5.1 /
TASK-8.10). ``platform`` is included even though APNs is the only supported
value today so a future Android/FCM path does not require a schema change —
see ``app/schemas/device.py`` for the accepted values.

A user may register at most one token per platform: re-registering (a fresh
``POST /devices`` for the same user+platform) updates the existing row in
place rather than inserting a duplicate, which is how token refresh is
implemented (see ``app/routes/devices.py``).
"""

import datetime
import uuid

from sqlalchemy.dialects.postgresql import UUID

from app import db


class Device(db.Model):
    """An APNs (or future push-platform) device token registered by a user."""

    __tablename__ = "devices"
    __table_args__ = (
        db.UniqueConstraint("user_id", "platform", name="uq_devices_user_platform"),
    )

    id = db.Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("users.id"),
        nullable=False,
    )
    apns_token = db.Column(db.Text, nullable=False)
    platform = db.Column(
        db.Text,
        nullable=False,
        default="ios",
        server_default="ios",
    )
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.datetime.utcnow,
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
    )

    def __repr__(self) -> str:
        return (
            f"<Device id={self.id} user_id={self.user_id}"
            f" platform={self.platform!r}>"
        )
