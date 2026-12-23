"""Preview or publish assigned task proposals. No merging or mailbox decisions."""

import argparse
from collections import Counter
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

from gitlab import GitLab
from journal import locked
from members import catalog, recipient
from proposal import describe, eligible, identifier, recommendation, validate
from transport import service


class ReplyMessage(RuntimeError):
    """A reply can be recognized only once the CLI exposes reply_to."""


def cli(root, *args):
    binary = shutil.which("vaibe")
    if not binary or not os.path.isabs(binary):
        raise RuntimeError("trusted vaibe executable required")
    # Keep both API credentials out of subprocess environments.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
    result = subprocess.run([binary, *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=30, check=False)
    if result.returncode:
        raise RuntimeError("server command failed")
    return json.loads(result.stdout)


def guards(run):
    result = run("instance", "guards", "--format", "json", "--verbose")
    checks = result.get("checks", [])
    if (result.get("errors") != [] or result.get("checks_run") != len(checks)
            or not any(c.get("check") == "project-integrity" for c in checks)
            or any(c.get("status") != "passed" for c in checks)):
        raise RuntimeError("instance checks incomplete")


def check_server(run, instance):
    status = run("network", "status")
    if status.get("id") != instance or "team_device" in status:
        raise RuntimeError("wrong server checkout")
    guards(run)


def handle(root, run, instance, senders, sender, mid, reviewer, git=None, model="", llm=None,
           *, journal=None, listed=None):
    if (not identifier(instance) or not identifier(sender) or not identifier(mid)
            or sender not in senders or sender == instance):
        raise RuntimeError("invalid or untrusted message reference")
    if listed is None:
        check_server(run, instance)
        rows = [r for r in run("message", "inbox")
                if r.get("sender") == sender and r.get("message_id") == mid]
        if len(rows) != 1:
            raise RuntimeError("expected one delivery")
        listed = rows[0]
    if (not eligible(listed, instance, senders) or listed.get("reply_to") is not None
            or listed["sender"] != sender or listed["message_id"] != mid):
        raise RuntimeError("not a delivered assigned team proposal")
    address = listed["team_address"].copy()
    branch = f"mailbox/{sender}/{mid}"

    def read():
        row = run("message", "show", "--sender", sender, mid)
        if (not eligible(row, instance, senders) or row["sender"] != sender
                or row["message_id"] != mid or row["team_address"] != address):
            raise RuntimeError("message or assignment changed")
        if row.get("reply_to") is not None:
            raise ReplyMessage("reply cannot create work")
        task = row.get("payload")
        validate(task)
        login = recipient(root, run("team", "members"), address["member_id"])
        return task, login

    task, login = read()
    phase, previous = journal.state(sender, mid) if journal else (None, None)
    if git is not None:
        assignee_id = git.resolve(login)
        reviewer_id = assignee_id if login == reviewer else git.resolve(reviewer)
        prior = git.existing(branch, assignee_id, reviewer_id)
        if prior:
            if previous is not None and prior["iid"] != previous:
                raise RuntimeError("receipt mismatch")
            if journal:
                journal.record(sender, mid, "done", prior["iid"])
            return {**prior, "reused": True}
        if phase not in (None, "model_started"):
            raise RuntimeError("publication outcome requires reconciliation")

    if phase == "model_started":
        # A previous attempt may already have incurred a charge.
        llm = None
    try:
        projects = catalog(root) if llm is not None else {}
    except RuntimeError:
        projects = {}
    if journal and projects:
        journal.record(sender, mid, "model_started")
    suggestion = recommendation(task, projects, model, llm)
    body = describe(sender, mid, task, suggestion)
    if git is None:
        return {"draft": True, "source_branch": branch, "target_branch": "main",
                "assignee": login, "reviewer": reviewer, "description": body}

    def before_write():
        # A failed preflight GET must not be mistaken for an uncertain POST.
        guards(run)
        if read() != (task, login):
            raise RuntimeError("message or participant changed")
        if journal:
            journal.record(sender, mid, "publishing")

    result = git.publish(branch, body, assignee_id, reviewer_id, before_write=before_write)
    if journal:
        journal.record(sender, mid, "done", result["iid"])
    return result


def scan_once(root, run, instance, senders, reviewer, git=None, model="", llm=None, state_dir=None):
    """Scan one inbox snapshot. Dry runs inspect headers only."""
    counts = dict(eligible=0, skipped=0, created=0, reused=0, failed=0)
    with (locked(state_dir, root, instance) if git is not None else nullcontext()) as journal:
        check_server(run, instance)
        inbox = run("message", "inbox")
        if not isinstance(inbox, list):
            raise RuntimeError("invalid inbox")
        refs = Counter((row["sender"], row["message_id"]) for row in inbox if isinstance(row, dict)
                       and identifier(row.get("sender")) and identifier(row.get("message_id")))
        for row in inbox:
            if not eligible(row, instance, senders) or row.get("reply_to") is not None:
                counts["skipped"] += 1
                continue
            sender, mid = row["sender"], row["message_id"]
            if refs[sender, mid] != 1:
                counts["failed"] += 1
                continue
            counts["eligible"] += 1
            if git is None:
                continue
            if journal.state(sender, mid)[0] == "done":
                counts["reused"] += 1
                continue
            try:
                result = handle(root, run, instance, senders, sender, mid, reviewer, git, model,
                                llm, journal=journal, listed=row)
            except ReplyMessage:
                counts["eligible"] -= 1
                counts["skipped"] += 1
                continue
            except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError,
                    subprocess.SubprocessError):
                counts["failed"] += 1
                continue
            counts["reused" if result.get("reused") else "created"] += 1
    return counts


def clean_main(root):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, check=True, text=True).stdout.strip()

    if (git("rev-parse", "--show-toplevel") != str(root)
            or git("branch", "--show-current") != "main" or git("status", "--porcelain")):
        raise RuntimeError("clean server main required")
    return git("rev-parse", "HEAD")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sender", help="Sending instance UUID")
    mode.add_argument("--scan-once", action="store_true", help="Check all assigned proposals once")
    parser.add_argument("message_id", nargs="?", help="Message UUID")
    parser.add_argument("--publish", action="store_true", help="Create a draft MR with the server service account")
    parser.add_argument("--recommend", action="store_true", help="Allow a paid call to the configured model gateway")
    args = parser.parse_args()
    if args.scan_once != (args.message_id is None):
        parser.error("use --scan-once alone or --sender UUID MESSAGE_ID")
    if args.scan_once and args.recommend and not args.publish:
        parser.error("a scan preview cannot request paid recommendations")
    root = Path.cwd()
    env = os.environ
    try:
        # Never read secrets, API destinations or approvals from a cloned file.
        # network status initializes a new identity in an unconfigured
        # checkout. Check for local server state before invoking the CLI.
        network = root / ".vaibe/var/network"
        for name in ("team-server.yaml", "identity.yaml", "messages.db"):
            path = network / name
            if path.resolve(strict=True) != path or not path.is_file():
                raise RuntimeError("registered team server required")
        if any((network / name).exists() for name in ("team-client.yaml", "team-client.json")):
            raise RuntimeError("device checkout not supported")
        instance = env["VAIBE_MAILBOX_INSTANCE_ID"]
        senders = env["VAIBE_MAILBOX_SENDERS"].split(",")
        reviewer = env["VAIBE_MAILBOX_REVIEWER"]
        if not identifier(instance) or not reviewer or not all(identifier(s) for s in senders):
            raise RuntimeError("invalid routing configuration")
        state_dir = env.get("VAIBE_MAILBOX_STATE_DIR")
        git = None
        if args.publish:
            expected = clean_main(root) if args.scan_once or state_dir else None
            api = service(env["VAIBE_MAILBOX_GITLAB_URL"], env["VAIBE_MAILBOX_GITLAB_TOKEN"])
            git = GitLab(api, int(env["VAIBE_MAILBOX_GITLAB_PROJECT_ID"]), env["VAIBE_MAILBOX_BOT"],
                         instance, expected_head=expected)
        llm = None
        model = ""
        if args.recommend:
            base = env["LLM_BASE_URL"]
            model = env["LLM_MODEL"]
            if not base.endswith("/v1") or not model:
                raise RuntimeError("invalid gateway configuration")
            llm = service(base[:-3], env["LLM_API_KEY"], model=True)
        def run(*cmd):
            return cli(root, *cmd)

        if args.scan_once:
            result = scan_once(root, run, instance, senders, reviewer, git, model, llm, state_dir)
        else:
            with (locked(state_dir, root, instance) if state_dir and git else nullcontext()) as journal:
                result = handle(root, run, instance, senders, args.sender,
                                args.message_id, reviewer, git, model, llm, journal=journal)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError,
            sqlite3.Error, subprocess.SubprocessError):
        print("Mailbox processing stopped. Verify the approved configuration, guards, message, "
              "recipient and existing branch or MR before retrying.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 1 if args.scan_once and result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
