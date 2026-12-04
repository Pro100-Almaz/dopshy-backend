import datetime
import typing

import sqlalchemy
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.models.db.access import (
    AccessDevice,
    AccessEvent,
    AccessEventRejected,
    AccessPerson,
    AccessPresence,
    DeviceCommand,
    DevicePersonSync,
)
from src.repository.crud.base import BaseCRUDRepository

GUEST_PIN_START = 900_000_000
MAX_PIN = 999_999_999
_PENDING_FETCH_LIMIT = 50  # more than one poll can take; pick_batch trims by the face/total caps
_MAX_ATTEMPTS = 5
_STUDENT_PIN_MAX = GUEST_PIN_START - 1


class PinRangeExhausted(Exception):
    pass


class AccessCRUDRepository(BaseCRUDRepository):
    """All access-control tables. Methods flush only; callers commit via ``commit()``."""

    async def commit(self) -> None:
        await self.async_session.commit()

    def savepoint(self) -> typing.Any:
        return self.async_session.begin_nested()

    async def try_advisory_xact_lock(self, key: int) -> bool:
        """Transaction-scoped Postgres advisory lock; released on commit/rollback. False if another worker holds it."""
        return bool(await self.async_session.scalar(sqlalchemy.select(sqlalchemy.func.pg_try_advisory_xact_lock(key))))

    async def rollback(self) -> None:
        await self.async_session.rollback()

    # ---- devices
    async def get_device(self, device_id: int) -> AccessDevice | None:
        return await self.async_session.get(AccessDevice, device_id)

    async def get_device_by_sn(self, sn: str) -> AccessDevice | None:
        result = await self.async_session.execute(sqlalchemy.select(AccessDevice).where(AccessDevice.sn == sn))
        return result.scalar_one_or_none()

    async def list_devices(self, active_only: bool = False) -> list[AccessDevice]:
        query = sqlalchemy.select(AccessDevice).order_by(AccessDevice.id)
        if active_only:
            query = query.where(AccessDevice.is_active.is_(True))
        return list((await self.async_session.execute(query)).scalars())

    async def add(self, instance: typing.Any) -> None:
        self.async_session.add(instance)
        await self.async_session.flush()

    async def command_counts(self) -> dict[tuple[int, str], int]:
        rows = await self.async_session.execute(
            sqlalchemy.select(DeviceCommand.device_id, DeviceCommand.status, sqlalchemy.func.count())
            .where(DeviceCommand.status.in_(["pending", "failed"]))
            .group_by(DeviceCommand.device_id, DeviceCommand.status)
        )
        return {(device_id, status): count for device_id, status, count in rows}

    # ---- persons
    async def get_person(self, person_id: int) -> AccessPerson | None:
        return await self.async_session.get(AccessPerson, person_id)

    async def get_person_by_pin(self, pin: int) -> AccessPerson | None:
        result = await self.async_session.execute(sqlalchemy.select(AccessPerson).where(AccessPerson.pin == pin))
        return result.scalar_one_or_none()

    async def pin_exists(self, pin: int) -> bool:
        return await self.get_person_by_pin(pin) is not None

    async def ref_exists(self, ref_phone: str, ref_name_key: str) -> bool:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson.id).where(
                AccessPerson.ref_phone == ref_phone, AccessPerson.ref_name_key == ref_name_key
            )
        )
        return result.first() is not None

    async def linked_active_persons(self) -> list[AccessPerson]:
        """Active persons whose access follows a bot subscription."""
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson)
            .where(AccessPerson.status == "active", AccessPerson.ref_phone.is_not(None))
            .order_by(AccessPerson.id)
        )
        return list(result.scalars())

    async def card_exists(self, card_no: int) -> bool:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson.id).where(AccessPerson.card_no == card_no)
        )
        return result.first() is not None

    async def next_pin(self, guest: bool) -> int:
        """Next free PIN in the student/staff range (below 900M) or the guest range; rows are never deleted."""
        low, high = (GUEST_PIN_START, MAX_PIN) if guest else (0, _STUDENT_PIN_MAX)
        current = await self.async_session.scalar(
            sqlalchemy.select(sqlalchemy.func.max(AccessPerson.pin)).where(AccessPerson.pin.between(low, high))
        )
        pin = (current + 1) if current is not None else max(low, 1)
        if pin > high:
            raise PinRangeExhausted(f"PIN range {low}-{high} is exhausted.")
        return pin

    async def list_persons(
        self, person_type: str | None, status: str | None, limit: int, offset: int
    ) -> list[AccessPerson]:
        query = sqlalchemy.select(AccessPerson).order_by(AccessPerson.id).limit(limit).offset(offset)
        if person_type:
            query = query.where(AccessPerson.person_type == person_type)
        if status:
            query = query.where(AccessPerson.status == status)
        return list((await self.async_session.execute(query)).scalars())

    async def active_persons(self) -> list[AccessPerson]:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson).where(AccessPerson.status == "active").order_by(AccessPerson.id)
        )
        return list(result.scalars())

    async def removed_persons(self) -> list[AccessPerson]:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson).where(AccessPerson.status.in_(["revoked", "expired"]))
        )
        return list(result.scalars())

    async def expired_persons(self, now: datetime.datetime) -> list[AccessPerson]:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessPerson).where(AccessPerson.status == "active", AccessPerson.valid_to < now)
        )
        return list(result.scalars())

    # ---- sync + commands
    async def reset_sync(self, device_id: int, person_id: int, face_synced: bool | None) -> None:
        """user_synced -> False; face_synced -> the given value, or left as is when None (metadata-only change)."""
        stmt = pg_insert(DevicePersonSync).values(
            device_id=device_id, person_id=person_id, user_synced=False, face_synced=bool(face_synced), last_error=None
        )
        set_: dict[str, typing.Any] = {"user_synced": False, "last_error": None}
        if face_synced is not None:
            set_["face_synced"] = face_synced
        await self.async_session.execute(
            stmt.on_conflict_do_update(index_elements=["device_id", "person_id"], set_=set_)
        )

    async def face_rejected(self, device_id: int, person_id: int) -> bool:
        """True when the latest face_upsert for the pair was refused by the device (Return < 0)."""
        row = await self.async_session.execute(
            sqlalchemy.select(DeviceCommand.status, DeviceCommand.return_code)
            .where(
                DeviceCommand.device_id == device_id,
                DeviceCommand.person_id == person_id,
                DeviceCommand.kind == "face_upsert",
            )
            .order_by(DeviceCommand.id.desc())
            .limit(1)
        )
        latest = row.first()
        return latest is not None and latest[0] == "failed" and latest[1] is not None and latest[1] < 0

    async def cancel_pending_faces(self, person_id: int) -> None:
        await self.async_session.execute(
            sqlalchemy.update(DeviceCommand)
            .where(
                DeviceCommand.person_id == person_id,
                DeviceCommand.kind == "face_upsert",
                DeviceCommand.status.in_(["pending", "sent"]),
            )
            .values(status="cancelled")
        )

    async def mark_sent(self, command_ids: list[int], sent_at: datetime.datetime) -> None:
        if command_ids:
            await self.async_session.execute(
                sqlalchemy.update(DeviceCommand)
                .where(DeviceCommand.id.in_(command_ids))
                .values(status="sent", sent_at=sent_at, attempts=DeviceCommand.attempts + 1)
            )

    async def fail_command(self, command_id: int, device_id: int, person_id: int | None, error: str) -> None:
        await self.async_session.execute(
            sqlalchemy.update(DeviceCommand)
            .where(DeviceCommand.id == command_id)
            .values(status="failed", done_at=sqlalchemy.func.now())
        )
        if person_id is not None:
            await self.set_sync_flag(device_id, person_id, last_error=error)

    async def list_sync(self, person_id: int) -> list[DevicePersonSync]:
        result = await self.async_session.execute(
            sqlalchemy.select(DevicePersonSync).where(DevicePersonSync.person_id == person_id)
        )
        return list(result.scalars())

    async def unsynced_pairs(self) -> list[tuple[int, int]]:
        """(device_id, person_id) of active persons on active devices that are not fully synced and have no open command."""
        open_cmd = (
            sqlalchemy.select(DeviceCommand.id)
            .where(
                DeviceCommand.device_id == DevicePersonSync.device_id,
                DeviceCommand.person_id == DevicePersonSync.person_id,
                DeviceCommand.status.in_(["pending", "sent"]),
            )
            .exists()
        )
        rows = await self.async_session.execute(
            sqlalchemy.select(DevicePersonSync.device_id, DevicePersonSync.person_id)
            .join(AccessPerson, AccessPerson.id == DevicePersonSync.person_id)
            .join(AccessDevice, AccessDevice.id == DevicePersonSync.device_id)
            .where(
                AccessPerson.status == "active",
                AccessDevice.is_active.is_(True),
                sqlalchemy.or_(DevicePersonSync.user_synced.is_(False), DevicePersonSync.face_synced.is_(False)),
                ~open_cmd,
            )
        )
        return [(d, p) for d, p in rows]

    async def enqueue(self, device_id: int, person_id: int | None, kind: str, payload: str) -> DeviceCommand:
        command = DeviceCommand(device_id=device_id, person_id=person_id, kind=kind, payload=payload)
        await self.add(command)
        return command

    async def pending_commands(self, device_id: int, now: datetime.datetime) -> list[DeviceCommand]:
        """Requeue stale sent commands (fail the exhausted ones), then return pending ones in id order."""
        stale = DeviceCommand.device_id == device_id, DeviceCommand.status == "sent"
        cutoff = now - datetime.timedelta(minutes=5)
        await self.async_session.execute(
            sqlalchemy.update(DeviceCommand)
            .where(*stale, DeviceCommand.sent_at < cutoff, DeviceCommand.attempts < _MAX_ATTEMPTS)
            .values(status="pending")
        )
        exhausted = await self.async_session.execute(
            sqlalchemy.update(DeviceCommand)
            .where(*stale, DeviceCommand.sent_at < cutoff, DeviceCommand.attempts >= _MAX_ATTEMPTS)
            .values(status="failed")
            .returning(DeviceCommand.person_id, DeviceCommand.kind)
        )
        for person_id, kind in exhausted.all():
            if person_id is not None:
                await self.set_sync_flag(device_id, person_id, last_error=f"{kind} failed (no response from device)")
        result = await self.async_session.execute(
            sqlalchemy.select(DeviceCommand)
            .where(DeviceCommand.device_id == device_id, DeviceCommand.status == "pending")
            .order_by(DeviceCommand.id)
            .limit(_PENDING_FETCH_LIMIT)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars())

    async def get_command(self, command_id: int, device_id: int) -> DeviceCommand | None:
        result = await self.async_session.execute(
            sqlalchemy.select(DeviceCommand).where(
                DeviceCommand.id == command_id, DeviceCommand.device_id == device_id
            )
        )
        return result.scalar_one_or_none()

    async def set_sync_flag(self, device_id: int, person_id: int, **values: typing.Any) -> None:
        await self.async_session.execute(
            sqlalchemy.update(DevicePersonSync)
            .where(DevicePersonSync.device_id == device_id, DevicePersonSync.person_id == person_id)
            .values(**values)
        )

    # ---- events + presence
    async def insert_event(self, **values: typing.Any) -> int | None:
        """Idempotent: None when the device re-sent an event we already have."""
        stmt = pg_insert(AccessEvent).values(**values).on_conflict_do_nothing(constraint="uq_access_event_dedup")
        return await self.async_session.scalar(stmt.returning(AccessEvent.id))

    async def add_rejected(self, device_id: int, table_name: str, raw: str, error: str) -> None:
        await self.add(AccessEventRejected(device_id=device_id, table_name=table_name, raw=raw, error=error))

    async def list_rejected(self, limit: int) -> list[AccessEventRejected]:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessEventRejected).order_by(AccessEventRejected.id.desc()).limit(limit)
        )
        return list(result.scalars())

    async def upsert_presence(self, person_id: int, state: str, event_id: int, event_time: datetime.datetime) -> None:
        """One atomic statement; a late event (older updated_at) leaves newer state untouched."""
        stmt = pg_insert(AccessPresence).values(
            person_id=person_id, state=state, last_event_id=event_id, updated_at=event_time
        )
        await self.async_session.execute(
            stmt.on_conflict_do_update(
                index_elements=["person_id"],
                set_={
                    "state": stmt.excluded.state,
                    "last_event_id": stmt.excluded.last_event_id,
                    "updated_at": stmt.excluded.updated_at,
                },
                where=AccessPresence.updated_at < stmt.excluded.updated_at,
            )
        )

    async def list_presence(self, state: str | None) -> list[tuple[AccessPresence, AccessPerson]]:
        query = (
            sqlalchemy.select(AccessPresence, AccessPerson)
            .join(AccessPerson, AccessPerson.id == AccessPresence.person_id)
            .order_by(AccessPresence.updated_at.desc())
        )
        if state:
            query = query.where(AccessPresence.state == state)
        return [(p, a) for p, a in (await self.async_session.execute(query)).all()]

    async def list_events(
        self,
        person_id: int | None,
        start: datetime.datetime | None,
        end: datetime.datetime | None,
        direction: str | None,
        limit: int,
        offset: int,
        granted: bool | None = None,
        device_id: int | None = None,
    ) -> list[tuple[AccessEvent, str | None]]:
        """(event, person name) newest first."""
        query = (
            sqlalchemy.select(AccessEvent, AccessPerson.name)
            .outerjoin(AccessPerson, AccessPerson.id == AccessEvent.person_id)
            .order_by(AccessEvent.event_time.desc(), AccessEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
        if granted is not None:
            query = query.where(AccessEvent.granted.is_(granted))
        if device_id is not None:
            query = query.where(AccessEvent.device_id == device_id)
        if person_id is not None:
            query = query.where(AccessEvent.person_id == person_id)
        if start is not None:
            query = query.where(AccessEvent.event_time >= start)
        if end is not None:
            query = query.where(AccessEvent.event_time < end)
        if direction:
            query = query.where(AccessEvent.direction == direction)
        return [(event, name) for event, name in await self.async_session.execute(query)]

    async def granted_events_between(self, start: datetime.datetime, end: datetime.datetime) -> list[AccessEvent]:
        result = await self.async_session.execute(
            sqlalchemy.select(AccessEvent)
            .where(
                AccessEvent.granted.is_(True),
                AccessEvent.person_id.is_not(None),
                AccessEvent.event_time >= start,
                AccessEvent.event_time < end,
            )
            .order_by(AccessEvent.event_time)
        )
        return list(result.scalars())
