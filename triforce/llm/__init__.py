"""LLM Router — declarative model selection for the Trinity agents.

The router picks the model for each agent from one table, ``agents.yaml``: a
model and an optional fallback for when its provider does not answer. A
``local-only`` request never gets a cloud model.

Public API:
    Router          — the routing engine
    RouteRequest    — input describing the task and constraints
    RouteDecision   — output describing which model was selected and why
"""

from triforce.llm.types import (
    RouteRequest,
    RouteDecision,
    Model,
    Adapter,
    PrivacyClass,
)
from triforce.llm.errors import (
    LocalOnlyRouteFailure,
    NoCandidateError,
    ProviderUnhealthy,
)

__all__ = [
    "RouteRequest",
    "RouteDecision",
    "Model",
    "Adapter",
    "PrivacyClass",
    "LocalOnlyRouteFailure",
    "NoCandidateError",
    "ProviderUnhealthy",
]
