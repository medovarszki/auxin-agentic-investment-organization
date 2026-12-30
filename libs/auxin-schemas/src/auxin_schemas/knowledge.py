"""Knowledge base records: what the runtime and the services write through the knowledge REST API.

The LLM agents never write these; they read them through the knowledge MCP tools.
"""
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from auxin_schemas.metadata import MessageType


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DecisionKind(StrEnum):
    IDEA = "idea"
    IDEA_REJECT = "idea_reject"
    PROPOSAL = "proposal"
    PROPOSAL_REJECT = "proposal_reject"
    ORDER = "order"
    ORDER_SUBMITTED = "order_submitted"
    ORDER_REJECT = "order_reject"
    FILL = "fill"
    REVIEW = "review"
    DECISION_OUTCOME = "decision_outcome"
    RISK_ALERT = "risk_alert"  # a broken risk limit (soft or hard), from the daily Risk run
    RISK_REJECT = "risk_reject"  # the Risk function vetoed a BUY (pre-trade)


REJECTION_KINDS = (DecisionKind.IDEA_REJECT, DecisionKind.PROPOSAL_REJECT)


class DecisionRecord(_Model):
    """One entry of the decision log. `id` is the domain object's id (idea_id, proposal_id, order_id…),
    so writing the same record twice is a no-op."""

    id: UUID = Field(default_factory=uuid4)
    kind: DecisionKind
    agent: str = Field(min_length=1)  # who made the decision
    summary: str = Field(min_length=1)  # thesis or reason, in one or two sentences; full-text indexed
    conid: int | None = Field(default=None, gt=0)
    symbol: str | None = None
    idea_id: UUID | None = None  # the idea the chain started from
    decision_id: UUID | None = None  # the PM decision behind an order, fill or order reject
    payload: dict[str, Any] = Field(default_factory=dict)  # the full message (idea, proposal, order…)
    snapshot: dict[str, Any] | None = None  # account and positions at decision time (NAV, cash, …)
    correlation_id: str | None = None
    trace_id: str | None = None
    task_id: str | None = None


class CompanyNote(_Model):
    id: UUID = Field(default_factory=uuid4)
    conid: int = Field(gt=0)
    symbol: str = Field(min_length=1)
    agent: str = Field(min_length=1)
    note: str = Field(min_length=1)
    sources: list[dict[str, Any]] = Field(default_factory=list)
    task_id: str | None = None


class Lesson(_Model):
    id: UUID = Field(default_factory=uuid4)
    agent: str = Field(min_length=1)
    lesson: str = Field(min_length=1)
    decision_id: UUID | None = None
    conid: int | None = Field(default=None, gt=0)
    symbol: str | None = None
    return_pct: float | None = None
    task_id: str | None = None


# The LLM tasks a human can give feedback on: the agent and the message type that starts the task. Execution and Risk
# are deterministic (no prompt): changing them is a code change.
FEEDBACK_TASKS = {
    "research": (MessageType.SCAN_TRIGGER, MessageType.REVIEW_REQUEST, MessageType.DECISION_OUTCOME),
    "portfolio-manager": (MessageType.IDEA,),
}


class Feedback(_Model):
    """The human's correction on one step of a flow, for the agent that made it. While active, the runtime adds it to
    the prompt of every later task of the same type (scope `instrument`: only when the task is about that conid).
    The text never changes, only `active` does, so it stays traceable what an agent was told."""

    id: UUID = Field(default_factory=uuid4)
    agent: str
    task_type: MessageType
    scope: Literal["all", "instrument"] = "all"
    text: str = Field(min_length=1, max_length=2000)
    conid: int | None = Field(default=None, gt=0)  # the source step's instrument
    symbol: str | None = None
    source_id: UUID | None = None  # the decision-log row or lesson it was written on; None: the task as a whole
    source_kind: str = Field(min_length=1)  # that row's kind (idea, idea_reject, review…), `lesson` or the task type
    source_summary: str = ""  # what the agent had written there, as context for the feedback
    idea_id: UUID | None = None
    task_id: str | None = None  # the task that produced the source step
    trace_id: str | None = None
    active: bool = True

    @model_validator(mode="after")
    def _target_and_scope(self) -> "Feedback":
        if self.task_type not in FEEDBACK_TASKS.get(self.agent, ()):
            raise ValueError(f"no feedback for {self.agent} on {self.task_type}: not an LLM task")
        if self.scope == "instrument" and self.conid is None:
            raise ValueError("scope `instrument` needs a conid")
        return self


class FeedbackActive(_Model):
    active: bool


class FeedbackRequest(_Model):
    """The runtime asks, before an LLM task, for the feedback it has to follow."""

    agent: str = Field(min_length=1)
    task_type: MessageType
    task_id: str = Field(min_length=1)
    conid: int | None = Field(default=None, gt=0)  # the instrument the task is about; None: a scan


class ActivityKind(StrEnum):
    TASK_STARTED = "task_started"
    TEXT = "text"
    THINKING = "thinking"
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    TASK_FINISHED = "task_finished"


class Activity(_Model):
    """One step of an LLM task as it happens (tool call, its result, the model's text), for live following.
    Not part of the decision log: an operational trace, written best-effort by the runtime."""

    id: UUID = Field(default_factory=uuid4)
    agent: str = Field(min_length=1)
    task_id: str | None = None
    trace_id: str | None = None
    seq: int = Field(ge=0)  # order within the task
    kind: ActivityKind
    name: str | None = None  # the tool's name for tool_use / tool_result
    text: str = ""  # truncated
    is_error: bool = False


class RiskSnapshot(_Model):
    """One run of the Risk function: the portfolio's measures (VaR, ES, beta, drawdown, …) and the broken limits.
    A time series, not a portfolio mirror: the NAV peak (drawdown) and, later, the VaR backtest come from it."""

    id: UUID = Field(default_factory=uuid4)
    nav: float
    var_pct: float
    es_pct: float
    beta: float
    drawdown_pct: float
    risk_off: bool
    measures: dict[str, Any]  # auxin_schemas.risk.measure() output
    breaches: list[dict[str, Any]] = Field(default_factory=list)
    reductions: list[dict[str, Any]] = Field(default_factory=list)
    trace_id: str | None = None
    task_id: str | None = None


class Written(_Model):
    id: UUID
    created: bool  # False: the record already existed (idempotent write)
