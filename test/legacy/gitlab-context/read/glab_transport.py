"""Read one linked GitLab issue with the user's glab profile.

glab owns authentication and HTTP, including any automatic redirects. Only
connect to trusted GitLab servers. The final issue identity is checked again.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Timer
from urllib.parse import urlsplit

import adapter

MAX_BYTES = 2 * 1024 * 1024
MAX_HEADERS = 64 * 1024
TIMEOUT = 15


class TooLarge(Exception):
    pass


def _environment():
    # Keep OS keyring access. Drop debug/trace flags, inherited tokens, API
    # overrides, CI settings and variables that redirect the Git working tree.
    keep = ("HOME", "USER", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
            "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PATH"] = os.pathsep.join(p for p in os.get_exec_path()
                                  if os.path.isabs(p) and not Path(p).resolve().is_relative_to(Path.cwd()))
    env.update(GLAB_CHECK_UPDATE="false", NO_COLOR="1")
    return env


def _run(exe, args, env, limit):
    # Read a bounded prefix. Do not retain stderr, which can include private
    # diagnostics. A stalled pipe must time out even before the first byte.
    with subprocess.Popen(
        [exe, *args], cwd=Path.home().anchor, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, shell=False,
    ) as process:
        timer = Timer(TIMEOUT, process.kill)
        timer.start()
        try:
            output = process.stdout.read(limit + 1)
            if len(output) > limit:
                process.kill()
                raise TooLarge
            return process.wait(), output
        finally:
            timer.cancel()


def _check_host(exe, authority, env):
    # An explicit default HTTPS port is the same API endpoint. Still use
    # the manifest authority to select the glab login profile.
    hosts = {"", authority}
    if ":" not in authority:
        hosts.add(authority + ":443")
    elif authority.endswith(":443"):
        hosts.add(authority.removesuffix(":443"))
    for key, allowed in (
        ("api_host", hosts),
        ("api_protocol", ("", "https")),
        ("skip_tls_verify", ("", "false")),
    ):
        code, raw = _run(exe, ["config", "get", key, "--host", authority], env, 1024)
        if code or raw.decode().strip().lower() not in allowed:
            return False
    return True


def _parse(code, output, project, issue):
    # --include puts the response status before any JSON, even on HTTP errors.
    parts = re.split(rb"\r?\n\r?\n", output, maxsplit=1)
    status = re.match(rb"HTTP/[0-9.]+ ([1-5][0-9]{2})\b", parts[0])
    if not status:
        return {"error": "glab_failed" if code else "invalid_response"}
    if status[1] != b"200":
        return {"error": "http_" + status[1].decode("ascii")}
    if code:
        return {"error": "glab_failed"}
    if len(parts) != 2 or len(parts[0]) > MAX_HEADERS:
        return {"error": "invalid_response"}
    if len(parts[1]) > MAX_BYTES:
        return {"error": "response_too_large"}
    body = json.loads(parts[1])
    return {"data": adapter.parse_issue(project, issue, body)}


def read(host: str, project: str, issue: str) -> dict:
    """Use the glab profile for the server selected by the project manifest."""
    try:
        if not isinstance(host, str) or not re.fullmatch(
            r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?", host
        ) or urlsplit(host).port == 0:
            return {"error": "invalid_binding_or_id"}
        authority = urlsplit(host).netloc.lower()
        path = adapter.issue_path(project, issue)
        env = _environment()
        exe = shutil.which("glab", path=env["PATH"])
        if not exe:
            return {"error": "glab_not_found"}
        if not _check_host(exe, authority, env):
            return {"error": "glab_host_mismatch"}
        code, user = _run(exe, ["config", "get", "user", "--host", authority], env, 1024)
        if code or not user.strip():
            return {"error": "glab_login_required"}
        env.update(GITLAB_API_HOST=authority, GLAB_API_PROTOCOL="https", API_PROTOCOL="https",
                   GLAB_SKIP_TLS_VERIFY="false", SKIP_TLS_VERIFY="false")
        args = ["api", "--hostname", authority, "--method", "GET", "--include",
                path.removeprefix("/api/v4/")]
        code, output = _run(exe, args, env, MAX_BYTES + MAX_HEADERS + 4)
        return _parse(code, output, project, issue)
    except TooLarge:
        return {"error": "response_too_large"}
    except (OSError, subprocess.SubprocessError):
        return {"error": "glab_unavailable"}
    except (ValueError, RecursionError, OverflowError):
        return {"error": "invalid_or_mismatched_response"}
