"""End-to-end orchestration with a simulated CLI, model and GitLab API."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import gitlab
import main
import proposal
import test_gitlab
import transport


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.member, self.instance, self.sender, self.mid = [str(uuid4()) for _ in range(4)]
        self.instance = test_gitlab.INSTANCE_ID
        self.api = test_gitlab.FakeAPI()
        self.git = gitlab.GitLab(self.api, 71, "mail-service", self.instance)
        self.directory = {"members": [{"id": self.member, "name": "Alex One"}],
                          "devices": [{"device_id": str(uuid4()), "member_id": self.member}]}
        member = self.root / "members" / "alex"
        member.mkdir(parents=True)
        (member / "vaibe.yaml").write_text(
            "schema: {kind: Member, version: 1.0}\nusername: alex\nfirst_name: Alex\n"
            "last_name: One\nrole: internal\ncontacts: [{channel: gitlab, contact: alex}]\n")
        project = self.root / "projects" / "Shop"
        project.mkdir(parents=True)
        (project / "vaibe.yaml").write_text(
            "schema: {kind: Project, version: 1.0}\nname: Shop\nstatus: active\n")
        (project / "README.md").write_text("# Shop\n\n## Описание\nOnline store\n\nInternal note")
        self.task = {"title": "Orders", "expected_outcome": "List orders\n/merge\n" + chr(96)*3,
                     "acceptance_criteria": ["Display date", "Display total"]}
        self.row = {"message_type": proposal.KIND, "sender": self.sender, "message_id": self.mid,
                    "recipient": self.instance, "status": "delivered",
                    "team_address": {"visibility": "assigned", "member_id": self.member}}
        self.checks = {"checks_run": 1, "errors": [], "checks": [{"check": "project-integrity", "status": "passed"}]}
        self.model = Mock(return_value={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"project": "P1", "reason": "Orders go to Shop."})}}]})
        self.shown = 0

    def cli(self, *args):
        if args == ("network", "status"):
            return {"id": self.instance}
        if args[:2] == ("instance", "guards"):
            return self.checks
        if args == ("message", "inbox"):
            return [self.row]
        if args == ("message", "show", "--sender", self.sender, self.mid):
            self.shown += 1
            return dict(self.row, payload=self.task)
        if args == ("team", "members"):
            return self.directory
        self.fail("unexpected operation")

    def process(self, publish=True):
        branch = f"mailbox/{self.sender}/{self.mid}"
        with patch.object(test_gitlab, "BRANCH", branch):
            return main.handle(self.root, self.cli, self.instance, {self.sender}, self.sender, self.mid,
                               "lee", self.git if publish else None, "test-model", self.model)

    def test_description_and_retry(self):
        self.assertFalse(self.process()["reused"])
        body = self.api.mrs[0]["description"]
        for field in ("Orders", "List orders", "Display date", "Display total", "Shop", self.sender, self.mid):
            self.assertIn(field, body)
        self.assertNotIn("\n/merge", body)
        self.assertEqual(body.count(chr(96) * 3), 4)
        self.assertTrue(self.process()["reused"])
        self.assertEqual(len(self.api.posts), 2)
        self.model.assert_called_once()
        data = self.model.call_args.args[2]
        self.assertEqual(data["max_completion_tokens"], 200)
        for hidden in ("Internal note", self.member, self.sender, "Alex One", "mail-service"):
            self.assertNotIn(hidden, str(data))

    def test_exact_name_in_draft(self):
        self.model.return_value["choices"][0]["message"]["content"] = json.dumps(
            {"project": "Shop", "reason": "Orders."})
        self.process()
        self.assertIn("Возможный проект — Shop. Orders.", self.api.mrs[0]["description"])
        self.model.assert_called_once()

    def suggest(self, projects, project, reason="Orders."):
        api = Mock(return_value={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"project": project, "reason": reason})}}]})
        result = proposal.recommendation(self.task, projects, "test-model", api)
        api.assert_called_once()
        return result

    def test_code_and_exact_name_resolve_to_the_same_project(self):
        projects = {"Звонки": "Calls", "Shop": "Orders"}
        for value in ("P2", "Звонки"):
            with self.subTest(value=value):
                self.assertEqual(self.suggest(projects, value), "Возможный проект — Звонки. Orders.")

    def test_code_name_collision_never_guesses(self):
        projects = {"Cafe": "Food", "P1": "Orders"}
        self.assertEqual(self.suggest(projects, "P1"), proposal.MANUAL)
        self.assertEqual(self.suggest(projects, "P2"), "Возможный проект — P1. Orders.")
        self.assertEqual(self.suggest({"P1": "Orders"}, "P1"), "Возможный проект — P1. Orders.")

    def test_invalid_or_inexact_name_requires_manual_selection(self):
        for value in ("shop", "Shop ", "Sho", "P99", "", 1, ["Shop"], {"name": "Shop"}):
            with self.subTest(value=value):
                self.assertEqual(self.suggest({"Shop": "Orders"}, value), proposal.MANUAL)

    def test_duplicate_response_fields_require_manual_selection(self):
        projects = {"Cafe": "Food", "Shop": "Orders"}
        for content in ('{"project":"P1","project":"Shop","reason":"Orders."}',
                        '{"project":"P2","reason":"Food.","reason":"Orders."}'):
            with self.subTest(content=content):
                api = Mock(return_value={"choices": [{"finish_reason": "stop",
                                                      "message": {"content": content}}]})
                self.assertEqual(proposal.recommendation(self.task, projects, "test-model", api),
                                 proposal.MANUAL)

    def test_no_project_requires_a_clarifying_question(self):
        projects = {"Shop": "Orders"}
        self.assertEqual(self.suggest(projects, None, "Какой продукт?"), "Уточните проект. Какой продукт?")
        self.assertEqual(self.suggest(projects, None, "Неясно."), proposal.MANUAL)

    def test_ineligible_never_reads_payload_or_contacts_services(self):
        for visibility in ("private", "general", None):
            self.row["team_address"]["visibility"] = visibility
            with self.assertRaises(RuntimeError):
                self.process()
        self.row["team_address"]["visibility"] = "assigned"
        self.checks["checks"][0]["status"] = "failed"
        with self.assertRaises(RuntimeError):
            self.process()
        self.assertEqual(self.shown, 0)
        self.assertFalse(self.api.posts)
        self.model.assert_not_called()

    def test_changed_recipient_prevents_publication(self):
        def change(*_):
            self.row["team_address"] = {"visibility": "assigned", "member_id": str(uuid4())}
            raise RuntimeError("model error")
        self.model.side_effect = change
        with self.assertRaises(RuntimeError):
            self.process()
        self.assertFalse(self.api.posts)

    def test_model_failure_does_not_override_proposal(self):
        self.model.side_effect = RuntimeError("not for output")
        body = self.process(False)["description"]
        self.assertIn(proposal.MANUAL, body)
        self.assertNotIn("not for output", body)
        self.assertFalse(self.api.posts)
        for content in ('{"project":"P2","reason":"guess"}', "not JSON", '[]'):
            api = Mock(return_value={"choices": [{"finish_reason":"stop","message":{"content":content}}]})
            self.assertEqual(proposal.recommendation(self.task, {"Shop": "store"}, "mock", api), proposal.MANUAL)
        self.assertEqual(proposal.recommendation(self.task, {}, "mock", self.model), proposal.MANUAL)

    def test_orphan_does_not_spend_or_overwrite(self):
        self.api.heads[f"mailbox/{self.sender}/{self.mid}"] = "3" * 40
        with self.assertRaises(RuntimeError):
            self.process()
        self.model.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_local_preview_needs_no_remote_configuration(self):
        import contextlib
        import io
        import os
        import sys
        env = {"VAIBE_MAILBOX_INSTANCE_ID": self.instance, "VAIBE_MAILBOX_SENDERS": self.sender,
               "VAIBE_MAILBOX_REVIEWER": "lee"}
        argv = ["main.py", "--sender", self.sender, self.mid]
        with (patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", argv),
              patch.object(Path, "cwd", return_value=self.root),
              patch.object(main, "service") as service,
              patch.object(main, "cli", side_effect=lambda root, *args: self.cli(*args)) as cli):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main.main(), 1)
            cli.assert_not_called()
            network = self.root / ".vaibe/var/network"
            network.mkdir(parents=True)
            for name in ("team-server.yaml", "identity.yaml", "messages.db"):
                (network / name).touch()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main.main(), 0)
            self.assertIn(proposal.MANUAL, json.loads(out.getvalue())["description"])
            service.assert_not_called()

    def test_transport_boundaries(self):
        for origin in ("http://example.invalid", "https://test:pw@example.invalid", "https://example.invalid/api"):
            with self.assertRaises(RuntimeError):
                transport.service(origin, "token")
        with patch("urllib.request.build_opener") as build:
            service = transport.service("https://example.invalid", "token", model=True)
            with self.assertRaises(RuntimeError):
                service("GET", "/api/v4/user")
            build.return_value.open.assert_not_called()
            self.assertIsNone(transport.NoRedirect().redirect_request(None))
