"""Load config/settings.yaml. The API key itself is never stored in that file."""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.yaml"


class SettingsError(ValueError):
    """Raised when settings.yaml is missing or incomplete."""


def load_settings(path: Path | None = None) -> dict:
    settings_path = Path(path) if path else DEFAULT_SETTINGS_PATH
    if not settings_path.is_file():
        raise SettingsError(f"Settings file not found: {settings_path}")

    with settings_path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}

    if not isinstance(data, dict):
        raise SettingsError(f"Settings file must contain a mapping: {settings_path}")

    # UI model and cost picks live in user_overrides.json. Apply them for the
    # project settings file even when a caller passes that path explicitly.
    if path is None or settings_path.resolve() == DEFAULT_SETTINGS_PATH.resolve():
        data = _apply_overrides(data)

    openrouter = data.get("openrouter") or {}
    if not openrouter.get("api_key_env"):
        raise SettingsError("settings.yaml must set openrouter.api_key_env")
    if not openrouter.get("base_url"):
        raise SettingsError("settings.yaml must set openrouter.base_url")

    models = data.get("models") or {}
    if not models.get("llm"):
        raise SettingsError("settings.yaml must set models.llm")
    if not models.get("image"):
        raise SettingsError("settings.yaml must set models.image")
    if not models.get("video"):
        raise SettingsError("settings.yaml must set models.video")

    return data


OVERRIDES_PATH = PROJECT_ROOT / "config" / "user_overrides.json"


def _apply_overrides(data: dict) -> dict:
    """Merge model picks made in the UI (config/user_overrides.json) over settings.yaml."""
    if not OVERRIDES_PATH.is_file():
        return data
    try:
        overrides = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    except ValueError:
        return data
    for section in ("models", "cost", "video"):
        values = overrides.get(section)
        if isinstance(values, dict):
            data.setdefault(section, {}).update(values)
    return data


def api_key_env_name(settings: dict) -> str:
    return str(settings["openrouter"]["api_key_env"])


def read_api_key(settings: dict) -> str | None:
    value = os.environ.get(api_key_env_name(settings), "").strip()
    return value or None
