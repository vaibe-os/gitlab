"""Bounded JSON transport for administrator-configured services."""

from http.client import HTTPException
import json
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def service(origin, token, *, model=False):
    """Use a separate HTTPS origin, credential and path family for each API."""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        raise RuntimeError("invalid origin") from None
    if (not token or not parts.hostname or parts.scheme != "https"
            or parts.username is not None or parts.password is not None
            or port == 0 or origin != "https://" + parts.netloc
            or any(c.isspace() or c in "\\?#" for c in origin)):
        raise RuntimeError("invalid service configuration")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    headers = {"Content-Type": "application/json"}
    if model:
        headers["Authorization"] = "Bearer " + token
    else:
        headers["PRIVATE-TOKEN"] = token

    def request(method, path, body=None):
        allowed = ((method == "POST" and path == "/v1/chat/completions") if model
                   else method in {"GET", "POST"} and path.startswith("/api/v4/"))
        if not allowed or any(c in path for c in ("#", "\\", "\r", "\n")):
            raise RuntimeError("invalid service path")
        try:
            data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
            req = urllib.request.Request(origin + path, data=data, headers=headers, method=method)
            with opener.open(req, timeout=30) as response:
                limit = 2 << 20
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise RuntimeError("oversized service response")
                if model and response.headers.get("x-pii-masking") != "on":
                    raise RuntimeError("masking not confirmed")
                return json.loads(raw)
        except urllib.error.HTTPError as error:
            error.close()
            if method == "GET" and error.code == 404:
                return None
            raise RuntimeError(f"service HTTP {error.code}") from None
        except (HTTPException, OSError, ValueError, RecursionError, urllib.error.URLError):
            raise RuntimeError("invalid or unavailable service response") from None

    return request
