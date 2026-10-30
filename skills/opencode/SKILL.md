---
name: baton
description: Send the user's request to another coding seat in a persistent tagged conversation. Trigger on "/baton #tag [@seat ...] text".
---

# baton

Use the tag and routing supplied in `/baton #tag [@seat ...] text`.
Pass the user's text after the tag and routing **verbatim** as the body on stdin.
Do not summarize it, add context, or prepend speaker labels.

1. Map `@seat` names to `--to seat`, preserving their order:
   `/baton #tag @a @b text` maps to `--to a,b` with `text` as the body.
   With no `@seat`, omit `--to`; baton uses this seat's last target list in the tag.
2. Run `baton send --from opencode --tag TAG --body -`, adding routing if supplied.
   Use a quoted heredoc with a delimiter absent from the user's text.
   Request the **longest available command timeout**; sends can exceed ten
   minutes. If the tool yields a running session, keep waiting for that session
   instead of starting a duplicate send.

   ```bash
   baton send --from opencode --tag design --to reviewer --body - <<'BATON_BODY'
   Please review this approach.
   BATON_BODY
   ```

   Replace `reviewer` with the user's configured `@seat`.

3. Show baton's complete output to the user **verbatim**, including headers
   and any new entries. Do not summarize the reply.

Never add `--write` unless the user explicitly asked the other seat to edit files.
Read-only is the default. Do not bypass the secret guard with `--force` unless
the user explicitly requests it after seeing the error.
If `BATON_ACTIVE` is set, do not relay onward.
The tag's working directory is fixed at its first successful send; later sends keep it.

Other commands:

- `baton log TAG [N]`: read all entries or the last N.
- `baton view TAG --open`: write and open a self-contained HTML view of the tag.
- `baton serve [--port N] [--allow-host HOST]...`: run the local web screen; open its printed token link.
- `baton open TAG [SEAT]`: open a stored conversation in the Codex or Claude app.
- `baton list`: list tags, working directories, and sessions.
- `baton reset TAG [SEAT...]`: forget sessions while retaining the log.
- `baton seats`: inspect configured seats and options.
