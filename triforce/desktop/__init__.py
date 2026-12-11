"""Desktop control via vercel-labs/agent-desktop (accessibility tree, refs)."""

from triforce.desktop.adapter import (
    ALLOWED_ACTIONS,
    READ_ONLY_ACTIONS,
    AgentDesktop,
    Candidate,
    DesktopError,
    build_action_argv,
    delivered_verified,
    is_retryable,
    project_candidates,
    resolve_exe,
)

__all__ = [
    "ALLOWED_ACTIONS",
    "READ_ONLY_ACTIONS",
    "AgentDesktop",
    "Candidate",
    "DesktopError",
    "build_action_argv",
    "delivered_verified",
    "is_retryable",
    "project_candidates",
    "resolve_exe",
]
