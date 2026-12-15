# Approvals & Permissions

PC Console sends your request to a web AI (DeepSeek or Gemini), reads the actions it
proposes, and applies them on this PC. **Nothing touches your disk or runs a command
until you approve it.** This page explains exactly what gets asked, what runs
automatically, and how to stop being asked for every step.

---

## The idea

The AI never acts directly. For each step it proposes a *tool call* — create a file,
edit a file, make a folder, delete a file, or run a PowerShell command. PC Console
turns that into an **action**, shows it to you, and only carries it out once you say
yes. Plain text in the chat never changes anything on disk; only approved tool calls
do.

Every action runs through one gate in the code: `Context.approve(...)` in
`console_agent/tools.py`. That function decides whether an action runs automatically,
is auto-allowed by a session setting, or has to ask you.

---

## What asks, and what doesn't

| Action | Inside the workspace | Outside the workspace |
|---|---|---|
| **Read** a file, list a folder, grep | Runs automatically, no prompt | Asks every time |
| **Create / replace** a file (`write_file`) | Asks (unless session allow) | Asks every time |
| **Edit** a file (`edit_file`) | Asks (unless session allow) | Asks every time |
| **Make** a folder (`make_dir`) | Asks (unless session allow) | Asks every time |
| **Delete** a file (`delete_file`) | Asks (unless session allow) | Asks every time |
| **Run** a PowerShell command (`run_command`) | Asks (unless session allow) | — runs in the workspace |
| **Destructive** command (format, `rm -rf`, shutdown, …) | **Always** asks, needs `YES` | Always asks, needs `YES` |
| The app **login store** | Blocked entirely — no override | Blocked entirely — no override |

"Session allow" is the opt-in described below. Reads inside the workspace are the only
thing that never prompts.

---

## The approval prompt

When an action needs your decision, you see something like this:

```
Create notes.txt
alpha
bravo
charlie
[y]es   [n]o   [a] allow everything this session   [f] file changes only
>
```

For a command the preview is the command text; for an edit it's a diff. The keys:

| Key | Meaning |
|---|---|
| `y` / `yes` | Allow **this one** action, just this once |
| `n` / anything else | Refuse this action |
| `a` / `all` / `always` | **Allow everything** (file changes *and* commands) for the rest of this session |
| `f` / `files` | Allow **file changes only** for the rest of this session (commands still ask) |

`f` is only offered on file actions (create / edit / make / delete). `a` is offered on
every normal prompt — including the first file write — so you can stop the stream of
prompts in one keystroke.

### Destructive commands are different

If the command matches a destructive pattern, the prompt changes to require you to type
`YES` in full (not just `y`), and the `a` / `f` shortcuts are **not** offered:

```
Run a destructive command
Remove-Item -Recurse -Force build
This can destroy data on the PC.
Type YES to allow it, or n to refuse.
YES or n>
```

---

## Allow everything for the session

This is the one-time allow. Turn it on either way:

- Press **`a`** at any normal prompt, or
- Type **`/permissions all`** at any time (even before the first prompt).

From then on, for the rest of the session, PC Console stops asking for file changes
**and** commands and just runs them. You'll see a confirmation:

```
Okay - allowing all file changes and commands for the rest of this session.
Destructive commands and paths outside the workspace still ask. Type /permissions ask to turn this off.
```

### It is per-session by design

The allow lives only in memory for the running session. It is **reset** when you:

- restart the console,
- switch provider (`/switch`, `/login`),
- change the workspace (`/workspace <folder>`), or
- type `/permissions ask`.

Clearing the conversation with `/clear` does **not** reset it — that only forgets the
chat history, not your approval choice.

> This is deliberate: broad auto-approval never survives a restart. Each new session
> starts by asking again until you opt in.

---

## File changes only (the middle ground)

If you want to stop approving every edit but still see each command before it runs,
choose the narrower allow:

- Press **`f`** at a file prompt, or
- Type **`/permissions files`**.

File creates, edits, folders, and deletes then run without asking; every
`run_command` still prompts.

---

## What always asks — the safety rails

Three things ignore the session allow completely:

1. **Destructive commands.** A command is flagged destructive if it matches any of
   these (case-insensitive): `format`, `diskpart`, `shutdown`, `Stop-Computer`,
   `Restart-Computer`, `Clear-Disk`, `Initialize-Disk`, `Remove-Item … -Recurse`,
   `rm -r…`, `del … /s`, `rd /s`, `rmdir … /s`, `cipher … /w`, `reg delete`, `mkfs`,
   and `iex` / `Invoke-Expression`. Each one asks every time and needs a typed `YES`.
2. **Paths outside the workspace.** Any read, write, edit, make, or delete whose
   resolved path lands outside the current workspace asks every time, and the session
   allow is never offered for it. (You can still approve it once with `y`.)
3. **The app login store.** The folder that holds your saved web sign-ins is blocked
   outright — no tool can read, write, or target it, and there is no override.

Commands also have a hard timeout (1–120 seconds, default 60) and always run with the
workspace as their working directory.

---

## The `/permissions` command

| Command | Effect |
|---|---|
| `/permissions` | Show current approval status (same as the Files/Shell lines in `/status`) |
| `/permissions all` | Stop asking — allow file changes **and** commands for this session |
| `/permissions files` | Allow file changes only; commands still ask |
| `/permissions ask` | Go back to asking for everything |

`/status` also shows the current state:

```
Files      allowed for this session
Shell      allowed for this session
```

---

## Quick reference

- **Tired of approving?** Press `a` once, or type `/permissions all`.
- **Want edits auto but commands confirmed?** Press `f`, or `/permissions files`.
- **Turn asking back on?** `/permissions ask`.
- **Destructive commands and anything outside the workspace** always ask — that never
  changes.
- **Restarting** always returns you to asking.

---

## Under the hood (for maintainers)

The whole system is two pieces:

- **`cli.ask(action)`** in `console_agent/cli.py` draws the prompt, reads the keystroke,
  and returns a `Decision`. It only offers `a` / `f` when the action is not dangerous
  and not outside the workspace, and routes dangerous actions through the `YES`-only
  branch.
- **`Context.approve(action)`** in `console_agent/tools.py` is the enforcement point and
  the single source of truth. It:
  - returns `True` immediately for reads inside the workspace;
  - returns `True` for a file action when `allow_writes` is set, or a command when
    `allow_shell` is set;
  - otherwise calls `ask(...)` and maps the `Decision`.

The `Decision` enum has four values:

| Decision | Set by | Effect in `approve` |
|---|---|---|
| `ALLOW` | `y` | Allow this action only |
| `DENY` | `n` | Refuse |
| `ALLOW_WRITES` | `f` / `/permissions files` | Set `allow_writes` (files only) |
| `ALLOW_ALL` | `a` / `/permissions all` | Set both `allow_writes` and `allow_shell` |

`allow_writes` and `allow_shell` are plain booleans on the in-memory `Context`, which is
why the allow is per-session. Crucially, `approve` only sets those flags when the action
is **not** dangerous and **not** outside the workspace — so even if a caller returned
`ALLOW_ALL` for a destructive command, it would neither run nor grant a session allow.

Reset points live in `cli.py`: `_use_provider` (provider switch/login),
the `/permissions ask` handler, and the `/workspace` handler all clear both flags.
`Agent.reset()` (used by `/clear`) does not touch them.

Tests covering this behavior are in `tests/test_local.py`
(`test_session_allow_skips_later_prompts`, `test_allow_everything_also_skips_command_prompts`,
`test_allow_files_only_still_asks_for_commands`,
`test_dangerous_action_never_grants_session_allow`).
