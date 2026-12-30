"""오픈조 GUI 회귀 검증. 운영 설정/네트워크/작업 스케줄러에 접근하지 않는다."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["SABRE_NO_UPDATE_CHECK"] = "1"
os.environ["SABRE_NO_ROOM_SYNC"] = "1"

import tempfile
import unittest
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel, QTableWidgetSelectionRange
import sabre_app as app_mod
import sabre_core as c
import sabre_schedule as sched
import sabre_ui as ui
from sabre_schedule_ui import ScheduleTargetsDialog, ScheduleWindow


def seed_routes():
    base = dict(routeGroup="ICN-MFM", origin="ICN", destination="MFM", airline="KE",
                depFlight="KE2015", retFlight="KE2002", days="3", pax="2",
                bookingClass="Y", endDate="2027-10-31")
    return [c.normalize_route(base), c.normalize_route({**base, "returnOrigin": "HKG"})]


class OpenGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))))
        self.routes_path = self.tmp / "sabre-routes.json"
        c.save_routes(self.routes_path, seed_routes())
        for target, value in [("ROUTES_PATH", self.routes_path), ("CONFIG_PATH", self.tmp / "sabre-config.json")]:
            self.stack.enter_context(patch.object(app_mod, target, value))
        self.stack.enter_context(patch.object(app_mod.App, "_setup_tray"))
        self.stack.enter_context(patch.object(app_mod.App, "_sync_schedules_with_routes", return_value=None))
        self.stack.enter_context(patch.object(app_mod, "get_ui_theme", return_value="light"))
        self.stack.enter_context(patch("socket.create_connection", side_effect=AssertionError("오프라인 검증")))
        self.stack.enter_context(patch.object(sched.TaskSchedulerBackend, "query_tasks", return_value={}))
        self.stack.enter_context(patch.object(sched, "check_registration_drift", return_value={"needsReregister": False}))
        self.gui = app_mod.App()
        self.addCleanup(self.cleanup_gui)

    def cleanup_gui(self):
        self.gui._force_quit = True
        for widget in QApplication.topLevelWidgets():
            widget.close()
        self.gui.deleteLater()
        self.qt.processEvents()

    def manage(self):
        self.gui.open_manage_window()
        # 실제 창은 그룹 내림차순으로 정렬한다. 테스트 행 번호는 왕복/오픈조 순으로 고정한다.
        self.gui.routes.sort(key=lambda r: bool(r.get("returnOrigin")))
        c.save_routes(self.routes_path, self.gui.routes)
        self.gui.manage_win.refresh_table()
        return self.gui.manage_win

    def test_optional_column_and_search(self):
        self.assertEqual(ui.MANAGE_COLS[-3:], ("fareOnly", "enabled", "returnOrigin"))
        self.assertEqual(len(ui.MANAGE_COLS), len(ui.COL_WIDTHS))
        self.assertEqual(ui.show(self.gui.routes[0], "returnOrigin"), "")
        self.assertFalse(ui.matches_route_query(self.gui.routes[0], "HKG"))
        self.assertTrue(ui.matches_route_query(self.gui.routes[1], "HKG KE2015"))
        mgr = self.manage()
        col = ui.MANAGE_COLS.index("returnOrigin")
        self.assertEqual(mgr.table.item(0, col).text(), "")
        self.assertEqual(mgr.table.item(1, col).text(), "HKG")
        self.assertEqual(mgr.table.item(1, 0).text(), "ICN-MFM@HKG")
        self.assertEqual(mgr.table.rowSpan(0, 0), 1)

    def test_edit_raw_group_change_and_clear_airport(self):
        mgr = self.manage()
        col = ui.MANAGE_COLS.index("returnOrigin")
        for airport in ["TPE", ""]:
            mgr.start_row_edit(1, focus_col=col)
            widgets = mgr.edit_state["widgets"]
            self.assertEqual(widgets["routeGroup"].text(), "ICN-MFM")
            widgets["returnOrigin"].setText(airport)
            self.assertTrue(mgr.commit_row_edit())
            self.assertEqual(self.gui.routes[1]["routeGroup"], "ICN-MFM")
            self.assertEqual(ui.show(self.gui.routes[1], "returnOrigin"), airport)
            self.assertEqual(c.route_group(self.gui.routes[1]), "ICN-MFM" + (f"@{airport}" if airport else ""))
        self.assertNotIn("returnOrigin", c.load_routes(self.routes_path)[1])

    def test_clipboard_roundtrip_and_legacy_columns(self):
        mgr = self.manage()
        mgr.table.clearSelection()
        mgr.table.setRangeSelected(QTableWidgetSelectionRange(1, 0, 1, len(ui.MANAGE_COLS) - 1), True)
        copied = mgr.copy_selected_cells()
        self.assertEqual(copied.split("\t")[0], "ICN-MFM")
        self.assertEqual(copied.split("\t")[-1], "HKG")
        self.assertTrue(mgr.paste_to_selected_cells(copied, force_append=True))
        self.assertEqual(c.route_group(self.gui.routes[-1]), "ICN-MFM@HKG")
        self.assertTrue(mgr.paste_to_selected_cells("\t".join(copied.split("\t")[:-1]), force_append=True))
        self.assertNotIn("returnOrigin", self.gui.routes[-1])
        mgr.table.setCurrentCell(1, ui.MANAGE_COLS.index("returnOrigin"))
        self.assertTrue(mgr.paste_to_selected_cells("TPE", start_row=1, start_col=ui.MANAGE_COLS.index("returnOrigin")))
        self.assertEqual(self.gui.routes[1]["routeGroup"], "ICN-MFM")
        self.assertEqual(c.return_origin(self.gui.routes[1]), "TPE")

    def test_add_open_jaw_row(self):
        mgr = self.manage()
        mgr.add_route_row()
        values = dict(routeGroup="ICN-MFM", origin="ICN", destination="MFM", airline="NX",
                      depFlight="NX821", retFlight="NX820", days="4", endDate="2027-10-31", returnOrigin="HKG")
        for key, value in values.items():
            mgr.edit_state["widgets"][key].setText(value)
        self.assertTrue(mgr.commit_row_edit())
        added = c.load_routes(self.routes_path)[-1]
        self.assertEqual(added["routeGroup"], "ICN-MFM")
        self.assertEqual(c.route_group(added), "ICN-MFM@HKG")
        self.assertEqual(added["days"], [4])

    def test_invalid_airport_is_atomic(self):
        mgr = self.manage()
        before = c.load_routes(self.routes_path)
        with patch("sabre_manage.QMessageBox.critical") as error:
            self.assertFalse(mgr.paste_to_selected_cells("HK", start_row=1, start_col=ui.MANAGE_COLS.index("returnOrigin")))
            error.assert_called_once()
        self.assertEqual(self.gui.routes, before)
        self.assertEqual(c.load_routes(self.routes_path), before)

    def test_cards_schedule_and_reserve_keep_open_jaw_separate(self):
        self.assertEqual(set(self.gui.group_cards), {"ICN-MFM", "ICN-MFM@HKG"})
        self.gui.single_date_chk.setChecked(True)
        self.gui.main_search_edit.setText("HKG")
        visible = [(g, cb) for g, cb, _, _ in self.gui.job_entries if not cb.isHidden()]
        self.assertEqual([g for g, _ in visible], ["ICN-MFM@HKG"])
        self.assertIn("HKG–ICN", visible[0][1].toolTip())
        self.gui.set_group_jobs("ICN-MFM@HKG", True)
        self.assertEqual(c.return_origin(self.gui.selected_jobs()[0][0]), "HKG")
        detail = ScheduleWindow._build_sub_routes_widget([self.gui.routes[1]])
        self.assertTrue(any("귀국 HKG–ICN" in lbl.text() for lbl in detail.findChildren(QLabel)))
        targets = ScheduleTargetsDialog(self.gui, self.gui.routes, sched.load_schedules(self.tmp / "absent.json"))
        self.assertEqual(set(targets.items), {"ICN-MFM", "ICN-MFM@HKG"})
        self.assertIn("귀국 HKG–ICN", targets.items["ICN-MFM@HKG"].toolTip())
        plans = [self.make_plan(r) for r in self.gui.routes]
        dlg = ui.ReserveLowestDialog(self.gui, plans)
        self.assertIn("귀국 HKG–ICN", dlg.group_combo.itemText(1))
        dlg.group_combo.setCurrentIndex(1)
        dlg._accept_without_names()
        self.assertEqual(dlg.plan["returnOrigin"], "HKG")

    @staticmethod
    def make_plan(route):
        return {**route, "routeGroup": c.route_group(route), "flightPair": c.flight_pair_label(route),
                "depDate": date(2027, 1, 12), "retDate": date(2027, 1, 15),
                "depClass": "Y", "retClass": "Y", "fare": 320000}

    def capture_manual_images(self):
        """명시적으로 호출할 때만 실제 오프라인 위젯을 기존 안내 이미지에 저장한다."""
        from PySide6.QtGui import QFont, QFontDatabase
        # Windows offscreen 플러그인은 시스템 글꼴 목록을 자동으로 읽지 않는다.
        font_path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "malgun.ttf"
        if font_path.exists():
            self.assertGreaterEqual(QFontDatabase.addApplicationFont(str(font_path)), 0)
            self.qt.setFont(QFont("Malgun Gothic", 9))
        ui.apply_theme(self.qt, "light")
        out = Path(__file__).parent / "docs" / "manual_images"
        def capture(widget, name):
            widget.show()
            self.qt.processEvents()
            self.assertTrue(widget.grab().save(str(out / name)))
            print(name, widget.width(), widget.height())
        capture(self.gui, "01_main_period.png")
        mgr = self.manage()
        mgr.resize(1660, 720)
        capture(mgr, "07_manage_routes.png")
        mgr.hide()
        self.gui.single_date_chk.setChecked(True)
        capture(self.gui, "05_single_date_mode.png")
        dlg = ui.ReserveLowestDialog(self.gui, self.make_plan(self.gui.routes[1]))
        dlg.resize(810, 290)
        capture(dlg, "06b_single_date_reserve.png")
        dlg.hide()
        win = ScheduleWindow(self.gui, schedules_path=self.tmp / "sabre-schedules.json",
                             routes_path=self.routes_path, config_path=self.tmp / "sabre-config.json", logs_dir=self.tmp / "logs")
        win.expanded_groups.update(c.group_routes(self.gui.routes))
        win._render_group_list()
        capture(win, "10_schedule_window.png")
        targets = ScheduleTargetsDialog(win, self.gui.routes, win.draft)
        capture(targets, "10b_schedule_targets.png")


if __name__ == "__main__":
    unittest.main()
