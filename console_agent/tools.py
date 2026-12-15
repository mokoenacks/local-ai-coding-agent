"""File and shell actions. Mutations wait for an approval decision."""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class Decision(Enum):
    ALLOW = "allow"
    DENY = "deny"
    ALLOW_WRITES = "allow_writes"
    ALLOW_ALL = "allow_all"


@dataclass
class Action:
    kind: str
    title: str
    preview: str
    dangerous: bool = False
    outside: bool = False


@dataclass
class Context:
    workspace: Path
    config_dir: Path
    allow_writes: bool = False
    allow_shell: bool = False
    ask: callable = None

    def approve(self, action: Action) -> bool:
        if action.kind == "read" and not action.outside:
            return True
        if not action.dangerous and not action.outside:
            if action.kind in {"write", "delete"} and self.allow_writes:
                return True
            if action.kind == "shell" and self.allow_shell:
                return True
        if self.ask is None:
            return False
        decision = self.ask(action)
        if decision == Decision.ALLOW_ALL:
            if not action.dangerous and not action.outside:
                self.allow_writes = True
                self.allow_shell = True
            return not action.dangerous
        if decision == Decision.ALLOW_WRITES:
            if not action.dangerous and not action.outside:
                self.allow_writes = True
            return not action.dangerous
        return decision == Decision.ALLOW


SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
}

DANGEROUS_PATTERNS = [
    r"(?:^|[;&|]\s*)format(?:\.com)?(?:\s|$)",
    r"\bdiskpart\b",
    r"\bshutdown\b",
    r"\bstop-computer\b",
    r"\brestart-computer\b",
    r"\bclear-disk\b",
    r"\binitialize-disk\b",
    r"\bremove-item\b[\s\S]{0,160}-recurse",
    r"(?:^|[;&|]\s*|git\s+)rm\s+-[a-z]*r",
    r"\bdel\b[^\n]*[/\\-]s\b",
    r"(?:^|[;&|]\s*)rd\s+/s",
    r"\brmdir\b[^\n]*/s",
    r"\bcipher\b[^\n]*/w",
    r"\breg\s+delete\b",
    r"\bmkfs\b",
    r"(?:^|[;&|]\s*)iex(?:\s|$)",
    r"\binvoke-expression\b",
]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and folders. Use . for the workspace root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory to list."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a text file. Line numbers in the result are prefixes for you, "
                "not part of the file. Use offset and limit for long files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "First line to read, starting at 1."},
                    "limit": {"type": "integer", "description": "How many lines to return. Default 200."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search text files with a Python regular expression.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "description": "File or directory. Default is the workspace."},
                    "glob": {"type": "string", "description": "Optional filename filter such as *.py"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_dir",
            "description": "Create a folder, including parents.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a file or replace its entire contents. Creates parent folders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "contents": {"type": "string"},
                },
                "required": ["path", "contents"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Replace one exact snippet in an existing file. old_string must match "
                "the file exactly and should be unique. Set replace_all true to replace every match."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete one file. This cannot delete a folder.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run one PowerShell command in the workspace. Use it for tests, builds, and installs. "
                "The user must approve it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_seconds": {"type": "integer", "description": "1 to 120. Default 60."},
                },
                "required": ["command"],
            },
        },
    },
]


def run_tool(name: str, arguments, ctx: Context) -> str:
    try:
        args = _args(arguments)
    except ValueError as exc:
        return f"Error: {exc}"
    handler = {
        "list_dir": _list_dir,
        "read_file": _read_file,
        "grep": _grep,
        "make_dir": _make_dir,
        "write_file": _write_file,
        "edit_file": _edit_file,
        "delete_file": _delete_file,
        "run_command": _run_command,
    }.get(name)
    if handler is None:
        return f"Error: unknown tool {name}"
    try:
        return handler(args, ctx)
    except Exception as exc:
        return f"Error: {exc}"


def is_dangerous_command(command: str) -> bool:
    return any(re.search(pattern, command, re.IGNORECASE) for pattern in DANGEROUS_PATTERNS)


def is_protected(path: Path, config_dir: Path) -> bool:
    try:
        return path.resolve().is_relative_to(config_dir.resolve())
    except (OSError, ValueError):
        return False


def _args(arguments) -> dict:
    if arguments is None:
        return {}
    if isinstance(arguments, dict):
        return arguments
    text = str(arguments).strip() or "{}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"tool arguments were not valid JSON ({exc})") from exc
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be a JSON object")
    return parsed


def _resolve(path_text: str, ctx: Context) -> tuple[Path, bool]:
    if not str(path_text).strip():
        raise ValueError("path is empty")
    raw = Path(path_text)
    if raw.is_absolute():
        resolved = raw.resolve()
    else:
        resolved = (ctx.workspace / raw).resolve()
    workspace = ctx.workspace.resolve()
    outside = not resolved.is_relative_to(workspace)
    if is_protected(resolved, ctx.config_dir):
        raise ValueError("that path is the app login store and is blocked")
    return resolved, outside


def _display(path: Path, ctx: Context) -> str:
    try:
        return str(path.resolve().relative_to(ctx.workspace.resolve()))
    except ValueError:
        return str(path)


def _denied() -> str:
    return "Denied. The user refused this action."


def _list_dir(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args.get("path") or "."), ctx)
    if not ctx.approve(Action("read", f"List { _display(path, ctx) }", "", outside=outside)):
        return _denied()
    if not path.exists():
        return f"Error: folder does not exist: {_display(path, ctx)}"
    if not path.is_dir():
        return f"Error: not a folder: {_display(path, ctx)}"
    entries = []
    for child in sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
        kind = "dir " if child.is_dir() else "file"
        size = ""
        if child.is_file():
            try:
                size = f"  {child.stat().st_size} bytes"
            except OSError:
                size = ""
        entries.append(f"{kind}  {child.name}{size}")
        if len(entries) >= 200:
            entries.append("... listing stopped at 200 entries")
            break
    shown = _display(path, ctx)
    body = "\n".join(entries) if entries else "(empty)"
    return f"Listed {shown} ({len(entries)} shown).\n{body}"


def _read_file(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args["path"]), ctx)
    if not ctx.approve(Action("read", f"Read {_display(path, ctx)}", "", outside=outside)):
        return _denied()
    if not path.exists() or not path.is_file():
        return f"Error: file does not exist: {_display(path, ctx)}"
    data = path.read_bytes()
    if len(data) > 1_000_000:
        return f"Error: {_display(path, ctx)} is larger than 1 MB. Read a smaller file."
    if b"\x00" in data[:8192]:
        return f"Error: {_display(path, ctx)} looks like a binary file."
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    if text == "":
        return f"Read {_display(path, ctx)}. The file is empty."
    lines = text.splitlines()
    offset = max(1, int(args.get("offset") or 1))
    if offset > len(lines):
        return f"Error: {_display(path, ctx)} has {len(lines)} lines. offset {offset} is past the end."
    limit = int(args.get("limit") or 200)
    limit = min(max(limit, 1), 500)
    selected = lines[offset - 1 : offset - 1 + limit]
    numbered = [f"{index:>5}|{line}" for index, line in enumerate(selected, start=offset)]
    shown = _display(path, ctx)
    header = f"Read {shown} lines {offset}-{offset + len(selected) - 1} of {len(lines)}."
    if offset - 1 + limit < len(lines):
        header += " Ask again with a higher offset to read the rest."
    return header + "\n" + "\n".join(numbered)


def _grep(args: dict, ctx: Context) -> str:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return "Error: pattern is empty"
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"Error: invalid pattern ({exc})"
    start, outside = _resolve(str(args.get("path") or "."), ctx)
    glob = str(args.get("glob") or "")
    if not ctx.approve(Action("read", f"Search {_display(start, ctx)}", pattern, outside=outside)):
        return _denied()
    if not start.exists():
        return f"Error: path does not exist: {_display(start, ctx)}"
    matches = []
    scanned = 0
    files = [start] if start.is_file() else _walk(start)
    for file_path in files:
        if glob and not fnmatch.fnmatch(file_path.name, glob):
            continue
        scanned += 1
        if scanned > 2000:
            matches.append("... stopped after 2000 files")
            break
        try:
            blob = file_path.read_bytes()
        except OSError:
            continue
        if len(blob) > 1_000_000 or b"\x00" in blob[:8192]:
            continue
        text = blob.decode("utf-8", "replace")
        for number, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                matches.append(f"{_display(file_path, ctx)}:{number}:{line[:300]}")
                if len(matches) >= 80:
                    matches.append("... stopped after 80 matches")
                    return f"Searched {scanned} files.\n" + "\n".join(matches)
    if not matches:
        return f"Searched {scanned} files. No matches."
    return f"Searched {scanned} files. {len(matches)} matches.\n" + "\n".join(matches)


def _walk(root: Path):
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS and not name.startswith(".")]
        for name in files:
            yield Path(current) / name


def _compact_name(name: str) -> str:
    return "".join(char for char in name.casefold() if not char.isspace())


def _best_dir(folder: Path) -> Path:
    """Prefer an existing folder whose name matches, ignoring spaces and case."""
    parent = folder.parent
    if not parent.is_dir():
        return folder
    key = _compact_name(folder.name)
    if not key:
        return folder
    matches: list[Path] = []
    try:
        children = list(parent.iterdir())
    except OSError:
        return folder
    for child in children:
        if child.is_dir() and _compact_name(child.name) == key:
            matches.append(child)
    if not matches:
        return folder

    def score(child: Path) -> tuple[bool, float]:
        try:
            filled = any(child.iterdir())
            stamp = child.stat().st_mtime
        except OSError:
            return (False, 0.0)
        return (filled, -stamp)

    matches.sort(key=score, reverse=True)
    return matches[0]


def _retarget_file(path: Path, ctx: Context) -> tuple[Path, bool]:
    chosen = _best_dir(path.parent) / path.name
    outside = not chosen.resolve().is_relative_to(ctx.workspace.resolve())
    return chosen, outside


def _make_dir(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args["path"]), ctx)
    existing = _best_dir(path)
    if existing != path or (path.exists() and path.is_dir()):
        shown = _display(existing, ctx)
        return (
            f"Folder already exists: {shown}. Write files inside this folder. "
            "Do not create another folder."
        )
    shown = _display(path, ctx)
    preview = f"Create folder {shown}"
    if not ctx.approve(Action("write", preview, preview, outside=outside)):
        return _denied()
    path.mkdir(parents=True, exist_ok=True)
    return f"Created folder {shown}"


_CSS_START = re.compile(
    r"^(?:\*|html|body|:root|@media|@keyframes|\.[A-Za-z_][\w-]*|#[A-Za-z_][\w-]*)\s*(?:\{|,|$)"
)

_PAGE_ROOT = """:root {
--page-bg: #f8f9fa;
--surface: #ffffff;
--surface-tint: #f1f3f4;
--surface-hover: #f1f3f4;
--text-primary: #202124;
--text-secondary: #5f6368;
--text-muted: #80868b;
--google-blue: #1a73e8;
--google-blue-hover: #174ea6;
--google-blue-soft: #e8f0fe;
--google-blue-tint: #e8f0fe;
--google-green: #188038;
--google-green-soft: #e6f4ea;
--google-amber: #e37400;
--google-amber-soft: #fef7e0;
--google-red: #d93025;
--google-red-soft: #fce8e6;
--border-hairline: #e0e0e0;
--border-subtle: #dadce0;
--card-shadow: 0 1px 2px rgba(60, 64, 67, 0.15), 0 2px 6px rgba(60, 64, 67, 0.1);
}
"""


def _split_html_and_css(contents: str) -> tuple[str, str | None]:
    """Pull a stylesheet off the end of an HTML file and return both pieces."""
    if "<style" in contents.lower():
        return contents, None
    lines = contents.splitlines()
    seen_markup = False
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if "<" in stripped and ">" in stripped:
            seen_markup = True
        if not seen_markup or line[:1].isspace() or not stripped:
            continue
        if stripped.startswith("<script"):
            continue
        if _CSS_START.match(stripped):
            start = index
            break
    if start is None:
        return contents, None
    html = "\n".join(lines[:start]).rstrip() + "\n"
    css_lines = []
    for line in lines[start:]:
        if line.strip().startswith("<script"):
            continue
        css_lines.append(line)
    css = "\n".join(css_lines).strip()
    if not css:
        return contents, None
    if "var(--" in css and not re.search(r":root\s*\{", css):
        css = _PAGE_ROOT + "\n" + css
    return html, css + "\n"


def _wrap_html_document(text: str) -> str:
    if re.search(r"<html[\s>]", text, re.I):
        return text
    body = text.strip()
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '<meta charset="UTF-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Page</title>\n</head>\n<body>\n"
        + body
        + "\n</body>\n</html>\n"
    )


def _connect_web_page(folder: Path) -> list[str]:
    """Point each HTML file at the CSS and JS sitting in the same folder."""
    pages = sorted(path for path in folder.glob("*.html") if path.is_file())
    styles = [path.name for path in sorted(folder.glob("*.css")) if path.is_file()]
    scripts = [path.name for path in sorted(folder.glob("*.js")) if path.is_file()]
    linked: list[str] = []
    for page in pages:
        original = page.read_text(encoding="utf-8")
        text = _wrap_html_document(original) if styles or scripts else original
        updated = text
        style_tags = [
            f'<link rel="stylesheet" href="{name}">'
            for name in styles
            if f'href="{name}"' not in updated and f"href='{name}'" not in updated
        ]
        script_tags = [
            f'<script src="{name}"></script>'
            for name in scripts
            if f'src="{name}"' not in updated and f"src='{name}'" not in updated
        ]
        if style_tags:
            block = "\n".join(style_tags)
            if "</head>" in updated:
                updated = updated.replace("</head>", block + "\n</head>", 1)
            else:
                updated = block + "\n" + updated
        if script_tags:
            block = "\n".join(script_tags)
            if "</body>" in updated:
                updated = updated.replace("</body>", block + "\n</body>", 1)
            else:
                updated = updated.rstrip() + "\n" + block + "\n"
        if updated != original:
            page.write_text(updated, encoding="utf-8", newline="\n")
            linked.append(page.name)
    return linked


def _file_contents(args: dict) -> str:
    if args.get("contents") is not None:
        return str(args.get("contents"))
    for key in ("content", "text", "body"):
        if args.get(key) is not None:
            return str(args.get(key))
    return ""


def _write_file(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args["path"]), ctx)
    path, outside = _retarget_file(path, ctx)
    contents = _file_contents(args)
    contents = contents.replace("\r\n", "\n")
    shown = _display(path, ctx)
    if path.exists() and path.is_dir():
        return f"Error: {shown} is a folder"
    existed = path.is_file()
    if existed:
        blob = path.read_bytes()
        if b"\x00" in blob[:8192]:
            return f"Error: refusing to replace binary file {shown}"
        existing = blob.decode("utf-8", "replace").replace("\r\n", "\n")
        preview = _diff(shown, existing, contents)
        title = f"Replace {shown}"
    else:
        preview = contents if contents else "(empty file)"
        title = f"Create {shown}"
    if not ctx.approve(Action("write", title, _clip(preview), outside=outside)):
        return _denied()
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = ""
    if path.suffix.lower() in {".html", ".htm"}:
        html, css = _split_html_and_css(contents)
        if css:
            contents = html
            (path.parent / "style.css").write_text(css, encoding="utf-8", newline="\n")
            extra = " Saved the stylesheet as style.css."
    path.write_text(contents, encoding="utf-8", newline="\n")
    linked = _connect_web_page(path.parent)
    verb = "Replaced" if existed else "Created"
    note = f" Linked {', '.join(linked)}." if linked else ""
    return f"{verb} {shown} ({len(contents.splitlines())} lines).{note}{extra}"


def _edit_file(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args["path"]), ctx)
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") if args.get("new_string") is not None else "")
    replace_all = bool(args.get("replace_all"))
    shown = _display(path, ctx)
    if not old:
        return "Error: old_string is empty"
    if old == new:
        return "Error: old_string and new_string are the same"
    if not path.exists() or not path.is_file():
        return f"Error: file does not exist: {shown}. Use write_file to create it."
    blob = path.read_bytes()
    if b"\x00" in blob[:8192]:
        return f"Error: {shown} looks like a binary file."
    text = blob.decode("utf-8", "replace").replace("\r\n", "\n")
    old_n = old.replace("\r\n", "\n")
    new_n = new.replace("\r\n", "\n")
    count = text.count(old_n)
    if count == 0:
        return (
            f"Error: old_string was not found in {shown}. "
            "Read the file and copy an exact snippet, without the line-number prefixes."
        )
    if count > 1 and not replace_all:
        return (
            f"Error: old_string appears {count} times in {shown}. "
            "Add surrounding lines so it is unique, or set replace_all true."
        )
    updated = text.replace(old_n, new_n) if replace_all else text.replace(old_n, new_n, 1)
    title = f"Update {shown}"
    if not ctx.approve(Action("write", title, _clip(_diff(shown, text, updated)), outside=outside)):
        return _denied()
    path.write_text(updated, encoding="utf-8", newline="\n")
    times = count if replace_all else 1
    return f"Updated {shown} ({times} replacement{'s' if times != 1 else ''})."


def _delete_file(args: dict, ctx: Context) -> str:
    path, outside = _resolve(str(args["path"]), ctx)
    shown = _display(path, ctx)
    if not path.exists():
        return f"Error: file does not exist: {shown}"
    if path.is_dir():
        return f"Error: {shown} is a folder. delete_file only removes a file."
    size = path.stat().st_size
    preview = f"Delete file {shown} ({size} bytes)"
    if not ctx.approve(Action("delete", f"Delete {shown}", preview, outside=outside)):
        return _denied()
    path.unlink()
    return f"Deleted {shown}"


def _run_command(args: dict, ctx: Context) -> str:
    command = str(args.get("command") or "").strip()
    if not command:
        return "Error: command is empty"
    secret = str(ctx.config_dir).lower()
    if ".pc-console" in command.lower() or secret in command.lower():
        return "Refused. This command targets the app's saved login."
    timeout = int(args.get("timeout_seconds") or 60)
    timeout = min(max(timeout, 1), 120)
    dangerous = is_dangerous_command(command)
    title = "Run a destructive command" if dangerous else "Run a command"
    preview = command
    if not ctx.approve(Action("shell", title, _clip(preview, 2000), dangerous=dangerous)):
        return _denied()
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=str(ctx.workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"Error: command timed out after {timeout} seconds."
    output = (completed.stdout or "") + (("\n" + completed.stderr) if completed.stderr else "")
    output = output.strip()
    if len(output) > 12000:
        output = output[:12000] + "\n... output truncated"
    if not output:
        output = "(no output)"
    return f"Exit code {completed.returncode}\n{output}"


def _diff(name: str, before: str, after: str) -> str:
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=name,
            tofile=name,
        )
    )
    return diff or "(no text change)"


def _clip(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n... preview truncated"
