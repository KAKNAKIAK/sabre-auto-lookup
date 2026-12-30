"""세이버자동조회 주간 예약 실행 설정 및 결과 조회 UI (PySide6 Qt6)."""
from __future__ import annotations

import os
import re
import threading
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import sabre_core as c
import sabre_schedule as sched
from sabre_ui import (
    CONFIG_PATH, ROUTES_PATH, bind_alt_enter, format_date_edit,
    has_saved_login, matches_route_query, read_config, route_path_label,
)


def _normalize_time_text(raw: str) -> str:
    """자유 입력 시각(0830, 830, 8:30, 08:30, 9 등)을 HH:MM으로 정규화한다."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.fullmatch(r"(\d{1,2})\s*[:：]\s*(\d{1,2})", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f"{h:02d}:{mi:02d}"
        return s
    if s.isdigit():
        if len(s) in (1, 2):
            h, mi = int(s), 0
        elif len(s) == 3:
            h, mi = int(s[0]), int(s[1:])
        elif len(s) == 4:
            h, mi = int(s[:2]), int(s[2:])
        else:
            return s
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f"{h:02d}:{mi:02d}"
    return s


class ScheduleResultDialog(QDialog):
    """요일별 예약 실행 결과 및 상세 로그 조회 팝업."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        logs_dir: Path = sched.LOGS_DIR,
        initial_day: str | None = None,
    ):
        super().__init__(parent)
        self.logs_dir = logs_dir
        self.setWindowTitle("예약 실행 결과 · 로그")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.resize(880, 560)
        bind_alt_enter(self)
        self._items: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.addWidget(QLabel("요일 필터"))
        self.day_combo = QComboBox()
        self.day_combo.addItem("전체 요일", "")
        for w in sched.WEEKDAYS:
            self.day_combo.addItem(w["full_ko"], w["id"])
        if initial_day:
            idx = self.day_combo.findData(initial_day)
            if idx >= 0:
                self.day_combo.setCurrentIndex(idx)
        self.day_combo.currentIndexChanged.connect(self.reload)
        refresh_btn = QPushButton("새로고침")
        refresh_btn.setObjectName("SmallBtn")
        refresh_btn.clicked.connect(self.reload)
        top.addWidget(self.day_combo)
        top.addStretch()
        top.addWidget(refresh_btn)
        root.addLayout(top)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["실행 시각", "요일", "실행 방식", "상태", "완료 / 실패", "소요(초)"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._on_select_row)
        root.addWidget(self.table, 2)

        self.detail_lbl = QLabel("실행 이력을 선택하면 상세 정보와 로그가 표시됩니다.")
        self.detail_lbl.setObjectName("MutedLabel")
        self.detail_lbl.setWordWrap(True)
        root.addWidget(self.detail_lbl)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        root.addWidget(self.log_box, 2)

        bar = QHBoxLayout()
        bar.addStretch()
        close_btn = QPushButton("닫기")
        close_btn.clicked.connect(self.close)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        self.reload()

    def reload(self) -> None:
        did = self.day_combo.currentData() or None
        data = sched.read_schedule_results(did, logs_dir=self.logs_dir, limit=30)
        self._items = data.get("history") or []
        self.table.setRowCount(len(self._items))
        for r_idx, item in enumerate(self._items):
            comp = len(item.get("completed") or [])
            fail = len(item.get("failed") or [])
            trig = {"task_scheduler": "정시 예약", "cli": "CLI 실행", "gui_test": "시험 실행"}.get(
                str(item.get("trigger") or ""), str(item.get("trigger") or "-")
            )
            vals = (
                str(item.get("startedAt") or "-"),
                str(item.get("dayLabel") or item.get("dayId") or "-"),
                trig,
                str(item.get("statusLabel") or item.get("status") or "-"),
                f"{comp} / {fail}",
                str(item.get("elapsedSec") if item.get("elapsedSec") is not None else "-"),
            )
            for c_idx, val in enumerate(vals):
                ti = QTableWidgetItem(val)
                ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(r_idx, c_idx, ti)
        if self._items:
            self.table.selectRow(0)
        else:
            self.detail_lbl.setText("기록된 예약 실행 이력이 없습니다.")
            self.log_box.setPlainText("")

    def _on_select_row(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        idx = rows[0].row()
        if not (0 <= idx < len(self._items)):
            return
        item = self._items[idx]
        parts = [f"상태: {item.get('statusLabel', '')}"]
        if item.get("error"):
            parts.append(f"사유: {item['error']}")
        if item.get("fallbackOutputDir"):
            parts.append(f"대체 보관 위치: {item['fallbackOutputDir']}")
        if item.get("missingGroups"):
            parts.append(f"누락 그룹: {', '.join(item['missingGroups'])}")
        if item.get("groupSummaries"):
            parts.append(f"통합 엑셀: {', '.join(item['groupSummaries'])}")
        self.detail_lbl.setText(" | ".join(parts))
        logs = item.get("recentLogs") or []
        self.log_box.setPlainText("\n".join(logs) if logs else "(저장된 로그가 없습니다)")


def _format_group_meta(rlist: list[dict[str, Any]], *, is_missing: bool = False) -> str:
    if is_missing:
        return "삭제되었거나 사용 중지된 노선 그룹"
    regions = sorted({c.route_region(r) for r in rlist})
    all_days = sorted({d for r in rlist for d in r.get("days", [])})
    days_txt = ",".join(f"+{d}" for d in all_days)
    return f"{'/'.join(regions)} · {days_txt} · {len(rlist)}개 노선"


class ScheduleTargetsDialog(QDialog):
    def __init__(self, parent, routes, schedules):
        super().__init__(parent)
        self.setWindowTitle("예약 조회 포함 설정")
        self.resize(510, 590)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("체크한 그룹만 예약 조회에 포함합니다. 이 PC에만 적용됩니다."))
        layout.addWidget(QLabel("체크 해제 시 모든 요일에서 빠지고 단일 조건 조회에는 남습니다."))
        self.search = QLineEdit()
        self.search.setPlaceholderText("노선 그룹 검색")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.listing = QListWidget()
        self.listing.setStyleSheet("QListWidget::item { padding: 5px 6px; }")
        self.listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.days = sched.compute_assignment_summary(routes, schedules)["groupDays"]
        self.initial = set(self.days)
        self.items = {}
        for group in sorted(c.group_routes(routes)):
            item = QListWidgetItem(group)
            item.setCheckState(Qt.CheckState.Checked if group in self.initial else Qt.CheckState.Unchecked)
            item.setToolTip("\n".join(route_path_label(r) for r in c.group_routes(routes)[group]))
            self.listing.addItem(item)
            self.items[group] = item
        layout.addWidget(self.listing)
        buttons = QHBoxLayout()
        for text, checked in [("선택 그룹 포함", True), ("선택 그룹 제외", False)]:
            btn = QPushButton(text)
            btn.setAutoDefault(False)
            btn.clicked.connect(lambda _, state=checked: self.set_selected(state))
            buttons.addWidget(btn)
        buttons.addWidget(QLabel("Ctrl / Shift로 여러 그룹 선택"))
        layout.addLayout(buttons)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("취소")
        cancel.clicked.connect(self.reject)
        self.apply_btn = QPushButton("적용")
        self.apply_btn.clicked.connect(self.accept)
        actions.addWidget(cancel)
        actions.addWidget(self.apply_btn)
        layout.addLayout(actions)
        self.search.textChanged.connect(self.filter_items)
        self.listing.itemChanged.connect(self.update_summary)
        self.update_summary()

    def filter_items(self, text):
        for group, item in self.items.items():
            item.setHidden(text.strip().upper() not in group)

    def set_selected(self, checked):
        self.listing.blockSignals(True)
        for item in self.listing.selectedItems():
            if not item.isHidden():
                item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.listing.blockSignals(False)
        self.update_summary()

    def update_summary(self):
        current = {g for g, item in self.items.items() if item.checkState() == Qt.CheckState.Checked}
        self.include = current - self.initial
        self.exclude = self.initial - current
        removed = sum(len(self.days[g]["assignedDays"]) for g in self.exclude)
        self.summary.setText(f"예약 대상 {len(current)}   ·   단일 전용 {len(self.items)-len(current)}   ·   요일 배정 해제 {removed}건")
        self.apply_btn.setEnabled(bool(self.include or self.exclude))


class ScheduleWindow(QDialog):
    """월~일 노선 그룹 주간 예약 편성 창."""

    targets_changed = Signal()
    bg_sync_done_signal = Signal(int, bool, str, object, object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        backend: sched.TaskSchedulerBackend | None = None,
        schedules_path: Path | None = None,
        routes_path: Path | None = None,
        config_path: Path | None = None,
        logs_dir: Path | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("주간 예약 실행 편성")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.resize(1060, 760)
        bind_alt_enter(self)
        self.quit_shortcut = QShortcut(QKeySequence("Ctrl+Q"), self)
        self.quit_shortcut.activated.connect(self._on_quit_shortcut)

        self.backend = backend or sched.TaskSchedulerBackend()
        self.schedules_path = schedules_path or sched.SCHEDULES_PATH
        self.routes_path = routes_path or ROUTES_PATH
        self.config_path = config_path or CONFIG_PATH
        self.logs_dir = logs_dir or (parent._logs_dir() if parent and hasattr(parent, "_logs_dir") else sched.LOGS_DIR)

        self.saved_schedules: dict[str, Any] = sched.load_schedules(self.schedules_path)
        self.draft: dict[str, Any] = deepcopy(self.saved_schedules)
        self.tasks_status: dict[str, dict[str, Any]] = {}
        self.task_query_error: str = ""
        self.latest_results: dict[str, dict[str, Any]] = {}
        self.current_day: str = "mon"
        self.view_mode: str = "all"
        self._syncing_detail: bool = False
        self._needs_task_sync: bool = False
        self._sync_lock = threading.Lock()
        self._edit_seq: int = 0
        self._applied_seq: int = 0
        self._bg_sync_inflight: int = 0
        self._auto_heal_seq: int = -1
        self._last_sync_error: str = ""
        self._closed: bool = False
        self._auto_sync_timer = QTimer(self)
        self._auto_sync_timer.setSingleShot(True)
        self._auto_sync_timer.timeout.connect(self._start_bg_task_sync)
        self.day_row_frames: dict[str, QFrame] = {}
        self.assign_day_chks: dict[str, QCheckBox] = {}
        self.day_meta_lbls: dict[str, QLabel] = {}
        self.day_sub_lbls: dict[str, QLabel] = {}
        self.displayed_groups: list[str] = []
        self.expanded_groups: set[str] = set()
        self.group_detail_widgets: dict[str, QWidget] = {}
        self.group_expand_lbls: dict[str, QLabel] = {}
        self.move_combos: dict[str, QComboBox] = {}
        self.remove_btns: dict[str, QPushButton] = {}
        self.result_win: ScheduleResultDialog | None = None

        self.bg_sync_done_signal.connect(self._on_bg_sync_done)
        self._build_ui()
        self.reload_all()

    def _current_routes(self) -> list[dict]:
        p = self.parent()
        if p is not None and hasattr(p, "routes"):
            return list(p.routes)
        return c.load_routes(self.routes_path)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 경로/작업 불일치 경고 배너
        self.drift_banner = QFrame()
        self.drift_banner.setObjectName("InfoBox")
        drift_lay = QHBoxLayout(self.drift_banner)
        drift_lay.setContentsMargins(12, 8, 12, 8)
        drift_lay.setSpacing(8)
        self.drift_lbl = QLabel()
        self.drift_lbl.setWordWrap(True)
        self.resync_btn = QPushButton("작업 재등록")
        self.resync_btn.setObjectName("SmallBtn")
        self.resync_btn.clicked.connect(self.resync_tasks_action)
        drift_lay.addWidget(self.drift_lbl, 1)
        drift_lay.addWidget(self.resync_btn)
        self.drift_banner.setVisible(False)
        root.addWidget(self.drift_banner)

        # 1. 상단 공통 실행 조건 (1줄: 실행 시각 + 월~일 요일 + 전체 선택/해제 + 활성화 / 2줄: 조회 기간 + 수화물)
        common_card = QFrame()
        common_card.setObjectName("SurfaceCard")
        common_lay = QVBoxLayout(common_card)
        common_lay.setContentsMargins(14, 10, 14, 10)
        common_lay.setSpacing(8)

        # 1줄: 실행 시각 + 월~일 요일 체크박스 + 전체 선택/해제 + 활성화 토글
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self.time_edit = QLineEdit()
        self.time_edit.setFixedWidth(72)
        self.time_edit.setMaxLength(5)
        self.time_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.time_edit.setPlaceholderText("08:30")
        self.time_edit.setToolTip("24시간제 직접 입력 (예: 08:30, 0830, 830)")
        self.time_edit.textChanged.connect(self._on_time_text_changed)
        self.time_edit.editingFinished.connect(self._on_time_edited)

        row1.addWidget(QLabel("실행 시각"))
        row1.addWidget(self.time_edit)
        row1.addSpacing(10)
        row1.addWidget(QLabel("배정 요일"))
        for w in sched.WEEKDAYS:
            did = w["id"]
            dchk = QCheckBox(w["short_ko"])
            dchk.toggled.connect(self._on_assign_days_changed)
            row1.addWidget(dchk)
            self.assign_day_chks[did] = dchk
        row1.addSpacing(6)
        self.select_all_days_btn = QPushButton("전체 선택")
        self.select_all_days_btn.setObjectName("SmallBtn")
        self.select_all_days_btn.clicked.connect(lambda: self._set_all_assign_days(True))
        self.clear_all_days_btn = QPushButton("전체 해제")
        self.clear_all_days_btn.setObjectName("SmallBtn")
        self.clear_all_days_btn.clicked.connect(lambda: self._set_all_assign_days(False))
        row1.addWidget(self.select_all_days_btn)
        row1.addWidget(self.clear_all_days_btn)
        row1.addStretch()

        self.active_toggle_btn = QPushButton("● 활성화")
        self.active_toggle_btn.setObjectName("ScheduleMasterBtn")
        self.active_toggle_btn.setMinimumWidth(104)
        self.active_toggle_btn.setMinimumHeight(30)
        self.active_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.active_toggle_btn.clicked.connect(self.toggle_master_active)
        row1.addWidget(self.active_toggle_btn)
        common_lay.addLayout(row1)

        # 2줄: 자동/직접 지정 기간 + 수화물포함조회 + 노선 그룹 검색
        row2 = QHBoxLayout()
        row2.setSpacing(8)

        self.period_group = QButtonGroup(self)
        self.period_auto_rb = QRadioButton("자동 (실행일 기준)")
        self.period_manual_rb = QRadioButton("직접 지정")
        self.period_group.addButton(self.period_auto_rb)
        self.period_group.addButton(self.period_manual_rb)
        self.period_auto_rb.toggled.connect(self._on_period_mode_toggled)

        self.start_edit = QLineEdit()
        self.start_edit.setFixedWidth(104)
        self.start_edit.setPlaceholderText("YYYY-MM-DD")
        self.start_edit.editingFinished.connect(self._on_manual_date_edited)

        self.end_edit = QLineEdit()
        self.end_edit.setFixedWidth(152)
        self.end_edit.setPlaceholderText("빈칸 = 노선 조회종료일")
        self.end_edit.editingFinished.connect(self._on_manual_date_edited)

        self.baggage_chk = QCheckBox("수화물포함조회")
        self.baggage_chk.toggled.connect(self._on_detail_option_changed)

        self.group_search_edit = QLineEdit()
        self.group_search_edit.setPlaceholderText("노선그룹 · 공항 · 항공사 · 편명 검색")
        self.group_search_edit.setClearButtonEnabled(True)
        self.group_search_edit.setMinimumWidth(200)
        self.group_search_edit.textChanged.connect(self._render_group_list)

        row2.addWidget(self.period_auto_rb)
        row2.addWidget(self.period_manual_rb)
        row2.addWidget(QLabel("시작일"))
        row2.addWidget(self.start_edit)
        row2.addWidget(QLabel("종료일"))
        row2.addWidget(self.end_edit)
        row2.addSpacing(8)
        row2.addWidget(self.baggage_chk)
        row2.addSpacing(8)
        row2.addWidget(self.group_search_edit, 1)
        common_lay.addLayout(row2)

        root.addWidget(common_card)

        # 3. 하단 좌우 2단 주간 편성표 (왼쪽: 요일 / 오른쪽: 노선 그룹)
        body = QHBoxLayout()
        body.setSpacing(12)

        # 왼쪽: 보기 전환 + 월~일 요일 카드
        left_panel = QFrame()
        left_panel.setObjectName("PanelBox")
        left_panel.setFixedWidth(410)
        left_lay = QVBoxLayout(left_panel)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)

        view_bar = QWidget()
        vb_lay = QGridLayout(view_bar)
        vb_lay.setContentsMargins(10, 10, 10, 8)
        vb_lay.setSpacing(5)

        self.all_view_btn = QPushButton("예약 대상 (0)")
        self.all_view_btn.setObjectName("CardToggle")
        self.all_view_btn.setMinimumHeight(32)
        self.all_view_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.all_view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.all_view_btn.clicked.connect(lambda: self.select_view("all"))

        self.unassigned_view_btn = QPushButton("미배정 (0)")
        self.unassigned_view_btn.setObjectName("CardToggle")
        self.unassigned_view_btn.setMinimumHeight(32)
        self.unassigned_view_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.unassigned_view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unassigned_view_btn.clicked.connect(lambda: self.select_view("unassigned"))

        self.clear_day_btn = QPushButton("요일 비우기")
        self.clear_day_btn.setObjectName("CardToggle")
        self.clear_day_btn.setMinimumHeight(32)
        self.clear_day_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.clear_day_btn.setEnabled(False)
        self.clear_day_btn.setCursor(Qt.CursorShape.ArrowCursor)
        self.clear_day_btn.clicked.connect(self._clear_current_day_groups)

        self.auto_assign_btn = QPushButton("노선 자동 배정")
        self.auto_assign_btn.setObjectName("CardToggle")
        self.auto_assign_btn.setMinimumHeight(32)
        self.auto_assign_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.auto_assign_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_assign_btn.setToolTip("체크한 요일들에 예약 대상 그룹을 조회 부담이 고르도록 자동 분배합니다.")
        self.auto_assign_btn.clicked.connect(self._auto_assign_groups_action)

        self.single_view_btn = QPushButton("단일 전용 (0)")
        self.single_view_btn.clicked.connect(lambda: self.select_view("single"))
        self.targets_btn = QPushButton("예약 조회 포함")
        self.targets_btn.clicked.connect(self.edit_targets)
        for btn in (self.single_view_btn, self.targets_btn):
            btn.setObjectName("CardToggle")
            btn.setMinimumHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vb_lay.addWidget(self.all_view_btn, 0, 0)
        vb_lay.addWidget(self.unassigned_view_btn, 0, 1)
        vb_lay.addWidget(self.single_view_btn, 0, 2)
        vb_lay.addWidget(self.targets_btn, 1, 0)
        vb_lay.addWidget(self.clear_day_btn, 1, 1)
        vb_lay.addWidget(self.auto_assign_btn, 1, 2)
        left_lay.addWidget(view_bar)

        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet("background-color: #e2e8f0;")
        left_lay.addWidget(sep)

        day_scroll = QScrollArea()
        day_scroll.setWidgetResizable(True)
        day_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_body = QWidget()
        left_body.setObjectName("CardsHost")
        lb_lay = QVBoxLayout(left_body)
        lb_lay.setContentsMargins(10, 8, 10, 10)
        lb_lay.setSpacing(7)
        self.empty_days_lbl = QLabel("상단에서 배정 요일을 1개 이상 선택하세요.")
        self.empty_days_lbl.setObjectName("MutedLabel")
        self.empty_days_lbl.setWordWrap(True)
        self.empty_days_lbl.setVisible(False)
        lb_lay.addWidget(self.empty_days_lbl)
        for w in sched.WEEKDAYS:
            did = w["id"]
            row_card = QFrame()
            row_card.setObjectName("RouteCard")
            row_card.setProperty("active", False)
            row_card.setCursor(Qt.CursorShape.PointingHandCursor)
            row_card.mousePressEvent = lambda ev, d=did: self._on_day_card_click(d, ev)

            rc_lay = QVBoxLayout(row_card)
            rc_lay.setContentsMargins(10, 8, 10, 8)
            rc_lay.setSpacing(3)

            top_r = QHBoxLayout()
            top_r.setSpacing(6)
            day_lbl = QLabel(w["full_ko"])
            day_lbl.setObjectName("SectionTitle")
            meta_lbl = QLabel("0개 그룹")
            meta_lbl.setObjectName("FieldLabel")
            top_r.addWidget(day_lbl)
            top_r.addStretch()
            top_r.addWidget(meta_lbl)
            rc_lay.addLayout(top_r)

            sub_lbl = QLabel("다음: 배정 없음 · 최근: 실행 이력 없음")
            sub_lbl.setObjectName("MutedLabel")
            rc_lay.addWidget(sub_lbl)

            lb_lay.addWidget(row_card)
            self.day_row_frames[did] = row_card
            self.day_meta_lbls[did] = meta_lbl
            self.day_sub_lbls[did] = sub_lbl
        lb_lay.addStretch()
        day_scroll.setWidget(left_body)
        left_lay.addWidget(day_scroll, 1)
        body.addWidget(left_panel)

        # 오른쪽: 노선 그룹 목록
        right_panel = QFrame()
        right_panel.setObjectName("PanelBox")
        right_lay = QVBoxLayout(right_panel)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        right_inner = QWidget()
        ri_lay = QVBoxLayout(right_inner)
        ri_lay.setContentsMargins(10, 10, 10, 10)
        ri_lay.setSpacing(6)

        self.group_scroll = QScrollArea()
        self.group_scroll.setWidgetResizable(True)
        self.group_host = QWidget()
        self.group_host.setObjectName("CardsHost")
        self.group_list_lay = QVBoxLayout(self.group_host)
        self.group_list_lay.setContentsMargins(2, 2, 2, 2)
        self.group_list_lay.setSpacing(6)
        self.group_scroll.setWidget(self.group_host)
        ri_lay.addWidget(self.group_scroll, 1)

        right_lay.addWidget(right_inner, 1)
        body.addWidget(right_panel, 1)
        root.addLayout(body, 1)

        # 3. 하단 액션 바
        footer = QHBoxLayout()
        footer.setSpacing(8)

        self.results_btn = QPushButton("결과·로그 보기")
        self.results_btn.clicked.connect(self.open_results_dialog)
        self.close_btn = QPushButton("닫기")
        self.close_btn.clicked.connect(self.close)

        footer.addStretch(1)
        footer.addWidget(self.results_btn)
        footer.addWidget(self.close_btn)
        root.addLayout(footer)

    def reload_all(self) -> None:
        self._auto_sync_timer.stop()
        self.saved_schedules = sched.load_schedules(self.schedules_path)
        self.draft = deepcopy(self.saved_schedules)
        self._edit_seq += 1
        self._auto_heal_seq = -1
        self._needs_task_sync = False
        self._last_sync_error = ""
        try:
            self.tasks_status = self.backend.query_tasks()
            self.task_query_error = ""
        except Exception as exc:
            self.tasks_status = {}
            self.task_query_error = str(exc)
        if not self.task_query_error:
            spec = sched.resolve_runner_spec(self.schedules_path.parent, task_folder=self.backend.task_folder)
            drift = sched.check_registration_drift(self.saved_schedules, self.tasks_status, spec)
            if drift.get("needsReregister"):
                self._sync_tasks_quietly()
            else:
                self._applied_seq = max(self._applied_seq, self._edit_seq)
        res = sched.read_schedule_results(logs_dir=self.logs_dir)
        self.latest_results = res.get("latestByDay") or {}
        self.refresh_routes()

    def refresh_routes(self) -> None:
        self._load_common_options()
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()
        self._refresh_summary_and_drift()

    def _refresh_summary_and_drift(self) -> None:
        routes = self._current_routes()
        summary = sched.compute_assignment_summary(routes, self.draft)
        total = summary["totalGroups"]
        unassigned = summary["unassignedCount"]
        self.all_view_btn.setText(f"예약 대상 ({total})")
        self.single_view_btn.setText(f"단일 전용 ({len(summary['singleOnlyGroups'])})")
        self.unassigned_view_btn.setText(f"미배정 ({unassigned})")
        self._refresh_master_toggle_btn()

        if (self._needs_task_sync or self._bg_sync_inflight > 0) and not self._last_sync_error and not self.task_query_error:
            self.drift_banner.setVisible(False)
            return

        spec = sched.resolve_runner_spec(self.schedules_path.parent, task_folder=self.backend.task_folder)
        drift = sched.check_registration_drift(self.saved_schedules, self.tasks_status, spec)
        reasons = list(drift.get("reasons") or [])
        if reasons and not self._last_sync_error and not self.task_query_error and self._auto_heal_seq != self._edit_seq:
            self._auto_heal_seq = self._edit_seq
            self._needs_task_sync = True
            if not self._closed:
                self._auto_sync_timer.start(100)
            self.drift_banner.setVisible(False)
            return
        if self._last_sync_error:
            reasons.insert(0, f"Windows 작업 스케줄러 자동 반영 실패: {self._last_sync_error}")
        if self.task_query_error:
            reasons.insert(0, f"Windows 작업 스케줄러 조회 실패: {self.task_query_error}")
        if reasons:
            self.drift_lbl.setText("⚠ 작업 동기화 확인 필요: " + " / ".join(reasons[:2]))
            self.drift_banner.setVisible(True)
        else:
            self.drift_banner.setVisible(False)

    @staticmethod
    def _set_card_active(widget: QWidget, active: bool) -> None:
        if widget.property("active") != active:
            widget.setProperty("active", active)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _refresh_master_toggle_btn(self) -> None:
        master_on = bool(self.draft.get("masterEnabled", True))
        self.active_toggle_btn.setText("● 활성화" if master_on else "● 비활성화")
        self.active_toggle_btn.setToolTip(
            "주간 자동 예약이 활성화되어 있습니다. 클릭하면 일시 비활성화합니다."
            if master_on
            else "주간 자동 예약이 비활성화되어 있습니다. 클릭하면 다시 활성화합니다."
        )
        self._set_card_active(self.active_toggle_btn, master_on)

    def toggle_master_active(self) -> None:
        self._normalize_input_fields()
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        next_state = not bool(self.draft.get("masterEnabled", True))
        self.draft = sched.set_master_enabled(self.draft, next_state)
        ok_sync, sync_err = self._sync_tasks_quietly()
        self.refresh_routes()
        if not ok_sync:
            QMessageBox.warning(
                self,
                "예약 상태 반영",
                f"로컬 예약 상태는 변경되었으나 Windows 작업 스케줄러 반영에 실패했습니다.\n\n사유: {sync_err}",
            )

    def _refresh_day_list(self) -> None:
        selected_days = list(self.draft.get("autoAssignDays") or [])
        selected_set = set(selected_days)
        if selected_days and self.current_day not in selected_set:
            self.current_day = selected_days[0]
        self.empty_days_lbl.setVisible(not selected_days)

        self._set_card_active(self.all_view_btn, self.view_mode == "all")
        self._set_card_active(self.single_view_btn, self.view_mode == "single")
        self._set_card_active(self.unassigned_view_btn, self.view_mode == "unassigned")

        master_on = bool(self.draft.get("masterEnabled", True))
        for w in sched.WEEKDAYS:
            did = w["id"]
            dcfg = self.draft["days"][did]
            grp_cnt = len(dcfg.get("groups") or [])

            self.day_meta_lbls[did].setText(f"{grp_cnt}개 그룹")
            tinfo = self.tasks_status.get(did) or {}
            if grp_cnt == 0:
                next_run = "배정 없음"
            elif not master_on:
                next_run = "예약 비활성화"
            elif tinfo.get("exists") and not self._needs_task_sync:
                next_run = str(tinfo.get("nextRunTime") or "").strip() or "등록됨"
            else:
                next_run = "자동 반영 중..."
            latest = self.latest_results.get(did) or {}
            last_lbl = str(latest.get("statusLabel") or sched.status_label_ko("not_run"))
            self.day_sub_lbls[did].setText(f"다음: {next_run or '등록됨'} | 최근: {last_lbl}")

            frame = self.day_row_frames[did]
            frame.setVisible(did in selected_set)
            active = self.view_mode == "day" and did == self.current_day and did in selected_set
            self._set_card_active(frame, active)

    def _on_day_card_click(self, day_id: str, _event) -> None:
        self.select_day(day_id)

    def edit_targets(self):
        routes = self._current_routes()
        dialog = ScheduleTargetsDialog(self, routes, self.draft)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.apply_targets(include=dialog.include, exclude=dialog.exclude)

    def apply_targets(self, *, include=(), exclude=()):
        previous = self.draft
        try:
            self.draft = sched.update_schedule_targets(
                self._current_routes(), previous, include=include, exclude=exclude)
            self._build_validated_draft()
            ok, error = self._sync_tasks_quietly()
        except (ValueError, OSError) as exc:
            self.draft = previous
            QMessageBox.warning(self, "예약 대상 저장 실패", str(exc))
            return
        self.refresh_routes()
        self.targets_changed.emit()
        if not ok:
            QMessageBox.warning(self, "예약 동기화 실패", error)

    def select_view(self, mode: str) -> None:
        if mode not in ("all", "unassigned", "single"):
            return
        self.view_mode = mode
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()

    def select_day(self, day_id: str) -> None:
        self.view_mode = "day"
        self.current_day = sched.normalize_day_id(day_id)
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()

    def _load_common_options(self) -> None:
        self._syncing_detail = True
        try:
            opts = sched.extract_common_options(self.draft)
            time_txt = _normalize_time_text(str(opts.get("time") or "08:30"))
            self.time_edit.setText(time_txt if sched.TIME_RE.fullmatch(time_txt) else "08:30")

            assign_days = set(self.draft.get("autoAssignDays") or [])
            for did, chk in self.assign_day_chks.items():
                chk.setChecked(did in assign_days)

            is_manual = opts.get("periodMode") == "manual"
            self.period_manual_rb.setChecked(is_manual)
            self.period_auto_rb.setChecked(not is_manual)
            self.start_edit.setText(str(opts.get("startDate") or ""))
            self.end_edit.setText(str(opts.get("endDate") or ""))
            self.baggage_chk.setChecked(bool(opts.get("includeBaggage", False)))
            self._update_period_inputs_enabled()
        finally:
            self._syncing_detail = False

    def _load_day_into_detail(self, day_id: str) -> None:
        self._syncing_detail = True
        try:
            has_days = bool(self.draft.get("autoAssignDays"))
            can_clear = self.view_mode == "day" and has_days
            self.clear_day_btn.setEnabled(can_clear)
            self.clear_day_btn.setCursor(
                Qt.CursorShape.PointingHandCursor if can_clear else Qt.CursorShape.ArrowCursor
            )
            self.group_scroll.setEnabled(self.view_mode in ("all", "unassigned", "single") or has_days)
        finally:
            self._syncing_detail = False

    def _update_period_inputs_enabled(self) -> None:
        is_manual = self.period_manual_rb.isChecked()
        self.start_edit.setEnabled(is_manual)
        self.end_edit.setEnabled(is_manual)

    def _on_period_mode_toggled(self, _checked: bool) -> None:
        if self._syncing_detail:
            return
        is_manual = self.period_manual_rb.isChecked()
        if is_manual and not self.start_edit.text().strip():
            self.start_edit.setText(date.today().isoformat())
        self._update_period_inputs_enabled()
        self._on_detail_option_changed()

    def _on_time_text_changed(self, text: str) -> None:
        if self._syncing_detail:
            return
        norm = _normalize_time_text(text)
        if sched.TIME_RE.fullmatch(norm):
            self._on_detail_option_changed()

    def _on_time_edited(self) -> None:
        if self._syncing_detail:
            return
        norm = _normalize_time_text(self.time_edit.text())
        if norm != self.time_edit.text():
            self._syncing_detail = True
            self.time_edit.setText(norm)
            self._syncing_detail = False
        self._on_detail_option_changed()

    def _on_manual_date_edited(self) -> None:
        format_date_edit(self.start_edit)
        format_date_edit(self.end_edit)
        self._on_detail_option_changed()

    def _current_common_options(self) -> dict[str, Any]:
        return {
            "time": _normalize_time_text(self.time_edit.text()),
            "periodMode": "manual" if self.period_manual_rb.isChecked() else "auto",
            "offsetDays": 3,
            "startDate": self.start_edit.text().strip(),
            "endDate": self.end_edit.text().strip(),
            "includeBaggage": self.baggage_chk.isChecked(),
        }

    def _normalize_input_fields(self) -> None:
        prev = self._syncing_detail
        self._syncing_detail = True
        try:
            norm = _normalize_time_text(self.time_edit.text())
            if norm and norm != self.time_edit.text():
                self.time_edit.setText(norm)
            format_date_edit(self.start_edit)
            format_date_edit(self.end_edit)
        finally:
            self._syncing_detail = prev

    def _build_validated_draft(self) -> dict[str, Any]:
        candidate = deepcopy(self.draft)
        master_on = bool(candidate.get("masterEnabled", True))
        candidate["masterEnabled"] = master_on
        for dcfg in candidate["days"].values():
            dcfg["enabled"] = bool(master_on and dcfg.get("groups"))
        if self.saved_schedules.get("registeredTarget") and not candidate.get("registeredTarget"):
            candidate["registeredTarget"] = deepcopy(self.saved_schedules["registeredTarget"])
        return sched.validate_schedules_payload(candidate)

    def _persist_draft_locally(self) -> bool:
        try:
            validated = self._build_validated_draft()
        except ValueError:
            return False
        self.draft["masterEnabled"] = validated["masterEnabled"]
        self.draft["autoAssignDays"] = list(validated["autoAssignDays"])
        for did, dcfg in validated["days"].items():
            self.draft["days"][did]["enabled"] = dcfg["enabled"]
        if validated != self.saved_schedules or not self.schedules_path.exists():
            saved = sched.save_schedules(self.schedules_path, validated)
            self.saved_schedules = saved
            self._edit_seq += 1
            self._needs_task_sync = True
            self._last_sync_error = ""
            if not self._closed:
                self._auto_sync_timer.start(350)
        return True

    def _start_bg_task_sync(self) -> None:
        if self._closed or not self._needs_task_sync:
            return
        if self._bg_sync_inflight > 0:
            self._auto_sync_timer.start(350)
            return
        seq = self._edit_seq
        payload = deepcopy(self.saved_schedules)
        spec = sched.resolve_runner_spec(self.schedules_path.parent, task_folder=self.backend.task_folder)
        payload["registeredTarget"] = {
            "execute": spec["execute"],
            "argumentsTemplate": spec["argumentsTemplate"],
            "workingDir": spec["workingDir"],
            "taskFolder": self.backend.task_folder,
        }
        self._bg_sync_inflight += 1

        def worker() -> None:
            with self._sync_lock:
                if self._closed or seq < self._edit_seq or seq <= self._applied_seq:
                    self.bg_sync_done_signal.emit(seq, True, "__stale__", None, None)
                    return
                try:
                    self.backend.sync_tasks(payload, spec)
                    tasks_now = self.backend.query_tasks()
                    self.bg_sync_done_signal.emit(seq, True, "", payload, tasks_now)
                except Exception as exc:
                    self.bg_sync_done_signal.emit(seq, False, str(exc), None, None)

        threading.Thread(target=worker, daemon=True).start()

    def _on_bg_sync_done(self, seq: int, ok: bool, err: str, payload: object, tasks_now: object) -> None:
        self._bg_sync_inflight = max(0, self._bg_sync_inflight - 1)
        if self._closed:
            return
        if err == "__stale__" or seq < self._edit_seq or seq <= self._applied_seq:
            if self._needs_task_sync and self._bg_sync_inflight == 0:
                self._auto_sync_timer.start(150)
            self._refresh_day_list()
            self._refresh_summary_and_drift()
            return
        if not ok:
            self._last_sync_error = err
            self._needs_task_sync = True
            self._refresh_day_list()
            self._refresh_summary_and_drift()
            return
        self._applied_seq = max(self._applied_seq, seq)
        self._last_sync_error = ""
        if isinstance(tasks_now, dict):
            self.tasks_status = tasks_now
            self.task_query_error = ""
        if seq == self._edit_seq:
            if isinstance(payload, dict):
                saved = sched.save_schedules(self.schedules_path, payload)
                self.saved_schedules = saved
                self.draft["registeredTarget"] = deepcopy(saved.get("registeredTarget") or {})
            self._needs_task_sync = False
        else:
            self._auto_sync_timer.start(200)
        self._refresh_day_list()
        self._refresh_summary_and_drift()

    def _sync_tasks_quietly(self) -> tuple[bool, str]:
        self._auto_sync_timer.stop()
        if not self._persist_draft_locally():
            return False, "입력 형식이 올바르지 않습니다."
        self._auto_sync_timer.stop()
        self._edit_seq += 1
        target_seq = self._edit_seq
        spec = sched.resolve_runner_spec(self.schedules_path.parent, task_folder=self.backend.task_folder)
        with self._sync_lock:
            validated = deepcopy(self.saved_schedules)
            validated["registeredTarget"] = {
                "execute": spec["execute"],
                "argumentsTemplate": spec["argumentsTemplate"],
                "workingDir": spec["workingDir"],
                "taskFolder": self.backend.task_folder,
            }
            try:
                self.backend.sync_tasks(validated, spec)
                tasks_now = self.backend.query_tasks()
                saved = sched.save_schedules(self.schedules_path, validated)
                self._applied_seq = max(self._applied_seq, target_seq)
                self.saved_schedules = saved
                self.tasks_status = tasks_now
                self.task_query_error = ""
                self._last_sync_error = ""
                if self._edit_seq == target_seq:
                    self.draft = deepcopy(saved)
                    self._needs_task_sync = False
                return True, ""
            except Exception as exc:
                self._last_sync_error = str(exc)
                self._needs_task_sync = True
                return False, str(exc)

    def _set_all_assign_days(self, checked: bool) -> None:
        self._syncing_detail = True
        try:
            for chk in self.assign_day_chks.values():
                chk.setChecked(checked)
        finally:
            self._syncing_detail = False
        self._on_assign_days_changed()

    def _on_assign_days_changed(self, *_args) -> None:
        if self._syncing_detail:
            return
        selected = [did for did in sched.DAY_IDS if self.assign_day_chks[did].isChecked()]
        self.draft["autoAssignDays"] = selected
        selected_set = set(selected)
        # 체크 해제된 요일은 배정 제외
        for did in sched.DAY_IDS:
            if did not in selected_set and (self.draft["days"][did]["groups"] or self.draft["days"][did]["enabled"]):
                self.draft["days"][did]["groups"] = []
                self.draft["days"][did]["enabled"] = False
        if selected and self.current_day not in selected_set:
            self.current_day = selected[0]
        self._persist_draft_locally()
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()
        self._refresh_summary_and_drift()

    def _auto_assign_groups_action(self) -> None:
        self._normalize_input_fields()
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        selected_days = [did for did in sched.DAY_IDS if self.assign_day_chks[did].isChecked()]
        if not selected_days:
            QMessageBox.information(self, "배정 요일 선택", "노선 자동 배정할 요일을 상단에서 1개 이상 체크하세요.")
            return
        routes = self._current_routes()
        try:
            updated, stats = sched.auto_assign_groups_evenly(routes, self.draft, target_days=selected_days)
        except ValueError as exc:
            QMessageBox.warning(self, "노선 자동 배정", str(exc))
            return
        self.draft = updated
        self.view_mode = "day"
        if self.current_day not in selected_days:
            self.current_day = selected_days[0]
        ok_sync, sync_err = self._sync_tasks_quietly()
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()
        self._refresh_summary_and_drift()
        day_summary = ", ".join(
            f"{sched.DAY_BY_ID[d]['short_ko']} {stats['countsByDay'][d]}개"
            for d in stats["targetDays"]
        )
        tail = (
            "\n\n설정을 자동 저장하고 Windows 작업 스케줄러에 반영했습니다."
            if ok_sync
            else f"\n\n설정은 로컬에 자동 저장했습니다.\n(작업 스케줄러 반영 대기: {sync_err})"
        )
        QMessageBox.information(
            self,
            "노선 자동 배정 완료",
            f"예약 대상 {stats['totalGroups']}개 노선 그룹을 균등 배정했습니다.\n({day_summary}){tail}",
        )

    def _on_quit_shortcut(self) -> None:
        self.close()

    def _on_detail_option_changed(self, *_args) -> None:
        if self._syncing_detail:
            return
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        self._persist_draft_locally()
        self._refresh_day_list()
        self._refresh_summary_and_drift()

    @staticmethod
    def _matches_group_query(grp: str, rlist: list[dict[str, Any]], query: str) -> bool:
        tokens = query.strip().upper().split()
        if not tokens:
            return True
        if rlist and any(matches_route_query(r, query) for r in rlist):
            return True
        hay = grp.upper()
        compact = re.sub(r"[\s-]+", "", hay)
        return all(tok in hay or re.sub(r"[\s-]+", "", tok) in compact for tok in tokens)

    def _render_group_list(self) -> None:
        while self.group_list_lay.count():
            item = self.group_list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self.displayed_groups.clear()
        self.group_detail_widgets.clear()
        self.group_expand_lbls.clear()
        self.move_combos.clear()
        self.remove_btns.clear()

        routes = self._current_routes()
        grouped = c.group_routes(routes)
        summary = sched.compute_assignment_summary(routes, self.draft)
        assign_days = list(self.draft.get("autoAssignDays") or [])
        has_days = bool(assign_days)
        query = self.group_search_edit.text() if hasattr(self, "group_search_edit") else ""

        self._load_day_into_detail(self.current_day)

        if self.view_mode in ("all", "unassigned", "single"):
            is_all = self.view_mode == "all"
            if is_all:
                all_names = sorted(summary["groupDays"], reverse=True)
                missing_all = [g for g in summary["missingGroups"] if g not in grouped]
                target_list = missing_all + all_names
            elif self.view_mode == "single":
                target_list = summary["singleOnlyGroups"]
            else:
                target_list = sorted(summary["unassignedGroups"], reverse=True)

            target_list = [
                grp for grp in target_list
                if self._matches_group_query(grp, grouped.get(grp) or [], query)
            ]

            for grp in target_list:
                is_missing = grp not in grouped
                rlist = grouped.get(grp) or []

                gd = summary["groupDays"].get(grp) or {"activeDays": [], "inactiveDays": [], "assignedDays": []}
                assigned_days = gd.get("assignedDays") or gd["activeDays"]

                if is_missing:
                    badge_txt = "확인 필요"
                elif assigned_days:
                    ko_days = "·".join(sched.DAY_BY_ID[d]["short_ko"] for d in assigned_days)
                    badge_txt = f"{ko_days} 배정"
                else:
                    badge_txt = "미배정"

                combo = QComboBox()
                combo.setFixedWidth(128)
                avail_days = [d for d in assign_days if d not in set(assigned_days)]
                if self.view_mode == "single":
                    badge_txt = "단일 전용"
                    combo.addItem("예약 제외")
                    combo.setEnabled(False)
                elif not has_days:
                    combo.addItem("배정 요일 없음", "")
                    combo.setEnabled(False)
                elif not avail_days:
                    combo.addItem("전 요일 배정됨", "")
                    combo.setEnabled(False)
                else:
                    combo.addItem("요일 추가..." if assigned_days else "요일 배정...", "")
                    for d in avail_days:
                        verb = "추가" if assigned_days else "배정"
                        combo.addItem(f"{sched.DAY_BY_ID[d]['full_ko']}에 {verb}", d)
                    combo.setEnabled(not is_missing)
                combo.activated.connect(lambda idx, g=grp, cb=combo: self._on_assign_combo_activated(g, cb, idx))

                row = self._create_group_card(
                    grp,
                    rlist,
                    is_missing=is_missing,
                    active=bool(assigned_days) if is_all else False,
                    badge_text=badge_txt,
                    combo=combo,
                )
                self.group_list_lay.addWidget(row)

            if not target_list and query.strip():
                empty_lbl = QLabel("검색 조건에 일치하는 노선 그룹이 없습니다.")
                empty_lbl.setObjectName("MutedLabel")
                empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                empty_lbl.setContentsMargins(0, 24, 0, 0)
                self.group_list_lay.addWidget(empty_lbl)

            self.group_list_lay.addStretch()
            return

        cur_list = sorted(self.draft["days"][self.current_day]["groups"], reverse=True) if has_days else []
        cur_list = [
            grp for grp in cur_list
            if self._matches_group_query(grp, grouped.get(grp) or [], query)
        ]
        other_days = [d for d in assign_days if d != self.current_day]
        for grp in cur_list:
            is_missing = grp not in grouped
            rlist = grouped.get(grp) or []

            gd = summary["groupDays"].get(grp) or {"activeDays": [], "inactiveDays": [], "assignedDays": []}
            assigned_days = gd.get("assignedDays") or gd["activeDays"]
            badge_txt = ""
            if is_missing:
                badge_txt = "확인 필요"
            elif len(assigned_days) >= 2:
                ko_days = "·".join(sched.DAY_BY_ID[d]["short_ko"] for d in assigned_days)
                badge_txt = f"{ko_days} 중복"

            combo = QComboBox()
            combo.setFixedWidth(122)
            combo.addItem("요일 이동...", "")
            for d in other_days:
                combo.addItem(f"{sched.DAY_BY_ID[d]['full_ko']}로 이동", d)
            combo.setEnabled(bool(other_days))
            combo.activated.connect(lambda idx, g=grp, cb=combo: self._on_move_combo_activated(g, cb, idx))

            rm_btn = QPushButton("제외")
            rm_btn.setObjectName("SmallBtn")
            rm_btn.clicked.connect(lambda _chk=False, g=grp: self._remove_group_from_current_day(g))

            row = self._create_group_card(
                grp,
                rlist,
                is_missing=is_missing,
                active=True,
                badge_text=badge_txt,
                combo=combo,
                remove_btn=rm_btn,
            )
            self.group_list_lay.addWidget(row)

        if not cur_list and query.strip():
            empty_lbl = QLabel("검색 조건에 일치하는 노선 그룹이 없습니다.")
            empty_lbl.setObjectName("MutedLabel")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setContentsMargins(0, 24, 0, 0)
            self.group_list_lay.addWidget(empty_lbl)

        self.group_list_lay.addStretch()

    def _create_group_card(
        self,
        grp: str,
        rlist: list[dict[str, Any]],
        *,
        is_missing: bool,
        active: bool,
        badge_text: str,
        combo: QComboBox,
        remove_btn: QPushButton | None = None,
    ) -> QFrame:
        is_expanded = grp in self.expanded_groups
        row = QFrame()
        row.setObjectName("RouteCard")
        row.setProperty("active", active)
        card_lay = QVBoxLayout(row)
        card_lay.setContentsMargins(10, 7, 10, 7)
        card_lay.setSpacing(4)

        hdr_widget = QWidget()
        hdr_widget.setCursor(Qt.CursorShape.PointingHandCursor)
        hdr_widget.setToolTip("클릭하여 세부 단일 노선 펼치기/접기")
        hdr_widget.mousePressEvent = lambda ev, g=grp: self._on_group_header_click(g, ev)
        rlay = QHBoxLayout(hdr_widget)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(8)

        expand_lbl = QLabel("▾" if is_expanded else "▸")
        expand_lbl.setObjectName("MutedLabel")
        expand_lbl.setFixedWidth(14)

        title_lbl = QLabel(grp)
        title_lbl.setObjectName("CardTitle")
        info_lbl = QLabel(_format_group_meta(rlist, is_missing=is_missing))
        info_lbl.setObjectName("MutedLabel")

        rlay.addWidget(expand_lbl)
        rlay.addWidget(title_lbl)
        rlay.addWidget(info_lbl, 1)
        if badge_text:
            badge = QLabel(badge_text)
            badge.setObjectName("SummaryPill")
            rlay.addWidget(badge)
        rlay.addWidget(combo)
        if remove_btn is not None:
            rlay.addWidget(remove_btn)
            self.remove_btns[grp] = remove_btn

        detail_box = self._build_sub_routes_widget(rlist, is_missing=is_missing)
        detail_box.setVisible(is_expanded)

        card_lay.addWidget(hdr_widget)
        card_lay.addWidget(detail_box)

        self.displayed_groups.append(grp)
        self.move_combos[grp] = combo
        self.group_detail_widgets[grp] = detail_box
        self.group_expand_lbls[grp] = expand_lbl
        return row

    @staticmethod
    def _build_sub_routes_widget(rlist: list[dict[str, Any]], *, is_missing: bool = False) -> QFrame:
        box = QFrame()
        box.setObjectName("ScheduleSubRouteBox")
        grid = QGridLayout(box)
        grid.setContentsMargins(20, 7, 4, 2)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(3)

        items = (
            []
            if is_missing
            else [f"• {c.flight_pair_label(route)} +{days}"
                  + (f" · {route_path_label(route)}" if c.return_origin(route) != route.get("destination") else "")
                  for route in rlist for days in route.get("days", [])]
        )
        if not items:
            empty_lbl = QLabel("등록된 세부 노선이 없습니다.")
            empty_lbl.setObjectName("MutedLabel")
            grid.addWidget(empty_lbl, 0, 0)
            grid.setColumnStretch(0, 1)
            return box

        for idx, text in enumerate(items):
            lbl = QLabel(text)
            lbl.setObjectName("SubRouteItem")
            grid.addWidget(lbl, idx // 2, idx % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        return box

    def _on_group_header_click(self, group: str, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_group_expand(group)
            event.accept()

    def toggle_group_expand(self, group: str) -> None:
        if group in self.expanded_groups:
            self.expanded_groups.remove(group)
            expanded = False
        else:
            self.expanded_groups.add(group)
            expanded = True
        detail = self.group_detail_widgets.get(group)
        if detail is not None:
            detail.setVisible(expanded)
        lbl = self.group_expand_lbls.get(group)
        if lbl is not None:
            lbl.setText("▾" if expanded else "▸")

    def _sync_after_group_change(self) -> None:
        self._persist_draft_locally()
        self._load_common_options()
        self._refresh_day_list()
        self._load_day_into_detail(self.current_day)
        self._render_group_list()
        self._refresh_summary_and_drift()

    def add_groups_to_current_day(self, groups: list[str]) -> None:
        self.draft = sched.add_groups_to_day(self.draft, self.current_day, groups)
        self._sync_after_group_change()

    def _assign_group_to_day(self, group: str, day_id: str) -> None:
        self.draft = sched.add_groups_to_day(self.draft, day_id, [group])
        self._sync_after_group_change()

    def _on_assign_combo_activated(self, group: str, combo: QComboBox, index: int) -> None:
        target_day = str(combo.itemData(index) or "").strip()
        if not target_day:
            return
        self._assign_group_to_day(group, target_day)

    def _remove_group_from_current_day(self, group: str) -> None:
        self.draft = sched.remove_group_from_day(self.draft, self.current_day, group)
        self._sync_after_group_change()

    def _on_move_combo_activated(self, group: str, combo: QComboBox, index: int) -> None:
        target_day = str(combo.itemData(index) or "").strip()
        if not target_day:
            return
        self.draft = sched.move_group_between_days(self.draft, self.current_day, target_day, group)
        self._sync_after_group_change()

    def _clear_current_day_groups(self) -> None:
        if not self.draft["days"][self.current_day]["groups"]:
            return
        self.draft = sched.clear_day_groups(self.draft, self.current_day)
        self._sync_after_group_change()

    def save_schedules_action(self) -> bool:
        self._normalize_input_fields()
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        master_on = bool(self.draft.get("masterEnabled", True))
        self.draft["masterEnabled"] = master_on
        for dcfg in self.draft["days"].values():
            dcfg["enabled"] = bool(master_on and dcfg.get("groups"))
        try:
            validated = sched.validate_schedules_payload(self.draft)
        except ValueError as exc:
            QMessageBox.warning(self, "예약 설정 확인", str(exc))
            return False

        any_enabled = any(d["enabled"] for d in validated["days"].values())
        if any_enabled and not has_saved_login(read_config(self.config_path)):
            ans = QMessageBox.question(
                self,
                "로그인 계정 미저장",
                "Sabre 로그인 정보가 저장되어 있지 않습니다.\n예약을 자동 실행하려면 [설정 > 로그인 정보]에서 계정과 '로그인 정보 기억하기'를 저장해야 합니다.\n\n예약 설정을 먼저 저장할까요?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return False

        # 로컬 JSON 먼저 확정 보관해 작업 스케줄러 동기화가 실패하더라도 편성 내용이 유지되도록 한다.
        self._auto_sync_timer.stop()
        self._edit_seq += 1
        target_seq = self._edit_seq
        self.saved_schedules = sched.save_schedules(self.schedules_path, validated)
        spec = sched.resolve_runner_spec(self.schedules_path.parent, task_folder=self.backend.task_folder)
        with self._sync_lock:
            res = sched.save_and_sync_schedules(
                validated,
                schedules_path=self.schedules_path,
                backend=self.backend,
                runner_spec=spec,
            )
            if not res.get("ok"):
                self._needs_task_sync = True
                self._last_sync_error = str(res.get("error") or "")
                if res.get("rolledBack"):
                    msg = (
                        f"Windows 작업 스케줄러 등록에 실패하여 로컬 설정만 저장했습니다.\n\n"
                        f"사유: {res.get('error', '')}"
                    )
                else:
                    msg = (
                        f"Windows 작업 스케줄러 등록 및 복구에 실패해 복구 확인이 필요합니다.\n\n"
                        f"오류: {res.get('error', '')}\n복구 오류: {res.get('rollbackError', '')}"
                    )
                QMessageBox.critical(self, "예약 저장 실패", msg)
                self.refresh_routes()
                return False

            self._applied_seq = max(self._applied_seq, target_seq)
            self.saved_schedules = res["schedules"]
            self.tasks_status = res.get("tasks") or {}
            self.task_query_error = ""
            self._last_sync_error = ""
            if self._edit_seq == target_seq:
                self.draft = deepcopy(self.saved_schedules)
                self._needs_task_sync = False
        self.refresh_routes()
        QMessageBox.information(self, "예약 저장 완료", "주간 예약 설정을 저장하고 Windows 작업 스케줄러에 반영했습니다.")
        return True

    def resync_tasks_action(self) -> bool:
        self._normalize_input_fields()
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        ok_sync, sync_err = self._sync_tasks_quietly()
        self.refresh_routes()
        if not ok_sync:
            QMessageBox.warning(
                self,
                "작업 재등록 실패",
                f"Windows 작업 스케줄러 반영에 실패했습니다.\n\n사유: {sync_err}",
            )
            return False
        return True

    def open_results_dialog(self) -> None:
        if self.result_win is not None and self.result_win.isVisible():
            self.result_win.reload()
            self.result_win.showNormal()
            self.result_win.raise_()
            self.result_win.activateWindow()
            return
        self.result_win = ScheduleResultDialog(self, logs_dir=self.logs_dir, initial_day=self.current_day)
        self.result_win.show()

    def _flush_before_close(self) -> None:
        self._auto_sync_timer.stop()
        self._normalize_input_fields()
        self.draft = sched.apply_common_options(self.draft, self._current_common_options())
        has_local = self._persist_draft_locally()
        self._auto_sync_timer.stop()
        if has_local and self._needs_task_sync:
            self._sync_tasks_quietly()

    def reject(self) -> None:
        self.close()

    def closeEvent(self, event) -> None:
        self._closed = True
        if self.result_win is not None and self.result_win.isVisible():
            self.result_win.close()
        self._flush_before_close()
        event.accept()
