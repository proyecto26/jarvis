"""ActionGate — local, deterministic policy applied after the decision model.

Thresholds follow agent-desktop's decision-models guide / Jev's risk tiers:

- confidence below ``floor`` (0.55)                → DENY
- destructive (``destructive_p >= 0.50``)           → never auto-run: ESCALATE
  (or DENY when confidence < ``destructive_min`` 0.90)
- ordinary action, confidence >= ``ordinary_min``   → ALLOW (else ESCALATE)
- action not in the allowlist                       → DENY (default-deny)
- Judge weight >= ``judge_weight_escalate`` (6)     → ESCALATE

The model's output is advice; this gate is the policy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from triforce.decision.types import ActionProposal, GateResult, Verdict


@dataclass(frozen=True)
class GateConfig:
    floor: float = 0.55
    ordinary_min: float = 0.70
    destructive_min: float = 0.90
    destructive_threshold: float = 0.50
    judge_weight_escalate: int = 6


class ActionGate:
    def __init__(
        self,
        allowed_actions: Iterable[str],
        config: GateConfig | None = None,
    ) -> None:
        self._allowed = frozenset(allowed_actions)
        self._cfg = config or GateConfig()

    @property
    def allowed_actions(self) -> frozenset[str]:
        return self._allowed

    def evaluate(self, p: ActionProposal) -> GateResult:
        cfg = self._cfg
        if p.action not in self._allowed:
            return GateResult(Verdict.DENY, f"action {p.action!r} is not in the allowlist")

        conf, dest_p = float(p.confidence), float(p.destructive_p)
        if math.isnan(conf) or math.isnan(dest_p):
            return GateResult(Verdict.DENY, "decision model returned NaN")

        destructive = dest_p >= cfg.destructive_threshold
        if conf < cfg.floor:
            return GateResult(
                Verdict.DENY, f"confidence {conf:.2f} below floor {cfg.floor:.2f}", destructive
            )
        if destructive:
            if conf < cfg.destructive_min:
                return GateResult(
                    Verdict.DENY,
                    f"destructive (p={dest_p:.2f}) with confidence {conf:.2f} < "
                    f"{cfg.destructive_min:.2f}",
                    True,
                )
            return GateResult(
                Verdict.ESCALATE, f"destructive (p={dest_p:.2f}): needs Judge approval", True
            )
        if p.judge_weight is not None and p.judge_weight >= cfg.judge_weight_escalate:
            return GateResult(
                Verdict.ESCALATE, f"judge weight {p.judge_weight} >= {cfg.judge_weight_escalate}"
            )
        if conf < cfg.ordinary_min:
            return GateResult(
                Verdict.ESCALATE, f"confidence {conf:.2f} below {cfg.ordinary_min:.2f}"
            )
        return GateResult(Verdict.ALLOW, f"confidence {conf:.2f}, non-destructive")
