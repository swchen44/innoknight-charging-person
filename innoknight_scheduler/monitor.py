from __future__ import annotations

import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

from .browser_session import BrowserLoginConfig, login_with_browser
from .client import InnoKnightClient
from .scheduler import _parse_schedule_date


def main() -> int:
    username = os.environ["INNOKNIGHT_USERNAME"]
    password = os.environ["INNOKNIGHT_PASSWORD"]
    name = os.environ["INNOKNIGHT_DEVICE_NAME"]
    client = InnoKnightClient()
    client.session = login_with_browser(BrowserLoginConfig(
        username=username, password=password,
        chrome_path=os.environ["INNOKNIGHT_CHROME_PATH"],
    ))
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    print(f"檢查時間（台北）: {now.isoformat(timespec='seconds')}")
    records = []
    for schedule in client.list_schedules():
        device = schedule.get("Device")
        day = _parse_schedule_date(schedule.get("date"))
        if not isinstance(device, dict) or device.get("name") != name or day is None or day < now.date():
            continue
        enabled = schedule.get("enable")
        is_enabled = enabled is True or enabled == 1
        try:
            end_time = time.fromisoformat(str(schedule.get("end_time")))
            start_time = time.fromisoformat(str(schedule.get("start_time")))
            finished = day == now.date() and start_time < end_time <= now.time().replace(tzinfo=None)
        except ValueError:
            finished = False
        if not finished:
            records.append(is_enabled)
        print(f"日期={day} 時間={schedule.get('start_time')}–{schedule.get('end_time')} "
              f"狀態={'啟用' if is_enabled else '停用或未知'}{'（時段已結束）' if finished else ''}")
    if not records:
        print("未找到今天或未來的目標充電樁預約")
        return 1
    return 0 if all(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
