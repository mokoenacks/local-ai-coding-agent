import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from console_agent.agent import Agent
from console_agent.config import Config
from console_agent.deepseek_login import LoginError, pkce_challenge
from console_agent.deepseek_login import _require_platform_url
from console_agent.webchat import (
    parse_tool_reply,
    _block_reason,
    _chrome_args,
    _looks_logged_out_url,
    _rate_limit_reason,
)
from console_agent.provider import (
    ModelTurn,
    ProviderError,
    ToolCall,
    check_url,
    openai_messages_to_anthropic,
    parse_anthropic_message,
)
from console_agent.tools import Action, Context, Decision, is_dangerous_command, run_tool


def allow(_action):
    return Decision.ALLOW


def deny(_action):
    return Decision.DENY


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.config = self.root / "login-store"
        self.config.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self, ask=allow):
        return Context(workspace=self.workspace, config_dir=self.config, ask=ask)

    def test_create_update_delete(self):
        ctx = self.ctx()
        created = run_tool(
            "write_file",
            {"path": "notes/hello.txt", "contents": "alpha\nbeta\n"},
            ctx,
        )
        self.assertIn("Created", created)
        target = self.workspace / "notes" / "hello.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "alpha\nbeta\n")

        updated = run_tool(
            "edit_file",
            {"path": "notes/hello.txt", "old_string": "beta", "new_string": "gamma"},
            ctx,
        )
        self.assertIn("Updated", updated)
        self.assertIn("gamma", target.read_text(encoding="utf-8"))

        missing = run_tool(
            "edit_file",
            {"path": "notes/hello.txt", "old_string": "nope", "new_string": "x"},
            ctx,
        )
        self.assertIn("not found", missing)

        repeated = run_tool(
            "edit_file",
            {"path": "notes/hello.txt", "old_string": "a", "new_string": "b"},
            ctx,
        )
        self.assertIn("times", repeated)

        deleted = run_tool("delete_file", {"path": "notes/hello.txt"}, ctx)
        self.assertIn("Deleted", deleted)
        self.assertFalse(target.exists())

    def test_crlf_edit(self):
        target = self.workspace / "win.txt"
        target.write_bytes(b"one\r\ntwo\r\n")
        result = run_tool(
            "edit_file",
            {"path": "win.txt", "old_string": "two", "new_string": "three"},
            self.ctx(),
        )
        self.assertIn("Updated", result)
        self.assertIn("three", target.read_text(encoding="utf-8"))

    def test_deny_does_not_write(self):
        result = run_tool(
            "write_file",
            {"path": "nope.txt", "contents": "secret"},
            self.ctx(deny),
        )
        self.assertTrue(result.startswith("Denied"))
        self.assertFalse((self.workspace / "nope.txt").exists())

    def test_session_allow_skips_later_prompts(self):
        calls = []

        def once(action):
            calls.append(action.kind)
            return Decision.ALLOW_WRITES

        ctx = self.ctx(once)
        run_tool("write_file", {"path": "a.txt", "contents": "a"}, ctx)
        run_tool("write_file", {"path": "b.txt", "contents": "b"}, ctx)
        self.assertEqual(calls, ["write"])
        self.assertTrue((self.workspace / "b.txt").exists())

    def test_allow_everything_also_skips_command_prompts(self):
        calls = []

        def once(action):
            calls.append(action.kind)
            return Decision.ALLOW_ALL

        ctx = self.ctx(once)
        # The first write prompts once; ALLOW_ALL then covers files AND commands.
        run_tool("write_file", {"path": "a.txt", "contents": "a"}, ctx)
        self.assertEqual(calls, ["write"])
        self.assertTrue(ctx.allow_writes)
        self.assertTrue(ctx.allow_shell)
        # A later command is auto-approved without asking again.
        self.assertTrue(ctx.approve(Action("shell", "run tests", "")))
        self.assertEqual(calls, ["write"])

    def test_allow_files_only_still_asks_for_commands(self):
        calls = []

        def once(action):
            calls.append(action.kind)
            if action.kind in {"write", "delete"}:
                return Decision.ALLOW_WRITES
            return Decision.DENY

        ctx = self.ctx(once)
        run_tool("write_file", {"path": "a.txt", "contents": "a"}, ctx)
        run_tool("write_file", {"path": "b.txt", "contents": "b"}, ctx)
        # File changes stop prompting after one approval...
        self.assertEqual(calls, ["write"])
        self.assertTrue(ctx.allow_writes)
        self.assertFalse(ctx.allow_shell)
        # ...but a command still prompts (here it is denied).
        self.assertFalse(ctx.approve(Action("shell", "run tests", "")))
        self.assertEqual(calls, ["write", "shell"])

    def test_dangerous_action_never_grants_session_allow(self):
        # Even if the callback says "allow everything", a dangerous action
        # must not silently switch on session-wide approval.
        ctx = self.ctx(lambda action: Decision.ALLOW_ALL)
        self.assertFalse(ctx.approve(Action("shell", "format", "", dangerous=True)))
        self.assertFalse(ctx.allow_writes)
        self.assertFalse(ctx.allow_shell)

    def test_login_store_is_blocked(self):
        secret = self.config / "config.json"
        result = run_tool(
            "read_file",
            {"path": str(secret)},
            self.ctx(),
        )
        self.assertIn("blocked", result)
        self.assertFalse(secret.exists())

    def test_existing_folder_is_reused(self):
        parent = self.workspace / "desk"
        parent.mkdir()
        existing = parent / "testing 103"
        existing.mkdir()
        (existing / "test103.txt").write_text("keep", encoding="utf-8")
        created = run_tool(
            "make_dir",
            {"path": str(parent / "testing103")},
            self.ctx(),
        )
        self.assertIn("already exists", created)
        self.assertIn("testing 103", created)
        self.assertFalse((parent / "testing103").exists())
        written = run_tool(
            "write_file",
            {"path": str(parent / "testing103" / "index.html"), "content": "<p>Hi</p>"},
            self.ctx(),
        )
        self.assertIn("Created", written)
        self.assertEqual((existing / "index.html").read_text(encoding="utf-8"), "<p>Hi</p>")
        self.assertFalse((parent / "testing103").exists())

    def test_html_picks_up_css_and_js_in_the_same_folder(self):
        page = self.workspace / "index.html"
        (self.workspace / "style.css").write_text("body{margin:0}\n", encoding="utf-8")
        (self.workspace / "script.js").write_text("console.log(1)\n", encoding="utf-8")
        result = run_tool(
            "write_file",
            {"path": "index.html", "contents": "<main>Hi</main>\n"},
            self.ctx(),
        )
        text = page.read_text(encoding="utf-8")
        self.assertIn('href="style.css"', text)
        self.assertIn('src="script.js"', text)
        self.assertIn("Linked index.html", result)

    def test_css_glued_after_html_becomes_a_linked_stylesheet(self):
        result = run_tool(
            "write_file",
            {
                "path": "index.html",
                "contents": "<main class=\"tasks-card\"><p>Hi</p></main>\n\nbody {\ncolor: var(--text-primary);\n}\n",
            },
            self.ctx(),
        )
        html = (self.workspace / "index.html").read_text(encoding="utf-8")
        css = (self.workspace / "style.css").read_text(encoding="utf-8")
        self.assertIn('href="style.css"', html)
        self.assertNotIn("color: var(--text-primary)", html)
        self.assertIn(":root", css)
        self.assertIn("color: var(--text-primary)", css)
        self.assertIn("style.css", result)

    def test_outside_workspace_is_flagged(self):
        seen = []

        def spy(action):
            seen.append(action)
            return Decision.DENY

        outside = self.root / "other.txt"
        result = run_tool(
            "write_file",
            {"path": str(outside), "contents": "x"},
            self.ctx(spy),
        )
        self.assertTrue(result.startswith("Denied"))
        self.assertTrue(seen[0].outside)
        self.assertFalse(outside.exists())

    def test_read_numbers_are_not_in_the_file(self):
        (self.workspace / "plain.txt").write_text("hello\n", encoding="utf-8")
        shown = run_tool("read_file", {"path": "plain.txt"}, self.ctx())
        self.assertIn("|hello", shown)
        self.assertEqual((self.workspace / "plain.txt").read_text(encoding="utf-8"), "hello\n")

    def test_grep_and_list(self):
        (self.workspace / "app.py").write_text("value = 7\n", encoding="utf-8")
        found = run_tool("grep", {"pattern": "value", "path": "."}, self.ctx())
        self.assertIn("app.py:1:", found)
        listed = run_tool("list_dir", {"path": "."}, self.ctx())
        self.assertIn("app.py", listed)

    def test_delete_folder_is_refused(self):
        (self.workspace / "box").mkdir()
        result = run_tool("delete_file", {"path": "box"}, self.ctx())
        self.assertIn("folder", result)
        self.assertTrue((self.workspace / "box").is_dir())

    def test_dangerous_commands(self):
        self.assertTrue(is_dangerous_command("format C:"))
        self.assertTrue(is_dangerous_command("Remove-Item -Recurse -Force build"))
        self.assertTrue(is_dangerous_command("rm -rf dist"))
        self.assertFalse(is_dangerous_command("Get-ChildItem | Format-Table"))
        self.assertFalse(is_dangerous_command("py -m unittest"))

    def test_denied_command_does_not_run(self):
        result = run_tool(
            "run_command",
            {"command": "Set-Content -Path ran.txt -Value hi"},
            self.ctx(deny),
        )
        self.assertTrue(result.startswith("Denied"))
        self.assertFalse((self.workspace / "ran.txt").exists())

    def test_command_cannot_target_login_store(self):
        result = run_tool(
            "run_command",
            {"command": f"Get-Content '{self.config / 'config.json'}'"},
            self.ctx(),
        )
        self.assertIn("Refused", result)

    def test_shell_runs_when_allowed(self):
        result = run_tool(
            "run_command",
            {"command": "Write-Output hello-from-console"},
            self.ctx(),
        )
        self.assertIn("Exit code 0", result)
        self.assertIn("hello-from-console", result)


class ConfigTests(unittest.TestCase):
    def test_roundtrip_hides_nothing_from_the_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = Config(path)
            cfg.provider = "gemini"
            cfg.set_key("gemini", "secret-value")
            cfg.set_model("gemini", "gemini-3.5-flash")
            cfg.save()
            loaded = Config.load(path)
            self.assertEqual(loaded.provider, "gemini")
            self.assertEqual(loaded.key_for("gemini"), "secret-value")
            self.assertEqual(loaded.model_for("gemini", "other"), "gemini-3.5-flash")


class ProviderGuardTests(unittest.TestCase):
    def test_rejects_plain_http_remote(self):
        with self.assertRaises(ProviderError):
            check_url("http://example.com/v1/chat/completions")

    def test_allows_localhost_and_https(self):
        check_url("http://127.0.0.1:11434/v1/chat/completions")
        check_url("https://api.deepseek.com/chat/completions")


class AgentLoopTests(unittest.TestCase):
    def test_model_instructions_create_a_file(self):
        class Fake:
            label = "Fake"
            model = "fake"

            def __init__(self):
                self.calls = 0

            def complete(self, messages, tools=None):
                self.calls += 1
                if self.calls == 1:
                    return ModelTurn(
                        content="Creating the note.",
                        tool_calls=[
                            ToolCall("1", "write_file", {"path": "note.txt", "contents": "hello\n"})
                        ],
                        raw_message={"role": "assistant", "content": "Creating the note."},
                    )
                self.seen = messages
                return ModelTurn(
                    content="Created note.txt.",
                    raw_message={"role": "assistant", "content": "Created note.txt."},
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            fake = Fake()
            agent = Agent(fake, work, root / "cfg", allow)
            with patch("builtins.print"):
                agent.handle("make a note")
            self.assertEqual((work / "note.txt").read_text(encoding="utf-8"), "hello\n")
            roles = [item["role"] for item in fake.seen]
            self.assertIn("tool", roles)


class WebInstructionTests(unittest.TestCase):
    def test_tool_lines_become_actions_and_prose_stays(self):
        turn = parse_tool_reply(
            "I will create the note.\n"
            'TOOL {"name":"write_file","arguments":{"path":"note.txt","contents":"hello"}}\n'
            "Done after the tool."
        )
        self.assertEqual(turn.tool_calls[0].name, "write_file")
        self.assertIn("create the note", turn.content)
        self.assertIn("note.txt", turn.raw_message["tool_calls"][0]["function"]["arguments"])

    def test_plain_reply_has_no_action(self):
        turn = parse_tool_reply("The folder is empty.")
        self.assertEqual(turn.tool_calls, [])
        self.assertEqual(turn.content, "The folder is empty.")

    def test_windows_path_in_a_tool_line_still_runs(self):
        turn = parse_tool_reply(
            'TOOL {"name":"make_dir","arguments":{"path":"C:\\Users\\Dell\\OneDrive\\Desktop\\testing102"}}'
        )
        self.assertEqual(turn.tool_calls[0].name, "make_dir")
        self.assertEqual(turn.content, "")
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["path"], r"C:\Users\Dell\OneDrive\Desktop\testing102")

    def test_wrapped_file_json_and_content_alias(self):
        turn = parse_tool_reply(
            'TOOL {"name":"write_file","arguments":{"path":"index.html","content":"<p class=\\"hi\\">\n'
            'Hello\n'
            '</p>"}}'
        )
        self.assertEqual(turn.tool_calls[0].name, "write_file")
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertIn("Hello", arguments["contents"])
        self.assertNotIn("content", arguments)

    def test_file_block_becomes_write(self):
        turn = parse_tool_reply("FILE notes/app.js\n<<<\nconst n = 1;\n>>>\n")
        self.assertEqual(turn.tool_calls[0].name, "write_file")
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["path"], "notes/app.js")
        self.assertEqual(arguments["contents"], "const n = 1;")
        self.assertEqual(turn.content, "")

    def test_summary_after_a_file_stays_out_of_the_file(self):
        turn = parse_tool_reply(
            "FILE notes/app.js\n"
            "<<<\n"
            "const n = 1;\n"
            "\n"
            "Updated the app in the folder and checked that the pieces load together.\n"
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["contents"], "const n = 1;")
        self.assertIn("Updated the app", turn.content)

    def test_open_file_block_still_becomes_a_file(self):
        turn = parse_tool_reply(
            "FILE C:/Users/Dell/OneDrive/Desktop/testing 103/index.html\n"
            "<<<\n"
            '<form id="todo-form">\n'
            "</form>\n"
        )
        self.assertEqual(turn.content, "")
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(
            arguments["path"],
            "C:/Users/Dell/OneDrive/Desktop/testing 103/index.html",
        )
        self.assertIn("todo-form", arguments["contents"])

    def test_real_json_newlines_stay_newlines(self):
        turn = parse_tool_reply(
            'TOOL {"name":"write_file","arguments":{"path":"note.txt","contents":"a\\nb"}}'
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["contents"], "a\nb")

    def test_backslash_path_does_not_corrupt_file_newlines(self):
        # The exact shape DeepSeek emitted live: a single-backslash Windows path
        # (invalid JSON, so the parser must repair it) alongside \n escapes in
        # the file body. The path must survive AND the body must get real
        # newlines, not literal backslash-n.
        turn = parse_tool_reply(
            r'TOOL {"name":"write_file","arguments":'
            r'{"path":"C:\Users\Dell\ws\notes.txt","contents":"alpha\nbravo\ncharlie\n"}}'
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["path"], r"C:\Users\Dell\ws\notes.txt")
        self.assertEqual(arguments["contents"], "alpha\nbravo\ncharlie\n")

    def test_backslash_path_segment_starting_with_n_is_kept(self):
        # A path separator before a segment that starts with n/t/r is textually
        # identical to a \n escape; the repair must keep it a separator.
        turn = parse_tool_reply(
            r'TOOL {"name":"make_dir","arguments":{"path":"C:\Users\new_folder"}}'
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["path"], r"C:\Users\new_folder")

    def test_forward_slash_path_is_the_clean_path(self):
        # The recommended shape: forward-slash path is valid JSON, so no repair
        # runs and the body keeps its real newlines untouched.
        turn = parse_tool_reply(
            r'TOOL {"name":"write_file","arguments":'
            r'{"path":"C:/Users/Dell/ws/notes.txt","contents":"alpha\nbravo"}}'
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["path"], "C:/Users/Dell/ws/notes.txt")
        self.assertEqual(arguments["contents"], "alpha\nbravo")

    def test_validly_escaped_literal_backslash_n_is_preserved(self):
        # When the model escapes properly (valid JSON), a literal backslash-n in
        # the body is kept as-is; the repair path never runs, so nothing is
        # reinterpreted.
        turn = parse_tool_reply(
            r'TOOL {"name":"write_file","arguments":'
            r'{"path":"re.txt","contents":"split on \\n now"}}'
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertIn("\\n", arguments["contents"])
        self.assertNotIn("\n", arguments["contents"])

    def test_multiline_file_block_keeps_newlines(self):
        # The form we now steer models to: raw text between <<< and >>>, immune
        # to any JSON escaping issue.
        turn = parse_tool_reply(
            "FILE notes.txt\n<<<\nalpha\nbravo\ncharlie\n>>>\n"
        )
        arguments = json.loads(turn.tool_calls[0].arguments)
        self.assertEqual(arguments["contents"], "alpha\nbravo\ncharlie")


class WebHardeningTests(unittest.TestCase):
    def test_background_window_is_headed_and_offscreen(self):
        args = _chrome_args(
            "chrome.exe", Path("profile"), 9411, "https://chat.deepseek.com/", visible=False
        )
        self.assertIn("--window-position=-32000,-32000", args)
        self.assertNotIn("--headless=new", args)
        self.assertTrue(any("AutomationControlled" in item for item in args))
        self.assertTrue(any(item.startswith("--user-agent=") for item in args))
        self.assertEqual(args[-1], "https://chat.deepseek.com/")

    def test_headless_override_uses_real_headless(self):
        args = _chrome_args(
            "chrome.exe", Path("p"), 9412, "https://x/", visible=False, headless=True
        )
        self.assertIn("--headless=new", args)
        self.assertNotIn("--window-position=-32000,-32000", args)

    def test_visible_window_opens_normally(self):
        args = _chrome_args("chrome.exe", Path("p"), 9411, "https://x/", visible=True)
        self.assertIn("--new-window", args)
        self.assertNotIn("--headless=new", args)
        self.assertNotIn("--window-position=-32000,-32000", args)

    def test_block_page_is_detected(self):
        self.assertIsNotNone(_block_reason("Just a moment...", ""))
        self.assertIsNotNone(_block_reason("", "Please verify you are human to continue."))
        self.assertIsNotNone(_block_reason("", "Sorry, you have been blocked"))
        self.assertIsNone(_block_reason("DeepSeek", "How can I help you today?"))

    def test_rate_limit_is_detected(self):
        self.assertIsNotNone(_rate_limit_reason("You've reached your limit for today."))
        self.assertIsNotNone(_rate_limit_reason("Too many requests, slow down."))
        self.assertIsNone(_rate_limit_reason("Here is the file you asked for."))
        self.assertIsNone(_rate_limit_reason(""))

    def test_logged_out_url_is_detected(self):
        self.assertTrue(_looks_logged_out_url("https://accounts.google.com/ServiceLogin"))
        self.assertTrue(_looks_logged_out_url("https://chat.deepseek.com/sign_in"))
        self.assertFalse(_looks_logged_out_url("https://chat.deepseek.com/"))
        self.assertFalse(_looks_logged_out_url("https://gemini.google.com/app"))


class AccountLoginTests(unittest.TestCase):
    def test_pkce_matches_the_published_vector(self):
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertEqual(pkce_challenge(verifier), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_sign_in_page_must_be_deepseek(self):
        _require_platform_url(
            "https://platform.deepseek.com/dsh/authorize?authorize_id=abc",
            "/dsh/authorize",
        )
        with self.assertRaises(LoginError):
            _require_platform_url("https://example.com/dsh/authorize", "/dsh/authorize")

    def test_account_messages_keep_tool_results(self):
        system, messages, tools = openai_messages_to_anthropic(
            [
                {"role": "system", "content": "Be careful."},
                {"role": "user", "content": "Create a note."},
                {
                    "role": "assistant",
                    "content": "Creating it.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": "{\"path\":\"note.txt\",\"contents\":\"hi\"}",
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "Created note.txt"},
            ],
            [
                {
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "description": "Create a file",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        )
        self.assertIn("Be careful.", system)
        self.assertEqual(messages[2]["content"][0]["type"], "tool_result")
        self.assertEqual(tools[0]["name"], "write_file")

    def test_anthropic_tool_call_becomes_a_file_action(self):
        turn = parse_anthropic_message(
            {
                "stop_reason": "tool_use",
                "content": [
                    {"type": "text", "text": "Creating the note."},
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "write_file",
                        "input": {"path": "note.txt", "contents": "hello\n"},
                    },
                ],
            }
        )
        self.assertEqual(turn.tool_calls[0].name, "write_file")
        self.assertEqual(turn.finish_reason, "tool_calls")
        self.assertIn("note.txt", turn.raw_message["tool_calls"][0]["function"]["arguments"])


if __name__ == "__main__":
    unittest.main()
