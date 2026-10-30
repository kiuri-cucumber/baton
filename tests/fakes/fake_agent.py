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
            for name in ("BATON_ACTIVE", "CLAUDECODE", "BATON_TEST_ENV", "DSH_PERMISSION_MODE")
        },
    }
    if agent == "dsh":
        record["executable"] = sys.argv[0]
        record["patches"] = [
            {"path": args[index + 1], "text": Path(args[index + 1]).read_text(encoding="utf-8")}
            for index, arg in enumerate(args) if arg == "--patch"
        ]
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
    if exit_code and agent not in ("opencode", "dsh"):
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
    elif agent == "opencode":
        if os.environ.get("BATON_FAKE_NO_OUTPUT"):
            return exit_code
        session_id = args[args.index("--session") + 1] if "--session" in args else os.environ["BATON_FAKE_SESSION"]

        def emit(event_type, **fields):
            event = dict(type=event_type, **fields)
            if not os.environ.get("BATON_FAKE_NO_SESSION"):
                event["sessionID"] = session_id
            print(json.dumps(event))

        def text(message_id, value):
            emit("text", part={"messageID": message_id, "type": "text", "text": value})

        print("A non-JSON diagnostic on stdout")
        print("{")
        emit("step_start")
        text("msg_narration", "I will inspect the files.\n")
        emit("tool_use", part={"messageID": "msg_narration", "type": "tool", "tool": "read"})
        emit("step_finish")
        emit("step-start")
        middle = len(reply) // 2
        text("msg_final", reply[:middle])
        text("msg_final", reply[middle:])
        emit("tool", part={"messageID": "msg_final", "type": "tool", "text": "A tool result."})
        emit("step-finish")
        if "BATON_FAKE_ERROR" in os.environ:
            emit("error", error={"type": "provider.no-route", "message": os.environ["BATON_FAKE_ERROR"]})
    elif agent == "dsh":
        def emit(event_type, **fields):
            print(json.dumps(dict(type=event_type, **fields)))

        if not os.environ.get("BATON_FAKE_NO_SESSION"):
            session_id = args[args.index("--session-id") + 1] if "--session-id" in args else os.environ["BATON_FAKE_SESSION"]
            emit("session", sessionId=session_id, cwd=os.getcwd())
            if "BATON_FAKE_LATER_SESSION" in os.environ:
                emit("session", sessionId=os.environ["BATON_FAKE_LATER_SESSION"])
        emit("status", phase="turn_start", sessionId="ignore-this-non-session-id")
        emit("status", phase="step_start")
        emit("thinking", text="I will inspect the files.")
        emit("text", text="Earlier narration.")
        emit("tool_call", name="read")
        emit("tool_result", text="A tool result.")
        emit("status", phase="step_end")
        emit("status", phase="turn_end")
        if "BATON_FAKE_ERROR" in os.environ:
            emit("error", message=os.environ["BATON_FAKE_ERROR"])
        if "BATON_FAKE_EARLIER_FINAL" in os.environ:
            emit("final", text=os.environ["BATON_FAKE_EARLIER_FINAL"])
        if not os.environ.get("BATON_FAKE_NO_OUTPUT"):
            emit("final", text=reply)
    else:
        sys.stdout.buffer.write(reply.encode("utf-8"))
    return exit_code
