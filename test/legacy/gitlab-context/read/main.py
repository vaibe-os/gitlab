"""Read task links for one provider. No persistent cache and no tracker writes."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

import yaml

# Generated harness files must keep matching the installed skill after a read.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import adapter
import glab_transport as transport

MAX_BYTES = 2 * 1024 * 1024
ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class ManifestLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(node.value) != len(mapping):
            raise ValueError("ambiguous manifest")
        return mapping


def manifest(path, kind):
    if path.is_symlink():
        raise ValueError("unexpected manifest link")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized manifest")
    data = yaml.load(raw, Loader=ManifestLoader)
    if not isinstance(data, dict) or not isinstance(data.get("schema"), dict):
        raise ValueError("missing schema")
    if data["schema"].get("kind") != kind:
        raise ValueError("incorrect manifest kind")
    return data


def tasks_and_sources(path):
    root = Path.cwd().resolve()
    manifest(root / "vaibe.yaml", "Instance")
    task_dir = Path(os.path.abspath(path))
    if task_dir.resolve(strict=True) != task_dir:
        raise ValueError("unexpected task path")
    project_dir = task_dir.parent.parent
    if task_dir.parent.name != "tasks" or project_dir.parent != root / "projects":
        raise ValueError("expected projects/<project>/tasks/<task>")
    task = manifest(task_dir / "vaibe.yaml", "Task")
    number, _, title = task_dir.name.partition("-")
    if not title or not re.fullmatch(r"[0-9]{3,}", number) or task.get("id") != number:
        raise ValueError("incorrect task ID")
    if task.get("project") != project_dir.name:
        raise ValueError("wrong project")
    links = task.get("external_links", [])
    if not isinstance(links, list):
        raise ValueError("bad external_links")
    if not links:
        return [], {}
    project = manifest(project_dir / "vaibe.yaml", "Project")
    sources = project.get("external_sources", {})
    if not isinstance(sources, dict):
        raise ValueError("bad external_sources")
    return links, sources


def read_context(task_dir):
    links, sources = tasks_and_sources(task_dir)
    seen = set()
    seen_links = set()
    for pos, link in enumerate(links, start=1):
        if not isinstance(link, dict):
            yield {"position": pos, "error": "invalid_link"}
            continue
        alias = link.get("source")
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
            yield {"position": pos, "error": "invalid_source"}
            continue
        issue = link.get("id")
        if isinstance(issue, str):
            if (alias, issue) in seen_links:
                continue
            seen_links.add((alias, issue))
        source = sources.get(alias)
        if not isinstance(source, dict) or source.get("provider") not in ("gitlab", "youtrack"):
            yield {"position": pos, "source": alias, "error": "unknown_source"}
            continue
        if source["provider"] != adapter.PROVIDER:
            continue
        if not isinstance(issue, str) or not issue or len(issue) > 160:
            yield {"position": pos, "source": alias, "error": "invalid_issue_id"}
            continue
        info = {"source": alias, "id": issue}
        host, project = source.get("host"), source.get("project")
        try:
            adapter.origin(host)
            if not isinstance(project, str) or not project:
                raise ValueError
            # Validate the request before reading a credential.
            adapter.issue_path(project, issue)
        except ValueError:
            yield {**info, "error": "invalid_binding_or_id"}
            continue
        key = (host, project, issue)
        if key in seen:
            continue
        seen.add(key)
        info.update(host=host, project=project)
        yield {**info, **transport.read(host, project, issue)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("task_dir", type=Path)
    parser.add_argument("--check", action="store_true", help="omit issue titles and descriptions")
    args = parser.parse_args()
    try:
        result = list(read_context(args.task_dir))
        if args.check:
            for record in result:
                data = record.pop("data", None)
                if data is not None:
                    record.update(status=data["status"], fields_verified=True)
    except (ValueError, OSError, yaml.YAMLError, RecursionError, OverflowError, TypeError):
        # A YAML parser exception can contain lines copied from the user's file.
        result = [{"error": "invalid_or_unreadable_manifest"}]
    print(json.dumps({"provider": adapter.PROVIDER, "records": result}))
    return 1 if any("error" in record for record in result) else 0


if __name__ == "__main__":
    sys.exit(main())
