"""Offline CLI behavior controlled entirely by the test environment."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main():
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    record = {
        "agent": agent,
        "argv": args,
        "stdin": prompt,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "env": {
            name: os.environ.get(name)
            for name in ("BATON_ACTIVE", "CLAUDECODE", "BATON_TEST_ENV")
        },
    }
    helper_mode = os.environ.get("BATON_FAKE_HELPER")
    if helper_mode:
        helper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, start_new_session=(helper_mode == "detached"),
        )
        record["helper_pid"] = helper.pid
    with open(os.environ["BATON_FAKE_RECORD"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
        stream.flush()
    sys.stderr.write(os.environ.get("BATON_FAKE_STDERR", ""))
    sys.stderr.flush()
    time.sleep(float(os.environ.get("BATON_FAKE_DELAY", "0")))
    exit_code = int(os.environ.get("BATON_FAKE_EXIT", "0"))
    if exit_code:
        return exit_code
    reply = os.environ.get("BATON_FAKE_REPLY", "A canned reply.\n")
    if agent == "codex":
        print("A non-JSON diagnostic on stdout")
        if not os.environ.get("BATON_FAKE_NO_SESSION"):
            session_id = args[2] if args[:2] == ["exec", "resume"] else os.environ["BATON_FAKE_SESSION"]
            print(json.dumps({"type": "thread.started", "thread_id": session_id}))
            print(json.dumps({"type": "ignored", "thread_id": "ignore-this-later-id"}))
        if not os.environ.get("BATON_FAKE_NO_OUTPUT"):
            Path(args[args.index("-o") + 1]).write_bytes(reply.encode("utf-8"))
        print(json.dumps({"type": "turn.completed"}))
    else:
        sys.stdout.buffer.write(reply.encode("utf-8"))
    return 0
