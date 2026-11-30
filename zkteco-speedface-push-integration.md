# ZKTeco SpeedFace-V5L[QR] + TS1000 Plus — PUSH (ADMS) Integration Spec

Target: add face-ID access control and entry/exit tracking to our existing backend.
Site: Astana, ul. Syganak 6F — 2 × SpeedFace-V5L[QR] terminals, 2 × TS1000 Plus tripod turnstiles (1 entry lane, 1 exit lane).

> **Verify before coding.** The device user manual only covers on-device settings. The HTTP wire format comes from ZKTeco's separate **PUSH protocol document**. There are two firmware variants:
>
> - **Access-Control PUSH** (also called "Security PUSH" / BioSecurity)
> - **T&A PUSH** (also called "iclock")
>
> Request the official PDF for our exact firmware version from the supplier (IDM PARTNER) or ZKTeco Kazakhstan. Check the variant on the device under *Menu → System → Device Type Setting → Communication protocol*. The endpoint shapes below follow those documents, but field names and codes must be confirmed against our firmware. Items marked **⚠ verify** are the most likely to differ.

---

## 1. Scope

| # | Feature | Summary |
|---|---------|---------|
| F1 | Face registration | Admin uploads a photo of a student or guest in our platform. The backend pushes user + face to **both** terminals. Guests get an expiry date, or a QR code instead of a face. |
| F2 | Entry/exit tracking | Terminals push every verification event in real time. The backend stores events, derives IN/OUT from the device, and maintains "who is inside now". |

Out of scope for v1:

- Device-level anti-passback (needs Wiegand link between terminals)
- Temperature and mask features
- ZKBioSecurity software

---

## 2. Architecture

```
 ┌──────────────┐  HTTPS (device-initiated)  ┌──────────────────────────────┐
 │ Terminal IN  │ ─────────────────────────► │  Our backend                 │
 │ SN=AAAA…     │ ◄───────────────────────── │  /iclock/* PUSH module       │
 └──────┬───────┘   commands in responses    │  ├─ device registry          │
        │ relay                              │  ├─ command queue            │
 ┌──────▼───────┐                            │  ├─ event ingestion          │
 │ Turnstile IN │                            │  └─ presence service         │
 └──────────────┘                            │                              │
 ┌──────────────┐                            │  Admin UI / REST API         │
 │ Terminal OUT │ ─────────────────────────► │  (students, guests, reports) │
 │ SN=BBBB…     │ ◄───────────────────────── │                              │
 └──────┬───────┘                            └──────────────────────────────┘
 ┌──────▼───────┐
 │ Turnstile OUT│
 └──────────────┘
```

How the pieces interact:

- The **terminal is always the HTTP client.** Our server never connects to the device, so no port forwarding is needed at the school, and NAT is fine.
- **Commands are delivered by polling.** We enqueue a command; the device picks it up on its next `getrequest` poll (every ~2–10 s) and reports the result via `devicecmd`.
- **The terminal opens the turnstile itself** via its relay when verification succeeds. Our backend is not in the critical path, so the gate keeps working if our server is down. Events are buffered on the device and re-sent later.

---

## 3. Device configuration (per terminal)

| Menu path | Setting | Value |
|---|---|---|
| COMM. → Ethernet | IP / DHCP | Static IP (or DHCP reservation), working gateway + DNS |
| COMM. → Cloud Server Setting | Enable Domain Name | ON if using a domain (recommended) |
| | Server Address | `push.our-platform.kz` (example) |
| | Server Port | `443` (or a dedicated port, e.g. `8443`) |
| | HTTPS | ON |
| COMM. → PC Connection | Comm Key | Non-zero value (record it per device) |
| System → Date/Time | Timezone | Asia/Almaty, UTC+5 (Kazakhstan uses a single zone since 2024). Enable NTP if available. |
| System → Device Type Setting | Device Type | Access control terminal |
| Access Control → Options | Gate Control Mode | **ON** |
| | Door Lock Delay | 3–5 s (time the turnstile stays released) |
| | Verification Mode | Password/Card/Face/Palm (allows face for students, QR/card for guests) |
| System → Camera Mode | | "Save on successful verification" (optional, for audit photos) |
| User Mgt. | Super Admin | Create at least one admin so the menu is locked |

After setup, record each device's **serial number** (*System Info → Device Info*) and register it in our DB with its direction.

---

## 4. Data model (PostgreSQL example — adapt to our ORM)

```sql
-- Terminals
CREATE TABLE devices (
  id            BIGSERIAL PRIMARY KEY,
  sn            TEXT UNIQUE NOT NULL,          -- device serial number
  name          TEXT NOT NULL,                 -- "Entry lane"
  direction     TEXT NOT NULL CHECK (direction IN ('IN','OUT')),
  protocol      TEXT,                          -- 'access_push' | 'ta_push'
  firmware      TEXT,
  registry_code TEXT,                          -- issued during registration (Access PUSH)
  last_seen_at  TIMESTAMPTZ,
  attlog_stamp  TEXT,                          -- last acknowledged stamp (T&A PUSH)
  is_active     BOOLEAN NOT NULL DEFAULT TRUE
);

-- People known to the access system
CREATE TABLE access_persons (
  id              BIGSERIAL PRIMARY KEY,
  pin             BIGINT UNIQUE NOT NULL,      -- device user ID, 1–9 digits
  person_type     TEXT NOT NULL CHECK (person_type IN ('student','guest','staff')),
  platform_ref_id BIGINT,                      -- FK to our existing students/users table
  name            TEXT NOT NULL,               -- ≤ 31 chars on device
  card_no         BIGINT,                      -- used for guest QR codes
  valid_from      TIMESTAMPTZ,
  valid_to        TIMESTAMPTZ,                 -- NULL = no expiry
  face_photo_url  TEXT,
  consent_at      TIMESTAMPTZ,                 -- biometric consent (parent's, for minors)
  status          TEXT NOT NULL DEFAULT 'active'  -- active | revoked | expired
);

-- Desired vs actual state per device
CREATE TABLE device_person_sync (
  device_id   BIGINT REFERENCES devices(id),
  person_id   BIGINT REFERENCES access_persons(id),
  user_synced BOOLEAN NOT NULL DEFAULT FALSE,
  face_synced BOOLEAN NOT NULL DEFAULT FALSE,
  last_error  TEXT,
  PRIMARY KEY (device_id, person_id)
);

-- Outbound command queue
CREATE TABLE device_commands (
  id           BIGSERIAL PRIMARY KEY,          -- used as the C:<id>: command ID
  device_id    BIGINT REFERENCES devices(id),
  person_id    BIGINT REFERENCES access_persons(id),
  kind         TEXT NOT NULL,                  -- user_upsert | face_upsert | user_delete | ...
  payload      TEXT NOT NULL,                  -- exact command line sent to device
  status       TEXT NOT NULL DEFAULT 'pending',-- pending | sent | done | failed
  return_code  INT,
  attempts     INT NOT NULL DEFAULT 0,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at      TIMESTAMPTZ,
  done_at      TIMESTAMPTZ
);
CREATE INDEX ON device_commands (device_id, status, id);

-- Raw + normalized events
CREATE TABLE access_events (
  id           BIGSERIAL PRIMARY KEY,
  device_id    BIGINT REFERENCES devices(id),
  person_id    BIGINT REFERENCES access_persons(id),  -- NULL if unknown PIN
  pin          BIGINT,
  event_time   TIMESTAMPTZ NOT NULL,            -- device local time converted from UTC+5
  direction    TEXT NOT NULL,                   -- from devices.direction
  verify_type  INT,                             -- face / card / QR / ...
  event_code   INT,                             -- success / denied / ...
  granted      BOOLEAN NOT NULL,
  raw          TEXT NOT NULL,                   -- original line, for debugging
  received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (device_id, pin, event_time, event_code) -- idempotency (device re-sends)
);

-- Current presence
CREATE TABLE presence (
  person_id     BIGINT PRIMARY KEY REFERENCES access_persons(id),
  state         TEXT NOT NULL CHECK (state IN ('IN','OUT')),
  last_event_id BIGINT REFERENCES access_events(id),
  updated_at    TIMESTAMPTZ NOT NULL
);
```

### PIN allocation

| Range | Use |
|---|---|
| `1 … 899 999 999` | Students and staff (for example, reuse our student ID if it is numeric and ≤ 9 digits) |
| `900 000 000 … 999 999 999` | Guests (never reused within 1 year) |

---

## 5. PUSH server endpoints

General rules for all endpoints:

- Mount everything under `/iclock/`.
- Requests and responses are `text/plain` (UTF-8). Fields are separated by **TAB** (`\t`), records by **newline**.
- Responses must be short and exact. Usually the body is just `OK`.
- Always identify the device via the `SN` query parameter. Reject unknown or inactive SNs with `401` or an empty response, and log them for onboarding.
- Update `devices.last_seen_at` on every request. This is the device-online indicator.

### 5.1 Variant A — Access-Control PUSH (Security PUSH) ⚠ verify

| # | Request (device → us) | Our response |
|---|---|---|
| 1 | `GET /iclock/cdata?SN=…&options=all&pushver=…` | If the device has no registry code yet: respond so it registers. Otherwise return the config block below. |
| 2 | `POST /iclock/registry?SN=…` (body: device params) | `RegistryCode=<random 10 chars>` — store it in `devices.registry_code` |
| 3 | `POST /iclock/push?SN=…` | Config block (below) |
| 4 | `POST /iclock/cdata?SN=…&table=rtlog` | `OK` after the events are persisted |
| 5 | `POST /iclock/cdata?SN=…&table=rtstate` | `OK` (door/relay state, optional) |
| 6 | `POST /iclock/cdata?SN=…&table=tabledata&tablename=…` | `OK` (user/biophoto uploads from on-device enrollment) |
| 7 | `GET /iclock/getrequest?SN=…` | Pending commands, or `OK` if there are none |
| 8 | `POST /iclock/devicecmd?SN=…` | `OK` |
| 9 | `GET /iclock/ping?SN=…` | `OK` |

Config block:

```
RegistryCode=Uy47fxftP3
ServerVersion=3.0.1
ServerName=ADMS
PushProtVer=3.1.2
ErrorDelay=60
RequestDelay=3
TransTimes=00:00;14:00
TransInterval=1
TransTables=User Transaction
Realtime=1
SessionID=<random>
TimeoutSec=10
```

Example `rtlog` body (one line per event):

```
time=2026-12-01 08:14:03	pin=100245	cardno=0	eventaddr=1	event=0	inoutstatus=0	verifytype=15	index=812
```

### 5.2 Variant B — T&A PUSH (iclock) ⚠ verify

| # | Request (device → us) | Our response |
|---|---|---|
| 1 | `GET /iclock/cdata?SN=…&options=all&pushver=…` | Option block (below) |
| 2 | `POST /iclock/cdata?SN=…&table=ATTLOG&Stamp=…` | `OK:<count>` after the events are persisted; store `Stamp` |
| 3 | `POST /iclock/cdata?SN=…&table=OPERLOG&Stamp=…` | `OK:<count>` (user/biodata changes made on the device) |
| 4 | `POST /iclock/cdata?SN=…&table=BIODATA` | `OK` |
| 5 | `GET /iclock/getrequest?SN=…` | Pending commands, or `OK` |
| 6 | `POST /iclock/devicecmd?SN=…` | `OK` |

Option block:

```
GET OPTION FROM: <SN>
ATTLOGStamp=<last stored stamp or None>
OPERLOGStamp=9999
ATTPHOTOStamp=None
ErrorDelay=30
Delay=5
TransTimes=00:00;14:00
TransInterval=1
TransFlag=TransData AttLog OpLog EnrollUser ChgUser UserPic BioPhoto
TimeZone=5
Realtime=1
Encrypt=None
```

Example `ATTLOG` body (tab-separated, one line per event):

```
100245	2026-12-01 08:14:03	0	15	0	0
PIN     TIME                STATUS VERIFY WORKCODE RESERVED
```

### 5.3 Command format (both variants)

Commands are returned from `getrequest`, one per line, prefixed with `C:<command_id>:`. `command_id` = `device_commands.id`. Send at most ~10 commands per poll. Face photos are large, so send **1–2 face commands per poll**.

| Purpose | Access PUSH ⚠ verify | T&A PUSH ⚠ verify |
|---|---|---|
| Upsert user | `DATA UPDATE user CardNo=<card>\tPin=<pin>\tPassword=\tGroup=0\tStartTime=<t>\tEndTime=<t>\tName=<name>\tPrivilege=0` | `DATA UPDATE USERINFO PIN=<pin>\tName=<name>\tPri=0\tPasswd=\tCard=<card>\tGrp=1` |
| Grant door access | `DATA UPDATE userauthorize Pin=<pin>\tAuthorizeTimezoneId=1\tAuthorizeDoorId=1\tDevID=1` | — (not needed) |
| Upsert face from photo | `DATA UPDATE biophoto PIN=<pin>\tType=9\tSize=<len(base64)>\tContent=<base64 jpg>\tFormat=0\tUrl=\tPostBackTmpFlag=0` | `DATA UPDATE BIOPHOTO PIN=<pin>\tType=9\tSize=<len(base64)>\tContent=<base64 jpg>\tFormat=0\tUrl=\tPostBackTmpFlag=0` |
| Delete face | `DATA DELETE biophoto Pin=<pin>\tType=9` | `DATA DELETE BIOPHOTO PIN=<pin>\tType=9` |
| Delete user | `DATA DELETE user Pin=<pin>` (also send `DATA DELETE userauthorize Pin=<pin>`) | `DATA DELETE USERINFO PIN=<pin>` |
| Reboot | `CONTROL DEVICE 03000000` | `REBOOT` |
| Set time | `SET OPTIONS DateTime=<encoded>` | `SET OPTION DateTime=…` |

Notes:

- `Type=9` = visible-light face. The device extracts the template from the photo itself.
- **`Format=1` + `Url=`** lets the device download the photo from a URL instead of receiving base64. This is lighter on the poll response. The URL must be reachable from the school network, should be short-lived and signed, and must use plain JPG. ⚠ verify support on our firmware.
- **`StartTime`/`EndTime` (Access PUSH)** use ZKTeco's encoded time. `0` means "no limit". ⚠ verify the formula in the protocol doc:
  `((year-2000)*12*31 + (month-1)*31 + (day-1)) * 86400 + hour*3600 + minute*60 + second`
- **Tabs and newlines** inside names must be stripped. Names are cut to 31 chars.

`devicecmd` result body (one or more lines):

```
ID=1042&Return=0&CMD=DATA UPDATE
```

`Return=0` = success. A negative value = failure: store `return_code` and mark the command `failed`. Typical face failures are "no face detected", "face too small" and "duplicate face". Expose these in the admin UI so the admin can upload a better photo.

---

## 6. Command queue logic

```
enqueue(device, kind, payload)          -> status = pending

on GET /iclock/getrequest?SN=X:
    requeue: commands with status=sent AND sent_at < now() - 5 min AND attempts < 5  -> pending
    cmds = SELECT * FROM device_commands
           WHERE device_id = X AND status = 'pending'
           ORDER BY id LIMIT 10              -- max 2 of kind face_upsert
    mark cmds: status = sent, sent_at = now(), attempts += 1
    respond: join("C:{id}:{payload}" for cmd in cmds, "\n")  or  "OK"

on POST /iclock/devicecmd?SN=X:
    for each line: parse ID, Return
        Return == 0 -> status = done; update device_person_sync flags
        else        -> status = failed, return_code = Return; set sync.last_error
    respond "OK"
```

Rules:

- **Fan-out is mandatory.** Every person change enqueues commands for **every active device**. Otherwise a student could enter but not exit.
- **Ordering per person:** user upsert → userauthorize → face upsert. Delete in reverse.
- **New device or factory reset:** run a "full resync" job that enqueues every active person for that device.
- **Nightly reconciliation job:** re-enqueue anything with `user_synced = false` or `face_synced = false`.

---

## 7. Flow F1 — Registering faces

### 7.1 Student (photo upload in our platform)

1. The admin opens the student profile and uploads a photo. The backend validates it:
   - JPG, a single frontal face, no mask or sunglasses
   - Reasonable size (for example, ≤ 200 KB, face ≥ ~200 px wide). ⚠ verify the exact limits in the protocol doc.
   - Resize and re-encode server-side.
2. Check that `consent_at` is set. For minors this must be **parental consent**, as required by the Kazakhstan personal data law for biometrics.
3. Upsert the `access_persons` row and allocate a PIN.
4. For each device, enqueue: user upsert → userauthorize (Access PUSH) → face upsert.
5. The UI shows the per-device sync status from `device_person_sync`: "Synced to Entry ✓ / Exit ✓" or the error.

### 7.2 Student (enrolled on the terminal itself)

Use this as a fallback when a photo from the platform fails.

1. Create the person in the platform first, so the PIN exists. Sync the user (no face).
2. An admin enrolls the face on the terminal: *User Mgt. → Edit user → Face*.
3. The device uploads the face template:
   - Access PUSH: `tabledata`
   - T&A PUSH: `BIODATA` / `OPERLOG`
4. The backend stores the template and **forwards it to the other terminal** using the same command with the template data. ⚠ verify the template-forward command for our firmware. Templates are algorithm-version specific, so both terminals must run the same firmware.

### 7.3 Guest

| Option | How | When to use |
|---|---|---|
| **QR code (recommended)** | Allocate a guest PIN plus a unique numeric `card_no`. Sync the user with `CardNo=<card_no>` (no face). Generate a QR code whose content is the card number, and send it by SMS/email/WhatsApp. The terminal's QR reader treats it as a card. | One-time or short visits. No biometrics are stored. ⚠ test with our firmware: static QR content = card number per manual §15.4. |
| Face with expiry | Same as the student flow, plus `valid_to`. Use `StartTime`/`EndTime` on the device (Access PUSH), **and** enqueue a delete when the visit expires. | Recurring guests (parents, contractors). |

Expiry job (every 5 min):

- `access_persons WHERE valid_to < now() AND status = 'active'` → set `status = 'expired'`.
- Enqueue face delete + user delete on all devices.

### 7.4 Revocation (student leaves, consent withdrawn)

1. Set `status = 'revoked'`.
2. Enqueue deletes on all devices.
3. Delete the stored photo and templates from our storage, following our retention policy.

---

## 8. Flow F2 — Entry/exit tracking

On `POST /iclock/cdata?table=rtlog` (Access PUSH) or `table=ATTLOG` (T&A PUSH):

```
device = lookup by SN
for each line in body:
    parse pin, time, event_code, verify_type
    event_time = parse(time) as Asia/Almaty (UTC+5) -> store as timestamptz
    granted    = event_code in SUCCESS_CODES         -- ⚠ verify codes; 0 = normal verify/open
    INSERT INTO access_events (...) ON CONFLICT DO NOTHING   -- device re-sends after outages
    if inserted AND granted AND person found:
        upsert presence(person_id, state = device.direction, last_event_id, updated_at = event_time)
            -- only if event_time > existing updated_at (late/offline events must not overwrite newer state)
        emit domain event "person.entered" / "person.left"
respond OK (Access PUSH) / OK:<n> (T&A PUSH) — only AFTER the DB commit
```

Key points:

- **Direction comes from `devices.direction`**, not from the device's `inoutstatus`/`STATUS` field.
- **Idempotency.** The device stores events locally and re-sends anything not acknowledged. Never fail the whole batch because one line is bad: log the line and continue.
- **Denied events** (unknown face, expired guest) are stored too, with `granted = false`. They are useful for security review.
- **Anomaly flags** (no hardware anti-passback in v1):
  - Two consecutive INs or OUTs for the same person
  - IN with no OUT by end of day
  - Expose these in reports. Optionally auto-reset presence to OUT at night.
- **Verification ≠ passage.** An event means the turnstile was *released*, not that the person walked through. If true passage is required, check with the installer whether the TS1000 Plus controller has a passage-confirmation output that can be wired to the terminal's sensor/aux input.

### Reports and APIs to expose on our platform

| Endpoint (ours) | Returns |
|---|---|
| `GET /api/access/presence?state=IN` | Who is inside now |
| `GET /api/access/events?person_id=&from=&to=&direction=` | Entry/exit history |
| `GET /api/access/daily?date=` | First IN / last OUT per student, absentees |
| `GET /api/access/devices` | Online status (`last_seen_at` < 2 min), pending/failed command counts |
| Webhook / notification | "Your child entered at 08:14" (optional) |

---

## 9. Security

- **HTTPS only**, with a valid certificate. The device must trust the CA; ⚠ verify whether it accepts Let's Encrypt chains, and test.
- **Allowlist by SN.** Unknown SNs are logged and rejected, never auto-trusted.
- **Optional IP allowlist** for the school's public IP on `/iclock/*`.
- **Put `/iclock/*` on a separate route/service.** It has no user auth, so keep it isolated from the main API.
- **Rate-limit** `getrequest` per SN, since a misconfigured device may poll aggressively.
- **Protect biometric data:**
  - Encrypt photos at rest, with access restricted to admins.
  - Never log base64 photo content.
  - Store consent and enforce retention and deletion.

---

## 10. Hardware / installation notes (confirm with supplier before purchase)

- **Terminal power.** The manual specifies **DC 12 V** power (commonly 12 V / 3 A for this model). It does not mention PoE. Use a proper 12 V PSU per terminal, or confirm PoE support for our exact SKU.
- **Turnstile power.** The specification lists 12 V 2 A PoE splitters for the turnstiles. Tripod turnstiles like the TS1000 Plus are normally mains-powered through their own unit. Confirm the actual power requirement.
- **Wiring.** The terminal's lock relay (NO/COM) goes to the turnstile controller's dry-contact input for the corresponding direction. Confirm who wires this and that Gate Control Mode is ON.
- **Exit button (REX).** It goes to the exit lane's turnstile or terminal exit-button input. Presses are not person-attributed, so they create no presence events.
- **Network.** Both terminals need outbound access to our server's domain/port. The UPS/battery in the spec should cover the switch and terminals.

---

## 11. Implementation plan

| Step | Deliverable | Done when |
|---|---|---|
| 1 | Get the official PUSH protocol doc + firmware version from supplier | Variant (A/B) confirmed |
| 2 | DB migrations (section 4) | Tables exist |
| 3 | `/iclock/*` module: handshake, registry, ping, `getrequest`/`devicecmd` with an empty queue | Device shows "connected" icon; `last_seen_at` updates |
| 4 | Event ingestion + presence | A test face on the device appears in `access_events` with the correct direction |
| 5 | Command queue + user upsert/delete | A user created in the platform appears on both devices |
| 6 | Face upsert from photo + error handling | A photo uploaded in the platform → the person passes the turnstile |
| 7 | Guests: QR card + expiry job | A guest QR opens the gate until `valid_to`, then is rejected |
| 8 | Admin UI: sync status, device health, reports | |
| 9 | Reconciliation job, full resync, monitoring/alerts (device offline > 5 min) | |

### Test checklist

- [ ] Device registers and stays online for 24 h (no reconnect loops).
- [ ] Network cable unplugged for 30 min → events made offline arrive later with no duplicates, and presence is not overwritten by older events.
- [ ] 500-student bulk sync completes without timeouts; failed photos are reported.
- [ ] A duplicate face (same person, two PINs) is rejected and surfaced in the UI.
- [ ] An expired guest is denied, and the denial is logged.
- [ ] Deleting a person removes them from both devices.
- [ ] Device clock drift: periodic `SET OPTIONS DateTime` or NTP.
- [ ] Factory reset of one device → full resync restores all users and faces.

---

## 12. Open questions for the supplier / ZKTeco

1. Firmware version and PUSH variant (Access PUSH vs T&A PUSH) on the delivered units. Request the matching protocol PDF.
2. Is `BIOPHOTO` (enroll from photo) enabled on this firmware? What are the size and resolution limits?
3. Is `Format=1` (photo URL) supported?
4. Does the static QR = card-number mode work without ZKBioSecurity?
5. What is the face capacity of the delivered units? Check under *System Info → Device Capacity*.
6. What are the power requirements for the terminal and the TS1000 Plus? Who does the relay-to-turnstile wiring?
