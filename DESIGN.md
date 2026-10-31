# baton — design

baton passes a request from one AI coding agent to another inside a named,
persistent conversation ("tag"), and keeps a shared plain-file log of every
exchange. Any seat can start or continue a tag: Claude Code, Codex, OpenCode,
an OpenAI-compatible API, DeepSeek Harness.

This document is the source of truth for behavior. Code, tests and skills
follow it; change it first when behavior changes.

## Goals and constraints

- **Portable, publishable.** No personal paths, names or model choices in code.
  Everything user-specific lives in the user's config file.
- **One file, stdlib only.** `baton` is a single Python script. Python 3.9+
  (macOS system Python is 3.9), no third-party packages.
- **Plain files.** State is human-readable files under `BATON_HOME`. No DB.
- **English is canonical** for code, CLI messages, prompts sent to agents and
  `README.md`. `README.ja.md` is a Japanese translation.
- **License:** MIT.
- macOS and Linux. Windows is out of scope for now (no promise, no block).

## Words

| word | meaning |
|---|---|
| tag | a named conversation, e.g. `#ui-check`. One directory. |
| seat | a named participant defined in config (`claude`, `codex`, `deepseek`, …). A seat = adapter + options. Seat names match `[A-Za-z0-9_]+` (no `-`, `+`, `.`), so entry filenames parse with one split. |
| adapter | the code that talks to one kind of agent (codex CLI, claude CLI, opencode CLI, OpenAI-compatible HTTP, dsh). |
| session | the agent-side conversation id a seat keeps per tag (Codex thread id, Claude session uuid, …). |
| from | the seat the human is sitting in when they run `baton send`. |
| to | the seat(s) being asked. |

## CLI

```
baton send --from SEAT --tag TAG [--to SEAT[,SEAT...]] [--body -] [--note TEXT]
           [--write] [--cwd DIR] [--model M] [--effort E] [--force]
baton log TAG [N]           print the last N entries (all if omitted)
baton list                  list tags, entry counts, cwd, sessions per seat
baton reset TAG [SEAT...]   forget sessions so the next send starts fresh
baton seats                 list configured seats and their resolved options
baton view TAG [--out FILE] write a self-contained HTML view of the tag (stage 7)
baton open TAG [SEAT]       open the seat's conversation in the Codex or Claude app
baton serve [--port N] [--allow-host HOST]...   run the local web screen
```

- `TAG` may be written with or without a leading `#`. Allowed: `[A-Za-z0-9._-]`,
  not starting with `.`, max 64 chars. (Parent/child tags `a/b` are a later
  round; keep tag validation in one function so it can be widened.)
- `baton open`: SEAT defaults to the first seat, in `baton seats` order, with
  adapter codex or claude and a stored session in the tag. Takes no lock. A headless
  conversation does not reach the app's sidebar until it is opened this way.
  Errors: no such session in the tag, an adapter without an app, or no opener.
  - codex: opens `codex://threads/SID` with `open` (macOS) or `xdg-open`.
  - claude: runs `claude --desktop --resume SID` in the tag's cwd with
    stdin/stdout on a pseudo-terminal from stdlib `pty`, because the CLI
    refuses to do this without a terminal; bounded by a 30-second timeout.
    Its output is drained until it exits. It gets the same child env as other
    runs (seat `env`, `CLAUDECODE` removed), its own process group, and the
    timeout kills the group.
- `--to` omitted: the seat `from` last sent to in this tag. If none, error and
  list the configured seats.
- `--to` must not include `from`.
- Exit status: 0 when every target answered, 1 otherwise.
- `--body -` reads the body from stdin. `--note` appends `[note] TEXT`.
  At least one of them is required.

### Recursion guard

baton sets `BATON_ACTIVE=1` in the environment of the agent it calls. `baton
send` refuses to run when `BATON_ACTIVE` is set (an asked agent must not relay
onward and start a loop).

### Secret guard

Only human-written content (the new body and note) is scanned, before
anything is written or sent. Agent replies are not rescanned on resend.
Patterns (prefix-shaped tokens only): `sk-…`, `ghp_`/`gho_`/`ghs_`/`ghu_`/`ghr_`/
`github_pat_`, `glpat-`, `xox[abpr]-`, `AKIA…`/`ASIA…`, `AIza…`,
`-----BEGIN … PRIVATE KEY…-----` (incl. PGP), `Authorization: Bearer <long>`,
and `scheme://user:pass@host` URLs. No generic `name = value` rule: it blocks
ordinary code (`num_tokens = count_tokens(x)`) and trains users to `--force`.
On a hit: print which pattern matched (never the value) and exit 1.
`--force` skips the check.

## Storage

`BATON_HOME` (default `~/.baton`):

```
<tag>/
  cwd                       working dir, fixed by the first send
  msgs/0001-claude-codex.md one entry per file: NNNN-<from>-<to>.md
  sessions/<seat>           agent session id (one line)
  seen/<seat>               last entry number that seat's session has been given
  read/<seat>               last entry number the human in that seat has been shown
  last_to/<seat>            the seat(s) this seat last sent to (for --to default)
  .lock/                    mkdir lock while a send is running
```

- Entry numbers are 4+ digits, zero padded, strictly increasing.
- A fan-out request is one file whose `<to>` part joins targets with `+`:
  `0005-claude-codex+deepseek.md`. Replies are separate entries.
- Entries are written verbatim (UTF-8). No front matter in stage 1–2.
- The reply entry is the commit point. Before it is written, any failure
  (agent error, timeout, Ctrl-C, SIGTERM, SIGHUP) removes only the pending
  request entry and writes nothing else. Once the reply entry exists, the
  request is kept; baton then writes `sessions`, `cwd` (first send), `seen`,
  `last_to` and `read` (read last), and any error from here on still keeps
  the log, tries the remaining writes and the output, and exits 1.
- SIGTERM/SIGHUP handlers are installed only when that signal is not already
  ignored (respect `nohup`).
- Only the first SIGINT/SIGTERM/SIGHUP interrupts; the handler then ignores
  all three so cleanup (killing every child group) always completes. The
  kill loop tolerates per-child errors and never stops early.
- From writing the first reply entry until the cursor updates finish, those
  signals are blocked (`signal.pthread_sigmask`) and delivered afterwards, so
  an interrupt cannot split a commit. The commit decision is "does any reply
  file exist on disk", never in-memory bookkeeping.
- A process is removed from the kill set (under the lock) before it is
  reaped, so `killpg` never targets a reaped pid.
- stdout/stderr are written as UTF-8 regardless of locale.
- `cwd` is fixed by the first *successful* send.
- The lock dir holds `pid`. If the lock exists, the error says whether that
  process is still alive. The lock is always released.
- Migrating `~/.relay`: not supported automatically; documented as "start
  fresh".

## Config

Path: `$BATON_CONFIG`, else `$XDG_CONFIG_HOME/baton/config.json`, else
`~/.config/baton/config.json`. Missing file = built-in defaults only.

```json
{
  "seats": {
    "claude":   {"adapter": "claude", "model": "opus"},
    "codex":    {"adapter": "codex", "effort": "high"},
    "deepseek": {"adapter": "opencode", "model": "opencode-go/deepseek-v4.1-flash"},
    "ds_api":   {"adapter": "openai", "base_url": "https://api.deepseek.com/v1",
                 "model": "deepseek-v4.1-flash", "key_env": "DEEPSEEK_API_KEY"},
    "dsh":      {"adapter": "dsh", "patches": ["~/dsh/go.patch.yml"]}
  },
  "timeout_sec": 1800
}
```

Built-in defaults: seats `claude` (adapter claude) and `codex` (adapter
codex), no model/effort — the CLI's own defaults apply. User seats are merged
over the defaults key by key.

`baton seats` prints `env` keys only, never values.

Common seat options (all optional): `model`, `effort`, `extra_args` (list of
strings appended to the CLI call), `env` (map added to the child env). Never
store secrets in config: API adapters take `key_env`, the name of an env var.

`--model` / `--effort` on the command line override the seat's values for that
send.

## Adapters

```python
class Adapter:
    name: str
    stateful: bool   # True: agent keeps its own session; False: baton resends history
    def run(self, req: Request) -> Reply: ...

Request: prompt, session_id (None = new), cwd, write, model, effort, seat options, timeout
Reply:   text, session_id
```

Errors raise `AdapterError(message, stderr_tail)`. An empty reply is an error
(checked in one place).

Child processes: stdout and stderr go to temp files (never pipes), baton
waits for the child's exit with the timeout, then kills the child's whole
process group so detached helpers holding the output cannot hang baton. Every
`killpg` tolerates `ProcessLookupError` and `PermissionError`. Temp files
live in the tag dir and are removed in `finally`.
Agent CLI stderr is captured to `<tag>/.stderr.<seat>.log` and shown only on
failure (tail 20 lines).

| adapter | new session | continue | session id | read-only | write |
|---|---|---|---|---|---|
| codex (default) | `codex app-server`, JSON-RPC over stdio: `thread/start`, `thread/name/set`, `turn/start` | `thread/resume`, `turn/start` | `thread.id` of the start response | `sandbox: read-only` | `sandbox: workspace-write` |
| codex (`transport: "exec"`) | `codex exec --json --skip-git-repo-check -o FILE -s read-only -C CWD -` | `codex exec resume SID … -c sandbox_mode="…" -` | first `thread_id` in JSONL | `read-only` | `workspace-write` |
| claude | `claude -p --output-format text --session-id UUID` | `claude -p … -r UUID` | uuid4 made by baton | `--permission-mode dontAsk --disallowedTools "Edit Write NotebookEdit"` | `--permission-mode acceptEdits` |
| opencode | `opencode run --format json --agent plan --title "[baton #TAG] request from FROM" [-m M]`, prompt on stdin | `… --session SID` (no `--title`) | `sessionID` of the events | `--agent plan` | `--agent build --auto` |
| openai | POST `{base_url}/chat/completions` via urllib, non-streaming | stateless: full log resent | none | text only | not supported: `--write` is an error |
| dsh | `dsh --profile headless [--patch P]… --json -`, prompt on stdin | `… --session-id SID …` | `sessionId` of the first `session` event | env `DSH_PERMISSION_MODE=read-only` | env `DSH_PERMISSION_MODE=workspace-write` |

- codex, default transport: threads started through `codex app-server` have
  source `vscode`, so the Codex app can show them; `codex exec` threads have
  source `exec` and it does not. Seat option `transport`: `"app-server"`
  (default) or `"exec"`; any other value is a config error.
  - Handshake: `initialize` with `clientInfo` name `baton`, then the
    `initialized` notification. One JSON object per line.
  - New: `thread/start` with `cwd`, `sandbox`, `approvalPolicy: "never"`,
    `model`, `serviceTier` (from `service_tier`), then `thread/name/set` with
    the prompt's first line, then `turn/start` with `threadId`, `effort`,
    `input: [{"type":"text","text":PROMPT,"text_elements":[]}]`.
  - Continue: `thread/resume` with `threadId`, the same fields and
    `excludeTurns: true`, then `turn/start`. The sandbox is passed every time.
  - Reply = `text` of the `item/completed` events with `item.type ==
    "agentMessage"`: the last one with `phase == "final_answer"`, else the
    last one. Finish on `turn/completed`; a `turn.status` other than
    `completed` is a failure carrying `turn.error.message`. An `error`
    notification with `willRetry: true` is ignored; otherwise it is a failure.
  - A JSON-RPC error response is a failure with its `message`. Any request
    from the server (it has both `id` and `method`) is answered with error
    -32601 so a turn can never hang on it. Other notifications are ignored.
  - Busy thread: the Codex app keeps a thread it has open, and `thread/resume`
    then fails with a message containing `active writer`. baton continues in
    a new thread with `Request.fresh_prompt` (the full-log prompt), stores the
    new id, and, once that turn has succeeded, prints `baton: SEAT: codex
    thread is open elsewhere; continued in a new thread` to stderr. No other
    error falls back.
  - Pipes are needed here. All pipe I/O goes through one `select` loop on
    stdin and stdout together, in bytes split on newlines, with a wait of at
    most 0.1 seconds per pass: stdout is drained into the read buffer while a
    request is being written, so neither side can block the other. stderr
    still goes to the temp file. Every pass checks `process.poll()`: once the
    server has exited, baton reads what is left without blocking and treats
    the rest as EOF, even if a detached grandchild still holds the pipe. A
    server killed by a signal or the timeout therefore ends the worker at
    once. The child is in its own process group; at the end baton closes
    stdin, waits up to 5 seconds if the turn completed, then `killpg`, as
    other children. EOF before `turn/completed`, an undecodable line, a
    malformed message, or the deadline are failures, never tracebacks.
  - `item/completed`, `turn/completed` and `error` notifications count only
    when `params.threadId` is this thread and, when `params` gives a turn id
    (`turnId`, or `turn.id` on `turn/completed`), it is the id from the
    `turn/start` result. Others are ignored. Events for this thread that
    arrive before that result are held and replayed once the turn id is known.
    `params` is validated only after this filter, so a malformed message
    about something else cannot fail the turn.
  - Optional fields (`model`, `serviceTier`, `effort`) are omitted when unset,
    never sent as null.
  - `extra_args` go after `app-server`.
- codex, `exec` transport: `model` → `-m`, `effort` →
  `-c model_reasoning_effort="E"`, seat option `service_tier` →
  `-c service_tier="…"`.
- opencode: `model` → `-m`; `effort` → appended as a variant `M#E` (only
  when a model is set; otherwise error "opencode effort needs a model").
  Output is JSON lines. Reply = the `part.text` of all `type:"text"` events
  whose `part.messageID` equals the last text event's messageID, joined in
  order (drops narration from earlier steps). Any `type:"error"` event or a
  non-zero exit is a failure; its `error.message` goes into the error. Seat
  options `agent_read` / `agent_write` override `plan` / `build`. Write mode
  has no sandbox in OpenCode (`--auto` approves whatever its config does not
  deny); README must say so.
- openai: seat options `base_url` (required), `model` (required), `key_env`
  (optional; name of the env var holding the key, sent as
  `Authorization: Bearer`; error naming the variable if it is unset or empty),
  `params` (optional object merged into the request body, e.g. temperature).
  `effort` → body `reasoning_effort`. One user message = the full new-session
  prompt. Reply = `choices[0].message.content` (string, or the joined `text`
  of a list of parts). HTTP errors report status and the body's
  `error.message` (truncated to 500 chars); never print request headers.
  Timeout = `timeout_sec`. Since the model cannot read files, its prompt
  replaces the "Working directory" line with "You cannot read files or run
  commands; answer from this log."
- dsh (DeepSeek Harness, `@deepseek-ai/dsh`): seat options `command`
  (string or list of strings, default `"dsh"`), `profile` (default
  `"headless"`), `patches` (list of paths, `~` expanded, each passed as
  `--patch P` in order; a relative path resolves against the tag's cwd; a
  missing file is an error naming it), `provider`.
  Launcher flags (`--profile`, `--patch`) come before the app flags
  (`--json`, `--session-id`, `-`). Output is JSON lines: the first
  `{"type":"session","sessionId":…}` gives the session id; reply = the
  `text` of the last `{"type":"final"}` event; any `{"type":"error"}` event
  or a non-zero exit is a failure, its `message` goes into the error.
  `model` / `effort` / `provider`: dsh replaces the whole
  `agent-default-model` config, so when any of them is set baton writes a
  temp patch `[{"id":"agent-default-model","config":{"provider":P,"model":M,
  "reasoningEffort":E}}]` (effort omitted when unset) in the tag dir, passes
  it as the last `--patch`, and removes it in `finally`; `model` without
  `provider` (or `effort` without both) is an error "dsh model needs a
  provider and a model". With none set, the patches decide the model.
  `DSH_PERMISSION_MODE` set by baton overrides any value inherited or given
  in seat `env`. Headless dsh has no approval answerer, so actions that need
  approval are rejected (fail closed); write mode is sandboxed to the tag's
  cwd. dsh may resume a session only from the cwd it was created in; baton
  always runs it in the tag's cwd.
- claude: `model` → `--model`, `effort` → `--effort`; a new session also gets
  `--name` with the prompt's first line, which becomes its title in the app. `CLAUDECODE` is removed
  from the child env.
- Every child runs with `cwd` = the tag's cwd and stdin = the prompt (except
  where the CLI takes the message as an argument).

## Prompt

New session:

```
[baton #TAG] request from FROM
You are being consulted through baton by FROM. A human reads and relays this
exchange; your reply goes verbatim to FROM and the human.
Working directory: CWD

Below is this tag's log, oldest first, verbatim. [number] sender → receiver.
Rules: do not use baton to contact anyone else. <RULE>
Reply to the last entry [N].

--- [1] claude → codex ---
...
```

Continuation: first line `baton, continued (#TAG). New entries since last
time, oldest first, verbatim.`, then the same Rules / Reply lines and only the
entries after `seen/<to>`.

`<RULE>` read-only: "Do not change files. Read, investigate, and reply with
your opinion and evidence." write: "You may change files this time. Before
changing, say what you will change and how; after, list the changed files."

The first line becomes the thread title in Codex's UI; keep it short.

Stateless adapters receive the new-session form every time (full log).

## Output of `baton send`

1. Print every entry after `read/<from>` except the request created by this
   send (this includes replies a headless agent gave under this seat's name)
   under `== #TAG new since you last looked ==`.
2. For each target, in `--to` order:
   `== #TAG reply from SEAT [N] (session SID) ==` then the reply verbatim.
3. Update `seen/<to>` and `read/<from>`.

## Fan-out

`--to a,b` sends one request entry (`NNNN-from-a+b.md`) and runs all targets
concurrently (one thread each; each child is its own process group).
- Each target's prompt is built from the log up to and including the request
  entry, so no target sees another target's reply from the same round. Later
  rounds see everything (via `seen/<target>` as usual).
- Replies are numbered and written in `--to` order after all targets finish
  (successful ones only). Each successful target gets its own `sessions`,
  `seen` updates. The commit point is the first reply entry written: if no
  target succeeded, the request entry is removed as in a single send.
- `read/<from>` advances to the last written reply; `last_to/<from>` stores
  the full target list, so a later send without `--to` fans out again.
- Output: replies in `--to` order, then one line per failed target
  `== #TAG SEAT failed: <message> ==` with its stderr tail. Exit 1 if any
  target failed.
- Ctrl-C/SIGTERM/SIGHUP stop every child; replies already received are not
  written (nothing is committed unless all threads have returned).
- Duplicate seats in `--to` are an error. `--write` with more than one
  target is an error (agents would edit the same tree at once).
- Cursors: each successful target's `seen` is set to the request entry
  number. When building a continuation prompt for target T, entries are
  taken after `seen/T`, except T's own replies in the run of reply entries
  that immediately follows the request at `seen/T` (T already has them in
  its session). So T sees its peers' replies from that round, never its own
  echoed back. A failed target keeps its older cursor.
- If writing a reply fails, the remaining replies are still attempted; any
  written reply commits the round, the first error is reported, exit 1.

## View

`baton view TAG [--out FILE] [--open]` writes one self-contained HTML file to
`--out` or `<BATON_HOME>/<tag>/view.html` (atomic write, mode 0600) and prints
its absolute path. `--open` then opens it with `open` (macOS) or `xdg-open`
(Linux) if available; failure to open is a warning, not an error.

- No network, no external fonts/scripts/images. Inline CSS; at most a few
  lines of inline JS (none required to read the page).
- All entry text is HTML-escaped. Markdown is NOT rendered (no parser in the
  stdlib); text is shown in a `white-space: pre-wrap` block with a monospace
  fallback for fenced code. Safety over prettiness.
- Header: `#TAG`, cwd, entry count, seats with session ids, generated time.
- Entries in order as cards: number, sender → receivers, text. Each seat gets
  a stable color from a fixed palette by order of first appearance.
- A fan-out request is followed by its replies from that round (consecutive
  entries replying to that request's sender, one per target) laid out side
  by side on wide screens, stacked on phones (CSS grid, `minmax`).
- Light and dark via `prefers-color-scheme`. Readable at 375px width, no
  horizontal page scroll (long lines wrap; code blocks scroll inside).
- `baton view` takes no lock and changes no cursors.

## Desktop transport

Seat option `"transport": "desktop"`, allowed for the `claude` adapter and the
`codex` adapter, macOS only (elsewhere: error `desktop transport needs macOS`).
Claude's default stays the CLI, codex's stays `app-server`. The send then lands in
the real app conversation, visibly, the way a person would type it.

New conversation: with no stored session, the seat's headless path runs unchanged,
so the conversation exists and has an id. Every later send uses this section. A
`Request.session_id` always comes from baton; the transport never searches for "the
current conversation".

Input, under the exclusive lock `HOME/desktop.lock` held only for steps 1-5, so
fan-out and parallel tags cannot interleave on the one keyboard focus:

1. Note the transcript's end offset (below). No transcript: error.
2. Open the conversation: codex `open codex://threads/SID`; claude the same code as
   `baton open` (share it). The app name for activation is seat option `app`
   (string), default `Codex` for codex and `Claude` for claude; `process` is the
   System Events process name, default equal to `app`.
3. Save the clipboard's plain text with `pbpaste`, put the prompt there with
   `pbcopy`. Rich clipboard content is not preserved; this is documented.
4. Wait `desktop_settle_sec` (number, default 2) so the app can switch conversation.
   One `osascript` run, script on stdin, process and app names passed as argv, never
   spliced into source. It activates the app, polls up to `desktop_focus_sec`
   (number, default 15) until the process exists, is frontmost, and the focused
   element's role is `AXTextArea` or `AXTextField`, and prints the focused element's
   value and its placeholder as JSON-safe lines. Inside the poll only "not ready yet"
   is tolerated; Accessibility errors propagate. Python decides: a value that cannot
   be read fails with `SEAT: could not reach the message box`; a non-empty value after
   stripping whitespace that differs from the placeholder fails with `SEAT: the app
   has an unsent draft`, leaving the draft alone. The script never pastes.
5. A second `osascript` run checks frontmost and role, sends Cmd+V, waits 0.3 seconds,
   checks frontmost and role again, and presses Return only if both hold. Keystrokes go
   out only after those checks. Step 3's saved text is restored in a `finally`,
   whatever happened, through a plain bounded `subprocess.run`, not `req.children`, so
   an interrupt cannot skip it; pbcopy and pbpaste run with `LC_ALL=en_US.UTF-8`. The
   lock is released. A restore failure after Return is a stderr warning, never a failed
   send, because the prompt was delivered and a retry would send it twice.

After taking the lock and before opening, an interrupted worker stops without touching
the app. `open` is bounded by 30 seconds. Lock waits honour the interrupt and
`req.timeout`.

Wrong-conversation limit: the apps offer no reliable way to read which conversation is
showing, so step 4 cannot prove it. Delivery is therefore confirmed afterwards: if the
user line has not appeared in SID's transcript within `desktop_delivery_sec` (number,
default 20) after Return, the send fails with `SEAT: the message did not reach this
conversation; check the app, it may have gone to another one`. This is detection, not
prevention, and the README says so.

osascript error -1719 or -25211, or a message containing `assistive access` or
`補助アクセス`, becomes `baton needs Accessibility permission: System Settings >
Privacy & Security > Accessibility, for the app that runs baton`. Nothing is pasted
without steps 1-4 passing, and any failure before Return leaves the conversation
unchanged. There is no fallback to the headless path: a failed desktop send is a
failed send, so a reply is never silently taken from a different conversation.

Output comes from the agent's own transcript file, polled every 0.25 seconds from the
noted offset, whole lines only, until `req.timeout`:

- codex: the file is the single `rollout-*-SID.jsonl` under `$CODEX_HOME/sessions`
  (`~/.codex` by default), searched recursively. First find an `event_msg` whose
  payload `type` is `user_message` and whose `message` matches the prompt (below). After it, the reply is `last_agent_message` of the next `event_msg`
  with payload `type` `task_complete`. Payload type `turn_aborted` is a failure.
- claude: the file is `$CLAUDE_CONFIG_DIR/projects/*/SID.jsonl` (`~/.claude` by
  default). First find a `type: user` line whose text content matches the prompt. After it, group `type: assistant` lines by `message.id`. The turn has ended
  when the newest group has `stop_reason` `end_turn`, has a text block, and the file
  has not grown for 2 seconds. The reply is that group's text blocks joined by newlines.
- Match: the prompt's last 200 characters are found in the message, with all runs of
  whitespace collapsed to one space on both sides. The end of a prompt holds the new
  request and `Reply to the last entry [N].`, which the fixed header does not.
- Unparsable lines and unknown types are skipped. The match keeps a user's own
  message in the same conversation from being taken for baton's. Timeout: failure
  `timed out after N seconds`.

Reply session id is the same SID. The lock is not held while waiting, so a slow
reply never blocks another conversation.

Permission boundary: the app's own permission mode applies, not baton's. `--write`
and read-only cannot be enforced, so each desktop send prints `baton: SEAT: the app's
own permission mode applies` to stderr, and `--model`, `--effort` and seat `model`,
`effort`, `extra_args` are ignored for desktop sends with the same kind of notice when
set. `baton seats` shows `transport`. It takes the screen: the app comes to the front,
and the Mac must be unlocked and logged in. `baton serve` needs no change, since it runs
`baton send`; its process (Terminal) needs the Accessibility grant, and a phone can
therefore drive the desktop apps through it.

## Web screen

`baton serve [--port N] [--allow-host HOST]...` runs a local web screen
until interrupted. stdlib only (`ThreadingHTTPServer`), one inline page. Default
port 8766. It never binds anything but 127.0.0.1. Reaching it from another
device is left to a private network tool in front of it, e.g.
`tailscale serve --bg 8766` with `--allow-host NAME.ts.net`.

Security:
- Threat model: the token and the checks below stop other devices, web pages, and
  anything that cannot run code as this user. They do not stop a process running
  as this user: it can read the browser profile, write `msgs/` directly, or start its
  own server. The boundary against agents is each agent's own OS sandbox. That is
  why read-only is the default and why write mode is an explicit choice per send.
- Token: 32 random bytes made at each start and held only in server memory. It is
  not written to a file, a child's env, or argv, so it does not outlive the server. The
  start line prints `http://127.0.0.1:PORT/#t=TOKEN`, so each start needs the new
  link. The fragment never reaches a server log. The page moves it to `localStorage`
  (a phone keeps working after the tab closes; the browser keeps that on disk in its
  profile), strips it with `history.replaceState`, and sends `Authorization: Bearer`.
  It also handles `hashchange`, so a link pasted into an open tab works. A 401 clears
  the stored token and asks for the new link. Compare with `secrets.compare_digest`.
  Every `/api/` route requires it. `GET /` carries no data.
- `Host` must be `127.0.0.1:PORT`, `localhost:PORT` or an `--allow-host` value,
  else 403 (DNS rebinding). A POST with an `Origin` must match the same list.
- Only `POST /api/send` reads a body; any other POST is 404 before reading. The body
  must be `application/json`, at most 1 MiB; integers longer than 32 digits are
  rejected at parse time. The socket timeout bounds a whole request, not one read.
  At most 32 requests are served at once; beyond that the connection is closed.
- Headers: `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline';
  script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`.
- The page renders every value with `textContent`, never `innerHTML`.
- Refuses to start when `BATON_ACTIVE` is set.

API (JSON):
- `GET /api/state`: seats (name, adapter), tags (name, entry count, last time, running).
- `GET /api/tag/NAME?after=N`: cwd, entries after N, running sends.
- `POST /api/send`: `{tag, to: [seats], body, write, cwd}`; 202 with a send id, 409
  when that tag already has a running send, 400 on validation. `cwd` is for a new
  tag only and defaults to the directory serve was started in.

Sending: the server runs this same script as `baton send --from me …` in a child
process (body on stdin), so locks, the secret guard, commit rules and adapters stay in
one place. `--from me` is accepted only when the env has `BATON_SERVE_CHILD=1` and no
`BATON_ACTIVE`. This guards against mistakes (an agent or a script passing the
wrong name); it is not a security boundary. baton removes the variable before running
any agent. `me` is a reserved sender: not valid as a seat name, gets no cursors, and
does not appear in `--to`. stdout is discarded; on a non-zero exit the stderr tail
is kept with the send and shown on the page. `--force` is not available from the
page. `write` requires exactly one target, and the page clears the box after each send.
On shutdown baton sends SIGTERM to running children, waits 5 seconds, then SIGKILLs
their process groups. Children start with default signal handlers. API errors are
always a JSON response: a bad `cwd` is a 400, and one unreadable tag is listed with an
`error` field rather than failing `/api/state`. A tag locked with no send from this
server reports the lock's pid and path instead of a bare 409. A first send's `cwd`
is stored even when the send fails, and a failed first send leaves no phantom tag.

The page polls `/api/state` and the open tag every 1.5 seconds; `after` keeps it
cheap, and tag dirs are re-read only when their `msgs/` mtime changes. Each running target shows a working state in its place in the round. No
partial replies. Layout: two panes, a tag list (a dot marks a tag with a running
send) and one conversation read as a single timeline. Fan-out rounds sit side by
side in a grid as in the view; no per-seat tabs. Below the timeline: a composer with
seat chips (the last targets preselected; a seat that no longer exists is
dropped from the selection), the write box, and a send button. The new-tag form opens
from one button in the tag list, nowhere else. Chips are not rebuilt unless they
changed. The composer clears when a send is accepted, keeps its text on a rejected
send, and restores it if that send later fails. Notices (a 401, a failed poll, a send
error) appear in the conversation panel, visible on both phone screens.
The header shows the cwd on one line, shortened to its last two parts, full path on
hover. A running tag shows a clear animated dot, honouring reduced-motion. Below 768px
the panes become two screens with a back button, rounds stack, the message box starts
at two lines and grows up to 40% of the screen, the keyboard hint is hidden, and the
send button sits beside the write box. Light
and dark, usable at 375px, strings in English and Japanese chosen from
`navigator.language`.

Also in the `baton list`/`log`/`view` output: `me` entries appear like any other.
Tests: token required on every route, wrong Host/Origin, oversize body, content type,
`me` rejected as a seat, send through a fake agent end to end, 409, cwd for new tag,
write with two targets, stderr surfaced, children stopped on shutdown, `after`,
no token in any file under BATON_HOME, JSON of hostile entry text.

## Install

`install.sh`:
- symlinks `baton` into `${BATON_BIN_DIR:-~/.local/bin}`,
- symlinks `skills/claude` → `~/.claude/skills/baton` if `~/.claude` exists,
- symlinks `skills/codex` → `~/.codex/skills/baton` if `~/.codex` exists,
- symlinks `skills/opencode` → `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/baton`
  if that opencode dir exists,
- skips anything missing, never overwrites anything it did not create: an
  existing path is replaced only if it is a symlink already pointing into
  this repo; otherwise it prints "skipped (exists)". Prints what it did.
`install.sh --uninstall` removes only its own symlinks.

## Tests

`python3 -m unittest discover -s tests` with no network and no real agent
CLIs. `tests/fakes/` holds fake `codex`, `claude`, `opencode`, `dsh` executables put
first on `PATH`; they record argv/stdin/cwd/env to a file and print a canned
reply (and session id) so tests can assert exact calls. Each test uses a temp
`BATON_HOME` and `BATON_CONFIG`.

## Stages

1. Repo scaffold + Python port with claude/codex adapters, same behavior as
   relay (plus config, seats, secret guard). Tests.
2. (merged into 1) adapter interface.
3. OpenCode adapter + OpenCode command install.
4. OpenAI-compatible HTTP adapter.
5. DeepSeek Harness adapter.
6. Fan-out.
7. `baton view`.
8. Remove the old relay skill.

Later: parent/child tags.
