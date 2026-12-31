from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from auxin_schemas.schedule import DEFAULT_SCHEDULE, TIMEZONE, Job, JobSchedule, effective_schedule, next_run

ZONE = ZoneInfo(TIMEZONE)
THURSDAY = datetime(2026, 12, 31, 12, 0, tzinfo=ZONE)


def test_stored_schedule_overrides_only_its_job():
    schedules = effective_schedule({"scan": {"time": "08:00", "days": ["fri", "mon"]}, "gone": {}})
    assert schedules[Job.SCAN] == JobSchedule(time="08:00", days=["mon", "fri"])
    assert schedules[Job.RISK] == DEFAULT_SCHEDULE[Job.RISK]


@pytest.mark.parametrize("bad", [{"time": "9:00", "days": ["mon"]}, {"time": "24:00", "days": ["mon"]},
                                 {"time": "09:00", "days": []}, {"time": "09:00", "days": ["hétfő"]}])
def test_invalid_schedule_is_rejected(bad):
    with pytest.raises(ValidationError):
        JobSchedule.model_validate(bad)


def test_next_run():
    workdays = DEFAULT_SCHEDULE[Job.REVIEW]
    assert next_run(workdays, THURSDAY) == datetime(2026, 12, 31, 15, 30, tzinfo=ZONE)
    assert next_run(DEFAULT_SCHEDULE[Job.SCAN], THURSDAY) == datetime(2027, 1, 1, 9, 0, tzinfo=ZONE)
    weekly = JobSchedule(time="09:00", days=["thu"])  # today's time has passed: a week later
    assert next_run(weekly, THURSDAY) == datetime(2027, 1, 7, 9, 0, tzinfo=ZONE)
    assert next_run(JobSchedule(enabled=False, time="09:00", days=["thu"]), THURSDAY) is None
