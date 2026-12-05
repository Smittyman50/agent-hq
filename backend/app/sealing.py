"""Column types that keep a secret encrypted in the database (audit S2).

`SealedStr` and `SealedJSON` seal a value with AHQ_SECRET_KEY as it's written and unseal
it as it's read (app/webhooks.py: `seal`, `unseal`), so the code that uses a provider's API
key, a plan's sign-in tokens or a knowledge source's credentials sees the plain value and
never has to remember to seal it. Without a key, values are stored as they are, like every
other secret. A value stored before the key was set reads as it is, and the next start
encrypts it (`webhooks.seal_existing`).

A value the current key can't decrypt (the key was changed or removed) reads as empty, so
the provider or source looks like it has no key and the UI asks for it again; the error is
logged once per process.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import JSON
from sqlalchemy.types import TypeDecorator
from sqlmodel import AutoString

log = logging.getLogger("agent_hq.sealing")

_SEALED_KEY = "sealed"  # SealedJSON stores {"sealed": "enc:v1:…"}
_warned: set[str] = set()


def _unreadable(err: Exception) -> None:
    msg = str(err)
    if msg not in _warned:
        _warned.add(msg)
        log.error("a stored secret can't be read: %s. Enter it again to store it with the current key.", msg)


def _open(stored: str) -> str | None:
    from .webhooks import SecretUnavailable, unseal

    try:
        return unseal(stored)
    except SecretUnavailable as e:
        _unreadable(e)
        return None


def is_sealed_json(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {_SEALED_KEY} and isinstance(value[_SEALED_KEY], str)


class SealedStr(TypeDecorator):
    """A string column whose value is encrypted at rest."""

    impl = AutoString
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect) -> str | None:
        from .webhooks import seal

        return seal(value) if value else value

    def process_result_value(self, value: str | None, dialect) -> str | None:
        return _open(value) if value else value


class SealedJSON(TypeDecorator):
    """A JSON column whose whole value is encrypted at rest, as {"sealed": "enc:v1:…"}."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> Any:
        from .webhooks import SEALED, seal

        if value is None or is_sealed_json(value):
            return value
        sealed = seal(json.dumps(value))
        return {_SEALED_KEY: sealed} if sealed.startswith(SEALED) else value

    def process_result_value(self, value: Any, dialect) -> Any:
        if not is_sealed_json(value):
            return value
        plain = _open(value[_SEALED_KEY])
        return json.loads(plain) if plain is not None else None
