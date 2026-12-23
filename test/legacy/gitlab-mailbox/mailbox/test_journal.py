"""Verify durable receipts and CLI safety using isolated fixtures."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import journal
import main
import proposal
import test_gitlab
import test_scan


@unittest.skipUnless(os.name == "posix", "POSIX server receipt lock")
class ScanRecovery(unittest.TestCase):
    def setUp(self):
        self.batch = test_scan.Scan()
        self.addCleanup(self.batch.doCleanups)
        self.batch.setUp()
        self.fx = self.batch.fx
        self.directory = self.batch.state

    def test_second_worker_cannot_claim_same_directory(self):
        with journal.locked(self.directory, self.fx.root, self.fx.instance):
            with self.assertRaises(BlockingIOError):
                self.batch.scan()
        self.fx.model.assert_not_called()
        self.assertFalse(self.batch.api.posts)
        self.assertEqual(self.batch.scan()["created"], 1)

    def test_unsafe_state_never_publishes(self):
        outside = self.directory
        inside = self.fx.root / "private"
        inside.mkdir(mode=0o700)
        link = self.fx.root / "link"
        link.symlink_to(outside, target_is_directory=True)
        outside.chmod(0o755)
        for directory in (None, inside, outside, link):
            self.batch.state = directory
            with self.assertRaises(RuntimeError):
                self.batch.scan()
        outside.chmod(0o700)
        (outside / "mailbox.sqlite3").symlink_to(self.fx.root / "forbidden")
        self.batch.state = outside
        with self.assertRaises(OSError):
            self.batch.scan()
        self.fx.model.assert_not_called()
        self.assertFalse(self.batch.api.posts)

    def test_journal_rejects_another_git_checkout(self):
        (self.directory / ".git").mkdir()
        self.batch.state = self.directory / "state"
        self.batch.state.mkdir(mode=0o700)
        with self.assertRaises(RuntimeError):
            self.batch.scan()
        self.assertEqual(list(self.batch.state.iterdir()), [])
        self.fx.model.assert_not_called()
        self.assertFalse(self.batch.api.posts)

    def test_interruption_after_model_start_does_not_repeat_charge(self):
        self.fx.model.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.batch.scan()
        self.fx.model.side_effect = None
        self.assertEqual(self.batch.scan()["created"], 1)
        self.fx.model.assert_called_once()
        self.assertIn(proposal.MANUAL, self.batch.api.mrs[0]["description"])
        db = self.directory / "mailbox.sqlite3"
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        for private in (b"Alex One", b"List orders", self.fx.member.encode(), b"test-model"):
            self.assertNotIn(private, db.read_bytes())

    def test_unknown_post_outcome_never_retries_a_write(self):
        def interrupt(git, *args, before_write):
            before_write()
            raise KeyboardInterrupt
        with patch.object(main.GitLab, "publish", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.batch.scan()
        self.assertEqual(self.batch.scan()["failed"], 1)
        self.fx.model.assert_called_once()
        self.assertFalse(self.batch.api.posts)

    def test_preflight_failure_retries_without_another_charge(self):
        with patch.object(main.GitLab, "_check_target",
                          side_effect=[(10, test_gitlab.BASE), RuntimeError("GET failed")]):
            self.assertEqual(self.batch.scan()["failed"], 1)
        self.assertFalse(self.batch.api.posts)
        self.assertEqual(self.batch.scan()["created"], 1)
        self.assertEqual(len(self.batch.api.posts), 2)
        self.fx.model.assert_called_once()

    def test_stale_head_blocks_before_model_or_write(self):
        git = main.GitLab(self.batch.api, 71, "mail-service", self.fx.instance, expected_head="9"*40)
        result = main.scan_once(self.fx.root, self.batch.cli, self.fx.instance, {self.fx.sender},
                                "lee", git, "test-model", self.fx.model, self.directory)
        self.assertEqual(result["failed"], 1)
        self.fx.model.assert_not_called()
        self.assertFalse(self.batch.api.posts)

    def test_clean_main_rejects_dirty_or_wrong_branch(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.fx.root, check=True,
                                  capture_output=True, text=True).stdout.strip()
        git("init", "-b", "main")
        git("add", "members", "projects")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        self.assertEqual(main.clean_main(self.fx.root), git("rev-parse", "HEAD"))
        git("switch", "-c", "incoming")
        with self.assertRaises(RuntimeError):
            main.clean_main(self.fx.root)
        git("switch", "main")
        (self.fx.root / "unexpected").write_text("dirty")
        with self.assertRaises(RuntimeError):
            main.clean_main(self.fx.root)

    def test_cli_preview_no_credentials_and_argument_boundaries(self):
        server = self.fx.root / ".vaibe/var/network"
        server.mkdir(parents=True)
        for name in ("team-server.yaml", "identity.yaml", "messages.db"):
            (server / name).touch()
        env = {"VAIBE_MAILBOX_INSTANCE_ID": self.fx.instance, "VAIBE_MAILBOX_SENDERS": self.fx.sender,
               "VAIBE_MAILBOX_REVIEWER": "lee"}
        out = StringIO()
        with (patch.dict(os.environ, env, clear=True), patch.object(Path, "cwd", return_value=self.fx.root),
              patch.object(main, "service") as service, redirect_stdout(out), redirect_stderr(StringIO()),
              patch.object(main, "cli", side_effect=lambda root, *args: self.batch.cli(*args))):
            with patch.object(sys, "argv", ["main.py", "--scan-once"]):
                self.assertEqual(main.main(), 0)
            self.assertEqual(json.loads(out.getvalue()),
                             dict(eligible=1, skipped=0, failed=0, created=0, reused=0))
            for args in (["--scan-once", self.fx.mid], ["--sender", self.fx.sender],
                         ["--scan-once", "--sender", self.fx.sender], ["--scan-once", "--recommend"]):
                with patch.object(sys, "argv", ["main.py", *args]), self.assertRaises(SystemExit):
                    main.main()
            service.assert_not_called()
        self.assertFalse(self.batch.shown)
