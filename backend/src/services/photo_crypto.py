"""Fernet encryption for stored face photos. Fails closed: no usable ACCESS_PHOTO_KEY, no photo handling."""

import pathlib

from cryptography.fernet import Fernet

from src.config.manager import settings


class PhotoKeyMissing(Exception):
    pass


def _fernet() -> Fernet:
    try:
        return Fernet(settings.ACCESS_PHOTO_KEY.encode())
    except (ValueError, TypeError):  # empty or malformed key
        raise PhotoKeyMissing("ACCESS_PHOTO_KEY is not configured.")


def require_key() -> None:
    _fernet()


def write_encrypted(path: pathlib.Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(_fernet().encrypt(data))
    tmp.replace(path)  # atomic: a crash never leaves a truncated photo


def read_decrypted(path: pathlib.Path) -> bytes:
    return _fernet().decrypt(path.read_bytes())
