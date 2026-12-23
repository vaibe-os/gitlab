"""No network or real GitLab credentials are used by these tests."""

import base64
import unittest
from urllib.parse import parse_qs, unquote, urlsplit
from unittest.mock import patch
from uuid import uuid4

from gitlab import GitLab

PROJECT = "/api/v4/projects/71"
INSTANCE_ID = str(uuid4())
BRANCH = f"mailbox/{uuid4()}/{uuid4()}"
BASE, HEAD = "1" * 40, "2" * 40


class FakeAPI:
    def __init__(self):
        self.target = {"id": 71, "default_branch": "main", "visibility": "private"}
        self.members = {
            name: {"id": uid, "username": name, "state": "active", "access_level": access}
            for name, uid, access in (("mail-service", 10, 30), ("alex", 11, 30), ("lee", 12, 50))
        }
        self.bot = self.members["mail-service"]
        self.heads = {"main": BASE}
        self.manifest = f"schema: {{kind: Instance, version: 1.0}}\nnetwork: {{id: {INSTANCE_ID}}}\n"
        self.mrs = []
        self.posts = []
        self.lose_response = None

    def __call__(self, method, url, body=None):
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        if method == "GET":
            if path == PROJECT:
                return self.target
            if path == "/api/v4/user":
                return self.bot
            if path == "/api/v4/users":
                name, = query["username"]
                return [self.members[name]] if name in self.members else []
            if path.startswith(PROJECT + "/members/all/"):
                uid = int(path.rsplit("/", 1)[1])
                return next((m for m in self.members.values() if m["id"] == uid), None)
            if path == PROJECT + "/merge_requests":
                if query != {"scope": ["all"], "state": ["all"], "source_branch": [BRANCH], "per_page": ["2"]}:
                    raise AssertionError("MR lookup must include closed, merged and other authors")
                return self.mrs
            if path == PROJECT + "/repository/files/vaibe.yaml":
                if query != {"ref": [BASE]}:
                    raise AssertionError("instance manifest must reference the checked commit")
                return {"encoding": "base64", "file_path": "vaibe.yaml", "commit_id": BASE,
                        "content": base64.b64encode(self.manifest.encode()).decode()}
            if path.startswith(PROJECT + "/repository/branches/"):
                branch = unquote(path.rsplit("/", 1)[1])
                if branch in self.heads:
                    return {"name": branch, "commit": {"id": self.heads[branch]}}
                return None
        if method == "POST":
            self.posts.append((path, body))
            if path == PROJECT + "/repository/commits":
                if body["branch"] in self.heads:
                    raise AssertionError("write to existing branch")
                self.heads[body["branch"]] = HEAD
                result = {"id": HEAD, "parent_ids": [body["start_sha"]]}
            elif path == PROJECT + "/merge_requests":
                result = {
                    **body, "state": "opened", "iid": 33, "sha": HEAD,
                    "draft": body["title"].startswith("Draft: "), "author": self.bot,
                    "source_project_id": 71, "target_project_id": 71,
                    "assignee": {"id": body["assignee_id"]},
                    "reviewers": [{"id": uid} for uid in body["reviewer_ids"]],
                }
                self.mrs.append(result)
            else:
                raise AssertionError("unapproved write")
            if self.lose_response == path:
                raise RuntimeError("response lost")
            return result
        raise AssertionError("unexpected API operation")


class MailboxGitLabTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.git = GitLab(self.api, 71, "mail-service", INSTANCE_ID)

    def send(self, who="alex"):
        return self.git.publish(BRANCH, "Description", self.git.resolve(who), self.git.resolve("lee"))

    def test_create_and_replay_all_states(self):
        self.assertIsNone(self.git.existing(BRANCH, 11, 12))
        self.assertEqual(self.send(), {"iid": 33, "state": "opened", "reused": False})
        (_, commit), (_, mr) = self.api.posts
        self.assertEqual(commit["branch"], BRANCH)
        self.assertEqual(commit["start_sha"], BASE)
        self.assertTrue(commit["allow_empty"])
        self.assertFalse(commit.get("actions") or commit.get("force"))
        self.assertEqual(mr["assignee_id"], 11)
        self.assertEqual(mr["reviewer_ids"], [12])
        self.assertTrue(mr["squash"] and mr["remove_source_branch"])
        self.assertEqual(mr["target_branch"], "main")
        del self.api.heads[BRANCH]
        for state in ("opened", "closed", "merged"):
            self.api.mrs[0]["state"] = state
            self.assertEqual(self.git.existing(BRANCH, 11, 12), {"iid": 33, "state": state})
            self.assertEqual(self.send(), {"iid": 33, "state": state, "reused": True})
        self.assertEqual(len(self.api.posts), 2)

    def test_lost_mr_response(self):
        self.api.lose_response = PROJECT + "/merge_requests"
        with self.assertRaises(RuntimeError):
            self.send("lee")
        self.assertTrue(self.send("lee")["reused"])
        self.assertEqual(len(self.api.posts), 2)

    def test_lost_commit_response_requires_manual_review(self):
        self.api.lose_response = PROJECT + "/repository/commits"
        with self.assertRaises(RuntimeError):
            self.send()
        with self.assertRaisesRegex(RuntimeError, "inspect"):
            self.send()
        self.assertEqual(len(self.api.posts), 1)

    def test_changed_branch_after_creation(self):
        with patch.object(self.git, "_head", side_effect=[BASE, None, "a" * 40]):
            with self.assertRaisesRegex(RuntimeError, "Unexpected mailbox commit"):
                self.send()
        self.assertEqual(len(self.api.posts), 1)

    def test_parallel_delivery_finishes_before_publish(self):
        prior = {"iid": 11, "state": "closed"}
        with patch.object(self.git, "_lookup", side_effect=[None, prior]):
            self.assertEqual(self.send(), {**prior, "reused": True})
        self.assertEqual(len(self.api.posts), 1)

    def test_reject_foreign_mr_and_collisions(self):
        self.send()
        mr = self.api.mrs[0]
        for change in ({"author": {"id": 11}}, {"source_project_id": 79}, {"target_project_id": 79},
                       {"target_branch": "elsewhere"}, {"source_branch": "other"}, {"iid": False}):
            self.api.mrs = [{**mr, **change}]
            with self.assertRaises(RuntimeError):
                self.send()
        self.api.mrs = [mr, mr]
        with self.assertRaises(RuntimeError):
            self.send()
        self.assertEqual(len(self.api.posts), 2)

    def test_reject_bad_routes_and_accounts(self):
        for branch in ("main", BRANCH + "/bad", "mailbox/../../main", BRANCH + "\n"):
            with self.assertRaises(RuntimeError):
                self.git.existing(branch, 11, 12)
        for username in ("ALEx", "mail-service", "unknown", "alex&state=active"):
            with self.assertRaises(RuntimeError):
                self.git.resolve(username)
        with self.assertRaises(RuntimeError):
            self.git.publish(BRANCH, "Description", 11, 12)
        self.assertEqual(self.api.posts, [])

    def test_reject_inactive_members(self):
        for member, attribute, value in (("alex", "access_level", 20), ("alex", "bot", True),
                                         ("lee", "expires_at", "2000-01-01"),
                                         ("lee", "state", "blocked"), ("mail-service", "access_level", 40)):
            with self.subTest(member=member, attribute=attribute), patch.dict(
                self.api.members[member], {attribute: value}
            ), self.assertRaises(RuntimeError):
                self.send()
            self.assertEqual(self.api.posts, [])

    def test_reject_wrong_repository_or_token(self):
        self.api.bot = self.api.members["alex"]
        with self.assertRaises(RuntimeError):
            self.send()
        self.api.bot = self.api.members["mail-service"]
        self.api.target["visibility"] = "public"
        with self.assertRaises(RuntimeError):
            self.send()
        self.assertEqual(self.api.posts, [])

    def test_bad_repository_manifest_stops_before_writing(self):
        manifest = self.api.manifest
        for data in (manifest.replace(INSTANCE_ID, str(uuid4())),
                     manifest.replace("Instance", "Package"),
                     manifest + "network: {id: " + INSTANCE_ID + "}\n",
                     "schema: {kind: Instance}", "invalid: [sensitive"):
            self.api.manifest = data
            with self.assertRaises(RuntimeError) as failure:
                self.send()
            self.assertNotIn("sensitive", str(failure.exception))
            with self.assertRaises(RuntimeError):
                self.git.existing(BRANCH, 11, 12)
        self.assertEqual(self.api.posts, [])

    def test_reject_new_target_on_recheck(self):
        self.assertIsNone(self.git.existing(BRANCH, 11, 12))
        self.api.manifest = self.api.manifest.replace(INSTANCE_ID, str(uuid4()))
        with self.assertRaises(RuntimeError):
            self.send()
        self.assertEqual(self.api.posts, [])

    def test_open_mr_requires_current_reviewer_and_assignee(self):
        self.send()
        mr = self.api.mrs[0]
        for change in ({"assignee": {"id": 12}}, {"reviewers": [{"id": 11}]},
                       {"assignees": [{"id": 11}, {"id": 12}]}, {"reviewers": []}):
            self.api.mrs = [{**mr, **change}]
            with self.assertRaisesRegex(RuntimeError, "inspect"):
                self.git.existing(BRANCH, 11, 12)
            with self.assertRaisesRegex(RuntimeError, "inspect"):
                self.send()
        for state in ("closed", "merged"):
            self.api.mrs[0]["state"] = state
            self.assertEqual(self.send(), {"iid": 33, "state": state, "reused": True})
        self.assertEqual(len(self.api.posts), 2)
