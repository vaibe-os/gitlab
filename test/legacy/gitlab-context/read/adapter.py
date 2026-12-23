"""Build and validate one GitLab issue read. The caller pins the origin."""

import re
from urllib.parse import quote, urlsplit

PROVIDER = "gitlab"


def origin(host):
    if not isinstance(host, str) or not re.fullmatch(
        r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?", host
    ):
        raise ValueError("expected HTTPS origin")
    url = urlsplit(host)
    if not url.hostname or url.port == 0:
        raise ValueError("invalid origin")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
           for label in url.hostname.split(".")):
        raise ValueError("invalid hostname")
    return url.hostname, url.port or 443


def _validate_target(project: str, issue: str) -> None:
    if not isinstance(project, str) or "/" not in project:
        raise ValueError("Expected a namespaced GitLab project")
    for part in project.split("/"):
        if (
            not re.fullmatch(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", part)
            or part.lower().endswith((".git", ".atom"))
        ):
            raise ValueError("Invalid GitLab path")
    if not isinstance(issue, str) or not re.fullmatch(r"[1-9][0-9]*", issue):
        raise ValueError("Invalid GitLab IID")


def issue_path(project: str, issue: str) -> str:
    """Return a validated relative path for a GitLab issue."""
    _validate_target(project, issue)
    return f"/api/v4/projects/{quote(project, safe='')}/issues/{issue}"


def parse_issue(project: str, issue: str, body: dict) -> dict:
    """Verify the project path and local IID before returning untrusted issue text."""
    _validate_target(project, issue)
    if (
        not isinstance(body, dict)
        or type(body.get("iid")) is not int
        or str(body["iid"]) != issue
        or not isinstance(body.get("references"), dict)
        or body["references"].get("full") != f"{project}#{issue}"
    ):
        raise ValueError("Unexpected GitLab issue")
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Invalid GitLab title")
    if "description" not in body or not isinstance(body["description"], (str, type(None))):
        raise ValueError("Invalid GitLab description")
    if body.get("state") not in ("opened", "closed"):
        raise ValueError("Invalid GitLab state")
    return {"title": title, "description": body["description"] or "", "status": body["state"]}
