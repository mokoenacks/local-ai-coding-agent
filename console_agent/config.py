"""Login data stays in the user profile, outside this project and outside OneDrive."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def config_dir() -> Path:
    return Path.home() / ".pc-console"


def config_path() -> Path:
    return config_dir() / "config.json"


DEFAULTS = {
    "provider": "deepseek",
    "models": {},
    "keys": {},
    "custom_url": "",
    "custom_model": "",
    "accounts": {},
}


class Config:
    def __init__(self, path: Path | None = None):
        self.path = path or config_path()
        self.data = json.loads(json.dumps(DEFAULTS))

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        cfg = cls(path)
        if cfg.path.exists():
            loaded = json.loads(cfg.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key in DEFAULTS:
                    if key in loaded:
                        cfg.data[key] = loaded[key]
        return cfg

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        temporary.replace(self.path)
        _lock_down(self.path)

    @property
    def provider(self) -> str:
        value = self.data.get("provider") or "deepseek"
        return str(value)

    @provider.setter
    def provider(self, value: str) -> None:
        self.data["provider"] = value

    def key_for(self, provider: str) -> str:
        keys = self.data.get("keys") or {}
        if not isinstance(keys, dict):
            return ""
        return str(keys.get(provider) or "")

    def set_key(self, provider: str, key: str) -> None:
        keys = self.data.setdefault("keys", {})
        if not isinstance(keys, dict):
            keys = {}
            self.data["keys"] = keys
        keys[provider] = key

    def clear_key(self, provider: str) -> None:
        keys = self.data.get("keys") or {}
        if isinstance(keys, dict):
            keys.pop(provider, None)

    def account_token(self, provider: str) -> str:
        record = self._account(provider)
        return str(record.get("token") or "")

    def device_id_for(self, provider: str) -> str:
        record = self._account(provider)
        return str(record.get("device_id") or "")

    def set_account(self, provider: str, token: str, device_id: str) -> None:
        accounts = self.data.setdefault("accounts", {})
        if not isinstance(accounts, dict):
            accounts = {}
            self.data["accounts"] = accounts
        accounts[provider] = {"token": token, "device_id": device_id}

    def web_signed_in(self, provider: str) -> bool:
        return bool(self._account(provider).get("signed_in"))

    def set_web_signed_in(self, provider: str, signed_in: bool) -> None:
        accounts = self.data.setdefault("accounts", {})
        if not isinstance(accounts, dict):
            accounts = {}
            self.data["accounts"] = accounts
        record = accounts.get(provider)
        if not isinstance(record, dict):
            record = {}
        record["signed_in"] = bool(signed_in)
        accounts[provider] = record

    def clear_account(self, provider: str) -> None:
        accounts = self.data.get("accounts") or {}
        if isinstance(accounts, dict):
            accounts.pop(provider, None)

    def _account(self, provider: str) -> dict:
        accounts = self.data.get("accounts") or {}
        if not isinstance(accounts, dict):
            return {}
        record = accounts.get(provider) or {}
        return record if isinstance(record, dict) else {}

    def model_for(self, provider: str, default: str) -> str:
        models = self.data.get("models") or {}
        if isinstance(models, dict) and models.get(provider):
            return str(models[provider])
        return default

    def set_model(self, provider: str, model: str) -> None:
        models = self.data.setdefault("models", {})
        if not isinstance(models, dict):
            models = {}
            self.data["models"] = models
        models[provider] = model


def _lock_down(path: Path) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if domain and user:
        identity = f"{domain}\\{user}:(R,W)"
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", identity],
            capture_output=True,
            text=True,
        )
    try:
        import ctypes

        ctypes.windll.kernel32.SetFileAttributesW(str(path), 2)
    except Exception:
        pass
