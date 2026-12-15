# PC Console

A local coding agent for Windows that runs in your terminal. You chat with an AI
(DeepSeek, Gemini, or a local model); it proposes file changes and PowerShell commands;
**PC Console applies them on your PC only after you approve each one.** Think of it as a
Cursor-style agent loop that you drive from a plain console.

Nothing changes on disk from chat text alone — every real action goes through a tool and
an approval.

---

## Two ways to connect

PC Console can talk to a model two different ways. Pick whichever you have.

### 1. Web chat — no API key *(the priority path)*

Sign in to a normal AI chat website through a browser window, and PC Console drives it
like an API. No key, no billing — it uses your existing DeepSeek or Gemini sign-in.

- `deepseek-chat` → chat.deepseek.com
- `gemini-chat` → gemini.google.com

A browser window opens **only** while you sign in; after that it closes and messages run
in a background (off-screen) Chrome profile. Needs Playwright and Google Chrome installed
(see Requirements).

### 2. Official APIs & local models

Standard OpenAI-compatible calls over HTTPS (pure Python standard library, no browser):

| Provider id | What it is | Needs |
|---|---|---|
| `deepseek` | DeepSeek API | an API key, or a DeepSeek account sign-in |
| `gemini` | Google Gemini via AI Studio | a free AI Studio key |
| `ollama` | a model running locally via Ollama | Ollama running on this PC |
| `custom` | any OpenAI-compatible endpoint | its URL + key |

---

## Requirements

- **Windows** with **Python 3.9 or newer** (the `py` launcher is used to start it).
- For the **web chat** path: `py -3 -m pip install playwright` and **Google Chrome**
  installed. (Only needed for `deepseek-chat` / `gemini-chat`; the API path needs
  neither.)
- For **Ollama**: Ollama installed and running.

The API path has **no third-party dependencies** — it uses only the Python standard
library.

---

## Install & run

Put the project anywhere and start it from the project root (the folder that contains
`run.bat` and the `console_agent` package):

```powershell
py -3 -m console_agent
```

Or double-click **`run.bat`**, which does the same thing and pauses on error.

On first run you'll choose a provider and sign in. After that the choice is remembered.

### Command-line options

```powershell
py -3 -m console_agent [login] [--provider NAME] [--workspace PATH] [--self-test] [--version]
```

- `login` — just run the sign-in flow and exit.
- `--provider` — one of `deepseek`, `gemini`, `ollama`, `deepseek-chat`, `gemini-chat`,
  `custom`.
- `--workspace PATH` — the folder the agent works in (default: the folder you launched
  from).
- `--self-test` — run the test suite and exit.
- `--version` — print the version.

---

## Signing in

- **Web chat:** a browser window opens at the site. Sign in as you normally would, then
  press Enter in the console. Your password stays in the browser — PC Console only reads
  the chat. The session is kept in a private Chrome profile so you don't sign in again
  every time.
- **DeepSeek / Gemini API:** paste your key once (for Gemini, the console opens AI Studio
  so you can create a free one). DeepSeek can also sign in with your account instead of a
  key.
- **Ollama:** nothing to sign in — just have Ollama running.

Keys and sign-ins are saved on this PC (see *Where your data lives*), so later sessions
reuse them.

---

## The workspace

The **workspace** is the one folder the agent reads and writes in. By default it's the
folder you started the console from; set another with `--workspace` or the `/workspace`
command at runtime.

Anything the agent tries to touch **outside** the workspace always asks for approval,
every time — the session-wide allow never covers it.

---

## Approving actions

For every file change or command, PC Console shows you what it wants to do and waits:

```
Create notes.txt
alpha
bravo
charlie
[y]es   [n]o   [a] allow everything this session   [f] file changes only
>
```

- `y` allow once · `n` refuse · `a` **allow everything for the session** · `f` allow file
  changes only.
- Destructive commands (`format`, `rm -rf`, `shutdown`, …) always ask and need a typed
  `YES`.
- Tired of approving every step? Press **`a`**, or type **`/permissions all`**. It lasts
  for the session and resets when you restart.

Full details — every rule, the safety rails, and how it maps to the code — are in
[`console_agent/docs/approvals.md`](console_agent/docs/approvals.md).

---

## Slash commands

| Command | What it does |
|---|---|
| `/switch [name]` | Switch provider (and sign in if needed) |
| `/login [name]` | Sign in again |
| `/logout` | Sign out, then choose another provider |
| `/model [name]` | Show or change the model for the current provider |
| `/workspace [folder]` | Show or change the working folder |
| `/permissions [all\|files\|ask]` | `all` stops asking · `files` allows edits only · `ask` turns asking back on |
| `/status` | Show provider, model, workspace, login, and approval state |
| `/clear` | Forget the conversation (keeps your approval choice) |
| `/help` | List commands |
| `/exit` | Quit |

---

## What the agent can do

The model is given these tools; each file change or command is approved before it runs:

| Tool | Purpose |
|---|---|
| `list_dir` | List a folder |
| `read_file` | Read a text file (auto-allowed inside the workspace) |
| `grep` | Search files with a regular expression |
| `make_dir` | Create a folder |
| `write_file` | Create a file or replace its contents |
| `edit_file` | Replace an exact snippet in a file |
| `delete_file` | Delete one file (never a folder) |
| `run_command` | Run one PowerShell command in the workspace (1–120s timeout) |

Each turn, the agent proposes tool calls, you approve them, the results feed back, and it
continues — up to 24 rounds per message. If it repeats the exact same action three times
it stops on its own.

---

## Where your data lives

Everything is kept in your user profile, **outside this project folder and outside
OneDrive**:

- `~/.pc-console/config.json` — your provider choice, API keys, account tokens, and model
  overrides. On Windows it's locked to your user (via `icacls`) and marked hidden.
- `~/.pc-console/browser/<provider>` — the Chrome profiles that hold your web-chat
  sign-ins.

This folder is the **login store**, and it is off-limits to the agent's own tools — no
tool can read, write, or target it, and no command may reference it.

---

## Running the tests

```powershell
py -3 -m console_agent --self-test
```

This discovers and runs the unit tests in `tests/` (file/tool behavior, approvals,
provider message conversion, web-reply parsing, and more).

---

## Project layout

```
console/
  run.bat                     Windows launcher (py -3 -m console_agent)
  README.md                   this file
  tests/
    test_local.py             the self-test suite
  console_agent/
    __main__.py               entry point  ->  cli.main()
    cli.py                    the interactive console, sign-in, slash commands, approval prompt
    agent.py                  the agent loop: chat -> tool calls -> approved actions
    tools.py                  the tools and the Context.approve() permission gate
    provider.py               official API providers (DeepSeek / Gemini / Ollama / custom)
    webchat.py                web-chat providers driven over the browser (DeepSeek / Gemini)
    deepseek_login.py         DeepSeek account sign-in flow
    config.py                 the login store (~/.pc-console)
    ui.py                     terminal colors
    docs/
      approvals.md            how the approval / permissions system works
```

---

## Security model (in brief)

- **You approve every change.** File writes, edits, folder creation, deletions, and
  commands all wait for your yes (see the approvals doc).
- **Destructive commands** need a typed `YES` and can never be swept into a session-wide
  allow.
- **Outside the workspace** always asks; the **login store** is blocked entirely.
- **HTTPS only** for API calls (with an exception for Ollama on localhost).
- **Web passwords are never seen by PC Console** — they stay in the browser; the console
  only reads the chat page.

---

## License

Released under the [MIT License](LICENSE).
