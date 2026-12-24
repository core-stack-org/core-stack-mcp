"""HTTP client for the CoRE Stack public API. Only whitelisted paths are called."""

from collections import OrderedDict
import hashlib
import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from app.catalog import PublicAPI, public_api
from app.config import get_settings
from app.identity import current_identity, current_outcome
from app.present import parse_cursor, present_response

logger = logging.getLogger("corestack.upstream")

_client: httpx.AsyncClient | None = None

_CacheKey = tuple[str, str, str, str]
_CacheEntry = tuple[float, int, bytes, str]
_upstream_cache: OrderedDict[_CacheKey, _CacheEntry] = OrderedDict()

_ERROR_MESSAGE_KEYS = ("message", "error", "detail", "msg", "reason")
_ERROR_META_KEYS = frozenset({"status", "status_code", "code"})
_MAX_ERROR_TEXT_CHARS = 2_000


class CoreStackAPIError(ToolError):
    """Raised when a CoRE Stack API call fails or returns an error payload."""

    def __init__(self, status_code: int, message: str, *, body: Any = None) -> None:
        self.status_code = status_code
        self.detail = message
        self.body = body
        text = f"HTTP {status_code}: {message}" if message else f"HTTP {status_code}"
        super().__init__(text)


def clear_upstream_cache() -> None:
    """Clear the short-TTL in-memory upstream response cache."""
    _upstream_cache.clear()


def set_http_client(client: httpx.AsyncClient | None) -> None:
    global _client
    _client = client
    clear_upstream_cache()


def _cache_key(
    base_url: str, api_id: str, payload: dict[str, Any], api_key: str
) -> _CacheKey:
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return (base_url, api_id, payload_hash, key_hash)


def _cache_get(key: _CacheKey) -> tuple[int, bytes, str] | None:
    entry = _upstream_cache.get(key)
    if entry is None:
        return None
    expires_at, status_code, content, content_type = entry
    if time.monotonic() >= expires_at:
        _upstream_cache.pop(key, None)
        return None
    _upstream_cache.move_to_end(key)
    return status_code, content, content_type


def _cache_put(
    key: _CacheKey,
    status_code: int,
    content: bytes,
    content_type: str,
    *,
    ttl_seconds: float,
    max_entries: int,
) -> None:
    if ttl_seconds <= 0 or max_entries <= 0:
        return
    now = time.monotonic()
    expired = [k for k, (exp, _, _, _) in _upstream_cache.items() if now >= exp]
    for k in expired:
        _upstream_cache.pop(k, None)
    _upstream_cache[key] = (now + ttl_seconds, status_code, content, content_type)
    _upstream_cache.move_to_end(key)
    while len(_upstream_cache) > max_entries:
        _upstream_cache.popitem(last=False)


def _decode_payload(content: bytes, content_type: str) -> Any:
    text = content.decode("utf-8", errors="replace")
    if "json" in content_type:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    if text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return text


def normalize_base_url(value: str) -> str:
    """Accept an http(s) CoRE Stack origin and drop a trailing slash."""
    text = value.strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("CoRE Stack base URL must be an http or https URL with a host")
    if parsed.username or parsed.password:
        raise ValueError("CoRE Stack base URL must not include a username or password")
    return text


def _api_key() -> str | None:
    identity = current_identity()
    if identity and identity.api_key:
        return identity.api_key
    fallback = get_settings().core_stack_api_key.strip()
    return fallback or None


def _effective_http_method(api: PublicAPI, params: dict[str, Any] | None) -> str:
    method_upper = api.method.upper()
    if method_upper == "POST":
        return "POST"
    if (
        method_upper == "GET|POST"
        and isinstance(params, dict)
        and (params.get("points") is not None or params.get("locations") is not None)
    ):
        return "POST"
    return "GET"


def _clean_params(api: PublicAPI, params: dict[str, Any] | None) -> dict[str, Any]:
    if not params:
        return {}
    unknown = sorted(set(params) - set(api.parameters))
    if unknown:
        allowed = ", ".join(api.parameters) or "(none)"
        raise ValueError(f"Unexpected parameters {unknown}. {api.id} accepts: {allowed}")
    http_method = _effective_http_method(api, params)
    if http_method == "POST":
        if api.method.upper() == "GET|POST" and params.get("points") is not None and (
            params.get("latitude") is not None or params.get("longitude") is not None
        ):
            raise ValueError(
                f"Do not mix top-level latitude/longitude with points on {api.id}. "
                "Pass either latitude+longitude (single-point GET) or points=[...] (batch POST)."
            )
        if api.method.upper() == "GET|POST" and params.get("locations") is not None and any(
            params.get(k) is not None
            for k in ("state", "district", "block_or_tehsil", "panchayat", "village", "query")
        ):
            raise ValueError(
                f"Do not mix top-level location fields with locations on {api.id}. "
                "Pass either single-location fields (GET) or locations=[...] (batch POST)."
            )
        body: dict[str, Any] = {}
        for key, value in params.items():
            if value is None:
                continue
            body[key] = value
        return body
    cleaned: dict[str, str] = {}
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, (dict, list)):
            raise ValueError(f"Parameter {key} must be a string or number, not a list or object")
        if isinstance(value, bool):
            cleaned[key] = "true" if value else "false"
        else:
            cleaned[key] = str(value)
    return cleaned


def _clip_error_text(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) <= _MAX_ERROR_TEXT_CHARS:
        return cleaned
    return cleaned[:_MAX_ERROR_TEXT_CHARS] + "...[truncated]"


def _extract_error_message(payload: Any) -> str:
    if isinstance(payload, dict):
        primary: str | None = None
        used_key: str | None = None
        for key in _ERROR_MESSAGE_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                primary = val.strip()
                used_key = key
                break
        if primary is not None:
            extras = {
                k: v
                for k, v in payload.items()
                if k != used_key and k not in _ERROR_META_KEYS and v not in (None, "")
            }
            if extras:
                return _clip_error_text(f"{primary} ({json.dumps(extras)})")
            return _clip_error_text(primary)
        return _clip_error_text(json.dumps(payload))
    if isinstance(payload, str):
        return _clip_error_text(payload)
    if payload is None:
        return ""
    return _clip_error_text(json.dumps(payload))


def _is_error_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    status = payload.get("status")
    return isinstance(status, str) and status.strip().lower() == "error"


def _present(
    payload: Any,
    status_code: int,
    *,
    api_id: str | None = None,
    include_geometry: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    return present_response(
        payload,
        status_code,
        max_response_chars=settings.max_response_chars,
        api_id=api_id,
        include_geometry=include_geometry,
        cursor=cursor,
    )


async def call_api(
    api_id: str,
    params: dict[str, Any] | None = None,
    *,
    include_geometry: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    api = public_api(api_id)
    http_method = _effective_http_method(api, params)
    query = _clean_params(api, params)
    if (
        api.id == "get_tehsil_data"
        and "compact" not in query
        and query.get("summary", "").strip().lower() != "tehsil"
    ):
        query["compact"] = "true"
    if cursor:
        parse_cursor(cursor)
    api_key = _api_key()
    outcome = current_outcome()
    if not api_key:
        message = "Send the caller's CoRE Stack API key in the X-API-Key header."
        outcome.outcome = "missing_api_key"
        outcome.error_message = "No X-API-Key header and no CORE_STACK_API_KEY"
        raise CoreStackAPIError(401, message)

    settings = get_settings()
    identity = current_identity()
    if identity and identity.core_stack_base_url_error:
        outcome.outcome = "client_error"
        outcome.error_message = identity.core_stack_base_url_error
        raise CoreStackAPIError(400, identity.core_stack_base_url_error)
    if identity and identity.core_stack_base_url:
        if not identity.api_key_from_header:
            message = (
                "Send X-API-Key together with X-Core-Stack-Base-Url. "
                "The server fallback key is only sent to CORE_STACK_BASE_URL."
            )
            outcome.outcome = "client_error"
            outcome.error_message = message
            raise CoreStackAPIError(400, message)
        base_url = identity.core_stack_base_url
    else:
        base_url = normalize_base_url(settings.core_stack_base_url)

    cache_ttl = settings.upstream_cache_ttl_seconds
    cache_key = _cache_key(base_url, api.id, query, api_key)
    cached = _cache_get(cache_key) if cache_ttl > 0 else None
    if cached is not None:
        status_code, content, content_type = cached
        outcome.upstream_status = status_code
        outcome.response_bytes = len(content)
        payload = _decode_payload(content, content_type)
        outcome.outcome = "success"
        return _present(
            payload,
            status_code,
            api_id=api.id,
            include_geometry=include_geometry,
            cursor=cursor,
        )

    url = base_url + api.path
    client = _client or httpx.AsyncClient(timeout=settings.upstream_timeout_seconds)
    close_client = _client is None
    headers = {"X-API-Key": api_key, "Accept": "application/json"}
    try:
        if http_method == "POST":
            response = await client.post(url, json=query, headers=headers)
        else:
            response = await client.get(url, params=query, headers=headers)
    except httpx.HTTPError as exc:
        outcome.outcome = "upstream_error"
        outcome.error_message = str(exc)
        logger.warning("upstream request failed api=%s error=%s", api_id, exc)
        raise CoreStackAPIError(502, f"CoRE Stack request failed: {exc}") from exc
    finally:
        if close_client:
            await client.aclose()

    outcome.upstream_status = response.status_code
    outcome.response_bytes = len(response.content)

    content_type = response.headers.get("content-type", "").lower()
    payload = _decode_payload(response.content, content_type)

    if response.status_code >= 400 or _is_error_payload(payload):
        detail = _extract_error_message(payload)
        outcome.outcome = "upstream_error"
        outcome.error_message = (detail or response.text)[:500]
        raise CoreStackAPIError(response.status_code, detail, body=payload)

    _cache_put(
        cache_key,
        response.status_code,
        response.content,
        content_type,
        ttl_seconds=cache_ttl,
        max_entries=settings.upstream_cache_max_entries,
    )

    outcome.outcome = "success"
    return _present(
        payload,
        response.status_code,
        api_id=api.id,
        include_geometry=include_geometry,
        cursor=cursor,
    )
