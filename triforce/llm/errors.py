"""Exceptions raised by the LLM router."""

from __future__ import annotations


class RouterError(Exception):
    """Base class for router errors."""


class NoCandidateError(RouterError):
    """The requested model is not in the registry."""


class ProviderUnhealthy(RouterError):
    """A provider failed its health check."""


class LocalOnlyRouteFailure(RouterError):
    """A ``local-only`` request found no local candidate.

    The router refuses to silently fall back to cloud in this case. The
    user-facing failure is the *point* of ``local-only`` — it makes data
    boundaries explicit rather than papering over them.
    """


class PolicyError(RouterError):
    """The model registry is malformed."""


class AgentTableError(RouterError):
    """``agents.yaml`` is malformed or names an unknown model."""
