# ZKTeco SpeedFace PUSH Integration: Implementation Report

**Branch:** `feature/zkteco-push` (not committed)
**Spec:** [`zkteco-speedface-push-integration.md`](zkteco-speedface-push-integration.md)
**Date:** 2026-11-30
**Status:** ✅ Approved after review. Covers implementation-plan steps 2–7 plus the report APIs. Not yet run against a real Postgres or a real device.

## Process

| Phase | Agent | Outcome |
|---|---|---|
| 1 | Executor | Built steps 2–7: models, migration, `/iclock/*`, ingestion, presence, command queue, guests, reports, admin CRUD. Added 13 protocol tests. |
| 2 | Tester | Added 129 service and route tests. Found **1 confirmed bug**: a reactivated device kept the faces of people revoked while it was offline. Also found 3 risks. |
| 3 | Executor | Fixed the bug and the risks: per-line savepoints, `last_error` for commands that never got a device reply, no presence update for revoked people. |
| 4 | Approver | **REQUEST CHANGES**: 2 blockers (both about biometric data), 7 should-fix, 8 nits. |
| 5 | Executor | Fixed both blockers, all 7 should-fix items, and nits N1, N3, N5 and N7. |
| 6 | Approver | **APPROVE**. 3 nits remained. The cancelled-command nit was then fixed. |

**Final verification:** 340 unit tests pass and total coverage is 78% (the gate is 63%). Before this work the suite had 190 tests at 72%. `mypy src` reports 14 errors, all of them in `booking`/`bot_status` from before this work; none are in the new files.

---

## What was built

### Data model: migration `e5c3a9b71d24` (down_revision `a41f7c2d9e10`)

| Table | Purpose |
|---|---|
| `access_device` | Terminals: SN (unique), name, direction IN/OUT, protocol `access_push`/`ta_push`, registry_code, `last_seen_at`, attlog_stamp, is_active |
| `access_person` | PIN (unique), type student/guest/staff, platform_ref_id, name, card_no, valid_from/valid_to, face_photo_url, consent_at, status active/revoked/expired |
| `device_person_sync` | Sync state for each device and person: user_synced, face_synced, last_error |
| `device_command` | Outbound queue: kind, payload, status pending/sent/done/failed/cancelled, return_code, attempts |
| `access_event` | Raw and normalised events. Idempotency comes from `uq_access_event_dedup (device_id, pin, event_time, event_code)` |
| `access_presence` | Current IN/OUT state for each person |

### Device-facing PUSH endpoints, mounted at `/iclock` (not under `/api`)

Requests have no user authentication. The device is identified by its SN, which an admin must register first; unknown or inactive SNs get `401`. Every request updates `last_seen_at`. All responses are `text/plain`.

| Endpoint | Behaviour |
|---|---|
| `GET/POST /iclock/cdata` | Handshake: returns the config block (Access PUSH) or the option block (T&A). Ingests `rtlog` and `ATTLOG`. Other tables are acknowledged with `OK`. |
| `POST /iclock/registry`, `POST /iclock/push` | Access PUSH registration (issues a RegistryCode) and the config block |
| `GET /iclock/getrequest` | Returns `C:<id>:<payload>` lines: at most 10 per poll, at most 2 of them face commands |
| `POST /iclock/devicecmd` | `Return=0` marks the command done and sets the sync flag. A negative value marks it failed and stores `return_code` and `last_error`. |
| `GET /iclock/ping` | `OK` |

The PUSH variant is still unknown, so both are supported. The command syntax is chosen from each device's `protocol` field.

### Admin and report API under `/api/access`

| Route | Roles |
|---|---|
| `GET /presence?state=`, `GET /events?person_id&from&to&direction`, `GET /daily?date=`, `GET /devices` (online flag and pending/failed counts) | ADMIN, MANAGER |
| `GET /persons`, `GET /persons/{id}`, `POST /persons`, `PATCH /persons/{id}` | ADMIN, MANAGER |
| `POST/PATCH/DELETE /devices`, `PUT /persons/{id}/photo`, `DELETE /persons/{id}` (revoke) | **ADMIN only**. Only admins can touch biometric data or register devices. |

### Behaviour

- **Fan-out:** every change to a person queues commands for every active device. Upserts run user → userauthorize (Access PUSH only) → face; deletes run in the reverse order.
- **New or reactivated device:** gets a full resync of active people, plus deletes for people who were revoked or expired.
- **Ingestion:** each line runs in its own savepoint, so one bad line is logged and skipped without breaking the batch. `ON CONFLICT DO NOTHING` drops events the device resends. The commit happens before the `OK` / `OK:<n>` reply.
- **Presence:**
  - Updated with a single atomic upsert that only applies when the event is newer than the stored state, so late offline events can't overwrite newer state.
  - Direction comes from `device.direction`.
  - Denied events and events from revoked people are stored but don't change presence.
- **Command queue:**
  - Commands are selected with `FOR UPDATE SKIP LOCKED`, and `attempts` is incremented in SQL.
  - Commands stuck in `sent` for more than 5 minutes are requeued, up to 5 attempts; after that they are marked failed and `last_error` is set.
- **Guests:**
  - PINs are allocated from 900,000,000 to 999,999,999. Students and staff get PINs from 1 to 899,999,999.
  - Each guest gets a random 10-digit `card_no`, which is the QR content.
  - If an insert hits a PIN conflict, it retries up to 3 times; an explicit PIN that conflicts returns 409, as does an exhausted range.
- **Background jobs** (an asyncio loop started at app startup):
  - Every 5 minutes, guests past `valid_to` are marked expired and deletes are queued.
  - Every night at 03:00 Almaty time, a reconcile requeues anything still unsynced. It skips faces the device rejected until a new photo is uploaded.
- **Photos:**
  - Uploaded as base64 JSON through `PUT /persons/{id}/photo`. They are validated as JPEG and at most 200 KB, and `consent_at` must be set first.
  - Stored in `access_photos/<pin>.jpg`, which is gitignored and not publicly served.
  - **Base64 is never stored in `device_command`.** The face command is built from the file when it is sent.
  - Revoking or expiring a person cancels any pending face commands, and the photo file is deleted only after the commit succeeds.
  - Photo content is never logged.

---

## Files

**New:** all paths are under `backend/`.
- `src/models/db/access.py`
- `src/models/schemas/access.py`
- `src/repository/crud/access.py`
- `src/services/zkteco_protocol.py`: pure parsers, command builders, and the ⚠ verify constants
- `src/services/iclock.py`: device-facing logic
- `src/services/access.py`: admin logic, fan-out, background jobs, reports
- `src/api/routes/iclock.py`
- `src/api/routes/access.py`
- `src/repository/migrations/versions/2026_11_30_1000-e5c3a9b71d24_access_control.py`
- `tests/unit_tests/test_access_push.py`
- `tests/unit_tests/test_access_services.py`

**Modified:**
- `src/main.py`: mounts `/iclock` and starts the maintenance loop
- `src/api/endpoints.py`
- `src/api/dependencies/service.py`
- `src/repository/base.py`
- `src/models/db/__init__.py`
- `.gitignore`

---

## Before go-live

### ⚠ Confirm against the vendor PUSH protocol PDF

All of these are constants in `src/services/zkteco_protocol.py`:
- Which PUSH variant our firmware uses: Access PUSH or T&A. Set `protocol` on each device to match.
- The success event codes, `ACCESS_SUCCESS_CODES` and `TA_SUCCESS_CODES`, both `{0}` for now. Every non-zero event code is currently stored as denied.
- The config and option block contents, and the exact registry handshake response.
- `encode_zk_time`, the StartTime/EndTime formula.
- The syntax of every command string.
- The photo size limit, `MAX_PHOTO_BYTES = 200 KB`.

### Deliberately deferred (track these)

**Security:**
- Rate limiting on `getrequest` per SN.
- Encrypting photos at rest (required by spec §9).
- Checking the Comm Key or registry code on each request, as a second factor alongside the SN.
- Hiding SQL parameters from logs and turning off loguru's `diagnose`.

**Functionality:**
- Forwarding a face template enrolled on one terminal to the other terminal (spec §7.2).
- `Format=1` photo-by-URL.
- QR image generation (the API returns `card_no`).
- Resizing photos (Pillow is not installed).
- Alerts when a device goes offline.
- Anomaly reports.
- Reboot and set-time commands.

### Known limitations

- A PATCH request can't clear `valid_from` or `valid_to` back to null. Set a date far in the future instead. Consent can't be cleared either; to withdraw consent, revoke the person.
- The query fetches up to 50 pending commands but sends at most 10 per poll. This is harmless because polls from the same device are serialised.

### Recommended next steps

1. Run `alembic upgrade head` inside Docker, then run one smoke test against real Postgres. The unit tests use fake repositories, so `ON CONFLICT … WHERE`, `SKIP LOCKED` and the savepoint retry have not been exercised for real.
2. Get the protocol PDF and firmware version (spec §12), then adjust the constants.
3. Register both terminals with `POST /api/access/devices`, using each device's SN, direction and protocol. Then point the devices at `https://<domain>/iclock`.
4. Work through the test checklist in spec §11 on the real hardware.
