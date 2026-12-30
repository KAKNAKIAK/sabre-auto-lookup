"""세이버자동조회 메인 화면 (PySide6 Qt6 + QSS)."""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import urllib.request
import webbrowser
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QProgressDialog,
    QPushButton, QScrollArea, QStyle, QSystemTrayIcon, QVBoxLayout, QWidget,
)

import sabre_core as c
import sabre_room as rm
import sabre_schedule as sched
import sabre_terminal as t
import sabre_updater as u
from sabre_manage import ManageWindow
from sabre_room_ui import PinPromptDialog, RoomDialog, RoomHistoryDialog
from sabre_schedule_ui import ScheduleWindow
from sabre_ui import (
    BACKUP_DIR, BASE_DIR, CONFIG_PATH, FIELDS, MANAGE_COLS, ROUTES_PATH,
    EndDatePreviewDialog, LoginDialog, LogWindow, OutputPathDialog, RouteBackupDialog,
    SingleDateResultDialog, ToastOverlay, add_months, apply_theme, clear_remembered_login,
    format_date_edit, get_backup_settings, get_output_root, get_ui_theme, has_saved_login,
    has_saved_output_root, load_app_icon, mask_secret, matches_route_query,
    read_config, route_path_label, save_backup_settings, save_login_config, save_output_root,
    save_ui_theme, toggle_window_maximize, validate_output_dir,
)

MANUAL_URL = "https://kaknakiak.github.io/sabre-auto-lookup/"
SINGLE_INSTANCE_KEY = "NaeilTour.SabreAutoLookup.SingleInstance"


def notify_existing_instance(server_name: str = SINGLE_INSTANCE_KEY, timeout_ms: int = 500) -> bool:
    """이미 실행 중인 GUI 인스턴스가 있으면 복원 신호를 보내고 True를 반환한다."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(timeout_ms):
        return False
    if os.name == "nt":
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass
    sock.write(b"SHOW\n")
    sock.flush()
    sock.waitForBytesWritten(timeout_ms)
    sock.disconnectFromServer()
    return True


def resolve_manual_target(remote_url: str = MANUAL_URL, timeout: float = 2.5) -> str:
    """GitHub Pages 매뉴얼이 열려 있으면 우선 사용하고, 미개방/오프라인 시 로컬 index.html로 폴백한다."""
    if remote_url:
        try:
            req = urllib.request.Request(remote_url, method="HEAD", headers={"User-Agent": "SabreAutoLookup/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if 200 <= getattr(resp, "status", 200) < 400:
                    return remote_url
        except Exception:
            pass
    candidates = [BASE_DIR / "index.html", Path(__file__).resolve().parent / "index.html"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "index.html")
    for p in candidates:
        if p.exists():
            return p.resolve().as_uri()
    return remote_url


class App(QMainWindow):
    log_signal = Signal(str, object)
    login_done_signal = Signal()
    run_done_signal = Signal()
    single_date_done_signal = Signal(str, str, object)
    reserve_done_signal = Signal(bool, str, str)
    update_check_done_signal = Signal(bool, object, str)
    update_dl_progress_signal = Signal(int, int)
    update_dl_done_signal = Signal(object, str)
    room_sync_done_signal = Signal(object, str, bool)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"항공운임 조회 (SABRE VER.) {u.APP_VERSION}")
        icon = load_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)
        self.resize(1120, 640)
        self.stop = threading.Event()
        self.pause = threading.Event()
        self.schedules_path = ROUTES_PATH.parent / "sabre-schedules.json"
        self.room_mgr = rm.RoomManager(ROUTES_PATH, config_path=CONFIG_PATH)
        self.routes = c.load_routes(ROUTES_PATH)
        self._route_undo_stack: list[tuple[str, list[dict]]] = []
        self.session_cfg: dict | None = None
        self.log_lines: list[str] = []
        self.log_win: LogWindow | None = None
        self.manage_win: ManageWindow | None = None
        self.schedule_win: ScheduleWindow | None = None
        self.room_win: RoomDialog | None = None
        self.history_win: RoomHistoryDialog | None = None
        self.single_result_win: SingleDateResultDialog | None = None
        self._last_single_result: tuple[str, str] | None = None
        self._last_single_plan: dict | None = None
        self._last_single_plans: list[dict] = []
        self._reserving = False
        self._end_autofilled = False
        self._running = False
        self._exec_lock: c.ExecutionLock | None = None
        self._update_checking = False
        self._update_dl_dlg: QProgressDialog | None = None
        self._room_sync_inflight = False
        self._force_quit = False
        self._tray_notified = False
        self._about_to_quit_connected = False
        self._instance_server: QLocalServer | None = None
        self.tray_icon: QSystemTrayIcon | None = None
        self.tray_menu: QMenu | None = None
        self.tray_open_action: QAction | None = None
        self.tray_quit_action: QAction | None = None
        self.group_cards: dict[str, tuple[QFrame, QPushButton]] = {}
        self.job_entries: list[tuple[str, QCheckBox, dict, int]] = []
        self._ui_theme: str = get_ui_theme()
        self._toast: ToastOverlay | None = None

        self.log_signal.connect(self._on_log)
        self.login_done_signal.connect(lambda: self.login_btn.setEnabled(True))
        self.run_done_signal.connect(self.reset_buttons)
        self.single_date_done_signal.connect(self._show_single_date_result)
        self.reserve_done_signal.connect(self._on_reserve_done)
        self.update_check_done_signal.connect(self._on_update_check_done)
        self.update_dl_progress_signal.connect(self._on_update_dl_progress)
        self.update_dl_done_signal.connect(self._on_update_dl_done)
        self.room_sync_done_signal.connect(self._on_room_sync_done)

        self.build_menu()
        self.build_auto()
        self._setup_tray()
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.aboutToQuit.connect(self._cleanup_tray)
            self._about_to_quit_connected = True
        self.refresh_jobs()
        self._refresh_room_ui()
        self.room_sync_timer = QTimer(self)
        self.room_sync_timer.setInterval(60_000)
        self.room_sync_timer.timeout.connect(self._on_room_sync_timer)
        if os.environ.get("SABRE_NO_UPDATE_CHECK") != "1" and "unittest" not in sys.modules:
            QTimer.singleShot(300, self.check_expired_routes)
            QTimer.singleShot(1500, lambda: self.check_for_updates(manual=False))
        if os.environ.get("SABRE_NO_ROOM_SYNC") != "1" and "unittest" not in sys.modules:
            if self.room_mgr.is_room_mode():
                QTimer.singleShot(500, lambda: self.sync_room_async(silent=True))
            self.room_sync_timer.start()

    def build_menu(self) -> None:
        mb = self.menuBar()
        self.file_menu = mb.addMenu("파일")
        self.max_action = QAction("최대화", self)
        self.max_action.setShortcuts([QKeySequence("Alt+Enter"), QKeySequence("Alt+Return")])
        self.max_action.triggered.connect(lambda: toggle_window_maximize(self))
        self.file_menu.addAction(self.max_action)
        self.file_menu.addSeparator()
        self.quit_action = QAction("끝내기", self)
        self.quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        self.quit_action.triggered.connect(self.quit_app)
        self.file_menu.addAction(self.quit_action)

        self.settings_menu = mb.addMenu("설정")
        self.login_settings_action = QAction("로그인 정보", self)
        self.login_settings_action.setShortcut(QKeySequence("Ctrl+L"))
        self.login_settings_action.triggered.connect(self.open_login_settings)
        self.settings_menu.addAction(self.login_settings_action)

        self.output_dir_action = QAction("엑셀 저장 경로", self)
        self.output_dir_action.setShortcut(QKeySequence("Ctrl+E"))
        self.output_dir_action.triggered.connect(self.open_output_dir_settings)
        self.settings_menu.addAction(self.output_dir_action)

        self.manage_routes_action = QAction("조회 노선 관리", self)
        self.manage_routes_action.setShortcut(QKeySequence("Ctrl+R"))
        self.manage_routes_action.triggered.connect(self.open_manage_window)
        self.settings_menu.addAction(self.manage_routes_action)

        self.backup_routes_action = QAction("노선 백업 관리", self)
        self.backup_routes_action.setShortcut(QKeySequence("Ctrl+B"))
        self.backup_routes_action.triggered.connect(self.open_route_backup_settings)
        self.settings_menu.addAction(self.backup_routes_action)

        self.settings_menu.addSeparator()
        self.room_action = QAction("팀 노선 공유방 관리", self)
        self.room_action.setShortcut(QKeySequence("Ctrl+G"))
        self.room_action.triggered.connect(self.open_room_dialog)
        self.settings_menu.addAction(self.room_action)

        self.room_history_action = QAction("방 노선 변경 이력", self)
        self.room_history_action.setShortcut(QKeySequence("Ctrl+H"))
        self.room_history_action.triggered.connect(lambda: self.open_room_history_dialog())
        self.settings_menu.addAction(self.room_history_action)

        self.settings_menu.addSeparator()
        self.schedule_action = QAction("주간 예약 실행 편성", self)
        self.schedule_action.setShortcut(QKeySequence("Ctrl+T"))
        self.schedule_action.triggered.connect(self.open_schedule_window)
        self.settings_menu.addAction(self.schedule_action)

        self.settings_menu.addSeparator()
        self.dark_mode_action = QAction("다크 모드", self)
        self.dark_mode_action.setCheckable(True)
        self.dark_mode_action.setChecked(self._ui_theme == "dark")
        self.dark_mode_action.setShortcut(QKeySequence("Ctrl+Shift+D"))
        self.dark_mode_action.toggled.connect(lambda checked: self.set_ui_theme("dark" if checked else "light"))
        self.settings_menu.addAction(self.dark_mode_action)

        self.help_menu = mb.addMenu("도움말")
        self.help_menu.addAction("업데이트 확인", lambda: self.check_for_updates(manual=True))
        self.help_menu.addAction("사용 안내", self.show_help)

    def build_auto(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(16, 14, 16, 12)
        root_lay.setSpacing(12)

        toolbar = QFrame()
        toolbar.setObjectName("SurfaceCard")
        tb_lay = QHBoxLayout(toolbar)
        tb_lay.setContentsMargins(14, 10, 14, 10)
        tb_lay.setSpacing(10)

        self.start_lbl = QLabel("시작일")
        self.start_lbl.setObjectName("FieldLabel")
        self.start_edit = QLineEdit((date.today() + timedelta(3)).isoformat())
        self.start_edit.setFixedWidth(106)
        self.start_edit.editingFinished.connect(self._on_main_start_finished)
        self.end_lbl = QLabel("종료일")
        self.end_lbl.setObjectName("FieldLabel")
        self.end_edit = QLineEdit()
        self.end_edit.setPlaceholderText("빈칸 = 노선 조회종료일")
        self.end_edit.setFixedWidth(158)
        self.end_edit.editingFinished.connect(lambda: format_date_edit(self.end_edit))

        self.login_btn = QPushButton("브라우저 실행/로그인")
        self.login_btn.setObjectName("SmallBtn")
        self.login_btn.clicked.connect(self.login)
        self.single_date_chk = QCheckBox("단건 일정 조회")
        self.single_date_chk.toggled.connect(self.on_single_date_toggle)
        self.baggage_chk = QCheckBox("수화물포함조회")
        self.run_btn = QPushButton("▶ 조회 시작")
        self.run_btn.setObjectName("PrimaryBtn")
        self.run_btn.clicked.connect(self.on_run_button_click)
        self.stop_btn = QPushButton()
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setFixedSize(28, 28)
        self.stop_btn.setToolTip("조회 정지")
        self.stop_btn.setAccessibleName("조회 정지")
        self.stop_btn.setEnabled(False)
        stop_pm = QPixmap(14, 14)
        stop_pm.fill(Qt.GlobalColor.transparent)
        stop_painter = QPainter(stop_pm)
        stop_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        stop_painter.setPen(Qt.PenStyle.NoPen)
        stop_painter.setBrush(QColor("#ffffff"))
        stop_painter.drawRoundedRect(2, 2, 10, 10, 2, 2)
        stop_painter.end()
        self.stop_btn.setIcon(QIcon(stop_pm))
        self.stop_btn.setIconSize(QSize(14, 14))
        self.stop_btn.setStyleSheet(
            "QPushButton { background: #ef4444; color: white; border: none; "
            "border-radius: 7px; padding: 0px; min-width: 0px; min-height: 0px; }"
            "QPushButton:hover { background: #dc2626; }"
            "QPushButton:pressed { background: #b91c1c; }"
            "QPushButton:focus { border: 2px solid #991b1b; }"
            "QPushButton:disabled { background: #fecaca; color: white; }"
        )
        self.stop_btn.clicked.connect(self.stop_run)

        tb_lay.addWidget(self.start_lbl)
        tb_lay.addWidget(self.start_edit)
        tb_lay.addSpacing(4)
        tb_lay.addWidget(self.end_lbl)
        tb_lay.addWidget(self.end_edit)
        self.preset_btns: list[QPushButton] = []
        for label, months in (("한달", 1), ("분기", 3), ("반기", 6), ("일년", 12)):
            pbtn = QPushButton(label)
            pbtn.setObjectName("SmallBtn")
            pbtn.clicked.connect(lambda _chk=False, m=months: self.set_end_preset(m))
            tb_lay.addWidget(pbtn)
            self.preset_btns.append(pbtn)
        self.single_pax_lbl = QLabel("인원")
        self.single_pax_lbl.setObjectName("FieldLabel")
        self.single_pax_edit = QLineEdit("1")
        self.single_pax_edit.setFixedWidth(48)
        self.single_pax_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.single_pax_lbl.setVisible(False)
        self.single_pax_edit.setVisible(False)
        tb_lay.addWidget(self.single_pax_lbl)
        tb_lay.addWidget(self.single_pax_edit)
        tb_lay.addStretch()
        tb_lay.addWidget(self.single_date_chk)
        tb_lay.addWidget(self.baggage_chk)
        tb_lay.addWidget(self.run_btn)
        tb_lay.addWidget(self.stop_btn)
        root_lay.addWidget(toolbar)

        panel = QFrame()
        panel.setObjectName("PanelBox")
        panel_lay = QVBoxLayout(panel)
        panel_lay.setContentsMargins(0, 0, 0, 0)
        panel_lay.setSpacing(0)

        head = QFrame()
        head.setObjectName("PanelHead")
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(14, 10, 14, 10)
        head_lay.setSpacing(8)
        title_lbl = QLabel("노선그룹/노선 선택")
        title_lbl.setObjectName("SectionTitle")
        self.main_search_edit = QLineEdit()
        self.main_search_edit.setPlaceholderText("노선그룹 · 공항 · 항공사 · 편명 검색")
        self.main_search_edit.setClearButtonEnabled(True)
        self.main_search_edit.setFixedWidth(260)
        self.main_search_edit.textChanged.connect(self.filter_job_cards)

        self.room_btn = QPushButton("🏠 공유방")
        self.room_btn.setObjectName("SmallBtn")
        self.room_btn.setToolTip("팀 노선 공유방 (Ctrl+G)")
        self.room_btn.clicked.connect(self.open_room_dialog)
        self.room_sync_btn = QPushButton("🔄 동기화")
        self.room_sync_btn.setObjectName("SmallBtn")
        self.room_sync_btn.setToolTip("공유방 최신 노선 즉시 동기화")
        self.room_sync_btn.clicked.connect(lambda: self.sync_room_now(show_up_to_date=True))
        self.room_sync_btn.setVisible(False)

        self.folder_btn = QPushButton("폴더열기")
        self.folder_btn.setObjectName("SmallBtn")
        self.folder_btn.clicked.connect(self.open_output_dir)
        self.all_toggle_btn = QPushButton("전체 선택")
        self.all_toggle_btn.setObjectName("SmallBtn")
        self.all_toggle_btn.clicked.connect(self.toggle_all_jobs)

        head_lay.addWidget(title_lbl)
        head_lay.addSpacing(4)
        head_lay.addWidget(self.main_search_edit)
        head_lay.addStretch()
        head_lay.addWidget(self.room_btn)
        head_lay.addWidget(self.room_sync_btn)
        head_lay.addWidget(self.login_btn)
        head_lay.addWidget(self.folder_btn)
        head_lay.addWidget(self.all_toggle_btn)
        panel_lay.addWidget(head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.verticalScrollBar().setSingleStep(28)
        self.cards_host = QWidget()
        self.cards_host.setObjectName("CardsHost")
        self.cards_grid = QGridLayout(self.cards_host)
        self.cards_grid.setContentsMargins(14, 14, 14, 14)
        self.cards_grid.setSpacing(12)
        self.search_empty_card = QFrame(self.cards_host)
        self.search_empty_card.setObjectName("EmptyStateCard")
        empty_lay = QVBoxLayout(self.search_empty_card)
        empty_lay.setContentsMargins(24, 28, 24, 28)
        empty_lay.setSpacing(8)
        empty_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.search_empty_lbl = QLabel("검색 조건과 일치하는 노선이 없습니다.")
        self.search_empty_lbl.setObjectName("SectionTitle")
        self.search_empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_sub = QLabel("노선그룹, 공항 코드, 항공사, 편명 또는 지역명으로 다시 검색해 보세요.")
        empty_sub.setObjectName("MutedLabel")
        empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        clear_search_btn = QPushButton("검색어 지우기")
        clear_search_btn.setObjectName("SmallBtn")
        clear_search_btn.clicked.connect(self.main_search_edit.clear)
        empty_lay.addWidget(self.search_empty_lbl)
        empty_lay.addWidget(empty_sub)
        empty_lay.addWidget(clear_search_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        self.search_empty_card.setVisible(False)
        self.scroll.setWidget(self.cards_host)
        panel_lay.addWidget(self.scroll, 1)
        root_lay.addWidget(panel, 1)

        prog_row = QHBoxLayout()
        prog_row.setContentsMargins(0, 0, 0, 0)
        prog_row.setSpacing(8)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress_lbl = QLabel("0%")
        self.progress_lbl.setObjectName("MutedLabel")
        self.progress_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        prog_row.addWidget(self.progress, 1)
        prog_row.addWidget(self.progress_lbl)
        root_lay.addLayout(prog_row)

        footer = QHBoxLayout()
        footer.setContentsMargins(2, 0, 2, 0)
        footer.setSpacing(8)
        self.status_lbl = QLabel("대기 중")
        self.status_lbl.setObjectName("MutedLabel")
        self.theme_btn = QPushButton("☀ 라이트" if self._ui_theme == "dark" else "🌙 다크")
        self.theme_btn.setObjectName("SmallBtn")
        self.theme_btn.setToolTip("라이트/다크 테마 전환 (Ctrl+Shift+D)")
        self.theme_btn.clicked.connect(self.toggle_ui_theme)
        log_btn = QPushButton("로그 보기")
        log_btn.setObjectName("SmallBtn")
        log_btn.clicked.connect(self.open_log_window)
        footer.addWidget(self.status_lbl, 1)
        footer.addWidget(self.theme_btn)
        footer.addWidget(log_btn)
        root_lay.addLayout(footer)
        self._toast = ToastOverlay(self)

    def show_toast(self, message: str, *, kind: str = "info", duration_ms: int = 2400) -> None:
        if self._toast is not None:
            self._toast.show_message(message, kind=kind, duration_ms=duration_ms)

    def toggle_ui_theme(self) -> None:
        self.set_ui_theme("light" if self._ui_theme == "dark" else "dark")

    def set_ui_theme(self, theme: str, *, persist: bool = True, notify: bool = True) -> None:
        target = "dark" if str(theme or "").strip().lower() == "dark" else "light"
        if target == self._ui_theme:
            return
        self._ui_theme = target
        qapp = QApplication.instance()
        if isinstance(qapp, QApplication):
            apply_theme(qapp, target)
        if persist and "unittest" not in sys.modules:
            try:
                save_ui_theme(target)
            except OSError:
                pass
        if hasattr(self, "dark_mode_action"):
            self.dark_mode_action.blockSignals(True)
            self.dark_mode_action.setChecked(target == "dark")
            self.dark_mode_action.blockSignals(False)
        if hasattr(self, "theme_btn"):
            self.theme_btn.setText("☀ 라이트" if target == "dark" else "🌙 다크")
        if notify:
            self.show_toast(
                "다크 모드로 전환했습니다." if target == "dark" else "라이트 모드로 전환했습니다.",
                kind="info",
            )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._toast is not None and self._toast.isVisible():
            self._toast.reposition()

    def open_manage_window(self) -> None:
        if self.manage_win is not None and self.manage_win.isVisible():
            self.manage_win.showNormal()
            self.manage_win.raise_()
            self.manage_win.activateWindow()
            return
        if (
            self.room_mgr.is_room_mode()
            and os.environ.get("SABRE_NO_ROOM_SYNC") != "1"
            and "unittest" not in sys.modules
        ):
            self.sync_room_async(silent=True)
        sorted_routes = sorted(self.routes, key=c.route_group, reverse=True)
        if sorted_routes != self.routes:
            self.routes = sorted_routes
            self._save_routes_file()
            self.refresh_jobs()
        self.manage_win = ManageWindow(self)
        self.manage_win.show()

    def _refresh_manage_targets(self):
        if self.manage_win is not None and self.manage_win.isVisible() and not self.manage_win.edit_state:
            self.manage_win.refresh_targets()

    def open_schedule_window(self) -> None:
        if self.schedule_win is not None and self.schedule_win.isVisible():
            self.schedule_win.showNormal()
            self.schedule_win.raise_()
            self.schedule_win.activateWindow()
            return
        self.schedule_win = ScheduleWindow(self, schedules_path=self.schedules_path)
        self.schedule_win.targets_changed.connect(self._refresh_manage_targets)
        self.schedule_win.show()

    def _save_routes_file(self) -> None:
        c.save_routes(
            ROUTES_PATH,
            self.routes,
            backup_dir=BACKUP_DIR,
            backup_cfg=get_backup_settings(path=CONFIG_PATH),
        )

    def check_expired_routes(self, today: date | None = None) -> int:
        expired = c.find_expired_routes(self.routes, today=today)
        if not expired:
            return 0
        lines = []
        for _idx, r in expired[:10]:
            grp = c.route_group(r) or "(그룹 없음)"
            flt = c.flight_pair_label(r) or "-"
            lines.append(f"• {grp} | {flt} (종료일: {c.route_end_date(r)})")
        if len(expired) > 10:
            lines.append(f"• ... 외 {len(expired) - 10}건")
        msg = (
            f"조회종료일이 지난 노선이 {len(expired)}건 있습니다.\n\n"
            + "\n".join(lines)
            + "\n\n조회 노선 목록에서 삭제할까요?\n"
            "(삭제 전 현재 목록은 자동으로 백업됩니다.)"
        )
        ans = QMessageBox.question(
            self,
            "조회종료일 경과 노선 정리",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return 0
        drop = {idx for idx, _ in expired}
        prev = deepcopy(self.routes)
        self.push_route_undo("만료 노선 삭제", prev)
        self.routes = [r for i, r in enumerate(self.routes) if i not in drop]
        self.save_routes_and_refresh(
            action="expired_cleanup",
            action_label="만료 노선 정리",
            before_routes=prev,
        )
        self.log(f"조회종료일 경과 노선 {len(expired)}건 삭제 완료")
        return len(expired)

    def open_route_backup_settings(self) -> None:
        def _apply_restored(routes: list[dict]) -> bool:
            prev = deepcopy(self.routes)
            admin_pin: str | None = None
            if self.room_mgr.is_room_mode():
                pin_dlg = PinPromptDialog(
                    self,
                    title="백업 복원 방장 PIN 확인",
                    message="공유방 전체 노선을 선택한 백업 시점으로 덮어씁니다.\n방장 PIN을 입력하세요.",
                    submit_label="복원 실행",
                )
                if pin_dlg.exec() != QDialog.DialogCode.Accepted or not pin_dlg.result_pin:
                    self.routes = prev
                    self._save_routes_file()
                    return False
                admin_pin = pin_dlg.result_pin
            self.routes = routes
            if self.room_mgr.is_room_mode():
                ok = self.save_routes_and_refresh(
                    action="snapshot_restore",
                    action_label="백업 복원",
                    before_routes=prev,
                    admin_pin=admin_pin,
                    force_replace=True,
                )
                if not ok:
                    self.routes = prev
                    self._save_routes_file()
                    return False
            else:
                self._sync_schedules_with_routes()
                if self.manage_win is not None and self.manage_win.isVisible():
                    self.manage_win.refresh_table()
                self.refresh_jobs()
            if prev != self.routes:
                self.push_route_undo("백업 복원", prev)
            self.log(f"노선 백업 복원 완료 ({len(self.routes)}개 노선)")
            return True

        dlg = RouteBackupDialog(self, ROUTES_PATH, BACKUP_DIR, CONFIG_PATH, on_restored=_apply_restored)
        dlg.exec()

    def _apply_login_result(self, creds: dict) -> None:
        self.session_cfg = creds
        if creds["remember"]:
            save_login_config(creds, CONFIG_PATH)
        else:
            clear_remembered_login(CONFIG_PATH)

    def open_login_settings(self) -> None:
        saved = read_config(CONFIG_PATH)
        if self.session_cfg:
            saved = {**saved, **self.session_cfg}
        dlg = LoginDialog(self, saved_cfg=saved, submit_label="저장")
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_data:
            return
        self._apply_login_result(dlg.result_data)
        self.log("로그인 정보를 업데이트했습니다.")

    def open_output_dir_settings(self) -> None:
        dlg = OutputPathDialog(self, get_output_root(path=CONFIG_PATH))
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.result_path is None:
            return
        save_output_root(dlg.result_path, CONFIG_PATH)
        self.log(f"엑셀 저장 경로 변경: {get_output_root(path=CONFIG_PATH)}")

    def _ensure_valid_output_root(self) -> Path | None:
        if not has_saved_output_root(path=CONFIG_PATH):
            dlg = OutputPathDialog(
                self,
                c.OUTPUT_ROOT,
                hint_text="최초 조회 전 엑셀 파일이 저장될 폴더를 확인하거나 변경하세요.\n(기본값: 프로그램 설치 폴더 안 output)",
            )
            if dlg.exec() != QDialog.DialogCode.Accepted or dlg.result_path is None:
                return None
            save_output_root(dlg.result_path, CONFIG_PATH)
            self.log(f"엑셀 저장 경로 설정: {get_output_root(path=CONFIG_PATH)}")

        out_root = get_output_root(path=CONFIG_PATH)
        ok, err = validate_output_dir(out_root)
        if ok:
            return out_root
        QMessageBox.warning(self, "엑셀 저장 경로 오류", f"{err}\n\n사용 가능한 저장 폴더를 다시 선택하세요.")
        dlg = OutputPathDialog(
            self,
            c.OUTPUT_ROOT,
            hint_text="기존 저장 경로를 찾을 수 없습니다. 새 저장 폴더를 선택하세요.",
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.result_path is None:
            return None
        save_output_root(dlg.result_path, CONFIG_PATH)
        out_root = get_output_root(path=CONFIG_PATH)
        self.log(f"엑셀 저장 경로 변경: {out_root}")
        return out_root

    def open_output_dir(self) -> None:
        out_root = get_output_root(path=CONFIG_PATH)
        ok, err = validate_output_dir(out_root)
        if not ok:
            QMessageBox.warning(self, "엑셀 저장 경로 오류", f"{err}\n\n저장 폴더를 먼저 지정해 주세요.")
            self.open_output_dir_settings()
            return
        os.startfile(str(out_root))

    def _on_main_start_finished(self) -> None:
        format_date_edit(self.start_edit)
        if self.manage_win is not None and self.manage_win.isVisible() and not self.manage_win.edit_state:
            self.manage_win.refresh_table()

    def set_end_preset(self, months: int) -> None:
        try:
            start = date.fromisoformat(format_date_edit(self.start_edit))
        except ValueError:
            QMessageBox.warning(self, "날짜 확인", "시작일을 YYYY-MM-DD 형식으로 먼저 입력하세요.")
            self.start_edit.setFocus()
            return
        end_iso = add_months(start, months).isoformat()
        self.end_edit.setText(end_iso)
        self.show_toast(f"종료일을 {end_iso}로 설정했습니다.", kind="info", duration_ms=1800)

    def on_single_date_toggle(self, checked: bool) -> None:
        if checked:
            self.start_lbl.setText("한국출발일")
            self.end_lbl.setText("한국도착일")
            self.end_edit.setPlaceholderText("YYYY-MM-DD")
            existing_end = format_date_edit(self.end_edit)
            if existing_end:
                self._end_autofilled = False
            else:
                self._end_autofilled = True
                try:
                    dep = date.fromisoformat(format_date_edit(self.start_edit))
                    self.end_edit.setText((dep + timedelta(3)).isoformat())
                except ValueError:
                    self.end_edit.setText(self.start_edit.text().strip())
            for btn in self.preset_btns:
                btn.setVisible(False)
            self.single_pax_lbl.setVisible(True)
            self.single_pax_edit.setVisible(True)
        else:
            self.start_lbl.setText("시작일")
            self.end_lbl.setText("종료일")
            self.end_edit.setPlaceholderText("빈칸 = 노선 조회종료일")
            if self._end_autofilled:
                self.end_edit.setText("")
                self._end_autofilled = False
            for btn in self.preset_btns:
                btn.setVisible(True)
            self.single_pax_lbl.setVisible(False)
            self.single_pax_edit.setVisible(False)
        self._refresh_run_button()
        self.filter_job_cards()

    def _refresh_run_button(self) -> None:
        if self._running:
            self.run_btn.setText("정지 중..." if self.stop.is_set() else
                                 "▶ 이어서 조회" if self.pause.is_set() else "Ⅱ 일시정지")
            self.run_btn.setObjectName("PrimaryBtn")
            self.run_btn.setEnabled(not self.stop.is_set())
        elif self.single_date_chk.isChecked():
            self.run_btn.setText("▶ 최저가 확인")
            self.run_btn.setObjectName("SuccessBtn")
            self.run_btn.setEnabled(True)
        else:
            self.run_btn.setText("▶ 조회 시작")
            self.run_btn.setObjectName("PrimaryBtn")
            self.run_btn.setEnabled(True)
        self.single_date_chk.setEnabled(not self._running)
        self.baggage_chk.setEnabled(not self._running)
        self.login_btn.setEnabled(not self._running)
        self.stop_btn.setEnabled(self._running and not self.stop.is_set())
        self.run_btn.style().unpolish(self.run_btn)
        self.run_btn.style().polish(self.run_btn)

    def on_run_button_click(self) -> None:
        if self._running:
            if self.stop.is_set():
                return
            if self.pause.is_set():
                self.pause.clear()
                self.log("조회 재개")
            else:
                self.pause.set()
                self.log("일시정지 요청: 현재 조회를 마친 뒤 다음 조회 전에 대기합니다.")
            self._refresh_run_button()
            return
        self.start_run()

    def stop_run(self) -> None:
        if self._running:
            self.stop.set()
            self.pause.clear()
            self.log("정지 요청: 현재 조회를 마친 뒤 저장하고 종료합니다.")
            self._refresh_run_button()

    def show_help(self) -> None:
        self.log("HTML 사용 안내 매뉴얼을 브라우저로 여는 중...")

        def worker() -> None:
            target = resolve_manual_target(MANUAL_URL)
            webbrowser.open(target)

        threading.Thread(target=worker, daemon=True).start()

    def check_for_updates(self, manual: bool = True) -> None:
        if self._update_checking:
            return
        if self._running and manual:
            QMessageBox.information(self, "조회 실행 중", "조회 작업이 끝난 뒤 업데이트를 확인하세요.")
            return
        self._update_checking = True
        if manual:
            self.log(f"현재 버전 {u.APP_VERSION} - GitHub 릴리즈 최신 버전 확인 중...")

        def worker() -> None:
            try:
                rel = u.fetch_available_update(
                    current_version=u.APP_VERSION,
                    cfg=read_config(CONFIG_PATH),
                    timeout=8.0 if manual else 5.0,
                )
                self.update_check_done_signal.emit(manual, rel, "")
            except Exception as exc:
                self.update_check_done_signal.emit(manual, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_done(self, manual: bool, release: object, err: str) -> None:
        self._update_checking = False
        if err:
            if manual:
                self.log(f"업데이트 확인 실패: {err}")
                QMessageBox.warning(self, "업데이트 확인 실패", err)
            return
        if not isinstance(release, dict):
            if manual:
                self.log(f"최신 버전({u.APP_VERSION}) 사용 중")
                QMessageBox.information(self, "업데이트 확인", f"현재 최신 버전({u.APP_VERSION})을 사용 중입니다.")
            return
        if self._running:
            return

        ver = release.get("version", "최신 버전")
        raw_notes = str(release.get("release_notes") or "").strip()
        notes_lines = [ln for ln in raw_notes.splitlines() if "sha256:" not in ln.lower()]
        notes = "\n".join(notes_lines).strip() or "새 버전이 출시되었습니다."
        msg = (
            f"새 버전({ver})이 출시되었습니다. (현재: {u.APP_VERSION})\n\n"
            f"{notes[:500]}\n\n"
            "지금 다운로드하여 업데이트를 적용할까요?"
        )
        if QMessageBox.question(
            self,
            "업데이트 알림",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        ) != QMessageBox.StandardButton.Yes:
            return
        self._start_update_download(release)

    def _start_update_download(self, release: dict) -> None:
        ver = release.get("version", "")
        self.log(f"새 버전 {ver} 설치 파일 다운로드 시작...")
        dlg = QProgressDialog(f"새 버전({ver}) 다운로드 중...", "", 0, 100, self)
        dlg.setWindowTitle("자동 업데이트")
        dlg.setCancelButton(None)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setValue(0)
        dlg.show()
        self._update_dl_dlg = dlg

        def worker() -> None:
            try:
                path = u.download_installer(
                    release,
                    progress_cb=lambda done, tot: self.update_dl_progress_signal.emit(done, tot),
                )
                self.update_dl_done_signal.emit(path, "")
            except Exception as exc:
                self.update_dl_done_signal.emit(None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_dl_progress(self, done: int, total: int) -> None:
        if self._update_dl_dlg is None:
            return
        if total > 0:
            pct = min(100, int(done * 100 / total))
            self._update_dl_dlg.setRange(0, 100)
            self._update_dl_dlg.setValue(pct)
            self._update_dl_dlg.setLabelText(
                f"업데이트 다운로드 중... {done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB ({pct}%)"
            )
        else:
            self._update_dl_dlg.setRange(0, 0)
            self._update_dl_dlg.setLabelText(f"업데이트 다운로드 중... {done / (1024 * 1024):.1f} MB")

    def _on_update_dl_done(self, installer_path: object, err: str) -> None:
        if self._update_dl_dlg is not None:
            self._update_dl_dlg.close()
            self._update_dl_dlg = None
        if err or not isinstance(installer_path, Path):
            self.log(f"업데이트 다운로드 실패: {err}")
            QMessageBox.critical(self, "업데이트 실패", err or "설치 파일 다운로드에 실패했습니다.")
            return
        self.log(f"다운로드 완료: {installer_path} -> 설치 프로그램 실행")
        try:
            target_dir = BASE_DIR if getattr(sys, "frozen", False) else None
            u.launch_installer(installer_path, update_dir=target_dir)
            self.quit_app()
        except Exception as exc:
            QMessageBox.critical(self, "업데이트 실행 실패", str(exc))

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray_icon = self.windowIcon()
        if tray_icon.isNull():
            tray_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        self.tray_icon = QSystemTrayIcon(tray_icon, self)
        self.tray_icon.setToolTip(self.windowTitle())

        self.tray_menu = QMenu(self)
        self.tray_open_action = QAction("열기", self)
        self.tray_open_action.triggered.connect(self.restore_from_tray)
        self.tray_quit_action = QAction("종료", self)
        self.tray_quit_action.triggered.connect(self.quit_app)
        self.tray_menu.addAction(self.tray_open_action)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.tray_quit_action)
        self.tray_menu.setDefaultAction(self.tray_open_action)

        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _can_minimize_to_tray(self) -> bool:
        return self.tray_icon is not None and QSystemTrayIcon.isSystemTrayAvailable()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restore_from_tray()

    def restore_from_tray(self) -> None:
        state = self.windowState()
        if state & Qt.WindowState.WindowMinimized:
            self.setWindowState((state & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        if self.isMaximized():
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if (
            self.room_mgr.is_room_mode()
            and os.environ.get("SABRE_NO_ROOM_SYNC") != "1"
            and "unittest" not in sys.modules
        ):
            self.sync_room_async(silent=True)

    def start_instance_server(self, server_name: str = SINGLE_INSTANCE_KEY) -> bool:
        self._stop_instance_server()
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(server_name):
            QLocalServer.removeServer(server_name)
            if not server.listen(server_name):
                server.deleteLater()
                return False
        server.newConnection.connect(self._on_instance_connection)
        self._instance_server = server
        return True

    def _on_instance_connection(self) -> None:
        if self._instance_server is None:
            return
        while self._instance_server.hasPendingConnections():
            sock = self._instance_server.nextPendingConnection()
            if sock is None:
                continue
            sock.waitForReadyRead(200)
            data = bytes(sock.readAll())
            sock.disconnectFromServer()
            sock.deleteLater()
            if not data or b"SHOW" in data:
                self.restore_from_tray()

    def _stop_instance_server(self) -> None:
        srv = self._instance_server
        self._instance_server = None
        if srv is not None:
            try:
                srv.newConnection.disconnect(self._on_instance_connection)
            except (RuntimeError, TypeError):
                pass
            try:
                srv.close()
                srv.deleteLater()
            except RuntimeError:
                pass

    def _cleanup_tray(self) -> None:
        self._stop_instance_server()
        if self._about_to_quit_connected:
            self._about_to_quit_connected = False
            qapp = QApplication.instance()
            if qapp is not None:
                try:
                    qapp.aboutToQuit.disconnect(self._cleanup_tray)
                except (RuntimeError, TypeError):
                    pass
        tray = self.tray_icon
        self.tray_icon = None
        if tray is not None:
            try:
                tray.activated.disconnect(self._on_tray_activated)
            except (RuntimeError, TypeError):
                pass
            try:
                tray.hide()
                tray.setContextMenu(None)
                tray.deleteLater()
            except RuntimeError:
                pass
        menu = self.tray_menu
        self.tray_menu = None
        if menu is not None:
            try:
                menu.deleteLater()
            except RuntimeError:
                pass

    def quit_app(self) -> None:
        self._force_quit = True
        self.stop.set()
        if hasattr(self, "room_sync_timer"):
            self.room_sync_timer.stop()
        self._release_execution_lock()
        for win in (self.manage_win, self.schedule_win, self.log_win, self.single_result_win, self.room_win, self.history_win):
            if win is not None:
                win.close()
        self._cleanup_tray()
        self.close()
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.quit()

    def closeEvent(self, event) -> None:
        if not self._force_quit and self._can_minimize_to_tray():
            event.ignore()
            if self.tray_icon is not None and not self.tray_icon.isVisible():
                self.tray_icon.show()
            self.hide()
            if not self._tray_notified and "unittest" not in sys.modules and self.tray_icon is not None:
                self._tray_notified = True
                self.tray_icon.showMessage(
                    "항공운임 조회 (SABRE VER.)",
                    "프로그램이 시스템 트레이에서 계속 실행 중입니다.\n아이콘을 클릭하면 창을 다시 열 수 있습니다.",
                    QSystemTrayIcon.MessageIcon.Information,
                    2500,
                )
            return
        self.stop.set()
        if hasattr(self, "room_sync_timer"):
            self.room_sync_timer.stop()
        self._release_execution_lock()
        for win in (self.manage_win, self.schedule_win, self.log_win, self.single_result_win, self.room_win, self.history_win):
            if win is not None and win.isVisible():
                win.close()
        self._cleanup_tray()
        event.accept()

    def refresh_jobs(self) -> None:
        while self.cards_grid.count():
            item = self.cards_grid.takeAt(0)
            w = item.widget()
            if w is not None and w is not getattr(self, "search_empty_card", None):
                w.deleteLater()
        self.group_cards.clear()
        self.job_entries.clear()

        grouped = c.group_routes(self.routes)
        groups = sorted(grouped.keys(), reverse=True)
        for col in range(3):
            self.cards_grid.setColumnStretch(col, 1)
        for idx, group in enumerate(groups):
            card = QFrame()
            card.setObjectName("RouteCard")
            card.setProperty("active", False)
            card_lay = QVBoxLayout(card)
            card_lay.setContentsMargins(12, 10, 12, 10)
            card_lay.setSpacing(6)

            hdr = QHBoxLayout()
            hdr.setSpacing(6)
            g_lbl = QLabel(group)
            g_lbl.setObjectName("CardTitle")
            tbtn = QPushButton("전체선택")
            tbtn.setObjectName("CardToggle")
            tbtn.setProperty("active", False)
            tbtn.clicked.connect(lambda _chk=False, g=group: self.toggle_group_jobs(g))
            hdr.addWidget(g_lbl)
            hdr.addWidget(tbtn)
            hdr.addStretch()
            card_lay.addLayout(hdr)

            for route in grouped[group]:
                for days in route["days"]:
                    cb = QCheckBox(f"{c.flight_pair_label(route)} +{days}")
                    cb.setToolTip(route_path_label(route))
                    cb.stateChanged.connect(self.update_detail_states)
                    card_lay.addWidget(cb)
                    self.job_entries.append((group, cb, route, days))
            card_lay.addStretch()
            self.cards_grid.addWidget(card, idx // 3, idx % 3)
            self.group_cards[group] = (card, tbtn)
        self.filter_job_cards()

    def filter_job_cards(self) -> None:
        query = self.main_search_edit.text() if hasattr(self, "main_search_edit") else ""
        single_mode = hasattr(self, "single_date_chk") and self.single_date_chk.isChecked()
        while self.cards_grid.count():
            self.cards_grid.takeAt(0)
        vis_idx = 0
        for group, (card, _btn) in self.group_cards.items():
            any_vis = False
            seen_single: set[tuple] = set()
            for g, cb, route, days in self.job_entries:
                if g != group:
                    continue
                pair = c.flight_pair_label(route)
                cb.setText(pair if single_mode else f"{pair} +{days}")
                matched = matches_route_query(route, query)
                if matched and single_mode:
                    skey = (route["origin"], route["destination"], c.return_origin(route), route["airline"], route["depFlight"], route["retFlight"],
                            c.route_pax(route), c.route_class(route), c.route_fare_only(route))
                    if skey in seen_single:
                        matched = False
                    else:
                        seen_single.add(skey)
                cb.setHidden(not matched)
                if matched:
                    any_vis = True
            card.setHidden(not any_vis)
            if any_vis:
                self.cards_grid.addWidget(card, vis_idx // 3, vis_idx % 3)
                vis_idx += 1
        if hasattr(self, "search_empty_card"):
            show_empty = vis_idx == 0 and bool(query.strip())
            self.search_empty_card.setVisible(show_empty)
            if show_empty:
                self.search_empty_lbl.setText(f"'{query.strip()}' 검색 결과가 없습니다.")
                self.cards_grid.addWidget(self.search_empty_card, 0, 0, 1, 3)
        for r in range((len(self.group_cards) + 2) // 3 + 1):
            self.cards_grid.setRowStretch(r, 0)
        self.cards_grid.setRowStretch(max(1, (vis_idx + 2) // 3), 1)
        self.update_detail_states()

    def toggle_group_jobs(self, group: str) -> None:
        vals = [cb.isChecked() for g, cb, _, _ in self.job_entries if g == group and not cb.isHidden()]
        self.set_group_jobs(group, not any(vals))

    def set_group_jobs(self, group: str, selected: bool) -> None:
        for g, cb, _, _ in self.job_entries:
            if g == group and not cb.isHidden():
                cb.blockSignals(True)
                cb.setChecked(selected)
                cb.blockSignals(False)
        self.update_detail_states()

    def toggle_all_jobs(self) -> None:
        any_checked = any(cb.isChecked() for _, cb, _, _ in self.job_entries if not cb.isHidden())
        self.set_all_jobs(not any_checked)

    def set_all_jobs(self, selected: bool) -> None:
        for _, cb, _, _ in self.job_entries:
            if not cb.isHidden():
                cb.blockSignals(True)
                cb.setChecked(selected)
                cb.blockSignals(False)
        self.update_detail_states()

    def selected_jobs(self) -> list[tuple[dict, int]]:
        return [(r, d) for _, cb, r, d in self.job_entries if cb.isChecked()]

    def update_detail_states(self) -> None:
        for group, (card, btn) in self.group_cards.items():
            active = any(cb.isChecked() for g, cb, _, _ in self.job_entries if g == group and not cb.isHidden())
            btn.setText("전체해제" if active else "전체선택")
            for widget in (card, btn):
                if widget.property("active") != active:
                    widget.setProperty("active", active)
                    widget.style().unpolish(widget)
                    widget.style().polish(widget)
        any_vis_checked = any(cb.isChecked() for _, cb, _, _ in self.job_entries if not cb.isHidden())
        self.all_toggle_btn.setText("전체 해제" if any_vis_checked else "전체 선택")

    def _sync_schedules_with_routes(self, backend: sched.TaskSchedulerBackend | None = None) -> dict | None:
        schedules_path = ROUTES_PATH.parent / "sabre-schedules.json"
        if not schedules_path.exists():
            return None
        current = sched.load_schedules(schedules_path)
        updated, diff = sched.sync_routes_into_schedules(self.routes, current)
        if not diff.get("changed"):
            return diff
        be = backend or sched.TaskSchedulerBackend()
        spec = sched.resolve_runner_spec(schedules_path.parent, task_folder=be.task_folder)
        res = sched.save_and_sync_schedules(updated, schedules_path=schedules_path, backend=be, runner_spec=spec)
        if res.get("ok"):
            parts = []
            if diff["added"]:
                parts.append("추가 편입 " + ", ".join(
                    f"{x['group']}→{sched.DAY_BY_ID[x['day']]['short_ko']}" for x in diff["added"]
                ))
            if diff["removed"]:
                parts.append("삭제 정리 " + ", ".join(x["group"] for x in diff["removed"]))
            self.log("주간 예약 자동 반영: " + " / ".join(parts))
        else:
            self.log(f"주간 예약 자동 반영 실패: {res.get('error', '')}")
        return diff

    def push_route_undo(self, label: str, before_routes: list[dict] | None = None) -> None:
        snap = deepcopy(self.routes if before_routes is None else before_routes)
        self._route_undo_stack.append((str(label or "노선 변경"), snap))
        if len(self._route_undo_stack) > 50:
            del self._route_undo_stack[0]

    def can_undo_routes(self) -> bool:
        return bool(self._route_undo_stack)

    def peek_route_undo_label(self) -> str:
        return self._route_undo_stack[-1][0] if self._route_undo_stack else ""

    def undo_routes(self) -> str | None:
        if not self._route_undo_stack:
            return None
        label, snap = self._route_undo_stack.pop()
        prev = deepcopy(self.routes)
        self.routes = deepcopy(snap)
        ok = self.save_routes_and_refresh(
            action="undo",
            action_label=f"되돌리기 ({label})",
            before_routes=prev,
        )
        if not ok:
            self.routes = prev
            self._save_routes_file()
            self._route_undo_stack.append((label, snap))
            return None
        self.log(f"노선 되돌리기 완료: {label} ({len(self.routes)}개 노선)")
        return label

    def _refresh_room_ui(self) -> None:
        st = self.room_mgr.get_status()
        active = st.get("activeRoom")
        if st.get("mode") == "room" and active:
            self.room_btn.setText(f"🏠 {active['roomName']} · {active['memberName']}")
            self.room_sync_btn.setVisible(True)
            self.room_history_action.setEnabled(True)
        else:
            self.room_btn.setText("🏠 공유방")
            self.room_sync_btn.setVisible(False)
            self.room_history_action.setEnabled(False)
        if self.manage_win is not None and self.manage_win.isVisible() and hasattr(self.manage_win, "refresh_room_badge"):
            self.manage_win.refresh_room_badge()

    def apply_room_routes_change(self, routes: list[dict], *, log_msg: str = "") -> None:
        self.routes = deepcopy(routes)
        self._route_undo_stack.clear()
        self._save_routes_file()
        diff = self._sync_schedules_with_routes()
        if self.manage_win is not None and self.manage_win.isVisible():
            self.manage_win.refresh_table()
        if self.schedule_win is not None and self.schedule_win.isVisible():
            if diff and diff.get("changed"):
                self.schedule_win.reload_all()
            else:
                self.schedule_win.refresh_routes()
        self.refresh_jobs()
        self._refresh_room_ui()
        if log_msg:
            self.log(log_msg)

    def open_room_dialog(self) -> None:
        if self.room_win is not None and self.room_win.isVisible():
            self.room_win.refresh_state()
            self.room_win.showNormal()
            self.room_win.raise_()
            self.room_win.activateWindow()
            return
        self.room_win = RoomDialog(self)
        self.room_win.exec()
        self._refresh_room_ui()

    def open_room_history_dialog(self, parent: QWidget | None = None) -> None:
        if not self.room_mgr.is_room_mode():
            QMessageBox.information(parent or self, "안내", "공유방에 입장한 상태에서만 변경 이력을 조회할 수 있습니다.")
            return
        if self.history_win is not None and self.history_win.isVisible():
            self.history_win.load_logs()
            self.history_win.showNormal()
            self.history_win.raise_()
            self.history_win.activateWindow()
            return
        self.history_win = RoomHistoryDialog(self, parent=parent or self)
        self.history_win.show()

    def sync_room_now(self, *, parent: QWidget | None = None, show_up_to_date: bool = False) -> bool:
        if not self.room_mgr.is_room_mode():
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            res = self.room_mgr.sync_pull(timeout=8.0)
        except rm.RoomAccessRevoked as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(parent or self, "입장 코드 만료", str(exc))
            self.open_room_dialog()
            return False
        except Exception as exc:
            QApplication.restoreOverrideCursor()
            self.log(f"공유방 동기화 실패: {exc}")
            QMessageBox.warning(parent or self, "동기화 실패", str(exc))
            return False
        finally:
            if QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()

        if res.get("changed"):
            self.apply_room_routes_change(
                res["routes"],
                log_msg=f"공유방 최신 노선 동기화 완료 (v{res['rev']} · {res.get('updatedBy') or ''})",
            )
            if show_up_to_date:
                QMessageBox.information(parent or self, "동기화 완료", f"최신 노선 목록(v{res['rev']}, {len(res['routes'])}개)을 불러왔습니다.")
        else:
            self._refresh_room_ui()
            if show_up_to_date:
                QMessageBox.information(parent or self, "동기화 확인", f"이미 최신 상태입니다 (v{res.get('rev', 1)}).")
        return True

    def sync_room_async(self, *, silent: bool = True) -> None:
        if self._room_sync_inflight or not self.room_mgr.is_room_mode():
            return
        self._room_sync_inflight = True

        def worker() -> None:
            try:
                res = self.room_mgr.sync_pull(timeout=6.0)
                self.room_sync_done_signal.emit(res, "", silent)
            except Exception as exc:
                self.room_sync_done_signal.emit(None, str(exc), silent)

        threading.Thread(target=worker, daemon=True).start()

    def _on_room_sync_done(self, res: object, err: str, silent: bool) -> None:
        self._room_sync_inflight = False
        if err:
            if not silent:
                QMessageBox.warning(self, "동기화 실패", err)
            return
        if not isinstance(res, dict):
            return
        if res.get("changed"):
            if self.manage_win is not None and self.manage_win.isVisible() and self.manage_win.edit_state:
                self._refresh_room_ui()
                self.log(f"공유방 새 변경 감지(v{res.get('rev')}) - 행 편집 완료 후 동기화하세요.")
                return
            self.apply_room_routes_change(
                res["routes"],
                log_msg=f"공유방 자동 동기화 반영 (v{res.get('rev')} · {res.get('updatedBy') or ''})",
            )
        else:
            self._refresh_room_ui()

    def _on_room_sync_timer(self) -> None:
        if self._running or not self.room_mgr.is_room_mode():
            return
        if not (self.isVisible() or (self.manage_win is not None and self.manage_win.isVisible())):
            return
        self.sync_room_async(silent=True)

    def save_routes_and_refresh(
        self,
        *,
        action: str = "edit",
        action_label: str = "노선 수정",
        before_routes: list[dict] | None = None,
        admin_pin: str | None = None,
        force_replace: bool = False,
        extra_note: str = "",
    ) -> bool:
        if self.room_mgr.is_room_mode():
            prev = deepcopy(before_routes) if before_routes is not None else (
                deepcopy(self._route_undo_stack[-1][1]) if self._route_undo_stack else deepcopy(self.routes)
            )
            try:
                res = self.room_mgr.push_change(
                    prev,
                    self.routes,
                    action=action,
                    action_label=action_label,
                    pin=admin_pin,
                    force_replace=force_replace,
                    extra_note=extra_note,
                )
                self.routes = res["routes"]
                if res.get("merged"):
                    self.log(f"공유방 동시 편집 자동 병합 완료 (v{res['rev']})")
                elif res.get("log"):
                    self.log(f"공유방 저장 완료 (v{res['rev']}): {res['log']['summary']}")
            except rm.RoomPinError as exc:
                QMessageBox.warning(self, "방장 PIN 오류", str(exc))
                return False
            except rm.RoomAccessRevoked as exc:
                self._save_routes_file()
                QMessageBox.warning(self, "입장 코드 만료", str(exc))
                self.open_room_dialog()
                return False
            except rm.RoomMergeConflict as exc:
                box = QMessageBox(self)
                box.setWindowTitle("동시 편집 충돌")
                box.setIcon(QMessageBox.Icon.Warning)
                box.setText(f"{exc}\n\n어떤 내용으로 반영할까요?")
                btn_mine = box.addButton("내 수정으로 덮어쓰기", QMessageBox.ButtonRole.AcceptRole)
                btn_srv = box.addButton("서버 최신본 적용", QMessageBox.ButtonRole.DestructiveRole)
                box.addButton("취소 (로컬만 임시 보관)", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                clicked = box.clickedButton()
                if clicked is btn_mine:
                    return self.save_routes_and_refresh(
                        action=action,
                        action_label=action_label,
                        before_routes=prev,
                        admin_pin=admin_pin,
                        force_replace=True,
                        extra_note=extra_note or "충돌 시 내 수정 우선 덮어쓰기",
                    )
                if clicked is btn_srv:
                    self.apply_room_routes_change(exc.remote_routes, log_msg=f"동시 편집 충돌: 서버 최신본(v{exc.remote_rev}) 적용")
                    return True
                self._save_routes_file()
                return False
            except Exception as exc:
                self.log(f"공유방 서버 반영 실패 (로컬에 임시 저장됨): {exc}")
                QMessageBox.warning(
                    self,
                    "서버 동기화 실패",
                    f"공유방 서버에 반영하지 못해 이 PC 로컬에만 임시 저장되었습니다.\n\n사유: {exc}",
                )

        self._save_routes_file()
        diff = self._sync_schedules_with_routes()
        if self.manage_win is not None and self.manage_win.isVisible():
            self.manage_win.refresh_table()
        if self.schedule_win is not None and self.schedule_win.isVisible():
            if diff and diff.get("changed"):
                self.schedule_win.reload_all()
            else:
                self.schedule_win.refresh_routes()
        self.refresh_jobs()
        self._refresh_room_ui()
        return True

    def _logs_dir(self) -> Path:
        return Path(CONFIG_PATH).parent / "logs"

    def _acquire_execution_lock(self) -> bool:
        if self._exec_lock is not None:
            return True
        logs_dir = self._logs_dir()
        lock = c.try_acquire_execution_lock(logs_dir, source="gui")
        if lock is None:
            owner = c.read_execution_owner(logs_dir) or {}
            src = owner.get("source") or "다른 조회"
            pid = owner.get("pid") or "?"
            QMessageBox.warning(
                self,
                "중복 실행 방지",
                f"이미 다른 조회 작업이 실행 중입니다.\n(실행 주체: {src}, PID: {pid})\n\n완료 후 다시 시도해 주세요.",
            )
            return False
        lock_p = logs_dir / "batch.lock"
        if lock_p.exists():
            try:
                bdata = json.loads(lock_p.read_text(encoding="utf-8"))
                bpid = int(bdata.get("pid") or 0)
                is_kernel = bool(bdata.get("kernelLock"))
            except (OSError, ValueError):
                bpid, is_kernel = 0, False
            if not is_kernel:
                if bpid > 0 and c.pid_alive(bpid):
                    lock.release()
                    QMessageBox.warning(
                        self,
                        "중복 실행 방지",
                        f"기존 CLI 조회가 실행 중입니다 (PID: {bpid}). 완료 후 다시 시도해 주세요.",
                    )
                    return False
                lock.release()
                QMessageBox.warning(
                    self,
                    "잠금 확인 필요",
                    "이전 구버전/비정상 종료 잠금(logs/batch.lock)이 남아 있습니다.\n실행 중인 조회가 없음을 확인한 뒤 수동 정리해 주세요.",
                )
                return False
        self._exec_lock = lock
        return True

    def _release_execution_lock(self) -> None:
        if self._exec_lock is not None:
            self._exec_lock.release()
            self._exec_lock = None

    def load_cfg(self) -> dict:
        cfg = read_config(CONFIG_PATH)
        if self.session_cfg:
            cfg = {**cfg, **self.session_cfg}
        cfg["outputRoot"] = str(get_output_root(cfg, CONFIG_PATH))
        cfg["_profile_dir"] = str(BASE_DIR / ".chrome-sabre-profile")
        return cfg

    def login(self) -> None:
        saved = read_config(CONFIG_PATH)
        if not has_saved_login(saved):
            dlg = LoginDialog(self)
            if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_data:
                return
            self._apply_login_result(dlg.result_data)
        cfg = self.load_cfg()
        self.stop.clear()
        self.login_btn.setEnabled(False)
        threading.Thread(target=self._login_worker, args=(cfg,), daemon=True).start()

    def _login_worker(self, cfg: dict) -> None:
        auth_failed = False

        def login_log(msg: str, progress=None) -> None:
            nonlocal auth_failed
            if "아이디/비밀번호 오류" in msg:
                auth_failed = True
            self.log(msg, progress)

        try:
            ok = t.launch_and_login(cfg, login_log, self.stop)
            if not ok and auth_failed:
                self.session_cfg = None
                clear_remembered_login(CONFIG_PATH)
                self.log("저장된 로그인 기억을 해제했습니다. 다시 [브라우저 실행/로그인]을 눌러 정보를 확인하세요.")
        finally:
            self.login_done_signal.emit()

    def start_run(self) -> None:
        if (
            self.room_mgr.is_room_mode()
            and os.environ.get("SABRE_NO_ROOM_SYNC") != "1"
            and "unittest" not in sys.modules
        ):
            try:
                res = self.room_mgr.sync_pull(timeout=3.5)
                if res.get("changed"):
                    self.apply_room_routes_change(
                        res["routes"],
                        log_msg=f"조회 시작 전 공유방 최신 노선 반영 (v{res['rev']})",
                    )
            except Exception as exc:
                self.log(f"공유방 사전 동기화 건너뜀 (로컬 캐시 사용): {exc}")
        jobs = self.selected_jobs()
        if not jobs:
            QMessageBox.information(self, "안내", "조회할 노선그룹 · 항공일수를 선택하세요.")
            return
        try:
            start_txt = format_date_edit(self.start_edit)
            end_txt = format_date_edit(self.end_edit)
            start = date.fromisoformat(start_txt)
            end = date.fromisoformat(end_txt) if end_txt else None
        except ValueError:
            QMessageBox.critical(self, "날짜 오류", "날짜는 YYYY-MM-DD 형식으로 입력하세요.")
            return
        self._run_include_baggage = self.baggage_chk.isChecked()
        if self.single_date_chk.isChecked():
            if end is None:
                QMessageBox.warning(self, "날짜 확인", "한국도착일을 YYYY-MM-DD 형식으로 입력하세요.")
                self.end_edit.setFocus()
                return
            if end < start:
                QMessageBox.warning(self, "날짜 확인", f"한국도착일({end})이 한국출발일({start})보다 빠릅니다.")
                self.end_edit.setFocus()
                return
            pax_raw = self.single_pax_edit.text().strip()
            if not pax_raw.isdigit() or not (1 <= int(pax_raw) <= 9):
                QMessageBox.warning(self, "인원 확인", "조회 인원은 1~9 사이의 숫자로 입력하세요.")
                self.single_pax_edit.setFocus()
                return
            single_pax = int(pax_raw)
            # 한날짜 왕복 조회는 입력된 한국출발/도착일을 쓰므로 동일 편명의 중복 항공일수(+2/+3)는 1회만 조회한다.
            seen_routes: set[tuple] = set()
            planned = []
            span_days = (end - start).days
            for r, _d in jobs:
                key = (c.route_group(r), r["origin"], r["destination"], c.return_origin(r), r["airline"],
                       r["depFlight"], r["retFlight"], c.route_class(r), c.route_fare_only(r))
                if key not in seen_routes:
                    seen_routes.add(key)
                    planned.append(({**r, "pax": single_pax}, span_days, start, end))
            if not self._acquire_execution_lock():
                return
            self._begin_running()
            threading.Thread(target=self.single_date_worker, args=(planned, start, end, single_pax), daemon=True).start()
            return
        planned, issues = c.plan_jobs(jobs, start, end)
        if issues and not planned:
            QMessageBox.warning(
                self,
                "조회 기간 확인",
                "조회 가능한 노선이 없습니다.\n\n" + "\n".join(issues),
            )
            return
        if issues:
            ans = QMessageBox.question(
                self,
                "조회 기간 확인",
                "아래 노선은 조회 기간 조건에 맞지 않아 제외됩니다.\n\n"
                + "\n".join(issues)
                + f"\n\n나머지 {len(planned)}개 항목만 조회를 진행할까요?",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        if self._ensure_valid_output_root() is None:
            return
        if not self._acquire_execution_lock():
            return
        self._begin_running()
        threading.Thread(target=self.worker, args=(planned,), daemon=True).start()

    def _begin_running(self) -> None:
        self._clear_logs()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress_lbl.setText("0%")
        self.stop.clear()
        self.pause.clear()
        self._running = True
        self._refresh_run_button()

    def single_date_worker(
        self, planned: list[tuple[dict, int, date, date]], dep_date: date, arr_date: date,
        pax: int = 1, include_baggage: bool | None = None,
    ) -> None:
        cfg = self.load_cfg()
        use_bag = getattr(self, "_run_include_baggage", False) if include_baggage is None else include_baggage
        bag_tag = " · 수화물포함" if use_bag else ""
        self.log(
            f"단건 일정 조회 시작: {dep_date.isoformat()} ~ {arr_date.isoformat()} ({pax}명{bag_tag}, {len(planned)}개 편명)",
            (0, max(1, len(planned))),
        )
        try:
            records = t.run_single_date(
                planned, self.log, self.stop, background=True, cfg=cfg, include_baggage=use_bag,
                pause=self.pause,
            )
        except (t.SessionExpired, RuntimeError) as exc:
            self.log(f"중단: {exc}")
            self.single_date_done_signal.emit("단건 일정 조회 오류", f"조회 중단: {exc}", None)
            self.run_done_signal.emit()
            return
        except Exception as exc:
            self.log(f"실패: {exc}")
            self.single_date_done_signal.emit("단건 일정 조회 오류", f"조회 실패: {exc}", None)
            self.run_done_signal.emit()
            return
        if self.stop.is_set():
            self.log("단건 일정 조회 정지됨")
        elif records:
            body = c.build_single_date_popup_text(records, dep_date, arr_date)
            lowest_plans = c.build_lowest_booking_plans_by_group(records, dep_date, arr_date)
            self.log(f"단건 일정 조회 완료 ({dep_date.isoformat()} ~ {arr_date.isoformat()}, {pax}명{bag_tag})")
            self.single_date_done_signal.emit(
                f"최저가 확인 ({dep_date.isoformat()} ~ {arr_date.isoformat()} · {pax}명{bag_tag})",
                body,
                lowest_plans,
            )
        self.run_done_signal.emit()

    def _show_single_date_result(self, title: str, body: str, lowest_plan_or_plans: dict | list[dict] | None = None) -> None:
        self._last_single_result = (title, body)
        if isinstance(lowest_plan_or_plans, list):
            plans = list(lowest_plan_or_plans)
        elif isinstance(lowest_plan_or_plans, dict):
            plans = [lowest_plan_or_plans]
        else:
            plans = []
        self._last_single_plans = plans
        self._last_single_plan = plans[0] if plans else None
        if self.log_win is not None:
            self.log_win.set_replay_enabled(True)
        if self.single_result_win is not None:
            self.single_result_win.close()
        self.single_result_win = SingleDateResultDialog(
            self, title, body, lowest_plans=plans, on_reserve=self.start_reserve_lowest
        )
        self.single_result_win.show()
        self.single_result_win.raise_()
        self.single_result_win.activateWindow()

    def reopen_last_single_result(self) -> None:
        if self._last_single_result is None:
            return
        title, body = self._last_single_result
        self._show_single_date_result(title, body, self._last_single_plans or self._last_single_plan)

    def start_reserve_lowest(self, plan: dict, name_entry: str = "") -> None:
        if self._running or self._reserving:
            QMessageBox.information(self, "알림", "현재 다른 조회 또는 예약 입력 작업이 진행 중입니다.")
            return
        logs_dir = self._logs_dir()
        lock = c.try_acquire_execution_lock(logs_dir, source="gui_reserve")
        if lock is None:
            owner = c.read_execution_owner(logs_dir)
            src = (owner or {}).get("source") or "다른 작업"
            QMessageBox.warning(
                self,
                "실행 중",
                f"현재 다른 Sabre 작업({src})이 실행 중입니다.\n단일 실행 원칙상 완료 후 다시 시도하세요.",
            )
            return
        self._reserving = True
        if self.single_result_win is not None:
            self.single_result_win.reserve_btn.setEnabled(False)
            self.single_result_win.reserve_btn.setText("예약 입력 중...")

        try:
            cfg = self.load_cfg()

            def _worker() -> None:
                try:
                    res = t.book_segments_and_names(
                        plan,
                        name_entry,
                        log=self.log,
                        stop=self.stop,
                        background=False,
                        cfg=cfg,
                    )
                    mode_txt = "출발·귀국 세그 + 명단 입력 완료" if res.get("namesEntered") else "출발·귀국 세그 입력 완료 (명단없음)"
                    msg = (
                        f"{mode_txt}\n\n"
                        f"노선: {res['routeGroup']} · {res['flightPair']}\n"
                        f"{route_path_label(plan)}\n"
                        f"출발: {res['depDate']} ({res['depClass']} 클래스)\n"
                        f"귀국: {res['retDate']} ({res['retClass']} 클래스)\n"
                        f"인원: {res['pax']}명\n\n"
                        "Sabre 화면에 세그가 입력된 상태로 유지됩니다. 나머지 정보 확인 후 직접 저장하세요."
                    )
                    self.reserve_done_signal.emit(True, "최저가 예약 입력 완료", msg)
                except Exception as exc:
                    self.log(f"최저가 예약 입력 실패: {exc}")
                    self.reserve_done_signal.emit(False, "최저가 예약 입력 실패", str(exc))
                finally:
                    lock.release()

            threading.Thread(target=_worker, daemon=True).start()
        except Exception as exc:
            lock.release()
            self._reserving = False
            if self.single_result_win is not None:
                self.single_result_win.reserve_btn.setText("최저가 조회 노선으로 예약 하기")
                self.single_result_win.reserve_btn.setEnabled(bool(self._last_single_plan))
            self.log(f"최저가 예약 입력 시작 실패: {exc}")
            QMessageBox.warning(self, "최저가 예약 입력 실패", str(exc))

    def _on_reserve_done(self, ok: bool, title: str, message: str) -> None:
        self._reserving = False
        if self.single_result_win is not None:
            self.single_result_win.reserve_btn.setText("최저가 조회 노선으로 예약 하기")
            self.single_result_win.reserve_btn.setEnabled(bool(self._last_single_plan))
        if ok:
            QMessageBox.information(self, title, message)
        else:
            QMessageBox.warning(self, title, message)

    def worker(self, planned: list[tuple[dict, int, date, date]], include_baggage: bool | None = None) -> None:
        done, failed, today = [], [], date.today()
        cfg = self.load_cfg()
        out_root = cfg.get("outputRoot")
        use_bag = getattr(self, "_run_include_baggage", False) if include_baggage is None else include_baggage
        # 같은 노선그룹끼리 묶어 순차 실행하고 그룹 완료 즉시 최저가 통합 엑셀을 생성한다.
        by_group: dict[str, list[tuple[dict, int, date, date]]] = {}
        for item in planned:
            by_group.setdefault(c.route_group(item[0]), []).append(item)
        total_days = max(1, sum((end - job_start).days + 1 for _, _, job_start, end in planned))
        done_days = 0
        bag_tag = " · 수화물포함" if use_bag else ""
        self.log(f"전체 조회 시작: {len(planned)}개 항목 / 총 {total_days}일{bag_tag}", (0, total_days))
        aborted = False
        seq = 0
        for grp, grp_items in by_group.items():
            is_multi = len(grp_items) >= 2
            grp_done: list[tuple[dict, int, Path]] = []
            for route, days, job_start, end in grp_items:
                if t.wait_for_resume(self.stop, self.pause):
                    aborted = True
                    break
                seq += 1
                day_cnt = (end - job_start).days + 1
                name = f"{c.route_region(route)} {c.flight_pair_label(route)} +{days}"
                base_days = done_days

                def job_log(msg: str, progress=None, _base=base_days) -> None:
                    if progress:
                        self.log(msg, (_base + progress[0], total_days))
                    else:
                        self.log(msg)

                self.log(f"시작: {name} ({job_start} ~ {end})")
                job_out = c.temp_job_path(route, days, job_start, today, seq=seq, root=out_root) if is_multi else None
                try:
                    path = t.run_job(
                        route, days, job_start, end, today, job_log, self.stop,
                        background=True, cfg=cfg, out_path=job_out, include_baggage=use_bag,
                        pause=self.pause,
                    )
                except (t.SessionExpired, RuntimeError) as exc:
                    failed.append(f"{name}: {exc}")
                    self.log(f"중단: {exc}")
                    aborted = True
                    break
                except Exception as exc:
                    failed.append(f"{name}: {exc}")
                    self.log(f"실패: {name} {exc}")
                    done_days += day_cnt
                    continue
                done_days += day_cnt
                if path:
                    grp_done.append((route, days, path))
                    self.log(f"완료: {name}" if is_multi else f"완료: {path}", (done_days, total_days))
                else:
                    failed.append(f"{name}: 정지됨")
                    aborted = True
                    break
            if len(grp_done) >= 2:
                for sum_path in c.save_group_summaries({grp: grp_done}, today, root=out_root):
                    done.append(str(sum_path))
                    self.log(f"그룹 최저가 통합 완료: {sum_path}")
            elif len(grp_done) == 1:
                r0, d0, p0 = grp_done[0]
                if is_multi:
                    final_p = c.output_path(r0, d0, today, root=out_root)
                    final_p.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(p0, final_p)
                    p0 = final_p
                done.append(str(p0))
            if aborted:
                break
        tmp_dir = (Path(str(out_root).strip()) if str(out_root or "").strip() else c.OUTPUT_ROOT) / ".tmp_work"
        if tmp_dir.exists() and not any(tmp_dir.iterdir()):
            tmp_dir.rmdir()
        self.log("완료 파일\n" + ("\n".join(done) or "없음"))
        if failed:
            self.log("미완료\n" + "\n".join(failed))
        self.run_done_signal.emit()

    def reset_buttons(self) -> None:
        self._running = False
        self.pause.clear()
        self._release_execution_lock()
        self._refresh_run_button()

    def log(self, msg: str, progress=None) -> None:
        self.log_signal.emit(msg, progress)

    def _on_log(self, msg: str, progress=None) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}\n"
        self.log_lines.append(line)
        first = line.strip().splitlines()[0] if line.strip() else ""
        if first:
            self.status_lbl.setText(first)
        if self.log_win is not None and self.log_win.isVisible():
            self.log_win.append_line(line)
        if progress:
            cur, tot = progress
            tot = max(1, int(tot))
            cur = max(0, min(int(cur), tot))
            self.progress.setMaximum(tot)
            self.progress.setValue(cur)
            self.progress_lbl.setText(f"{cur}/{tot} ({int(cur * 100 / tot)}%)")

    def open_log_window(self) -> None:
        if self.log_win is not None and self.log_win.isVisible():
            self.log_win.set_replay_enabled(self._last_single_result is not None)
            self.log_win.showNormal()
            self.log_win.raise_()
            self.log_win.activateWindow()
            return
        self.log_win = LogWindow(
            self,
            self.log_lines,
            self._clear_logs,
            on_replay=self.reopen_last_single_result,
            replay_enabled=self._last_single_result is not None,
        )
        self.log_win.show()

    def _clear_logs(self) -> None:
        self.log_lines.clear()
        if self.log_win is not None and self.log_win.isVisible():
            self.log_win.text_box.clear()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--run-schedule" in args:
        idx = args.index("--run-schedule")
        if idx + 1 >= len(args) or not args[idx + 1].strip():
            return 1
        try:
            code, _payload = sched.run_scheduled_day(args[idx + 1], trigger="task_scheduler")
            return int(code)
        except Exception:
            return 1

    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("NaeilTour.SabreAutoLookup")
        except Exception:
            pass
    app = QApplication(sys.argv)
    if notify_existing_instance():
        return 0
    app.setQuitOnLastWindowClosed(not QSystemTrayIcon.isSystemTrayAvailable())
    apply_theme(app)
    icon = load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    win = App()
    win.start_instance_server()
    win.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
