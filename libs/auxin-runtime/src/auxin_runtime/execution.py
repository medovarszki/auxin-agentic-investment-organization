"""Execution: deterministic, no LLM. The only Auxin component with access to ibkrfacade's order endpoint.

verify (paper account, matches the PM decision in the decision log, a SELL not above the held quantity minus the
working SELL orders) -> market open? -> POST /order (MKT, DAY, client_order_id = decision_id) -> status checks for up
to 30 s -> fill. A closed market leaves the order pending in the log;
`execute_pending` (15:30 run, until then make execute-pending) places it and follows up submitted orders.
A broker outage is not a rejection: the order stays pending the same way.
"""
import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from auxin_a2a.server import Rejected
from auxin_schemas.domain import Fill, Order, OrderReject, OrderRejectReason, is_paper_account
from auxin_schemas.knowledge import DecisionKind, DecisionRecord

from auxin_runtime.knowledge import get_decisions, record_decision

log = logging.getLogger("auxin.execution")

AGENT = "execution"
FACADE_URL = os.environ.get("IBKRFACADE_URL", "http://ibkrfacade:8082/ibkr").rstrip("/")
FINAL_KINDS = (DecisionKind.FILL.value, DecisionKind.ORDER_REJECT.value)
STATUS_CHECK_DELAY_S = 5
STATUS_CHECKS = 6


def _facade() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=FACADE_URL, timeout=httpx.Timeout(30.0), trust_env=False)


@dataclass(frozen=True)
class Services:
    """What Execution needs from outside; the tests pass a fake broker and an in-memory decision log."""

    broker: Callable[[], httpx.AsyncClient] = _facade
    get_decisions: Callable[..., Awaitable[list[dict]]] = get_decisions
    record_decision: Callable[[DecisionRecord], Awaitable[Any]] = record_decision
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    placing: asyncio.Lock = field(default_factory=asyncio.Lock)


LIVE = Services()


class BrokerUnavailable(RuntimeError):
    """The broker gave no usable answer (connection error, 5xx, account type not known yet). Says nothing about the
    order: no order_reject is recorded, the task ends FAILED and the next execute_pending tries again."""


async def _call(http: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        response = await http.request(method, path, **kwargs)
    except httpx.TransportError as exc:
        raise BrokerUnavailable(f"{method} {path}: {type(exc).__name__} {exc}".strip()) from exc
    if response.status_code >= 500:
        raise BrokerUnavailable(f"{method} {path}: HTTP {response.status_code} {response.text[:300]}")
    return response


async def _get(http: httpx.AsyncClient, path: str, **params) -> Any:
    response = await _call(http, "GET", path, params=params)
    if response.status_code != 200:
        raise BrokerUnavailable(f"GET {path}: HTTP {response.status_code} {response.text[:300]}")
    return response.json()


def _event_id(decision_id: uuid.UUID, kind: DecisionKind) -> uuid.UUID:
    """Deterministic id per (decision, event kind): recording the same event twice is a no-op."""
    return uuid.uuid5(decision_id, kind.value)


async def _record(svc: Services, order: Order, kind: DecisionKind, summary: str, payload: dict, ctx: dict) -> None:
    await svc.record_decision(DecisionRecord(
        id=_event_id(order.decision_id, kind), kind=kind, agent=AGENT, summary=summary,
        conid=order.instrument.conid, symbol=order.instrument.symbol, decision_id=order.decision_id,
        idea_id=ctx.get("idea_id"), payload=payload, correlation_id=ctx.get("correlation_id"),
        trace_id=ctx.get("trace_id"), task_id=ctx.get("task_id"),
    ))


async def _reject(svc: Services, order: Order, reason: OrderRejectReason, detail: str, ctx: dict) -> None:
    reject = OrderReject(order_id=order.order_id, reason=reason, detail=detail)
    await _record(svc, order, DecisionKind.ORDER_REJECT, f"{reason}: {detail}", reject.model_dump(mode="json"), ctx)
    log.info(json.dumps({"event": "order_rejected", "decision_id": str(order.decision_id), "reason": reason,
                         "detail": detail}))


async def _log_entries(svc: Services, order: Order) -> tuple[dict | None, set[str]]:
    """The PM's order entry for this decision and the kinds already recorded for it."""
    rows = await svc.get_decisions(conid=order.instrument.conid, days=30, limit=200)
    mine = [r for r in rows if r.get("decision_id") == str(order.decision_id)]
    entry = next((r for r in mine if r["kind"] == DecisionKind.ORDER.value), None)
    return entry, {r["kind"] for r in mine}


async def _verify(http: httpx.AsyncClient, order: Order, entry: dict | None) -> tuple[OrderRejectReason, str] | None:
    account = await _get(http, "/account/summary")
    if account.get("account_mode") not in ("PAPER", "LIVE"):
        raise BrokerUnavailable(f"account type not known yet: {account.get('account_mode')}")
    if account.get("account_mode") != "PAPER" or not is_paper_account(account.get("account", "")):
        return OrderRejectReason.NOT_PAPER_ACCOUNT, f"account {account.get('account')} {account.get('account_mode')}"
    if entry is None:
        return OrderRejectReason.MISMATCH, "no PM order entry for this decision_id in the decision log"
    logged = Order.model_validate(entry["payload"]["order"])
    if (logged.order_id, logged.instrument.conid, logged.side, logged.quantity) != (
            order.order_id, order.instrument.conid, order.side, order.quantity):
        return OrderRejectReason.MISMATCH, "order differs from the PM decision in the decision log"
    if order.side == "SELL":  # long only: never sell more than held, counting the working SELL orders as sold
        conid = order.instrument.conid
        # Orders first: a SELL that fills between the two reads is then counted twice (rejected), never missed.
        working = sum(float(o.get("remaining_quantity") or 0) for o in await _get(http, "/orders/active")
                      if o.get("conid") == conid and o.get("action") == "SELL")
        held = sum(float(p.get("quantity") or 0) for p in await _get(http, "/positions") if p.get("conid") == conid)
        if order.quantity > held - working:
            reserved = f" - {working:g} in working SELL orders" if working else ""
            return OrderRejectReason.MISMATCH, f"SELL {order.quantity:g} > held {held:g}{reserved} (long only)"
    return None


async def _find(http: httpx.AsyncClient, order: Order) -> dict | None:
    """The broker's order for this decision, if it has one."""
    found = await _get(http, "/orders", client_order_id=order.client_order_id)
    return found[0] if found else None


async def _follow_up(svc: Services, http: httpx.AsyncClient, order: Order, ctx: dict) -> dict:
    """One status check of a submitted order: Filled -> fill; inactive unfilled -> order_reject."""
    state = await _find(http, order)
    if state is None:
        return {"status": "unknown"}
    filled = float(state.get("filled_quantity") or 0)
    if state.get("status") == "Filled" or (filled > 0 and not state.get("active")):
        fill = Fill(
            order_id=order.order_id, ibkr_order_id=state["order_id"], filled_quantity=filled,
            avg_price=state["avg_fill_price"], commission=state.get("commission") or 0.0,
            filled_at=state.get("updated_at") or datetime.now(timezone.utc),
        )
        await _record(svc, order, DecisionKind.FILL,
                      f"{order.side} {filled:g} {order.instrument.symbol} @ {fill.avg_price}",
                      fill.model_dump(mode="json") | {"ibkr": state}, ctx)
        return {"status": "filled", "fill": fill.model_dump(mode="json")}
    if not state.get("active"):
        await _reject(svc, order, OrderRejectReason.CANCELLED, f"IBKR status {state.get('status')} "
                      f"{state.get('error_message') or ''}".strip(), ctx)
        return {"status": "cancelled", "ibkr_status": state.get("status")}
    return {"status": "working", "ibkr_status": state.get("status")}


async def _submitted(svc: Services, order: Order, placed: dict, ctx: dict) -> None:
    await _record(svc, order, DecisionKind.ORDER_SUBMITTED,
                  f"{order.side} {order.quantity:g} {order.instrument.symbol} MKT DAY submitted "
                  f"(IBKR order {placed.get('order_id')}, {placed.get('status')})", placed, ctx)
    log.info(json.dumps({"event": "order_submitted", "decision_id": str(order.decision_id),
                         "ibkr_order_id": placed.get("order_id"), "status": placed.get("status")}))


async def execute(order: Order, ctx: dict, svc: Services = LIVE) -> dict:
    """Handles one order; raises Rejected for an order_reject (the task ends REJECTED) and BrokerUnavailable when the
    broker cannot be reached before the order is placed (FAILED; the order stays pending in the log)."""
    entry, done = await _log_entries(svc, order)
    ctx = {"idea_id": entry.get("idea_id") if entry else None, **ctx}
    async with svc.broker() as http:
        if DecisionKind.FILL.value in done or DecisionKind.ORDER_REJECT.value in done:
            return {"status": "already_final", "decision_id": str(order.decision_id)}
        if DecisionKind.ORDER_SUBMITTED.value in done:
            return await _follow_up(svc, http, order, ctx)

        async with svc.placing:  # verify + send, one order at a time: two SELLs must not pass on the same shares
            placed = await _find(http, order)  # sent by an earlier run whose answer was lost: only follow it up
            if placed is None:
                problem = await _verify(http, order, entry)
                if problem:
                    await _reject(svc, order, *problem, ctx)
                    raise Rejected(f"{problem[0]}: {problem[1]}")
                session = await _get(http, f"/contract/{order.instrument.conid}/session")
                if not session.get("open"):
                    log.info(json.dumps({"event": "order_pending", "decision_id": str(order.decision_id),
                                         "next_open": session.get("next_open")}))
                    return {"status": "pending", "decision_id": str(order.decision_id),
                            "next_open": session.get("next_open")}

                response = await _call(http, "POST", "/order", json={
                    "client_order_id": order.client_order_id, "conid": order.instrument.conid, "action": order.side,
                    "quantity": order.quantity, "order_type": order.order_type, "tif": "DAY",
                })
                if response.status_code not in (200, 201):
                    body = response.text[:300]
                    no_price = response.status_code == 422
                    reason = OrderRejectReason.NO_PRICE if no_price else OrderRejectReason.BROKER_ERROR
                    await _reject(svc, order, reason, f"HTTP {response.status_code} {body}", ctx)
                    raise Rejected(f"{reason}: HTTP {response.status_code} {body}")
                placed = response.json()
            await _submitted(svc, order, placed, ctx)

        for _ in range(STATUS_CHECKS):  # a market order fills in seconds, sometimes in several executions
            await svc.sleep(STATUS_CHECK_DELAY_S)
            try:
                status = await _follow_up(svc, http, order, ctx)
            except BrokerUnavailable as exc:  # the order is out; the next execute_pending follows it up
                status = {"status": "broker_unavailable", "reason": str(exc)}
                continue
            if status["status"] != "working":
                break
        return {"submitted": placed.get("order_id"), **status}


async def execute_pending(ctx: dict, svc: Services = LIVE) -> dict:
    """Places the orders still pending (market was closed) and follows up the submitted ones (last 7 days)."""
    rows = await svc.get_decisions(kind=[DecisionKind.ORDER.value, DecisionKind.ORDER_SUBMITTED.value, *FINAL_KINDS],
                                   days=7, limit=500)
    kinds: dict[str, set[str]] = {}
    for r in rows:
        kinds.setdefault(r["decision_id"], set()).add(r["kind"])
    results = []
    for r in rows:
        if r["kind"] != DecisionKind.ORDER.value or kinds[r["decision_id"]] & set(FINAL_KINDS):
            continue
        order = Order.model_validate(r["payload"]["order"])
        try:
            ids = {"trace_id": r.get("trace_id"), "correlation_id": r.get("correlation_id")}
            result = await execute(order, ctx | ids, svc)
        except Rejected as exc:
            result = {"status": "rejected", "reason": str(exc)}
        except BrokerUnavailable as exc:
            result = {"status": "broker_unavailable", "reason": str(exc)}
        results.append({"symbol": order.instrument.symbol, "decision_id": r["decision_id"], **result})
    return {"orders": results}
