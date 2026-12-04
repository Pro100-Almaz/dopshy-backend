"""Pure ZKTeco PUSH helpers: inbound parsers and outbound command builders. No I/O."""

import dataclasses
import datetime
import functools
import hashlib
import ipaddress
import secrets
import urllib.parse

from src.models.db.access import DeviceCommand

ACCESS_PUSH = "access_push"
TA_PUSH = "ta_push"

DEVICE_TZ = datetime.timezone(datetime.timedelta(hours=5))  # Asia/Almaty, UTC+5, no DST
DEVICE_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

ACCESS_SUCCESS_CODES = frozenset({0})  # verify against protocol doc: 0 = normal verify/open
TA_SUCCESS_CODES = frozenset({0})  # verify against protocol doc: ATTLOG only carries successful verifications

MAX_COMMANDS_PER_POLL = 10
MAX_FACE_COMMANDS_PER_POLL = 2
NAME_MAX_LEN = 31

# Config returned to Access PUSH devices. PushProtVer must stay 3.0.1: a server advertising 3.1.1+ makes the
# device switch to encrypted communication (/iclock/exchange), which we do not implement; the lower of the
# device's pushver and ours is used. Shape follows open-source servers verified on real firmware.
PUSH_PROT_VER = "3.0.1"
_ACCESS_BLOCK_TAIL = (
    "ErrorDelay=60\nRequestDelay=3\nTransTimes=00:00;14:00\nTransInterval=1\nTransTables=User Transaction\n"
    "Realtime=1\nTimeoutSec=10"
)
ACCESS_CONFIG_BLOCK = f"ServerVersion=3.0.1\nServerName=ADMS\nPushProtVer={PUSH_PROT_VER}\n{_ACCESS_BLOCK_TAIL}"
ACCESS_PUSH_BLOCK = f"ServerVersion=3.0.1\nServerName=ADMS\nPushVersion={PUSH_PROT_VER}\n{_ACCESS_BLOCK_TAIL}"
# verify against protocol doc: option block returned to T&A devices
TA_OPTION_BLOCK = (
    "OPERLOGStamp=9999\nATTPHOTOStamp=None\nErrorDelay=30\nDelay=5\nTransTimes=00:00;14:00\nTransInterval=1\n"
    "TransFlag=TransData AttLog OpLog EnrollUser ChgUser UserPic BioPhoto\nTimeZone=5\nRealtime=1\nEncrypt=None"
)

FACE_KINDS = frozenset({"face_upsert"})

# Why a pass was refused, shown to the admin. Our own data decides first (it knows about subscriptions);
# the device's event code is the fallback.
DENY_SUBSCRIPTION_BLOCKED = "subscription_blocked"
DENY_EXPIRED = "expired"
DENY_REVOKED = "revoked"
DENY_NOT_RECOGNIZED = "not_recognized"
DENY_QR_INVALID = "qr_invalid"
DENY_DEVICE = "device_denied"  # refused for a reason we cannot name; see event_code
# Access PUSH rtlog denial codes. verify against protocol doc
ACCESS_DENY_CODES = {27: DENY_NOT_RECOGNIZED, 29: DENY_EXPIRED}


@dataclasses.dataclass(frozen=True)
class ParsedEvent:
    pin: int
    event_time: datetime.datetime
    event_code: int
    verify_type: int | None
    raw: str
    card_no: int = 0  # card / static-QR number presented (rtlog only); 0 = none


def parse_device_time(value: str) -> datetime.datetime:
    return datetime.datetime.strptime(value.strip(), DEVICE_TIME_FORMAT).replace(tzinfo=DEVICE_TZ)


def parse_rtlog_line(line: str) -> ParsedEvent | None:
    """``time=..\\tpin=..\\tevent=..\\tverifytype=..`` -> event; blank line -> None; bad line -> ValueError."""
    if not line.strip():
        return None
    fields = dict(part.split("=", 1) for part in line.strip().split("\t") if "=" in part)
    verify = fields.get("verifytype")
    return ParsedEvent(
        pin=int(fields.get("pin") or 0),
        event_time=parse_device_time(fields["time"]),
        event_code=int(fields.get("event", 0)),
        verify_type=int(verify) if verify else None,
        raw=line.strip(),
        card_no=int(fields.get("cardno") or 0),
    )


def parse_attlog_line(line: str) -> ParsedEvent | None:
    """``PIN\\tTIME\\tSTATUS\\tVERIFY\\t...`` -> event (event_code 0: ATTLOG only logs successes)."""
    if not line.strip():
        return None
    cols = line.strip("\r\n").split("\t")
    return ParsedEvent(
        pin=int(cols[0]),
        event_time=parse_device_time(cols[1]),
        event_code=0,
        verify_type=int(cols[3]) if len(cols) > 3 and cols[3] else None,
        raw=line.strip(),
    )


def parse_devicecmd_body(body: str) -> list[tuple[int, int]]:
    """``ID=1042&Return=0&CMD=DATA UPDATE`` lines -> [(command_id, return_code)]; malformed lines skipped."""
    results: list[tuple[int, int]] = []
    for line in body.splitlines():
        params = dict(urllib.parse.parse_qsl(line.strip()))
        try:
            results.append((int(params["ID"]), int(params["Return"])))
        except (KeyError, ValueError):
            continue
    return results


def is_granted(protocol: str, event_code: int) -> bool:
    return event_code in (ACCESS_SUCCESS_CODES if protocol == ACCESS_PUSH else TA_SUCCESS_CODES)


def deny_reason(
    granted: bool,
    event: ParsedEvent,
    person_found: bool,
    person_status: str | None = None,
    subscription_blocked: bool = False,
    valid_to: datetime.datetime | None = None,
) -> str | None:
    if granted:
        return None
    if not person_found:
        return DENY_QR_INVALID if event.card_no else DENY_NOT_RECOGNIZED
    if subscription_blocked:
        return DENY_SUBSCRIPTION_BLOCKED
    if person_status == "revoked":
        return DENY_REVOKED
    if person_status == "expired" or (valid_to is not None and valid_to < event.event_time):
        return DENY_EXPIRED
    return ACCESS_DENY_CODES.get(event.event_code, DENY_DEVICE)


def new_registry_code() -> str:
    return secrets.token_urlsafe(8)[:10]


def _session_id(registry_code: str) -> str:
    """Stable per registration, so the device sees the same session across requests."""
    return hashlib.sha256(f"session:{registry_code}".encode()).hexdigest()[:16]


def access_config_block(registry_code: str | None) -> str:
    """Init reply (GET cdata?options=all): plain OK until registered, which makes the device POST /iclock/registry."""
    if not registry_code:
        return "OK"
    return f"registry=ok\nRegistryCode={registry_code}\n{ACCESS_CONFIG_BLOCK}\nSessionID={_session_id(registry_code)}"


def access_push_block(registry_code: str | None) -> str:
    """POST /iclock/push reply. A 404 or empty reply here makes the device loop back to registration."""
    if not registry_code:
        return "OK"
    return f"{ACCESS_PUSH_BLOCK}\nSessionID={_session_id(registry_code)}"


def tabledata_ack(tablename: str, body: str) -> str:
    """tabledata uploads are acknowledged as ``<tablename>=<count>``; a bare OK makes the device resend."""
    return f"{tablename}={sum(1 for line in body.splitlines() if line.strip())}"


def ta_option_block(sn: str, attlog_stamp: str | None) -> str:
    return f"GET OPTION FROM: {sn}\nATTLOGStamp={attlog_stamp or 'None'}\n{TA_OPTION_BLOCK}"


# EndTime for a person without an active subscription: they stay enrolled, so the device reports
# "outside validity" instead of "unknown face". Must stay after 2000-01-01, whose encoding is 0 = no limit.
BLOCKED_VALID_TO = datetime.datetime(2001, 1, 1, tzinfo=DEVICE_TZ)


def encode_zk_time(value: datetime.datetime | None) -> int:
    """ZKTeco encoded time in device-local time; 0 = no limit."""
    # verify against protocol doc
    if value is None:
        return 0
    t = value.astimezone(DEVICE_TZ)
    return (
        ((t.year - 2000) * 12 * 31 + (t.month - 1) * 31 + (t.day - 1)) * 86400
        + t.hour * 3600
        + t.minute * 60
        + t.second
    )


def clean_name(name: str) -> str:
    return " ".join(name.split())[:NAME_MAX_LEN]  # strips tabs/newlines, device limit 31 chars


def user_upsert_commands(
    protocol: str,
    *,
    pin: int,
    name: str,
    card_no: int | None,
    valid_from: datetime.datetime | None,
    valid_to: datetime.datetime | None,
) -> list[tuple[str, str]]:
    card = card_no or ""
    name = clean_name(name)
    if protocol == ACCESS_PUSH:
        return [
            (
                "user_upsert",
                f"DATA UPDATE user CardNo={card}\tPin={pin}\tPassword=\tGroup=0\t"
                f"StartTime={encode_zk_time(valid_from)}\tEndTime={encode_zk_time(valid_to)}\tName={name}\tPrivilege=0",
            ),
            (
                "userauthorize_upsert",
                f"DATA UPDATE userauthorize Pin={pin}\tAuthorizeTimezoneId=1\tAuthorizeDoorId=1\tDevID=1",
            ),
        ]
    return [("user_upsert", f"DATA UPDATE USERINFO PIN={pin}\tName={name}\tPri=0\tPasswd=\tCard={card}\tGrp=1")]


def face_upsert_command(protocol: str, *, pin: int, photo_b64: str) -> tuple[str, str]:
    table = "biophoto" if protocol == ACCESS_PUSH else "BIOPHOTO"
    return (
        "face_upsert",
        f"DATA UPDATE {table} PIN={pin}\tType=9\tSize={len(photo_b64)}\tContent={photo_b64}\t"
        "Format=0\tUrl=\tPostBackTmpFlag=0",
    )


def delete_commands(protocol: str, *, pin: int) -> list[tuple[str, str]]:
    """Reverse of upsert order: face -> userauthorize -> user."""
    if protocol == ACCESS_PUSH:
        return [
            ("face_delete", f"DATA DELETE biophoto Pin={pin}\tType=9"),
            ("userauthorize_delete", f"DATA DELETE userauthorize Pin={pin}"),
            ("user_delete", f"DATA DELETE user Pin={pin}"),
        ]
    return [
        ("face_delete", f"DATA DELETE BIOPHOTO PIN={pin}\tType=9"),
        ("user_delete", f"DATA DELETE USERINFO PIN={pin}"),
    ]


def pick_batch(commands: list[DeviceCommand]) -> list[DeviceCommand]:
    """Take commands in order up to the poll limits; stop (not skip) at the first face command over the cap."""
    batch: list[DeviceCommand] = []
    faces = 0
    for cmd in commands:
        if len(batch) >= MAX_COMMANDS_PER_POLL:
            break
        if cmd.kind in FACE_KINDS:
            if faces >= MAX_FACE_COMMANDS_PER_POLL:
                break
            faces += 1
        batch.append(cmd)
    return batch


@functools.cache
def parse_allowlist(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Comma-separated IPs/CIDRs -> networks. Raises ValueError on a bad entry."""
    return tuple(ipaddress.ip_network(part.strip(), strict=False) for part in raw.split(",") if part.strip())


def ip_allowed(ip: str | None, raw_allowlist: str) -> bool:
    """Empty allowlist allows everyone."""
    networks = parse_allowlist(raw_allowlist)
    if not networks:
        return True
    try:
        address = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    return any(address in network for network in networks)
