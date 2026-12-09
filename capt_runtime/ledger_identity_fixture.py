"""Synthetic v2 identity/AAD proof; deliberately not wired to EventStore."""

from __future__ import annotations

import base64
import json
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class LedgerIdentityDenied(ValueError):
    pass


_PREFIX = "capt-ledger-v2:"


def _identifier(value: object) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", value) is not None
    )


def _aad(*parts: str) -> bytes:
    return json.dumps(["capt.ledger.v2", *parts], separators=(",", ":")).encode("ascii")


class FixtureLedgerIdentity:
    """Bind records to a caller-selected immutable ledger and instance identity.

    Only isolated fixture code uses this class. Registry IDs, instance IDs and
    keys come from trusted setup, never from the header being opened.
    """

    __slots__ = ("_ledger_id", "_instance_id", "_cipher")

    def __init__(self, *, ledger_id: str, instance_id: str, key: bytes) -> None:
        if (
            not _identifier(ledger_id)
            or not _identifier(instance_id)
            or type(key) is not bytes
            or len(key) != 32
        ):
            raise LedgerIdentityDenied("invalid fixture identity")
        self._ledger_id = ledger_id
        self._instance_id = instance_id
        self._cipher = AESGCM(key)

    def _context(self, *coordinate: str) -> bytes:
        return _aad(self._ledger_id, self._instance_id, *coordinate)

    def _seal(self, clear: bytes, aad: bytes) -> str:
        nonce = secrets.token_bytes(12)
        return _PREFIX + base64.b64encode(
            nonce + self._cipher.encrypt(nonce, clear, aad)
        ).decode("ascii")

    def _open(self, record: str, aad: bytes) -> bytes:
        if not isinstance(record, str) or not record.startswith(_PREFIX):
            raise LedgerIdentityDenied("fixture v2 record required")
        try:
            blob = base64.b64decode(record[len(_PREFIX) :], validate=True)
            if len(blob) < 28:
                raise ValueError("truncated")
            return self._cipher.decrypt(blob[:12], blob[12:], aad)
        except (InvalidTag, ValueError):
            raise LedgerIdentityDenied(
                "fixture identity or record did not authenticate"
            ) from None

    def genesis(self) -> str:
        """Return an authenticated identity marker for independently pinned IDs."""
        return self._seal(b"genesis", self._context("genesis"))

    def verify_genesis(self, marker: str) -> None:
        if self._open(marker, self._context("genesis")) != b"genesis":
            raise LedgerIdentityDenied("invalid fixture genesis")

    def _record_aad(self, table: str, column: str, row_key: str) -> bytes:
        if not all(
            isinstance(v, str) and 0 < len(v) <= 256 for v in (table, column, row_key)
        ):
            raise LedgerIdentityDenied("invalid fixture row coordinate")
        return self._context("record", table, column, row_key)

    def seal_record(
        self, *, marker: str, table: str, column: str, row_key: str, clear: bytes
    ) -> str:
        self.verify_genesis(marker)
        return self._seal(clear, self._record_aad(table, column, row_key))

    def open_record(
        self, *, marker: str, table: str, column: str, row_key: str, record: str
    ) -> bytes:
        self.verify_genesis(marker)
        return self._open(record, self._record_aad(table, column, row_key))
