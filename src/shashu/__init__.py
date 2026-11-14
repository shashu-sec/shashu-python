"""
SHASHU by Trustgate AI — Python SDK with automatic context for enterprises.

Provides a drop-in compatible client and multi-model patching (OpenAI, Anthropic, Gemini)
for the SHASHU gateway. All patches use context.build_shashu_headers() for
Shadow AI detection (local_script, n8n, github_actions, gitlab_ci).
"""

from shashu._version import __version__

from shashu.async_client import AsyncShashu
from shashu.client import Shashu
from shashu.context import build_invocation_headers, build_shashu_headers
from shashu.decision import (
    Attachment,
    AttachmentFinding,
    AttachmentState,
    Attachments,
    Decision,
    MemoryActivity,
    MemoryItem,
    RoutePolicy,
    decision_from,
    is_shashu_block,
    shashu_decision,
)
from shashu.exceptions import (
    MemoryWriteBlocked,
    ShashuAuthenticationError,
    ShashuBadRequestError,
    ShashuBudgetExceededError,
    ShashuConfigError,
    ShashuContentFilterError,
    ShashuContextWindowExceeded,
    ShashuError,
    ShashuPermissionError,
    ShashuPolicyViolation,
    ShashuProviderError,
    ShashuRateLimitError,
)
from shashu.gemini import ShashuGeminiClient, patch_google_generativeai
from shashu.http_client import shashu_async_http_client, shashu_http_client
from shashu.patch import patch_all, patch_anthropic, patch_openai
from shashu.memory import declare_memory, memory_scope
from shashu.rag import (
    attach_rag_context,
    declare_retrieval,
    make_rag_context,
    retrieval_scope,
)
from shashu.retry import RetryPolicy
from shashu._credential import (
    PASS_CODES,
    PASS_EXPIRED,
    PASS_NOT_LICENSED,
    PASS_PROVIDER_NOT_SET_UP,
    PASS_UNKNOWN_AGENT,
    PASS_WRONG_AUDIENCE,
    PASS_WRONG_ISSUER,
)
from shashu.tracer import capture_incoming, tracer

__all__ = [
    "Shashu",
    "PASS_CODES",
    "PASS_EXPIRED",
    "PASS_NOT_LICENSED",
    "PASS_PROVIDER_NOT_SET_UP",
    "PASS_UNKNOWN_AGENT",
    "PASS_WRONG_AUDIENCE",
    "PASS_WRONG_ISSUER",
    "AsyncShashu",
    "ShashuGeminiClient",
    "ShashuError",
    "ShashuAuthenticationError",
    "ShashuBadRequestError",
    "ShashuContextWindowExceeded",
    "ShashuConfigError",
    "ShashuRateLimitError",
    "ShashuPermissionError",
    "ShashuBudgetExceededError",
    "ShashuPolicyViolation",
    "ShashuProviderError",
    "ShashuContentFilterError",
    "MemoryWriteBlocked",
    "RetryPolicy",
    "Decision",
    "Attachments",
    "Attachment",
    "AttachmentFinding",
    "AttachmentState",
    "MemoryActivity",
    "MemoryItem",
    "RoutePolicy",
    "shashu_decision",
    "decision_from",
    "is_shashu_block",
    "shashu_http_client",
    "shashu_async_http_client",
    "patch_openai",
    "patch_anthropic",
    "patch_google_generativeai",
    "patch_all",
    "attach_rag_context",
    "make_rag_context",
    "memory_scope",
    "declare_memory",
    "declare_retrieval",
    "retrieval_scope",
    "tracer",
    "capture_incoming",
    "build_shashu_headers",
    "build_invocation_headers",
    "__version__",
]
