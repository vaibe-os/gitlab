"""Offline examples for the GitLab read adapter."""

import unittest

import adapter


class GitLabRead(unittest.TestCase):
    def setUp(self):
        self.body = {
            "id": 947,
            "iid": 12,
            "references": {"full": "service/delivery#12"},
            "title": "Check the route",
            "description": "Close the local task",
            "state": "opened",
        }

    def test_request(self):
        self.assertEqual(adapter.PROVIDER, "gitlab")
        path = adapter.issue_path("a-b/team_1/delivery.v2", "12")
        self.assertEqual(path, "/api/v4/projects/a-b%2Fteam_1%2Fdelivery.v2/issues/12")

    def test_invalid_projects(self):
        for project in (
            None, 1, "", "123", "delivery", "/team/project", "a//b", "a/b/", "a/../b",
            "a/./b", "a/b.git", "a/b.atom", "a/b..c", "a/b?c", "a/b#c", "a/b%2Fc",
            "a/b\\c", "https://git.invalid/a/b", "a/b\n",
        ):
            with self.subTest(project=project):
                with self.assertRaises(ValueError):
                    adapter.issue_path(project, "12")
                with self.assertRaises(ValueError):
                    adapter.parse_issue(project, "12", self.body)

    def test_invalid_iids(self):
        for issue in (12, "", "0", "012", "+12", "#12", "12/notes", "12\n", "1\u0662"):
            with self.subTest(issue=issue):
                with self.assertRaises(ValueError):
                    adapter.issue_path("service/delivery", issue)
                with self.assertRaises(ValueError):
                    adapter.parse_issue("service/delivery", issue, self.body)

    def test_read_only_selected_fields(self):
        self.assertEqual(adapter.parse_issue("service/delivery", "12", self.body), {
            "title": "Check the route", "description": "Close the local task", "status": "opened",
        })
        body = dict(self.body, state="closed", description=None)
        self.assertEqual(adapter.parse_issue("service/delivery", "12", body), {
            "title": "Check the route", "description": "", "status": "closed",
        })

    def test_mismatch_and_malformed_response(self):
        for body in (
            None, [], {}, dict(self.body, iid="12"), dict(self.body, iid=12.0),
            dict(self.body, iid=13, id=12), dict(self.body, references=None),
            dict(self.body, references={"full": "private/delivery#12"}),
            dict(self.body, references={"full": "service/delivery#13"}),
            dict(self.body, references={"short": "#12"}), dict(self.body, title=" "),
            dict(self.body, state=["private"]), dict(self.body, description=0),
            *({k: v for k, v in self.body.items() if k != key} for key in self.body if key != "id"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError) as error:
                adapter.parse_issue("service/delivery", "12", body)
            self.assertNotIn("private", str(error.exception))
