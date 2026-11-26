"""Environment-backed settings with no external runtime dependency."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

_PROVIDER_DEFAULTS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model_name": "deepseek-chat",
    },
}


def _read_dotenv(path: str | Path) -> dict[str, str]:
    """Read the small KEY=VALUE subset needed by local development."""

    source = Path(path)
    if not source.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in source.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


@dataclass(frozen=True)
class Settings:
    model_provider: str = "openai_compatible"
    model_base_url: str = ""
    model_api_key: str = ""
    model_name: str = ""
    trace_enabled: bool = True
    model_timeout_seconds: float = 60.0

    @classmethod
    def from_env(cls, dotenv_path: str | Path | None = None) -> Settings:
        dotenv = _read_dotenv(dotenv_path or (Path.cwd() / ".env"))

        def get(name: str, default: str = "") -> str:
            return os.environ[name] if name in os.environ else dotenv.get(name, default)

        provider = get("MODEL_PROVIDER", "openai_compatible").strip().lower()
        defaults = _PROVIDER_DEFAULTS.get(provider, {})
        raw_trace = get("TRACE_ENABLED", "true").strip().lower()
        raw_timeout = get("MODEL_TIMEOUT_SECONDS", "60").strip()
        try:
            timeout = float(raw_timeout)
        except ValueError as exc:
            raise ValueError("MODEL_TIMEOUT_SECONDS must be a positive number") from exc
        if timeout <= 0:
            raise ValueError("MODEL_TIMEOUT_SECONDS must be a positive number")
        return cls(
            model_provider=provider,
            model_base_url=get("MODEL_BASE_URL").strip()
            or str(defaults.get("base_url", "")),
            model_api_key=get("MODEL_API_KEY").strip(),
            model_name=get("MODEL_NAME").strip()
            or str(defaults.get("model_name", "")),
            model_timeout_seconds=timeout,
            trace_enabled=raw_trace not in {"0", "false", "no", "off"},
        )


@dataclass(frozen=True)
class ModelProfile:
    """A selectable model endpoint. API keys are referenced by env var name only."""

    name: str
    provider: str = "openai_compatible"
    base_url: str = ""
    model_name: str = ""
    api_key_env: str = ""
    timeout_seconds: float = 60.0

    def public(self) -> dict[str, str]:
        """Fields safe to show to API clients (never the key)."""

        return {"name": self.name, "provider": self.provider, "model": self.model_name}


DEFAULT_PROFILE_NAME = "default"


def load_model_profiles(
    settings: Settings | None = None,
    *,
    raw: str | None = None,
    path: str | Path | None = None,
) -> dict[str, ModelProfile]:
    """Build the profile table: the env-configured default plus optional extras.

    Extra profiles come from ``MODEL_PROFILES`` (JSON text) or the file named by
    ``MODEL_PROFILES_FILE``: a list of objects with ``name``, ``provider``,
    ``base_url``, ``model``, ``api_key_env`` and optional ``timeout_seconds``.
    """

    settings = settings or Settings.from_env()
    profiles: dict[str, ModelProfile] = {}
    if settings.model_base_url and settings.model_name:
        profiles[DEFAULT_PROFILE_NAME] = ModelProfile(
            name=DEFAULT_PROFILE_NAME,
            provider=settings.model_provider,
            base_url=settings.model_base_url,
            model_name=settings.model_name,
            api_key_env="MODEL_API_KEY",
            timeout_seconds=settings.model_timeout_seconds,
        )
    text = raw if raw is not None else os.environ.get("MODEL_PROFILES", "")
    file_path = path if path is not None else os.environ.get("MODEL_PROFILES_FILE", "")
    if not text.strip() and str(file_path).strip():
        text = Path(file_path).read_text(encoding="utf-8")
    if text.strip():
        try:
            items = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"model profiles are not valid JSON: {exc.msg}") from exc
        if isinstance(items, dict):
            items = items.get("profiles", [])
        if not isinstance(items, list):
            raise ValueError("model profiles must be a JSON list")
        for item in items:
            if not isinstance(item, dict) or not str(item.get("name", "")).strip():
                raise ValueError("every model profile needs a name")
            name = str(item["name"]).strip()
            provider = str(item.get("provider", "openai_compatible")).strip().lower()
            defaults = _PROVIDER_DEFAULTS.get(provider, {})
            base_url = str(item.get("base_url") or defaults.get("base_url", "")).strip()
            model_name = str(item.get("model") or defaults.get("model_name", "")).strip()
            if not base_url or not model_name:
                raise ValueError(f"model profile {name} needs base_url and model")
            timeout = float(item.get("timeout_seconds", settings.model_timeout_seconds))
            if timeout <= 0:
                raise ValueError(f"model profile {name} has a non-positive timeout")
            profiles[name] = ModelProfile(
                name=name,
                provider=provider,
                base_url=base_url,
                model_name=model_name,
                api_key_env=str(item.get("api_key_env", "")).strip(),
                timeout_seconds=timeout,
            )
    return profiles


def profile_api_key(profile: ModelProfile, dotenv_path: str | Path | None = None) -> str:
    """Resolve a profile's key from the environment, then the local .env file."""

    if not profile.api_key_env:
        return ""
    if profile.api_key_env in os.environ:
        return os.environ[profile.api_key_env].strip()
    dotenv = _read_dotenv(dotenv_path or (Path.cwd() / ".env"))
    return dotenv.get(profile.api_key_env, "").strip()
