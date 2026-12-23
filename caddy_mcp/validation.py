from __future__ import annotations

import json
import re
import secrets
from hmac import digest
from io import BytesIO
from urllib.parse import unquote, urlparse

MAX_CONFIG_BYTES = 1024 * 1024
MAX_PREVIEW_BYTES = 4 * MAX_CONFIG_BYTES
MAX_JSON_DEPTH = 64
_SECRET_KEY = re.compile(r"(?:token|secret|password|passphrase|key)$", re.IGNORECASE)
_SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "x-auth-token"}
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----")
_MARKER = re.compile(r"\[REDACTED:[0-9a-f]{8}\]")
_REDACTION_KEY = secrets.token_bytes(32)
_DIAGNOSTIC_SECRET = re.compile(
    r'\bBearer\s+[^\s"\\]+|("(?:token|secret|password|key)"\s*:\s*)"(?:[^"\\]|\\.)*"',
    re.IGNORECASE,
)


def redact(value: object, *, sensitive: bool = False):
    if value is None:
        return None
    if sensitive or (isinstance(value, str) and _PEM.search(value)):
        if isinstance(value, str) and _MARKER.fullmatch(value):
            return value
        raw = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
        marker = digest(_REDACTION_KEY, raw.encode("utf-8", errors="surrogatepass"), "sha256")
        return f"[REDACTED:{marker.hex()[:8]}]"
    if isinstance(value, dict):
        return {key: redact(item, sensitive=secret_path([key])) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def secret_path(parts: list[str]) -> bool:
    return any(part.casefold() in _SECRET_HEADERS or _SECRET_KEY.search(part) for part in parts)


def redact_diagnostics(result: dict) -> dict:
    visible = {key: value for key, value in result.items() if key != "stdout"}
    if isinstance(stderr := visible.get("stderr"), str):
        visible["stderr"] = redact(_DIAGNOSTIC_SECRET.sub(lambda match: (match[1] or "") + "[REDACTED]", stderr))
    return visible


def reject_redaction_markers(payload: str) -> None:
    if _MARKER.search(payload):
        raise ValueError("Config contains a redaction marker. Supply the original value or patch an unrelated field.")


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
    buffer = BytesIO()
    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
        encoded = chunk.encode("utf-8")
        if buffer.tell() + len(encoded) > limit:
            raise JSONSizeError(error)
        buffer.write(encoded)
    return buffer.getvalue().decode("utf-8")


def normalize_admin_url(value: str | None) -> str:
    url = (value or "http://127.0.0.1:2019").strip()
    if url.startswith("unix/"):
        if not url.removeprefix("unix/").strip("/") or "\0" in url:
            raise ValueError("Caddy admin Unix socket must include a socket path")
        return url
    url = url.rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Caddy admin URL must use http or https, or specify unix/<path>")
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
