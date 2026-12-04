import datetime

import sqlalchemy
from sqlalchemy.orm import Mapped as SQLAlchemyMapped, mapped_column as sqlalchemy_mapped_column
from sqlalchemy.sql import functions as sqlalchemy_functions

from src.repository.table import Base


class AccessDevice(Base):  # type: ignore
    """A ZKTeco terminal. Registered by an admin; its SN is the only credential on /iclock/*."""

    __tablename__ = "access_device"

    id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(primary_key=True, autoincrement="auto")
    sn: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=64), nullable=False, unique=True)
    name: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=128), nullable=False)
    direction: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=3), nullable=False)
    protocol: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=16), nullable=False)
    firmware: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=64), nullable=True)
    registry_code: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=32), nullable=True)
    last_seen_at: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )
    attlog_stamp: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=64), nullable=True)
    is_active: SQLAlchemyMapped[bool] = sqlalchemy_mapped_column(
        sqlalchemy.Boolean, nullable=False, default=True, server_default=sqlalchemy.true()
    )


class AccessPerson(Base):  # type: ignore
    __tablename__ = "access_person"

    id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(primary_key=True, autoincrement="auto")
    pin: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(sqlalchemy.BigInteger, nullable=False, unique=True)
    person_type: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=16), nullable=False)
    platform_ref_id: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(sqlalchemy.BigInteger, nullable=True)
    name: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=128), nullable=False)
    card_no: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(sqlalchemy.BigInteger, nullable=True, unique=True)
    valid_from: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )
    valid_to: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )
    face_photo_url: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=True)
    consent_at: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )
    status: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(
        sqlalchemy.String(length=16), nullable=False, default="active", server_default="active"
    )
    # Link to the bot's students (one identity across sports): normalized parent phone + child name.
    ref_phone: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=20), nullable=True)
    ref_name_key: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=128), nullable=True)
    # No active subscription in the bot: kept on the terminals but outside its validity window.
    subscription_blocked: SQLAlchemyMapped[bool] = sqlalchemy_mapped_column(
        sqlalchemy.Boolean, nullable=False, default=False, server_default=sqlalchemy.false()
    )

    __table_args__ = (sqlalchemy.UniqueConstraint("ref_phone", "ref_name_key", name="uq_access_person_ref"),)


class DevicePersonSync(Base):  # type: ignore
    __tablename__ = "device_person_sync"

    device_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_device.id", ondelete="CASCADE"), primary_key=True
    )
    person_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_person.id", ondelete="CASCADE"), primary_key=True
    )
    user_synced: SQLAlchemyMapped[bool] = sqlalchemy_mapped_column(
        sqlalchemy.Boolean, nullable=False, default=False, server_default=sqlalchemy.false()
    )
    face_synced: SQLAlchemyMapped[bool] = sqlalchemy_mapped_column(
        sqlalchemy.Boolean, nullable=False, default=False, server_default=sqlalchemy.false()
    )
    last_error: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=True)


class DeviceCommand(Base):  # type: ignore
    """Outbound command queue. ``id`` is the ``C:<id>:`` command id; ``payload`` the exact line sent."""

    __tablename__ = "device_command"
    __table_args__ = (sqlalchemy.Index("ix_device_command_device_status_id", "device_id", "status", "id"),)

    id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(primary_key=True, autoincrement="auto")
    device_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_device.id", ondelete="CASCADE"), nullable=False
    )
    person_id: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_person.id", ondelete="CASCADE"), nullable=True
    )
    kind: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=32), nullable=False)
    payload: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=False)
    status: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(
        sqlalchemy.String(length=16), nullable=False, default="pending", server_default="pending"
    )
    return_code: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(sqlalchemy.Integer, nullable=True)
    attempts: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.Integer, nullable=False, default=0, server_default="0"
    )
    created_at: SQLAlchemyMapped[datetime.datetime] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=False, server_default=sqlalchemy_functions.now()
    )
    sent_at: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )
    done_at: SQLAlchemyMapped[datetime.datetime | None] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=True
    )


class AccessEvent(Base):  # type: ignore
    __tablename__ = "access_event"
    __table_args__ = (
        sqlalchemy.UniqueConstraint("device_id", "pin", "event_time", "event_code", name="uq_access_event_dedup"),
        sqlalchemy.Index("ix_access_event_event_time", "event_time"),
    )

    id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(primary_key=True, autoincrement="auto")
    device_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_device.id", ondelete="CASCADE"), nullable=False
    )
    person_id: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_person.id", ondelete="SET NULL"), nullable=True
    )
    pin: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(sqlalchemy.BigInteger, nullable=False)
    event_time: SQLAlchemyMapped[datetime.datetime] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=False
    )
    direction: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=3), nullable=False)
    verify_type: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(sqlalchemy.Integer, nullable=True)
    event_code: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(sqlalchemy.Integer, nullable=False)
    granted: SQLAlchemyMapped[bool] = sqlalchemy_mapped_column(sqlalchemy.Boolean, nullable=False)
    deny_reason: SQLAlchemyMapped[str | None] = sqlalchemy_mapped_column(sqlalchemy.String(length=32), nullable=True)
    raw: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=False)
    received_at: SQLAlchemyMapped[datetime.datetime] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=False, server_default=sqlalchemy_functions.now()
    )


class AccessPresence(Base):  # type: ignore
    __tablename__ = "access_presence"

    person_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_person.id", ondelete="CASCADE"), primary_key=True
    )
    state: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=3), nullable=False)
    last_event_id: SQLAlchemyMapped[int | None] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_event.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: SQLAlchemyMapped[datetime.datetime] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=False
    )


class AccessEventRejected(Base):  # type: ignore
    """Dead-letter for event lines that failed to parse or insert (raw lines never contain photos)."""

    __tablename__ = "access_event_rejected"

    id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(primary_key=True, autoincrement="auto")
    device_id: SQLAlchemyMapped[int] = sqlalchemy_mapped_column(
        sqlalchemy.ForeignKey("access_device.id", ondelete="CASCADE"), nullable=False
    )
    table_name: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.String(length=32), nullable=False)
    raw: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=False)
    error: SQLAlchemyMapped[str] = sqlalchemy_mapped_column(sqlalchemy.Text, nullable=False)
    received_at: SQLAlchemyMapped[datetime.datetime] = sqlalchemy_mapped_column(
        sqlalchemy.DateTime(timezone=True), nullable=False, server_default=sqlalchemy_functions.now()
    )
