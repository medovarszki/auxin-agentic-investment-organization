from apscheduler.schedulers.asyncio import AsyncIOScheduler

from auxin_schemas.schedule import TIMEZONE, Job, effective_schedule
from auxin_scheduler.app import apply_schedule


def test_apply_schedule_adds_changes_and_removes_jobs():
    scheduler, applied = AsyncIOScheduler(timezone=TIMEZONE), {}
    assert apply_schedule(scheduler, applied, effective_schedule({})) == list(Job)
    assert apply_schedule(scheduler, applied, effective_schedule({})) == []  # unchanged jobs are left alone

    changed = effective_schedule({"scan": {"time": "10:15", "days": ["sat", "mon"]},
                                  "review": {"enabled": False, "time": "15:30", "days": ["mon"]}})
    assert apply_schedule(scheduler, applied, changed) == [Job.SCAN, Job.REVIEW]
    triggers = {job.id: str(job.trigger) for job in scheduler.get_jobs()}
    assert "review" not in triggers
    assert triggers["scan"] == "cron[day_of_week='mon,sat', hour='10', minute='15']"
