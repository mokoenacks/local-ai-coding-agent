"""Turn a chat message into approved actions on this PC."""

from __future__ import annotations

import json
import os
from pathlib import Path

from console_agent.provider import ModelTurn, Provider, ProviderError
from console_agent.tools import TOOLS, Context, run_tool
from console_agent.ui import cyan, dim, red, yellow


def desktop_dir() -> Path:
    home = Path.home()
    candidates: list[Path] = []
    onedrive = os.environ.get("OneDrive")
    if onedrive:
        candidates.append(Path(onedrive) / "Desktop")
    candidates.append(home / "OneDrive" / "Desktop")
    candidates.append(home / "Desktop")
    for path in candidates:
        if path.is_dir():
            return path
    return candidates[-1]


def system_prompt(workspace: Path, config_dir: Path) -> str:
    desktop = desktop_dir()
    return f"""You are PC Console, a coding agent on the user's Windows PC.
The user approves file changes and shell commands before they run.

Workspace:
{workspace}

Desktop folder. Use this exact path when the user says Desktop:
{desktop}

You can read the workspace and, after approval, create files, update files, delete files, make folders, and run PowerShell.

How to work:
- Use list_dir, read_file, and grep to inspect before you edit.
- Before make_dir, list the parent folder. If that folder already exists, or another folder there has the same name aside from spaces, do not create a new folder. Write the files inside the existing one.
- Use edit_file for small updates. old_string must be an exact copy of existing text, without the line-number prefixes that read_file prints.
- Use write_file to create a file or replace a whole file. The argument name is contents.
- When a page is split into HTML, CSS, and JavaScript, put them in the same folder. index.html must load the CSS with a link tag and the JavaScript with a script tag, using those filenames. Do not use backtick characters.
- Use delete_file to remove one file. It removes a file only, never a folder.
- Use run_command for tests, installs, and builds. The shell is PowerShell and the working directory is the workspace.
- Every real change has to go through a tool. Text in the chat does not change the disk.
- After the tools finish, summarize what changed.
- When a tool returns Denied or Error, pick a different step. Do not repeat the same call.
- Paths may be relative to the workspace.
- Leave the login store alone: {config_dir}
"""


class Agent:
    def __init__(self, provider: Provider, workspace: Path, config_dir: Path, ask):
        self.provider = provider
        self.ctx = Context(
            workspace=workspace.resolve(),
            config_dir=config_dir,
            ask=ask,
        )
        self.messages: list[dict] = []
        self.reset()

    def reset(self) -> None:
        self.messages = [
            {
                "role": "system",
                "content": system_prompt(self.ctx.workspace, self.ctx.config_dir),
            }
        ]
        restart = getattr(self.provider, "on_reset", None)
        if restart:
            restart()

    def set_workspace(self, workspace: Path) -> None:
        self.ctx.workspace = workspace.resolve()
        self.messages[0]["content"] = system_prompt(self.ctx.workspace, self.ctx.config_dir)

    def handle(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})
        last_signature = None
        duplicates = 0
        started = False
        for _ in range(24):
            try:
                turn = self.provider.complete(self.messages, TOOLS)
            except ProviderError:
                if not started:
                    self.messages.pop()
                raise
            started = True
            self._print_reply(turn)
            message = dict(turn.raw_message)
            message["role"] = "assistant"
            if not message.get("content") and turn.content:
                message["content"] = turn.content
            self.messages.append(message)
            if not turn.tool_calls:
                if turn.finish_reason == "length":
                    print(yellow("The reply was cut off. Ask the model to continue."))
                return
            for index, call in enumerate(turn.tool_calls):
                signature = (call.name, _stable(call.arguments))
                if signature == last_signature:
                    duplicates += 1
                else:
                    last_signature = signature
                    duplicates = 0
                print(dim(f"· {call.name}"))
                if duplicates >= 2:
                    result = "Stopped. The same action was repeated three times."
                else:
                    try:
                        result = run_tool(call.name, call.arguments, self.ctx)
                    except KeyboardInterrupt:
                        stopped = "Stopped by the user."
                        self._finish_call(call.id, stopped)
                        for leftover in turn.tool_calls[index + 1 :]:
                            self._finish_call(leftover.id, stopped)
                        raise
                self._print_status(result)
                self._finish_call(call.id, result)
                if result.startswith("Stopped. The same action"):
                    print(yellow(result))
                    return
        print(yellow("Stopped after 24 rounds of actions."))

    def _print_reply(self, turn: ModelTurn) -> None:
        if turn.content.strip():
            print()
            print(cyan(self.provider.label))
            print(turn.content.strip())
            return
        if not turn.tool_calls:
            print(dim("(The model sent an empty reply.)"))

    def _print_status(self, result: str) -> None:
        first = (result.splitlines() or ["done"])[0][:180]
        if result.startswith("Denied"):
            print(yellow("  " + first))
        elif result.startswith("Error") or result.startswith("Refused") or result.startswith("Stopped"):
            print(red("  " + first))
        else:
            print(dim("  " + first))

    def _finish_call(self, call_id: str, result: str) -> None:
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": result})


def _stable(arguments) -> str:
    if isinstance(arguments, dict):
        return json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    return str(arguments)
