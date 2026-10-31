import fcntl
import io
import html
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
BATON = ROOT / "baton"
INSTALL = ROOT / "install.sh"
FAKES = ROOT / "tests" / "fakes"


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="test-", dir=str(scratch))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.json"
        self.record = self.root / "calls.jsonl"
        self.rpc_record = self.root / "rpc.jsonl"
        self.work = self.root / "working directory"
        self.work.mkdir()
        self.session = str(uuid.uuid4())
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("BATON_") and key not in ("CLAUDECODE", "XDG_CONFIG_HOME")
        }
        self.env.update({
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "BATON_HOME": str(self.state),
            "BATON_CONFIG": str(self.config),
            "BATON_FAKE_RECORD": str(self.record),
            "BATON_FAKE_RPC_RECORD": str(self.rpc_record),
            "BATON_FAKE_SESSION": self.session,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.pathsep.join((str(FAKES), str(Path(sys.executable).parent), os.defpath)),
        })

    def environment(self, overrides=None):
        env = dict(self.env)
        for key, value in (overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def run_command(self, argv, body=None, env=None, cwd=None):
        result = subprocess.run(
            [str(item) for item in argv],
            input=body.encode("utf-8") if body is not None else None,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(cwd or self.work), env=self.environment(env), timeout=15,
        )
        result.stdout = result.stdout.decode("utf-8")
        result.stderr = result.stderr.decode("utf-8")
        return result

    def cli(self, *args, **kwargs):
        return self.run_command([sys.executable, BATON] + list(args), **kwargs)

    def send(self, body="A question.\n", sender="claude", target="codex", tag="topic", extra=(), **kwargs):
        args = ["send", "--from", sender, "--tag", tag, "--body", "-"]
        if target is not None:
            args += ["--to", target]
        return self.cli(*(args + list(extra)), body=body, **kwargs)

    def write_config(self, data, path=None):
        path = path or self.config
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def calls(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def entries(self, tag="topic"):
        return sorted((self.state / tag / "msgs").glob("*.md"))

    def rpc_messages(self, method=None):
        messages = [json.loads(line)["message"] for line in self.rpc_record.read_text(encoding="utf-8").splitlines()]
        return [message for message in messages if method is None or message.get("method") == method]

    def value(self, relative, tag="topic"):
        return (self.state / tag / relative).read_text(encoding="utf-8").strip()

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def assert_failed(self, result, message):
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn(message, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def assert_clean_failure(self, tag="topic"):
        self.assertEqual(self.entries(tag), [])
        self.assertFalse((self.state / tag / ".lock").exists())
        self.assertFalse((self.state / tag / "cwd").exists())
        self.assert_no_temporary_files(tag)
        for folder in ("sessions", "seen", "read", "last_to"):
            self.assertEqual(list((self.state / tag / folder).glob("*")), [])

    def assert_no_temporary_files(self, tag="topic"):
        for pattern in (".io-*", ".codex-*", ".dsh-*"):
            self.assertEqual(list((self.state / tag).glob(pattern)), [])

    def codex_argv(self, call, session=None, write=False, options=(), extra=()):
        output = call["argv"][call["argv"].index("-o") + 1]
        self.assertEqual(Path(output).parent.parent, self.state / "topic")
        self.assertFalse(Path(output).exists())
        argv = ["exec"] + (["resume", session] if session else [])
        argv += ["--json", "--skip-git-repo-check", "-o", output] + list(options)
        sandbox = "workspace-write" if write else "read-only"
        if session:
            argv += ["-c", "sandbox_mode=" + json.dumps(sandbox)]
        else:
            argv += ["-s", sandbox, "-C", str(self.work)]
        return argv + list(extra) + ["-"]


class AdapterTests(IsolatedTest):
    def test_codex_new_read_only_then_resume_write_exact_argv(self):
        self.write_config({"seats": {"codex": {"transport": "exec"}}})
        self.assert_ok(self.send())
        self.assert_ok(self.send("A follow-up.", extra=("--write",)))
        first, second = self.calls()
        self.assertEqual(first["agent"], "codex")
        self.assertEqual(first["argv"], self.codex_argv(first))
        self.assertEqual(second["argv"], self.codex_argv(second, session=self.session, write=True))
        self.assertEqual(self.value("sessions/codex"), self.session)
        self.assertIn("You may change files this time.", second["stdin"])
        self.assertEqual(first["cwd"], str(self.work))

    def test_codex_new_write_then_resume_read_only_exact_argv(self):
        self.write_config({"seats": {"codex": {"transport": "exec"}}})
        self.assert_ok(self.send(extra=("--write",)))
        self.assert_ok(self.send())
        first, second = self.calls()
        self.assertEqual(first["argv"], self.codex_argv(first, write=True))
        self.assertEqual(second["argv"], self.codex_argv(second, session=self.session))

    def test_codex_config_options_and_cli_overrides(self):
        configured_model, override_model = uuid.uuid4().hex, uuid.uuid4().hex
        self.write_config({"seats": {"codex": {
            "transport": "exec",
            "model": configured_model, "effort": "high", "service_tier": "flex",
            "extra_args": ["--color", "never"], "env": {"BATON_TEST_ENV": "seat value"},
        }}})
        self.assert_ok(self.send())
        self.assert_ok(self.send(extra=("--model", override_model, "--effort", "low", "--write")))
        first, second = self.calls()
        for call, model, effort, session, write in (
            (first, configured_model, "high", None, False),
            (second, override_model, "low", self.session, True),
        ):
            self.assertEqual(call["argv"], self.codex_argv(
                call, session=session, write=write,
                options=("-m", model, "-c", 'model_reasoning_effort="' + effort + '"',
                         "-c", 'service_tier="flex"'), extra=("--color", "never"),
            ))
            self.assertEqual(call["env"]["BATON_TEST_ENV"], "seat value")

    def test_claude_new_read_only_then_resume_write_exact_argv(self):
        self.assert_ok(self.send(sender="codex", target="claude"))
        session = self.value("sessions/claude")
        self.assertEqual(str(uuid.UUID(session)), session)
        self.assert_ok(self.send(sender="codex", target="claude", extra=("--write",)))
        first, second = self.calls()
        self.assertEqual(first["argv"], [
            "-p", "--output-format", "text", "--session-id", session,
            "--name", first["stdin"].split("\n", 1)[0],
            "--permission-mode", "dontAsk", "--disallowedTools", "Edit Write NotebookEdit",
        ])
        self.assertEqual(second["argv"], [
            "-p", "--output-format", "text", "-r", session, "--permission-mode", "acceptEdits",
        ])
        self.assertEqual(first["cwd"], str(self.work))
        self.assertEqual(self.value("sessions/claude"), session)

    def test_claude_new_write_and_resume_read_only_with_model_effort(self):
        configured_model, override_model = uuid.uuid4().hex, uuid.uuid4().hex
        self.write_config({"seats": {"claude": {
            "model": configured_model, "effort": "high", "extra_args": ["--verbose"],
        }}})
        self.assert_ok(self.send(sender="codex", target="claude", extra=("--write",)))
        session = self.value("sessions/claude")
        self.assert_ok(self.send(
            sender="codex", target="claude", extra=("--model", override_model, "--effort", "low"),
        ))
        first, second = self.calls()
        self.assertEqual(first["argv"], [
            "-p", "--output-format", "text", "--session-id", session,
            "--name", first["stdin"].split("\n", 1)[0],
            "--permission-mode", "acceptEdits", "--model", configured_model,
            "--effort", "high", "--verbose",
        ])
        self.assertEqual(second["argv"], [
            "-p", "--output-format", "text", "-r", session,
            "--permission-mode", "dontAsk", "--disallowedTools", "Edit Write NotebookEdit",
            "--model", override_model, "--effort", "low", "--verbose",
        ])

    def test_child_environment_is_guarded_after_seat_env_overrides(self):
        self.write_config({"seats": {
            name: {"adapter": name, "env": {
                "CLAUDECODE": "nested", "BATON_ACTIVE": "", "BATON_TEST_ENV": "configured",
            }} for name in ("claude", "codex", "opencode", "dsh")
        }})
        for sender, target in (("claude", "codex"), ("codex", "claude"), ("claude", "opencode"),
                               ("claude", "dsh")):
            with self.subTest(target=target):
                self.assert_ok(self.send(sender=sender, target=target, env={"CLAUDECODE": "parent"}))
                self.assertEqual(self.calls()[-1]["env"], {
                    "BATON_ACTIVE": "1", "CLAUDECODE": None, "BATON_TEST_ENV": "configured",
                    "DSH_PERMISSION_MODE": "read-only" if target == "dsh" else self.env.get("DSH_PERMISSION_MODE"),
                })

    def test_custom_seat_routes_through_its_adapter_and_keeps_own_session(self):
        self.write_config({"seats": {"Reviewer_2": {"adapter": "codex", "transport": "exec"}}})
        self.assert_ok(self.send(target="Reviewer_2"))
        self.assert_ok(self.send(target=None))
        self.assertEqual([call["agent"] for call in self.calls()], ["codex", "codex"])
        self.assertIn("resume", self.calls()[1]["argv"])
        self.assertEqual(self.value("sessions/Reviewer_2"), self.session)
        self.assertFalse((self.state / "topic" / "sessions" / "codex").exists())
        result = self.cli("log", "topic")
        self.assert_ok(result)
        self.assertIn("claude → Reviewer_2", result.stdout)
        self.assertIn("Reviewer_2 → claude", result.stdout)

    def test_hyphen_plus_and_dot_seat_names_are_rejected_in_config_and_cli(self):
        self.assert_ok(self.send())
        for name in ("reviewer-seat", "reviewer+seat", "reviewer.seat"):
            with self.subTest(name=name):
                self.write_config({"seats": {name: {"adapter": "codex"}}})
                self.assert_failed(self.cli("seats"), "Invalid seat name")
                self.write_config({})
                self.assert_failed(self.send(sender=name), "Invalid seat name")
                self.assert_failed(self.send(target=name), "Invalid seat name")
                self.assert_failed(self.cli("reset", "topic", name), "Invalid seat name")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(len(self.entries()), 2)

    def test_logs_survive_removing_custom_seats_from_config_and_resetting(self):
        self.write_config({"seats": {
            name: {"adapter": "codex"} for name in ("first_reviewer", "second_reviewer")
        }})
        self.assert_ok(self.send(target="first_reviewer"))
        self.assert_ok(self.send(target="second_reviewer"))
        self.write_config({})
        self.assert_ok(self.cli("reset", "topic"))
        result = self.cli("log", "topic")
        self.assert_ok(result)
        self.assertIn("first_reviewer → claude", result.stdout)
        self.assertIn("second_reviewer → claude", result.stdout)
        self.assert_ok(self.cli("list"))
        self.assertEqual(list((self.state / "topic" / "sessions").iterdir()), [])
        self.assertEqual(list((self.state / "topic" / "seen").iterdir()), [])


class CodexAppServerTests(IsolatedTest):
    def test_default_transport_new_and_resume_params_in_both_sandboxes(self):
        model, override = uuid.uuid4().hex, uuid.uuid4().hex
        self.write_config({"seats": {"codex": {
            "model": model, "effort": "high", "service_tier": "flex", "extra_args": ["--example"],
        }}})
        for write in (False, True):
            with self.subTest(write=write):
                tag = "write" if write else "read"
                self.rpc_record.unlink(missing_ok=True)
                self.assert_ok(self.send(tag=tag, extra=("--write",) if write else ()))
                self.assert_ok(self.send(tag=tag, extra=("--model", override, "--effort", "low")
                                         + (() if write else ("--write",))))
                messages = self.rpc_messages()
                self.assertEqual([message["method"] for message in messages], [
                    "initialize", "initialized", "thread/start", "thread/name/set", "turn/start",
                    "initialize", "initialized", "thread/resume", "turn/start",
                ])
                self.assertEqual(messages[0]["id"], 1)
                self.assertEqual(messages[0]["params"]["clientInfo"]["name"], "baton")
                self.assertTrue(messages[0]["params"]["clientInfo"]["version"])
                common = {"cwd": str(self.work), "approvalPolicy": "never", "serviceTier": "flex"}
                self.assertEqual(messages[2]["params"], dict(
                    common, sandbox="workspace-write" if write else "read-only", model=model,
                ))
                self.assertEqual(messages[7]["params"], dict(
                    common, sandbox="read-only" if write else "workspace-write", model=override,
                    threadId=self.session, excludeTurns=True,
                ))
                for message, call, effort in zip((messages[4], messages[8]), self.calls()[-2:], ("high", "low")):
                    self.assertEqual(call["argv"], ["app-server", "--example"])
                    self.assertEqual(call["cwd"], str(self.work))
                    self.assertEqual(message["params"], {
                        "threadId": self.session, "effort": effort,
                        "input": [{"type": "text", "text": call["stdin"], "text_elements": []}],
                    })
                self.assertEqual(messages[3]["params"], {
                    "threadId": self.session, "name": self.calls()[-2]["stdin"].split("\n", 1)[0],
                })
                self.assertEqual(self.value("sessions/codex", tag), self.session)
                self.assertTrue(self.calls()[-1]["stdin"].startswith("baton, continued"))
                self.assert_no_temporary_files(tag)

    def test_active_writer_fallback_sends_full_log_and_keeps_cursor_rules(self):
        self.assert_ok(self.send("Original question."))
        self.assert_ok(self.send("Question from the other seat.", sender="codex", target="claude"))
        new_session = str(uuid.uuid4())
        result = self.send("Continue in a new thread.", env={
            "BATON_FAKE_CODEX_MODE": "active_writer", "BATON_FAKE_NEW_SESSION": new_session,
        })
        self.assert_ok(result)
        self.assertEqual(result.stderr, "baton: codex: codex thread is open elsewhere; continued in a new thread\n")
        prompt = self.calls()[-1]["stdin"]
        self.assertTrue(prompt.startswith("[baton #topic] request from claude\n"))
        for number in range(1, 6):
            self.assertIn("--- [{}]".format(number), prompt)
        self.assertNotIn("--- [6]", prompt)
        self.assertEqual(self.rpc_messages("thread/name/set")[-1]["params"], {
            "threadId": new_session, "name": prompt.split("\n", 1)[0],
        })
        self.assertEqual(self.value("sessions/codex"), new_session)
        self.assertEqual(self.value("seen/codex"), "5")
        self.assertEqual(self.value("read/claude"), "6")
        self.assert_ok(self.send("Next question."))
        self.assertEqual(self.rpc_messages("thread/resume")[-1]["params"]["threadId"], new_session)
        prompt = self.calls()[-1]["stdin"]
        self.assertTrue(prompt.startswith("baton, continued"))
        for number in range(1, 7):
            self.assertNotIn("--- [{}]".format(number), prompt)
        self.assertIn("--- [7]", prompt)

    def test_only_active_writer_error_from_resume_falls_back(self):
        for mode, method, error in (
            ("rpc_error", "thread/resume", "Resume denied"),
            ("rpc_error", "turn/start", "active writer"),
            ("error", "turn/start", "active writer"),
        ):
            with self.subTest(mode=mode, method=method):
                tag = mode + method.replace("/", "_")
                self.assert_ok(self.send(tag=tag))
                before = {path.relative_to(self.state / tag): path.read_bytes()
                          for path in (self.state / tag).rglob("*") if path.is_file()}
                self.rpc_record.unlink()
                result = self.send(tag=tag, env={
                    "BATON_FAKE_CODEX_MODE": mode, "BATON_FAKE_RPC_ERROR_METHOD": method,
                    "BATON_FAKE_ERROR": error,
                })
                self.assert_failed(result, error)
                self.assertNotIn("continued in a new thread", result.stderr)
                self.assertEqual(self.rpc_messages("thread/start"), [])
                self.assertEqual(before, {path.relative_to(self.state / tag): path.read_bytes()
                                         for path in (self.state / tag).rglob("*") if path.is_file()})

    def test_fallback_note_is_printed_only_after_a_successful_reply(self):
        for failure in ({"BATON_FAKE_EXIT": "7"}, {"BATON_FAKE_REPLY": " \n"}):
            with self.subTest(failure=failure):
                tag = "failed" + next(iter(failure)).lower()
                self.assert_ok(self.send(tag=tag))
                result = self.send(tag=tag, env=dict(failure, BATON_FAKE_CODEX_MODE="active_writer"))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("continued in a new thread", result.stderr)
                self.assertEqual(self.value("sessions/codex", tag), self.session)
                self.assertEqual(len(self.entries(tag)), 2)

    def test_unset_optional_fields_are_omitted_on_start_and_resume(self):
        self.assert_ok(self.send())
        self.assert_ok(self.send())
        for method in ("thread/start", "thread/resume"):
            params = self.rpc_messages(method)[0]["params"]
            for field in ("model", "serviceTier"):
                self.assertNotIn(field, params)
        for message in self.rpc_messages("turn/start"):
            self.assertNotIn("effort", message["params"])

    def test_other_threads_and_turns_are_ignored(self):
        for mode, event in (
            ("foreign_thread", "item/completed"), ("foreign_turn", "item/completed"),
            ("foreign_thread", "turn/completed"), ("foreign_turn", "turn/completed"),
            ("foreign_nested_turn", "turn/completed"),
            ("foreign_thread", "error"), ("foreign_turn", "error"),
        ):
            with self.subTest(mode=mode, event=event):
                tag = mode + event.replace("/", "_")
                result = self.send(tag=tag, env={
                    "BATON_FAKE_CODEX_MODE": mode, "BATON_FAKE_FOREIGN_EVENT": event,
                })
                self.assert_ok(result)
                self.assertEqual(self.entries(tag)[1].read_text(encoding="utf-8"), "A canned reply.\n")
                self.assertEqual(result.stderr, "")

    def test_turn_events_before_start_response_are_replayed(self):
        self.write_config({"timeout_sec": 1})
        for mode, error in (("", None), ("retry", None), ("foreign_turn", None),
                            ("error", "Turn error"), ("failed_turn", "Turn failed")):
            with self.subTest(mode=mode):
                tag = mode or "early"
                result = self.send(tag=tag, env={
                    "BATON_FAKE_CODEX_MODE": mode, "BATON_FAKE_EARLY_EVENTS": "1",
                    "BATON_FAKE_FOREIGN_EVENT": "item/completed",
                })
                if error:
                    self.assert_failed(result, error)
                    self.assert_clean_failure(tag)
                else:
                    self.assert_ok(result)
                    self.assertEqual(self.entries(tag)[1].read_text(encoding="utf-8"), "A canned reply.\n")

    def test_unrelated_notification_with_null_params_is_ignored(self):
        self.assert_ok(self.send(env={"BATON_FAKE_CODEX_MODE": "unrelated_null_params"}))
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), "A canned reply.\n")

    def test_malformed_payloads_are_normal_adapter_failures(self):
        self.write_config({"timeout_sec": 1})
        for payload in ("params_null", "params_list", "params_string", "item", "turn",
                        "error", "message", "rpc_error", "rpc_message", "result", "turn_result"):
            with self.subTest(payload=payload):
                result = self.send(tag=payload, env={"BATON_FAKE_MALFORMED": payload})
                self.assert_failed(result, "invalid JSON-RPC message")
                self.assert_clean_failure(payload)

    def test_protocol_failures_remove_pending_and_release_lock(self):
        for mode, expected in (
            ("failed_turn", "Turn failed"), ("rpc_error", "RPC rejected"), ("error", "Turn error"),
            ("eof", "EOF before turn/completed"), ("invalid_json", "invalid JSON-RPC message"),
            ("invalid_utf8", "invalid JSON-RPC message"), ("non_object", "invalid JSON-RPC message"),
        ):
            with self.subTest(mode=mode):
                result = self.send(tag=mode, env={"BATON_FAKE_CODEX_MODE": mode})
                self.assert_failed(result, expected)
                self.assertNotIn("continued in a new thread", result.stderr)
                self.assert_clean_failure(mode)
        self.assert_failed(self.send(env={
            "BATON_FAKE_CODEX_MODE": "rpc_error", "BATON_FAKE_ERROR": "active writer",
        }), "active writer")
        self.assert_clean_failure()

    def test_reply_selection_retry_and_server_requests(self):
        for mode in ("retry", "no_phase", "non_final", "server_request"):
            with self.subTest(mode=mode):
                result = self.send(tag=mode, env={"BATON_FAKE_CODEX_MODE": mode})
                self.assert_ok(result)
                self.assertEqual(self.entries(mode)[1].read_text(encoding="utf-8"), "A canned reply.\n")
                self.assertEqual(result.stderr, "")
        for request_id in ("server-initialize", "server-request"):
            answer = next(message for message in self.rpc_messages() if message.get("id") == request_id)
            self.assertEqual(answer, {"id": request_id, "error": {"code": -32601, "message": "Method not found"}})

    def test_large_utf8_lines_have_no_fixed_limit(self):
        body = "A large question: " + "λ" * 100000
        self.assert_ok(self.send(body, env={"BATON_FAKE_LARGE_REPLY": "150000"}))
        self.assertIn(body, self.calls()[0]["stdin"])
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), "答" * 150000)

    def test_notifications_are_drained_while_writing_a_large_turn(self):
        self.write_config({"timeout_sec": 3})
        body = "A large question. " * 30000
        self.assert_ok(self.send(body, env={"BATON_FAKE_CODEX_MODE": "duplex"}))
        self.assertIn(body, self.calls()[0]["stdin"])
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), "A canned reply.\n")

    def test_server_exit_with_detached_stdout_holder_returns_error_promptly(self):
        self.write_config({"timeout_sec": 6})
        for mode, exit_code in (("eof", "0"), ("", "7")):
            with self.subTest(mode=mode, exit_code=exit_code):
                count = len(self.calls())
                start = time.monotonic()
                try:
                    result = self.send(env={
                        "BATON_FAKE_CODEX_MODE": mode, "BATON_FAKE_EXIT": exit_code,
                        "BATON_FAKE_HELPER": "detached",
                    })
                    self.assert_failed(result, "EOF before turn/completed")
                    self.assertLess(time.monotonic() - start, 3)
                    self.assert_clean_failure()
                finally:
                    for call in self.calls()[count:]:
                        try:
                            os.kill(call["helper_pid"], signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass

    def test_timeout_kills_app_server_and_cleans_pending(self):
        self.write_config({"timeout_sec": 0.3})
        start = time.monotonic()
        result = self.send(env={"BATON_FAKE_CODEX_MODE": "hang", "BATON_FAKE_STDERR": "Waiting diagnostic.\n"})
        self.assert_failed(result, "timed out after 0.3 seconds")
        self.assertIn("Waiting diagnostic.", result.stderr)
        self.assertLess(time.monotonic() - start, 3)
        self.assert_clean_failure()
        with self.assertRaises(ProcessLookupError):
            os.kill(self.calls()[0]["pid"], 0)

    def test_timeout_also_bounds_writing_a_large_prompt(self):
        self.write_config({"timeout_sec": 0.3})
        result = self.send("Large question. " * 30000, env={
            "BATON_FAKE_CODEX_MODE": "hang", "BATON_FAKE_HANG_METHOD": "thread/name/set",
        })
        self.assert_failed(result, "timed out after 0.3 seconds")
        self.assert_clean_failure()
        pid = json.loads(self.rpc_record.read_text(encoding="utf-8").splitlines()[0])["pid"]
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_invalid_sessions_and_empty_replies_are_rejected(self):
        for session in ("", "  ", "first\nsecond", "first\rsecond"):
            with self.subTest(session=session):
                self.assert_failed(self.send(env={"BATON_FAKE_SESSION": session}), "missing or invalid session id")
                self.assert_clean_failure()
        self.assert_failed(self.send(env={"BATON_FAKE_NO_SESSION": "1"}), "missing or invalid session id")
        for reply in ("", " \n\t"):
            with self.subTest(reply=reply):
                self.assert_failed(self.send(env={"BATON_FAKE_REPLY": reply}), "empty reply")
                self.assert_clean_failure()

    def test_error_messages_and_stderr_tail_are_redacted(self):
        secret = "sk" + "-" + "FAKE" * 12
        result = self.send(env={
            "BATON_FAKE_CODEX_MODE": "failed_turn", "BATON_FAKE_ERROR": "Rejected " + secret,
            "BATON_FAKE_STDERR": "Diagnostic " + secret,
        })
        self.assert_failed(result, "Rejected [redacted]")
        self.assertIn("Diagnostic [redacted]", result.stderr)
        self.assertNotIn(secret, result.stderr)
        self.assert_clean_failure()

    def test_invalid_transport_is_a_config_error(self):
        for transport in ("invalid", "", None, [], 1):
            with self.subTest(transport=transport):
                self.write_config({"seats": {"codex": {"transport": transport}}})
                self.assert_failed(
                    self.send(), "codex transport must be 'app-server', 'exec' or 'desktop'")
                self.assertFalse(self.state.exists())
                self.assertEqual(self.calls(), [])


class OpenCodeAdapterTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.session = "ses_" + uuid.uuid4().hex
        self.env["BATON_FAKE_SESSION"] = self.session
        self.configure()

    def configure(self, **options):
        self.write_config({"seats": {"opencode": dict(adapter="opencode", **options)}})

    def test_new_read_only_then_continue_write_exact_argv(self):
        body = "First question.\nKeep this text verbatim.\n"
        self.assert_ok(self.send(body, target="opencode"))
        self.assert_ok(self.send("A follow-up.", target=None, extra=("--write",)))
        first, second = self.calls()
        self.assertEqual(first["agent"], "opencode")
        self.assertEqual(first["argv"], [
            "run", "--format", "json", "--agent", "plan",
            "--title", "[baton #topic] request from claude",
        ])
        self.assertEqual(second["argv"], [
            "run", "--format", "json", "--agent", "build", "--auto", "--session", self.session,
        ])
        self.assertEqual(first["cwd"], str(self.work))
        self.assertTrue(first["stdin"].startswith("[baton #topic] request from claude\n"))
        self.assertIn(body, first["stdin"])
        self.assertIn("Do not change files.", first["stdin"])
        self.assertTrue(second["stdin"].startswith("baton, continued (#topic)."))
        self.assertIn("You may change files this time.", second["stdin"])
        self.assertNotIn(body, second["stdin"])
        self.assertEqual(self.value("sessions/opencode"), self.session)
        self.assertEqual(self.value("seen/opencode"), "3")

    def test_new_write_then_continue_read_only_exact_argv(self):
        self.assert_ok(self.send(target="opencode", extra=("--write",)))
        self.assert_ok(self.send(target="opencode"))
        first, second = self.calls()
        self.assertEqual(first["argv"], [
            "run", "--format", "json", "--agent", "build", "--auto",
            "--title", "[baton #topic] request from claude",
        ])
        self.assertEqual(second["argv"], [
            "run", "--format", "json", "--agent", "plan", "--session", self.session,
        ])

    def test_model_effort_cli_overrides_and_extra_args(self):
        model, override = uuid.uuid4().hex, uuid.uuid4().hex
        self.configure(model=model, extra_args=["--attach", "http://localhost:1234"])
        self.assert_ok(self.send(target="opencode"))
        self.configure(model=model, effort="high", extra_args=["--attach", "http://localhost:1234"])
        self.assert_ok(self.send(target="opencode"))
        self.assert_ok(self.send(target="opencode", extra=("--model", override, "--effort", "low")))
        for call, expected in zip(self.calls(), (model, model + "#high", override + "#low")):
            self.assertEqual(call["argv"][-4:], ["-m", expected, "--attach", "http://localhost:1234"])

    def test_effort_without_model_fails_before_launch(self):
        for options, extra in (({"effort": "high"}, ()), ({}, ("--effort", "low"))):
            with self.subTest(options=options):
                self.configure(**options)
                result = self.send(target="opencode", extra=extra)
                self.assert_failed(result, "opencode effort needs a model")
                self.assertEqual(self.calls(), [])
                self.assert_clean_failure()
        model = uuid.uuid4().hex
        self.configure(effort="high")
        self.assert_ok(self.send(target="opencode", extra=("--model", model)))
        self.assertEqual(self.calls()[-1]["argv"][-2:], ["-m", model + "#high"])

    def test_agent_read_and_agent_write_overrides(self):
        self.configure(agent_read="reviewer", agent_write="editor")
        self.assert_ok(self.send(target="opencode"))
        self.assert_ok(self.send(target="opencode", extra=("--write",)))
        first, second = self.calls()
        self.assertEqual(first["argv"], [
            "run", "--format", "json", "--agent", "reviewer",
            "--title", "[baton #topic] request from claude",
        ])
        self.assertEqual(second["argv"], [
            "run", "--format", "json", "--agent", "editor", "--auto", "--session", self.session,
        ])

    def test_invalid_agent_overrides_are_rejected(self):
        for key in ("agent_read", "agent_write"):
            for value in (None, "", 1, [], "bad\x00agent"):
                with self.subTest(key=key, value=value):
                    self.configure(**{key: value})
                    self.assert_failed(self.cli("seats"), "option '{}' must be a nonempty string".format(key))
        self.assertFalse(self.state.exists())

    def test_tool_run_joins_only_final_message_parts_and_ignores_noise(self):
        reply = "First line.\n\nFinal answer: 日本語.\n"
        result = self.send(target="opencode", env={"BATON_FAKE_REPLY": reply})
        self.assert_ok(result)
        self.assertEqual(result.stdout, (
            "== #topic reply from opencode [2] (session {}) ==\n" + reply
        ).format(self.session))
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), reply)
        self.assertEqual(self.value("sessions/opencode"), self.session)

    def test_error_event_fails_even_after_text_with_zero_or_nonzero_exit(self):
        message = "Model unavailable: " + uuid.uuid4().hex
        for status in (0, 1):
            with self.subTest(status=status):
                result = self.send(target="opencode", env={
                    "BATON_FAKE_ERROR": message, "BATON_FAKE_EXIT": str(status),
                    "BATON_FAKE_STDERR": "Provider diagnostic.\n",
                })
                self.assert_failed(result, message)
                if status:
                    self.assertIn("exited with status 1", result.stderr)
                self.assertIn("Provider diagnostic.", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assert_clean_failure()

    def test_nonzero_exit_without_error_event_is_a_failure(self):
        result = self.send(target="opencode", env={"BATON_FAKE_EXIT": "7"})
        self.assert_failed(result, "exited with status 7")
        self.assertEqual(result.stdout, "")
        self.assert_clean_failure()

    def test_empty_final_message_does_not_fall_back_to_narration(self):
        for env in ({"BATON_FAKE_REPLY": ""}, {"BATON_FAKE_REPLY": " \n\t"}, {"BATON_FAKE_NO_OUTPUT": "1"}):
            with self.subTest(env=env):
                result = self.send(target="opencode", env=env)
                self.assert_failed(result, "empty reply")
                self.assert_clean_failure()

    def test_missing_or_invalid_session_id_is_a_failure(self):
        cases = [{"BATON_FAKE_NO_SESSION": "1"}] + [
            {"BATON_FAKE_SESSION": value} for value in ("", " ", "first\nsecond", "first\rsecond")
        ]
        for env in cases:
            with self.subTest(env=env):
                self.assert_failed(self.send(target="opencode", env=env), "missing or invalid session id")
                self.assert_clean_failure()

    def test_failed_continuation_preserves_history_and_can_retry(self):
        self.assert_ok(self.send(target="opencode"))
        before = {path.relative_to(self.state): path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assert_failed(self.send(target=None, env={"BATON_FAKE_ERROR": "Provider failed."}), "Provider failed.")
        after = {path.relative_to(self.state): path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assert_no_temporary_files()
        self.assert_ok(self.send(target=None))
        self.assertEqual([path.name[:4] for path in self.entries()], ["0001", "0002", "0003", "0004"])


class DshAdapterTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.session = "session-" + str(uuid.uuid4())
        self.env["BATON_FAKE_SESSION"] = self.session
        self.configure()

    def configure(self, timeout=5, **options):
        self.write_config({"seats": {"dsh": dict(adapter="dsh", **options)}, "timeout_sec": timeout})

    def test_new_and_continued_argv_patch_order_expansion_and_session(self):
        first_patch = self.home / "dsh" / "first patch.yml"
        first_patch.parent.mkdir()
        first_patch.write_text("[]\n", encoding="utf-8")
        second_patch = self.work / "second.patch.json"
        second_patch.write_text("[]", encoding="utf-8")
        self.configure(patches=["~/dsh/first patch.yml", second_patch.name])
        body = "First question.\nKeep this verbatim.\n"
        self.assert_ok(self.send(body, target="dsh", env={
            "BATON_FAKE_LATER_SESSION": "session-" + str(uuid.uuid4()),
        }))
        self.assertEqual(self.value("sessions/dsh"), self.session)
        self.assert_ok(self.send("A follow-up.", target=None, cwd=self.root))
        first, second = self.calls()
        launcher = ["--profile", "headless", "--patch", str(first_patch), "--patch", second_patch.name]
        self.assertEqual(first["agent"], "dsh")
        self.assertEqual(first["argv"], launcher + ["--json", "-"])
        self.assertEqual(second["argv"], launcher + ["--json", "--session-id", self.session, "-"])
        for call in (first, second):
            self.assertEqual(call["cwd"], str(self.work))
        self.assertIn(body, first["stdin"])
        self.assertTrue(second["stdin"].startswith("baton, continued (#topic)."))
        self.assertNotIn(body, second["stdin"])
        self.assertEqual(self.value("sessions/dsh"), self.session)
        self.assertEqual(self.value("seen/dsh"), "3")
        self.assertEqual(first_patch.read_text(encoding="utf-8"), "[]\n")
        self.assertEqual(second_patch.read_text(encoding="utf-8"), "[]")
        self.assert_no_temporary_files()

    def test_permission_mode_overrides_inherited_and_seat_env_and_values_are_hidden(self):
        value = "FAKE-" + uuid.uuid4().hex
        self.configure(env={"DSH_PERMISSION_MODE": "danger-full-access", "BATON_TEST_ENV": value})
        for extra, mode in (((), "read-only"), (("--write",), "workspace-write"), ((), "read-only")):
            self.assert_ok(self.send(target="dsh", extra=extra, env={"DSH_PERMISSION_MODE": "danger-full-access"}))
            call = self.calls()[-1]
            self.assertEqual(call["env"]["DSH_PERMISSION_MODE"], mode)
            self.assertEqual(call["env"]["BATON_TEST_ENV"], value)
            self.assertIn("You may change files this time." if extra else "Do not change files.", call["stdin"])
        seats = self.cli("seats")
        self.assert_ok(seats)
        self.assertIn('"env": ["BATON_TEST_ENV", "DSH_PERMISSION_MODE"]', seats.stdout)
        self.assertNotIn(value, seats.stdout + seats.stderr)
        self.assertNotIn("danger-full-access", seats.stdout + seats.stderr)

    def test_model_patch_is_last_contains_complete_config_and_is_removed(self):
        patch = self.root / "configured.patch.json"
        patch.write_text("[]", encoding="utf-8")
        provider, model, override = (uuid.uuid4().hex for _ in range(3))
        for effort, extra, expected_model, expected_effort in (
            (None, (), model, None), ("high", (), model, "high"),
            ("high", ("--model", override, "--effort", "low"), override, "low"),
        ):
            options = dict(provider=provider, model=model, patches=[str(patch)])
            if effort is not None:
                options["effort"] = effort
            self.configure(**options)
            self.assert_ok(self.send(target="dsh", extra=extra))
            call = self.calls()[-1]
            configured, temporary = call["patches"]
            path = Path(temporary["path"])
            self.assertEqual(configured, {"path": str(patch), "text": "[]"})
            self.assertEqual(path.parent, self.state / "topic")
            self.assertEqual(call["argv"][:7], [
                "--profile", "headless", "--patch", str(patch), "--patch", str(path), "--json",
            ])
            expected = {"provider": provider, "model": expected_model}
            if expected_effort is not None:
                expected["reasoningEffort"] = expected_effort
            self.assertEqual(json.loads(temporary["text"]), [{"id": "agent-default-model", "config": expected}])
            self.assertFalse(path.exists())
            self.assert_no_temporary_files()
        self.assertEqual(patch.read_text(encoding="utf-8"), "[]")

    def test_provider_and_model_are_both_required_for_model_patch(self):
        provider, model = uuid.uuid4().hex, uuid.uuid4().hex
        for options, extra in (
            ({"model": model}, ()), ({"provider": provider}, ()), ({"effort": "high"}, ()),
            ({"model": model, "effort": "high"}, ()), ({"provider": provider, "effort": "high"}, ()),
            ({}, ("--model", model)), ({}, ("--effort", "low")),
        ):
            with self.subTest(options=options, extra=extra):
                self.configure(**options)
                self.assert_failed(self.send(target="dsh", extra=extra), "dsh model needs a provider and a model")
                self.assertEqual(self.calls(), [])
                self.assert_clean_failure()
        self.configure(provider=provider, effort="high")
        self.assert_ok(self.send(target="dsh", extra=("--model", model)))

    def test_missing_patch_file_error_names_expanded_path(self):
        self.configure(patches=["~/dsh/missing.patch.yml"])
        self.assert_failed(self.send(target="dsh"), "dsh patch file not found: " + str(self.home / "dsh/missing.patch.yml"))
        self.assertEqual(self.calls(), [])
        self.assert_clean_failure()

    def test_command_string_and_list_profile_and_extra_args(self):
        directory = self.root / "launcher with spaces"
        directory.mkdir()
        launcher = directory / "dsh"
        for name in ("dsh", "fake_agent.py"):
            shutil.copy2(FAKES / name, directory / name)
        for command in (str(launcher), [sys.executable, "-u", str(launcher)]):
            with self.subTest(command=command):
                self.configure(command=command, profile="review", extra_args=["--verbose"])
                self.assert_ok(self.send(target="dsh"))
                call = self.calls()[-1]
                self.assertEqual(call["executable"], str(launcher))
                app = ["--session-id", self.session] if len(self.calls()) > 1 else []
                self.assertEqual(call["argv"], ["--profile", "review", "--json"] + app + ["--verbose", "-"])

    def test_invalid_seat_option_types_are_rejected_without_echoing_values(self):
        value = "FAKE-" + uuid.uuid4().hex
        cases = [(key, bad) for key in ("profile", "provider") for bad in (None, "", [], 1, "bad\x00value")]
        cases += [("command", bad) for bad in (None, "", [], [""], [value, 1], "bad\x00value")]
        cases += [("patches", bad) for bad in (None, "a.patch", [""], [value, 1], ["bad\x00value"])]
        for key, bad in cases:
            with self.subTest(key=key, bad=bad):
                self.configure(**{key: bad})
                result = self.cli("seats")
                self.assert_failed(result, "Seat 'dsh'")
                self.assertNotIn(value, result.stdout + result.stderr)
        self.assertFalse(self.state.exists())

    def test_reply_is_last_final_text_without_thinking_tools_or_streamed_text(self):
        reply = "First line.\n\nFinal answer: 日本語.\n"
        result = self.send(target="dsh", env={"BATON_FAKE_REPLY": reply, "BATON_FAKE_EARLIER_FINAL": "Discarded."})
        self.assert_ok(result)
        self.assertEqual(result.stdout, "== #topic reply from dsh [2] (session {}) ==\n".format(self.session) + reply)
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), reply)

    def test_error_event_fails_with_zero_or_nonzero_exit_and_shows_stderr_tail(self):
        self.configure(provider=uuid.uuid4().hex, model=uuid.uuid4().hex)
        message = "Driver failed: " + uuid.uuid4().hex
        errors = "".join("diagnostic-{:02d}\n".format(number) for number in range(30))
        for status in (0, 1):
            with self.subTest(status=status):
                result = self.send(target="dsh", env={
                    "BATON_FAKE_ERROR": message, "BATON_FAKE_EXIT": str(status), "BATON_FAKE_STDERR": errors,
                })
                self.assert_failed(result, message)
                if status:
                    self.assertIn("exited with status 1", result.stderr)
                self.assertIn("".join(errors.splitlines(True)[-20:]), result.stderr)
                self.assertNotIn("diagnostic-09", result.stderr)
                self.assertEqual((self.state / "topic/.stderr.dsh.log").read_text(encoding="utf-8"), errors)
                self.assertEqual(result.stdout, "")
                self.assert_clean_failure()

    def test_nonzero_exit_after_final_is_a_failure(self):
        self.configure(provider=uuid.uuid4().hex, model=uuid.uuid4().hex)
        result = self.send(target="dsh", env={"BATON_FAKE_EXIT": "7"})
        self.assert_failed(result, "exited with status 7")
        self.assertEqual(result.stdout, "")
        self.assert_clean_failure()

    def test_missing_or_empty_final_does_not_fall_back_to_other_text(self):
        self.configure(provider=uuid.uuid4().hex, model=uuid.uuid4().hex)
        for env in ({"BATON_FAKE_NO_OUTPUT": "1"}, {"BATON_FAKE_REPLY": ""}, {"BATON_FAKE_REPLY": " \n\t"}):
            with self.subTest(env=env):
                if "BATON_FAKE_REPLY" in env:
                    env = dict(env, BATON_FAKE_EARLIER_FINAL="Discarded answer.")
                self.assert_failed(self.send(target="dsh", env=env), "empty reply")
                self.assert_clean_failure()

    def test_missing_or_invalid_session_is_a_failure(self):
        cases = [{"BATON_FAKE_NO_SESSION": "1"}] + [
            {"BATON_FAKE_SESSION": value} for value in ("", " ", "first\nsecond", "first\rsecond")
        ]
        for env in cases:
            with self.subTest(env=env):
                self.assert_failed(self.send(target="dsh", env=env), "missing or invalid session id")
                self.assert_clean_failure()

    def test_model_patch_is_removed_after_launch_failure_and_timeout(self):
        options = dict(provider=uuid.uuid4().hex, model=uuid.uuid4().hex)
        self.configure(**dict(options, command=str(self.root / "missing-executable")))
        self.assert_failed(self.send(target="dsh"), "could not run")
        self.assert_clean_failure()
        self.configure(timeout=0.3, **options)
        result = self.send(target="dsh", env={"BATON_FAKE_DELAY": "60", "BATON_FAKE_STDERR": "Waiting.\n"})
        self.assert_failed(result, "timed out after 0.3 seconds")
        self.assertIn("Waiting.", result.stderr)
        self.assert_clean_failure()
        with self.assertRaises(ProcessLookupError):
            os.kill(self.calls()[-1]["pid"], 0)

    def test_failed_continuation_preserves_session_and_can_retry(self):
        self.assert_ok(self.send(target="dsh"))
        self.assert_failed(self.send(target=None, env={"BATON_FAKE_ERROR": "Driver failed."}), "Driver failed.")
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.value("sessions/dsh"), self.session)
        self.assertEqual(self.value("seen/dsh"), "1")
        self.assert_ok(self.send(target=None))
        self.assertEqual(self.calls()[-1]["argv"], ["--profile", "headless", "--json", "--session-id", self.session, "-"])
        self.assertEqual([path.name[:4] for path in self.entries()], ["0001", "0002", "0003", "0004"])

    def test_fan_out_with_dsh_target(self):
        result = self.send(target="codex,dsh")
        self.assert_ok(result)
        self.assertEqual({call["agent"] for call in self.calls()}, {"codex", "dsh"})
        self.assertEqual([path.name for path in self.entries()], [
            "0001-claude-codex+dsh.md", "0002-codex-claude.md", "0003-dsh-claude.md",
        ])
        self.assertEqual(self.value("sessions/dsh"), self.session)
        self.assertEqual(self.value("seen/dsh"), "1")
        self.assertIn("== #topic reply from codex [2]", result.stdout)
        self.assertIn("== #topic reply from dsh [3]", result.stdout)
        self.assert_no_temporary_files()


class OpenAIAdapterTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.model = uuid.uuid4().hex
        self.key = "FAKE-" + uuid.uuid4().hex
        self.env["BATON_TEST_API_KEY"] = self.key
        self.http_calls = []
        self.received = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.status = 200
        self.respond("An API reply.\n")
        owner = self

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.http_calls.append({
                    "path": self.path, "headers": self.headers,
                    "body": json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                })
                owner.received.set()
                owner.release.wait(10)
                try:
                    self.send_response(owner.status)
                    self.send_header("Content-Length", str(len(owner.response)))
                    self.end_headers()
                    self.wfile.write(owner.response)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = "http://127.0.0.1:{}/v1".format(self.server.server_port)
        self.configure()

    def stop_server(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def configure(self, timeout=5, **options):
        seat = dict(adapter="openai", base_url=self.base_url, model=self.model)
        seat.update(options)
        self.write_config({"seats": {"api": seat}, "timeout_sec": timeout})

    def respond(self, content):
        self.response = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    def assert_key_absent(self, *results):
        for result in results:
            self.assertNotIn(self.key, result.stdout + result.stderr)
        for path in self.state.rglob("*"):
            self.assertNotIn(self.key, str(path))
            if path.is_file():
                self.assertNotIn(self.key.encode("utf-8"), path.read_bytes())

    def test_url_full_prompt_params_and_no_auth_without_key_env(self):
        self.configure(base_url=self.base_url + "/", effort="high", params={
            "temperature": 0.2, "max_tokens": 100, "model": uuid.uuid4().hex,
            "messages": [], "stream": True, "reasoning_effort": "low",
        })
        body = "A question. 日本語\nWorking directory: keep this log line.\n"
        result = self.send(body, target="api")
        self.assert_ok(result)
        call, = self.http_calls
        self.assertEqual(call["path"], "/v1/chat/completions")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertIsNone(call["headers"].get("Authorization"))
        self.assertEqual(call["body"], {
            "model": self.model, "stream": False, "reasoning_effort": "high",
            "temperature": 0.2, "max_tokens": 100,
            "messages": [{"role": "user", "content": (
                "[baton #topic] request from claude\n"
                "You are being consulted through baton by claude. A human reads and relays this\n"
                "exchange; your reply goes verbatim to claude and the human.\n"
                "You cannot read files or run commands; answer from this log.\n\n"
                "Below is this tag's log, oldest first, verbatim. [number] sender → receiver.\n"
                "Rules: do not use baton to contact anyone else. Do not change files. Read, "
                "investigate, and reply with your opinion and evidence.\n"
                "Reply to the last entry [1].\n\n"
                "--- [1] claude → api ---\n" + body + "\n\n"
            )}],
        })
        self.assertEqual(result.stdout, "== #topic reply from api [2] (session none) ==\nAn API reply.\n")
        self.assert_key_absent(result)

    def test_auth_from_environment_and_cli_model_effort_overrides(self):
        self.configure(key_env="BATON_TEST_API_KEY", effort="high", params={"reasoning_effort": "medium"})
        model = uuid.uuid4().hex
        result = self.send(target="api", extra=("--model", model, "--effort", "low"))
        self.assert_ok(result)
        call, = self.http_calls
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + self.key)
        self.assertEqual(call["body"]["model"], model)
        self.assertEqual(call["body"]["reasoning_effort"], "low")
        outputs = [self.cli("seats"), self.cli("list"), self.cli("log", "topic")]
        for output in outputs:
            self.assert_ok(output)
        self.assertIn("BATON_TEST_API_KEY", outputs[0].stdout)
        self.assert_key_absent(result, *outputs)

    def test_missing_or_empty_key_names_only_the_variable(self):
        self.configure(key_env="BATON_TEST_API_KEY")
        for key in (None, ""):
            with self.subTest(present=key is not None):
                result = self.send(target="api", env={"BATON_TEST_API_KEY": key})
                self.assert_failed(result, "BATON_TEST_API_KEY")
                self.assertEqual(self.http_calls, [])
                self.assert_clean_failure()
                self.assert_key_absent(result)

    def test_invalid_authorization_value_is_never_echoed(self):
        self.configure(key_env="BATON_TEST_API_KEY")
        for suffix in ("\r\nInjected: private", "\u2603"):
            result = self.send(target="api", env={"BATON_TEST_API_KEY": self.key + suffix})
            self.assert_failed(result, "invalid request")
            self.assertNotIn("Injected", result.stderr)
            self.assertEqual(self.http_calls, [])
            self.assert_clean_failure()
            self.assert_key_absent(result)

    def test_content_string_and_parts_are_preserved_and_key_echo_is_redacted(self):
        self.configure(key_env="BATON_TEST_API_KEY")
        for content, expected in (
            ("\n  A reply. 日本語\r\n", "\n  A reply. 日本語\r\n"),
            ([{"type": "text", "text": "First\n"}, {"type": "image_url"},
              {"text": "second."}, None, {"text": 42}], "First\nsecond."),
            ("Echoed " + self.key, "Echoed [redacted]"),
        ):
            with self.subTest(content_type=type(content).__name__):
                self.respond(content)
                result = self.send(target="api")
                self.assert_ok(result)
                self.assertEqual(self.entries()[-1].read_bytes(), expected.encode("utf-8"))
                self.assertTrue(result.stdout.endswith(expected + ("" if expected.endswith("\n") else "\n")))
                self.assert_key_absent(result)

    def test_empty_content_fails_in_shared_reply_check(self):
        for content in ("", " \n\t", None, [], [{"type": "text", "text": ""}]):
            with self.subTest(content=content):
                self.respond(content)
                result = self.send(target="api")
                self.assert_failed(result, "empty reply")
                self.assert_clean_failure()

    def test_http_errors_report_status_and_redacted_truncated_message(self):
        self.configure(key_env="BATON_TEST_API_KEY")
        message = "Provider rejected " + self.key + ": " + "x" * 600 + " OMIT THIS"
        self.response = json.dumps({"error": {"message": message}}).encode("utf-8")
        for status in (400, 401, 429, 500, 503):
            with self.subTest(status=status):
                self.status = status
                result = self.send(target="api")
                self.assert_failed(result, "HTTP {}: ".format(status) + message.replace(self.key, "[redacted]")[:500])
                self.assertNotIn("OMIT THIS", result.stderr)
                self.assertNotIn("Authorization", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assert_clean_failure()
                self.assert_key_absent(result)

    def test_non_json_and_malformed_responses_fail_without_echoing_body(self):
        for status, response, message in (
            (200, self.key.encode("utf-8"), "not valid JSON"),
            (200, b"\xff", "not valid JSON"),
            (200, b'{"choices": []}', "no message content"),
            (200, b'null', "no message content"),
            (200, b'{"choices": [{"message": {"content": 42}}]}', "invalid message content"),
            (502, self.key.encode("utf-8"), "HTTP 502"),
            (500, b'{"error": null}', "HTTP 500"),
        ):
            with self.subTest(status=status, message=message):
                self.status, self.response = status, response
                result = self.send(target="api")
                self.assert_failed(result, message)
                self.assert_clean_failure()
                self.assert_key_absent(result)

    def test_timeout_cleans_pending_and_lock(self):
        self.configure(timeout=0.15, key_env="BATON_TEST_API_KEY")
        self.release.clear()
        start = time.monotonic()
        result = self.send(target="api")
        self.assert_failed(result, "timed out after 0.15 seconds")
        self.assertTrue(self.received.is_set())
        self.assertLess(time.monotonic() - start, 5)
        self.assert_clean_failure()
        self.assert_key_absent(result)

    def test_write_rejected_without_http_request(self):
        result = self.send(target="api", extra=("--write",))
        self.assert_failed(result, "--write is not supported")
        self.assertEqual(self.http_calls, [])
        self.assert_clean_failure()

    def test_stateless_sends_whole_log_and_ignores_stale_session_and_seen(self):
        self.assert_ok(self.send("First question.", target="api"))
        session = self.state / "topic" / "sessions" / "api"
        self.assertFalse(session.exists())
        session.parent.mkdir(exist_ok=True)
        session.write_text(self.session, encoding="utf-8")
        (self.state / "topic" / "seen" / "api").write_text("invalid cursor", encoding="utf-8")
        listing = self.cli("list")
        self.assert_ok(listing)
        self.assertNotIn(self.session, listing.stdout)
        self.assertNotIn("    api  ", listing.stdout)
        self.assert_ok(self.send("Second question.", target=None))
        prompt = self.http_calls[1]["body"]["messages"][0]["content"]
        self.assertTrue(prompt.startswith("[baton #topic] request from claude\n"))
        self.assertIn("You cannot read files or run commands; answer from this log.", prompt)
        self.assertIn("Reply to the last entry [3].", prompt)
        self.assertIn(
            "--- [1] claude → api ---\nFirst question.\n\n"
            "--- [2] api → claude ---\nAn API reply.\n\n\n"
            "--- [3] claude → api ---\nSecond question.\n\n", prompt,
        )
        self.assertFalse(session.exists())
        self.assertEqual(self.value("seen/api"), "3")
        self.assertEqual(self.value("read/claude"), "4")
        self.assertEqual(self.value("last_to/claude"), "api")

    def test_request_signals_remove_pending_and_release_lock(self):
        self.configure(key_env="BATON_TEST_API_KEY")
        self.release.clear()
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                self.received.clear()
                process = subprocess.Popen(
                    [sys.executable, str(BATON), "send", "--from", "claude", "--to", "api",
                     "--tag", "topic", "--body", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(self.work), env=self.environment(), start_new_session=True,
                )
                try:
                    process.stdin.write(b"An interrupted question.\n")
                    process.stdin.close()
                    process.stdin = None
                    self.assertTrue(self.received.wait(5))
                    self.assertEqual(self.value(".lock/pid"), str(process.pid))
                    self.assertEqual(len(self.entries()), 1)
                    os.kill(process.pid, signum)
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
                    self.assertIn(b"interrupted", stderr)
                    self.assertNotIn(self.key.encode("utf-8"), stdout + stderr)
                    self.assertEqual(stdout, b"")
                    self.assert_clean_failure()
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=5)
        self.release.set()
        result = self.send(target="api")
        self.assert_ok(result)
        self.assert_key_absent(result)



class ConversationTests(IsolatedTest):
    def test_new_session_prompt_exact_text(self):
        body = "Please inspect the lock.\n"
        result = self.send(body)
        self.assert_ok(result)
        self.assertEqual(self.calls()[0]["stdin"], (
            "[baton #topic] request from claude\n"
            "You are being consulted through baton by claude. A human reads and relays this\n"
            "exchange; your reply goes verbatim to claude and the human.\n"
            "Working directory: {}\n\n"
            "Below is this tag's log, oldest first, verbatim. [number] sender → receiver.\n"
            "Rules: do not use baton to contact anyone else. Do not change files. Read, "
            "investigate, and reply with your opinion and evidence.\n"
            "Reply to the last entry [1].\n\n"
            "--- [1] claude → codex ---\n{}\n\n"
        ).format(self.work, body))
        self.assertEqual(result.stdout, (
            "== #topic reply from codex [2] (session {}) ==\nA canned reply.\n"
        ).format(self.session))

    def test_continuation_only_sends_entries_after_seen(self):
        self.assert_ok(self.send("Original question."))
        self.assert_ok(self.send("Follow-up question."))
        prompt = self.calls()[1]["stdin"]
        self.assertTrue(prompt.startswith(
            "baton, continued (#topic). New entries since last time, oldest first, verbatim.\n"
        ))
        self.assertIn("Reply to the last entry [3].", prompt)
        self.assertIn("--- [3] claude → codex ---\nFollow-up question.\n\n", prompt)
        self.assertNotIn("Original question.", prompt)
        self.assertNotIn("A canned reply.", prompt)
        self.assertEqual(self.value("seen/codex"), "3")
        self.assertEqual(self.value("read/claude"), "4")
        self.assertFalse((self.state / "topic" / "read" / "codex").exists())

    def test_seen_read_and_new_since_last_looked_in_both_directions(self):
        self.assert_ok(self.send("First question.", env={"BATON_FAKE_REPLY": "First answer.\n"}))
        second = self.send(
            "Second question.", sender="codex", target="claude",
            env={"BATON_FAKE_REPLY": "Second answer.\n"},
        )
        self.assert_ok(second)
        self.assertTrue(second.stdout.startswith("== #topic new since you last looked ==\n"))
        unread_second = second.stdout.split("== #topic reply from claude", 1)[0]
        self.assertIn("--- [1] claude → codex ---\nFirst question.", unread_second)
        self.assertIn("--- [2] codex → claude ---\nFirst answer.", unread_second)
        self.assertNotIn("--- [3]", unread_second)
        self.assertEqual(self.value("seen/codex"), "1")
        self.assertEqual(self.value("seen/claude"), "3")
        self.assertEqual(self.value("read/claude"), "2")
        self.assertEqual(self.value("read/codex"), "4")
        third = self.send("Third question.")
        self.assert_ok(third)
        unread_third = third.stdout.split("== #topic reply from codex", 1)[0]
        self.assertIn("--- [3] codex → claude ---\nSecond question.", unread_third)
        self.assertIn("--- [4] claude → codex ---\nSecond answer.", unread_third)
        self.assertNotIn("--- [5]", unread_third)
        prompt = self.calls()[2]["stdin"]
        for number in (3, 4, 5):
            self.assertIn("--- [{}]".format(number), prompt)
        self.assertNotIn("--- [1]", prompt)
        self.assertNotIn("--- [2]", prompt)
        self.assertEqual(self.value("seen/codex"), "5")
        self.assertEqual(self.value("read/claude"), "6")
        fourth = self.send("Fourth question.")
        self.assert_ok(fourth)
        self.assertNotIn("new since you last looked", fourth.stdout)

    def test_unread_includes_own_seats_headless_reply(self):
        reply = "A reply from this seat while headless.\n"
        self.assert_ok(self.send(sender="codex", target="claude", env={"BATON_FAKE_REPLY": reply}))
        result = self.send()
        self.assert_ok(result)
        unread = result.stdout.split("== #topic reply from codex", 1)[0]
        self.assertIn("--- [1] codex → claude", unread)
        self.assertIn("--- [2] claude → codex ---\n" + reply, unread)
        self.assertNotIn("--- [3]", unread)
        self.assertNotIn("--- [4]", unread)
        self.assertEqual(self.value("read/claude"), "4")

    def test_body_note_and_reply_are_preserved_verbatim(self):
        body = "\n  café 日本語\r\n'quotes' $(ignored) `ignored`\n\n"
        note = "Keep this exact spacing.  "
        reply = "\n  An answer.\r\n\n"
        result = self.send(body, extra=("--note", note), env={"BATON_FAKE_REPLY": reply})
        self.assert_ok(result)
        expected = body + "\n\n[note] " + note
        self.assertEqual(self.entries()[0].read_bytes(), expected.encode("utf-8"))
        self.assertEqual(self.entries()[1].read_bytes(), reply.encode("utf-8"))
        self.assertIn(expected, self.calls()[0]["stdin"])
        self.assertTrue(result.stdout.endswith(reply))
        self.assertIn(expected, self.cli("log", "topic").stdout)

    def test_send_and_log_use_utf8_under_non_utf8_locale(self):
        env = {
            "LC_ALL": "en_US.ISO8859-1",
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONIOENCODING": "iso8859-1",
        }
        body = "質問 → 確認。\n"
        self.assert_ok(self.send(body, env=env))
        result = self.send(sender="codex", target="claude", env=env)
        self.assert_ok(result)
        self.assertIn("--- [1] claude → codex ---\n" + body, result.stdout)
        log = self.cli("log", "topic", env=env)
        self.assert_ok(log)
        self.assertIn("--- [1] claude → codex ---\n" + body, log.stdout)
        self.assertIn("--- [4] claude → codex ---\nA canned reply.", log.stdout)
        self.write_config({"seats": {"codex": {"adapter": "未対応"}}})
        self.assert_failed(self.send(env=env), "Adapter '未対応' is not implemented yet.")

    def test_note_only_and_required_content(self):
        result = self.cli("send", "--from", "claude", "--to", "codex", "--tag", "topic", "--note", "A note.")
        self.assert_ok(result)
        self.assertEqual(self.entries()[0].read_bytes(), b"[note] A note.")
        for extra, body, expected in (
            ((), None, "At least one"),
            (("--body", "-"), "", "content is empty"),
            (("--body", "-"), " \n\t", "content is empty"),
            (("--body", "a-file"), None, "invalid choice"),
        ):
            with self.subTest(extra=extra, body=body):
                result = self.cli(
                    "send", "--from", "claude", "--to", "codex", "--tag", "empty", *extra, body=body,
                )
                self.assert_failed(result, expected)
                self.assertFalse((self.state / "empty").exists())

    def test_default_target_is_last_to_per_sender_and_tag(self):
        self.assert_ok(self.send())
        self.assert_ok(self.send(target=None))
        self.assertEqual(self.calls()[1]["agent"], "codex")
        self.assertEqual(self.value("last_to/claude"), "codex")
        self.assert_failed(self.send(sender="codex", target=None), "No previous --to")
        self.assert_failed(self.send(target=None, tag="another"), "No previous --to")
        self.assert_ok(self.send(sender="codex", target="claude"))
        self.assert_ok(self.send(sender="codex", target=None))
        self.assertEqual(self.calls()[-1]["agent"], "claude")
        self.assertEqual(self.value("last_to/codex"), "claude")

    def test_missing_default_target_lists_seats_without_creating_state(self):
        self.write_config({"seats": {"reviewer": {"adapter": "codex"}}})
        result = self.send(target=None)
        self.assert_failed(result, "No previous --to")
        for name in ("claude", "codex", "reviewer"):
            self.assertIn(name, result.stderr)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls(), [])

    def test_invalid_target_lists_are_rejected(self):
        self.write_config({"seats": {"reviewer": {"adapter": "codex"}}})
        self.assert_failed(self.send(target="claude"), "--to must not include the --from seat")
        self.assert_failed(self.send(target="codex,claude"), "--to must not include the --from seat")
        self.assert_failed(self.send(target="codex,codex"), "Duplicate seats")
        self.assert_failed(self.send(target="codex", extra=("--to", "codex")), "Duplicate seats")
        self.assert_failed(self.send(target="codex,,reviewer"), "comma-separated list")
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.state.exists())

    def test_unknown_sender_and_target(self):
        self.assert_failed(self.send(sender="unknown"), "Unknown seat 'unknown'")
        self.assert_failed(self.send(target="unknown"), "Unknown seat 'unknown'")
        self.assertFalse(self.state.exists())

    def test_tag_validation_in_every_command_and_leading_hash(self):
        self.assert_ok(self.send(tag="#valid._-TAG"))
        self.assertTrue((self.state / "valid._-TAG").is_dir())
        self.assertFalse((self.state / "#valid._-TAG").exists())
        self.assert_ok(self.cli("log", "#valid._-TAG"))
        self.assert_ok(self.cli("reset", "#valid._-TAG", "codex"))
        self.assert_ok(self.send(tag="a" * 64))
        for tag in ("", "#", ".hidden", "..", "../escape", "a/b", "a b", "a\nb", "日本語", "##tag", "a" * 65):
            with self.subTest(tag=tag):
                self.assert_failed(self.send(tag=tag), "Invalid tag")
                self.assert_failed(self.cli("log", tag), "Invalid tag")
                self.assert_failed(self.cli("reset", tag), "Invalid tag")

    def test_cwd_is_fixed_at_first_successful_send_even_with_later_override(self):
        other = self.root / "another directory"
        other.mkdir()
        first = self.send(extra=("--cwd", str(self.work)), cwd=other)
        self.assert_ok(first)
        second = self.send(extra=("--cwd", str(other)), cwd=other)
        self.assert_ok(second)
        self.assertIn("keeps its original working directory", second.stderr)
        self.assert_ok(self.send(cwd=other))
        self.assertEqual([call["cwd"] for call in self.calls()], [str(self.work)] * 3)
        self.assertEqual(self.value("cwd"), str(self.work))

    def test_failed_first_send_does_not_fix_cwd(self):
        self.write_config({"seats": {"codex": {"transport": "exec"}}})
        other = self.root / "retry directory"
        other.mkdir()
        result = self.send(extra=("--cwd", str(self.work)), env={"BATON_FAKE_EXIT": "7"})
        self.assert_failed(result, "exited with status 7")
        self.assert_clean_failure()
        self.assert_ok(self.send(cwd=other))
        self.assertEqual(self.calls()[-1]["cwd"], str(other))
        self.assertEqual(self.value("cwd"), str(other))
        self.assertIn("Working directory: " + str(other), self.calls()[-1]["stdin"])

    def test_invalid_cwd_releases_lock_without_pending_entry(self):
        result = self.send(extra=("--cwd", str(self.root / "missing")))
        self.assert_failed(result, "Working directory does not exist")
        self.assert_clean_failure()
        self.assertEqual(self.calls(), [])

    def test_entry_numbers_keep_numeric_order_after_four_digits(self):
        folder = self.state / "topic" / "msgs"
        folder.mkdir(parents=True)
        (folder / "9999-codex-claude.md").write_text("An older message.", encoding="utf-8")
        result = self.send()
        self.assert_ok(result)
        self.assertTrue((folder / "10000-claude-codex.md").exists())
        self.assertTrue((folder / "10001-codex-claude.md").exists())
        result = self.cli("log", "topic")
        self.assert_ok(result)
        self.assertLess(result.stdout.index("--- [9999]"), result.stdout.index("--- [10000]"))
        self.assertEqual(self.value("read/claude"), "10001")


class FanOutTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.seats = {
            "a": {"adapter": "codex", "transport": "exec", "env": {"BATON_FAKE_REPLY": "Answer from a.\n"}},
            "b": {"adapter": "claude", "env": {"BATON_FAKE_REPLY": "Answer from b.\n"}},
        }
        self.write_config({"seats": self.seats})

    def test_app_server_fallback_uses_round_snapshot_and_normal_cursors(self):
        self.seats["a"]["transport"] = "app-server"
        self.write_config({"seats": self.seats})
        self.assert_ok(self.send(target="a,b"))
        new_session = str(uuid.uuid4())
        self.seats["a"]["env"].update(
            BATON_FAKE_CODEX_MODE="active_writer", BATON_FAKE_NEW_SESSION=new_session,
        )
        self.write_config({"seats": self.seats})
        result = self.send("Next round.", target=None)
        self.assert_ok(result)
        calls = {call["agent"]: call for call in self.calls()[-2:]}
        self.assertEqual(calls["codex"]["argv"], ["app-server"])
        self.assertTrue(calls["codex"]["stdin"].startswith("[baton #topic]"))
        for number in range(1, 5):
            self.assertIn("--- [{}]".format(number), calls["codex"]["stdin"])
        for call in calls.values():
            self.assertNotIn("--- [5]", call["stdin"])
            self.assertNotIn("--- [6]", call["stdin"])
        self.assertIn("--- [2]", calls["claude"]["stdin"])
        self.assertNotIn("--- [3]", calls["claude"]["stdin"])
        self.assertEqual(self.value("sessions/a"), new_session)
        self.assertEqual(self.value("seen/a"), "4")
        self.assertEqual(self.value("seen/b"), "4")
        self.assertEqual(self.value("read/claude"), "6")
        self.assertEqual(result.stderr, "baton: a: codex thread is open elsewhere; continued in a new thread\n")
        self.seats["a"]["env"].pop("BATON_FAKE_CODEX_MODE")
        self.write_config({"seats": self.seats})
        self.assert_ok(self.send("Third round.", target=None))
        call = next(call for call in self.calls()[-2:] if call["agent"] == "codex")
        self.assertNotIn("--- [5]", call["stdin"])
        self.assertIn("--- [6]", call["stdin"])
        self.assertIn("--- [7]", call["stdin"])

    def test_order_independent_prompts_and_default_next_round(self):
        self.seats["a"]["env"]["BATON_FAKE_DELAY"] = "0.2"
        self.write_config({"seats": self.seats})
        result = self.send(target="a,b")
        self.assert_ok(result)
        self.assertEqual([path.name for path in self.entries()], [
            "0001-claude-a+b.md", "0002-a-claude.md", "0003-b-claude.md",
        ])
        self.assertEqual([path.read_text(encoding="utf-8") for path in self.entries()], [
            "A question.\n", "Answer from a.\n", "Answer from b.\n",
        ])
        self.assertEqual(result.stdout, (
            "== #topic reply from a [2] (session {}) ==\nAnswer from a.\n"
            "== #topic reply from b [3] (session {}) ==\nAnswer from b.\n"
        ).format(self.session, self.value("sessions/b")))
        for call in self.calls():
            self.assertIn("Reply to the last entry [1].", call["stdin"])
            self.assertIn("--- [1] claude → a+b ---\nA question.\n", call["stdin"])
            self.assertNotIn("Answer from a.", call["stdin"])
            self.assertNotIn("Answer from b.", call["stdin"])
        self.assertEqual(self.value("last_to/claude"), "a,b")
        self.assertEqual(self.value("read/claude"), "3")
        for target in ("a", "b"):
            self.assertEqual(self.value("seen/" + target), "1")

        result = self.send("Next question.\n", target=None)
        self.assert_ok(result)
        for call in self.calls()[2:]:
            self.assertTrue(call["stdin"].startswith("baton, continued (#topic)."))
            own, peer = (2, 3) if call["agent"] == "codex" else (3, 2)
            self.assertNotIn("--- [{}]".format(own), call["stdin"])
            self.assertIn("--- [{}]".format(peer), call["stdin"])
            self.assertIn("Reply to the last entry [4].", call["stdin"])
            self.assertNotIn("--- [1]", call["stdin"])
        self.assertEqual([path.name for path in self.entries()[3:]], [
            "0004-claude-a+b.md", "0005-a-claude.md", "0006-b-claude.md",
        ])
        self.assertNotIn("new since you last looked", result.stdout)
        self.assertEqual(self.value("read/claude"), "6")
        self.assert_no_temporary_files()

    def test_fan_out_then_single_then_fan_out_delivers_all_unseen_entries(self):
        self.assert_ok(self.send("First question.\n", target="a,b"))
        self.assert_ok(self.send("Single question.\n", target="a"))
        self.assertEqual(self.value("seen/a"), "4")
        self.assertEqual(self.value("seen/b"), "1")
        self.assert_ok(self.send("Last question.\n", target="a,b"))
        calls = self.calls()
        prompts = [(calls[2]["stdin"], {3, 4}, 4)]
        for call in calls[3:]:
            expected = {6} if call["agent"] == "codex" else {2, 4, 5, 6}
            prompts.append((call["stdin"], expected, 6))
        for prompt, expected, last in prompts:
            with self.subTest(expected=expected):
                self.assertIn("Reply to the last entry [{}].".format(last), prompt)
                for number in range(1, last + 1):
                    self.assertEqual("--- [{}]".format(number) in prompt, number in expected)
        self.assertEqual(len(self.entries()), 8)
        self.assertEqual(self.value("read/claude"), "8")
        for target in ("a", "b"):
            self.assertEqual(self.value("seen/" + target), "6")

    def test_write_with_multiple_targets_is_rejected(self):
        for target, extra in (("a,b", ()), ("a", ("--to", "b"))):
            with self.subTest(target=target):
                self.assert_failed(self.send(target=target, extra=extra + ("--write",)),
                                   "--write requires exactly one target")
                self.assertEqual(self.calls(), [])
                self.assertFalse(self.state.exists())
        self.assert_ok(self.send(target="a,b"))
        before = [path.read_bytes() for path in self.entries()]
        self.assert_failed(self.send(target=None, extra=("--write",)),
                           "--write requires exactly one target")
        self.assertEqual([path.read_bytes() for path in self.entries()], before)
        self.assertEqual(len(self.calls()), 2)

    def test_two_one_second_targets_run_concurrently_with_repeated_to(self):
        start = time.monotonic()
        result = self.send(target="a", extra=("--to", "b"), env={"BATON_FAKE_DELAY": "1"})
        elapsed = time.monotonic() - start
        self.assert_ok(result)
        self.assertLess(elapsed, 1.8)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.value("last_to/claude"), "a,b")

    def test_mixed_api_and_cli_without_sockets(self):
        script = runpy.run_path(str(BATON))
        self.seats["api"] = {
            "adapter": "openai", "base_url": "https://example.invalid/v1",
            "model": uuid.uuid4().hex,
        }
        self.write_config({"seats": self.seats})
        calls = []

        def respond(request, timeout):
            calls.append(json.loads(request.data))
            response = io.BytesIO(json.dumps({
                "choices": [{"message": {"content": "An API reply.\n"}}],
            }).encode("utf-8"))
            response.status = 200
            return response

        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.object(script["urllib"].request, "urlopen", side_effect=respond), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            args = ["send", "--from", "claude", "--tag", "topic", "--note", "A question.",
                    "--cwd", str(self.work)]
            self.assertEqual(script["main"](args + ["--to", "api,a"]), 0, stderr.getvalue())
            self.assertEqual(script["main"](args), 0, stderr.getvalue())
        first, second = [call["messages"][0]["content"] for call in calls]
        self.assertNotIn("Answer from a.", first)
        self.assertNotIn("An API reply.", self.calls()[0]["stdin"])
        self.assertIn("--- [1]", second)
        self.assertIn("--- [3] a → claude ---\nAnswer from a.\n", second)
        self.assertIn("--- [2] api → claude ---\nAn API reply.\n", self.calls()[1]["stdin"])
        self.assertIn("You cannot read files or run commands; answer from this log.", second)
        self.assertTrue(second.startswith("[baton #topic]"))
        self.assertTrue(self.calls()[1]["stdin"].startswith("baton, continued (#topic)."))
        self.assertLess(stdout.getvalue().index("reply from api"), stdout.getvalue().index("reply from a ["))
        self.assertFalse((self.state / "topic" / "sessions" / "api").exists())
        self.assertEqual(self.value("seen/api"), "4")
        self.assertEqual(self.value("seen/a"), "4")
        self.assertEqual(self.value("read/claude"), "6")

    def test_interrupt_does_not_wait_for_blocking_api(self):
        script = runpy.run_path(str(BATON))
        self.seats["api"] = {
            "adapter": "openai", "base_url": "https://example.invalid/v1",
            "model": uuid.uuid4().hex,
        }
        self.write_config({"seats": self.seats})
        received, release, stopped = threading.Event(), threading.Event(), threading.Event()

        def respond(request, timeout):
            received.set()
            release.wait(10)
            response = io.BytesIO(b'{"choices":[{"message":{"content":"Late reply."}}]}')
            response.status = 200
            return response

        def interrupt():
            if received.wait(5):
                deadline = time.monotonic() + 5
                while not stopped.is_set() and time.monotonic() < deadline:
                    if self.calls():
                        os.kill(os.getpid(), signal.SIGTERM)
                        return
                    time.sleep(0.02)

        handlers = {signum: signal.getsignal(signum) for signum in script["INTERRUPT_SIGNALS"]}
        signal.signal(signal.SIGTERM, script["handle_termination"])
        interrupter = threading.Thread(target=interrupt)
        try:
            with mock.patch.dict(os.environ, self.environment({"BATON_FAKE_DELAY": "60"}), clear=True), \
                    mock.patch.object(script["urllib"].request, "urlopen", side_effect=respond), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                interrupter.start()
                start = time.monotonic()
                status = script["main"]([
                    "send", "--from", "claude", "--to", "api,a", "--tag", "topic",
                    "--note", "A question.", "--cwd", str(self.work),
                ])
                self.assertLess(time.monotonic() - start, 3)
                self.assertEqual(status, 1, stderr.getvalue())
                self.assertIn("interrupted", stderr.getvalue())
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(len(self.calls()), 1)
                self.assert_clean_failure()
                with self.assertRaises(ProcessLookupError):
                    os.kill(self.calls()[0]["pid"], 0)
        finally:
            stopped.set()
            release.set()
            interrupter.join(timeout=5)
            for signum, handler in handlers.items():
                signal.signal(signum, handler)

    def test_partial_failure_keeps_success_and_failed_seats_state(self):
        for failed, successful in (("a", "b"), ("b", "a")):
            with self.subTest(failed=failed):
                self.write_config({"seats": self.seats})
                self.assert_ok(self.send(target="a,b", tag=failed))
                before = [self.value(folder + "/" + failed, tag=failed)
                          for folder in ("sessions", "seen")]
                self.seats[failed]["env"].update(
                    BATON_FAKE_EXIT="7", BATON_FAKE_STDERR="Failure detail.\n",
                )
                self.write_config({"seats": self.seats})
                result = self.send(target=None, tag=failed)
                self.assert_failed(result, "== #{} {} failed: ".format(failed, failed))
                self.assertIn("exited with status 7", result.stderr)
                self.assertTrue(result.stderr.endswith("Failure detail.\n"))
                self.assertIn("reply from {} [5]".format(successful), result.stdout)
                self.assertNotIn("reply from " + failed, result.stdout)
                self.assertEqual([path.name for path in self.entries(failed)[3:]], [
                    "0004-claude-a+b.md", "0005-{}-claude.md".format(successful),
                ])
                self.assertEqual([self.value(folder + "/" + failed, tag=failed)
                                  for folder in ("sessions", "seen")], before)
                self.assertEqual(self.value("seen/" + successful, tag=failed), "4")
                self.assertEqual(self.value("read/claude", tag=failed), "5")
                self.assertEqual(self.value("last_to/claude", tag=failed), "a,b")
                self.assertFalse((self.state / failed / ".lock").exists())
                self.seats[failed]["env"].pop("BATON_FAKE_EXIT")
                self.seats[failed]["env"].pop("BATON_FAKE_STDERR")

    def test_all_fail_removes_request_and_preserves_prior_state(self):
        result = self.send(target="a,b", env={"BATON_FAKE_EXIT": "3"})
        self.assert_failed(result, "== #topic a failed: ")
        self.assertIn("== #topic b failed: ", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assert_clean_failure()
        self.assert_ok(self.send(target="a,b"))
        before = {path.relative_to(self.state): path.read_bytes()
                  for path in self.state.rglob("*") if path.is_file()}
        self.assert_failed(self.send(target=None, env={"BATON_FAKE_EXIT": "3"}), "a failed:")
        self.assertEqual({path.relative_to(self.state): path.read_bytes()
                          for path in self.state.rglob("*") if path.is_file()}, before)
        self.assertFalse((self.state / "topic" / ".lock").exists())

    def test_signal_with_app_server_detached_stdout_holder_returns_promptly(self):
        self.seats["a"].update(transport="app-server")
        self.seats["a"]["env"].update(BATON_FAKE_HELPER="detached", BATON_FAKE_DELAY="60")
        self.seats["b"]["env"]["BATON_FAKE_DELAY"] = "60"
        self.write_config({"timeout_sec": 8, "seats": self.seats})
        process = subprocess.Popen(
            [sys.executable, str(BATON), "send", "--from", "claude", "--to", "a,b",
             "--tag", "topic", "--body", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(self.work), env=self.environment(), start_new_session=True,
        )
        try:
            process.stdin.write(b"An interrupted question.\n")
            process.stdin.close()
            process.stdin = None
            deadline = time.monotonic() + 5
            while len(self.calls()) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(self.calls()), 2)
            start = time.monotonic()
            os.kill(process.pid, signal.SIGINT)
            stdout, stderr = process.communicate(timeout=3)
            self.assertLess(time.monotonic() - start, 2)
            self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
            self.assertIn(b"interrupted", stderr)
            self.assertEqual(stdout, b"")
            self.assert_clean_failure()
            for call in self.calls():
                with self.assertRaises(ProcessLookupError):
                    os.kill(call["pid"], 0)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)
            for call in self.calls():
                if "helper_pid" in call:
                    try:
                        os.kill(call["helper_pid"], signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass

    def test_signals_kill_both_children_and_discard_received_replies(self):
        self.seats["a"]["transport"] = "app-server"
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for a_delay in ("60", "0"):
                with self.subTest(signal=signum, a_delay=a_delay):
                    self.seats["a"]["env"]["BATON_FAKE_DELAY"] = a_delay
                    self.seats["b"]["env"]["BATON_FAKE_DELAY"] = "60"
                    self.write_config({"seats": self.seats})
                    count = len(self.calls())
                    process = subprocess.Popen(
                        [sys.executable, str(BATON), "send", "--from", "claude", "--to", "a,b",
                         "--tag", "topic", "--body", "-"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        cwd=str(self.work), env=self.environment(), start_new_session=True,
                    )
                    try:
                        process.stdin.write(b"An interrupted question.\n")
                        process.stdin.close()
                        process.stdin = None
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            ready = len(self.calls()) == count + 2
                            if a_delay == "0":
                                ready = ready and (self.state / "topic" / ".stderr.a.log").exists()
                            if ready or process.poll() is not None:
                                break
                            time.sleep(0.02)
                        self.assertTrue(ready)
                        self.assertEqual(len(self.entries()), 1)
                        self.assertEqual(self.value(".lock/pid"), str(process.pid))
                        os.kill(process.pid, signum)
                        stdout, stderr = process.communicate(timeout=5)
                        self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
                        self.assertIn(b"interrupted", stderr)
                        self.assertEqual(stdout, b"")
                        self.assert_clean_failure()
                        for call in self.calls()[count:]:
                            with self.assertRaises(ProcessLookupError):
                                os.kill(call["pid"], 0)
                    finally:
                        if process.poll() is None:
                            os.kill(process.pid, signal.SIGINT)
                            process.communicate(timeout=5)
                    for path in (self.state / "topic").glob(".stderr.*.log"):
                        path.unlink()

    def test_second_signal_during_cleanup_still_kills_every_child(self):
        marker = self.root / "killing"
        launcher = (
            "import os, runpy, sys, threading, time\n"
            "from pathlib import Path\n"
            "marker = Path(sys.argv[2])\n"
            "killpg = os.killpg\n"
            "def slow_kill(pid, signum):\n"
            "    if threading.current_thread() is threading.main_thread():\n"
            "        marker.touch()\n"
            "        time.sleep(0.2)\n"
            "    killpg(pid, signum)\n"
            "os.killpg = slow_kill\n"
            "sys.argv = [sys.argv[1]] + sys.argv[3:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        for first, second in ((signal.SIGINT, signal.SIGTERM),
                              (signal.SIGTERM, signal.SIGHUP),
                              (signal.SIGHUP, signal.SIGINT)):
            with self.subTest(first=first, second=second):
                marker.unlink(missing_ok=True)
                count = len(self.calls())
                process = subprocess.Popen(
                    [sys.executable, "-c", launcher, str(BATON), str(marker), "send",
                     "--from", "claude", "--to", "a,b", "--tag", "topic", "--body", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(self.work), env=self.environment({"BATON_FAKE_DELAY": "60"}),
                    start_new_session=True,
                )
                try:
                    process.stdin.write(b"An interrupted question.\n")
                    process.stdin.close()
                    process.stdin = None
                    deadline = time.monotonic() + 5
                    while len(self.calls()) < count + 2 and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(len(self.calls()), count + 2)
                    start = time.monotonic()
                    os.kill(process.pid, first)
                    while not marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(marker.exists())
                    os.kill(process.pid, second)
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertLess(time.monotonic() - start, 3)
                    self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
                    self.assertIn(b"interrupted", stderr)
                    self.assertEqual(stdout, b"")
                    self.assert_clean_failure()
                    for call in self.calls()[count:]:
                        with self.assertRaises(ProcessLookupError):
                            os.kill(call["pid"], 0)
                finally:
                    for call in self.calls()[count:]:
                        try:
                            os.killpg(call["pid"], signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)

    def test_interrupt_after_first_reply_commit_finishes_remaining_commit(self):
        for targets in ("a", "a,b"):
            for hook in ("write", "exists"):
                with self.subTest(targets=targets, hook=hook):
                    script = runpy.run_path(str(BATON))
                    atomic_write, exists = script["atomic_write"], Path.exists
                    tag = targets.replace(",", "_") + "_" + hook
                    interrupted = False

                    def interrupt_after_reply(path, data):
                        atomic_write(path, data)
                        if hook == "write" and path.name == "0002-a-claude.md":
                            raise KeyboardInterrupt

                    def interrupt_before_bookkeeping(path):
                        nonlocal interrupted
                        if hook == "exists" and path.name == "0002-a-claude.md" \
                                and exists(path) and not interrupted:
                            interrupted = True
                            raise KeyboardInterrupt
                        return exists(path)

                    with mock.patch.dict(os.environ, self.environment(), clear=True), \
                            mock.patch.dict(script["send"].__globals__, {"atomic_write": interrupt_after_reply}), \
                            mock.patch.object(Path, "exists", interrupt_before_bookkeeping), \
                            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                        status = script["main"]([
                            "send", "--from", "claude", "--to", targets, "--tag", tag,
                            "--note", "A question.", "--cwd", str(self.work),
                        ])
                    self.assertEqual(status, 1)
                    self.assertIn("interrupted", stderr.getvalue())
                    self.assertEqual(len(self.entries(tag)), 1 + len(targets.split(",")))
                    self.assertEqual(self.entries(tag)[0].name, "0001-claude-{}.md".format(targets.replace(",", "+")))
                    self.assertEqual(self.value("read/claude", tag), str(len(self.entries(tag))))
                    self.assertEqual(self.value("last_to/claude", tag), targets)
                    self.assertEqual(self.value("cwd", tag), str(self.work))
                    for number, target in enumerate(targets.split(","), 2):
                        self.assertIn("reply from {} [{}]".format(target, number), stdout.getvalue())
                        self.assertTrue(self.value("sessions/" + target, tag))
                        self.assertEqual(self.value("seen/" + target, tag), "1")
                    self.assertFalse((self.state / tag / ".lock").exists())

    def test_signal_after_reply_is_deferred_until_cursors_finish(self):
        script = runpy.run_path(str(BATON))
        atomic_write = script["atomic_write"]
        signals = script["INTERRUPT_SIGNALS"]
        handlers = {signum: signal.getsignal(signum) for signum in signals}
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        checked = []

        def interrupt_after_reply(path, data):
            atomic_write(path, data)
            if path.name == "0002-a-claude.md":
                os.kill(os.getpid(), signal.SIGTERM)
            elif path.name != "cwd" and path.parent.name not in ("sessions", "seen", "last_to", "read"):
                return
            self.assertTrue(set(signals) <= signal.pthread_sigmask(signal.SIG_BLOCK, []))
            self.assertIn(signal.SIGTERM, signal.sigpending())
            checked.append(path.relative_to(self.state / "topic").as_posix())

        try:
            for signum in signals:
                signal.signal(signum, script["handle_termination"])
            with mock.patch.dict(os.environ, self.environment(), clear=True), \
                    mock.patch.dict(script["send"].__globals__, {"atomic_write": interrupt_after_reply}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                status = script["main"]([
                    "send", "--from", "claude", "--to", "a,b", "--tag", "topic",
                    "--note", "A question.", "--cwd", str(self.work),
                ])
            self.assertEqual(status, 1, stderr.getvalue())
            self.assertIn("interrupted", stderr.getvalue())
            self.assertIn("reply from b [3]", stdout.getvalue())
            self.assertEqual(checked[-1], "read/claude")
            self.assertEqual(self.value("read/claude"), "3")
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), previous_mask)
            self.assertFalse((self.state / "topic" / ".lock").exists())
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)

    def test_reply_write_failures_try_remaining_targets_and_report_first_error(self):
        for failures in (("a",), ("a", "b")):
            with self.subTest(failures=failures):
                script = runpy.run_path(str(BATON))
                atomic_write = script["atomic_write"]
                tag = "_".join(failures)
                attempted = []

                def fail_reply(path, data):
                    if path.parent.name == "msgs" and path.name.endswith(("-a-claude.md", "-b-claude.md")):
                        target = path.name.split("-")[1]
                        attempted.append(target)
                        if target in failures:
                            raise OSError("Fake write failure for " + target)
                    atomic_write(path, data)

                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.dict(script["send"].__globals__, {"atomic_write": fail_reply}), \
                        mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                        mock.patch.object(stdout, "close"), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    status = script["main"]([
                        "send", "--from", "claude", "--to", "a,b", "--tag", tag,
                        "--note", "A question.", "--cwd", str(self.work),
                    ])
                self.assertEqual(status, 1)
                self.assertEqual(attempted, ["a", "b"])
                self.assertIn("Fake write failure for a", stderr.getvalue())
                self.assertNotIn("Fake write failure for b", stderr.getvalue())
                if len(failures) == 2:
                    self.assert_clean_failure(tag)
                else:
                    self.assertEqual([path.name for path in self.entries(tag)], [
                        "0001-claude-a+b.md", "0002-b-claude.md",
                    ])
                    self.assertIn("reply from b [2]", stdout.getvalue())
                    self.assertNotIn("reply from a", stdout.getvalue())
                    self.assertEqual(self.value("read/claude", tag), "2")
                    self.assertEqual(self.value("seen/b", tag), "1")
                    self.assertTrue(self.value("sessions/b", tag))
                    self.assertEqual(self.value("last_to/claude", tag), "a,b")
                    self.assertEqual(self.value("cwd", tag), str(self.work))
                    self.assertFalse((self.state / tag / "seen" / "a").exists())
                    self.assertFalse((self.state / tag / ".lock").exists())


class GuardTests(IsolatedTest):
    def test_recursion_guard_rejects_any_set_value(self):
        for value in ("1", "0", ""):
            with self.subTest(value=value):
                self.assert_failed(self.send(env={"BATON_ACTIVE": value}), "Recursion guard")
        self.assert_ok(self.cli("seats", env={"BATON_ACTIVE": "1"}))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls(), [])

    def test_secret_patterns_block_without_echoing_or_writing_values(self):
        fake = "FAKE" * 12
        fixtures = [
            ("sk" + "-" + fake, "API token"),
            ("github" + "_pat_" + fake, "GitHub token"),
            ("gl" + "pat-" + fake, "GitLab token"),
            ("AK" + "IA" + "FAKE" * 4, "AWS access key"),
            ("AS" + "IA" + "FAKE" * 4, "AWS access key"),
            ("AI" + "za" + fake, "Google API key"),
            ("-----BEGIN " + "PRIVATE KEY-----", "private key"),
            ("-----BEGIN " + "RSA PRIVATE KEY-----", "private key"),
            ("-----BEGIN " + "PGP PRIVATE KEY BLOCK-----", "private key"),
            ("Authorization: " + "Bearer " + fake, "Authorization bearer token"),
            ("https://" + "fake_user:" + fake + "@example.invalid", "URL credentials"),
        ]
        fixtures += [("gh" + kind + "_" + fake, "GitHub token") for kind in "posur"]
        fixtures += [("xox" + kind + "-" + fake, "Slack token") for kind in "abpr"]
        for value, label in fixtures:
            with self.subTest(label=label, prefix=value[:5]):
                result = self.send(value)
                self.assert_failed(result, "Secret guard matched " + label)
                self.assertNotIn(value, result.stderr + result.stdout)
                self.assertNotIn(fake, result.stderr + result.stdout)
                self.assertFalse(self.state.exists())
        self.assertEqual(self.calls(), [])

    def test_secret_guard_scans_notes_as_well_as_body(self):
        value = "FAKE" * 12
        result = self.send("An ordinary question.", extra=("--note", "sk" + "-" + value))
        self.assert_failed(result, "API token")
        self.assertNotIn(value, result.stderr)
        self.assertFalse(self.state.exists())

    def test_secret_guard_allows_plain_prose_assignments_and_placeholders(self):
        for body in (
            "Please inspect token validation and secret handling.",
            "password = short; key = tiny", "The documented prefixes are sk-, ghp_, and xoxb-.",
            "Use $API_KEY from the environment.",
            "num_tokens = count_tokens(messages)",
            "api_key = " + "FAKE" * 12,
            '"access_token": "' + "FAKE" * 12 + '"',
            "Secret='" + "FAKE" * 12 + "'",
            "PASSWORD = " + "FAKE" * 12,
        ):
            with self.subTest(body=body):
                self.assert_ok(self.send(body))

    def test_force_bypasses_guard_and_history_is_not_rescanned(self):
        fake_secret = "sk" + "-" + "FAKE" * 12
        self.assert_ok(self.send(fake_secret, extra=("--force",)))
        self.assertEqual(self.entries()[0].read_bytes().decode("utf-8"), fake_secret)
        self.assertIn(fake_secret, self.calls()[0]["stdin"])
        self.assert_ok(self.send("A safe continuation."))
        self.assert_ok(self.cli("reset", "topic", "codex"))
        self.assert_ok(self.send("A safe new session."))
        self.assertIn(fake_secret, self.calls()[-1]["stdin"])

    def test_agent_replies_with_code_and_token_prefixes_can_be_resent_in_fresh_session(self):
        reply = "num_tokens = count_tokens(messages)\n" + "gh" + "s_" + "FAKE" * 12
        self.assert_ok(self.send(env={"BATON_FAKE_REPLY": reply}))
        self.assert_ok(self.cli("reset", "topic", "codex"))
        self.assert_ok(self.send("Continue from the log."))
        self.assertTrue(self.calls()[-1]["stdin"].startswith("[baton #topic]"))
        self.assertIn(reply, self.calls()[-1]["stdin"])

    def test_key_env_is_not_expanded_printed_or_stored(self):
        fake_key = "FAKE-" + uuid.uuid4().hex
        self.write_config({"seats": {"codex": {"key_env": "BATON_TEST_API_KEY"}}})
        env = {"BATON_TEST_API_KEY": fake_key}
        result = self.cli("seats", env=env)
        self.assert_ok(result)
        self.assertIn("BATON_TEST_API_KEY", result.stdout)
        self.assertNotIn(fake_key, result.stdout + result.stderr)
        result = self.send(env=env)
        self.assert_ok(result)
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(fake_key.encode("utf-8"), path.read_bytes())
        self.assertNotIn(fake_key, self.config.read_text(encoding="utf-8"))


class FailureTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.write_config({"seats": {"codex": {"transport": "exec"}}})

    def test_failure_removes_pending_entry_releases_lock_and_allows_retry(self):
        for sender, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(target=target):
                tag = target
                result = self.send(sender=sender, target=target, tag=tag, env={"BATON_FAKE_EXIT": "7"})
                self.assert_failed(result, "exited with status 7")
                self.assert_clean_failure(tag)
                self.assert_ok(self.send(sender=sender, target=target, tag=tag))
                self.assertEqual([p.name[:4] for p in self.entries(tag)], ["0001", "0002"])

    def test_failed_continuation_preserves_existing_state_and_numbering(self):
        self.assert_ok(self.send())
        before = {path.relative_to(self.state): path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        result = self.send("Failed question.", target=None, env={"BATON_FAKE_EXIT": "3"})
        self.assert_failed(result, "exited with status 3")
        after = {path.relative_to(self.state): path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.state / "topic" / ".lock").exists())
        self.assert_ok(self.send("Retry.", target=None))
        self.assertEqual([p.name[:4] for p in self.entries()], ["0001", "0002", "0003", "0004"])

    def test_stderr_is_retained_but_only_failure_tail_is_shown(self):
        errors = "".join("diagnostic-{:02d}\n".format(number) for number in range(30))
        for sender, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(target=target):
                result = self.send(sender=sender, target=target, tag=target, env={"BATON_FAKE_STDERR": errors})
                self.assert_ok(result)
                self.assertEqual(result.stderr, "")
                result = self.send(sender=sender, target=target, tag=target, env={
                    "BATON_FAKE_STDERR": errors, "BATON_FAKE_EXIT": "4",
                })
                self.assert_failed(result, "exited with status 4")
                self.assertTrue(result.stderr.startswith("".join(errors.splitlines(True)[-20:])))
                self.assertNotIn("diagnostic-09", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual((self.state / target / (".stderr." + target + ".log")).read_text(), errors)

    def test_empty_and_whitespace_replies_are_failures(self):
        for sender, target in (("claude", "codex"), ("codex", "claude")):
            for reply in ("", " \n\t"):
                with self.subTest(target=target, reply=reply):
                    result = self.send(sender=sender, target=target, env={"BATON_FAKE_REPLY": reply})
                    self.assert_failed(result, "empty reply")
                    self.assert_clean_failure()

    def test_codex_missing_session_or_reply_file_is_a_failure(self):
        for variable, expected in (
            ("BATON_FAKE_NO_SESSION", "missing or invalid session id"),
            ("BATON_FAKE_NO_OUTPUT", "no UTF-8 reply file"),
        ):
            with self.subTest(variable=variable):
                result = self.send(env={variable: "1", "BATON_FAKE_STDERR": "failure detail\n"})
                self.assert_failed(result, expected)
                self.assertIn("failure detail", result.stderr)
                self.assert_clean_failure()
                self.assertEqual(list((self.state / "topic").glob(".codex-*")), [])

    def test_codex_invalid_session_ids_are_rejected(self):
        for session in ("", "  ", "first\nsecond", "first\rsecond"):
            with self.subTest(session=session):
                result = self.send(env={"BATON_FAKE_SESSION": session})
                self.assert_failed(result, "missing or invalid session id")
                self.assert_clean_failure()

    def test_missing_executable_cleans_up(self):
        empty_path = self.root / "empty-bin"
        empty_path.mkdir()
        self.assert_failed(self.send(env={"PATH": str(empty_path)}), "could not run")
        self.assert_clean_failure()

    def test_timeout_comes_from_config_and_cleans_up_all_adapters(self):
        self.write_config({"timeout_sec": 0.3, "seats": {
            "codex": {"transport": "exec"}, "opencode": {"adapter": "opencode"},
        }})
        for sender, target in (("claude", "codex"), ("codex", "claude"), ("claude", "opencode")):
            with self.subTest(target=target):
                start = time.monotonic()
                result = self.send(sender=sender, target=target, env={
                    "BATON_FAKE_DELAY": "60", "BATON_FAKE_STDERR": "waiting diagnostic\n",
                })
                self.assert_failed(result, "timed out after 0.3 seconds")
                self.assertIn("waiting diagnostic", result.stderr)
                self.assertLess(time.monotonic() - start, 5)
                self.assert_clean_failure()
                with self.assertRaises(ProcessLookupError):
                    os.kill(self.calls()[-1]["pid"], 0)

    def test_detached_grandchild_holding_output_does_not_delay_reply(self):
        self.write_config({"timeout_sec": 6, "seats": {"codex": {"transport": "exec"}}})
        for sender, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(target=target):
                count = len(self.calls())
                start = time.monotonic()
                try:
                    result = self.send(sender=sender, target=target, env={"BATON_FAKE_HELPER": "detached"})
                    self.assert_ok(result)
                    self.assertLess(time.monotonic() - start, 3)
                    self.assertIn("A canned reply.", result.stdout)
                    self.assertEqual(len(self.entries()), (count + 1) * 2)
                    os.kill(self.calls()[-1]["helper_pid"], 0)
                    self.assert_no_temporary_files()
                finally:
                    for call in self.calls()[count:]:
                        try:
                            os.kill(call["helper_pid"], signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass

    def test_killpg_missing_or_inaccessible_group_after_exit_is_ignored(self):
        script = runpy.run_path(str(BATON))
        directory = self.state / "topic"
        directory.mkdir(parents=True)
        req = script["Request"](
            prompt="A question.", fresh_prompt="A question.", session_id=None, cwd=self.work, write=False,
            model=None, effort=None, options={}, timeout=5,
            stderr_path=directory / ".stderr.claude.log",
        )
        for error in (ProcessLookupError, PermissionError):
            with self.subTest(error=error.__name__):
                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.object(script["os"], "killpg", side_effect=error) as killpg:
                    reply = script["ClaudeAdapter"]().run(req)
                self.assertEqual(reply.text, "A canned reply.\n")
                killpg.assert_called_once_with(self.calls()[-1]["pid"], signal.SIGKILL)
                self.assert_no_temporary_files()

    def test_child_kill_loop_continues_after_error(self):
        script = runpy.run_path(str(BATON))
        children = script["ChildProcesses"]()
        children.processes.update((object(), object()))
        with mock.patch.dict(script["run_targets"].__globals__, {
            "kill_group": mock.Mock(side_effect=[OSError("Fake kill failure"), None]),
        }):
            children.stop()
            self.assertEqual(script["run_targets"].__globals__["kill_group"].call_count, 2)
        self.assertTrue(children.stopped)

    def test_child_removed_under_lock_before_reaping(self):
        script = runpy.run_path(str(BATON))
        children = script["ChildProcesses"]()
        process = mock.Mock()
        children.processes.add(process)
        polls = []

        def poll():
            self.assertTrue(children.lock.locked())
            self.assertNotIn(process, children.processes)
            polls.append(None)
            return None if len(polls) == 1 else 0

        process.poll.side_effect = poll
        children.wait(process, 1)
        self.assertEqual(len(polls), 2)
        self.assertNotIn(process, children.processes)

    def test_ctrl_c_cleans_pending_lock_and_child_for_both_adapters(self):
        self.check_signal_cleanup(signal.SIGINT)

    def test_sigterm_cleans_pending_lock_and_child_for_both_adapters(self):
        self.check_signal_cleanup(signal.SIGTERM)

    def test_sighup_cleans_pending_lock_and_child_for_both_adapters(self):
        self.check_signal_cleanup(signal.SIGHUP)

    def test_inherited_ignored_termination_signals_stay_ignored(self):
        launcher = (
            "import os, signal, sys\n"
            "signal.signal(int(sys.argv[1]), signal.SIG_IGN)\n"
            "os.execv(sys.executable, [sys.executable] + sys.argv[2:])\n"
        )
        for signum in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=signum):
                tag = "ignored_" + signum.name
                count = len(self.calls())
                process = subprocess.Popen(
                    [sys.executable, "-c", launcher, str(int(signum)), str(BATON), "send",
                     "--from", "claude", "--to", "codex", "--tag", tag, "--body", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(self.work), env=self.environment({"BATON_FAKE_DELAY": "0.5"}),
                    start_new_session=True,
                )
                try:
                    process.stdin.write(b"A question.\n")
                    process.stdin.close()
                    process.stdin = None
                    deadline = time.monotonic() + 5
                    while len(self.calls()) == count and time.monotonic() < deadline:
                        if process.poll() is not None:
                            break
                        time.sleep(0.02)
                    self.assertEqual(len(self.calls()), count + 1)
                    os.kill(process.pid, signum)
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 0, stderr.decode("utf-8"))
                    self.assertIn(b"A canned reply.", stdout)
                    self.assertEqual(len(self.entries(tag)), 2)
                    self.assertFalse((self.state / tag / ".lock").exists())
                finally:
                    if process.poll() is None:
                        os.kill(process.pid, signal.SIGINT)
                        process.communicate(timeout=5)

    def check_signal_cleanup(self, interrupt_signal):
        for sender, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(target=target):
                count = len(self.calls())
                process = subprocess.Popen(
                    [sys.executable, str(BATON), "send", "--from", sender, "--to", target,
                     "--tag", "topic", "--body", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(self.work), env=self.environment({"BATON_FAKE_DELAY": "60"}),
                    start_new_session=True,
                )
                try:
                    process.stdin.write(b"An interrupted question.\n")
                    process.stdin.close()
                    process.stdin = None
                    deadline = time.monotonic() + 5
                    while len(self.calls()) == count and time.monotonic() < deadline:
                        if process.poll() is not None:
                            break
                        time.sleep(0.02)
                    self.assertEqual(len(self.calls()), count + 1)
                    self.assertTrue((self.state / "topic" / ".lock").is_dir())
                    self.assertEqual(self.value(".lock/pid"), str(process.pid))
                    self.assertEqual(len(self.entries()), 1)
                    os.kill(process.pid, interrupt_signal)
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
                    self.assertIn(b"interrupted", stderr)
                    self.assertEqual(stdout, b"")
                    self.assert_clean_failure()
                    with self.assertRaises(ProcessLookupError):
                        os.kill(self.calls()[-1]["pid"], 0)
                finally:
                    if process.poll() is None:
                        os.kill(process.pid, signal.SIGINT)
                        process.communicate(timeout=5)

    def test_metadata_write_failure_keeps_both_entries_and_finishes_commit(self):
        blocker = self.state / "topic" / "last_to" / "claude"
        blocker.mkdir(parents=True)
        result = self.send()
        self.assert_failed(result, "Is a directory")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual([path.name for path in self.entries()], [
            "0001-claude-codex.md", "0002-codex-claude.md",
        ])
        self.assertEqual(self.entries()[0].read_text(encoding="utf-8"), "A question.\n")
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), "A canned reply.\n")
        self.assertFalse((self.state / "topic" / ".lock").exists())
        self.assertEqual(self.value("sessions/codex"), self.session)
        self.assertEqual(self.value("seen/codex"), "1")
        self.assertEqual(self.value("read/claude"), "2")
        self.assertEqual(self.value("cwd"), str(self.work))
        self.assertEqual(result.stdout, (
            "== #topic reply from codex [2] (session {}) ==\nA canned reply.\n"
        ).format(self.session))
        self.assert_no_temporary_files()
        self.assertEqual(list(blocker.parent.glob(".claude.*")), [])
        blocker.rmdir()
        self.assert_ok(self.send())

    def test_metadata_failure_shows_every_entry_marked_read(self):
        self.assert_ok(self.send("An unread question.\n", sender="codex", target="claude",
                                 env={"BATON_FAKE_REPLY": "An unread answer.\n"}))
        blocker = self.state / "topic" / "seen" / "codex"
        blocker.mkdir(parents=True)
        result = self.send(env={"BATON_FAKE_REPLY": "A committed answer.\n"})
        self.assert_failed(result, "Is a directory")
        self.assertEqual([path.name[:4] for path in self.entries()], ["0001", "0002", "0003", "0004"])
        self.assertEqual(self.value("read/claude"), "4")
        self.assertEqual(self.value("sessions/codex"), self.session)
        self.assertEqual(self.value("last_to/claude"), "codex")
        self.assertIn("--- [1] codex → claude ---\nAn unread question.\n", result.stdout)
        self.assertIn("--- [2] claude → codex ---\nAn unread answer.\n", result.stdout)
        self.assertIn("== #topic reply from codex [4]", result.stdout)
        self.assertTrue(result.stdout.endswith("A committed answer.\n"))
        self.assertNotIn("--- [3]", result.stdout)
        self.assertFalse((self.state / "topic" / ".lock").exists())

    def test_interrupt_after_reply_commit_finishes_metadata_in_design_order(self):
        script = runpy.run_path(str(BATON))
        atomic_write = script["atomic_write"]
        writes = []

        def interrupt_after_reply(path, data):
            atomic_write(path, data)
            writes.append(path.relative_to(self.state / "topic").as_posix())
            if path.name == "0002-codex-claude.md":
                raise KeyboardInterrupt

        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.dict(script["send"].__globals__, {"atomic_write": interrupt_after_reply}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            status = script["main"]([
                "send", "--from", "claude", "--to", "codex", "--tag", "topic",
                "--note", "A question.", "--cwd", str(self.work),
            ])
        self.assertEqual(status, 1)
        self.assertIn("interrupted", stderr.getvalue())
        self.assertTrue(stdout.getvalue().endswith("A canned reply.\n"))
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(writes[-5:], [
            "sessions/codex", "cwd", "seen/codex", "last_to/claude", "read/claude",
        ])
        self.assertEqual(self.value("read/claude"), "2")
        self.assertFalse((self.state / "topic" / ".lock").exists())

    def test_broken_output_pipe_returns_one_and_keeps_committed_reply_and_cursors(self):
        with subprocess.Popen(
            [sys.executable, str(BATON), "send", "--from", "claude", "--to", "codex",
             "--tag", "topic", "--body", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(self.work), env=self.environment(),
        ) as process:
            process.stdout.close()
            process.stdout = None
            _, stderr = process.communicate(b"A question.\n", timeout=10)
            self.assertEqual(process.returncode, 1, stderr.decode("utf-8"))
            self.assertIn(b"output pipe closed", stderr)
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.entries()[1].read_text(encoding="utf-8"), "A canned reply.\n")
        self.assertEqual(self.value("sessions/codex"), self.session)
        self.assertEqual(self.value("seen/codex"), "1")
        self.assertEqual(self.value("read/claude"), "2")
        self.assertEqual(self.value("last_to/claude"), "codex")
        self.assertEqual(self.value("cwd"), str(self.work))
        self.assertFalse((self.state / "topic" / ".lock").exists())
        log = self.cli("log", "topic")
        self.assert_ok(log)
        self.assertIn("--- [2] codex → claude ---\nA canned reply.", log.stdout)
        self.assert_ok(self.send(target=None))
        self.assertEqual([path.name[:4] for path in self.entries()], ["0001", "0002", "0003", "0004"])
        self.assertIn("resume", self.calls()[-1]["argv"])

    def test_existing_lock_reports_live_or_dead_pid_and_is_never_removed(self):
        self.assert_ok(self.send())
        lock = self.state / "topic" / ".lock"
        with subprocess.Popen([sys.executable, "-c", "pass"], cwd=str(self.work), env=self.environment()) as dead:
            dead.wait(timeout=5)
        for pid, status in ((os.getpid(), "alive"), (dead.pid, "dead")):
            with self.subTest(status=status):
                lock.mkdir()
                (lock / "pid").write_text(str(pid) + "\n", encoding="utf-8")
                before = self.entries()
                for result in (self.send(), self.cli("reset", "topic")):
                    self.assert_failed(result, "locked by another")
                    self.assertIn("pid {} is {}".format(pid, status), result.stderr)
                self.assertEqual(self.entries(), before)
                self.assertEqual(self.value(".lock/pid"), str(pid))
                (lock / "pid").unlink()
                lock.rmdir()
        self.assertEqual(len(self.calls()), 1)
        self.assert_ok(self.send())

    def test_unwritable_output_returns_one_and_keeps_committed_state(self):
        with open(os.devnull, "rb") as output:
            result = subprocess.run(
                [sys.executable, str(BATON), "send", "--from", "claude", "--to", "codex",
                 "--tag", "topic", "--body", "-"],
                input=b"A question.\n", stdout=output, stderr=subprocess.PIPE,
                cwd=str(self.work), env=self.environment(), timeout=10,
            )
        self.assertEqual(result.returncode, 1, result.stderr.decode("utf-8"))
        self.assertNotIn(b"Exception ignored", result.stderr)
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.value("seen/codex"), "1")
        self.assertEqual(self.value("read/claude"), "2")
        self.assertFalse((self.state / "topic" / ".lock").exists())
        self.assertIn("A canned reply.", self.cli("log", "topic").stdout)


class ConfigAndCommandTests(IsolatedTest):
    def test_seats_defaults_do_not_create_state(self):
        result = self.cli("seats")
        self.assert_ok(result)
        self.assertEqual(result.stdout, 'claude  {"adapter": "claude"}\ncodex  {"adapter": "codex"}\n')
        self.assertFalse(self.state.exists())

    def test_seat_options_merge_over_defaults_and_extra_seats_are_added(self):
        model = uuid.uuid4().hex
        self.write_config({"seats": {
            "claude": {"adapter": "codex", "transport": "exec", "model": model},
            "codex": {"effort": "high"},
            "reviewer": {"adapter": "claude", "extra_args": ["--verbose"], "env": {"BATON_TEST_ENV": "value"}},
        }})
        result = self.cli("seats")
        self.assert_ok(result)
        seats = {name: json.loads(options) for name, options in (line.split("  ", 1) for line in result.stdout.splitlines())}
        self.assertEqual(seats, {
            "claude": {"adapter": "codex", "transport": "exec", "model": model},
            "codex": {"adapter": "codex", "effort": "high"},
            "reviewer": {"adapter": "claude", "extra_args": ["--verbose"], "env": ["BATON_TEST_ENV"]},
        })
        self.assert_ok(self.send(sender="codex", target="claude"))
        self.assertEqual(self.calls()[-1]["agent"], "codex")
        self.assertIn(model, self.calls()[-1]["argv"])

    def test_seats_prints_env_keys_without_values(self):
        value = "FAKE-" + uuid.uuid4().hex
        self.write_config({"seats": {"codex": {"env": {
            "BATON_TEST_ENV": value, "OTHER_ENV": "A private value.",
        }}}})
        result = self.cli("seats")
        self.assert_ok(result)
        self.assertIn('"env": ["BATON_TEST_ENV", "OTHER_ENV"]', result.stdout)
        self.assertNotIn(value, result.stdout + result.stderr)
        self.assertNotIn("A private value.", result.stdout + result.stderr)
        self.assert_ok(self.send())
        self.assertEqual(self.calls()[-1]["env"]["BATON_TEST_ENV"], value)

    def test_config_path_precedence(self):
        xdg = self.root / "xdg"
        xdg_config = xdg / "baton" / "config.json"
        home_config = self.home / ".config" / "baton" / "config.json"
        for path, effort in ((self.config, "high"), (xdg_config, "medium"), (home_config, "low")):
            self.write_config({"seats": {"codex": {"effort": effort}}}, path=path)
        cases = (
            ({"XDG_CONFIG_HOME": str(xdg)}, "high"),
            ({"BATON_CONFIG": None, "XDG_CONFIG_HOME": str(xdg)}, "medium"),
            ({"BATON_CONFIG": None, "XDG_CONFIG_HOME": None}, "low"),
            ({"BATON_CONFIG": str(self.root / "missing"), "XDG_CONFIG_HOME": str(xdg)}, None),
        )
        for env, expected in cases:
            with self.subTest(expected=expected):
                result = self.cli("seats", env=env)
                self.assert_ok(result)
                codex = json.loads(result.stdout.splitlines()[1].split("  ", 1)[1])
                self.assertEqual(codex.get("effort"), expected)

    def test_invalid_config_is_reported_without_echoing_values(self):
        bad_configs = [
            [], {"seats": []}, {"seats": {"bad/name": {"adapter": "codex"}}},
            {"seats": {"codex": []}}, {"seats": {"reviewer": {}}},
            {"seats": {"codex": {"model": []}}},
            {"seats": {"codex": {"extra_args": "--verbose"}}},
            {"seats": {"codex": {"extra_args": [1]}}},
            {"seats": {"codex": {"env": {"BAD=NAME": "value"}}}},
            {"seats": {"codex": {"env": {"NAME": 1}}}},
        ]
        bad_configs += [{"timeout_sec": value} for value in (0, -1, True, "10", None, float("inf"), 10 ** 1000)]
        for config in bad_configs:
            with self.subTest(config=config):
                self.write_config(config)
                result = self.cli("seats")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        fake_value = "FAKE-" + uuid.uuid4().hex
        self.config.write_text('{"seats": ' + fake_value, encoding="utf-8")
        result = self.cli("seats")
        self.assert_failed(result, "Invalid JSON config")
        self.assertNotIn(fake_value, result.stderr)
        self.assertFalse(self.state.exists())

    def test_future_adapters_can_be_configured_but_not_called(self):
        self.write_config({"seats": {
            "future": {"adapter": "future"},
        }})
        self.assert_ok(self.cli("seats"))
        self.assert_failed(self.send(target="future"), "is not implemented yet")
        self.assertFalse(self.state.exists())
        self.assert_ok(self.send(sender="future", target="codex"))

    def test_openai_options_are_validated_when_loading_config(self):
        seat = {"adapter": "openai", "base_url": "https://example.invalid/v1", "model": uuid.uuid4().hex}
        cases = [(key, None, True) for key in ("base_url", "model")]
        cases += [("base_url", value, False) for value in (
            None, 1, [], "", "localhost:1234", "ftp://example.invalid", "http:///missing",
            "http://", "https://[broken", "http://localhost:bad", "http://localhost:99999",
            "http://localhost:0", "http://localhost/a\nb", "http://localhost/#fragment",
            "http://localhost/?query", "http://fake:" + uuid.uuid4().hex + "@localhost/",
        )]
        cases += [(key, value, False) for key in ("model", "key_env") for value in (
            None, 1, [], {}, "", "bad\x00value",
        )]
        cases += [("params", value, False) for value in (None, 1, "value", [], True)]
        for key, value, missing in cases:
            with self.subTest(key=key, missing=missing, value_type=type(value).__name__):
                options = dict(seat)
                if missing:
                    del options[key]
                else:
                    options[key] = value
                self.write_config({"seats": {"api": options}})
                result = self.cli("seats")
                self.assert_failed(result, "Seat 'api'")
                if isinstance(value, str) and value:
                    self.assertNotIn(value, result.stderr)
        for base_url in ("https://example.invalid/v1/", "http://127.0.0.1:1234/v1"):
            self.write_config({"seats": {"api": dict(
                seat, base_url=base_url, key_env="BATON_TEST_API_KEY", params={"temperature": 0.2},
            )}})
            self.assert_ok(self.cli("seats"))
        self.assertFalse(self.state.exists())

    def test_list_and_log_all_last_n_and_zero(self):
        self.assert_ok(self.cli("list"))
        self.assertFalse(self.state.exists())
        self.assert_ok(self.send("First."))
        self.assert_ok(self.send("Second.", sender="codex", target="claude"))
        result = self.cli("list")
        self.assert_ok(result)
        self.assertIn("#topic  4 entries  " + str(self.work), result.stdout)
        self.assertIn("    codex  " + self.session, result.stdout)
        self.assertIn("    claude  " + self.value("sessions/claude"), result.stdout)
        all_entries = self.cli("log", "topic")
        self.assert_ok(all_entries)
        self.assertEqual(all_entries.stdout.count("--- ["), 4)
        last = self.cli("log", "#topic", "2")
        self.assert_ok(last)
        self.assertEqual(last.stdout.count("--- ["), 2)
        self.assertNotIn("--- [2]", last.stdout)
        self.assertTrue(last.stdout.startswith("--- [3]"))
        self.assertEqual(self.cli("log", "topic", "0").stdout, "")
        self.assertEqual(self.cli("log", "topic", "100").stdout, all_entries.stdout)
        self.assert_failed(self.cli("log", "topic", "-1"), "zero or greater")
        self.assert_failed(self.cli("log", "missing"), "No log")

    def test_reset_one_or_all_seats_preserves_log_cwd_read_and_last_to(self):
        self.assert_ok(self.send("First."))
        self.assert_ok(self.send("Second.", sender="codex", target="claude"))
        claude_session = self.value("sessions/claude")
        before_log = self.cli("log", "topic").stdout
        self.assert_ok(self.cli("reset", "topic", "codex"))
        self.assertFalse((self.state / "topic" / "sessions" / "codex").exists())
        self.assertFalse((self.state / "topic" / "seen" / "codex").exists())
        self.assertEqual(self.value("sessions/claude"), claude_session)
        self.assertEqual(self.value("seen/claude"), "3")
        self.assertEqual(self.value("read/claude"), "2")
        self.assertEqual(self.value("last_to/claude"), "codex")
        self.assertEqual(self.value("cwd"), str(self.work))
        self.assertEqual(self.cli("log", "topic").stdout, before_log)
        self.assert_ok(self.send("Third.", target=None))
        prompt = self.calls()[-1]["stdin"]
        self.assertTrue(prompt.startswith("[baton #topic]"))
        for number in range(1, 6):
            self.assertIn("--- [{}]".format(number), prompt)
        self.assertNotIn("resume", self.calls()[-1]["argv"])
        self.assert_ok(self.cli("reset", "topic", "codex", "claude"))
        for seat in ("codex", "claude"):
            self.assertFalse((self.state / "topic" / "sessions" / seat).exists())
            self.assertFalse((self.state / "topic" / "seen" / seat).exists())
        self.assert_ok(self.send())
        self.assert_ok(self.cli("reset", "topic"))
        self.assertEqual(list((self.state / "topic" / "sessions").iterdir()), [])
        self.assertEqual(list((self.state / "topic" / "seen").iterdir()), [])
        self.assert_failed(self.cli("reset", "topic", "unknown"), "Unknown seat")
        self.assert_failed(self.cli("reset", "missing"), "No log")

    def test_usage_errors_return_one_and_help_returns_zero(self):
        for args in ((), ("invalid",), ("send",), ("log",), ("send", "--unknown")):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
        self.assert_ok(self.cli("--help"))


class DesktopTransportTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.tools = self.root / "desktop-tools.jsonl"
        self.clipboard = self.root / "clipboard.txt"
        self.claude_root = self.root / "claude-config"
        self.codex_root = self.root / "codex-home"
        (self.claude_root / "projects" / "project").mkdir(parents=True)
        (self.codex_root / "sessions" / "2026" / "10" / "31").mkdir(parents=True)
        self.env.update({
            "BATON_FAKE_TOOL_RECORD": str(self.tools),
            "BATON_FAKE_CLIPBOARD": str(self.clipboard),
            "BATON_FAKE_OSASCRIPT_MODES": "ok,ok",
            "BATON_FAKE_OSASCRIPT_DELAY": "0",
            "BATON_FAKE_PBCOPY_EXITS": "0",
            "BATON_FAKE_PBPASTE_EXIT": "0",
            "CLAUDE_CONFIG_DIR": str(self.claude_root),
            "CODEX_HOME": str(self.codex_root),
            "BATON_TEST_DESKTOP_POLL_SEC": "0.01",
            "BATON_TEST_DESKTOP_QUIET_SEC": "0.05",
        })
        self.clipboard.write_text("clipboard before", encoding="utf-8")

    def configure(self, kind="claude", seat=None, timeout=1800, **options):
        name = seat or kind
        data = {"adapter": kind, "transport": "desktop", "desktop_settle_sec": 0.01}
        data.update(options)
        self.write_config({"timeout_sec": timeout, "seats": {name: data}})

    def first(self, kind="claude", seat=None, tag="topic"):
        name = seat or kind
        sender = "codex" if kind == "claude" else "claude"
        self.assert_ok(self.send(sender=sender, target=name, tag=tag))
        return self.value("sessions/" + name, tag)

    def transcript_path(self, kind, session, root=None):
        if kind == "claude":
            return (root or self.claude_root) / "projects" / "project" / (session + ".jsonl")
        return (root or self.codex_root) / "sessions" / "2026" / "10" / "31" / (
            "rollout-2026-10-31T00-00-00-" + session + ".jsonl")

    def transcript(self, kind, session, root=None):
        path = self.transcript_path(kind, session, root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def tool_calls(self, name=None):
        if not self.tools.is_file():
            return []
        calls = [json.loads(line) for line in self.tools.read_text(encoding="utf-8").splitlines() if line]
        return [call for call in calls if name is None or call["tool"] == name]

    def wait_for_copy(self, marker, deadline=5):
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            for call in self.tool_calls("pbcopy"):
                if marker in call["stdin"]:
                    return call["stdin"]
            time.sleep(0.01)
        return None

    def reply_when_copied(self, path, marker, build):
        prompt = self.wait_for_copy(marker)
        if prompt is None:
            return
        try:
            with path.open("a", encoding="utf-8") as stream:
                for line in build(prompt):
                    if isinstance(line, dict) and "sleep" in line:
                        time.sleep(line["sleep"])
                        continue
                    if isinstance(line, dict) and "raw" in line:
                        stream.write(line["raw"])
                        stream.flush()
                        time.sleep(0.05)
                        continue
                    text = line if isinstance(line, str) else json.dumps(line)
                    stream.write(text + "\n")
                    stream.flush()
                    time.sleep(0.02)
        except OSError:
            pass

    def start_desktop(self, kind="claude", seat=None, build=None, modes="ok,ok", tag="topic",
                      body="A follow-up.\n", extra=(), create=True, env=None, root=None):
        name = seat or kind
        session = self.value("sessions/" + name, tag)
        path = self.transcript(kind, session, root) if create \
            else self.transcript_path(kind, session, root)
        self.env["BATON_FAKE_OSASCRIPT_MODES"] = modes
        sender = "codex" if kind == "claude" else "claude"
        argv = [sys.executable, str(BATON), "send", "--from", sender, "--tag", tag,
                "--to", name, "--body", "-"] + list(extra)
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(self.work), env=self.environment(env),
        )
        process.stdin.write(body.encode("utf-8"))
        process.stdin.close()
        process.stdin = None
        writer = None
        if build is not None:
            writer = threading.Thread(
                target=self.reply_when_copied, args=(path, body.strip(), build))
            writer.start()
        return process, writer, argv

    def finish_desktop(self, process, writer, argv):
        stdout, stderr = process.communicate(timeout=15)
        if writer is not None:
            writer.join(timeout=5)
        result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
        result.stdout = stdout.decode("utf-8")
        result.stderr = stderr.decode("utf-8")
        return result

    def send_desktop(self, kind="claude", build=None, seat=None, modes="ok,ok", tag="topic",
                     body="A follow-up.\n", extra=(), create=True, env=None, root=None):
        return self.finish_desktop(*self.start_desktop(
            kind=kind, seat=seat, build=build, modes=modes, tag=tag, body=body,
            extra=extra, create=create, env=env, root=root))

    def app_round(self, kind="claude", reply="The app's reply.\n", user_text=None, after=()):
        def build(prompt):
            text = user_text(prompt) if callable(user_text) else (user_text or prompt)
            if kind == "claude":
                yield {"type": "user", "message": {"role": "user", "content": [
                    {"type": "text", "text": text}]}}
                for line in after:
                    yield line
                yield {"type": "assistant", "message": {
                    "id": "msg_reply", "content": [{"type": "text", "text": reply}],
                    "stop_reason": "end_turn"}}
            else:
                yield {"type": "event_msg", "payload": {"type": "user_message", "message": text}}
                for line in after:
                    yield line
                yield {"type": "event_msg", "payload": {
                    "type": "task_complete", "last_agent_message": reply}}
        return build

    def test_claude_first_send_is_headless_then_later_sends_use_the_app(self):
        self.configure("claude")
        session = self.first("claude")
        headless = [call for call in self.calls() if call["argv"][:1] != ["--desktop"]]
        self.assertEqual(len(headless), 1)
        self.assertEqual(headless[0]["argv"][:2], ["-p", "--output-format"])
        self.assertEqual(self.tool_calls(), [])
        result = self.send_desktop("claude", self.app_round("claude", "App answer.\n"))
        self.assert_ok(result)
        self.assertIn("App answer.", result.stdout)
        self.assertEqual(result.stderr, "baton: claude: the app's own permission mode applies\n")
        headless = [call for call in self.calls() if call["argv"][:1] != ["--desktop"]]
        self.assertEqual(len(headless), 1)
        self.assertEqual([call["tool"] for call in self.tool_calls()],
                         ["pbpaste", "pbcopy", "osascript", "osascript", "pbcopy"])
        self.assertIn("baton, continued (#topic)", self.tool_calls("pbcopy")[0]["stdin"])
        focus, paste = self.tool_calls("osascript")
        self.assertEqual(focus["argv"], ["-", "Claude", "Claude", "15"])
        self.assertEqual(paste["argv"], ["-", "Claude"])
        self.assertIn("AXFocusedUIElement", focus["stdin"])
        self.assertIn("keystroke", paste["stdin"])
        reply = self.state / "topic" / "msgs" / "0004-claude-codex.md"
        self.assertEqual(reply.read_text(encoding="utf-8"), "App answer.\n")
        self.assertEqual(self.value("sessions/claude"), session)
        self.assertEqual(self.value("seen/claude"), "3")
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")
        self.assertEqual(len(self.entries()), 4)

    def test_codex_first_send_is_headless_then_later_sends_use_the_app(self):
        self.configure("codex")
        session = self.first("codex")
        rpc_before = self.rpc_record.read_text(encoding="utf-8")
        self.assertIn("thread/start", rpc_before)
        self.assertEqual(self.tool_calls(), [])
        result = self.send_desktop("codex", self.app_round("codex", "Codex app answer.\n"))
        self.assert_ok(result)
        self.assertIn("Codex app answer.", result.stdout)
        self.assertEqual([call["tool"] for call in self.tool_calls()],
                         ["open", "pbpaste", "pbcopy", "osascript", "osascript", "pbcopy"])
        self.assertEqual(self.tool_calls("open")[0]["argv"], ["codex://threads/" + session])
        self.assertEqual(self.rpc_record.read_text(encoding="utf-8"), rpc_before)
        reply = self.state / "topic" / "msgs" / "0004-codex-claude.md"
        self.assertEqual(reply.read_text(encoding="utf-8"), "Codex app answer.\n")
        self.assertEqual(self.value("sessions/codex"), session)

    def test_draft_present_is_left_alone_and_nothing_is_pasted(self):
        self.configure("claude")
        session = self.first("claude")
        transcript = self.transcript("claude", session)
        before = transcript.read_bytes()
        result = self.send_desktop("claude", modes="draft")
        self.assert_failed(result, "claude: the app has an unsent draft")
        self.assertEqual(transcript.read_bytes(), before)
        self.assertEqual(len(self.tool_calls("osascript")), 1)
        self.assertNotIn("keystroke", self.tool_calls("osascript")[0]["stdin"])
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.value("sessions/claude"), session)
        self.assertEqual(self.value("seen/claude"), "1")

    def test_whitespace_only_value_counts_as_empty(self):
        self.configure("claude")
        self.first("claude")
        result = self.send_desktop("claude", self.app_round("claude"), modes="blank")
        self.assert_ok(result)
        self.assertIn("The app's reply.", result.stdout)

    def test_unreadable_value_fails_as_an_unreachable_message_box(self):
        self.configure("claude")
        self.first("claude")
        result = self.send_desktop("claude", modes="unreadable")
        self.assert_failed(result, "claude: could not reach the message box")
        self.assertEqual(len(self.tool_calls("osascript")), 1)
        self.assertEqual(len(self.entries()), 2)

    def test_unreachable_message_box_is_a_failure(self):
        self.configure("claude")
        self.first("claude")
        for mode in ("not_frontmost", "no_field", "not_ready"):
            with self.subTest(mode=mode):
                result = self.send_desktop("claude", modes=mode)
                self.assert_failed(result, "claude: could not reach the message box")
                self.assertEqual(len(self.entries()), 2)

    def test_paste_stage_not_frontmost_fails_before_return(self):
        self.configure("claude")
        self.first("claude")
        result = self.send_desktop("claude", self.app_round("claude"), modes="ok,not_frontmost")
        self.assert_failed(result, "claude: could not reach the message box")
        self.assertEqual(len(self.tool_calls("osascript")), 2)
        self.assertEqual(len(self.entries()), 2)

    def test_accessibility_errors_name_the_permission_to_grant(self):
        self.configure("claude")
        self.first("claude")
        for mode in ("permission_1719", "permission_25211", "permission_1743",
                     "permission_message", "permission_japanese"):
            with self.subTest(mode=mode):
                result = self.send_desktop("claude", modes=mode)
                self.assert_failed(
                    result,
                    "baton needs Accessibility permission: System Settings > "
                    "Privacy & Security > Accessibility and Automation, "
                    "for the app that runs baton",
                )
                self.assertEqual(len(self.entries()), 2)

    def test_clipboard_is_restored_after_success_and_failure(self):
        self.configure("claude")
        self.first("claude")
        self.assert_ok(self.send_desktop("claude", self.app_round("claude")))
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")
        copies = self.tool_calls("pbcopy")
        self.assertIn("baton, continued (#topic)", copies[0]["stdin"])
        self.assertEqual(copies[1]["stdin"], "clipboard before")
        self.assert_failed(self.send_desktop("claude", modes="draft"),
                           "the app has an unsent draft")
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")
        self.assertEqual(self.tool_calls("pbcopy")[-1]["stdin"], "clipboard before")

    def test_reply_timeout_is_a_failure_and_releases_the_lock(self):
        self.configure("claude", timeout=0.6, desktop_delivery_sec=10)
        self.first("claude")
        result = self.send_desktop("claude")
        self.assert_failed(result, "claude: timed out after 0.6 seconds")
        self.assertEqual(len(self.entries()), 2)
        with (self.state / "desktop.lock").open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_delivery_not_confirmed_fails_with_the_new_message(self):
        self.configure("claude", timeout=5, desktop_delivery_sec=0.3)
        self.first("claude")
        started = time.monotonic()
        result = self.send_desktop("claude")
        self.assert_failed(
            result, "claude: the message did not reach this conversation; "
                    "check the app, it may have gone to another one")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(len(self.entries()), 2)

    def test_another_users_message_is_not_taken_as_the_reply(self):
        self.configure("claude", timeout=5, desktop_delivery_sec=0.3)
        self.first("claude")

        def build(prompt):
            yield {"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": "A person's own question."}]}}
            yield {"type": "assistant", "message": {
                "id": "msg_person", "content": [{"type": "text", "text": "Not baton's answer."}],
                "stop_reason": "end_turn"}}

        result = self.send_desktop("claude", build)
        self.assert_failed(result, "the message did not reach this conversation")
        self.assertNotIn("Not baton's answer.", result.stdout)
        self.assertEqual(len(self.entries()), 2)

    def test_stale_content_before_the_offset_is_not_taken(self):
        self.configure("claude")
        session = self.first("claude")
        body = "A" * 300 + "\n"
        path = self.transcript("claude", session)
        path.write_text(json.dumps({"type": "user", "message": {
            "role": "user", "content": [{"type": "text", "text": body}]}}) + "\n" +
            json.dumps({"type": "assistant", "message": {
                "id": "msg_stale", "content": [{"type": "text", "text": "Stale answer."}],
                "stop_reason": "end_turn"}}) + "\n", encoding="utf-8")
        def build(prompt):
            yield {"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": prompt}]}}
            yield {"sleep": 0.2}
            yield {"type": "assistant", "message": {
                "id": "msg_fresh", "content": [{"type": "text", "text": "Fresh answer.\n"}],
                "stop_reason": "end_turn"}}

        result = self.send_desktop("claude", build, body=body)
        self.assert_ok(result)
        self.assertIn("Fresh answer.", result.stdout)
        self.assertNotIn("Stale answer.", result.stdout)

    def test_partial_last_line_is_not_acted_on(self):
        self.configure("claude")
        self.first("claude")

        def build(prompt):
            yield {"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": prompt}]}}
            yield {"raw": '{"type": "assistant", "message": {"id": "msg_part", '}
            yield {"raw": '"content": [{"type": "text", "text": "Partial answer."}], '
                          '"stop_reason": "end_turn"}}\n'}
            yield {"type": "assistant", "message": {
                "id": "msg_final", "content": [{"type": "text", "text": "Final answer."}],
                "stop_reason": "end_turn"}}

        result = self.send_desktop("claude", build)
        self.assert_ok(result)
        self.assertIn("Final answer.", result.stdout)
        self.assertNotIn("Partial answer.", result.stdout)

    def test_altered_whitespace_still_matches_the_prompt(self):
        self.configure("claude")
        self.first("claude")
        result = self.send_desktop(
            "claude", self.app_round(
                "claude", "Whitespace answer.\n",
                user_text=lambda prompt: prompt.replace("\n", "\r\n").replace(" ", "   ")))
        self.assert_ok(result)
        self.assertIn("Whitespace answer.", result.stdout)

    def test_unparsable_transcript_lines_are_skipped(self):
        self.configure("claude")
        self.first("claude")
        reply = self.app_round("claude", "Answer after noise.\n")

        def build(prompt):
            yield "not json at all"
            yield "[]"
            yield "{\"type\": "
            for line in reply(prompt):
                yield line

        result = self.send_desktop("claude", build)
        self.assert_ok(result)
        self.assertIn("Answer after noise.", result.stdout)

    def test_claude_groups_text_by_message_id_and_drops_older_groups(self):
        self.configure("claude")
        self.first("claude")

        def build(prompt):
            yield {"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": prompt}]}}
            yield {"type": "assistant", "message": {
                "id": "msg_old", "content": [{"type": "text", "text": "Earlier narration."}],
                "stop_reason": None}}
            yield {"type": "assistant", "message": {
                "id": "msg_new", "content": [{"type": "text", "text": "First part."}],
                "stop_reason": None}}
            yield {"type": "assistant", "message": {
                "id": "msg_new", "content": [{"type": "text", "text": "Second part."}],
                "stop_reason": "end_turn"}}

        result = self.send_desktop("claude", build)
        self.assert_ok(result)
        self.assertEqual(self.value("msgs/0004-claude-codex.md"), "First part.\nSecond part.")
        self.assertNotIn("Earlier narration.", result.stdout)

    def test_codex_turn_aborted_is_a_failure(self):
        self.configure("codex")
        self.first("codex")
        build = self.app_round("codex", after=[{
            "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}}])
        result = self.send_desktop("codex", build)
        self.assert_failed(result, "codex: the app aborted the turn")
        self.assertEqual(len(self.entries()), 2)

    def test_no_transcript_is_an_error_before_any_tool_runs(self):
        self.configure("claude")
        self.first("claude")
        result = self.send_desktop("claude", create=False)
        self.assert_failed(result, "claude: no transcript for session")
        self.assertEqual(self.tool_calls(), [])

    def test_seat_env_selects_the_transcript_root(self):
        elsewhere = self.root / "elsewhere"
        self.configure("claude", env={"CLAUDE_CONFIG_DIR": str(elsewhere)})
        session = self.first("claude")
        result = self.send_desktop("claude", self.app_round("claude", "Found answer.\n"),
                                   root=elsewhere)
        self.assert_ok(result)
        self.assertIn("Found answer.", result.stdout)

    def test_app_and_process_names_are_arguments_never_script_source(self):
        self.configure("claude", app="ClaudeTestApp", process="ClaudeTestProcess",
                       desktop_focus_sec=0.5)
        self.first("claude")
        self.assert_ok(self.send_desktop("claude", self.app_round("claude")))
        focus, paste = self.tool_calls("osascript")
        self.assertEqual(focus["argv"], ["-", "ClaudeTestProcess", "ClaudeTestApp", "0.5"])
        self.assertEqual(paste["argv"], ["-", "ClaudeTestProcess"])
        for call in (focus, paste):
            self.assertNotIn("ClaudeTestApp", call["stdin"])
            self.assertNotIn("ClaudeTestProcess", call["stdin"])
        self.assertIn("AXFocusedUIElement", focus["stdin"])
        self.assertIn("keystroke", paste["stdin"])

    def test_model_and_effort_notices_for_desktop_sends(self):
        self.configure("claude", model="some-model", extra_args=["--verbose"])
        self.first("claude")
        result = self.send_desktop("claude", self.app_round("claude"))
        self.assert_ok(result)
        self.assertIn("baton: claude: the app's own permission mode applies", result.stderr)
        self.assertIn("baton: claude: model, effort and extra_args are ignored for the "
                      "desktop transport", result.stderr)
        seats = self.cli("seats")
        self.assert_ok(seats)
        self.assertIn('"transport": "desktop"', seats.stdout)

    def test_desktop_transport_needs_macos(self):
        self.configure("claude")
        self.first("claude")
        script = runpy.run_path(str(BATON))
        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.object(script["sys"], "platform", "linux"), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            status = script["main"]([
                "send", "--from", "codex", "--tag", "topic", "--to", "claude",
                "--note", "A follow-up.",
            ])
        self.assertEqual(status, 1)
        self.assertIn("desktop transport needs macOS", stderr.getvalue())
        self.assertEqual(len(self.entries()), 2)

    def test_open_failures_stop_before_the_clipboard(self):
        self.configure("codex")
        self.first("codex")
        self.env["BATON_FAKE_OPEN_EXIT"] = "1"
        try:
            result = self.send_desktop("codex")
        finally:
            self.env.pop("BATON_FAKE_OPEN_EXIT")
        self.assert_failed(result, "Could not open codex thread")
        self.assertEqual(self.tool_calls("pbpaste"), [])
        self.configure("claude")
        session = self.first("claude")
        self.transcript("claude", session)
        self.env["BATON_FAKE_EXIT"] = "1"
        try:
            result = self.send_desktop("claude")
        finally:
            self.env.pop("BATON_FAKE_EXIT")
        self.assert_failed(result, "Could not open claude session")
        self.assertEqual(len(self.tool_calls("pbpaste")), 0)

    def test_pbpaste_and_pbcopy_failures_use_the_clipboard_message(self):
        self.configure("claude")
        self.first("claude")
        self.env["BATON_FAKE_PBPASTE_EXIT"] = "1"
        try:
            result = self.send_desktop("claude")
        finally:
            self.env["BATON_FAKE_PBPASTE_EXIT"] = "0"
        self.assert_failed(result, "claude: could not read the clipboard")
        self.assertEqual(self.tool_calls("pbcopy"), [])
        self.env["BATON_FAKE_PBCOPY_EXITS"] = "1,0"
        try:
            result = self.send_desktop("claude")
        finally:
            self.env["BATON_FAKE_PBCOPY_EXITS"] = "0"
        self.assert_failed(result, "claude: could not write the clipboard")
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")

    def test_clipboard_is_restored_when_the_send_is_interrupted(self):
        self.configure("claude", desktop_settle_sec=0.5)
        self.first("claude")
        process, writer, argv = self.start_desktop("claude", body="An interrupted question.\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any("An interrupted question." in call["stdin"]
                   for call in self.tool_calls("pbcopy")):
                break
            time.sleep(0.01)
        os.kill(process.pid, signal.SIGINT)
        result = self.finish_desktop(process, writer, argv)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("interrupted", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.clipboard.read_text(encoding="utf-8"), "clipboard before")

    def test_restore_failure_after_return_is_only_a_warning(self):
        self.configure("claude")
        self.first("claude")
        self.env["BATON_FAKE_PBCOPY_EXITS"] = "0,1"
        try:
            result = self.send_desktop("claude", self.app_round("claude", "Delivered.\n"))
        finally:
            self.env["BATON_FAKE_PBCOPY_EXITS"] = "0"
        self.assert_ok(result)
        self.assertIn("Delivered.", result.stdout)
        self.assertIn("baton: claude: could not restore the clipboard", result.stderr)
        self.assertEqual(len(self.entries()), 4)

    def test_lock_is_free_during_the_reply_wait(self):
        self.configure("claude", desktop_settle_sec=0.01)
        self.first("claude")

        def build(prompt):
            yield {"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": prompt}]}}
            yield {"sleep": 0.6}
            yield {"type": "assistant", "message": {
                "id": "msg_reply", "content": [{"type": "text", "text": "Locked answer."}],
                "stop_reason": "end_turn"}}

        process, writer, argv = self.start_desktop("claude", build=build)
        self.assertIsNotNone(self.wait_for_copy("A follow-up."))
        acquired = False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with (self.state / "desktop.lock").open() as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                time.sleep(0.01)
        self.assertTrue(acquired, "desktop lock was still held during the reply wait")
        self.assertIsNone(process.poll())
        result = self.finish_desktop(process, writer, argv)
        self.assert_ok(result)
        self.assertIn("Locked answer.", result.stdout)

    def test_two_desktop_sends_serialise_on_the_lock(self):
        self.write_config({"timeout_sec": 10, "seats": {
            "one": {"adapter": "claude", "transport": "desktop", "app": "AppOne",
                    "process": "ProcOne", "desktop_settle_sec": 0.05},
            "two": {"adapter": "claude", "transport": "desktop", "app": "AppTwo",
                    "process": "ProcTwo", "desktop_settle_sec": 0.05},
        }})
        self.first("claude", seat="one")
        self.first("claude", seat="two", tag="other")
        self.env["BATON_FAKE_OSASCRIPT_DELAY"] = "0.05"
        try:
            one = self.start_desktop("claude", seat="one", build=self.app_round("claude", "One.\n"),
                                     tag="topic", body="Question one.\n")
            two = self.start_desktop("claude", seat="two", build=self.app_round("claude", "Two.\n"),
                                     tag="other", body="Question two.\n")
            first = self.finish_desktop(*one)
            second = self.finish_desktop(*two)
        finally:
            self.env["BATON_FAKE_OSASCRIPT_DELAY"] = "0"
        self.assert_ok(first)
        self.assert_ok(second)

        def window(process_name, marker):
            times = [call["time"] for call in self.tool_calls("osascript")
                     if call["argv"][1] == process_name]
            times += [call["time"] for call in self.tool_calls("pbcopy")
                      if marker in call["stdin"]]
            return min(times), max(times)

        one_window = window("ProcOne", "Question one.")
        two_window = window("ProcTwo", "Question two.")
        self.assertTrue(one_window[1] < two_window[0] or two_window[1] < one_window[0],
                        (one_window, two_window))

    def test_invalid_desktop_config_is_rejected(self):
        cases = [
            ({"seats": {"opencode": {"adapter": "opencode", "transport": "desktop"}}},
             "only for the claude and codex adapters"),
            ({"seats": {"codex": {"transport": "pigeon"}}}, "codex transport must be"),
            ({"seats": {"claude": {"transport": "exec"}}}, "claude transport must be"),
            ({"seats": {"claude": {"transport": "desktop", "desktop_focus_sec": 0}}},
             "desktop_focus_sec must be a positive, finite number"),
            ({"seats": {"claude": {"transport": "desktop", "desktop_settle_sec": -1}}},
             "desktop_settle_sec must be a positive, finite number"),
            ({"seats": {"claude": {"transport": "desktop", "desktop_delivery_sec": "20"}}},
             "desktop_delivery_sec must be a positive, finite number"),
            ({"seats": {"claude": {"transport": "desktop", "app": ""}}},
             "option 'app' must be a nonempty string"),
            ({"seats": {"claude": {"transport": "desktop", "process": ""}}},
             "option 'process' must be a nonempty string"),
            ({"seats": {"claude": {"transport": 3}}}, "claude transport must be"),
            ({"seats": {"opencode": {"adapter": "opencode", "transport": 3}}},
             "option 'transport' must be a nonempty string"),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                self.write_config(data)
                self.assert_failed(self.cli("seats"), message)
        self.write_config({"seats": {"claude": {"transport": "cli"}}})
        self.assert_ok(self.cli("seats"))
        self.assertEqual(self.tool_calls(), [])
        self.assertEqual(self.calls(), [])

    def test_applescript_structure_keeps_checks_before_keystrokes(self):
        script = runpy.run_path(str(BATON))
        focus = script["DESKTOP_FOCUS_SCRIPT"]
        paste = script["DESKTOP_PASTE_SCRIPT"]
        for text in (focus, paste):
            self.assertNotIn("draft", text.lower())
            self.assertIn("on error", text)
            self.assertIn("error errorMessage number errorNumber", text)
        self.assertIn("AXPlaceholderValue", focus)
        self.assertIn("jsonText", focus)
        self.assertIn("exists process", focus)
        self.assertNotIn("keystroke", focus)
        self.assertNotIn("key code 36", focus)
        self.assertIn("exists process", paste)
        self.assertLess(paste.index("AXTextArea"), paste.index("keystroke"))
        self.assertLess(paste.index("AXTextField"), paste.index("keystroke"))
        self.assertLess(paste.index("keystroke"), paste.index("key code 36"))
        self.assertEqual(paste.count("my frontProcess"), 2)
        self.assertEqual(paste.count("my requireTextField"), 2)
        self.assertLess(paste.index("my requireTextField"), paste.index("keystroke"))
        self.assertLess(paste.rindex("my requireTextField"), paste.index("key code 36"))

    def test_generated_applescript_compiles(self):
        osacompile = Path("/usr/bin/osacompile")
        if not osacompile.exists():
            self.skipTest("osacompile is not available")
        script = runpy.run_path(str(BATON))
        for name in ("DESKTOP_FOCUS_SCRIPT", "DESKTOP_PASTE_SCRIPT"):
            with self.subTest(name=name):
                output = self.root / "compiled.scpt"
                result = subprocess.run(
                    [str(osacompile), "-o", str(output), "-"],
                    input=script[name].encode("utf-8"), stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))


class OpenTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.write_config({"seats": {
            "z_reviewer": {"adapter": "codex"}, "a_reviewer": {"adapter": "codex"},
        }})
        self.directory = self.state / "topic"
        self.sessions = {seat: str(uuid.uuid4()) for seat in ("claude", "codex", "z_reviewer", "a_reviewer")}
        (self.directory / "sessions").mkdir(parents=True)
        for seat, session in self.sessions.items():
            (self.directory / "sessions" / seat).write_text(session + "\n", encoding="utf-8")
        (self.directory / "cwd").write_text(str(self.work) + "\n", encoding="utf-8")

    def test_default_config_order_and_explicit_seat_use_platform_opener(self):
        (self.directory / "sessions" / "claude").unlink()
        script = runpy.run_path(str(BATON))
        for platform, opener in (("darwin", "open"), ("linux", "xdg-open")):
            for seat in (None, "a_reviewer"):
                with self.subTest(platform=platform, seat=seat):
                    with mock.patch.dict(os.environ, self.environment(), clear=True), \
                            mock.patch.object(script["sys"], "platform", platform), \
                            mock.patch.object(script["subprocess"], "run") as launch:
                        self.assertEqual(script["main"](["open", "#topic"] + ([seat] if seat else [])), 0)
                    launch.assert_called_once_with(
                        [opener, "codex://threads/" + self.sessions[seat or "codex"]], check=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
        (self.directory / "sessions" / "codex").unlink()
        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.object(script["subprocess"], "run") as launch:
            self.assertEqual(script["main"](["open", "topic"]), 0)
        self.assertEqual(launch.call_args[0][0][1], "codex://threads/" + self.sessions["z_reviewer"])

    def test_open_takes_no_lock_and_changes_no_state(self):
        (self.directory / ".lock").mkdir()
        (self.directory / ".lock" / "pid").write_text(str(os.getpid()), encoding="utf-8")
        (self.directory / "read").mkdir()
        (self.directory / "read" / "claude").write_text("1\n", encoding="utf-8")
        before = {path: path.read_bytes() for path in self.directory.rglob("*") if path.is_file()}
        script = runpy.run_path(str(BATON))
        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.dict(script["open_tag"].__globals__, {"tag_lock": mock.Mock(side_effect=AssertionError("Locked"))}):
            self.assertEqual(script["main"](["open", "topic"]), 0)
        self.assertEqual(before, {path: path.read_bytes() for path in self.directory.rglob("*") if path.is_file()})

    def test_claude_opens_with_a_terminal_in_tag_cwd_by_default_or_explicitly(self):
        for seat in (None, "claude"):
            with self.subTest(seat=seat):
                self.assert_ok(self.cli("open", "#topic", *([seat] if seat else [])))
                call = self.calls()[-1]
                self.assertEqual(call["agent"], "claude")
                self.assertEqual(call["argv"], ["--desktop", "--resume", self.sessions["claude"]])
                self.assertEqual(call["isatty"], [True, True])
                self.assertEqual(call["cwd"], str(self.work))

    def test_claude_open_uses_the_same_child_env_as_send(self):
        self.write_config({"seats": {"claude": {"env": {
            "BATON_TEST_ENV": "configured", "CLAUDECODE": "seat", "BATON_ACTIVE": "",
        }}}})
        self.assert_ok(self.cli("open", "topic", "claude", env={"CLAUDECODE": "parent"}))
        self.assertEqual(self.calls()[-1]["env"], {
            "BATON_ACTIVE": "1", "CLAUDECODE": None, "BATON_TEST_ENV": "configured",
            "DSH_PERMISSION_MODE": None,
        })

    def test_claude_open_drains_large_output_and_closes_both_terminal_descriptors(self):
        script = runpy.run_path(str(BATON))
        terminals = script["pty"].openpty()
        clock = mock.Mock(monotonic=lambda: time.monotonic() * 30)
        with mock.patch.dict(os.environ, self.environment({"BATON_FAKE_DESKTOP_OUTPUT": "200000"}), clear=True), \
                mock.patch.dict(script["open_tag"].__globals__, {"time": clock}), \
                mock.patch.object(script["pty"], "openpty", return_value=terminals):
            self.assertEqual(script["main"](["open", "topic", "claude"]), 0)
        for descriptor in terminals:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_no_app_session_is_an_error_without_launching_opener(self):
        script = runpy.run_path(str(BATON))
        for path in (self.directory / "sessions").iterdir():
            path.unlink()
        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.object(script["subprocess"], "run") as launch:
            for args in (["open", "topic"], ["open", "topic", "a_reviewer"],
                         ["open", "topic", "claude"], ["open", "missing"]):
                with self.subTest(args=args), mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(script["main"](args), 1)
                    self.assertIn("No app session", stderr.getvalue())
        launch.assert_not_called()
        self.assertFalse((self.state / "missing").exists())

    def test_adapter_without_an_app_is_an_error(self):
        self.write_config({"seats": {"reviewer": {"adapter": "dsh"}}})
        (self.directory / "sessions" / "reviewer").write_text(self.session, encoding="utf-8")
        self.assert_failed(self.cli("open", "topic", "reviewer"), "has no app")
        self.assertEqual(self.calls(), [])

    def test_claude_open_timeout_is_30_seconds_and_kills_the_process_group(self):
        script = runpy.run_path(str(BATON))
        terminals = script["pty"].openpty()
        clock = mock.Mock()
        clock.monotonic.side_effect = [0] * 6 + [31]
        try:
            with mock.patch.dict(os.environ, self.environment({
                "BATON_FAKE_DELAY": "60", "BATON_FAKE_HELPER": "group",
            }), clear=True), \
                    mock.patch.dict(script["open_tag"].__globals__, {"time": clock}), \
                    mock.patch.object(script["pty"], "openpty", return_value=terminals), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(script["main"](["open", "topic", "claude"]), 1)
            self.assertIn("timed out", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            call = self.calls()[-1]
            with self.assertRaises(ProcessLookupError):
                os.kill(call["pid"], 0)
            deadline = time.monotonic() + 3
            with open(call["helper_lock"], "w") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        self.assertLess(time.monotonic(), deadline, "Helper survived timeout")
                        time.sleep(0.02)
        finally:
            for call in self.calls():
                for key in ("pid", "helper_pid"):
                    try:
                        os.kill(call[key], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        for descriptor in terminals:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_claude_open_tolerates_missing_or_inaccessible_process_groups(self):
        script = runpy.run_path(str(BATON))
        for error in (ProcessLookupError, PermissionError):
            with self.subTest(error=error.__name__):
                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.object(script["os"], "killpg", side_effect=error) as killpg:
                    self.assertEqual(script["main"](["open", "topic", "claude"]), 0)
                killpg.assert_called_once_with(self.calls()[-1]["pid"], signal.SIGKILL)

    def test_missing_or_failing_opener_is_an_error(self):
        script = runpy.run_path(str(BATON))
        for error in (FileNotFoundError("Missing opener"), subprocess.CalledProcessError(1, "opener")):
            with self.subTest(error=error):
                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.object(script["subprocess"], "run", side_effect=error), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(script["main"](["open", "topic", "codex"]), 1)
                self.assertIn("Could not open codex thread", stderr.getvalue())

    def test_missing_or_failing_claude_is_an_error(self):
        script = runpy.run_path(str(BATON))
        for error in (FileNotFoundError("Missing executable"), subprocess.CalledProcessError(1, "claude")):
            with self.subTest(error=error):
                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.object(script["subprocess"], "Popen", side_effect=error), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(script["main"](["open", "topic", "claude"]), 1)
                self.assertIn("Could not open claude session", stderr.getvalue())

        self.assert_failed(self.cli("open", "topic", "claude", env={"BATON_FAKE_EXIT": "1"}),
                           "non-zero exit status 1")


class ViewHTML(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.elements = []
        self.stack = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        element = dict(tag=tag, attrs=dict(attrs), text="", ancestors=list(self.stack))
        self.elements.append(element)
        if tag != "meta":
            self.stack.append(element)

    def handle_endtag(self, tag):
        assert self.stack[-1]["tag"] == tag
        self.stack.pop()

    def handle_data(self, data):
        for element in self.stack:
            element["text"] += data

    def by_class(self, name):
        return [element for element in self.elements
                if name in element["attrs"].get("class", "").split()]


class ViewTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.directory = self.state / "topic"
        self.output = self.directory / "view.html"
        self.write_entries([
            ("writer", "alpha", "A question.\n"),
            ("alpha", "writer", "An answer.\n"),
        ])
        (self.directory / "cwd").write_text(str(self.work), encoding="utf-8")
        sessions = self.directory / "sessions"
        sessions.mkdir()
        (sessions / "alpha").write_text(self.session, encoding="utf-8")

    def write_entries(self, entries):
        messages = self.directory / "msgs"
        messages.mkdir(parents=True, exist_ok=True)
        for path in messages.iterdir():
            path.unlink()
        for number, (sender, targets, text) in enumerate(entries, 1):
            (messages / "{:04d}-{}-{}.md".format(number, sender, targets)).write_text(
                text, encoding="utf-8"
            )

    def document(self):
        self.assert_ok(self.cli("view", "topic"))
        return ViewHTML(self.output.read_text(encoding="utf-8"))

    def test_default_path_metadata_and_no_lock_or_cursor_changes(self):
        lock = self.directory / ".lock"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()), encoding="utf-8")
        for folder in ("seen", "read", "last_to"):
            (self.directory / folder).mkdir()
            (self.directory / folder / "alpha").write_bytes(b"unchanged, not a number\n")
        before = {path.relative_to(self.directory): path.read_bytes()
                  for path in self.directory.rglob("*") if path.is_file()}
        result = self.cli("view", "#topic")
        self.assert_ok(result)
        self.assertEqual(result.stdout, str(self.output) + "\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        after = {path.relative_to(self.directory): path.read_bytes()
                 for path in self.directory.rglob("*") if path.is_file() and path != self.output}
        self.assertEqual(before, after)
        source = self.output.read_text(encoding="utf-8")
        for value in ("#topic", str(self.work), "2 entries", self.session, "No session"):
            self.assertIn(value, source)
        self.assertRegex(source, r"Generated \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
        self.assertEqual(self.calls(), [])

    def test_escaping_and_fenced_code_preserve_literal_text(self):
        before = '<script>alert("x" & \'y\')</script>\n  **literal**\n'
        fence = '```python\nprint("<tag>" & \'quote\')\n' + "x" * 1000 + '\n```'
        after = '\nAfter & "quotes".\n```unfinished'
        self.entries()[0].write_text(before + fence + after, encoding="utf-8")
        metadata = '<img src="https://example.invalid/"> & \'quote\''
        (self.directory / "cwd").write_text(metadata, encoding="utf-8")
        (self.directory / "sessions" / "alpha").write_text(metadata, encoding="utf-8")
        document = self.document()
        source = self.output.read_text(encoding="utf-8")
        for value in (before, fence, after, metadata):
            self.assertIn(html.escape(value, quote=True), source)
        code = [element for element in document.elements if element["tag"] == "pre"]
        self.assertEqual([element["text"] for element in code], [fence])
        text = document.by_class("text")
        self.assertEqual([element["text"] for element in text[:2]], [before, after])
        self.assertFalse(any(element["tag"] in ("script", "img", "strong")
                             for element in document.elements))

    def test_fan_out_replies_share_one_grid_and_single_exchanges_do_not(self):
        self.write_entries([
            ("writer", "alpha+beta", "Compare approaches."),
            ("alpha", "writer", "First reply."),
            ("beta", "writer", "Second reply."),
            ("writer", "alpha", "A single question."),
            ("alpha", "writer", "A single reply."),
        ])
        document = self.document()
        grids = document.by_class("replies")
        self.assertEqual(len(grids), 1)
        self.assertIn("First reply.", grids[0]["text"])
        self.assertIn("Second reply.", grids[0]["text"])
        cards = document.by_class("entry")
        self.assertEqual(len(cards), 5)
        self.assertEqual([any(parent is grids[0] for parent in card["ancestors"])
                          for card in cards], [False, True, True, False, False])
        self.assertEqual([card["attrs"]["class"] for card in cards], [
            "entry seat-0", "entry seat-1", "entry seat-2", "entry seat-0", "entry seat-1",
        ])
        self.assertEqual([node["text"] for node in document.by_class("number")],
                         ["[1]", "[2]", "[3]", "[4]", "[5]"])
        self.write_entries([("writer", "alpha", "Question."), ("alpha", "writer", "Reply.")])
        self.assertEqual(self.document().by_class("replies"), [])

    def test_fan_out_group_stops_at_unrelated_or_duplicate_replies(self):
        for sender, targets in (("alpha", "writer"), ("other", "writer"), ("beta", "other")):
            with self.subTest(sender=sender, targets=targets):
                self.write_entries([
                    ("writer", "alpha+beta", "Question."),
                    ("alpha", "writer", "Only grouped reply."),
                    (sender, targets, "Unrelated entry."),
                    ("beta", "writer", "Later entry."),
                ])
                grids = self.document().by_class("replies")
                self.assertEqual(len(grids), 1)
                self.assertIn("Only grouped reply.", grids[0]["text"])
                self.assertNotIn("Unrelated entry.", grids[0]["text"])
                self.assertNotIn("Later entry.", grids[0]["text"])

    def test_output_has_no_network_resources(self):
        body = ('https://example.invalid/plain\nhttp://example.invalid/plain\n'
                '<script src="https://example.invalid/script"></script>\n'
                '<img src="http://example.invalid/image">')
        self.entries()[0].write_text(body, encoding="utf-8")
        document = self.document()
        self.assertEqual(document.by_class("text")[0]["text"], body)
        for element in document.elements:
            self.assertNotIn(element["tag"], ("script", "link", "img", "iframe"))
            for value in element["attrs"].values():
                self.assertNotRegex(value or "", r"https?://")
            if element["tag"] == "style":
                self.assertNotRegex(element["text"], r"https?://|@import|url\(")

    def test_out_resolves_relative_path_and_leaves_default_absent(self):
        relative = Path("reports") / "a view.html"
        result = self.cli("view", "topic", "--out", str(relative))
        self.assert_ok(result)
        output = self.work / relative
        self.assertEqual(result.stdout, str(output) + "\n")
        self.assertTrue(output.read_text(encoding="utf-8").startswith("<!doctype html>"))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.output.exists())

    def test_unknown_tag_does_not_create_files(self):
        output = self.work / "missing" / "view.html"
        self.assert_failed(self.cli("view", "missing", "--out", str(output)), "No log for #missing")
        self.assertFalse((self.state / "missing").exists())
        self.assertFalse(output.parent.exists())
        self.assert_failed(self.cli("view", "../topic"), "Invalid tag")

    def test_atomic_replacement_mode_and_failure_preserves_existing_output(self):
        script = runpy.run_path(str(BATON))
        replace = os.replace
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.output.write_text("Previous view", encoding="utf-8")
                self.output.chmod(0o644)

                def replace_view(source, destination):
                    self.assertEqual(Path(destination), self.output)
                    self.assertEqual(Path(source).parent, self.output.parent)
                    self.assertEqual(Path(source).stat().st_mode & 0o777, 0o600)
                    self.assertEqual(self.output.read_text(encoding="utf-8"), "Previous view")
                    self.assertIn("An answer.", Path(source).read_text(encoding="utf-8"))
                    if fail:
                        raise OSError("Fake replace failure")
                    replace(source, destination)

                with mock.patch.dict(os.environ, self.environment(), clear=True), \
                        mock.patch.object(script["os"], "replace", side_effect=replace_view) as swap, \
                        mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                        mock.patch.object(stdout, "close"), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    status = script["main"](["view", "topic"])
                swap.assert_called_once()
                self.assertEqual(status, 1 if fail else 0, stderr.getvalue())
                if fail:
                    self.assertIn("Fake replace failure", stderr.getvalue())
                    self.assertEqual(self.output.read_text(encoding="utf-8"), "Previous view")
                else:
                    self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
                    self.assertIn("An answer.", self.output.read_text(encoding="utf-8"))
                self.assertEqual(list(self.directory.glob(".view.html.*")), [])

    def test_open_uses_platform_opener_and_failures_are_only_warnings(self):
        script = runpy.run_path(str(BATON))
        for platform, opener in (("darwin", "open"), ("linux", "xdg-open")):
            for error in (None, FileNotFoundError("Missing opener"),
                          subprocess.CalledProcessError(1, opener)):
                with self.subTest(platform=platform, error=error):
                    def open_view(argv, **kwargs):
                        self.assertTrue(self.output.is_file())
                        if error is not None:
                            raise error

                    with mock.patch.dict(os.environ, self.environment(), clear=True), \
                            mock.patch.object(script["sys"], "platform", platform), \
                            mock.patch.object(script["subprocess"], "run", side_effect=open_view) as launch, \
                            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                        status = script["main"](["view", "topic", "--open"])
                    self.assertEqual(status, 0, stderr.getvalue())
                    self.assertEqual(stdout.getvalue(), str(self.output) + "\n")
                    launch.assert_called_once_with([opener, str(self.output)], check=True,
                                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if error is None:
                        self.assertEqual(stderr.getvalue(), "")
                    else:
                        self.assertIn("warning: could not open view", stderr.getvalue())
        with mock.patch.dict(os.environ, self.environment(), clear=True), \
                mock.patch.object(script["subprocess"], "run") as launch, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(script["main"](["view", "topic"]), 0)
        launch.assert_not_called()


class ServeTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.write_config({"seats": {"codex": {"transport": "exec"}}})
        environment = mock.patch.dict(os.environ, self.environment(), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.script = runpy.run_path(str(BATON))
        self.server = self.script["WebScreen"](
            self.state, self.script["load_config"](), port=0,
            allow_hosts=["private.example.ts.net", "proxy.example:8443"], cwd=self.work,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.stop_children()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path, data=None, method=None, token=True, headers=None, raw=None):
        body = json.dumps(data).encode("utf-8") if data is not None else raw
        request_headers = {}
        if token:
            request_headers["Authorization"] = "Bearer " + self.server.token
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            try:
                connection.request(method or ("POST" if body is not None else "GET"), path,
                                   body=body, headers=request_headers)
            except BrokenPipeError:
                pass
            response = connection.getresponse()
            content = response.read().decode("utf-8")
            result = json.loads(content) if response.getheader("Content-Type").startswith("application/json") and content else content
            return response.status, result, dict(response.getheaders())
        finally:
            connection.close()

    def submit(self, **overrides):
        data = dict(tag="topic", to=["codex"], body="A question. 日本語\n", write=False)
        data.update(overrides)
        return self.request("/api/send", data)

    def raw_request(self, request):
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=1) as connection:
            connection.sendall(request)
            response = HTTPResponse(connection)
            response.begin()
            content = response.read()
            self.assertTrue(response.getheader("Content-Type").startswith("application/json"))
            return response.status, json.loads(content)

    def finished(self, tag="topic"):
        with self.server.send_lock:
            worker = self.server.sends[self.server.send_info(tag)[0]["id"]]["worker"]
        worker.join(timeout=8)
        self.assertFalse(worker.is_alive(), "Send did not finish")
        status, data, _ = self.request("/api/tag/" + tag)
        self.assertEqual(status, 200)
        self.assertFalse(data["running"])
        return data

    def wait_calls(self, count):
        deadline = time.monotonic() + 5
        while len(self.calls()) < count:
            self.assertLess(time.monotonic(), deadline, "Fake agent did not start")
            time.sleep(0.01)
        return self.calls()

    def test_token_required_on_every_api_route_and_root_contains_no_data(self):
        paths = [("GET", "/api/state"), ("GET", "/api/tag/topic"),
                 ("POST", "/api/send"), ("GET", "/api/missing"),
                 ("POST", "/api/state"), ("DELETE", "/api/tag/topic"), ("HEAD", "/api/state")]
        for method, path in paths:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                with self.subTest(method=method, path=path, headers=headers):
                    self.assertEqual(self.request(path, method=method, token=False, headers=headers)[0], 401)
        status, page, headers = self.request("/", token=False)
        self.assertEqual(status, 200)
        self.assertNotIn(self.server.token, page)
        self.assertNotIn(str(self.work), page)
        self.assertIn(self.script["COLOR_CSS"], page)
        self.assertIn("localStorage", page)
        self.assertNotIn("sessionStorage", page)
        self.assertIn("textContent", page)
        self.assertNotIn("innerHTML", page)
        panel = page.split('<section id="panel">', 1)[1].split('</main>', 1)[0]
        self.assertIn('id="notice"', panel)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Content-Security-Policy"],
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.assertEqual(self.request("/api/missing")[0], 404)

    def test_host_and_origin_checks_include_allow_hosts_and_real_port(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        for host in ("attacker.invalid", "127.0.0.1:1", "localhost", "private.example.ts.net.attacker.invalid"):
            self.assertEqual(self.request("/api/state", headers={"Host": host})[0], 403)
            self.assertEqual(self.request("/", headers={"Host": host})[0], 403)
        for host in ("localhost:" + str(self.server.server_port), "private.example.ts.net", "proxy.example:8443"):
            self.assertEqual(self.request("/api/state", headers={"Host": host})[0], 200)
        for origin in ("null", "https://attacker.invalid", "http://localhost:1", "http://[broken",
                       "https://private.example.ts.net/path"):
            self.assertEqual(self.request("/api/send", {}, headers={"Origin": origin})[0], 403)
        for origin in ("http://127.0.0.1:" + str(self.server.server_port), "https://private.example.ts.net",
                       "https://proxy.example:8443"):
            self.assertEqual(self.request("/api/send", {}, headers={"Origin": origin})[0], 400)

    def test_content_type_size_and_json_are_checked_before_sending(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded"):
            self.assertEqual(self.request("/api/send", {}, headers={"Content-Type": content_type})[0], 415)
        self.assertEqual(self.request("/api/send", method="POST")[0], 415)
        self.assertEqual(self.request("/api/send", method="POST", raw=b"",
                                     headers={"Content-Length": str(1024 * 1024 + 1)})[0], 413)
        for raw in (b"{", b"\xff", b"[]", b"null"):
            self.assertEqual(self.request("/api/send", raw=raw)[0], 400)
        self.assertEqual(self.request("/api/send", {}, headers={"Content-Type": "application/json; charset=utf-8"})[0], 400)
        self.assertEqual(self.calls(), [])

    def test_non_send_post_returns_404_without_reading_a_body(self):
        for path in ("/", "/api/state", "/api/tag/topic", "/api/missing"):
            for content_type, length in (("text/plain", 999999999), ("application/json", 16)):
                with self.subTest(path=path, content_type=content_type):
                    request = ("POST {} HTTP/1.1\r\nHost: localhost:{}\r\nAuthorization: Bearer {}\r\n"
                               "Content-Type: {}\r\nContent-Length: {}\r\n\r\n").format(
                                   path, self.server.server_port, self.server.token, content_type, length)
                    started = time.monotonic()
                    self.assertEqual(self.raw_request(request.encode("ascii"))[0], 404)
                    self.assertLess(time.monotonic() - started, 1)

    def test_missing_duplicate_hosts_and_absolute_form_targets(self):
        host = "localhost:{}".format(self.server.server_port)
        for hosts in ("", "Host: " + host + "\r\nHost: " + host + "\r\n"):
            request = "GET /api/state HTTP/1.1\r\n{}Authorization: Bearer {}\r\n\r\n".format(hosts, self.server.token)
            self.assertEqual(self.raw_request(request.encode("ascii"))[0], 403)
        for authority in (host, "attacker.invalid"):
            request = "GET http://{}/api/state HTTP/1.1\r\nHost: {}\r\nAuthorization: Bearer {}\r\n\r\n".format(
                authority, host, self.server.token)
            self.assertEqual(self.raw_request(request.encode("ascii"))[0], 400)

    def test_http_parser_errors_are_json(self):
        for request, expected in ((b"GET /api/state HTTP/2.0\r\n\r\n", 505),
                                  (b"GET /api/state HTTP/1.1\r\nX-Long: " + b"x" * 70000 + b"\r\n\r\n", 431)):
            with self.subTest(status=expected):
                status, data = self.raw_request(request)
                self.assertEqual(status, expected)
                self.assertIn("error", data)

    def test_long_integer_is_rejected_at_parse_time_and_fast(self):
        body = b'{"body":' + b"9" * (900 * 1024) + b'}'
        started = time.monotonic()
        with mock.patch.object(self.script["json"], "loads", wraps=json.loads) as loads:
            self.assertEqual(self.request("/api/send", raw=body)[0], 400)
        self.assertLess(time.monotonic() - started, 1)
        parsed = next(call for call in loads.call_args_list if call.args[0] == body)
        integer = parsed.kwargs["parse_int"]
        self.assertEqual(integer("9" * 32), int("9" * 32))
        self.assertEqual(integer("-" + "9" * 32), -int("9" * 32))
        for value in ("9" * 33, "-" + "9" * 33):
            with self.assertRaises(ValueError):
                integer(value)
        self.assertEqual(self.calls(), [])

    def test_slow_drip_headers_and_body_have_a_whole_request_deadline(self):
        self.server.request_timeout = 0.3
        for phase in ("headers", "body"):
            with self.subTest(phase=phase), \
                    socket.create_connection(("127.0.0.1", self.server.server_port), timeout=1) as connection:
                request = ("POST /api/send HTTP/1.1\r\nHost: localhost:{}\r\nAuthorization: Bearer {}\r\n"
                           "Content-Type: application/json\r\nContent-Length: 1000\r\n").format(
                               self.server.server_port, self.server.token)
                connection.sendall(request.encode("ascii") + (b"X-Slow: " if phase == "headers" else b"\r\n"))
                stopped = threading.Event()

                def drip():
                    while not stopped.wait(0.03):
                        try:
                            connection.sendall(b" ")
                        except OSError:
                            return

                feeder = threading.Thread(target=drip)
                feeder.start()
                started = time.monotonic()
                try:
                    response = HTTPResponse(connection)
                    response.begin()
                    self.assertEqual(response.status, 408)
                    self.assertIn("error", json.loads(response.read()))
                    self.assertLess(time.monotonic() - started, 0.9)
                finally:
                    stopped.set()
                    feeder.join(timeout=2)
        self.assertEqual(self.calls(), [])

    def test_socket_timeout_is_not_reported_as_a_state_error(self):
        handler = self.script["WebHandler"].__new__(self.script["WebHandler"])
        handler.server = self.server
        handler.command, handler.path = "POST", "/api/send"
        handler.headers = handler.MessageClass()
        for name, value in (("Host", "localhost:" + str(self.server.server_port)),
                            ("Authorization", "Bearer " + self.server.token),
                            ("Content-Type", "application/json"), ("Content-Length", "1")):
            handler.headers[name] = value
        handler.rfile = mock.Mock(read=mock.Mock(side_effect=socket.timeout("Timed out")))
        handler.respond = mock.Mock()
        handler.handle_route()
        handler.respond.assert_not_called()

    def test_concurrency_limit_closes_excess_connection_and_releases_slots(self):
        entered = threading.Event()
        release = threading.Event()
        count_lock = threading.Lock()
        count = 0
        original = self.script["WebHandler"].handle_route

        def blocked(handler):
            nonlocal count
            with count_lock:
                count += 1
                if count == 32:
                    entered.set()
            release.wait(timeout=5)
            original(handler)

        connections = []
        try:
            with mock.patch.object(self.script["WebHandler"], "do_GET", blocked):
                for _ in range(32):
                    connection = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=2)
                    connection.sendall(("GET / HTTP/1.1\r\nHost: localhost:{}\r\n\r\n".format(
                        self.server.server_port)).encode("ascii"))
                    connections.append(connection)
                self.assertTrue(entered.wait(timeout=3), "32 requests did not start")
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=1) as extra:
                    try:
                        self.assertEqual(extra.recv(1), b"")
                    except ConnectionResetError:
                        pass
                with count_lock:
                    self.assertEqual(count, 32)
                release.set()
                for connection in connections:
                    response = HTTPResponse(connection)
                    response.begin()
                    self.assertEqual(response.status, 200)
                    response.read()
        finally:
            release.set()
            for connection in connections:
                connection.close()
        self.assertEqual(self.request("/api/state")[0], 200)

    def test_bad_cwd_variants_return_json_400(self):
        plain_file = self.root / "plain-file"
        plain_file.write_text("x", encoding="utf-8")
        loop = self.root / "loop"
        loop.symlink_to(loop.name)
        for cwd in ("~baton_missing_" + uuid.uuid4().hex, "\udc80", "bad\npath", "bad\rpath",
                    "bad\x00path", str(plain_file), str(loop), "missing", "", 1):
            with self.subTest(cwd=repr(cwd)):
                status, data, headers = self.submit(cwd=cwd)
                self.assertEqual(status, 400)
                self.assertIsInstance(data["error"], str)
                self.assertTrue(headers["Content-Type"].startswith("application/json"))
        error = self.script["WebError"](400, "Invalid cwd: \udc80")
        with mock.patch.object(self.server, "start_send", side_effect=error):
            status, data, _ = self.submit()
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "Invalid cwd: ?")
        self.assertEqual(self.calls(), [])

    def test_unreadable_tag_does_not_hide_other_tags(self):
        self.assertEqual(self.submit()[0], 202)
        self.finished()
        messages = self.state / "broken" / "msgs"
        messages.mkdir(parents=True)
        (messages / "0001-me-codex.md").write_bytes(b"\xff")
        is_dir = Path.is_dir

        def unreadable(path):
            if path == messages:
                raise PermissionError("Tag cannot be read")
            return is_dir(path)

        for check in (is_dir, unreadable):
            with self.subTest(check=check.__name__), mock.patch.object(Path, "is_dir", check):
                status, data, _ = self.request("/api/state")
                self.assertEqual(status, 200)
                tags = {tag["name"]: tag for tag in data["tags"]}
                self.assertEqual(tags["topic"]["count"], 2)
                self.assertIn("error", tags["broken"])
        self.assertEqual(self.request("/api/tag/broken")[0], 400)

    def test_entries_are_cached_until_messages_directory_changes(self):
        self.assertEqual(self.submit()[0], 202)
        self.finished()
        with mock.patch.dict(self.server.entries.__func__.__globals__, {
            "load_entries": mock.Mock(side_effect=AssertionError("Unchanged messages were re-read")),
        }):
            self.assertEqual(self.request("/api/state")[0], 200)
            self.assertEqual(len(self.request("/api/tag/topic")[1]["entries"]), 2)
        (self.state / "topic" / "msgs" / "0003-me-codex.md").write_text("Next", encoding="utf-8")
        self.assertEqual(self.request("/api/state")[1]["tags"][0]["count"], 3)

    def test_stale_lock_reports_pid_status_and_path(self):
        lock = self.state / "topic" / ".lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text("2147483647\n", encoding="ascii")
        status, data, _ = self.submit()
        self.assertEqual(status, 409)
        self.assertIn("pid 2147483647 is dead", data["error"])
        self.assertIn(str(lock), data["error"])
        self.assertTrue(lock.is_dir())
        self.assertEqual(self.calls(), [])

    def test_invalid_tags_and_after_return_400(self):
        for tag in ("../outside", ".hidden", "a/b", "bad tag", "a" * 65, ""):
            with self.subTest(tag=tag):
                self.assertEqual(self.submit(tag=tag)[0], 400)
                encoded = self.script["urllib"].parse.quote(tag, safe="")
                self.assertEqual(self.request("/api/tag/" + encoded)[0], 400)
        for after in ("", "-1", "x", "1&after=2"):
            self.assertEqual(self.request("/api/tag/topic?after=" + after)[0], 400)
        self.assertEqual(self.calls(), [])

    def test_send_validation_and_write_requires_one_target(self):
        for overrides in (dict(to=[]), dict(to="codex"), dict(to=[1]), dict(to=["missing"]),
                          dict(to=["codex", "codex"]), dict(to=["me"]), dict(body=" "), dict(body=1),
                          dict(body="\ud800"), dict(write="yes"), dict(write=True, to=["codex", "claude"]),
                          dict(force=True), dict(cwd="missing"), dict(cwd=1), dict(cwd="bad\x00path")):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.submit(**overrides)[0], 400)
        self.assertEqual(self.calls(), [])

    def test_me_is_reserved_and_requires_the_serve_child_guard(self):
        self.assert_failed(self.send(sender="me"), "Unknown seat 'me'")
        self.assert_failed(self.send(target="me"), "reserved")
        self.write_config({"seats": {"me": {"adapter": "claude"}}})
        self.assert_failed(self.cli("seats"), "reserved")
        self.write_config({"seats": {"codex": {"transport": "exec"}}})
        for value in ("", "1"):
            self.assert_failed(self.send(sender="me", env={"BATON_SERVE_CHILD": "1", "BATON_ACTIVE": value}),
                               "Recursion guard")
        self.assertNotIn("BATON_ACTIVE", os.environ)
        injected = {"BATON_SERVE_CHILD": "1"}
        with mock.patch.dict(os.environ, injected):
            child = self.script["child_env"]({"env": injected})
        for name in injected:
            self.assertNotIn(name, child)

    def test_serve_child_guard_is_set_and_removed_before_agents_run(self):
        with mock.patch.object(self.script["subprocess"], "Popen", wraps=subprocess.Popen) as launch:
            self.assertEqual(self.submit()[0], 202)
            self.finished()
        child = launch.call_args.kwargs
        self.assertEqual(child["env"]["BATON_SERVE_CHILD"], "1")
        call = self.calls()[0]
        self.assertEqual(call["serve_env"], {})

    def test_fake_agent_send_end_to_end_and_me_in_log_list_and_view(self):
        status, accepted, _ = self.submit(tag="#topic")
        self.assertEqual(status, 202)
        data = self.finished()
        self.assertEqual(data["sends"][0]["id"], accepted["id"])
        self.assertEqual(data["sends"][0]["error"], "")
        self.assertEqual([entry["sender"] for entry in data["entries"]], ["me", "codex"])
        call = self.calls()[0]
        self.assertIn("[baton #topic] request from me", call["stdin"])
        self.assertIn("being consulted through baton by me", call["stdin"])
        self.assertEqual(call["env"]["BATON_ACTIVE"], "1")
        self.assertEqual(call["cwd"], str(self.work))
        self.assertEqual(self.value("seen/codex"), "1")
        for folder in ("seen", "read", "last_to", "sessions"):
            self.assertFalse((self.state / "topic" / folder / "me").exists())
        self.assertEqual(data["last_targets"], ["codex"])
        self.assertNotIn("BATON_ACTIVE", os.environ)
        self.assertEqual(self.request("/api/state")[1]["tags"][0]["count"], 2)
        for args in (("log", "topic"), ("list",), ("view", "topic")):
            result = self.cli(*args)
            self.assert_ok(result)
            if args[0] == "log":
                self.assertIn("me → codex", result.stdout)
        self.assertIn("me", (self.state / "topic" / "view.html").read_text(encoding="utf-8"))
        self.assertEqual(self.submit(tag="-valid")[0], 202)
        self.assertEqual(self.finished("-valid")["sends"][0]["error"], "")

    def test_fan_out_running_targets_conflict_and_shared_round_grouping(self):
        os.environ["BATON_FAKE_DELAY"] = "0.5"
        self.assertEqual(self.submit(to=["codex", "claude"])[0], 202)
        self.assertEqual(self.submit()[0], 409)
        self.wait_calls(2)
        data = self.request("/api/tag/topic")[1]
        self.assertEqual(data["running"][0]["to"], ["codex", "claude"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertTrue(self.request("/api/state")[1]["tags"][0]["running"])
        data = self.finished()
        self.assertEqual(data["rounds"], [{"request": 1, "replies": [2, 3]}])
        self.assertEqual(data["last_targets"], ["codex", "claude"])
        document = self.script["render_view"]("topic", self.state / "topic")
        self.assertEqual(len(ViewHTML(document).by_class("replies")), 1)
        self.assertEqual(data["colors"]["me"], 0)
        self.assertEqual(data["colors"]["codex"], 1)

    def test_new_tag_cwd_default_override_and_existing_tag_rejection(self):
        alternate = self.root / "alternate"
        alternate.mkdir()
        self.assertEqual(self.submit(cwd=str(alternate), write=True)[0], 202)
        self.finished()
        self.assertEqual(self.calls()[0]["cwd"], str(alternate))
        self.assertIn("workspace-write", self.calls()[0]["argv"])
        self.assertEqual(self.submit(cwd=str(self.work))[0], 400)
        self.assertEqual(self.submit()[0], 202)
        self.assertEqual(len(self.finished()["sends"]), 2)
        self.assertEqual(self.calls()[-1]["cwd"], str(alternate))
        self.assertEqual(self.submit(tag="default")[0], 202)
        self.finished("default")
        self.assertEqual(self.calls()[-1]["cwd"], str(self.work))

    def test_failed_first_send_keeps_cwd_for_retry_without_a_phantom_tag(self):
        alternate = self.root / "alternate"
        alternate.mkdir()
        os.environ["BATON_FAKE_EXIT"] = "7"
        self.assertEqual(self.submit(cwd=str(alternate))[0], 202)
        data = self.finished()
        self.assertEqual(data["cwd"], str(alternate))
        self.assertEqual(data["sends"][0]["cwd"], str(alternate))
        self.assertFalse(data["exists"])
        self.assert_clean_failure()
        self.assertEqual(self.request("/api/state")[1]["tags"], [])
        del os.environ["BATON_FAKE_EXIT"]
        self.assertEqual(self.submit()[0], 202)
        self.assertEqual(self.finished()["cwd"], str(alternate))
        self.assertEqual([call["cwd"] for call in self.calls()], [str(alternate)] * 2)
        self.assertEqual(self.value("cwd"), str(alternate))
        self.assertEqual([tag["name"] for tag in self.request("/api/state")[1]["tags"]], ["topic"])

    def test_stderr_tail_and_secret_guard_failures_are_surfaced(self):
        os.environ.update(BATON_FAKE_EXIT="7", BATON_FAKE_STDERR="Fake failure detail.\n")
        self.assertEqual(self.submit()[0], 202)
        data = self.finished()
        self.assertIn("Fake failure detail.", data["sends"][0]["error"])
        self.assertEqual(data["entries"], [])
        self.assert_clean_failure()
        secret = "sk" + "-" + "FAKE" + uuid.uuid4().hex
        self.assertEqual(self.submit(body=secret)[0], 202)
        data = self.finished()
        self.assertIn("Secret guard", data["sends"][0]["error"])
        self.assertNotIn(secret, data["sends"][0]["error"])
        self.assertEqual(len(self.calls()), 1)

    def test_after_and_hostile_text_are_returned_verbatim_as_json(self):
        hostile = '<script>alert("x" & \'y\')</script>\n```\n' + "x" * 2000 + '\n```\n日本語'
        os.environ["BATON_FAKE_REPLY"] = hostile
        self.assertEqual(self.submit(body=hostile)[0], 202)
        data = self.finished()
        self.assertEqual([entry["text"] for entry in data["entries"]], [hostile, hostile])
        status, data, headers = self.request("/api/tag/topic?after=1")
        self.assertEqual(status, 200)
        self.assertEqual([entry["number"] for entry in data["entries"]], [2])
        self.assertEqual(data["entries"][0]["text"], hostile)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(self.request("/api/tag/topic?after=2")[1]["entries"], [])

    def test_token_is_only_in_memory_and_never_in_child_env_or_argv(self):
        self.assertEqual(len(bytes.fromhex(self.server.token)), 32)
        with mock.patch.object(self.script["subprocess"], "Popen", wraps=subprocess.Popen) as launch:
            self.assertEqual(self.submit()[0], 202)
            self.finished()
        self.assertNotIn(self.server.token, json.dumps(launch.call_args.kwargs["env"]))
        self.assertNotIn(self.server.token, json.dumps(launch.call_args.args[0]))
        self.assertNotIn(self.server.token, json.dumps(self.calls()))
        self.assertFalse((self.state / ".serve-token").exists())
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.server.token.encode("ascii"), path.read_bytes(), str(path))

    def test_restart_rejects_old_token(self):
        old_token, port = self.server.token, self.server.server_port
        self.stop_server()
        self.server = self.script["WebScreen"](self.state, self.script["load_config"](), port=port, cwd=self.work)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.assertNotEqual(old_token, self.server.token)
        self.assertEqual(self.request("/api/state", headers={"Authorization": "Bearer " + old_token})[0], 401)
        self.assertEqual(self.request("/api/state")[0], 200)

    def test_shutdown_stops_every_send_and_agent_and_removes_pending_requests(self):
        os.environ["BATON_FAKE_DELAY"] = "60"
        handlers = {signum: signal.getsignal(signum) for signum in self.script["INTERRUPT_SIGNALS"]}
        try:
            for signum in handlers:
                signal.signal(signum, signal.SIG_IGN)
            self.assertEqual(self.submit(to=["codex", "claude"])[0], 202)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        calls = self.wait_calls(2)
        started = time.monotonic()
        self.server.stop_children()
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse(self.server.send_info("topic")[0]["running"])
        self.assert_clean_failure()
        for call in calls:
            with self.assertRaises(ProcessLookupError):
                os.kill(call["pid"], 0)

    def test_shutdown_sigkills_a_child_ignoring_sigterm_after_the_grace_period(self):
        ready = self.root / "ready"
        child = self.root / "stubborn.py"
        child.write_text(
            "import os, signal, sys, time\nfrom pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "sys.stdin.buffer.read()\ntime.sleep(60)\n", encoding="utf-8")
        launch = subprocess.Popen

        def stubborn(argv, **kwargs):
            return launch([sys.executable, str(child), str(ready)], **kwargs)

        self.assertEqual(self.server.shutdown_grace, 5)
        self.server.shutdown_grace = 0.2
        with mock.patch.object(self.script["subprocess"], "Popen", side_effect=stubborn):
            self.assertEqual(self.submit()[0], 202)
        deadline = time.monotonic() + 5
        while not ready.exists():
            self.assertLess(time.monotonic(), deadline, "Stubborn child did not start")
            time.sleep(0.01)
        signals = []
        killpg = os.killpg

        def record_signal(pid, signum):
            signals.append((pid, signum, time.monotonic()))
            killpg(pid, signum)

        item = next(iter(self.server.sends.values()))
        with mock.patch.object(self.script["os"], "killpg", side_effect=record_signal):
            stopper = threading.Thread(target=self.server.stop_children)
            stopper.start()
            try:
                stopper.join(timeout=2)
                self.assertFalse(stopper.is_alive(), "Shutdown did not escalate after the grace period")
            finally:
                if stopper.is_alive():
                    killpg(item["process"].pid, signal.SIGKILL)
                    stopper.join(timeout=3)
        self.assertEqual([item[1] for item in signals], [signal.SIGTERM, signal.SIGKILL])
        self.assertGreaterEqual(signals[1][2] - signals[0][2], self.server.shutdown_grace)
        self.assertEqual(item["process"].returncode, -signal.SIGKILL)
        self.assertFalse(item["worker"].is_alive())

    def test_child_does_not_inherit_ignored_signals_before_python_startup(self):
        launch = subprocess.Popen

        def delayed(argv, **kwargs):
            code = ("import runpy, sys, time; time.sleep(0.5); sys.argv = sys.argv[1:]; "
                    "runpy.run_path(sys.argv[0], run_name='__main__')")
            return launch([argv[0], "-c", code] + argv[1:], **kwargs)

        handler = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            with mock.patch.object(self.script["subprocess"], "Popen", side_effect=delayed):
                self.assertEqual(self.submit()[0], 202)
        finally:
            signal.signal(signal.SIGTERM, handler)
        started = time.monotonic()
        try:
            self.server.stop_children()
            self.assertLess(time.monotonic() - started, 1)
            item = next(iter(self.server.sends.values()))
            self.assertEqual(item["process"].returncode, -signal.SIGTERM)
            self.assertEqual(self.calls(), [])
        finally:
            for call in self.calls():
                try:
                    os.killpg(call["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_cli_recursion_guard_port_in_use_and_invalid_options_are_normal_errors(self):
        for value in ("", "1"):
            self.assert_failed(self.cli("serve", "--port", "0", env={"BATON_ACTIVE": value}), "Recursion guard")
        self.assert_failed(self.cli("serve", "--port", str(self.server.server_port)), "Address already in use")
        for args in (("--port", "-1"), ("--port", "65536"), ("--allow-host", "https://example.invalid"),
                     ("--allow-host", "[broken")):
            result = self.cli("serve", *args)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_cli_start_line_is_flushed_and_signals_stop_children_cleanly(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signum):
                process = subprocess.Popen([sys.executable, str(BATON), "serve", "--port", "0"],
                                           cwd=str(self.work), env=self.environment({"BATON_FAKE_DELAY": "60"}),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 5)[0], "Start line was not flushed")
                    line = process.stdout.readline().decode("utf-8").strip()
                    self.assertIn("http://127.0.0.1:", line)
                    url = self.script["urllib"].parse.urlsplit(line.split()[-1])
                    token = url.fragment.removeprefix("t=")
                    self.assertEqual(len(bytes.fromhex(token)), 32)
                    self.assertNotEqual(token, self.server.token)
                    connection = HTTPConnection("127.0.0.1", url.port, timeout=5)
                    count = len(self.calls())
                    connection.request("POST", "/api/send", json.dumps(dict(tag="signal", to=["codex"], body="Wait.")),
                                       {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 202)
                    response.read()
                    connection.close()
                    call = self.wait_calls(count + 1)[-1]
                    process.send_signal(signum)
                    stdout, stderr = process.communicate(timeout=8)
                    self.assertEqual(process.returncode, 0, stderr.decode("utf-8"))
                    self.assertNotIn(b"Traceback", stderr)
                    self.assert_clean_failure("signal")
                    with self.assertRaises(ProcessLookupError):
                        os.kill(call["pid"], 0)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=8)

    def test_serve_open_option_is_removed(self):
        self.assert_failed(self.cli("serve", "--open"), "unrecognized arguments: --open")


class InstallerTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.opencode = Path(self.env["XDG_CONFIG_HOME"]) / "opencode"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        for source in (INSTALL, BATON):
            shutil.copy2(source, self.checkout / source.name)
        shutil.copytree(ROOT / "skills", self.checkout / "skills")

    def install(self, *args, env=None, script=None):
        return self.run_command(["bash", script or self.checkout / "install.sh"] + list(args), env=env)

    def test_install_repeat_and_uninstall_against_temp_home(self):
        for name in (".claude", ".codex"):
            (self.home / name).mkdir()
        self.opencode.mkdir(parents=True)
        result = self.install()
        self.assert_ok(result)
        links = {
            self.home / ".local" / "bin" / "baton": self.checkout / "baton",
            self.home / ".claude" / "skills" / "baton": self.checkout / "skills" / "claude",
            self.home / ".codex" / "skills" / "baton": self.checkout / "skills" / "codex",
            self.opencode / "skills" / "baton": self.checkout / "skills" / "opencode",
        }
        for destination, source in links.items():
            self.assertTrue(destination.is_symlink())
            self.assertEqual(os.readlink(str(destination)), str(source))
            self.assertIn(str(destination), result.stdout)
        self.assert_ok(self.run_command([self.home / ".local" / "bin" / "baton", "--help"]))
        self.assert_ok(self.install())
        self.assert_ok(self.install("--uninstall"))
        for destination in links:
            self.assertFalse(destination.is_symlink())
            self.assertTrue(destination.parent.is_dir())
        self.assert_ok(self.install("--uninstall"))

    def test_all_destination_roots_are_overridable(self):
        binary = self.root / "custom bin"
        claude = self.root / "custom claude"
        codex = self.root / "custom codex"
        xdg = self.root / "custom xdg"
        claude.mkdir()
        codex.mkdir()
        (xdg / "opencode").mkdir(parents=True)
        env = {"BATON_BIN_DIR": binary, "BATON_CLAUDE_DIR": claude, "BATON_CODEX_DIR": codex,
               "XDG_CONFIG_HOME": xdg}
        self.assert_ok(self.install(env=env))
        paths = (binary / "baton", claude / "skills" / "baton", codex / "skills" / "baton",
                 xdg / "opencode" / "skills" / "baton")
        for path in paths:
            self.assertTrue(path.is_symlink())
        self.assertEqual(list(self.home.iterdir()), [])
        self.assert_ok(self.install("--uninstall", env=env))
        for path in paths:
            self.assertFalse(path.is_symlink())

    def test_opencode_defaults_to_home_config_when_xdg_is_unset_or_empty(self):
        opencode = self.home / ".config" / "opencode"
        opencode.mkdir(parents=True)
        destination = opencode / "skills" / "baton"
        for value in (None, ""):
            with self.subTest(xdg=value):
                env = {"XDG_CONFIG_HOME": value}
                self.assert_ok(self.install(env=env))
                self.assertEqual(destination.resolve(), self.checkout / "skills" / "opencode")
                self.assertFalse(self.opencode.exists())
                self.assert_ok(self.install("--uninstall", env=env))
                self.assertFalse(destination.is_symlink())

    def test_missing_agent_roots_are_skipped(self):
        result = self.install()
        self.assert_ok(result)
        self.assertIn("directory missing", result.stdout)
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse(self.opencode.exists())
        self.assertTrue((self.home / ".local" / "bin" / "baton").is_symlink())

    def test_non_symlink_files_and_directories_are_preserved(self):
        binary = self.home / ".local" / "bin" / "baton"
        binary.parent.mkdir(parents=True)
        binary.write_text("Keep this executable.", encoding="utf-8")
        claude = self.home / ".claude" / "skills" / "baton"
        claude.mkdir(parents=True)
        (claude / "SKILL.md").write_text("Keep this skill.", encoding="utf-8")
        codex = self.home / ".codex" / "skills" / "baton"
        codex.parent.mkdir(parents=True)
        codex.write_text("Keep this file.", encoding="utf-8")
        opencode = self.opencode / "skills" / "baton"
        opencode.mkdir(parents=True)
        (opencode / "SKILL.md").write_text("Keep this OpenCode skill.", encoding="utf-8")
        result = self.install()
        self.assert_ok(result)
        self.assertEqual(result.stdout.count("skipped (exists)"), 4)
        self.assert_ok(self.install("--uninstall"))
        self.assertEqual(binary.read_text(), "Keep this executable.")
        self.assertEqual((claude / "SKILL.md").read_text(), "Keep this skill.")
        self.assertEqual(codex.read_text(), "Keep this file.")
        self.assertEqual((opencode / "SKILL.md").read_text(), "Keep this OpenCode skill.")

    def test_install_and_uninstall_keep_foreign_symlinks_including_broken_links(self):
        foreign = self.root / "foreign-target"
        foreign.write_text("Keep this foreign file.", encoding="utf-8")
        destinations = (
            self.home / ".local" / "bin" / "baton",
            self.home / ".claude" / "skills" / "baton",
            self.home / ".codex" / "skills" / "baton",
            self.opencode / "skills" / "baton",
        )
        targets = (foreign, self.root / "foreign-missing-target", self.root / "checkout-foreign" / "baton",
                   self.root / "foreign-missing-skill")
        for destination, target in zip(destinations, targets):
            destination.parent.mkdir(parents=True)
            destination.symlink_to(target)
        result = self.install()
        self.assert_ok(result)
        self.assertEqual(result.stdout.count("skipped (exists)"), 4)
        self.assert_ok(self.install("--uninstall"))
        for destination, target in zip(destinations, targets):
            self.assertTrue(destination.is_symlink())
            self.assertEqual(os.readlink(str(destination)), str(target))
        self.assertEqual(foreign.read_text(encoding="utf-8"), "Keep this foreign file.")

    def test_install_replaces_relative_owned_links_even_with_different_or_missing_targets(self):
        destinations = {
            self.home / ".local" / "bin" / "baton": self.checkout / "baton",
            self.home / ".claude" / "skills" / "baton": self.checkout / "skills" / "claude",
            self.home / ".codex" / "skills" / "baton": self.checkout / "skills" / "codex",
            self.opencode / "skills" / "baton": self.checkout / "skills" / "opencode",
        }
        for destination in destinations:
            destination.parent.mkdir(parents=True)
            destination.symlink_to(os.path.relpath(self.checkout / "missing-owned-target", destination.parent))
        self.assert_ok(self.install())
        for destination, source in destinations.items():
            self.assertEqual(os.readlink(str(destination)), str(source))
        self.assert_ok(self.install("--uninstall"))
        for destination in destinations:
            self.assertFalse(destination.is_symlink())

    def test_missing_sources_are_skipped_and_owned_broken_links_are_uninstalled(self):
        checkout = self.root / "incomplete-checkout"
        checkout.mkdir()
        script = checkout / "install.sh"
        script.write_bytes(INSTALL.read_bytes())
        executable = checkout / "baton"
        executable.write_text("An installer fixture.", encoding="utf-8")
        for name in (".claude", ".codex"):
            (self.home / name).mkdir()
        self.opencode.mkdir(parents=True)
        result = self.install(script=script)
        self.assert_ok(result)
        self.assertEqual(result.stdout.count("source missing"), 3)
        executable.unlink()
        destination = self.home / ".local" / "bin" / "baton"
        self.assertTrue(destination.is_symlink())
        self.assert_ok(self.install("--uninstall", script=script))
        self.assertFalse(destination.is_symlink())

    def test_installer_usage_error_does_not_mutate_home(self):
        self.assertEqual(self.install("--invalid").returncode, 1)
        self.assertEqual(self.install("--uninstall", "extra").returncode, 1)
        self.assert_ok(self.install("--help"))
        self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
