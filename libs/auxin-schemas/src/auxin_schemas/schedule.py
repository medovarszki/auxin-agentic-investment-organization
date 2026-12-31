"""When the scheduler's jobs run: the defaults, and the human's changes on top (dashboard, "Ütemezés" tab).

The knowledge base stores only changed jobs (job_schedules); a job without a row runs at its default.
"""
from collections.abc import Mapping
from datetime import datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

TIMEZONE = "Europe/Budapest"


class Job(StrEnum):
    SCAN = "scan"
    RISK = "risk"
    REVIEW = "review"
    EVALUATE = "evaluate"


class Weekday(StrEnum):
    MON = "mon"
    TUE = "tue"
    WED = "wed"
    THU = "thu"
    FRI = "fri"
    SAT = "sat"
    SUN = "sun"


WEEK = tuple(Weekday)  # Monday first, like datetime.weekday()
WORKDAYS = list(WEEK[:5])


class JobSchedule(BaseModel):
    """One job: at `time` (Europe/Budapest) on `days`; a disabled job does not run by itself."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # HH:MM
    days: list[Weekday] = Field(min_length=1)

    @field_validator("days")
    @classmethod
    def _in_week_order(cls, days: list[Weekday]) -> list[Weekday]:
        return [d for d in WEEK if d in days]

    @property
    def at(self) -> time:
        return time.fromisoformat(self.time)


DEFAULT_SCHEDULE: dict[Job, JobSchedule] = {
    job: JobSchedule(time=at, days=WORKDAYS)
    for job, at in ((Job.SCAN, "09:00"), (Job.RISK, "15:00"), (Job.REVIEW, "15:30"), (Job.EVALUATE, "21:00"))
}


def effective_schedule(stored: Mapping[str, Mapping]) -> dict[Job, JobSchedule]:
    """Every job's schedule: the stored one where there is one, else the default. Unknown jobs are ignored."""
    return {job: JobSchedule.model_validate(stored[job]) if job in stored else default
            for job, default in DEFAULT_SCHEDULE.items()}


def next_run(schedule: JobSchedule, now: datetime) -> datetime | None:
    """The first run after `now` (timezone-aware); None for a disabled job."""
    if not schedule.enabled:
        return None
    zone = ZoneInfo(TIMEZONE)
    today = now.astimezone(zone).date()
    for offset in range(8):  # 7: the same weekday next week, when today's time has passed
        day = today + timedelta(days=offset)
        at = datetime.combine(day, schedule.at, tzinfo=zone)
        if WEEK[day.weekday()] in schedule.days and at > now:
            return at
    return None
