"""Stable JSON encoding and content digests shared across layers."""

from __future__ import annotations

import hashlib
import json


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
