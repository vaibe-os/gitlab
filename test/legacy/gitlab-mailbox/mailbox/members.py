"""Resolve a current team recipient and build a bounded project directory."""
from pathlib import Path
import re
from uuid import UUID

import yaml


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError
        return result


def _text(value):
    if not isinstance(value, str) or not value.isprintable() or not value.strip() or value != value.strip():
        raise ValueError
    return value


def _id(value):
    uid = UUID(_text(value))
    if uid.version != 4 or str(uid) != value:
        raise ValueError
    return value


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError
    return raw.decode("utf-8-sig")


def _cards(root, collection, kind):
    base = root.absolute() / collection
    if base.resolve(strict=True) != base:
        raise ValueError
    for folder in sorted(base.iterdir()):
        if folder.name.casefold() in {"_archive", "_архив"}:
            continue
        if folder.is_symlink():
            raise ValueError
        if not folder.is_dir():
            continue
        card = yaml.load(_read(folder / "vaibe.yaml"), Loader=_Loader)
        if not isinstance(card, dict) or not isinstance(schema := card.get("schema"), dict):
            raise ValueError
        if schema.get("kind") != kind or str(schema.get("version")) != "1.0":
            raise ValueError
        yield folder, card


def _active_names(directory):
    # The server lists non-revoked members and devices. Publication controls
    # discovery by other instances, not assignments within this checkout.
    members = {}
    for member in directory["members"]:
        mid = _id(member["id"])
        if mid in members:
            raise ValueError
        members[mid] = _text(member["name"]).casefold()
    active, devices = {}, set()
    for device in directory["devices"]:
        did, mid = _id(device["device_id"]), _id(device["member_id"])
        if did in devices:
            raise ValueError
        devices.add(did)
        active[mid] = members[mid]
    return active


def _gitlab_logins(card):
    contacts = card["contacts"]
    if not isinstance(contacts, list):
        raise ValueError
    for contact in contacts:
        if _text(contact["channel"]).casefold() == "gitlab":
            login = _text(contact["contact"])
            if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,253}[A-Za-z0-9_]", login)
                    or ".." in login or login.casefold().endswith((".git", ".atom"))):
                raise ValueError
            yield login


def recipient(root: Path, directory: dict, member_id: str) -> str:
    """Return one internal member's explicit GitLab login or fail closed."""
    try:
        active = _active_names(directory)
        target = active[_id(member_id)]
        matches, owners = [], set()
        for folder, card in _cards(root, "members", "Member"):
            username = _text(card["username"])
            if folder.name != username:
                raise ValueError
            full_name = _text(card["first_name"]) + " " + _text(card["last_name"])
            names = {username.casefold(), full_name.casefold()}
            logins = list(_gitlab_logins(card))
            for login in logins:
                if login.casefold() in owners:
                    raise ValueError
                owners.add(login.casefold())
            if target in names:
                if (username.casefold() == "vaibe-os" or card["role"] != "internal"
                        or sum(name in names for name in active.values()) != 1):
                    raise ValueError
                login, = logins
                if login.casefold() == "vaibe-os":
                    raise ValueError
                matches.append(login)
        result, = matches
        return result
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, yaml.YAMLError):
        raise RuntimeError("Cannot identify a unique active GitLab recipient") from None


def _description(readme):
    section = False
    for line in readme.splitlines():
        line = line.strip()
        if section and line:
            return "" if line.startswith("#") else _text(line)[:120]
        if line == "## Описание":
            section = True
    return ""


def catalog(root: Path) -> dict[str, str]:
    """Expose only project names and one short description per eligible card."""
    try:
        result, names = {}, set()
        for folder, card in _cards(root, "projects", "Project"):
            if _text(card["status"]).casefold() not in {"active", "активный", "подготовка"}:
                continue
            name = _text(card["name"])
            if name.casefold() in names or len(name) > 255:
                raise ValueError
            names.add(name.casefold())
            result[name] = _description(_read(folder / "README.md"))
        return result
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, yaml.YAMLError):
        raise RuntimeError("Cannot build a safe project directory") from None
