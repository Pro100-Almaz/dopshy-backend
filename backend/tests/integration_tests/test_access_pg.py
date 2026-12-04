"""Real-Postgres tests for the access-control SQL. Skipped unless TEST_DATABASE_URL is set, e.g.

    TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test pytest tests/integration_tests/test_access_pg.py

Each test builds its own schema (search_path), so parallel xdist workers do not collide.
"""

import datetime
import os
import uuid

import pytest
import sqlalchemy
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession, create_async_engine

from src.models.db.access import AccessDevice, AccessEventRejected, AccessPerson, AccessPresence, DevicePersonSync
from src.models.schemas.access import PersonIn
from src.repository.base import Base  # noqa: F401  (registers every model)
from src.repository.crud.access import AccessCRUDRepository, GUEST_PIN_START, PinRangeExhausted
from src.repository.table import Base as TableBase
from src.services import zkteco_protocol as zk
from src.services.access import AccessService
from src.services.iclock import IClockService

DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set")

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
async def maker():
    schema = f"t_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as conn:
        await conn.execute(sqlalchemy.text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(TableBase.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()
    async with admin.begin() as conn:
        await conn.execute(sqlalchemy.text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin.dispose()


@pytest.fixture
async def session(maker) -> AsyncSession:
    async with maker() as s:
        yield s


@pytest.fixture
async def repo(session) -> AccessCRUDRepository:
    return AccessCRUDRepository(session)


async def _device(repo, sn="SN1", direction="IN", protocol=zk.TA_PUSH) -> AccessDevice:
    device = AccessDevice(sn=sn, name=sn, direction=direction, protocol=protocol)
    await repo.add(device)
    return device


async def _person(repo, pin=1, **kw) -> AccessPerson:
    person = AccessPerson(pin=pin, person_type="student", name=f"P{pin}", **kw)
    await repo.add(person)
    return person


def _event(device, person, t, code=0):
    return dict(
        device_id=device.id,
        person_id=person.id,
        pin=person.pin,
        event_time=t,
        direction="IN",
        verify_type=15,
        event_code=code,
        granted=True,
        raw="x",
    )


async def test_insert_event_dedups_on_conflict(repo):
    device, person = await _device(repo), await _person(repo)
    first = await repo.insert_event(**_event(device, person, NOW))
    again = await repo.insert_event(**_event(device, person, NOW))
    other = await repo.insert_event(**_event(device, person, NOW + datetime.timedelta(seconds=1)))
    assert first is not None and again is None and other is not None
    await repo.commit()
    count = await repo.async_session.scalar(sqlalchemy.text("SELECT count(*) FROM access_event"))
    assert count == 2


async def test_upsert_presence_older_event_does_not_overwrite(repo):
    device, person = await _device(repo), await _person(repo)
    new_id = await repo.insert_event(**_event(device, person, NOW))
    old_id = await repo.insert_event(**_event(device, person, NOW - datetime.timedelta(hours=1)))
    await repo.upsert_presence(person.id, "IN", new_id, NOW)
    await repo.upsert_presence(person.id, "OUT", old_id, NOW - datetime.timedelta(hours=1))
    presence = await repo.async_session.get(AccessPresence, person.id)
    assert (presence.state, presence.last_event_id, presence.updated_at) == ("IN", new_id, NOW)
    newer_id = await repo.insert_event(**_event(device, person, NOW + datetime.timedelta(hours=1)))
    await repo.upsert_presence(person.id, "OUT", newer_id, NOW + datetime.timedelta(hours=1))
    await repo.async_session.refresh(presence)
    assert presence.state == "OUT"


async def test_mark_sent_increments_attempts_in_sql(repo):
    device = await _device(repo)
    cmd = await repo.enqueue(device.id, None, "user_upsert", "x")
    await repo.commit()
    await repo.mark_sent([cmd.id], NOW)
    await repo.mark_sent([cmd.id], NOW)
    await repo.async_session.refresh(cmd)
    assert (cmd.status, cmd.attempts, cmd.sent_at) == ("sent", 2, NOW)


async def test_pending_commands_requeues_stale_and_exhausts_to_failed_with_last_error(repo):
    device, person = await _device(repo), await _person(repo)
    await repo.reset_sync(device.id, person.id, face_synced=False)
    stale = await repo.enqueue(device.id, person.id, "user_upsert", "a")
    exhausted = await repo.enqueue(device.id, person.id, "face_upsert", "b")
    fresh = await repo.enqueue(device.id, person.id, "user_upsert", "c")
    old = NOW - datetime.timedelta(minutes=10)
    for cmd, attempts, sent_at in ((stale, 2, old), (exhausted, 5, old), (fresh, 1, NOW)):
        cmd.status, cmd.attempts, cmd.sent_at = "sent", attempts, sent_at
    await repo.commit()

    pending = await repo.pending_commands(device.id, NOW)
    assert [c.id for c in pending] == [stale.id]
    await repo.commit()
    for cmd in (stale, exhausted, fresh):
        await repo.async_session.refresh(cmd)
    assert (stale.status, exhausted.status, fresh.status) == ("pending", "failed", "sent")
    sync = await repo.async_session.get(DevicePersonSync, (device.id, person.id))
    assert sync.last_error == "face_upsert failed (no response from device)"


async def test_pending_commands_skip_locked_rows_held_by_another_worker(maker):
    async with maker() as setup:
        r = AccessCRUDRepository(setup)
        device = await _device(r)
        for payload in "ab":
            await r.enqueue(device.id, None, "user_upsert", payload)
        await r.commit()
        device_id = device.id
    async with maker() as worker_a, maker() as worker_b:
        got_a = await AccessCRUDRepository(worker_a).pending_commands(device_id, NOW)  # holds FOR UPDATE locks
        got_b = await AccessCRUDRepository(worker_b).pending_commands(device_id, NOW)
        assert len(got_a) == 2 and got_b == []
        await worker_a.rollback()
        assert len(await AccessCRUDRepository(worker_b).pending_commands(device_id, NOW)) == 2


async def test_ingest_bad_line_rolls_back_alone_and_is_dead_lettered(repo):
    device = await _device(repo)
    await _person(repo, pin=100245)
    await repo.commit()
    huge = "99999999999999999999"  # overflows BIGINT -> asyncpg DataError inside the savepoint
    body = "\n".join(
        [
            "100245\t2026-12-01 08:00:00\t0\t15\t0\t0",
            f"{huge}\t2026-12-01 08:00:01\t0\t15\t0\t0",
            "not a line",
            "100245\t2026-12-01 08:00:02\t0\t15\t0\t0",
        ]
    )
    assert await IClockService(repo).ingest(device, "ATTLOG", body) == "OK:2"
    events = await repo.async_session.scalar(sqlalchemy.text("SELECT count(*) FROM access_event"))
    rejected = list((await repo.async_session.execute(sqlalchemy.select(AccessEventRejected))).scalars())
    assert events == 2
    assert sorted(r.raw.split("\t")[0] for r in rejected) == sorted([huge, "not a line"])
    assert all(r.device_id == device.id and r.table_name == "ATTLOG" and r.error for r in rejected)


async def test_create_person_retries_after_pin_integrity_error(repo):
    await _person(repo, pin=1)
    await repo.commit()
    real_next_pin, calls = repo.next_pin, []

    async def racing_next_pin(guest):
        calls.append(guest)
        return 1 if len(calls) == 1 else await real_next_pin(guest)  # first attempt loses the race

    repo.next_pin = racing_next_pin  # type: ignore[method-assign]
    out = await AccessService(repo).create_person(PersonIn(person_type="student", name="New"))
    assert len(calls) == 2 and out.pin == 2


async def test_create_person_explicit_pin_conflict_is_409(repo):
    import fastapi

    await _person(repo, pin=5)
    await repo.commit()
    with pytest.raises(fastapi.HTTPException) as exc:
        await AccessService(repo).create_person(PersonIn(person_type="student", name="Dup", pin=5))
    assert exc.value.status_code == 409


async def test_integrity_error_class_is_what_the_savepoint_raises(repo):
    await _person(repo, pin=7)
    with pytest.raises(IntegrityError):
        async with repo.savepoint():
            await _person(repo, pin=7)


async def test_next_pin_ranges(repo):
    assert await repo.next_pin(guest=False) == 1
    assert await repo.next_pin(guest=True) == GUEST_PIN_START
    await _person(repo, pin=41)
    await _person(repo, pin=GUEST_PIN_START + 9)
    assert await repo.next_pin(guest=False) == 42  # guest PINs do not move the student counter
    assert await repo.next_pin(guest=True) == GUEST_PIN_START + 10


async def test_next_pin_raises_when_range_is_full(repo):
    await _person(repo, pin=GUEST_PIN_START - 1)
    with pytest.raises(PinRangeExhausted):
        await repo.next_pin(guest=False)
    await _person(repo, pin=999_999_999)
    with pytest.raises(PinRangeExhausted):
        await repo.next_pin(guest=True)


async def test_advisory_lock_is_exclusive_across_sessions_until_commit(maker):
    key = 0x7E570001
    async with maker() as a, maker() as b:
        assert await AccessCRUDRepository(a).try_advisory_xact_lock(key) is True
        assert await AccessCRUDRepository(b).try_advisory_xact_lock(key) is False
        await a.commit()
        assert await AccessCRUDRepository(b).try_advisory_xact_lock(key) is True


async def test_hand_written_migration_upgrades_and_downgrades_on_real_postgres():
    import importlib.util
    import pathlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = next(
        pathlib.Path(__file__).resolve().parents[2].glob("src/repository/migrations/versions/*e5c3a9b71d24*.py")
    )
    spec = importlib.util.spec_from_file_location("access_migration", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    schema = f"m_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    async with create_async_engine(DATABASE_URL).begin() as conn:
        await conn.execute(sqlalchemy.text(f'CREATE SCHEMA "{schema}"'))

    def run(sync_conn, fn):
        with Operations.context(MigrationContext.configure(sync_conn)):
            fn()

    def tables(sync_conn):
        return set(sqlalchemy.inspect(sync_conn).get_table_names(schema=schema))

    try:
        async with engine.begin() as conn:
            await conn.run_sync(run, module.upgrade)
            tables_after_upgrade = await conn.run_sync(tables)
            assert "access_event_rejected" in tables_after_upgrade and "access_presence" in tables_after_upgrade
            await conn.run_sync(run, module.downgrade)
            assert await conn.run_sync(tables) == set()
    finally:
        await engine.dispose()
        async with create_async_engine(DATABASE_URL).begin() as conn:
            await conn.execute(sqlalchemy.text(f'DROP SCHEMA "{schema}" CASCADE'))


async def test_event_feed_has_person_name_deny_reason_and_filters(repo):
    device, person = await _device(repo), await _person(repo)
    await repo.insert_event(**_event(device, person, NOW))
    denied = dict(_event(device, person, NOW + datetime.timedelta(seconds=5), code=29), granted=False)
    await repo.insert_event(**denied, deny_reason="subscription_blocked")
    unknown = dict(_event(device, person, NOW + datetime.timedelta(seconds=9), code=27), person_id=None, pin=0)
    await repo.insert_event(**dict(unknown, granted=False), deny_reason="not_recognized")
    await repo.commit()

    feed = await repo.list_events(None, None, None, None, 10, 0)
    assert [(e.deny_reason, name) for e, name in feed] == [
        ("not_recognized", None),
        ("subscription_blocked", "P1"),
        (None, "P1"),
    ]
    refusals = await repo.list_events(None, None, None, None, 10, 0, granted=False, device_id=device.id)
    assert len(refusals) == 2 and all(not e.granted for e, _ in refusals)
    assert await repo.list_events(None, None, None, None, 10, 0, device_id=device.id + 99) == []
