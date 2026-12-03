"""부서별 방 입장 · 3-Way 병합 · 방장 PIN · 변경 이력(Audit Log) · GUI/CLI 단위 테스트."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import sabre_app as app_mod
import sabre_cli as cli
import sabre_core as c
import sabre_room as rm
import sabre_room_ui as rm_ui


def _make_route(
    group: str = "ICN-TAO",
    origin: str = "ICN",
    dest: str = "TAO",
    airline: str = "KE",
    dep: str = "KE843",
    ret: str = "KE844",
    days: str = "2,3",
    end_date: str = "2027-03-28",
) -> dict:
    return c.normalize_route({
        "routeGroup": group,
        "origin": origin,
        "destination": dest,
        "airline": airline,
        "depFlight": dep,
        "retFlight": ret,
        "days": days,
        "endDate": end_date,
    })


class RoomCoreTest(unittest.TestCase):
    def test_create_join_switch_leave_and_local_backup(self):
        backend = rm.MemoryRoomBackend()
        r_local = _make_route()
        r_vn = _make_route("VN-ICN-DAD-KE", "ICN", "DAD", "KE", "KE457", "KE458", "3", "2027-05-01")
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            p1 = Path(tmp1) / "sabre-routes.json"
            p2 = Path(tmp2) / "sabre-routes.json"
            c.save_routes(p1, [r_local])
            c.save_routes(p2, [])

            mgr1 = rm.RoomManager(p1, backend=backend)
            mgr2 = rm.RoomManager(p2, backend=backend)

            # 1) 중국팀 방 생성 (로컬 노선 가져오기) + 중복 이름 방지
            created_cn = mgr1.create_room("중국팀", "홍길동", "1234", seed_from_local=True)
            self.assertEqual(len(created_cn["routes"]), 1)
            self.assertEqual(mgr1.get_status()["mode"], "room")
            with self.assertRaises(rm.RoomError):
                mgr2.create_room("중국팀", "김민수", "1234")

            # 2) 직원 2가 방 이름으로 바로 참여
            joined = mgr2.join_room("중국팀", "김민수")
            self.assertEqual(joined["routes"], [r_local])
            self.assertEqual(c.load_routes(p2), [r_local])

            # 3) 직원 1이 동남아팀 방을 빈 방으로 하나 더 생성 -> 노선 추가 -> 다부서 전환
            created_vn = mgr1.create_room("동남아팀", "홍길동", "5678", seed_from_local=False)
            self.assertEqual(created_vn["routes"], [])
            mgr1.push_change([], [r_vn], action="add", action_label="노선 추가")
            self.assertEqual(c.load_routes(p1), [r_vn])

            # 중국팀으로 전환 시 중국팀 노선이 로컬 sabre-routes.json에 반영
            sw = mgr1.switch_room("중국팀")
            self.assertEqual(sw["routes"], [r_local])
            self.assertEqual(c.load_routes(p1), [r_local])

            # 방 나가기 시 최초 단독 로컬 노선(sabre-routes.local.json) 복원
            left = mgr1.leave_room()
            self.assertTrue(left["wasRoom"])
            self.assertEqual(mgr1.get_status()["mode"], "local")
            self.assertEqual(c.load_routes(p1), [r_local])

    def test_audit_log_diff_and_three_way_merge(self):
        backend = rm.MemoryRoomBackend()
        r_dad = _make_route("VN-ICN-DAD-KE", "ICN", "DAD", "KE", "KE457", "KE458", "3", "2026-12-31")
        r_tao = _make_route("ICN-TAO", "ICN", "TAO", "KE", "KE843", "KE844", "2", "2026-12-31")
        r_bkk = _make_route("TH-ICN-BKK-KE", "ICN", "BKK", "KE", "KE651", "KE652", "3", "2027-03-28")

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            p1, p2 = Path(tmp1) / "sabre-routes.json", Path(tmp2) / "sabre-routes.json"
            c.save_routes(p1, [r_dad, r_tao])
            c.save_routes(p2, [])
            mgr1 = rm.RoomManager(p1, backend=backend)
            mgr2 = rm.RoomManager(p2, backend=backend)

            res = mgr1.create_room("동남아팀", "김민수", "2468", seed_from_local=True)
            mgr2.join_room("동남아팀", "이영희")

            # 같은 rev(v1) 상태에서 김민수는 다낭 종료일 수정, 이영희는 방콕 추가
            r_dad_new = {**r_dad, "endDate": "2027-03-28"}
            p1_res = mgr1.push_change([r_dad, r_tao], [r_dad_new, r_tao], action="edit", action_label="노선 수정")
            self.assertFalse(p1_res["merged"])
            self.assertEqual(p1_res["rev"], 2)

            p2_res = mgr2.push_change([r_dad, r_tao], [r_dad, r_tao, r_bkk], action="add", action_label="노선 추가")
            self.assertTrue(p2_res["merged"])
            self.assertEqual(p2_res["rev"], 3)
            self.assertEqual(len(p2_res["routes"]), 3)
            self.assertEqual(p2_res["routes"][0]["endDate"], "2027-03-28")

            # 감사 로그에 작성자와 상세 필드 diff가 한글로 기록되는지 검증
            logs = mgr1.list_logs(limit=10)
            self.assertEqual(len(logs), 3)
            self.assertEqual(logs[0]["actorName"], "이영희")
            self.assertIn("TH-ICN-BKK-KE", logs[0]["detailText"])
            self.assertEqual(logs[1]["actorName"], "김민수")
            self.assertIn("조회종료일: 2026-12-31 → 2027-03-28", logs[1]["detailText"])

            # 동일 노선 동시 수정 시 RoomMergeConflict 발생 확인 (mgr1은 아직 v2 캐시)
            r_dad_conflict = {**r_dad_new, "pax": 4}
            mgr1.sync_pull()  # v3 기준
            mgr2.push_change(p2_res["routes"], [{**r_dad_new, "pax": 2}, r_tao, r_bkk], action="edit", action_label="노선 수정")
            with self.assertRaises(rm.RoomMergeConflict) as ctx:
                mgr1.push_change(p2_res["routes"], [r_dad_conflict, r_tao, r_bkk], action="edit", action_label="노선 수정")
            self.assertEqual(len(ctx.exception.conflicts), 1)

    def test_pin_protection_restore_and_delete(self):
        backend = rm.MemoryRoomBackend()
        r1 = _make_route()
        r2 = _make_route("ICN-CKG", "ICN", "CKG", "CA", "CA440", "CA439", "3", "2027-04-01")
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            p1, p2 = Path(tmp1) / "sabre-routes.json", Path(tmp2) / "sabre-routes.json"
            c.save_routes(p1, [r1])
            mgr1 = rm.RoomManager(p1, backend=backend)
            mgr2 = rm.RoomManager(p2, backend=backend)

            mgr1.create_room("중국팀", "팀장", "9999", seed_from_local=True)
            mgr2.join_room("중국팀", "사원")

            # 잘못된 PIN으로는 CSV 덮어쓰기/복원/삭제 모두 거부
            with self.assertRaises(rm.RoomPinError):
                mgr2.push_change([r1], [r2], action="csv_import", action_label="CSV 불러오기", pin="0000", force_replace=True)
            with self.assertRaises(rm.RoomPinError):
                mgr1.change_pin("0000", "4321")

            # 올바른 PIN으로 CSV 덮어쓰기 후 이력 시점 복원
            csv_res = mgr1.push_change([r1], [r2], action="csv_import", action_label="CSV 불러오기", pin="9999", force_replace=True)
            self.assertEqual(csv_res["routes"], [r2])
            v1_log = [it for it in mgr1.list_logs() if it["rev"] == 1][0]
            restored = mgr1.restore_log(v1_log["logId"], "9999")
            self.assertEqual(restored["routes"], [r1])

            # PIN 변경 -> 구 PIN 거부, 신 PIN 허용 -> 방 영구 삭제
            mgr1.change_pin("9999", "4321")
            with self.assertRaises(rm.RoomPinError):
                mgr1.delete_room("9999")
            deleted = mgr1.delete_room("4321")
            self.assertEqual(mgr1.get_status()["mode"], "local")
            self.assertEqual(deleted["routes"], [r1])
            with self.assertRaises(rm.RoomNotFoundError):
                mgr2.join_room("중국팀", "사원")


class RoomGuiAndCliTest(unittest.TestCase):
    def test_gui_room_manage_and_history_dialogs(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        qt_app = QApplication.instance() or QApplication([])
        backend = rm.MemoryRoomBackend()
        r1 = _make_route()
        r2 = _make_route("ICN-CKG", "ICN", "CKG", "CA", "CA440", "CA439", "3", "2027-04-01")

        with tempfile.TemporaryDirectory() as tmp:
            routes_path = Path(tmp) / "sabre-routes.json"
            config_path = Path(tmp) / "sabre-config.json"
            csv_path = Path(tmp) / "import.csv"
            c.save_routes(routes_path, [r1])
            c.export_routes_csv(csv_path, [r2])

            orig_rp, orig_cp = app_mod.ROUTES_PATH, app_mod.CONFIG_PATH
            app_mod.ROUTES_PATH = routes_path
            app_mod.CONFIG_PATH = config_path
            gui = app_mod.App()
            gui.room_mgr = rm.RoomManager(routes_path, config_path=config_path, backend=backend)
            gui._refresh_room_ui()
            try:
                self.assertIn("공유방", gui.room_btn.text())
                self.assertTrue(gui.room_sync_btn.isHidden())

                dlg = rm_ui.RoomDialog(gui)
                self.assertFalse(hasattr(dlg, "seed_local_chk"))
                dlg.create_room_edit.setText("일본팀")
                dlg.create_member_edit.setText("박지민")
                dlg.create_pin_edit.setText("1357")
                with patch.object(QMessageBox, "information"):
                    dlg.on_create_room()
                self.assertIn("일본팀 · 박지민", gui.room_btn.text())
                self.assertFalse(gui.room_sync_btn.isHidden())
                dlg.close()

                gui.open_manage_window()
                mgr = gui.manage_win
                self.assertIn("일본팀 · 박지민", mgr.room_badge_btn.text())

                # CSV 불러오기 시 방장 PIN 팝업 호출 및 이력 반영 확인
                class FakePinDlg:
                    def __init__(self, *a, **kw):
                        self.result_pin = "1357"
                    def exec(self):
                        return 1  # Accepted

                with patch("sabre_manage.QFileDialog.getOpenFileName", return_value=(str(csv_path), "")), \
                     patch("sabre_manage.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                     patch("sabre_manage.QMessageBox.information"), \
                     patch("sabre_manage.PinPromptDialog", FakePinDlg):
                    mgr.import_csv()
                self.assertEqual(gui.routes, [r2])

                # 변경 이력 창 검색 및 상세 리포트 확인
                hist = rm_ui.RoomHistoryDialog(gui)
                self.assertEqual(hist.table.rowCount(), 2)
                self.assertIn("CSV 불러오기", hist.detail_box.toPlainText())
                hist.search_edit.setText("박지민")
                self.assertEqual(hist.table.rowCount(), 2)
                hist.close()
            finally:
                app_mod.ROUTES_PATH = orig_rp
                app_mod.CONFIG_PATH = orig_cp
                gui.quit_app()
                qt_app.processEvents()

    def test_cli_room_commands_and_undo_sync(self):
        backend = rm.MemoryRoomBackend()
        r1 = _make_route()
        r2 = _make_route("ICN-CKG", "ICN", "CKG", "CA", "CA440", "CA439", "3", "2027-04-01")
        with tempfile.TemporaryDirectory() as tmp:
            rp = Path(tmp) / "sabre-routes.json"
            bp = Path(tmp) / "backups"
            c.save_routes(rp, [r1])
            c.save_routes(rp, [r2], backup_dir=bp)

            def run_cli(*argv):
                buf = io.StringIO()
                with patch.object(cli, "_build_room_manager", lambda p: rm.RoomManager(p, backend=backend)), \
                     redirect_stdout(buf):
                    code = cli.main(["--routes", str(rp), *argv])
                return code, json.loads(buf.getvalue())

            # --pause와 --room-status 동시 지정 차단
            with self.assertRaises(SystemExit):
                cli.main(["--pause", "--room-status"])

            code, st0 = run_cli("--room-status")
            self.assertEqual((code, st0["mode"]), (0, "local"))

            code, cr = run_cli("--room-create", "유럽팀", "--room-member", "최수진", "--room-pin", "2580")
            self.assertEqual(code, 0)
            self.assertTrue(cr["ok"])
            self.assertEqual(cr["roomName"], "유럽팀")

            # --undo-routes 시 방 서버에도 함께 반영
            code, un = run_cli("--undo-routes")
            self.assertEqual(code, 0)
            self.assertEqual(un["roomRev"], 2)
            self.assertEqual(c.load_routes(rp), [r1])

            code, lg = run_cli("--room-logs", "--room-actor", "최수진")
            self.assertEqual(code, 0)
            self.assertGreaterEqual(lg["count"], 2)
            v1_id = [x["logId"] for x in lg["logs"] if x["rev"] == 1][0]

            code, rs = run_cli("--room-restore", v1_id, "--room-pin", "2580")
            self.assertEqual((code, rs["rev"]), (0, 3))
            self.assertEqual(c.load_routes(rp), [r2])

            code, lv = run_cli("--room-leave")
            self.assertEqual((code, lv["wasRoom"]), (0, True))

            code, jn = run_cli("--room-join", "유럽팀", "--room-member", "김민수")
            self.assertEqual((code, jn["room"]["roomName"]), (0, "유럽팀"))


if __name__ == "__main__":
    unittest.main()
