"""주간 예약 실행(sabre_schedule, sabre_schedule_ui, CLI, 커널 잠금, Windows 작업 스케줄러) 검증 테스트."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

import sabre_cli as cli
import sabre_core as c
import sabre_schedule as sched


def _write_dummy_xlsx(path: Path, start: date, end: date) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.append(["날짜", "운임", "조회기준"])
    cur = start
    while cur <= end:
        ws.append([cur.isoformat(), 300000])
        cur += timedelta(days=1)
    wb.save(path)
    return path


class _FakeBackend:
    def __init__(self, *, fail_sync: bool = False, fail_rollback: bool = False):
        self.task_folder = "\\SabreAutoLookup_Fake\\"
        self.fail_sync = fail_sync
        self.fail_rollback = fail_rollback
        self.sync_calls = 0
        self.tasks: dict[str, dict] = {
            d: {"exists": False, "taskName": sched.task_name_for_day(d)} for d in sched.DAY_IDS
        }

    def query_tasks(self) -> dict[str, dict]:
        return json.loads(json.dumps(self.tasks))

    def sync_tasks(self, schedules: dict, spec: dict) -> dict:
        self.sync_calls += 1
        if self.sync_calls == 1 and self.fail_sync:
            raise RuntimeError("모의 작업 스케줄러 등록 실패")
        if self.sync_calls >= 2 and self.fail_rollback:
            raise RuntimeError("모의 롤백 실패")
        for did in sched.DAY_IDS:
            dcfg = schedules["days"][did]
            if dcfg["enabled"]:
                self.tasks[did] = {
                    "exists": True,
                    "taskName": sched.task_name_for_day(did),
                    "taskPath": self.task_folder,
                    "enabled": True,
                    "time": dcfg["time"],
                    "execute": spec["execute"],
                    "arguments": spec["argumentsTemplate"].format(day=did),
                    "workingDir": spec["workingDir"],
                    "nextRunTime": "2026-12-07 " + dcfg["time"],
                }
            else:
                self.tasks[did] = {"exists": False, "taskName": sched.task_name_for_day(did)}
        return {"ok": True}

    def clear_tasks(self) -> dict:
        removed = [t["taskName"] for t in self.tasks.values() if t.get("exists")]
        for did in sched.DAY_IDS:
            self.tasks[did] = {"exists": False, "taskName": sched.task_name_for_day(did)}
        return {"ok": True, "removed": removed}


class ScheduleTest(unittest.TestCase):
    def _sample_routes(self) -> list[dict]:
        return [
            c.normalize_route({
                "routeGroup": "ICN-TAO", "region": "칭다오", "origin": "ICN", "destination": "TAO",
                "airline": "KE", "depFlight": "KE843", "retFlight": "KE844", "days": "2,3", "endDate": "2027-11-15",
            }),
            c.normalize_route({
                "routeGroup": "ICN-DAD", "region": "다낭", "origin": "ICN", "destination": "DAD",
                "airline": "KE", "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-10-31",
            }),
        ]

    def test_manage_inline_schedule_checkbox(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        import sabre_app as app_mod

        qt = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rp, cp, sp = (root / f"sabre-{k}.json" for k in ("routes", "config", "schedules"))
            routes = self._sample_routes()
            routes.insert(1, dict(routes[0], depFlight="KE845"))
            c.save_routes(rp, routes)
            original = rp.read_bytes()
            payload = sched.default_schedules_payload()
            for day in ("mon", "wed"):
                payload["days"][day].update(enabled=True, groups=["ICN-TAO"])
            sched.save_schedules(sp, payload)
            with patch.object(app_mod, "ROUTES_PATH", rp), patch.object(app_mod, "CONFIG_PATH", cp), patch.object(
                    sched, "TaskSchedulerBackend", return_value=_FakeBackend()), patch.object(QMessageBox, "warning") as warn:
                gui = app_mod.App()
                mgr = gui.manage_win = app_mod.ManageWindow(gui)
                mgr.show()
                qt.processEvents()
                try:
                    table = mgr.table
                    self.assertEqual(table.horizontalHeader().visualIndex(mgr.target_col), 1)
                    self.assertEqual(table.rowSpan(0, mgr.target_col), 2)
                    self.assertEqual(len(mgr.target_checks), 2)
                    check = mgr.target_checks[0][1]
                    self.assertTrue(check.isChecked())
                    check.click()
                    self.assertIsNone(gui.schedule_win)
                    self.assertEqual(mgr._muted_rows, {0, 1})
                    saved = sched.load_schedules(sp)
                    self.assertEqual(saved["singleOnlyGroups"], ["ICN-TAO"])
                    self.assertFalse(any(d["groups"] for d in saved["days"].values()))
                    table.selectAll()
                    self.assertEqual(len(mgr.copy_selected_cells().splitlines()[0].split("\t")), len(app_mod.MANAGE_COLS))
                    mgr.start_row_edit(1, 1)
                    mgr.cancel_row_edit()
                    mgr.search_edit.setText("KE845")
                    self.assertFalse(mgr.target_checks[0][1].isChecked())
                    mgr.target_checks[0][1].click()
                    self.assertFalse(sched.load_schedules(sp)["singleOnlyGroups"])
                    gui.open_schedule_window()
                    mgr.target_checks[0][1].click()
                    self.assertEqual(gui.schedule_win.single_view_btn.text(), "단일 전용 (1)")
                    gui.schedule_win.apply_targets(include=["ICN-TAO"])
                    self.assertTrue(mgr.target_checks[0][1].isChecked())
                    self.assertEqual(rp.read_bytes(), original)
                    warn.assert_not_called()
                finally:
                    if gui.schedule_win:
                        gui.schedule_win.close()
                    mgr.close()
                    gui.hide()

    def test_portable_schedule_targets_use_same_folder(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            rp = folder / "sabre-routes.json"
            c.save_routes(rp, self._sample_routes())
            exe = folder / "항공운임 조회 (SABRE VER.).exe"
            exe.touch()
            with patch.object(cli, "PORTABLE_DIR", folder), patch.object(
                    sched, "TaskSchedulerBackend", return_value=_FakeBackend()), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--routes", str(rp), "--schedule-exclude", "ICN-TAO"]), 0)
            cfg = sched.load_schedules(folder / "sabre-schedules.json")
            self.assertEqual(cfg["singleOnlyGroups"], ["ICN-TAO"])
            self.assertEqual(cfg["registeredTarget"]["execute"], str(exe.resolve()))

    def test_single_only_cli_and_sync(self):
        routes = self._sample_routes()
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sabre-schedules.json"
            rp = Path(td) / "sabre-routes.json"
            c.save_routes(rp, routes)
            original = rp.read_bytes()
            payload = sched.default_schedules_payload()
            for day in ("mon", "tue"):
                payload["days"][day].update(enabled=True, groups=["ICN-TAO", "ICN-DAD"])
            sched.save_schedules(sp, payload)

            def run(*args, code=0):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main([*args, "--routes", str(rp)]), code, buf.getvalue())
                return json.loads(buf.getvalue())

            with patch.object(sched, "SCHEDULES_PATH", sp), patch.object(
                    sched, "TaskSchedulerBackend", return_value=_FakeBackend()):
                run("--schedule-exclude", "icn-tao")
                cfg = sched.load_schedules(sp)
                self.assertEqual(cfg["singleOnlyGroups"], ["ICN-TAO"])
                for day in ("mon", "tue"):
                    self.assertEqual(cfg["days"][day]["groups"], ["ICN-DAD"])
                self.assertFalse(sched.sync_routes_into_schedules(routes, cfg)[1]["changed"])
                run("--schedule-set", "mon", "--schedule-add-groups", "ICN-TAO", code=1)
                run("--schedule-exclude", "UNKNOWN", code=1)
                summary = run("--schedule-auto-assign", "mon,tue")["assignmentSummary"]
                self.assertEqual(summary["totalGroups"], 1)
                self.assertEqual(summary["unassignedCount"], 0)
                self.assertEqual(summary["singleOnlyGroups"], ["ICN-TAO"])
                run("--schedule-exclude", "ICN-DAD,ICN-TAO")
                self.assertFalse(any(d["enabled"] for d in sched.load_schedules(sp)["days"].values()))
                back = run("--schedule-include", "ICN-DAD,ICN-TAO")["assignmentSummary"]
                self.assertEqual(back["unassignedCount"], 2)
                self.assertEqual(rp.read_bytes(), original)

    def test_validation_assignment_apply_and_secrets_guard(self):
        self.assertEqual(sched.normalize_day_id("월요일"), "mon")
        self.assertEqual(sched.normalize_day_id("토"), "sat")
        with self.assertRaises(ValueError):
            sched.normalize_day_id("holiday")

        with self.assertRaises(ValueError):
            sched.validate_day_config("mon", {"enabled": True, "groups": []})
        with self.assertRaises(ValueError):
            sched.validate_day_config("mon", {"time": "25:99", "groups": ["ICN-TAO"]})
        with self.assertRaises(ValueError):
            sched.validate_day_config("mon", {"periodMode": "manual", "startDate": "", "groups": ["ICN-TAO"]})
        with self.assertRaises(ValueError):
            sched.validate_day_config("mon", {"password": "secret", "groups": ["ICN-TAO"]})

        payload = sched.default_schedules_payload()
        payload["days"]["mon"] = sched.validate_day_config("mon", {
            "enabled": True, "time": "07:45", "periodMode": "auto", "offsetDays": 5,
            "includeBaggage": True, "groups": ["ICN-TAO", "OLD-GONE"],
        })
        applied = sched.apply_options_to_days(payload, "mon", ["tue"])
        self.assertEqual(applied["days"]["tue"]["time"], "07:45")
        self.assertEqual(applied["days"]["tue"]["offsetDays"], 5)
        self.assertTrue(applied["days"]["tue"]["includeBaggage"])

        common = sched.extract_common_options(applied)
        self.assertEqual(common["time"], "07:45")
        self.assertEqual(common["offsetDays"], 5)
        self.assertTrue(common["includeBaggage"])
        unified = sched.apply_common_options(applied, {"time": "09:15", "includeBaggage": False})
        for did in sched.DAY_IDS:
            self.assertEqual(unified["days"][did]["time"], "09:15")
            self.assertFalse(unified["days"][did]["includeBaggage"])

        # 요일별 추가/중복배정/이동/제외/비우기 헬퍼 검증
        added = sched.add_groups_to_day(unified, "thu", ["ICN-TAO", "ICN-DAD"])
        self.assertEqual(added["days"]["thu"]["groups"], ["ICN-TAO", "ICN-DAD"])
        self.assertTrue(added["days"]["thu"]["enabled"])
        moved = sched.move_group_between_days(added, "thu", "fri", "ICN-DAD")
        self.assertEqual(moved["days"]["thu"]["groups"], ["ICN-TAO"])
        self.assertEqual(moved["days"]["fri"]["groups"], ["ICN-DAD"])
        removed = sched.remove_group_from_day(moved, "mon", "ICN-TAO")
        self.assertEqual(removed["days"]["mon"]["groups"], ["OLD-GONE"])
        self.assertEqual(removed["days"]["thu"]["groups"], ["ICN-TAO"])
        cleared = sched.clear_day_groups(removed, "thu")
        self.assertEqual(cleared["days"]["thu"]["groups"], [])
        self.assertFalse(cleared["days"]["thu"]["enabled"])

        summary = sched.compute_assignment_summary(self._sample_routes(), applied)
        self.assertEqual(summary["totalGroups"], 2)
        self.assertEqual(summary["assignedCount"], 1)
        self.assertEqual(summary["unassignedGroups"], ["ICN-DAD"])
        self.assertEqual(summary["missingGroupsByDay"], {"mon": ["OLD-GONE"]})

    def test_korean_space_path_runner_spec_and_drift(self):
        with tempfile.TemporaryDirectory() as td:
            kdir = Path(td) / "공백 경로" / "세이버 자동조회"
            kdir.mkdir(parents=True)
            spec = sched.resolve_runner_spec(kdir)
            self.assertIn("공백 경로", spec["argumentsTemplate"])
            payload = sched.default_schedules_payload(registered_target={
                "execute": spec["execute"],
                "workingDir": str(Path(td) / "이전 경로"),
                "argumentsTemplate": spec["argumentsTemplate"],
            })
            payload["days"]["mon"]["enabled"] = True
            payload["days"]["mon"]["groups"] = ["ICN-TAO"]
            tasks = {d: {"exists": False} for d in sched.DAY_IDS}
            tasks["mon"] = {
                "exists": True,
                "execute": spec["execute"],
                "arguments": spec["argumentsTemplate"].format(day="mon"),
                "time": "08:30",
            }
            drift = sched.check_registration_drift(payload, tasks, spec)
            self.assertTrue(drift["needsReregister"])
            self.assertTrue(any("실행 위치" in r for r in drift["reasons"]))

    def test_save_sync_rollback_and_recovery_needed(self):
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sabre-schedules.json"
            ok_be = _FakeBackend()
            init_p = sched.default_schedules_payload()
            init_p["days"]["mon"]["groups"] = ["ICN-TAO"]
            init_p["days"]["mon"]["enabled"] = True
            r0 = sched.save_and_sync_schedules(init_p, schedules_path=sp, backend=ok_be)
            self.assertTrue(r0["ok"])
            before_txt = sp.read_text(encoding="utf-8")

            bad_p = json.loads(before_txt)
            bad_p["days"]["tue"]["groups"] = ["ICN-DAD"]
            bad_p["days"]["tue"]["enabled"] = True

            fail_rb_ok = _FakeBackend(fail_sync=True, fail_rollback=False)
            r1 = sched.save_and_sync_schedules(bad_p, schedules_path=sp, backend=fail_rb_ok)
            self.assertFalse(r1["ok"])
            self.assertTrue(r1["rolledBack"])
            self.assertFalse(r1["recoveryNeeded"])
            self.assertEqual(sp.read_text(encoding="utf-8"), before_txt)

            fail_rb_bad = _FakeBackend(fail_sync=True, fail_rollback=True)
            r2 = sched.save_and_sync_schedules(bad_p, schedules_path=sp, backend=fail_rb_bad)
            self.assertFalse(r2["ok"])
            self.assertFalse(r2["rolledBack"])
            self.assertTrue(r2["recoveryNeeded"])
            self.assertEqual(sp.read_text(encoding="utf-8"), before_txt)

    def test_run_scheduled_day_modes_exceptions_and_security(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            out_dir = root / "out"
            c.save_routes(rp, self._sample_routes())
            cp.write_text(json.dumps({
                "agentId": "AGT01", "password": "SUPER_SECRET_PASSWORD", "pcc": "4028",
                "remember": True, "outputRoot": str(out_dir),
            }), encoding="utf-8")

            # 1) auto 기간 계산 + 성공 + 비밀번호 미노출 확인 + app --run-schedule 분기
            p = sched.default_schedules_payload()
            p["days"]["mon"] = sched.validate_day_config("mon", {
                "enabled": True, "time": "08:30", "periodMode": "auto", "offsetDays": 3,
                "includeBaggage": True, "groups": ["ICN-DAD"],
            })
            # 2) manual 기간 만료
            p["days"]["tue"] = sched.validate_day_config("tue", {
                "enabled": True, "time": "09:00", "periodMode": "manual",
                "startDate": "2026-01-01", "endDate": "2026-01-10", "groups": ["ICN-DAD"],
            })
            # 3) 삭제된 그룹만 배정
            p["days"]["wed"] = sched.validate_day_config("wed", {
                "enabled": True, "time": "09:00", "groups": ["DELETED-GRP"],
            })
            # 4) 일부 그룹만 유효 + 일부 누락 -> partial_failed
            p["days"]["thu"] = sched.validate_day_config("thu", {
                "enabled": True, "time": "09:00", "groups": ["ICN-DAD", "DELETED-GRP"],
            })
            sched.save_schedules(sp, p)

            seen_calls = []

            def fake_run_job(route, days, start_d, end_d, today_d, log_fn, stop_ev, **kw):
                log_fn("[1/1] progress test", (1, 1))
                seen_calls.append((c.route_group(route), start_d, end_d, kw.get("include_baggage")))
                return _write_dummy_xlsx(c.output_path(route, days, today_d, root=kw["cfg"]["outputRoot"]), start_d, end_d)

            def fake_launch_login(_cfg, log_fn, _stop, **_kw):
                log_fn("모의 로그인 완료", None)
                return True

            with patch.object(sched.t, "launch_and_login", side_effect=fake_launch_login), \
                 patch.object(sched.t, "run_job", side_effect=fake_run_job):
                code, res = sched.run_scheduled_day(
                    "mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                    today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual(code, 0)
                self.assertEqual(res["status"], "completed")
                self.assertEqual(seen_calls[0], ("ICN-DAD", date(2026, 12, 4), date(2027, 10, 31), True))

                # 비밀번호·에이전트ID가 예약 설정/결과/로그에 없는지 검증
                for fpath in [sp, Path(res["resultFile"]), Path(res["logFile"])]:
                    txt = fpath.read_text(encoding="utf-8")
                    self.assertNotIn("SUPER_SECRET_PASSWORD", txt)
                    self.assertNotIn("AGT01", txt)

                # sabre_app.main --run-schedule 분기
                import sabre_app as app_mod
                with patch.object(sched, "run_scheduled_day", return_value=(0, {"ok": True})) as m_run:
                    self.assertEqual(app_mod.main(["--run-schedule", "mon"]), 0)
                    m_run.assert_called_once()

                # manual 만료
                c_tue, r_tue = sched.run_scheduled_day(
                    "tue", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                    today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual((c_tue, r_tue["status"]), (1, "expired"))

                # 전체 그룹 삭제
                c_wed, r_wed = sched.run_scheduled_day(
                    "wed", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                    today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual((c_wed, r_wed["status"]), (1, "config_needed"))

                # 일부 누락 그룹 -> partial_failed
                c_thu, r_thu = sched.run_scheduled_day(
                    "thu", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                    today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual((c_thu, r_thu["status"]), (1, "partial_failed"))
                self.assertEqual(r_thu["missingGroups"], ["DELETED-GRP"])

                hist = sched.read_schedule_results(logs_dir=logs)
                self.assertEqual(hist["latestByDay"]["mon"]["status"], "completed")
                self.assertEqual(hist["latestByDay"]["tue"]["status"], "expired")

    def test_kernel_lock_duplicate_and_crash_auto_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            c.save_routes(rp, self._sample_routes())
            cp.write_text(json.dumps({
                "agentId": "AGT01", "password": "PW", "pcc": "4028", "remember": True, "outputRoot": str(root / "out"),
            }), encoding="utf-8")
            p = sched.default_schedules_payload()
            p["days"]["mon"] = sched.validate_day_config("mon", {"enabled": True, "groups": ["ICN-DAD"]})
            sched.save_schedules(sp, p)

            # 기존 당일 batch JSON 보존 검증용 더미 파일
            daily = logs / "batch_20261201.json"
            logs.mkdir(parents=True, exist_ok=True)
            daily.write_text('{"status":"running","source":"gui"}\n', encoding="utf-8")

            # 별도 프로세스가 커널 잠금 점유 중일 때 -> skipped_duplicate, batch_20261201.json 불변
            holder_code = (
                "import sys, time; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[1]); import sabre_core as c; "
                "lk = c.try_acquire_execution_lock(Path(sys.argv[2]), 'gui'); "
                "print('LOCKED', flush=True); time.sleep(30)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(Path(__file__).resolve().parent), str(logs)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready = proc.stdout.readline().strip()
                self.assertEqual(ready, "LOCKED")
                code_dup, res_dup = sched.run_scheduled_day(
                    "mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual(code_dup, 1)
                self.assertEqual(res_dup["status"], "skipped_duplicate")
                self.assertEqual(json.loads(daily.read_text(encoding="utf-8"))["source"], "gui")
            finally:
                proc.kill()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # 강제 종료 직후 OS가 커널 잠금을 즉시 해제하므로 다음 예약이 정상 실행된다.
            with patch.object(sched.t, "login_with_otp_retry", return_value=(True, 1, "")), \
                 patch.object(sched.t, "run_job", side_effect=lambda r, d, s, e, td_d, *a, **kw: _write_dummy_xlsx(c.output_path(r, d, td_d, root=kw["cfg"]["outputRoot"]), s, e)):
                code_ok, res_ok = sched.run_scheduled_day(
                    "mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual((code_ok, res_ok["status"]), (0, "completed"))

            # 구버전 비-커널 batch.lock 잔존 시 자동 삭제 금지 + lock_recovery_needed
            legacy_lock = logs / "batch.lock"
            legacy_lock.write_text('{"pid": 999999}', encoding="utf-8")
            code_leg, res_leg = sched.run_scheduled_day(
                "mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, today=date(2026, 12, 1), guard_clock=False,
            )
            self.assertEqual((code_leg, res_leg["status"]), (1, "lock_recovery_needed"))
            self.assertTrue(legacy_lock.exists())

    def test_auth_and_storage_failure_safety(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            c.save_routes(rp, self._sample_routes())
            p = sched.default_schedules_payload()
            p["days"]["mon"] = sched.validate_day_config("mon", {"enabled": True, "groups": ["ICN-DAD"]})
            sched.save_schedules(sp, p)

            # 1) 계정 미저장
            cp.write_text("{}", encoding="utf-8")
            c1, r1 = sched.run_scheduled_day("mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, guard_clock=False)
            self.assertEqual((c1, r1["status"]), (1, "auth_config_needed"))

            # 2) 인증 실패 시 기억 해제
            cp.write_text(json.dumps({
                "agentId": "AGT01", "password": "BAD", "pcc": "4028", "remember": True, "outputRoot": str(root / "out"),
            }), encoding="utf-8")
            with patch.object(sched.t, "login_with_otp_retry", return_value=(False, 1, "아이디/비밀번호 오류로 로그인 중단")):
                c2, r2 = sched.run_scheduled_day("mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, guard_clock=False)
                self.assertEqual((c2, r2["status"]), (1, "auth_failed"))
                saved_cfg = json.loads(cp.read_text(encoding="utf-8"))
                self.assertFalse(saved_cfg["remember"])
                self.assertEqual(saved_cfg["password"], "")

            # 3) 저장 위치 접근 불가 시 대체 경로 보존 + storage_failed
            blocker = root / "blocker_file"
            blocker.write_text("not a dir", encoding="utf-8")
            cp.write_text(json.dumps({
                "agentId": "AGT01", "password": "OK", "pcc": "4028", "remember": True, "outputRoot": str(blocker / "sub"),
            }), encoding="utf-8")
            with patch.object(sched.t, "login_with_otp_retry", return_value=(True, 1, "")), \
                 patch.object(sched.t, "run_job", side_effect=lambda r, d, s, e, td_d, *a, **kw: _write_dummy_xlsx(c.output_path(r, d, td_d, root=kw["cfg"]["outputRoot"]), s, e)):
                c3, r3 = sched.run_scheduled_day(
                    "mon", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs, today=date(2026, 12, 1), guard_clock=False,
                )
                self.assertEqual((c3, r3["status"]), (1, "storage_failed"))
                self.assertTrue(Path(r3["fallbackOutputDir"]).exists())

    def test_cli_schedule_commands_parity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            c.save_routes(rp, self._sample_routes())
            cp.write_text(json.dumps({"agentId": "A", "password": "B", "pcc": "4028", "remember": True, "outputRoot": str(root / "out")}), encoding="utf-8")
            fake_be = _FakeBackend()

            with patch.object(sched, "SCHEDULES_PATH", sp), patch.object(sched, "ROUTES_PATH", rp), \
                 patch.object(sched, "CONFIG_PATH", cp), patch.object(sched, "LOGS_DIR", logs), \
                 patch.object(cli, "ROUTES_PATH", rp), patch.object(cli, "CONFIG_PATH", cp), patch.object(cli, "LOGS_DIR", logs), \
                 patch.object(sched, "TaskSchedulerBackend", return_value=fake_be):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.main([
                        "--schedule-set", "mon", "--schedule-enable", "--schedule-time", "07:30",
                        "--schedule-groups", "ICN-TAO", "--baggage", "--routes", str(rp),
                    ]), 0)
                res_set = json.loads(out.getvalue())
                self.assertTrue(res_set["ok"])
                # --apply-options-all 없이도 시각·수화물 공통 조건이 전 요일 동일 적용됨
                for did in sched.DAY_IDS:
                    self.assertEqual(res_set["schedules"]["days"][did]["time"], "07:30")
                    self.assertTrue(res_set["schedules"]["days"][did]["includeBaggage"])

                out_all = io.StringIO()
                with redirect_stdout(out_all):
                    self.assertEqual(cli.main([
                        "--schedule-set", "all", "--schedule-time", "08:15",
                        "--schedule-offset", "5", "--no-baggage", "--routes", str(rp),
                    ]), 0)
                res_all = json.loads(out_all.getvalue())
                self.assertTrue(res_all["ok"])
                for did in sched.DAY_IDS:
                    self.assertEqual(res_all["schedules"]["days"][did]["time"], "08:15")
                    self.assertEqual(res_all["schedules"]["days"][did]["offsetDays"], 5)
                    self.assertFalse(res_all["schedules"]["days"][did]["includeBaggage"])

                out2 = io.StringIO()
                with redirect_stdout(out2):
                    self.assertEqual(cli.main(["--schedule-list", "--routes", str(rp)]), 0)
                res_list = json.loads(out2.getvalue())
                self.assertEqual(res_list["commonOptions"]["time"], "08:15")
                self.assertEqual(res_list["assignmentSummary"]["unassignedGroups"], ["ICN-DAD"])

                out3 = io.StringIO()
                with redirect_stdout(out3):
                    self.assertEqual(cli.main(["--schedule-disable-day", "mon", "--routes", str(rp)]), 0)
                self.assertFalse(json.loads(out3.getvalue())["schedules"]["days"]["mon"]["enabled"])

                out4 = io.StringIO()
                with redirect_stdout(out4):
                    self.assertEqual(cli.main(["--schedule-auto-assign", "mon,wed", "--routes", str(rp)]), 0)
                res_auto = json.loads(out4.getvalue())
                self.assertTrue(res_auto["ok"])
                self.assertEqual(res_auto["autoAssign"]["targetDays"], ["mon", "wed"])
                self.assertEqual(res_auto["assignmentSummary"]["unassignedCount"], 0)

                # 신규 노선 추가 후 --schedule-sync-routes로 자동 편입 검증
                more_routes = self._sample_routes() + [
                    c.normalize_route({
                        "routeGroup": "ICN-PQC", "region": "푸꾸옥", "origin": "ICN", "destination": "PQC",
                        "airline": "KE", "depFlight": "KE485", "retFlight": "KE486", "days": "3,4", "endDate": "2027-10-31",
                    }),
                ]
                c.save_routes(rp, more_routes)
                out5 = io.StringIO()
                with redirect_stdout(out5):
                    self.assertEqual(cli.main(["--schedule-sync-routes", "--routes", str(rp)]), 0)
                res_sync = json.loads(out5.getvalue())
                self.assertTrue(res_sync["ok"])
                self.assertEqual([x["group"] for x in res_sync["routeSync"]["added"]], ["ICN-PQC"])
                self.assertEqual(res_sync["assignmentSummary"]["unassignedCount"], 0)

                # --schedule-add-groups (중복 배정), --schedule-move-to, --schedule-remove-groups 검증
                out_add = io.StringIO()
                with redirect_stdout(out_add):
                    self.assertEqual(cli.main(["--schedule-set", "tue", "--schedule-add-groups", "ICN-TAO,ICN-DAD", "--routes", str(rp)]), 0)
                res_add = json.loads(out_add.getvalue())
                self.assertTrue(res_add["ok"])
                self.assertEqual(set(res_add["schedules"]["days"]["tue"]["groups"]), {"ICN-TAO", "ICN-DAD"})

                out_mv = io.StringIO()
                with redirect_stdout(out_mv):
                    self.assertEqual(cli.main([
                        "--schedule-set", "tue", "--schedule-groups", "ICN-DAD", "--schedule-move-to", "fri", "--routes", str(rp),
                    ]), 0)
                res_mv = json.loads(out_mv.getvalue())
                self.assertTrue(res_mv["ok"])
                self.assertEqual(res_mv["schedules"]["days"]["tue"]["groups"], ["ICN-TAO"])
                self.assertIn("ICN-DAD", res_mv["schedules"]["days"]["fri"]["groups"])

                out_rm = io.StringIO()
                with redirect_stdout(out_rm):
                    self.assertEqual(cli.main(["--schedule-set", "tue", "--schedule-remove-groups", "ICN-TAO", "--routes", str(rp)]), 0)
                res_rm = json.loads(out_rm.getvalue())
                self.assertTrue(res_rm["ok"])
                self.assertEqual(res_rm["schedules"]["days"]["tue"]["groups"], [])
                self.assertFalse(res_rm["schedules"]["days"]["tue"]["enabled"])

                out6 = io.StringIO()
                with redirect_stdout(out6):
                    self.assertEqual(cli.main(["--schedule-clear", "--routes", str(rp)]), 0)
                self.assertTrue(json.loads(out6.getvalue())["ok"])

                # 주말 요일(sat) 직접 배정 시 autoAssignDays에 자동 포함 확인
                out7 = io.StringIO()
                with redirect_stdout(out7):
                    self.assertEqual(cli.main([
                        "--schedule-set", "sat", "--schedule-enable", "--schedule-groups", "ICN-TAO", "--routes", str(rp),
                    ]), 0)
                res_sat = json.loads(out7.getvalue())
                self.assertTrue(res_sat["ok"])
                self.assertIn("sat", res_sat["schedules"]["autoAssignDays"])
                self.assertTrue(res_sat["schedules"]["masterEnabled"])
                self.assertTrue(res_sat["schedules"]["days"]["sat"]["enabled"])

                # --schedule-set all --schedule-disable / --schedule-enable 검증 (배정 그룹 유지 + 작업 비활성/재활성)
                out8 = io.StringIO()
                with redirect_stdout(out8):
                    self.assertEqual(cli.main(["--schedule-set", "all", "--schedule-disable", "--routes", str(rp)]), 0)
                res_off = json.loads(out8.getvalue())
                self.assertTrue(res_off["ok"])
                self.assertFalse(res_off["schedules"]["masterEnabled"])
                self.assertEqual(res_off["schedules"]["days"]["sat"]["groups"], ["ICN-TAO"])
                self.assertFalse(res_off["schedules"]["days"]["sat"]["enabled"])
                self.assertEqual(res_off["assignmentSummary"]["assignedCount"], 3)

                out9 = io.StringIO()
                with redirect_stdout(out9):
                    self.assertEqual(cli.main(["--schedule-set", "all", "--schedule-enable", "--routes", str(rp)]), 0)
                res_on = json.loads(out9.getvalue())
                self.assertTrue(res_on["ok"])
                self.assertTrue(res_on["schedules"]["masterEnabled"])
                self.assertTrue(res_on["schedules"]["days"]["sat"]["enabled"])

    def test_schedule_ui_offscreen_interactions(self):
        from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
        import sabre_app as app_mod
        import sabre_schedule_ui as sui

        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            c.save_routes(rp, self._sample_routes())
            cp.write_text(json.dumps({"agentId": "A", "password": "B", "pcc": "4028", "remember": True, "outputRoot": str(root / "out")}), encoding="utf-8")
            fake_be = _FakeBackend()

            orig_rp, orig_cfg = app_mod.ROUTES_PATH, app_mod.CONFIG_PATH
            orig_info, orig_warn, orig_crit = QMessageBox.information, QMessageBox.warning, QMessageBox.critical
            QMessageBox.information = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok)
            QMessageBox.warning = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok)
            QMessageBox.critical = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok)
            app_mod.ROUTES_PATH, app_mod.CONFIG_PATH = rp, cp
            gui = app_mod.App()
            try:
                win = sui.ScheduleWindow(
                    gui, backend=fake_be, schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                )
                for removed_attr in (
                    "apply_all_btn", "offset_spin", "preset_btns", "output_lbl",
                    "day_enable_chks", "detail_enable_chk", "unassigned_only_chk",
                    "detail_title_lbl", "add_groups_btn",
                    "account_status_lbl", "tz_lbl", "auto_sync_chk", "refresh_btn",
                    "summary_lbl", "test_run_btn", "save_btn", "clear_all_btn",
                ):
                    self.assertFalse(hasattr(win, removed_attr), removed_attr)
                self.assertFalse(hasattr(sui, "AddRouteGroupsDialog"))
                self.assertTrue(hasattr(win, "group_search_edit"))
                self.assertTrue(win.group_search_edit.isClearButtonEnabled())
                self.assertTrue(hasattr(win, "active_toggle_btn"))
                self.assertTrue(bool(win.active_toggle_btn.property("active")))
                self.assertEqual(win.active_toggle_btn.text(), "● 활성화")
                self.assertTrue(hasattr(win, "select_all_days_btn"))
                self.assertTrue(hasattr(win, "clear_all_days_btn"))
                self.assertEqual(win.auto_assign_btn.text(), "노선 자동 배정")
                self.assertTrue(hasattr(win, "all_view_btn"))
                self.assertTrue(hasattr(win, "unassigned_view_btn"))
                self.assertTrue(hasattr(win, "clear_day_btn"))
                self.assertEqual(win.view_mode, "all")
                self.assertTrue(bool(win.all_view_btn.property("active")))
                self.assertEqual(win.all_view_btn.text(), "예약 대상 (2)")
                def edit_targets(dialog):
                    dialog.listing.selectAll()
                    dialog.search.setText("TAO")
                    dialog.set_selected(False)
                    self.assertEqual(dialog.exclude, {"ICN-TAO"})
                    return dialog.DialogCode.Accepted
                with patch.object(sui.ScheduleTargetsDialog, "exec", edit_targets):
                    win.edit_targets()
                self.assertEqual(sched.load_schedules(sp)["singleOnlyGroups"], ["ICN-TAO"])
                self.assertEqual(win.displayed_groups, ["ICN-DAD"])
                win.single_view_btn.click()
                self.assertEqual(win.displayed_groups, ["ICN-TAO"])
                self.assertFalse(win.move_combos["ICN-TAO"].isEnabled())
                def restore(dialog):
                    dialog.listing.selectAll()
                    dialog.set_selected(True)
                    return dialog.DialogCode.Accepted
                with patch.object(sui.ScheduleTargetsDialog, "exec", restore):
                    win.edit_targets()
                win.all_view_btn.click()
                self.assertEqual(win.unassigned_view_btn.text(), "미배정 (2)")
                self.assertEqual(win.day_meta_lbls["mon"].text(), "0개 그룹")
                self.assertNotIn(":", win.day_meta_lbls["mon"].text())
                self.assertEqual(set(win.displayed_groups), {"ICN-TAO", "ICN-DAD"})
                self.assertFalse(win.clear_day_btn.isEnabled())

                # 상단 검색 바 필터링 검증 (지역명/편명/미일치/초기화 및 불필요한 저장 미발생)
                seq_before_search = win._edit_seq
                win.group_search_edit.setText("다낭")
                self.assertEqual(win.displayed_groups, ["ICN-DAD"])
                win.group_search_edit.setText("KE843")
                self.assertEqual(win.displayed_groups, ["ICN-TAO"])
                win.group_search_edit.setText("없는노선")
                self.assertEqual(win.displayed_groups, [])
                win.group_search_edit.setText("")
                self.assertEqual(set(win.displayed_groups), {"ICN-TAO", "ICN-DAD"})
                self.assertEqual(win._edit_seq, seq_before_search)

                # 그룹 카드 클릭(펼쳐보기) 시 세부 단일 노선 표시 및 접기 확인
                self.assertTrue(win.group_detail_widgets["ICN-TAO"].isHidden())
                self.assertEqual(win.group_expand_lbls["ICN-TAO"].text(), "▸")
                win.toggle_group_expand("ICN-TAO")
                self.assertFalse(win.group_detail_widgets["ICN-TAO"].isHidden())
                self.assertEqual(win.group_expand_lbls["ICN-TAO"].text(), "▾")
                sub_texts = [lbl.text() for lbl in win.group_detail_widgets["ICN-TAO"].findChildren(QLabel)]
                self.assertEqual(sub_texts, ["• KE843/844 +2", "• KE843/844 +3"])

                # 전체 보기에서 mon에 ICN-TAO 배정 및 tue에 중복 추가
                win.select_view("all")
                cb_all = win.move_combos["ICN-TAO"]
                win._on_assign_combo_activated("ICN-TAO", cb_all, cb_all.findData("mon"))
                self.assertTrue(win.draft["days"]["mon"]["enabled"])
                self.assertEqual(win.unassigned_view_btn.text(), "미배정 (1)")
                self.assertEqual(win.day_meta_lbls["mon"].text(), "1개 그룹")

                cb_all2 = win.move_combos["ICN-TAO"]
                win._on_assign_combo_activated("ICN-TAO", cb_all2, cb_all2.findData("tue"))

                # 요일 뷰에서 ICN-TAO만 표시, 검색 필터링, 펼침 상태 유지 및 다시 접기/clear_day_btn 활성 확인
                win.select_day("mon")
                self.assertEqual(win.displayed_groups, ["ICN-TAO"])
                win.group_search_edit.setText("DAD")
                self.assertEqual(win.displayed_groups, [])
                win.group_search_edit.setText("칭다오")
                self.assertEqual(win.displayed_groups, ["ICN-TAO"])
                win.group_search_edit.setText("")
                self.assertTrue(win.clear_day_btn.isEnabled())
                self.assertFalse(win.group_detail_widgets["ICN-TAO"].isHidden())
                self.assertEqual(win.group_expand_lbls["ICN-TAO"].text(), "▾")
                win.toggle_group_expand("ICN-TAO")
                self.assertTrue(win.group_detail_widgets["ICN-TAO"].isHidden())
                self.assertEqual(win.group_expand_lbls["ICN-TAO"].text(), "▸")

                # mon에서 ICN-TAO를 wed로 이동 시 mon에서는 빠지고 wed·tue에 남음 확인
                cb = win.move_combos["ICN-TAO"]
                wed_idx = cb.findData("wed")
                self.assertGreater(wed_idx, 0)
                win._on_move_combo_activated("ICN-TAO", cb, wed_idx)
                self.assertEqual(win.draft["days"]["mon"]["groups"], [])
                self.assertTrue(win.clear_day_btn.isEnabled())
                self.assertIn("ICN-TAO", win.draft["days"]["wed"]["groups"])
                self.assertIn("ICN-TAO", win.draft["days"]["tue"]["groups"])

                # tue에서 제외 버튼 클릭, wed에서 mon으로 이동 후 clear_day_btn 클릭 테스트 후 복구
                win.select_day("tue")
                win.remove_btns["ICN-TAO"].click()
                self.assertEqual(win.draft["days"]["tue"]["groups"], [])
                win.select_day("wed")
                win._on_move_combo_activated("ICN-TAO", win.move_combos["ICN-TAO"], win.move_combos["ICN-TAO"].findData("mon"))
                win.select_day("mon")
                self.assertTrue(win.clear_day_btn.isEnabled())
                win.clear_day_btn.click()
                self.assertEqual(win.draft["days"]["mon"]["groups"], [])
                win.add_groups_to_current_day(["ICN-TAO"])

                win.time_edit.setText("0915")
                win._on_time_edited()
                self.assertEqual(win.time_edit.text(), "09:15")
                win.baggage_chk.setChecked(True)
                win.period_manual_rb.setChecked(True)
                win.start_edit.setText("2026-12-01")
                win.end_edit.setText("2027-01-01")
                win._on_manual_date_edited()
                self.assertEqual(win.end_edit.text(), "2027-01-01")
                self.assertTrue(win.save_schedules_action())
                self.assertTrue(fake_be.tasks["mon"]["exists"])
                self.assertFalse(fake_be.tasks["tue"]["exists"])
                # 상단 공통 조건이 모든 요일에 동일 적용되었는지 확인 (offsetDays 기본값 3 유지)
                for did in sched.DAY_IDS:
                    dcfg = win.saved_schedules["days"][did]
                    self.assertEqual(dcfg["time"], "09:15")
                    self.assertEqual(dcfg["periodMode"], "manual")
                    self.assertEqual(dcfg["offsetDays"], 3)
                    self.assertEqual(dcfg["startDate"], "2026-12-01")
                    self.assertEqual(dcfg["endDate"], "2027-01-01")
                    self.assertTrue(dcfg["includeBaggage"])

                win.select_day("tue")
                self.assertEqual(win.displayed_groups, [])
                self.assertTrue(win.clear_day_btn.isEnabled())
                self.assertTrue(win.baggage_chk.isChecked())
                self.assertEqual(win.end_edit.text(), "2027-01-01")

                # 좌측 '미배정 (n)' 전환 확인
                win.select_view("unassigned")
                self.assertEqual(win.displayed_groups, ["ICN-DAD"])
                self.assertFalse(win.clear_day_btn.isEnabled())

                # 상단 배정 요일 전체 해제 / 전체 선택 버튼 검증 + 변경 직후 불필요한 동기화 경고 미표시 확인
                win.clear_all_days_btn.click()
                self.assertEqual(win.draft["autoAssignDays"], [])
                self.assertFalse(win.empty_days_lbl.isHidden())
                self.assertTrue(win.day_row_frames["mon"].isHidden())
                self.assertTrue(win.drift_banner.isHidden())
                win.select_all_days_btn.click()
                self.assertEqual(list(win.draft["autoAssignDays"]), list(sched.DAY_IDS))
                self.assertTrue(win.empty_days_lbl.isHidden())
                self.assertFalse(win.day_row_frames["sun"].isHidden())

                # 상단 월~일 체크박스 연동(체크된 요일만 좌측 표시) + 노선 자동 배정 버튼 검증
                for d, chk in win.assign_day_chks.items():
                    chk.setChecked(d in ("mon", "thu"))
                self.assertFalse(win.day_row_frames["mon"].isHidden())
                self.assertFalse(win.day_row_frames["thu"].isHidden())
                self.assertTrue(win.day_row_frames["sat"].isHidden())
                self.assertTrue(win.day_row_frames["sun"].isHidden())
                win._auto_assign_groups_action()
                self.assertEqual(len(win.draft["days"]["mon"]["groups"]), 1)
                self.assertEqual(len(win.draft["days"]["thu"]["groups"]), 1)
                self.assertEqual(len(win.draft["days"]["tue"]["groups"]), 0)
                self.assertTrue(win.save_schedules_action())

                # 상단 활성화(초록) / 비활성화(빨강) 토글 버튼 검증 (그룹 배정 유지 + Windows 예약 작업 해제/재등록)
                self.assertTrue(fake_be.tasks["mon"]["exists"])
                self.assertTrue(fake_be.tasks["thu"]["exists"])
                win.active_toggle_btn.click()
                self.assertFalse(bool(win.active_toggle_btn.property("active")))
                self.assertEqual(win.active_toggle_btn.text(), "● 비활성화")
                self.assertFalse(fake_be.tasks["mon"]["exists"])
                self.assertFalse(fake_be.tasks["thu"]["exists"])
                self.assertEqual(len(win.draft["days"]["mon"]["groups"]), 1)
                self.assertEqual(win.unassigned_view_btn.text(), "미배정 (0)")
                win.active_toggle_btn.click()
                self.assertTrue(bool(win.active_toggle_btn.property("active")))
                self.assertEqual(win.active_toggle_btn.text(), "● 활성화")
                self.assertTrue(fake_be.tasks["mon"]["exists"])
                self.assertTrue(fake_be.tasks["thu"]["exists"])

                # Ctrl+Q 단축키: 메인 앱은 유지하고 주간 예약 팝업창만 닫힘 확인
                self.assertEqual(win.quit_shortcut.key().toString(), "Ctrl+Q")
                with patch.object(gui, "quit_app") as m_quit, patch.object(win, "close") as m_close:
                    win._on_quit_shortcut()
                    m_close.assert_called_once()
                    m_quit.assert_not_called()

                # 노선 추가/삭제 시 자동 편입·정리(_sync_schedules_with_routes) 검증
                gui.routes = self._sample_routes()[:1] + [
                    c.normalize_route({
                        "routeGroup": "ICN-PQC", "region": "푸꾸옥", "origin": "ICN", "destination": "PQC",
                        "airline": "KE", "depFlight": "KE485", "retFlight": "KE486", "days": "3", "endDate": "2027-10-31",
                    }),
                ]
                diff = gui._sync_schedules_with_routes(backend=fake_be)
                self.assertIsNotNone(diff)
                self.assertTrue(diff["changed"])
                self.assertEqual([x["group"] for x in diff["removed"]], ["ICN-DAD"])
                self.assertEqual([x["group"] for x in diff["added"]], ["ICN-PQC"])

                res_dlg = sui.ScheduleResultDialog(win, logs_dir=logs)
                res_dlg.close()
                win.close()

                # 저장 버튼 미클릭 상태에서도 즉시 로컬 자동 저장 + 창 닫기(또는 Esc) 시 작업 스케줄러 자동 반영 확인
                gui.routes = self._sample_routes()
                sp2 = root / "sabre-schedules-autosave.json"
                fake_be2 = _FakeBackend()
                win2 = sui.ScheduleWindow(
                    gui, backend=fake_be2, schedules_path=sp2, routes_path=rp, config_path=cp, logs_dir=logs,
                )
                win2.assign_day_chks["sat"].setChecked(True)
                win2.time_edit.setText("1045")
                win2._on_time_edited()
                win2.baggage_chk.setChecked(False)
                win2.select_view("all")
                win2._on_assign_combo_activated("ICN-TAO", win2.move_combos["ICN-TAO"], win2.move_combos["ICN-TAO"].findData("fri"))
                win2._on_assign_combo_activated("ICN-DAD", win2.move_combos["ICN-DAD"], win2.move_combos["ICN-DAD"].findData("sat"))

                disk_mid = sched.load_schedules(sp2)
                self.assertEqual(disk_mid["days"]["fri"]["groups"], ["ICN-TAO"])
                self.assertEqual(disk_mid["days"]["sat"]["groups"], ["ICN-DAD"])
                self.assertEqual(disk_mid["days"]["fri"]["time"], "10:45")
                self.assertFalse(disk_mid["days"]["fri"]["includeBaggage"])
                self.assertIn("sat", disk_mid["autoAssignDays"])

                win2.reject()
                self.assertTrue(fake_be2.tasks["fri"]["exists"])
                self.assertTrue(fake_be2.tasks["sat"]["exists"])

                # 새 창(EXE 재실행 시뮬레이션)에서 그대로 복원 확인
                win3 = sui.ScheduleWindow(
                    gui, backend=fake_be2, schedules_path=sp2, routes_path=rp, config_path=cp, logs_dir=logs,
                )
                self.assertEqual(win3.draft["days"]["fri"]["groups"], ["ICN-TAO"])
                self.assertEqual(win3.draft["days"]["sat"]["groups"], ["ICN-DAD"])
                self.assertEqual(win3.time_edit.text(), "10:45")
                self.assertFalse(win3.baggage_chk.isChecked())
                self.assertFalse(win3.day_row_frames["sat"].isHidden())

                # 1) 지연 도착한 과거 seq 백그라운드 응답이 최신 tasks_status를 덮어쓰지 않고 drift_banner도 띄우지 않는지 검증
                stale_seq = win3._edit_seq
                win3.select_all_days_btn.click()
                win3._auto_assign_groups_action()
                qt_app.processEvents()
                self.assertTrue(fake_be2.tasks["mon"]["exists"])
                self.assertTrue(win3.tasks_status["mon"]["exists"])
                self.assertTrue(win3.drift_banner.isHidden())
                stale_tasks = {d: {"exists": False, "taskName": f"Schedule_{d}"} for d in sched.DAY_IDS}
                win3._on_bg_sync_done(stale_seq, True, "", deepcopy(win3.saved_schedules), stale_tasks)
                self.assertTrue(win3.tasks_status["mon"]["exists"])
                self.assertTrue(win3.drift_banner.isHidden())

                # 2) resync_tasks_action() 호출 시 누락 작업 복구 및 배너 숨김 확인
                fake_be2.tasks["mon"]["exists"] = False
                win3.tasks_status["mon"]["exists"] = False
                self.assertTrue(win3.resync_tasks_action())
                self.assertTrue(fake_be2.tasks["mon"]["exists"])
                self.assertTrue(win3.tasks_status["mon"]["exists"])
                self.assertTrue(win3.drift_banner.isHidden())
                win3.close()

                # 이전 Windows 작업만 남은 상태로 창을 열어도 자동 동기화되어 경고 배너 없이 정리되는지 검증
                sp3 = root / "sabre-schedules-heal.json"
                fake_be3 = _FakeBackend()
                fake_be3.tasks["mon"] = {
                    "exists": True, "taskName": "Schedule_mon", "execute": "old.exe",
                    "arguments": "--run-schedule mon", "workingDir": str(root), "time": "08:30",
                }
                win_heal = sui.ScheduleWindow(
                    gui, backend=fake_be3, schedules_path=sp3, routes_path=rp, config_path=cp, logs_dir=logs,
                )
                self.assertFalse(fake_be3.tasks["mon"]["exists"])
                self.assertTrue(win_heal.drift_banner.isHidden())
                win_heal.close()

                # GUI 조회가 잠금 충돌 시 차단 확인
                lk = c.try_acquire_execution_lock(logs, source="schedule:mon")
                self.assertIsNotNone(lk)
                try:
                    self.assertFalse(gui._acquire_execution_lock())
                finally:
                    lk.release()
            finally:
                QMessageBox.information, QMessageBox.warning, QMessageBox.critical = orig_info, orig_warn, orig_crit
                app_mod.ROUTES_PATH, app_mod.CONFIG_PATH = orig_rp, orig_cfg
                gui.close()
                qt_app.processEvents()

    @unittest.skipUnless(os.name == "nt", "Windows Task Scheduler 테스트는 Windows 전용")
    def test_real_windows_task_scheduler_isolated_folder(self):
        folder = f"\\SabreAutoLookup_Test_{os.getpid()}\\"
        be = sched.TaskSchedulerBackend(task_folder=folder)
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sabre-schedules.json"
            payload = sched.default_schedules_payload()
            payload["days"]["mon"] = sched.validate_day_config("mon", {
                "enabled": True, "time": "23:55", "groups": ["ICN-TAO"],
            })
            spec = sched.resolve_runner_spec(Path(__file__).resolve().parent, task_folder=folder)
            try:
                res = sched.save_and_sync_schedules(payload, schedules_path=sp, backend=be, runner_spec=spec)
                self.assertTrue(res["ok"], res.get("error"))
                tasks = be.query_tasks()
                self.assertTrue(tasks["mon"]["exists"])
                self.assertTrue(bool(tasks["mon"].get("nextRunTime")))
                self.assertFalse(tasks["tue"]["exists"])
            finally:
                be.clear_tasks()
                after = be.query_tasks()
                self.assertFalse(any(t.get("exists") for t in after.values()))

    def test_clock_jump_guard_blocks_misfire_and_allows_legitimate_run(self):
        from datetime import datetime

        # 2026-12-06은 일요일(weekday=6)
        sun_cfg = sched.validate_day_config("sun", {"enabled": True, "time": "08:05", "groups": ["ICN-DAD"]})

        # 1) 안정화 대기 중 wall clock 급변(+9h) 감지 -> wall_drift 차단
        walls = iter([1000.0, 1000.0 + 32402.0])
        monos = iter([50.0, 52.0])
        g1 = sched.check_clock_jump_guard(
            "sun", sun_cfg, settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls), mono_fn=lambda: next(monos),
            now_fn=lambda: datetime(2026, 12, 6, 8, 5, 2),
            event_query_fn=lambda _sec: [],
        )
        self.assertFalse(g1["ok"])
        self.assertEqual(g1["kind"], "wall_drift")

        # 2) +9h 점프 후 즉시 원복되어 실제 시각이 토요일 23:05인 경우 -> time_mismatch 차단
        walls2 = iter([2000.0, 2002.0])
        monos2 = iter([60.0, 62.0])
        g2 = sched.check_clock_jump_guard(
            "sun", sun_cfg, settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls2), mono_fn=lambda: next(monos2),
            now_fn=lambda: datetime(2026, 12, 5, 23, 5, 2),
            event_query_fn=lambda _sec: [],
        )
        self.assertFalse(g2["ok"])
        self.assertEqual(g2["kind"], "time_mismatch")

        # 3) 시각은 맞지만 최근 2분 내 복구되지 않은 +9h 이벤트 로그 감지 -> event_log_jump 차단
        walls3 = iter([3000.0, 3002.0])
        monos3 = iter([70.0, 72.0])
        g3 = sched.check_clock_jump_guard(
            "sun", sun_cfg, settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls3), mono_fn=lambda: next(monos3),
            now_fn=lambda: datetime(2026, 12, 6, 8, 5, 2),
            event_query_fn=lambda _sec: [{"deltaMs": 32400000, "processName": r"\Device\HarddiskVolume4\Naru\SoftPhone\NCCSoftPhone.exe"}],
        )
        self.assertFalse(g3["ok"])
        self.assertEqual(g3["kind"], "event_log_jump")
        self.assertIn("NCCSoftPhone.exe", g3["reason"])

        # 4) +9h 후 -9h로 이미 원복된 이벤트 쌍이 있고 현재 시각이 정상 예약 시각 -> 통과
        walls4 = iter([4000.0, 4002.0])
        monos4 = iter([80.0, 82.0])
        g4 = sched.check_clock_jump_guard(
            "sun", sun_cfg, settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls4), mono_fn=lambda: next(monos4),
            now_fn=lambda: datetime(2026, 12, 6, 8, 5, 3),
            event_query_fn=lambda _sec: [
                {"deltaMs": -32400000, "processName": r"C:\Naru\NCCSoftPhone.exe"},
                {"deltaMs": 32399999, "processName": r"C:\Naru\NCCSoftPhone.exe"},
            ],
        )
        self.assertTrue(g4["ok"])

        # 4-1) 과거(약 2시간 전) +9h 점프의 미래 타임스탬프 잔여 이벤트는 현재 구간 밖이므로 무시 -> 통과
        walls4b = iter([4100.0, 4102.0])
        monos4b = iter([85.0, 87.0])
        g4b = sched.check_clock_jump_guard(
            "mon", sched.validate_day_config("mon", {"enabled": True, "time": "19:50", "groups": ["ICN-DAD"]}),
            settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls4b), mono_fn=lambda: next(monos4b),
            now_fn=lambda: datetime(2026, 12, 7, 19, 50, 4),
            event_query_fn=lambda _sec: [
                {
                    "timeCreated": "2026-12-08 03:02:32",
                    "deltaMs": 32399999,
                    "processName": r"\Device\HarddiskVolume4\Naru\SoftPhone\NCCSoftPhone.exe",
                    "oldTime": "2026-12-07T09:02:32.6990071Z",
                    "newTime": "2026-12-07T18:02:32.6990000Z",
                }
            ],
        )
        self.assertTrue(g4b["ok"])

        # 4-2) 최근 2분 이내 실제 +9h/-9h 왕복 원복 시 미래 TimeCreated의 +9h와 현재 -9h가 모두 포함되어 상쇄 -> 통과
        walls4c = iter([4200.0, 4202.0])
        monos4c = iter([90.0, 92.0])
        g4c = sched.check_clock_jump_guard(
            "mon", sched.validate_day_config("mon", {"enabled": True, "time": "19:50", "groups": ["ICN-DAD"]}),
            settle_sec=2.0,
            sleep_fn=lambda _s: None, wall_fn=lambda: next(walls4c), mono_fn=lambda: next(monos4c),
            now_fn=lambda: datetime(2026, 12, 7, 19, 50, 4),
            event_query_fn=lambda _sec: [
                {
                    "timeCreated": "2026-12-08 04:49:50",
                    "deltaMs": 32399999,
                    "processName": r"\Device\HarddiskVolume4\Naru\SoftPhone\NCCSoftPhone.exe",
                    "oldTime": "2026-12-07T10:49:50.0000000Z",
                    "newTime": "2026-12-07T19:49:50.0000000Z",
                },
                {
                    "timeCreated": "2026-12-07 19:49:51",
                    "deltaMs": -32399000,
                    "processName": r"\Device\HarddiskVolume4\Naru\SoftPhone\NCCSoftPhone.exe",
                    "oldTime": "2026-12-07T19:49:50.0000000Z",
                    "newTime": "2026-12-07T10:49:51.0000000Z",
                },
            ],
        )
        self.assertTrue(g4c["ok"])

        # 5) run_scheduled_day 통합: task_scheduler 트리거에서 가드 실패 시 skipped_clock_jump + batch JSON 보존 + 로그인 미호출
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp, rp, cp, logs = root / "sabre-schedules.json", root / "sabre-routes.json", root / "sabre-config.json", root / "logs"
            c.save_routes(rp, self._sample_routes())
            cp.write_text(json.dumps({
                "agentId": "AGT01", "password": "PW", "pcc": "4028", "remember": True, "outputRoot": str(root / "out"),
            }), encoding="utf-8")
            p = sched.default_schedules_payload()
            p["days"]["sun"] = sun_cfg
            sched.save_schedules(sp, p)
            logs.mkdir(parents=True, exist_ok=True)
            daily = logs / "batch_20261205.json"
            daily.write_text('{"status":"completed","source":"real"}\n', encoding="utf-8")

            fake_guard = {
                "ok": False,
                "kind": "time_mismatch",
                "deltaMin": -540.0,
                "now": datetime(2026, 12, 5, 23, 5, 2),
                "reason": "현재 시각이 예약 시각과 -540.0분 어긋나 시계 점프 오발동으로 판단해 건너뜁니다.",
            }
            with patch.object(sched, "check_clock_jump_guard", return_value=fake_guard) as m_guard, \
                 patch.object(sched.t, "login_with_otp_retry") as m_login:
                code, res = sched.run_scheduled_day(
                    "sun", trigger="task_scheduler", schedules_path=sp, routes_path=rp, config_path=cp, logs_dir=logs,
                )
                self.assertEqual(code, 1)
                self.assertEqual(res["status"], "skipped_clock_jump")
                self.assertEqual(res["statusLabel"], "시계 점프로 건너뜀")
                self.assertTrue(res["skippedClockJump"])
                m_guard.assert_called_once()
                m_login.assert_not_called()
                self.assertEqual(json.loads(daily.read_text(encoding="utf-8"))["source"], "real")

            # 6) CLI --schedule-run --guard-clock 전달 확인
            out = io.StringIO()
            with patch.object(sched, "SCHEDULES_PATH", sp), patch.object(cli, "ROUTES_PATH", rp), \
                 patch.object(cli, "CONFIG_PATH", cp), patch.object(cli, "LOGS_DIR", logs), \
                 patch.object(sched, "run_scheduled_day", return_value=(1, {"ok": False, "status": "skipped_clock_jump"})) as m_run, \
                 redirect_stdout(out):
                rc = cli.main(["--schedule-run", "sun", "--guard-clock"])
                self.assertEqual(rc, 1)
                self.assertTrue(m_run.call_args.kwargs.get("guard_clock"))


if __name__ == "__main__":
    unittest.main()
