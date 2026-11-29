"""User-owned OpenAI-compatible endpoint and model declarations."""

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


API_KEYS = {
    "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY", "groq": "GROQ_API_KEY", "ollama": "OLLAMA_API_KEY",
}


def configured_providers():
    home = Path(os.getenv("CORPS_CONFIG_DIR", str(Path.home() / ".config" / "corps"))).expanduser()
    path = home / "models.json"
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("models.json must contain an object")
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("models.json providers must be an object")
    return providers


def endpoint(provider):
    record = configured_providers().get(provider)
    if record is None:
        return None
    if provider in API_KEYS or provider == "rotation" or not isinstance(record, dict):
        raise ValueError("Custom provider names must be distinct from built-in providers")
    base = record.get("baseUrl", "")
    url = urlsplit(base)
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    key_name = record.get("apiKeyEnv", "")
    oauth = isinstance(record.get("oauth"), dict)
    if (url.scheme not in ({"http", "https"} if loopback else {"https"}) or not url.hostname or url.username
            or url.password or url.query or url.fragment):
        raise ValueError("A custom provider needs a safe base URL")
    if not isinstance(key_name, str) or key_name and not re.fullmatch(r"[A-Z][A-Z0-9_]+", key_name) or not (key_name or oauth):
        raise ValueError("Provide an API key environment name or a registered OAuth public client")
    if oauth and url.scheme != "https":
        raise ValueError("An OAuth model endpoint must use HTTPS")
    models = [item if isinstance(item, str) else item["id"] for item in record.get("models", [])]
    return base, key_name, models, oauth


def key_variable(provider):
    if provider in API_KEYS:
        return API_KEYS[provider]
    custom = endpoint(provider)
    if custom and custom[1]:
        return custom[1]
    if custom and custom[3]:
        raise ValueError("Use the corps auth command to manage this provider's OAuth sign-in")
    raise ValueError("Choose a configured provider")


def list_models(rotator):
    models = list(rotator.rotation_list)
    for provider in configured_providers():
        record = endpoint(provider)
        models.extend({"provider": provider, "model": model} for model in record[2])
    return models
