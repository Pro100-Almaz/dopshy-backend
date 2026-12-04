import asyncio
import base64
import binascii
import datetime
import io
import pathlib
import secrets

import fastapi
import loguru
import sqlalchemy.exc
from PIL import Image, ImageOps, UnidentifiedImageError

from src.config.manager import settings
from src.models.db.access import AccessDevice, AccessPerson
from src.models.schemas.access import (
    AbsenteeOut,
    DailyEntryOut,
    DailyOut,
    DeviceIn,
    DeviceOut,
    DeviceUpdate,
    EventOut,
    PersonIn,
    PersonOut,
    PersonUpdate,
    PresenceOut,
    RejectedEventOut,
    SyncOut,
)
from src.repository.crud.access import AccessCRUDRepository, PinRangeExhausted
from src.repository.database import async_db
from src.services import access_subscription, photo_crypto, zkteco_protocol as zk
from src.services.academy import AcademyService

PHOTO_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "access_photos"  # not under /media: biometric
MAX_PHOTO_BYTES = 200 * 1024  # verify against protocol doc
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # decoded upload cap; the stored photo is resized below MAX_PHOTO_BYTES
MAX_PIXELS = 16_000_000  # ~48 MB decoded RGB; caps memory per upload
MAX_SIDE = 640
JPEG_QUALITIES = (85, 75, 65, 55, 45, 35)
ONLINE_WINDOW = datetime.timedelta(minutes=2)
_MAINTENANCE_INTERVAL_SECONDS = 120  # subscription changes must reach the terminals within 5 min
_RECONCILE_HOUR = 3  # Asia/Almaty
_PIN_ATTEMPTS = 3
_EXPIRE_LOCK_KEY = 0x5A4B0001  # advisory-lock keys: one per background job, fixed forever
_RECONCILE_LOCK_KEY = 0x5A4B0002
_SUBSCRIPTION_LOCK_KEY = 0x5A4B0003
_CARD_MIN, _CARD_MAX = 1_000_000_000, 4_294_967_295  # 32-bit card number; verify against protocol doc


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.timezone.utc)


def _bad_request(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=fastapi.status.HTTP_400_BAD_REQUEST, detail=detail)


def _not_found(what: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=fastapi.status.HTTP_404_NOT_FOUND, detail=f"{what} not found.")


def _conflict(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=fastapi.status.HTTP_409_CONFLICT, detail=detail)


def decode_photo(photo_base64: str) -> bytes:
    """Base64 -> raw bytes, capped at MAX_UPLOAD_BYTES decoded."""
    if len(photo_base64) > MAX_UPLOAD_BYTES * 4 // 3 + 8:
        raise _bad_request("Photo is too large.")
    try:
        data = base64.b64decode(photo_base64, validate=True)
    except (binascii.Error, ValueError):
        raise _bad_request("photo_base64 is not valid base64.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise _bad_request("Photo is too large.")
    return data


def process_photo(data: bytes) -> bytes:
    """Any image -> upright RGB JPEG, longest side <= 640px, <= 200 KB (quality lowered stepwise). Blocking."""
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as source:
            if source.width * source.height > MAX_PIXELS:
                raise _bad_request("Image dimensions are too large.")
            image = ImageOps.exif_transpose(source).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise _bad_request("File is not a valid image.")
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    for quality in JPEG_QUALITIES:
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=quality)
        if out.tell() <= MAX_PHOTO_BYTES:
            return out.getvalue()
    raise _bad_request(f"Could not compress the photo below {MAX_PHOTO_BYTES // 1024} KB.")


class AccessService:
    def __init__(self, access_repo: AccessCRUDRepository) -> None:
        self.repo = access_repo

    # ---- devices
    async def _device_out(self, device: AccessDevice, counts: dict[tuple[int, str], int]) -> DeviceOut:
        out = DeviceOut.model_validate(device)
        out.online = device.last_seen_at is not None and _now() - device.last_seen_at < ONLINE_WINDOW
        out.pending_commands = counts.get((device.id, "pending"), 0)
        out.failed_commands = counts.get((device.id, "failed"), 0)
        return out

    async def list_devices(self) -> list[DeviceOut]:
        counts = await self.repo.command_counts()
        return [await self._device_out(d, counts) for d in await self.repo.list_devices()]

    async def create_device(self, payload: DeviceIn) -> DeviceOut:
        if await self.repo.get_device_by_sn(payload.sn):
            raise _conflict("A device with this SN already exists.")
        device = AccessDevice(**payload.model_dump())
        await self.repo.add(device)
        await self._resync_device(device)  # new device: push everyone already known
        await self.repo.commit()
        return await self._device_out(device, {})

    async def update_device(self, device_id: int, payload: DeviceUpdate) -> DeviceOut:
        device = await self.repo.get_device(device_id)
        if device is None:
            raise _not_found("Device")
        was_active = device.is_active
        for key, value in payload.model_dump(exclude_unset=True, exclude_none=True).items():
            setattr(device, key, value)
        if device.is_active and not was_active:
            await self._resync_device(device)
        await self.repo.commit()
        return await self.get_device_out(device_id)

    async def get_device_out(self, device_id: int) -> DeviceOut:
        counts = await self.repo.command_counts()
        device = await self.repo.get_device(device_id)
        if device is None:
            raise _not_found("Device")
        return await self._device_out(device, counts)

    async def deactivate_device(self, device_id: int) -> None:
        device = await self.repo.get_device(device_id)
        if device is None:
            raise _not_found("Device")
        device.is_active = False  # events reference the device, so it is deactivated, never dropped
        await self.repo.commit()

    # ---- fan-out
    async def _enqueue_upsert(
        self, person: AccessPerson, devices: list[AccessDevice], include_face: bool = True
    ) -> None:
        """user -> userauthorize (access_push only) -> face, on each device.

        The queued face command carries no photo (Content is empty); it is filled from the file at send time.
        ``include_face=False`` re-sends the user part only and leaves face_synced as it was.
        """
        has_photo = bool(person.face_photo_url)
        photo_present = has_photo and pathlib.Path(person.face_photo_url or "").exists()
        blocked = person.subscription_blocked
        for device in devices:
            if blocked and device.protocol == zk.TA_PUSH:
                # T&A users have no validity window: remove them; unblocking re-sends user + face.
                for kind, payload in zk.delete_commands(device.protocol, pin=person.pin):
                    await self.repo.enqueue(device.id, person.id, kind, payload)
                await self.repo.reset_sync(device.id, person.id, face_synced=True)
                await self.repo.set_sync_flag(device.id, person.id, user_synced=True)  # nothing left to sync
                continue
            await self.repo.reset_sync(device.id, person.id, face_synced=(not has_photo) if include_face else None)
            commands = zk.user_upsert_commands(
                device.protocol,
                pin=person.pin,
                name=person.name,
                card_no=person.card_no,
                valid_from=None if blocked else person.valid_from,
                valid_to=zk.BLOCKED_VALID_TO if blocked else person.valid_to,
            )
            if include_face and photo_present:
                commands.append(zk.face_upsert_command(device.protocol, pin=person.pin, photo_b64=""))
            for kind, payload in commands:
                await self.repo.enqueue(device.id, person.id, kind, payload)
            if include_face and has_photo and not photo_present:
                await self.repo.set_sync_flag(device.id, person.id, last_error="photo file missing")

    async def _enqueue_delete(self, person: AccessPerson, devices: list[AccessDevice]) -> None:
        for device in devices:
            for kind, payload in zk.delete_commands(device.protocol, pin=person.pin):
                await self.repo.enqueue(device.id, person.id, kind, payload)

    async def _resync_device(self, device: AccessDevice) -> None:
        for person in await self.repo.active_persons():
            await self._enqueue_upsert(person, [device])
        for person in await self.repo.removed_persons():  # removed while the device was inactive
            await self._enqueue_delete(person, [device])

    # ---- persons
    async def _person_out(self, person: AccessPerson) -> PersonOut:
        out = PersonOut.model_validate(person)
        out.has_photo = bool(person.face_photo_url)
        out.sync = [SyncOut.model_validate(s) for s in await self.repo.list_sync(person.id)]
        return out

    async def _get_person(self, person_id: int) -> AccessPerson:
        person = await self.repo.get_person(person_id)
        if person is None:
            raise _not_found("Person")
        return person

    async def get_person(self, person_id: int) -> PersonOut:
        return await self._person_out(await self._get_person(person_id))

    async def list_persons(
        self, person_type: str | None, status: str | None, limit: int, offset: int
    ) -> list[PersonOut]:
        return [await self._person_out(p) for p in await self.repo.list_persons(person_type, status, limit, offset)]

    async def create_person(self, payload: PersonIn) -> PersonOut:
        guest = payload.person_type == "guest"
        explicit_pin = payload.pin if (payload.pin and not guest) else None
        if explicit_pin and await self.repo.pin_exists(explicit_pin):
            raise _conflict("PIN already in use.")
        values = payload.model_dump(exclude={"pin", "ref_phone", "ref_name"})
        values["subscription_blocked"] = False
        if payload.ref_phone:
            ref_phone, ref_name_key = access_subscription.ref_key(payload.ref_phone, payload.ref_name or payload.name)
            if await self.repo.ref_exists(ref_phone, ref_name_key):
                raise _conflict("A person is already linked to this phone and child name.")
            # blocked until the next subscription sync confirms an active subscription
            values.update(ref_phone=ref_phone, ref_name_key=ref_name_key, subscription_blocked=True)
        for _ in range(_PIN_ATTEMPTS):
            try:
                pin = explicit_pin or await self.repo.next_pin(guest=guest)
            except PinRangeExhausted as exc:
                raise _conflict(str(exc))
            card_no = None
            if guest:  # QR content == card number; random so it cannot be guessed
                while card_no is None or await self.repo.card_exists(card_no):
                    card_no = secrets.randbelow(_CARD_MAX - _CARD_MIN + 1) + _CARD_MIN
            person = AccessPerson(pin=pin, card_no=card_no, **values)
            try:
                async with self.repo.savepoint():
                    await self.repo.add(person)
            except sqlalchemy.exc.IntegrityError:  # concurrent request took the PIN (or card number, or link)
                if explicit_pin:
                    raise _conflict("PIN already in use.")
                if payload.ref_phone and await self.repo.ref_exists(values["ref_phone"], values["ref_name_key"]):
                    raise _conflict("A person is already linked to this phone and child name.")
                continue
            await self._enqueue_upsert(person, await self.repo.list_devices(active_only=True))
            await self.repo.commit()
            return await self._person_out(person)
        raise _conflict("Could not allocate a PIN, try again.")

    async def update_person(self, person_id: int, payload: PersonUpdate) -> PersonOut:
        person = await self._get_person(person_id)
        if person.status == "revoked":
            raise _conflict("Person is revoked.")
        for key, value in payload.model_dump(exclude_unset=True, exclude_none=True).items():
            setattr(person, key, value)
        if person.status == "expired" and (person.valid_to is None or person.valid_to > _now()):
            person.status = "active"
        if person.status == "active":  # metadata only: the face is re-sent by set_photo
            await self._enqueue_upsert(person, await self.repo.list_devices(active_only=True), include_face=False)
        await self.repo.commit()
        return await self._person_out(person)

    async def set_photo(self, person_id: int, photo_base64: str) -> PersonOut:
        try:
            photo_crypto.require_key()
        except photo_crypto.PhotoKeyMissing:
            raise fastapi.HTTPException(
                status_code=fastapi.status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Photo storage is not configured: set ACCESS_PHOTO_KEY.",
            )
        person = await self._get_person(person_id)
        if person.status != "active":
            raise _conflict("Person is not active.")
        if person.consent_at is None:
            raise _bad_request("Biometric consent (consent_at) is required before uploading a photo.")
        jpeg = await asyncio.to_thread(lambda: process_photo(decode_photo(photo_base64)))
        PHOTO_DIR.mkdir(exist_ok=True)
        path = PHOTO_DIR / f"{person.pin}.jpg.enc"
        await asyncio.to_thread(photo_crypto.write_encrypted, path, jpeg)
        person.face_photo_url = str(path)
        await self.repo.cancel_pending_faces(person.id)  # superseded by the new upload
        await self._enqueue_upsert(person, await self.repo.list_devices(active_only=True))
        await self.repo.commit()
        return await self._person_out(person)

    async def _remove(self, person: AccessPerson, status: str) -> pathlib.Path | None:
        """Mark removed, queue deletes, cancel unsent face uploads. Returns the photo to unlink AFTER the commit."""
        person.status = status
        await self.repo.cancel_pending_faces(person.id)
        await self._enqueue_delete(person, await self.repo.list_devices(active_only=True))
        photo = pathlib.Path(person.face_photo_url) if person.face_photo_url else None
        person.face_photo_url = None
        return photo

    async def revoke_person(self, person_id: int) -> None:
        person = await self._get_person(person_id)
        if person.status != "revoked":
            photo = await self._remove(person, "revoked")
            await self.repo.commit()
            if photo:
                photo.unlink(missing_ok=True)

    # ---- background jobs
    async def expire_persons(self) -> int:
        """Expired validity -> status expired + delete from all devices (the device also enforces EndTime)."""
        if not await self.repo.try_advisory_xact_lock(_EXPIRE_LOCK_KEY):
            loguru.logger.info("Access expiry skipped: another worker holds the lock.")
            return 0
        expired = await self.repo.expired_persons(_now())
        photos = [await self._remove(person, "expired") for person in expired]
        await self.repo.commit()
        for photo in photos:
            if photo:
                photo.unlink(missing_ok=True)
        return len(expired)

    async def reconcile(self) -> int:
        """Re-enqueue every (device, person) that is not fully synced and has nothing in flight.

        A face the device refused (Return < 0) is not retried until a new photo is uploaded; only the user part is.
        """
        if not await self.repo.try_advisory_xact_lock(_RECONCILE_LOCK_KEY):
            loguru.logger.info("Access reconcile skipped: another worker holds the lock.")
            return 0
        count = 0
        for device_id, person_id in await self.repo.unsynced_pairs():
            device, person = await self.repo.get_device(device_id), await self.repo.get_person(person_id)
            if not (device and person):
                continue
            rejected = await self.repo.face_rejected(device_id, person_id)
            await self._enqueue_upsert(person, [device], include_face=not rejected)
            if rejected:
                await self.repo.set_sync_flag(
                    device_id, person_id, last_error="face rejected by device; upload a new photo"
                )
            count += 1
        await self.repo.commit()
        return count

    async def apply_subscriptions(self, subscribed: set[access_subscription.RefKey]) -> int:
        """Block/unblock linked persons to match the bot; fan out only the ones that changed. Returns that count."""
        if not await self.repo.try_advisory_xact_lock(_SUBSCRIPTION_LOCK_KEY):
            loguru.logger.info("Access subscription sync skipped: another worker holds the lock.")
            return 0
        persons = await self.repo.linked_active_persons()
        if not subscribed and any(not p.subscription_blocked for p in persons):
            loguru.logger.warning("Access: bot reports no active subscriptions at all; not blocking anyone.")
            return 0
        devices = await self.repo.list_devices(active_only=True)
        changed = 0
        for person in persons:
            blocked = (person.ref_phone, person.ref_name_key) not in subscribed
            if blocked == person.subscription_blocked:
                continue
            person.subscription_blocked = blocked
            for device in devices:  # T&A deleted the face on block, so unblocking must send it again
                await self._enqueue_upsert(person, [device], include_face=not blocked and device.protocol == zk.TA_PUSH)
            changed += 1
        await self.repo.commit()
        return changed

    async def sync_subscriptions(self, academy: AcademyService) -> int:
        if not settings.BOT_URL or not await self.repo.linked_active_persons():
            return 0  # nothing to follow: skip the bot round-trip
        subscribed = await access_subscription.fetch_subscribed_keys(academy)
        if subscribed is None:
            return 0
        return await self.apply_subscriptions(subscribed)

    # ---- reports
    async def presence(self, state: str | None) -> list[PresenceOut]:
        return [
            PresenceOut(
                person_id=person.id,
                pin=person.pin,
                name=person.name,
                person_type=person.person_type,
                state=presence.state,
                updated_at=presence.updated_at,
            )
            for presence, person in await self.repo.list_presence(state)
        ]

    async def events(
        self,
        person_id: int | None,
        start: datetime.datetime | None,
        end: datetime.datetime | None,
        direction: str | None,
        limit: int,
        offset: int,
        granted: bool | None = None,
        device_id: int | None = None,
    ) -> list[EventOut]:
        rows = await self.repo.list_events(person_id, start, end, direction, limit, offset, granted, device_id)
        out = []
        for event, name in rows:
            item = EventOut.model_validate(event)
            item.person_name = name
            out.append(item)
        return out

    async def rejected_events(self, limit: int) -> list[RejectedEventOut]:
        return [RejectedEventOut.model_validate(r) for r in await self.repo.list_rejected(limit)]

    async def daily(self, day: datetime.date) -> DailyOut:
        start = datetime.datetime.combine(day, datetime.time.min, tzinfo=zk.DEVICE_TZ)
        events = await self.repo.granted_events_between(start, start + datetime.timedelta(days=1))
        people = {p.id: p for p in await self.repo.active_persons()}
        seen: dict[int, DailyEntryOut] = {}
        for event in events:  # ordered by event_time
            person = people.get(event.person_id) if event.person_id is not None else None
            if person is None:
                continue
            entry = seen.setdefault(
                person.id,
                DailyEntryOut(
                    person_id=person.id, pin=person.pin, name=person.name, first_in=None, last_out=None, inside=False
                ),
            )
            if event.direction == "IN":
                entry.first_in = entry.first_in or event.event_time
            else:
                entry.last_out = event.event_time
            entry.inside = event.direction == "IN"
        absentees = [
            AbsenteeOut(person_id=p.id, pin=p.pin, name=p.name)
            for p in people.values()
            if p.person_type == "student" and p.id not in seen
        ]
        return DailyOut(date=day, attendance=list(seen.values()), absentees=absentees)


async def run_subscription_sync_now() -> None:
    """Background task after a subscription is changed through our API: no wait for the next 2-min tick."""
    try:
        async with async_db.async_sessionmaker() as session:
            changed = await AccessService(AccessCRUDRepository(session)).sync_subscriptions(AcademyService())
            if changed:
                loguru.logger.info(f"Access: subscription changed for {changed} person(s).")
    except Exception:
        loguru.logger.exception("Access subscription sync failed.")


async def run_access_maintenance_loop() -> None:
    """Every 2 min: expire persons past valid_to and follow bot subscriptions. 03:00 Almaty: reconcile devices."""
    last_reconcile: datetime.date | None = None
    while True:
        try:
            async with async_db.async_sessionmaker() as session:
                service = AccessService(AccessCRUDRepository(session))
                expired = await service.expire_persons()
                if expired:
                    loguru.logger.info(f"Access: {expired} person(s) expired.")
                changed = await service.sync_subscriptions(AcademyService())
                if changed:
                    loguru.logger.info(f"Access: subscription changed for {changed} person(s).")
                local = datetime.datetime.now(tz=zk.DEVICE_TZ)
                if local.hour == _RECONCILE_HOUR and last_reconcile != local.date():
                    last_reconcile = local.date()
                    loguru.logger.info(f"Access: reconciliation re-enqueued {await service.reconcile()} pair(s).")
        except asyncio.CancelledError:
            raise
        except Exception:
            loguru.logger.exception("Access maintenance failed.")
        await asyncio.sleep(_MAINTENANCE_INTERVAL_SECONDS)
