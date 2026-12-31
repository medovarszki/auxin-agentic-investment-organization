"""auxin-scheduler: timed A2A triggers on workdays (Europe/Budapest), deterministic, no LLM.

  serve            run the scheduler (the container's normal mode)
  run-job <job>    run one job now and print its result (scan | risk | review | evaluate)

Jobs, with their default times: 09:00 scan -> Research (Market & Sentiment), 15:00 risk -> Risk (before the review:
its alerts go into the review requests, its forced reductions are placed with the review's pending orders), 15:30
review -> Portfolio Manager, 21:00 evaluate: closed positions -> decision_outcome (decision log) -> Research ->
lesson. The human changes the times, days and on/off on the dashboard; `serve` reads them from the knowledge
service every few seconds (auxin_schemas.schedule). No exchange holiday calendar (6.5, 3.a); one instance per job,
a missed run is not made up.
"""
import argparse
import asyncio
import json
import logging
import sys
import uuid

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from auxin_a2a import tracing
from auxin_a2a.client import new_trace_id, send, task_summary
from auxin_schemas.knowledge import DecisionKind, DecisionRecord
from auxin_schemas.metadata import MessageType
from auxin_schemas.schedule import TIMEZONE, Job, JobSchedule, effective_schedule

from auxin_runtime.knowledge import get_schedules, record_decision
from auxin_scheduler.evaluator import new_outcomes, outcome_id

log = logging.getLogger("auxin.scheduler")

NAME = "scheduler"
MISFIRE_GRACE_S = 300
SYNC_INTERVAL_S = 15


async def _send(recipient: str, type: MessageType, subject: str, payload: dict, flow_id: str, trace_id: str) -> dict:
    return task_summary(await send(sender=NAME, recipient=recipient, type=type, subject=subject, payload=payload,
                                   task_id=flow_id, correlation_id=flow_id, trace_id=trace_id))


async def scan() -> dict:
    flow_id = str(uuid.uuid4())
    return await _send("research", MessageType.SCAN_TRIGGER, "scan_trigger (scheduled)", {},
                       flow_id, new_trace_id())


async def risk() -> dict:
    flow_id = str(uuid.uuid4())
    return await _send("risk", MessageType.RISK_TRIGGER, "risk_trigger (scheduled)", {}, flow_id, new_trace_id())


async def review() -> dict:
    flow_id = str(uuid.uuid4())
    return await _send("portfolio-manager", MessageType.REVIEW_TRIGGER, "review_trigger (scheduled)", {},
                       flow_id, new_trace_id())


async def evaluate() -> dict:
    """Each new closed position: decision_outcome into the log, then to Research for a lesson, one after the other."""
    flow_id, trace_id = str(uuid.uuid4()), new_trace_id()
    results = []
    for outcome in await new_outcomes():
        await record_decision(DecisionRecord(
            id=outcome_id(outcome), kind=DecisionKind.DECISION_OUTCOME, agent=NAME,
            summary=f"{outcome.symbol} closed: {outcome.return_pct:+.2f}% ({outcome.realized_pnl:+.2f}) "
                    f"in {outcome.holding_days} days",
            conid=outcome.conid, symbol=outcome.symbol, decision_id=outcome.decision_id,
            payload=outcome.model_dump(mode="json"), correlation_id=flow_id, trace_id=trace_id, task_id=flow_id))
        task = await _send("research", MessageType.DECISION_OUTCOME,
                           f"Outcome: {outcome.symbol} {outcome.return_pct:+.2f}%", outcome.model_dump(mode="json"),
                           flow_id, trace_id)
        results.append({"symbol": outcome.symbol, "return_pct": outcome.return_pct, "research": task})
    return {"closed_positions": results}


JOBS = {Job.SCAN: scan, Job.RISK: risk, Job.REVIEW: review, Job.EVALUATE: evaluate}


async def _logged(name: str) -> None:
    log.info(json.dumps({"event": "job_started", "job": name}))
    try:
        result = await JOBS[name]()
        log.info(json.dumps({"event": "job_finished", "job": name, "result": result}, default=str))
    except Exception as exc:  # a failed job is logged; the next run is the next scheduled time, no retry
        log.exception("job failed")
        log.info(json.dumps({"event": "job_failed", "job": name, "error": f"{type(exc).__name__}: {exc}"}))


def apply_schedule(scheduler: AsyncIOScheduler, applied: dict[Job, JobSchedule],
                   schedules: dict[Job, JobSchedule]) -> list[Job]:
    """Brings the scheduler in line with `schedules` and returns the changed jobs. Unchanged jobs are not touched:
    re-adding one computes its next run from now, which could skip a run that is just due."""
    changed = [job for job, schedule in schedules.items() if applied.get(job) != schedule]
    for job in changed:
        schedule = schedules[job]
        if schedule.enabled:
            trigger = CronTrigger(day_of_week=",".join(schedule.days), hour=schedule.at.hour,
                                  minute=schedule.at.minute, timezone=TIMEZONE)
            scheduler.add_job(_logged, trigger, args=[job], id=job, replace_existing=True, max_instances=1,
                              coalesce=True, misfire_grace_time=MISFIRE_GRACE_S)
        elif scheduler.get_job(job):
            scheduler.remove_job(job)
        applied[job] = schedule
    return changed


async def _serve() -> None:
    scheduler, applied = AsyncIOScheduler(timezone=TIMEZONE), {}
    scheduler.start()
    while True:
        # Until the first successful read nothing is scheduled: a job the human switched off must not run at its
        # default. After that a failed read keeps the last schedule.
        try:
            for name in apply_schedule(scheduler, applied, effective_schedule(await get_schedules())):
                job = scheduler.get_job(name)
                log.info(json.dumps({"event": "job_scheduled" if job else "job_disabled", "job": name,
                                     "next_run": job and job.next_run_time}, default=str))
        except Exception as exc:
            log.warning(json.dumps({"event": "schedule_read_failed", "error": f"{type(exc).__name__}: {exc}"}))
        await asyncio.sleep(SYNC_INTERVAL_S)


def main() -> int:
    parser = argparse.ArgumentParser(prog="auxin-scheduler")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the scheduler")
    run = sub.add_parser("run-job", help="run one job now")
    run.add_argument("job", choices=sorted(JOBS))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    tracing.setup("scheduler")
    if args.command == "serve":
        asyncio.run(_serve())
        return 0
    result = asyncio.run(JOBS[args.job]())
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0
