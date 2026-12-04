import re
import typing

import fastapi
import fastapi.routing
import loguru

from src.api.dependencies.repository import get_repository
from src.api.dependencies.service import get_iclock_service
from src.config.manager import settings
from src.models.db.access import AccessDevice
from src.repository.crud.access import AccessCRUDRepository
from src.services import zkteco_protocol as zk
from src.services.iclock import IClockService, now

# Field values that carry biometric data (face photos, templates) in either PUSH variant.
_BIOMETRIC_FIELD = re.compile(r"(?i)\b(Content|Tmp|Template|Photo|Url)=[^\t\r\n&]*")
_DEBUG_LOG_MAX_CHARS = 4000


def redact_wire(text: str) -> str:
    """Strip biometric field values and cap the length, so raw traffic is safe to log."""
    redacted = _BIOMETRIC_FIELD.sub(lambda m: f"{m.group(1)}=<redacted {len(m.group(0)) - len(m.group(1)) - 1}B>", text)
    if len(redacted) > _DEBUG_LOG_MAX_CHARS:
        return redacted[:_DEBUG_LOG_MAX_CHARS] + f"...<{len(redacted) - _DEBUG_LOG_MAX_CHARS} more chars>"
    return redacted


class WireLoggingRoute(fastapi.routing.APIRoute):
    """Logs raw device traffic when ICLOCK_DEBUG_LOG is on, including requests rejected by SN/IP checks."""

    def get_route_handler(self) -> typing.Callable[[fastapi.Request], typing.Coroutine[typing.Any, typing.Any, fastapi.Response]]:
        handler = super().get_route_handler()

        async def logged(request: fastapi.Request) -> fastapi.Response:
            if not settings.ICLOCK_DEBUG_LOG:
                return await handler(request)
            body = (await request.body()).decode("utf-8", errors="replace")  # cached; handlers can still read it
            head = f"{request.method} {request.url.path}?{request.url.query} from {client_ip(request)}"
            loguru.logger.info(f"iclock wire >> {redact_wire(head)}\n{redact_wire(body)}")
            try:
                response = await handler(request)
            except fastapi.HTTPException as exc:
                loguru.logger.info(f"iclock wire << {exc.status_code} {exc.detail}")
                raise
            out = bytes(response.body).decode("utf-8", errors="replace")
            loguru.logger.info(f"iclock wire << {response.status_code}\n{redact_wire(out)}")
            return response

        return logged


router = fastapi.APIRouter(prefix="/iclock", tags=["iclock"], include_in_schema=False, route_class=WireLoggingRoute)


def _text(body: str) -> fastapi.Response:
    return fastapi.Response(content=body, media_type="text/plain")


def client_ip(request: fastapi.Request) -> str | None:
    """X-Real-IP, then the first X-Forwarded-For hop, then the socket peer.

    Trusting the headers is safe only because the backend is reachable solely through the edge nginx.
    """
    real = request.headers.get("X-Real-IP")
    if real:
        return real.strip()
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


async def get_device(
    request: fastapi.Request,
    SN: str = fastapi.Query(...),
    access_repo: AccessCRUDRepository = fastapi.Depends(get_repository(repo_type=AccessCRUDRepository)),
) -> AccessDevice:
    """Allowlist by SN: unknown or inactive terminals are rejected and logged, never auto-trusted."""
    ip = client_ip(request)
    if not zk.ip_allowed(ip, settings.ICLOCK_ALLOWED_IPS):
        loguru.logger.warning(f"iclock: rejected IP {ip!r} (not in ICLOCK_ALLOWED_IPS)")
        raise fastapi.HTTPException(status_code=fastapi.status.HTTP_403_FORBIDDEN, detail="IP not allowed.")
    device = await access_repo.get_device_by_sn(SN)
    if device is None or not device.is_active:
        loguru.logger.warning(f"iclock: rejected unknown/inactive SN {SN[:64]!r}")
        raise fastapi.HTTPException(status_code=fastapi.status.HTTP_401_UNAUTHORIZED, detail="Unknown device.")
    device.last_seen_at = now()  # committed by the service method that handles the request
    return device


@router.get("/cdata")
async def cdata_get(
    device: AccessDevice = fastapi.Depends(get_device), service: IClockService = fastapi.Depends(get_iclock_service)
) -> fastapi.Response:
    return _text(await service.handshake(device))


@router.post("/cdata")
async def cdata_post(
    request: fastapi.Request,
    device: AccessDevice = fastapi.Depends(get_device),
    service: IClockService = fastapi.Depends(get_iclock_service),
) -> fastapi.Response:
    body = (await request.body()).decode("utf-8", errors="replace")
    table = request.query_params.get("table", "")
    params = request.query_params
    return _text(
        await service.ingest(device, table, body, stamp=params.get("Stamp"), tablename=params.get("tablename"))
    )


@router.post("/registry")
async def registry(
    device: AccessDevice = fastapi.Depends(get_device), service: IClockService = fastapi.Depends(get_iclock_service)
) -> fastapi.Response:
    return _text(await service.registry(device))


@router.api_route("/push", methods=["GET", "POST"])
async def push(
    device: AccessDevice = fastapi.Depends(get_device), service: IClockService = fastapi.Depends(get_iclock_service)
) -> fastapi.Response:
    return _text(await service.push_config(device))


@router.get("/getrequest")
async def getrequest(
    device: AccessDevice = fastapi.Depends(get_device), service: IClockService = fastapi.Depends(get_iclock_service)
) -> fastapi.Response:
    return _text(await service.getrequest(device))


@router.post("/devicecmd")
async def devicecmd(
    request: fastapi.Request,
    device: AccessDevice = fastapi.Depends(get_device),
    service: IClockService = fastapi.Depends(get_iclock_service),
) -> fastapi.Response:
    return _text(await service.devicecmd(device, (await request.body()).decode("utf-8", errors="replace")))


@router.get("/ping")
async def ping(
    device: AccessDevice = fastapi.Depends(get_device),
    access_repo: AccessCRUDRepository = fastapi.Depends(get_repository(repo_type=AccessCRUDRepository)),
) -> fastapi.Response:
    await access_repo.commit()  # persists last_seen_at
    return _text("OK")
