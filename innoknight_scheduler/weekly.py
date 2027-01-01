from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .automation import (
    AutomationConfig,
    AutomationResult,
    _find_device,
    _find_device_from_schedules,
    _has_schedule_target,
)
from .client import InnoKnightClient
from .scheduler import _normalize_time, _parse_schedule_date, build_schedule_payload


def thursday_anchor(today: date) -> date:
    """Use the latest Thursday, including when a scheduled run is delayed."""
    return today - timedelta(days=(today.weekday() - 3) % 7)


def _belongs_to(schedule: dict[str, Any], device: dict[str, Any], name: str) -> bool:
    nested = schedule.get("Device")
    if isinstance(nested, dict) and nested.get("name"):
        return bool(nested["name"] == name)
    device_id = (device.get("device_id") or device.get("schedule_device_id")
                 or device.get("id") or device.get("device_uid"))
    return (device_id is not None and schedule.get("device_id") is not None
            and str(schedule["device_id"]) == str(device_id))


def _matches(schedule: dict[str, Any], day: date, config: AutomationConfig) -> bool:
    return (
        not schedule.get("weekly")
        and schedule.get("enable") is not False
        and _parse_schedule_date(schedule.get("date")) == day
        and _normalize_time(schedule.get("start_time")) == _normalize_time(config.start_time)
        and _normalize_time(schedule.get("end_time")) == _normalize_time(config.end_time)
    )


def _overlaps(schedule: dict[str, Any], day: date, config: AutomationConfig) -> bool:
    # Weekly schedules may apply on this day; report a conflict rather than deleting them.
    if not schedule.get("weekly") and _parse_schedule_date(schedule.get("date")) != day:
        return False
    start = _normalize_time(schedule.get("start_time"))
    end = _normalize_time(schedule.get("end_time"))
    if not start or not end:
        return True
    # Treat ranges crossing midnight conservatively.
    if start >= end:
        return True
    return start < config.end_time and config.start_time < end


def run_weekly_workflow(
    client: InnoKnightClient, config: AutomationConfig, *, today: date, execute: bool,
    now: datetime | None = None,
) -> AutomationResult:
    now = now or datetime.now(ZoneInfo("Asia/Taipei"))
    result = AutomationResult()
    schedules = client.list_schedules()
    devices = client.list_devices(config.device_name, stop_name=config.device_name)
    device = _find_device(devices, config.device_name) or _find_device_from_schedules(schedules, config.device_name)
    if device is None:
        device = _find_device(client.list_devices(stop_name=config.device_name), config.device_name)
    if device is None or not (_has_schedule_target(device) or device.get("id")):
        result.skipped_reason = "device_not_found"
        result.log_lines.append("找不到目標充電樁或設備識別資料。")
        return result

    # Remove only expired one-time schedules for this device.
    for schedule in schedules:
        day = _parse_schedule_date(schedule.get("date"))
        schedule_id = schedule.get("id")
        if (schedule.get("weekly") or day is None or day >= today or schedule_id is None
                or not _belongs_to(schedule, device, config.device_name)):
            continue
        result.log_lines.append(f"清除過期預約: {day} id={schedule_id}")
        if execute:
            response = client.remove_schedule(schedule_id)
            if not response.get("success", False):
                result.skipped_reason = "schedule_remove_failed"
                result.log_lines.append("清除過期預約失敗，停止流程。")
                return result
        result.removed_schedule_ids.append(schedule_id)

    if execute:
        schedules = client.list_schedules()
    anchor = thursday_anchor(today)
    for offset in range(2, 9):
        day = anchor + timedelta(days=offset)
        if day < today:
            continue
        relevant = [s for s in schedules if _belongs_to(s, device, config.device_name)]
        if any(_matches(s, day, config) for s in relevant):
            result.log_lines.append(f"{day} 已確認存在預約。")
            continue
        if day == today and now.time().replace(tzinfo=None) >= time.fromisoformat(config.start_time):
            result.skipped_reason = "schedule_window_started"
            result.log_lines.append(f"{day} 充電時間已開始，無法補建。")
            continue
        if any(_overlaps(s, day, config) for s in relevant):
            result.skipped_reason = "schedule_conflict"
            result.log_lines.append(f"{day} 有重疊預約，保留現有資料，請人工確認。")
            continue
        if not execute:
            result.log_lines.append(f"將新增: {day} {config.start_time}~{config.end_time}")
            continue
        response = client.set_schedule(device=device, schedule_payload=build_schedule_payload(
            target_date=day, start_time=config.start_time, end_time=config.end_time
        ))
        # Even if the server reports failure, check whether it actually saved the reservation.
        schedules = client.list_schedules()
        if any(_belongs_to(s, device, config.device_name) and _matches(s, day, config) for s in schedules):
            result.created = True
            result.log_lines.append(f"{day} 新增後已確認存在預約。")
        else:
            result.skipped_reason = "schedule_set_failed"
            result.log_lines.append(f"{day} 新增後無法確認: {response.get('message', '')}")
    return result
