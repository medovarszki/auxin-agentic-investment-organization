"""Dashboard: a JSON API and one static page (localhost only).

Postgres in read-only sessions (`default_transaction_read_only=on`: any write fails), the shared role (decision
7.); the portfolio live from the IBKR MCP server's read tools, no mirror table (decision 7.). Its two actions,
both on a PAPER account only and one flow at a time: a scan_trigger to Research, like `make scan`
(2026-10-30), and a manually entered idea (2026-10-31): recorded in the decision log through the knowledge
REST, then sent to the Portfolio Manager like a Research idea. The live view follows both from the task store, the
decision log and the agents' activity steps. The human's feedback on an agent's step (2026-12-30) also goes
through the knowledge REST; it starts no flow, the agent gets it with its next task of the same type. So do the
scheduler's job times (days, on/off), which the scheduler picks up by itself.
"""
import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from auxin_a2a.client import new_trace_id, send, task_summary
from auxin_a2a.store import database_url
from auxin_runtime.ibkr import read_tools
from auxin_runtime.knowledge import record_decision, record_feedback, set_feedback_active, set_schedule
from auxin_schemas.domain import InstrumentRef, ManualIdea, ReviewResult
from auxin_schemas.knowledge import DecisionKind, DecisionRecord, Feedback, FeedbackActive
from auxin_schemas.metadata import MessageType
from auxin_schemas.portfolio import portfolio_stats, realized_pnl, return_attribution
from auxin_schemas.risk import backtest, breach_ages, breach_key
from auxin_schemas.schedule import DEFAULT_SCHEDULE, TIMEZONE, Job, JobSchedule, effective_schedule, next_run
from auxin_schemas.task import TASK_TIMEOUT

log = logging.getLogger("auxin.dashboard")
STATIC = Path(__file__).parent / "static"
# The organization's declaration (org/, agents/), copied into the image; the repo root when run from a checkout.
ORG_ROOT = Path(os.environ.get("AUXIN_ORG_ROOT", "/auxin"))
JAEGER_UI_URL = os.environ.get("AUXIN_JAEGER_UI_URL", "http://localhost:16686").rstrip("/")
JAEGER_API_URL = os.environ.get("AUXIN_JAEGER_API_URL", "http://jaeger:16686").rstrip("/")

engine = create_async_engine(database_url(), pool_pre_ping=True,
                             connect_args={"server_settings": {"default_transaction_read_only": "on"}})
app = FastAPI(title="Auxin dashboard", docs_url=None, redoc_url=None)


def _json(value):
    """a2a_tasks stores JSON (not jsonb) columns; asyncpg returns them as text."""
    return json.loads(value) if isinstance(value, str) else value


async def _rows(sql: str, **params) -> list[dict]:
    async with engine.connect() as conn:
        result = await conn.execute(text(sql), params)
        return [dict(r._mapping) for r in result]


TASK_COLUMNS = """id AS task_id, owner AS agent, metadata->>'sender' AS sender, metadata->>'type' AS type,
    metadata->>'subject' AS subject, status->>'state' AS state, status->>'timestamp' AS updated_at,
    metadata->>'trace_id' AS trace_id, metadata->>'correlation_id' AS correlation_id"""


def _task(row: dict, detail: bool = False) -> dict:
    row["state"] = (row.get("state") or "").removeprefix("TASK_STATE_")
    if detail:
        status, artifacts = _json(row.pop("status")), _json(row.pop("artifacts")) or []
        row["status_message"] = " ".join(p.get("text", "") for p in (status.get("message") or {}).get("parts", []))
        row["artifacts"] = [p.get("data") for a in artifacts for p in a.get("parts", []) if "data" in p]
    return row


async def _jaeger_url(trace_id: str) -> str | None:
    """The trace's Jaeger UI link, or None when Jaeger no longer holds it (in-memory storage: lost on restart)."""
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            found = (await client.get(f"{JAEGER_API_URL}/api/traces/{trace_id}")).status_code == 200
    except httpx.HTTPError:
        found = False
    return f"{JAEGER_UI_URL}/trace/{trace_id}" if found else None


async def _with_tokens(tasks: list[dict]) -> list[dict]:
    """Each task's LLM tokens (input, output, cache read / creation, total) from its task_finished activity steps;
    None for tasks without an LLM run (Execution, triggers) or from before the activity log."""
    rows = await _rows("SELECT task_id, text FROM agent_activity WHERE kind = 'task_finished' AND task_id = ANY(:ids)",
                       ids=[t["task_id"] for t in tasks])
    tokens: dict[str, dict] = {}
    for r in rows:
        try:
            used = json.loads(r["text"]).get("tokens") or {}
        except ValueError:
            continue
        if not used:
            continue
        total = tokens.setdefault(r["task_id"], {})
        for k, v in used.items():
            total[k] = total.get(k, 0) + v
    for t in tasks:
        t["tokens"] = tokens.get(t["task_id"])
    return tasks


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/config")
async def config() -> dict:
    return {"jaeger_ui_url": JAEGER_UI_URL}


@app.get("/health")
async def health() -> dict:
    await _rows("SELECT 1")
    return {"status": "ok"}


async def _risk_buckets(conids: list[int]) -> dict[int, int]:
    """The PM's risk bucket per held instrument, from its latest BUY order, like the PM gate reads it."""
    return {r["conid"]: int(r["bucket"]) for r in await _rows(
        """SELECT DISTINCT ON (conid) conid, payload->>'risk_bucket' AS bucket FROM decisions
           WHERE kind = 'order' AND payload->'order'->>'side' = 'BUY' AND payload->>'risk_bucket' IS NOT NULL
             AND conid = ANY(:conids) ORDER BY conid, created_at DESC""", conids=conids)}


async def _entries(conids: list[int]) -> dict[int, dict]:
    """The decision that brought each held instrument in: the idea behind its latest filled BUY, the PM's proposal and
    the order's sizing. An instrument bought outside Auxin has none."""
    ideas = {str(r["idea_id"]): r["conid"] for r in await _rows(
        """SELECT DISTINCT ON (conid) conid, idea_id FROM decisions
           WHERE kind = 'fill' AND idea_id IS NOT NULL AND conid = ANY(:conids) ORDER BY conid, created_at DESC""",
        conids=conids)}
    out = {conid: {"idea_id": idea_id} for idea_id, conid in ideas.items()}
    rows = await _rows(
        """SELECT idea_id, kind, agent, summary, payload FROM decisions
           WHERE idea_id = ANY(CAST(:ids AS uuid[])) AND kind IN ('idea', 'proposal', 'order', 'fill')
           ORDER BY created_at""", ids=list(ideas)) if ideas else []
    for r in rows:
        entry, p = out[ideas[str(r["idea_id"])]], _json(r["payload"])
        if r["kind"] == "idea":
            entry |= {"by": AGENT_ROLES.get(r["agent"], r["agent"]), "thesis": r["summary"]}
        elif r["kind"] == "proposal":
            price, target = p.get("market_price"), p.get("target_price")
            entry |= {"conviction": p.get("conviction"), "target_price": target, "horizon_weeks": p.get("horizon_weeks"),
                      "upside_pct": round((target / price - 1) * 100, 1) if price and target else None}
        elif r["kind"] == "order":
            entry["binding_limit"] = (p.get("sizing") or {}).get("binding_limit")
        else:
            entry["bought_at"] = p.get("filled_at")
    return out


@app.get("/api/portfolio")
async def portfolio() -> dict:
    """Live account and positions (IBKR MCP), with each position's latest review and the decision behind its purchase
    (decision log), and the portfolio statistics: beta, volatility and correlation from the Risk function's latest
    snapshot re-weighted with the live weights, P&L attribution from the live positions and the fills. Display only."""
    try:
        account, positions = await read_tools([("get_account_summary", {}), ("get_positions", {})])
    except Exception as exc:  # noqa: BLE001 - broker down: the page shows the error, the rest still works
        return {"error": f"{type(exc).__name__}: {exc}", "account": None, "positions": []}
    held = [p for p in positions if float(p.get("quantity") or 0) != 0]
    conids = [int(p["conid"]) for p in held]
    contracts = {}
    try:
        if held:
            contracts = dict(zip(conids, await read_tools([("get_contract", {"conid": c}) for c in conids]), strict=True))
    except Exception:  # noqa: BLE001 - only the industry is missing then
        log.exception("contract details failed")
    reviews = {r["conid"]: r for r in await _rows(
        """SELECT DISTINCT ON (conid) conid, created_at, payload->>'recommendation' AS recommendation, summary
           FROM decisions WHERE kind = 'review' AND conid = ANY(:conids) ORDER BY conid, created_at DESC""",
        conids=conids)}
    entries, buckets = await _entries(conids), await _risk_buckets(conids)
    fills = await _rows("SELECT conid, symbol, payload FROM decisions WHERE kind = 'fill' AND conid IS NOT NULL")
    snapshot = await _rows("SELECT created_at, measures FROM risk_snapshots ORDER BY created_at DESC LIMIT 1")
    rules = yaml.safe_load((ORG_ROOT / "org/rules/portfolio-rules.yaml").read_text())

    nav = float(account.get("net_liquidation") or 0)
    stats = portfolio_stats({c: float(p.get("market_value") or 0) for c, p in zip(conids, held, strict=True)}, nav,
                            _json(snapshot[0]["measures"]) if snapshot else None)
    attribution = return_attribution(
        {c: float(p.get("unrealized_pnl") or 0) for c, p in zip(conids, held, strict=True)},
        realized_pnl([f | {"payload": _json(f["payload"])} for f in fills]))
    risk_of, pnl_of = stats.pop("positions"), attribution.pop("positions")
    pct = lambda value: round(value / nav * 100, 2) if nav else None  # noqa: E731
    for c, p in zip(conids, held, strict=True):
        entry, contract, price = entries.get(c), contracts.get(c, {}), float(p.get("market_price") or 0)
        cost = float(p["quantity"]) * float(p.get("avg_cost") or 0)
        p |= {"idea_id": entry and entry["idea_id"], "entry": entry, "last_review": reviews.get(c),
              "risk_bucket": buckets.get(c), "weight_pct": pct(float(p.get("market_value") or 0)),
              "etf": contract.get("stock_type") == "ETF", "industry": contract.get("industry"), "stats": risk_of.get(c),
              "return_pct": round(float(p.get("unrealized_pnl") or 0) / cost * 100, 2) if cost > 0 else None,
              "contribution": pnl_of[c], "contribution_pct": pct(pnl_of[c]),
              "upside_left_pct": round((entry["target_price"] / price - 1) * 100, 1)
              if entry and entry.get("target_price") and price else None}
    risk = rules.get("risk") or {}
    return {"error": None, "account": account, "positions": held, "stats": stats, "attribution": attribution,
            "measured_at": snapshot[0]["created_at"] if snapshot else None,
            "limits": {"beta": (risk.get("beta") or {}).get("max"), "rho": (risk.get("correlation_cluster") or {}).get("rho"),
                       "benchmark": (risk.get("benchmark") or {}).get("symbol"),
                       "window_days": (risk.get("history") or {}).get("window_days"),
                       "buckets": rules["risk_bucket"]["buckets"]}}


@app.get("/api/flows")
async def flows(limit: int = 50) -> list[dict]:
    """One row per trace (a scan, a review, an evaluation, a manual trigger): its tasks and decision events."""
    return await _rows(
        """WITH t AS (
             SELECT metadata->>'trace_id' AS trace_id, min(last_updated) AS started_at, max(last_updated) AS ended_at,
                    count(*) AS tasks,
                    -- the trigger: the first task from outside the agents (scheduler / CLI / dashboard), else the first task
                    (array_agg(metadata->>'type' ORDER BY (metadata->>'sender' IN ('scheduler', 'operator', 'dashboard')) DESC,
                        last_updated))[1] AS trigger,
                    (array_agg(metadata->>'sender' ORDER BY (metadata->>'sender' IN ('scheduler', 'operator', 'dashboard')) DESC,
                        last_updated))[1] AS sender,
                    (array_agg(metadata->>'subject' ORDER BY (metadata->>'sender' IN ('scheduler', 'operator', 'dashboard')) DESC,
                        last_updated))[1] AS trigger_subject,
                    count(*) FILTER (WHERE status->>'state' LIKE '%FAILED') AS failed,
                    count(*) FILTER (WHERE status->>'state' ~ '(SUBMITTED|WORKING)$') AS running
             FROM a2a_tasks WHERE metadata->>'trace_id' IS NOT NULL GROUP BY 1
             ORDER BY started_at DESC LIMIT :limit)
           SELECT t.*, d.kinds, d.symbols FROM t LEFT JOIN LATERAL (
             SELECT array_agg(DISTINCT kind) AS kinds, array_agg(DISTINCT symbol) FILTER (WHERE symbol IS NOT NULL)
                    AS symbols
             FROM decisions WHERE decisions.trace_id = t.trace_id) d ON true
           ORDER BY t.started_at DESC""", limit=limit)


@app.get("/api/flows/{trace_id}")
async def flow(trace_id: str) -> dict:
    tasks = await _rows(f"SELECT {TASK_COLUMNS}, last_updated, status, artifacts FROM a2a_tasks "
                        "WHERE metadata->>'trace_id' = :trace_id ORDER BY last_updated", trace_id=trace_id)
    decisions = await _rows("SELECT * FROM decisions WHERE trace_id = :trace_id ORDER BY created_at",
                            trace_id=trace_id)
    if not tasks and not decisions:
        raise HTTPException(404, "unknown trace")
    for d in decisions:
        d.pop("search", None)
        d["payload"], d["snapshot"] = _json(d["payload"]), _json(d["snapshot"])
    tasks = [_task(t, detail=True) for t in tasks]
    for t in tasks:  # the scan as a whole (what it missed); every other LLM task has its own decision-log row
        if t["type"] == MessageType.SCAN_TRIGGER and t["agent"] == "research":
            t["feedback_target"] = {"agent": t["agent"], "task_type": t["type"]}
            t["feedback"] = await _rows("SELECT * FROM feedback WHERE source_id IS NULL AND task_id = :id "
                                        "ORDER BY created_at", id=t["task_id"])
    return {"trace_id": trace_id, "jaeger_url": await _jaeger_url(trace_id),
            "tasks": await _with_tokens(tasks), "decisions": await _with_feedback(decisions)}


@app.get("/api/decisions")
async def decisions(kind: str | None = None, symbol: str | None = None, limit: int = 200) -> list[dict]:
    return await _rows(
        """SELECT id, created_at, kind, agent, symbol, conid, summary, trace_id, decision_id, idea_id
           FROM decisions WHERE (CAST(:kind AS text) IS NULL OR kind = :kind)
             AND (CAST(:symbol AS text) IS NULL OR symbol = upper(:symbol))
           ORDER BY created_at DESC LIMIT :limit""", kind=kind, symbol=symbol, limit=limit)


REJECT_KINDS = ("idea_reject", "proposal_reject", "risk_reject", "order_reject")
MANUAL_AGENT = "dashboard"  # the `agent` of a manually entered idea's decision-log row
MANUAL_ROLE = "Kézi"
AGENT_ROLES = {MANUAL_AGENT: MANUAL_ROLE, "research": "Research", "market-sentiment": "Market & Sentiment", "portfolio-manager": "Portfolio Manager",
               "execution": "Execution", "risk": "Risk", "scheduler": "Kiértékelő"}


def _role(row: dict) -> str:
    """The organizational role behind a decision-log row; the rule gate runs inside the PM but is its own control."""
    if row["kind"] in ("idea_reject", "proposal_reject") and (_json(row.get("payload")) or {}).get("rule"):
        return "Szabálykapu"
    return AGENT_ROLES.get(row["agent"], row["agent"])


def _feedback_target(row: dict) -> dict | None:
    """Whom feedback on this step teaches: the agent and the LLM task that takes this step (today, for old rows too).
    None for a deterministic step (rule gate, sizing, Risk, Execution, evaluator) and for a human one."""
    kind, payload = row["kind"], row.get("payload") or {}
    if row["agent"] in (MANUAL_AGENT, "risk"):
        return None
    if kind == "idea":
        return {"agent": "research", "task_type": MessageType.SCAN_TRIGGER.value}
    if kind == "review":
        return {"agent": "research", "task_type": MessageType.REVIEW_REQUEST.value}
    if kind == "lesson":
        return {"agent": "research", "task_type": MessageType.DECISION_OUTCOME.value}
    if (kind == "proposal" or (kind in ("idea_reject", "proposal_reject") and not payload.get("rule"))
            or (kind == "order" and (payload.get("order") or {}).get("side") == "BUY")):
        return {"agent": "portfolio-manager", "task_type": MessageType.IDEA.value}
    return None


async def _with_feedback(events: list[dict]) -> list[dict]:
    """Marks the steps a human can give feedback on (`feedback_target`), with the feedback written on them
    (`feedback`; for an idea also what was written on its scan as a whole) and the earlier feedback the agent got in
    its prompt when it took the step (`applied`)."""
    steps = [e for e in events if _feedback_target(e) and e.get("id")]
    if not steps:
        return events
    tasks = list({e["task_id"] for e in steps if e.get("task_id")})
    given = await _rows("SELECT * FROM feedback WHERE source_id = ANY(:ids) "
                        "OR (source_id IS NULL AND task_id = ANY(:tasks)) ORDER BY created_at",
                        ids=[e["id"] for e in steps], tasks=tasks)
    applied = await _rows("SELECT u.task_id AS used_by, f.* FROM feedback_uses u JOIN feedback f ON f.id = u.feedback_id "
                          "WHERE u.task_id = ANY(:tasks) ORDER BY f.created_at", tasks=tasks)
    for e in steps:
        e["feedback_target"] = _feedback_target(e)
        e["feedback"] = [f for f in given if f["source_id"] == e["id"]
                         or (e["kind"] == "idea" and f["source_id"] is None and f["task_id"] == e.get("task_id"))]
        e["applied"] = [f for f in applied if f["used_by"] == e.get("task_id")]
    return events


def _idea_status(kinds: set[str], reject: dict | None) -> tuple[str, str]:
    """(category, label): category is accepted / rejected / open; the label names who decided."""
    if reject:
        return "rejected", f"Elutasítva – {_role(reject)}"
    if "fill" in kinds:
        return "accepted", "Teljesült"
    if "order_submitted" in kinds:
        return "accepted", "Leadva, teljesülésre vár"
    if "order" in kinds:
        return "accepted", "Elfogadva, megbízás függő"
    if "proposal" in kinds:
        return "open", "Javaslat, döntésre vár"
    return "open", "Nincs döntés"


def _gate_pass(row: dict) -> dict | None:
    """The rule gate passed (a BUY order with its sizing): its own control point, drawn from the PM's order row."""
    sizing = row["payload"].get("sizing") if row["kind"] == "order" else None
    if not sizing or row["payload"].get("order", {}).get("side") != "BUY":
        return None
    return {"kind": "gate_pass", "role": "Szabálykapu", "agent": row["agent"], "phase": "ötlet",
            "created_at": row["created_at"], "symbol": row["symbol"], "trace_id": row["trace_id"],
            "idea_id": row.get("idea_id"), "summary": f"Átment: {sizing.get('quantity'):g} db "
            f"(~{sizing.get('order_value')}), kötő limit: {sizing.get('binding_limit')}", "payload": sizing,
            "snapshot": None}


@app.get("/api/ideas")
async def ideas(limit: int = 500) -> list[dict]:
    """One row per generated idea with where it ended: rejected (by whom), accepted (order, fill), or open."""
    rows = await _rows(
        """SELECT i.idea_id, i.created_at, i.agent, i.symbol, i.conid, i.summary AS thesis,
                  i.payload->'instrument'->>'name' AS name, i.trace_id, e.kinds, e.last_event_at, e.reject, e.fill,
                  e.order_summary, (SELECT count(*) FROM feedback f WHERE f.idea_id = i.idea_id) AS feedback_n
           FROM decisions i LEFT JOIN LATERAL (
             SELECT array_agg(DISTINCT kind) AS kinds, max(created_at) AS last_event_at,
                    (array_agg(json_build_object('kind', kind, 'agent', agent, 'summary', summary, 'payload', payload)
                       ORDER BY created_at DESC) FILTER (WHERE kind IN ('idea_reject', 'proposal_reject',
                                                                        'risk_reject', 'order_reject')))[1] AS reject,
                    (array_agg(payload ORDER BY created_at DESC) FILTER (WHERE kind = 'fill'))[1] AS fill,
                    (array_agg(summary ORDER BY created_at DESC) FILTER (WHERE kind = 'order'))[1] AS order_summary
             FROM decisions d WHERE d.idea_id = i.idea_id AND d.kind <> 'idea') e ON true
           WHERE i.kind = 'idea' ORDER BY i.created_at DESC LIMIT :limit""", limit=limit)
    outcomes = await _rows("SELECT conid, payload, created_at FROM decisions WHERE kind = 'decision_outcome'")
    for r in rows:
        r["role"] = AGENT_ROLES.get(r["agent"], r["agent"])
        reject, fill = _json(r.pop("reject")), _json(r.pop("fill"))
        r["kinds"] = r["kinds"] or []
        r["category"], r["status"] = _idea_status(set(r["kinds"]), reject)
        r["reason"] = reject and reject["summary"]
        r["reject_kind"], r["reject_role"] = (reject["kind"], _role(reject)) if reject else (None, None)
        r["fill"] = fill and {k: fill.get(k) for k in ("filled_quantity", "avg_price", "filled_at")}
        r["outcome"] = None
        if fill:  # the position this fill opened, once the evaluator has closed it
            closed = [_json(o["payload"]) for o in outcomes
                      if o["conid"] == r["conid"] and _json(o["payload"])["opened_at"] >= fill["filled_at"][:19]]
            if closed:
                r["outcome"] = min(closed, key=lambda o: o["opened_at"])
                r["status"] = "Lezárva"
    return rows


@app.get("/api/ideas/{idea_id}")
async def idea(idea_id: str) -> dict:
    """An idea's full history: its own decision-log rows (Research -> PM -> rule gate -> Execution), then, once
    filled, the position's follow-up (reviews, SELL orders and fills, the evaluator's outcome, lessons)."""
    try:
        uuid.UUID(idea_id)
    except ValueError:
        raise HTTPException(404, "unknown idea") from None
    rows = await _rows("SELECT * FROM decisions WHERE idea_id = CAST(:id AS uuid) ORDER BY created_at", id=idea_id)
    head = next((r for r in rows if r["kind"] == "idea"), None)
    if not head:
        raise HTTPException(404, "unknown idea")
    for r in rows:
        r["phase"] = "ötlet"
    fill = next((r for r in reversed(rows) if r["kind"] == "fill"), None)
    lessons = []
    if fill:
        after = await _rows("SELECT * FROM decisions WHERE conid = :conid AND idea_id IS NULL AND created_at > :t "
                            "ORDER BY created_at", conid=fill["conid"], t=fill["created_at"])
        close = next((i for i, r in enumerate(after) if r["kind"] == "decision_outcome"), None)
        after = after if close is None else after[:close + 1]
        for r in after:
            r["phase"] = "utókövetés"
        rows += after
        outcome_ids = [r["decision_id"] for r in after if r["kind"] == "decision_outcome"]
        if outcome_ids:
            lessons = await _rows("SELECT id, created_at, agent, lesson, return_pct, decision_id, task_id FROM lessons "
                                  "WHERE decision_id = ANY(:ids) ORDER BY created_at", ids=outcome_ids)
    events = []
    for r in rows:
        r.pop("search", None)
        r["payload"], r["snapshot"] = _json(r["payload"]), _json(r["snapshot"])
        r["role"] = _role(r)
        events.append(r)
        if r["phase"] == "ötlet" and (gate := _gate_pass(r)):
            events.append(gate)
    for lesson in lessons:
        events.append({"id": lesson["id"], "task_id": lesson["task_id"], "kind": "lesson", "role": AGENT_ROLES.get(lesson["agent"], lesson["agent"]),
                       "agent": lesson["agent"], "phase": "utókövetés", "created_at": lesson["created_at"],
                       "symbol": head["symbol"], "trace_id": None, "summary": lesson["lesson"],
                       "payload": {"return_pct": lesson["return_pct"]}, "snapshot": None})
    reject = next((r for r in rows if r["kind"] in REJECT_KINDS and r["phase"] == "ötlet"), None)
    category, status = _idea_status({r["kind"] for r in rows if r["phase"] == "ötlet"}, reject)
    if any(r["kind"] == "decision_outcome" for r in rows):
        status = "Lezárva"
    traces = [{"trace_id": t, "jaeger_url": await _jaeger_url(t)}
              for t in dict.fromkeys(r["trace_id"] for r in rows if r["trace_id"])]
    return {"idea": head, "category": category, "status": status, "events": await _with_feedback(events), "traces": traces}


_scans: set[asyncio.Task] = set()  # flows started here (scan or manual idea), still followed (the send returns at the final state)


def _scan_done(task: asyncio.Task) -> None:
    _scans.discard(task)
    error = None if task.cancelled() else task.exception()
    log.info(json.dumps({"event": "flow_finished", "name": task.get_name(), "error": str(error) if error else None,
                         "result": None if error or task.cancelled() else task_summary(task.result())["state"]}))


async def _paper_account() -> dict:
    """The account summary; 503 when the broker is down, 409 unless it is a PAPER account (the dashboard's writes)."""
    try:
        (account,) = await read_tools([("get_account_summary", {})])
    except Exception as exc:  # noqa: BLE001 - broker down: no flow
        raise HTTPException(503, f"broker not reachable: {type(exc).__name__}: {exc}") from None
    if account.get("account_mode") != "PAPER":
        raise HTTPException(409, {"message": f"not a PAPER account: {account.get('account_mode')}"})
    return account


async def _require_idle(*types: str) -> None:
    """409 (with the running flow's trace_id) when a flow started here, or a task of these types, is still running."""
    running = await _rows(
        """SELECT metadata->>'trace_id' AS trace_id FROM a2a_tasks WHERE metadata->>'type' = ANY(:types)
             AND status->>'state' ~ '(SUBMITTED|WORKING)$' AND last_updated > now() - interval '1 hour'
           ORDER BY last_updated DESC LIMIT 1""", types=list(types))
    if _scans or running:
        raise HTTPException(409, {"message": "a flow is already running",
                                  "trace_id": running[0]["trace_id"] if running else None})


def _start_flow(name: str, flow_id: str, trace_id: str, **message) -> None:
    """Sends the A2A message in the background (one flow = one trace) and follows it to its final state."""
    flow = asyncio.create_task(send(sender="dashboard", task_id=flow_id, correlation_id=flow_id, trace_id=trace_id,
                                    **message), name=name)
    _scans.add(flow)
    flow.add_done_callback(_scan_done)


@app.post("/api/scan", status_code=202)
async def start_scan(risk_bucket: Literal[1, 2, 3, 4] | None = None) -> dict:
    """scan_trigger -> Research (the buy flow), on a PAPER account, one at a time. With `risk_bucket`: Research
    proposes ideas from that risk bucket only (the market view stays unfocused)."""
    account = await _paper_account()
    await _require_idle("scan_trigger")
    flow_id, trace_id = str(uuid.uuid4()), new_trace_id()
    payload = {"risk_bucket": risk_bucket} if risk_bucket else {}
    _start_flow("scan", flow_id, trace_id, recipient="research", type=MessageType.SCAN_TRIGGER,
                subject=f"scan_trigger (dashboard{f', bucket {risk_bucket}' if risk_bucket else ''})", payload=payload)
    log.info(json.dumps({"event": "scan_started", "trace_id": trace_id, "account": account.get("account"),
                         "risk_bucket": risk_bucket}))
    return {"trace_id": trace_id}


@app.post("/api/review", status_code=202)
async def start_review(conid: int | None = None) -> dict:
    """review_trigger -> Portfolio Manager (the daily review, now): pending orders first, then one Research review per
    open position; REDUCE / CLOSE -> SELL sizing -> Execution. With `conid`: only that position (and no pending
    orders). PAPER only, one flow at a time."""
    account = await _paper_account()
    await _require_idle("scan_trigger", "idea", "review_trigger", "review_result", "risk_trigger")
    flow_id, trace_id = str(uuid.uuid4()), new_trace_id()
    _start_flow("review", flow_id, trace_id, recipient="portfolio-manager", type=MessageType.REVIEW_TRIGGER,
                subject=f"review_trigger (dashboard{f', {conid}' if conid else ''})",
                payload={"conid": conid} if conid else {})
    log.info(json.dumps({"event": "review_started", "trace_id": trace_id, "account": account.get("account")}))
    return {"trace_id": trace_id}


class ManualIdeaIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=20)  # the ticker; resolved to an IBKR conid
    thesis: str = Field(min_length=1, max_length=2000)
    rationale: str = Field(default="", max_length=4000)  # background, sources, links: optional


def pick_listing(matches: list[dict], symbol: str, currency: str) -> dict | None:
    """The IBKR search match for a manually entered ticker: an exact symbol match, preferring the account's base
    currency (otherwise IBKR's own order). None when the ticker has no exact match (a company name is not guessed)."""
    exact = [m for m in matches if str(m.get("symbol", "")).upper() == symbol.upper() and m.get("conid")]
    exact.sort(key=lambda m: m.get("currency") != currency)
    return exact[0] if exact else None


@app.post("/api/ideas", status_code=202)
async def add_idea(body: ManualIdeaIn) -> dict:
    """A manually entered idea: resolved to an IBKR instrument, recorded in the decision log (agent `dashboard`),
    then sent to the Portfolio Manager as an `idea` message, which challenges it like a Research idea. PAPER only,
    one flow at a time."""
    account = await _paper_account()
    await _require_idle("scan_trigger", "idea", "review_trigger")
    symbol = body.symbol.strip().upper()
    try:
        (matches,) = await read_tools([("search_contract", {"query": symbol})])
        listing = pick_listing(matches, symbol, account.get("currency", "USD"))
        (contract,) = await read_tools([("get_contract", {"conid": listing["conid"]})]) if listing else (None,)
    except Exception as exc:  # noqa: BLE001 - broker down: no idea
        raise HTTPException(503, f"broker not reachable: {type(exc).__name__}: {exc}") from None
    if not listing:
        raise HTTPException(422, {"message": f"no IBKR stock or ETF with the ticker {symbol}"})
    idea = ManualIdea(
        instrument=InstrumentRef(
            symbol=listing["symbol"], name=contract.get("long_name") or listing.get("long_name") or listing["symbol"],
            asset_class="etf" if contract.get("stock_type") == "ETF" else "stock",
            exchange=contract.get("primary_exchange") or contract.get("exchange") or listing.get("exchange"),
            currency=contract.get("currency") or listing.get("currency"), conid=listing["conid"]),
        thesis=body.thesis.strip(), rationale=body.rationale.strip())
    flow_id, trace_id = str(uuid.uuid4()), new_trace_id()
    payload = idea.model_dump(mode="json")
    # The decision log first (as Research's scan does): an idea the PM never saw would still show up as "no decision".
    await record_decision(DecisionRecord(
        id=idea.idea_id, kind=DecisionKind.IDEA, agent=MANUAL_AGENT, summary=idea.thesis,
        conid=idea.instrument.conid, symbol=idea.instrument.symbol, idea_id=idea.idea_id, payload=payload,
        correlation_id=flow_id, trace_id=trace_id, task_id=flow_id))
    _start_flow("manual_idea", flow_id, trace_id, recipient="portfolio-manager", type=MessageType.IDEA,
                subject=f"Idea: {idea.instrument.symbol} (manual)", payload=payload)
    log.info(json.dumps({"event": "manual_idea_started", "trace_id": trace_id, "idea_id": str(idea.idea_id),
                         "symbol": idea.instrument.symbol, "conid": idea.instrument.conid,
                         "account": account.get("account")}))
    return {"trace_id": trace_id, "idea_id": str(idea.idea_id), "instrument": payload["instrument"]}


class ManualReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recommendation: Literal["REDUCE", "CLOSE"]
    target_weight_pct: float | None = Field(default=None, ge=0, le=100)  # REDUCE: the weight to go down to
    rationale: str = Field(min_length=1, max_length=4000)


@app.post("/api/positions/{conid}/review", status_code=202)
async def manual_review(conid: int, body: ManualReviewIn) -> dict:
    """A manual review of an open position (REDUCE / CLOSE with a rationale): recorded in the decision log as a
    `review` (agent `dashboard`), then sent to the Portfolio Manager as a `review_result`, which sizes the SELL
    deterministically and hands the order to Execution, like after Research's review. PAPER only, one flow at a time."""
    account = await _paper_account()
    await _require_idle("scan_trigger", "idea", "review_trigger", "review_result", "risk_trigger")
    try:
        (positions,) = await read_tools([("get_positions", {})])
    except Exception as exc:  # noqa: BLE001 - broker down: no review
        raise HTTPException(503, f"broker not reachable: {type(exc).__name__}: {exc}") from None
    position = next((p for p in positions if int(p["conid"]) == conid and float(p.get("quantity") or 0) > 0), None)
    if not position:
        raise HTTPException(422, {"message": f"no open position with conid {conid}"})
    try:
        review = ReviewResult(conid=conid, recommendation=body.recommendation, rationale=body.rationale.strip(),
                              target_weight_pct=body.target_weight_pct if body.recommendation == "REDUCE" else None)
    except ValueError:
        raise HTTPException(422, {"message": "REDUCE needs a target weight (%)"}) from None
    flow_id, trace_id = str(uuid.uuid4()), new_trace_id()
    payload = review.model_dump(mode="json")
    await record_decision(DecisionRecord(
        id=uuid.uuid4(), kind=DecisionKind.REVIEW, agent=MANUAL_AGENT,
        summary=f"{review.recommendation}{f' to {review.target_weight_pct:g}%' if review.target_weight_pct is not None else ''}: "
                f"{review.rationale}",
        conid=conid, symbol=position["symbol"], payload=payload,
        correlation_id=flow_id, trace_id=trace_id, task_id=flow_id))
    _start_flow("manual_review", flow_id, trace_id, recipient="portfolio-manager", type=MessageType.REVIEW_RESULT,
                subject=f"Review: {position['symbol']} {review.recommendation} (manual)", payload=payload)
    log.info(json.dumps({"event": "manual_review_started", "trace_id": trace_id, "symbol": position["symbol"],
                         "conid": conid, "recommendation": review.recommendation, "account": account.get("account")}))
    return {"trace_id": trace_id}


async def _outcome(trace_id: str) -> dict | None:
    """How a finished flow ended: its error, or for a scan the number of ideas and the market summary."""
    rows = await _rows(f"SELECT {TASK_COLUMNS}, status, artifacts FROM a2a_tasks WHERE metadata->>'trace_id' = :t "
                       "ORDER BY last_updated", t=trace_id)
    tasks = [_task(r, detail=True) for r in rows]
    if not tasks:
        return None
    failed = next((t for t in tasks if t["state"] == "FAILED"), None)
    scan = next((a["scan"] for t in tasks for a in t["artifacts"] if isinstance(a, dict) and "scan" in a), None)
    return {"failed": failed is not None, "error": failed["status_message"] if failed else None,
            "scan": scan and {"ideas": len(scan.get("ideas") or []),
                              "summary": (scan.get("market_view") or {}).get("summary")}}


@app.get("/api/live/{trace_id}")
async def live(trace_id: str) -> dict:
    """One flow as it runs: its tasks, its decision-log rows (with roles) and every LLM step recorded so far."""
    tasks = await _rows(f"SELECT {TASK_COLUMNS}, last_updated FROM a2a_tasks WHERE metadata->>'trace_id' = :t "
                        "ORDER BY last_updated", t=trace_id)
    decisions = await _rows("SELECT id, created_at, kind, agent, symbol, conid, summary, idea_id, payload, trace_id, task_id "
                            "FROM decisions WHERE trace_id = :t ORDER BY created_at", t=trace_id)
    activity = await _rows("SELECT created_at, agent, task_id, seq, kind, name, text, is_error FROM agent_activity "
                           "WHERE trace_id = :t ORDER BY created_at, seq", t=trace_id)
    tasks = await _with_tokens([_task(t) for t in tasks])
    events = []
    for d in decisions:
        d["payload"] = _json(d["payload"])
        d["role"], d["phase"], d["snapshot"] = _role(d), "ötlet", None
        events += [d, *filter(None, [_gate_pass(d)])]
    starting = any(not s.done() for s in _scans) and not tasks
    running = starting or any(t["state"] in ("SUBMITTED", "WORKING") for t in tasks)
    return {"trace_id": trace_id, "running": running, "outcome": None if running else await _outcome(trace_id),
            "tasks": tasks, "decisions": await _with_feedback(events), "activity": activity}


ACTIVE_WINDOW = TASK_TIMEOUT + timedelta(minutes=1)


@app.get("/api/active")
async def active() -> list[dict]:
    """Who is at work right now, for the status bar: the open tasks, whichever way their flow was started.
    A task stays WORKING while the agents it handed work to are running: `waiting` marks those (an open task in the same
    flow was sent by this agent). A task older than the task timeout was left open by a stopped container: not listed."""
    now = datetime.now(UTC).replace(tzinfo=None)  # a2a_tasks.last_updated is naive UTC, set when the work started
    rows = await _rows(f"SELECT {TASK_COLUMNS}, last_updated FROM a2a_tasks WHERE status->>'state' ~ '(SUBMITTED|WORKING)$' "
                       "AND last_updated > :since ORDER BY last_updated DESC", since=now - ACTIVE_WINDOW)
    senders = {(r["trace_id"], r["sender"]) for r in rows}
    return [{"task_id": r["task_id"], "agent": r["agent"], "role": AGENT_ROLES.get(r["agent"], r["agent"]),
             "subject": r["subject"], "trace_id": r["trace_id"], "waiting": (r["trace_id"], r["agent"]) in senders,
             "seconds": max(0, int((now - r["last_updated"]).total_seconds()))} for r in rows]


@app.get("/api/tasks")
async def tasks(limit: int = 200) -> list[dict]:
    rows = await _rows(f"SELECT {TASK_COLUMNS}, last_updated FROM a2a_tasks ORDER BY last_updated DESC LIMIT :limit",
                       limit=limit)
    return await _with_tokens([_task(r) for r in rows])


TZ = ZoneInfo("Europe/Budapest")
CORE_AGENTS = ("research", "portfolio-manager", "execution")  # always shown, even without tasks in the window


@app.get("/api/agents")
async def agents(days: int = 14) -> dict:
    """Per agent, the last `days` days (Budapest days): tasks per day by outcome, task types, tool calls, LLM tokens,
    decision-log events and the latest tasks. A task counts on the day of its last update (a2a_tasks has no creation time)."""
    days = max(1, min(days, 90))
    today = datetime.now(TZ).date()
    labels = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    since = datetime.combine(today - timedelta(days=days - 1), time.min, tzinfo=TZ)  # aware: compared with timestamptz
    since_utc_naive = since.astimezone(UTC).replace(tzinfo=None)  # a2a_tasks.last_updated is naive UTC
    tasks = await _rows(
        """SELECT owner AS agent, ((last_updated AT TIME ZONE 'UTC') AT TIME ZONE 'Europe/Budapest')::date AS day,
                  status->>'state' AS state, metadata->>'type' AS type, count(*) AS n
           FROM a2a_tasks WHERE owner IS NOT NULL AND last_updated >= :since GROUP BY 1, 2, 3, 4""", since=since_utc_naive)
    tools = await _rows("SELECT agent, name, count(*) AS n FROM agent_activity WHERE kind = 'tool_use' AND created_at >= :since "
                        "GROUP BY 1, 2 ORDER BY n DESC", since=since)
    finished = await _rows("SELECT agent, created_at, text FROM agent_activity WHERE kind = 'task_finished' "
                           "AND created_at >= :since", since=since)
    kinds = await _rows("SELECT agent, kind, count(*) AS n FROM decisions WHERE created_at >= :since GROUP BY 1, 2",
                        since=since)
    recent = await _rows(
        f"""SELECT * FROM (SELECT {TASK_COLUMNS}, last_updated, row_number() OVER (PARTITION BY owner ORDER BY last_updated DESC) AS rn
                           FROM a2a_tasks WHERE owner IS NOT NULL) t WHERE rn <= 8 ORDER BY last_updated DESC""")

    names = list(dict.fromkeys([*CORE_AGENTS, *(r["agent"] for r in tasks), *(r["agent"] for r in finished)]))
    out = {n: {"agent": n, "role": AGENT_ROLES.get(n, n), "daily": {d: {"completed": 0, "rejected": 0, "failed": 0, "other": 0}
                                                                     for d in labels},
               "types": {}, "tools": [], "decisions": {}, "tokens": {"total": 0, "daily": dict.fromkeys(labels, 0)},
               "llm_runs": 0, "recent": []} for n in names}
    for r in tasks:
        state = (r["state"] or "").removeprefix("TASK_STATE_").lower()
        bucket = out[r["agent"]]["daily"][r["day"].isoformat()]
        bucket[state if state in ("completed", "rejected", "failed") else "other"] += r["n"]
        types = out[r["agent"]]["types"]
        types[r["type"] or "?"] = types.get(r["type"] or "?", 0) + r["n"]
    for r in tools:
        if r["agent"] in out:
            out[r["agent"]]["tools"].append({"name": r["name"], "n": r["n"]})
    for r in finished:
        try:
            used = json.loads(r["text"]).get("tokens") or {}
        except ValueError:
            used = {}
        a = out[r["agent"]]
        a["llm_runs"] += 1
        a["tokens"]["total"] += used.get("total", 0)
        a["tokens"]["daily"][r["created_at"].astimezone(TZ).date().isoformat()] += used.get("total", 0)
    for r in kinds:
        if r["agent"] in out:
            out[r["agent"]]["decisions"][r["kind"]] = r["n"]
    for r in recent:
        if r["agent"] in out:
            out[r["agent"]]["recent"].append({k: r[k] for k in ("task_id", "type", "subject", "state", "trace_id", "last_updated")}
                                             | {"state": (r["state"] or "").removeprefix("TASK_STATE_")})
    result = []
    for a in out.values():
        a["daily"] = [{"day": d, **v} for d, v in a["daily"].items()]
        a["tokens"]["daily"] = [{"day": d, "total": v} for d, v in a["tokens"]["daily"].items()]
        a["tools"] = a["tools"][:8]
        a["totals"] = {k: sum(d[k] for d in a["daily"]) for k in ("completed", "rejected", "failed", "other")}
        result.append(a)
    return {"days": labels, "agents": result}


def _skill(path: Path) -> dict:
    """A SKILL.md as {name, description, body}. The front matter is split by hand: its values hold unquoted colons."""
    text_, meta = path.read_text(), {}
    if text_.startswith("---"):
        _, front, text_ = text_.split("---", 2)
        for line in front.strip().splitlines():
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    return {"name": meta.get("name", path.parent.name), "description": meta.get("description", ""), "body": text_.strip()}


@app.get("/api/org")
async def org() -> dict:
    """The organization as it is declared: org.yaml, with each position's agent.yaml, skills, role prompt and task
    prompts. Read from the files baked into the image, the same ones the agents run on."""
    data = yaml.safe_load((ORG_ROOT / "org/org.yaml").read_text())
    for unit in data["units"]:
        for pos in unit["positions"]:
            agent_dir = ORG_ROOT / pos["agent"]
            desc = yaml.safe_load((agent_dir / "agent.yaml").read_text())
            instructions, procedure = agent_dir / "CLAUDE.md", agent_dir / "PROCEDURE.md"
            pos["descriptor"] = desc
            pos["procedure"] = procedure.read_text() if procedure.exists() else None  # a deterministic agent's rules
            pos["skills"] = [_skill(agent_dir / "skills" / s / "SKILL.md") for s in desc.get("skills", [])]
            pos["instructions"] = instructions.read_text() if instructions.exists() else None
            pos["prompts"] = {p.stem: p.read_text() for p in sorted((agent_dir / "prompts").glob("*.md"))}
    return data


@app.get("/api/policy")
async def policy() -> dict:
    """The investment policy (portfolio-rules.yaml), how much of each limit the live portfolio uses, and how many
    rejections each rule caused. Sector and risk bucket are counted like the PM gate does (rules.size_buy)."""
    rules = yaml.safe_load((ORG_ROOT / "org/rules/portfolio-rules.yaml").read_text())
    rejects = await _rows(
        """SELECT kind, coalesce(payload->>'rule', CASE WHEN kind = 'order_reject' THEN payload->>'reason'
                                                       WHEN kind = 'risk_reject' THEN 'risk_veto' END) AS rule,
                  count(*) AS n
           FROM decisions WHERE kind IN ('idea_reject', 'proposal_reject', 'risk_reject', 'order_reject')
           GROUP BY 1, 2 ORDER BY n DESC""")
    out = {"rules": rules, "rejects": rejects, "error": None, "usage": None}
    try:
        account, positions = await read_tools([("get_account_summary", {}), ("get_positions", {})])
        held = [p for p in positions if float(p.get("quantity") or 0) != 0]
        contracts = await read_tools([("get_contract", {"conid": p["conid"]}) for p in held]) if held else []
    except Exception as exc:  # noqa: BLE001 - broker down: the policy itself still shows
        return out | {"error": f"{type(exc).__name__}: {exc}"}
    buckets = await _risk_buckets([int(p["conid"]) for p in held])
    nav = float(account.get("net_liquidation") or 0)
    pct = lambda value: round(value / nav * 100, 2) if nav else 0.0  # noqa: E731
    holdings, sectors, by_bucket = [], {}, {}
    for p, c in zip(held, contracts, strict=True):
        value = float(p.get("market_value") or 0)
        etf, bucket = c.get("stock_type") == "ETF", buckets.get(int(p["conid"]))
        holdings.append({"symbol": p.get("symbol"), "weight_pct": pct(value), "asset_class": "etf" if etf else "stock",
                         "industry": c.get("industry"), "risk_bucket": bucket})
        if not etf and c.get("industry"):
            sectors[c["industry"]] = sectors.get(c["industry"], 0.0) + value
        if bucket:
            by_bucket[bucket] = by_bucket.get(bucket, 0.0) + value
    cash = min(float(account.get("total_cash_value") or 0), float(account.get("available_funds") or 0))
    out["usage"] = {
        "nav": nav, "currency": account.get("currency"), "cash_pct": pct(cash),
        "holdings": sorted(holdings, key=lambda h: -h["weight_pct"]),
        "sectors": [{"name": k, "weight_pct": pct(v)} for k, v in sorted(sectors.items(), key=lambda kv: -kv[1])],
        "buckets": {b: pct(v) for b, v in by_bucket.items()},
    }
    return out


@app.get("/api/risk")
async def risk() -> dict:
    """The Risk function: its limits (portfolio-rules.yaml `risk`), the latest run in full (stress tests, liquidity,
    bucket validation, data quality), every run as a series (chart, VaR backtest, breach ages), its decisions with
    statistics, and the state of its recent runs."""
    rules = yaml.safe_load((ORG_ROOT / "org/rules/portfolio-rules.yaml").read_text()).get("risk")
    latest = await _rows(
        """SELECT id, created_at, nav, var_pct, es_pct, beta, drawdown_pct, risk_off, measures, breaches, reductions,
                  trace_id FROM risk_snapshots ORDER BY created_at DESC LIMIT 1""")
    for r in latest:
        r["measures"], r["breaches"], r["reductions"] = _json(r["measures"]), _json(r["breaches"]), _json(r["reductions"])
    series = await _rows(
        """SELECT created_at, nav, var_pct, es_pct, beta, drawdown_pct, risk_off,
                  CAST(measures->>'var99_pct' AS float) AS var99_pct, breaches, jsonb_array_length(reductions) AS reductions
           FROM risk_snapshots ORDER BY created_at DESC LIMIT 500""")
    series.reverse()
    for r in series:
        r["breaches"] = _json(r["breaches"])
        r["created_at"] = r["created_at"].isoformat()
    ages = breach_ages(series)
    if latest:
        for b in latest[0]["breaches"]:
            b["age"] = ages.get(breach_key(b))
    events = await _rows(
        """SELECT created_at, kind, agent, symbol, conid, summary, trace_id, idea_id FROM decisions
           WHERE kind IN ('risk_alert', 'risk_reject') OR (kind = 'review' AND agent = 'risk')
           ORDER BY created_at DESC LIMIT 100""")
    stats = await _rows(
        """SELECT kind, coalesce(payload->>'metric', v->>'metric', 'forced') AS metric,
                  coalesce(payload->>'level', v->>'level', '') AS level, count(*) AS n, max(created_at) AS last_at
           FROM decisions LEFT JOIN LATERAL jsonb_array_elements(
             CASE WHEN kind = 'risk_reject' THEN payload->'violations' ELSE '[]'::jsonb END) v ON true
           WHERE (kind IN ('risk_alert', 'risk_reject') OR (kind = 'review' AND agent = 'risk'))
             AND created_at > now() - interval '90 days'
           GROUP BY 1, 2, 3 ORDER BY 1, n DESC""")
    vetoes = await _rows(
        """SELECT count(*) AS vetoes, count(*) FILTER (WHERE created_at > now() - interval '30 days') AS vetoes_30d
           FROM decisions WHERE kind = 'risk_reject'""")
    checks = await _rows(
        """SELECT count(*) AS checks FROM a2a_tasks WHERE metadata->>'type' = 'pre_trade_check'""")
    runs = await _rows(
        f"""SELECT {TASK_COLUMNS}, last_updated, status, artifacts FROM a2a_tasks
            WHERE metadata->>'type' = 'risk_trigger' ORDER BY last_updated DESC LIMIT 10""")
    for r in series:
        r["breaches"] = len(r["breaches"])
    return {"rules": rules, "latest": latest[0] if latest else None, "history": series[-60:][::-1],
            "series": series, "backtest": backtest(series), "events": events, "stats": stats,
            "vetoes": vetoes[0] | checks[0], "runs": [_task(r, detail=True) for r in runs]}


@app.get("/api/outcomes")
async def outcomes() -> dict:
    """Closed positions (decision_outcome events) and the lessons Research drew from them."""
    closed = await _rows("SELECT created_at, symbol, conid, decision_id, payload, trace_id FROM decisions "
                         "WHERE kind = 'decision_outcome' ORDER BY created_at DESC")
    for c in closed:
        c["payload"] = _json(c["payload"])
    lessons = await _rows("SELECT created_at, symbol, conid, decision_id, return_pct, lesson FROM lessons "
                          "ORDER BY created_at DESC")
    return {"closed": closed, "lessons": lessons}


@app.get("/api/schedule")
async def schedule() -> dict:
    """When each scheduler job runs (the human's changes over the defaults), in the order of the day."""
    stored = {r["job"]: {"enabled": r["enabled"], "time": r["time"], "days": _json(r["days"])}
              for r in await _rows("SELECT job, enabled, time, days FROM job_schedules")}
    now = datetime.now(UTC)
    jobs = [{"job": job, **s.model_dump(mode="json"), "default": DEFAULT_SCHEDULE[job].model_dump(mode="json"),
             "next_run": next_run(s, now)} for job, s in effective_schedule(stored).items()]
    return {"timezone": TIMEZONE, "jobs": sorted(jobs, key=lambda j: j["time"])}


@app.put("/api/schedule/{job}")
async def change_schedule(job: Job, body: JobSchedule) -> dict:
    """Changes one job's time, days or on/off; the scheduler takes it over within seconds. Starts nothing now."""
    try:
        return await set_schedule(job, body)
    except (httpx.HTTPError, RuntimeError) as exc:
        raise HTTPException(503, {"message": f"knowledge service: {type(exc).__name__}: {exc}"}) from None


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: uuid.UUID | None = None  # the decision-log row or lesson it is about
    task_id: str | None = None  # or a scan task as a whole
    text: str = Field(min_length=1, max_length=2000)
    scope: Literal["all", "instrument"] = "all"


async def _feedback_source(body: FeedbackIn) -> dict | None:
    """The step the feedback is written on, from the database: the page only names it."""
    if body.source_id:
        rows = await _rows(
            """SELECT id, kind, agent, conid, symbol, summary, payload, idea_id, task_id, trace_id, created_at
               FROM decisions WHERE id = :id""", id=body.source_id) or await _rows(
            """SELECT l.id, 'lesson' AS kind, l.agent, l.conid, l.symbol, l.lesson AS summary, NULL AS payload,
                      NULL AS idea_id, l.task_id, d.trace_id, l.created_at
               FROM lessons l LEFT JOIN decisions d ON d.kind = 'decision_outcome' AND d.decision_id = l.decision_id
               WHERE l.id = :id LIMIT 1""", id=body.source_id)
        for r in rows:
            r["payload"] = _json(r["payload"])
            r["target"] = _feedback_target(r)
            if r["idea_id"] is None and r["conid"]:  # a review or lesson: the idea that opened the position
                opened = await _rows(
                    """SELECT idea_id FROM decisions WHERE kind = 'fill' AND idea_id IS NOT NULL AND conid = :conid
                         AND created_at <= :at ORDER BY created_at DESC LIMIT 1""", conid=r["conid"], at=r["created_at"])
                r["idea_id"] = opened[0]["idea_id"] if opened else None
    else:
        rows = await _rows(f"SELECT {TASK_COLUMNS} FROM a2a_tasks WHERE id = :id AND owner = 'research' "
                           "AND metadata->>'type' = 'scan_trigger'", id=body.task_id)
        for r in rows:
            r |= {"id": None, "kind": r["type"], "conid": None, "symbol": None, "idea_id": None, "summary": r["subject"],
                  "target": {"agent": r["agent"], "task_type": r["type"]}}
    return rows[0] if rows else None


@app.get("/api/feedback")
async def feedback() -> list[dict]:
    """Every feedback, newest first, with how many tasks got it and the latest five of them."""
    rows = await _rows(
        """SELECT f.*, u.uses, u.recent FROM feedback f LEFT JOIN LATERAL (
             SELECT count(*) AS uses, (array_agg(json_build_object('at', u.created_at, 'subject', t.metadata->>'subject',
                      'trace_id', t.metadata->>'trace_id') ORDER BY u.created_at DESC))[1:5] AS recent
             FROM feedback_uses u LEFT JOIN a2a_tasks t ON t.id = u.task_id WHERE u.feedback_id = f.id) u ON true
           ORDER BY f.created_at DESC""")
    for r in rows:
        r["recent"] = [_json(x) for x in r["recent"] or []]
    return rows


@app.post("/api/feedback", status_code=201)
async def add_feedback(body: FeedbackIn) -> dict:
    """The human's feedback on one step of a flow; active at once: the agent gets it with every later task of the same
    type (scope `instrument`: only about the same instrument). Writes the knowledge base only, starts nothing."""
    if (body.source_id is None) == (body.task_id is None):
        raise HTTPException(422, {"message": "exactly one of source_id and task_id is needed"})
    if not body.text.strip():
        raise HTTPException(422, {"message": "the feedback is empty"})
    source = await _feedback_source(body)
    if not source:
        raise HTTPException(404, {"message": "unknown step"})
    if not source["target"]:
        raise HTTPException(422, {"message": "a deterministic or human step: no agent learns from feedback on it"})
    if body.scope == "instrument" and not source["conid"]:
        raise HTTPException(422, {"message": "this step has no instrument"})
    record = Feedback(
        **source["target"], scope=body.scope, text=body.text.strip(), conid=source["conid"], symbol=source["symbol"],
        source_id=source["id"], source_kind=source["kind"], source_summary=(source["summary"] or "")[:500],
        idea_id=source["idea_id"], task_id=source["task_id"], trace_id=source["trace_id"])
    try:
        written = await record_feedback(record)
    except httpx.HTTPError as exc:
        raise HTTPException(503, {"message": f"knowledge service: {type(exc).__name__}: {exc}"}) from None
    if not written:
        raise HTTPException(503, {"message": "knowledge service not configured"})
    log.info(json.dumps({"event": "feedback_added", "id": str(record.id), "agent": record.agent,
                         "task_type": record.task_type, "scope": record.scope, "symbol": record.symbol}))
    return {"id": str(record.id)}


@app.post("/api/feedback/{feedback_id}/active")
async def switch_feedback(feedback_id: uuid.UUID, body: FeedbackActive) -> dict:
    """Switches a feedback on or off; its text cannot be edited (what an agent was told stays traceable)."""
    try:
        return await set_feedback_active(str(feedback_id), body.active)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, {"message": "unknown feedback"}) from None
    except httpx.HTTPError as exc:
        raise HTTPException(503, {"message": f"knowledge service: {type(exc).__name__}: {exc}"}) from None


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), log_level="warning")  # noqa: S104
    return 0
