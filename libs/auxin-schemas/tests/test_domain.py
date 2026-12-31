from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from pydantic import ValidationError

from auxin_schemas.domain import Candidate, Instrument, Order, Proposal, ReviewResult, Source, is_paper_account
from auxin_schemas.rules import check_entry

RULES = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "org/rules/portfolio-rules.yaml").read_text()
)
ASML = Instrument(conid=117902840, symbol="ASML", exchange="AEB", currency="EUR", asset_class="stock")
SOURCES = [
    Source(title=f"Source {i}", url=f"https://example.com/{i}", published_at=date(2026, 10, i + 1))
    for i in range(3)
]
CANDIDATES = [
    Candidate(symbol=f"C{i}", lens="narrative" if i % 2 else "oversold_quality", outcome="dropped", reason="weaker")
    for i in range(8)
]


def proposal(**overrides) -> Proposal:
    data = dict(
        idea_id=uuid4(),
        instrument=ASML,
        market_price=100.0,
        target_price=120.0,
        horizon_weeks=26,
        thesis="EUV demand outlasts the cycle",
        risks=["export controls", "cyclical demand", "valuation"],
        sources=SOURCES,
        conviction=4,
        invalidation="Order intake falls two quarters in a row",
    )
    return Proposal(**(data | overrides))


def test_instrument_must_be_unambiguous():
    with pytest.raises(ValidationError):
        Instrument(conid=0, symbol="ASML", exchange="AEB", currency="EUR", asset_class="stock")
    with pytest.raises(ValidationError):
        Instrument(conid=1, symbol="ASML", exchange="AEB", currency="eur", asset_class="stock")
    with pytest.raises(ValidationError):
        Instrument(conid=1, symbol="ASML", exchange="AEB", currency="EUR", asset_class="bond")


def test_upside_and_entry_rules_pass():
    p = proposal()
    assert p.upside_pct == pytest.approx(20.0)
    assert check_entry(p, RULES) == []


def test_upside_below_15_pct_is_a_violation():
    violations = check_entry(proposal(target_price=110.0), RULES)
    assert violations == ["upside 10.0% < 15.0%"]


def test_proposal_needs_three_risks_and_three_sources():
    with pytest.raises(ValidationError):
        proposal(risks=["one", "two"])
    with pytest.raises(ValidationError):
        proposal(sources=SOURCES[:2])


def test_order_is_market_and_uses_decision_id_as_client_order_id():
    decision = uuid4()
    order = Order(decision_id=decision, instrument=ASML, side="BUY", quantity=10)
    assert order.order_type == "MKT"
    assert order.client_order_id == str(decision)
    with pytest.raises(ValidationError):
        Order(decision_id=decision, instrument=ASML, side="SHORT", quantity=10)


@pytest.mark.parametrize("quantity", [0.5, 10.5])
def test_an_order_is_for_whole_shares_only(quantity):
    with pytest.raises(ValidationError):
        Order(decision_id=uuid4(), instrument=ASML, side="SELL", quantity=quantity)
    assert Order(decision_id=uuid4(), instrument=ASML, side="SELL", quantity=10.0).quantity == 10


def test_reduce_requires_target_weight():
    with pytest.raises(ValidationError, match="REDUCE requires"):
        ReviewResult(conid=1, recommendation="REDUCE", rationale="weaker outlook")
    assert ReviewResult(conid=1, recommendation="REDUCE", target_weight_pct=5, rationale="x")


def test_paper_account_check():
    assert is_paper_account("DU1234567")
    assert not is_paper_account("U1234567")


def test_market_scan_result_accepts_unresolved_instrument():
    from auxin_schemas.domain import Idea, InstrumentRef, MarketScanResult, MarketView

    result = MarketScanResult(
        market_view=MarketView(
            summary="Risk appetite returns as rates ease",
            sentiment="risk_on",
            dominant_narratives=["rate cuts", "AI capex"],
            sources=SOURCES[:1],
        ),
        ideas=[
            Idea(
                instrument=InstrumentRef(symbol="ASML", name="ASML Holding", asset_class="stock"),
                thesis="Lithography demand recovers",
                rationale="Order intake up",
                sources=SOURCES[:1],
                research_confidence="medium",
            ),
            Idea(
                instrument=InstrumentRef(symbol="XLV", name="Health Care Select Sector SPDR", asset_class="etf"),
                thesis="Defensive rotation",
                rationale="Rates high",
                sources=SOURCES[:1],
                research_confidence="low",
            ),
        ],
        candidates_considered=CANDIDATES,
    )
    assert result.ideas[0].instrument.conid is None
    assert MarketScanResult.model_json_schema()["required"] == ["market_view", "candidates_considered", "ideas"]


def test_market_scan_result_needs_a_shortlist_and_two_ideas():
    from auxin_schemas.domain import Idea, InstrumentRef, MarketScanResult, MarketView

    view = MarketView(summary="s", sentiment="neutral", dominant_narratives=["n"], sources=SOURCES[:1])
    idea = Idea(instrument=InstrumentRef(symbol="A", name="A", asset_class="stock"), thesis="t", rationale="r",
                sources=SOURCES[:1], research_confidence="high")
    MarketScanResult(market_view=view, candidates_considered=CANDIDATES, ideas=[idea, idea])
    for ideas, candidates in [([], CANDIDATES), ([idea], CANDIDATES), ([idea] * 4, CANDIDATES),
                              ([idea, idea], CANDIDATES[:7])]:
        with pytest.raises(ValidationError):
            MarketScanResult(market_view=view, candidates_considered=candidates, ideas=ideas)
    with pytest.raises(ValidationError):  # a Research idea carries its own confidence
        Idea(instrument=idea.instrument, thesis="t", rationale="r", sources=SOURCES[:1])


def test_risk_bucket_limit_caps_the_buy():
    from auxin_schemas.domain import PMDecision
    from auxin_schemas.rules import GateReject, size_buy

    usd = ASML.model_copy(update={"currency": "USD"})
    p = proposal(instrument=usd, conviction=5)
    held = [{"conid": 1, "market_value": 20_000.0, "industry": "Energy", "asset_class": "stock", "risk_bucket": 4},
            {"conid": 2, "market_value": 30_000.0, "industry": "Energy", "asset_class": "etf", "risk_bucket": None}]
    kwargs = dict(nav=100_000.0, cash=50_000.0, base_currency="USD", price=100.0, industry="Technology", holdings=held)
    # bucket 4 already holds 20% of NAV: only 5% room left; the unclassified position does not count
    quantity, details = size_buy(p, RULES, risk_bucket=4, **kwargs)
    assert (quantity, details["binding_limit"], details["unclassified_holdings"]) == (50, "risk_bucket", [2])
    assert size_buy(p, RULES, risk_bucket=1, **kwargs)[0] == 100
    with pytest.raises(GateReject) as exc:
        size_buy(p, RULES, risk_bucket=4, **kwargs | {"holdings": [held[0] | {"market_value": 25_000.0}]})
    assert exc.value.rule == "risk_bucket"
    with pytest.raises(ValidationError):
        PMDecision(decision="BUY", rationale="x", risk_bucket=5)


def test_pm_buy_needs_a_proposal():
    from auxin_schemas.domain import PMDecision, ProposalBody

    with pytest.raises(ValidationError):
        PMDecision(decision="BUY", rationale="x", risk_bucket=2)
    PMDecision(decision="REJECT", rationale="bucket 2 is full", risk_bucket=2)
    body = ProposalBody.model_validate(proposal().model_dump(exclude={"proposal_id", "idea_id", "action", "created_at"}))
    assert PMDecision(decision="BUY", rationale="x", risk_bucket=2, proposal=body).proposal.target_price == 120.0


def test_pm_precheck_rejects_before_the_llm():
    from auxin_schemas.domain import Idea, InstrumentRef
    from auxin_schemas.rules import GateReject, precheck_idea

    def idea(**ref) -> Idea:
        base = {"symbol": "ASML", "name": "ASML Holding", "asset_class": "stock"}
        return Idea(instrument=InstrumentRef(**base | ref), thesis="t", rationale="r", sources=SOURCES[:1],
                    research_confidence="medium")

    precheck_idea(idea(), RULES, base_currency="USD", held_conids={117902840})  # unresolved: left to the PM
    precheck_idea(idea(conid=1, currency="USD"), RULES, base_currency="USD", held_conids={117902840})
    for ref, rule in [({"currency": "EUR"}, "currency"), ({"conid": 117902840, "currency": "USD"}, "already_held")]:
        with pytest.raises(GateReject) as exc:
            precheck_idea(idea(**ref), RULES, base_currency="USD", held_conids={117902840})
        assert exc.value.rule == rule


def test_manual_idea_needs_no_sources_and_is_told_apart():
    from auxin_schemas.domain import Idea, InstrumentRef, ManualIdea, parse_idea

    ref = InstrumentRef(symbol="NVDA", name="NVIDIA", asset_class="stock", conid=4815747, currency="USD")
    manual = ManualIdea(instrument=ref, thesis="AI capex keeps compounding")
    assert manual.origin == "manual" and manual.sources == [] and manual.rationale == ""
    parsed = parse_idea(manual.model_dump(mode="json"))  # the idea message body as the dashboard sends it
    assert isinstance(parsed, ManualIdea) and parsed.idea_id == manual.idea_id

    research = Idea(instrument=ref, thesis="t", rationale="r", sources=SOURCES[:1],
                    research_confidence="medium")
    assert type(parse_idea(research.model_dump(mode="json"))) is Idea
    with pytest.raises(ValidationError):  # a Research idea still needs a source and a rationale
        parse_idea(research.model_dump(mode="json") | {"sources": []})
    with pytest.raises(ValidationError):
        Idea(instrument=ref, thesis="t", rationale="r", sources=[], research_confidence="medium")


def test_revisit_cooldown():
    from datetime import datetime, timezone

    from auxin_schemas.domain import Idea, InstrumentRef, Revisit
    from auxin_schemas.rules import active_cooldowns, check_revisit

    now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    xle, rejected = 4215217, str(uuid4())

    def reject(day: int, idea_id: str = rejected, **payload) -> dict:
        return {"kind": "idea_reject", "conid": xle, "symbol": "XLE", "idea_id": idea_id, "summary": "binary bet",
                "created_at": datetime(2026, 11, day, 16, tzinfo=timezone.utc).isoformat(),
                "payload": {"reconsider_if": "a fresh Hormuz disruption"} | payload}

    def idea(*days: int, rejected_idea_id: str = rejected) -> Idea:
        ref = InstrumentRef(symbol="XLE", name="Energy Select Sector SPDR", asset_class="etf", conid=xle)
        revisit = Revisit(rejected_idea_id=rejected_idea_id, what_changed="strikes resumed", sources=[
            Source(title=f"s{d}", url=f"https://example.com/{d}", published_at=date(2026, 11, d)) for d in days
        ]) if days else None
        return Idea(instrument=ref, thesis="t", rationale="r", sources=SOURCES[:1], revisit=revisit,
                    research_confidence="medium")

    # a pre-check (rule) or a data-only rejection starts no cooldown; old rows without reject_basis count as thesis
    assert active_cooldowns([reject(11, rule="currency"), reject(11, reject_basis="data")], RULES, now) == {}
    cooldown = active_cooldowns([reject(11)], RULES, now)[xle]
    assert (cooldown.until, cooldown.min_new_sources, cooldown.repeated) == (date(2026, 12, 11), 1, False)
    assert cooldown.as_prompt()["reconsider_if"] == "a fresh Hormuz disruption"
    assert active_cooldowns([reject(11)], RULES, datetime(2026, 12, 12, tzinfo=timezone.utc)) == {}

    assert check_revisit(idea(), None) is None  # not in cooldown
    assert "no revisit" in check_revisit(idea(), cooldown)
    assert "1 needed" in check_revisit(idea(10, 11), cooldown)  # sources from before / the day of the rejection
    assert "latest rejection" in check_revisit(idea(12, rejected_idea_id=str(uuid4())), cooldown)
    assert check_revisit(idea(12), cooldown) is None  # next day, with a new source

    # rejected twice within 60 days: the longer window and two new sources
    repeated = active_cooldowns([reject(11), reject(1, idea_id=str(uuid4()))], RULES, now)[xle]
    assert (repeated.until, repeated.min_new_sources, repeated.rejected_idea_id) == (date(2027, 1, 10), 2, rejected)
    assert "2 needed" in check_revisit(idea(12), repeated)
    assert check_revisit(idea(12, 13), repeated) is None


def test_pm_reject_basis():
    from auxin_schemas.domain import PMDecision

    out = PMDecision(decision="REJECT", rationale="stale quote", risk_bucket=2, reject_basis="data",
                     reconsider_if="a live IBKR quote")
    assert out.reject_basis == "data"
    with pytest.raises(ValidationError):
        PMDecision(decision="REJECT", rationale="x", risk_bucket=2, reject_basis="maybe")
