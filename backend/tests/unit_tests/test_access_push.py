import base64
import contextlib
import datetime

import fastapi
import pytest

from src.models.db.access import AccessDevice, AccessPerson, AccessPresence, DeviceCommand
from src.services import zkteco_protocol as zk
from src.services.access import decode_photo
from src.services.iclock import IClockService

RTLOG = "time=2026-12-01 08:14:03\tpin=100245\tcardno=0\teventaddr=1\tevent=0\tinoutstatus=0\tverifytype=15\tindex=812"
ATTLOG = "100245\t2026-12-01 08:14:03\t0\t15\t0\t0"


def test_parse_rtlog_line():
    event = zk.parse_rtlog_line(RTLOG)
    assert event is not None
    assert (event.pin, event.event_code, event.verify_type) == (100245, 0, 15)
    assert event.event_time == datetime.datetime(2026, 12, 1, 3, 14, 3, tzinfo=datetime.timezone.utc)  # UTC+5 -> UTC
    assert zk.parse_rtlog_line("  ") is None
    with pytest.raises(KeyError):
        zk.parse_rtlog_line("pin=1")


def test_parse_attlog_line():
    event = zk.parse_attlog_line(ATTLOG)
    assert event is not None
    assert (event.pin, event.event_code, event.verify_type) == (100245, 0, 15)
    assert event.event_time.utcoffset() == datetime.timedelta(hours=5)
    with pytest.raises(ValueError):
        zk.parse_attlog_line("abc\tnot-a-time")


def test_parse_devicecmd_body():
    body = "ID=1042&Return=0&CMD=DATA UPDATE\nID=1043&Return=-1002&CMD=DATA UPDATE\ngarbage\nID=x&Return=0"
    assert zk.parse_devicecmd_body(body) == [(1042, 0), (1043, -1002)]


def test_user_commands_by_protocol():
    kwargs = dict(pin=7, name="Ali\tBek\nX", card_no=555, valid_from=None, valid_to=None)
    access = zk.user_upsert_commands(zk.ACCESS_PUSH, **kwargs)
    assert [k for k, _ in access] == ["user_upsert", "userauthorize_upsert"]
    assert access[0][1] == (
        "DATA UPDATE user CardNo=555\tPin=7\tPassword=\tGroup=0\tStartTime=0\tEndTime=0\tName=Ali Bek X\tPrivilege=0"
    )
    assert access[1][1].startswith("DATA UPDATE userauthorize Pin=7\t")
    ta = zk.user_upsert_commands(zk.TA_PUSH, **kwargs)
    assert ta == [("user_upsert", "DATA UPDATE USERINFO PIN=7\tName=Ali Bek X\tPri=0\tPasswd=\tCard=555\tGrp=1")]


def test_face_and_delete_commands():
    kind, payload = zk.face_upsert_command(zk.ACCESS_PUSH, pin=7, photo_b64="QUJD")
    assert kind == "face_upsert"
    assert payload == "DATA UPDATE biophoto PIN=7\tType=9\tSize=4\tContent=QUJD\tFormat=0\tUrl=\tPostBackTmpFlag=0"
    assert zk.face_upsert_command(zk.TA_PUSH, pin=7, photo_b64="QUJD")[1].startswith("DATA UPDATE BIOPHOTO PIN=7")
    assert [k for k, _ in zk.delete_commands(zk.ACCESS_PUSH, pin=7)] == [
        "face_delete",
        "userauthorize_delete",
        "user_delete",
    ]
    assert [p for _, p in zk.delete_commands(zk.TA_PUSH, pin=7)] == [
        "DATA DELETE BIOPHOTO PIN=7\tType=9",
        "DATA DELETE USERINFO PIN=7",
    ]


def test_encode_zk_time():
    assert zk.encode_zk_time(None) == 0
    t = datetime.datetime(2026, 12, 1, 8, 0, 0, tzinfo=zk.DEVICE_TZ)
    assert zk.encode_zk_time(t) == ((26 * 12 * 31) + 11 * 31) * 86400 + 8 * 3600


def _cmds(*kinds: str) -> list[DeviceCommand]:
    return [DeviceCommand(id=i, kind=k) for i, k in enumerate(kinds, start=1)]


def test_pick_batch_caps_total_at_ten():
    assert len(zk.pick_batch(_cmds(*["user_upsert"] * 15))) == 10


def test_pick_batch_caps_faces_at_two_and_keeps_order():
    batch = zk.pick_batch(_cmds("user_upsert", "face_upsert", "face_upsert", "face_upsert", "user_upsert"))
    assert [c.id for c in batch] == [1, 2, 3]  # stops at the 3rd face rather than skipping past it


class FakeRepo:
    def __init__(self) -> None:
        self.people = {100245: AccessPerson(id=1, pin=100245, status="active")}
        self.events: set[tuple] = set()
        self.presence: dict[int, AccessPresence] = {}
        self.pending: list[DeviceCommand] = []
        self.commits = 0

    async def get_person_by_pin(self, pin):
        return self.people.get(pin)

    async def insert_event(self, **v):
        key = (v["device_id"], v["pin"], v["event_time"], v["event_code"])
        if key in self.events:
            return None
        self.events.add(key)
        return len(self.events)

    async def upsert_presence(self, person_id, state, event_id, event_time):
        current = self.presence.get(person_id)
        if current is None:
            self.presence[person_id] = AccessPresence(
                person_id=person_id, state=state, last_event_id=event_id, updated_at=event_time
            )
        elif current.updated_at < event_time:
            current.state, current.last_event_id, current.updated_at = state, event_id, event_time

    async def mark_sent(self, command_ids, sent_at):
        for c in self.pending:
            if c.id in command_ids:
                c.status, c.sent_at, c.attempts = "sent", sent_at, c.attempts + 1

    def savepoint(self):
        return contextlib.nullcontext()

    async def commit(self):
        self.commits += 1

    async def pending_commands(self, device_id, now):
        return self.pending


def _device(direction: str = "IN", protocol: str = zk.TA_PUSH) -> AccessDevice:
    return AccessDevice(id=1, sn="SN1", direction=direction, protocol=protocol)


def _line(time: str, pin: int = 100245) -> str:
    return f"{pin}\t2026-12-01 {time}\t0\t15\t0\t0"


async def test_ingest_is_idempotent_and_skips_bad_lines():
    repo = FakeRepo()
    service = IClockService(repo)  # type: ignore[arg-type]
    body = "\n".join([_line("08:00:00"), "garbage line", _line("08:00:00")])
    assert await service.ingest(_device(), "ATTLOG", body, stamp="42") == "OK:2"
    assert len(repo.events) == 1
    assert repo.presence[1].state == "IN"
    assert repo.commits == 1


async def test_presence_ignores_older_events():
    repo = FakeRepo()
    service = IClockService(repo)  # type: ignore[arg-type]
    await service.ingest(_device("IN"), "ATTLOG", _line("09:00:00"))
    await service.ingest(_device("OUT"), "ATTLOG", _line("08:00:00"))  # late, offline-buffered
    assert repo.presence[1].state == "IN"
    await service.ingest(_device("OUT"), "ATTLOG", _line("10:00:00"))
    assert repo.presence[1].state == "OUT"
    assert repo.presence[1].updated_at == datetime.datetime(2026, 12, 1, 5, 0, 0, tzinfo=datetime.timezone.utc)


async def test_rtlog_unknown_pin_stored_without_presence():
    repo = FakeRepo()
    service = IClockService(repo)  # type: ignore[arg-type]
    line = RTLOG.replace("pin=100245", "pin=999")
    assert await service.ingest(_device(protocol=zk.ACCESS_PUSH), "rtlog", line) == "OK"
    assert len(repo.events) == 1 and not repo.presence


async def test_getrequest_formats_and_marks_sent():
    repo = FakeRepo()
    repo.pending = [DeviceCommand(id=5, kind="user_upsert", payload="DATA X", attempts=0)]
    service = IClockService(repo)  # type: ignore[arg-type]
    assert await service.getrequest(_device()) == "C:5:DATA X"
    assert (repo.pending[0].status, repo.pending[0].attempts) == ("sent", 1)
    repo.pending = []
    assert await service.getrequest(_device()) == "OK"


def test_decode_photo_validation():
    jpeg = b"\xff\xd8\xff" + b"0" * 10
    assert decode_photo(base64.b64encode(jpeg).decode()) == jpeg
    for bad in ("!!!", base64.b64encode(b"PNG").decode(), base64.b64encode(jpeg + b"0" * 210_000).decode()):
        with pytest.raises(fastapi.HTTPException):
            decode_photo(bad)
