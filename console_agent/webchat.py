"""Sign in on the chat website, then turn its replies into PC actions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from console_agent.config import config_dir
from console_agent.provider import ModelTurn, ProviderError, ToolCall, _text

SITES = {
    "deepseek-chat": "https://chat.deepseek.com/",
    "gemini-chat": "https://gemini.google.com/app",
}

FORMAT_RULES = """When the PC must do something, use one of these forms.

To create or replace a file, always use this shape. Never put file text inside a TOOL line. The file text can contain quotes and blank lines:
FILE C:/Users/Dell/OneDrive/Desktop/folder/name.html
<<<
file text here
>>>

For any other action, one line:
TOOL {"name":"tool_name","arguments":{}}
Tool names: list_dir, read_file, grep, make_dir, edit_file, delete_file, run_command.
Write every path with forward slashes, like C:/Users/Dell/OneDrive/Desktop, never with backslashes.
A web page in one folder must connect: index.html contains <link rel="stylesheet" href="style.css"> and <script src="script.js"></script>.
Do not use the backtick character. The website removes it. Join strings with +.
Close each FILE block with a line that is only >>> before you write anything else. A file holds only its own content: never put a TOOL line or any other command inside a FILE block or in a file's text.

Before creating a folder, list the parent. If a folder with that name already exists, including a name that differs only by spaces, do not create another folder. Write the files inside the existing folder.
Do one thing per reply: send a single FILE block or a single TOOL line, then stop and wait for the result from this PC before the next step. Never add the next command to the end of a file.
A reply with no FILE block and no TOOL line changes nothing on the PC.
"""

ASSISTANT_SELECTORS = (
    ".ds-markdown",
    "message-content.model-response-text",
    "message-content",
    "model-response",
    "[data-message-author-role='model']",
    "[data-message-author-role='assistant']",
    "[data-testid*='conversation-turn']",
    "[data-testid='bubble']",
    "div.markdown",
    "div.prose",
)

COMPOSER_SELECTORS = (
    "[aria-label='Enter a prompt for Gemini']",
    "[aria-label*='prompt' i]",
    "[aria-label*='message' i]",
    "textarea#chat-input",
    "#chat-input",
    "div[contenteditable='true'][role='textbox']",
    "div[contenteditable='true']",
    "[role='textbox']",
    "textarea[placeholder]",
    "textarea",
)

# Buttons that send the current message. Tried in order; the last visible,
# enabled match wins so a disabled placeholder never gets clicked.
SEND_SELECTORS = (
    "button[aria-label*='Send' i]",
    "button[aria-label*='发送']",
    "button[data-testid*='send' i]",
    "button[type='submit']",
)

# Markers that mean the page is a bot wall or an outage, not the chat.
BLOCK_MARKERS = (
    "just a moment",
    "verify you are human",
    "verifying you are human",
    "are you a robot",
    "unusual traffic",
    "request could not be satisfied",
    "request blocked",
    "access denied",
    "403 error",
    "you have been blocked",
    "enable javascript and cookies",
    "checking your browser",
)

# Markers that mean the account hit a usage cap. Surfaced as a clear message
# instead of being mistaken for an empty reply.
RATE_LIMIT_MARKERS = (
    "you've reached your limit",
    "you have reached your limit",
    "reached the limit",
    "rate limit",
    "too many requests",
    "usage limit",
    "limit for today",
    "try again later",
    "please try again tomorrow",
)

# URL fragments that mean the session dropped back to a sign-in page.
LOGGED_OUT_URL_MARKERS = (
    "sign_in",
    "signin",
    "accounts.google.com",
    "servicelogin",
    "/login",
    "auth/login",
)

# A current, ordinary desktop Chrome user-agent. An out-of-date or missing UA
# is one of the easiest automation tells, so the background window sets this.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Runs before any page script. Hides the headless/automation tells that
# DeepSeek and Gemini check for before they will load the chat UI.
_STEALTH_JS = """
try {
  Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
} catch (e) {}
try {
  if (!window.chrome) { window.chrome = { runtime: {} }; }
} catch (e) {}
try {
  Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
} catch (e) {}
try {
  const original = navigator.permissions && navigator.permissions.query;
  if (original) {
    navigator.permissions.query = (parameters) =>
      parameters && parameters.name === 'notifications'
        ? Promise.resolve({state: Notification.permission})
        : original(parameters);
  }
} catch (e) {}
"""

PORTS = {
    "deepseek-chat": 9411,
    "gemini-chat": 9412,
}

_SESSIONS: dict[str, "WebChat"] = {}


def session(provider_id: str) -> "WebChat":
    chat = _SESSIONS.get(provider_id)
    if chat is None:
        chat = WebChat(provider_id)
        _SESSIONS[provider_id] = chat
    return chat


def close_session(provider_id: str) -> None:
    chat = _SESSIONS.pop(provider_id, None)
    if chat is not None:
        chat.close()


class WebChatProvider:
    """Same complete() shape as the API providers, backed by a signed-in website."""

    def __init__(self, provider_id: str):
        from console_agent.provider import PROVIDERS

        spec = PROVIDERS[provider_id]
        self.id = provider_id
        self.label = spec["label"]
        self.model = spec["default_model"]
        self.api_key = ""
        self.account_token = ""
        self._sent = 0
        self.chat = session(provider_id)

    def on_reset(self) -> None:
        self._sent = 0
        self.chat.new_chat()

    def close(self) -> None:
        close_session(self.id)

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> ModelTurn:
        del tools
        delta = messages[self._sent :]
        first = self._sent == 0
        self._sent = len(messages)
        reply = self.chat.send(_render(delta, first=first))
        return parse_tool_reply(reply)


class WebChat:
    def __init__(self, provider_id: str):
        self.provider_id = provider_id
        self.url = SITES[provider_id]
        self.profile = config_dir() / "browser" / provider_id
        self.port = PORTS[provider_id]
        self._playwright = None
        self._browser = None
        self._proc = None
        self._page = None
        self._visible = None

    def open(self) -> None:
        """Show the site so the user can sign in. Automation attaches after Enter."""
        if _cdp_ready(self.port):
            self.close()
        self._launch(visible=True)

    def background(self) -> bool:
        """Close the visible window and keep the signed-in session without a window."""
        self._ensure(visible=False)
        return self.has_composer()

    def has_composer(self) -> bool:
        self._ensure(visible=bool(self._visible))
        try:
            for attempt in range(2):
                for _ in range(16):
                    if self._settled() and not self._logged_out() and self._composer() is not None:
                        return True
                    self._page.wait_for_timeout(500)
                if attempt == 0 and not self._logged_out():
                    self._go()
                else:
                    break
            return False
        except Exception:
            return False

    def new_chat(self) -> None:
        if self._page is None:
            return
        try:
            self._go()
        except Exception:
            self.close()

    def close(self) -> None:
        browser = self._browser
        playwright = self._playwright
        proc = self._proc
        self._page = None
        self._browser = None
        self._playwright = None
        self._proc = None
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        _stop_owned_browser(proc, self.profile)

    def send(self, prompt: str) -> str:
        self._ensure(visible=False)
        self._clear_block()
        if self.url.split("/")[2] not in (self._page.url or ""):
            self._go()
        for _ in range(16):
            if self._settled() or self._logged_out():
                break
            self._page.wait_for_timeout(500)
        if self._logged_out():
            raise ProviderError(
                "That site is still on the sign-in page. Finish signing in, then run /login again."
            )
        box = self._composer()
        if box is None:
            self._go()
            box = self._composer()
        if box is None:
            raise ProviderError(
                "The chat box is not available. Run /login and sign in again."
            )
        before = self._assistant_count()
        previous = self._last_reply()
        self._fill(box, prompt[:12000])
        self._submit()
        print("Waiting for the website to finish the reply...", flush=True)
        return self._wait_for_reply(before, previous)

    def _clear_block(self) -> None:
        """A bot wall is often a one-off challenge. Reload once before failing."""
        try:
            title = self._page.title() or ""
        except Exception:
            title = ""
        if not _block_reason(title, self._page_body()):
            return
        self._go()
        for _ in range(16):
            self._page.wait_for_timeout(500)
            if self._settled():
                break
        self._reject_block_page()

    def _launch(self, visible: bool) -> None:
        self.profile.mkdir(parents=True, exist_ok=True)
        args = _chrome_args(
            _browser_path(),
            self.profile,
            self.port,
            self.url,
            visible=visible,
            headless=_force_headless(),
        )
        self._visible = visible
        self._proc = subprocess.Popen(args)
        if not _wait_cdp(self.port):
            self.close()
            raise ProviderError(
                "The chat session did not start. Close any chat window left open by this app, then run /login again."
            )

    def _ensure(self, visible: bool = False) -> None:
        if self._page is not None and self._visible == visible:
            try:
                _ = self._page.url
                return
            except Exception:
                self._page = None
        if _cdp_ready(self.port) and self._visible != visible:
            self.close()
            time.sleep(0.6)
        if not _cdp_ready(self.port):
            self._launch(visible)
        self._visible = visible
        self._connect()

    def _connect(self) -> None:
        if self._page is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise ProviderError(
                "Website sign-in needs Playwright. Run: py -3 -m pip install playwright"
            ) from exc
        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        except Exception as exc:
            self.close()
            raise ProviderError(f"Could not attach to the chat session. {exc}") from exc
        context = self._browser.contexts[0]
        try:
            context.add_init_script(_STEALTH_JS)
        except Exception:
            pass
        page = _pick_page(context)
        for _ in range(10):
            if (page.url or "").startswith("http"):
                break
            page.wait_for_timeout(300)
            page = _pick_page(context)
        self._page = page

    def _go(self) -> None:
        try:
            self._page.goto(self.url, wait_until="commit", timeout=15000)
        except Exception:
            return

    def _page_body(self, limit: int = 2000) -> str:
        try:
            return (self._page.locator("body").inner_text(timeout=2000) or "")[:limit]
        except Exception:
            return ""

    def _reject_block_page(self) -> None:
        try:
            title = self._page.title() or ""
        except Exception:
            title = ""
        reason = _block_reason(title, self._page_body())
        if reason:
            raise ProviderError(reason)

    def _settled(self) -> bool:
        try:
            text = self._page.locator("body").inner_text(timeout=1000)
        except Exception:
            return False
        return len(" ".join(text.split())) > 40

    def _logged_out(self) -> bool:
        if _looks_logged_out_url(self._page.url or ""):
            return True
        try:
            pattern = re.compile(r"^\s*(sign in|log in)\s*$", re.I)
            button = self._page.get_by_role("button", name=pattern)
            if button.count() > 0 and button.first.is_visible():
                return True
            link = self._page.get_by_role("link", name=pattern)
            return link.count() > 0 and link.first.is_visible()
        except Exception:
            return False

    def _composer(self):
        page = self._page
        if _looks_logged_out_url(page.url or ""):
            return None
        for selector in COMPOSER_SELECTORS:
            found = page.locator(selector)
            try:
                count = found.count()
            except Exception:
                continue
            for index in range(count - 1, -1, -1):
                item = found.nth(index)
                try:
                    if item.is_visible():
                        return item
                except Exception:
                    continue
        return None

    def _fill(self, box, prompt: str) -> None:
        try:
            box.click()
        except Exception:
            pass
        # Clear anything already in the box so a retry never stacks text.
        try:
            self._page.keyboard.press("Control+A")
            self._page.keyboard.press("Delete")
        except Exception:
            pass
        try:
            box.fill(prompt)
            return
        except Exception:
            pass
        # contenteditable boxes (Gemini) reject fill(); type into them instead.
        try:
            self._page.keyboard.insert_text(prompt)
            return
        except Exception:
            pass
        self._page.keyboard.type(prompt)

    def _submit(self) -> None:
        page = self._page
        for selector in SEND_SELECTORS:
            try:
                button = page.locator(selector)
                count = button.count()
            except Exception:
                continue
            for index in range(count - 1, -1, -1):
                item = button.nth(index)
                try:
                    if item.is_visible() and item.is_enabled():
                        item.click()
                        return
                except Exception:
                    continue
        page.keyboard.press("Enter")

    def _assistant_count(self) -> int:
        total = 0
        for selector in ASSISTANT_SELECTORS:
            try:
                total = max(total, self._page.locator(selector).count())
            except Exception:
                continue
        return total

    def _last_reply(self) -> str:
        for selector in ASSISTANT_SELECTORS:
            found = self._page.locator(selector)
            try:
                count = found.count()
            except Exception:
                continue
            if count:
                try:
                    text = found.nth(count - 1).inner_text()
                except Exception:
                    continue
                if text.strip():
                    return text.strip()
        return ""

    def _generating(self) -> bool:
        """True while the site is still producing a reply.

        The stop/cancel button is the only dependable signal. A disabled send
        button is NOT usable here: both sites disable send whenever the composer
        is empty, which it always is right after a message goes out, so that
        check would read as "forever generating."
        """
        stop = re.compile(r"\b(stop|cancel|停止|停止生成)\b", re.I)
        try:
            button = self._page.get_by_role("button", name=stop)
            if button.count() > 0 and button.first.is_visible():
                return True
        except Exception:
            pass
        try:
            labelled = self._page.locator(
                "button[aria-label*='Stop' i], button[aria-label*='Cancel' i], "
                "button[aria-label*='停止']"
            )
            return labelled.count() > 0 and labelled.first.is_visible()
        except Exception:
            return False

    def _wait_for_reply(self, before: int, previous: str) -> str:
        """Return the finished reply.

        Text-stability is the source of truth: a reply whose text has not
        changed for a few seconds is done. The stop button only lets a done
        reply return sooner; it can never hold completion open, so a missed or
        lingering stop button costs at most a few extra seconds, never a hang.
        """
        started = time.time()
        hard_cap = started + 300        # never hang the whole app
        no_reply_limit = 60             # nothing arrived at all -> give up
        quiet_fast = 3.0                # unchanged + not generating -> done
        quiet_sure = 8.0                # unchanged this long -> done regardless
        quiet_file = 30.0               # an unterminated FILE block: wait longer
        last_change = started
        latest = previous
        best = ""
        while time.time() < hard_cap:
            self._page.wait_for_timeout(500)
            now = time.time()
            current = self._last_reply()
            if current and current != latest:
                last_change = now
                latest = current
            if current and current != previous:
                best = current
                reason = _rate_limit_reason(current)
                if reason:
                    raise ProviderError(reason)
            quiet = now - last_change
            if best:
                if _file_block_open(current):
                    if quiet >= quiet_file:
                        return best
                    continue
                if quiet >= quiet_sure:
                    return best
                if quiet >= quiet_fast and not self._generating():
                    return best
            elif now - started >= no_reply_limit and not self._generating():
                break
        if best:
            return best
        reason = _rate_limit_reason(self._page_body())
        if reason:
            raise ProviderError(reason)
        title = ""
        try:
            title = self._page.title() or "the chat page"
        except Exception:
            title = "the chat page"
        raise ProviderError(
            f"{title} did not finish a reply. If it is still spinning, reload that window and try the message again."
        )


_TOOL_NAMES = {
    "list_dir",
    "read_file",
    "grep",
    "make_dir",
    "write_file",
    "edit_file",
    "delete_file",
    "run_command",
}


def parse_tool_reply(text: str) -> ModelTurn:
    calls: list[ToolCall] = []
    openai_calls: list[dict] = []
    text, _ = _take_file_blocks(text, calls, openai_calls)
    kept: list[str] = []
    index = 0
    for match in re.finditer(r"TOOL\b", text, re.I):
        if match.start() < index:
            continue
        brace = text.find("{", match.end())
        if brace < 0 or brace - match.end() > 24:
            continue
        gap = text[match.end() : brace]
        if gap.strip(" \t\r\n:`"):
            continue
        extracted = _json_object_at(text, brace)
        if extracted is None:
            continue
        blob, end = extracted
        payload = _loads_tool(blob)
        if payload is None:
            continue
        kept.append(text[index : match.start()])
        _add_call(calls, openai_calls, payload)
        index = end
    kept.append(text[index:])
    content = _clean_reply("".join(kept))
    raw: dict = {"role": "assistant", "content": content or None}
    if openai_calls:
        raw["tool_calls"] = openai_calls
    return ModelTurn(content=content, tool_calls=calls, raw_message=raw, finish_reason="tool_calls" if calls else "stop")


def _file_header(line: str) -> str | None:
    match = re.match(r"^[ \t>*-]*FILE[ \t]+(\S.*?)\s*$", line)
    if not match:
        return None
    path = match.group(1).strip().strip("`").strip()
    if not path or ("/" not in path and "\\" not in path and "." not in path):
        return None
    return path


def _file_block_open(text: str) -> bool:
    """True when a FILE instruction has started and its closing line is not in yet."""
    last_file = -1
    last_close = -1
    for index, line in enumerate(text.splitlines()):
        if _file_header(line):
            last_file = index
        elif line.strip() == ">>>":
            last_close = index
    return last_file >= 0 and last_close < last_file


def _take_file_blocks(text: str, calls: list[ToolCall], openai_calls: list[dict]) -> tuple[str, int]:
    lines = text.splitlines()
    kept: list[str] = []
    index = 0
    taken = 0
    while index < len(lines):
        path = _file_header(lines[index])
        if not path:
            kept.append(lines[index])
            index += 1
            continue
        index += 1
        if index < len(lines) and lines[index].strip() == "<<<":
            index += 1
        body: list[str] = []
        while index < len(lines):
            if lines[index].strip() == ">>>":
                index += 1
                break
            if _file_header(lines[index]):
                break
            body.append(lines[index])
            index += 1
        body, note = _peel_trailing_note(body)
        _add_call(
            calls,
            openai_calls,
            {"name": "write_file", "arguments": {"path": path, "contents": "\n".join(body)}},
        )
        kept.extend(note)
        taken += 1
    return "\n".join(kept), taken


def _peel_trailing_note(body: list[str]) -> tuple[list[str], list[str]]:
    """Keep a chat summary out of the file when the closing >>> line never arrived."""
    note: list[str] = []
    while body and _is_note_line(body[-1]):
        note.append(body.pop())
    while body and body[-1].strip() == "":
        body.pop()
    note.reverse()
    return body, note


def _is_note_line(line: str) -> bool:
    text = line.strip()
    if not text:
        return True
    if any(char in text for char in "{}<>;=`"):
        return False
    return len(text.split()) >= 6


def _add_call(calls: list[ToolCall], openai_calls: list[dict], payload: dict) -> None:
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    if str(payload.get("name")) == "write_file" and "contents" not in arguments:
        for key in ("content", "text", "body"):
            if key in arguments:
                arguments["contents"] = arguments.pop(key)
                break
    argument_text = json.dumps(arguments, ensure_ascii=False)
    tool_id = f"tool_{len(calls) + 1}"
    name = str(payload["name"])
    calls.append(ToolCall(id=tool_id, name=name, arguments=argument_text))
    openai_calls.append(
        {
            "id": tool_id,
            "type": "function",
            "function": {"name": name, "arguments": argument_text},
        }
    )


# Argument fields that carry a file body or a command, where a repaired
# "\n" / "\t" / "\r" almost certainly meant a real control character rather
# than two literal characters. "path" is never here: a backslash in a path is
# a folder separator and must stay doubled.
_BODY_FIELDS = ("contents", "content", "text", "body", "old_string", "new_string", "command")


def _loads_tool(blob: str) -> dict | None:
    escaped = _escape_raw_controls(blob)
    # Non-destructive candidates first: the text as the model wrote it, and with
    # raw control characters escaped (for JSON a website wrapped onto several
    # lines). These keep the model's intended strings exactly as written.
    for candidate in (blob, escaped):
        payload = _try_tool(candidate)
        if payload is not None:
            return payload
    # Only if those fail do we repair lone backslashes, for a Windows path the
    # model left unescaped. That repair doubles EVERY lone backslash, so a
    # "\n" / "\t" / "\r" escape inside a file body is turned into a literal
    # backslash-n. Undo that over-escaping in body fields only, never in a path.
    for candidate in (blob, escaped):
        payload = _try_tool(_repair_json_slashes(candidate))
        if payload is not None:
            return _restore_body_escapes(payload)
    return None


def _try_tool(candidate: str) -> dict | None:
    try:
        payload = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(payload, dict) and str(payload.get("name") or "") in _TOOL_NAMES:
        return payload
    return None


def _restore_body_escapes(payload: dict) -> dict:
    """After a backslash repair, turn a literal \\n / \\t / \\r in a file body
    back into the control character the model meant. Leaves a path alone, and
    leaves a value that already has real newlines alone."""
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        return payload
    for key in _BODY_FIELDS:
        value = arguments.get(key)
        if (
            isinstance(value, str)
            and "\\" in value
            and "\n" not in value
            and "\r" not in value
        ):
            arguments[key] = _reinterpret_escapes(value)
    return payload


def _reinterpret_escapes(value: str) -> str:
    replacements = {"n": "\n", "t": "\t", "r": "\r"}
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value) and value[index + 1] in replacements:
            out.append(replacements[value[index + 1]])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _json_object_at(text: str, start: int) -> tuple[str, int] | None:
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1], index + 1
    return None


def _escape_raw_controls(text: str) -> str:
    """Make a JSON string valid when a website wrapped it onto several lines."""
    out: list[str] = []
    index = 0
    in_string = False
    while index < len(text):
        char = text[index]
        if not in_string:
            if char == '"':
                in_string = True
            out.append(char)
            index += 1
            continue
        if char == "\\":
            out.append(char)
            if index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
            else:
                index += 1
            continue
        if char == '"':
            in_string = False
            out.append(char)
            index += 1
            continue
        if char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _repair_json_slashes(text: str) -> str:
    """Turn Windows paths like C:\\Users into valid JSON escapes."""
    out: list[str] = []
    index = 0
    in_string = False
    while index < len(text):
        char = text[index]
        if not in_string:
            if char == '"':
                in_string = True
            out.append(char)
            index += 1
            continue
        if char == '"':
            in_string = False
            out.append(char)
            index += 1
            continue
        if char != "\\":
            out.append(char)
            index += 1
            continue
        nxt = text[index + 1] if index + 1 < len(text) else ""
        if nxt in '"\\/':
            out.append("\\")
            out.append(nxt)
            index += 2
            continue
        if nxt == "u" and index + 6 <= len(text) and all(c in "0123456789abcdefABCDEF" for c in text[index + 2 : index + 6]):
            out.append(text[index : index + 6])
            index += 6
            continue
        out.append("\\\\")
        index += 1
    return "".join(out)


def _clean_reply(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in {"```", "```json", "```text", "```tool"}:
            continue
        if stripped in {"`", "``"}:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _cdp_ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.4) as response:
            return response.status == 200
    except Exception:
        return False


def _wait_cdp(port: int) -> bool:
    for _ in range(40):
        if _cdp_ready(port):
            return True
        time.sleep(0.25)
    return False


def _force_headless() -> bool:
    """Off-screen headed is the stealthy default; CONSOLE_HEADLESS=1 forces real headless."""
    return str(os.environ.get("CONSOLE_HEADLESS", "")).strip().lower() in {"1", "true", "yes", "on"}


def _chrome_args(
    browser: str,
    profile: Path,
    port: int,
    url: str,
    visible: bool,
    headless: bool = False,
) -> list[str]:
    """Build the launch command line.

    The background window is a real, headed browser moved far off-screen rather
    than true headless, because DeepSeek and Gemini both screen out headless
    Chrome before the chat UI loads. Automation banners are suppressed and a
    current desktop user-agent is pinned so the sign-in and background sessions
    share one fingerprint.
    """
    args = [
        browser,
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=Translate,AutomationControlled",
        "--window-size=1280,800",
        f"--user-agent={DEFAULT_USER_AGENT}",
    ]
    if visible:
        args.append("--new-window")
    elif headless:
        args.append("--headless=new")
    else:
        # Headed but parked far off-screen: out of the user's way, yet a full
        # non-headless browser as far as the website can tell.
        args.append("--window-position=-32000,-32000")
    args.append(url)
    return args


def _block_reason(title: str, body: str) -> str | None:
    """Return a message when the page is a bot wall or outage, else None."""
    haystack = f"{title}\n{body}".lower()
    for marker in BLOCK_MARKERS:
        if marker in haystack:
            return (
                "The website put up a verification or block page for the background "
                "session. Open it with /login, finish any human check, then try again."
            )
    return None


def _rate_limit_reason(text: str) -> str | None:
    """Return a message when the text shows a usage cap, else None."""
    lowered = (text or "").lower()
    for marker in RATE_LIMIT_MARKERS:
        if marker in lowered:
            return (
                "The AI website reported a usage limit on this account. Wait for it to "
                "reset, or switch to another provider with /switch."
            )
    return None


def _looks_logged_out_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in LOGGED_OUT_URL_MARKERS)


def _browser_path() -> str:
    candidates = (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    )
    for path in candidates:
        if Path(path).exists():
            return path
    raise ProviderError("Install Google Chrome or Microsoft Edge, then run /login again.")


def _pick_page(context):
    pages = list(context.pages)
    for page in pages:
        if (page.url or "").startswith("http"):
            return page
    if pages:
        return pages[0]
    return context.new_page()


def _stop_owned_browser(proc, profile: Path) -> None:
    if proc is not None and proc.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            text=True,
        )
        return
    script = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match 'chrome|msedge' -and $_.CommandLine -like $env:CONSOLE_BROWSER_PROFILE } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    env = os.environ.copy()
    env["CONSOLE_BROWSER_PROFILE"] = f"*{profile}*"
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        env=env,
    )


def _render(delta: list[dict], first: bool) -> str:
    parts: list[str] = []
    if first:
        parts.append(FORMAT_RULES.strip())
    for message in delta:
        role = message.get("role")
        if role == "system":
            text = _text(message.get("content")).strip()
            if text:
                parts.append(text)
        elif role == "user":
            text = _text(message.get("content")).strip()
            if text:
                parts.append(text)
        elif role == "tool":
            result = str(message.get("content") or "")
            if len(result) > 8000:
                result = result[:8000] + "\n...truncated"
            parts.append("Result from this PC:\n" + result)
    parts.append("Use a FILE block to write a file, and TOOL lines for other actions. Plain text with no FILE block and no TOOL line means you are finished.")
    return "\n\n".join(part for part in parts if part)
