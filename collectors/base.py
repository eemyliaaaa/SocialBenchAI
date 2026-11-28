"""Shared types and safe HTTP helpers for official social APIs."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


REQUEST_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class CollectorError(Exception):
    """An official API request failed or returned unusable data."""


class CollectorUnavailable(CollectorError):
    """The platform cannot be queried with the current access/configuration."""


class RateLimitError(CollectorError):
    """The provider asked the client to stop sending requests."""


@dataclass
class PublicComment:
    text: str
    external_id: str | None = None
    published_at: str | None = None


@dataclass
class PublicPost:
    external_id: str
    post_url: str
    account_name: str | None = None
    caption: str | None = None
    published_at: str | None = None
    likes: int | None = None
    shares: int | None = None
    views: int | None = None
    comment_count: int | None = None
    comments: list[PublicComment] = field(default_factory=list)


@dataclass
class CollectionBatch:
    posts: list[PublicPost] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_social_url(platform, value, *, required=False):
    """Validate a public URL's scheme and host without fetching the URL."""

    raw = (value or "").strip()
    if not raw:
        if required:
            raise CollectorError("Enter a public account URL or post URL.")
        return None

    allowed_hosts = {
        "facebook": {"facebook.com", "www.facebook.com", "m.facebook.com"},
        "instagram": {"instagram.com", "www.instagram.com"},
        "tiktok": {"tiktok.com", "www.tiktok.com", "vm.tiktok.com"},
    }.get(platform, set())

    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError as error:
        raise CollectorError("Enter a valid public social media URL.") from error

    if parsed.scheme.lower() != "https" or host not in allowed_hosts:
        raise CollectorError(
            f"The URL must use HTTPS and belong to {platform.title()}."
        )
    if parsed.username or parsed.password:
        raise CollectorError("URLs containing account credentials are not allowed.")
    return parsed


def normalize_username(value):
    return (value or "").strip().lstrip("@").strip("/")


def api_json(url, *, method="GET", headers=None, body=None, form_data=None,
             provider="The platform API"):
    """Make a bounded request to a fixed official API endpoint."""

    if body is not None and form_data is not None:
        raise ValueError("Use JSON or form data, not both.")

    request_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    elif form_data is not None:
        from urllib.parse import urlencode

        data = urlencode(form_data).encode("utf-8")
        request_headers.setdefault(
            "Content-Type", "application/x-www-form-urlencoded"
        )

    request = Request(url, data=data, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise CollectorError(f"{provider} response exceeded the size limit.")
    except HTTPError as error:
        raw = error.read(4096)
        message = _provider_error(raw)
        if error.code == 429 or "rate limit" in message.lower():
            raise RateLimitError(
                f"{provider} rate limit reached. Wait before trying again."
            ) from error
        raise CollectorError(
            f"{provider} returned HTTP {error.code}: {message}"
        ) from error
    except URLError as error:
        raise CollectorError(
            f"Could not reach {provider}. Check the connection and try again."
        ) from error
    except TimeoutError as error:
        raise CollectorError(
            f"{provider} did not respond within {REQUEST_TIMEOUT_SECONDS} seconds."
        ) from error

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CollectorError(f"{provider} returned invalid JSON.") from error

    api_error = payload.get("error") if isinstance(payload, dict) else None
    if api_error:
        if isinstance(api_error, dict):
            message = str(api_error.get("message") or api_error.get("code") or "API error")
            error_code = str(api_error.get("code", "")).lower()
            if (error_code in {
                    "rate_limit_exceeded", "rate_limited", "4", "17", "32",
                    "613", "80001", "80002", "80005", "429",
                }
                    or "rate limit" in message.lower()
                    or "too many calls" in message.lower()):
                raise RateLimitError(
                    f"{provider} rate limit reached. Wait before trying again."
                )
            raise CollectorError(f"{provider}: {message[:400]}")
        raise CollectorError(f"{provider}: {str(api_error)[:400]}")
    return payload


def _provider_error(raw):
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "request rejected"
    error = payload.get("error", payload) if isinstance(payload, dict) else {}
    if isinstance(error, dict):
        message = error.get("message") or error.get("description") or error.get("code")
        return str(message or "request rejected")[:400]
    return str(error)[:400]


def iso_from_epoch(value):
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def optional_int(value):
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None
