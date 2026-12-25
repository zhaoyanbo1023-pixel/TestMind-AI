# -*- coding: utf-8 -*-
"""后台定时调度服务：支持 interval 与 cron（HH:MM 及标准 5 段表达式）周期巡检执行。"""

from __future__ import annotations

import calendar
import json
import os
import re
import threading
from datetime import datetime, timedelta
from typing import Any

from flask import Flask

import db
import test_runner

_SCHED_LOCK = threading.RLock()
_STOP_EVENT = threading.Event()
_SCHED_THREAD: threading.Thread | None = None
_SCHED_APP: Flask | None = None
_TRIGGERING_IDS: set[int] = set()

_MONTH_ALIASES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_ALIASES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _format_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(ts: str | None) -> datetime | None:
    raw = (ts or "").strip()
    if not raw:
        return None
    try:
        cleaned = raw[:-1] if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(cleaned)
        return dt.replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _parse_cron_atom(
    token: str,
    min_val: int,
    max_val: int,
    aliases: dict[str, int] | None = None,
) -> int:
    low = token.strip().lower()
    if aliases and low in aliases:
        return aliases[low]
    if not re.fullmatch(r"-?\d+", low):
        raise ValueError(f"非法 Cron 字段值: {token}")
    num = int(low)
    if num < min_val or num > max_val:
        raise ValueError(f"Cron 数值越界 ({min_val}..{max_val}): {token}")
    return num


def _parse_cron_field(
    expr: str,
    min_val: int,
    max_val: int,
    *,
    aliases: dict[str, int] | None = None,
    wrap_seven_to_zero: bool = False,
) -> tuple[set[int], bool]:
    raw = expr.strip()
    if not raw:
        raise ValueError("Cron 字段不能为空")
    if raw == "*":
        vals = set(range(min_val, max_val + 1))
        if wrap_seven_to_zero and 7 in vals:
            vals.discard(7)
            vals.add(0)
        return vals, True

    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"非法 Cron 列表项: {expr}")

        step = 1
        if "/" in part:
            base_part, step_part = part.split("/", 1)
            if "/" in step_part or not step_part.isdigit():
                raise ValueError(f"非法 Cron 步长: {part}")
            step = int(step_part)
            if step <= 0:
                raise ValueError(f"Cron 步长必须大于 0: {part}")
        else:
            base_part = part

        if base_part == "*":
            start, end = min_val, max_val
        elif "-" in base_part:
            lo_s, hi_s = base_part.split("-", 1)
            start = _parse_cron_atom(lo_s, min_val, max_val, aliases)
            end = _parse_cron_atom(hi_s, min_val, max_val, aliases)
            if start > end:
                raise ValueError(f"Cron 范围起点大于终点: {part}")
        else:
            val = _parse_cron_atom(base_part, min_val, max_val, aliases)
            if "/" in part:
                start, end = val, max_val
            else:
                start, end = val, val

        for v in range(start, end + 1, step):
            if wrap_seven_to_zero and v == 7:
                result.add(0)
            else:
                result.add(v)

    if not result:
        raise ValueError(f"Cron 字段未匹配任何值: {expr}")
    return result, False


def _next_cron_5field(cron_expr: str, base_dt: datetime) -> datetime:
    fields = cron_expr.split()
    if len(fields) != 5:
        raise ValueError(f"标准 Cron 必须为 5 段或 HH:MM，收到: {cron_expr}")

    allowed_mins, _ = _parse_cron_field(fields[0], 0, 59)
    allowed_hours, _ = _parse_cron_field(fields[1], 0, 23)
    allowed_doms, dom_wild = _parse_cron_field(fields[2], 1, 31)
    allowed_months, _ = _parse_cron_field(fields[3], 1, 12, aliases=_MONTH_ALIASES)
    allowed_dows, dow_wild = _parse_cron_field(
        fields[4], 0, 7, aliases=_DOW_ALIASES, wrap_seven_to_zero=True
    )

    candidate = base_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = base_dt + timedelta(days=366 * 4)

    while candidate <= limit:
        if candidate.month not in allowed_months:
            if candidate.month == 12:
                candidate = candidate.replace(year=candidate.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
            continue

        # 检查当前月份天数与 dom/dow 条件
        _, max_day = calendar.monthrange(candidate.year, candidate.month)
        if candidate.day > max_day:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        dom_match = candidate.day in allowed_doms
        cron_dow = (candidate.weekday() + 1) % 7  # Sun=0, Mon=1..Sat=6
        dow_match = cron_dow in allowed_dows

        if dom_wild and dow_wild:
            day_ok = True
        elif dom_wild:
            day_ok = dow_match
        elif dow_wild:
            day_ok = dom_match
        else:
            day_ok = dom_match or dow_match

        if not day_ok:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if candidate.hour not in allowed_hours:
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue

        if candidate.minute not in allowed_mins:
            candidate = candidate + timedelta(minutes=1)
            continue

        return candidate

    raise ValueError(f"Cron 表达式在未来 4 年内无有效触发时间: {cron_expr}")


def compute_next_run_at(
    schedule_type: str,
    interval_seconds: int = 3600,
    cron_expr: str = "",
    from_dt: datetime | None = None,
) -> str:
    """计算下一次调度时间（YYYY-MM-DD HH:MM:SS），同时校验调度参数合法性。"""
    base = (from_dt or datetime.now()).replace(microsecond=0)
    stype = (schedule_type or "interval").strip().lower()

    if stype == "interval":
        try:
            sec = int(interval_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("interval_seconds 必须为整数") from exc
        if sec < 1:
            raise ValueError("interval_seconds 必须 >= 1")
        return _format_dt(base + timedelta(seconds=sec))

    if stype == "cron":
        expr = (cron_expr or "").strip()
        if not expr:
            raise ValueError("cron_expr 不能为空")

        hhmm = _HHMM_RE.match(expr)
        if hhmm:
            hour = int(hhmm.group(1))
            minute = int(hhmm.group(2))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(f"非法 HH:MM 时间: {expr}")
            candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= base:
                candidate += timedelta(days=1)
            return _format_dt(candidate)

        return _format_dt(_next_cron_5field(expr, base))

    raise ValueError(f"不支持的调度类型: {schedule_type}")


def _parse_case_ids(raw: Any) -> list[int] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        ids = [int(x) for x in raw if str(x).strip().isdigit()]
        return ids or None
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            ids = [int(x) for x in parsed if str(x).strip().isdigit()]
            return ids or None
    except Exception:
        pass
    return None


def _execute_schedule_record(
    flask_app: Flask,
    schedule: dict[str, Any],
    *,
    trigger_type: str = "schedule",
    triggered_by: str = "",
    audit_action: str = "schedule.auto_run",
) -> dict[str, Any]:
    sid = int(schedule["id"])
    pid = int(schedule["project_id"])
    env_id = schedule.get("env_id")
    module = str(schedule.get("module") or "全部模块")
    case_ids = _parse_case_ids(schedule.get("case_ids_json"))
    concurrency = max(1, min(10, int(schedule.get("concurrency") or 1)))
    actor = triggered_by or f"schedule:{schedule.get('name', sid)}"

    outcome = test_runner.execute_suite(
        flask_app,
        project_id=pid,
        env_id=int(env_id) if env_id is not None else None,
        module=module,
        case_ids=case_ids,
        concurrency=concurrency,
        trigger_type=trigger_type,
        triggered_by=actor,
        async_mode=False,
    )

    now_dt = datetime.now().replace(microsecond=0)
    now_str = _format_dt(now_dt)
    try:
        next_run_at = compute_next_run_at(
            str(schedule.get("schedule_type", "interval")),
            int(schedule.get("interval_seconds", 3600) or 3600),
            str(schedule.get("cron_expr", "") or ""),
            from_dt=now_dt,
        )
    except ValueError:
        next_run_at = _format_dt(now_dt + timedelta(seconds=3600))

    run_obj = outcome.get("run") if isinstance(outcome, dict) else None
    run_id = int(run_obj["id"]) if isinstance(run_obj, dict) and run_obj.get("id") else schedule.get("last_run_id")

    updated = db.update_schedule(
        sid,
        {
            "last_run_id": run_id,
            "last_run_at": now_str,
            "next_run_at": next_run_at,
        },
    )

    detail: dict[str, Any] = {
        "schedule_name": schedule.get("name", ""),
        "schedule_type": schedule.get("schedule_type", "interval"),
        "module": module,
        "env_id": env_id,
        "next_run_at": next_run_at,
    }
    status_code = 200
    if "error" in outcome:
        detail["error"] = outcome["error"]
        status_code = 400
    elif run_obj:
        detail["run_id"] = run_obj.get("id")
        detail["run_code"] = run_obj.get("run_code")
        detail["pass_rate"] = run_obj.get("pass_rate")
        detail["failed"] = run_obj.get("failed")

    db.write_audit_log(
        audit_action,
        username=actor,
        role="system",
        project_id=pid,
        resource_type="schedule",
        resource_id=str(sid),
        detail_json=detail,
        status_code=status_code,
    )

    return {
        "schedule": updated or schedule,
        **outcome,
    }


def process_due_schedules(
    flask_app: Flask,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """扫描已启用的定时任务，初始化缺失的 next_run_at 并触发到期任务。"""
    cur_dt = (now or datetime.now()).replace(microsecond=0)
    schedules = db.list_schedules(enabled_only=True)
    executed: list[dict[str, Any]] = []

    for sched in schedules:
        sid = int(sched["id"])
        next_str = str(sched.get("next_run_at") or "").strip()
        if not next_str:
            try:
                computed = compute_next_run_at(
                    str(sched.get("schedule_type", "interval")),
                    int(sched.get("interval_seconds", 3600) or 3600),
                    str(sched.get("cron_expr", "") or ""),
                    from_dt=cur_dt,
                )
                db.update_schedule(sid, {"next_run_at": computed})
            except Exception:
                pass
            continue

        due_dt = _parse_dt(next_str)
        if due_dt is None or due_dt > cur_dt:
            continue

        with _SCHED_LOCK:
            if sid in _TRIGGERING_IDS:
                continue
            _TRIGGERING_IDS.add(sid)

        try:
            res = _execute_schedule_record(
                flask_app,
                sched,
                trigger_type="schedule",
                triggered_by=f"schedule:{sched.get('name', sid)}",
                audit_action="schedule.auto_run",
            )
            executed.append(res)
        finally:
            with _SCHED_LOCK:
                _TRIGGERING_IDS.discard(sid)

    return executed


def _scheduler_loop(flask_app: Flask, poll_interval: float) -> None:
    interval = max(0.1, float(poll_interval))
    while not _STOP_EVENT.is_set():
        try:
            process_due_schedules(flask_app)
        except Exception:
            pass
        if _STOP_EVENT.wait(timeout=interval):
            break


def is_scheduler_running() -> bool:
    with _SCHED_LOCK:
        return _SCHED_THREAD is not None and _SCHED_THREAD.is_alive()


def start_scheduler(flask_app: Flask, poll_interval: float = 5.0) -> bool:
    """幂等启动后台守护定时调度线程；测试模式或 TESTMIND_ENABLE_SCHEDULER=0 时禁止启动。"""
    global _SCHED_THREAD, _SCHED_APP
    if flask_app.config.get("TESTING") or os.environ.get("TESTMIND_ENABLE_SCHEDULER") == "0":
        return False

    with _SCHED_LOCK:
        if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
            return True
        _STOP_EVENT.clear()
        _SCHED_APP = flask_app
        thread = threading.Thread(
            target=_scheduler_loop,
            args=(flask_app, poll_interval),
            name="testmind-scheduler",
            daemon=True,
        )
        _SCHED_THREAD = thread
        thread.start()
        return True


def stop_scheduler(timeout: float = 5.0) -> None:
    """优雅停止后台调度线程。"""
    global _SCHED_THREAD, _SCHED_APP
    with _SCHED_LOCK:
        thread = _SCHED_THREAD
        _STOP_EVENT.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=max(0.1, float(timeout)))
    with _SCHED_LOCK:
        _SCHED_THREAD = None
        _SCHED_APP = None


def trigger_schedule_now(
    flask_app: Flask,
    schedule_id: int,
    triggered_by: str = "",
) -> dict[str, Any]:
    """立即执行指定定时任务，并更新 last_run_id / last_run_at / next_run_at。"""
    sched = db.get_schedule(int(schedule_id))
    if not sched:
        return {"error": f"定时任务不存在（ID={schedule_id}）"}
    actor = triggered_by or f"schedule:{sched.get('name', schedule_id)}"
    return _execute_schedule_record(
        flask_app,
        sched,
        trigger_type="schedule",
        triggered_by=actor,
        audit_action="schedule.manual_trigger",
    )
