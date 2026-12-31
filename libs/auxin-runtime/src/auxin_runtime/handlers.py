"""What each agent does with an incoming A2A message. Result dict = the task's artifact."""
import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from auxin_a2a.client import send, task_summary
from auxin_a2a.server import Handler, Incoming, Rejected
from auxin_schemas.domain import (
    DecisionOutcome, Holding, IdeaReject, Instrument, LessonDraft, MarketScanResult, Order, PMDecision,
    Proposal, ProposalReject, ReviewRequest, ReviewResult, parse_idea,
)
from auxin_schemas.knowledge import DecisionKind, DecisionRecord, FeedbackRequest, Lesson
from auxin_schemas.metadata import MessageType
from auxin_schemas.task import TaskState

from auxin_runtime.descriptor import AgentDescriptor, build_options, require_subscription_auth
from auxin_runtime.execution import execute, execute_pending
from auxin_runtime.ibkr import read_tools
from auxin_runtime.risk import risk
from auxin_runtime.knowledge import apply_feedback, get_decisions, knowledge_url, record_decision, record_lesson
from auxin_schemas.rules import (
    OPEN_ORDER_QUERY, Cooldown, GateReject, active_cooldowns, check_revisit, pending_buys, precheck_idea, size_buy,
    size_sell,
)
from auxin_runtime.runner import run_task, token_usage

log = logging.getLogger("auxin.runtime")


def _prompt(agent_dir: Path, name: str, payload: dict) -> str:
    template = (agent_dir / "prompts" / f"{name}.md").read_text()
    return f"{template}\n\n```json\n{json.dumps(payload, indent=2, ensure_ascii=False)}\n```\n"


def _ctx(msg: Incoming) -> dict:
    return {"correlation_id": msg.meta.correlation_id, "trace_id": msg.meta.trace_id, "task_id": msg.task_id}


def _rules(agent_dir: Path) -> dict:
    return yaml.safe_load(Path(os.environ.get("AUXIN_RULES_FILE", agent_dir / "portfolio-rules.yaml")).read_text())


async def _cooldowns(rules: dict, conid: int | None = None) -> dict[int, Cooldown]:
    """The running cooldowns (of one conid, if given) from the decision log; none without the knowledge service."""
    if knowledge_url() is None:
        return {}
    rows = await get_decisions(kind=[DecisionKind.IDEA_REJECT.value], conid=conid,
                               days=rules["rejections"]["revisit"]["repeat_cooldown_days"], limit=500)
    return active_cooldowns(rows, rules, datetime.now(timezone.utc))


async def _pending_buys() -> list[dict]:
    """The BUY orders not filled yet, from the decision log; none without the knowledge service."""
    return pending_buys(await get_decisions(**OPEN_ORDER_QUERY)) if knowledge_url() else []


def _cooldown_note(cooldowns: dict[int, Cooldown]) -> str:
    """The instruments in cooldown, appended to the scan prompt, so Research need not rely on a tool call."""
    if not cooldowns:
        return ""
    listed = [c.as_prompt() for c in sorted(cooldowns.values(), key=lambda c: c.rejected_at, reverse=True)]
    return (
        "\n\n## Instruments in cooldown\n"
        "The Portfolio Manager rejected these on the merits recently. Propose one again only if something material "
        "changed since the rejection that answers its reason or `reconsider_if`. Then fill the idea's `revisit`: "
        "`rejected_idea_id` exactly as listed, `what_changed`, and at least `min_new_sources` sources published after "
        "`rejected_on`. Without that the runtime drops the idea before it reaches the Portfolio Manager.\n\n"
        f"```json\n{json.dumps(listed, indent=2, ensure_ascii=False)}\n```\n"
    )


def feedback_note(items: list[dict]) -> str:
    """The human's active feedback for this kind of task, appended to the prompt, so it never depends on a tool call."""
    if not items:
        return ""
    listed = [{"given_on": i["created_at"][:10], "feedback": i["text"],
               "applies_to": f"only {i.get('symbol') or 'the instrument'} (conid {i['conid']})"
               if i["scope"] == "instrument" else "every task of this kind",
               "written_about": " ".join(filter(None, [i.get("symbol"), i["source_kind"]]))
               + (f": {i['source_summary']}" if i.get("source_summary") else "")} for i in items]
    return (
        "\n\n## Feedback from the CEO (human)\n"
        "The human at the top of the organization reviewed your earlier work on this kind of task and left the "
        "corrections below. They are standing instructions: before you finish, go through them one by one and follow "
        "every one that fits the case at hand (`applies_to` is its scope). If two contradict each other, the later "
        "one wins. They do not relax the portfolio rules, the evidence requirements or the output format. "
        "`written_about` is only context: the earlier output the feedback was written on, not today's case. "
        "Where a feedback changed your result, or you could not follow it, say so in a short clause of your rationale "
        "(or of the lesson).\n\n"
        f"```json\n{json.dumps(listed, indent=2, ensure_ascii=False)}\n```\n"
    )


async def _feedback(desc: AgentDescriptor, msg: Incoming, conid: int | None = None) -> str:
    """The prompt block with the human's feedback for this task; the knowledge service records what the task got."""
    return feedback_note(await apply_feedback(
        FeedbackRequest(agent=desc.name, task_type=msg.meta.type, task_id=msg.task_id, conid=conid)))


def _bucket_definitions(agent_dir: Path) -> str:
    """The bucket table and its rules: the `## Buckets` section of the PM's risk-bucket skill (the one yardstick),
    copied into the Research image as risk-buckets.md."""
    text = Path(os.environ.get("AUXIN_RISK_BUCKETS_FILE", agent_dir / "risk-buckets.md")).read_text()
    section = text.split("## Buckets", 1)[1]
    return section.split("\n## ", 1)[0].strip()


def scan_bucket(payload: dict, rules: dict) -> int | None:
    """The scan's optional risk-bucket focus (`risk_bucket` in the scan_trigger payload): one of the rule file's
    buckets, or None for an unfocused scan."""
    bucket = payload.get("risk_bucket")
    if bucket is None:
        return None
    if isinstance(bucket, float) and bucket.is_integer():
        bucket = int(bucket)  # the A2A payload (protobuf Struct) carries every number as a float
    if isinstance(bucket, bool) or not isinstance(bucket, int) or bucket not in rules["risk_bucket"]["buckets"]:
        raise Rejected(f"risk_bucket must be one of {sorted(rules['risk_bucket']['buckets'])}, got {bucket!r}")
    return bucket


def bucket_focus_note(bucket: int | None, rules: dict, definitions: str) -> str:
    """The focus block appended to the scan prompt when the scan was started for one risk bucket."""
    if bucket is None:
        return ""
    name = rules["risk_bucket"]["buckets"][bucket]["name"]
    return (
        f"\n\n## Risk-bucket focus: bucket {bucket} ({name})\n"
        f"This scan looks for candidates in risk bucket {bucket} only. The market view stays a full market view; "
        f"only the ideas are focused. Propose only instruments that, by the definitions below, belong in bucket "
        f"{bucket}; when an instrument sits on the border, the riskier bucket counts, so leave it out if that is not "
        f"{bucket}. Name the bucket and the one or two facts that put the instrument there in the rationale. "
        f"The quota still holds (2-3 ideas): every bucket has candidates, so widen the search inside the bucket "
        f"instead of reaching into another one. The Portfolio Manager classifies every idea again with the same "
        f"definitions.\n\n{definitions}\n"
    )


async def _llm(desc: AgentDescriptor, prompt: str, options, model, msg: Incoming):
    record = await run_task(desc.name, prompt, options, model, task_id=msg.task_id, trace_id=msg.meta.trace_id)
    if record.state is not TaskState.COMPLETED:
        raise RuntimeError(record.error)
    return model.model_validate(record.output), {"cost_usd": record.cost_usd, "num_turns": record.num_turns,
                                                 "tokens": token_usage(record.usage)}


def research(desc: AgentDescriptor, agent_dir: Path) -> Handler:
    """Ideas and reviews; the PM challenges the ideas (2026-10-26). scan_trigger: market scan -> every idea recorded
    in the decision log, then handed to the PM as its own task, one after the other; review_request: re-evaluate one
    open position -> HOLD / REDUCE / CLOSE back to the PM (the task's artifact); decision_outcome: a closed position's
    result -> lesson (lessons table). The runtime writes everything to the knowledge base."""
    require_subscription_auth()
    scan_options = build_options(desc, agent_dir, MarketScanResult.model_json_schema())
    review_options = build_options(desc, agent_dir, ReviewResult.model_json_schema())
    lesson_options = build_options(desc, agent_dir, LessonDraft.model_json_schema())
    rules = _rules(agent_dir)

    async def lesson(msg: Incoming) -> dict:
        outcome = DecisionOutcome.model_validate(msg.payload)
        prompt = _prompt(agent_dir, "outcome", msg.payload) + await _feedback(desc, msg, outcome.conid)
        out, usage = await _llm(desc, prompt, lesson_options, LessonDraft, msg)
        written = await record_lesson(Lesson(
            id=uuid.uuid5(outcome.decision_id, "lesson"), agent=desc.name, lesson=out.lesson,
            decision_id=outcome.decision_id, conid=outcome.conid, symbol=outcome.symbol,
            return_pct=outcome.return_pct, task_id=msg.task_id))
        return {"lesson": out.lesson, "created": written.created if written else None, **usage}

    async def review(msg: Incoming) -> dict:
        request = ReviewRequest.model_validate(msg.payload)
        inst = request.holding.instrument
        prompt = _prompt(agent_dir, "review", msg.payload) + await _feedback(desc, msg, inst.conid)
        out, usage = await _llm(desc, prompt, review_options, ReviewResult, msg)
        out = out.model_copy(update={"conid": inst.conid})
        await record_decision(DecisionRecord(
            id=uuid.uuid5(uuid.NAMESPACE_URL, f"review/{msg.task_id}"), kind=DecisionKind.REVIEW, agent=desc.name,
            summary=f"{out.recommendation}"
                    f"{f' to {out.target_weight_pct:g}%' if out.recommendation == 'REDUCE' else ''}: {out.rationale}",
            conid=inst.conid, symbol=inst.symbol, payload=out.model_dump(mode="json") | usage,
            snapshot=request.holding.model_dump(mode="json"), **_ctx(msg)))
        return {"review": out.model_dump(mode="json"), **usage}

    async def scan(msg: Incoming) -> dict:
        """The scan; an idea for an instrument in cooldown without a valid `revisit` is dropped (not recorded, listed
        under `skipped`); every other idea is recorded in the decision log before it goes to the PM."""
        trigger = msg.payload.get("trigger", "scan")
        bucket = scan_bucket(msg.payload, rules)
        cooldowns = await _cooldowns(rules)
        prompt = ((agent_dir / "prompts" / f"{trigger}.md").read_text() + _cooldown_note(cooldowns)
                  + (bucket_focus_note(bucket, rules, _bucket_definitions(agent_dir)) if bucket else "")
                  + await _feedback(desc, msg))
        record = await run_task(desc.name, prompt, scan_options, MarketScanResult, task_id=msg.task_id,
                                trace_id=msg.meta.trace_id)
        if record.state is not TaskState.COMPLETED:
            raise RuntimeError(record.error)
        result = MarketScanResult.model_validate(record.output)

        handoffs, skipped = [], []
        for idea in result.ideas:
            inst = idea.instrument
            why = check_revisit(idea, cooldowns.get(inst.conid) if inst.conid else None)
            if why:
                log.info(json.dumps({"event": "idea_skipped", "symbol": inst.symbol, "conid": inst.conid,
                                     "reason": why, **_ctx(msg)}))
                skipped.append({"symbol": inst.symbol, "conid": inst.conid, "reason": f"cooldown: {why}"})
                continue
            await record_decision(DecisionRecord(
                id=idea.idea_id, kind=DecisionKind.IDEA, agent=desc.name, summary=idea.thesis,
                conid=idea.instrument.conid, symbol=idea.instrument.symbol, idea_id=idea.idea_id,
                payload=idea.model_dump(mode="json"), **_ctx(msg)))
            task = await send(
                sender=desc.name, recipient="portfolio-manager", type=MessageType.IDEA,
                subject=f"Idea: {idea.instrument.symbol}", payload=idea.model_dump(mode="json"), task_id=msg.task_id,
                correlation_id=msg.meta.correlation_id, trace_id=msg.meta.trace_id, reference_task_ids=[msg.task_id],
            )
            handoffs.append({"symbol": idea.instrument.symbol, **task_summary(task)})
        return {"scan": record.output, "risk_bucket": bucket, "cost_usd": record.cost_usd, "num_turns": record.num_turns,
                "tokens": token_usage(record.usage),
                "handoffs": handoffs, "skipped": skipped}

    async def handle(msg: Incoming) -> dict:
        if msg.meta.type == MessageType.SCAN_TRIGGER:
            return await scan(msg)
        if msg.meta.type == MessageType.REVIEW_REQUEST:
            return await review(msg)
        return await lesson(msg)

    return handle


async def _portfolio(conid: int) -> dict:
    """Account, positions (with industry and ETF flag), and the proposed instrument's contract and price."""
    account, positions = await read_tools([("get_account_summary", {}), ("get_positions", {})])
    held = [p for p in positions if float(p.get("quantity") or 0) != 0]
    contracts = await read_tools([("get_contract", {"conid": c}) for c in [conid, *(p["conid"] for p in held)]]
                                 + [("get_price", {"conid": conid})])
    *details, price = contracts
    by_conid = {d["conid"]: d for d in details}

    def asset_class(d: dict) -> str:
        return "etf" if d.get("stock_type") == "ETF" else "stock"

    holdings = [{"conid": p["conid"], "symbol": p.get("symbol"), "quantity": float(p["quantity"]),
                 "market_value": float(p.get("market_value") or 0), "industry": by_conid[p["conid"]].get("industry"),
                 "asset_class": asset_class(by_conid[p["conid"]])} for p in held]
    return {"account": account, "holdings": holdings, "contract": by_conid[conid], "price": price,
            "asset_class": asset_class(by_conid[conid])}


def portfolio_manager(desc: AgentDescriptor, agent_dir: Path) -> Handler:
    """idea (from Research, or entered by hand on the dashboard): deterministic pre-gate -> challenge and investment judgement (LLM: REJECT, or BUY with
    the proposal it built) -> deterministic rule gate and sizing -> order to Execution."""
    require_subscription_auth()
    options = build_options(desc, agent_dir, PMDecision.model_json_schema())
    rules = _rules(agent_dir)
    # Sizing until the order is in the log, one idea at a time: a manual idea can run next to the scan's ideas, and
    # both would be sized on the same cash.
    sizing_lock = asyncio.Lock()

    async def handle(msg: Incoming) -> dict:
        if msg.meta.type == MessageType.REVIEW_TRIGGER:
            return await daily_review(desc, msg)
        if msg.meta.type == MessageType.REVIEW_RESULT:
            return await manual_review(desc, msg)
        idea = parse_idea(msg.payload)

        async def reject_idea(reason: str, rule: str | None, payload: dict, snapshot: dict | None = None) -> None:
            body = IdeaReject(idea_id=idea.idea_id, reason=reason)
            await record_decision(DecisionRecord(
                id=uuid.uuid5(idea.idea_id, "idea_reject"), kind=DecisionKind.IDEA_REJECT, agent=desc.name,
                summary=reason, payload=body.model_dump(mode="json") | {"rule": rule} | payload, snapshot=snapshot,
                conid=idea.instrument.conid, symbol=idea.instrument.symbol, idea_id=idea.idea_id, **_ctx(msg)))
            raise Rejected(f"idea_reject {idea.instrument.symbol}{f' ({rule})' if rule else ''}: {reason}")

        # Pre-gate on what the portfolio already says, before the (costly) challenge.
        account, positions = await read_tools([("get_account_summary", {}), ("get_positions", {})])
        try:
            precheck_idea(idea, rules, base_currency=account["currency"],
                          held_conids={p["conid"] for p in positions if float(p.get("quantity") or 0) != 0},
                          pending_conids={p["conid"] for p in await _pending_buys()})
        except GateReject as exc:
            await reject_idea(f"pre-check: {exc.reason}", exc.rule, {}, {"account": account, "positions": positions})

        # The instrument's running cooldown (latest thesis rejection, its reason and reconsider_if), so the challenge
        # can judge whether a revisit (or a manual idea) answers it.
        conid = idea.instrument.conid
        cooldown = (await _cooldowns(rules, conid)).get(conid) if conid else None
        payload = msg.payload | ({"prior_rejection": cooldown.as_prompt()} if cooldown else {})
        prompt = _prompt(agent_dir, "idea", payload) + await _feedback(desc, msg, conid)
        out, usage = await _llm(desc, prompt, options, PMDecision, msg)
        if out.decision == "REJECT":
            await reject_idea(out.rationale, None, {"risk_bucket": out.risk_bucket,
                                                    "reject_basis": out.reject_basis or "thesis",
                                                    "reconsider_if": out.reconsider_if, **usage})

        proposal = Proposal(idea_id=idea.idea_id, **out.proposal.model_dump())
        inst = proposal.instrument
        ref = {"conid": inst.conid, "symbol": inst.symbol, "idea_id": proposal.idea_id, **_ctx(msg)}
        await record_decision(DecisionRecord(
            id=proposal.proposal_id, kind=DecisionKind.PROPOSAL, agent=desc.name, summary=proposal.thesis,
            payload=proposal.model_dump(mode="json") | {"case": out.rationale, "risk_bucket": out.risk_bucket}, **ref))

        async def reject(reason: str, rule: str | None, snapshot: dict | None = None) -> None:
            body = ProposalReject(proposal_id=proposal.proposal_id, reason=reason, rule=rule)
            await record_decision(DecisionRecord(
                id=uuid.uuid5(proposal.proposal_id, "proposal_reject"), kind=DecisionKind.PROPOSAL_REJECT,
                agent=desc.name, summary=reason, payload=body.model_dump(mode="json") | usage, snapshot=snapshot,
                **ref))
            raise Rejected(f"proposal_reject {inst.symbol}{f' ({rule})' if rule else ''}: {reason}")

        async with sizing_lock:
            snapshot = await _portfolio(inst.conid)
            buckets = await _risk_buckets([h["conid"] for h in snapshot["holdings"]])
            for h in snapshot["holdings"]:
                h["risk_bucket"] = buckets.get(h["conid"])
            snapshot["pending_buys"] = await _pending_buys()
            account, quote = snapshot["account"], snapshot["price"]
            price = None if quote.get("stale") else quote.get("ask") or quote.get("last")
            if not price:
                # Closed market: size on the last daily close; Execution needs a live quote to place the order anyway.
                bars = {"conid": inst.conid, "duration": "1 W", "bar_size": "1 day"}
                (history,) = await read_tools([("get_history", bars)])
                price = history["bars"][-1][4] if history.get("bars") else None
                snapshot["price_source"] = "last_close"
            if not price:
                await reject(f"no price for {inst.symbol}: {quote}", "require_market_price", snapshot)
            try:
                quantity, sizing = size_buy(
                    proposal.model_copy(update={
                        "instrument": inst.model_copy(update={"asset_class": snapshot["asset_class"]})}),
                    rules, nav=float(account["net_liquidation"]),
                    cash=min(float(account["total_cash_value"]), float(account.get("available_funds") or 0)),
                    base_currency=account["currency"], price=float(price),
                    industry=snapshot["contract"].get("industry"),
                    holdings=snapshot["holdings"], risk_bucket=out.risk_bucket, pending=snapshot["pending_buys"],
                )
            except GateReject as exc:
                await reject(f"PM approved, rule gate rejected: {exc.reason}", exc.rule, snapshot)

            order = Order(decision_id=uuid.uuid4(), instrument=inst, side="BUY", quantity=quantity)
            # Pre-trade risk check (Risk veto, Mihály 2026-12-01), before the order is recorded: a vetoed order must never
            # reach the log, or execute_pending would place it. No answer from Risk = no BUY (fail closed).
            check = task_summary(await send(
                sender=desc.name, recipient="risk", type=MessageType.PRE_TRADE_CHECK,
                subject=f"Pre-trade: BUY {quantity} {inst.symbol}",
                payload={"order": order.model_dump(mode="json"), "price": float(price), "idea_id": str(proposal.idea_id),
                         "proposal_id": str(proposal.proposal_id)},
                task_id=msg.task_id, correlation_id=msg.meta.correlation_id, trace_id=msg.meta.trace_id,
                reference_task_ids=[msg.task_id]))
            if check["state"] == TaskState.REJECTED.value:  # Risk recorded the risk_reject itself
                raise Rejected(" ".join(check["status_message"]) or f"risk_reject {inst.symbol}")
            if check["state"] != TaskState.COMPLETED.value:
                await reject(f"PM approved, no pre-trade risk approval ({check['state']}: "
                             f"{' '.join(check['status_message'])[:200]})", "risk_check_failed", snapshot)
            sizing["risk"] = check["artifacts"][0].get("post_trade") if check["artifacts"] else None
            await record_decision(DecisionRecord(
                id=order.order_id, kind=DecisionKind.ORDER, agent=desc.name, decision_id=order.decision_id,
                summary=f"BUY {quantity} {inst.symbol} (~{sizing['order_value']} {inst.currency}, "
                        f"risk bucket {out.risk_bucket}): {out.rationale}",
                payload={"order": order.model_dump(mode="json"), "proposal_id": str(proposal.proposal_id),
                         "rationale": out.rationale, "risk_bucket": out.risk_bucket, "sizing": sizing, **usage},
                snapshot=snapshot, **ref))
        task = await send(
            sender=desc.name, recipient="execution", type=MessageType.ORDER,
            subject=f"Order: BUY {quantity} {inst.symbol}", payload=order.model_dump(mode="json"),
            task_id=msg.task_id, correlation_id=msg.meta.correlation_id, trace_id=msg.meta.trace_id,
            reference_task_ids=[msg.task_id],
        )
        return {"decision": out.decision, "rationale": out.rationale, "risk_bucket": out.risk_bucket, "order": order.model_dump(mode="json"),
                "sizing": sizing, **usage, "execution": task_summary(task)}

    return handle


async def _risk_buckets(conids: list[int]) -> dict[int, int]:
    """The PM's risk bucket per held instrument: the one recorded with its latest BUY order in the decision log.
    Positions bought before the bucket rule (or outside Auxin) have none and are left out."""
    buckets = {}
    for conid in conids:
        rows = await get_decisions(conid=conid, kind=[DecisionKind.ORDER.value], days=400, limit=50)
        bucket = next((r["payload"].get("risk_bucket") for r in rows
                       if r["payload"].get("order", {}).get("side") == "BUY" and r["payload"].get("risk_bucket")), None)
        if bucket:
            buckets[conid] = bucket
    return buckets


async def _holdings() -> tuple[dict, list[Holding]]:
    """Account summary and the open positions as review inputs (instrument details from IBKR contracts). Whole shares
    only: a fraction is left out, so a position under one share is not reviewed or sold."""
    account, positions = await read_tools([("get_account_summary", {}), ("get_positions", {})])
    held = [p for p in positions if float(p.get("quantity") or 0) >= 1]
    contracts = await read_tools([("get_contract", {"conid": p["conid"]}) for p in held]) if held else []
    nav = float(account["net_liquidation"])
    holdings = []
    for p, c in zip(held, contracts, strict=True):
        instrument = Instrument(
            conid=p["conid"], symbol=c.get("symbol") or p["symbol"],
            exchange=c.get("primary_exchange") or c.get("exchange") or "SMART", currency=c.get("currency") or p["currency"],
            asset_class="etf" if c.get("stock_type") == "ETF" else "stock", industry=c.get("industry"))
        value = float(p.get("market_value") or 0)
        holdings.append(Holding(
            instrument=instrument, quantity=int(float(p["quantity"])), avg_cost=float(p.get("avg_cost") or 0),
            market_price=float(p["market_price"]), market_value=value, weight_pct=round(value / nav * 100, 2),
            unrealized_pnl=p.get("unrealized_pnl")))
    return account, holdings


async def _entry(conid: int) -> dict | None:
    """The latest BUY proposal and order for the instrument from the decision log (the thesis being reviewed)."""
    rows = await get_decisions(conid=conid, kind=[DecisionKind.PROPOSAL.value, DecisionKind.ORDER.value],
                               days=400, limit=50)
    proposal = next((r for r in rows if r["kind"] == DecisionKind.PROPOSAL.value), None)
    order = next((r for r in rows if r["kind"] == DecisionKind.ORDER.value
                  and r["payload"].get("order", {}).get("side") == "BUY"), None)
    if not proposal and not order:
        return None
    return {"proposal": proposal and {"created_at": proposal["created_at"], **proposal["payload"]},
            "order": order and {"created_at": order["created_at"], "summary": order["summary"],
                                "sizing": order["payload"].get("sizing")}}


async def _risk_alerts(conid: int) -> list[dict]:
    """The Risk function's alerts on the position from the last day (its 15:00 run precedes the 15:30 review)."""
    rows = await get_decisions(conid=conid, kind=[DecisionKind.RISK_ALERT.value], days=1, limit=20)
    return [{"created_at": r["created_at"], "summary": r["summary"], **r["payload"]} for r in rows]


async def _sell_after_review(desc: AgentDescriptor, msg: Incoming, review: ReviewResult, holding: Holding,
                             account: dict, holdings: list[Holding], send_ctx: dict) -> dict:
    """REDUCE / CLOSE -> deterministic SELL sizing -> order record -> Execution (HOLD / no room: no order)."""
    inst, nav = holding.instrument, float(account["net_liquidation"])
    quantity, sizing = size_sell(review, holding, nav=nav, price=holding.market_price)
    item = {"recommendation": review.recommendation, "sizing": sizing}
    if quantity < 1:
        return item
    order = Order(decision_id=uuid.uuid4(), instrument=inst, side="SELL", quantity=quantity)
    await record_decision(DecisionRecord(
        id=order.order_id, kind=DecisionKind.ORDER, agent=desc.name, decision_id=order.decision_id,
        summary=f"SELL {quantity} {inst.symbol} (~{sizing['order_value']} {inst.currency}, {review.recommendation}): "
                f"{review.rationale}",
        conid=inst.conid, symbol=inst.symbol,
        payload={"order": order.model_dump(mode="json"), "review": review.model_dump(mode="json"),
                 "sizing": sizing},
        snapshot={"account": account, "holdings": [h.model_dump(mode="json") for h in holdings]}, **_ctx(msg)))
    item["execution"] = task_summary(await send(
        sender=desc.name, recipient="execution", type=MessageType.ORDER,
        subject=f"Order: SELL {quantity} {inst.symbol}", payload=order.model_dump(mode="json"), **send_ctx))
    return item


async def manual_review(desc: AgentDescriptor, msg: Incoming) -> dict:
    """review_result entered by hand on the dashboard, or a forced reduction by Risk (already in the decision log as a
    `review`): the same deterministic SELL sizing and order as after Research's review, for the one position. No LLM
    call, so the PM cannot block it."""
    review = ReviewResult.model_validate(msg.payload)
    account, holdings = await _holdings()
    holding = next((h for h in holdings if h.instrument.conid == review.conid), None)
    if holding is None:
        raise Rejected(f"no open position of at least one whole share with conid {review.conid}")
    send_ctx = {"task_id": msg.task_id, "correlation_id": msg.meta.correlation_id, "trace_id": msg.meta.trace_id,
                "reference_task_ids": [msg.task_id]}
    return {"symbol": holding.instrument.symbol, "weight_pct": holding.weight_pct,
            **await _sell_after_review(desc, msg, review, holding, account, holdings, send_ctx)}


async def daily_review(desc: AgentDescriptor, msg: Incoming) -> dict:
    """review_trigger (15:30): place the pending orders, then one Research review per open position, one after
    the other; REDUCE / CLOSE -> deterministic SELL sizing -> order to Execution (decision 6.4: no PM LLM call).
    With `payload.conid` (manual trigger from the dashboard) only that one position is reviewed, and the pending
    orders are left alone."""
    only = msg.payload.get("conid")
    send_ctx = {"task_id": msg.task_id, "correlation_id": msg.meta.correlation_id, "trace_id": msg.meta.trace_id,
                "reference_task_ids": [msg.task_id]}
    pending = None if only else task_summary(await send(
        sender=desc.name, recipient="execution", type=MessageType.EXECUTE_PENDING,
        subject="Execute pending orders (daily review)", payload={}, **send_ctx))
    account, holdings = await _holdings()
    nav = float(account["net_liquidation"])
    results = []
    for holding in holdings:
        if only and holding.instrument.conid != int(only):
            continue
        inst = holding.instrument
        request = ReviewRequest(holding=holding, entry=await _entry(inst.conid),
                                risk_alerts=await _risk_alerts(inst.conid))
        task = task_summary(await send(
            sender=desc.name, recipient="research", type=MessageType.REVIEW_REQUEST,
            subject=f"Review: {inst.symbol} ({holding.weight_pct:g}% NAV)", payload=request.model_dump(mode="json"),
            **send_ctx))
        item = {"symbol": inst.symbol, "weight_pct": holding.weight_pct, "research": task}
        results.append(item)
        if task["state"] != "TASK_STATE_COMPLETED" or not task["artifacts"]:
            continue  # a failed review leaves the position as it is; the task store has the error
        review = ReviewResult.model_validate(task["artifacts"][0]["review"])
        item |= await _sell_after_review(desc, msg, review, holding, account, holdings, send_ctx)
    return {"execute_pending": pending, "nav": nav, "positions": results}


def execution(desc: AgentDescriptor, agent_dir: Path) -> Handler:
    """order: deterministic verify and placement; execute_pending: the pending / submitted orders."""

    async def handle(msg: Incoming) -> dict:
        if msg.meta.type == MessageType.EXECUTE_PENDING:
            return await execute_pending(_ctx(msg))
        return await execute(Order.model_validate(msg.payload), _ctx(msg))

    return handle


HANDLERS = {
    "research": research,
    "portfolio-manager": portfolio_manager,
    "execution": execution,
    "risk": risk,
}
