# 항공운임 조회 (SABRE VER.)

Sabre Red Web(`srw.sabre.com`)에서 실시간 `WPNCB` 왕복 최저가 기본운임(`KRW`)을 백그라운드로 수집해 날짜별 엑셀(`.xlsx`)로 저장하는 Windows 자동화 프로그램입니다.

> **사용 안내 매뉴얼 (이미지 가이드)**: [온라인 매뉴얼 보기 (GitHub Pages)](https://kaknakiak.github.io/sabre-auto-lookup/) · 로컬 파일: [index.html](index.html)

## 핵심 특징

- **v1.0.27** — 오픈조 기간 조회와 세션 복구 후 운임 계산에 단건과 같은 `WPNCB`를 사용합니다. 일반 왕복 기간 조회는 `WPNC`를 유지합니다. 이전 버전에서 조회불가 또는 예약마감으로 표시된 오픈조 일정은 업데이트 후 다시 조회하세요.

- **v1.0.26** — `귀국 출발지` 선택 입력으로 마카오 IN·홍콩 OUT 등 오픈조 조회를 지원합니다. 비우면 기존 동일 도시 왕복으로 조회합니다. 기간·단건·예약 실행·최저가 예약 입력과 CLI/CSV/팀 공유에 동일하게 적용합니다.

- **v1.0.25** — 조회 노선 관리에서 노선그룹 오른쪽의 예약 조회 체크박스로 바로 변경할 수 있습니다. 단일 전용 그룹은 회색으로 표시됩니다.
- **v1.0.24** — 조회 노선 관리와 주간 예약 실행 편성에 `예약 조회 포함` 추가. 단일 전용 그룹은 예약 배정·예약 실행에서 제외하고 수동 조회에는 유지합니다.
- **v1.0.23** — `최저가 조회 노선으로 예약 하기` 팝업(`ReserveLowestDialog`) UI 정리: 다중 노선그룹 조회 시 드롭다운 아래에 동일한 노선·운임 정보가 볼드로 중복 표시되던 라벨을 제거(단일 노선그룹은 유지)하고 팝업 가로 폭을 `600px → 660px`로 확장해 드롭다운 우측 운임 끝자리 잘림 방지.
- **v1.0.22** — Okta 2단계 재시도 시 저장된 비밀번호가 초기화되던 오탐 버그 수정: `force_relogin=True`일 때 기존 `accounts.havail.sabre.com` 탭도 `LOGIN_URL`로 강제 새로 이동해 만료된 Okta 세션 재사용을 차단하고, `Send Push` 클릭 이후 또는 제출 전 잔여 화면의 `"Authentication failed"`를 비밀번호 오류로 단정해 `clear_remembered_login()`을 호출하지 않도록 개선.
- **v1.0.21** — 고베(`UKB` → `OSA`) 등 멀티공항 `WPNC` 왕복 운임 파싱 일반화 및 시계 점프 가드 보완: `CITY` 사전에 없는 신규 멀티공항 노선도 세그 없는 `WPNC` 응답의 2구간 운임표(`출발도시 → 도착도시 → 출발도시`, 항공사, 출·귀국일), 왕복 운임계산식, 탑승 인원(`ADT-XX`)이 모두 일치하면 정상 운임으로 파싱하도록 개선(`UKB` 매핑 추가 포함). 또한 미래 타임스탬프 잔여 `Kernel-General Event ID 1` 이벤트가 최근 시계 복구 상쇄를 가리지 않도록 시계 점프 가드 시간 구간 필터 보완.
- **v1.0.20** — 단건 일정 조회 최저가 비교·정렬 기준을 총액(`TOTAL KRW`, 기본운임+택스)으로 통일: 노선별 `운임기준`(`FARE KRW`/`TOTAL KRW`) 설정과 무관하게 단건 일정 조회 결과 팝업(`★ 최저가`·`[그 외 조회 결과]`), 예약 입력 요약 금액, 진행 로그 및 CLI JSON(`lowest`/`lowestByGroup`) 모두 총액 기준으로 선별·정렬(기간 조회·엑셀 저장의 노선별 `fareOnly` 동작 유지).
- **v1.0.19** — 주간 예약 실행 시스템 시계 점프 방어 가드 추가 및 단건 일정 조회 결과 팝업 `전체 복사` 시각 피드백 추가: Windows 작업 스케줄러 트리거(`--run-schedule`) 진입 시 2초 안정화 대기·단조시계 급변 감지·예약 요일/시각 허용 범위(`-2분~+20분`) 검증·미복구 `Kernel-General Event ID 1` 시계 변경 감지로 외부 프로그램(예: 사내 소프트폰 +9시간 점프)의 조기 오발동을 차단(`skipped_clock_jump` 기록, 당일 `batch_*.json` 보존, CLI `--schedule-run <day> --guard-clock` 지원). 단건 조회 결과 팝업 `전체 복사` 클릭 시 버튼이 1.8초간 초록색 `✓ 복사됨`으로 전환되고 `클립보드에 복사되었습니다` 안내를 표시한 뒤 자동 복구.
- **v1.0.18** — 단건 일정 조회 최저가 노선 예약 입력 추가: 결과 팝업의 `[최저가 조회 노선으로 예약 하기]` 버튼으로 최저가 조회된 출발·귀국 클래스와 조회 인원 그대로 출발·귀국 세그(+ 선택적 Sabre 명단 엔트리 `-성/이름 호칭§...`)까지 포그라운드 Sabre 화면에 직접 입력(`명단 입력`/`명단없음`, 다중 노선그룹 조회 시 예약할 그룹 선택 드롭다운, 예약 저장·발권 `E/ER/ET/RF` 차단 및 마지막 `I` 미전송으로 작업 상태 유지). CLI `--single-date` / `--pax` / `--reserve-lowest` / `--reserve-group` / `--names` 동등 지원 및 UI 에코·Long Sell `*I` 검증 보강.
- **v1.0.17** — 팀 노선 공유방(Firebase) 추가: 부서/방 이름만으로 간편 입장, 방 생성 시 현재 로컬 노선 자동 업로드, 3-way 병합, 방장 PIN 보호, 변경 이력·시점 복원 및 CLI/GUI 동기화(`sabre_room.py` / `sabre_room_ui.py`). 전용 Firebase 프로젝트(`sabre-lookup-nt2026`, `asia-northeast3`) 내장, 라이브 스모크 23개 및 자동 테스트 63/63 통과.
- **v1.0.16** — 주간 예약 실행 편성(`ScheduleWindow`) 상단 2줄(`수화물포함조회` 오른쪽)에 노선 그룹 실시간 검색 바(`group_search_edit`, 지우기 버튼 포함) 추가: 전체·미배정·요일별 보기에서 노선그룹·지역명·공항·항공사·편명 기준 즉시 필터링. 자동 테스트 58/58 통과.
- **v1.0.15** — 주간 예약 실행 편성(`ScheduleWindow`) UI·자동화 전면 개편(전 요일 공통 조건 일괄 적용, 배정 요일 전체 선택/해제, `노선 자동 배정`, 초록/빨강 `● 활성화`/`● 비활성화` 마스터 토글, `전체 (n) | 미배정 (n) | 요일 비우기`, 그룹 카드 클릭 시 세부 단일 노선 펼쳐보기, 백그라운드 자동 저장·작업 스케줄러 동기화 및 경합 방지, 노선 추가·삭제 자동 반영) 및 `조회 노선 관리` 다단계 되돌리기(`↩ 되돌리기 (Ctrl+Z)`, CLI `--undo-routes`) 추가. 자동 테스트 58/58 통과.
- **v1.0.14** — 메인 툴바 정지 버튼(`stop_btn`) 둥근 모서리·흰색 `■` 아이콘 디자인 개선 및 실행 로그(`LogWindow`) 하단 `결과 다시보기` 버튼 추가(닫았던 최근 단건 일정 조회 결과 팝업 재표시, 로그 비우기 후에도 유지).
- **v1.0.13** — GUI 단일 인스턴스 보장(`QLocalServer`/`QLocalSocket`) 추가: 트레이에 숨겨진 상태에서 시작 메뉴·바로가기로 재실행 시 중복 창을 만들지 않고 기존 창을 최상단으로 복원. 자동 테스트 56/56 통과.
- **v1.0.12** — 메인 창 닫기(`X`) 시 작업 표시줄에서 숨기고 Windows 시스템 트레이에서 백그라운드 실행 유지(Close to Tray), 트레이 클릭·더블클릭 및 우클릭 메뉴(`열기`/`종료`), `Ctrl+Q`(`파일 > 끝내기`) 완전 종료 및 잔여(고스트) 아이콘 정리 추가. 자동 테스트 56/56 통과.
- **v1.0.11** — 상단 메뉴바 `예약 실행`(`Ctrl+T`) 월~일 노선 그룹 주간 편성, Windows 작업 스케줄러 연동(`--run-schedule` 무창 정시 실행), GUI·CLI·예약 공통 OS 커널 잠금(`execution.oslock`), CLI `--schedule-*` 명령 및 PCC 단독 로그인 화면 보완 추가. 자동 테스트 55건 통과 및 일요일 예약 정시 실조회(4개 노선그룹·8개 항목 전건 완료, 종료 코드 `0`) 검증 완료.

- **실시간 운임 수집 (운임 DB 불필요)**: `I → 1{출국} → (1*) → 01{클래스} → 1{귀국} → (1*) → 01{클래스} → WPNCB` 순서로 Sabre가 계산한 실제 기본운임(`KRW`)을 직접 추출합니다.
- **내부 API 고속 엔진 + CDP 자동 폴백**: Chrome `9223` 디버그 세션(`항공자동조회`의 `9222` 포트와 분리)에서 첫 `I` 명령으로 `NGV://POS/SEND` 요청 템플릿을 브라우저 메모리에만 캡처해 인페이지 `fetch()`로 직결 실행합니다. API 호출이 실패하거나 미지원 환경이면 자동으로 CDP UI 입력 모드로 전환합니다.
- **백그라운드 무간섭 실행**: 조회 시 브라우저 창을 최소화해도 마우스·키보드 포커스를 뺏지 않고 백그라운드로 동작합니다.
- **조기 마감 및 오류 재조회**: 가용 화면에서 `Y` 이하 이코노미 좌석이 전석 마감(`0/L/C`)이면 세그를 잡지 않고 즉시 `예약마감`으로 처리하며, 전체 기간 종료 후 `조회불가` 날짜만 1회 재조회합니다.
- **노선그룹 2단 관리**: 로컬 JSON(`sabre-routes.json`)에 노선그룹(`routeGroup`)과 노선별 여러 항공일수(`+2, +3, +4` 등)를 저장하고, GUI에서 노선그룹·세부 일수별로 체크해 연속 실행합니다.
- **세션 만료 자동 복구**: 조회 중 세션이 만료되면 그 시점까지 수집분을 엑셀에 저장한 뒤 자동 재로그인(Okta 푸시 미승인 시 5분 간격 최대 5회 재전송) 후 끊긴 날짜부터 이어서 조회합니다.
- **실측 예외 자동 처리**: Sabre `S02 Error` 모달(`.s02-modal`)은 `Next → Finish`로 자동 해제하고, API 응답의 `d.atk` 토큰 회전 및 HTTP `401` 인증 만료를 즉시 감지해 복구합니다.

## 폴더 구성

| 파일 | 역할 |
| --- | --- |
| `세이버자동조회_실행.vbs` | 검은 CMD 창 없이 GUI 실행 (권장) |
| `세이버자동조회_실행.bat` | `pythonw.exe`로 GUI 실행 후 CMD 즉시 종료 |
| `sabre_app.py` | PySide6 GUI (`자동조회` + 메뉴바 `예약 실행` + `--run-schedule` 무창 실행 진입점) |
| `sabre_schedule.py` | 주간 예약 편성(월~일 노선 그룹 분배)·Windows 작업 스케줄러 연동·실행 공통 계층 |
| `sabre_room.py` / `sabre_room_ui.py` | 팀 노선 공유방 상태·Firestore REST 백엔드·3-way 병합·PIN·변경 이력 및 GUI 대화상자 |
| `sabre_schedule_ui.py` | 주간 예약 편성 창(`ScheduleWindow`) 및 실행 결과·로그 조회 창 |
| `sabre_cli.py` | AI 에이전트·배치·예약 관리용 CLI (`stderr`=진행 로그, `stdout`=JSON 요약) |
| `sabre_terminal.py` | Chrome 9223 CDP 연결, 자동 로그인, 내부 API(`NGV://POS/SEND`) 및 조회 엔진 |
| `sabre_core.py` | 날짜 변환, 가용/세그/`WPNCB` 파싱, 엑셀 저장·재개방 검증, 노선 JSON 관리 |
| `sabre-routes.json` | 등록 노선그룹·편명·항공일수(`days`)·조회종료일 설정 |
| `sabre-config.example.json` | 로그인 설정 양식 (실제 계정은 같은 폴더 `sabre-config.json`에 분리 저장) |
| `test_sabre_core.py` | 파서·CLI·재로그인·폴백 단위 테스트 |
| `AGENTS.md` | 이 폴더에서 작업하는 AI 에이전트용 운영·안전 지침 |
| `작업일지.md` | 개발 변경 이력 및 검증 기록 |
| `.gitignore` | `sabre-config.json`, `output/`, 캐시·백업 폴더 커밋 방지 |

## 실행 방법

### 1. 일반 사용자 (GUI)

1. `세이버자동조회_실행.vbs`(또는 `세이버자동조회_실행.bat`)을 더블클릭합니다.
2. `[브라우저 실행/로그인]`을 누르면 로그인 팝업이 열립니다. `Agent ID`, `Password`, `PCC`를 입력하고 `로그인`을 누르면 디버그 Chrome(`9223`)에 연결되어 자동 로그인과 Okta 푸시 전송이 진행됩니다.
3. 팝업에서 `로그인 정보 기억하기`를 체크하면 `sabre-config.json`에 저장되어 2회차부터는 팝업 없이 바로 로그인됩니다(아이디/비밀번호 오류 시 계정 잠금 방지를 위해 저장 기억이 자동 해제됩니다).
4. `자동조회` 탭에서 시작일·종료일과 조회할 노선그룹·항공일수를 체크한 뒤 `[▶ 조회 시작]`을 누릅니다.
5. 실행 중 같은 버튼의 `[Ⅱ 일시정지]`를 누르면 현재 조회를 마친 뒤 대기합니다. `[▶ 이어서 조회]`를 누르면 다음 조회부터 계속합니다. 기간 조회와 단건 일정 조회 모두 지원합니다. 단건 일정 조회는 노선별 `운임기준`(`FARE KRW`/`TOTAL KRW`) 설정과 무관하게 항상 **총액(`TOTAL KRW`, 기본운임+택스)** 기준으로 최저가를 선별·정렬하며, 결과 팝업의 `[최저가 조회 노선으로 예약 하기]` 버튼으로 최저가 노선의 출발·귀국 세그(최저가 클래스·조회 인원 기준)와 Sabre 명단 엔트리(`-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS` 형식)까지 Sabre 화면에 입력할 수 있습니다(`[명단없음]` 선택 시 출발·귀국 세그까지만 입력, 예약 저장·발권 명령 미전송).
6. 조회 버튼 바로 오른쪽의 작은 빨간 정사각형 버튼은 조회를 종료합니다. 일시정지 중에도 사용할 수 있으며, 기간 조회는 수집한 결과를 저장하고 종료합니다.
7. 상단 메뉴 `설정 > 주간 예약 실행 편성`(`Ctrl+T`)을 열면 기본으로 `예약 대상 (n)` 화면이 표시됩니다. 상단 공통 조건 카드의 1줄(실행 시각·배정 요일 월~일·`전체 선택`/`전체 해제`·우측 초록 `● 활성화`/빨강 `● 비활성화` 토글), 2줄(조회 기간·`수화물포함조회`·노선 그룹 실시간 검색 바)을 설정할 수 있으며, 토글 버튼으로 요일별 배정 노선은 그대로 둔 채 전체 예약 실행을 켜고 끌 수 있습니다. `조회 노선 관리`에서 노선을 추가·삭제하면 예약 편성에도 자동으로 반영되며, 노선 수정·복사·삭제·붙여넣기·CSV 불러오기 후에는 상단 `↩ 되돌리기 (Ctrl+Z)` 버튼 또는 `Ctrl+Z`로 이전 상태로 되돌릴 수 있습니다. 주간 예약 편성 하단 좌측 패널 상단의 `예약 대상 (n) | 미배정 (n) | 단일 전용 (n) | 예약 조회 포함 | 요일 비우기 | 노선 자동 배정`과 요일별 카드를 통해 전체·미배정·요일별 배정 노선을 전환하고(`요일 비우기`는 요일 선택 시에만 활성화, `노선 자동 배정`은 체크한 요일에 예약 대상만 균등 분배), 노선별 `요일 배정/추가/이동...` 드롭다운 및 `제외`로 배정을 관리합니다(타 요일 중복 배정 허용). 변경 내용은 `sabre-schedules.json` 저장과 Windows 작업 스케줄러 등록·해제가 백그라운드에서 자동으로 동기화되므로 별도 저장 버튼 없이 `[결과·로그 보기]`·`[닫기]`만 사용하면 됩니다. `주간 예약 실행 편성`·`조회 노선 관리` 팝업에서는 `Ctrl+Q`로 팝업창만 닫을 수 있습니다.

**단일 조건 조회용 그룹 유지** — `조회 노선 관리`에서 노선그룹 옆 `예약 조회` 체크를 해제하면 즉시 저장됩니다. 여러 편이 묶인 그룹에도 한 번에 적용됩니다. 여러 그룹을 바꿀 때는 하단 `예약 조회 일괄 설정` 또는 주간 예약 편성의 `예약 조회 포함`을 엽니다. 그룹을 검색하고 체크 해제 후 `적용`하면 모든 요일에서 빠집니다. Ctrl/Shift로 여러 그룹을 선택해 일괄 변경할 수 있습니다. 다시 체크하면 미배정으로 복귀하며 이전 요일은 복원되지 않습니다. 이후 자동 배정이나 노선 동기화 시 편입될 수 있습니다. 기존·신규 활성 그룹은 기본 포함입니다. 설정은 이 PC의 `sabre-schedules.json`에 그룹명 기준으로 저장되며 공유방에 전파되지 않습니다. 그룹명 변경 시 포함 여부를 확인하세요. 포터블 실행 파일과 같은 폴더의 노선을 선택하면 CLI도 해당 폴더의 예약 설정·로그를 사용합니다. CLI `--schedule-list`의 `assignmentSummary.singleOnlyGroups`에서 확인할 수 있습니다.
8. 메인 창 닫기(`X`) 버튼을 누르면 프로그램이 종료되지 않고 작업 표시줄에서 숨겨져 Windows 시스템 트레이에서 백그라운드로 계속 실행됩니다. 트레이 아이콘을 클릭·더블클릭하거나 우클릭 메뉴의 `열기`를 누르면 창이 복원되며, `Ctrl+Q`(`파일 > 끝내기`) 또는 트레이 우클릭 메뉴의 `종료`를 누르면 트레이 아이콘을 정리하고 완전히 종료합니다.

### 2. 팀 노선 공유방 (GUI)

1. 상단 `🏠 공유방` 버튼 또는 `설정 > 팀 노선 공유방 관리`(`Ctrl+G`)에서 새 방을 만들 때 `부서 이름`, `내 이름`, `방장 PIN`(숫자 4~6자리)을 입력합니다. 기본값은 현재 로컬 노선을 함께 올리는 방식이며, 빈 방 생성도 선택할 수 있습니다.
2. 다른 PC는 별도 입장 코드 없이 **[방 들어가기]** 탭에서 `부서/방 이름`과 본인 이름만 입력하면 바로 참여합니다. 참여·전환·즉시 동기화 시 해당 방의 노선이 현재 `sabre-routes.json`에 적용되며, 방을 나가면 최초 참여 전의 로컬 노선 백업으로 복귀합니다.
3. 두 PC가 같은 기준 버전에서 각각 변경한 경우 서로 다른 노선의 추가·수정·삭제는 3-way 병합합니다. 같은 노선을 서로 다르게 수정하면 자동으로 덮어쓰지 않고 충돌 선택 창을 띄웁니다.
4. 변경 이력에는 작성자, 시각, 동작과 필드별 차이가 남습니다. 선택 시점 복원, CSV 전체 덮어쓰기, PIN 변경, 방 영구 삭제는 방장 PIN 확인이 필요합니다.
5. 전용 Firebase 프로젝트(`sabre-lookup-nt2026`) 공개 설정이 내장되어 있어 별도 설정 없이 바로 사용할 수 있습니다.
### 2. AI 에이전트 / 명령줄 (CLI)

```powershell
# 등록 노선그룹·노선 목록 JSON 조회 및 직전 노선 백업 되돌리기
python -X utf8 sabre_cli.py --list
python -X utf8 sabre_cli.py --undo-routes

# 로그인 및 세션 생존 확인
python -X utf8 sabre_cli.py --login

# 특정 노선그룹 + 항공일수 지정 조회
python -X utf8 sabre_cli.py --group ICN-TAO --days 2,3

# 지역명 + 기간 지정 조회 (충칭 -> 중경 별칭 지원)
python -X utf8 sabre_cli.py --region 중경,칭다오 --start 2026-12-01 --end 2026-12-31

# 사용 중인 전체 노선 일괄 조회
python -X utf8 sabre_cli.py --all

# 단건 일정 조회 및 최저가 노선 세그·명단 입력 (예약 저장 없음, --names 생략 시 명단없음, 다중 그룹 조회 시 --reserve-group 지정)
python -X utf8 sabre_cli.py --group ICN-TAO,ICN-CKG --single-date --start 2026-12-01 --end 2026-12-04 --pax 2
python -X utf8 sabre_cli.py --group ICN-TAO,ICN-CKG --reserve-lowest --reserve-group ICN-TAO --start 2026-12-01 --end 2026-12-04 --pax 2 --names "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS"
python -X utf8 sabre_cli.py --group ICN-TAO --reserve-lowest --start 2026-12-01 --end 2026-12-04 --pax 2

# 실행 중인 CLI 조회 제어 (별도 터미널; 일반 실행/--detach 모두 지원)
python -X utf8 sabre_cli.py --pause
python -X utf8 sabre_cli.py --status
python -X utf8 sabre_cli.py --resume

# 팀 노선 공유방 상태·생성·참여·동기화·이력 (stdout JSON)
python -X utf8 sabre_cli.py --room-status
python -X utf8 sabre_cli.py --room-create "동남아2팀" --room-member "홍길동" --room-pin 1234
python -X utf8 sabre_cli.py --room-join "동남아2팀" --room-member "김민수"
python -X utf8 sabre_cli.py --room-sync
python -X utf8 sabre_cli.py --room-logs --room-limit 50 --room-actor "김민수"
# 아래 위험 작업은 방장 PIN 필요
python -X utf8 sabre_cli.py --room-restore <logId> --room-pin 1234
python -X utf8 sabre_cli.py --room-change-pin 5678 --room-pin 1234
python -X utf8 sabre_cli.py --room-delete --room-pin 5678
# 주간 예약 편성 조회·설정·실행·결과·해제 (시각·조회기간·수화물 조건은 전 요일 동일 적용)
python -X utf8 sabre_cli.py --schedule-list
# 단일 전용으로 전환하거나 예약 대상으로 복귀하는 예시
python -X utf8 sabre_cli.py --schedule-exclude ICN-TAO,ICN-DAD
python -X utf8 sabre_cli.py --schedule-include ICN-TAO
python -X utf8 sabre_cli.py --schedule-set all --schedule-time 08:30 --schedule-period auto --schedule-offset 3 --baggage
python -X utf8 sabre_cli.py --schedule-set all --schedule-disable   # 배정 유지한 채 전체 예약 일시 비활성화 (--schedule-enable로 재활성)
python -X utf8 sabre_cli.py --schedule-set mon --schedule-enable --schedule-groups ICN-TAO
python -X utf8 sabre_cli.py --schedule-set thu --schedule-add-groups ICN-TAO
python -X utf8 sabre_cli.py --schedule-set mon --schedule-groups ICN-TAO --schedule-move-to wed
python -X utf8 sabre_cli.py --schedule-run mon --detach
python -X utf8 sabre_cli.py --schedule-run mon --guard-clock   # 시계 점프 방어 가드 강제 적용 실행
python -X utf8 sabre_cli.py --schedule-status mon
python -X utf8 sabre_cli.py --schedule-clear
```

GUI·CLI·예약 실행은 OS 커널 배타 잠금(`logs/execution.oslock`)을 공유하므로 프로그램 강제 종료 시 잠금이 자동 해제되며, 구버전 비-커널 `logs/batch.lock`만 남은 경우 실행 중인 조회가 없음을 확인한 뒤 수동 정리하세요.
CLI 일시정지·재개는 GUI와 동일한 공통 엔진을 사용합니다. 명령 응답의
`pause_requested` / `resume_requested`는 요청 접수이며, 현재 날짜 조회가 끝난
안전 경계에서 `--status`가 `paused` / `running`으로 바뀝니다. 마지막 조회가 이미
끝났다면 완료 상태가 우선합니다. 종료한 프로세스를 되살리는 기능이나 GUI 원격 제어는 아닙니다.
백그라운드 실행 직후에는 자식 프로세스가 초기화될 때까지 잠시 기다린 뒤 제어하세요.
기존 버전으로 시작한 실행은 지원하지 않으며, GUI와 CLI를 동시에 조회 실행하면 안 됩니다.
비정상 종료로 `logs/batch.lock`이 남으면 안전을 위해 자동 삭제하지 않습니다.
조회 프로세스가 모두 종료된 것을 확인한 후에만 해당 잠금 파일을 수동 제거하고 다시 실행하세요.

개발 시 GUI 신규 업무 기능은 CLI도 같은 작업에서 구현·검증합니다. 업무 로직은
`sabre_terminal.py` / `sabre_core.py`에서 공유하며 세부 완료 기준은 `AGENTS.md`를 따릅니다.

## 엑셀 저장 규격

- **저장 경로**: `G:\내 드라이브\안티그래비티\workspace\04. 요금조회\01. 항공\{지역명}\`
- **파일명**: `{YYYYMMDD} 조회_{출발지}{도착지}_{항공사}_플러스{N}.xlsx` (예: `20261120 조회_ICNTAO_KE_플러스2.xlsx`)
- **시트 구성**: A열 `날짜`(`YYYY-MM-DD`), B열 `운임`(정수 KRW / `예약마감`, `조회불가`는 결과 엑셀에 `예약마감`으로 일괄 저장), C1 `조회기준`(예: `인천/충칭 CA *+ 3 조회기준`).
- **자동 저장 및 검증**: 15일마다 중간 저장, 전체 종료 후 `조회불가`만 1회 재조회, 저장 직후 파일을 다시 열어 날짜 누락·중복과 C1·운임 형식을 검증합니다.

## 제한 사항 및 주의

- 같은 Sabre 계정(`4028`)은 호스트 터미널 회선(LNIATA)을 공유하므로 **반드시 1개 인스턴스만 실행**해야 합니다. `Area A~F` 동시 병렬 실행은 Sabre 호스트가 `PREVIOUS ENTRY ACTIVE`로 차단하고 여정이 섞이므로 금지합니다.
- 세션 만료 시 Okta Verify 푸시 승인은 휴대폰에서 직접 눌러야 합니다.
- 공유방의 `sabre-config.json`(Firebase 설정 포함 가능)과 `sabre-room-state.json`(로컬 세션·참여 방 상태)은 `.gitignore` 대상입니다. 실제 PIN·입장 코드·토큰·설정값을 문서, 로그, 커밋에 남기지 마세요. PIN은 숫자 4~6자리 형식으로만 받고 PBKDF2-SHA256 검증값으로 처리합니다.
- 일시정지는 현재 실행 안에서 이어서 조회합니다. 빨간 정사각형 정지 버튼으로 종료한 뒤 다시 조회하려면 상단 `시작일`을 마지막 저장 다음 날짜로 맞춰 실행하세요.

## 검증 명령

```powershell
$env:PYTHONUTF8 = "1"
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest -v test_sabre_core test_sabre_cli test_sabre_schedule test_sabre_room test_open_core test_open_terminal test_open_gui test_open_integrations
```

## 오픈조 노선과 롤백

`조회 노선 관리` 마지막 열 `귀국 출발지`에 귀국 항공편의 출발 공항을 입력합니다. 마카오 IN·홍콩 OUT은 출발지 `ICN`, 도착지 `MFM`, 귀국 출발지 `HKG`, 항공사 `KE`, 출국편 `KE2015`, 귀국편 `KE2002`로 등록합니다. 편명·운항일·운임 결합은 실제 세이버 응답에 따릅니다.

- 비어 있거나 도착지와 같으면 기존 왕복입니다. 기존 노선은 변경할 필요가 없습니다.
- 오픈조 그룹과 결과 파일에는 `@HKG` 같은 귀국 출발지 식별자가 붙습니다. 왕복 결과와 별도로 비교·저장합니다.
- CSV 마지막 열 `귀국 출발지`와 JSON `returnOrigin`도 동일한 입력입니다. 이전 CSV는 그대로 불러올 수 있습니다.
- 지상 이동은 조회·예약 대상이 아닙니다. ARNK는 자동 입력하지 않습니다. 지정한 두 항공 구간으로 산출할 수 없는 운임을 정상 운임으로 처리하지 않습니다.
- 팀 공유방에서 오픈조 기간 조회를 사용하려면 모두 v1.0.27 이상으로 업데이트하세요.
- 2027-01-02 출국·01-05 귀국 KE2015/KE2002 4명 조건으로 CLI 단건 및 1일 기간 조회의 기본운임 일치를 실제 Sabre에서 확인했습니다. 운임과 좌석은 조회 시점에 따라 달라집니다.

롤백할 때는 프로그램과 예약 실행을 종료하고 v1.0.25를 재설치한 뒤, 업데이트 전 `sabre-routes.json`·`sabre-schedules.json`을 복원하세요. 오픈조 노선을 남긴 채 이전 버전을 실행하면 귀국 공항을 잘못 조회할 수 있습니다. 개발 시작 전 소스는 Git 태그 `rollback/v1.0.25-20261230`과 로컬 `backups/v1.0.25-20261230.bundle`에 보관했습니다. 설치 파일·노선·예약 설정은 로컬 `backups/rollback-20261230/`에 보관했습니다. 인증정보는 Git 백업에 포함하지 않았습니다.
