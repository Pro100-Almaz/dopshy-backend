import base64
import datetime
import pathlib
import re
import types

import fastapi
import httpx
import loguru
import pytest
import sqlalchemy
from cryptography.fernet import Fernet
from PIL import Image
from sqlalchemy.dialects import postgresql

from src.api.dependencies.auth import get_current_user
from src.api.dependencies.service import get_access_service
from src.api.routes import iclock as iclock_routes
from src.api.routes.access import router as access_router
from src.api.routes.iclock import router as iclock_router
from src.main import initialize_backend_application
from src.models.db.access import (
    AccessDevice,
    AccessEvent,
    AccessPerson,
    AccessPresence,
    DeviceCommand,
    DevicePersonSync,
)
from src.models.enums.role import Role
from src.models.schemas.access import DeviceIn, DeviceUpdate, PersonIn, PersonUpdate
from src.repository.base import Base  # noqa: F401  (registers every model on the metadata)
from src.repository.crud.access import AccessCRUDRepository
from src.repository.table import Base as TableBase
from src.services import access as access_service_module, photo_crypto, zkteco_protocol as zk
from src.services.access import AccessService
from src.services.iclock import IClockService

UTC = datetime.timezone.utc
real_process_photo = access_service_module.process_photo
JPEG = b"\xff\xd8\xff" + b"0" * 32
B64_MARKER = base64.b64encode(JPEG).decode()


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(tz=UTC)


# ---------------------------------------------------------------- fakes
class FakeRepo:
    """In-memory stand-in for AccessCRUDRepository, covering both services."""

    def __init__(self) -> None:
        self.devices: list[AccessDevice] = []
        self.persons: list[AccessPerson] = []
        self.commands: list[DeviceCommand] = []
        self.events: dict[tuple, int] = {}
        self.event_rows: list[dict] = []
        self.presence: dict[int, AccessPresence] = {}
        self.sync_flags: list[tuple] = []
        self.resets: list[tuple] = []
        self.commits = 0
        self.log: list[str] = []
        self.next_pin_calls: list[bool] = []
        self.unsynced: list[tuple[int, int]] = []
        self.rollbacks = 0
        self.lock_free = True
        self.lock_keys: list[int] = []
        self.rejected_rows: list[tuple] = []
        self.rejected: set[tuple[int, int]] = set()

    # generic
    async def add(self, obj):
        if isinstance(obj, AccessPresence):
            self.presence[obj.person_id] = obj
        elif isinstance(obj, AccessDevice):
            obj.id = obj.id or len(self.devices) + 1
            obj.is_active = True if obj.is_active is None else obj.is_active
            self.devices.append(obj)
        elif isinstance(obj, AccessPerson):
            obj.id = obj.id or len(self.persons) + 1
            obj.status = obj.status or "active"
            self.persons.append(obj)

    async def commit(self):
        self.commits += 1
        self.log.append("commit")

    # devices
    async def get_device(self, device_id):
        return next((d for d in self.devices if d.id == device_id), None)

    async def get_device_by_sn(self, sn):
        return next((d for d in self.devices if d.sn == sn), None)

    async def list_devices(self, active_only=False):
        return [d for d in self.devices if d.is_active or not active_only]

    async def command_counts(self):
        return {}

    # persons
    async def get_person(self, person_id):
        return next((p for p in self.persons if p.id == person_id), None)

    async def get_person_by_pin(self, pin):
        return next((p for p in self.persons if p.pin == pin), None)

    async def pin_exists(self, pin):
        return await self.get_person_by_pin(pin) is not None

    async def card_exists(self, card_no):
        return any(p.card_no == card_no for p in self.persons)

    async def ref_exists(self, ref_phone, ref_name_key):
        return any((p.ref_phone, p.ref_name_key) == (ref_phone, ref_name_key) for p in self.persons)

    async def linked_active_persons(self):
        return [p for p in self.persons if p.status == "active" and p.ref_phone]

    async def next_pin(self, guest):
        self.next_pin_calls.append(guest)
        return 900_000_001 if guest else 1

    async def removed_persons(self):
        return [p for p in self.persons if p.status in ("revoked", "expired")]

    def savepoint(self):
        repo = self

        class _Savepoint:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                if exc_type:
                    repo.rollbacks += 1
                return False

        return _Savepoint()

    async def active_persons(self):
        return [p for p in self.persons if p.status == "active"]

    async def expired_persons(self, now):
        return [p for p in self.persons if p.status == "active" and p.valid_to and p.valid_to < now]

    async def list_sync(self, person_id):
        return []

    async def unsynced_pairs(self):
        return self.unsynced

    # commands
    async def reset_sync(self, device_id, person_id, face_synced):
        self.resets.append((device_id, person_id, face_synced))

    async def enqueue(self, device_id, person_id, kind, payload):
        cmd = DeviceCommand(
            id=len(self.commands) + 1, device_id=device_id, person_id=person_id, kind=kind, payload=payload
        )
        cmd.status, cmd.attempts = "pending", 0
        self.commands.append(cmd)
        return cmd

    async def pending_commands(self, device_id, now):
        return [c for c in self.commands if c.device_id == device_id and c.status == "pending"]

    async def get_command(self, command_id, device_id):
        return next((c for c in self.commands if c.id == command_id and c.device_id == device_id), None)

    async def set_sync_flag(self, device_id, person_id, **values):
        self.sync_flags.append((device_id, person_id, values))

    # events
    async def insert_event(self, **v):
        key = (v["device_id"], v["pin"], v["event_time"], v["event_code"])
        if key in self.events:
            return None
        self.events[key] = len(self.events) + 1
        self.event_rows.append(v)
        return self.events[key]

    async def get_presence(self, person_id):
        return self.presence.get(person_id)

    async def try_advisory_xact_lock(self, key):
        self.lock_keys.append(key)
        return self.lock_free

    async def add_rejected(self, device_id, table_name, raw, error):
        self.rejected_rows.append((device_id, table_name, raw, error))

    async def upsert_presence(self, person_id, state, event_id, event_time):
        current = self.presence.get(person_id)
        if current is None:
            self.presence[person_id] = AccessPresence(
                person_id=person_id, state=state, last_event_id=event_id, updated_at=event_time
            )
        elif current.updated_at < event_time:
            current.state, current.last_event_id, current.updated_at = state, event_id, event_time

    async def mark_sent(self, command_ids, sent_at):
        for c in self.commands:
            if c.id in command_ids:
                c.status, c.sent_at, c.attempts = "sent", sent_at, c.attempts + 1

    async def fail_command(self, command_id, device_id, person_id, error):
        next(c for c in self.commands if c.id == command_id).status = "failed"
        self.sync_flags.append((device_id, person_id, {"last_error": error}))

    async def cancel_pending_faces(self, person_id):
        for c in self.commands:
            if c.person_id == person_id and c.kind == "face_upsert" and c.status in ("pending", "sent"):
                c.status = "cancelled"

    async def face_rejected(self, device_id, person_id):
        return (device_id, person_id) in self.rejected


def make_device(id=1, sn="SN1", direction="IN", protocol=zk.ACCESS_PUSH, active=True) -> AccessDevice:
    return AccessDevice(id=id, sn=sn, name=sn, direction=direction, protocol=protocol, is_active=active)


def make_person(id=1, pin=100245, status="active", **kw) -> AccessPerson:
    kw.setdefault("subscription_blocked", False)  # server default in the DB
    return AccessPerson(id=id, pin=pin, name="Ali", person_type="student", status=status, **kw)


def kinds(repo: FakeRepo, device_id: int) -> list[str]:
    return [c.kind for c in repo.commands if c.device_id == device_id]


@pytest.fixture
def repo() -> FakeRepo:
    return FakeRepo()


@pytest.fixture
def access(repo: FakeRepo) -> AccessService:
    return AccessService(repo)  # type: ignore[arg-type]


@pytest.fixture
def iclock(repo: FakeRepo) -> IClockService:
    return IClockService(repo)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def photo_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(photo_crypto.settings, "ACCESS_PHOTO_KEY", key)
    return key


@pytest.fixture(autouse=True)
def stub_process_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests use fake JPEG bytes; the real Pillow pipeline is tested via real_process_photo."""
    monkeypatch.setattr(access_service_module, "process_photo", lambda data: data)


@pytest.fixture
def photo_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(access_service_module, "PHOTO_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink = loguru.logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    loguru.logger.remove(sink)


# ---------------------------------------------------------------- 1. ingestion
def rtlog(time="08:14:03", pin=100245, event=0, inout=0) -> str:
    return (
        f"time=2026-12-01 {time}\tpin={pin}\tcardno=0\teventaddr=1\tevent={event}\tinoutstatus={inout}"
        "\tverifytype=15\tindex=1"
    )


async def test_ingest_skips_bad_line_and_stores_the_rest(repo, iclock):
    repo.persons.append(make_person())
    body = "\n".join([rtlog("08:00:00"), "time=garbage\tpin=x", rtlog("08:01:00")])
    assert await iclock.ingest(make_device(), "rtlog", body) == "OK"
    assert len(repo.event_rows) == 2


async def test_ingest_does_not_double_count_duplicate_event(repo, iclock):
    repo.persons.append(make_person())
    ack = await iclock.ingest(
        make_device(protocol=zk.TA_PUSH), "ATTLOG", "\n".join(["100245\t2026-12-01 08:00:00\t0\t15"] * 2)
    )
    assert len(repo.event_rows) == 1
    assert ack == "OK:2"  # T&A ack = records received; the duplicate is acknowledged but stored once


async def test_ingest_stores_denied_event_with_granted_false(repo, iclock):
    repo.persons.append(make_person())
    await iclock.ingest(make_device(), "rtlog", rtlog(event=27))
    assert repo.event_rows[0]["granted"] is False


async def test_ingest_denied_event_does_not_change_presence(repo, iclock):
    repo.persons.append(make_person())
    await iclock.ingest(make_device(), "rtlog", rtlog(event=27))
    assert repo.presence == {}


async def test_ingest_granted_event_stored_with_granted_true(repo, iclock):
    await iclock.ingest(make_device(), "rtlog", rtlog(event=0))
    assert repo.event_rows[0]["granted"] is True


async def test_direction_comes_from_device_not_inoutstatus(repo, iclock):
    repo.persons.append(make_person())
    await iclock.ingest(make_device(direction="OUT"), "rtlog", rtlog(inout=0))
    assert repo.event_rows[0]["direction"] == "OUT"
    assert repo.presence[1].state == "OUT"


async def test_older_offline_event_does_not_overwrite_presence(repo, iclock):
    repo.persons.append(make_person())
    await iclock.ingest(make_device(direction="IN"), "rtlog", rtlog("09:00:00"))
    await iclock.ingest(make_device(direction="OUT"), "rtlog", rtlog("08:00:00"))
    assert repo.presence[1].state == "IN"


async def test_newer_event_overwrites_presence(repo, iclock):
    repo.persons.append(make_person())
    await iclock.ingest(make_device(direction="IN"), "rtlog", rtlog("08:00:00"))
    await iclock.ingest(make_device(direction="OUT"), "rtlog", rtlog("09:00:00"))
    assert repo.presence[1].state == "OUT"


async def test_access_push_ack_is_plain_ok(repo, iclock):
    assert await iclock.ingest(make_device(protocol=zk.ACCESS_PUSH), "rtlog", rtlog()) == "OK"


async def test_ta_push_ack_is_ok_with_count(repo, iclock):
    body = "100245\t2026-12-01 08:00:00\t0\t15\n100245\t2026-12-01 09:00:00\t0\t15"
    assert await iclock.ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", body) == "OK:2"


async def test_ta_push_ack_counts_only_good_lines(repo, iclock):
    body = "100245\t2026-12-01 08:00:00\t0\t15\nbad"
    assert await iclock.ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", body) == "OK:1"


async def test_ingest_commits_before_returning_ack(repo, iclock):
    await iclock.ingest(make_device(), "rtlog", rtlog())
    assert repo.log == ["commit"] and repo.commits == 1


async def test_ingest_unknown_table_acknowledged_without_storing(repo, iclock):
    assert await iclock.ingest(make_device(), "OPERLOG", "whatever") == "OK"
    assert repo.event_rows == []


async def test_ingest_unknown_pin_is_stored_with_null_person(repo, iclock):
    await iclock.ingest(make_device(), "rtlog", rtlog(pin=999))
    assert repo.event_rows[0]["person_id"] is None


async def test_ta_ingest_records_attlog_stamp(repo, iclock):
    device = make_device(protocol=zk.TA_PUSH)
    await iclock.ingest(device, "ATTLOG", "100245\t2026-12-01 08:00:00\t0\t15", stamp="77")
    assert device.attlog_stamp == "77"


# ---------------------------------------------------------------- 2. getrequest
async def test_getrequest_returns_ok_when_queue_empty(repo, iclock):
    assert await iclock.getrequest(make_device()) == "OK"


async def test_getrequest_payload_format(repo, iclock):
    await repo.enqueue(1, 1, "user_upsert", "DATA UPDATE user Pin=1")
    assert await iclock.getrequest(make_device()) == "C:1:DATA UPDATE user Pin=1"


async def test_getrequest_sends_at_most_ten_commands(repo, iclock):
    for _ in range(15):
        await repo.enqueue(1, 1, "user_upsert", "x")
    out = await iclock.getrequest(make_device())
    assert len(out.splitlines()) == 10


async def test_getrequest_sends_at_most_two_face_commands(repo, iclock, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "p.jpg")))
    for _ in range(4):
        await repo.enqueue(1, 1, "face_upsert", "x")
    assert len((await iclock.getrequest(make_device())).splitlines()) == 2


async def test_getrequest_marks_sent_and_counts_attempt(repo, iclock):
    cmd = await repo.enqueue(1, 1, "user_upsert", "x")
    await iclock.getrequest(make_device())
    assert (cmd.status, cmd.attempts, cmd.sent_at is not None) == ("sent", 1, True)


async def test_getrequest_commits_after_marking_sent(repo, iclock):
    await repo.enqueue(1, 1, "user_upsert", "x")
    await iclock.getrequest(make_device())
    assert repo.commits == 1


async def test_getrequest_leaves_unsent_commands_pending(repo, iclock):
    for _ in range(12):
        await repo.enqueue(1, 1, "user_upsert", "x")
    await iclock.getrequest(make_device())
    assert [c.status for c in repo.commands].count("pending") == 2


def _compiled_updates(now: datetime.datetime):
    """Run the real pending_commands against a recording session and return the compiled UPDATEs."""
    statements: list[str] = []

    class Result:
        def scalars(self):
            return []

        def all(self):
            return []

    class Session:
        async def execute(self, stmt):
            statements.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
            return Result()

    return statements, Session(), now


async def test_requeue_updates_use_five_minute_cutoff_and_attempt_cap():
    statements, session, now = _compiled_updates(datetime.datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    await AccessCRUDRepository(session).pending_commands(7, now)  # type: ignore[arg-type]
    requeue, fail = statements[0], statements[1]
    assert "SET status='pending'" in requeue and "attempts < 5" in requeue
    assert "2026-12-01 11:55:00" in requeue  # now - 5 min
    assert "SET status='failed'" in fail and "attempts >= 5" in fail


async def test_pending_select_is_ordered_by_id_and_filtered_to_pending():
    statements, session, now = _compiled_updates(utc_now())
    await AccessCRUDRepository(session).pending_commands(7, now)  # type: ignore[arg-type]
    select = statements[2]
    assert "status = 'pending'" in select and "ORDER BY device_command.id" in select


# ---------------------------------------------------------------- 3. devicecmd
async def _queued(repo, kind="user_upsert", person_id=1):
    repo.persons.append(make_person(id=person_id))
    return await repo.enqueue(1, person_id, kind, "x")


async def test_devicecmd_return_zero_marks_done(repo, iclock):
    cmd = await _queued(repo)
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=0&CMD=DATA UPDATE")
    assert (cmd.status, cmd.return_code, cmd.done_at is not None) == ("done", 0, True)


async def test_devicecmd_user_upsert_success_sets_user_synced(repo, iclock):
    cmd = await _queued(repo)
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=0")
    assert repo.sync_flags == [(1, 1, {"user_synced": True})]


async def test_devicecmd_face_upsert_success_sets_face_synced(repo, iclock):
    cmd = await _queued(repo, kind="face_upsert")
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=0")
    assert repo.sync_flags == [(1, 1, {"face_synced": True})]


async def test_devicecmd_negative_return_marks_failed_and_stores_code(repo, iclock):
    cmd = await _queued(repo)
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=-1002")
    assert (cmd.status, cmd.return_code) == ("failed", -1002)


async def test_devicecmd_failure_stores_last_error_without_setting_synced(repo, iclock):
    cmd = await _queued(repo)
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=-1002")
    ((_, _, values),) = repo.sync_flags
    assert "-1002" in values["last_error"] and "user_synced" not in values


async def test_devicecmd_multiline_body_updates_each_command(repo, iclock):
    a, b = await _queued(repo), await repo.enqueue(1, 1, "face_upsert", "x")
    await iclock.devicecmd(make_device(), f"ID={a.id}&Return=0\nID={b.id}&Return=-5\n\ngarbage\n")
    assert (a.status, b.status) == ("done", "failed")


async def test_devicecmd_unknown_command_id_is_ignored(repo, iclock):
    assert await iclock.devicecmd(make_device(), "ID=999&Return=0") == "OK"


async def test_devicecmd_cannot_touch_another_devices_command(repo, iclock):
    cmd = await _queued(repo)
    await iclock.devicecmd(make_device(id=2, sn="SN2"), f"ID={cmd.id}&Return=0")
    assert cmd.status == "pending"


async def test_devicecmd_commits_and_answers_ok(repo, iclock):
    assert await iclock.devicecmd(make_device(), "ID=1&Return=0") == "OK"
    assert repo.commits == 1


async def test_devicecmd_delete_success_does_not_flip_synced_flags(repo, iclock):
    cmd = await _queued(repo, kind="user_delete")
    await iclock.devicecmd(make_device(), f"ID={cmd.id}&Return=0")
    assert repo.sync_flags == []


# ---------------------------------------------------------------- 4. fan-out and ordering
async def test_create_person_enqueues_on_every_active_device(repo, access):
    repo.devices += [make_device(1), make_device(2, "SN2", protocol=zk.TA_PUSH), make_device(3, "SN3", active=False)]
    await access.create_person(PersonIn(person_type="student", name="Ali", pin=5))
    assert kinds(repo, 1) and kinds(repo, 2) and not kinds(repo, 3)


async def test_create_person_orders_user_then_authorize_then_face_on_access_push(repo, access, photo_dir):
    repo.devices.append(make_device(1))
    person = make_person(face_photo_url=str(photo_dir / "p.jpg"))
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    await access._enqueue_upsert(person, [repo.devices[0]])
    assert kinds(repo, 1) == ["user_upsert", "userauthorize_upsert", "face_upsert"]


async def test_ta_push_upsert_has_no_userauthorize(repo, access, photo_dir):
    device = make_device(1, protocol=zk.TA_PUSH)
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    await access._enqueue_upsert(make_person(face_photo_url=str(photo_dir / "p.jpg")), [device])
    assert kinds(repo, 1) == ["user_upsert", "face_upsert"]


async def test_upsert_without_photo_marks_face_as_synced(repo, access):
    await access._enqueue_upsert(make_person(), [make_device(1)])
    assert repo.resets == [(1, 1, True)]


async def test_upsert_with_photo_marks_face_as_unsynced(repo, access, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    await access._enqueue_upsert(make_person(face_photo_url=str(photo_dir / "p.jpg")), [make_device(1)])
    assert repo.resets == [(1, 1, False)]


async def test_update_person_enqueues_on_every_active_device(repo, access):
    repo.devices += [make_device(1), make_device(2, "SN2")]
    repo.persons.append(make_person())
    await access.update_person(1, PersonUpdate(name="Bek"))
    assert kinds(repo, 1) and kinds(repo, 2)


async def test_update_person_sends_new_name_to_device(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person())
    await access.update_person(1, PersonUpdate(name="Bek"))
    assert "Name=Bek" in repo.commands[0].payload


async def test_update_revoked_person_is_conflict(repo, access):
    repo.persons.append(make_person(status="revoked"))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.update_person(1, PersonUpdate(name="x"))
    assert exc.value.status_code == 409


async def test_update_person_missing_is_404(repo, access):
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.update_person(42, PersonUpdate(name="x"))
    assert exc.value.status_code == 404


async def test_revoke_deletes_in_reverse_order_on_every_active_device(repo, access):
    repo.devices += [make_device(1), make_device(2, "SN2", protocol=zk.TA_PUSH), make_device(3, "SN3", active=False)]
    repo.persons.append(make_person())
    await access.revoke_person(1)
    assert kinds(repo, 1) == ["face_delete", "userauthorize_delete", "user_delete"]
    assert kinds(repo, 2) == ["face_delete", "user_delete"]
    assert kinds(repo, 3) == []


async def test_revoke_sets_status_and_is_idempotent(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person())
    await access.revoke_person(1)
    await access.revoke_person(1)
    assert repo.persons[0].status == "revoked" and len(repo.commands) == 3


async def test_revoke_removes_stored_photo(repo, access, photo_dir):
    path = photo_dir / "p.jpg"
    photo_crypto.write_encrypted(path, JPEG)
    repo.persons.append(make_person(face_photo_url=str(path)))
    await access.revoke_person(1)
    assert not path.exists() and repo.persons[0].face_photo_url is None


async def test_new_device_gets_full_resync_of_active_persons(repo, access):
    repo.persons += [make_person(1, 1), make_person(2, 2), make_person(3, 3, status="revoked")]
    await access.create_device(DeviceIn(sn="NEW", name="n", direction="IN", protocol="access_push"))
    assert {c.person_id for c in repo.commands if c.kind == "user_upsert"} == {1, 2}
    assert {c.kind for c in repo.commands if c.person_id == 3} == {
        "face_delete",
        "userauthorize_delete",
        "user_delete",
    }
    assert kinds(repo, 1)[:2] == ["user_upsert", "userauthorize_upsert"]


async def test_duplicate_device_sn_is_conflict(repo, access):
    repo.devices.append(make_device(1, "DUP"))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.create_device(DeviceIn(sn="DUP", name="n", direction="IN", protocol="access_push"))
    assert exc.value.status_code == 409


async def test_reactivated_device_gets_full_resync(repo, access):
    repo.devices.append(make_device(1, active=False))
    repo.persons.append(make_person())
    await access.update_device(1, DeviceUpdate(is_active=True))
    assert kinds(repo, 1)


async def test_renaming_active_device_does_not_resync(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person())
    await access.update_device(1, DeviceUpdate(name="Gate"))
    assert repo.commands == []


async def test_deactivate_device_keeps_row_and_flags_inactive(repo, access):
    repo.devices.append(make_device(1))
    await access.deactivate_device(1)
    assert repo.devices[0].is_active is False


async def test_reactivated_device_gets_deletes_for_persons_removed_while_inactive(repo, access):
    repo.devices.append(make_device(1, active=False))
    repo.persons.append(make_person(status="revoked"))
    await access.update_device(1, DeviceUpdate(is_active=True))
    assert "user_delete" in kinds(repo, 1)


async def test_reconcile_reenqueues_each_unsynced_pair(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person())
    repo.unsynced = [(1, 1)]
    assert await access.reconcile() == 1
    assert kinds(repo, 1)[0] == "user_upsert"


async def test_reconcile_with_nothing_unsynced_enqueues_nothing(repo, access):
    assert await access.reconcile() == 0 and repo.commands == []


# ---------------------------------------------------------------- 5. guests
async def test_guest_pin_comes_from_guest_range_allocator(repo, access):
    out = await access.create_person(PersonIn(person_type="guest", name="G"))
    assert repo.next_pin_calls == [True] and 900_000_000 <= out.pin <= 999_999_999


async def test_guest_ignores_caller_supplied_pin(repo, access):
    out = await access.create_person(PersonIn(person_type="guest", name="G", pin=5))
    assert out.pin == 900_000_001


async def test_student_gets_pin_below_guest_range(repo, access):
    out = await access.create_person(PersonIn(person_type="student", name="S"))
    assert repo.next_pin_calls == [False] and out.pin < 900_000_000


async def test_guest_gets_card_number_for_qr(repo, access):
    out = await access.create_person(PersonIn(person_type="guest", name="G"))
    assert out.card_no is not None and out.card_no >= 1_000_000_000


async def test_guest_card_is_sent_to_device(repo, access):
    repo.devices.append(make_device(1))
    out = await access.create_person(PersonIn(person_type="guest", name="G"))
    assert f"CardNo={out.card_no}\t" in repo.commands[0].payload


async def test_student_has_no_card_number(repo, access):
    out = await access.create_person(PersonIn(person_type="student", name="S"))
    assert out.card_no is None


async def test_guest_card_collision_is_retried(repo, access, monkeypatch):
    repo.persons.append(make_person(card_no=1_000_000_005, pin=1))
    values = iter([5, 6])
    monkeypatch.setattr(access_service_module.secrets, "randbelow", lambda n: next(values))
    out = await access.create_person(PersonIn(person_type="guest", name="G"))
    assert out.card_no == 1_000_000_006


async def test_pin_already_used_is_conflict(repo, access):
    repo.persons.append(make_person(pin=5))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.create_person(PersonIn(person_type="student", name="S", pin=5))
    assert exc.value.status_code == 409


def test_person_in_rejects_pin_in_guest_range():
    with pytest.raises(ValueError):
        PersonIn(person_type="student", name="S", pin=900_000_000)


async def test_next_pin_queries_guest_range_for_guests():
    captured: list[str] = []

    class Session:
        async def scalar(self, stmt):
            captured.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            return None

    assert await AccessCRUDRepository(Session()).next_pin(guest=True) == 900_000_000  # type: ignore[arg-type]
    assert "BETWEEN 900000000 AND 999999999" in captured[0]


async def test_next_pin_for_students_starts_at_one_and_stays_below_guest_range():
    class Session:
        def __init__(self, current):
            self.current = current

        async def scalar(self, stmt):
            return self.current

    assert await AccessCRUDRepository(Session(None)).next_pin(guest=False) == 1  # type: ignore[arg-type]
    assert await AccessCRUDRepository(Session(41)).next_pin(guest=False) == 42  # type: ignore[arg-type]


async def test_expiry_moves_person_to_expired_and_enqueues_deletes(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(valid_to=utc_now() - datetime.timedelta(minutes=1)))
    assert await access.expire_persons() == 1
    assert repo.persons[0].status == "expired"
    assert kinds(repo, 1) == ["face_delete", "userauthorize_delete", "user_delete"]


async def test_expiry_leaves_unexpired_and_open_ended_persons_alone(repo, access):
    repo.devices.append(make_device(1))
    repo.persons += [
        make_person(1, 1, valid_to=utc_now() + datetime.timedelta(hours=1)),
        make_person(2, 2, valid_to=None),
    ]
    assert await access.expire_persons() == 0 and repo.commands == []


async def test_expiry_query_selects_only_active_persons_past_valid_to():
    statements: list[str] = []

    class Result:
        def scalars(self):
            return []

    class Session:
        async def execute(self, stmt):
            statements.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
            return Result()

    await AccessCRUDRepository(Session()).expired_persons(datetime.datetime(2026, 12, 1, tzinfo=UTC))  # type: ignore[arg-type]
    assert "status = 'active'" in statements[0] and "valid_to <" in statements[0]


async def test_extending_valid_to_reactivates_expired_person(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(status="expired"))
    out = await access.update_person(1, PersonUpdate(valid_to=utc_now() + datetime.timedelta(days=1)))
    assert out.status == "active" and kinds(repo, 1)


async def test_expired_person_with_past_valid_to_stays_expired_and_is_not_pushed(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(status="expired", valid_to=utc_now() - datetime.timedelta(days=1)))
    await access.update_person(1, PersonUpdate(name="x"))
    assert repo.persons[0].status == "expired" and repo.commands == []


# ---------------------------------------------------------------- 6. security
def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


async def test_photo_rejects_non_image(repo, access, photo_dir, monkeypatch):
    monkeypatch.setattr(access_service_module, "process_photo", real_process_photo)
    repo.persons.append(make_person(consent_at=utc_now()))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.set_photo(1, _b64(b"this is not an image"))
    assert exc.value.status_code == 400


async def test_photo_rejects_over_10mb_upload(repo, access, photo_dir):
    repo.persons.append(make_person(consent_at=utc_now()))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.set_photo(1, _b64(b"0" * (10 * 1024 * 1024 + 1)))
    assert exc.value.status_code == 400


def _noisy_jpeg(width: int, height: int, orientation: int | None = None) -> bytes:
    import io
    import os

    image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    out = io.BytesIO()
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    image.save(out, format="JPEG", quality=95, exif=exif)
    return out.getvalue()


def test_process_photo_downscales_and_fits_200kb():
    import io

    result = real_process_photo(_noisy_jpeg(2000, 1500))
    with Image.open(io.BytesIO(result)) as img:
        assert img.format == "JPEG" and max(img.size) <= 640 and img.mode == "RGB"
    assert len(result) <= 200 * 1024


def test_process_photo_applies_exif_orientation():
    import io

    result = real_process_photo(_noisy_jpeg(200, 100, orientation=6))  # rotate 90 deg: landscape -> portrait
    with Image.open(io.BytesIO(result)) as img:
        assert img.size[0] < img.size[1]


def test_process_photo_accepts_png():
    import io

    buf = io.BytesIO()
    Image.new("RGBA", (50, 50), (255, 0, 0, 128)).save(buf, format="PNG")
    assert real_process_photo(buf.getvalue()).startswith(b"\xff\xd8\xff")


async def test_photo_upload_without_key_is_503_and_writes_nothing(repo, access, photo_dir, monkeypatch):
    monkeypatch.setattr(photo_crypto.settings, "ACCESS_PHOTO_KEY", "")
    repo.persons.append(make_person(consent_at=utc_now()))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.set_photo(1, _b64(JPEG))
    assert exc.value.status_code == 503 and list(photo_dir.iterdir()) == []


async def test_stored_photo_is_encrypted_at_rest(repo, access, photo_dir):
    repo.persons.append(make_person(consent_at=utc_now()))
    await access.set_photo(1, _b64(JPEG))
    stored = pathlib.Path(repo.persons[0].face_photo_url)
    assert stored.name == "100245.jpg.enc" and JPEG not in stored.read_bytes()
    assert photo_crypto.read_decrypted(stored) == JPEG


async def test_getrequest_without_key_fails_face_command(repo, iclock, photo_dir, monkeypatch):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "p.jpg")))
    cmd = await repo.enqueue(1, 1, "face_upsert", "placeholder")
    monkeypatch.setattr(photo_crypto.settings, "ACCESS_PHOTO_KEY", "")
    assert await iclock.getrequest(make_device()) == "OK"
    assert cmd.status == "failed" and (1, 1, {"last_error": "photo key not configured"}) in repo.sync_flags


async def test_photo_rejects_missing_consent(repo, access, photo_dir):
    repo.persons.append(make_person(consent_at=None))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.set_photo(1, _b64(JPEG))
    assert exc.value.status_code == 400 and "consent" in exc.value.detail.lower()


async def test_photo_rejection_writes_nothing_to_disk(repo, access, photo_dir):
    repo.persons.append(make_person(consent_at=None))
    with pytest.raises(fastapi.HTTPException):
        await access.set_photo(1, _b64(JPEG))
    assert list(photo_dir.iterdir()) == []


async def test_photo_rejects_inactive_person(repo, access, photo_dir):
    repo.persons.append(make_person(status="revoked", consent_at=utc_now()))
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.set_photo(1, _b64(JPEG))
    assert exc.value.status_code == 409


async def test_photo_upload_enqueues_face_after_user_on_every_active_device(repo, access, photo_dir):
    repo.devices += [make_device(1), make_device(2, "SN2", protocol=zk.TA_PUSH)]
    repo.persons.append(make_person(consent_at=utc_now()))
    await access.set_photo(1, _b64(JPEG))
    assert kinds(repo, 1) == ["user_upsert", "userauthorize_upsert", "face_upsert"]
    assert kinds(repo, 2) == ["user_upsert", "face_upsert"]


async def test_photo_is_stored_outside_public_media(repo, access, photo_dir):
    repo.persons.append(make_person(consent_at=utc_now()))
    await access.set_photo(1, _b64(JPEG))
    assert "media" not in pathlib.Path(repo.persons[0].face_photo_url).parts


def test_default_photo_dir_is_not_under_media():
    source = pathlib.Path(access_service_module.__file__).read_text()
    line = next(l for l in source.splitlines() if l.startswith("PHOTO_DIR ="))
    assert '"access_photos"' in line and "media" not in line.split("#")[0]


async def test_photo_base64_never_reaches_logger_on_upload(repo, access, photo_dir, log_lines):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(consent_at=utc_now()))
    await access.set_photo(1, _b64(JPEG))
    assert not any(B64_MARKER in line for line in log_lines)


async def test_photo_base64_never_reaches_logger_on_delivery(repo, access, iclock, photo_dir, log_lines):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(consent_at=utc_now()))
    await access.set_photo(1, _b64(JPEG))
    out = await iclock.getrequest(repo.devices[0])
    cmd = next(c for c in repo.commands if c.kind == "face_upsert")
    await iclock.devicecmd(repo.devices[0], f"ID={cmd.id}&Return=-5")
    assert B64_MARKER in out  # the payload is delivered to the device ...
    assert not any(B64_MARKER in line for line in log_lines)  # ... but never logged


async def test_photo_base64_never_reaches_logger_on_rejection(repo, access, photo_dir, log_lines, monkeypatch):
    monkeypatch.setattr(access_service_module, "process_photo", real_process_photo)
    repo.persons.append(make_person(consent_at=utc_now()))
    bad = _b64(b"\x89PNG" + b"1" * 40)
    with pytest.raises(fastapi.HTTPException):
        await access.set_photo(1, bad)
    assert not any(bad in line for line in log_lines)


def test_photo_in_schema_hides_value_from_repr():
    from src.models.schemas.access import PhotoIn

    assert B64_MARKER not in repr(PhotoIn(photo_base64=B64_MARKER))


def test_iclock_service_source_never_logs_payload_fields():
    source = pathlib.Path(access_service_module.__file__).with_name("iclock.py").read_text()
    for line in (l for l in source.splitlines() if "logger" in l):
        assert "payload" not in line and "Content" not in line


# ---- HTTP-level security
def _iclock_app(repo: FakeRepo) -> fastapi.FastAPI:
    app = fastapi.FastAPI()
    app.include_router(iclock_router)
    route = next(r for r in iclock_router.routes if r.path == "/iclock/ping")
    get_device_dep = route.dependant.dependencies[0]
    repo_dep = get_device_dep.dependencies[0].call
    app.dependency_overrides[repo_dep] = lambda: repo
    return app


async def _get(app, path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


async def test_iclock_unknown_sn_gets_401(repo):
    assert (await _get(_iclock_app(repo), "/iclock/getrequest?SN=NOPE")).status_code == 401


async def test_iclock_inactive_sn_gets_401(repo):
    repo.devices.append(make_device(1, "OFF", active=False))
    assert (await _get(_iclock_app(repo), "/iclock/getrequest?SN=OFF")).status_code == 401


async def test_iclock_missing_sn_is_rejected(repo):
    assert (await _get(_iclock_app(repo), "/iclock/getrequest")).status_code == 422


async def test_iclock_rejected_sn_is_not_recorded_as_seen_or_committed(repo):
    repo.devices.append(make_device(1, "OFF", active=False))
    await _get(_iclock_app(repo), "/iclock/ping?SN=OFF")
    assert repo.devices[0].last_seen_at is None and repo.commits == 0


async def test_iclock_known_sn_gets_plain_text_ok_and_last_seen_updated(repo):
    repo.devices.append(make_device(1, "GOOD"))
    response = await _get(_iclock_app(repo), "/iclock/ping?SN=GOOD")
    assert (response.status_code, response.text) == (200, "OK")
    assert response.headers["content-type"].startswith("text/plain")
    assert repo.devices[0].last_seen_at is not None


async def test_iclock_getrequest_over_http_returns_ok_for_empty_queue(repo):
    repo.devices.append(make_device(1, "GOOD"))
    # IClockService is wired through its own repo dependency; resolve it the same way
    app = _iclock_app(repo)
    from src.api.dependencies.service import get_iclock_service

    app.dependency_overrides[get_iclock_service] = lambda: IClockService(repo)  # type: ignore[arg-type]
    response = await _get(app, "/iclock/getrequest?SN=GOOD")
    assert response.text == "OK"


def test_iclock_is_mounted_at_root_not_under_api():
    app = initialize_backend_application()
    assert app.url_path_for("cdata_post") == "/iclock/cdata"
    assert app.url_path_for("getrequest") == "/iclock/getrequest"
    assert app.url_path_for("devicecmd") == "/iclock/devicecmd"


def test_iclock_routes_have_no_user_auth_dependency():
    for route in iclock_router.routes:
        names = {d.call.__name__ for d in route.dependant.dependencies}
        assert "_check_role" not in names and "get_current_user" not in names


def test_iclock_router_is_hidden_from_openapi():
    assert iclock_router.include_in_schema is False


def test_access_routes_are_mounted_under_api():
    assert initialize_backend_application().url_path_for("list_persons") == "/api/access/persons"


class FakeAccessService:
    async def presence(self, state):
        return []

    async def list_devices(self):
        return []


def _access_app(role: Role) -> fastapi.FastAPI:
    app = fastapi.FastAPI()
    app.include_router(access_router)
    app.dependency_overrides[get_current_user] = lambda: types.SimpleNamespace(role=role.value)
    app.dependency_overrides[get_access_service] = FakeAccessService
    return app


@pytest.mark.parametrize(
    ("role", "status"),
    [
        (Role.ADMIN, 200),
        (Role.MANAGER, 200),
        (Role.SUPER_ADMIN, 200),
        (Role.CLIENT, 403),
        (Role.BOXING_MANAGER, 403),
        (Role.FOOTBALL_MANAGER, 403),
    ],
)
@pytest.mark.parametrize("path", ["/access/presence", "/access/devices"])
async def test_access_routes_role_matrix(role, status, path):
    assert (await _get(_access_app(role), path)).status_code == status


async def test_access_routes_require_a_token():
    app = fastapi.FastAPI()
    app.include_router(access_router)
    app.dependency_overrides[get_access_service] = FakeAccessService
    assert (await _get(app, "/access/presence")).status_code in (401, 403)


def test_every_access_route_is_guarded_by_role_check():
    routes = access_router.routes
    assert routes and all(any(d.call.__name__ == "_check_role" for d in r.dependant.dependencies) for r in routes)


async def test_client_role_cannot_upload_photo_or_create_person():
    app = _access_app(Role.CLIENT)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.put("/access/persons/1/photo", json={"photo_base64": "x"})).status_code == 403
        assert (await client.post("/access/persons", json={"person_type": "guest", "name": "g"})).status_code == 403
        assert (await client.delete("/access/persons/1")).status_code == 403


# ---------------------------------------------------------------- 7. migration
MIGRATION = next(
    pathlib.Path(__file__).resolve().parents[2].glob("src/repository/migrations/versions/*e5c3a9b71d24*.py")
)
ACCESS_TABLES = [
    "access_device",
    "access_person",
    "device_person_sync",
    "device_command",
    "access_event",
    "access_presence",
    "access_event_rejected",
]


def _load_migration():
    import importlib.util

    spec = importlib.util.spec_from_file_location("mig_e5c3", MIGRATION)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _versions():
    out = {}
    for path in MIGRATION.parent.glob("*.py"):
        text = path.read_text()
        rev = re.search(r"^revision\s*=\s*['\"](\w+)['\"]", text, re.M)
        down = re.search(r"^down_revision\s*=\s*(None|['\"](\w+)['\"])", text, re.M)
        if rev and down:
            out[rev.group(1)] = down.group(2)
    return out


def test_migration_revision_chain():
    module = _load_migration()
    assert (module.revision, module.down_revision) == ("e5c3a9b71d24", "a41f7c2d9e10")


def test_migration_history_has_single_head_and_single_root():
    versions = _versions()
    heads = set(versions) - {d for d in versions.values() if d}
    assert heads == {"b7d2e4f6a813"}
    assert [r for r, d in versions.items() if d is None] == ["7b8e1bbfdf3f"]


FOLLOW_UP_MIGRATIONS = ("2026_12_04_1000-b7d2e4f6a813_access_subscription.py",)


def _recorded_migration():
    """Run every access upgrade() against a recording stand-in for alembic.op; returns tables, indexes and drops."""
    import importlib.util

    module = _load_migration()
    tables: dict[str, list] = {}
    indexes: list[tuple] = []

    class Op:
        def create_table(self, name, *items):
            tables[name] = list(items)

        def create_index(self, name, table, cols, unique=False):
            indexes.append((name, table, tuple(cols), unique))

        def drop_table(self, name):
            drops.append(name)

        def drop_index(self, name, table_name):
            drops.append(name)

        def add_column(self, table, column):
            tables[table].append(column)

        def create_unique_constraint(self, name, table, cols):
            tables[table].append(sqlalchemy.UniqueConstraint(*cols, name=name))

        def drop_column(self, table, name):
            drops.append(f"{table}.{name}")

        def drop_constraint(self, name, table, type_=None):
            drops.append(name)

    drops: list[str] = []
    module.op = Op()
    module.upgrade()
    for filename in FOLLOW_UP_MIGRATIONS:
        spec = importlib.util.spec_from_file_location(filename, MIGRATION.parent / filename)
        follow_up = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(follow_up)  # type: ignore[union-attr]
        follow_up.op = module.op
        follow_up.upgrade()
    return module, tables, indexes, drops


def _cols(items):
    return {i.name: i for i in items if isinstance(i, sqlalchemy.Column)}


def test_migration_creates_exactly_the_orm_tables():
    _, tables, _, _ = _recorded_migration()
    assert sorted(tables) == sorted(ACCESS_TABLES)


@pytest.mark.parametrize("table", ACCESS_TABLES)
def test_migration_columns_match_orm(table):
    _, tables, _, _ = _recorded_migration()
    orm = TableBase.metadata.tables[table]
    mig = _cols(tables[table])
    assert set(mig) == {c.name for c in orm.columns}
    for column in orm.columns:
        m = mig[column.name]
        assert m.nullable == column.nullable, (table, column.name, "nullable")
        assert type(m.type) is type(column.type) or str(m.type) == str(column.type), (table, column.name, "type")
        assert getattr(m.type, "length", None) == getattr(column.type, "length", None), (table, column.name, "length")
        assert getattr(m.type, "timezone", None) == getattr(column.type, "timezone", None), (table, column.name)
        assert m.server_default is None or column.server_default is not None, (table, column.name, "server_default")
        assert (column.server_default is None) == (m.server_default is None), (table, column.name, "server_default")


@pytest.mark.parametrize("table", ACCESS_TABLES)
def test_migration_constraints_match_orm(table):
    _, tables, _, _ = _recorded_migration()
    orm = TableBase.metadata.tables[table]
    items = tables[table]
    pk = next(i for i in items if isinstance(i, sqlalchemy.PrimaryKeyConstraint))
    assert list(pk._pending_colargs) == [c.name for c in orm.primary_key.columns]
    mig_fks = {
        (tuple(f.column_keys), f.elements[0]._colspec, f.ondelete)
        for f in items
        if isinstance(f, sqlalchemy.ForeignKeyConstraint)
    }
    orm_fks = {
        (tuple(c.name for c in f.columns), f.elements[0]._colspec, f.ondelete) for f in orm.foreign_key_constraints
    }
    assert {(c, spec, od) for c, spec, od in mig_fks} == orm_fks


def test_migration_unique_constraints_match_orm():
    _, tables, _, _ = _recorded_migration()
    for table in ACCESS_TABLES:
        orm = TableBase.metadata.tables[table]
        mig = {
            (i.name, tuple(i._pending_colargs)) for i in tables[table] if isinstance(i, sqlalchemy.UniqueConstraint)
        }
        orm_uq = {
            (c.name if c.name and c.name.startswith("uq_") else None, tuple(col.name for col in c.columns))
            for c in orm.constraints
            if isinstance(c, sqlalchemy.UniqueConstraint)
        }
        orm_uq |= {(None, (c.name,)) for c in orm.columns if c.unique}
        assert mig == orm_uq, table


def test_migration_indexes_match_orm():
    _, _, indexes, _ = _recorded_migration()
    orm = {
        (i.name, t.name, tuple(c.name for c in i.columns), bool(i.unique))
        for t in (TableBase.metadata.tables[n] for n in ACCESS_TABLES)
        for i in t.indexes
    }
    assert set(indexes) == orm


def test_migration_downgrade_drops_every_table_and_index():
    module, _, _, _ = _recorded_migration()
    dropped: list[str] = []

    class Op:
        def drop_table(self, name):
            dropped.append(name)

        def drop_index(self, name, table_name):
            dropped.append(name)

    module.op = Op()
    module.downgrade()
    assert set(dropped) == set(ACCESS_TABLES) | {"ix_device_command_device_status_id", "ix_access_event_event_time"}
    # children before parents: access_device / access_person are dropped last
    assert dropped.index("access_presence") < dropped.index("access_event") < dropped.index("access_person")
    assert dropped.index("device_command") < dropped.index("access_device")


def test_event_dedup_constraint_covers_device_pin_time_and_code():
    names = {c.name: [col.name for col in c.columns] for c in AccessEvent.__table__.constraints if c.name}
    assert names["uq_access_event_dedup"] == ["device_id", "pin", "event_time", "event_code"]


def test_sync_table_has_composite_primary_key():
    assert [c.name for c in DevicePersonSync.__table__.primary_key.columns] == ["device_id", "person_id"]


async def test_db_error_on_one_line_rolls_back_only_that_line(repo):
    repo.persons.append(make_person())
    real_insert = repo.insert_event

    async def flaky(**v):
        if v["event_time"].second == 1:
            raise RuntimeError("db error")
        return await real_insert(**v)

    repo.insert_event = flaky  # type: ignore[method-assign]
    body = "\n".join(f"100245\t2026-12-01 08:00:0{n}\t0\t15\t0\t0" for n in (0, 1, 2))
    assert await IClockService(repo).ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", body) == "OK:2"
    assert repo.rollbacks == 1 and len(repo.event_rows) == 2 and repo.commits == 1


async def test_revoked_person_event_stored_without_presence(repo):
    repo.persons.append(make_person(status="revoked"))
    line = "100245\t2026-12-01 08:00:00\t0\t15\t0\t0"
    await IClockService(repo).ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", line)
    assert len(repo.event_rows) == 1 and not repo.presence


# ---------------------------------------------------------------- review round
def _client_for(role: str):
    from src.api.dependencies.auth import get_current_user
    from src.api.dependencies.service import get_access_service
    from src.main import initialize_backend_application
    from src.models.db.account import Account

    app = initialize_backend_application()
    app.dependency_overrides[get_current_user] = lambda: Account(role=role, username="u", email="e@e.kz")

    class Svc:
        async def list_devices(self):
            return []

    app.dependency_overrides[get_access_service] = lambda: Svc()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.parametrize(
    "method,url",
    [
        ("post", "/api/access/devices"),
        ("patch", "/api/access/devices/1"),
        ("delete", "/api/access/devices/1"),
        ("put", "/api/access/persons/1/photo"),
        ("delete", "/api/access/persons/1"),
    ],
)
async def test_manager_cannot_use_admin_only_access_routes(method, url):
    async with _client_for("manager") as client:
        assert (await client.request(method, url, json={})).status_code == 403


async def test_manager_can_read_devices_and_admin_can_too():
    for role in ("manager", "admin"):
        async with _client_for(role) as client:
            assert (await client.get("/api/access/devices")).status_code == 200


async def test_face_command_is_queued_without_photo_content(repo, access, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.devices.append(make_device(1))
    person = make_person(face_photo_url=str(photo_dir / "p.jpg"))
    await access._enqueue_upsert(person, repo.devices)
    face = next(c for c in repo.commands if c.kind == "face_upsert")
    assert "Content=\t" in face.payload and base64.b64encode(JPEG).decode() not in face.payload


async def test_getrequest_builds_face_payload_from_file_at_send_time(repo, iclock, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "p.jpg")))
    await repo.enqueue(1, 1, "face_upsert", "placeholder")
    out = await iclock.getrequest(make_device())
    assert base64.b64encode(JPEG).decode() in out


async def test_getrequest_fails_face_command_when_file_missing(repo, iclock, photo_dir):
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "gone.jpg")))
    cmd = await repo.enqueue(1, 1, "face_upsert", "placeholder")
    assert await iclock.getrequest(make_device()) == "OK"
    assert cmd.status == "failed" and (1, 1, {"last_error": "photo file missing"}) in repo.sync_flags


async def test_revoke_cancels_pending_face_commands(repo, access, photo_dir):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person())
    face = await repo.enqueue(1, 1, "face_upsert", "x")
    await access.revoke_person(1)
    assert face.status == "cancelled"


async def test_photo_unlinked_only_after_commit(repo, access, photo_dir):
    path = photo_dir / "p.jpg"
    photo_crypto.write_encrypted(path, JPEG)
    repo.persons.append(make_person(face_photo_url=str(path)))

    async def failing_commit():
        raise RuntimeError("commit failed")

    repo.commit = failing_commit  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await access.revoke_person(1)
    assert path.exists()


async def test_missing_photo_file_never_marks_face_synced(repo, access, photo_dir):
    repo.devices.append(make_device(1))
    person = make_person(face_photo_url=str(photo_dir / "gone.jpg"))
    await access._enqueue_upsert(person, repo.devices)
    assert repo.resets == [(1, 1, False)]
    assert "face_upsert" not in kinds(repo, 1)
    assert (1, 1, {"last_error": "photo file missing"}) in repo.sync_flags


async def test_reconcile_skips_face_the_device_rejected(repo, access, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "p.jpg")))
    repo.unsynced, repo.rejected = [(1, 1)], {(1, 1)}
    await access.reconcile()
    assert "face_upsert" not in kinds(repo, 1) and "user_upsert" in kinds(repo, 1)


async def test_metadata_update_does_not_requeue_face_or_reset_face_flag(repo, access, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(face_photo_url=str(photo_dir / "p.jpg")))
    await access.update_person(1, PersonUpdate(name="New"))
    assert "face_upsert" not in kinds(repo, 1) and repo.resets == [(1, 1, None)]


async def test_patch_ignores_explicit_nulls(repo, access):
    repo.devices.append(make_device(1))
    await access.update_device(1, DeviceUpdate(name=None, firmware="v2"))
    assert repo.devices[0].name == "SN1" and repo.devices[0].firmware == "v2"


async def test_explicit_pin_integrity_error_is_409(repo, access):
    import sqlalchemy.exc

    async def boom(obj):
        raise sqlalchemy.exc.IntegrityError("x", {}, Exception())

    repo.add = boom  # type: ignore[method-assign]
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.create_person(PersonIn(person_type="student", name="A", pin=5))
    assert exc.value.status_code == 409


async def test_auto_pin_retries_after_integrity_error(repo, access):
    import sqlalchemy.exc

    real_add, calls = repo.add, []

    async def flaky(obj):
        calls.append(obj.pin)
        if len(calls) == 1:
            raise sqlalchemy.exc.IntegrityError("x", {}, Exception())
        await real_add(obj)

    repo.add = flaky  # type: ignore[method-assign]
    out = await access.create_person(PersonIn(person_type="student", name="A"))
    assert len(calls) == 2 and out.name == "A"


async def test_pin_range_exhausted_is_409(repo, access):
    from src.repository.crud.access import PinRangeExhausted

    async def full(guest):
        raise PinRangeExhausted("full")

    repo.next_pin = full  # type: ignore[method-assign]
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.create_person(PersonIn(person_type="student", name="A"))
    assert exc.value.status_code == 409


async def test_get_device_dependency_does_not_commit(repo):
    repo.devices.append(make_device(1))
    device = await iclock_routes.get_device(_request(), SN="SN1", access_repo=repo)
    assert device.last_seen_at is not None and repo.commits == 0


def _request(headers: dict[str, str] | None = None, host: str = "10.0.0.5"):
    return types.SimpleNamespace(headers=headers or {}, client=types.SimpleNamespace(host=host))


def test_client_ip_prefers_real_ip_then_forwarded_then_peer():
    assert iclock_routes.client_ip(_request({"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"})) == "1.1.1.1"
    assert iclock_routes.client_ip(_request({"X-Forwarded-For": "2.2.2.2, 3.3.3.3"})) == "2.2.2.2"
    assert iclock_routes.client_ip(_request()) == "10.0.0.5"


def test_ip_allowlist_rules():
    assert zk.ip_allowed("9.9.9.9", "")  # empty = allow all
    assert zk.ip_allowed("203.0.113.7", "203.0.113.7, 198.51.100.0/24")
    assert zk.ip_allowed("198.51.100.200", "203.0.113.7,198.51.100.0/24")
    assert not zk.ip_allowed("8.8.8.8", "203.0.113.7,198.51.100.0/24")
    assert not zk.ip_allowed("garbage", "203.0.113.7") and not zk.ip_allowed(None, "203.0.113.7")


async def test_get_device_rejects_ip_outside_allowlist_before_sn_lookup(repo, monkeypatch):
    monkeypatch.setattr(iclock_routes.settings, "ICLOCK_ALLOWED_IPS", "203.0.113.7")
    repo.devices.append(make_device(1))
    with pytest.raises(fastapi.HTTPException) as exc:
        await iclock_routes.get_device(_request(host="8.8.8.8"), SN="SN1", access_repo=repo)
    assert exc.value.status_code == 403 and repo.devices[0].last_seen_at is None


async def test_guest_card_no_within_32_bit_range(repo, access):
    for _ in range(20):
        out = await access.create_person(PersonIn(person_type="guest", name="G"))
        assert 1_000_000_000 <= out.card_no <= 4_294_967_295


async def test_unparseable_line_is_dead_lettered_and_batch_succeeds(repo):
    repo.persons.append(make_person())
    body = "garbage\n100245\t2026-12-01 08:00:00\t0\t15\t0\t0"
    assert await IClockService(repo).ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", body) == "OK:1"
    assert len(repo.rejected_rows) == 1 and repo.rejected_rows[0][:3] == (1, "ATTLOG", "garbage")


async def test_db_error_line_is_dead_lettered(repo):
    repo.persons.append(make_person())

    async def boom(**v):
        raise RuntimeError("db down")

    repo.insert_event = boom  # type: ignore[method-assign]
    line = "100245\t2026-12-01 08:00:00\t0\t15\t0\t0"
    assert await IClockService(repo).ingest(make_device(protocol=zk.TA_PUSH), "ATTLOG", line) == "OK:0"
    assert repo.rollbacks == 1 and "RuntimeError: db down" in repo.rejected_rows[0][3]


async def test_rejected_events_route_is_admin_only():
    async with _client_for("manager") as client:
        assert (await client.get("/api/access/rejected-events")).status_code == 403


async def test_expiry_and_reconcile_skip_when_advisory_lock_is_held(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(valid_to=utc_now() - datetime.timedelta(days=1)))
    repo.unsynced = [(1, 1)]
    repo.lock_free = False
    assert await access.expire_persons() == 0 and await access.reconcile() == 0
    assert repo.persons[0].status == "active" and repo.commands == []
    assert len(set(repo.lock_keys)) == 2  # distinct key per job


async def test_expiry_runs_when_lock_acquired(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(make_person(valid_to=utc_now() - datetime.timedelta(days=1)))
    assert await access.expire_persons() == 1


# ---- raw wire logging (ICLOCK_DEBUG_LOG)
def test_redact_wire_hides_biometric_values_and_caps_length():
    line = "C:7:DATA UPDATE biophoto PIN=5\tType=9\tSize=8\tContent=QUJDREVGR0g=\tFormat=0\tUrl=\tTmp=xyz"
    out = iclock_routes.redact_wire(line)
    assert "QUJDREVGR0g=" not in out and "xyz" not in out
    assert "PIN=5" in out and "Content=<redacted 12B>" in out
    long = iclock_routes.redact_wire("a" * 5000)
    assert len(long) < 4100 and "1000 more chars" in long


async def _capture_wire_logs(monkeypatch, repo, path):
    monkeypatch.setattr(iclock_routes.settings, "ICLOCK_DEBUG_LOG", True)
    lines: list[str] = []
    sink = loguru.logger.add(lambda m: lines.append(str(m)), format="{message}")
    try:
        response = await _get(_iclock_app(repo), path)
    finally:
        loguru.logger.remove(sink)
    return response, "\n".join(lines)


async def test_wire_log_records_rejected_unknown_sn_request(monkeypatch, repo):
    response, logs = await _capture_wire_logs(monkeypatch, repo, "/iclock/cdata?SN=NEWDEV&options=all&pushver=3.1.2")
    assert response.status_code == 401
    assert "SN=NEWDEV&options=all&pushver=3.1.2" in logs and "<< 401" in logs


async def test_wire_log_records_response_body(monkeypatch, repo):
    repo.devices.append(make_device(1, "GOOD"))
    response, logs = await _capture_wire_logs(monkeypatch, repo, "/iclock/ping?SN=GOOD")
    assert response.text == "OK" and "<< 200\nOK" in logs


async def test_wire_log_is_silent_when_disabled(monkeypatch, repo):
    monkeypatch.setattr(iclock_routes.settings, "ICLOCK_DEBUG_LOG", False)
    lines: list[str] = []
    sink = loguru.logger.add(lambda m: lines.append(str(m)), format="{message}")
    try:
        await _get(_iclock_app(repo), "/iclock/ping?SN=NOPE")
    finally:
        loguru.logger.remove(sink)
    assert not any("iclock wire" in line for line in lines)


# ---- subscription sync (bot is the source of truth)
from src.services import access_subscription  # noqa: E402

PHONE, CHILD = "77011234567", "Айдан Серікұлы"


class FakeAcademy:
    def __init__(self, by_sport=None, fail=None):
        self.by_sport = by_sport or {}
        self.fail = fail
        self.calls: list[tuple] = []

    async def list_sport_students(self, sport, subscribed=None):
        self.calls.append((sport, subscribed))
        if sport == self.fail:
            raise fastapi.HTTPException(status_code=502, detail="Failed to reach the bot service.")
        return 200, {"ok": True, "data": {"students": self.by_sport.get(sport, [])}}


def bot_student(phone=PHONE, name=CHILD, subscribed=True):
    return {"parent_phone": phone, "child_name": name, "subscribed": subscribed}


def linked_person(id=1, pin=100245, blocked=False, phone=PHONE, name=CHILD):
    return make_person(
        id=id, pin=pin, ref_phone=phone, ref_name_key=access_subscription.name_key(name), subscription_blocked=blocked
    )


def test_ref_key_normalizes_phone_and_name():
    assert access_subscription.ref_key("8 (701) 123-45-67", "  АЙДАН   Серікұлы ") == (PHONE, "айдан серікұлы")
    assert access_subscription.name_key("Алёна") == access_subscription.name_key("алена")


async def test_fetch_keys_any_sport_counts_and_ignores_unsubscribed():
    academy = FakeAcademy(
        {"football": [bot_student(subscribed=False)], "boxing": [bot_student(), bot_student(name="Other", subscribed=False)]}
    )
    keys = await access_subscription.fetch_subscribed_keys(academy)  # type: ignore[arg-type]
    assert keys == {access_subscription.ref_key(PHONE, CHILD)}
    assert ("football", True) in academy.calls and ("boxing", True) in academy.calls


async def test_fetch_keys_returns_none_when_any_sport_fails():
    academy = FakeAcademy({"football": [bot_student()]}, fail="boxing")
    assert await access_subscription.fetch_subscribed_keys(academy) is None  # type: ignore[arg-type]


async def test_fetch_keys_rejects_malformed_reply():
    class Bad(FakeAcademy):
        async def list_sport_students(self, sport, subscribed=None):
            return 200, {"ok": True, "data": []}

    assert await access_subscription.fetch_subscribed_keys(Bad()) is None  # type: ignore[arg-type]


async def test_unsubscribed_person_is_blocked_with_past_endtime_on_access_push(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(linked_person())
    repo.persons.append(linked_person(id=2, pin=2, name="Paid"))
    assert await access.apply_subscriptions({access_subscription.ref_key(PHONE, "Paid")}) == 1
    assert repo.persons[0].subscription_blocked is True and repo.persons[1].subscription_blocked is False
    user = next(c for c in repo.commands if c.kind == "user_upsert")
    assert f"EndTime={zk.encode_zk_time(zk.BLOCKED_VALID_TO)}\t" in user.payload and "StartTime=0\t" in user.payload
    assert zk.encode_zk_time(zk.BLOCKED_VALID_TO) > 0  # 0 would mean "no limit"
    assert "face_upsert" not in kinds(repo, 1) and "user_delete" not in kinds(repo, 1)


async def test_blocked_person_is_deleted_on_ta_and_restored_with_face(repo, access, photo_dir):
    photo_crypto.write_encrypted(photo_dir / "p.jpg", JPEG)
    repo.devices.append(make_device(1, protocol=zk.TA_PUSH))
    repo.persons.append(linked_person())
    repo.persons[0].face_photo_url = str(photo_dir / "p.jpg")
    key = access_subscription.ref_key(PHONE, CHILD)
    repo.persons.append(linked_person(id=2, pin=2, name="Keeps the bot non-empty"))
    other = access_subscription.ref_key(PHONE, "Keeps the bot non-empty")

    await access.apply_subscriptions({other})
    assert kinds(repo, 1) == ["face_delete", "user_delete"]

    repo.commands.clear()
    await access.apply_subscriptions({key, other})
    assert kinds(repo, 1) == ["user_upsert", "face_upsert"]


async def test_resubscribed_access_push_person_gets_user_only(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(linked_person(blocked=True))
    assert await access.apply_subscriptions({access_subscription.ref_key(PHONE, CHILD)}) == 1
    user = next(c for c in repo.commands if c.kind == "user_upsert")
    assert "EndTime=0\t" in user.payload and "face_upsert" not in kinds(repo, 1)


async def test_unchanged_status_enqueues_nothing(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(linked_person())
    assert await access.apply_subscriptions({access_subscription.ref_key(PHONE, CHILD)}) == 0
    assert repo.commands == []


async def test_empty_bot_answer_never_blocks_everyone(repo, access):
    repo.devices.append(make_device(1))
    repo.persons.append(linked_person())
    assert await access.apply_subscriptions(set()) == 0
    assert repo.persons[0].subscription_blocked is False and repo.commands == []


async def test_subscription_sync_respects_advisory_lock(repo, access):
    repo.lock_free = False
    repo.persons.append(linked_person())
    assert await access.apply_subscriptions({("x", "y")}) == 0 and repo.persons[0].subscription_blocked is False


async def test_bot_outage_changes_nothing(repo, access, monkeypatch):
    monkeypatch.setattr(access_service_module.settings, "BOT_URL", "http://bot")
    repo.devices.append(make_device(1))
    repo.persons.append(linked_person())
    assert await access.sync_subscriptions(FakeAcademy(fail="football")) == 0  # type: ignore[arg-type]
    assert repo.persons[0].subscription_blocked is False and repo.commands == []


async def test_sync_skips_bot_when_nobody_is_linked(repo, access, monkeypatch):
    monkeypatch.setattr(access_service_module.settings, "BOT_URL", "http://bot")
    repo.persons.append(make_person())
    academy = FakeAcademy()
    assert await access.sync_subscriptions(academy) == 0  # type: ignore[arg-type]
    assert academy.calls == []


async def test_create_linked_person_starts_blocked_and_rejects_duplicate_link(repo, access):
    repo.devices.append(make_device(1))
    out = await access.create_person(PersonIn(person_type="student", name=CHILD, ref_phone="87011234567"))
    person = repo.persons[0]
    assert (person.ref_phone, person.ref_name_key) == access_subscription.ref_key(PHONE, CHILD)
    assert out.subscription_blocked is True and out.ref_phone == PHONE
    with pytest.raises(fastapi.HTTPException) as exc:
        await access.create_person(PersonIn(person_type="student", name="  айдан серікұлы", ref_phone=PHONE))
    assert exc.value.status_code == 409


async def test_create_unlinked_person_is_not_blocked(repo, access):
    out = await access.create_person(PersonIn(person_type="student", name="Ali"))
    assert out.subscription_blocked is False and out.ref_phone is None


async def test_subscribed_route_triggers_immediate_sync(monkeypatch):
    from src.api.dependencies.service import get_academy_service
    from src.api.routes import boxing as boxing_routes

    ran: list[bool] = []

    async def fake_sync():
        ran.append(True)

    class Academy:
        async def set_sport_student_subscribed(self, sport, student_id, subscribed):
            return 200, {"ok": True}

    monkeypatch.setattr(boxing_routes, "run_subscription_sync_now", fake_sync)
    monkeypatch.setenv("X_SERVICE_TOKEN", "svc-test-key")
    app = initialize_backend_application()
    app.dependency_overrides[get_academy_service] = lambda: Academy()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        url, body, key = "/api/boxing/students/1/subscribed", {"subscribed": False}, {"X-API-Key": "svc-test-key"}
        response = await client.patch(url, json=body, headers=key)
        assert response.status_code == 200 and ran == [True]

        Academy.set_sport_student_subscribed = lambda self, **kw: _async((404, {"ok": False}))  # type: ignore
        await client.patch(url, json=body, headers=key)
    assert ran == [True]  # a failed bot update does not trigger a sync


async def _async(value):
    return value


# ---- deny reasons (admin sees why the turnstile did not open)
def qr_rtlog(card_no, event=27, pin=0) -> str:
    return (
        f"time=2026-12-01 08:20:00\tpin={pin}\tcardno={card_no}\teventaddr=1\tevent={event}\tinoutstatus=0"
        "\tverifytype=4\tindex=2"
    )


async def _reason(repo, iclock, line) -> str | None:
    await iclock.ingest(make_device(), "rtlog", line)
    return repo.event_rows[-1]["deny_reason"]


async def test_granted_event_has_no_deny_reason(repo, iclock):
    repo.persons.append(make_person())
    assert await _reason(repo, iclock, rtlog()) is None


async def test_blocked_subscription_wins_over_device_code(repo, iclock):
    repo.persons.append(linked_person(blocked=True))
    assert await _reason(repo, iclock, rtlog(event=29)) == zk.DENY_SUBSCRIPTION_BLOCKED


async def test_unknown_face_is_not_recognized_and_unknown_qr_is_invalid(repo, iclock):
    assert await _reason(repo, iclock, rtlog(pin=0, event=27)) == zk.DENY_NOT_RECOGNIZED
    assert await _reason(repo, iclock, qr_rtlog(card_no=1234567890)) == zk.DENY_QR_INVALID


async def test_expired_and_revoked_people(repo, iclock):
    past = datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)
    repo.persons.append(make_person(valid_to=past))
    repo.persons.append(make_person(id=2, pin=7, status="revoked"))
    assert await _reason(repo, iclock, rtlog(event=29)) == zk.DENY_EXPIRED
    assert await _reason(repo, iclock, rtlog(time="08:15:00", pin=7, event=23)) == zk.DENY_REVOKED


async def test_unexplained_refusal_falls_back_to_device_code(repo, iclock):
    repo.persons.append(make_person())
    assert await _reason(repo, iclock, rtlog(event=27)) == zk.DENY_NOT_RECOGNIZED  # device code map
    assert await _reason(repo, iclock, rtlog(time="08:16:00", event=41)) == zk.DENY_DEVICE


def test_rtlog_parser_reads_card_number():
    assert zk.parse_rtlog_line(qr_rtlog(card_no=1234567890)).card_no == 1234567890  # type: ignore[union-attr]
    assert zk.parse_rtlog_line(rtlog()).card_no == 0  # type: ignore[union-attr]


async def test_events_route_passes_refusal_filters(monkeypatch):
    from src.models.db.account import Account

    seen: dict = {}

    class Svc:
        async def events(self, *args):
            seen["args"] = args
            return []

    app = initialize_backend_application()
    app.dependency_overrides[get_current_user] = lambda: Account(role=Role.MANAGER, username="u", email="e@e.kz")
    app.dependency_overrides[get_access_service] = lambda: Svc()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/api/access/events?granted=false&device_id=2")).status_code == 200
    assert seen["args"][-2:] == (False, 2)


# ---- handshake shape (checked against open-source servers verified on real firmware)
def test_config_never_advertises_an_encrypting_protocol_version():
    for block in (zk.access_config_block("abc"), zk.access_push_block("abc")):
        versions = re.findall(r"Push(?:ProtVer|Version)=(\S+)", block)
        assert versions and all(tuple(map(int, v.split("."))) < (3, 1, 1) for v in versions)


def test_unregistered_device_gets_plain_ok_so_it_registers():
    assert zk.access_config_block(None) == "OK" and zk.access_push_block(None) == "OK"


def test_registered_init_reply_and_stable_session():
    block = zk.access_config_block("Uy47fxftP3")
    assert block.startswith("registry=ok\nRegistryCode=Uy47fxftP3\n")
    assert re.search(r"SessionID=(\w+)", block).group(1) == re.search(  # type: ignore[union-attr]
        r"SessionID=(\w+)", zk.access_push_block("Uy47fxftP3")
    ).group(1)


async def test_tabledata_is_acked_with_table_and_count(repo, iclock):
    body = "user uid=1\tcardno=\tpin=5\n\nuser uid=2\tcardno=\tpin=6\n"
    assert await iclock.ingest(make_device(), "tabledata", body, tablename="user") == "user=2"
    assert await iclock.ingest(make_device(), "rtstate", "door=1") == "OK"


async def test_push_route_accepts_get_and_post(repo):
    repo.devices.append(make_device(1, "GOOD"))
    repo.devices[0].registry_code = "Uy47fxftP3"
    app = _iclock_app(repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for method in ("get", "post"):
            response = await client.request(method, "/iclock/push?SN=GOOD")
            assert response.status_code == 200 and "PushVersion=3.0.1" in response.text
