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

THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# Reasoning levels from Pi's pinned model catalog. The OpenAI adapter maps off to "none".
OPENAI_LEVELS = {
    "minimal low medium high": ("gpt-5", "gpt-5-mini", "gpt-5-nano"),
    "high": ("gpt-5-pro",),
    "off low medium high": ("gpt-5.1",),
    "off low medium high xhigh": ("gpt-5.2", "gpt-5.3-codex", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.5"),
    "medium xhigh": ("gpt-5.2-chat-latest",),
    "medium high xhigh": ("gpt-5.2-pro", "gpt-5.4-pro", "gpt-5.5-pro"),
    "low medium high xhigh": ("gpt-5.3-codex-spark",),
    "off low medium high xhigh max": ("gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-luna", "gpt-6-sol",
                                      "gpt-daybreak-blue-latest", "gpt-daybreak-red-latest"),
    "low medium high xhigh max": ("gpt-6-astra", "gpt-6.1-sol"),
    "low medium high": ("o1", "o1-pro", "o3", "o3-mini", "o3-pro", "o4-mini"),
}


def model_declaration(provider, model):
    record = configured_providers().get(provider, {}) if provider not in API_KEYS else {}
    return next((item for item in record.get("models", []) if isinstance(item, dict) and item.get("id") == model), {})


def thinking_efforts(provider, model):
    """Levels the active chat adapter can put on the wire."""
    if provider == "openai":
        for levels, ids in OPENAI_LEVELS.items():
            if model in ids:
                return {k: "none" if k == "off" else k for k in levels.split()}
    spec = model_declaration(provider, model)
    if spec.get("reasoning") is True:
        mapping = spec.get("thinkingLevelMap", {})
        if not isinstance(mapping, dict):
            raise ValueError("thinkingLevelMap must be an object")
        result = {}
        for level in THINKING_LEVELS:
            default = None if level in ("xhigh", "max") else "none" if level == "off" else level
            value = mapping.get(level, default)
            if isinstance(value, str):
                result[level] = value
        if result:
            return result
    return {"off": None}


def effective_thinking(efforts, level):
    index = THINKING_LEVELS.index(level) if level in THINKING_LEVELS else THINKING_LEVELS.index("medium")
    return next(k for k in (*THINKING_LEVELS[index:], *reversed(THINKING_LEVELS[:index])) if k in efforts)


def rpc_models(rotator, selected):
    rows = list_models(rotator)
    configured = configured_providers()
    models = []
    for row in rows:
        source = row["provider"]
        key = API_KEYS.get(source) or configured.get(source, {}).get("apiKeyEnv")
        if source == "ollama" or key and os.getenv(key) or configured.get(source, {}).get("oauth"):
            entry = {"provider": source, "id": row["model"]}
            if entry not in models:
                models.append(entry)
    return [entry for entry in selected if entry not in models] + models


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
