"""Offline CLI behavior controlled entirely by the test environment."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid


def record_call(prompt):
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    record = {
        "agent": agent,
        "argv": args,
        "stdin": prompt,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "isatty": [sys.stdin.isatty(), sys.stdout.isatty()],
        "env": {
            name: os.environ.get(name)
            for name in ("BATON_ACTIVE", "CLAUDECODE", "BATON_TEST_ENV", "DSH_PERMISSION_MODE")
        },
        "serve_env": {name: value for name, value in os.environ.items() if name.startswith("BATON_SERVE_")},
        "baton_env": {name: value for name, value in os.environ.items() if name.startswith("BATON_")},
    }
    if agent == "dsh":
        record["executable"] = sys.argv[0]
        record["patches"] = [
            {"path": args[index + 1], "text": Path(args[index + 1]).read_text(encoding="utf-8")}
            for index, arg in enumerate(args) if arg == "--patch"
        ]
    helper_mode = os.environ.get("BATON_FAKE_HELPER")
    if helper_mode:
        record["helper_lock"] = str(Path(os.environ["BATON_FAKE_RECORD"]).with_name(
            "helper-{}.lock".format(os.getpid())))
        with open(record["helper_lock"], "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            helper = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL, start_new_session=(helper_mode == "detached"),
                pass_fds=(lock.fileno(),),
            )
        record["helper_pid"] = helper.pid
    with open(os.environ["BATON_FAKE_RECORD"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
        stream.flush()
    sys.stderr.write(os.environ.get("BATON_FAKE_STDERR", ""))
    sys.stderr.flush()


def main():
    agent = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if agent == "claude" and args[:1] == ["--desktop"]:
        record_call("")
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return 9
        sys.stdout.buffer.write(b"x" * int(os.environ.get("BATON_FAKE_DESKTOP_OUTPUT", "0")))
        sys.stdout.buffer.flush()
        time.sleep(float(os.environ.get("BATON_FAKE_DELAY", "0")))
        return int(os.environ.get("BATON_FAKE_EXIT", "0"))
    prompt = sys.stdin.buffer.read().decode("utf-8")
    record_call(prompt)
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


def app_server():
    mode = os.environ.get("BATON_FAKE_CODEX_MODE", "")
    busy = False
    thread_id = None
    turn_id = "turn-" + uuid.uuid4().hex

    def emit(message):
        sys.stdout.buffer.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()

    def receive():
        if mode == "duplex":
            data = bytearray()
            while not data.endswith(b"\n"):
                chunk = sys.stdin.buffer.read1(4096)
                if not chunk:
                    raise EOFError
                data.extend(chunk)
                emit({"method": "progress", "params": {"text": "x" * 16384}})
                time.sleep(0.001)
            message = json.loads(data)
        else:
            message = json.loads(sys.stdin.buffer.readline())
        path = os.environ.get("BATON_FAKE_RPC_RECORD")
        if path:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"pid": os.getpid(), "message": message}) + "\n")
        return message

    def respond(message, result=None, error=None):
        emit({"method": "thread/updated", "params": {"threadId": "unrelated"}})
        emit({"method": "item/updated", "params": {"item": {"type": "tool"}}})
        if mode == "unrelated_null_params":
            emit({"method": "progress", "params": None})
        if mode == "server_request" and message["method"] == "initialize":
            emit({"id": "server-initialize", "method": "unknown/request", "params": None})
            answer = receive()
            if answer.get("id") != "server-initialize" or answer.get("error", {}).get("code") != -32601:
                raise ValueError("Server request was not rejected")
        emit(dict(id=message["id"], **({"error": error} if error else {"result": result or {}})))

    def item(text, phase=None):
        value = {"type": "agentMessage", "text": text}
        if phase is not None:
            value["phase"] = phase
        emit({"method": "item/completed", "params": {
            "threadId": thread_id, "turnId": turn_id, "item": value,
        }})

    while True:
        try:
            message = receive()
        except (ValueError, EOFError):
            return 0
        method = message.get("method")
        if "id" not in message:
            continue
        if mode == "rpc_error" and method == os.environ.get("BATON_FAKE_RPC_ERROR_METHOD", "thread/start"):
            respond(message, error={"code": -32600, "message": os.environ.get("BATON_FAKE_ERROR", "RPC rejected")})
        elif method == "thread/resume" and mode == "active_writer":
            busy = True
            respond(message, error={"code": -32600, "message": "thread already has an active writer"})
        elif method == "thread/start":
            session = os.environ.get("BATON_FAKE_NEW_SESSION", str(uuid.uuid4())) if busy else os.environ["BATON_FAKE_SESSION"]
            thread_id = session
            thread = {"source": "vscode"}
            if not os.environ.get("BATON_FAKE_NO_SESSION"):
                thread["id"] = session
            respond(message, {"thread": thread})
        elif method == "thread/resume":
            thread_id = message["params"]["threadId"]
            respond(message, {"thread": {"id": message["params"]["threadId"], "source": "vscode"}})
        elif method == "turn/start":
            record_call(message["params"]["input"][0]["text"])
            malformed = os.environ.get("BATON_FAKE_MALFORMED")
            if malformed in ("rpc_error", "rpc_message", "result", "turn_result"):
                payload = {
                    "rpc_error": {"error": None},
                    "rpc_message": {"error": {"message": None}},
                    "result": {"result": None},
                    "turn_result": {"result": {"turn": None}},
                }[malformed]
                emit(dict(id=message["id"], **payload))
                continue
            early = os.environ.get("BATON_FAKE_EARLY_EVENTS")
            if not early:
                respond(message, {"turn": {"id": turn_id}})
            time.sleep(float(os.environ.get("BATON_FAKE_DELAY", "0")))
            exit_code = int(os.environ.get("BATON_FAKE_EXIT", "0"))
            if exit_code:
                return exit_code
            if mode == "hang":
                time.sleep(60)
            if malformed:
                payload = {
                    "params_null": {"method": "item/completed", "params": None},
                    "params_list": {"method": "item/completed", "params": [1]},
                    "params_string": {"method": "error", "params": "invalid"},
                    "item": {"method": "item/completed", "params": {"item": None}},
                    "turn": {"method": "turn/completed", "params": {"turn": None}},
                    "error": {"method": "error", "params": {"error": None}},
                    "message": {"method": "error", "params": {"error": {"message": None}}},
                }[malformed]
                if isinstance(payload["params"], dict):
                    payload["params"].update(threadId=thread_id, turnId=turn_id)
                emit(payload)
                continue
            if mode.startswith("foreign_"):
                event = os.environ["BATON_FAKE_FOREIGN_EVENT"]
                params = {"threadId": thread_id, "turnId": turn_id}
                if mode == "foreign_thread":
                    params["threadId"] = "other-thread"
                elif mode == "foreign_turn":
                    params["turnId"] = "other-turn"
                if event == "item/completed":
                    item("A canned reply.\n", "final_answer")
                    params["item"] = {"type": "agentMessage", "phase": "final_answer", "text": "Foreign reply"}
                elif event == "turn/completed":
                    params["turn"] = {"id": "other-turn" if mode == "foreign_nested_turn" else turn_id,
                                      "status": "completed"}
                else:
                    params["error"] = {"message": "Foreign error"}
                    params["willRetry"] = False
                emit({"method": event, "params": params})
            if mode == "server_request":
                emit({"id": "server-request", "method": "item/tool/call", "params": {}})
                answer = receive()
                if answer.get("id") != "server-request" or answer.get("error", {}).get("code") != -32601:
                    return 9
            if mode in ("retry", "error"):
                emit({"method": "error", "params": {
                    "threadId": thread_id, "turnId": turn_id,
                    "willRetry": mode == "retry", "error": {"message": os.environ.get("BATON_FAKE_ERROR", "Turn error")},
                }})
            if mode == "invalid_utf8":
                sys.stdout.buffer.write(b"\xff\n")
                sys.stdout.buffer.flush()
                continue
            if mode == "invalid_json":
                print("{", flush=True)
                continue
            if mode == "non_object":
                emit([])
                continue
            if mode == "non_final":
                item("Earlier narration.", "commentary")
                item("Earlier final.", "final_answer")
            elif mode == "no_phase":
                item("Earlier message without a phase.")
            reply = os.environ.get("BATON_FAKE_REPLY", "A canned reply.\n")
            if "BATON_FAKE_LARGE_REPLY" in os.environ:
                reply = "答" * int(os.environ["BATON_FAKE_LARGE_REPLY"])
            if not os.environ.get("BATON_FAKE_NO_OUTPUT") and not (
                mode.startswith("foreign_") and os.environ["BATON_FAKE_FOREIGN_EVENT"] == "item/completed"
            ):
                item(reply, None if mode == "no_phase" else "final_answer")
            if mode == "non_final":
                item("Later narration.", "commentary")
            if mode == "eof":
                return 0
            error = {"message": os.environ.get("BATON_FAKE_ERROR", "Turn failed")} if mode == "failed_turn" else None
            emit({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {
                "id": turn_id,
                "status": "failed" if error else "completed", "error": error,
            }}})
            if early:
                respond(message, {"turn": {"id": turn_id}})
        else:
            respond(message)
            if mode == "hang" and method == os.environ.get("BATON_FAKE_HANG_METHOD"):
                time.sleep(60)
