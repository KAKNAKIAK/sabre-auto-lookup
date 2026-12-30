"""세이버자동조회 CLI: AI 에이전트·배치 자동화용 명령줄 실행기(진행 로그=stderr, 최종 JSON=stdout)."""
from __future__ import annotations

import argparse
import ctypes
import os
import json
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

import sabre_core as c
import sabre_room as rm
import sabre_schedule as sched
import sabre_terminal as t

BASE_DIR = Path(__file__).resolve().parent
ROUTES_PATH = BASE_DIR / "sabre-routes.json"
CONFIG_PATH = BASE_DIR / "sabre-config.json"
PORTABLE_DIR = BASE_DIR / "release" / "SabreAutoLookup"
LOGS_DIR = BASE_DIR / "logs"


def resolve_routes_path(explicit: str | None = None, base_dir: Path = BASE_DIR) -> Path:
    if explicit:
        return Path(explicit)
    portable = base_dir / "release" / "SabreAutoLookup" / "sabre-routes.json"
    local = base_dir / "sabre-routes.json"
    if portable.exists():
        try:
            if c.load_routes(portable):
                return portable
        except Exception:
            pass
    return local
ALIASES = {"충칭": "중경"}


def _split_csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def load_config(path: Path = CONFIG_PATH) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    port_cfg_p = path.parent / "release" / "SabreAutoLookup" / "sabre-config.json"
    if port_cfg_p.exists() and port_cfg_p.resolve() != path.resolve():
        try:
            pcfg = json.loads(port_cfg_p.read_text(encoding="utf-8"))
            if str(pcfg.get("outputRoot") or "").strip():
                cfg["outputRoot"] = str(pcfg["outputRoot"]).strip()
        except Exception:
            pass
    cfg["_profile_dir"] = str(BASE_DIR / ".chrome-sabre-profile")
    return cfg


def select_jobs(routes: list[dict], *, groups: list[str] | None = None, regions: list[str] | None = None,
                airlines: list[str] | None = None, days_filter: list[int] | None = None,
                select_all: bool = False) -> list[tuple[dict, int]]:
    g_set = {g.upper() for g in (groups or [])}
    r_set = {ALIASES.get(r, r) for r in (regions or [])}
    a_set = {a.upper() for a in (airlines or [])}
    d_set = set(days_filter or [])
    if not (select_all or g_set or r_set or a_set):
        return []
    jobs: list[tuple[dict, int]] = []
    for route in routes:
        if not route.get("enabled", True) or not c.is_complete_route(route):
            continue
        rg = c.route_group(route)
        if g_set and rg not in g_set:
            continue
        if r_set and c.route_region(route) not in r_set:
            continue
        if a_set and route["airline"].upper() not in a_set:
            continue
        for d in route["days"]:
            if not d_set or d in d_set:
                jobs.append((route, d))
    return jobs


summarize_workbook = c.summarize_workbook
_pid_alive = c.pid_alive
login_with_otp_retry = t.login_with_otp_retry


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _write_json(path: Path, data: dict) -> None:
    c._atomic_write_bytes(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _read_active_lock(logs_dir: Path = LOGS_DIR) -> int | None:
    lock_p = logs_dir / "batch.lock"
    if not lock_p.exists():
        return None
    try:
        data = json.loads(lock_p.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        is_kernel = bool(data.get("kernelLock"))
    except (OSError, ValueError):
        return -1  # 생성 중이거나 손상된 잠금은 임의 삭제하지 않는다.
    if pid and _pid_alive(pid):
        return pid
    if is_kernel:
        # 커널 잠금 표시가 있는 경우 OS 커널 잠금(execution.oslock) 점유 여부를 함께 확인한다.
        probe = c.try_acquire_execution_lock(logs_dir, source="probe")
        if probe is None:
            owner = c.read_execution_owner(logs_dir) or {}
            return int(owner.get("pid") or -1)
        probe.release()
        return None
    return -1  # 죽은 구버전 잠금도 자동 삭제하면 다른 시작 프로세스의 새 잠금을 지울 수 있다.


class FilePause:
    """CLI 요청을 GUI와 동일한 엔진의 is_set() 경계에 연결한다."""

    def __init__(self, path: Path, on_change):
        self.path = path
        self.on_change = on_change
        self.paused = False

    def is_set(self) -> bool:
        paused = self.path.exists()
        if paused != self.paused:
            self.paused = paused
            self.on_change(paused)
        return paused


def request_pause(paused: bool) -> dict:
    pid = _read_active_lock(LOGS_DIR)
    if not pid or pid < 0:
        return {"ok": False, "error": "실행 중인 CLI 조회가 없습니다."}
    try:
        lock = json.loads((LOGS_DIR / "batch.lock").read_text(encoding="utf-8"))
        if lock.get("pid") != pid:
            return {"ok": False, "error": "실행 대상이 변경되었습니다. 상태 확인 후 다시 요청하세요."}
        if not lock.get("pauseControl"):
            return {"ok": False, "error": "이 실행은 일시정지를 지원하지 않습니다. 업데이트 후 다시 실행하세요."}
        path = LOGS_DIR / f"pause_{pid}"
        if paused:
            path.touch()
        else:
            path.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"CLI 제어 요청 실패: {exc}"}
    return {"ok": True, "pid": pid, "status": "pause_requested" if paused else "resume_requested"}


def read_batch_status(day_str: str | None = None, logs_dir: Path = LOGS_DIR, *, today: date | None = None) -> dict:
    base_day = today or date.today()
    explicit = (day_str or "").replace("-", "").strip()
    if explicit:
        day = explicit
        res_p = logs_dir / f"batch_{day}.json"
    else:
        today_s = base_day.strftime("%Y%m%d")
        yest_s = (base_day - timedelta(days=1)).strftime("%Y%m%d")
        res_today = logs_dir / f"batch_{today_s}.json"
        res_yest = logs_dir / f"batch_{yest_s}.json"
        if res_today.exists() or not res_yest.exists():
            day, res_p = today_s, res_today
        else:
            day, res_p = yest_s, res_yest
    log_p = logs_dir / f"batch_{day}.log"
    if not res_p.exists():
        return {"ok": False, "status": "not_found", "date": day, "resultFile": str(res_p)}
    data = json.loads(res_p.read_text(encoding="utf-8"))
    data.setdefault("date", day)
    pid = int(data.get("pid") or 0)
    if data.get("status") in ("running", "paused"):
        data["pidAlive"] = _pid_alive(pid)
        if not data["pidAlive"]:
            data["status"] = "crashed"
            data["ok"] = False
    if log_p.exists():
        lines = [ln for ln in log_p.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        data["recentLogs"] = lines[-8:]
    data["resultFile"] = str(res_p)
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="세이버자동조회 CLI (stdout=JSON, stderr=진행 로그)")
    ap.add_argument("--list", action="store_true", help="등록된 노선그룹/노선 목록 JSON 출력")
    ap.add_argument("--login", action="store_true", help="Sabre 로그인(및 세션 확인)만 실행")
    ap.add_argument("--otp-retry", action="store_true", help="모바일 OTP 2단계 재시도(5분×5회 → 10분×3회) 적용")
    ap.add_argument("--detach", action="store_true", help="백그라운드 독립 프로세스로 실행 후 즉시 JSON 반환")
    ap.add_argument("--status", nargs="?", const="", default=None, help="배치 실행 결과 확인 (생략=오늘, 또는 YYYYMMDD)")
    control = ap.add_mutually_exclusive_group()
    control.add_argument("--pause", action="store_true", help="실행 중인 CLI 조회를 현재 조회 완료 후 일시정지")
    control.add_argument("--resume", action="store_true", help="일시정지한 CLI 조회 재개")
    ap.add_argument("--result-file", help=argparse.SUPPRESS)
    ap.add_argument("--log-file", help=argparse.SUPPRESS)
    ap.add_argument("--all", action="store_true", help="사용 중인 모든 노선·항공일수 조회")
    ap.add_argument("--group", help="노선그룹 쉼표 구분 (예: ICN-TAO,ICN-CKG)")
    ap.add_argument("--region", help="지역명 쉼표 구분 (예: 중경,칭다오)")
    ap.add_argument("--airline", help="항공사 코드 쉼표 구분 (예: KE,CA)")
    ap.add_argument("--days", help="항공일수(+N) 필터 쉼표 구분 (예: 2,3)")
    ap.add_argument("--start", help="조회 시작일 YYYY-MM-DD (기본: 오늘+3일)")
    ap.add_argument("--end", help="조회 종료일 YYYY-MM-DD (생략 시 노선별 종료일)")
    ap.add_argument("--routes", help="노선 JSON 파일 경로 지정 (오픈조는 returnOrigin 지정, 기본: 같은 폴더의 sabre-routes.json)")
    ap.add_argument("--undo-routes", action="store_true", help="최근 백업으로 노선 목록(sabre-routes.json) 1단계 되돌리기")
    ap.add_argument("--no-bg", action="store_true", help="브라우저 창을 최소화하지 않음")
    ap.add_argument("--baggage", action="store_true", help="수화물포함조회 적용")
    ap.add_argument("--no-baggage", action="store_true", help="예약 설정 시 수화물포함조회 해제")
    ap.add_argument("--single-date", action="store_true", help="단건 일정 조회 실행 (--start 출발일, --end 도착일)")
    ap.add_argument("--pax", type=int, default=1, help="단건 일정 조회 인원 수 (1~9, 기본 1)")
    ap.add_argument("--reserve-lowest", action="store_true", help="단건 일정 조회 최저가 노선으로 출발·귀국 세그(+명단)까지 Sabre 입력 (저장 없음)")
    ap.add_argument("--reserve-group", default="", help="다중 노선그룹 단건 조회 시 --reserve-lowest 대상 노선그룹 지정 (예: ICN-TAO)")
    ap.add_argument("--names", default="", help="--reserve-lowest 시 입력할 Sabre 명단 엔트리 (예: -LEE/JAEYOUNG MR§-JEONG/CHANYAE MS, 생략 시 명단없음)")
    ap.add_argument("--schedule-list", action="store_true", help="주간 예약 편성·작업 스케줄러 상태·배정 현황 JSON 출력")
    ap.add_argument("--schedule-set", help="지정 요일(mon~sun, 월~일) 또는 all(공통 조건 전체 요일 일괄 적용) 예약 설정 저장 및 작업 반영")
    ap.add_argument("--schedule-enable", action="store_true", help="--schedule-set 시 해당 요일 사용 켜기")
    ap.add_argument("--schedule-disable", action="store_true", help="--schedule-set 시 해당 요일 사용 끄기")
    ap.add_argument("--schedule-time", help="공통 예약 실행 시각 HH:MM (전체 요일 동일 적용)")
    ap.add_argument("--schedule-period", choices=("auto", "manual"), help="공통 조회 기간 모드(auto | manual, 전체 요일 동일 적용)")
    ap.add_argument("--schedule-offset", type=int, help="공통 auto 모드 시작일 오프셋(기본 3, 전체 요일 동일 적용)")
    ap.add_argument("--schedule-groups", help="요일에 배정할 노선그룹 쉼표 구분")
    ap.add_argument("--schedule-add-groups", help="--schedule-set 요일에 기존 배정을 유지한 채 노선그룹 추가(쉼표 구분, 중복 배정 가능)")
    ap.add_argument("--schedule-remove-groups", help="--schedule-set 요일에서 지정 노선그룹만 제외(쉼표 구분)")
    ap.add_argument("--schedule-move-to", help="--schedule-set 요일의 --schedule-groups 노선들을 지정 요일로 이동")
    ap.add_argument("--schedule-clear-groups", action="store_true", help="요일 배정 노선그룹 전체 비우기")
    ap.add_argument("--apply-options-all", action="store_true", help="(하위 호환) 시각·조회기간·수화물 옵션은 기본적으로 전체 요일에 동일 적용됨")
    ap.add_argument("--schedule-enable-day", help="지정 요일 예약만 사용 켜기")
    ap.add_argument("--schedule-disable-day", help="지정 요일 예약만 사용 끄기")
    ap.add_argument("--schedule-exclude", help="단일 전용으로 바꿀 그룹(쉼표 구분, 모든 요일에서 해제)")
    ap.add_argument("--schedule-include", help="예약 대상으로 복귀할 그룹(쉼표 구분, 미배정)")
    ap.add_argument("--schedule-auto-assign", nargs="?", const="", default=None, help="지정 요일(쉼표 구분, 생략 시 저장된 배정 요일)에 예약 대상 그룹 균등 자동 배정")
    ap.add_argument("--schedule-sync-routes", action="store_true", help="현재 노선 목록 기준으로 삭제 그룹 정리 및 신규 노선 자동 편입")
    ap.add_argument("--schedule-auto-sync", action="store_true", help="노선 추가·삭제 자동 반영 켜기")
    ap.add_argument("--no-schedule-auto-sync", action="store_true", help="노선 추가·삭제 자동 반영 끄기")
    ap.add_argument("--schedule-sync", action="store_true", help="현재 실행 경로로 Windows 예약 작업 재등록")
    ap.add_argument("--schedule-clear", action="store_true", help="이 프로그램의 모든 요일 예약 작업 해제")
    ap.add_argument("--schedule-run", help="지정 요일(mon~sun 또는 월~일) 예약 즉시 실행")
    ap.add_argument("--guard-clock", action="store_true", help="--schedule-run 시 시스템 시계 점프 방어 가드 강제 적용")
    ap.add_argument("--schedule-status", nargs="?", const="", default=None, help="요일별 예약 실행 결과 조회")
    ap.add_argument("--room-status", action="store_true", help="현재 팀 노선 공유방 연결 상태 및 저장된 방 목록 JSON 출력")
    ap.add_argument("--room-create", help="새 부서 노선 공유방 생성 (부서/방 이름)")
    ap.add_argument("--room-join", help="부서/방 이름으로 공유방 참여")
    ap.add_argument("--room-switch", help="저장된 다른 부서 공유방으로 전환 (방 ID 또는 이름)")
    ap.add_argument("--room-member-set", help="현재 공유방에서 사용할 내 표시 이름 변경")
    ap.add_argument("--room-leave", action="store_true", help="현재 공유방에서 나가고 로컬 전용 모드로 복귀")
    ap.add_argument("--room-sync", action="store_true", help="현재 공유방 최신 노선 즉시 동기화")
    ap.add_argument("--room-logs", action="store_true", help="현재 공유방 노선 변경 이력(작성자·상세 diff) 조회")
    ap.add_argument("--room-restore", help="지정 변경 이력(logId) 시점으로 공유방 노선 복원 (방장 PIN 필요)")
    ap.add_argument("--room-change-pin", help="방장 PIN 변경 (새 PIN, --room-pin으로 기존 PIN 전달)")
    ap.add_argument("--room-delete", action="store_true", help="현재 공유방 영구 삭제 (방장 PIN 필요)")
    ap.add_argument("--room-member", help="방 생성/입장 시 사용할 작성자 표시 이름")
    ap.add_argument("--room-pin", help="방장 PIN 번호 (숫자 4~6자리)")
    ap.add_argument("--room-limit", type=int, default=50, help="--room-logs 조회 최대 건수 (기본 50)")
    ap.add_argument("--room-actor", help="--room-logs 작성자 이름 필터")
    ap.add_argument("--no-seed-routes", action="store_true", help="--room-create 시 기존 로컬 노선을 가져오지 않고 빈 방으로 생성")
    args = ap.parse_args(argv)

    if args.pause or args.resume:
        if any((args.list, args.login, args.detach, args.all, args.group, args.region,
                args.airline, args.days, args.start, args.end, args.routes,
                args.status is not None, args.result_file, args.log_file, args.otp_retry, args.no_bg,
                args.baggage, args.no_baggage, args.single_date, args.reserve_lowest, args.reserve_group, args.names,
                args.schedule_list, args.schedule_set, args.schedule_include, args.schedule_exclude,
                args.schedule_enable_day, args.schedule_disable_day, args.schedule_sync,
                args.schedule_auto_assign is not None, args.schedule_sync_routes,
                args.schedule_auto_sync, args.no_schedule_auto_sync,
                args.schedule_add_groups, args.schedule_remove_groups, args.schedule_move_to,
                args.schedule_clear, args.schedule_run, args.schedule_status is not None, args.undo_routes,
                args.room_status, args.room_create, args.room_join, args.room_switch,
                args.room_member_set, args.room_leave, args.room_sync, args.room_logs,
                args.room_restore, args.room_change_pin, args.room_delete,
                args.room_member, args.room_pin, args.room_actor, args.no_seed_routes)):
            ap.error("--pause/--resume는 다른 실행 옵션과 함께 사용할 수 없습니다.")
        result = request_pause(args.pause)
        _emit(result)
        return 0 if result["ok"] else 1

    if args.status is not None:
        st = read_batch_status(args.status or None)
        _emit(st)
        return 0 if st.get("status") != "not_found" else 1

    if args.schedule_status is not None:
        try:
            _, _, schedule_logs = _schedule_paths(resolve_routes_path(args.routes))
            res = sched.read_schedule_results(args.schedule_status or None, logs_dir=schedule_logs)
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        _emit(res)
        return 0

    routes_path = resolve_routes_path(args.routes)

    if any((args.room_status, args.room_create, args.room_join, args.room_switch,
            args.room_member_set, args.room_leave, args.room_sync, args.room_logs,
            args.room_restore, args.room_change_pin, args.room_delete)):
        return _handle_room_cli(args, routes_path)

    if args.undo_routes:
        backup_dir = routes_path.parent / "backups"
        prev_routes = c.load_routes(routes_path)
        try:
            res = c.undo_latest_route_backup(routes_path, backup_dir)
        except (OSError, ValueError) as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        final_routes = res["routes"]
        room_rev = None
        mgr = _build_room_manager(routes_path)
        if mgr.is_room_mode():
            try:
                push_res = mgr.push_change(
                    prev_routes,
                    final_routes,
                    action="undo",
                    action_label="노선 되돌리기 (CLI)",
                )
                final_routes = push_res["routes"]
                room_rev = push_res.get("rev")
                c.save_routes(routes_path, final_routes)
            except Exception as exc:
                _emit({"ok": False, "error": f"로컬은 복원되었으나 공유방 반영에 실패했습니다: {exc}"})
                return 1
        _sync_schedules_file(routes_path, final_routes)
        out_payload = {
            "ok": True,
            "routesPath": str(routes_path),
            "restoredFrom": res["restoredFrom"],
            "routeCount": len(final_routes),
        }
        if room_rev is not None:
            out_payload["roomRev"] = room_rev
        _emit(out_payload)
        return 0

    if (args.schedule_include is not None or args.schedule_exclude is not None
            or args.schedule_list or args.schedule_set or args.schedule_enable_day
            or args.schedule_disable_day or args.schedule_sync or args.schedule_clear
            or args.schedule_auto_assign is not None or args.schedule_sync_routes):
        return _handle_schedule_cli(args, routes_path)

    if args.schedule_run:
        return _handle_schedule_run_cli(args, routes_path)

    log_fp = None
    if args.log_file:
        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        log_fp = open(args.log_file, "a", encoding="utf-8")

    def log(msg: str, _prog=None) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}"
        print(line, file=sys.stderr, flush=True)
        if log_fp is not None:
            log_fp.write(line + "\n")
            log_fp.flush()

    if not args.routes:
        mgr = _build_room_manager(routes_path)
        if mgr.is_room_mode():
            try:
                sync_res = mgr.sync_pull(timeout=4.0)
                if sync_res.get("changed"):
                    _sync_schedules_file(routes_path, sync_res["routes"])
            except Exception as exc:
                log(f"공유방 동기화 건너뜀(로컬 캐시 사용): {exc}")

    routes = c.load_routes(routes_path)

    if args.list:
        grouped = c.group_routes(routes)
        _emit({"ok": True, "routesPath": str(routes_path), "groups": list(grouped.keys()),
               "routes": [r for r in routes if r.get("enabled", True) and c.is_complete_route(r)]})
        return 0

    cfg = load_config()
    stop = threading.Event()
    if args.login:
        if args.otp_retry:
            ok, attempts, reason = login_with_otp_retry(cfg, log, stop)
            _emit({"ok": ok, "loginAttempts": attempts, **({"error": reason} if reason else {})})
        else:
            ok = t.launch_and_login(cfg, log, stop)
            _emit({"ok": ok})
        return 0 if ok else 1

    try:
        days_filter = [int(x) for x in _split_csv(args.days)] if args.days else None
        start = date.fromisoformat(args.start) if args.start else date.today() + timedelta(days=3)
        end_override = date.fromisoformat(args.end) if args.end else None
    except ValueError as exc:
        _emit({"ok": False, "error": f"인자 형식 오류: {exc}"})
        return 1

    jobs = select_jobs(routes, groups=_split_csv(args.group), regions=_split_csv(args.region),
                       airlines=_split_csv(args.airline), days_filter=days_filter, select_all=args.all)
    if not jobs:
        _emit({"ok": False, "error": "일치하는 조회 대상이 없습니다. --list 로 등록 노선을 확인하세요."})
        return 1

    if args.single_date or args.reserve_lowest:
        if end_override is None or end_override < start:
            _emit({"ok": False, "error": "단건 일정 조회는 --start(출발일)과 --end(도착일, 출발일 이상)가 필요합니다."})
            return 1
        if args.pax < 1 or args.pax > 9:
            _emit({"ok": False, "error": "인원(--pax)은 1~9 사이 정수로 입력하세요."})
            return 1
        try:
            normalized_names = c.normalize_name_entries(args.names or "")
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        span_days = (end_override - start).days
        planned: list[tuple[dict, int, date, date]] = []
        seen_pairs: set[tuple[str, str, str]] = set()
        for r, _d in jobs:
            skey = (c.route_group(r), r["depFlight"], r["retFlight"])
            if skey in seen_pairs:
                continue
            seen_pairs.add(skey)
            planned.append(({**r, "pax": args.pax}, span_days, start, end_override))
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        exec_lock = c.try_acquire_execution_lock(LOGS_DIR, source="cli_single")
        if exec_lock is None:
            owner = c.read_execution_owner(LOGS_DIR) or {}
            _emit({"ok": False, "alreadyRunning": True, "pid": int(owner.get("pid") or -1),
                   "error": "다른 조회(GUI/CLI/예약)가 이미 실행 중입니다."})
            return 1
        try:
            records = t.run_single_date(
                planned, log, stop, background=not args.no_bg, cfg=cfg, include_baggage=args.baggage,
            )
            popup_text = c.build_single_date_popup_text(records, start, end_override)
            lowest_plans = c.build_lowest_booking_plans_by_group(records, start, end_override)
            lowest_plan = lowest_plans[0] if lowest_plans else None
            def _plan_summary(p: dict) -> dict:
                return {
                    "routeGroup": p["routeGroup"],
                    "flightPair": p["flightPair"],
                    "origin": p["origin"],
                    "destination": p["destination"],
                    "returnOrigin": p["returnOrigin"],
                    "depDate": p["depDate"].isoformat(),
                    "retDate": p["retDate"].isoformat(),
                    "depClass": p["depClass"],
                    "retClass": p["retClass"],
                    "pax": p["pax"],
                    "fare": p["fare"],
                }
            payload: dict[str, Any] = {
                "ok": True,
                "mode": "single_date",
                "depDate": start.isoformat(),
                "arrDate": end_override.isoformat(),
                "pax": args.pax,
                "includeBaggage": bool(args.baggage),
                "summaryText": popup_text,
                "lowest": _plan_summary(lowest_plan) if lowest_plan is not None else None,
                "lowestByGroup": [_plan_summary(p) for p in lowest_plans],
            }
            if args.reserve_lowest:
                if not lowest_plans:
                    payload["ok"] = False
                    payload["error"] = "조회 가능한 최저가 노선이 없어 예약 입력을 진행할 수 없습니다."
                    _emit(payload)
                    return 1
                target_plan: dict | None = None
                req_group = (args.reserve_group or "").strip().upper()
                if req_group:
                    target_plan = next((p for p in lowest_plans if p["routeGroup"].upper() == req_group), None)
                    if target_plan is None:
                        payload["ok"] = False
                        payload["availableGroups"] = [p["routeGroup"] for p in lowest_plans]
                        payload["error"] = f"지정한 노선그룹({req_group})의 최저가 조회 결과가 없습니다."
                        _emit(payload)
                        return 1
                elif len(lowest_plans) >= 2:
                    payload["ok"] = False
                    payload["needsGroupSelection"] = True
                    payload["availableGroups"] = [p["routeGroup"] for p in lowest_plans]
                    payload["error"] = (
                        "2개 이상 노선그룹의 최저가가 조회되었습니다. "
                        "--reserve-group 으로 예약할 노선그룹을 선택하세요."
                    )
                    _emit(payload)
                    return 1
                else:
                    target_plan = lowest_plans[0]
                reserve_res = t.book_segments_and_names(
                    target_plan,
                    normalized_names,
                    log=log,
                    stop=stop,
                    background=False,
                    cfg=cfg,
                )
                payload["reservation"] = reserve_res
            _emit(payload)
            return 0
        except Exception as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        finally:
            exec_lock.release()

    if args.detach:
        probe_lock = c.try_acquire_execution_lock(LOGS_DIR, source="cli_detach_probe")
        if probe_lock is None:
            owner = c.read_execution_owner(LOGS_DIR) or {}
            pid = int(owner.get("pid") or -1)
            _emit({"ok": False, "alreadyRunning": True, "pid": pid, "error": f"이미 실행 중인 조회가 있습니다(PID {pid})."})
            return 1
        probe_lock.release()
        active_pid = _read_active_lock(LOGS_DIR)
        if active_pid:
            _emit({"ok": False, "alreadyRunning": True, "pid": active_pid, "error": f"이미 실행 중인 배치가 있습니다(PID {active_pid})."})
            return 1
        today_str = date.today().strftime("%Y%m%d")
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        res_p = Path(args.result_file) if args.result_file else (LOGS_DIR / f"batch_{today_str}.json")
        log_p = Path(args.log_file) if args.log_file else (LOGS_DIR / f"batch_{today_str}.log")
        child_cmd = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()),
                     "--result-file", str(res_p), "--log-file", str(log_p)]
        if args.otp_retry:
            child_cmd.append("--otp-retry")
        if args.all:
            child_cmd.append("--all")
        for flag, val in (("--group", args.group), ("--region", args.region), ("--airline", args.airline),
                          ("--days", args.days), ("--start", args.start), ("--end", args.end), ("--routes", str(routes_path))):
            if val:
                child_cmd += [flag, val]
        if args.no_bg:
            child_cmd.append("--no-bg")
        if args.baggage:
            child_cmd.append("--baggage")
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        proc = subprocess.Popen(child_cmd, cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        # 자식이 상태와 잠금을 소유한다. 부모가 빠른 완료 결과를 덮어쓰지 않는다.
        _emit({"ok": True, "detached": True, "pid": proc.pid, "resultFile": str(res_p), "logFile": str(log_p)})
        return 0

    res_path = Path(args.result_file) if args.result_file else LOGS_DIR / f"batch_{date.today():%Y%m%d}.json"
    lock_path = LOGS_DIR / "batch.lock"
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    exec_lock = c.try_acquire_execution_lock(LOGS_DIR, source="cli")
    if exec_lock is None:
        owner = c.read_execution_owner(LOGS_DIR) or {}
        _emit({"ok": False, "alreadyRunning": True, "pid": int(owner.get("pid") or -1),
               "error": "다른 조회(GUI/CLI/예약)가 이미 실행 중입니다."})
        return 1
    if _read_active_lock(LOGS_DIR):
        exec_lock.release()
        _emit({"ok": False, "error": "CLI 잠금이 있습니다. 비정상 종료였다면 실행 프로세스가 없음을 확인한 뒤 logs/batch.lock을 수동 정리하세요."})
        return 1
    pause_path = LOGS_DIR / f"pause_{os.getpid()}"
    pause_path.unlink(missing_ok=True)
    try:
        _write_json(lock_path, {"pid": os.getpid(), "pauseControl": True, "kernelLock": True, "source": "cli"})
    except OSError:
        exec_lock.release()
        _emit({"ok": False, "error": "다른 CLI 조회가 시작 중입니다."})
        return 1
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t0, today = time.monotonic(), date.today()
    completed, failed, group_summaries = [], [], []
    login_attempts = 0

    def _save_progress(status: str, ok_flag: bool, error: str = "") -> dict:
        payload = {
            "ok": ok_flag,
            "status": status,
            "pid": os.getpid(),
            "startedAt": started_at,
            "start": start.isoformat(),
            "groups": _split_csv(args.group),
            "loginAttempts": login_attempts,
            "elapsedSec": round(time.monotonic() - t0, 1),
            "completed": completed,
            "failed": failed,
            "groupSummaries": group_summaries,
        }
        if status not in ("running", "paused"):
            payload["finishedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if error:
            payload["error"] = error
        if args.log_file:
            payload["logFile"] = args.log_file
        if res_path is not None:
            _write_json(res_path, payload)
        return payload

    def pause_changed(paused: bool) -> None:
        log("일시정지됨" if paused else "조회 재개")
        _save_progress("paused" if paused else "running", True)

    pause = FilePause(pause_path, pause_changed)
    try:
        _save_progress("running", True)
        if args.otp_retry:
            ok_login, login_attempts, reason = login_with_otp_retry(cfg, log, stop)
            if not ok_login:
                payload = _save_progress("failed", False, error=reason)
                _emit(payload)
                return 1
        out_root = cfg.get("outputRoot")
        planned, issues = c.plan_jobs(jobs, start, end_override)
        for msg in issues:
            failed.append({"job": msg.split(":", 1)[0], "reason": msg.split(":", 1)[1].strip()})
            log(f"제외: {msg}")
        by_group: dict[str, list[tuple[dict, int, date, date]]] = {}
        for item in planned:
            by_group.setdefault(c.route_group(item[0]), []).append(item)
        aborted = False
        seq = 0
        for rg, grp_items in by_group.items():
            is_multi = len(grp_items) >= 2
            grp_done: list[tuple[dict, int, Path]] = []
            for route, days, job_start, end in grp_items:
                if t.wait_for_resume(stop, pause):
                    aborted = True
                    break
                seq += 1
                name = f"{rg} {c.route_region(route)} {c.flight_pair_label(route)} +{days}"
                log(f"시작: {name} ({job_start} ~ {end})")
                job_out = c.temp_job_path(route, days, job_start, today, seq=seq, root=out_root) if is_multi else None
                try:
                    path = t.run_job(route, days, job_start, end, today, log, stop, background=not args.no_bg, cfg=cfg,
                                     out_path=job_out, include_baggage=bool(args.baggage), pause=pause)
                except Exception as exc:
                    failed.append({"job": name, "reason": str(exc)})
                    log(f"실패: {name} - {exc}")
                    if isinstance(exc, (t.SessionExpired, RuntimeError)):
                        aborted = True
                        break
                    continue
                if path:
                    completed.append({"job": name, **summarize_workbook(path)})
                    grp_done.append((route, days, path))
                else:
                    failed.append({"job": name, "reason": "중단됨"})
                    aborted = True
                    break
            if len(grp_done) >= 2:
                for sum_path in c.save_group_summaries({rg: grp_done}, today, root=out_root):
                    group_summaries.append(str(sum_path))
                    log(f"그룹 최저가 통합 완료: {sum_path}")
            elif len(grp_done) == 1 and is_multi:
                r0, d0, p0 = grp_done[0]
                final_p = c.output_path(r0, d0, today, root=out_root)
                final_p.parent.mkdir(parents=True, exist_ok=True)
                os.replace(p0, final_p)
                completed[-1]["file"] = str(final_p)
            _save_progress("running", True)
            if aborted:
                break
        tmp_dir = (Path(str(out_root).strip()) if str(out_root or "").strip() else c.OUTPUT_ROOT) / ".tmp_work"
        if tmp_dir.exists() and not any(tmp_dir.iterdir()):
            tmp_dir.rmdir()

        ok = bool(completed) and not failed
        payload = _save_progress("completed" if ok else "failed", ok)
        _emit(payload)
        return 0 if ok else 1
    finally:
        pause_path.unlink(missing_ok=True)
        if lock_path is not None and lock_path.exists():
            try:
                if int(json.loads(lock_path.read_text(encoding="utf-8")).get("pid") or 0) == os.getpid():
                    lock_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        exec_lock.release()
        if log_fp is not None:
            log_fp.close()


def _build_room_manager(routes_path: Path) -> rm.RoomManager:
    cfg_p = routes_path.parent / "sabre-config.json"
    if not cfg_p.exists():
        cfg_p = CONFIG_PATH
    return rm.RoomManager(routes_path, config_path=cfg_p)


def _schedule_paths(routes_path: Path):
    """포터블판 노선을 선택하면 해당 실행 파일과 같은 폴더의 예약 설정을 사용한다."""
    folder = routes_path.resolve().parent
    exe = folder / "항공운임 조회 (SABRE VER.).exe"
    if exe.is_file() and folder == PORTABLE_DIR.resolve():
        return folder / "sabre-schedules.json", folder / "sabre-config.json", folder / "logs"
    return sched.SCHEDULES_PATH, CONFIG_PATH, LOGS_DIR


def _schedule_runner(folder: Path, backend):
    exe = folder.resolve() / "항공운임 조회 (SABRE VER.).exe"
    if exe.is_file() and folder.resolve() == PORTABLE_DIR.resolve():
        return {"mode": "frozen", "execute": str(exe), "workingDir": str(exe.parent),
                "argumentsTemplate": "--run-schedule {day}", "scriptPath": "",
                "taskFolder": backend.task_folder}
    return sched.resolve_runner_spec(folder, task_folder=backend.task_folder)


def _sync_schedules_file(routes_path: Path, routes: list[dict]) -> None:
    schedules_path = routes_path.parent / "sabre-schedules.json"
    if not schedules_path.exists():
        return
    current = sched.load_schedules(schedules_path)
    updated, diff = sched.sync_routes_into_schedules(routes, current)
    if diff.get("changed"):
        be = sched.TaskSchedulerBackend()
        spec = _schedule_runner(schedules_path.parent, be)
        sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=be, runner_spec=spec)


def _handle_room_cli(args: argparse.Namespace, routes_path: Path) -> int:
    mgr = _build_room_manager(routes_path)
    try:
        if args.room_status:
            _emit({"ok": True, **mgr.get_status()})
            return 0
        if args.room_create:
            if not args.room_member:
                raise rm.RoomError("--room-create 사용 시 --room-member <이름>이 필요합니다.")
            if not args.room_pin:
                raise rm.RoomPinError("--room-create 사용 시 --room-pin <4~6자리>가 필요합니다.")
            res = mgr.create_room(
                args.room_create,
                args.room_member,
                args.room_pin,
                seed_from_local=not args.no_seed_routes,
            )
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "room": res["room"], "roomName": res["room"]["roomName"], "routeCount": len(res["routes"]), "log": res["log"]})
            return 0
        if args.room_join:
            if not args.room_member:
                raise rm.RoomError("--room-join 사용 시 --room-member <이름>이 필요합니다.")
            res = mgr.join_room(args.room_join, args.room_member)
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "room": res["room"], "routeCount": len(res["routes"])})
            return 0
        if args.room_switch:
            res = mgr.switch_room(args.room_switch)
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "room": res["room"], "routeCount": len(res["routes"])})
            return 0
        if args.room_member_set:
            res = mgr.update_member_name(args.room_member_set)
            _emit(res)
            return 0
        if args.room_leave:
            res = mgr.leave_room()
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "wasRoom": res["wasRoom"], "routeCount": len(res["routes"])})
            return 0
        if args.room_sync:
            res = mgr.sync_pull()
            if res.get("changed"):
                _sync_schedules_file(routes_path, res["routes"])
            _emit({
                "ok": True,
                "mode": res["mode"],
                "changed": res.get("changed", False),
                "rev": res.get("rev"),
                "routeCount": len(res.get("routes") or []),
                "updatedBy": res.get("updatedBy", ""),
                "lastSummary": res.get("lastSummary", ""),
            })
            return 0
        if args.room_logs:
            items = mgr.list_logs(limit=args.room_limit, actor=args.room_actor or "")
            _emit({"ok": True, "count": len(items), "logs": items})
            return 0
        if args.room_restore:
            if not args.room_pin:
                raise rm.RoomPinError("--room-restore 사용 시 --room-pin <4~6자리>가 필요합니다.")
            res = mgr.restore_log(args.room_restore, args.room_pin)
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "rev": res["rev"], "routeCount": len(res["routes"]), "log": res["log"]})
            return 0
        if args.room_change_pin:
            if not args.room_pin:
                raise rm.RoomPinError("--room-change-pin 사용 시 기존 PIN(--room-pin)이 필요합니다.")
            res = mgr.change_pin(args.room_pin, args.room_change_pin)
            _emit({"ok": True, "rev": res["rev"], "log": res["log"]})
            return 0
        if args.room_delete:
            if not args.room_pin:
                raise rm.RoomPinError("--room-delete 사용 시 --room-pin <4~6자리>가 필요합니다.")
            res = mgr.delete_room(args.room_pin)
            _sync_schedules_file(routes_path, res["routes"])
            _emit({"ok": True, "deletedRoomId": res["deletedRoomId"], "routeCount": len(res["routes"])})
            return 0
    except rm.RoomError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    _emit({"ok": False, "error": "알 수 없는 방 명령입니다."})
    return 1


def _handle_schedule_cli(args: argparse.Namespace, routes_path: Path) -> int:
    schedules_path, _, schedule_logs = _schedule_paths(routes_path)
    backend = sched.TaskSchedulerBackend()
    spec = _schedule_runner(schedules_path.parent, backend)
    routes = c.load_routes(routes_path)
    schedules = sched.load_schedules(schedules_path)

    if args.schedule_include is not None or args.schedule_exclude is not None:
        try:
            include = _split_csv(args.schedule_include or "")
            exclude = _split_csv(args.schedule_exclude or "")
            if not (include or exclude) or any((args.schedule_list, args.schedule_clear, args.schedule_set,
                    args.schedule_run, args.schedule_sync, args.schedule_sync_routes, args.schedule_enable_day,
                    args.schedule_disable_day, args.schedule_auto_assign is not None)):
                raise ValueError("예약 대상 변경은 그룹을 지정해 다른 예약 명령과 별도로 실행하세요.")
            updated = sched.update_schedule_targets(routes, schedules, include=include, exclude=exclude)
            res = sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=backend, runner_spec=spec)
            if res.get("ok"):
                res["assignmentSummary"] = sched.compute_assignment_summary(routes, res["schedules"])
        except (ValueError, OSError) as exc:
            res = {"ok": False, "error": str(exc)}
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.schedule_clear:
        try:
            res = sched.clear_all_schedules(schedules_path=schedules_path, backend=backend)
        except Exception as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        _emit(res)
        return 0

    if args.schedule_list:
        try:
            tasks = backend.query_tasks()
            task_query_error = ""
        except Exception as exc:
            tasks = {}
            task_query_error = str(exc)
        summary = sched.compute_assignment_summary(routes, schedules)
        drift = sched.check_registration_drift(schedules, tasks, spec)
        results = sched.read_schedule_results(logs_dir=schedule_logs)
        _emit({
            "ok": True,
            "schedulesPath": str(schedules_path),
            "routesPath": str(routes_path),
            "commonOptions": sched.extract_common_options(schedules),
            "schedules": schedules,
            "tasks": tasks,
            "taskQueryError": task_query_error,
            "assignmentSummary": summary,
            "drift": drift,
            "latestResults": results["latestByDay"],
        })
        return 0

    if args.schedule_sync:
        res = sched.save_and_sync_schedules(schedules, schedules_path=schedules_path, backend=backend, runner_spec=spec)
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.schedule_auto_assign is not None:
        try:
            target_days = _split_csv(args.schedule_auto_assign) if args.schedule_auto_assign.strip() else None
            updated, stats = sched.auto_assign_groups_evenly(routes, schedules, target_days=target_days)
            if args.schedule_auto_sync and args.no_schedule_auto_sync:
                raise ValueError("--schedule-auto-sync와 --no-schedule-auto-sync를 동시에 지정할 수 없습니다.")
            if args.schedule_auto_sync:
                updated["autoSyncRoutes"] = True
            elif args.no_schedule_auto_sync:
                updated["autoSyncRoutes"] = False
            res = sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=backend, runner_spec=spec)
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        if res.get("ok"):
            res["autoAssign"] = stats
            res["assignmentSummary"] = sched.compute_assignment_summary(routes, res["schedules"])
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.schedule_sync_routes:
        updated, diff = sched.sync_routes_into_schedules(routes, schedules)
        res = sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=backend, runner_spec=spec) if diff["changed"] else {"ok": True, "schedules": updated}
        res["routeSync"] = diff
        if res.get("ok"):
            res["assignmentSummary"] = sched.compute_assignment_summary(routes, res["schedules"])
        _emit(res)
        return 0 if res.get("ok") else 1

    try:
        if args.schedule_enable_day or args.schedule_disable_day:
            did = sched.normalize_day_id(args.schedule_enable_day or args.schedule_disable_day)
            updated = json.loads(json.dumps(schedules))
            if args.schedule_enable_day:
                updated["masterEnabled"] = True
            updated["days"][did]["enabled"] = bool(args.schedule_enable_day)
        else:
            if args.baggage and args.no_baggage:
                raise ValueError("--baggage와 --no-baggage를 동시에 지정할 수 없습니다.")
            common_patch: dict[str, Any] = {}
            if args.schedule_time:
                common_patch["time"] = args.schedule_time
            if args.schedule_period:
                common_patch["periodMode"] = args.schedule_period
            if args.schedule_offset is not None:
                common_patch["offsetDays"] = args.schedule_offset
            if args.start is not None:
                common_patch["startDate"] = args.start
            if args.end is not None:
                common_patch["endDate"] = args.end
            if args.baggage:
                common_patch["includeBaggage"] = True
            elif args.no_baggage:
                common_patch["includeBaggage"] = False

            updated = json.loads(json.dumps(schedules))
            target_raw = str(args.schedule_set or "").strip().lower()
            if target_raw == "all":
                if (args.schedule_clear_groups
                        or args.schedule_groups is not None or args.schedule_add_groups is not None
                        or args.schedule_remove_groups is not None or args.schedule_move_to is not None):
                    raise ValueError("--schedule-set all에는 공통 옵션과 전체 활성화/비활성화(--schedule-enable/--schedule-disable)만 지정할 수 있습니다.")
                if args.schedule_enable and args.schedule_disable:
                    raise ValueError("--schedule-enable과 --schedule-disable을 동시에 지정할 수 없습니다.")
                base_common = sched.extract_common_options(updated)
                base_common.update(common_patch)
                updated = sched.apply_common_options(updated, base_common)
                if args.schedule_enable:
                    updated = sched.set_master_enabled(updated, True)
                elif args.schedule_disable:
                    updated = sched.set_master_enabled(updated, False)
            else:
                did = sched.normalize_day_id(args.schedule_set)
                if args.schedule_enable and args.schedule_disable:
                    raise ValueError("--schedule-enable과 --schedule-disable을 동시에 지정할 수 없습니다.")
                if args.schedule_move_to is not None:
                    move_groups = [g.upper() for g in _split_csv(args.schedule_groups or "")]
                    if not move_groups:
                        raise ValueError("--schedule-move-to 사용 시 이동할 --schedule-groups를 지정해야 합니다.")
                    for grp in move_groups:
                        updated = sched.move_group_between_days(updated, did, args.schedule_move_to, grp)
                elif args.schedule_clear_groups:
                    updated = sched.clear_day_groups(updated, did)
                elif args.schedule_groups is not None:
                    updated["days"][did]["groups"] = [g.upper() for g in _split_csv(args.schedule_groups)]

                if args.schedule_add_groups is not None:
                    updated = sched.add_groups_to_day(updated, did, _split_csv(args.schedule_add_groups))
                if args.schedule_remove_groups is not None:
                    for grp in _split_csv(args.schedule_remove_groups):
                        updated = sched.remove_group_from_day(updated, did, grp)

                day_cfg = updated["days"][did]
                if args.schedule_enable:
                    updated["masterEnabled"] = True
                    day_cfg["enabled"] = True
                elif args.schedule_disable:
                    day_cfg["enabled"] = False
                elif args.schedule_clear_groups or args.schedule_groups is not None:
                    day_cfg["enabled"] = bool(updated.get("masterEnabled", True) and day_cfg["groups"])
                if common_patch or args.apply_options_all:
                    merged_common = sched.extract_common_options(updated)
                    merged_common.update(common_patch)
                    updated = sched.apply_common_options(updated, merged_common)
        res = sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=backend, runner_spec=spec)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1

    if res.get("ok"):
        res["assignmentSummary"] = sched.compute_assignment_summary(routes, res["schedules"])
    _emit(res)
    return 0 if res.get("ok") else 1


def _handle_schedule_run_cli(args: argparse.Namespace, routes_path: Path) -> int:
    try:
        did = sched.normalize_day_id(args.schedule_run)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1

    schedules_path, schedule_config, schedule_logs = _schedule_paths(routes_path)
    if args.detach:
        probe_lock = c.try_acquire_execution_lock(schedule_logs, source="cli_schedule_detach_probe")
        if probe_lock is None:
            owner = c.read_execution_owner(schedule_logs) or {}
            pid = int(owner.get("pid") or -1)
            _emit({"ok": False, "alreadyRunning": True, "pid": pid, "error": f"이미 실행 중인 조회가 있습니다(PID {pid})."})
            return 1
        probe_lock.release()
        active_pid = _read_active_lock(schedule_logs)
        if active_pid:
            _emit({"ok": False, "alreadyRunning": True, "pid": active_pid, "error": f"이미 실행 중인 배치가 있습니다(PID {active_pid})."})
            return 1
        child_cmd = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--schedule-run", did]
        if args.routes:
            child_cmd += ["--routes", str(routes_path)]
        if getattr(args, "guard_clock", False):
            child_cmd += ["--guard-clock"]
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        proc = subprocess.Popen(child_cmd, cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        _emit({"ok": True, "detached": True, "dayId": did, "pid": proc.pid})
        return 0

    code, payload = sched.run_scheduled_day(
        did,
        trigger="cli",
        schedules_path=schedules_path,
        routes_path=routes_path,
        config_path=schedule_config,
        logs_dir=schedule_logs,
        guard_clock=bool(getattr(args, "guard_clock", False)),
    )
    _emit(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

