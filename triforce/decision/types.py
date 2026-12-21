"""Types for the System-One decision layer.

A System-One model (TypeSafe Jev, open ``jevos``, or a structured-output LLM)
never writes free text: it answers bounded questions with a calibrated
confidence. Any text the action needs is supplied by the caller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol, Sequence, Union

QuestionKind = Literal["choice", "yesno", "score"]
AnswerValue = Union[str, bool, float]

MAX_CHOICES = 254  # Jev's documented upper bound on candidates


@dataclass(frozen=True)
class Question:
    """One bounded question. ``options`` is required for ``choice``."""

    kind: QuestionKind
    prompt: str
    options: tuple[str, ...] = ()
    key: str = ""

    def __post_init__(self) -> None:
        if self.kind == "choice":
            if not 2 <= len(self.options) <= MAX_CHOICES:
                raise ValueError(
                    f"choice question needs 2..{MAX_CHOICES} options, got {len(self.options)}"
                )
            if len(set(self.options)) != len(self.options):
                raise ValueError("choice options must be unique")
        elif self.options:
            raise ValueError(f"{self.kind} question takes no options")


@dataclass(frozen=True)
class Answer:
    value: AnswerValue
    confidence: float  # 0..1
    #: True when the backend returned nothing usable for this question. A missing
    #: answer is not "False with zero confidence": callers must fail closed.
    missing: bool = False

    def __post_init__(self) -> None:
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError(f"confidence out of range: {self.confidence}")


class DecisionModel(Protocol):
    """Answers bounded questions about a context. Must return one Answer per Question."""

    name: str

    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]: ...


class Verdict(str, Enum):
    ALLOW = "allow"
    ESCALATE = "escalate"  # ask the Judge (or the human) first
    DENY = "deny"


@dataclass(frozen=True)
class ActionProposal:
    """What the fast path wants to do, plus the decision model's assessment.

    ``destructive_p`` is the probability the action is destructive/irreversible.
    ``judge_weight`` (1-10) is optional and comes from the Judge if known.
    """

    action: str
    target: str = ""
    confidence: float = 0.0
    destructive_p: float = 0.0
    judge_weight: int | None = None
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GateResult:
    verdict: Verdict
    reason: str
    destructive: bool = False

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW
