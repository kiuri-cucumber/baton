"""Offline desktop helpers (osascript, pbcopy, pbpaste, open) for tests."""

import json
import os
from pathlib import Path
import sys
import time


def record(tool, argv, stdin):
    path = os.environ.get("BATON_FAKE_TOOL_RECORD")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "tool": tool, "argv": argv, "stdin": stdin, "time": time.time(),
        }) + "\n")


def count(tool):
    path = os.environ.get("BATON_FAKE_TOOL_RECORD")
    if not path or not Path(path).is_file():
        return 0
    with open(path, encoding="utf-8") as stream:
        return sum(1 for line in stream if json.loads(line).get("tool") == tool)


def permission(mode):
    if mode == "permission_1719":
        sys.stderr.write("execution error: osascript is not allowed assistive access. (-1719)\n")
    elif mode == "permission_25211":
        sys.stderr.write("execution error: osascript is not allowed assistive access. (-25211)\n")
    elif mode == "permission_1743":
        sys.stderr.write("execution error: Not authorized to send Apple events. (-1743)\n")
    elif mode == "permission_message":
        sys.stderr.write("baton: assistive access is required\n")
    elif mode == "permission_japanese":
        sys.stderr.write("補助アクセスが必要です\n")
    else:
        return False
    sys.stderr.flush()
    return True


def osascript(index):
    modes = os.environ.get("BATON_FAKE_OSASCRIPT_MODES", "ok").split(",")
    mode = modes[min(index, len(modes) - 1)]
    delay = float(os.environ.get("BATON_FAKE_OSASCRIPT_DELAY", "0"))
    if delay:
        time.sleep(delay)
    if permission(mode):
        return 1
    if mode in ("not_frontmost", "no_field", "not_ready"):
        sys.stderr.write("execution error: not ready (1)\n")
        sys.stderr.flush()
        return 1
    return 0


def main():
    tool = Path(sys.argv[0]).name
    argv = sys.argv[1:]
    if tool == "pbpaste":
        record(tool, argv, "")
        if int(os.environ.get("BATON_FAKE_PBPASTE_EXIT", "0")):
            return 1
        path = os.environ.get("BATON_FAKE_CLIPBOARD")
        if path:
            try:
                sys.stdout.write(Path(path).read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
        return 0
    if tool == "pbcopy":
        text = sys.stdin.buffer.read().decode("utf-8")
        record(tool, argv, text)
        exits = os.environ.get("BATON_FAKE_PBCOPY_EXITS", "0").split(",")
        index = min(count(tool) - 1, len(exits) - 1)
        if int(exits[index]):
            return 1
        path = os.environ.get("BATON_FAKE_CLIPBOARD")
        if path:
            Path(path).write_text(text, encoding="utf-8")
        return 0
    if tool == "open":
        record(tool, argv, "")
        return int(os.environ.get("BATON_FAKE_OPEN_EXIT", "0"))
    if tool == "osascript":
        script = sys.stdin.buffer.read().decode("utf-8", "replace")
        record(tool, argv, script)
        index = count(tool) - 1
        modes = os.environ.get("BATON_FAKE_OSASCRIPT_MODES", "ok").split(",")
        status = osascript(index)
        if status:
            return status
        if "keystroke" in script:
            return 0
        mode = modes[min(index, len(modes) - 1)]
        value = {"draft": "existing draft", "blank": "\n   "}.get(mode, "")
        placeholder = "Ask anything"
        if mode == "unreadable":
            sys.stdout.write("null\n" + json.dumps(placeholder) + "\n")
        else:
            sys.stdout.write(json.dumps(value) + "\n" + json.dumps(placeholder) + "\n")
        return 0
    return 1
