"""Bounded retries for read-only public lookups. Never wrap a website action in a retry."""
import socket
import ssl
from datetime import datetime, timedelta
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError


DELAYS = (60, 120)
CLI_DELAYS = (3, 10)
_TEMPORARY = {408, 500, 502, 503, 504}


def transient_error(exc):
    if isinstance(exc, HTTPError):
        return exc.code in _TEMPORARY
    if isinstance(exc, URLError):
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            return False
        return True
    return isinstance(exc, (ConnectionError, TimeoutError, ssl.SSLEOFError, socket.gaierror, IncompleteRead))


def transient_oa(attempts):
    codes = {str(a.get("status")) for a in attempts}
    if codes & {"429", "skipped (429)", "401", "403", "target exists", "write error"} or any(a.get("challenge") for a in attempts):
        return False
    return bool(codes & ({str(code) for code in _TEMPORARY} |
                         {"time cap", "TimeoutError", "URLError", "ConnectionError", "request deadline exceeded"}))


def schedule(kind, count):
    if type(count) is not int or not 0 <= count < len(DELAYS):
        return None
    next_at = datetime.now().astimezone() + timedelta(seconds=DELAYS[count])
    return dict(kind=kind, count=count + 1, next_at=next_at.isoformat(timespec="seconds"))


def pending(item):
    """Only expose retry metadata while a lookup remains outstanding."""
    if item.get("request_confirmed"):
        retry = item.get("publish_retry") or {}
        if retry.get("kind") == "reference" and retry.get("next_at") and not item.get("publish_blocked"):
            return retry
    else:
        oa = item.get("oa_check") or {}
        if oa.get("retry_at"):
            return dict(kind="oa", count=oa.get("retry_count", 1), next_at=oa["retry_at"])
    return None
