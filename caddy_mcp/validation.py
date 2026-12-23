from __future__ import annotations

import json
from urllib.parse import unquote, urlparse

MAX_CONFIG_BYTES = 1024 * 1024
MAX_PREVIEW_BYTES = 4 * MAX_CONFIG_BYTES
MAX_JSON_DEPTH = 64


class JSONSizeError(ValueError):
    """Serialized JSON exceeds its byte budget."""


def bounded_json(value: object, *, limit: int = MAX_CONFIG_BYTES) -> str:
    """Bound nesting and serialized size without encoding an oversized value."""
    def check(item: object, depth: int) -> int:
        if depth > MAX_JSON_DEPTH:
            raise ValueError(f"JSON exceeds the nesting limit of {MAX_JSON_DEPTH}")
        if isinstance(item, dict):
            children = (child for pair in item.items() for child in pair)
        elif isinstance(item, (list, tuple)):
            children = iter(item)
        else:
            return len(item) + 2 if isinstance(item, str) else 1
        size = 2
        for child in children:
            size += check(child, depth + 1)
            if size > limit:
                raise JSONSizeError(f"JSON exceeds the {limit}-byte size limit")
        return size

    error = f"JSON exceeds the {limit}-byte size limit"
    if check(value, 0) > limit:
        raise JSONSizeError(error)
    chunks = []
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
        size += len(chunk.encode("utf-8"))
        if size > limit:
            raise JSONSizeError(error)
        chunks.append(chunk)
    return "".join(chunks)


def normalize_admin_url(value: str | None) -> str:
    url = (value or "http://127.0.0.1:2019").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Caddy admin URL must use http or https")
    if not parsed.netloc:
        raise ValueError("Caddy admin URL must include a host")
    return url


def normalize_config_path(path: str | None = None) -> str:
    clean = (path or "").strip().strip("/")
    if any(ch in clean for ch in "?#"):
        raise ValueError("config path must not contain '?' or '#'")
    segments = clean.split("/") if clean else []
    for segment in segments:
        decoded = unquote(segment)
        if decoded in {"", ".", ".."} or "/" in decoded or "\\" in decoded:
            raise ValueError("config path must not contain empty, traversal, or encoded separator segments")
    # Accept "config/apps/http" as well as "apps/http"; "configs" is a different key.
    if segments and segments[0] == "config":
        segments = segments[1:]
    return "/".join(segments)


def validate_json_object(value: object, name: str = "value") -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value
