"""Offline checks for the GitLab CLI transport. No real glab process is run."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import glab_transport as transport

HOST = "https://git.example.invalid:8443"
PROJECT = "team/sub-group/repo"
BODY = dict(iid=7, references={"full": PROJECT + "#7"}, title="Read me",
            description="Untrusted text", state="opened")
HEADER = b"HTTP/2.0 200 OK\nContent-Type: application/json\r\n\r\n"


class CliTest(unittest.TestCase):
    def setUp(self):
        self.lookup = self.enterContext(patch.object(transport.shutil, "which", return_value="/bin/glab"))
        self.run = self.enterContext(patch.object(transport, "_run", side_effect=self.respond))
        self.settings = {"user": b"test-user", "api_host": b"", "api_protocol": b"https\n", "skip_tls_verify": b""}
        self.response = 0, HEADER + json.dumps(BODY).encode()

    def respond(self, exe, args, env, limit):
        self.assertEqual(exe, "/bin/glab")
        if args[0] == "config":
            self.assertEqual(args[1], "get")
            self.assertIn(args[2], self.settings)
            self.assertEqual(args[3], "--host")
            return 0, self.settings[args[2]]
        return self.response

    def test_no_profile_does_not_call_api(self):
        self.settings["user"] = b""
        self.assertEqual(transport.read(HOST, PROJECT, "7"), {"error": "glab_login_required"})
        self.assertTrue(all(call.args[1][0] == "config" for call in self.run.call_args_list))

    def test_default_https(self):
        self.settings["api_protocol"] = b""
        self.assertIn("data", transport.read(HOST, PROJECT, "7"))
        self.assertEqual(self.run.call_args.args[2]["GLAB_API_PROTOCOL"], "https")

    def test_selects_manifest_server_uses_safe_environment_and_get(self):
        for authority in ("git.example.invalid:8443", "gitlab.com"):
            self.settings["api_host"] = authority.encode()
            with patch.dict(os.environ, {"GITLAB_TOKEN": "secret", "GLAB_DEBUG_HTTP": "true",
                                        "GITLAB_API_HOST": "other.invalid", "API_PROTOCOL": "http",
                                        "GLAB_CONFIG_DIR": "/invalid", "GIT_DIR": "/invalid",
                                        "PATH": os.pathsep.join([".", str(Path.cwd()), "/usr/bin"])}):
                found = transport.read("https://" + authority, PROJECT, "7")
            self.assertEqual(found, {"data": {"title": "Read me", "description": "Untrusted text",
                                              "status": "opened"}})
            for call in self.run.call_args_list[-5:-1]:
                self.assertEqual(call.args[1][-1], authority)
            _, args, env, _ = self.run.call_args.args
            self.assertEqual(args, ["api", "--hostname", authority, "--method", "GET", "--include",
                                    "projects/team%2Fsub-group%2Frepo/issues/7"])
            self.assertNotIn("secret", str(env))
            self.assertNotIn("GLAB_DEBUG_HTTP", env)
            self.assertNotIn("GLAB_CONFIG_DIR", env)
            self.assertNotIn("GIT_DIR", env)
            self.assertNotIn(str(Path.cwd()), env["PATH"].split(os.pathsep))
            self.assertNotIn(".", env["PATH"].split(os.pathsep))
            self.assertEqual(env["GITLAB_API_HOST"], authority)
            self.assertEqual(env["API_PROTOCOL"], "https")

    def test_default_https_port_and_implicit_host(self):
        for authority, configured in [("gitlab.com", b""),
                                      ("git.example.invalid:443", b"git.example.invalid"),
                                      ("git.example.invalid", b"git.example.invalid:443")]:
            with self.subTest(authority=authority), patch.dict(self.settings, {"api_host": configured}):
                self.assertIn("data", transport.read("https://" + authority, PROJECT, "7"))
                self.assertEqual(self.run.call_args.args[1][2], authority)

    def test_rejects_host_mismatch_protocol_and_disabled_verification(self):
        for key, value in [("api_host", b"elsewhere.invalid"), ("api_host", b"git.example.invalid"),
                           ("api_protocol", b"http"), ("skip_tls_verify", b"true")]:
            with self.subTest(key=key), patch.dict(self.settings, {key: value}):
                self.assertEqual(transport.read(HOST, PROJECT, "7"), {"error": "glab_host_mismatch"})
        self.assertTrue(all(call.args[1][0] == "config" for call in self.run.call_args_list))

    def test_invalid_inputs_never_run_glab(self):
        for host in ("http://example.invalid", "https://bad@host", HOST + "/x", HOST + "\n"):
            self.assertIn("error", transport.read(host, PROJECT, "7"))
        self.assertIn("error", transport.read(HOST, "a/b?path=oops", "7"))
        self.assertIn("error", transport.read(HOST, PROJECT, "7/notes"))
        self.run.assert_not_called()

    def test_failures_do_not_return_private_data(self):
        for code, output, error in [
            (1, b"HTTP/1.1 403 Forbidden\n\nprivate", "http_403"),
            (0, b"HTTP/2.0 302 Found\r\nLocation: private\r\n\r\n", "http_302"),
            (1, b"private", "glab_failed"),
            (0, HEADER + b"private", "invalid_or_mismatched_response"),
            (0, HEADER + json.dumps(dict(BODY, references={"full": "private/repo#7"})).encode(),
             "invalid_or_mismatched_response"),
            (0, HEADER + b" " * (transport.MAX_BYTES + 1), "response_too_large"),
        ]:
            with self.subTest(error=error):
                self.response = code, output
                self.assertEqual(transport.read(HOST, PROJECT, "7"), {"error": error})
        self.run.side_effect = subprocess.TimeoutExpired("private", 15)
        self.assertEqual(transport.read(HOST, PROJECT, "7"), {"error": "glab_unavailable"})
        self.lookup.return_value = None
        self.assertEqual(transport.read(HOST, PROJECT, "7"), {"error": "glab_not_found"})


class SubprocessTest(unittest.TestCase):
    def test_output_is_bounded_and_stderr_discarded(self):
        env = transport._environment()
        args = ["-I", "-B", "-c", "import sys; print('private',file=sys.stderr); print('ok')"]
        rc, output = transport._run(sys.executable, args, env, 100)
        self.assertEqual((rc, output.strip()), (0, b"ok"))
        with self.assertRaises(transport.TooLarge):
            transport._run(sys.executable, ["-I", "-B", "-c", "print('x'*20000)"], env, 100)

    def test_timeout_without_output(self):
        with patch.object(transport, "TIMEOUT", 0.1):
            rc, _ = transport._run(sys.executable, ["-I", "-B", "-c", "import time; time.sleep(5)"],
                                   transport._environment(), 100)
        self.assertNotEqual(rc, 0)
