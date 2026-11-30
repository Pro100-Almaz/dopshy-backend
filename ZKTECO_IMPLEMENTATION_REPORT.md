# ZKTeco SpeedFace PUSH Integration: Implementation Report

**Branch:** `feature/zkteco-push`, pushed and CI green
**Spec:** [`zkteco-speedface-push-integration.md`](zkteco-speedface-push-integration.md)
**Date:** 2026-11-30
**Status:** ✅ Approved after 3 review rounds. **Ready for a real-hardware test, not yet for go-live.** See [Before go-live](#before-go-live).

## Process

| Phase | Agent | Outcome |
|---|---|---|
| 1 | Executor | Built steps 2–7: models, migration, `/iclock/*`, ingestion, presence, command queue, guests, reports, admin CRUD. |
| 2 | Tester | Added 129 tests. Found a bug: a reactivated device kept the faces of people revoked while it was offline. Also flagged 3 risks. |
| 3 | Executor | Fixed the bug and all 3 risks. |
| 4 | Approver | **REQUEST CHANGES.** 2 blockers about biometric data: a manager could register a device and pull every face photo, and photos stayed in the command queue after a revoke. Also 7 should-fix items. |
| 5 | Executor | Fixed the blockers, all 7 should-fix items and 4 nits. |
| 6 | Approver | **APPROVE.** |
| 7 | External review, then executor | Go-live hardening: IP allowlist, encryption at rest, resizing, dead-letter table, advisory locks, Postgres integration tests. The integration tests caught one more bug: the person lookup ran outside the per-line savepoint. |
| 8 | Approver | **APPROVE**, with no blockers. I then applied 4 of its nits: formats limited to JPEG/PNG/WEBP, a 16 MP pixel cap, a separate error for a wrong key, and atomic photo writes. |

**CI fixes along the way:** CI was already failing before this work. It now installs from `poetry.lock`, the same as the Dockerfile, uses Python 3.13 and runs `mypy src`. The old flake8 and mypy errors are fixed. Postgres-backed integration tests now run in CI.

**Final verification:**
- 356 unit tests pass.
- With `TEST_DATABASE_URL` set, 13 more integration tests run against real Postgres 16, for 369 in total. They include the migration upgrade and downgrade.
- `mypy src` is clean.
- Total coverage is 82%. Per module:

| Module | Coverage |
|---|---|
| `zkteco_protocol` | 95% |
| `photo_crypto` | 100% |
| `routes/iclock` | 89% |
| `iclock` | 86% |
| `services/access` | 81% |
| `routes/access` | 78% |
| `crud/access` | 60% (the list and report queries have no tests) |

---

## What was built

### Data model: migration `e5c3a9b71d24` (down_revision `a41f7c2d9e10`)

| Table | Purpose |
|---|---|
| `access_device` | Terminals. Columns: SN (unique), name, direction IN/OUT, protocol `access_push`/`ta_push`, registry_code, `last_seen_at`, attlog_stamp, is_active |
| `access_person` | People. Columns: PIN (unique), type student/guest/staff, platform_ref_id, name, card_no (unique), valid_from/valid_to, encrypted photo path, consent_at, status active/revoked/expired |
| `device_person_sync` | Sync state for each device and person: user_synced, face_synced, last_error |
| `device_command` | Outbound queue. Statuses: pending/sent/done/failed/cancelled. **It never stores photo content.** |
| `access_event` | Events, deduplicated by `uq_access_event_dedup (device_id, pin, event_time, event_code)` |
| `access_event_rejected` | Dead-letter table: raw lines that failed to parse or insert, kept so they can be replayed after a parser fix |
| `access_presence` | Current IN/OUT state for each person |

### Device-facing PUSH endpoints, mounted at `/iclock` at the domain root

Requests have no user authentication. Each request passes two checks:
1. **IP allowlist** (`ICLOCK_ALLOWED_IPS`, IPs or CIDRs). Any other address gets 403.
2. **Registered SN.** An unknown or inactive SN gets 401 and is logged.

Every request updates `last_seen_at`, and all responses are `text/plain`.

| Endpoint | Behaviour |
|---|---|
| `GET/POST /iclock/cdata` | Handshake: config block for Access PUSH, option block for T&A. Ingests `rtlog` and `ATTLOG`. Other tables are acknowledged with `OK`. |
| `POST /iclock/registry`, `POST /iclock/push` | Access PUSH registration and config |
| `GET /iclock/getrequest` | Returns `C:<id>:<payload>` lines, at most 10 per poll and at most 2 of them face commands. Face payloads are decrypted and built when sent. |
| `POST /iclock/devicecmd` | `Return=0` means done. A negative value means failed, and `return_code` and `last_error` are stored. |
| `GET /iclock/ping` | Returns `OK` |

We don't yet know which PUSH variant the firmware uses, so both are supported. Command syntax is chosen per device from its `protocol` field.

### Admin and report API under `/api/access`

| Route | Roles |
|---|---|
| `GET /presence`, `GET /events`, `GET /daily`, `GET /devices` (online status and command counts) | ADMIN, MANAGER |
| `GET/POST/PATCH /persons` | ADMIN, MANAGER |
| `POST/PATCH/DELETE /devices`, `PUT /persons/{id}/photo`, `DELETE /persons/{id}` (revoke), `GET /rejected-events` | **ADMIN only** |

### Behaviour

- **Fan-out.** Every change to a person is queued for every active device, in the order user, then userauthorize (Access PUSH only), then face. Deletes run in reverse. A new or reactivated device gets a full resync, plus deletes for anyone revoked or expired in the meantime.
- **Ingestion.** Each line runs in its own savepoint. A bad line goes to `access_event_rejected` without failing the batch. Resent events are deduplicated, and the commit happens before the `OK` reply.
- **Presence.** Updated with a single atomic upsert that only applies newer events, so late offline events can't overwrite it. Direction comes from the device. Denied events and events for revoked people are stored but don't change presence.
- **Command queue.**
  - Polls take commands with `FOR UPDATE SKIP LOCKED`, and attempts are counted in SQL.
  - A command left in `sent` for more than 5 minutes is requeued, up to 5 times. After that it is marked failed and `last_error` is set.
- **Guests.** PINs run from 900,000,000 to 999,999,999. The `card_no` (the QR content) is a random number from 1,000,000,000 to 4,294,967,295, which fits 32-bit firmware. PIN races retry, and when the range is exhausted the API returns 409.
- **Background jobs.**
  - An asyncio loop runs them, guarded by a Postgres advisory lock so they stay safe with several workers or replicas.
  - Every 5 minutes, guests past their expiry are deleted from the devices.
  - At 03:00 Almaty time, a reconcile run re-sends anything still unsynced. It skips faces the device rejected until a new photo is uploaded.
- **Photos.**
  - Uploaded as base64, at most 10 MB, 16 megapixels, and JPEG, PNG or WEBP.
  - Processing: EXIF rotation applied, resized to at most 640 px on the longest side, and re-encoded as JPEG of 200 KB or less (Pillow).
  - Stored **Fernet-encrypted** as `access_photos/<pin>.jpg.enc` and written atomically. `consent_at` must be set before upload.
  - With no key configured, upload returns 503 and face commands fail with a clear error.
  - On revoke or expiry, pending face commands are cancelled and the file is deleted after the commit.
- **Logging.** Loguru runs with `diagnose=False`, so stack traces never print local variables. Photo content is never logged.

---

## Files

**New** (paths are under `backend/`):
- `src/models/db/access.py`
- `src/models/schemas/access.py`
- `src/repository/crud/access.py`
- `src/services/zkteco_protocol.py`: parsers, command builders and the ⚠ verify constants
- `src/services/iclock.py`: device-facing logic
- `src/services/access.py`: admin logic, fan-out, jobs and reports
- `src/services/photo_crypto.py`: Fernet encryption
- `src/api/routes/iclock.py`, `src/api/routes/access.py`
- The `e5c3a9b71d24` migration
- `tests/unit_tests/test_access_push.py`, `tests/unit_tests/test_access_services.py`
- `tests/integration_tests/test_access_pg.py`

**Modified:**
- `src/main.py`: mounts `/iclock`, configures logging and starts the maintenance loop
- `src/api/endpoints.py`, `src/api/dependencies/service.py`, `src/repository/base.py`, `src/models/db/__init__.py`
- `src/config/settings/base.py`
- `pyproject.toml` and `poetry.lock`: added `pillow` and `cryptography`
- `.env.example`, `.gitignore`
- `.github/workflows/ci-backend.yaml`

---

## Before go-live

### Production configuration (required)

Put these in the production `.env`:

```bash
# Photo encryption key. Without it, photo upload is disabled. Generate it once, back it up,
# and never change it without re-encrypting the photos:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
ACCESS_PHOTO_KEY=<key>

# The school's public IP or IPs. If left empty, any IP is accepted and a warning is logged at startup.
ICLOCK_ALLOWED_IPS=<school public IP>
```

The edge nginx lives in the bot project, so make these changes there:

```nginx
location /iclock/ {
    allow <school public IP>;
    deny all;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_pass http://backend_app:8000;
}
```

- **Path.** `/iclock` must reach the backend at the root, with no path prefix.
- **Body size.** Set `client_max_body_size` to about 15M, since photo uploads can be up to 10 MB of base64.
- **Backups.** `access_photos/` sits on the host bind mount `./backend/`. Include it in host backups, together with `ACCESS_PHOTO_KEY`. The photos can't be decrypted without that key.

### Device setup (spec §3)

- Under *COMM. → Cloud Server Setting*, enter **only** the domain `api.dopsy.kz` and port `443`, with HTTPS on. The device adds `/iclock/...` itself.
- Register each terminal with `POST /api/access/devices`, giving its SN (from *System Info*), its direction, and the protocol shown under *Device Type Setting → Communication protocol*.

### ⚠ Confirm against the vendor PUSH protocol PDF

These values live in `src/services/zkteco_protocol.py` and are currently best guesses:
- The PUSH variant.
- The success event codes. Currently `{0}`; T&A ATTLOG lines are always treated as granted.
- The config and option blocks, and the registry handshake.
- The `encode_zk_time` formula.
- The exact syntax of each command.
- The card number range (32-bit) and the 200 KB photo limit.

### Remaining items, not blockers

- **Spoofed client IP from inside the server.** The IP check trusts `X-Real-IP`, which is safe from the internet because nginx overwrites it. A process on the host, or a container on the `shared` network, could still forge it. The nginx `allow`/`deny` block is the primary control; a stricter app-side check would need a trusted-proxies setting.
- **Registry code / Comm Key check.** Not done; it depends on the protocol PDF.
- **Device-offline alerts** (spec step 9). Cheap to build and worth doing early. For now, `GET /api/access/devices` shows each device's `online` status.
- **Retention.** `access_event_rejected` has no retention limit.
- **Key rotation.** There's no key-rotation path; `MultiFernet` would add one.
- **Not built yet:**
  - Forwarding templates between terminals (§7.2)
  - `Format=1` photos by URL
  - QR image generation (the API returns `card_no`)
  - Anomaly reports
  - Reboot and set-time commands
- **T&A guest expiry window.** T&A devices have no StartTime/EndTime, so an expired guest can still get in until the next expiry run and device poll. If the device is offline, they can get in until it reconnects.
- **PATCH can't clear dates.** A PATCH can't clear `valid_from` or `valid_to`; use a far-future date instead.

### Next steps

1. Merge, then run `alembic upgrade head` in the production container.
2. Set `ACCESS_PHOTO_KEY` and `ICLOCK_ALLOWED_IPS`, and apply the nginx block above.
3. Get the protocol PDF and firmware version (spec §12) and adjust the constants.
4. Register both terminals and run the hardware checklist in spec §11.
