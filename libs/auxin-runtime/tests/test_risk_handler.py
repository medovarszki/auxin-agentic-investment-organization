"""The Risk function's daily run and pre-trade veto, with the IBKR MCP reads, the knowledge service and A2A mocked."""
import asyncio
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from auxin_a2a.server import Incoming, Rejected
from auxin_runtime import risk as risk_mod
from auxin_schemas.domain import Instrument, Order
from auxin_schemas.knowledge import DecisionKind
from auxin_schemas.metadata import MessageMetadata, MessageType

RULES = yaml.safe_load((Path(__file__).resolve().parents[3] / "org/rules/portfolio-rules.yaml").read_text())
SPY = RULES["risk"]["benchmark"]["conid"]
PATTERN = [0.004, -0.002, 0.006, -0.01, 0.003, -0.004, 0.002, -0.03, 0.005, 0.001]


def bars(scale: float, phase: int = 0, days: int = 300) -> dict:
    price, out, start = 100.0, [], date(2025, 9, 1)
    for i in range(days):
        price *= 1 + scale * PATTERN[(i + phase) % len(PATTERN)]
        out.append([(start + timedelta(days=i)).strftime("%Y%m%d"), 0, 0, 0, round(price, 6), 0])
    return {"bars": out}


class Fake:
    def __init__(self, positions: list[dict], nav: float = 100_000, peak: float | None = None):
        self.positions, self.nav, self.peak = positions, nav, peak
        self.decisions, self.snapshots, self.sent = [], [], []
        self.log = []  # decision-log rows, newest first
        self.history = {SPY: (1.0, 0), 1: (3.0, 0), 2: (0.3, 5), 3: (0.3, 2), 9: (3.0, 0)}

    async def read_tools(self, calls):
        out = []
        for tool, args in calls:
            if tool == "get_account_summary":
                out.append({"net_liquidation": self.nav, "currency": "USD"})
            elif tool == "get_positions":
                out.append(self.positions)
            elif tool == "get_contract":
                out.append({"conid": args["conid"], "symbol": "SPY" if args["conid"] == SPY else "X"})
            elif tool == "get_history":
                out.append(bars(*self.history[args["conid"]]))
        return out

    async def get_risk_snapshots(self, **_):
        return {"snapshots": [], "peak_nav": self.peak}

    async def record_risk_snapshot(self, snapshot):
        self.snapshots.append(snapshot)

    async def record_decision(self, record):
        self.decisions.append(record)

    async def get_decisions(self, **_):
        return self.log

    async def send(self, **kw):
        self.sent.append(kw)
        return object()


@pytest.fixture
def fake(monkeypatch):
    def install(f: Fake) -> Fake:
        for name in ("read_tools", "get_risk_snapshots", "record_risk_snapshot", "record_decision", "get_decisions",
                     "send"):
            monkeypatch.setattr(risk_mod, name, getattr(f, name))
        monkeypatch.setattr(risk_mod, "task_summary", lambda _: {"state": "TASK_STATE_COMPLETED"})
        return f
    return install


def msg(type_: MessageType, payload: dict) -> Incoming:
    meta = MessageMetadata(sender="scheduler", recipient="risk", subject="t", type=type_, task_id="t1",
                           correlation_id="c1", trace_id=uuid.uuid4().hex)
    return Incoming(meta=meta, payload=payload, task_id="t1")


def held(conid: int, mv: float, avg_cost: float = 100.0, price: float = 100.0) -> dict:
    return {"conid": conid, "symbol": f"S{conid}", "quantity": mv / price, "market_value": mv,
            "market_price": price, "avg_cost": avg_cost}


def test_daily_run_records_alerts_and_forces_a_reduction(fake):
    f = fake(Fake([held(1, 60_000), held(2, 30_000)]))
    out = asyncio.run(risk_mod.daily(msg(MessageType.RISK_TRIGGER, {}), RULES))
    assert out["var_pct"] > RULES["risk"]["var"]["hard_pct_nav"]
    assert len(f.snapshots) == 1 and f.snapshots[0].breaches
    kinds = [d.kind for d in f.decisions]
    assert DecisionKind.RISK_ALERT in kinds and DecisionKind.REVIEW in kinds
    review = next(d for d in f.decisions if d.kind == DecisionKind.REVIEW)
    assert review.agent == "risk" and review.conid == 1 and review.payload["recommendation"] == "REDUCE"
    assert [s["type"] for s in f.sent] == [MessageType.REVIEW_RESULT]
    assert f.sent[0]["recipient"] == "portfolio-manager"


def test_daily_run_within_limits_does_nothing(fake):
    f = fake(Fake([held(2, 30_000)]))
    out = asyncio.run(risk_mod.daily(msg(MessageType.RISK_TRIGGER, {}), RULES))
    assert out["breaches"] == [] and f.decisions == [] and f.sent == []


def test_daily_run_stores_the_covariance_for_the_portfolio_view(fake):
    f = fake(Fake([held(2, 20_000), held(3, 10_000)]))
    asyncio.run(risk_mod.daily(msg(MessageType.RISK_TRIGGER, {}), RULES))
    cov, by_conid = f.snapshots[0].measures["covariance"], {p["conid"]: p for p in f.snapshots[0].measures["positions"]}
    assert sorted(cov["conids"]) == [2, 3] and cov["annual"][0][1] == cov["annual"][1][0]
    for i, conid in enumerate(cov["conids"]):
        assert cov["annual"][i][i] ** 0.5 * 100 == pytest.approx(by_conid[conid]["vol_pct"], abs=0.02)


def order(conid: int, quantity: float) -> dict:
    inst = Instrument(conid=conid, symbol=f"S{conid}", exchange="NASDAQ", currency="USD", asset_class="stock")
    return Order(decision_id=uuid.uuid4(), instrument=inst, side="BUY", quantity=quantity).model_dump(mode="json")


def test_pre_trade_approves_a_small_buy(fake):
    fake(Fake([held(2, 30_000)]))
    out = asyncio.run(risk_mod.pre_trade(msg(MessageType.PRE_TRADE_CHECK, {"order": order(3, 10), "price": 100}), RULES))
    assert out["approved"] and out["violations"] == []


def test_pre_trade_vetoes_a_buy_that_breaks_the_var_limit(fake):
    f = fake(Fake([held(2, 30_000)]))
    with pytest.raises(Rejected, match="risk_reject"):
        asyncio.run(risk_mod.pre_trade(msg(MessageType.PRE_TRADE_CHECK, {"order": order(9, 600), "price": 100}), RULES))
    assert [d.kind for d in f.decisions] == [DecisionKind.RISK_REJECT]


def test_pre_trade_counts_the_buys_still_pending(fake):
    """Two BUYs that pass one by one but break the VaR limit together."""
    check = msg(MessageType.PRE_TRADE_CHECK, {"order": order(9, 150), "price": 100})
    f = fake(Fake([held(2, 30_000)]))
    assert asyncio.run(risk_mod.pre_trade(check, RULES))["approved"]
    pending = order(1, 150)
    f.log = [{"kind": "order", "decision_id": pending["decision_id"], "conid": 1,
              "payload": {"order": pending, "sizing": {"price": 100.0}}}]
    with pytest.raises(Rejected, match="risk_reject"):
        asyncio.run(risk_mod.pre_trade(check, RULES))
    assert f.decisions[0].payload["pending_buys"] == ["S1"]
    f.log.insert(0, {"kind": "order_reject", "decision_id": pending["decision_id"], "conid": 1, "payload": {}})
    assert asyncio.run(risk_mod.pre_trade(check, RULES))["approved"]


def test_pre_trade_vetoes_in_risk_off(fake):
    fake(Fake([held(2, 30_000)], nav=100_000, peak=125_000))
    with pytest.raises(Rejected, match="portfolio_drawdown"):
        asyncio.run(risk_mod.pre_trade(msg(MessageType.PRE_TRADE_CHECK, {"order": order(2, 1), "price": 100}), RULES))
