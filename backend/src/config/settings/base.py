import logging
import pathlib

import decouple
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR: pathlib.Path = pathlib.Path(__file__).parent.parent.parent.parent.parent.resolve()


class BackendBaseSettings(BaseSettings):
    TITLE: str = "DOPSY-Stack Template Application"
    VERSION: str = "0.1.0"
    TIMEZONE: str = "UTC"
    DESCRIPTION: str | None = None
    DEBUG: bool = False

    SERVER_HOST: str = decouple.config("BACKEND_SERVER_HOST", cast=str)  # type: ignore
    SERVER_PORT: int = decouple.config("BACKEND_SERVER_PORT", cast=int)  # type: ignore
    SERVER_WORKERS: int = decouple.config("BACKEND_SERVER_WORKERS", cast=int)  # type: ignore
    API_PREFIX: str = "/api"
    DOCS_URL: str = "/docs"
    OPENAPI_URL: str = "/openapi.json"
    REDOC_URL: str = "/redoc"

    DB_POSTGRES_HOST: str = decouple.config("POSTGRES_HOST", cast=str)  # type: ignore
    DB_MAX_POOL_CON: int = decouple.config("DB_MAX_POOL_CON", cast=int)  # type: ignore
    DB_POSTGRES_NAME: str = decouple.config("POSTGRES_DB", cast=str)  # type: ignore
    DB_POSTGRES_PASSWORD: str = decouple.config("POSTGRES_PASSWORD", cast=str)  # type: ignore
    DB_POOL_SIZE: int = decouple.config("DB_POOL_SIZE", cast=int)  # type: ignore
    DB_POOL_OVERFLOW: int = decouple.config("DB_POOL_OVERFLOW", cast=int)  # type: ignore
    DB_POSTGRES_PORT: int = decouple.config("POSTGRES_PORT", cast=int)  # type: ignore
    DB_POSTGRES_SCHEMA: str = decouple.config("POSTGRES_SCHEMA", cast=str)  # type: ignore
    DB_TIMEOUT: int = decouple.config("DB_TIMEOUT", cast=int)  # type: ignore
    DB_POSTGRES_USERNAME: str = decouple.config("POSTGRES_USERNAME", cast=str)  # type: ignore

    IS_DB_ECHO_LOG: bool = decouple.config("IS_DB_ECHO_LOG", cast=bool)  # type: ignore
    IS_DB_FORCE_ROLLBACK: bool = decouple.config("IS_DB_FORCE_ROLLBACK", cast=bool)  # type: ignore
    IS_DB_EXPIRE_ON_COMMIT: bool = decouple.config("IS_DB_EXPIRE_ON_COMMIT", cast=bool)  # type: ignore

    API_TOKEN: str = decouple.config("API_TOKEN", cast=str)  # type: ignore
    AUTH_TOKEN: str = decouple.config("AUTH_TOKEN", cast=str)  # type: ignore
    JWT_TOKEN_PREFIX: str = decouple.config("JWT_TOKEN_PREFIX", cast=str)  # type: ignore
    JWT_SECRET_KEY: str = decouple.config("JWT_SECRET_KEY", cast=str)  # type: ignore
    JWT_SUBJECT: str = decouple.config("JWT_SUBJECT", cast=str)  # type: ignore
    JWT_MIN: int = decouple.config("JWT_MIN", cast=int)  # type: ignore
    JWT_HOUR: int = decouple.config("JWT_HOUR", cast=int)  # type: ignore
    JWT_DAY: int = decouple.config("JWT_DAY", cast=int)  # type: ignore
    JWT_ACCESS_TOKEN_EXPIRATION_TIME: int = JWT_MIN * JWT_HOUR * JWT_DAY

    # Base URL of the WhatsApp-bot service. The backend calls the bot's
    # `/api/manager/*` endpoints from `services/booking.py` and `services/field.py`.
    BOT_URL: str = decouple.config("BOT_URL", cast=str, default="")  # type: ignore
    # Preferred credential name for calls to the bot manager API. Keep
    # MANAGER_API_KEY below as a backwards-compatible deployment fallback.
    BOT_SERVICE_TOKEN: str = decouple.config("BOT_SERVICE_TOKEN", cast=str, default="")  # type: ignore
    # Shared service token presented to the bot as the `X-API-Key` header.
    # Must match the bot's `X_SERVICE_TOKEN`.
    MANAGER_API_KEY: str = decouple.config("MANAGER_API_KEY", cast=str, default="")  # type: ignore

    # Bot -> backend booking prefill. The bot presents BOT_PREFILL_API_KEY (falls back to
    # MANAGER_API_KEY when unset) to POST /api/bot/prefill and gets back a landing link.
    BOT_PREFILL_API_KEY: str = decouple.config("BOT_PREFILL_API_KEY", cast=str, default="")  # type: ignore
    PREFILL_TTL_HOURS: int = decouple.config("PREFILL_TTL_HOURS", cast=int, default=24)  # type: ignore
    # Base of the returned link, e.g. https://dopsy.kz/arena
    PLATFORM_BOOKING_URL: str = decouple.config("PLATFORM_BOOKING_URL", cast=str, default="")  # type: ignore
    # settings.TIMEZONE is UTC, so the "not in the past" checks use the venue zone explicitly.
    PREFILL_VENUE_TZ: str = decouple.config("PREFILL_VENUE_TZ", cast=str, default="Asia/Almaty")  # type: ignore
    # ApiPay.kz (Kaspi Pay) needs no credentials here: this backend only relays the
    # payment webhook to the bot at `/webhooks/apipay`. APIPAY_API_KEY and
    # APIPAY_WEBHOOK_SECRET belong to the bot service, which creates the invoices
    # and verifies the webhook signature itself. See https://apipay.kz/for-ai.

    # Face-ID terminals (/iclock/*): comma-separated IPs/CIDRs allowed to call the PUSH endpoints.
    # Empty = allow all (a WARNING is logged at startup).
    ICLOCK_ALLOWED_IPS: str = decouple.config("ICLOCK_ALLOWED_IPS", cast=str, default="")  # type: ignore
    # Log every raw /iclock request and response (biometric fields redacted). For protocol bring-up only.
    ICLOCK_DEBUG_LOG: bool = decouple.config("ICLOCK_DEBUG_LOG", cast=bool, default=False)  # type: ignore
    # Fernet key that encrypts stored face photos; photo upload is refused (503) while unset.
    ACCESS_PHOTO_KEY: str = decouple.config("ACCESS_PHOTO_KEY", cast=str, default="")  # type: ignore

    IS_ALLOWED_CREDENTIALS: bool = decouple.config("IS_ALLOWED_CREDENTIALS", cast=bool)  # type: ignore
    ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",  # React default port
        "http://0.0.0.0:3000",
        "http://127.0.0.1:3000",  # React docker port
        "http://127.0.0.1:3001",
        "http://localhost:3001",
        "http://localhost:5173",  # Qwik default port
        "http://0.0.0.0:5173",
        "http://127.0.0.1:5173",  # Qwik docker port
        "http://127.0.0.1:5174",
        "http://localhost:5174",
        "https://www.dopsy.kz",
        "https://dopsy.kz",
    ]
    ALLOWED_METHODS: list[str] = ["*"]
    ALLOWED_HEADERS: list[str] = ["*"]

    LOGGING_LEVEL: int = logging.INFO
    LOGGERS: tuple[str, str] = ("uvicorn.asgi", "uvicorn.access")

    HASHING_ALGORITHM_LAYER_1: str = decouple.config("HASHING_ALGORITHM_LAYER_1", cast=str)  # type: ignore
    HASHING_ALGORITHM_LAYER_2: str = decouple.config("HASHING_ALGORITHM_LAYER_2", cast=str)  # type: ignore
    HASHING_SALT: str = decouple.config("HASHING_SALT", cast=str)  # type: ignore
    JWT_ALGORITHM: str = decouple.config("JWT_ALGORITHM", cast=str)  # type: ignore

    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = decouple.config("SMTP_USERNAME", cast=str)  # type: ignore
    SMTP_PASSWORD: str = decouple.config("SMTP_PASSWORD", cast=str)  # type: ignore
    SMTP_SENDER_EMAIL: str = decouple.config("SMTP_SENDER_EMAIL", cast=str)  # type: ignore
    VERIFICATION_CODE_TTL_MINUTES: int = 10

    # Initial admin account seeded at startup (leave blank to skip seeding)
    ADMIN_USERNAME: str = decouple.config("ADMIN_USERNAME", cast=str, default="")  # type: ignore
    ADMIN_EMAIL: str = decouple.config("ADMIN_EMAIL", cast=str, default="")  # type: ignore
    ADMIN_PASSWORD: str = decouple.config("ADMIN_PASSWORD", cast=str, default="")  # type: ignore

    # Pydantic v2 / pydantic-settings config
    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=f"{str(ROOT_DIR)}/.env",
        validate_assignment=True,
        extra="ignore",
    )

    @property
    def set_backend_app_attributes(self) -> dict[str, str | bool | None]:
        """
        Set all `FastAPI` class' attributes with the custom values defined in `BackendBaseSettings`.
        """
        return {
            "title": self.TITLE,
            "version": self.VERSION,
            "debug": self.DEBUG,
            "description": self.DESCRIPTION,
            "docs_url": self.DOCS_URL,
            "openapi_url": self.OPENAPI_URL,
            "redoc_url": self.REDOC_URL,
            "api_prefix": self.API_PREFIX,
        }
