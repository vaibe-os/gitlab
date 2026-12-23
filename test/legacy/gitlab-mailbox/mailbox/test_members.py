"""Exercise routing against synthetic server output and temporary manifests."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import yaml

from members import catalog, recipient


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mid = str(uuid4())
        self.directory = {
            "members": [{"id": self.mid, "name": "Maya Lin"}],
            "devices": [{"member_id": self.mid, "device_id": str(uuid4())}],
            "published_members": [],
        }
        self.card = {
            "schema": {"kind": "Member", "version": 1.0},
            "username": "maya",
            "first_name": "Maya", "last_name": "Lin", "role": "internal",
            "contacts": [{"channel": "gitlab", "contact": "m.lin"}],
        }
        self.path = self.member(self.card)

    def member(self, data):
        path = self.root / "members" / data["username"] / "vaibe.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def reject(self):
        with self.assertRaises(RuntimeError) as raised:
            recipient(self.root, self.directory, self.mid)
        self.assertNotIn("m.lin", str(raised.exception))

    def test_unpublished_member_can_receive_by_full_name_or_username(self):
        self.member(dict(self.card, username="vaibe-os", first_name="AI", contacts=[]))
        self.directory["devices"].append({"member_id": self.mid, "device_id": str(uuid4())})
        for name in ("Maya Lin", "maya"):
            self.directory["members"][0]["name"] = name
            self.assertEqual(recipient(self.root, self.directory, self.mid), "m.lin")

    def test_missing_or_ambiguous_team_identity(self):
        self.directory["members"].append(dict(self.directory["members"][0]))
        self.reject()
        other = str(uuid4())
        self.directory["members"][1]["id"] = other
        self.directory["devices"].append({"member_id": other, "device_id": str(uuid4())})
        self.reject()
        self.directory["devices"].pop(0)
        self.reject()
        self.directory["members"].pop(0)
        self.reject()

    def test_ambiguous_cards_and_logins(self):
        self.member(dict(self.card, username="other", contacts=[]))
        self.reject()
        self.member(dict(self.card, username="other", first_name="Jane",
                         contacts=[{"channel": "gitlab", "contact": "M.LIN"}]))
        self.reject()

    def test_requires_an_explicit_unique_human_account(self):
        for login in ("", "user/path", "@login", "user..name", "a.git", "VAIBE-OS"):
            self.member(dict(self.card, contacts=[{"channel": "gitlab", "contact": login}]))
            self.reject()
        for changes in ({"contacts": []}, {"contacts": self.card["contacts"] * 2}, {"role": "external"}):
            self.member(dict(self.card, **changes))
            self.reject()
        self.path.write_text(yaml.safe_dump(self.card) + "username: maya\n", encoding="utf-8")
        self.reject()
        self.path.write_text(yaml.safe_dump(self.card) + "alias: &nested [*nested]\n", encoding="utf-8")
        self.reject()
        self.path.unlink()
        self.path.parent.rmdir()
        self.member(dict(self.card, username="vaibe-os"))
        self.reject()

    def test_symlinked_manifest(self):
        original = self.root / "other.yaml"
        self.path.rename(original)
        self.path.symlink_to(original)
        self.reject()

    def project(self, name, status):
        path = self.root / "projects" / name
        path.mkdir(parents=True)
        data = {"schema": {"kind": "Project", "version": 1.0}, "name": name, "status": status}
        (path / "vaibe.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
        return path / "README.md"

    def test_only_project_descriptions(self):
        self.project("Alpha", "активный").write_text(
            "# Alpha\n## Описание\n\nSummary\nPrivate context\n## Other\nExtra", encoding="utf-8")
        self.project("Beta", "подготовка").write_text(
            "## Описание\n\n## Other\nExtra", encoding="utf-8")
        self.project("Gamma", "active").write_text("## Описание\n" + "A" * 250, encoding="utf-8")
        self.project("Closed", "archived")
        (self.root / "projects" / "_archive").mkdir()
        self.assertEqual(catalog(self.root), {"Alpha": "Summary", "Beta": "", "Gamma": "A" * 120})

    def test_unsafe_projects_or_duplicate_names(self):
        readme = self.project("Alpha", "active")
        readme.symlink_to(self.path)
        with self.assertRaises(RuntimeError):
            catalog(self.root)
        readme.unlink()
        readme.write_text("", encoding="utf-8")
        self.project("Other", "active").with_name("vaibe.yaml").write_text(
            "schema: {kind: Project, version: 1.0}\nname: Alpha\nstatus: active\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            catalog(self.root)
