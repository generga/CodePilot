"""Small shared contracts for the portfolio projects."""

from .config import DEFAULT_PROFILE_NAME, ModelProfile, Settings, load_model_profiles, profile_api_key
from .llm import (
    ModelClient,
    ModelRequest,
    ModelResponse,
    OpenAICompatibleClient,
    ScriptedModel,
    ToolCall,
)
from .models import RunStatus, ToolCallRecord
from .tooling import ToolRegistry, ToolResult, ToolSpec
from .trace import TraceRecorder

__all__ = [
    "DEFAULT_PROFILE_NAME",
    "ModelProfile",
    "load_model_profiles",
    "profile_api_key",
    "ModelClient",
    "ModelRequest",
    "ModelResponse",
    "OpenAICompatibleClient",
    "RunStatus",
    "ScriptedModel",
    "Settings",
    "ToolCall",
    "ToolCallRecord",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "TraceRecorder",
]
