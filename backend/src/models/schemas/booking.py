import datetime
import decimal
import typing

import pydantic

from src.models.enums.booking import BookingSource, BookingStatus, RepeatMode
from src.utilities.phone import normalize_kz_phone


class BookingStatusHistoryOut(pydantic.BaseModel):
    id: int
    booking_id: int
    old_status: str | None
    new_status: str
    changed_by_account_id: int | None
    comment: str | None
    changed_at: datetime.datetime

    model_config = pydantic.ConfigDict(from_attributes=True)


class BookingInCreate(pydantic.BaseModel):
    """Used for LANDING and CHATBOT sources (no auth required)."""

    field_id: int
    guest_name: str
    guest_phone: str
    guest_email: str | None = None
    start_datetime: datetime.datetime
    duration_hours: int = pydantic.Field(ge=1)
    source: BookingSource = BookingSource.LANDING
    internal_note: str | None = None

    @pydantic.model_validator(mode="after")
    def validate_source(self) -> "BookingInCreate":
        if self.source not in (BookingSource.LANDING, BookingSource.CHATBOT):
            raise ValueError("This endpoint only accepts LANDING or CHATBOT source.")
        return self


class BookingInCreateAuthenticated(pydantic.BaseModel):
    """Used by authenticated CLIENT users."""

    field_id: int
    start_datetime: datetime.datetime
    duration_hours: int = pydantic.Field(ge=1)
    internal_note: str | None = None


class BookingInCreateByManager(pydantic.BaseModel):
    """Used by ADMIN/MANAGER staff."""

    field_id: int
    account_id: int | None = None
    guest_name: str | None = None
    guest_phone: str | None = None
    guest_email: str | None = None
    start_datetime: datetime.datetime
    duration_hours: int = pydantic.Field(ge=1)
    internal_note: str | None = None


class BookingInUpdate(pydantic.BaseModel):

    field_id: int | None = None
    customer_name: str | None = None
    customer_id: int | str | None = None
    phone: str | None = None
    discount_id: int | str | None = None
    time_start: datetime.time | None = None
    time_end: datetime.time | None = None
    date: datetime.date | None = None
    end_date: datetime.date | None = None
    status: BookingStatus | None = None
    paid_kaspi_qr: decimal.Decimal | None = None
    paid_cash: decimal.Decimal | None = None
    paid_avans: decimal.Decimal | None = None
    source: str | None = None

    @pydantic.field_validator("phone", mode="before")
    @classmethod
    def normalize_phone(cls, value: str | None) -> str | None:
        return normalize_kz_phone(value) if value is not None else None


class BatchSlotIn(pydantic.BaseModel):

    field: int = pydantic.Field(gt=0)
    date: str = pydantic.Field(min_length=1)  # "2026-07-20" — first occurrence / start date
    time_start: str = pydantic.Field(min_length=1)  # "10:00"
    time_end: str = pydantic.Field(min_length=1)  # "11:00"; may be "24:00" = end of day
    repeat_mode: RepeatMode = RepeatMode.NONE  # "none" | "daily" | "weekly" | "monthly"
    repeat_until: str | None = None  # "yyyy-mm-dd"; required only when repeat_mode != "none"
    discount_id: int | str | None = None


class BookingConsentIn(pydantic.BaseModel):
    """The website's offer checkbox. Only honoured for non-staff (website) bookings."""

    accepted: bool
    offer_version: str | None = None
    text_version: str | None = None
    at: datetime.datetime | None = None


class BookingBatchInCreate(pydantic.BaseModel):
    """Batch booking body proxied to the bot's POST /api/manager/bookings/batch.

    ``channel`` is deliberately not client-settable: the service sets it ("site")
    for every non-staff request.
    """

    slots: list[BatchSlotIn] = pydantic.Field(min_length=1)
    customer: str | None = None
    customer_id: int | str | None = None
    phone: str | None = None
    notes: str | None = None
    price_total: decimal.Decimal | None = None
    prepayment: decimal.Decimal = decimal.Decimal(0)
    discount_id: int | str | None = None
    reserved_until: int | None = None
    # Admin/super-admin only: hold the slot for 24h without ApiPay or avans.
    hold_without_payment: bool = False
    # Staff only: «FS Dopsy» internal booking (0 ₸, confirmed, no avans/messages).
    # The bot assigns the system customer and enforces the invariants.
    fs_dopsy: bool = False
    updated_by: str | None = None
    source: str | None = None
    # Opaque token from a bot-issued link; resolved server-side and never forwarded to the bot.
    prefill_token: str | None = None
    # Number the Kaspi invoice goes to; the bot defaults it to ``phone`` (the contact number).
    kaspi_phone: str | None = None
    # Required (accepted=true) for website bookings; stripped for staff.
    consent: BookingConsentIn | None = None
    # Language of the client's messages.
    lang: typing.Literal["ru", "kk"] | None = None

    @pydantic.field_validator("phone", mode="before")
    @classmethod
    def normalize_phone(cls, value: str | None) -> str | None:
        return normalize_kz_phone(value) if value is not None else None

    @pydantic.field_validator("kaspi_phone", mode="before")
    @classmethod
    def normalize_kaspi_phone(cls, value: str | None) -> str | None:
        # Blank means "use the contact phone", which is the bot's default when the key is absent.
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return normalize_kz_phone(value)


class BookingStatusUpdate(pydantic.BaseModel):
    status: BookingStatus
    comment: str | None = None


class KaspiCheckIn(pydantic.BaseModel):
    """Phone to look up in Kaspi before an admin books for it."""

    phone: str

    @pydantic.field_validator("phone", mode="before")
    @classmethod
    def normalize_check_phone(cls, value: str) -> str:
        return normalize_kz_phone(value)


class BookingHoldPaymentIn(pydantic.BaseModel):
    """Send the Kaspi invoice for an existing 24-hour no-payment hold (no WhatsApp consent)."""

    phone: str | None = None
    kaspi_phone: str | None = None
    lang: typing.Literal["ru", "kk"] | None = None

    @pydantic.field_validator("phone", "kaspi_phone", mode="before")
    @classmethod
    def normalize_payment_phone(cls, value: str | None) -> str | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return normalize_kz_phone(value)


class BookingRefundIn(pydantic.BaseModel):
    """Refund part of a booking's Kaspi (ApiPay) payment, in whole tenge.

    The bot caps `amount` at what can be refunded right now and makes the call
    idempotent on `request_key` — one key per press of the refund button, so a
    double click or a resent request returns the same refund, not a second one.
    """

    amount: int = pydantic.Field(gt=0, le=99_999_999)
    comment: str | None = pydantic.Field(default=None, max_length=500)
    request_key: str | None = pydantic.Field(default=None, min_length=8, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


class BookingCloseIn(pydantic.BaseModel):
    """Close a booking after the game: what was collected, as ABSOLUTE bucket totals."""

    paid_cash: decimal.Decimal = pydantic.Field(ge=0, le=99_999_999)
    paid_kaspi_qr: decimal.Decimal = pydantic.Field(ge=0, le=99_999_999)
    comment: str | None = pydantic.Field(default=None, max_length=500)
    avans_received: bool = False


class BookingReopenIn(pydantic.BaseModel):
    """Admin undo of a close; money is untouched."""

    reason: str | None = pydantic.Field(default=None, max_length=500)


class BookingAvansReceivedIn(pydantic.BaseModel):
    """«Аванс алдым»: the expected avans arrived outside ApiPay (`received=false` undoes it).

    `amount` overwrites the expected avans; required when none is expected.
    """

    received: bool = True
    amount: decimal.Decimal | None = pydantic.Field(default=None, gt=0, le=99_999_999)


class BookingOut(pydantic.BaseModel):
    id: int
    field_id: int
    account_id: int | None
    guest_name: str | None
    guest_phone: str | None
    guest_email: str | None
    start_datetime: datetime.time
    duration_hours: int
    total_price: decimal.Decimal
    status: str
    source: str
    created_at: datetime.datetime
    notes: str | None = None
    updated_at: datetime.datetime | None

    model_config = pydantic.ConfigDict(from_attributes=True)


class BookingDetailOut(BookingOut):
    internal_note: str | None
    status_history: list[BookingStatusHistoryOut] = []


class BotBookedSlotOut(pydantic.BaseModel):
    """Booked slot row without customer name or payment data."""

    id: int
    field: int | None = None
    phone: str | None = None
    time_start: datetime.time | None = None
    time_end: datetime.time | None = None
    state: str
    source: str
    notes: str | None = None
    date: datetime.date | None = None
    reserved_until: str | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    is_fs_dopsy: bool = False
    needs_close: bool = False

    model_config = pydantic.ConfigDict(extra="ignore")

    @pydantic.field_validator(
        "field",
        "time_start",
        "time_end",
        "date",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class PublicBookedSlotOut(pydantic.BaseModel):
    """Busy interval for the public landing grid: times only, no customer or booking data."""

    field: int | None = None
    date: datetime.date | None = None
    time_start: datetime.time | None = None
    time_end: datetime.time | None = None


class BotBookingRaw(pydantic.BaseModel):
    """Raw booking row as returned by the bot service."""

    id: int
    field: int | None = None
    customer_name: str | None = None
    customer_id: int | None = None
    phone: str | None = None
    time_start: datetime.time | None = None
    time_end: datetime.time | None = None
    price_total: decimal.Decimal | None = None
    discount_id: int | None = None
    discount_amount: decimal.Decimal | None = None
    price_before_discount: decimal.Decimal | None = None
    state: str
    source: str
    notes: str | None = None
    date: datetime.date | None = None
    reserved_until: str | None = None
    paid_api: decimal.Decimal | None = None
    paid_kaspi_qr: decimal.Decimal | None = None
    paid_cash: decimal.Decimal | None = None
    paid_avans: decimal.Decimal | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    has_contract: bool = False
    # Payment number / offer consent (bot sends "" when unset).
    kaspi_phone: str | None = None
    consent_at: str | None = None  # ISO datetime, passed through as-is
    consent_channel: str | None = None  # "bot" | "site" | "admin" | "admin_bot"
    consent_text_version: str | None = None
    offer_version: str | None = None
    payment_method: str | None = None  # "kaspi_invoice" | "link" | "hold_without_payment"
    # Refunds: when money first landed on the booking (starts the 48h refund
    # window) and how much has been refunded so far.
    first_paid_at: str | None = None  # ISO datetime, passed through as-is
    refunded_total: decimal.Decimal | None = None
    # «FS Dopsy» internal booking (never billed) and money actually received —
    # 0 while the avans is only awaited; payment views filter on it.
    is_fs_dopsy: bool = False
    paid_received: decimal.Decimal | None = None
    # Owner answers 1-2: the avans counts only once received; three sums
    # (price_total, paid_received, remaining) and the close after the game.
    avans_received: bool = False
    avans_received_at: str | None = None  # ISO datetime
    avans_received_by: str | None = None
    end_at: str | None = None  # ISO datetime
    # price_total − paid_received + refunded_total; None for contract / inactive rows.
    remaining: decimal.Decimal | None = None
    close_status: str | None = None  # fs_dopsy | contract | closed | not_applicable | not_closed | open
    needs_close: bool = False  # the game ended and nobody closed it → red «Не закрыта»
    closed_at: str | None = None  # ISO datetime
    closed_by: str | None = None  # "system:migration-077" = closed automatically

    model_config = pydantic.ConfigDict(extra="ignore")

    @pydantic.field_validator(
        "field",
        "customer_id",
        "discount_id",
        "price_total",
        "discount_amount",
        "price_before_discount",
        "paid_api",
        "paid_kaspi_qr",
        "paid_cash",
        "paid_avans",
        "time_start",
        "time_end",
        "date",
        "kaspi_phone",
        "consent_at",
        "consent_channel",
        "consent_text_version",
        "offer_version",
        "payment_method",
        "first_paid_at",
        "refunded_total",
        "paid_received",
        "avans_received_at",
        "avans_received_by",
        "end_at",
        "remaining",
        "close_status",
        "closed_at",
        "closed_by",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v
