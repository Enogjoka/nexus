"""
Healthchecks.io pings (Task P1b) — the outside alarm.

A ping URL is a credential: anyone holding it can mark the check healthy. So
this module never logs, never returns and never raises anything that carries
the URL. Callers get (ok, detail) where `detail` is a URL-free description
("HTTP 200", "URLError", "timeout") that is safe to log.

urllib, not requests: requests' urllib3 layer logs the request path (which
holds the check's UUID) at DEBUG; urllib logs nothing.
"""
import socket
import urllib.error
import urllib.request
from typing import Optional, Tuple

DEFAULT_TIMEOUT_SECONDS = 10
_USER_AGENT = "nexus-healthchecks/1"


def fail_url(url: str) -> str:
    """The same check's failure endpoint: the URL with /fail appended."""
    return url.rstrip("/") + "/fail"


def ping(url: Optional[str], fail: bool = False, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Tuple[bool, str]:
    """
    One GET to the check (or its /fail endpoint). Never raises.
    Returns (True, "HTTP 2xx") on success, otherwise (False, <URL-free reason>).
    """
    if not url:
        return False, "not configured"
    target = fail_url(url) if fail else url
    try:
        request = urllib.request.Request(target, headers={"User-Agent": _USER_AGENT}, method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return False, "timeout"
        return False, f"URLError ({type(reason).__name__})"
    except Exception as exc:  # malformed URL, SSL, anything: type only
        return False, type(exc).__name__
    if 200 <= int(status) < 300:
        return True, f"HTTP {status}"
    return False, f"HTTP {status}"
