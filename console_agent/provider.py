"""Official chat APIs. DeepSeek and Gemini both speak the OpenAI tool-call format."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class ProviderError(Exception):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str | dict


@dataclass
class ModelTurn:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_message: dict = field(default_factory=dict)
    finish_reason: str | None = None


PROVIDERS = {
    "deepseek": {
        "label": "DeepSeek",
        "url": "https://api.deepseek.com/chat/completions",
        "default_model": "deepseek-flash",
        "models": ["deepseek-flash", "deepseek-v4-pro"],
        "login_url": "",
        "needs_key": True,
        "extra": {"thinking": {"type": "disabled"}},
        "blurb": "A browser window opens. Sign in with your DeepSeek account and approve this PC.",
    },
    "gemini": {
        "label": "Gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "default_model": "gemini-flash-latest",
        "models": ["gemini-flash-latest", "gemini-3.5-flash"],
        "login_url": "https://aistudio.google.com/apikey",
        "needs_key": True,
        "extra": {},
        "blurb": "Sign in with Google at AI Studio, create a free key, and paste it once.",
    },
    "ollama": {
        "label": "Ollama",
        "url": "http://127.0.0.1:11434/v1/chat/completions",
        "default_model": "llama3.2",
        "models": [],
        "login_url": "https://ollama.com/download",
        "needs_key": False,
        "extra": {},
        "blurb": "A model running on this PC. No key. Ollama must already be running.",
    },
    "deepseek-chat": {
        "label": "DeepSeek chat",
        "url": "https://chat.deepseek.com/",
        "default_model": "website",
        "models": [],
        "login_url": "https://chat.deepseek.com/",
        "needs_key": False,
        "web": True,
        "extra": {},
        "blurb": "Sign in at chat.deepseek.com in the browser. No API key.",
    },
    "gemini-chat": {
        "label": "Gemini chat",
        "url": "https://gemini.google.com/app",
        "default_model": "website",
        "models": [],
        "login_url": "https://gemini.google.com/",
        "needs_key": False,
        "web": True,
        "extra": {},
        "blurb": "Sign in at gemini.google.com in the browser. No API key.",
    },
    "custom": {
        "label": "Custom",
        "url": "",
        "default_model": "",
        "models": [],
        "login_url": "",
        "needs_key": True,
        "extra": {},
        "blurb": "Any OpenAI-compatible chat endpoint you already use.",
    },
}


def provider_ids() -> list[str]:
    return list(PROVIDERS)


class Provider:
    def __init__(
        self,
        provider_id: str,
        model: str,
        api_key: str,
        url: str | None = None,
        account_token: str = "",
    ):
        spec = PROVIDERS[provider_id]
        self.id = provider_id
        self.label = spec["label"]
        self.model = model
        self.api_key = api_key
        self.account_token = account_token
        self.url = url or spec["url"]
        if account_token and provider_id == "deepseek":
            self.url = "https://api.deepseek.com/anthropic/v1/messages"
        self.extra = dict(spec["extra"])

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> ModelTurn:
        if self.account_token:
            return self._complete_account(messages, tools)
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        payload.update(self.extra)
        try:
            return self._post(payload)
        except ProviderError as exc:
            if "temperature" in str(exc).lower():
                payload.pop("temperature", None)
                return self._post(payload)
            raise

    def _post(self, payload: dict) -> ModelTurn:
        if not self.url:
            raise ProviderError("This provider has no server address yet. Run /login custom.")
        check_url(self.url)
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "pc-console/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            message = _error_message(detail)
            hint = ""
            if exc.code in (401, 403):
                hint = " Run /login to sign in again."
            raise ProviderError(f"{self.label} returned HTTP {exc.code}: {message[:700]}{hint}") from None
        except urllib.error.URLError as exc:
            raise ProviderError(f"Could not reach {self.label}: {exc.reason}") from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError(f"{self.label} sent a response that was not JSON.") from None
        if isinstance(data, dict) and data.get("error") and "choices" not in data:
            message = data["error"]
            if isinstance(message, dict):
                message = message.get("message") or message
            raise ProviderError(f"{self.label}: {message}")
        return _parse_turn(data)

    def _complete_account(self, messages: list[dict], tools: list[dict] | None) -> ModelTurn:
        system, converted, anth_tools = openai_messages_to_anthropic(messages, tools)
        payload: dict = {
            "model": self.model,
            "max_tokens": 8192,
            "temperature": 0.2,
            "messages": converted,
        }
        if system:
            payload["system"] = system
        if anth_tools:
            payload["tools"] = anth_tools
        try:
            return self._post_account(payload)
        except ProviderError as exc:
            if "temperature" in str(exc).lower():
                payload.pop("temperature", None)
                return self._post_account(payload)
            raise

    def _post_account(self, payload: dict) -> ModelTurn:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "anthropic-version": "2023-06-01",
            "x-dsh-auth-token": self.account_token,
            "User-Agent": "pc-console/1.0",
        }
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = _error_message(exc.read().decode("utf-8", "replace"))
            hint = " Run /login to sign in again." if exc.code in (401, 403) else ""
            raise ProviderError(f"{self.label} returned HTTP {exc.code}: {detail[:700]}{hint}") from None
        except urllib.error.URLError as exc:
            raise ProviderError(f"Could not reach {self.label}: {exc.reason}") from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError(f"{self.label} sent a response that was not JSON.") from None
        if isinstance(data, dict) and data.get("type") == "error":
            error = data.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            raise ProviderError(f"{self.label}: {message}")
        return parse_anthropic_message(data)


def openai_messages_to_anthropic(
    messages: list[dict], tools: list[dict] | None
) -> tuple[str, list[dict], list[dict]]:
    system_parts: list[str] = []
    converted: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            text = _text(message.get("content")).strip()
            if text:
                system_parts.append(text)
            continue
        if role == "user":
            converted.append({"role": "user", "content": _text(message.get("content"))})
            continue
        if role == "assistant":
            blocks: list[dict] = []
            text = _text(message.get("content")).strip()
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "input": _object_arguments(function.get("arguments")),
                    }
                )
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": str(message.get("content") or ""),
            }
            if (
                converted
                and converted[-1]["role"] == "user"
                and isinstance(converted[-1]["content"], list)
            ):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
    anth_tools = []
    for tool in tools or []:
        function = tool.get("function") or {}
        anth_tools.append(
            {
                "name": function.get("name"),
                "description": function.get("description") or "",
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return "\n\n".join(system_parts), converted, anth_tools


def parse_anthropic_message(data: dict) -> ModelTurn:
    texts: list[str] = []
    calls: list[ToolCall] = []
    openai_calls: list[dict] = []
    for index, block in enumerate(data.get("content") or []):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            name = str(block.get("name") or "")
            tool_id = str(block.get("id") or f"call_{index}")
            raw_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            argument_text = json.dumps(raw_input, ensure_ascii=False)
            calls.append(ToolCall(id=tool_id, name=name, arguments=argument_text))
            openai_calls.append(
                {
                    "id": tool_id,
                    "type": "function",
                    "function": {"name": name, "arguments": argument_text},
                }
            )
    content = "".join(texts).strip()
    raw: dict = {"role": "assistant", "content": content or None}
    if openai_calls:
        raw["tool_calls"] = openai_calls
    reason = data.get("stop_reason")
    finish = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length"}.get(reason, reason)
    return ModelTurn(content=content, tool_calls=calls, raw_message=raw, finish_reason=finish)


def _object_arguments(arguments) -> dict:
    if isinstance(arguments, dict):
        return arguments
    text = str(arguments or "").strip() or "{}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def list_ollama_models() -> list[str]:
    request = urllib.request.Request("http://127.0.0.1:11434/api/tags", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.URLError as exc:
        raise ProviderError(
            "Ollama is not running on this PC. Start Ollama, or choose DeepSeek or Gemini."
        ) from exc
    names = []
    for item in data.get("models") or []:
        name = item.get("name") or item.get("model")
        if name:
            names.append(str(name))
    return names


def _parse_turn(data: dict) -> ModelTurn:
    choices = data.get("choices") or []
    if not choices:
        raise ProviderError("The model returned no choices.")
    choice = choices[0]
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        raise ProviderError("The model returned an unexpected message.")
    content = _text(message.get("content"))
    calls: list[ToolCall] = []
    for index, call in enumerate(message.get("tool_calls") or []):
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        name = ""
        arguments: str | dict = "{}"
        if isinstance(function, dict):
            name = str(function.get("name") or "")
            arguments = function.get("arguments") if function.get("arguments") is not None else "{}"
        calls.append(
            ToolCall(
                id=str(call.get("id") or f"call_{index}"),
                name=name,
                arguments=arguments,
            )
        )
    return ModelTurn(
        content=content,
        tool_calls=calls,
        raw_message=message,
        finish_reason=choice.get("finish_reason"),
    )


def _text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content)


def _error_message(body: str) -> str:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body.strip() or "empty error"
    error = parsed.get("error", parsed)
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error)


def check_url(url: str) -> None:
    lowered = url.lower()
    if lowered.startswith("https://"):
        return
    if lowered.startswith("http://127.0.0.1") or lowered.startswith("http://localhost"):
        return
    raise ProviderError("Only https addresses are allowed, plus Ollama on localhost.")
