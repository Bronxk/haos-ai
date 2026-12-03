"""Privacy filtering and outbound context receipts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SENSITIVE_KEY_PARTS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "bearer",
        "code",
        "credential",
        "latitude",
        "longitude",
        "password",
        "pin",
        "refresh_token",
        "secret",
        "token",
    }
)
LOCATION_KEYS = frozenset(
    {
        "coordinates",
        "gps_accuracy",
        "lat",
        "latitude",
        "lng",
        "location",
        "lon",
        "longitude",
    }
)
# Address-like attributes (for example from a geocoded location sensor) reveal
# where the home or a person is just like coordinates do.
ADDRESS_KEYS = frozenset(
    {
        "address",
        "administrative_area",
        "areas_of_interest",
        "country",
        "country_code",
        "destination",
        "feature_name",
        "formatted_address",
        "iso_country_code",
        "locality",
        "origin",
        "postal_address",
        "postal_code",
        "premises",
        "street",
        "street_address",
        "sub_administrative_area",
        "sub_locality",
        "sub_thoroughfare",
        "thoroughfare",
        "zip_code",
    }
)
SAFE_LOCATION_KEYS = frozenset({"source_type"})
REDACTION_MARKER = "[REDACTED]"
URL_CREDENTIALS_RE = re.compile(r"(https?://)([^/@:\s]+):([^/@\s]+)@", re.I)
BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I)
SECRET_ASSIGNMENT_RE = re.compile(
    r"\b(access[_ -]?token|api[_ -]?key|password|pin|secret)"
    r"(\s*[:=]\s*)"
    # `&` belongs to the value: a secret like "p&ssw0rd" must be withheld whole,
    # even if that also hides the rest of a query string.
    r"([^\s,;]+)",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
# Query, fragment (OAuth `#code=`) and matrix (`;token=`) parameters.
QUERY_PARAM_RE = re.compile(r"([?&#;])([A-Za-z0-9_.-]+)=([^&#;\s\"'<>]*)")
SENSITIVE_QUERY_PARTS = frozenset(
    {"access_token", "api_key", "auth", "code", "key", "secret", "sig", "token"}
)


def exclude_ignored_entities(value: Any, ignored: set[str]) -> Any:
    """Withhold ignored entity, area, label and device IDs from outbound context."""
    ignored = {identifier for identifier in ignored if identifier}
    if not ignored:
        return value
    # A boundary may be a quote, comma, Jinja punctuation, or attribute dot;
    # underscores/hyphens belong to IDs. Do not match private_extra for private.
    pattern = re.compile(
        r"(?<![\w-])(?:" + "|".join(re.escape(item) for item in sorted(ignored))
        + r")(?![\w-])"
    )

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            if str(item.get("entity_id", "")) in ignored:
                return None
            return {
                key: cleaned
                for key, child in item.items()
                if not pattern.search(str(key))
                and (cleaned := walk(child)) is not None
            }
        if isinstance(item, list):
            return [cleaned for child in item if (cleaned := walk(child)) is not None]
        if isinstance(item, str):
            if item in ignored:
                return None
            # Preserve public values and shape while withholding embedded IDs.
            return pattern.sub("[IGNORED]", item)
        return item

    return walk(value)


def normalize_key(key: Any) -> str:
    """Fold case and treat spaces/hyphens as underscores (iOS Title Case keys)."""
    return str(key).casefold().replace(" ", "_").replace("-", "_")


def _is_sensitive_key(key: str, include_exact_location: bool) -> bool:
    normalized = normalize_key(key)
    if normalized in SAFE_LOCATION_KEYS:
        return False
    if normalized in LOCATION_KEYS or normalized in ADDRESS_KEYS:
        return not include_exact_location
    if normalized.startswith("gps") and normalized != "gps_accuracy":
        # gps, gps_position, gps_coordinates and similar variants.
        return not include_exact_location
    return any(part in normalized for part in SENSITIVE_KEY_PARTS)


def _redact_url(match: re.Match[str]) -> str:
    """Redact URL credentials, sensitive query values, and webhook IDs."""
    raw = match.group(0)
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        changed = parsed.username is not None or parsed.password is not None
        if changed:
            host = f"[REDACTED]@{host}"
        query: list[tuple[str, str]] = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if any(part in key.casefold() for part in SENSITIVE_QUERY_PARTS):
                query.append((key, "[REDACTED]"))
                changed = True
            else:
                query.append((key, value))
        path_parts = parsed.path.split("/")
        folded_path_parts = [part.casefold() for part in path_parts]
        if "webhook" in folded_path_parts:
            index = folded_path_parts.index("webhook")
            if index + 1 < len(path_parts) and path_parts[index + 1]:
                path_parts[index + 1] = "[REDACTED]"
                changed = True
        fragment = parsed.fragment
        if fragment:
            fragment_pairs = parse_qsl(fragment, keep_blank_values=True)
            if fragment_pairs:
                cleaned_fragment: list[tuple[str, str]] = []
                for key, value in fragment_pairs:
                    if any(
                        part in key.casefold()
                        for part in SENSITIVE_QUERY_PARTS
                    ):
                        cleaned_fragment.append((key, "[REDACTED]"))
                        changed = True
                    else:
                        cleaned_fragment.append((key, value))
                fragment = urlencode(cleaned_fragment)
        if not changed:
            return raw
        return urlunsplit(
            (
                parsed.scheme,
                host,
                "/".join(path_parts),
                urlencode(query),
                fragment,
            )
        )
    except ValueError:
        return raw


def _redact_query_param(match: re.Match[str]) -> str:
    """Redact sensitive query parameter values in relative URLs and paths."""
    sep, key, value = match.group(1), match.group(2), match.group(3)
    if not any(part in key.casefold() for part in SENSITIVE_QUERY_PARTS):
        return match.group(0)
    if value in (REDACTION_MARKER, "%5BREDACTED%5D"):
        return match.group(0)
    return f"{sep}{key}={REDACTION_MARKER}"


def redact_text(value: str) -> tuple[str, bool]:
    """Redact credential-like substrings inside free text."""
    updated, url_count = URL_CREDENTIALS_RE.subn(r"\1[REDACTED]@", value)
    url_updated = URL_RE.sub(_redact_url, updated)
    url_changed = url_updated != updated
    updated = url_updated
    query_updated = QUERY_PARAM_RE.sub(_redact_query_param, updated)
    query_changed = query_updated != updated
    updated = query_updated
    updated, bearer_count = BEARER_RE.subn("Bearer [REDACTED]", updated)
    updated, assignment_count = SECRET_ASSIGNMENT_RE.subn(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]",
        updated,
    )
    return updated, bool(
        url_count
        or url_changed
        or query_changed
        or bearer_count
        or assignment_count
    )


def sanitize(
    value: Any,
    *,
    include_exact_location: bool = False,
    max_string: int = 2000,
    max_items: int = 200,
) -> tuple[Any, list[str]]:
    """Return a JSON-safe, bounded, redacted value and redaction paths."""
    redactions: list[str] = []

    def walk(item: Any, path: str) -> Any:
        if isinstance(item, Mapping):
            cleaned: dict[str, Any] = {}
            for index, (raw_key, child) in enumerate(item.items()):
                if index >= max_items:
                    redactions.append(f"{path}.[truncated]")
                    break
                key = str(raw_key)
                child_path = f"{path}.{key}" if path else key
                if _is_sensitive_key(key, include_exact_location):
                    cleaned[key] = "[REDACTED]"
                    redactions.append(child_path)
                    continue
                cleaned[key] = walk(child, child_path)
            return cleaned
        if isinstance(item, Sequence) and not isinstance(
            item, str | bytes | bytearray
        ):
            output = [
                walk(child, f"{path}[{index}]")
                for index, child in enumerate(item[:max_items])
            ]
            if len(item) > max_items:
                redactions.append(f"{path}[truncated]")
            return output
        if isinstance(item, str):
            text, changed = redact_text(item[:max_string])
            if changed:
                redactions.append(path)
            if len(item) > max_string:
                redactions.append(f"{path}[truncated]")
                text += "…"
            return text
        if item is None or isinstance(item, bool | int | float):
            return item
        return str(item)[:max_string]

    return walk(value, ""), sorted(set(redactions))


def context_categories(payload: Mapping[str, Any]) -> list[str]:
    """Summarize top-level outbound context categories."""
    return sorted(
        str(key) for key, value in payload.items() if value not in (None, [], {})
    )
