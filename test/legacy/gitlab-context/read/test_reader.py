"""Offline contract checks. The HTTP transport is replaced for every test."""
from contextlib import redirect_stdout
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml
import main

YT = main.adapter.PROVIDER == "youtrack"
HOST = "https://tracker.example.invalid"
PROJECT = "OPS" if YT else "service/delivery"
ISSUE, NEXT = ("OPS-8", "OPS-12") if YT else ("12", "13")
ALIAS = "ops" if YT else "delivery"
LINK = {"source": ALIAS, "id": ISSUE}
SOURCE = {"host": HOST, "project": PROJECT, "provider": main.adapter.PROVIDER}
SECRET = "dummy-private-auth-do-not-print"


def record(issue=ISSUE):
    if YT:
        return {"idReadable": issue, "project": {"shortName": PROJECT},
                "summary": "example", "description": None, "customFields": [
                    {"$type": "StateIssueCustomField", "name": "State",
                     "value": {"name": "In progress"}}]}
    return {"iid": int(issue), "references": {"full": f"{PROJECT}#{issue}"},
            "title": "example", "description": None, "state": "opened"}


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        Path("vaibe.yaml").write_text("schema: {kind: Instance, version: 1.0}\n")
        self.project = Path(temp.name) / "projects" / "Проект"
        self.task = self.project / "tasks" / "001-Тест"
        self.task.mkdir(parents=True)
        self.manifest = self.task / "vaibe.yaml"
        self.write([LINK])
        home = Path(temp.name) / "device"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home),
                                      "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        if YT:
            main.server_tokens.store_token(HOST, SECRET)
        self.data = main.adapter.parse_issue(PROJECT, ISSUE, record())
        net = patch("main.transport.read", return_value={"data": self.data})
        self.connect = net.start()
        self.addCleanup(net.stop)

    def write(self, links, source=SOURCE):
        task = {"schema": {"kind": "Task", "version": 1.0}, "project": "Проект", "id": "001",
                "status": "открыта"}
        if links is not None:
            task["external_links"] = links
        project = {"schema": {"kind": "Project", "version": 1.0},
                   "external_sources": {ALIAS: source}}
        self.manifest.write_text(yaml.safe_dump(task), encoding="utf-8")
        (self.project / "vaibe.yaml").write_text(yaml.safe_dump(project), encoding="utf-8")

    def run_reader(self, expected=0, *flags):
        before = {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        output = io.StringIO()
        with patch("sys.argv", ["main.py", *flags, str(self.task)]), redirect_stdout(output):
            self.assertEqual(main.main(), expected)
        self.assertNotIn(SECRET, output.getvalue())
        self.assertEqual(before, {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()})
        return json.loads(output.getvalue())["records"]

    def test_script_leaves_installed_reader_unchanged(self):
        # Exercise the entry point in a fresh directory, even when tests use -B.
        self.write(None)
        installed = Path("installed reader")
        installed.mkdir()
        for filename in (f.name for f in Path(main.__file__).parent.glob("*.py") if not f.name.startswith("test_")):
            shutil.copyfile(Path(main.__file__).with_name(filename), installed / filename)
        before = {p: p.read_bytes() for p in installed.iterdir()}
        run = subprocess.run(
            [sys.executable, "-E", str(installed / "main.py"), str(self.task)],
            check=True, capture_output=True,
        )
        self.assertEqual(json.loads(run.stdout), {"provider": main.adapter.PROVIDER, "records": []})
        self.assertEqual(set(installed.rglob("*")), set(before))
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)

    def test_reads_once_and_keeps_local_state(self):
        self.write([LINK, LINK])
        rows = self.run_reader()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["data"]["status"], "In progress" if YT else "opened")
        self.assertEqual(rows[0]["host"], HOST)
        self.connect.assert_called_once()

    def test_no_links_and_other_provider_do_not_connect(self):
        self.write(None)
        self.assertEqual(self.run_reader(), [])
        self.write([LINK], {**SOURCE, "provider": "gitlab" if YT else "youtrack"})
        self.assertEqual(self.run_reader(), [])
        self.connect.assert_not_called()

    def test_invalid_source_rejected_before_transport(self):
        for host in ("http://tracker.example.invalid", "https://bad..host",
                     HOST + "/path", HOST + "@other.invalid", HOST + ":65536"):
            self.write([LINK], {**SOURCE, "host": host})
            self.run_reader(1)
        self.write([LINK], {**SOURCE, "project": "OTHER" if YT else "../delivery"})
        self.run_reader(1)
        self.connect.assert_not_called()

    def test_malformed_links_and_unknown_sources(self):
        self.write([{}, 13, {"source": ALIAS, "id": "../12"},
                    {"source": "not-configured", "id": ISSUE}, {**LINK, "id": 12}])
        self.assertEqual(len(self.run_reader(1)), 5)
        self.connect.assert_not_called()

    def test_ambiguous_yaml(self):
        with self.manifest.open("a", encoding="utf-8") as file:
            file.write("external_links: []\n")
        self.run_reader(1)
        self.connect.assert_not_called()

    def test_bad_path_id_and_linked_manifest(self):
        wrong = self.task.with_name("002-Other")
        self.task.rename(wrong)
        self.task = wrong
        self.run_reader(1)
        self.task = self.manifest.parent
        wrong.rename(self.task)
        saved = self.manifest.with_suffix(".backup")
        self.manifest.rename(saved)
        try:
            self.manifest.symlink_to(saved)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.run_reader(1)
        self.connect.assert_not_called()

    def test_outside_current_instance(self):
        foreign = self.project.parents[1] / "other"
        foreign.mkdir()
        (foreign / "vaibe.yaml").write_text("schema: {kind: Instance, version: 1.0}\n")
        os.chdir(foreign)
        self.run_reader(1)
        self.connect.assert_not_called()

    def test_duplicate_unavailable_link(self):
        self.connect.return_value = {"error": "http_403"}
        self.write([LINK, LINK])
        self.assertEqual(len(self.run_reader(1)), 1)
        self.connect.assert_called_once()

    def test_partial_read_and_check_mode(self):
        self.write([LINK, {**LINK, "id": NEXT}])
        self.connect.side_effect = [{"error": "http_403"}, {"data": self.data}]
        rows = self.run_reader(1)
        self.assertEqual(rows[0]["error"], "http_403")
        self.assertEqual(rows[1]["id"], NEXT)
        self.assertIn("data", rows[1])
        self.connect.side_effect = [{"data": self.data}, {"data": self.data}]
        checked = self.run_reader(0, "--check")
        self.assertEqual(checked[0]["status"], self.data["status"])
        self.assertTrue(checked[1]["fields_verified"])
        self.assertNotIn("data", checked[0])

    def test_multiple_servers_and_independent_changes(self):
        other_host = "https://another.invalid:8443"
        self.write([LINK, {"source": "other", "id": ISSUE}])
        path = self.project / "vaibe.yaml"
        data = yaml.safe_load(path.read_text())
        data["external_sources"]["other"] = {**SOURCE, "host": other_host}
        path.write_text(yaml.safe_dump(data))
        if YT:
            self.assertEqual(self.run_reader(1)[1]["error"], "missing_or_unsafe_token")
            main.server_tokens.store_token(other_host, "other-secret")
        self.connect.reset_mock()
        rows = self.run_reader()
        self.assertEqual([row["host"] for row in rows], [HOST, other_host])
        self.assertEqual(self.connect.call_args_list[0].args,
                         (HOST, PROJECT, ISSUE) + ((SECRET,) if YT else ()))
        self.assertEqual(self.connect.call_args_list[1].args,
                         (other_host, PROJECT, ISSUE) + (("other-secret",) if YT else ()))
        self.connect.return_value = {"data": {**self.data, "status": "changed"}}
        self.assertEqual(self.run_reader()[0]["data"]["status"], "changed")

    def test_another_copy_uses_the_same_links_without_git(self):
        self.run_reader()
        with tempfile.TemporaryDirectory() as other:
            copy = Path(other)
            shutil.copyfile("vaibe.yaml", copy / "vaibe.yaml")
            shutil.copytree("projects", copy / "projects")
            with contextlib.chdir(copy):
                rows = list(main.read_context(copy / "projects" / "Проект" / "tasks" / self.task.name))
                self.assertEqual(rows[0]["data"], self.data)
                self.assertFalse(Path(".git").exists())
        self.assertEqual(self.connect.call_count, 2)

    def test_updated_source_in_manifest_takes_effect_immediately(self):
        changed = "https://another.invalid"
        if YT:
            main.server_tokens.store_token(changed, "another-secret")
        self.run_reader()
        self.write([LINK], {**SOURCE, "host": changed})
        self.assertEqual(self.run_reader()[0]["host"], changed)
        self.assertEqual(self.connect.call_args.args[0], changed)


if __name__ == "__main__":
    unittest.main()
