"""Client settings: HA URL in a config file, token in the OS keyring when possible."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SERVICE = "mrl-client"


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "mrl-client"


def _path() -> Path:
    return config_dir() / "config.json"


def load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def save(url: str, token: str) -> str:
    """Store url and token. Returns where the token went."""
    data = {k: v for k, v in load().items() if k != "token"}
    data["url"] = url
    try:
        import keyring

        keyring.set_password(SERVICE, url, token)
        where = "the system keyring"
    except Exception:
        data["token"] = token
        where = f"{_path()} (readable only by you)"
    _write(data)
    return where


def get_url() -> str | None:
    return os.environ.get("HA_URL") or load().get("url")


def get_token(url: str) -> str | None:
    if token := os.environ.get("HA_TOKEN"):
        return token
    try:
        import keyring

        if token := keyring.get_password(SERVICE, url):
            return token
    except Exception:
        pass
    return load().get("token")
