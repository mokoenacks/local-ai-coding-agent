"""Interactive console. Sign in once, then approve each change."""

from __future__ import annotations

import argparse
import getpass
import sys
import webbrowser
from pathlib import Path

from console_agent import __version__
from console_agent.agent import Agent
from console_agent.config import Config, config_dir
from console_agent.deepseek_login import LoginError, sign_in
from console_agent.provider import (
    PROVIDERS,
    Provider,
    ProviderError,
    check_url,
    list_ollama_models,
)
from console_agent.tools import Action, Decision
from console_agent.webchat import WebChatProvider, close_session, session
from console_agent.ui import bold, cyan, dim, enable_console, green, red, yellow


def main(argv: list[str] | None = None) -> int:
    enable_console()
    parser = argparse.ArgumentParser(
        prog="console",
        description="Local agent that applies DeepSeek, Gemini, or Ollama instructions on this PC.",
    )
    parser.add_argument("command", nargs="?", choices=["login"])
    parser.add_argument("--provider", choices=list(PROVIDERS))
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)

    if args.version:
        print(__version__)
        return 0
    if args.self_test:
        return _self_test()

    cfg = Config.load()
    if args.provider:
        cfg.provider = args.provider
        cfg.save()
    if args.command == "login":
        return 0 if login(cfg, args.provider) else 1

    workspace = (args.workspace or Path.cwd()).resolve()
    if not workspace.is_dir():
        print(red(f"Workspace is not a folder: {workspace}"))
        return 1
    if not _ensure_login(cfg, args.provider):
        return 1
    try:
        provider = open_provider(cfg)
    except ProviderError as exc:
        print(red(str(exc)))
        return 1

    agent = Agent(provider, workspace, config_dir(), ask)
    _banner(cfg, provider, agent.ctx.workspace)
    while True:
        try:
            line = input(cyan("you> ")).strip()
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print()
            continue
        if not line:
            continue
        if line.startswith("/"):
            if _command(line, cfg, agent):
                return 0
            continue
        if not _ready(cfg):
            print(yellow("Signed out. Type /switch to choose an AI."))
            continue
        try:
            agent.handle(line)
        except ProviderError as exc:
            print(red(str(exc)))
        except KeyboardInterrupt:
            print()
            print(yellow("Stopped."))
        print()


def login(cfg: Config, provider_id: str | None = None) -> bool:
    chosen = provider_id or _choose_provider(cfg)
    if not chosen:
        return False
    spec = PROVIDERS[chosen]
    print()
    print(bold(spec["label"]))
    print(spec["blurb"])
    if spec.get("web"):
        return _login_web(cfg, chosen)
    if chosen == "deepseek":
        return _login_deepseek(cfg)
    if chosen == "ollama":
        return _login_ollama(cfg)
    if chosen == "custom":
        if not _prompt_custom(cfg):
            return False
    elif spec["login_url"]:
        print(f"Opening {spec['login_url']}")
        try:
            webbrowser.open(spec["login_url"])
        except Exception:
            print("Open that address yourself, sign in, and create a key.")
    print("Paste the key once. Later sessions reuse the saved key.")
    try:
        raw = getpass.getpass("Key: ")
    except EOFError:
        print()
        return False
    key = _clean_key(raw)
    if not key:
        print(red("No key was entered."))
        return False
    model = cfg.model_for(chosen, spec["default_model"])
    url = cfg.data.get("custom_url") if chosen == "custom" else None
    trial = Provider(chosen, model, key, url=url or None)
    print(dim(f"Checking the key with {spec['label']}..."))
    try:
        trial.complete([{"role": "user", "content": "Reply with the single word OK"}])
    except ProviderError as exc:
        print(red(str(exc)))
        print("The key was not saved.")
        return False
    cfg.provider = chosen
    cfg.set_key(chosen, key)
    cfg.set_model(chosen, model)
    cfg.save()
    print(green(f"Saved the {spec['label']} login on this PC."))
    print(dim(str(cfg.path)))
    return True


def open_provider(cfg: Config) -> Provider:
    provider_id = cfg.provider if cfg.provider in PROVIDERS else "deepseek"
    spec = PROVIDERS[provider_id]
    model = cfg.model_for(provider_id, spec["default_model"])
    url = None
    if provider_id == "custom":
        model = str(cfg.data.get("custom_model") or model)
        url = str(cfg.data.get("custom_url") or "")
    if spec.get("web"):
        return WebChatProvider(provider_id)
    account = cfg.account_token(provider_id) if provider_id == "deepseek" else ""
    return Provider(
        provider_id,
        model,
        "" if account else cfg.key_for(provider_id),
        url=url,
        account_token=account,
    )


def _announce_session_allow(everything: bool) -> None:
    if everything:
        print(green("Okay - allowing all file changes and commands for the rest of this session."))
    else:
        print(green("Okay - allowing file changes for the rest of this session. Commands still ask."))
    print(dim("Destructive commands and paths outside the workspace still ask. Type /permissions ask to turn this off."))


def ask(action: Action) -> Decision:
    print()
    print(yellow(action.title))
    if action.outside:
        print(yellow("This path is outside the workspace. It asks every time."))
    if action.dangerous:
        print(red("This can destroy data on the PC."))
    if action.preview.strip():
        print(action.preview)
    try:
        if action.dangerous:
            print(red("Type YES to allow it, or n to refuse."))
            answer = input(yellow("YES or n> ")).strip()
            return Decision.ALLOW if answer == "YES" else Decision.DENY
        options = "[y]es   [n]o"
        if not action.outside:
            options += "   [a] allow everything this session"
        if not action.outside and action.kind in {"write", "delete"}:
            options += "   [f] file changes only"
        print(dim(options))
        answer = input(yellow("> ")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return Decision.DENY
    if answer in {"y", "yes"}:
        return Decision.ALLOW
    if answer in {"a", "all", "always"} and not action.outside:
        _announce_session_allow(everything=True)
        return Decision.ALLOW_ALL
    if answer in {"f", "files"} and not action.outside and action.kind in {"write", "delete"}:
        _announce_session_allow(everything=False)
        return Decision.ALLOW_WRITES
    return Decision.DENY


def _ensure_login(cfg: Config, requested: str | None) -> bool:
    if _ready(cfg):
        if cfg.provider == "ollama":
            try:
                list_ollama_models()
            except ProviderError as exc:
                print(yellow(str(exc)))
                return login(cfg, None)
        return True
    print(bold("PC Console"))
    print(
        "This app sends your request to DeepSeek or Gemini, reads the actions they propose, "
        "and applies those actions on this PC after you approve them."
    )
    print(
        "Choose DeepSeek chat or Gemini chat. A browser window opens only while you sign in. "
        "After that it closes, and messages run in the background. No API key."
    )
    print()
    return login(cfg, requested)


def _ready(cfg: Config) -> bool:
    provider_id = cfg.provider if cfg.provider in PROVIDERS else "deepseek"
    return _provider_ready(cfg, provider_id)


def _provider_ready(cfg: Config, provider_id: str) -> bool:
    spec = PROVIDERS[provider_id]
    if spec.get("web"):
        return cfg.web_signed_in(provider_id)
    if provider_id == "deepseek" and cfg.account_token("deepseek"):
        return True
    if provider_id == "custom" and not cfg.data.get("custom_url"):
        return False
    if spec["needs_key"]:
        return bool(cfg.key_for(provider_id))
    return True


def _choose_provider(cfg: Config, default: str | None = "1") -> str | None:
    print("Which AI should give the instructions?")
    rows = (
        ("1", "deepseek-chat", "DeepSeek", "chat.deepseek.com"),
        ("2", "gemini-chat", "Gemini", "gemini.google.com"),
        ("3", "ollama", "Ollama", "model on this PC"),
        ("4", "deepseek", "DeepSeek API", "platform sign-in"),
        ("5", "gemini", "Gemini API", "Google key"),
        ("6", "custom", "Custom", "another server"),
    )
    for number, provider_id, label, detail in rows:
        state = "signed in" if _provider_ready(cfg, provider_id) else detail
        print(f"  {number}  {label:<10} {state}")
    prompt = "Choice: " if default is None else f"Choice [{default}]: "
    try:
        choice = input(prompt).strip() or (default or "")
    except EOFError:
        print()
        return None
    if choice in PROVIDERS:
        return choice
    return {
        "1": "deepseek-chat",
        "2": "gemini-chat",
        "3": "ollama",
        "4": "deepseek",
        "5": "gemini",
        "6": "custom",
    }.get(choice)


def _sign_out(cfg: Config, agent: Agent) -> None:
    label = agent.provider.label
    provider_id = agent.provider.id
    cfg.clear_key(provider_id)
    cfg.clear_account(provider_id)
    cfg.save()
    agent.provider.api_key = ""
    agent.provider.account_token = ""
    close_session(provider_id)
    print(green(f"Signed out of {label} on this PC."))


def _switch(cfg: Config, agent: Agent, provider_id: str | None = None) -> None:
    previous = cfg.provider
    chosen = provider_id or _choose_provider(cfg, default=None)
    if not chosen:
        if _ready(cfg):
            print(f"Still using {agent.provider.label}.")
        return
    cfg.provider = chosen
    cfg.save()
    if not _ready(cfg) and not login(cfg, chosen):
        cfg.provider = previous
        cfg.save()
        if _provider_ready(cfg, previous):
            print(yellow(f"Still signed in to {PROVIDERS[previous]['label']}."))
        else:
            print(yellow("Still signed out."))
        return
    _use_provider(cfg, agent)


def _use_provider(cfg: Config, agent: Agent) -> None:
    agent.provider = open_provider(cfg)
    agent.reset()
    agent.ctx.allow_writes = False
    agent.ctx.allow_shell = False
    _banner(cfg, agent.provider, agent.ctx.workspace)


def _login_web(cfg: Config, provider_id: str) -> bool:
    spec = PROVIDERS[provider_id]
    print("Your password stays on the website. This console only reads the chat.")
    try:
        chat = session(provider_id)
        chat.open()
    except ProviderError as exc:
        print(red(str(exc)))
        return False
    print(f"Sign in at {spec['login_url']} in the browser window.")
    print("When the chat box is ready, press Enter. The window then closes.")
    try:
        input()
    except EOFError:
        print()
        return False
    if not chat.has_composer():
        print(red("The message box is not ready. Finish signing in, then run /login again."))
        return False
    print("Closing the browser window. Later messages run in the background.")
    if not chat.background():
        chat.close()
        print(red("Sign-in did not stay available once the window closed. Run /login again."))
        return False
    cfg.provider = provider_id
    cfg.set_web_signed_in(provider_id, True)
    cfg.save()
    print(green(f"Signed in at {spec['login_url']}"))
    return True


def _login_deepseek(cfg: Config) -> bool:
    print("Your password stays on the DeepSeek site. This app only keeps the sign-in.")
    try:
        token, device_id = sign_in(cfg.device_id_for("deepseek"))
    except LoginError as exc:
        print(red(str(exc)))
        return False
    except KeyboardInterrupt:
        print()
        print(yellow("Sign-in cancelled."))
        return False
    model = cfg.model_for("deepseek", PROVIDERS["deepseek"]["default_model"])
    trial = Provider("deepseek", model, "", account_token=token)
    print(dim("Checking the DeepSeek sign-in..."))
    try:
        trial.complete([{"role": "user", "content": "Reply with the single word OK"}])
    except ProviderError as exc:
        print(red(str(exc)))
        print("The sign-in was not saved.")
        return False
    cfg.provider = "deepseek"
    cfg.set_account("deepseek", token, device_id)
    cfg.set_model("deepseek", model)
    cfg.save()
    print(green("Signed in with your DeepSeek account."))
    print(dim(str(cfg.path)))
    return True


def _login_ollama(cfg: Config) -> bool:
    try:
        names = list_ollama_models()
    except ProviderError as exc:
        print(red(str(exc)))
        return False
    if not names:
        print("Ollama is running and has no models yet.")
        print("In another terminal run: ollama pull llama3.2")
        return False
    print("Models on this PC:")
    for name in names:
        print(f"  {name}")
    default = next((name for name in names if name.startswith("llama3.2")), names[0])
    try:
        chosen = input(f"Model [{default}]: ").strip() or default
    except EOFError:
        print()
        return False
    if chosen not in names:
        print(yellow(f"{chosen} is not in the local list. Pull it in Ollama before chatting."))
    cfg.provider = "ollama"
    cfg.set_model("ollama", chosen)
    cfg.save()
    print(green("Ollama is selected. No key is stored."))
    return True


def _prompt_custom(cfg: Config) -> bool:
    try:
        url = input("Full chat completions URL: ").strip()
        model = input("Model name: ").strip()
    except EOFError:
        print()
        return False
    if not url or not model:
        print(red("A URL and a model name are both required."))
        return False
    try:
        check_url(url)
    except ProviderError as exc:
        print(red(str(exc)))
        return False
    cfg.data["custom_url"] = url
    cfg.data["custom_model"] = model
    return True


def _banner(cfg: Config, provider: Provider, workspace: Path) -> None:
    saved = _login_label(cfg)
    print()
    print(f"{bold('PC Console')} {dim('v' + __version__)}")
    print("Type a task. The model proposes actions, and this app asks before it changes anything.")
    print(f"Provider   {provider.label} · {provider.model}")
    print(f"Workspace  {workspace}")
    print(f"Login      {saved}")
    print(dim("/switch changes the AI. /logout signs out. /help lists commands."))
    print()


def _command(line: str, cfg: Config, agent: Agent) -> bool:
    """Return True when the session should end."""
    parts = line.split(maxsplit=1)
    name = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if name in {"/exit", "/quit"}:
        return True
    if name == "/help":
        _help()
        return False
    if name == "/status":
        _status(cfg, agent)
        return False
    if name == "/clear":
        agent.reset()
        print(green("Conversation cleared."))
        return False
    if name == "/permissions":
        choice = rest.lower()
        if choice == "ask":
            agent.ctx.allow_writes = False
            agent.ctx.allow_shell = False
            print(green("File changes and commands ask again."))
        elif choice in {"all", "allow", "always"}:
            agent.ctx.allow_writes = True
            agent.ctx.allow_shell = True
            print(green("Allowing all file changes and commands for this session."))
            print(dim("Destructive commands and paths outside the workspace still ask. Type /permissions ask to turn this off."))
        elif choice in {"files", "writes"}:
            agent.ctx.allow_writes = True
            print(green("Allowing file changes for this session. Commands still ask."))
        else:
            _status(cfg, agent)
            print(dim("Type /permissions all to stop asking, or /permissions ask to require approval again."))
        return False
    if name in {"/logout", "/signout"}:
        _sign_out(cfg, agent)
        print("Choose the next AI, or press Enter to stay signed out.")
        _switch(cfg, agent)
        return False
    if name in {"/switch", "/provider", "/login"}:
        provider_id = rest or None
        if provider_id and provider_id not in PROVIDERS:
            print(red("Use deepseek, gemini, ollama, or custom."))
            return False
        if name == "/login" and provider_id:
            if login(cfg, provider_id):
                _use_provider(cfg, agent)
            return False
        _switch(cfg, agent, provider_id)
        return False
    if name == "/model":
        spec = PROVIDERS[agent.provider.id]
        if not rest:
            current = agent.provider.model
            known = spec["models"]
            if known:
                print("Models: " + ", ".join(known))
            print(f"Current: {current}")
            return False
        cfg.set_model(agent.provider.id, rest)
        if agent.provider.id == "custom":
            cfg.data["custom_model"] = rest
        cfg.save()
        agent.provider = open_provider(cfg)
        print(green(f"Model is {agent.provider.model}"))
        return False
    if name == "/workspace":
        if not rest:
            print(agent.ctx.workspace)
            return False
        folder = Path(rest).expanduser().resolve()
        if not folder.is_dir():
            print(red(f"Not a folder: {folder}"))
            return False
        agent.set_workspace(folder)
        agent.ctx.allow_writes = False
        agent.ctx.allow_shell = False
        print(green(f"Workspace is {folder}"))
        print(dim("Approval was reset for the new folder."))
        return False
    print(red(f"Unknown command {name}. Type /help."))
    return False


def _status(cfg: Config, agent: Agent) -> None:
    writes = "allowed for this session" if agent.ctx.allow_writes else "ask each time"
    shell = "allowed for this session" if agent.ctx.allow_shell else "ask each time"
    print(f"Provider   {agent.provider.label} ({agent.provider.id})")
    print(f"Model      {agent.provider.model}")
    print(f"Workspace  {agent.ctx.workspace}")
    print(f"Login      {_login_label(cfg)}")
    print(f"Files      {writes}")
    print(f"Commands   {shell}")


def _help() -> None:
    print(
        """
Commands
  /switch [deepseek-chat|gemini-chat|ollama|deepseek|gemini|custom]
  /logout                                  sign out, then choose another AI
  /login [name]                            sign in again
  /model [name]                            show or change the model
  /workspace [folder]                      folder this session works in
  /permissions [all|ask]                   /permissions all stops asking; /permissions ask turns it back on
  /status
  /clear                                   forget the conversation
  /help
  /exit

When an action needs approval
  y    allow it, just this once
  n    refuse it
  a    allow everything (file changes and commands) for the rest of this session
  f    allow file changes only for the rest of this session
  YES  required for a destructive command

Destructive commands and paths outside the workspace ask every time.
Type /permissions all at any time to stop being asked, or /permissions ask to turn it back on.
""".strip()
    )


def _login_label(cfg: Config) -> str:
    spec = PROVIDERS.get(cfg.provider) or {}
    if spec.get("web") and cfg.web_signed_in(cfg.provider):
        return spec.get("login_url") or "website"
    if cfg.provider == "deepseek" and cfg.account_token("deepseek"):
        return "DeepSeek account"
    if _ready(cfg):
        return "saved on this PC"
    return "missing"


def _clean_key(value: str) -> str:
    text = value.strip().strip('"').strip("'")
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    return text


def _self_test() -> int:
    import unittest

    root = Path(__file__).resolve().parent.parent
    suite = unittest.defaultTestLoader.discover(str(root / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
