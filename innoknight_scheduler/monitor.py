from __future__ import annotations

import os
from datetime import datetime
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
        records.append(enabled is True or enabled == 1)
        print(f"日期={day} 時間={schedule.get('start_time')}–{schedule.get('end_time')} "
              f"狀態={'啟用' if records[-1] else '停用或未知'}")
    if not records:
        print("未找到今天或未來的目標充電樁預約")
        return 1
    return 0 if all(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
