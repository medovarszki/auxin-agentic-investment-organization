"""The human's feedback reaches the prompt of the right LLM task (LLM, IBKR, A2A and the knowledge service mocked)."""
import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from auxin_a2a.server import Incoming
from auxin_runtime import handlers
from auxin_runtime.descriptor import load_descriptor
from auxin_runtime.runner import TaskRecord
from auxin_schemas.domain import DecisionOutcome, Holding, Instrument
from auxin_schemas.knowledge import Feedback
from auxin_schemas.metadata import MessageMetadata, MessageType
from auxin_schemas.task import TaskState

ROOT = Path(__file__).resolve().parents[3]
INST = Instrument(conid=42, symbol="ACME", exchange="NYSE", currency="USD", asset_class="stock")
ITEM = {"id": str(uuid.uuid4()), "created_at": "2026-12-29T10:00:00+00:00", "text": "Check the FX exposure first.",
        "scope": "all", "source_kind": "review", "source_summary": "HOLD: fine", "symbol": "XYZ", "conid": 7}


def test_note_lists_text_scope_and_context():
    assert handlers.feedback_note([]) == ""
    note = handlers.feedback_note([ITEM, ITEM | {"scope": "instrument", "text": "Second."}])
    assert "## Feedback from the CEO (human)" in note
    listed = json.loads(note.split("```json\n")[1].split("\n```")[0])
    assert [i["feedback"] for i in listed] == ["Check the FX exposure first.", "Second."]
    assert [i["applies_to"] for i in listed] == ["every task of this kind", "only XYZ (conid 7)"]
    assert listed[0]["written_about"] == "XYZ review: HOLD: fine" and listed[0]["given_on"] == "2026-12-29"


@pytest.fixture
def run(monkeypatch):
    """Runs one message through an agent's handler up to its LLM call; returns (the prompt, the feedback request)."""
    monkeypatch.setenv("AUXIN_RULES_FILE", str(ROOT / "org/rules/portfolio-rules.yaml"))
    monkeypatch.setattr(handlers, "require_subscription_auth", lambda: None)
    monkeypatch.setattr(handlers, "knowledge_url", lambda: None)
    seen = {}

    async def apply_feedback(request):
        seen["request"] = request
        return [ITEM]

    async def run_task(agent, prompt, *_args, **_kw):
        seen["prompt"] = prompt
        return TaskRecord(task_id="t1", agent=agent, state=TaskState.FAILED, started_at=datetime.now(timezone.utc),
                          error="stop here")

    async def read_tools(calls):
        return [{"get_account_summary": {"currency": "USD"}, "get_positions": []}[tool] for tool, _ in calls]

    monkeypatch.setattr(handlers, "apply_feedback", apply_feedback)
    monkeypatch.setattr(handlers, "run_task", run_task)
    monkeypatch.setattr(handlers, "read_tools", read_tools)

    def go(agent: str, type_: MessageType, payload: dict):
        agent_dir = ROOT / "agents" / agent
        handle = handlers.HANDLERS[agent](load_descriptor(agent_dir / "agent.yaml"), agent_dir)
        meta = MessageMetadata(sender="dashboard", recipient=agent, subject="t", type=type_, task_id="t1",
                               correlation_id="c1", trace_id=uuid.uuid4().hex)
        with pytest.raises(RuntimeError, match="stop here"):
            asyncio.run(handle(Incoming(meta=meta, payload=payload, task_id="t1")))
        return seen["prompt"], seen["request"]
    return go


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
CASES = [
    ("research", MessageType.SCAN_TRIGGER, {}, None),
    ("research", MessageType.REVIEW_REQUEST, {"holding": Holding(
        instrument=INST, quantity=10, avg_cost=100, market_price=90, market_value=900, weight_pct=1,
        unrealized_pnl=-100).model_dump(mode="json")}, 42),
    ("research", MessageType.DECISION_OUTCOME, DecisionOutcome(
        decision_id=uuid.uuid4(), conid=42, symbol="ACME", quantity=10, cost=1000, proceeds=900, commission=1,
        realized_pnl=-101, return_pct=-10.1, opened_at=NOW, closed_at=NOW, holding_days=0).model_dump(mode="json"), 42),
    ("portfolio-manager", MessageType.IDEA, {
        "origin": "manual", "idea_id": str(uuid.uuid4()), "thesis": "t", "rationale": "", "instrument": {
            "symbol": "ACME", "name": "Acme", "asset_class": "stock", "exchange": "NYSE", "currency": "USD",
            "conid": 42}}, 42),
]


@pytest.mark.parametrize("agent,type_,payload,conid", CASES, ids=[str(c[1]) for c in CASES])
def test_every_llm_task_gets_its_feedback(run, agent, type_, payload, conid):
    prompt, request = run(agent, type_, payload)
    assert prompt.rstrip().endswith("```") and "Check the FX exposure first." in prompt.split("## Feedback from the CEO")[1]
    assert (request.agent, request.task_type, request.task_id, request.conid) == (agent, type_, "t1", conid)


def test_only_llm_tasks_take_feedback():
    ok = {"agent": "research", "task_type": "review_request", "text": "x", "source_kind": "review"}
    assert Feedback(**ok).active
    for bad in ({"agent": "execution", "task_type": "order"}, {"agent": "portfolio-manager"}, {"scope": "instrument"},
                {"text": ""}):
        with pytest.raises(ValidationError):
            Feedback(**ok | bad)
    assert Feedback(**ok, scope="instrument", conid=42).conid == 42
