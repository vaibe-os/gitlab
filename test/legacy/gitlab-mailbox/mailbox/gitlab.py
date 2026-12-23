"""GitLab REST operations for a dedicated mailbox service account."""

import base64
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import yaml

from members import _Loader

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_BRANCH = re.compile(rf"mailbox/{_UUID}/{_UUID}")
_LOGIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,253}[A-Za-z0-9_]")
_TITLE = "Draft: Review incoming task proposal"


def _require(condition, message="Unexpected GitLab response"):
    if not condition:
        raise RuntimeError(message)


def _valid_login(name):
    return (isinstance(name, str) and _LOGIN.fullmatch(name) and ".." not in name
            and not name.lower().endswith((".git", ".atom")))


def _positive(value):
    return type(value) is int and value > 0


def _sha(commit):
    value = commit.get("id") if isinstance(commit, dict) else None
    _require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value))
    return value


def _one_user(rows, uid):
    return (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and _positive(rows[0].get("id")) and rows[0]["id"] == uid)


class GitLab:
    def __init__(self, api, project_id: int, bot: str, instance_id: str, *, expected_head=None):
        _require(_positive(project_id) and _valid_login(bot), "Invalid GitLab configuration")
        _require(isinstance(instance_id, str) and re.fullmatch(_UUID, instance_id),
                 "Invalid destination instance ID")
        self.instance_id = instance_id
        self.expected_head = expected_head
        self.api = api
        self.project_id = project_id
        self.project = f"/api/v4/projects/{project_id}"
        self.bot = bot
        self._resolved = {}

    def _member(self, uid, name):
        _require(_positive(uid))
        member = self.api("GET", f"{self.project}/members/all/{uid}")
        _require(isinstance(member, dict) and member.get("id") == uid
                 and member.get("username") == name and member.get("state") == "active"
                 and type(member.get("access_level")) is int and member["access_level"] >= 30,
                 "Active GitLab project membership required")
        expiry = member.get("expires_at")
        if expiry is not None:
            _require(isinstance(expiry, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry)
                     and expiry > datetime.now(timezone.utc).date().isoformat(),
                     "Expired GitLab project membership")
        return member

    def _check_target(self):
        project = self.api("GET", self.project)
        _require(isinstance(project, dict) and project.get("id") == self.project_id
                 and project.get("visibility") == "private" and project.get("default_branch") == "main"
                 and not project.get("archived"), "Unexpected GitLab destination")
        user = self.api("GET", "/api/v4/user")
        _require(isinstance(user, dict) and user.get("username") == self.bot
                 and user.get("state") == "active", "Unexpected GitLab service account")
        member = self._member(user.get("id"), self.bot)
        _require(member["access_level"] == 30, "Mailbox account must be a Developer")
        base = self._head("main")
        _require(base, "Missing main branch")
        _require(self.expected_head is None or base == self.expected_head, "Stale server checkout")
        file = self.api("GET", f"{self.project}/repository/files/vaibe.yaml?ref={base}")
        _require(isinstance(file, dict) and file.get("encoding") == "base64"
                 and file.get("commit_id") == base and file.get("file_path") == "vaibe.yaml"
                 and isinstance(file.get("content"), str) and len(file["content"]) <= 2 << 20,
                 "Unexpected GitLab instance file")
        try:
            data = base64.b64decode(file["content"].replace("\n", ""), validate=True)
            instance = yaml.load(data.decode("utf-8-sig"), Loader=_Loader)
        except (ValueError, TypeError, RecursionError, OverflowError, yaml.YAMLError):
            raise RuntimeError("Invalid GitLab instance manifest") from None
        _require(isinstance(instance, dict) and isinstance(instance.get("schema"), dict)
                 and instance["schema"].get("kind") == "Instance"
                 and isinstance(instance.get("network"), dict)
                 and instance["network"].get("id") == self.instance_id,
                 "GitLab repository belongs to another instance")
        return user["id"], base

    def resolve(self, username: str) -> int:
        _require(_valid_login(username) and username.casefold() != self.bot.casefold(),
                 "Invalid GitLab participant")
        users = self.api("GET", "/api/v4/users?" + urlencode({"username": username}))
        _require(isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict),
                 "Expected one GitLab user")
        user = users[0]
        _require(user.get("username") == username and user.get("state") == "active"
                 and not user.get("bot"), "Expected an active GitLab participant")
        uid = user.get("id")
        self._member(uid, username)
        self._resolved[uid] = username
        return uid

    def _normalize(self, mr, branch, bot_id, assignee_id, reviewer_id):
        _require(isinstance(mr, dict) and _positive(mr.get("iid"))
                 and mr.get("state") in ("opened", "closed", "merged")
                 and mr.get("source_project_id") == mr.get("target_project_id") == self.project_id
                 and mr.get("source_branch") == branch and mr.get("target_branch") == "main"
                 and isinstance(mr.get("author"), dict) and mr["author"].get("id") == bot_id,
                 "Unexpected mailbox merge request")
        if mr["state"] == "opened":
            _require(_one_user([mr.get("assignee")], assignee_id)
                     and ("assignees" not in mr or _one_user(mr["assignees"], assignee_id))
                     and _one_user(mr.get("reviewers"), reviewer_id),
                     "Mailbox MR assignments changed; inspect it manually")
        return {"iid": mr["iid"], "state": mr["state"]}

    def _lookup(self, branch, bot_id, assignee_id, reviewer_id):
        _require(_positive(assignee_id) and _positive(reviewer_id), "Invalid participant ID")
        query = urlencode({"scope": "all", "state": "all", "source_branch": branch, "per_page": 2})
        rows = self.api("GET", f"{self.project}/merge_requests?{query}")
        _require(isinstance(rows, list) and len(rows) <= 1, "Cannot identify a unique mailbox MR")
        return self._normalize(rows[0], branch, bot_id, assignee_id, reviewer_id) if rows else None

    def existing(self, branch: str, assignee_id: int, reviewer_id: int) -> dict | None:
        _require(isinstance(branch, str) and _BRANCH.fullmatch(branch), "Invalid mailbox branch")
        bot_id, _ = self._check_target()
        prior = self._lookup(branch, bot_id, assignee_id, reviewer_id)
        if not prior:
            _require(self._head(branch) is None, "Mailbox branch exists without an MR; inspect it manually")
        return prior

    def _head(self, branch):
        row = self.api("GET", f"{self.project}/repository/branches/{quote(branch, safe='')}")
        if row is None:
            return None
        _require(isinstance(row, dict) and row.get("name") == branch)
        return _sha(row.get("commit"))

    def publish(self, branch: str, description: str, assignee_id: int, reviewer_id: int,
                *, before_write=None) -> dict:
        _require(isinstance(branch, str) and _BRANCH.fullmatch(branch), "Invalid mailbox branch")
        bot_id, base = self._check_target()
        prior = self._lookup(branch, bot_id, assignee_id, reviewer_id)
        if prior:
            return {**prior, "reused": True}
        _require(isinstance(description, str) and 0 < len(description) <= 1_048_576,
                 "Invalid MR description")
        for uid in {assignee_id, reviewer_id}:
            _require(uid != bot_id and uid in self._resolved,
                     "Resolve GitLab participants before publishing")
            self._member(uid, self._resolved[uid])

        # An orphaned branch could belong to another user. Never force-push,
        # append to or adopt it, even after an interrupted creation attempt.
        _require(self._head(branch) is None, "Mailbox branch exists without an MR; inspect it manually")
        if before_write is not None:
            before_write()
        commit = self.api("POST", f"{self.project}/repository/commits", {
            "branch": branch, "start_sha": base, "allow_empty": True,
            "commit_message": "📥 chore(mailbox): receive task proposal",
        })
        head = _sha(commit)
        _require(head != base and commit.get("parent_ids") == [base] and self._head(branch) == head,
                 "Unexpected mailbox commit")
        # A concurrent worker may have finished (and removed its branch)
        # between the first lookup and branch creation.
        prior = self._lookup(branch, bot_id, assignee_id, reviewer_id)
        if prior:
            return {**prior, "reused": True}
        mr = self.api("POST", f"{self.project}/merge_requests", {
            "source_branch": branch, "target_branch": "main", "title": _TITLE,
            "description": description, "assignee_id": assignee_id, "reviewer_ids": [reviewer_id],
            "squash": True, "remove_source_branch": True,
        })
        result = self._normalize(mr, branch, bot_id, assignee_id, reviewer_id)
        _require(result["state"] == "opened" and mr.get("draft") is True
                 and mr.get("sha") in (None, "", head),
                 "Verify the created mailbox MR manually")
        return {**result, "reused": False}
