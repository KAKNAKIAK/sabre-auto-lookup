"""세이버자동조회 팀 노선 공유방 관리 · PIN 확인 · 변경 이력(Audit Log) UI."""
from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QFormLayout, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QSplitter, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

import sabre_room as rm
from sabre_ui import bind_alt_enter

if TYPE_CHECKING:
    from sabre_app import App


class PinPromptDialog(QDialog):
    """방장 전용 작업 실행 전 4~6자리 숫자 PIN 확인 팝업."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        title: str = "방장 PIN 확인",
        message: str = "방장 PIN(숫자 4~6자리)을 입력하세요.",
        submit_label: str = "확인",
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setFixedWidth(360)
        self.result_pin: str | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        msg_lbl = QLabel(message)
        msg_lbl.setWordWrap(True)
        msg_lbl.setObjectName("FieldLabel")
        lay.addWidget(msg_lbl)

        self.pin_edit = QLineEdit()
        self.pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pin_edit.setPlaceholderText("숫자 4~6자리")
        self.pin_edit.setMaxLength(6)
        lay.addWidget(self.pin_edit)

        row = QHBoxLayout()
        row.addStretch()
        self.ok_btn = QPushButton(submit_label)
        self.ok_btn.setObjectName("PrimaryBtn")
        self.ok_btn.setDefault(True)
        self.cancel_btn = QPushButton("취소")
        self.ok_btn.clicked.connect(self.submit)
        self.cancel_btn.clicked.connect(self.reject)
        row.addWidget(self.ok_btn)
        row.addWidget(self.cancel_btn)
        lay.addLayout(row)

        self.pin_edit.setFocus()

    def submit(self) -> None:
        try:
            pin = rm.validate_pin(self.pin_edit.text())
        except rm.RoomPinError as exc:
            QMessageBox.warning(self, "PIN 확인", str(exc))
            self.pin_edit.setFocus()
            self.pin_edit.selectAll()
            return
        self.result_pin = pin
        self.accept()


class ChangePinDialog(QDialog):
    """방장 PIN 변경 팝업."""

    def __init__(self, parent: QWidget | None):
        super().__init__(parent)
        self.setWindowTitle("방장 PIN 변경")
        self.setModal(True)
        self.setFixedWidth(360)
        self.result_pins: tuple[str, str] | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)
        self.old_edit = QLineEdit()
        self.old_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.old_edit.setMaxLength(6)
        self.new_edit = QLineEdit()
        self.new_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_edit.setMaxLength(6)
        self.new_edit.setPlaceholderText("숫자 4~6자리")
        self.confirm_edit = QLineEdit()
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_edit.setMaxLength(6)
        form.addRow("현재 PIN", self.old_edit)
        form.addRow("새 PIN", self.new_edit)
        form.addRow("새 PIN 확인", self.confirm_edit)
        lay.addLayout(form)

        row = QHBoxLayout()
        row.addStretch()
        ok_btn = QPushButton("변경")
        ok_btn.setObjectName("PrimaryBtn")
        ok_btn.setDefault(True)
        cancel_btn = QPushButton("취소")
        ok_btn.clicked.connect(self.submit)
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        lay.addLayout(row)
        self.old_edit.setFocus()

    def submit(self) -> None:
        try:
            old_pin = rm.validate_pin(self.old_edit.text())
            new_pin = rm.validate_pin(self.new_edit.text())
        except rm.RoomPinError as exc:
            QMessageBox.warning(self, "PIN 확인", str(exc))
            return
        if new_pin != self.confirm_edit.text().strip():
            QMessageBox.warning(self, "PIN 확인", "새 PIN과 확인 입력이 다릅니다.")
            self.confirm_edit.setFocus()
            return
        if old_pin == new_pin:
            QMessageBox.warning(self, "PIN 확인", "새 PIN이 현재 PIN과 같습니다.")
            return
        self.result_pins = (old_pin, new_pin)
        self.accept()


class RoomDialog(QDialog):
    """부서 공유방 입장 · 생성 · 전환 팝업."""

    def __init__(self, app: "App"):
        super().__init__(app)
        self.app = app
        self.setWindowTitle("팀 노선 공유방")
        self.setModal(True)
        self.resize(500, 440)
        bind_alt_enter(self)
        close_sc = QShortcut(QKeySequence("Ctrl+Q"), self)
        close_sc.setContext(Qt.ShortcutContext.WindowShortcut)
        close_sc.activated.connect(self.close)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        # 1) 현재 상태 요약 카드
        self.status_card = QFrame()
        self.status_card.setObjectName("SurfaceCard")
        sc_lay = QVBoxLayout(self.status_card)
        sc_lay.setContentsMargins(14, 12, 14, 12)
        sc_lay.setSpacing(8)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        self.mode_title_lbl = QLabel("현재: 내 PC 전용")
        self.mode_title_lbl.setObjectName("SectionTitle")
        self.mode_pill_lbl = QLabel("노선 0개")
        self.mode_pill_lbl.setObjectName("SummaryPill")
        hdr_row.addWidget(self.mode_title_lbl)
        hdr_row.addWidget(self.mode_pill_lbl)
        hdr_row.addStretch()
        sc_lay.addLayout(hdr_row)

        self.active_controls_box = QWidget()
        ac_lay = QHBoxLayout(self.active_controls_box)
        ac_lay.setContentsMargins(0, 2, 0, 0)
        ac_lay.setSpacing(6)

        name_lbl = QLabel("내 이름")
        name_lbl.setObjectName("FieldLabel")
        self.active_member_edit = QLineEdit()
        self.active_member_edit.setFixedWidth(105)
        self.rename_member_btn = QPushButton("변경")
        self.rename_member_btn.setObjectName("SmallBtn")
        self.rename_member_btn.clicked.connect(self.on_rename_member)
        self.sync_btn = QPushButton("🔄 동기화")
        self.sync_btn.setObjectName("SmallBtn")
        self.sync_btn.clicked.connect(self.on_sync_now)
        self.history_btn = QPushButton("📋 이력")
        self.history_btn.setObjectName("SmallBtn")
        self.history_btn.clicked.connect(self.on_open_history)

        self.admin_menu_btn = QPushButton("방장 관리")
        self.admin_menu_btn.setObjectName("SmallBtn")
        self.admin_menu = QMenu(self)
        self.change_pin_action = self.admin_menu.addAction("방장 PIN 변경", self.on_change_pin)
        self.admin_menu.addSeparator()
        self.delete_room_action = self.admin_menu.addAction("방 영구 삭제", self.on_delete_room)
        self.admin_menu_btn.setMenu(self.admin_menu)

        self.leave_btn = QPushButton("나가기")
        self.leave_btn.setObjectName("SmallBtn")
        self.leave_btn.clicked.connect(self.on_leave_room)

        ac_lay.addWidget(name_lbl)
        ac_lay.addWidget(self.active_member_edit)
        ac_lay.addWidget(self.rename_member_btn)
        ac_lay.addStretch()
        ac_lay.addWidget(self.sync_btn)
        ac_lay.addWidget(self.history_btn)
        ac_lay.addWidget(self.admin_menu_btn)
        ac_lay.addWidget(self.leave_btn)
        sc_lay.addWidget(self.active_controls_box)
        lay.addWidget(self.status_card)

        # 2) 방 들어가기 / 새 방 만들기 / 내 방 목록
        self.tabs = QTabWidget()

        # Tab 1: 방 들어가기
        join_tab = QWidget()
        jt_lay = QVBoxLayout(join_tab)
        jt_lay.setContentsMargins(16, 16, 16, 14)
        jt_lay.setSpacing(12)
        j_form = QFormLayout()
        j_form.setSpacing(10)
        self.join_room_edit = QLineEdit()
        self.join_room_edit.setPlaceholderText("예: 베트남팀")
        self.join_member_edit = QLineEdit()
        self.join_member_edit.setPlaceholderText("예: 김민수")
        j_form.addRow("부서/방 이름", self.join_room_edit)
        j_form.addRow("내 이름", self.join_member_edit)
        jt_lay.addLayout(j_form)
        j_btn_row = QHBoxLayout()
        j_btn_row.addStretch()
        self.join_submit_btn = QPushButton("입장하기")
        self.join_submit_btn.setObjectName("PrimaryBtn")
        self.join_submit_btn.clicked.connect(self.on_join_room)
        j_btn_row.addWidget(self.join_submit_btn)
        jt_lay.addLayout(j_btn_row)
        jt_lay.addStretch()
        self.tabs.addTab(join_tab, "방 들어가기")

        # Tab 2: 새 방 만들기
        create_tab = QWidget()
        ct_lay = QVBoxLayout(create_tab)
        ct_lay.setContentsMargins(16, 16, 16, 14)
        ct_lay.setSpacing(12)
        c_form = QFormLayout()
        c_form.setSpacing(10)
        self.create_room_edit = QLineEdit()
        self.create_room_edit.setPlaceholderText("예: 베트남팀")
        self.create_member_edit = QLineEdit()
        self.create_member_edit.setPlaceholderText("예: 홍길동")
        self.create_pin_edit = QLineEdit()
        self.create_pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.create_pin_edit.setMaxLength(6)
        self.create_pin_edit.setPlaceholderText("숫자 4~6자리")
        c_form.addRow("부서 이름", self.create_room_edit)
        c_form.addRow("내 이름", self.create_member_edit)
        c_form.addRow("방장 PIN", self.create_pin_edit)
        ct_lay.addLayout(c_form)
        c_btn_row = QHBoxLayout()
        c_btn_row.addStretch()
        self.create_submit_btn = QPushButton("방 만들기")
        self.create_submit_btn.setObjectName("PrimaryBtn")
        self.create_submit_btn.clicked.connect(self.on_create_room)
        c_btn_row.addWidget(self.create_submit_btn)
        ct_lay.addLayout(c_btn_row)
        ct_lay.addStretch()
        self.tabs.addTab(create_tab, "새 방 만들기")

        # Tab 3: 내 방 목록 (저장된 방이 있을 때만 표시)
        self.saved_tab = QWidget()
        st_lay = QVBoxLayout(self.saved_tab)
        st_lay.setContentsMargins(12, 12, 12, 12)
        st_lay.setSpacing(8)
        self.saved_table = QTableWidget(0, 3)
        self.saved_table.setHorizontalHeaderLabels(["부서 이름", "내 이름", "노선 수"])
        self.saved_table.verticalHeader().setVisible(False)
        self.saved_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.saved_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.saved_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.saved_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.saved_table.cellDoubleClicked.connect(lambda *_a: self.on_switch_saved())
        st_lay.addWidget(self.saved_table, 1)
        s_bar = QHBoxLayout()
        self.remove_saved_btn = QPushButton("목록 삭제")
        self.remove_saved_btn.clicked.connect(self.on_remove_saved)
        self.switch_saved_btn = QPushButton("전환하기")
        self.switch_saved_btn.setObjectName("PrimaryBtn")
        self.switch_saved_btn.clicked.connect(self.on_switch_saved)
        s_bar.addWidget(self.remove_saved_btn)
        s_bar.addStretch()
        s_bar.addWidget(self.switch_saved_btn)
        st_lay.addLayout(s_bar)
        self.saved_tab_index = self.tabs.addTab(self.saved_tab, "내 방 목록")

        lay.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        bottom.addStretch()
        close_btn = QPushButton("닫기")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        lay.addLayout(bottom)

        self._saved_items: list[dict] = []
        self.refresh_state()

    def _run_busy(self, fn):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            return fn()
        finally:
            QApplication.restoreOverrideCursor()

    def refresh_state(self) -> None:
        st = self.app.room_mgr.get_status()
        active = st.get("activeRoom")
        self._saved_items = list(st.get("savedRooms") or [])

        if st.get("mode") == "room" and active:
            self.mode_title_lbl.setText(f"🏠 {active['roomName']}")
            self.mode_pill_lbl.setText(f"노선 {active.get('routeCount', len(self.app.routes))}개")
            self.active_member_edit.setText(str(active.get("memberName") or ""))
            self.active_controls_box.setVisible(True)
        else:
            self.mode_title_lbl.setText("현재: 내 PC 전용")
            self.mode_pill_lbl.setText(f"노선 {len(self.app.routes)}개")
            self.active_controls_box.setVisible(False)

        self.saved_table.setRowCount(len(self._saved_items))
        active_id = st.get("activeRoomId") or ""
        for r_idx, item in enumerate(self._saved_items):
            prefix = "● " if item.get("roomId") == active_id and st.get("mode") == "room" else ""
            vals = (
                f"{prefix}{item.get('roomName', '')}",
                str(item.get("memberName") or ""),
                f"{item.get('routeCount', 0)}개",
            )
            for col, v in enumerate(vals):
                ti = QTableWidgetItem(v)
                if col in (1, 2):
                    ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.saved_table.setItem(r_idx, col, ti)

        has_saved = bool(self._saved_items)
        self.tabs.setTabVisible(self.saved_tab_index, has_saved)
        if has_saved:
            self.tabs.setTabText(self.saved_tab_index, f"내 방 목록 ({len(self._saved_items)})")

    def on_create_room(self) -> None:
        try:
            res = self._run_busy(
                lambda: self.app.room_mgr.create_room(
                    self.create_room_edit.text(),
                    self.create_member_edit.text(),
                    self.create_pin_edit.text(),
                    seed_from_local=True,
                )
            )
        except Exception as exc:
            QMessageBox.warning(self, "방 만들기 실패", str(exc))
            return

        self.app.apply_room_routes_change(res["routes"], log_msg=f"공유방 생성: {res['room']['roomName']}")
        self.create_pin_edit.clear()
        self.refresh_state()
        QMessageBox.information(
            self,
            "완료",
            f"'{res['room']['roomName']}' 방 생성 완료\n\n팀원은 [방 들어가기]에서 방 이름('{res['room']['roomName']}')으로 바로 입장할 수 있습니다.",
        )

    def on_join_room(self) -> None:
        try:
            res = self._run_busy(
                lambda: self.app.room_mgr.join_room(
                    self.join_room_edit.text(),
                    self.join_member_edit.text(),
                )
            )
        except Exception as exc:
            QMessageBox.warning(self, "입장 실패", str(exc))
            return

        self.app.apply_room_routes_change(
            res["routes"],
            log_msg=f"공유방 입장: {res['room']['roomName']} (노선 {len(res['routes'])}개)",
        )
        self.refresh_state()
        QMessageBox.information(
            self,
            "입장 완료",
            f"'{res['room']['roomName']}' 연결 완료 (노선 {len(res['routes'])}개)",
        )

    def on_switch_saved(self) -> None:
        row = self.saved_table.currentRow()
        if not (0 <= row < len(self._saved_items)):
            QMessageBox.information(self, "선택 확인", "전환할 방을 선택하세요.")
            return
        target = self._saved_items[row]
        try:
            res = self._run_busy(lambda: self.app.room_mgr.switch_room(target["roomId"]))
        except rm.RoomNotFoundError:
            QMessageBox.warning(self, "방 없음", "삭제되었거나 찾을 수 없는 방입니다.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "전환 실패", str(exc))
            return

        self.app.apply_room_routes_change(
            res["routes"],
            log_msg=f"공유방 전환: {res['room']['roomName']} (노선 {len(res['routes'])}개)",
        )
        self.refresh_state()

    def on_remove_saved(self) -> None:
        row = self.saved_table.currentRow()
        if not (0 <= row < len(self._saved_items)):
            QMessageBox.information(self, "선택 확인", "삭제할 방을 선택하세요.")
            return
        target = self._saved_items[row]
        try:
            self.app.room_mgr.remove_saved_room(target["roomId"])
        except Exception as exc:
            QMessageBox.warning(self, "제거 불가", str(exc))
            return
        self.refresh_state()

    def on_rename_member(self) -> None:
        try:
            res = self._run_busy(lambda: self.app.room_mgr.update_member_name(self.active_member_edit.text()))
        except Exception as exc:
            QMessageBox.warning(self, "변경 실패", str(exc))
            return
        self.app._refresh_room_ui()
        self.refresh_state()
        self.app.log(f"공유방 내 이름 변경: {res['room']['memberName']}")

    def on_sync_now(self) -> None:
        self.app.sync_room_now(parent=self, show_up_to_date=True)
        self.refresh_state()

    def on_open_history(self) -> None:
        self.app.open_room_history_dialog(parent=self)
        self.refresh_state()

    def on_leave_room(self) -> None:
        ans = QMessageBox.question(self, "방 나가기", "공유방에서 나가고 내 PC 전용 모드로 전환할까요?")
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = self.app.room_mgr.leave_room()
        self.app.apply_room_routes_change(res["routes"], log_msg="내 PC 전용 모드로 전환했습니다.")
        self.refresh_state()

    def on_change_pin(self) -> None:
        dlg = ChangePinDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_pins:
            return
        old_pin, new_pin = dlg.result_pins
        try:
            res = self._run_busy(lambda: self.app.room_mgr.change_pin(old_pin, new_pin))
        except Exception as exc:
            QMessageBox.warning(self, "PIN 변경 실패", str(exc))
            return
        self.app.log(f"방장 PIN 변경 완료 (v{res['rev']})")
        QMessageBox.information(self, "완료", "방장 PIN이 변경되었습니다.")

    def on_delete_room(self) -> None:
        dlg = PinPromptDialog(
            self,
            title="방 영구 삭제",
            message="공유방과 변경 이력이 영구 삭제됩니다.\n방장 PIN을 입력하세요.",
            submit_label="삭제",
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_pin:
            return
        ans = QMessageBox.question(
            self,
            "최종 확인",
            "정말 공유방을 삭제할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            res = self._run_busy(lambda: self.app.room_mgr.delete_room(dlg.result_pin))
        except Exception as exc:
            QMessageBox.warning(self, "삭제 실패", str(exc))
            return
        self.app.apply_room_routes_change(res["routes"], log_msg="공유방 삭제 완료 (내 PC 전용 복귀)")
        self.refresh_state()
        QMessageBox.information(self, "완료", "공유방이 삭제되었습니다.")


class RoomHistoryDialog(QDialog):
    """공유방 노선 변경 이력(누가 · 언제 · 무엇을) 조회 및 시점 복원 창."""

    def __init__(self, app: "App", parent: QWidget | None = None):
        super().__init__(parent or app)
        self.app = app
        self.setWindowTitle("방 노선 변경 이력")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.resize(940, 620)
        bind_alt_enter(self)
        close_sc = QShortcut(QKeySequence("Ctrl+Q"), self)
        close_sc.setContext(Qt.ShortcutContext.WindowShortcut)
        close_sc.activated.connect(self.close)

        self._all_items: list[dict] = []
        self._filtered_items: list[dict] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.room_pill = QLabel()
        self.room_pill.setObjectName("SummaryPill")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("작성자 · 노선그룹 · 편명 · 작업 검색")
        self.search_edit.textChanged.connect(self.apply_filter)
        self.refresh_btn = QPushButton("새로고침")
        self.refresh_btn.setObjectName("SmallBtn")
        self.refresh_btn.clicked.connect(self.load_logs)
        self.count_lbl = QLabel("0건")
        self.count_lbl.setObjectName("MutedLabel")
        top.addWidget(self.room_pill)
        top.addWidget(self.search_edit, 1)
        top.addWidget(self.refresh_btn)
        top.addWidget(self.count_lbl)
        lay.addLayout(top)

        splitter = QSplitter(Qt.Orientation.Vertical)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["일시", "버전", "작성자", "작업", "변경 요약", "노선 수"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for col, w in ((0, 150), (1, 64), (2, 140), (3, 120), (5, 72)):
            self.table.setColumnWidth(col, w)
        self.table.itemSelectionChanged.connect(self.on_select_row)
        splitter.addWidget(self.table)

        detail_wrap = QWidget()
        dw_lay = QVBoxLayout(detail_wrap)
        dw_lay.setContentsMargins(0, 4, 0, 0)
        dw_lay.setSpacing(4)
        d_lbl = QLabel("상세 변경 내역")
        d_lbl.setObjectName("FieldLabel")
        self.detail_box = QPlainTextEdit()
        self.detail_box.setReadOnly(True)
        dw_lay.addWidget(d_lbl)
        dw_lay.addWidget(self.detail_box, 1)
        splitter.addWidget(detail_wrap)
        splitter.setSizes([340, 220])
        lay.addWidget(splitter, 1)

        bar = QHBoxLayout()
        self.copy_btn = QPushButton("상세 복사")
        self.copy_btn.clicked.connect(self.copy_detail)
        self.restore_btn = QPushButton("선택 시점으로 복원 (PIN)")
        self.restore_btn.setObjectName("PrimaryBtn")
        self.restore_btn.setEnabled(False)
        self.restore_btn.clicked.connect(self.restore_selected)
        close_btn = QPushButton("닫기")
        close_btn.clicked.connect(self.close)
        bar.addWidget(self.copy_btn)
        bar.addStretch()
        bar.addWidget(self.restore_btn)
        bar.addWidget(close_btn)
        lay.addLayout(bar)

        self.load_logs()

    def load_logs(self) -> None:
        st = self.app.room_mgr.get_status()
        active = st.get("activeRoom") or {}
        self.room_pill.setText(active.get("roomName") or "공유방")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._all_items = self.app.room_mgr.list_logs(limit=150)
        except Exception as exc:
            QMessageBox.warning(self, "이력 조회 실패", str(exc))
            self._all_items = []
        finally:
            QApplication.restoreOverrideCursor()
        self.apply_filter()

    def apply_filter(self) -> None:
        tokens = self.search_edit.text().strip().lower().split()
        if not tokens:
            self._filtered_items = list(self._all_items)
        else:
            out = []
            for it in self._all_items:
                hay = " ".join(
                    str(it.get(k) or "")
                    for k in ("actorName", "actorTag", "actionLabel", "summary", "detailText", "displayTime")
                ).lower()
                if all(tok in hay for tok in tokens):
                    out.append(it)
            self._filtered_items = out

        self.table.setRowCount(len(self._filtered_items))
        for r_idx, item in enumerate(self._filtered_items):
            actor = f"{item.get('actorName', '')} {item.get('actorTag', '')}".strip()
            vals = (
                str(item.get("displayTime") or ""),
                f"v{item.get('rev', '')}",
                actor,
                str(item.get("actionLabel") or ""),
                str(item.get("summary") or ""),
                f"{item.get('routeCount', 0)}개",
            )
            for col, val in enumerate(vals):
                ti = QTableWidgetItem(val)
                if col in (0, 1, 2, 3, 5):
                    ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(r_idx, col, ti)
        self.count_lbl.setText(f"{len(self._filtered_items)} / {len(self._all_items)}건")
        if self._filtered_items:
            self.table.selectRow(0)
        else:
            self.detail_box.clear()
            self.restore_btn.setEnabled(False)

    def _selected_item(self) -> dict | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._filtered_items):
            return self._filtered_items[row]
        return None

    def on_select_row(self) -> None:
        item = self._selected_item()
        if item is None:
            self.detail_box.clear()
            self.restore_btn.setEnabled(False)
            return
        self.detail_box.setPlainText(str(item.get("detailText") or item.get("summary") or ""))
        self.restore_btn.setEnabled(bool(item.get("snapshotJson")))

    def copy_detail(self) -> None:
        text = self.detail_box.toPlainText()
        if text:
            QApplication.clipboard().setText(text)

    def restore_selected(self) -> None:
        item = self._selected_item()
        if not item or not item.get("snapshotJson"):
            return
        ans = QMessageBox.question(
            self,
            "이력 복원",
            f"v{item.get('rev')} ({item.get('displayTime')} · {item.get('actorName')}) 시점으로 복원할까요?",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        dlg = PinPromptDialog(
            self,
            title="방장 PIN 확인",
            message="이력 복원은 방 전체 노선을 교체합니다.\n방장 PIN을 입력하세요.",
            submit_label="복원",
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_pin:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            res = self.app.room_mgr.restore_log(item["logId"], dlg.result_pin)
        except Exception as exc:
            QMessageBox.warning(self, "복원 실패", str(exc))
            return
        finally:
            QApplication.restoreOverrideCursor()
        self.app.apply_room_routes_change(
            res["routes"],
            log_msg=f"이력 복원 완료 (v{res['rev']}): {item.get('displayTime')}",
        )
        self.load_logs()
        QMessageBox.information(self, "완료", f"v{item.get('rev')} 시점으로 복원했습니다.")
