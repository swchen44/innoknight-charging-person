from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from innoknight_scheduler.automation import AutomationConfig
from innoknight_scheduler.weekly import run_weekly_workflow, thursday_anchor


@pytest.mark.parametrize("day", [date(2027, 1, 7), date(2027, 1, 8), date(2027, 1, 9)])
def test_delayed_runs_keep_same_week(day):
    assert thursday_anchor(day) == date(2027, 1, 7)


def test_delayed_run_does_not_create_already_started_window():
    class FakeClient:
        def list_schedules(self):
            return []

        def list_devices(self, *args, **kwargs):
            return [{"name": "charger", "id": 1}]

    result = run_weekly_workflow(
        FakeClient(), AutomationConfig(device_name="charger", start_time="00:15"),
        today=date(2027, 1, 9), execute=False,
        now=datetime(2027, 1, 9, 7, 0, tzinfo=ZoneInfo("Asia/Taipei")),
    )
    assert result.skipped_reason == "schedule_window_started"
    assert "2027-01-09 充電時間已開始" in " ".join(result.log_lines)
    assert "將新增: 2027-01-10" in " ".join(result.log_lines)
    assert "將新增: 2027-01-15" in " ".join(result.log_lines)
    assert "將新增: 2027-01-16" not in " ".join(result.log_lines)
