日本語: [README.ja.md](README.ja.md)

# baton

Hand work between AI coding agents without losing the thread:

- **The conversation continues.** In a named tag, each agent you hand to keeps its
  own session, so the next send picks up where it left off.
- **The record stays in files.** Everything said in a tag lands in a plain-file log
  you can read, search, and pass to any other agent.

Supports Claude Code, Codex, OpenCode, DeepSeek Harness, and OpenAI-compatible APIs.
You can send to several at once, and optionally through the Claude and Codex desktop
apps. Requires
Python 3.9+; CLI seats need the target CLI on `PATH`.
No Python packages are needed.
Works on macOS and Linux.

## Install

```sh
./install.sh
# Ensure ~/.local/bin is on PATH.
./install.sh --uninstall
```

The installer symlinks the executable into `${BATON_BIN_DIR:-$HOME/.local/bin}`
and installs skills into existing `~/.claude`, `~/.codex`, and
`${XDG_CONFIG_HOME:-$HOME/.config}/opencode` directories (under `skills/baton`).
Override the Claude and Codex roots with `BATON_CLAUDE_DIR` and `BATON_CODEX_DIR`;
OpenCode's root follows `XDG_CONFIG_HOME`.
It skips missing components and existing paths unless they are symlinks already
pointing into this checkout. Other existing paths print `skipped (exists)`.
Uninstall removes only links pointing into this checkout. Keep the checkout
after installing.

## Config

Reads `$BATON_CONFIG`, otherwise `$XDG_CONFIG_HOME/baton/config.json`, otherwise
`~/.config/baton/config.json`. A missing file uses the built-in `claude` and
`codex` seats with the CLIs' own model and effort defaults. Seat options merge
over built-in options by key. Example from [DESIGN.md](DESIGN.md):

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

Seats can also set `extra_args` (strings appended to CLI
options), `env` (child environment overrides), and Codex `service_tier`.
`--model` and `--effort` override seat options for one send. Never put secrets
in config; `key_env` names an environment variable for API adapters and
is never expanded into stored options.
Seat names allow ASCII letters, digits, and underscores (`[A-Za-z0-9_]+`).
`baton seats` displays environment variable names, never their values.

## Codex and Claude apps

Open a headless conversation in its app:

```sh
baton open review
baton open review codex
baton open review claude
```

Without a seat, `open` chooses the first configured Codex or Claude seat with a
stored session in the tag. It takes no lock and leaves cursors unchanged.
Codex uses `open` on macOS or `xdg-open` on Linux with a `codex://threads/…` link.
Claude runs `claude --desktop --resume SID` in the tag's working directory,
using a pseudo-terminal and a 30-second timeout. A missing session or opener,
or an adapter without an app, is an error. New Claude sessions receive `--name`
with the prompt's first line; resumed sessions keep their title.

Codex seats use `codex app-server` by default. Opening a thread puts it in the
app's sidebar. If the app holds an active writer, baton continues in a new
thread with the full tag log and reports the seat name after a successful reply.
Turns sent from the app are absent from baton's log, and the app applies its own
permissions to those turns.

Set `"transport": "exec"` on a Codex seat to keep using `codex exec`; its threads
do not appear in the app. `"app-server"` is the default; other values are errors.
Both transports use read-only permissions unless `--write` is supplied, and
support `model`, `effort`, and `service_tier`. `extra_args` follow `app-server`
when using the default transport.

## Desktop transport

Send through the real app window instead of a headless CLI, so the conversation
is visible where a person would type it. macOS only.

```json
{
  "seats": {
    "claude": {"adapter": "claude", "transport": "desktop"},
    "codex":  {"adapter": "codex", "transport": "desktop"}
  }
}
```

The first send to a seat still runs headless, so the conversation exists and has
a session id; later sends open that conversation, focus its message box, paste
the prompt, and press Return. Seat option `app` (default `Codex` or `Claude`) is
the app to activate, `process` (default the same) is its System Events name,
`desktop_focus_sec` (default 15) bounds the wait for the message box,
`desktop_settle_sec` (default 2) lets the app switch conversations before typing,
and `desktop_delivery_sec` (default 20) bounds the wait for the prompt to appear
in the conversation's transcript.

Grant Accessibility and Automation to the app that runs baton (Terminal, iTerm,
…), not to the target app: System Settings > Privacy & Security > Accessibility
and Automation. That grant is also what lets `baton serve` drive the desktop apps
from a phone.

Limits: the app comes to the front, so baton takes the screen; the Mac must be
unlocked and logged in; and the app's own permission mode applies, so `--write`
and read-only cannot be enforced. `model`, `effort`, and `extra_args` are ignored
for these sends, with a notice. A draft already in the message box makes the send
fail without changing it. Only plain clipboard text is saved and restored; rich
clipboard content is not preserved. The apps cannot report which conversation is
showing, so delivery is checked afterwards: if baton's message has not appeared
in the stored conversation's transcript within `desktop_delivery_sec`, the send
fails and asks you to check the app. That is detection, not prevention; a message
could land in another open conversation. There is no fallback to the headless
path, so a reply never comes from a different conversation. Claude's default
transport is the CLI, which `"cli"` names explicitly; Codex's default is
`app-server`.

## DeepSeek Harness (dsh)

```sh
npm i -g @deepseek-ai/dsh
```

Add a seat using your dsh patch files:

```json
"dsh": {"adapter": "dsh", "patches": ["~/dsh/provider.patch.yml", "~/dsh/model.patch.yml"]}
```

Patches load in order, with `~` expanded. `command` accepts an executable string
or argument list (default `"dsh"`); `profile` defaults to `"headless"`.
If you set `model`, `provider`, or `effort`, both `provider` and `model` are
required; baton adds a temporary model patch last. Otherwise, patches choose
the model.

Read mode rejects writes. `--write` is sandboxed to the tag's cwd. baton sets
`DSH_PERMISSION_MODE` after seat `env` overrides. dsh stores sessions under its
own home; baton keeps the session id per tag and resumes from the tag's cwd.

## OpenCode

The `deepseek` seat in the config example uses OpenCode:

```json
"deepseek": {"adapter": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
```

Prompts go through stdin; each tag resumes its OpenCode session with `--session`.
Only the final message's text parts become the reply; earlier tool-step narration
is omitted. `model` maps to `-m`; `effort` adds a variant as `model#effort` and
requires a model. Seat options `agent_read` / `agent_write` override the default
`plan` / `build` agents.

Read-only sends use `--agent plan`. `--write` uses `--agent build --auto`.
**OpenCode has no sandbox for `--write`: `--auto` approves whatever its config
does not deny.**

The OpenCode skill sends with `--from opencode`; add
`"opencode": {"adapter": "opencode"}` to `seats` to use it. Built-in seats remain
`claude` and `codex`.

## OpenAI-compatible APIs

Use `openai` for any HTTP(S) chat completions endpoint, including local models:

```json
{
  "seats": {
    "ds_api": {"adapter": "openai", "base_url": "https://api.deepseek.com/v1",
               "model": "deepseek-v4.1-flash", "key_env": "DEEPSEEK_API_KEY"},
    "local": {"adapter": "openai", "base_url": "http://localhost:1234/v1",
              "model": "your-local-model", "params": {"temperature": 0.2}}
  }
}
```

Set `DEEPSEEK_API_KEY` in the environment before using `ds_api`. `key_env` is
optional; without it, no Authorization header is sent. When configured, an
unset or empty key fails with the variable's name. The key is never stored or
printed, including if the endpoint echoes it in a reply or error.

`base_url` and `model` are required. Use a base URL without credentials, query,
or fragment; baton appends `/chat/completions`. Requests use urllib and
`timeout_sec`. `params` adds JSON body options; baton's model, single user
message, and `stream: false` take precedence. `effort` sets `reasoning_effort`,
overriding that parameter when supplied.

API seats are stateless: every send includes the full tag log in a new-session
prompt, and no session id is saved or listed. The model answers from the log
and cannot read files or run commands. Include relevant code in your request.
`--write` is rejected.

```sh
baton send --from codex --to ds_api --tag review --note 'Review the code in this log.'
baton send --from claude --to local --tag local_review --body - < question.txt
```

## Usage

```sh
baton send --from claude --to codex --tag review --body - <<'BODY'
Please review the locking in this working directory.
BODY
baton send --from claude --tag '#review' --note 'What about interruption?'
baton log review 4
baton list
baton reset review codex
baton seats
baton send --from claude --to codex,deepseek --tag review --note 'Review independently.'
```

At least one of `--body -` (stdin) and `--note TEXT` is required; notes append
`[note] TEXT`. Without `--to`, baton uses this sender's last target list in the tag;
the first send requires an explicit target. Tags allow 1–64 ASCII letters,
digits, dots, underscores, and hyphens, and cannot start with a dot.
`--cwd DIR` chooses the first successful send's working directory; the tag keeps it.
Use `--write` only when you want the target to edit files.

Skills accept `/baton #tag [@seat ...] text` and display baton's output verbatim.
`/baton #tag @a @b text` maps to `--to a,b`, preserving the target order.
Reset forgets sessions and their seen cursors; the next call receives the full
retained log.

`--to a,b` runs both targets concurrently against the same log snapshot, ending
with this round's request. Neither sees the other's reply until the next round.
Stateful CLI and stateless API seats can be mixed. Duplicate targets and the
`--from` seat are rejected. Replies are stored and printed in `--to` order;
failures follow on stderr with each target's stderr tail. If some targets fail,
successful replies are kept and failed seats' sessions and cursors stay unchanged.
Exit status is 0 only when every target answers. If all fail, the request is removed.
Ctrl-C, SIGTERM, and SIGHUP kill every child process group and discard the round
while targets are running, including any replies already received.

## View

```sh
baton view review --open
baton view review --out review.html
```

View writes a self-contained HTML file and prints its absolute path. The default
is `$BATON_HOME/<tag>/view.html`. Writes are atomic with mode `0600`, including
when replacing an existing file. `--open` uses `open` on macOS or `xdg-open` on
Linux; a missing or failing opener only prints a warning.

The page includes working directory, entry count, seats and session ids, and
generation time. Seat-colored cards preserve entry order; fan-out replies appear
side by side on wide screens and stack on phones. Light and dark themes follow
the system setting. Entry text stays literal and HTML-escaped, with fenced code
in horizontally scrolling blocks. There are no scripts or external resources.
View takes no lock and leaves all cursors unchanged, so it also works during a send.

## Web screen

Run `baton serve` and open the new token link printed at each start.
The screen reads tags and sends messages as `me`. It binds only to `127.0.0.1`,
on port 8766 by default. The page remembers the link on that device until the
next start. Keep it private; the server holds the token only in memory.

The token and Host/Origin checks protect against unauthorized access from other
devices and web pages, but cannot stop programs running as your user.
Agents rely on their own OS sandbox, so read-only is the default and file changes
require an explicit choice for each send.

To reach it over your private Tailscale network:

```sh
baton serve --allow-host NAME.ts.net
tailscale serve --bg 8766
```

Use your device's Tailscale hostname and open `https://NAME.ts.net/#t=TOKEN`,
using the token from baton's printed link. Never use a public tunnel or Tailscale Funnel.

## Storage and safety

`BATON_HOME` defaults to `~/.baton`. Each tag contains:

```text
<tag>/cwd
<tag>/msgs/0001-claude-codex.md
<tag>/msgs/0003-claude-codex+deepseek.md
<tag>/sessions/<seat>
<tag>/seen/<seat>
<tag>/read/<seat>
<tag>/last_to/<seat>
<tag>/.lock/pid
<tag>/.stderr.<seat>.log
```

Messages are UTF-8, preserved verbatim. `seen` tracks what an agent session
received; `read` tracks what the human at a seat saw. Every entry after that
cursor appears before the reply, including headless replies under the human's
own seat name; this send's request is excluded. The first written reply commits
the round. If no reply is committed, failure removes only its pending request,
including on timeouts, Ctrl-C, SIGTERM, and SIGHUP. Fan-out cursors stay at the
request so the next round includes every peer reply. Reply and metadata writes
commit before output; an output error exits 1 and keeps the log and cursors.
Failed first sends do not fix the tag's cwd.
Child stderr stays in its log and only its last 20 lines appear on failure.
The lock holds the sender process's pid, and a competing send or reset reports
whether it is alive or dead. The lock is released on completion or handled
failure. If a process is forcibly killed, check it has stopped before removing
its lock.

The secret guard scans only the new body and note before storing or sending
them. It checks token prefixes (`sk-`, GitHub, GitLab, Slack, AWS, and Google),
private key headers including PGP, long `Authorization: Bearer` values, and
URLs containing a username and password. It names the matched pattern without
printing its value. It does not scan resent history or generic assignments
such as `num_tokens = count_tokens(messages)`.
`--force` deliberately bypasses this heuristic. It cannot detect every secret;
logs and stderr are plain files, so protect them like other local agent data.
Read-only CLI permissions and instructions are the default; review any custom
`extra_args` that could change those permissions. Children get `BATON_ACTIVE=1`
to prevent relay loops, and `CLAUDECODE` is removed from their environment.

Old `~/.relay` state is not migrated; start fresh.
Licensed under [MIT](LICENSE).

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile baton
bash -n install.sh
```

Tests use isolated temporary homes, fake CLIs, and a local HTTP server in a
background thread. They make no external network calls.
