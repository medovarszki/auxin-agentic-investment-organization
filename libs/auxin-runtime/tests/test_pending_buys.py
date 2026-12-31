"""The PM's sizing and the Risk veto count the BUY orders that are not filled yet (LLM, IBKR, A2A, log mocked)."""
import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from auxin_a2a.server import Incoming, Rejected
from auxin_runtime import handlers
from auxin_runtime.descriptor import load_descriptor
from auxin_runtime.runner import TaskRecord
from auxin_schemas.metadata import MessageMetadata, MessageType
from auxin_schemas.task import TaskState

ROOT = Path(__file__).resolve().parents[3]
SOURCE = {"title": "s", "url": "https://example.com/1", "published_at": "2026-12-30"}


class World:
    """An account of 100 000 USD with an empty book and a closed market: no order fills, every BUY stays pending."""

    def __init__(self, monkeypatch, cash: float = 100_000, conviction: int = 5, bucket: int = 3):
        self.cash, self.conviction, self.bucket = cash, conviction, bucket
        self.positions: list[dict] = []
        self.log: list[dict] = []
        monkeypatch.setenv("AUXIN_RULES_FILE", str(ROOT / "org/rules/portfolio-rules.yaml"))
        monkeypatch.setattr(handlers, "require_subscription_auth", lambda: None)
        monkeypatch.setattr(handlers, "knowledge_url", lambda: "http://knowledge")
        monkeypatch.setattr(handlers, "task_summary", lambda t: t)
        for name in ("read_tools", "get_decisions", "record_decision", "apply_feedback", "run_task", "send"):
            monkeypatch.setattr(handlers, name, getattr(self, name))
        agent_dir = ROOT / "agents/portfolio-manager"
        self.handle = handlers.HANDLERS["portfolio-manager"](load_descriptor(agent_dir / "agent.yaml"), agent_dir)

    async def read_tools(self, calls):
        await asyncio.sleep(0)
        answers = {
            "get_account_summary": lambda a: {"currency": "USD", "net_liquidation": 100_000,
                                              "total_cash_value": self.cash, "available_funds": self.cash},
            "get_positions": lambda a: self.positions,
            "get_contract": lambda a: {"conid": a["conid"], "symbol": f"S{a['conid']}", "industry": "Technology",
                                       "primary_exchange": "NYSE", "currency": "USD"},
            "get_price": lambda a: {"ask": 100.0},
        }
        return [answers[tool](args) for tool, args in calls]

    async def get_decisions(self, kind=None, conid=None, **_):
        return [r for r in reversed(self.log) if (not kind or r["kind"] in kind) and conid in (None, r["conid"])]

    async def record_decision(self, record):
        self.log.append(record.model_dump(mode="json"))

    async def apply_feedback(self, _):
        return []

    async def run_task(self, agent, prompt, *_args, **_kw):
        conid = int(prompt.split('"conid": ')[1].split("\n")[0].rstrip(","))
        inst = {"conid": conid, "symbol": f"S{conid}", "exchange": "NYSE", "currency": "USD", "asset_class": "stock"}
        out = {"decision": "BUY", "rationale": "r", "risk_bucket": self.bucket, "proposal": {
            "instrument": inst, "market_price": 100, "target_price": 130, "horizon_weeks": 26, "thesis": "t",
            "risks": ["a", "b", "c"], "sources": [SOURCE] * 3, "conviction": self.conviction, "invalidation": "i"}}
        return TaskRecord(task_id="t1", agent=agent, state=TaskState.COMPLETED,
                          started_at=datetime.now(timezone.utc), output=out)

    async def send(self, **kw):
        await asyncio.sleep(0)
        return {"state": "TASK_STATE_COMPLETED", "status_message": [], "artifacts": [{"status": "pending"}]}

    async def _idea(self, conid: int) -> dict:
        meta = MessageMetadata(sender="dashboard", recipient="portfolio-manager", subject="t", type=MessageType.IDEA,
                               task_id="t1", correlation_id="c1", trace_id=uuid.uuid4().hex)
        return await self.handle(Incoming(meta=meta, task_id="t1", payload={
            "origin": "manual", "idea_id": str(uuid.uuid4()), "thesis": "t", "instrument": {
                "symbol": f"S{conid}", "name": "n", "asset_class": "stock", "currency": "USD", "conid": conid}}))

    def idea(self, conid: int) -> dict:
        return asyncio.run(self._idea(conid))

    def finish(self, conid: int, kind: str) -> None:
        order = next(r for r in self.log if r["kind"] == "order" and r["conid"] == conid)
        self.log.append({"kind": kind, "conid": conid, "decision_id": order["decision_id"], "payload": {}})


def test_pending_buys_use_up_the_sector_and_bucket_limit(monkeypatch):
    w = World(monkeypatch)  # 10% each, the limit is 25%
    assert [w.idea(c)["order"]["quantity"] for c in (1, 2, 3)] == [100, 100, 50]
    with pytest.raises(Rejected, match="no room"):
        w.idea(4)


def test_pending_buys_use_up_the_cash(monkeypatch):
    w = World(monkeypatch, cash=15_000)
    assert w.idea(1)["order"]["quantity"] == 100
    second = w.idea(2)
    assert second["order"]["quantity"] == 50 and second["sizing"]["binding_limit"] == "cash"
    assert [p["conid"] for p in second["sizing"]["pending_buys"]] == [1]


def test_a_pending_buy_is_not_bought_again(monkeypatch):
    w = World(monkeypatch)
    w.idea(1)
    with pytest.raises(Rejected, match="already_held.*pending BUY"):
        w.idea(1)


@pytest.mark.parametrize("kind", ["order_reject", "fill"])
def test_a_finished_order_is_no_longer_pending(monkeypatch, kind):
    w = World(monkeypatch, cash=15_000)
    w.idea(1)
    w.finish(1, kind)
    assert w.idea(2)["order"]["quantity"] == 100


def test_two_ideas_at_the_same_time_do_not_share_the_cash(monkeypatch):
    w = World(monkeypatch, cash=15_000)

    async def both():
        return await asyncio.gather(w._idea(1), w._idea(2))

    assert sorted(r["order"]["quantity"] for r in asyncio.run(both())) == [50, 100]


def test_a_fraction_of_a_share_is_not_a_holding(monkeypatch):
    w = World(monkeypatch)
    w.positions = [{"conid": c, "symbol": f"S{c}", "quantity": q, "market_value": q * 100, "market_price": 100,
                    "avg_cost": 90} for c, q in ((1, 0.5), (2, 10.5), (3, 7.0))]
    _, holdings = asyncio.run(handlers._holdings())
    assert [(h.instrument.conid, h.quantity) for h in holdings] == [(2, 10), (3, 7)]
