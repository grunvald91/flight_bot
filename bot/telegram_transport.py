"""Explicit deployment proxy, with fail-closed production policy."""
import os
from urllib.parse import urlsplit

def telegram_proxy_url() -> str | None:
    value = os.getenv("TELEGRAM_PROXY_URL", "").strip()
    required = os.getenv("FLIGHT_REQUIRE_TELEGRAM_PROXY", "0") == "1"
    if not value:
        if required:
            raise RuntimeError("Telegram proxy required but not configured")
        return None
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
                 and parsed.port == 8891 and bool(parsed.username)
                 and bool(parsed.password) and parsed.path in ("", "/")
                 and not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError("Telegram proxy configuration invalid")
    return value
