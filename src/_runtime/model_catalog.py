"""User-owned OpenAI-compatible endpoint and model declarations."""

import json
import math
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit


API_KEYS = {
    "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY", "groq": "GROQ_API_KEY", "ollama": "OLLAMA_API_KEY",
}

CHAT_ENDPOINTS = {
    "openai": ("https://api.openai.com/v1", "gpt-4o"),
    "groq": ("https://api.groq.com/openai/v1", "mixtral-8x7b-32768"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "ollama": ("http://localhost:11434/v1", "qwen2.5:7b"),
}


def chat_base_url(provider):
    base = os.getenv(provider.upper() + "_BASE_URL", CHAT_ENDPOINTS[provider][0])
    return base + "/v1" if provider == "ollama" and base.endswith(":11434") else base


@lru_cache(maxsize=1)
def builtin_models():
    """Chat entries for the native providers from Pi 1.0.2's pinned catalog (see FD-161)."""
    path = Path(__file__).with_name("pi_chat_models.json")
    catalog = json.loads(path.read_text(encoding="utf-8"))
    return {provider: {m["id"]: m for m in rows} for provider, rows in catalog.items()}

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


def rpc_model(provider, model):
    """Public model description. Credential lookup belongs to the transport."""
    info = {"provider": provider, "id": model, "name": model}
    if provider in API_KEYS:
        spec = builtin_models().get(provider, {}).get(model)
        if spec:
            info.update(type="chat", **spec)
        if provider in CHAT_ENDPOINTS:
            base = chat_base_url(provider)
            parsed = urlsplit(base)
            if parsed.hostname and not (parsed.username or parsed.password or parsed.query or parsed.fragment):
                info["baseUrl"] = base
            info["api"] = "openai-completions"
        elif provider == "gemini":
            info.update(api="google-generative-ai", baseUrl="https://generativelanguage.googleapis.com/v1beta")
        elif provider == "anthropic":
            info.update(api="anthropic-messages", baseUrl="https://api.anthropic.com")
        return info
    configured = configured_providers()
    if provider not in configured:
        return info
    base, _, model_ids, _ = endpoint(provider, configured)
    if model not in model_ids:
        info.update(api="openai-completions", baseUrl=base)
        return info
    definition = next((m for m in configured[provider].get("models", []) if isinstance(m, dict) and m["id"] == model), {})
    return _custom_rpc_model(provider, model, definition, base)


def _public_cost(definition):
    keys = ("input", "output", "cacheRead", "cacheWrite")
    def rates(record):
        if isinstance(record, dict) and all(type(record.get(k)) in (int, float) and record[k] >= 0
                and (type(record[k]) is int or math.isfinite(record[k])) for k in keys):
            return {k: record[k] for k in keys}
        raise ValueError("Model cost needs four nonnegative finite rates")
    cost = definition.get("cost", dict.fromkeys(keys, 0))
    result = rates(cost)
    if "tiers" in cost:
        if not isinstance(cost["tiers"], list):
            raise ValueError("Model pricing tiers must be an array")
        result["tiers"] = []
        for tier in cost["tiers"]:
            prices = rates(tier)
            if type(tier.get("inputTokensAbove")) is not int or tier["inputTokensAbove"] < 0:
                raise ValueError("A pricing tier needs a nonnegative input token threshold")
            result["tiers"].append({**prices, "inputTokensAbove": tier["inputTokensAbove"]})
    return result


def _custom_rpc_model(provider, model, definition, base):
    info = {"provider": provider, "id": model, "name": definition.get("name", model), "api": "openai-completions",
            "baseUrl": base, "reasoning": definition.get("reasoning", False), "input": definition.get("input", ["text"]),
            "cost": _public_cost(definition), "contextWindow": definition.get("contextWindow", 128000),
            "maxTokens": definition.get("maxTokens", 16384)}
    if (not isinstance(info["name"], str) or type(info["reasoning"]) is not bool
            or not isinstance(info["input"], list) or not info["input"] or any(v not in ("text", "image") for v in info["input"])
            or any(type(info[k]) is not int or info[k] <= 0 for k in ("contextWindow", "maxTokens"))):
        raise ValueError("Invalid model name, modalities, reasoning flag or token limits")
    if "thinkingLevelMap" in definition:
        levels = definition["thinkingLevelMap"]
        if not isinstance(levels, dict) or any(k not in THINKING_LEVELS or v is not None and not isinstance(v, str) for k, v in levels.items()):
            raise ValueError("Invalid model thinkingLevelMap")
        info["thinkingLevelMap"] = levels
    return info


def rpc_models(active_provider, active_model):
    configured = configured_providers()
    models = []
    for provider, entries in builtin_models().items():
        if os.getenv(API_KEYS[provider], "").strip():
            models.extend(rpc_model(provider, model) for model in entries)
    if active_provider == "ollama" and active_model:
        models.append(rpc_model(active_provider, active_model))
    for provider, spec in configured.items():
        base, key, ids, oauth = endpoint(provider, configured)
        available = bool(key and os.getenv(key, "").strip())
        if not available and oauth:
            from _runtime.auth.credential_store import credential
            from _runtime.auth.oauth import oauth_config, registration_digest
            try:
                token = credential(provider)
            except (OSError, RuntimeError):
                # An unavailable local keyring cannot authenticate this provider.
                token = None
            available = bool(token and token.get("registration") == registration_digest(oauth_config(provider))
                             and (token.get("refresh_token") or token.get("access_token") and token.get("expires_at", 0) > time.time() + 60))
        if available:
            if not ids and provider == active_provider and active_model:
                models.append({"provider": provider, "id": active_model, "name": active_model,
                               "api": "openai-completions", "baseUrl": base})
            entries = {m["id"]: m for m in reversed(spec.get("models", [])) if isinstance(m, dict)}
            models.extend(_custom_rpc_model(provider, model, entries.get(model, {}), base) for model in dict.fromkeys(ids))
    return models


def configured_providers():
    from resources import config_dir

    home = config_dir()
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


def endpoint(provider, configured=None):
    record = (configured if configured is not None else configured_providers()).get(provider)
    if record is None:
        return None
    if provider in API_KEYS or provider == "rotation" or not isinstance(record, dict):
        raise ValueError("Custom provider names must be distinct from built-in providers")
    base = record.get("baseUrl", "")
    url = urlsplit(base)
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    key_name = record.get("apiKeyEnv", "")
    if "apiKeyEnv" not in record and "apiKey" in record:
        reference = record["apiKey"]
        match = re.fullmatch(r"\$(?:\{([A-Z][A-Z0-9_]+)\}|([A-Z][A-Z0-9_]+))", reference) if isinstance(reference, str) else None
        if not match:
            raise ValueError("A custom apiKey must reference an environment variable")
        key_name = match[1] or match[2]
    if record.get("api", "openai-completions") != "openai-completions":
        raise ValueError("Custom providers use the openai-completions API")
    oauth = isinstance(record.get("oauth"), dict)
    if (url.scheme not in ({"http", "https"} if loopback else {"https"}) or not url.hostname or url.username
            or url.password or url.query or url.fragment):
        raise ValueError("A custom provider needs a safe base URL")
    if not isinstance(key_name, str) or key_name and not re.fullmatch(r"[A-Z][A-Z0-9_]+", key_name) or not (key_name or oauth):
        raise ValueError("Provide an API key environment name or a registered OAuth public client")
    if oauth and url.scheme != "https":
        raise ValueError("An OAuth model endpoint must use HTTPS")
    entries = record.get("models", [])
    if not isinstance(entries, list):
        raise ValueError("A provider's models must be an array")
    models = [item.get("id") if isinstance(item, dict) else item for item in entries]
    if any(not isinstance(model, str) or not model.strip() for model in models):
        raise ValueError("Each configured model needs a nonempty ID")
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
