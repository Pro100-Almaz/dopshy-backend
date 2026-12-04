import asyncio
import base64
import datetime
import pathlib
import typing

import loguru
from cryptography.fernet import InvalidToken

from src.models.db.access import AccessDevice, AccessPerson, DeviceCommand
from src.repository.crud.access import AccessCRUDRepository
from src.services import photo_crypto, zkteco_protocol as zk

_PARSERS: dict[str, tuple[typing.Callable[[str], zk.ParsedEvent | None], str]] = {
    "rtlog": (zk.parse_rtlog_line, zk.ACCESS_PUSH),
    "ATTLOG": (zk.parse_attlog_line, zk.TA_PUSH),
}


def now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.timezone.utc)


class IClockService:
    """Device-facing PUSH logic. Never logs command payloads (face commands carry base64 photos, built at send time)."""

    def __init__(self, access_repo: AccessCRUDRepository) -> None:
        self.repo = access_repo

    async def handshake(self, device: AccessDevice) -> str:
        if device.protocol == zk.ACCESS_PUSH:
            block = zk.access_config_block(device.registry_code)
        else:
            block = zk.ta_option_block(device.sn, device.attlog_stamp)
        await self.repo.commit()  # persists last_seen_at
        return block

    async def push_config(self, device: AccessDevice) -> str:
        block = zk.access_push_block(device.registry_code) if device.protocol == zk.ACCESS_PUSH else "OK"
        await self.repo.commit()  # persists last_seen_at
        return block

    async def registry(self, device: AccessDevice) -> str:
        if not device.registry_code:
            device.registry_code = zk.new_registry_code()
        await self.repo.commit()
        return f"RegistryCode={device.registry_code}"

    async def ingest(
        self, device: AccessDevice, table: str, body: str, stamp: str | None = None, tablename: str | None = None
    ) -> str:
        """Persist rtlog/ATTLOG lines (other tables are acknowledged only), then commit and answer."""
        if table not in _PARSERS:
            await self.repo.commit()  # persists last_seen_at
            return zk.tabledata_ack(tablename, body) if table == "tabledata" and tablename else "OK"
        parse, protocol = _PARSERS[table]
        count = 0
        people: dict[int, AccessPerson | None] = {}
        for line in body.splitlines():
            try:
                event = parse(line)
            except Exception as exc:
                await self._reject(device, table, line, exc)
                continue
            if event is None:
                continue
            try:
                async with self.repo.savepoint():  # a DB error rolls back this line only, not the batch
                    if event.pin not in people:
                        people[event.pin] = await self.repo.get_person_by_pin(event.pin) if event.pin else None
                    person = people[event.pin]
                    granted = zk.is_granted(protocol, event.event_code)
                    reason = zk.deny_reason(
                        granted,
                        event,
                        person_found=person is not None,
                        person_status=person.status if person else None,
                        subscription_blocked=bool(person and person.subscription_blocked),
                        valid_to=person.valid_to if person else None,
                    )
                    event_id = await self.repo.insert_event(
                        device_id=device.id,
                        person_id=person.id if person else None,
                        pin=event.pin,
                        event_time=event.event_time,
                        direction=device.direction,
                        verify_type=event.verify_type,
                        event_code=event.event_code,
                        granted=granted,
                        deny_reason=reason,
                        raw=event.raw,
                    )
                    # revoked/expired people keep their event but never change presence
                    if event_id is not None and granted and person is not None and person.status == "active":
                        await self.repo.upsert_presence(person.id, device.direction, event_id, event.event_time)
                count += 1
            except Exception as exc:  # one bad line must not fail the batch
                await self._reject(device, table, line, exc)
        if table == "ATTLOG" and stamp:
            device.attlog_stamp = stamp
        await self.repo.commit()
        return f"OK:{count}" if protocol == zk.TA_PUSH else "OK"

    async def _face_payload(self, device: AccessDevice, command: DeviceCommand) -> tuple[str | None, str]:
        """(full face command built from the decrypted photo at send time, error). Payload None on error."""
        person = await self.repo.get_person(command.person_id) if command.person_id is not None else None
        if person is None or not person.face_photo_url:
            return None, "photo file missing"
        try:
            data = await asyncio.to_thread(photo_crypto.read_decrypted, pathlib.Path(person.face_photo_url))
        except photo_crypto.PhotoKeyMissing:
            return None, "photo key not configured"
        except InvalidToken:
            return None, "photo cannot be decrypted (wrong or rotated ACCESS_PHOTO_KEY)"
        except OSError:
            return None, "photo file missing"
        b64 = base64.b64encode(data).decode()
        return zk.face_upsert_command(device.protocol, pin=person.pin, photo_b64=b64)[1], ""

    async def _reject(self, device: AccessDevice, table: str, line: str, exc: Exception) -> None:
        """Dead-letter a bad line in its own savepoint; never raises."""
        loguru.logger.warning(f"iclock {device.sn}: rejected {table} line ({type(exc).__name__}): {line[:200]!r}")
        try:
            async with self.repo.savepoint():
                await self.repo.add_rejected(device.id, table, line[:4000], f"{type(exc).__name__}: {exc}"[:1000])
        except Exception:
            loguru.logger.exception(f"iclock {device.sn}: could not store rejected line")

    async def getrequest(self, device: AccessDevice) -> str:
        pending = await self.repo.pending_commands(device.id, now())
        lines: list[str] = []
        sent: list[int] = []
        for command in zk.pick_batch(pending):
            payload: str | None = command.payload
            if command.kind in zk.FACE_KINDS:
                payload, error = await self._face_payload(device, command)
                if payload is None:
                    await self.repo.fail_command(command.id, device.id, command.person_id, error)
                    continue
            lines.append(f"C:{command.id}:{payload}")
            sent.append(command.id)
        await self.repo.mark_sent(sent, now())
        await self.repo.commit()
        return "\n".join(lines) or "OK"

    async def devicecmd(self, device: AccessDevice, body: str) -> str:
        for command_id, return_code in zk.parse_devicecmd_body(body):
            command = await self.repo.get_command(command_id, device.id)
            if command is None:
                loguru.logger.warning(f"iclock {device.sn}: result for unknown command {command_id}")
                continue
            if command.status == "cancelled":  # superseded/revoked while in flight — don't resurrect
                continue
            command.return_code, command.done_at = return_code, now()
            ok = return_code == 0
            command.status = "done" if ok else "failed"
            if command.person_id is None:
                continue
            if ok and command.kind in ("user_upsert", "face_upsert"):
                flag = "user_synced" if command.kind == "user_upsert" else "face_synced"
                await self.repo.set_sync_flag(device.id, command.person_id, **{flag: True})
            elif not ok:
                error = f"{command.kind} failed (Return={return_code})"
                await self.repo.set_sync_flag(device.id, command.person_id, last_error=error)
        await self.repo.commit()
        return "OK"
