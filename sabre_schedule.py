"""세이버자동조회 주간 예약 실행 공통 관리·스케줄러 연동·실행 계층."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import sabre_core as c
import sabre_room as rm
import sabre_terminal as t

BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
SCHEDULES_PATH = BASE_DIR / "sabre-schedules.json"
ROUTES_PATH = BASE_DIR / "sabre-routes.json"
CONFIG_PATH = BASE_DIR / "sabre-config.json"
LOGS_DIR = BASE_DIR / "logs"

SCHEMA_VERSION = "sabre-schedules-v1"
TASK_FOLDER = "\\SabreAutoLookup\\"
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
CLOCK_GUARD_SETTLE_SEC = 2.0
CLOCK_GUARD_DRIFT_THRESHOLD_SEC = 30.0
CLOCK_GUARD_EARLY_TOLERANCE_MIN = 2.0
CLOCK_GUARD_LATE_TOLERANCE_MIN = 20.0
CLOCK_GUARD_EVENT_LOOKBACK_SEC = 120
CLOCK_GUARD_EVENT_DELTA_MS = 60_000
FORBIDDEN_SECRET_KEYS = {
    "password", "passwd", "pwd", "token", "githubtoken",
    "cookie", "cookies", "secret", "apikey", "agentid",
}

WEEKDAYS: tuple[dict[str, Any], ...] = (
    {"id": "mon", "short_ko": "월", "full_ko": "월요일", "schtasks_day": "MON", "ps_day": "Monday", "weekday_index": 0},
    {"id": "tue", "short_ko": "화", "full_ko": "화요일", "schtasks_day": "TUE", "ps_day": "Tuesday", "weekday_index": 1},
    {"id": "wed", "short_ko": "수", "full_ko": "수요일", "schtasks_day": "WED", "ps_day": "Wednesday", "weekday_index": 2},
    {"id": "thu", "short_ko": "목", "full_ko": "목요일", "schtasks_day": "THU", "ps_day": "Thursday", "weekday_index": 3},
    {"id": "fri", "short_ko": "금", "full_ko": "금요일", "schtasks_day": "FRI", "ps_day": "Friday", "weekday_index": 4},
    {"id": "sat", "short_ko": "토", "full_ko": "토요일", "schtasks_day": "SAT", "ps_day": "Saturday", "weekday_index": 5},
    {"id": "sun", "short_ko": "일", "full_ko": "일요일", "schtasks_day": "SUN", "ps_day": "Sunday", "weekday_index": 6},
)
DAY_IDS: tuple[str, ...] = tuple(w["id"] for w in WEEKDAYS)
DAY_BY_ID: dict[str, dict[str, Any]] = {w["id"]: w for w in WEEKDAYS}

_DAY_ALIASES: dict[str, str] = {}
for _w in WEEKDAYS:
    for _tok in (_w["id"], _w["short_ko"], _w["full_ko"], _w["schtasks_day"], _w["ps_day"]):
        _DAY_ALIASES[_tok.lower()] = _w["id"]

STATUS_LABELS_KO: dict[str, str] = {
    "completed": "완료",
    "partial_failed": "일부 실패",
    "failed": "실패",
    "skipped_duplicate": "중복으로 건너뜀",
    "skipped_clock_jump": "시계 점프로 건너뜀",
    "running": "실행 중",
    "paused": "일시정지",
    "crashed": "비정상 종료",
    "waiting_okta": "인증 대기",
    "auth_config_needed": "계정 설정 필요",
    "auth_failed": "인증 실패",
    "auth_timeout": "인증 시간 초과",
    "config_error": "설정 오류",
    "config_needed": "설정 확인 필요",
    "expired": "조회 기간 만료",
    "no_valid_routes": "유효 대상 없음",
    "storage_failed": "저장 실패",
    "lock_recovery_needed": "잠금 확인 필요",
    "disabled": "사용 안 함",
    "not_run": "실행 이력 없음",
}


def status_label_ko(status: str | None) -> str:
    key = str(status or "").strip()
    return STATUS_LABELS_KO.get(key, key or "실행 이력 없음")


def normalize_day_id(value: str) -> str:
    key = str(value or "").strip().lower()
    if key in _DAY_ALIASES:
        return _DAY_ALIASES[key]
    raise ValueError(f"올바르지 않은 요일 식별자입니다: {value!r} (mon~sun 또는 월~일 입력)")


def task_name_for_day(day_id: str) -> str:
    return f"Schedule_{normalize_day_id(day_id)}"


def default_day_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "time": "08:30",
        "periodMode": "auto",
        "offsetDays": 3,
        "startDate": "",
        "endDate": "",
        "includeBaggage": False,
        "groups": [],
    }


DEFAULT_AUTO_ASSIGN_DAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri")


def default_schedules_payload(registered_target: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "registeredTarget": dict(registered_target or {}),
        "masterEnabled": True,
        "autoAssignDays": list(DEFAULT_AUTO_ASSIGN_DAYS),
        "autoSyncRoutes": True,
        "singleOnlyGroups": [],
        "days": {d: default_day_config() for d in DAY_IDS},
    }


def _assert_no_secret_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).strip().lower() in FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"예약 설정에 인증/비밀 키({k})를 저장할 수 없습니다.")
            _assert_no_secret_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_secret_keys(item)


def validate_day_config(day_id: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    did = normalize_day_id(day_id)
    src = raw if isinstance(raw, dict) else {}
    _assert_no_secret_keys(src)

    enabled = bool(src.get("enabled", False))
    time_str = str(src.get("time") or "08:30").strip()
    if not TIME_RE.fullmatch(time_str):
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 실행 시각 형식이 올바르지 않습니다: {time_str!r} (HH:MM)")

    mode = str(src.get("periodMode") or "auto").strip().lower()
    if mode not in ("auto", "manual"):
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 조회 기간 모드는 auto 또는 manual이어야 합니다.")

    raw_offset = src.get("offsetDays", 3)
    try:
        offset_days = int(3 if raw_offset is None or raw_offset == "" else raw_offset)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 자동 시작 오프셋은 정수여야 합니다.") from exc
    if not (0 <= offset_days <= 365):
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 자동 시작 오프셋은 0~365 사이여야 합니다.")

    start_date = c.normalize_date_text(str(src.get("startDate") or ""))
    end_date = c.normalize_date_text(str(src.get("endDate") or ""))
    if start_date:
        try:
            date.fromisoformat(start_date)
        except ValueError as exc:
            raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 조회 시작일 형식이 올바르지 않습니다: {start_date}") from exc
    if end_date:
        try:
            date.fromisoformat(end_date)
        except ValueError as exc:
            raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 조회 종료일 형식이 올바르지 않습니다: {end_date}") from exc
    if mode == "manual":
        if not start_date:
            raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 직접 지정 모드에서는 시작일이 필요합니다.")
        if end_date and date.fromisoformat(end_date) < date.fromisoformat(start_date):
            raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 종료일({end_date})이 시작일({start_date})보다 빠릅니다.")

    raw_groups = src.get("groups") or []
    if not isinstance(raw_groups, list):
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']} 노선 그룹 목록 형식이 올바르지 않습니다.")
    groups: list[str] = []
    seen: set[str] = set()
    for item in raw_groups:
        g = str(item or "").strip().upper()
        if g and g not in seen:
            seen.add(g)
            groups.append(g)

    if enabled and not groups:
        raise ValueError(f"{DAY_BY_ID[did]['full_ko']}에 배정된 노선 그룹이 없어 사용으로 설정할 수 없습니다.")

    return {
        "enabled": enabled,
        "time": time_str,
        "periodMode": mode,
        "offsetDays": offset_days,
        "startDate": start_date,
        "endDate": end_date,
        "includeBaggage": bool(src.get("includeBaggage", False)),
        "groups": groups,
    }


def _normalize_day_list(raw_days: Any) -> list[str]:
    if not isinstance(raw_days, (list, tuple)):
        return []
    seen: set[str] = set()
    for item in raw_days:
        try:
            did = normalize_day_id(str(item))
        except ValueError:
            continue
        seen.add(did)
    return [d for d in DAY_IDS if d in seen]


def _resolve_auto_assign_days(src: dict[str, Any], days_cfg: dict[str, dict[str, Any]]) -> list[str]:
    if "autoAssignDays" in src and isinstance(src.get("autoAssignDays"), (list, tuple)):
        base_days = set(_normalize_day_list(src.get("autoAssignDays")))
        return [d for d in DAY_IDS if d in base_days or days_cfg[d]["groups"]]
    active_or_grouped = [d for d in DAY_IDS if days_cfg[d]["enabled"] or days_cfg[d]["groups"]]
    return active_or_grouped if active_or_grouped else list(DEFAULT_AUTO_ASSIGN_DAYS)


def _resolve_master_enabled(src: dict[str, Any], days_cfg: dict[str, dict[str, Any]]) -> bool:
    if "masterEnabled" in src:
        return bool(src.get("masterEnabled"))
    has_groups = any(bool(days_cfg[d].get("groups")) for d in DAY_IDS)
    any_enabled = any(bool(days_cfg[d].get("enabled")) for d in DAY_IDS)
    if has_groups and not any_enabled:
        return False
    return True


def single_only_groups(payload: dict) -> set[str]:
    groups = payload.get("singleOnlyGroups") or []
    return {g.strip().upper() for g in groups if isinstance(g, str) and g.strip()}


def _remove_single_only_assignments(days: dict, blocked: set[str]) -> None:
    for day in days.values():
        day["groups"] = [g for g in day["groups"] if g not in blocked]
        if not day["groups"]:
            day["enabled"] = False


def scheduled_groups(routes: list[dict], schedules: dict) -> dict:
    excluded = single_only_groups(schedules)
    return {g: rows for g, rows in c.group_routes(routes).items() if g not in excluded}


def update_schedule_targets(routes: list[dict], schedules: dict, *, include=(), exclude=()) -> dict:
    """예약 대상 복귀 시 미배정으로 두고, 단일 전용 전환 시 모든 요일에서 해제한다."""
    available = set(c.group_routes(routes))
    included = {g.strip().upper() for g in include}
    excluded = {g.strip().upper() for g in exclude}
    unknown = (included | excluded) - available
    if unknown or included & excluded:
        raise ValueError("사용 불가 또는 중복 지정된 그룹: " + ", ".join(sorted(unknown | (included & excluded))))
    updated = deepcopy(schedules)
    blocked = (single_only_groups(updated) | excluded) - included
    updated["singleOnlyGroups"] = sorted(blocked)
    _remove_single_only_assignments(updated["days"], blocked)
    return updated


def validate_schedules_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    src = payload if isinstance(payload, dict) else {}
    _assert_no_secret_keys(src)
    days_src = src.get("days") if isinstance(src.get("days"), dict) else src
    days_out: dict[str, dict[str, Any]] = {}
    for did in DAY_IDS:
        days_out[did] = validate_day_config(did, days_src.get(did) if isinstance(days_src, dict) else None)
    blocked = single_only_groups(src)
    for day in days_out.values():
        conflict = blocked.intersection(day["groups"])
        if conflict:
            raise ValueError("단일 전용 그룹은 예약 배정할 수 없습니다: " + ", ".join(sorted(conflict)))
    reg = src.get("registeredTarget") if isinstance(src.get("registeredTarget"), dict) else {}
    master_enabled = _resolve_master_enabled(src, days_out)
    if not master_enabled:
        for did in DAY_IDS:
            days_out[did]["enabled"] = False
    auto_days = _resolve_auto_assign_days(src, days_out)
    auto_sync = bool(src.get("autoSyncRoutes", True))
    return {
        "schema": SCHEMA_VERSION,
        "registeredTarget": {str(k): v for k, v in reg.items() if str(k).lower() not in FORBIDDEN_SECRET_KEYS},
        "masterEnabled": master_enabled,
        "autoAssignDays": auto_days,
        "autoSyncRoutes": auto_sync,
        "singleOnlyGroups": sorted(blocked),
        "days": days_out,
    }


def load_schedules(path: Path = SCHEDULES_PATH) -> dict[str, Any]:
    if not path.exists():
        return default_schedules_payload()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default_schedules_payload()
    if not isinstance(raw, dict):
        return default_schedules_payload()
    days_src = raw.get("days") if isinstance(raw.get("days"), dict) else {}
    out = default_schedules_payload(raw.get("registeredTarget") if isinstance(raw.get("registeredTarget"), dict) else None)
    for did in DAY_IDS:
        day_raw = days_src.get(did)
        if isinstance(day_raw, dict):
            try:
                out["days"][did] = validate_day_config(did, day_raw)
            except ValueError:
                fixed = {**day_raw, "enabled": False}
                try:
                    out["days"][did] = validate_day_config(did, fixed)
                except ValueError:
                    out["days"][did] = default_day_config()
    blocked = single_only_groups(raw)
    out["singleOnlyGroups"] = sorted(blocked)
    _remove_single_only_assignments(out["days"], blocked)
    master_enabled = _resolve_master_enabled(raw, out["days"])
    out["masterEnabled"] = master_enabled
    if not master_enabled:
        for did in DAY_IDS:
            out["days"][did]["enabled"] = False
    out["autoAssignDays"] = _resolve_auto_assign_days(raw, out["days"])
    out["autoSyncRoutes"] = bool(raw.get("autoSyncRoutes", True))
    return out


def save_schedules(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    validated = validate_schedules_payload(payload)
    encoded = (json.dumps(validated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    c._atomic_write_bytes(path, encoded)
    return validated


COMMON_OPTION_KEYS: tuple[str, ...] = (
    "time", "periodMode", "offsetDays", "startDate", "endDate", "includeBaggage",
)


def extract_common_options(schedules: dict[str, Any]) -> dict[str, Any]:
    """주간 예약 설정에서 전 요일 공통 실행 조건(시각·기간·수화물)을 추출한다."""
    days = schedules.get("days") if isinstance(schedules, dict) else {}
    if not isinstance(days, dict):
        days = {}
    default_cfg = default_day_config()
    chosen: dict[str, Any] | None = None
    for did in DAY_IDS:
        dcfg = days.get(did)
        if isinstance(dcfg, dict) and dcfg.get("enabled"):
            chosen = dcfg
            break
    if chosen is None:
        for did in DAY_IDS:
            dcfg = days.get(did)
            if isinstance(dcfg, dict) and any(dcfg.get(k) != default_cfg[k] for k in COMMON_OPTION_KEYS):
                chosen = dcfg
                break
    if chosen is None:
        dcfg = days.get(DAY_IDS[0])
        chosen = dcfg if isinstance(dcfg, dict) else default_cfg
    return {k: chosen.get(k, default_cfg[k]) for k in COMMON_OPTION_KEYS}


def apply_common_options(
    schedules: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    """시각·조회 기간·수화물 포함 조건을 월~일 전체 요일에 동일 적용한다."""
    updated = deepcopy(schedules)
    days = updated.setdefault("days", {d: default_day_config() for d in DAY_IDS})
    for did in DAY_IDS:
        cur = days.setdefault(did, default_day_config())
        for key in COMMON_OPTION_KEYS:
            if key in options:
                cur[key] = options[key]
    return updated


def apply_options_to_days(
    schedules: dict[str, Any],
    source_day_id: str,
    target_days: list[str] | None = None,
) -> dict[str, Any]:
    src_id = normalize_day_id(source_day_id)
    updated = deepcopy(schedules)
    src_day = updated["days"][src_id]
    targets = [normalize_day_id(d) for d in target_days] if target_days else [d for d in DAY_IDS if d != src_id]
    for did in targets:
        if did == src_id:
            continue
        cur = updated["days"][did]
        for key in COMMON_OPTION_KEYS:
            cur[key] = src_day[key]
    return updated


def set_master_enabled(schedules: dict[str, Any], enabled: bool) -> dict[str, Any]:
    """주간 예약 마스터 활성화 상태를 전환하고 그룹이 있는 요일의 enabled를 동기화한다."""
    updated = deepcopy(schedules)
    master_on = bool(enabled)
    updated["masterEnabled"] = master_on
    days = updated.setdefault("days", {d: default_day_config() for d in DAY_IDS})
    for did in DAY_IDS:
        dcfg = days.setdefault(did, default_day_config())
        dcfg["enabled"] = bool(master_on and dcfg.get("groups"))
    return updated


def group_workload(rlist: list[dict[str, Any]]) -> int:
    """노선 그룹 내 세부 노선·항공일수 조합 총개수를 작업량 가중치로 반환한다."""
    return sum(max(1, len(r.get("days") or [])) for r in rlist)


def auto_assign_groups_evenly(
    routes: list[dict[str, Any]],
    schedules: dict[str, Any],
    target_days: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """예약 대상 그룹을 지정 요일들에 작업량 기준으로 균등 자동 배정한다."""
    updated = deepcopy(schedules)
    raw_targets = target_days if target_days is not None else updated.get("autoAssignDays")
    days_to_use = _normalize_day_list(raw_targets)
    if not days_to_use:
        raise ValueError("자동 배정할 요일을 1개 이상 선택하세요.")

    grouped = scheduled_groups(routes, schedules)
    updated["autoAssignDays"] = list(days_to_use)
    for did in DAY_IDS:
        updated["days"][did]["groups"] = []
        updated["days"][did]["enabled"] = False

    loads: dict[str, int] = {d: 0 for d in days_to_use}
    counts: dict[str, int] = {d: 0 for d in days_to_use}
    day_order = {d: idx for idx, d in enumerate(days_to_use)}

    # 작업량 큰 그룹부터 가장 여유 있는 요일에 배정 (LPT 균등 분배)
    weighted = sorted(
        ((group_workload(rlist), grp) for grp, rlist in grouped.items()),
        key=lambda item: (-item[0], item[1]),
    )
    for weight, grp in weighted:
        best_day = min(days_to_use, key=lambda d: (loads[d], counts[d], day_order[d]))
        updated["days"][best_day]["groups"].append(grp)
        loads[best_day] += weight
        counts[best_day] += 1

    master_on = bool(updated.get("masterEnabled", True))
    for did in days_to_use:
        updated["days"][did]["groups"] = sorted(updated["days"][did]["groups"], reverse=True)
        updated["days"][did]["enabled"] = bool(master_on and updated["days"][did]["groups"])

    return updated, {
        "targetDays": list(days_to_use),
        "totalGroups": len(grouped),
        "countsByDay": counts,
        "loadByDay": loads,
    }


def sync_routes_into_schedules(
    routes: list[dict[str, Any]],
    schedules: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """현재 노선 목록 기준으로 삭제/중지 그룹을 정리하고, 신규 미배정 그룹을 가장 여유 있는 요일에 자동 편입한다."""
    updated = deepcopy(schedules)
    grouped = scheduled_groups(routes, schedules)
    valid_groups = set(grouped.keys())
    removed: list[dict[str, str]] = []
    added: list[dict[str, str]] = []

    master_on = bool(updated.get("masterEnabled", True))
    assigned_groups: set[str] = set()
    had_any_assigned = False
    for did in DAY_IDS:
        dcfg = updated["days"][did]
        old_groups = list(dcfg.get("groups") or [])
        if old_groups:
            had_any_assigned = True
        kept: list[str] = []
        for g in old_groups:
            if g in valid_groups:
                kept.append(g)
                assigned_groups.add(g)
            else:
                removed.append({"group": g, "day": did})
        dcfg["groups"] = kept
        dcfg["enabled"] = bool(master_on and kept)

    auto_sync = bool(updated.get("autoSyncRoutes", True))
    target_days = _normalize_day_list(updated.get("autoAssignDays"))
    if not target_days:
        target_days = [d for d in DAY_IDS if updated["days"][d]["groups"]]

    # 예약이 실제로 운용 중(1개 이상 기존 배정 존재)이고 자동 반영이 켜져 있을 때만 신규 그룹 자동 편입
    if auto_sync and had_any_assigned and target_days:
        unassigned = [g for g in grouped if g not in assigned_groups]
        if unassigned:
            loads: dict[str, int] = {
                d: sum(group_workload(grouped.get(g) or []) for g in updated["days"][d]["groups"])
                for d in target_days
            }
            counts: dict[str, int] = {d: len(updated["days"][d]["groups"]) for d in target_days}
            day_order = {d: idx for idx, d in enumerate(target_days)}
            weighted = sorted(
                ((group_workload(grouped[g]), g) for g in unassigned),
                key=lambda item: (-item[0], item[1]),
            )
            for weight, grp in weighted:
                best_day = min(target_days, key=lambda d: (loads[d], counts[d], day_order[d]))
                updated["days"][best_day]["groups"].append(grp)
                updated["days"][best_day]["groups"] = sorted(updated["days"][best_day]["groups"], reverse=True)
                updated["days"][best_day]["enabled"] = master_on
                loads[best_day] += weight
                counts[best_day] += 1
                added.append({"group": grp, "day": best_day})

    return updated, {
        "changed": bool(removed or added),
        "removed": removed,
        "added": added,
    }


def add_groups_to_day(
    schedules: dict[str, Any],
    day_id: str,
    groups: list[str],
) -> dict[str, Any]:
    """지정 요일에 노선 그룹을 중복 없이 추가하고 자동 활성·배정 요일 목록을 동기화한다."""
    did = normalize_day_id(day_id)
    updated = deepcopy(schedules)
    cur_groups = list(updated["days"][did].get("groups") or [])
    seen = {str(g or "").strip().upper() for g in cur_groups if str(g or "").strip()}
    for item in groups:
        g = str(item or "").strip().upper()
        if g and g not in seen:
            seen.add(g)
            cur_groups.append(g)
    cur_groups = sorted(seen, reverse=True)
    updated["days"][did]["groups"] = cur_groups
    updated["days"][did]["enabled"] = bool(updated.get("masterEnabled", True) and cur_groups)
    if cur_groups:
        assign_days = _normalize_day_list(updated.get("autoAssignDays"))
        if did not in assign_days:
            assign_days.append(did)
            updated["autoAssignDays"] = _normalize_day_list(assign_days)
    return updated


def remove_group_from_day(
    schedules: dict[str, Any],
    day_id: str,
    group: str,
) -> dict[str, Any]:
    """지정 요일에서 특정 노선 그룹만 제외한다(타 요일 중복 배정은 유지)."""
    did = normalize_day_id(day_id)
    target = str(group or "").strip().upper()
    updated = deepcopy(schedules)
    cur_groups = [
        g for g in (updated["days"][did].get("groups") or [])
        if str(g or "").strip().upper() != target
    ]
    updated["days"][did]["groups"] = cur_groups
    updated["days"][did]["enabled"] = bool(updated.get("masterEnabled", True) and cur_groups)
    return updated


def move_group_between_days(
    schedules: dict[str, Any],
    from_day_id: str,
    to_day_id: str,
    group: str,
) -> dict[str, Any]:
    """노선 그룹을 한 요일에서 다른 요일로 이동한다."""
    src_id = normalize_day_id(from_day_id)
    dst_id = normalize_day_id(to_day_id)
    if src_id == dst_id:
        return deepcopy(schedules)
    removed = remove_group_from_day(schedules, src_id, group)
    return add_groups_to_day(removed, dst_id, [group])


def clear_day_groups(schedules: dict[str, Any], day_id: str) -> dict[str, Any]:
    """지정 요일에 배정된 모든 노선 그룹을 비운다."""
    did = normalize_day_id(day_id)
    updated = deepcopy(schedules)
    updated["days"][did]["groups"] = []
    updated["days"][did]["enabled"] = False
    return updated


def compute_assignment_summary(routes: list[dict], schedules: dict[str, Any]) -> dict[str, Any]:
    grouped = scheduled_groups(routes, schedules)
    all_groups = sorted(grouped.keys(), reverse=True)
    days_cfg = (schedules or {}).get("days") or {}
    master_on = bool((schedules or {}).get("masterEnabled", True))

    group_days: dict[str, dict[str, list[str]]] = {}
    unassigned_groups: list[str] = []
    for grp in all_groups:
        active_days: list[str] = []
        inactive_days: list[str] = []
        assigned_days: list[str] = []
        for did in DAY_IDS:
            dcfg = days_cfg.get(did) or {}
            if grp in (dcfg.get("groups") or []):
                assigned_days.append(did)
                if dcfg.get("enabled"):
                    active_days.append(did)
                else:
                    inactive_days.append(did)
        group_days[grp] = {
            "activeDays": active_days,
            "inactiveDays": inactive_days,
            "assignedDays": assigned_days,
        }
        effective_days = active_days if master_on else assigned_days
        if not effective_days:
            unassigned_groups.append(grp)

    missing_by_day: dict[str, list[str]] = {}
    missing_all: list[str] = []
    seen_missing: set[str] = set()
    for did in DAY_IDS:
        dcfg = days_cfg.get(did) or {}
        miss = [g for g in (dcfg.get("groups") or []) if g not in grouped]
        if miss:
            missing_by_day[did] = miss
            for g in miss:
                if g not in seen_missing:
                    seen_missing.add(g)
                    missing_all.append(g)

    total = len(all_groups)
    unassigned_cnt = len(unassigned_groups)
    return {
        "totalGroups": total,
        "singleOnlyGroups": sorted(single_only_groups(schedules).intersection(c.group_routes(routes))),
        "assignedCount": total - unassigned_cnt,
        "unassignedCount": unassigned_cnt,
        "unassignedGroups": unassigned_groups,
        "groupDays": group_days,
        "missingGroupsByDay": missing_by_day,
        "missingGroups": missing_all,
    }


def resolve_runner_spec(base_dir: Path | None = None, *, task_folder: str = TASK_FOLDER) -> dict[str, str]:
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return {
            "mode": "frozen",
            "execute": str(exe),
            "workingDir": str(exe.parent),
            "argumentsTemplate": "--run-schedule {day}",
            "scriptPath": "",
            "taskFolder": task_folder,
        }
    bdir = (base_dir or BASE_DIR).resolve()
    py = Path(sys.executable).resolve()
    pyw = py.with_name("pythonw.exe")
    exec_path = pyw if pyw.exists() else py
    app_py = (bdir / "sabre_app.py").resolve()
    return {
        "mode": "source",
        "execute": str(exec_path),
        "workingDir": str(bdir),
        "argumentsTemplate": f'-X utf8 "{app_py}" --run-schedule {{day}}',
        "scriptPath": str(app_py),
        "taskFolder": task_folder,
    }


def _norm_path_cmp(val: str) -> str:
    return str(val or "").strip().strip('"').lower().replace("/", "\\")


def check_registration_drift(
    schedules: dict[str, Any],
    tasks_status: dict[str, dict[str, Any]],
    current_spec: dict[str, str],
) -> dict[str, Any]:
    reasons: list[str] = []
    days_cfg = schedules.get("days") or {}
    reg = schedules.get("registeredTarget") or {}

    any_enabled = any(bool((days_cfg.get(d) or {}).get("enabled")) for d in DAY_IDS)
    if reg and any_enabled:
        if _norm_path_cmp(reg.get("execute", "")) != _norm_path_cmp(current_spec.get("execute", "")) or (
            _norm_path_cmp(reg.get("workingDir", "")) != _norm_path_cmp(current_spec.get("workingDir", ""))
        ):
            reasons.append("프로그램 실행 위치가 변경되어 작업 스케줄러 재등록이 필요합니다.")

    for did in DAY_IDS:
        dcfg = days_cfg.get(did) or {}
        tinfo = tasks_status.get(did) or {}
        exists = bool(tinfo.get("exists"))
        enabled = bool(dcfg.get("enabled"))
        label = DAY_BY_ID[did]["full_ko"]
        if enabled and not exists:
            reasons.append(f"{label} Windows 예약 작업이 등록되어 있지 않습니다.")
        elif not enabled and exists:
            reasons.append(f"{label} 예약은 꺼져 있으나 Windows 작업이 남아 있습니다.")
        elif enabled and exists:
            exp_args = current_spec["argumentsTemplate"].format(day=did)
            if _norm_path_cmp(tinfo.get("execute", "")) != _norm_path_cmp(current_spec.get("execute", "")) or (
                str(tinfo.get("arguments") or "").strip().lower() != exp_args.strip().lower()
            ):
                reasons.append(f"{label} Windows 작업 실행 경로가 현재 설치 위치와 다릅니다.")
            if str(tinfo.get("time") or "").strip() and str(tinfo.get("time")).strip() != dcfg.get("time"):
                reasons.append(f"{label} Windows 작업 시각({tinfo.get('time')})이 설정({dcfg.get('time')})과 다릅니다.")

    return {"needsReregister": bool(reasons), "reasons": reasons}


def _ps_run(script: str, env_vars: dict[str, str] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    env = {**os.environ, **(env_vars or {})}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; " + script,
    ]
    res = subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=flags,
    )
    stdout = (res.stdout or "").strip()
    stderr = (res.stderr or "").strip()
    if res.returncode != 0:
        raise RuntimeError(stderr or stdout or f"PowerShell 오류 (exit={res.returncode})")
    if not stdout:
        return {"ok": True}
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"작업 스케줄러 응답 파싱 실패: {stdout[:200]}") from exc


class TaskSchedulerBackend:
    """Windows 작업 스케줄러(\SabreAutoLookup\Schedule_mon~sun) 연동 백엔드."""

    def __init__(self, task_folder: str = TASK_FOLDER):
        folder = str(task_folder or TASK_FOLDER).strip()
        if not folder.startswith("\\"):
            folder = "\\" + folder
        if not folder.endswith("\\"):
            folder = folder + "\\"
        self.task_folder = folder

    def query_tasks(self) -> dict[str, dict[str, Any]]:
        if os.name != "nt":
            return {d: {"exists": False, "taskName": task_name_for_day(d)} for d in DAY_IDS}
        ps = (
            "$tf=$env:SABRE_TASK_FOLDER; "
            "$tasks=@(Get-ScheduledTask -TaskPath $tf -ErrorAction SilentlyContinue); "
            "$map=@{}; "
            "foreach($t in $tasks){ "
            "  $info=$null; try{ $info=Get-ScheduledTaskInfo -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction SilentlyContinue }catch{}; "
            "  $act=$t.Actions | Select-Object -First 1; "
            "  $trg=$t.Triggers | Select-Object -First 1; "
            "  $timeStr=''; if($trg -and $trg.StartBoundary){ try{ $timeStr=([datetime]$trg.StartBoundary).ToString('HH:mm') }catch{} }; "
            "  $nextStr=''; if($info -and $info.NextRunTime -and $info.NextRunTime.Year -gt 1900){ $nextStr=$info.NextRunTime.ToString('yyyy-MM-dd HH:mm') }; "
            "  $lastStr=''; if($info -and $info.LastRunTime -and $info.LastRunTime.Year -gt 1900){ $lastStr=$info.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') }; "
            "  $map[$t.TaskName]=@{ "
            "    exists=$true; taskName=$t.TaskName; taskPath=$t.TaskPath; state=[string]$t.State; "
            "    enabled=[bool]($t.Settings.Enabled); execute=if($act){[string]$act.Execute}else{''}; "
            "    arguments=if($act){[string]$act.Arguments}else{''}; workingDir=if($act){[string]$act.WorkingDirectory}else{''}; "
            "    time=$timeStr; nextRunTime=$nextStr; lastRunTime=$lastStr; "
            "    lastTaskResult=if($info){[int]$info.LastTaskResult}else{0} "
            "  }; "
            "}; "
            "@{ok=$true; tasks=$map} | ConvertTo-Json -Depth 6 -Compress"
        )
        data = _ps_run(ps, {"SABRE_TASK_FOLDER": self.task_folder})
        raw_map = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for did in DAY_IDS:
            tname = task_name_for_day(did)
            item = raw_map.get(tname)
            if isinstance(item, dict):
                out[did] = item
            else:
                out[did] = {"exists": False, "taskName": tname, "taskPath": self.task_folder}
        return out

    def sync_tasks(self, schedules: dict[str, Any], spec: dict[str, str]) -> dict[str, Any]:
        if os.name != "nt":
            raise RuntimeError("Windows 작업 스케줄러는 Windows 환경에서만 지원됩니다.")
        import tempfile

        days_cfg = schedules.get("days") or {}
        ops = []
        for w in WEEKDAYS:
            did = w["id"]
            dcfg = days_cfg.get(did) or default_day_config()
            ops.append({
                "dayId": did,
                "taskName": task_name_for_day(did),
                "enabled": bool(dcfg.get("enabled")),
                "time": str(dcfg.get("time") or "08:30"),
                "psDay": w["ps_day"],
                "execute": spec["execute"],
                "arguments": spec["argumentsTemplate"].format(day=did),
                "workingDir": spec["workingDir"],
            })

        tmp_fd, tmp_name = tempfile.mkstemp(prefix="sabre_sched_", suffix=".json")
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_text(json.dumps({"taskFolder": self.task_folder, "ops": ops}, ensure_ascii=False), encoding="utf-8")
            ps = (
                "$ErrorActionPreference='Stop'; "
                "$cfg=Get-Content -LiteralPath $env:SABRE_SYNC_JSON -Raw -Encoding UTF8 | ConvertFrom-Json; "
                "$tf=[string]$cfg.taskFolder; "
                "$user=[System.Security.Principal.WindowsIdentity]::GetCurrent().Name; "
                "foreach($op in $cfg.ops){ "
                "  if(-not $op.enabled){ "
                "    $existing=Get-ScheduledTask -TaskName $op.taskName -TaskPath $tf -ErrorAction SilentlyContinue; "
                "    if($existing){ Unregister-ScheduledTask -TaskName $op.taskName -TaskPath $tf -Confirm:$false }; "
                "    continue "
                "  }; "
                "  $act=New-ScheduledTaskAction -Execute $op.execute -Argument $op.arguments -WorkingDirectory $op.workingDir; "
                "  $trg=New-ScheduledTaskTrigger -Weekly -DaysOfWeek $op.psDay -At $op.time; "
                "  $prn=New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited; "
                "  $set=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 23); "
                "  Register-ScheduledTask -TaskName $op.taskName -TaskPath $tf -Action $act -Trigger $trg -Principal $prn -Settings $set -Force | Out-Null "
                "}; "
                "@{ok=$true} | ConvertTo-Json -Compress"
            )
            return _ps_run(ps, {"SABRE_SYNC_JSON": str(tmp_path)}, timeout=45.0)
        finally:
            tmp_path.unlink(missing_ok=True)

    def clear_tasks(self) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": True, "removed": []}
        ps = (
            "$ErrorActionPreference='Stop'; "
            "$tf=$env:SABRE_TASK_FOLDER; "
            "$removed=@(); "
            "foreach($d in @('mon','tue','wed','thu','fri','sat','sun')){ "
            "  $tn='Schedule_' + $d; "
            "  $ex=Get-ScheduledTask -TaskName $tn -TaskPath $tf -ErrorAction SilentlyContinue; "
            "  if($ex){ Unregister-ScheduledTask -TaskName $tn -TaskPath $tf -Confirm:$false; $removed+=$tn } "
            "}; "
            "@{ok=$true; removed=$removed} | ConvertTo-Json -Compress"
        )
        return _ps_run(ps, {"SABRE_TASK_FOLDER": self.task_folder}, timeout=30.0)


def save_and_sync_schedules(
    new_payload: dict[str, Any],
    *,
    schedules_path: Path = SCHEDULES_PATH,
    backend: TaskSchedulerBackend | None = None,
    runner_spec: dict[str, str] | None = None,
) -> dict[str, Any]:
    """새 예약 설정을 검증하고 Windows 작업 스케줄러 동기화 성공 시에만 로컬 설정을 저장한다."""
    be = backend or TaskSchedulerBackend()
    spec = runner_spec or resolve_runner_spec(schedules_path.parent, task_folder=be.task_folder)
    prev_existed = schedules_path.exists()
    prev_payload = load_schedules(schedules_path)
    prev_spec = prev_payload.get("registeredTarget") or spec

    validated = validate_schedules_payload(new_payload)
    validated["registeredTarget"] = {
        "execute": spec["execute"],
        "argumentsTemplate": spec["argumentsTemplate"],
        "workingDir": spec["workingDir"],
        "taskFolder": be.task_folder,
    }

    try:
        be.sync_tasks(validated, spec)
    except Exception as exc:
        rolled_back = False
        rollback_error = ""
        try:
            rollback_spec = spec
            if prev_spec.get("execute") and prev_spec.get("argumentsTemplate") and prev_spec.get("workingDir"):
                rollback_spec = {**spec, **prev_spec}
            be.sync_tasks(prev_payload, rollback_spec)
            rolled_back = True
        except Exception as rb_exc:
            rollback_error = str(rb_exc)
        return {
            "ok": False,
            "error": str(exc),
            "rolledBack": rolled_back,
            "rollbackError": rollback_error,
            "recoveryNeeded": not rolled_back,
            "preservedLocalFile": prev_existed or not schedules_path.exists(),
        }

    saved = save_schedules(schedules_path, validated)
    tasks = be.query_tasks()
    return {
        "ok": True,
        "schedules": saved,
        "tasks": tasks,
        "registeredTarget": saved["registeredTarget"],
    }


def clear_all_schedules(
    *,
    schedules_path: Path = SCHEDULES_PATH,
    backend: TaskSchedulerBackend | None = None,
) -> dict[str, Any]:
    be = backend or TaskSchedulerBackend()
    res = be.clear_tasks()
    cur = load_schedules(schedules_path)
    cur["masterEnabled"] = False
    for did in DAY_IDS:
        cur["days"][did]["enabled"] = False
    saved = save_schedules(schedules_path, cur)
    return {"ok": True, "removed": res.get("removed", []), "schedules": saved}


def _read_config_file(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _has_saved_login(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("remember")) and all(str(cfg.get(k) or "").strip() for k in ("agentId", "password", "pcc"))


def _clear_remembered_login(path: Path = CONFIG_PATH) -> None:
    cfg = _read_config_file(path)
    if not cfg.get("remember"):
        return
    cfg["remember"] = False
    cfg["password"] = ""
    c._atomic_write_bytes(path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _validate_output_dir(folder: str | Path) -> tuple[bool, str]:
    raw = str(folder or "").strip()
    if not raw:
        return False, "저장 경로가 비어 있습니다."
    target = Path(raw)
    probe = target / ".sabre_write_check.tmp"
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True, ""
    except OSError as exc:
        return False, f"저장 경로에 접근하거나 파일을 쓸 수 없습니다 ({target}): {exc}"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    c._atomic_write_bytes(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def schedule_logs_dir(logs_dir: Path = LOGS_DIR) -> Path:
    return logs_dir / "schedules"


def read_schedule_results(
    day_id: str | None = None,
    *,
    logs_dir: Path = LOGS_DIR,
    limit: int = 10,
) -> dict[str, Any]:
    sdir = schedule_logs_dir(logs_dir)
    target_days = [normalize_day_id(day_id)] if day_id else list(DAY_IDS)

    latest_by_day: dict[str, dict[str, Any]] = {}
    for did in target_days:
        lp = sdir / f"latest_{did}.json"
        if not lp.exists():
            latest_by_day[did] = {"dayId": did, "status": "not_run", "statusLabel": status_label_ko("not_run")}
            continue
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            latest_by_day[did] = {"dayId": did, "status": "failed", "statusLabel": "결과 손상"}
            continue
        pid = int(data.get("pid") or 0)
        if data.get("status") in ("running", "paused") and pid > 0 and not c.pid_alive(pid):
            data["pidAlive"] = False
            data["status"] = "crashed"
            data["ok"] = False
        data["statusLabel"] = status_label_ko(data.get("status"))
        log_f = Path(data["logFile"]) if data.get("logFile") else None
        if log_f and log_f.exists():
            lines = [ln for ln in log_f.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            data["recentLogs"] = lines[-15:]
        latest_by_day[did] = data

    history: list[dict[str, Any]] = []
    if sdir.exists():
        patterns = [f"schedule_{normalize_day_id(day_id)}_*.json"] if day_id else ["schedule_*.json"]
        files: list[Path] = []
        for pat in patterns:
            files.extend(sdir.glob(pat))
        files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for fp in files[: max(1, limit)]:
            try:
                item = json.loads(fp.read_text(encoding="utf-8"))
                pid = int(item.get("pid") or 0)
                if item.get("status") in ("running", "paused") and pid > 0 and not c.pid_alive(pid):
                    item["status"] = "crashed"
                    item["ok"] = False
                item["statusLabel"] = status_label_ko(item.get("status"))
                item["resultFile"] = str(fp)
                log_f = Path(item["logFile"]) if item.get("logFile") else None
                if log_f and log_f.exists():
                    lines = [ln for ln in log_f.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
                    item["recentLogs"] = lines[-30:]
                history.append(item)
            except (OSError, json.JSONDecodeError):
                continue

    return {"ok": True, "latestByDay": latest_by_day, "history": history}


def _read_legacy_batch_lock(logs_dir: Path) -> tuple[str, int | None]:
    """기존 batch.lock 상태를 판별한다. ('none' | 'kernel_stale' | 'active' | 'legacy_stale', pid)."""
    lock_p = logs_dir / "batch.lock"
    if not lock_p.exists():
        return "none", None
    try:
        data = json.loads(lock_p.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        is_kernel = bool(data.get("kernelLock"))
    except (OSError, ValueError, json.JSONDecodeError):
        return "legacy_stale", -1
    if is_kernel:
        return "kernel_stale", pid
    if pid > 0 and c.pid_alive(pid):
        return "active", pid
    return "legacy_stale", -1


def _filter_recent_clock_jump_events(
    events: list[dict[str, Any]],
    *,
    now_dt: datetime,
    lookback_sec: int = CLOCK_GUARD_EVENT_LOOKBACK_SEC,
) -> list[dict[str, Any]]:
    """미래 시각 잔여 이벤트를 제외하고 실제 변경 구간이 최근 lookback_sec 이내인 이벤트만 남긴다."""
    sec = max(1, int(lookback_sec))
    now_utc = now_dt.astimezone(timezone.utc) if now_dt.tzinfo else now_dt.replace(tzinfo=datetime.now().astimezone().tzinfo).astimezone(timezone.utc)
    since_utc = now_utc - timedelta(seconds=sec)

    def _parse_iso_utc(raw: Any) -> datetime | None:
        s = str(raw or "").strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now_utc.tzinfo)
        return dt.astimezone(timezone.utc)

    filtered: list[dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        old_utc = _parse_iso_utc(ev.get("oldTime"))
        new_utc = _parse_iso_utc(ev.get("newTime"))
        if old_utc is not None and new_utc is not None:
            if not ((since_utc <= old_utc <= now_utc) or (since_utc <= new_utc <= now_utc)):
                continue
        else:
            tc_raw = str(ev.get("timeCreated") or "").strip()
            if tc_raw:
                try:
                    tc_dt = datetime.strptime(tc_raw, "%Y-%m-%d %H:%M:%S")
                    if tc_dt > now_dt.replace(tzinfo=None):
                        continue
                except ValueError:
                    pass
        filtered.append(ev)
    return filtered


def _query_recent_clock_jump_events(
    lookback_sec: int = CLOCK_GUARD_EVENT_LOOKBACK_SEC,
) -> list[dict[str, Any]]:
    """Windows System 이벤트 로그(Kernel-General Event ID 1)에서 최근 시계 변경 이력을 조회한다."""
    if os.name != "nt":
        return []
    sec = max(1, int(lookback_sec))
    ps = (
        "$sec=[int]$env:SABRE_CLOCK_LOOKBACK; "
        "$now=Get-Date; "
        "$since=$now.AddSeconds(-$sec); "
        "$nowUtc=$now.ToUniversalTime(); "
        "$sinceUtc=$since.ToUniversalTime(); "
        "$inv=[System.Globalization.CultureInfo]::InvariantCulture; "
        "$style=[System.Globalization.DateTimeStyles]::RoundtripKind; "
        "$evts=@(Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-General'; Id=1; StartTime=$since} -MaxEvents 50 -ErrorAction SilentlyContinue); "
        "$out=@(); "
        "foreach($e in $evts){ "
        "  try{ "
        "    $xml=[xml]$e.ToXml(); "
        "    $d=@{}; "
        "    foreach($n in $xml.Event.EventData.Data){ $d[$n.Name]=[string]$n.'#text' }; "
        "    $oldDt=[datetime]::MinValue; $newDt=[datetime]::MinValue; "
        "    $hasOld=[datetime]::TryParse([string]$d['OldTime'], $inv, $style, [ref]$oldDt); "
        "    $hasNew=[datetime]::TryParse([string]$d['NewTime'], $inv, $style, [ref]$newDt); "
        "    if($hasOld -and $hasNew){ "
        "      $oldUtc=$oldDt.ToUniversalTime(); $newUtc=$newDt.ToUniversalTime(); "
        "      if(-not (($oldUtc -ge $sinceUtc -and $oldUtc -le $nowUtc) -or ($newUtc -ge $sinceUtc -and $newUtc -le $nowUtc))){ continue } "
        "    } elseif($e.TimeCreated -gt $now){ continue }; "
        "    $delta=0; [void][int64]::TryParse($d['TimeDeltaInMs'], [ref]$delta); "
        "    $out+=@{ timeCreated=$e.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss'); deltaMs=$delta; processName=[string]$d['ProcessName']; oldTime=[string]$d['OldTime']; newTime=[string]$d['NewTime'] }; "
        "  }catch{} "
        "}; "
        "@{ok=$true; events=$out} | ConvertTo-Json -Depth 4 -Compress"
    )
    try:
        res = _ps_run(ps, {"SABRE_CLOCK_LOOKBACK": str(sec)}, timeout=8.0)
    except Exception:
        return []
    evts = res.get("events")
    if isinstance(evts, dict):
        return [evts]
    if isinstance(evts, list):
        return [e for e in evts if isinstance(e, dict)]
    return []


def check_clock_jump_guard(
    day_id: str,
    day_cfg: dict[str, Any],
    *,
    settle_sec: float = CLOCK_GUARD_SETTLE_SEC,
    early_tolerance_min: float = CLOCK_GUARD_EARLY_TOLERANCE_MIN,
    late_tolerance_min: float = CLOCK_GUARD_LATE_TOLERANCE_MIN,
    drift_threshold_sec: float = CLOCK_GUARD_DRIFT_THRESHOLD_SEC,
    event_lookback_sec: int = CLOCK_GUARD_EVENT_LOOKBACK_SEC,
    event_delta_ms: int = CLOCK_GUARD_EVENT_DELTA_MS,
    sleep_fn=time.sleep,
    wall_fn=time.time,
    mono_fn=time.monotonic,
    now_fn=datetime.now,
    event_query_fn=_query_recent_clock_jump_events,
) -> dict[str, Any]:
    """시스템 시계 급변(예: +9시간 점프)으로 인한 작업 스케줄러 조기 오발동을 감지한다."""
    did = normalize_day_id(day_id)
    w0 = float(wall_fn())
    m0 = float(mono_fn())
    if settle_sec > 0:
        sleep_fn(settle_sec)
    w1 = float(wall_fn())
    m1 = float(mono_fn())
    now_dt = now_fn()

    # 1) 짧은 안정화 대기 중 wall clock과 monotonic clock 차이가 크면 시계 점프 중
    drift_sec = (w1 - w0) - (m1 - m0)
    if abs(drift_sec) >= drift_threshold_sec:
        return {
            "ok": False,
            "kind": "wall_drift",
            "driftSec": round(drift_sec, 1),
            "now": now_dt,
            "reason": f"실행 직후 시스템 시계 급변({drift_sec:+.1f}초)이 감지되어 예약 실행을 건너뜁니다.",
        }

    # 2) 안정화 직후 현재 요일·시각이 예약 시각 허용 범위(-early ~ +late분) 내인지 검증
    expected_wday = DAY_BY_ID[did]["weekday_index"]
    time_str = str(day_cfg.get("time") or "08:30").strip()
    m_time = TIME_RE.fullmatch(time_str)
    if m_time:
        hh, mm = int(m_time.group(1)), int(m_time.group(2))
        day_diff = (expected_wday - now_dt.weekday()) % 7
        cand_future = datetime.combine(now_dt.date() + timedelta(days=day_diff), datetime.min.time()).replace(hour=hh, minute=mm)
        cand_past = cand_future - timedelta(days=7)
        expected_dt = min((cand_future, cand_past), key=lambda dt: abs((now_dt - dt).total_seconds()))
        delta_min = (now_dt - expected_dt).total_seconds() / 60.0
        if not (-early_tolerance_min <= delta_min <= late_tolerance_min):
            cur_day_ko = DAY_BY_ID[DAY_IDS[now_dt.weekday()]]["full_ko"]
            exp_day_ko = DAY_BY_ID[did]["full_ko"]
            return {
                "ok": False,
                "kind": "time_mismatch",
                "deltaMin": round(delta_min, 1),
                "expectedTime": f"{exp_day_ko} {time_str}",
                "actualTime": f"{now_dt:%Y-%m-%d %H:%M:%S} ({cur_day_ko})",
                "now": now_dt,
                "reason": (
                    f"현재 시각({now_dt:%Y-%m-%d %H:%M:%S}, {cur_day_ko})이 "
                    f"예약 시각({exp_day_ko} {time_str})과 {delta_min:+.1f}분 어긋나 "
                    "시계 점프 오발동으로 판단해 건너뜁니다."
                ),
            }

    # 3) 최근 2분 내 복구되지 않은 대폭 시계 변경 이벤트(Kernel-General Event ID 1) 검증
    try:
        events = event_query_fn(event_lookback_sec) or []
    except Exception:
        events = []
    events = _filter_recent_clock_jump_events(
        events, now_dt=now_dt, lookback_sec=event_lookback_sec
    )
    large_events = [ev for ev in events if abs(int(ev.get("deltaMs") or 0)) >= event_delta_ms]
    if large_events:
        net_delta_ms = sum(int(ev.get("deltaMs") or 0) for ev in large_events)
        if abs(net_delta_ms) >= event_delta_ms:
            procs = sorted({
                Path(str(ev.get("processName") or "")).name
                for ev in large_events
                if str(ev.get("processName") or "").strip()
            })
            proc_txt = f", {', '.join(procs)}" if procs else ""
            return {
                "ok": False,
                "kind": "event_log_jump",
                "netDeltaMs": net_delta_ms,
                "processes": procs,
                "now": now_dt,
                "reason": (
                    f"최근 {event_lookback_sec}초 내 복구되지 않은 시스템 시계 변경"
                    f"({net_delta_ms / 1000.0:+.1f}초{proc_txt})이 감지되어 예약 실행을 건너뜁니다."
                ),
            }

    return {"ok": True, "kind": "ok", "now": now_dt}


def run_scheduled_day(
    day_id: str,
    *,
    trigger: str = "task_scheduler",
    schedules_path: Path = SCHEDULES_PATH,
    routes_path: Path = ROUTES_PATH,
    config_path: Path = CONFIG_PATH,
    logs_dir: Path = LOGS_DIR,
    today: date | None = None,
    stop_event: threading.Event | None = None,
    guard_clock: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    """지정 요일의 예약 설정을 검증·실행하고 실행별 결과 JSON/로그와 종료 코드(0/1)를 반환한다."""
    did = normalize_day_id(day_id)
    schedules = load_schedules(schedules_path)
    day_cfg = schedules["days"][did]

    effective_guard = (trigger == "task_scheduler") if guard_clock is None else bool(guard_clock)
    guard_res: dict[str, Any] | None = None
    if effective_guard:
        guard_res = check_clock_jump_guard(did, day_cfg)
        now_dt = guard_res.get("now") or datetime.now()
    else:
        now_dt = datetime.now()

    cur_today = today or now_dt.date()
    run_id = f"{now_dt:%Y%m%d_%H%M%S}_{os.getpid()}"
    sdir = schedule_logs_dir(logs_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    res_path = sdir / f"schedule_{did}_{run_id}.json"
    latest_path = sdir / f"latest_{did}.json"
    log_path = sdir / f"schedule_{did}_{run_id}.log"

    stop = stop_event or threading.Event()
    t0 = time.monotonic()
    started_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    def write_log(msg: str, _prog=None) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}"
        try:
            with log_path.open("a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except OSError:
            pass
        if getattr(sys, "stderr", None) is not None:
            try:
                print(line, file=sys.stderr, flush=True)
            except Exception:
                pass

    def build_and_save(
        status: str,
        ok_flag: bool,
        *,
        error: str = "",
        sub_status: str = "",
        completed: list[dict] | None = None,
        failed: list[dict] | None = None,
        group_summaries: list[str] | None = None,
        missing_groups: list[str] | None = None,
        fallback_dir: str = "",
        extra: dict[str, Any] | None = None,
        update_batch_daily: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": ok_flag,
            "runId": run_id,
            "dayId": did,
            "dayLabel": DAY_BY_ID[did]["full_ko"],
            "trigger": trigger,
            "status": status,
            "statusLabel": status_label_ko(status),
            "subStatus": sub_status,
            "pid": os.getpid(),
            "startedAt": started_at,
            "elapsedSec": round(time.monotonic() - t0, 1),
            "groups": list(day_cfg.get("groups") or []),
            "includeBaggage": bool(day_cfg.get("includeBaggage")),
            "periodMode": day_cfg.get("periodMode", "auto"),
            "completed": completed if completed is not None else [],
            "failed": failed if failed is not None else [],
            "groupSummaries": group_summaries if group_summaries is not None else [],
            "missingGroups": missing_groups if missing_groups is not None else [],
            "resultFile": str(res_path),
            "logFile": str(log_path),
        }
        if status not in ("running", "paused"):
            payload["finishedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if error:
            payload["error"] = error
        if fallback_dir:
            payload["fallbackOutputDir"] = fallback_dir
        if extra:
            payload.update(extra)
        _write_json(res_path, payload)
        _write_json(latest_path, payload)
        if update_batch_daily:
            daily_p = logs_dir / f"batch_{cur_today:%Y%m%d}.json"
            _write_json(daily_p, {**payload, "resultFile": str(daily_p)})
        return payload

    def finish_error(status: str, message: str, **kwargs) -> tuple[int, dict[str, Any]]:
        write_log(f"[{status}] {message}")
        return 1, build_and_save(status, False, error=message, **kwargs)

    # 0. 시계 점프 오발동 방어 가드 (Windows 작업 스케줄러 트리거 기본 적용)
    if guard_res is not None and not guard_res.get("ok", True):
        guard_info = {k: v for k, v in guard_res.items() if k != "now"}
        return finish_error(
            "skipped_clock_jump",
            str(guard_res.get("reason") or "시스템 시계 이상으로 예약 실행을 건너뜁니다."),
            extra={"skippedClockJump": True, "clockGuard": guard_info},
            update_batch_daily=False,
        )

    # 1. 배정 노선 그룹 검증
    target_groups = [str(g).strip().upper() for g in (day_cfg.get("groups") or []) if str(g).strip()]
    if not target_groups:
        return finish_error("config_error", f"{DAY_BY_ID[did]['full_ko']}에 배정된 노선 그룹이 없습니다.")

    try:
        room_mgr = rm.RoomManager(routes_path, config_path=config_path)
        if room_mgr.is_room_mode():
            sync_res = room_mgr.sync_pull(timeout=4.0)
            if sync_res.get("changed"):
                write_log(f"[공유방] 최신 노선 동기화 완료 (v{sync_res.get('rev')})")
    except Exception as exc:
        write_log(f"[공유방] 사전 동기화 건너뜀(로컬 캐시 사용): {exc}")

    routes = c.load_routes(routes_path)
    grouped = scheduled_groups(routes, schedules)
    valid_groups = [g for g in target_groups if g in grouped]
    missing_groups = [g for g in target_groups if g not in grouped]
    if not valid_groups:
        return finish_error(
            "config_needed",
            f"배정된 노선 그룹을 찾을 수 없거나 사용 중지 상태입니다: {', '.join(missing_groups)}",
            missing_groups=missing_groups,
        )

    # 2. 조회 기간 계산
    mode = day_cfg.get("periodMode", "auto")
    if mode == "manual":
        raw_start_str = str(day_cfg.get("startDate") or "").strip()
        raw_end_str = str(day_cfg.get("endDate") or "").strip()
        try:
            raw_start = date.fromisoformat(raw_start_str)
            raw_end = date.fromisoformat(raw_end_str) if raw_end_str else None
        except ValueError as exc:
            return finish_error("config_error", f"조회 기간 날짜 형식이 올바르지 않습니다: {exc}")
        if raw_end is not None and raw_end < cur_today:
            return finish_error(
                "expired",
                f"직접 지정 조회 종료일({raw_end.isoformat()})이 실행일({cur_today.isoformat()})보다 이전이므로 조회 기간 만료로 종료합니다.",
                missing_groups=missing_groups,
            )
        start_d = max(raw_start, cur_today)
        end_override = raw_end
    else:
        offset = int(day_cfg.get("offsetDays", 3))
        start_d = cur_today + timedelta(days=offset)
        end_override = None

    jobs: list[tuple[dict, int]] = []
    for grp in valid_groups:
        for route in grouped[grp]:
            for days in route["days"]:
                jobs.append((route, days))

    planned, issues = c.plan_jobs(jobs, start_d, end_override)
    if not planned:
        reason = " / ".join(issues) if issues else "조회 가능한 유효 노선이 없습니다."
        status_code = "expired" if mode == "manual" else "no_valid_routes"
        return finish_error(status_code, reason, missing_groups=missing_groups)

    # 3. 저장 로그인 계정 확인
    cfg = _read_config_file(config_path)
    cfg["_profile_dir"] = str(config_path.parent / ".chrome-sabre-profile")
    if not _has_saved_login(cfg):
        return finish_error(
            "auth_config_needed",
            "저장된 Sabre 로그인 정보가 없습니다. 설정 > 로그인 정보에서 계정과 기억하기를 먼저 저장하세요.",
            missing_groups=missing_groups,
        )

    # 4. 공통 커널 잠금 및 기존 batch.lock 확인
    exec_lock = c.try_acquire_execution_lock(logs_dir, source=f"schedule:{did}")
    if exec_lock is None:
        owner = c.read_execution_owner(logs_dir) or {}
        owner_desc = f"{owner.get('source', 'unknown')} (PID {owner.get('pid', '?')})" if owner else "다른 실행"
        return finish_error(
            "skipped_duplicate",
            f"다른 조회가 실행 중이어서 중복으로 건너뜁니다: {owner_desc}",
            missing_groups=missing_groups,
            extra={"skippedDuplicate": True, "activeOwner": owner},
            update_batch_daily=False,
        )

    lock_kind, lock_pid = _read_legacy_batch_lock(logs_dir)
    if lock_kind == "active":
        exec_lock.release()
        return finish_error(
            "skipped_duplicate",
            f"기존 CLI 조회가 실행 중이어서 중복으로 건너뜁니다 (PID {lock_pid}).",
            missing_groups=missing_groups,
            extra={"skippedDuplicate": True, "activePid": lock_pid},
            update_batch_daily=False,
        )
    if lock_kind == "legacy_stale":
        exec_lock.release()
        return finish_error(
            "lock_recovery_needed",
            "이전 구버전/비정상 종료 잠금(logs/batch.lock)이 남아 있습니다. 실행 중인 조회가 없음을 확인한 뒤 수동 정리하세요.",
            missing_groups=missing_groups,
            update_batch_daily=False,
        )

    batch_lock_path = logs_dir / "batch.lock"
    _write_json(batch_lock_path, {"pid": os.getpid(), "pauseControl": False, "kernelLock": True, "source": f"schedule:{did}"})

    completed: list[dict] = []
    failed: list[dict] = []
    group_summaries: list[str] = []
    storage_error = ""
    fallback_dir = ""

    try:
        for mg in missing_groups:
            failed.append({"job": mg, "reason": "노선 그룹이 삭제되었거나 사용 중지 상태입니다."})
            write_log(f"누락 그룹 제외: {mg}")
        for msg in issues:
            part = msg.split(":", 1)
            failed.append({"job": part[0].strip(), "reason": part[1].strip() if len(part) > 1 else msg})
            write_log(f"제외: {msg}")

        # 5. 저장 위치 확인 (접근 불가 시 대체 보관 폴더 사용 + storage_failed 기록)
        configured_root = str(cfg.get("outputRoot") or "").strip() or str(c.OUTPUT_ROOT)
        out_ok, out_err = _validate_output_dir(configured_root)
        if out_ok:
            active_out_root = configured_root
        else:
            storage_error = out_err
            fb_path = logs_dir / "fallback_output" / f"{did}_{run_id}"
            fb_path.mkdir(parents=True, exist_ok=True)
            active_out_root = str(fb_path)
            fallback_dir = active_out_root
            write_log(f"[저장 경고] {out_err} -> 임시 보존 경로 사용: {fallback_dir}")

        cfg["outputRoot"] = active_out_root
        build_and_save(
            "running",
            True,
            sub_status="waiting_okta",
            completed=completed,
            failed=failed,
            group_summaries=group_summaries,
            missing_groups=missing_groups,
            fallback_dir=fallback_dir,
            update_batch_daily=True,
        )

        # 6. 로그인 (Okta 재시도 + 오류 시 기억 해제)
        ok_login, login_attempts, login_reason = t.login_with_otp_retry(cfg, write_log, stop)
        if not ok_login:
            if "아이디/비밀번호 오류" in login_reason:
                _clear_remembered_login(config_path)
                payload = build_and_save(
                    "auth_failed",
                    False,
                    error=login_reason,
                    completed=completed,
                    failed=failed,
                    group_summaries=group_summaries,
                    missing_groups=missing_groups,
                    fallback_dir=fallback_dir,
                    extra={"loginAttempts": login_attempts},
                    update_batch_daily=True,
                )
                return 1, payload
            payload = build_and_save(
                "auth_timeout",
                False,
                error=login_reason or "모바일 OTP 승인 대기 시간 초과",
                completed=completed,
                failed=failed,
                group_summaries=group_summaries,
                missing_groups=missing_groups,
                fallback_dir=fallback_dir,
                extra={"loginAttempts": login_attempts},
                update_batch_daily=True,
            )
            return 1, payload

        build_and_save(
            "running",
            True,
            sub_status="querying",
            completed=completed,
            failed=failed,
            group_summaries=group_summaries,
            missing_groups=missing_groups,
            fallback_dir=fallback_dir,
            extra={"loginAttempts": login_attempts},
            update_batch_daily=True,
        )

        # 7. 조회 실행
        by_group: dict[str, list[tuple[dict, int, date, date]]] = {}
        for item in planned:
            by_group.setdefault(c.route_group(item[0]), []).append(item)

        use_bag = bool(day_cfg.get("includeBaggage", False))
        aborted = False
        seq = 0

        def _ensure_fallback() -> str:
            nonlocal fallback_dir
            if not fallback_dir:
                fb_path = logs_dir / "fallback_output" / f"{did}_{run_id}"
                fb_path.mkdir(parents=True, exist_ok=True)
                fallback_dir = str(fb_path)
            return fallback_dir

        for rg, grp_items in by_group.items():
            is_multi = len(grp_items) >= 2
            grp_done: list[tuple[dict, int, Path]] = []
            for route, days, job_start, end in grp_items:
                if stop.is_set():
                    aborted = True
                    break
                seq += 1
                name = f"{rg} {c.route_region(route)} {c.flight_pair_label(route)} +{days}"
                write_log(f"시작: {name} ({job_start} ~ {end})")
                job_out = c.temp_job_path(route, days, job_start, cur_today, seq=seq, root=active_out_root) if is_multi else None
                try:
                    path = t.run_job(
                        route, days, job_start, end, cur_today, write_log, stop,
                        background=True, cfg=cfg, out_path=job_out, include_baggage=use_bag,
                    )
                except Exception as exc:
                    failed.append({"job": name, "reason": str(exc)})
                    write_log(f"실패: {name} - {exc}")
                    if isinstance(exc, (t.SessionExpired, RuntimeError)):
                        aborted = True
                        break
                    continue
                if path:
                    completed.append({"job": name, **c.summarize_workbook(path)})
                    grp_done.append((route, days, path))
                    write_log(f"완료: {name}")
                else:
                    failed.append({"job": name, "reason": "중단됨"})
                    aborted = True
                    break

            if len(grp_done) >= 2:
                try:
                    for sum_path in c.save_group_summaries({rg: grp_done}, cur_today, root=active_out_root):
                        group_summaries.append(str(sum_path))
                        write_log(f"그룹 최저가 통합 완료: {sum_path}")
                except OSError as exc:
                    fb = _ensure_fallback()
                    storage_error = f"그룹 통합 엑셀 저장 실패({exc})"
                    for sum_path in c.save_group_summaries({rg: grp_done}, cur_today, root=fb):
                        group_summaries.append(str(sum_path))
                        write_log(f"[대체 저장] 통합 엑셀 보존: {sum_path}")
            elif len(grp_done) == 1 and is_multi:
                r0, d0, p0 = grp_done[0]
                final_p = c.output_path(r0, d0, cur_today, root=active_out_root)
                try:
                    final_p.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(p0, final_p)
                    completed[-1]["file"] = str(final_p)
                except OSError as exc:
                    fb = _ensure_fallback()
                    storage_error = f"결과 파일 이동 실패({exc})"
                    fb_final = c.output_path(r0, d0, cur_today, root=fb)
                    fb_final.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(p0, fb_final)
                    completed[-1]["file"] = str(fb_final)

            build_and_save(
                "running",
                True,
                sub_status="querying",
                completed=completed,
                failed=failed,
                group_summaries=group_summaries,
                missing_groups=missing_groups,
                fallback_dir=fallback_dir,
                extra={"loginAttempts": login_attempts},
                update_batch_daily=True,
            )
            if aborted:
                break

        tmp_dir = Path(active_out_root) / ".tmp_work"
        try:
            if tmp_dir.exists() and not any(tmp_dir.iterdir()):
                tmp_dir.rmdir()
        except OSError:
            pass

        if storage_error:
            final_status = "storage_failed"
            ok_flag = False
            final_err = f"{storage_error} (대체 경로 보존: {fallback_dir})"
        elif completed and not failed and not missing_groups:
            final_status = "completed"
            ok_flag = True
            final_err = ""
        elif completed:
            final_status = "partial_failed"
            ok_flag = False
            final_err = "일부 노선 또는 그룹이 완료되지 않았습니다."
        else:
            final_status = "failed"
            ok_flag = False
            final_err = "완료된 조회 항목이 없습니다."

        payload = build_and_save(
            final_status,
            ok_flag,
            error=final_err,
            completed=completed,
            failed=failed,
            group_summaries=group_summaries,
            missing_groups=missing_groups,
            fallback_dir=fallback_dir,
            extra={"loginAttempts": login_attempts},
            update_batch_daily=True,
        )
        return (0 if ok_flag else 1), payload
    except Exception as exc:
        write_log(f"[exception] {exc}\n{traceback.format_exc()}")
        payload = build_and_save(
            "failed",
            False,
            error=f"실행 중 예외 발생: {exc}",
            completed=completed,
            failed=failed,
            group_summaries=group_summaries,
            missing_groups=missing_groups,
            fallback_dir=fallback_dir,
            update_batch_daily=True,
        )
        return 1, payload
    finally:
        try:
            if batch_lock_path.exists():
                cur_lock = json.loads(batch_lock_path.read_text(encoding="utf-8"))
                if int(cur_lock.get("pid") or 0) == os.getpid() and cur_lock.get("kernelLock"):
                    batch_lock_path.unlink(missing_ok=True)
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        exec_lock.release()
