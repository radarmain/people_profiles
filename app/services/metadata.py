"""Caller-supplied JSON stored on a person or agency. Not used by enrichment."""

from __future__ import annotations

import json
from typing import Any

MAX_METADATA_BYTES = 200_000


def merge_metadata(current: dict[str, Any] | None, incoming: dict[str, Any], *, replace: bool) -> dict[str, Any]:
    """Merge a JSON object into stored metadata. A null value removes that key."""

    if not isinstance(incoming, dict):
        raise ValueError("Metadata must be a JSON object")
    for key in incoming:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Metadata keys must be non-empty strings")
    if replace:
        merged = {key: value for key, value in incoming.items() if value is not None}
    else:
        merged = dict(current or {})
        for key, value in incoming.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
    encoded = json.dumps(merged, default=str).encode()
    if len(encoded) > MAX_METADATA_BYTES:
        raise ValueError("Metadata is larger than 200KB")
    return merged
