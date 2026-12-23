"""Batch delivery tests with isolated fake inbox, GitLab and model."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import gitlab
import main
import test_gitlab
import test_mailbox


class BatchAPI(test_gitlab.FakeAPI):
    """Extend the single-branch fake with per-branch MR lookup."""

    def __call__(self, method, url, body=None):
        parsed = urlsplit(url)
        if parsed.path != test_gitlab.PROJECT + "/merge_requests":
            return super().__call__(method, url, body)
        if method == "GET":
            query = parse_qs(parsed.query)
            branch, = query["source_branch"]
            if query["state"] != ["all"] or query["scope"] != ["all"]:
                raise AssertionError("lookup excludes prior deliveries")
            return [mr for mr in self.mrs if mr["source_branch"] == branch]
        result = super().__call__(method, url, body)
        result["iid"] = len(self.mrs)
        return result


@unittest.skipUnless(os.name == "posix", "POSIX server receipt lock")
class Scan(unittest.TestCase):
    def setUp(self):
        self.fx = test_mailbox.Workflow()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        self.api = BatchAPI()
        self.rows = [self.fx.row]
        self.senders = {self.fx.sender}
        self.shown = []
        self.replies = set()

    def add(self, **fields):
        row = dict(self.fx.row, message_id=str(uuid4()))
        row.update(fields)
        self.rows.append(row)
        return row

    def cli(self, *args):
        if args == ("message", "inbox"):
            return deepcopy(self.rows)
        if args[:3] == ("message", "show", "--sender"):
            sender, mid = args[3:]
            row, = [r for r in self.rows if (r["sender"], r["message_id"]) == (sender, mid)]
            self.shown.append(mid)
            shown = dict(deepcopy(row), payload=dict(self.fx.task, title="Order " + mid))
            if mid in self.replies:
                shown["reply_to"] = {"sender": self.fx.instance, "message_id": self.fx.mid}
            return shown
        return self.fx.cli(*args)

    def scan(self, publish=True):
        git = gitlab.GitLab(self.api, 71, "mail-service", self.fx.instance) if publish else None
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            counts = main.scan_once(self.fx.root, self.cli, self.fx.instance, self.senders,
                                    "lee", git=git, model="test-model",
                                    llm=self.fx.model if publish else None, state_dir=self.state)
        self.assertEqual(set(counts), {"eligible", "skipped", "failed", "created", "reused"})
        self.assertTrue(all(type(v) is int and v >= 0 for v in counts.values()))
        for value in (self.fx.mid, self.fx.member, self.fx.sender, "Alex One", "List orders"):
            self.assertNotIn(value, output.getvalue())
        return counts

    def test_preview_has_no_side_effects(self):
        self.assertEqual(self.scan(False), dict(eligible=1, skipped=0, failed=0, created=0, reused=0))
        self.assertFalse(self.shown)
        self.assertEqual(list(self.state.iterdir()), [])
        self.fx.model.assert_not_called()
        self.assertEqual(self.api.posts, [])

    def test_two_messages_two_branches_no_replay_after_close(self):
        other = self.add()["message_id"]
        self.assertEqual(self.scan(), dict(eligible=2, skipped=0, failed=0, created=2, reused=0))
        by_branch = {mr["source_branch"]: mr for mr in self.api.mrs}
        for mid, unrelated in ((self.fx.mid, other), (other, self.fx.mid)):
            mr = by_branch[f"mailbox/{self.fx.sender}/{mid}"]
            self.assertIn("Order " + mid, mr["description"])
            self.assertNotIn(unrelated, mr["description"])
            self.assertEqual((mr["assignee_id"], mr["reviewer_ids"]), (11, [12]))
        closed = self.api.mrs[0]
        closed["state"] = "closed"
        del self.api.heads[closed["source_branch"]]
        self.assertEqual(self.scan()["reused"], 2)
        self.assertEqual((len(self.api.posts), self.fx.model.call_count), (4, 2))
        for call in self.fx.model.call_args_list:
            data = json.loads(call.args[2]["messages"][1]["content"])
            self.assertEqual(set(data), {"task", "projects"})
            for value in (self.fx.member, self.fx.sender, "Alex One", "Internal note"):
                self.assertNotIn(value, str(data))

    def test_same_id_from_distinct_senders_is_two_deliveries(self):
        other = str(uuid4())
        self.senders.add(other)
        self.add(sender=other, message_id=self.fx.mid)
        self.assertEqual(self.scan()["created"], 2)
        self.assertEqual({mr["source_branch"] for mr in self.api.mrs},
                         {f"mailbox/{sender}/{self.fx.mid}" for sender in self.senders})

    def test_duplicate_reference_is_never_opened(self):
        self.add(message_id=self.fx.mid)
        self.assertEqual(self.scan()["created"], 0)
        self.assertFalse(self.shown)
        self.fx.model.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_closed_mr_without_local_receipt_is_reused(self):
        self.assertEqual(self.scan()["created"], 1)
        mr, = self.api.mrs
        mr["state"] = "closed"
        del self.api.heads[mr["source_branch"]]
        with tempfile.TemporaryDirectory() as fresh:
            self.state = Path(fresh)
            self.assertEqual(self.scan()["reused"], 1)
        self.fx.model.assert_called_once()
        self.assertEqual(len(self.api.posts), 2)

    def test_ineligible_rows_are_not_opened(self):
        self.rows.clear()
        self.add(team_address={"visibility": "private", "member_id": self.fx.member})
        self.add(team_address={"visibility": "general"})
        self.add(sender=str(uuid4()))
        self.add(status="processed")
        self.add(message_type={"package": "core", "type": "agent.prompt", "type_version": 1})
        self.assertEqual(self.scan(), dict(eligible=0, skipped=5, failed=0, created=0, reused=0))
        self.assertEqual(self.shown, [])
        self.fx.model.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_reply_discovered_on_show_is_never_forwarded(self):
        self.replies.add(self.fx.mid)
        self.assertEqual(self.scan()["created"], 0)
        self.assertIn(self.fx.mid, self.shown)
        self.fx.model.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_missing_recipient_does_not_block_another_message(self):
        self.rows.insert(0, dict(self.fx.row, message_id=str(uuid4()),
                                 team_address={"visibility": "assigned", "member_id": str(uuid4())}))
        counts = self.scan()
        self.assertEqual((counts["failed"], counts["created"]), (1, 1))
        self.assertEqual(len(self.api.posts), 2)
        self.assertIn(self.fx.mid, self.api.mrs[0]["description"])
        self.fx.model.assert_called_once()

    def test_reassignment_during_recommendation_stops_publication(self):
        def reassign(*args):
            self.fx.row["team_address"] = {"visibility": "assigned", "member_id": str(uuid4())}
            return self.fx.model.return_value
        self.fx.model.side_effect = reassign
        self.assertEqual(self.scan()["failed"], 1)
        self.fx.model.assert_called_once()
        self.assertFalse(self.api.posts)

    def test_lost_mr_response_reconciles_without_another_post_or_model_call(self):
        self.api.lose_response = test_gitlab.PROJECT + "/merge_requests"
        self.scan()
        self.assertEqual(len(self.api.mrs), 1)
        self.api.lose_response = None
        self.assertEqual(self.scan()["reused"], 1)
        self.assertEqual(len(self.api.posts), 2)
        self.fx.model.assert_called_once()

    def test_lost_commit_response_stops_at_orphaned_branch(self):
        self.api.lose_response = test_gitlab.PROJECT + "/repository/commits"
        self.assertEqual(self.scan()["failed"], 1)
        self.api.lose_response = None
        self.assertEqual(self.scan()["failed"], 1)
        self.assertFalse(self.api.mrs)
        self.assertEqual(len(self.api.posts), 1)
        self.fx.model.assert_called_once()
