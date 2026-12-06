"""Event payload codec: compress large event data, cap oversized payloads.

Storage format (``events.data`` stays TEXT, fully backward compatible):

- small payloads: raw JSON text (legacy rows keep working)
- large payloads: ``z1:`` + base64(zlib(JSON))

Reads must go through :func:`decode`; writes through :func:`encode`.
The JSON structure is never changed; oversized payloads are truncated
field-by-field and marked with ``_truncated``/``_original_bytes``.
"""

from __future__ import annotations

import base64
import json
import zlib

PREFIX = "z1:"
COMPRESS_MIN_BYTES = 2048
MAX_EVENT_BYTES = 64 * 1024
TRUNCATE_CAPS = (8192, 4096, 1024)
MARKER = "…[truncated]"


def _truncate(value, cap: int):
    if isinstance(value, str):
        return value if len(value) <= cap else value[:cap] + MARKER
    if isinstance(value, list):
        return [_truncate(item, cap) for item in value]
    if isinstance(value, dict):
        return {key: _truncate(item, cap) for key, item in value.items()}
    return value


def encode(data) -> str:
    """Serialize one event payload for storage."""
    raw = json.dumps(data, ensure_ascii=False)
    raw_bytes = raw.encode("utf-8")
    if len(raw_bytes) > MAX_EVENT_BYTES:
        original = len(raw_bytes)
        for cap in TRUNCATE_CAPS:
            shrunk = _truncate(data, cap)
            if isinstance(shrunk, dict):
                shrunk["_truncated"] = True
                shrunk["_original_bytes"] = original
            raw = json.dumps(shrunk, ensure_ascii=False)
            raw_bytes = raw.encode("utf-8")
            if len(raw_bytes) <= MAX_EVENT_BYTES:
                break
    if len(raw_bytes) >= COMPRESS_MIN_BYTES:
        packed = zlib.compress(raw_bytes, 6)
        return PREFIX + base64.b64encode(packed).decode("ascii")
    return raw


def decode(value):
    """Deserialize a stored payload (legacy JSON text or ``z1:`` blob)."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str) and value.startswith(PREFIX):
        raw = zlib.decompress(base64.b64decode(value[len(PREFIX):])).decode("utf-8")
    else:
        raw = value
    return json.loads(raw)


def is_encoded(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)
