"""Error and response records shared by the invocation policy and model clients."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional

from corps_core import LlmToolCall


class LlmErrorKind(str, Enum):
    """Stable failure categories used by the invocation policy."""

    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    INVALID_REQUEST = "invalid_request"
    MODEL_UNAVAILABLE = "model_unavailable"
    RATE_LIMIT = "rate_limit"
    CONTEXT_OVERFLOW = "context_overflow"
    TRANSIENT = "transient"
    CANCELLED = "cancelled"
    SAFETY = "safety"
    MALFORMED_RESPONSE = "malformed_response"
    UNKNOWN = "unknown"


class LlmInvocationError(RuntimeError):
    """An invocation error with a policy-relevant classification."""

    def __init__(self, message: str, kind: LlmErrorKind = LlmErrorKind.UNKNOWN, retry_after: Optional[float] = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class ProviderResponse:
    """Raw adapter result before the runtime applies invocation policy."""

    text: str
    provider: str
    model: str
    finish_reason: str = "unknown"
    usage: Dict[str, int] = field(default_factory=dict)
    request_id: str = ""
    tool_calls: tuple[LlmToolCall, ...] = ()
    reasoning: Optional[str] = None
