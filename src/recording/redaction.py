"""Sensitive-data redaction for recorded events, form inputs, and URLs."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED_VALUE = "[REDACTED]"

_SENSITIVE_KEY_PATTERN = re.compile(
    r"(password|passwd|passcode|passphrase|secret|token|api[_-]?key|access[_-]?key|"
    r"authorization|cookie|session[_-]?id|credit[_-]?card|card[_-]?number|"
    r"security[_-]?code|private[_-]?key|routing[_-]?number|account[_-]?number|"
    r"bank[_-]?account|mfa[_-]?code|totp|"
    r"(?:^|[^a-z0-9])(?:pwd|auth|cvv|cvc|ssn|pin|otp|iban)(?:$|[^a-z0-9]))",
    re.IGNORECASE,
)

_CAMEL_SPLIT_LOWER_UPPER = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_SPLIT_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")

_SENSITIVE_INPUT_TYPES = frozenset({"password"})
_SENSITIVE_AUTOCOMPLETE_TOKENS = ("password", "cc-", "one-time-code")
_URL_KEYS = frozenset(
    {
        "url",
        "href",
        "action",
        "location_url",
        "frame_url",
        "redirect_url",
        "origin_url",
        "referrer",
        "referer",
    }
)
_NON_SECRET_KEYS = frozenset(
    {
        "Enter",
        "Escape",
        "Tab",
        "Backspace",
        "Delete",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Home",
        "End",
        "PageUp",
        "PageDown",
    }
)

_BEARER_PATTERN = re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_BASIC_AUTH_PATTERN = re.compile(
    r"((?i:Authorization)\s*:\s*(?i:Basic)\s+)[A-Za-z0-9+/=]{4,}|"
    r"\b((?i:Basic))\s+(?:(?=[A-Za-z0-9+/=]*[0-9+/=])[A-Za-z0-9+/=]{8,}|"
    r"(?=[A-Za-z][A-Za-z0-9+/=]*[A-Z])[A-Za-z0-9+/=]{12,})"
)
_JWT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"
)
_API_KEY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9-])(?:"
    r"sk-[A-Za-z0-9_-]{16,}|"
    r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AIza[0-9A-Za-z_-]{35}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}"
    r")(?![A-Za-z0-9_-])"
)
_PRIVATE_KEY_BLOCK_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_EMBEDDED_URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_CARD_CANDIDATE_PATTERN = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def _passes_luhn(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        val = int(ch)
        if idx % 2 == 1:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


def _redact_card_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"[ -]", "", raw)
    return REDACTED_VALUE if _passes_luhn(digits) else raw


def _split_camel_case(name: str) -> str:
    step1 = _CAMEL_SPLIT_ACRONYM.sub(r"\1_\2", name)
    return _CAMEL_SPLIT_LOWER_UPPER.sub(r"\1_\2", step1)


def is_sensitive_key(name: str) -> bool:
    """Return True if a field, header, or query parameter name likely holds a secret."""
    if not name:
        return False
    normalized = _split_camel_case(name)
    return bool(_SENSITIVE_KEY_PATTERN.search(normalized))


def _redact_basic_match(match: re.Match[str]) -> str:
    prefix = match.group(1) or match.group(2) or "Basic"
    if prefix.endswith(" ") or prefix.endswith("\t"):
        return f"{prefix}{REDACTED_VALUE}"
    return f"{prefix} {REDACTED_VALUE}"


def _redact_query_string(query: str, *, _depth: int = 0) -> str:
    pairs = parse_qsl(query, keep_blank_values=True)
    redacted_pairs = [
        (
            key,
            REDACTED_VALUE if is_sensitive_key(key) else _redact_string_impl(value, _depth=_depth),
        )
        for key, value in pairs
    ]
    return urlencode(redacted_pairs, doseq=True)


def _redact_fragment(fragment: str, *, _depth: int = 0) -> str:
    if not fragment:
        return ""
    if "?" in fragment:
        prefix, frag_query = fragment.split("?", 1)
        return (
            f"{_redact_string_impl(prefix, _depth=_depth)}?"
            f"{_redact_query_string(frag_query, _depth=_depth)}"
        )
    if "=" in fragment and not fragment.startswith("/"):
        pairs = parse_qsl(fragment, keep_blank_values=True)
        if pairs:
            redacted_pairs = [
                (
                    key,
                    REDACTED_VALUE
                    if is_sensitive_key(key)
                    else _redact_string_impl(value, _depth=_depth),
                )
                for key, value in pairs
            ]
            return urlencode(redacted_pairs, doseq=True)
    return _redact_string_impl(fragment, _depth=_depth)


def _redact_url_impl(url: str, *, _depth: int = 0) -> str:
    if not url:
        return url
    lowered = url.strip().lower()
    if lowered.startswith("about:"):
        return url
    if lowered.startswith(("data:", "javascript:")):
        return _redact_string_impl(url, _depth=_depth + 1)

    try:
        parts = urlsplit(url)
    except ValueError:
        return _redact_string_impl(url, _depth=_depth + 1)

    netloc = parts.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        # Percent-encode brackets so netloc stays RFC 3986-valid for later urlsplit() calls.
        netloc = f"%5BREDACTED%5D@{host_part}"

    redacted_path = _redact_string_impl(parts.path, _depth=_depth + 1) if parts.path else ""
    redacted_query = _redact_query_string(parts.query, _depth=_depth + 1) if parts.query else ""
    redacted_fragment = (
        _redact_fragment(parts.fragment, _depth=_depth + 1) if parts.fragment else ""
    )
    return urlunsplit((parts.scheme, netloc, redacted_path, redacted_query, redacted_fragment))


def redact_url(url: str) -> str:
    """Redact credentials in userinfo, path tokens, sensitive query params, and fragments."""
    return _redact_url_impl(url, _depth=0)


def _redact_string_impl(value: str, *, _depth: int = 0) -> str:
    masked = value
    if _depth < 2 and ("http://" in masked.lower() or "https://" in masked.lower()):

        def _replace_url(match: re.Match[str]) -> str:
            raw = match.group(0)
            stripped = raw.rstrip(".,;:!?)")
            suffix = raw[len(stripped) :]
            return f"{_redact_url_impl(stripped, _depth=_depth + 1)}{suffix}"

        masked = _EMBEDDED_URL_PATTERN.sub(_replace_url, masked)

    masked = _PRIVATE_KEY_BLOCK_PATTERN.sub(REDACTED_VALUE, masked)
    masked = _BEARER_PATTERN.sub(rf"\1 {REDACTED_VALUE}", masked)
    masked = _BASIC_AUTH_PATTERN.sub(_redact_basic_match, masked)
    masked = _JWT_PATTERN.sub(REDACTED_VALUE, masked)
    masked = _API_KEY_PATTERN.sub(REDACTED_VALUE, masked)
    masked = _CARD_CANDIDATE_PATTERN.sub(_redact_card_match, masked)
    return masked


def redact_string(value: str) -> str:
    """Mask inline tokens, JWTs, API keys, private keys, embedded URLs, and Luhn-valid cards."""
    return _redact_string_impl(value, _depth=0)


def redact_target_and_payload(
    target: dict[str, Any],
    payload: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return sanitized copies of event `target` and `payload` dictionaries."""
    clean_target = _sanitize_mapping(target)
    clean_payload = _sanitize_mapping(payload)

    input_type = str(clean_target.get("input_type", "")).lower()
    target_name = str(clean_target.get("name", ""))
    target_id = str(clean_target.get("id", ""))
    aria_label = str(clean_target.get("aria_label", ""))
    label_text = str(clean_target.get("label", ""))
    placeholder = str(clean_target.get("placeholder", ""))
    test_id = str(clean_target.get("test_id", ""))
    title = str(clean_target.get("title", ""))
    autocomplete = str(clean_target.get("autocomplete", "")).lower()

    is_sensitive_target = (
        input_type in _SENSITIVE_INPUT_TYPES
        or is_sensitive_key(target_name)
        or is_sensitive_key(target_id)
        or is_sensitive_key(aria_label)
        or is_sensitive_key(label_text)
        or is_sensitive_key(placeholder)
        or is_sensitive_key(test_id)
        or is_sensitive_key(title)
        or any(tok in autocomplete for tok in _SENSITIVE_AUTOCOMPLETE_TOKENS)
    )

    if is_sensitive_target:
        redacted_any = False
        for field in ("value", "text", "selected_text"):
            if field in clean_payload and clean_payload[field]:
                clean_payload[field] = REDACTED_VALUE
                redacted_any = True
        if "key" in clean_payload and clean_payload["key"]:
            key_str = str(clean_payload["key"])
            if key_str not in _NON_SECRET_KEYS:
                clean_payload["key"] = REDACTED_VALUE
                redacted_any = True
        if redacted_any or "value" in clean_payload:
            clean_payload["redacted"] = True
    else:
        # If inline secret redaction mutated an input/select value, flag it as redacted
        # so downstream processing, codegen, and reproduction never treat it as literal data.
        for field in ("value", "selected_text"):
            raw_val = payload.get(field)
            clean_val = clean_payload.get(field)
            if isinstance(raw_val, str) and isinstance(clean_val, str) and clean_val != raw_val:
                clean_payload["redacted"] = True
                break

    return clean_target, clean_payload


def _is_url_key(key: str) -> bool:
    key_lower = key.lower()
    return key_lower in _URL_KEYS or key_lower.endswith("_url")


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _sanitize_mapping(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    return value


def _sanitize_mapping(data: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in data.items():
        if _is_url_key(key) and isinstance(value, str):
            sanitized[key] = redact_url(value)
        elif is_sensitive_key(key):
            sanitized[key] = REDACTED_VALUE if value else ""
        else:
            sanitized[key] = _sanitize_value(value)
    return sanitized
