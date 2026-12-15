import os
import json
import random
import requests
import time
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any
from pathlib import Path
from _runtime.model_catalog import CHAT_ENDPOINTS, chat_base_url, endpoint, thinking_efforts
from corps_core import LlmResult, LlmToolCall
from _runtime.clients import anthropic, gemini, openai_compatible
from _runtime.clients.openai_compatible import chat_usage as _usage_dict, read_chat_stream as _read_native_stream
from _runtime.llm_types import LlmErrorKind, LlmInvocationError, ProviderResponse

try:
    from openai import OpenAI
except ImportError:
    # Fallback for environments where openai is not yet installed
    OpenAI = None


@dataclass(frozen=True)
class LlmMessage:
    role: str
    content: str
    tool_calls: tuple[LlmToolCall, ...] = ()
    tool_call_id: Optional[str] = None
    images: tuple[Dict[str, str], ...] = ()
    reasoning: Optional[str] = None
    blocks: tuple[Dict[str, str], ...] = ()

    def content_parts(self):
        if self.blocks:
            return self.blocks
        parts = [{"type": "text", "text": self.content}] if self.content else []
        parts.extend({"type": "image", "mimeType": image["mime"], "data": image["data"]} for image in self.images)
        return parts

    def wire(self) -> Dict[str, Any]:
        message = {"role": self.role, "content": self.content}
        if self.role == "user" and (self.images or self.blocks):
            message["content"] = [part if part["type"] == "text" else
                {"type": "image_url", "image_url": {"url": f"data:{part['mimeType']};base64,{part['data']}"}}
                for part in self.content_parts()]
        if self.tool_calls:
            message["tool_calls"] = [{"id": call.id, "type": "function",
                "function": {"name": call.name, "arguments": call.arguments}} for call in self.tool_calls]
        if self.tool_call_id:
            message["tool_call_id"] = self.tool_call_id
        if self.role == "assistant" and self.reasoning is not None:
            message["reasoning_content"] = self.reasoning
        return message


@dataclass(frozen=True)
class GenerationProfile:
    """Provider-neutral generation settings owned by a caller's task type."""

    name: str = "default"
    temperature: float = 0.0
    max_output_tokens: Optional[int] = None
    structured_output: bool = False
    reasoning: Optional[str] = None
    managed_retries: bool = False


@dataclass(frozen=True)
class FallbackPolicy:
    """A request must opt in before the runtime can rotate providers."""

    allow_rotation: bool = False
    max_retries: int = 0
    retry_delay_seconds: float = 0.5


@dataclass(frozen=True)
class StructuredOutputContract:
    """A provider-neutral JSON-object contract for executable LLM output."""

    name: str
    required_keys: List[str] = field(default_factory=list)
    schema: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class LlmRequest:
    provider: str
    model: str
    messages: List[LlmMessage]
    profile: GenerationProfile = field(default_factory=GenerationProfile)
    fallback: FallbackPolicy = field(default_factory=FallbackPolicy)
    output_contract: Optional[StructuredOutputContract] = None
    native_tools: Optional[tuple[Dict[str, Any], ...]] = None

    @classmethod
    def from_prompt(
        cls,
        provider: str,
        model: str,
        prompt: str,
        system_prompt: str = "",
        profile: Optional[GenerationProfile] = None,
        fallback: Optional[FallbackPolicy] = None,
        output_contract: Optional[StructuredOutputContract] = None,
    ) -> "LlmRequest":
        messages: List[LlmMessage] = []
        if system_prompt.strip():
            messages.append(LlmMessage("system", system_prompt))
        messages.append(LlmMessage("user", prompt))
        return cls(provider, model, messages, profile or GenerationProfile(), fallback or FallbackPolicy(), output_contract)

    @property
    def system_prompt(self) -> str:
        return "\n".join(message.content for message in self.messages if message.role == "system")

    @property
    def user_prompt(self) -> str:
        return "\n".join(message.content for message in self.messages if message.role != "system")



_REQUESTS_SESSION = requests.Session()
_OPENAI_CLIENTS: Dict[tuple[str, str], Any] = {}


def _timeout_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("CORPS_LLM_TIMEOUT_SECONDS", "120")))
    except ValueError:
        return 120.0


def classify_exception(exc: BaseException) -> LlmErrorKind:
    """Classify common provider failures without coupling callers to an SDK."""
    if isinstance(exc, KeyboardInterrupt):
        return LlmErrorKind.CANCELLED
    if isinstance(exc, requests.Timeout) or isinstance(exc, requests.ConnectionError):
        return LlmErrorKind.TRANSIENT

    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if exc.__class__.__name__ in {"APITimeoutError", "APIConnectionError"}:
        return LlmErrorKind.TRANSIENT
    if getattr(exc, "code", None) == "context_length_exceeded" or (
            status_code in {400, 413, 422} and any(reason in str(exc).lower() for reason in (
                "maximum context length", "context window", "too many input tokens", "context_length_exceeded"))):
        return LlmErrorKind.CONTEXT_OVERFLOW
    if status_code in {401}:
        return LlmErrorKind.AUTHENTICATION
    if status_code in {403}:
        return LlmErrorKind.AUTHORIZATION
    if status_code == 429:
        return LlmErrorKind.RATE_LIMIT
    if status_code is not None and 500 <= status_code < 600:
        return LlmErrorKind.TRANSIENT
    if status_code in {400, 404, 422}:
        return LlmErrorKind.INVALID_REQUEST

    message = str(exc).lower()
    if "missing api key" in message or "authentication" in message or "unauthorized" in message:
        return LlmErrorKind.AUTHENTICATION
    if "forbidden" in message or "permission" in message:
        return LlmErrorKind.AUTHORIZATION
    if "rate limit" in message or "too many requests" in message:
        return LlmErrorKind.RATE_LIMIT
    if "model" in message and ("not found" in message or "unavailable" in message):
        return LlmErrorKind.MODEL_UNAVAILABLE
    if "invalid" in message or "bad request" in message:
        return LlmErrorKind.INVALID_REQUEST
    return LlmErrorKind.UNKNOWN

class ModelRotator:
    COOLDOWN_DURATION = 3600  # 1 hour
    COOLDOWN_FILE = Path.home() / ".config" / "corps" / "model_cooldowns.json"

    def __init__(self):
        self.rotation_list = [
            {"provider": "gemini", "model": "gemini-3.5-flash"},
            {"provider": "gemini", "model": "gemini-2.5-flash"},
            {"provider": "groq", "model": "qwen/qwen3-32b"},
            {"provider": "groq", "model": "llama-3.3-70b-versatile"},
            {"provider": "gemini", "model": "gemini-3.1-flash-lite"},
            {"provider": "gemini", "model": "gemma-4-31b-it"},
            {"provider": "groq", "model": "llama-3.1-8b-instant"},
            {"provider": "gemini", "model": "gemma-4-26b-it"},
            {"provider": "gemini", "model": "gemini-2.5-flash-lite"},
        ]
        self.cooldowns = {}
        self._load_cooldowns()

    def _load_cooldowns(self):
        if self.COOLDOWN_FILE.exists():
            try:
                with open(self.COOLDOWN_FILE, "r", encoding="utf-8") as f:
                    self.cooldowns = json.load(f)
            except:
                self.cooldowns = {}
        else:
            self.cooldowns = {}

    def _save_cooldowns(self):
        try:
            self.COOLDOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
            temporary_file = self.COOLDOWN_FILE.with_suffix(".tmp")
            with open(temporary_file, "w", encoding="utf-8") as f:
                json.dump(self.cooldowns, f)
            os.replace(temporary_file, self.COOLDOWN_FILE)
        except:
            pass

    def mark_cooldown(self, provider: str, model: str, error_kind: LlmErrorKind = LlmErrorKind.TRANSIENT):
        key = f"{provider}:{model}"
        self.cooldowns[key] = {"at": time.time(), "errorKind": error_kind.value}
        self._save_cooldowns()

    def get_available_models(self) -> List[Dict[str, str]]:
        now = time.time()
        available = []
        for item in self.rotation_list:
            key = f"{item['provider']}:{item['model']}"
            cooldown = self.cooldowns.get(key, 0)
            last_fail = cooldown.get("at", 0) if isinstance(cooldown, dict) else cooldown
            if now - last_fail > self.COOLDOWN_DURATION:
                available.append(item)
        return available

_rotator = ModelRotator()

def get_rotator():
    return _rotator

def call_anthropic_response(api_key: str, model: str, prompt: str, system_prompt: str = "") -> ProviderResponse:
    return anthropic.text_response(_REQUESTS_SESSION, _timeout_seconds(), api_key, model, prompt, system_prompt)


def call_anthropic(api_key: str, model: str, prompt: str, system_prompt: str = "") -> str:
    return call_anthropic_response(api_key, model, prompt, system_prompt).text

def call_gemini_response(api_key: str, model: str, prompt: str, system_prompt: str = "") -> ProviderResponse:
    return gemini.text_response(_REQUESTS_SESSION, _timeout_seconds(), api_key, model, prompt, system_prompt)


def call_gemini(api_key: str, model: str, prompt: str, system_prompt: str = "") -> str:
    return call_gemini_response(api_key, model, prompt, system_prompt).text


def _compatible_connection(provider, model):
    if provider in CHAT_ENDPOINTS:
        base, fallback_model = chat_base_url(provider), CHAT_ENDPOINTS[provider][1]
        return os.getenv(provider.upper() + "_API_KEY", "ollama" if provider == "ollama" else ""), base, model or fallback_model
    custom = endpoint(provider)
    if custom is None:
        raise ValueError(f"Unknown model provider: {provider}")
    base, key_name, models, oauth = custom
    selected_model = model or (models[0] if models else "")
    if not selected_model or models and selected_model not in models:
        raise ValueError("Select a model declared for the custom provider")
    api_key = os.getenv(key_name, "") if key_name else ""
    if not api_key and oauth:
        from _runtime.auth.oauth import access_token
        api_key = access_token(provider, expected_resource=base)
    return api_key, base, selected_model


def _generate_single_llm(provider: str, model: str, prompt: str, system_prompt: str = "") -> str:
    provider_name = (provider or "openai").strip().lower()
    
    # 1. Handle Anthropic and Gemini natively
    if provider_name == "anthropic":
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key.strip():
            raise ValueError("Missing ANTHROPIC_API_KEY")
        if not model:
            model = "claude-3-sonnet-20240229"
        return call_anthropic(api_key, model, prompt, system_prompt)
    
    if provider_name == "gemini":
        api_key = os.getenv("GEMINI_API_KEY", "")
        if not api_key.strip():
            raise ValueError("Missing GEMINI_API_KEY")
        if not model or model in ["gemini", "gemini-pro"]:
            model = "gemini-1.5-pro"
        return call_gemini(api_key, model, prompt, system_prompt)

    api_key, base_url, model = _compatible_connection(provider_name, model)

    if not api_key.strip():
        raise ValueError(f"Missing API key for provider: {provider_name}")

    if not OpenAI:
        raise ImportError("openai package is not installed")

    client = OpenAI(api_key=api_key, base_url=base_url)
    
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    
    response = openai_compatible.chat_completion(client,
        model=model,
        messages=messages,
        temperature=0,
    )
    
    if not response.choices:
        return ""
    return str(response.choices[0].message.content or "")


def _generate_single_response(
    provider: str,
    model: str,
    prompt: str,
    system_prompt: str = "",
    output_contract: Optional[StructuredOutputContract] = None,
    *,
    native_messages: Optional[List[LlmMessage]] = None,
    native_tools: tuple[Dict[str, Any], ...] = (),
    on_delta=None,
    on_stream_info=None,
    cancelled=None,
    generation=None,
) -> ProviderResponse:
    """Adapter path that retains provider metadata for normalized callers."""
    provider_name = (provider or "openai").strip().lower()
    if provider_name == "anthropic":
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key.strip():
            raise ValueError("Missing ANTHROPIC_API_KEY")
        selected_model = model or "claude-3-sonnet-20240229"
        if native_messages is not None:
            return anthropic.conversation_response(_REQUESTS_SESSION, _timeout_seconds(), api_key, selected_model,
                                                 native_messages, native_tools, on_delta, cancelled)
        return call_anthropic_response(api_key, selected_model, prompt, system_prompt)
    if provider_name == "gemini":
        api_key = os.getenv("GEMINI_API_KEY", "")
        if not api_key.strip():
            raise ValueError("Missing GEMINI_API_KEY")
        selected_model = model if model and model not in ["gemini", "gemini-pro"] else "gemini-1.5-pro"
        if native_messages is not None:
            return gemini.conversation_response(_REQUESTS_SESSION, _timeout_seconds(), api_key, selected_model,
                                               native_messages, native_tools, on_delta, cancelled)
        return call_gemini_response(api_key, selected_model, prompt, system_prompt)

    api_key, base_url, selected_model = _compatible_connection(provider_name, model)

    if not api_key.strip():
        raise ValueError(f"Missing API key for provider: {provider_name}")
    if not OpenAI:
        raise ImportError("openai package is not installed")

    client_key = (api_key, base_url)
    client = _OPENAI_CLIENTS.get(client_key)
    if client is None:
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=_timeout_seconds())
        _OPENAI_CLIENTS[client_key] = client
    if generation and generation.managed_retries:
        client = client.with_options(max_retries=0)
    if native_messages is not None:
        messages = [message.wire() for message in native_messages]
    else:
        messages = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
    create_args: Dict[str, Any] = {
        "model": selected_model,
        "messages": messages,
    }
    reasoning_model = provider_name == "openai" and selected_model.lower().startswith(("gpt-5", "o1", "o3", "o4"))
    efforts = thinking_efforts(provider_name, selected_model)
    if not reasoning_model and len(efforts) == 1 and "off" in efforts:
        create_args["temperature"] = generation.temperature if generation else 0
    elif generation and generation.reasoning is not None:
        effort = efforts.get(generation.reasoning)
        if efforts == {"off": None} and reasoning_model and generation.reasoning != "off":
            effort = generation.reasoning
        if effort:
            create_args["reasoning_effort"] = effort
    if generation and generation.max_output_tokens is not None:
        create_args["max_completion_tokens" if reasoning_model else "max_tokens"] = generation.max_output_tokens
    if native_tools:
        create_args["tools"] = list(native_tools)
    # OpenAI supports native JSON Schema constrained output. Other compatible
    # endpoints are deliberately left on the validated fallback unless their
    # capability is explicitly modelled by a future adapter.
    if provider_name == "openai" and output_contract and output_contract.schema:
        create_args["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": output_contract.name.replace(" ", "_")[:64],
                "strict": True,
                "schema": output_contract.schema,
            },
        }
    if on_delta is not None or cancelled is not None:
        if provider_name == "openai" and base_url.rstrip("/") == "https://api.openai.com/v1":
            create_args["stream_options"] = {"include_usage": True}
        stream = openai_compatible.chat_completion(client, **create_args, stream=True)
        return _read_native_stream(stream, provider_name, selected_model, on_delta, cancelled, on_stream_info)
    response = openai_compatible.chat_completion(client, **create_args)
    choice = response.choices[0] if response.choices else None
    calls = () if choice is None or native_messages is None else tuple(
        LlmToolCall(call.id, call.function.name, call.function.arguments)
        for call in (choice.message.tool_calls or ()))
    return ProviderResponse(
        text=str(choice.message.content or "") if choice else "",
        provider=provider_name,
        model=selected_model,
        finish_reason=str(choice.finish_reason or "unknown") if choice else "unknown",
        usage=_usage_dict(getattr(response, "usage", None)),
        request_id=str(getattr(response, "_request_id", "") or ""),
        tool_calls=calls,
        reasoning=getattr(choice.message, "reasoning_content", None) if choice and provider_name == "deepseek" else None,
    )


_last_used_info = {"provider": "unknown", "model": "unknown"}

def get_last_used_model_info() -> Dict[str, str]:
    return _last_used_info

def skip_current_model():
    global _last_used_info
    if _last_used_info["provider"] != "unknown":
        _rotator.mark_cooldown(_last_used_info["provider"], _last_used_info["model"])
        return _last_used_info
    return None


def check_cancelled(cancelled):
    if cancelled and cancelled():
        raise LlmInvocationError("Turn cancelled", LlmErrorKind.CANCELLED)


def invoke_llm(request: LlmRequest, *, on_delta=None, cancelled=None, on_stream_info=None) -> LlmResult:
    """Invoke one provider through the normalized runtime seam.

    Explicit requests stay on their requested provider. The caller must opt
    in through its fallback policy before retrying or rotating candidates.
    """
    started = time.monotonic()
    if request.native_tools is not None and not supports_native_tools(request.provider, request.model):
        raise LlmInvocationError("This provider has no native tool adapter", LlmErrorKind.INVALID_REQUEST)
    if request.native_tools is not None and request.fallback.allow_rotation:
        raise LlmInvocationError("Tool conversations keep their selected provider", LlmErrorKind.INVALID_REQUEST)
    streaming = on_delta is not None
    if streaming and (request.native_tools is None or request.fallback.max_retries):
        raise LlmInvocationError("Streaming needs a fixed native request without retries", LlmErrorKind.INVALID_REQUEST)
    requested_rotation = request.provider == "rotation" or request.model == "rotation"
    if requested_rotation and not request.fallback.allow_rotation:
        raise LlmInvocationError(
            "Rotation requires FallbackPolicy(allow_rotation=True)",
            LlmErrorKind.INVALID_REQUEST,
        )

    candidates: List[Dict[str, str]] = []
    if not requested_rotation:
        candidates.append({"provider": request.provider, "model": request.model})
    if request.fallback.allow_rotation:
        for candidate in _rotator.get_available_models():
            if candidate not in candidates:
                candidates.append(candidate)
    if not candidates:
        raise LlmInvocationError("No eligible rotation candidates", LlmErrorKind.MODEL_UNAVAILABLE)

    retry_trace: List[Dict[str, str]] = []
    last_error: Optional[LlmInvocationError] = None
    for candidate in candidates:
        for attempt in range(request.fallback.max_retries + 1):
            check_cancelled(cancelled)
            try:
                native = {} if request.native_tools is None else {
                    "native_messages": request.messages, "native_tools": request.native_tools}
                if streaming:
                    native.update(on_delta=on_delta, cancelled=cancelled)
                    if on_stream_info is not None:
                        native["on_stream_info"] = on_stream_info
                if (request.profile.temperature or request.profile.max_output_tokens is not None
                        or request.profile.reasoning is not None or request.profile.managed_retries):
                    native["generation"] = request.profile
                provider_response = _generate_single_response(
                    candidate["provider"],
                    candidate["model"],
                    request.user_prompt,
                    request.system_prompt,
                    request.output_contract, **native,
                )
                check_cancelled(cancelled)
                return LlmResult(
                    text=provider_response.text,
                    provider=provider_response.provider,
                    model=provider_response.model,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    finish_reason=provider_response.finish_reason,
                    usage=provider_response.usage,
                    request_id=provider_response.request_id,
                    retry_trace=retry_trace,
                    tool_calls=provider_response.tool_calls,
                    reasoning=provider_response.reasoning,
                )
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                check_cancelled(cancelled)
                error = exc if isinstance(exc, LlmInvocationError) else LlmInvocationError(str(exc), classify_exception(exc))
                if error.kind == LlmErrorKind.CANCELLED:
                    raise error
                last_error = error
                retry_trace.append({
                    "provider": candidate["provider"],
                    "model": candidate["model"],
                    "attempt": str(attempt + 1),
                    "errorKind": error.kind.value,
                })
                retryable = error.kind in {LlmErrorKind.RATE_LIMIT, LlmErrorKind.TRANSIENT}
                if retryable and attempt < request.fallback.max_retries:
                    delay = error.retry_after or request.fallback.retry_delay_seconds * (2 ** attempt)
                    time.sleep(max(0.0, delay) * random.uniform(0.5, 1.5))
                    continue
                if retryable and request.fallback.allow_rotation:
                    _rotator.mark_cooldown(candidate["provider"], candidate["model"], error.kind)
                break

        if not request.fallback.allow_rotation:
            break

    if last_error is not None:
        last_error.args = (f"{last_error} (trace: {retry_trace})",)
        raise last_error
    raise LlmInvocationError("LLM invocation failed without a provider error")


def supports_native_tools(provider: str, model: str) -> bool:
    name = (provider or "openai").strip().lower()
    return model != "rotation" and (name in {"openai", "deepseek", "groq", "ollama", "anthropic", "gemini"} or endpoint(name) is not None)


def validate_structured_output(text: str, contract: StructuredOutputContract) -> Dict[str, Any]:
    """Parse and validate an executable JSON object before callers can use it."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else ""
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()
    try:
        value = json.loads(cleaned)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise LlmInvocationError(f"{contract.name} must be valid JSON: {exc}", LlmErrorKind.MALFORMED_RESPONSE) from exc
    if not isinstance(value, dict):
        raise LlmInvocationError(f"{contract.name} must be a JSON object", LlmErrorKind.MALFORMED_RESPONSE)
    missing = [key for key in contract.required_keys if key not in value]
    if missing:
        raise LlmInvocationError(
            f"{contract.name} is missing required keys: {', '.join(missing)}",
            LlmErrorKind.MALFORMED_RESPONSE,
        )
    if contract.schema:
        try:
            import jsonschema  # type: ignore

            jsonschema.Draft7Validator(contract.schema).validate(value)
        except ModuleNotFoundError:
            pass
        except Exception as exc:
            raise LlmInvocationError(f"{contract.name} does not match schema: {exc}", LlmErrorKind.MALFORMED_RESPONSE) from exc
    return value


def invoke_structured_llm(request: LlmRequest, *, cancelled=None) -> tuple[LlmResult, Dict[str, Any]]:
    """Validate structured output and allow exactly one format-only repair."""
    if request.output_contract is None:
        raise ValueError("invoke_structured_llm requires an output contract")
    options = {"cancelled": cancelled} if cancelled is not None else {}
    result = invoke_llm(request, **options)
    try:
        return result, validate_structured_output(result.text, request.output_contract)
    except LlmInvocationError as validation_error:
        check_cancelled(cancelled)
        repair_prompt = (
            "Your previous output did not satisfy the required JSON contract. "
            f"Return only a corrected JSON object for contract '{request.output_contract.name}'. "
            f"Validation error: {validation_error}. Previous output: {result.text}"
        )
        repair_request = LlmRequest.from_prompt(
            request.provider,
            request.model,
            repair_prompt,
            system_prompt=request.system_prompt,
            profile=GenerationProfile(name="structured-repair", temperature=0.0, structured_output=True),
            fallback=request.fallback,
            output_contract=request.output_contract,
        )
        repaired_result = invoke_llm(repair_request, **options)
        try:
            structured = validate_structured_output(repaired_result.text, request.output_contract)
        except LlmInvocationError as repair_error:
            raise LlmInvocationError(
                f"{request.output_contract.name} remained invalid after one repair: {repair_error}",
                LlmErrorKind.MALFORMED_RESPONSE,
            ) from repair_error
        repaired_result.retry_trace.append({"kind": "structured_repair", "attempt": "1"})
        return repaired_result, structured

def generate_llm_text(provider: str, model: str, prompt: str, system_prompt: str = "", *, cancelled=None) -> str:
    global _last_used_info
    check_cancelled(cancelled)
    # Check if rotation is requested
    is_rotation = (provider == "rotation" or model == "rotation")
    
    if is_rotation:
        available_models = _rotator.get_available_models()
        if not available_models:
            raise Exception("All rotation models are currently on cooldown (1 hour) or unavailable.")
        
        last_error = None
        for m_info in available_models:
            check_cancelled(cancelled)
            try:
                res = _generate_single_llm(m_info["provider"], m_info["model"], prompt, system_prompt)
                check_cancelled(cancelled)
                _last_used_info = {"provider": m_info["provider"], "model": m_info["model"]}
                return res
            except KeyboardInterrupt:
                raise
            except Exception as e:
                check_cancelled(cancelled)
                # Any error triggers rotation in this mode
                error_msg = str(e)
                print(f"Error on {m_info['provider']}:{m_info['model']}: {error_msg}. Trying next available model...")
                _rotator.mark_cooldown(m_info["provider"], m_info["model"])
                last_error = e
                continue
        if last_error:
            raise last_error
    
    # Standard call: if it fails for any reason, we attempt the rotation strategy as a fallback
    try:
        res = _generate_single_llm(provider, model, prompt, system_prompt)
        check_cancelled(cancelled)
        _last_used_info = {"provider": provider, "model": model}
        return res
    except KeyboardInterrupt:
        raise
    except Exception as e:
        check_cancelled(cancelled)
        print(f"Call to {provider}:{model} failed: {e}. Falling back to rotation strategy...")
        # Optional: mark the current specific model as cooldown so rotation doesn't retry it immediately
        _rotator.mark_cooldown(provider, model)
        return generate_llm_text("rotation", "rotation", prompt, system_prompt, cancelled=cancelled)

