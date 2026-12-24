"""실제 Sabre 화면 텍스트(2026-11-19 에고 라이트 실측)로 판정 로직을 점검한다."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

import sabre_core as c
import sabre_cli as cli
import sabre_app as app_mod
import sabre_terminal as t

AVAIL_OUT = """101DECICNCKG¥CA
01DEC TUE ICN/Z¥9 CKG/-1
1
CA
440
J6
C6
Y9
B9
M9
ICN
CKG
14:00
16:55
738
0
3H 55MIN
2
CA/OZ
5002
J0
C0
M0
ICN
PEK
08:20
09:45
3
CA
4138
J8
Y9
CKG
13:00"""

SOLD_OUT = """20NOV FRI ICN/Z¥9 CKG/-1
1
CA
440
J0
C0
D0
Y0
B0
M0
K0
ICN
CKG
14:00"""

WPNCB_OK = """WPNCB
BASE FARE TAXES/FEES/CHARGES
1- KRW340000 KRW256300 XT KRW596300 ADT
ADT - 1 TRCPKR SLRCKR
SEL CA CKG119.19CA SEL134.09NUC253.28END ROE1342.36847
VALIDATING CARRIER - CA
1 CA 440T 01DEC 2 ICNCKG SS1 1400 1655 /DCCA /E
2 CA 439S 04DEC 5 CKGICN SS1 0830 1300 /DCCA /E"""


class CoreTest(unittest.TestCase):
    def test_pause_wait_resumes_and_stop_interrupts(self):
        import threading

        for should_stop in (False, True):
            with self.subTest(stop=should_stop):
                pause, stop, finished = threading.Event(), threading.Event(), threading.Event()
                pause.set()
                result = []

                def wait():
                    result.append(t.wait_for_resume(stop, pause))
                    finished.set()

                worker = threading.Thread(target=wait, daemon=True)
                worker.start()
                try:
                    self.assertFalse(finished.wait(0.05))
                    if should_stop:
                        stop.set()
                    else:
                        pause.clear()
                    self.assertTrue(finished.wait(1))
                    self.assertEqual(result, [should_stop])
                finally:
                    stop.set()
                    worker.join(1)
        self.assertFalse(t.wait_for_resume(threading.Event()))

    def test_pause_boundaries_and_stopped_job_cleanup(self):
        import threading
        from unittest.mock import Mock, patch

        route = c.normalize_route({"origin": "ICN", "destination": "DAD", "airline": "KE",
                                   "depFlight": "KE457", "retFlight": "KE458", "days": "2"})
        first, last = date(2026, 12, 1), date(2026, 12, 2)
        for mode in ("dates", "retry", "single"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                stop, pause = threading.Event(), threading.Event()
                term = Mock()
                calls = []

                def query(*args, **kwargs):
                    calls.append(args)
                    pause.set()
                    return (100000, None) if mode == "single" else c.ERR if mode == "retry" else 100000

                # Use the real wait implementation inside the boundary probe.
                real_wait = t.wait_for_resume

                def probe(stop_event, pause_event):
                    self.assertIs(stop_event, stop)
                    self.assertIs(pause_event, pause)
                    if calls:
                        self.assertTrue(pause.is_set())
                        stop.set()
                    return real_wait(stop, pause)

                path = Path(tmp) / "partial.xlsx"
                with patch.object(t, "_connect_or_relogin", return_value=term), \
                     patch.object(t, "wait_for_resume", side_effect=probe) as wait, \
                     patch.object(t, "query_date", side_effect=query), \
                     patch.object(t, "query_by_korea_dates", side_effect=query):
                    if mode == "single":
                        records = t.run_single_date([(route, 2, first, last)] * 2, lambda *a: None,
                                                    stop, pause=pause)
                        self.assertEqual(len(records), 1)
                    else:
                        result = t.run_job(route, 2, first, first if mode == "retry" else last,
                                           first, lambda *a: None, stop, out_path=path, pause=pause)
                        self.assertIsNone(result)
                        import openpyxl
                        wb = openpyxl.load_workbook(path, read_only=True)
                        try:
                            self.assertEqual(wb.active["B2"].value, c.SOLD if mode == "retry" else 100000)
                        finally:
                            wb.close()
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(wait.call_count, 2)
                    term.cmd.assert_called_once_with("I")
                    term.close.assert_called_once()

    def test_date_and_flight(self):
        self.assertEqual(c.ddmmm(date(2026, 12, 1)), "01DEC")
        self.assertEqual(c.flight_no("CA 440", "CA"), 440)
        self.assertEqual(c.flight_no("VJ979", "VJ"), 979)
        self.assertEqual(c.flight_no("7C2217", "7C"), 2217)

    def test_availability_open(self):
        rows = c.parse_availability(AVAIL_OUT)
        row = c.find_row(rows, "CA", 440)
        self.assertEqual(row["line"], 1)
        self.assertEqual(c.open_class(row["classes"]), "Y")
        self.assertIsNone(c.find_row(rows, "CA", 5002))  # 공동운항 CA/OZ는 지정편이 아님
        self.assertEqual(c.find_row(rows, "CA", 4138)["line"], 3)

    def test_availability_sold_out(self):
        row = c.find_row(c.parse_availability(SOLD_OUT), "CA", 440)
        self.assertIsNone(c.open_class(row["classes"]))

    def test_availability_concatenated_innertext(self):
        glued = "5 KE/MU\n5843\nJCCCYCBCMCSCHCECKCLCUC\nICN\nTAO\n9 KE\n2081\nJ6C6D6I6RLZ5Y9B9M9S9H9E9K9L9U9Q9T9GC\nTAO"
        rows = c.parse_availability(glued)
        row = c.find_row(rows, "KE", 2081)
        self.assertEqual(row["line"], 9)
        self.assertEqual(row["classes"]["Y"], 9)
        self.assertEqual(row["classes"]["G"], 0)
        self.assertEqual(c.open_class(row["classes"]), "Y")

    def test_availability_raw_api_host_text(self):
        raw = (
            " 21NOV  SAT   ICN/Z¥9     CKG/-1\n"
            " 1CA     440 J3 C3 D3 Z0 ICNCKG 1400 1655 738 M 0 DCA /E\n"
            "             R0 Y9 B9 M9 U9 H9 Q9 V9 W0 S0 T0 L0 P0 N0 K0\n"
            " 2CA/OZ 5002 J0 C0 M0 U0 ICNPEK 0820 0945 32Q 0 X357 DCA /E\n"
            "107C    2217 Y4 B4 M0    ICNDAD 2030 2330 738   0 DCA /E\n"
            "11CA    1439 J8 C5 D3 Z2    CKG 1400 1655 738 S 0 24 DCA /E\n"
            "             R1 Y9 B9 M9 U9 H9 Q9 V9 W9 S9 T2 L9 P9 N0 K9.\n"
        )
        rows = c.parse_availability(raw)
        ca440 = c.find_row(rows, "CA", 440)
        self.assertEqual(ca440["line"], 1)
        self.assertEqual(ca440["classes"]["Y"], 9)
        self.assertEqual(ca440["classes"]["J"], 3)
        self.assertEqual(c.open_class(ca440["classes"]), "Y")
        self.assertIsNone(c.find_row(rows, "CA", 5002))
        jc = c.find_row(rows, "7C", 2217)
        self.assertEqual(jc["line"], 10)
        self.assertEqual(c.open_class(jc["classes"]), "Y")
        # 마지막 줄 끝에 마침표(.)가 붙어도 2번째 클래스 줄을 놓치지 않아야 한다.
        ca1439 = c.find_row(rows, "CA", 1439)
        self.assertEqual(ca1439["line"], 11)
        self.assertEqual(ca1439["classes"]["Y"], 9)
        self.assertEqual(ca1439["classes"]["K"], 9)
        self.assertEqual(c.open_class(ca1439["classes"]), "Y")

    def test_open_class_skips_business(self):
        self.assertEqual(c.open_class({"J": 9, "Y": 0, "M": 3}), "M")
        # Y 앞의 프리미엄/비즈니스/퍼스트(P4, G9, E1)는 좌석이 있어도 이코노미 마감으로 본다
        self.assertIsNone(c.open_class({"P": 4, "J": 9, "G": 9, "E": 1, "Y": 0, "B": 0, "M": 0}))
        # Y 뒤의 P는 이코노미 특가(예: CA)로 취급한다
        self.assertEqual(c.open_class({"J": 0, "Y": 0, "B": 0, "P": 5, "K": 0}), "P")

    def test_sell_state(self):
        self.assertEqual(c.sell_state("1 CA\n440\nY\n01DEC TUE\nICN CKG\nSS1\n14:00", "CA", 440, "01DEC"), "ok")
        self.assertEqual(c.sell_state("1 CA 440Y   01DEC 2 ICNCKG SS1  1400  1655  /DCCA /E", "CA", 440, "01DEC"), "ok")
        self.assertEqual(c.sell_state("1 CA\n442\nY\n01DEC TUE\nICN CKG\nSS1", "CA", 440, "01DEC"), "error")
        self.assertEqual(c.sell_state("1 CA 440 Y 20NOV ICN CKG UC1"), "sold")
        self.assertEqual(c.sell_state("DUPLICATE SEGMENT - NOT ALLOWED."), "error")

    def test_wpncb(self):
        args = ("CA", "ICN", "CKG", 440, 439, "01DEC", "04DEC")
        self.assertEqual(c.parse_wpncb(WPNCB_OK, *args), 340000)
        # 실제 Chrome innerText처럼 여정 줄이 접힌 WPNCB 카드도 왕복 계산식과 기본운임으로 파싱
        collapsed = "WPNCB\n\tBASE FARE\tTAXES\n1-\tKRW340000\tKRW255400\tXT\tKRW595400\tADT\nSEL CA CKG119.19CA SEL134.09NUC253.28END"
        self.assertEqual(c.parse_wpncb(collapsed, *args), 340000)
        raw_api = (
            "FARE  KRW    364000  \n"
            "TAX   KRW     24000BP KRW     18000CN KRW    213400YQ\n"
            "TOTAL KRW    619400\n"
            " SEL CA CKG119.19CA SEL151.97NUC271.16END ROE1342.36847\n"
            " 1 CA 440T 01DEC 2 ICNCKG SS1  1400  1655  /DCCA /E\n"
            " 2 CA 439W 04DEC 5 CKGICN SS1  0830  1300  /DCCA /E\n"
        )
        self.assertEqual(c.parse_wpncb(raw_api, *args), 364000)
        self.assertEqual(c.parse_wpncb(raw_api.replace("439W", "441W"), *args), c.ERR)
        self.assertEqual(c.parse_wpncb("¥CODE - UC SEG STATUS NOT ALLOWED-0003¥.", *args), c.SOLD)
        self.assertEqual(c.parse_wpncb("NCB RESTRICTED ON WAILISTED SEGS-USE SEGMENT SELECT.", *args), c.SOLD)
        self.assertEqual(c.parse_wpncb("¥FORMAT¥.", *args), c.ERR)
        # 다른 귀국편으로 운임이 나오면 쓰지 않는다
        self.assertEqual(c.parse_wpncb(WPNCB_OK.replace("439S", "441S"), *args), c.ERR)
        # 텍스 포함 전체금액(fare_only=False)은 UI/API 모두 TOTAL 금액을 추출한다
        self.assertEqual(c.parse_wpncb(WPNCB_OK, *args, fare_only=False), 596300)
        self.assertEqual(c.parse_wpncb(collapsed, *args, fare_only=False), 595400)
        self.assertEqual(c.parse_wpncb(raw_api, *args, fare_only=False), 619400)
        # 다인 조회(pax=2)는 SS2 세그를 검증한다
        raw_2pax = raw_api.replace("SS1", "SS2")
        self.assertEqual(c.parse_wpncb(raw_2pax, *args, pax=2, fare_only=True), 364000)
        self.assertEqual(c.parse_wpncb(raw_2pax, *args, pax=2, fare_only=False), 619400)
        self.assertEqual(c.parse_wpncb(raw_api, *args, pax=2, fare_only=True), c.ERR)
        # 나트랑(CXR)은 Sabre 운임계산식에 도시코드 NHA로 출력된다
        cxr_api = (
            "FARE  KRW    286200  \n"
            "TAX   KRW     24000BP KRW     26700JC KRW    239900XT\n"
            "TOTAL KRW    576800\n"
            " SEL ZE NHA106.60ZE SEL106.60NUC213.20END ROE1342.36847\n"
            " 1 ZE 561R 01DEC 2 ICNCXR SS4  2050  0020  02DEC 3 /DCZE /E\n"
            " 2 ZE 562R 04DEC 5 CXRICN SS4  0155  0850  /DCZE /E\n"
        )
        self.assertEqual(c.parse_wpncb(cxr_api, "ZE", "ICN", "CXR", 561, 562, "01DEC", "04DEC", pax=4, fare_only=True), 286200)
        self.assertEqual(c.parse_wpncb(cxr_api, "ZE", "ICN", "CXR", 561, 562, "01DEC", "04DEC", pax=4, fare_only=False), 576800)
        # CITY 매핑에 없는 신규 공항(예: ZZZ -> QQQ)도 출·귀국 세그 2줄이 정확히 일치하면 정상 파싱
        unmapped_api = (
            "FARE  KRW    310000\nTOTAL KRW    450000\n"
            " SEL KE QQQ100.00KE SEL100.00NUC200.00END\n"
            " 1 KE 901Y 01DEC 2 ICNZZZ SS2  1000  1300  /DCKE /E\n"
            " 2 KE 902Y 04DEC 5 ZZZICN SS2  1500  1800  /DCKE /E\n"
        )
        self.assertEqual(c.parse_wpncb(unmapped_api, "KE", "ICN", "ZZZ", 901, 902, "01DEC", "04DEC", pax=2, fare_only=True), 310000)
        # 고베(UKB)는 Sabre WPNC 운임계산식에 도시코드 OSA로 출력되며 세그 줄이 생략된다
        ukb_wpnc = (
            "PSGR TYPE  ADT - 01\n"
            "     CXR RES DATE  FARE BASIS      NVB   NVA    BG\n"
            " SEL\n"
            " OSA KE  U   02JAN UHEVZREN        02JAN 02JAN 01P\n"
            " SEL KE  U   04JAN UHEVZREN        04JAN 04JAN 01P\n"
            "FARE  KRW    323000  \n"
            "TAX   KRW     24000BP KRW     18800SW KRW    168300XT\n"
            "TOTAL KRW    534100\n"
            "ADT-04  UHEVZREN\n"
            " SEL KE OSA119.67KE SEL119.67NUC239.34END ROE1349.42648\n"
        )
        self.assertEqual(c.parse_wpncb(ukb_wpnc, "KE", "ICN", "UKB", 2171, 2174, "02JAN", "04JAN", pax=4, fare_only=False), 534100)
        # CITY에 전혀 없는 신규 멀티공항(예: ZZZ -> 도시코드 QQQ)도 세그 없는 WPNC에서 출·귀국일·항공사·인원·왕복 계산식이 일치하면 통과
        unmapped_wpnc = ukb_wpnc.replace("OSA", "QQQ")
        self.assertEqual(c.parse_wpncb(unmapped_wpnc, "KE", "ICN", "ZZZ", 901, 902, "02JAN", "04JAN", pax=4, fare_only=False), 534100)
        # 반면 날짜·항공사·인원 중 하나라도 어긋나면 미등록 공항 WPNC 응답은 거부(오탐 차단)
        self.assertEqual(c.parse_wpncb(unmapped_wpnc, "KE", "ICN", "ZZZ", 901, 902, "03JAN", "05JAN", pax=4, fare_only=False), c.ERR)
        self.assertEqual(c.parse_wpncb(unmapped_wpnc, "OZ", "ICN", "ZZZ", 901, 902, "02JAN", "04JAN", pax=4, fare_only=False), c.ERR)
        self.assertEqual(c.parse_wpncb(unmapped_wpnc, "KE", "ICN", "ZZZ", 901, 902, "02JAN", "04JAN", pax=2, fare_only=False), c.ERR)

    def test_pax_class_and_total_fare_query_once(self):
        self.assertEqual(c.open_class({"J": 9, "Y": 2, "B": 5}, pax=4), "B")
        self.assertIsNone(c.open_class({"J": 9, "Y": 2, "B": 3}, pax=4))
        self.assertEqual(c.sell_state(" 1 KE 843M 01DEC 2 ICNTAO SS2 1255 1340", "KE", 843, "01DEC", pax=2), "ok")
        self.assertEqual(c.sell_state(" 1 KE 843M 01DEC 2 ICNTAO SS1 1255 1340", "KE", 843, "01DEC", pax=2), "error")
        self.assertEqual(c.sell_state(" 1 KE 843M 01DEC 2 ICNTAO UC2", "KE", 843, "01DEC", pax=2), "sold")

        sent = []
        class FakeTerm:
            def cmd(self, text, settle=0.25):
                sent.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("101DEC"):
                    return " 01DEC TUE ICN/Z¥9 TAO/-1\n 1KE 843 J4 Y9 M3 K1 ICNTAO 1255 1340\n"
                if text.startswith("103DEC"):
                    return " 03DEC THU TAO/Z¥8 ICN/¥1\n 1KE 844 J4 Y9 M2 K1 TAOICN 1455 1735\n"
                if text == "02M1":
                    return " 1 KE 843M 01DEC 2 ICNTAO SS2" if sent.count("02M1") == 1 else " 2 KE 844M 03DEC 4 TAOICN SS2"
                if text == "WPNCB":
                    return (
                        "FARE  KRW    210000\n"
                        "TAX   KRW    153200\n"
                        "TOTAL KRW    363200\n"
                        " SEL KE TAO78.22KE SEL78.22NUC156.44END\n"
                        " 1 KE 843M 01DEC 2 ICNTAO SS2  1255  1340  /DCKE /E\n"
                        " 2 KE 844M 03DEC 4 TAOICN SS2  1455  1735  /DCKE /E\n"
                    )
                return ""

        route = {"airline": "KE", "origin": "ICN", "destination": "TAO", "depFlight": "KE843", "retFlight": "KE844",
                 "pax": 2, "bookingClass": "M", "fareOnly": False}
        total = t.query_once(FakeTerm(), route, 2, date(2026, 12, 1), 0.1)
        self.assertEqual(total, 363200)
        self.assertIn("02M1", sent)
        self.assertIn("WPNCB", sent)
        self.assertNotIn("WP", sent)
        # 요청 클래스 잔여석 부족 시 세그 판매 없이 즉시 예약마감
        sold_route = {**route, "bookingClass": "K"}
        sent.clear()
        self.assertEqual(t.query_once(FakeTerm(), sold_route, 2, date(2026, 12, 1), 0.1), c.SOLD)
        self.assertNotIn("02K1", sent)

    def test_long_sell_fast_path_and_adaptive_fallback(self):
        sent = []
        class FastTerm:
            long_sell = True
            _ls_fallbacks = 0
            def cmd(self, text, settle=0.25):
                sent.append(text)
                if text == "I":
                    return "IGD"
                if "§" in text:
                    return " 1455 1735 4 M SEG 2 SS Y /DCKE /E"
                if text == "WPNCB":
                    return (
                        "FARE  KRW    180000\n"
                        "TOTAL KRW    333200\n"
                        " SEL KE TAO55.87KE SEL55.87NUC111.74END\n"
                        " 1 KE 843T 01DEC 2 ICNTAO SS1  1255  1340  /DCKE /E\n"
                        " 2 KE 844T 03DEC 4 TAOICN SS1  1455  1735  /DCKE /E\n"
                    )
                return ""
        route = {"airline": "KE", "origin": "ICN", "destination": "TAO", "depFlight": "KE843", "retFlight": "KE844"}
        fare = t.query_once(FastTerm(), route, 2, date(2026, 12, 1), 0.1)
        self.assertEqual(fare, 180000)
        self.assertEqual(sent, ["I", "0KE843Y01DECICNTAONN1§0KE844Y03DECTAOICNNN1", "WPNCB"])

        # Long Sell이 UC를 반환하지만 Short Sell이 연속 2회 성공하면 이후 Long Sell 자동 비활성화
        sent2 = []
        class RejectLongSellTerm:
            long_sell = True
            _ls_fallbacks = 0
            def cmd(self, text, settle=0.25):
                sent2.append(text)
                if text == "I":
                    return "IGD"
                if "§" in text:
                    return " 1455 1735 4 M SEG 2 UC M /DCKE"
                if text.startswith("101DEC") or text.startswith("102DEC"):
                    return f" {text[1:6]} TUE ICN/Z¥9 TAO/-1\n 1KE 843 Y9 M9 ICNTAO 1255 1340\n"
                if text.startswith("103DEC") or text.startswith("104DEC"):
                    return f" {text[1:6]} THU TAO/Z¥8 ICN/¥1\n 1KE 844 Y9 M9 TAOICN 1455 1735\n"
                if text == "02M1":
                    return " 1 KE 843M 01DEC 2 ICNTAO SS2" if sent2.count("02M1") % 2 == 1 else " 2 KE 844M 03DEC 4 TAOICN SS2"
                if text == "WPNCB":
                    return "FARE  KRW    210000\n SEL KE TAO78.22KE SEL78.22NUC156.44END\n"
                return ""
        term2 = RejectLongSellTerm()
        m_route = {**route, "pax": 2, "bookingClass": "M"}
        self.assertEqual(t.query_once(term2, m_route, 2, date(2026, 12, 1), 0.1), 210000)
        self.assertTrue(term2.long_sell)
        self.assertEqual(t.query_once(term2, m_route, 2, date(2026, 12, 1), 0.1), 210000)
        self.assertFalse(term2.long_sell)
        sent2.clear()
        self.assertEqual(t.query_once(term2, m_route, 2, date(2026, 12, 1), 0.1), 210000)
        self.assertFalse(any("§" in cmd for cmd in sent2))

    def test_find_target_host_not_query(self):
        fake = [
            {"type": "page", "url": t.LOGIN_URL},
        ]
        orig = t.targets
        t.targets = lambda: fake
        try:
            self.assertIsNone(t.find_target("srw.sabre.com"))
            self.assertIsNotNone(t.find_target("accounts.havail.sabre.com"))
        finally:
            t.targets = orig

    def test_launch_and_login_waits_for_srw_boot_without_navigating_away(self):
        import threading
        navigated, connect_calls, logs = [], 0, []
        class FakePage:
            def __init__(self, target):
                self.target = target
            def eval(self, expr):
                if expr == t.SESSION_EXPIRED_JS:
                    return False
                if expr == t.S02_MODAL_JS:
                    return ""
                if expr == t.FOCUS_JS:
                    return True
                return None
            def send(self, method, params=None):
                if method == "Page.navigate":
                    navigated.append(params)
                return {}
            def close(self):
                pass
        class FakeTerm:
            def close(self):
                pass
        def fake_connect(cls=None, prefer_api=True):
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls < 3:
                raise t.SessionExpired("아직 호스트 초기화 중")
            return FakeTerm()
        orig_find, orig_page, orig_conn, orig_sleep = t.find_target, t.Page, t.Terminal.connect, t.time.sleep
        t.find_target = lambda host: {"url": "https://srw.sabre.com/26.9.9/"} if host == "srw.sabre.com" else None
        t.Page = FakePage
        t.Terminal.connect = classmethod(fake_connect)
        t.time.sleep = lambda _s: None
        try:
            ok = t.launch_and_login({}, logs.append, threading.Event(), push_resend_interval=10.0, max_push_resends=1)
            self.assertTrue(ok)
            self.assertEqual(navigated, [])  # 부팅 중인 정상 Sabre 탭에서 로그인 URL로 강제 이탈하지 않아야 함
            self.assertEqual(connect_calls, 3)
        finally:
            t.find_target, t.Page, t.Terminal.connect, t.time.sleep = orig_find, orig_page, orig_conn, orig_sleep

    def test_force_navigate_page_accepts_beforeunload_on_dead_session(self):
        import json
        sent = []
        incoming = iter([
            json.dumps({"id": 1, "result": {}}),  # Page.enable
            json.dumps({"method": "Page.javascriptDialogOpening", "params": {"type": "beforeunload"}}),
            json.dumps({"id": 3, "result": {}}),  # handleJavaScriptDialog
            json.dumps({"id": 2, "result": {"frameId": "F1"}}),  # Page.navigate
            json.dumps({"id": 4, "result": {}}),  # follow-up handleJavaScriptDialog
        ])
        class FakeWS:
            def send(self, payload):
                sent.append(json.loads(payload))
            def recv(self):
                return next(incoming)
        page = t.Page.__new__(t.Page)
        page.ws = FakeWS()
        page.seq = 0
        orig_sleep = t.time.sleep
        t.time.sleep = lambda _s: None
        try:
            t._force_navigate_page(page, t.LOGIN_URL)
            methods = [m["method"] for m in sent]
            self.assertIn("Page.navigate", methods)
            self.assertIn("Page.handleJavaScriptDialog", methods)
        finally:
            t.time.sleep = orig_sleep

    def test_find_flight_paginates_with_1star(self):
        page1 = "01DEC TUE ICN/Z¥9 SGN/-2\n1 KE 475 J9 Y9 B9 ICN SGN 08:00"
        page2 = "7 KE 471 J9 Y9 B9 ICN SGN 18:30"
        sent = []
        class FakeTerm:
            def cmd(self, text, settle=0.4):
                sent.append(text)
                return page1 if text != "1*" else page2
        row = t.find_flight(FakeTerm(), "101DECICNSGN¥KE", "KE", 471, "01DEC", 0.1)
        self.assertEqual(sent, ["101DECICNSGN¥KE", "1*"])
        self.assertEqual(row["line"], 7)

    def test_wp_fallback_not_triggered_when_api_fare_present(self):
        sent = []
        class FakeTerm:
            def cmd(self, text, settle=0.25):
                sent.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("101DEC"):
                    return " 01DEC TUE ICN/Z¥9 CKG/-1\n 1CA 440 J6 Y9 ICNCKG 1400 1655\n"
                if text.startswith("104DEC"):
                    return " 04DEC FRI CKG/Z¥8 ICN/¥1\n 1CA 439 J3 Y9 CKGICN 0830 1300\n"
                if text.startswith("01Y"):
                    return " 1 CA 440Y 01DEC 2 ICNCKG SS1" if sent.count(text) == 1 else " 2 CA 439Y 04DEC 5 CKGICN SS1"
                if text == "WPNCB":
                    return (
                        "NO LOWER FARE - CURRENT FARE KEPT\n"
                        "FARE  KRW    364000\n"
                        " SEL CA CKG119.19CA SEL151.97NUC271.16END\n"
                        " 1 CA 440T 01DEC 2 ICNCKG SS1\n"
                        " 2 CA 439W 04DEC 5 CKGICN SS1\n"
                    )
                return ""
        route = {"airline": "CA", "origin": "ICN", "destination": "CKG", "depFlight": "CA440", "retFlight": "CA439"}
        fare = t.query_once(FakeTerm(), route, 3, date(2026, 12, 1), 0.1)
        self.assertEqual(fare, 364000)
        self.assertNotIn("WP", sent)

    def test_launch_and_login_resends_okta_push_up_to_limit(self):
        import threading
        logs, clicks = [], 0
        class FakePage:
            def __init__(self, target):
                self.target = target
            def eval(self, expr):
                nonlocal clicks
                if expr == t.PUSH_JS:
                    clicks += 1
                    return True
                if 'input[name="userId"]' in expr:
                    return False
                return ""
            def send(self, method, params=None):
                return {}
            def close(self):
                pass
        orig_find, orig_page, orig_sleep = t.find_target, t.Page, t.time.sleep
        t.find_target = lambda host: {"url": t.LOGIN_URL} if host == "accounts.havail.sabre.com" else None
        t.Page = FakePage
        t.time.sleep = lambda _s: None
        try:
            ok = t.launch_and_login({}, logs.append, threading.Event(),
                                    push_resend_interval=0.0, max_push_resends=5)
            self.assertFalse(ok)
            self.assertEqual(clicks, 6)  # 최초 1회 + 자동 재전송 5회
            self.assertTrue(any("5회 모두 미승인" in m for m in logs))
        finally:
            t.find_target, t.Page, t.time.sleep = orig_find, orig_page, orig_sleep

    def test_run_job_auto_relogins_and_resumes_interrupted_date(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            orig_root, orig_conn, orig_login, orig_qd = c.OUTPUT_ROOT, t.Terminal.connect, t.launch_and_login, t.query_date
            c.OUTPUT_ROOT = Path(tmp)
            relogins, attempts = 0, {}
            class FakeTerm:
                mode = "API"
                def minimize(self): pass
                def cmd(self, _txt): return "IGD"
                def close(self): pass
            def fake_connect(cls=None, prefer_api=True):
                return FakeTerm()
            def fake_login(cfg, log, stop, force_relogin=False, **_kw):
                nonlocal relogins
                relogins += 1
                return True
            def fake_qd(term, route, days, dep):
                attempts[dep] = attempts.get(dep, 0) + 1
                if dep == date(2026, 12, 2) and attempts[dep] == 1:
                    raise t.SessionExpired("expired mid-loop")
                if dep == date(2026, 12, 1):
                    return 340000
                if dep == date(2026, 12, 2):
                    return 364000
                return c.ERR
            t.Terminal.connect = classmethod(fake_connect)
            t.launch_and_login = fake_login
            t.query_date = fake_qd
            try:
                route = {"region": "중경", "origin": "ICN", "destination": "CKG", "airline": "CA",
                         "depFlight": "CA440", "retFlight": "CA439"}
                out = t.run_job(route, 3, date(2026, 12, 1), date(2026, 12, 3), date(2026, 11, 20),
                                lambda *_a: None, threading.Event(), background=False, cfg={"agentId": "x"})
                self.assertIsNotNone(out)
                self.assertEqual(relogins, 1)
                self.assertEqual(attempts[date(2026, 12, 2)], 2)
                self.assertEqual(attempts[date(2026, 12, 3)], 2)
                ws = c.load_workbook(out).active
                rows = [(r[0], r[1]) for r in ws.iter_rows(min_row=2, values_only=True)]
                self.assertEqual(rows, [("2026-12-01", 340000), ("2026-12-02", 364000), ("2026-12-03", c.SOLD)])
            finally:
                c.OUTPUT_ROOT, t.Terminal.connect, t.launch_and_login, t.query_date = orig_root, orig_conn, orig_login, orig_qd

    def test_names(self):
        route = {"region": "푸꾸옥", "origin": "ICN", "destination": "PQC", "airline": "VJ"}
        self.assertEqual(c.output_path(route, 3, date(2026, 11, 19)).name, "20261119 조회_ICNPQC_VJ_플러스3.xlsx")
        self.assertEqual(c.basis_text({**route, "region": "중경", "airline": "CA"}, 3), "인천/충칭 CA *+ 3 조회기준")

    def test_route_and_workbook(self):
        self.assertNotIn("region", [k for _, k in app_mod.FIELDS])
        r = c.normalize_route({"origin": "icn", "destination": "tao", "airline": "ke",
                               "depFlight": "ke 843", "retFlight": "KE844", "days": "3, 2", "endDate": "2027-10-31"})
        self.assertEqual(r["days"], [2, 3])
        self.assertEqual(r["routeGroup"], "ICN-TAO")
        self.assertEqual(r["region"], "칭다오")
        r_new = c.normalize_route({"origin": "ICN", "destination": "bkk", "airline": "KE",
                                   "depFlight": "KE651", "retFlight": "KE652", "days": "3", "endDate": "2027-10-31"})
        self.assertEqual(r_new["region"], "BKK")
        self.assertEqual((r_new["pax"], r_new["bookingClass"], r_new["fareOnly"]), (1, "", True))
        r_opt = c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE",
                                   "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31",
                                   "pax": "4", "bookingClass": "j", "fareOnly": False})
        self.assertEqual((r_opt["pax"], r_opt["bookingClass"], r_opt["fareOnly"]), (4, "J", False))
        with self.assertRaises(ValueError):
            c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE",
                               "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31", "pax": "0"})
        with self.assertRaises(ValueError):
            c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE",
                               "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31", "bookingClass": "YM"})
        r2 = c.normalize_route({"routeGroup": "icn-dad_pm", "region": "다낭", "origin": "ICN", "destination": "DAD",
                                "airline": "KE", "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-10-31"})
        self.assertEqual(r2["routeGroup"], "ICN-DAD_PM")
        grouped = c.group_routes([r, r2, {**r2, "enabled": False}])
        self.assertEqual(list(grouped.keys()), ["ICN-TAO", "ICN-DAD_PM"])
        self.assertEqual(len(grouped["ICN-DAD_PM"]), 1)
        with self.assertRaises(ValueError):
            c.normalize_route({"region": "x", "days": ""})

    def test_routes_csv_export_and_import(self):
        routes = [
            c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE", "depFlight": "KE843",
                               "retFlight": "KE844", "days": "2,3", "endDate": "2027-10-31", "pax": 1, "bookingClass": "", "fareOnly": True}),
            c.normalize_route({"routeGroup": "ICN-DAD_S", "origin": "ICN", "destination": "DAD", "airline": "KE", "depFlight": "KE457",
                               "retFlight": "KE458", "days": "3", "endDate": "2027-10-31", "pax": 4, "bookingClass": "S", "fareOnly": False, "enabled": False}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "routes.csv"
            c.export_routes_csv(csv_path, routes)
            self.assertTrue(csv_path.read_bytes().startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
            loaded = c.import_routes_csv(csv_path)
            self.assertEqual(loaded, routes)

            # CP949 인코딩 + 엑셀 슬래시 날짜 + '최저가' 표기 불러오기 지원
            cp949_path = Path(tmp) / "cp949.csv"
            cp949_path.write_text(
                "노선그룹,출발지,도착지,항공사,출국편,귀국편,항공일수,조회종료일,조회인원,조회클래스,운임기준,사용\n"
                'ICN-TAO,ICN,TAO,KE,KE843,KE844,"2,3",2027/10/5,2,최저가,TOTAL KRW,사용\n',
                encoding="cp949",
            )
            loaded2 = c.import_routes_csv(cp949_path)
            self.assertEqual(len(loaded2), 1)
            self.assertEqual((loaded2[0]["days"], loaded2[0]["endDate"], loaded2[0]["pax"], loaded2[0]["bookingClass"], loaded2[0]["fareOnly"]),
                             ([2, 3], "2027-10-05", 2, "", False))

            # CP949 + 탭(\t) 구분 CSV 불러오기 지원
            tsv_path = Path(tmp) / "tab.csv"
            tsv_path.write_text(
                "노선그룹\t출발지\t도착지\t항공사\t출국편\t귀국편\t항공일수\t조회종료일\t조회인원\t조회클래스\t운임기준\t사용\n"
                "ICN-CKG\tICN\tCKG\tCA\tCA440\tCA439\t3\t2027-10-31\t4\tY\tFARE KRW\t사용\n",
                encoding="cp949",
            )
            loaded_tsv = c.import_routes_csv(tsv_path)
            self.assertEqual(len(loaded_tsv), 1)
            self.assertEqual((loaded_tsv[0]["routeGroup"], loaded_tsv[0]["pax"], loaded_tsv[0]["bookingClass"]), ("ICN-CKG", 4, "Y"))

            # 잘못된 행은 행 번호와 함께 ValueError 발생
            bad_path = Path(tmp) / "bad.csv"
            bad_path.write_text("노선그룹,출발지,도착지,항공사,출국편,귀국편,항공일수,조회종료일,조회인원\nICN-TAO,ICN,TAO,KE,KE843,KE844,2,2027-10-31,99\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "2행 오류"):
                c.import_routes_csv(bad_path)

    def _run_with_gui(self, routes, fn):
        from PySide6.QtWidgets import QApplication
        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            routes_path = Path(tmp) / "sabre-routes.json"
            config_path = Path(tmp) / "sabre-config.json"
            c.save_routes(routes_path, routes)
            orig_path = app_mod.ROUTES_PATH
            orig_cfg_path = app_mod.CONFIG_PATH
            app_mod.ROUTES_PATH = routes_path
            app_mod.CONFIG_PATH = config_path
            gui = app_mod.App()
            try:
                fn(gui, Path(tmp), routes_path, qt_app)
            finally:
                app_mod.ROUTES_PATH = orig_path
                app_mod.CONFIG_PATH = orig_cfg_path
                gui.quit_app()
                qt_app.processEvents()

    def test_manage_window_inline_edit_merge_copy_paste(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QComboBox, QLineEdit, QMessageBox

        seed = [c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE",
                                   "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31"})]

        def body(gui, tmp, routes_path, qt_app):
            self.assertIsNone(gui.manage_win)
            gui.open_manage_window()
            mgr = gui.manage_win
            self.assertIsNotNone(mgr)
            # 조회시작일이 공란이면 표에 메인 화면의 시작일 값을 표시하되 저장값은 공란 유지
            start_col = app_mod.MANAGE_COLS.index("startDate")
            self.assertEqual(mgr.table.item(0, start_col).text(), gui.start_edit.text())
            gui.start_edit.setText("2026-12-03")
            gui._on_main_start_finished()
            self.assertEqual(mgr.table.item(0, start_col).text(), "2026-12-03")
            self.assertEqual(mgr.close_sc.key().toString(), "Ctrl+Q")
            self.assertTrue(bool(mgr.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint))
            app_mod.toggle_window_maximize(mgr)
            self.assertTrue(mgr.isMaximized())
            app_mod.toggle_window_maximize(mgr)
            self.assertFalse(mgr.isMaximized())
            gui.open_manage_window()
            self.assertIs(gui.manage_win, mgr)
            mgr.start_row_edit(0, focus_col=app_mod.MANAGE_COLS.index("pax"))
            self.assertIsNotNone(mgr.edit_state)
            self.assertIsInstance(mgr.edit_state["widgets"]["fareOnly"], QComboBox)
            self.assertIsInstance(mgr.edit_state["widgets"]["enabled"], QComboBox)
            self.assertIsInstance(mgr.edit_state["widgets"]["pax"], QLineEdit)
            self.assertIn("startDate", mgr.edit_state["widgets"])
            rg_edit = mgr.edit_state["widgets"]["routeGroup"]
            rg_edit.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
            self.assertEqual(rg_edit.cursorPosition(), len(rg_edit.text()))
            rg_edit.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier))
            self.assertEqual(rg_edit.cursorPosition(), 0)
            mgr.edit_state["widgets"]["pax"].setText("4")
            mgr.edit_state["widgets"]["bookingClass"].setText("S")
            mgr.edit_state["widgets"]["startDate"].setText("2026-12-15")
            mgr.edit_state["widgets"]["fareOnly"].setCurrentText("TOTAL KRW")
            mgr.edit_state["widgets"]["enabled"].setCurrentText("중지")
            self.assertTrue(mgr.commit_row_edit())
            self.assertIsNone(mgr.edit_state)
            saved = c.load_routes(routes_path)
            self.assertEqual((saved[0]["startDate"], saved[0]["pax"], saved[0]["bookingClass"], saved[0]["fareOnly"], saved[0]["enabled"]),
                             ("2026-12-15", 4, "S", False, False))
            self.assertEqual(c.effective_start(saved[0], date(2026, 11, 23)), date(2026, 12, 15))
            self.assertEqual(c.effective_start(saved[0], date(2027, 1, 5)), date(2027, 1, 5))
            mgr.add_route_row()
            self.assertEqual(mgr.table.rowCount(), 2)
            mgr.cancel_row_edit()
            self.assertEqual(mgr.table.rowCount(), 1)
            mgr.table.setCurrentCell(0, 0)
            mgr.copy_route_row()
            self.assertEqual((len(gui.routes), mgr.table.currentRow()), (2, 1))
            self.assertIsNot(gui.routes[1]["days"], gui.routes[0]["days"])
            self.assertEqual(mgr.table.rowSpan(0, 0), 2)
            mgr.start_row_edit(1, focus_col=0)
            self.assertEqual(mgr.table.rowSpan(0, 0), 1)
            mgr.cancel_row_edit()
            self.assertEqual(mgr.table.rowSpan(0, 0), 2)
            self.assertEqual([a.text() for a in mgr.build_context_menu(-1).actions()], ["노선 추가", "붙여넣기로 노선 추가", "", "되돌리기 (Ctrl+Z)"])
            self.assertEqual(mgr.blank_zone.height(), 52)
            self.assertEqual(mgr.table.verticalScrollMode(), mgr.table.ScrollMode.ScrollPerPixel)
            self.assertEqual([a.text() for a in mgr.build_context_menu(0).actions()], ["노선 복사", "노선 삭제", "최종 조회일 업데이트", "", "되돌리기 (Ctrl+Z)"])
            self.assertEqual(mgr.table.currentRow(), 0)
            warned = []
            orig_warn = QMessageBox.warning
            QMessageBox.warning = staticmethod(lambda _p, title, msg: warned.append((title, msg)))
            try:
                mgr.add_route_row()
                self.assertEqual(
                    (mgr.edit_state["widgets"]["pax"].text(), mgr.edit_state["widgets"]["bookingClass"].text(),
                     mgr.edit_state["widgets"]["fareOnly"].currentText(), mgr.edit_state["widgets"]["enabled"].currentText()),
                    ("4", "Y", "FARE KRW", "사용"),
                )
                self.assertTrue(mgr.commit_row_edit())
                self.assertEqual((len(warned), len(gui.routes)), (1, 2))
            finally:
                QMessageBox.warning = orig_warn
            mgr.add_route_row()
            mgr.edit_state["widgets"]["origin"].setText("ICN")
            mgr.edit_state["widgets"]["airline"].setText("KE")
            self.assertTrue(mgr.commit_row_edit())
            self.assertFalse(c.is_complete_route(gui.routes[2]))
            self.assertEqual(gui.job_entries, [])
            self.assertEqual(cli.select_jobs(gui.routes, select_all=True), [])
            mgr.start_row_edit(2, focus_col=2)
            mgr.edit_state["widgets"]["destination"].setText("DAD")
            mgr.edit_state["widgets"]["depFlight"].setText("KE457")
            mgr.edit_state["widgets"]["retFlight"].setText("KE458")
            mgr.edit_state["widgets"]["days"].setText("2,3")
            mgr.edit_state["widgets"]["endDate"].setText("2027-10-31")
            self.assertTrue(mgr.commit_row_edit())
            self.assertTrue(c.is_complete_route(gui.routes[2]))
            mgr.search_edit.setText("KE 458")
            self.assertEqual([mgr._row_route_index(r) for r in range(mgr.table.rowCount())], [2])
            mgr.search_edit.setText("icndad")
            self.assertEqual([mgr._row_route_index(r) for r in range(mgr.table.rowCount())], [2])
            mgr.search_edit.setText("tao")
            self.assertEqual([mgr._row_route_index(r) for r in range(mgr.table.rowCount())], [0, 1])
            mgr.search_edit.setText("")
            self.assertEqual([mgr._row_route_index(r) for r in range(mgr.table.rowCount())], [0, 1, 2])
            mgr.table.setCurrentCell(2, 0)
            mgr.on_f2()
            self.assertEqual(mgr.edit_state["row"], 2)
            mgr.cancel_row_edit()
            end_col = app_mod.MANAGE_COLS.index("endDate")
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(2, end_col)
            # 셀 클릭 시 해당 행 전체가 붉은 계통(#fee2e2)으로 강조되고 다른 행은 기본색 유지
            self.assertEqual(mgr.table.item(2, 1).background().color().name().lower(), "#fee2e2")
            self.assertNotEqual(mgr.table.item(0, 1).background().color().name().lower(), "#fee2e2")
            # 병합된 노선그룹(0열, 0~1행 병합) 클릭 시 병합된 모든 행 전체가 붉은 계통으로 강조됨
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(0, 0)
            self.assertEqual(mgr.table.item(0, 1).background().color().name().lower(), "#fee2e2")
            self.assertEqual(mgr.table.item(1, 1).background().color().name().lower(), "#fee2e2")
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(2, end_col)
            self.assertEqual(mgr.copy_selected_cells(), "2027-10-31")
            mgr.table.item(0, end_col).setSelected(True)
            mgr.table.item(1, end_col).setSelected(True)
            self.assertTrue(mgr.paste_to_selected_cells("2027/12/25"))
            self.assertEqual((gui.routes[0]["endDate"], gui.routes[1]["endDate"]), ("2027-12-25", "2027-12-25"))
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(0, app_mod.MANAGE_COLS.index("pax"))
            self.assertTrue(mgr.paste_to_selected_cells("3\tM\n2\tQ\n"))
            self.assertEqual((gui.routes[0]["pax"], gui.routes[0]["bookingClass"]), (3, "M"))
            self.assertEqual((gui.routes[1]["pax"], gui.routes[1]["bookingClass"]), (2, "Q"))
            errs = []
            orig_crit = QMessageBox.critical
            QMessageBox.critical = staticmethod(lambda _p, title, msg: errs.append((title, msg)))
            try:
                mgr.table.clearSelection()
                mgr.table.setCurrentCell(0, app_mod.MANAGE_COLS.index("pax"))
                self.assertFalse(mgr.paste_to_selected_cells("99"))
                self.assertEqual((len(errs), gui.routes[0]["pax"]), (1, 3))
            finally:
                QMessageBox.critical = orig_crit
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(2, 0)
            excel_tsv = (
                "노선그룹\t출발지\t도착지\t항공사\t출국편\t귀국편\t항공일수\t조회시작일\t조회종료일\t조회인원\t조회클래스\t운임기준\t사용\n"
                "ICN-DAD\tICN\tDAD\tKE\tKE457\tKE458\t2,3\t\t2027-10-31\t4\tY\tFARE KRW\t사용\n"
                "ICN-BKK-LCC\tICN\tBKK\tLJ\tLJ001\tLJ002\t3\t2026/12/1\t2027/2/26\t4\tY\tTOTAL KRW\t중지\n"
            )
            self.assertTrue(mgr.paste_to_selected_cells(excel_tsv))
            self.assertEqual(len(gui.routes), 4)
            self.assertEqual((gui.routes[3]["routeGroup"], gui.routes[3]["depFlight"], gui.routes[3]["startDate"],
                              gui.routes[3]["endDate"], gui.routes[3]["fareOnly"], gui.routes[3]["enabled"]),
                             ("ICN-BKK-LCC", "LJ001", "2026-12-01", "2027-02-26", False, False))
            # 노선 추가(신규 인라인 행) 상태에서 4개 행 붙여넣기 시 4개 신규 노선 즉시 추가
            four_rows = (
                "ICN-NEW\tICN\tBKK\tLJ\tLJ101\tLJ102\t3\t\t2027-03-01\t4\tY\tFARE KRW\t사용\n"
                "ICN-NEW\tICN\tBKK\tTW\tTW201\tTW202\t3\t\t2027-03-01\t4\tY\tFARE KRW\t사용\n"
                "ICN-NEW\tICN\tBKK\tYP\tYP301\tYP302\t3\t\t2027-03-01\t4\tY\tFARE KRW\t사용\n"
                "ICN-NEW\tICN\tBKK\tZE\tZE401\tZE402\t3\t\t2027-03-01\t4\tY\tFARE KRW\t사용\n"
            )
            mgr.add_route_row()
            mgr._handle_inline_multi_paste(four_rows, 0)
            self.assertIsNone(mgr.edit_state)
            self.assertEqual(len(gui.routes), 8)
            self.assertEqual([r["depFlight"] for r in gui.routes[4:]], ["LJ101", "TW201", "YP301", "ZE401"])
            # 빈 공간 붙여넣기(force_append=True)로도 4개 행이 기존 행 덮어쓰기 없이 신규 추가됨
            self.assertTrue(mgr.paste_to_selected_cells(four_rows, force_append=True))
            self.assertEqual(len(gui.routes), 12)
            mgr.close()
            qt_app.processEvents()
            gui.routes = [
                c.normalize_route({"routeGroup": "ICN-BKK-LCC", "origin": "ICN", "destination": "BKK", "airline": "LJ",
                                   "depFlight": "LJ001", "retFlight": "LJ002", "days": "3", "endDate": "2027-02-26"}),
                c.normalize_route({"routeGroup": "ICN-TAO-KE", "origin": "ICN", "destination": "TAO", "airline": "KE",
                                   "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31"}),
                c.normalize_route({"routeGroup": "ICN-DAD-KE", "origin": "ICN", "destination": "DAD", "airline": "KE",
                                   "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-10-31"}),
            ]
            gui.open_manage_window()
            self.assertEqual([c.route_group(r) for r in gui.routes], ["ICN-TAO-KE", "ICN-DAD-KE", "ICN-BKK-LCC"])
            self.assertEqual(list(gui.group_cards.keys()), ["ICN-TAO-KE", "ICN-DAD-KE", "ICN-BKK-LCC"])
            # 강조된 행을 한 번 더 좌클릭하면 선택 해제되어 원래 배경색으로 복원
            from PySide6.QtCore import QEvent, QPointF
            from PySide6.QtGui import QMouseEvent
            mgr2 = gui.manage_win
            mgr2.show()
            qt_app.processEvents()
            mgr2.table.setCurrentCell(0, 1)
            mgr2._update_row_highlight()
            self.assertEqual(mgr2._selected_visual_rows(), {0})
            self.assertEqual(mgr2.table.item(0, 1).background().color().name().lower(), "#fee2e2")
            rect = mgr2.table.visualItemRect(mgr2.table.item(0, 1))
            pt = QPointF(rect.center())
            press = QMouseEvent(QEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            rel = QMouseEvent(QEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            mgr2.eventFilter(mgr2.table.viewport(), press)
            mgr2.eventFilter(mgr2.table.viewport(), rel)
            self.assertEqual(mgr2._selected_visual_rows(), set())
            self.assertNotEqual(mgr2.table.item(0, 1).background().color().name().lower(), "#fee2e2")
            gui.manage_win.close()

        self._run_with_gui(seed, body)

    def test_manage_window_undo_and_cli_undo_routes(self):
        seed = [c.normalize_route({
            "routeGroup": "ICN-TAO", "origin": "ICN", "destination": "TAO", "airline": "KE",
            "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": "2027-10-31",
        })]

        def body(gui, tmp, rp, qt_app):
            from PySide6.QtCore import QEvent, Qt
            from PySide6.QtGui import QKeyEvent
            from PySide6.QtWidgets import QMessageBox

            gui.open_manage_window()
            mgr = gui.manage_win
            mgr.show()
            qt_app.processEvents()

            self.assertEqual(mgr.undo_sc.key().toString(), "Ctrl+Z")
            self.assertFalse(mgr.undo_btn.isEnabled())

            # 1) 노선 복사
            mgr.table.setCurrentCell(0, 0)
            mgr.copy_route_row()
            self.assertEqual(len(gui.routes), 2)
            self.assertTrue(mgr.undo_btn.isEnabled())

            # 2) 인라인 수정
            mgr.start_row_edit(0, focus_col=0)
            mgr.edit_state["widgets"]["airline"].setText("CA")
            self.assertTrue(mgr.commit_row_edit())
            self.assertEqual(gui.routes[0]["airline"], "CA")

            # 3) 셀 붙여넣기
            mgr.table.clearSelection()
            mgr.table.setCurrentCell(0, app_mod.MANAGE_COLS.index("endDate"))
            self.assertTrue(mgr.paste_to_selected_cells("2027-12-31"))
            self.assertEqual(gui.routes[0]["endDate"], "2027-12-31")

            # 4) 노선 삭제
            orig_q = QMessageBox.question
            QMessageBox.question = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Yes)
            try:
                mgr.table.setCurrentCell(0, 0)
                mgr.delete_route_row()
            finally:
                QMessageBox.question = orig_q
            self.assertEqual(len(gui.routes), 1)

            # 되돌리기 버튼으로 삭제 복구
            mgr.undo_btn.click()
            self.assertEqual(len(gui.routes), 2)
            self.assertEqual(gui.routes[0]["endDate"], "2027-12-31")

            # 검색창 포커스(텍스트 undo 없음)에서도 Ctrl+Z로 붙여넣기 되돌리기
            mgr.search_edit.setFocus()
            ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(mgr.eventFilter(mgr.search_edit, ev))
            self.assertEqual(gui.routes[0]["endDate"], "2027-10-31")

            # 단축키 핸들러로 수정·복사 순차 되돌리기 -> 초기 상태 복원
            mgr.on_undo_shortcut()
            self.assertEqual(gui.routes[0]["airline"], "KE")
            mgr.on_undo_shortcut()
            self.assertEqual(len(gui.routes), 1)
            self.assertFalse(mgr.undo_btn.isEnabled())
            mgr.close()

            # CLI --undo-routes로 직전 파일 백업 복원 검증
            cli_rp = tmp / "cli_routes.json"
            c.save_routes(cli_rp, seed, backup_dir=tmp / "backups")
            modified = seed + [c.normalize_route({
                "routeGroup": "ICN-DAD", "origin": "ICN", "destination": "DAD", "airline": "KE",
                "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-11-30",
            })]
            c.save_routes(cli_rp, modified, backup_dir=tmp / "backups")
            self.assertEqual(len(c.load_routes(cli_rp)), 2)

            import io
            import json
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["--undo-routes", "--routes", str(cli_rp)])
            self.assertEqual(code, 0)
            res = json.loads(buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertEqual(res["routeCount"], 1)
            self.assertEqual(len(c.load_routes(cli_rp)), 1)

        self._run_with_gui(seed, body)

    def test_main_window_cards_search_and_menus(self):
        seed = [c.normalize_route({"origin": "ICN", "destination": "DAD", "airline": "KE",
                                   "depFlight": "KE457", "retFlight": "KE458", "days": "2,3", "endDate": "2027-10-31"})]

        def body(gui, tmp, _rp, _qt):
            self.assertEqual(len(gui.job_entries), 2)
            g0, cb0, _, _ = gui.job_entries[0]
            _, cb1, _, _ = gui.job_entries[1]
            self.assertTrue(cb0.isEnabled())
            self.assertEqual(gui.group_cards[g0][1].text(), "전체선택")
            cb0.setChecked(True)
            gui.update_detail_states()
            self.assertFalse(cb1.isChecked())
            self.assertEqual((gui.group_cards[g0][1].text(), gui.all_toggle_btn.text()), ("전체해제", "전체 해제"))
            gui.toggle_all_jobs()
            self.assertEqual((gui.group_cards[g0][1].text(), gui.all_toggle_btn.text(), gui.selected_jobs()),
                             ("전체선택", "전체 선택", []))
            gui.main_search_edit.setText("KE457")
            self.assertFalse(gui.group_cards[g0][0].isHidden())
            cb0.setChecked(True)
            gui.main_search_edit.setText("NO_MATCH_XYZ")
            self.assertTrue(gui.group_cards[g0][0].isHidden())
            self.assertEqual(len(gui.selected_jobs()), 1)
            gui.main_search_edit.setText("")
            self.assertFalse(gui.group_cards[g0][0].isHidden())
            self.assertFalse(gui.isMaximized())
            app_mod.toggle_window_maximize(gui)
            self.assertTrue(gui.isMaximized())
            app_mod.toggle_window_maximize(gui)
            self.assertFalse(gui.isMaximized())
            self.assertEqual([a.text() for a in gui.menuBar().actions()], ["파일", "설정", "도움말"])
            self.assertEqual((gui.schedule_action.text(), gui.schedule_action.shortcut().toString()), ("주간 예약 실행 편성", "Ctrl+T"))
            self.assertEqual((gui.max_action.text(), gui.max_action.shortcut().toString()), ("최대화", "Alt+Enter"))
            self.assertEqual((gui.quit_action.text(), gui.quit_action.shortcut().toString()), ("끝내기", "Ctrl+Q"))
            settings_items = [a for a in gui.settings_menu.actions() if not a.isSeparator()]
            self.assertEqual(
                [a.text() for a in settings_items],
                ["로그인 정보", "엑셀 저장 경로", "조회 노선 관리", "노선 백업 관리", "팀 노선 공유방 관리", "방 노선 변경 이력", "주간 예약 실행 편성", "다크 모드"],
            )
            self.assertEqual(
                [a.shortcut().toString() for a in settings_items],
                ["Ctrl+L", "Ctrl+E", "Ctrl+R", "Ctrl+B", "Ctrl+G", "Ctrl+H", "Ctrl+T", "Ctrl+Shift+D"],
            )
            dlg = app_mod.LoginDialog(gui, saved_cfg={"agentId": "4028", "password": "secret", "pcc": "R4D8", "remember": True}, submit_label="저장")
            self.assertIn("4**8", dlg.saved_summary_text)
            self.assertIn("******", dlg.saved_summary_text)
            self.assertIn("R**8", dlg.saved_summary_text)
            self.assertNotIn("secret", dlg.saved_summary_text)
            dlg.pw_edit.setText("newpw")
            dlg.submit()
            self.assertEqual(dlg.result_data, {"agentId": "4028", "password": "newpw", "pcc": "R4D8", "remember": True})
            out_dlg = app_mod.OutputPathDialog(gui, tmp)
            out_dlg.path_edit.setText(str(tmp / "fares"))
            out_dlg.submit()
            self.assertEqual(out_dlg.result_path, str(tmp / "fares"))

        self._run_with_gui(seed, body)

    def test_main_window_dates_progress_and_single_date(self):
        import time
        from datetime import timedelta as td
        from PySide6.QtWidgets import QMessageBox

        seed = [c.normalize_route({"origin": "ICN", "destination": "DAD", "airline": "KE",
                                   "depFlight": "KE457", "retFlight": "KE458", "days": "2,3", "endDate": "2027-10-31"})]

        def body(gui, tmp, _rp, _qt):
            self.assertEqual(gui.start_edit.text(), (date.today() + td(3)).isoformat())
            gui.start_edit.setText("20261205")
            gui.start_edit.editingFinished.emit()
            self.assertEqual(gui.start_edit.text(), "2026-12-05")
            gui.end_edit.setText("20270315")
            gui.end_edit.editingFinished.emit()
            self.assertEqual(gui.end_edit.text(), "2027-03-15")
            self.assertEqual(c.normalize_date_text("20261399"), "20261399")
            gui.start_edit.setText("2026-01-31")
            for m, exp in ((1, "2026-02-28"), (3, "2026-04-30"), (6, "2026-07-31"), (12, "2027-01-31")):
                gui.set_end_preset(m)
                self.assertEqual(gui.end_edit.text(), exp)
            prog_events = []
            orig_run, orig_log = t.run_job, gui.log
            def fake_run_job(route, days, start, end, today, log, stop, **_kw):
                n = (end - start).days + 1
                for i in range(1, n + 1):
                    log(f"[{i}/{n}]", (i, n))
                return tmp / f"{route['airline']}_{days}.xlsx"
            gui.log = lambda msg, progress=None: prog_events.append(progress) if progress else None
            t.run_job = fake_run_job
            try:
                r1 = {**gui.routes[0], "endDate": "2026-12-02"}
                r2 = {**gui.routes[0], "routeGroup": "ICN-DAD-OZ", "airline": "OZ", "depFlight": "OZ101", "endDate": "2026-12-03"}
                gui.worker([(r1, 2, date(2026, 12, 1), date(2026, 12, 2)),
                            (r2, 3, date(2026, 12, 1), date(2026, 12, 3))])
                self.assertEqual(prog_events, [(0, 5), (1, 5), (2, 5), (2, 5), (3, 5), (4, 5), (5, 5), (5, 5)])
            finally:
                t.run_job, gui.log = orig_run, orig_log
            r_no_end = c.normalize_route({"origin": "ICN", "destination": "TAO", "airline": "KE",
                                          "depFlight": "KE843", "retFlight": "KE844", "days": "2", "endDate": ""})
            self.assertTrue(c.is_complete_route(r_no_end))
            self.assertIsNone(c.effective_end(r_no_end, None))
            self.assertEqual(c.effective_end(r_no_end, date(2027, 5, 1)), date(2027, 5, 1))
            r_bounded = c.normalize_route({"origin": "ICN", "destination": "BKK", "airline": "LJ",
                                           "depFlight": "LJ001", "retFlight": "LJ002", "days": "3",
                                           "startDate": "2026-12-10", "endDate": "2027-02-26"})
            self.assertEqual(c.effective_end(r_bounded, date(2027, 11, 1)), date(2027, 2, 26))
            self.assertEqual(c.effective_end(r_bounded, date(2027, 1, 15)), date(2027, 1, 15))
            valid_p, issues_p = c.plan_jobs([(r_no_end, 2), (r_bounded, 3)], date(2027, 3, 1), None)
            self.assertEqual((valid_p, len(issues_p)), ([], 2))
            warns = []
            orig_w = QMessageBox.warning
            QMessageBox.warning = staticmethod(lambda _p, title, msg: warns.append((title, msg)))
            try:
                gui.job_entries[0][1].setChecked(True)
                gui.start_edit.setText("2028-01-01")
                gui.end_edit.setText("")
                gui.start_run()
                self.assertEqual(len(warns), 1)
                self.assertTrue(gui.run_btn.isEnabled())
                gui.job_entries[0][1].setChecked(False)
            finally:
                QMessageBox.warning = orig_w
            gui.start_edit.setText("2027-05-01")
            gui.end_edit.setText("")
            gui.single_date_chk.setChecked(True)
            self.assertEqual((gui.start_lbl.text(), gui.end_lbl.text(), gui.end_edit.text()), ("한국출발일", "한국도착일", "2027-05-04"))
            self.assertTrue(all(b.isHidden() for b in gui.preset_btns))
            self.assertFalse(gui.single_pax_edit.isHidden())
            self.assertEqual((gui.single_pax_edit.text(), gui.run_btn.text(), gui.run_btn.objectName()), ("1", "▶ 최저가 확인", "SuccessBtn"))
            self.assertEqual([cb.text() for _, cb, _, _ in gui.job_entries if not cb.isHidden()], ["KE457/458"])
            captured_single = []
            orig_sw = gui.single_date_worker
            gui.single_date_worker = lambda planned, s, e, pax=1: captured_single.append((planned, s, e, pax))
            try:
                gui.job_entries[0][1].setChecked(True)
                gui.single_pax_edit.setText("2")
                gui.start_run()
                for _ in range(30):
                    if captured_single:
                        break
                    time.sleep(0.02)
                self.assertEqual((len(captured_single), captured_single[0][3], captured_single[0][0][0][0]["pax"]), (1, 2, 2))
                self.assertEqual((gui.run_btn.text(), gui.run_btn.objectName()), ("Ⅱ 일시정지", "PrimaryBtn"))
                self.assertEqual(gui.stop_btn.text(), "")
                self.assertEqual((gui.stop_btn.width(), gui.stop_btn.height()), (28, 28))
                self.assertEqual(gui.stop_btn.accessibleName(), "조회 정지")
                self.assertTrue(gui.stop_btn.isEnabled())
                gui.on_run_button_click()
                self.assertTrue(gui.pause.is_set())
                self.assertFalse(gui.stop.is_set())
                self.assertEqual(gui.run_btn.text(), "▶ 이어서 조회")
                gui.on_run_button_click()
                self.assertFalse(gui.pause.is_set())
                self.assertEqual(gui.run_btn.text(), "Ⅱ 일시정지")
                gui.on_run_button_click()
                gui.stop_btn.click()
                self.assertTrue(gui.stop.is_set())
                self.assertFalse(gui.pause.is_set())
                self.assertEqual(gui.run_btn.text(), "정지 중...")
                self.assertFalse(gui.run_btn.isEnabled())
                self.assertFalse(gui.stop_btn.isEnabled())
                gui.reset_buttons()
                self.assertEqual((gui.run_btn.text(), gui.run_btn.objectName()), ("▶ 최저가 확인", "SuccessBtn"))
                self.assertFalse(gui.stop_btn.isEnabled())
                gui.pause.set()
                gui._begin_running()
                self.assertFalse(gui.stop.is_set())
                self.assertFalse(gui.pause.is_set())
                gui.reset_buttons()
                gui.job_entries[0][1].setChecked(False)
            finally:
                gui.single_date_worker = orig_sw
            gui.single_date_chk.setChecked(False)
            self.assertEqual((gui.start_lbl.text(), gui.end_lbl.text(), gui.end_edit.text()), ("시작일", "종료일", ""))
            self.assertTrue(gui.single_pax_edit.isHidden())
            self.assertEqual([cb.text() for _, cb, _, _ in gui.job_entries if not cb.isHidden()], ["KE457/458 +2", "KE457/458 +3"])
            gui.start_edit.setText("2026-12-01")
            gui.end_edit.setText("2026-12-05")
            gui.single_date_chk.setChecked(True)
            self.assertEqual(gui.end_edit.text(), "2026-12-05")
            gui.single_date_chk.setChecked(False)
            self.assertEqual(gui.end_edit.text(), "2026-12-05")

        self._run_with_gui(seed, body)

    def test_log_window_replay_single_date_result(self):
        seed = [c.normalize_route({"origin": "ICN", "destination": "CXR", "airline": "VN",
                                   "depFlight": "VN441", "retFlight": "VN440", "days": "4", "endDate": "2027-10-31"})]

        def body(gui, _tmp, _rp, qt_app):
            try:
                gui.open_log_window()
                qt_app.processEvents()
                self.assertIsNotNone(gui.log_win)
                self.assertEqual(gui.log_win.replay_btn.text(), "결과 다시보기")
                self.assertFalse(gui.log_win.replay_btn.isEnabled())

                title = "최저가 확인 (2027-02-04 ~ 2027-02-08 · 6명)"
                result_body = "최저가: WE205 410,000원"
                gui._show_single_date_result(title, result_body)
                qt_app.processEvents()

                self.assertEqual(gui._last_single_result, (title, result_body))
                self.assertTrue(gui.log_win.replay_btn.isEnabled())
                self.assertIsNotNone(gui.single_result_win)

                gui.single_result_win.close()
                qt_app.processEvents()
                self.assertFalse(gui.single_result_win.isVisible())

                gui.log_win.replay_btn.click()
                qt_app.processEvents()
                self.assertTrue(gui.single_result_win.isVisible())
                self.assertEqual(gui.single_result_win.windowTitle(), title)
                self.assertEqual(gui.single_result_win.text_box.toPlainText(), result_body)

                gui.single_result_win.close()
                gui.log_win.close()
                qt_app.processEvents()

                gui._clear_logs()
                gui.open_log_window()
                qt_app.processEvents()
                self.assertTrue(gui.log_win.replay_btn.isEnabled())
                gui.log_win.replay_btn.click()
                qt_app.processEvents()
                self.assertTrue(gui.single_result_win.isVisible())
                self.assertEqual(gui.single_result_win.windowTitle(), title)
                self.assertEqual(gui.single_result_win.text_box.toPlainText(), result_body)
            finally:
                if gui.single_result_win is not None:
                    gui.single_result_win.close()
                if gui.log_win is not None:
                    gui.log_win.close()
                qt_app.processEvents()

        self._run_with_gui(seed, body)

    def test_close_to_tray_and_ctrl_q_quit(self):
        from unittest.mock import patch
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QApplication, QSystemTrayIcon

        seed = [c.normalize_route({"origin": "ICN", "destination": "DAD", "airline": "KE",
                                   "depFlight": "KE457", "retFlight": "KE458", "days": "2", "endDate": "2027-10-31"})]

        # 1) 시스템 트레이 사용 가능 환경: X 닫기 -> 숨김(트레이 유지), 클릭/더블클릭/열기 -> 복원, Ctrl+Q / 트레이 종료 -> 완전 종료
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True)):
            def body_tray(gui, _tmp, _rp, qt_app):
                self.assertIsNotNone(gui.tray_icon)
                self.assertIsNotNone(gui.tray_menu)
                labels = [a.text() for a in gui.tray_menu.actions() if not a.isSeparator()]
                self.assertEqual(labels, ["열기", "종료"])
                self.assertIs(gui.tray_menu.defaultAction(), gui.tray_open_action)

                gui.show()
                qt_app.processEvents()
                self.assertTrue(gui.isVisible())

                # X 버튼 닫기 -> 이벤트 무시 + 창 숨김 + 백그라운드 작업 유지 + 트레이 아이콘 유지
                ev = QCloseEvent()
                gui.closeEvent(ev)
                self.assertFalse(ev.isAccepted())
                self.assertFalse(gui.isVisible())
                self.assertFalse(gui.stop.is_set())
                self.assertIsNotNone(gui.tray_icon)

                # 트레이 싱글 클릭 -> 복원
                gui._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
                qt_app.processEvents()
                self.assertTrue(gui.isVisible())

                # 다시 X 숨김 후 더블 클릭 -> 복원
                ev2 = QCloseEvent()
                gui.closeEvent(ev2)
                self.assertFalse(gui.isVisible())
                gui._on_tray_activated(QSystemTrayIcon.ActivationReason.DoubleClick)
                qt_app.processEvents()
                self.assertTrue(gui.isVisible())

                # 다시 X 숨김 후 우클릭 메뉴 "열기" -> 복원
                ev3 = QCloseEvent()
                gui.closeEvent(ev3)
                self.assertFalse(gui.isVisible())
                gui.tray_open_action.trigger()
                qt_app.processEvents()
                self.assertTrue(gui.isVisible())

                # Ctrl+Q (파일 > 끝내기) -> 완전 종료 및 트레이 아이콘 정리
                tray_ref = gui.tray_icon
                hide_calls = []
                orig_hide = tray_ref.hide
                tray_ref.hide = lambda: (hide_calls.append(True), orig_hide())[1]
                quit_calls = []
                with patch.object(QApplication, "quit", staticmethod(lambda: quit_calls.append(True))):
                    gui.quit_action.trigger()
                    qt_app.processEvents()
                self.assertTrue(gui._force_quit)
                self.assertTrue(gui.stop.is_set())
                self.assertIsNone(gui.tray_icon)
                self.assertIsNone(gui.tray_menu)
                self.assertEqual(len(hide_calls), 1)
                self.assertEqual(len(quit_calls), 1)

            self._run_with_gui(seed, body_tray)

            # 트레이 우클릭 메뉴 "종료" -> 완전 종료 및 트레이 아이콘 정리
            def body_tray_quit(gui, _tmp, _rp, qt_app):
                gui.show()
                qt_app.processEvents()
                ev = QCloseEvent()
                gui.closeEvent(ev)
                self.assertFalse(gui.isVisible())
                quit_calls = []
                with patch.object(QApplication, "quit", staticmethod(lambda: quit_calls.append(True))):
                    gui.tray_quit_action.trigger()
                    qt_app.processEvents()
                self.assertTrue(gui._force_quit)
                self.assertTrue(gui.stop.is_set())
                self.assertIsNone(gui.tray_icon)
                self.assertEqual(len(quit_calls), 1)

            self._run_with_gui(seed, body_tray_quit)

            # 단일 인스턴스 IPC: 트레이 숨김 상태에서 재실행 신호(notify_existing_instance) 수신 시 기존 창 복원, 종료 후 서버 해제
            def body_single_instance(gui, _tmp, _rp, qt_app):
                import os as _os, time as _time
                key = f"SabreAutoLookupTest_{_os.getpid()}_{int(_time.time() * 1000)}"
                self.assertTrue(gui.start_instance_server(key))
                gui.show()
                qt_app.processEvents()
                ev = QCloseEvent()
                gui.closeEvent(ev)
                self.assertFalse(gui.isVisible())
                self.assertTrue(app_mod.notify_existing_instance(key, timeout_ms=500))
                for _ in range(20):
                    qt_app.processEvents()
                    if gui.isVisible():
                        break
                    _time.sleep(0.02)
                self.assertTrue(gui.isVisible())
                with patch.object(QApplication, "quit", staticmethod(lambda: None)):
                    gui.quit_app()
                    qt_app.processEvents()
                self.assertIsNone(gui._instance_server)
                self.assertFalse(app_mod.notify_existing_instance(key, timeout_ms=100))

            self._run_with_gui(seed, body_single_instance)

        # 2) 시스템 트레이 미지원 환경: X 닫기 -> 일반 종료 허용
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False)):
            def body_no_tray(gui, _tmp, _rp, _qt_app):
                self.assertIsNone(gui.tray_icon)
                ev = QCloseEvent()
                gui.closeEvent(ev)
                self.assertTrue(ev.isAccepted())
                self.assertTrue(gui.stop.is_set())

            self._run_with_gui(seed, body_no_tray)

    def test_cli_select_jobs_and_summary(self):
        import sabre_cli as cli
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_rp = root / "sabre-routes.json"
            port_dir = root / "release" / "SabreAutoLookup"
            port_dir.mkdir(parents=True)
            port_rp = port_dir / "sabre-routes.json"
            r_old = [c.normalize_route({"routeGroup": "OLD-G", "origin": "ICN", "destination": "DAD", "airline": "KE", "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-10-31"})]
            r_new = [c.normalize_route({"routeGroup": "NEW-G", "origin": "ICN", "destination": "BKK", "airline": "TG", "depFlight": "TG657", "retFlight": "TG658", "days": "3", "endDate": "2027-11-15"})]
            c.save_routes(local_rp, r_old)
            self.assertEqual(cli.resolve_routes_path(base_dir=root), local_rp)
            c.save_routes(port_rp, r_new)
            self.assertEqual(cli.resolve_routes_path(base_dir=root), port_rp)
            self.assertEqual(cli.resolve_routes_path(str(local_rp), base_dir=root), local_rp)
            top_cfg = root / "sabre-config.json"
            top_cfg.write_text('{"agentId":"A1","password":"P1","pcc":"R4D8"}\n', encoding="utf-8")
            (port_dir / "sabre-config.json").write_text('{"outputRoot":"D:/fares"}\n', encoding="utf-8")
            merged = cli.load_config(top_cfg)
            self.assertEqual((merged["agentId"], merged["outputRoot"]), ("A1", "D:/fares"))
            # 2단계 OTP 재시도 로직 및 --status JSON 점검
            import threading
            orig_ll = t.launch_and_login
            calls = []
            sleeps = []
            try:
                # 1단계 실패 -> 2단계 2회차 성공
                def fake_ll(_cfg, log_fn, _stop, **kw):
                    calls.append(kw)
                    return len(calls) == 3
                t.launch_and_login = fake_ll
                ok, att, reason = cli.login_with_otp_retry({}, lambda *_: None, threading.Event(), sleep_fn=sleeps.append)
                self.assertEqual((ok, att, reason), (True, 3, ""))
                self.assertEqual(sleeps, [600.0, 600.0])
                self.assertEqual(calls[0]["push_resend_interval"], 300.0)
                self.assertEqual(calls[0]["max_push_resends"], 5)
                self.assertEqual(calls[1]["max_push_resends"], 0)
                # 아이디/비밀번호 오류 시 즉시 중단
                calls.clear(); sleeps.clear()
                def fake_auth_fail(_cfg, log_fn, _stop, **kw):
                    log_fn("아이디/비밀번호 오류")
                    return False
                t.launch_and_login = fake_auth_fail
                ok2, att2, reason2 = cli.login_with_otp_retry({}, lambda *_: None, threading.Event(), sleep_fn=sleeps.append)
                self.assertEqual((ok2, att2), (False, 1))
                self.assertIn("아이디/비밀번호", reason2)
                self.assertEqual(sleeps, [])
            finally:
                t.launch_and_login = orig_ll
            # read_batch_status: not_found / completed / crashed(종료 PID)
            logs_d = root / "logs"
            self.assertEqual(cli.read_batch_status("20261124", logs_dir=logs_d)["status"], "not_found")
            logs_d.mkdir()
            (logs_d / "batch_20261124.json").write_text('{"ok": true, "status": "completed", "pid": 999999, "groupSummaries": ["a.xlsx"]}', encoding="utf-8")
            (logs_d / "batch_20261124.log").write_text("09:00:01 시작\n09:30:00 완료\n", encoding="utf-8")
            st = cli.read_batch_status("20261124", logs_dir=logs_d)
            self.assertEqual((st["status"], st["groupSummaries"], len(st["recentLogs"])), ("completed", ["a.xlsx"], 2))
            (logs_d / "batch_20261125.json").write_text('{"ok": true, "status": "running", "pid": 999999}', encoding="utf-8")
            st_dead = cli.read_batch_status("20261125", logs_dir=logs_d)
            self.assertEqual((st_dead["status"], st_dead["ok"]), ("crashed", False))
            # 날짜 생략 시 오늘 파일이 없으면 전날(어제) 배치 결과를 조회한다
            st_yest = cli.read_batch_status("", logs_dir=logs_d, today=date(2026, 11, 26))
            self.assertEqual((st_yest["date"], st_yest["status"]), ("20261125", "crashed"))
            # 전날에도 없으면 not_found (2일 전 파일로 오인 금지)
            self.assertEqual(cli.read_batch_status("", logs_dir=logs_d, today=date(2026, 11, 27))["status"], "not_found")
        routes = [
            c.normalize_route({"routeGroup": "ICN-TAO", "region": "칭다오", "origin": "ICN", "destination": "TAO",
                               "airline": "KE", "depFlight": "KE843", "retFlight": "KE844", "days": "2,3", "endDate": "2027-10-31"}),
            c.normalize_route({"routeGroup": "ICN-CKG", "region": "중경", "origin": "ICN", "destination": "CKG",
                               "airline": "CA", "depFlight": "CA440", "retFlight": "CA439", "days": "3", "endDate": "2027-10-31"}),
        ]
        self.assertEqual([(r["region"], d) for r, d in cli.select_jobs(routes, groups=["icn-tao"])], [("칭다오", 2), ("칭다오", 3)])
        self.assertEqual([(r["region"], d) for r, d in cli.select_jobs(routes, regions=["충칭"])], [("중경", 3)])
        self.assertEqual([(r["region"], d) for r, d in cli.select_jobs(routes, groups=["ICN-TAO"], days_filter=[2])], [("칭다오", 2)])
        self.assertEqual(cli.select_jobs(routes), [])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.xlsx"
            c.save_workbook(p, "B", {date(2026, 12, 1): 150000, date(2026, 12, 2): c.SOLD, date(2026, 12, 3): c.ERR})
            c.verify_workbook(p, "B", date(2026, 12, 1), date(2026, 12, 3))
            s = cli.summarize_workbook(p)
            self.assertEqual((s["totalDays"], s["fares"], s["soldOut"], s["errors"]), (3, 1, 2, 0))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.xlsx"
            res = {date(2026, 12, 1): 340000, date(2026, 12, 2): c.SOLD}
            c.save_workbook(p, "B", res)
            c.verify_workbook(p, "B", date(2026, 12, 1), date(2026, 12, 2))
            with self.assertRaises(ValueError):
                c.verify_workbook(p, "B", date(2026, 12, 1), date(2026, 12, 3))
            wb_err = c.Workbook()
            wb_err.active.append(["날짜", "운임", "B"])
            wb_err.active.append(["2026-12-01", c.ERR])
            wb_err.save(p)
            with self.assertRaises(ValueError):
                c.verify_workbook(p, "B", date(2026, 12, 1), date(2026, 12, 1))

    def test_single_date_quote_parse_and_lowest_format(self):
        raw_hi = (
            'FARE  KRW    450000  \n'
            'TAX   KRW    255200YR\n'
            'TOTAL KRW    705200\n'
            ' 1 CA 440M 01MAY 6 ICNCKG SS1  1405  1700  /DCCA /E\n'
            ' 2 CA 439M 05MAY 3 CKGICN SS1  0830  1305  /DCCA /E\n'
        )
        raw_lo = (
            'FARE  KRW    410000  \n'
            'TAX   KRW    255200YR\n'
            'TOTAL KRW    665200\n'
            ' 1 CA 440S 01MAY 6 ICNCKG SS1  1405  1700  /DCCA /E\n'
            ' 2 CA 439S 05MAY 3 CKGICN SS1  0830  1305  /DCCA /E\n'
        )
        d_hi = c.parse_quote_detail(raw_hi)
        d_lo = c.parse_quote_detail(raw_lo)
        self.assertEqual((d_lo['base'], d_lo['tax'], d_lo['total']), (410000, 255200, 665200))
        r1 = {'routeGroup': 'ICN-CKG', 'origin': 'ICN', 'destination': 'CKG', 'airline': 'CA', 'depFlight': 'CA440', 'retFlight': 'CA439'}
        r2 = {'routeGroup': 'ICN-CKG', 'origin': 'ICN', 'destination': 'CKG', 'airline': 'CA', 'depFlight': 'CA442', 'retFlight': 'CA441'}
        r3 = {'routeGroup': 'ICN-CKG', 'origin': 'ICN', 'destination': 'CKG', 'airline': 'CA', 'depFlight': 'CA444', 'retFlight': 'CA443'}
        text = c.build_single_date_popup_text([
            {'route': r1, 'days': 4, 'dep': date(2027, 5, 1), 'fare': 450000, 'detail': d_hi},
            {'route': r2, 'days': 4, 'dep': date(2027, 5, 1), 'fare': 410000, 'detail': d_lo},
            {'route': r3, 'days': 4, 'dep': date(2027, 5, 1), 'fare': c.ERR, 'detail': None, 'reason': '출국편 미운항/가용없음: 01MAY CA444'},
        ], date(2027, 5, 1))
        expected = (
            '--------------------------------------------------------------★ 최저가\n'
            ' 1 CA 440S 01MAY 6 ICNCKG SS1  1405  1700  /DCCA /E\n'
            ' 2 CA 439S 05MAY 3 CKGICN SS1  0830  1305  /DCCA /E\n\n'
            'KRW 410000\t\t\t\t\n'
            'KRW 255200\tXT\t\n'
            'KRW 665200\tADT\n'
            '--------------------------------------------------------------'
        )
        self.assertTrue(text.startswith(expected + '\n\n[그 외 조회 결과]\n'))
        rest = text.split('[그 외 조회 결과]\n', 1)[1]
        self.assertNotIn('CA442/441', rest)
        self.assertIn('1. CA440/439 | 기본 KRW 450,000', rest)
        self.assertIn('1 CA 440M 01MAY 6 ICNCKG SS1  1405  1700  /DCCA /E', text)
        self.assertIn('2 CA 439M 05MAY 3 CKGICN SS1  0830  1305  /DCCA /E', text)
        self.assertIn('2. CA444/443 | 조회불가 (출국편 미운항/가용없음: 01MAY CA444)', rest)
        # 세그 줄이 빠진 WP 응답은 *I 보조 텍스트에서 세그를 추출
        d_star = c.parse_quote_detail('FARE KRW 410000\nTOTAL KRW 665200', seg_text=raw_lo)
        self.assertEqual(len(d_star['segments']), 2)
        # 4자리 편명(예: 7C2515Y처럼 항공사코드와 편번 사이 공백 없음) 세그 추출 및 익일 판별
        raw_7c = (
            'FARE  KRW    515000\nTOTAL KRW    825000\n'
            ' 1 7C2515Y 01DEC 2 ICNCNX SS2  1800  2210  /DC7C /E\n'
            ' 2 7C2516Y 04DEC 5 CNXICN SS2  2310  0620   05DEC 6 /DC7C /E\n'
        )
        d_7c = c.parse_quote_detail(raw_7c)
        self.assertEqual(len(d_7c['segments']), 2)
        self.assertEqual(c.seg_arrival_offset(d_7c['segments'][1]), 1)
        self.assertEqual(c.parse_wpncb(raw_7c, '7C', 'ICN', 'CNX', 2515, 2516, '01DEC', '04DEC', pax=2), 515000)
        # 야간 귀국편(+1 익일 도착) 판별 및 한국도착일 기준 arr-1 자동 보정 검증
        self.assertEqual(c.seg_arrival_offset(' 2 CA 439S 05MAY 3 CKGICN SS1  0830  1305  /DCCA /E'), 0)
        self.assertEqual(c.seg_arrival_offset(' 2 YP 602Y 10DEC 4 BKKICN SS1  2255  0615   11DEC 5 /DCYP /E'), 1)
        calls = []
        class FakeTerm:
            _last_wpncb = ''
        orig_qd = t.query_date
        def fake_qd(term, route, days, dep):
            calls.append((dep, days))
            if days == 4:
                term._last_wpncb = (
                    'FARE KRW 300000\nTOTAL KRW 450000\n'
                    ' 1 YP 601Y 07DEC 1 ICNBKK SS1  1700  2120  /DCYP /E\n'
                    ' 2 YP 602Y 11DEC 5 BKKICN SS1  2255  0615   12DEC 6 /DCYP /E\n'
                )
                return 300000
            term._last_wpncb = (
                'FARE KRW 280000\nTOTAL KRW 430000\n'
                ' 1 YP 601Y 07DEC 1 ICNBKK SS1  1700  2120  /DCYP /E\n'
                ' 2 YP 602Y 10DEC 4 BKKICN SS1  2255  0615   11DEC 5 /DCYP /E\n'
            )
            return 280000
        t.query_date = fake_qd
        try:
            yp = {'airline': 'YP', 'origin': 'ICN', 'destination': 'BKK', 'depFlight': 'YP601', 'retFlight': 'YP602'}
            fare, detail = t.query_by_korea_dates(FakeTerm(), yp, date(2026, 12, 7), date(2026, 12, 11))
            self.assertEqual(calls, [(date(2026, 12, 7), 4), (date(2026, 12, 7), 3)])
            self.assertEqual(fare, 430000)
            self.assertEqual((detail['base'], detail['total']), (280000, 430000))
            self.assertIn('10DEC', detail['segments'][1])
            self.assertIn('11DEC', detail['segments'][1])
        finally:
            t.query_date = orig_qd

    def test_group_summary_workbook_matches_reference_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r_lj = c.normalize_route({'routeGroup': 'ICN-BKK-LCC', 'origin': 'ICN', 'destination': 'BKK',
                                      'airline': 'LJ', 'depFlight': 'LJ001', 'retFlight': 'LJ002', 'days': '3', 'endDate': '2027-02-26'})
            r_tw = c.normalize_route({'routeGroup': 'ICN-BKK-LCC', 'origin': 'ICN', 'destination': 'BKK',
                                      'airline': 'TW', 'depFlight': 'TW101', 'retFlight': 'TW102', 'days': '4', 'endDate': '2027-03-25'})
            p_lj = root / 'lj.xlsx'
            p_tw = root / 'tw.xlsx'
            c.save_workbook(p_lj, 'B', {date(2026, 11, 20): c.SOLD, date(2026, 11, 21): 260000})
            c.save_workbook(p_tw, 'B', {date(2026, 11, 20): 308000, date(2026, 11, 21): 288000, date(2026, 11, 22): c.ERR})
            out = c.group_summary_path('ICN-BKK-LCC', 'BKK', date(2026, 11, 20), root=root)
            c.save_group_summary_workbook(out, 'ICN-BKK-LCC', [(r_lj, 3, p_lj), (r_tw, 4, p_tw)])
            wb = c.load_workbook(out, data_only=False)
            try:
                ws = wb.active
                self.assertEqual(ws.title, 'ICN-BKK-LCC')
                self.assertEqual([ws.cell(2, col).value for col in range(1, 8)],
                                 [None, 'LJ001', 'TW101', None, '날짜', '최저가', '최저가 항공'])
                self.assertEqual(ws['B3'].value, c.SOLD)
                self.assertEqual(ws['B3'].fill.start_color.rgb, 'FFFCE4D6')
                self.assertEqual(ws['C3'].value, 308000)
                self.assertEqual(ws['E3'].value, '=A3')
                self.assertEqual(ws['F3'].value, '=IF(COUNT(B3:C3)=0,"예약마감",MIN(B3:C3))')
                self.assertEqual(ws['G3'].value, '=IF(ISNUMBER(F3),IFERROR(INDEX($B$2:$C$2,1,MATCH(F3,B3:C3,0)),""),"")')
                self.assertIsNone(ws['B5'].value)
                self.assertEqual(ws['C5'].value, c.SOLD)
                self.assertEqual(ws['C5'].fill.start_color.rgb, 'FFFCE4D6')
            finally:
                wb.close()
            out2 = root / 'dup.xlsx'
            c.save_group_summary_workbook(out2, 'ICN-TAO-KE', [(r_lj, 2, p_lj), (r_lj, 3, p_lj)])
            wb2 = c.load_workbook(out2, data_only=False)
            try:
                self.assertEqual([wb2.active['B2'].value, wb2.active['C2'].value], ['LJ001(+2)', 'LJ001(+3)'])
            finally:
                wb2.close()
            # save_group_summaries: 2건 이상 그룹은 통합 파일만 남기고 개별 파일 삭제, 1건 그룹은 개별 파일 유지
            p_single = root / 'single.xlsx'
            c.save_workbook(p_single, 'B', {date(2026, 11, 20): 350000})
            r_one = c.normalize_route({'routeGroup': 'ICN-DAD-KE', 'origin': 'ICN', 'destination': 'DAD',
                                       'airline': 'KE', 'depFlight': 'KE457', 'retFlight': 'KE458', 'days': '3', 'endDate': '2027-10-31'})
            sums = c.save_group_summaries(
                {'ICN-BKK-LCC': [(r_lj, 3, p_lj), (r_tw, 4, p_tw)], 'ICN-DAD-KE': [(r_one, 3, p_single)]},
                date(2026, 11, 23),
                root=root,
            )
            self.assertEqual(len(sums), 1)
            self.assertTrue(sums[0].exists())
            self.assertFalse(p_lj.exists())
            self.assertFalse(p_tw.exists())
            self.assertTrue(p_single.exists())

            # 동일 항공사 복수 편명(TG657/658 vs TG657/656) + 동일 편명 시즌 분할(11/26 vs 02/27) 경로/헤더 충돌 없음 검증
            r_tg1 = c.normalize_route({'routeGroup': 'TG_ICN-BKK-TG', 'origin': 'ICN', 'destination': 'BKK', 'airline': 'TG',
                                       'depFlight': 'TG657', 'retFlight': 'TG658', 'days': '3', 'startDate': '2026-11-26', 'endDate': '2027-11-15'})
            r_tg2 = c.normalize_route({'routeGroup': 'TG_ICN-BKK-TG', 'origin': 'ICN', 'destination': 'BKK', 'airline': 'TG',
                                       'depFlight': 'TG657', 'retFlight': 'TG656', 'days': '3', 'startDate': '2026-11-26', 'endDate': '2027-11-15'})
            r_tg3 = c.normalize_route({'routeGroup': 'TG_ICN-BKK-TG', 'origin': 'ICN', 'destination': 'BKK', 'airline': 'TG',
                                       'depFlight': 'TG657', 'retFlight': 'TG656', 'days': '3', 'startDate': '2027-02-27', 'endDate': '2027-03-23'})
            tp1 = c.temp_job_path(r_tg1, 3, date(2026, 11, 26), date(2026, 11, 24), seq=1, root=root)
            tp2 = c.temp_job_path(r_tg2, 3, date(2026, 11, 26), date(2026, 11, 24), seq=2, root=root)
            tp3 = c.temp_job_path(r_tg3, 3, date(2027, 2, 27), date(2026, 11, 24), seq=3, root=root)
            self.assertEqual(len({tp1, tp2, tp3}), 3)
            c.save_workbook(tp1, 'B', {date(2026, 11, 26): 410000})
            c.save_workbook(tp2, 'B', {date(2026, 11, 26): 390000})
            c.save_workbook(tp3, 'B', {date(2027, 2, 27): 370000})
            sum_tg = c.save_group_summaries({'TG_ICN-BKK-TG': [(r_tg1, 3, tp1), (r_tg2, 3, tp2), (r_tg3, 3, tp3)]}, date(2026, 11, 24), root=root)[0]
            wb_tg = c.load_workbook(sum_tg, data_only=False)
            try:
                ws_tg = wb_tg.active
                self.assertEqual([ws_tg['B2'].value, ws_tg['C2'].value, ws_tg['D2'].value],
                                 ['TG657/658', 'TG657/656(11/26)', 'TG657/656(02/27)'])
                self.assertEqual((ws_tg['B3'].value, ws_tg['C3'].value), (410000, 390000))
            finally:
                wb_tg.close()
            self.assertFalse(tp1.exists() or tp2.exists() or tp3.exists())

    def test_discover_last_end_dates_and_preview_dialog(self):
        import threading
        from PySide6.QtWidgets import QApplication
        qt_app = QApplication.instance() or QApplication([])
        self.assertEqual(c.parse_operating_weekdays(' 17C 2303 Y9 ICNCXR 2150 0110¥1 738 0 X236 DC /E', '7C', 2303), {0, 3, 4, 6})
        self.assertEqual(c.parse_operating_weekdays(' 1LJ 127 Y9 ICNCXR 1955 2320 738 0 25 DC /E', 'LJ', 127), {1, 4})
        self.assertEqual(c.parse_operating_weekdays(' 1KE 843 Y9 ICNTAO 1255 1340 738 0 DC /E', 'KE', 843), set(range(7)))
        today = date(2026, 11, 23)
        r_winter = c.normalize_route({'routeGroup': 'ICN-CXR', 'origin': 'ICN', 'destination': 'CXR', 'airline': 'TW',
                                      'depFlight': 'TW033', 'retFlight': 'TW034', 'days': '4', 'endDate': '2027-03-24'})
        r_summer = c.normalize_route({'routeGroup': 'ICN-CXR', 'origin': 'ICN', 'destination': 'CXR', 'airline': 'TW',
                                      'depFlight': 'TW033', 'retFlight': 'TW034', 'days': '3', 'startDate': '2027-03-31', 'endDate': '2027-09-30'})
        # 실제 TW033/034가 2027-10-27까지 열려 있는 시나리오 (동계 행은 시즌분할 보호로 기본 미체크, 하계 행은 2027-10-24로 갱신 체크)
        limit_ret = date(2027, 10, 27)
        class FakeTerm:
            mode = 'API'
            def minimize(self): pass
            def close(self): pass
            def cmd(self, txt, settle=0.25):
                if txt == 'I': return 'IGD'
                dd = txt[1:6]
                # 2026년 11~12월 또는 2027년 1~11월 복원
                mon = c.MONTHS.index(dd[2:]) + 1
                yr = 2026 if mon >= 11 and int(dd[:2]) >= 23 else (2026 if mon == 12 else 2027)
                if mon == 11 and int(dd[:2]) < 23: yr = 2027
                d = date(yr, mon, int(dd[:2]))
                if d > limit_ret:
                    return ''
                if 'ICNCXR' in txt:
                    return f' {dd} TUE ICN/Z¥9 CXR/-2\n 1TW 33 Y9 ICNCXR 2010 2355 738 0 DC /E\n'
                return f' {dd} TUE CXR/Z¥7 ICN/¥2\n 1TW 34 Y9 CXRICN 0055 0755 738 0 DC /E\n'
        orig_conn = t.Terminal.connect
        t.Terminal.connect = classmethod(lambda cls, prefer_api=True: FakeTerm())
        try:
            res = t.discover_last_end_dates([(0, r_winter), (1, r_summer)], [r_winter, r_summer], today, lambda *_a: None, threading.Event(), background=False)
            self.assertEqual(res[0]['newEnd'], '2027-10-23')
            self.assertTrue(res[0]['isEarlierSeasonSplit'])
            self.assertEqual(res[1]['newEnd'], '2027-10-24')
            self.assertFalse(res[1]['isEarlierSeasonSplit'])
            self.assertTrue(res[1]['changed'])
            dlg = app_mod.EndDatePreviewDialog(None, res)
            dlg.apply_selected()
            # 시즌분할 앞행(0번)은 자동 보호되어 미체크, 최신 시즌 행(1번)만 자동 체크 반영
            self.assertEqual(dlg.selected_updates, {1: '2027-10-24'})
            dlg.close()
            qt_app.processEvents()
        finally:
            t.Terminal.connect = orig_conn

    def test_login_config_remember_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "sabre-config.json"
            self.assertFalse(app_mod.has_saved_login(app_mod.read_config(cfg_path)))
            # remember 키가 없는 기존 설정은 첫 실행 시 팝업을 띄우도록 False 판정
            cfg_path.write_text('{"agentId":"u1","password":"p1","pcc":"R4D8"}', encoding="utf-8")
            self.assertFalse(app_mod.has_saved_login(app_mod.read_config(cfg_path)))
            # 로그인 정보 기억하기 저장 후 2회차부터 True
            app_mod.save_login_config({"agentId": " u1 ", "password": "p1", "pcc": "r4d8"}, cfg_path)
            saved = app_mod.read_config(cfg_path)
            self.assertTrue(app_mod.has_saved_login(saved))
            self.assertEqual((saved["agentId"], saved["pcc"], saved["remember"]), ("u1", "R4D8", True))
            # 인증 실패 등으로 기억 해제 시 비밀번호와 remember 초기화
            app_mod.clear_remembered_login(cfg_path)
            cleared = app_mod.read_config(cfg_path)
            self.assertFalse(app_mod.has_saved_login(cleared))
            self.assertEqual(cleared["password"], "")
            self.assertEqual(cleared["pcc"], "R4D8")
            # 마스킹 및 엑셀 저장 경로와 로그인 설정 상호 보존 확인
            self.assertEqual(app_mod.mask_secret("4028"), "4**8")
            self.assertEqual(app_mod.mask_secret("R4D8"), "R**8")
            self.assertEqual(app_mod.mask_secret("agent01"), "ag****1")
            self.assertEqual(app_mod.mask_secret("secret", full=True), "******")
            custom_dir = Path(tmp) / "custom_excel"
            app_mod.save_output_root(custom_dir, cfg_path)
            self.assertEqual(app_mod.get_output_root(path=cfg_path), custom_dir)
            app_mod.save_login_config({"agentId": "4028", "password": "secret", "pcc": "R4D8"}, cfg_path)
            self.assertEqual(app_mod.get_output_root(path=cfg_path), custom_dir)
            route = {"region": "칭다오", "origin": "ICN", "destination": "TAO", "airline": "KE"}
            self.assertEqual(c.output_path(route, 2, date(2026, 11, 20), root=custom_dir).parent, custom_dir / "칭다오")

    def test_login_dialog_flow_first_and_second_run(self):
        import time
        from PySide6.QtWidgets import QApplication, QDialog
        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "sabre-config.json"
            orig_cfg, orig_dlg, orig_launch = app_mod.CONFIG_PATH, app_mod.LoginDialog, t.launch_and_login
            app_mod.CONFIG_PATH = cfg_path
            launched, dialog_calls, next_result = [], 0, [None]

            class FakeDialog:
                def __init__(self, parent):
                    nonlocal dialog_calls
                    dialog_calls += 1
                    self.result_data = next_result[0]
                def exec(self):
                    return QDialog.DialogCode.Accepted if self.result_data else QDialog.DialogCode.Rejected

            def fake_launch(cfg, log, stop):
                launched.append(dict(cfg))
                return True

            gui = app_mod.App()
            try:
                app_mod.LoginDialog = FakeDialog
                t.launch_and_login = fake_launch

                # 1) 팝업 취소 시 브라우저 연결 안 함
                next_result[0] = None
                gui.login()
                self.assertEqual(dialog_calls, 1)
                self.assertEqual(launched, [])

                # 2) 기억하기 체크 해제 로그인 -> 파일 저장 없이 세션 메모리로 연결
                next_result[0] = {"agentId": "A1", "password": "PW1", "pcc": "R4D8", "remember": False}
                gui.login()
                for _ in range(30):
                    if launched:
                        break
                    time.sleep(0.02)
                self.assertEqual(dialog_calls, 2)
                self.assertEqual(len(launched), 1)
                self.assertEqual(launched[0]["agentId"], "A1")
                self.assertFalse(cfg_path.exists())
                self.assertEqual(gui.load_cfg()["agentId"], "A1")

                # 3) 기억하기 체크 로그인 -> sabre-config.json 저장 후 연결
                next_result[0] = {"agentId": "A2", "password": "PW2", "pcc": "R4D8", "remember": True}
                gui.login()
                for _ in range(30):
                    if len(launched) >= 2:
                        break
                    time.sleep(0.02)
                self.assertEqual(dialog_calls, 3)
                self.assertEqual(len(launched), 2)
                self.assertTrue(app_mod.has_saved_login(app_mod.read_config(cfg_path)))

                # 4) 2회차 클릭 -> 팝업 없이 즉시 브라우저 연결
                gui.login()
                for _ in range(30):
                    if len(launched) >= 3:
                        break
                    time.sleep(0.02)
                self.assertEqual(dialog_calls, 3)  # 팝업 추가 호출 없음
                self.assertEqual(len(launched), 3)
                self.assertEqual(launched[2]["agentId"], "A2")
            finally:
                app_mod.CONFIG_PATH, app_mod.LoginDialog, t.launch_and_login = orig_cfg, orig_dlg, orig_launch
                gui.close()
                qt_app.processEvents()

    def test_updater_release_sha256_and_installer_preserve(self):
        import hashlib
        import importlib.util
        import io
        import json
        import zipfile
        import sabre_updater as u

        inst_path = Path(__file__).resolve().parent / "packaging" / "setup_installer.py"
        spec = importlib.util.spec_from_file_location("sabre_setup_installer", inst_path)
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)

        self.assertTrue(u.is_newer_version("v1.0.1", "v1.0.0"))
        self.assertTrue(u.is_newer_version("v1.2.0", "v1.1.9"))
        self.assertFalse(u.is_newer_version("v1.0.0", "v1.0.0"))
        self.assertFalse(u.is_newer_version("v0.9.9", "v1.0.0"))

        fake_bin = b"MZ-FAKE-SABRE-SETUP-PAYLOAD"
        good_sha = hashlib.sha256(fake_bin).hexdigest()
        release_json = json.dumps({
            "tag_name": "v1.1.0",
            "body": f"버그 수정 및 속도 개선\n\nSHA256: {good_sha}",
            "assets": [{
                "name": "SabreAutoLookup_Setup_v1.1.0.exe",
                "browser_download_url": "https://example.invalid/SabreAutoLookup_Setup_v1.1.0.exe",
                "url": "https://api.github.com/repos/KAKNAKIAK/sabre-auto-lookup/releases/assets/99",
            }],
        }).encode("utf-8")

        seen_reqs = []

        class _Resp(io.BytesIO):
            def __init__(self, data: bytes):
                super().__init__(data)
                self.headers = {"Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_urlopen(req, timeout=8.0):
            seen_reqs.append((req.full_url, dict(req.header_items())))
            if req.full_url.endswith("/releases/latest"):
                return _Resp(release_json)
            return _Resp(fake_bin)

        orig_open = u.urllib.request.urlopen
        try:
            u.urllib.request.urlopen = fake_urlopen
            rel = u.fetch_available_update("v1.0.0", cfg={"githubToken": "tok-test"})
            self.assertIsNotNone(rel)
            self.assertEqual(rel["version"], "v1.1.0")
            self.assertEqual(rel["sha256"], good_sha)

            dl = u.download_installer(rel)
            try:
                self.assertEqual(dl.read_bytes(), fake_bin)
                # 토큰이 있을 때 비공개 릴리즈 호환을 위해 asset API URL + octet-stream 헤더를 사용한다.
                self.assertEqual(seen_reqs[-1][0], "https://api.github.com/repos/KAKNAKIAK/sabre-auto-lookup/releases/assets/99")
                self.assertEqual(seen_reqs[-1][1].get("Accept"), "application/octet-stream")
                self.assertEqual(seen_reqs[-1][1].get("Authorization"), "Bearer tok-test")
            finally:
                dl.unlink(missing_ok=True)

            bad_rel = {**rel, "sha256": "0" * 64}
            with self.assertRaises(u.UpdateError):
                u.download_installer(bad_rel)
        finally:
            u.urllib.request.urlopen = orig_open

        # 셋업 인스톨러 payload 압축 해제: 기존 설정/노선은 보존, EXE는 교체
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = root / "payload.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(inst.APP_EXE_NAME, b"NEW-EXE")
                zf.writestr("sabre-routes.json", '[{"routeGroup":"SEED"}]')
                zf.writestr("sabre-schedules.json", '{"schema":"sabre-schedules-v1","days":{}}')
                zf.writestr("assets/sabre_icon.ico", b"ICO")

            inst_dir = root / "installed"
            inst_dir.mkdir()
            (inst_dir / inst.APP_EXE_NAME).write_bytes(b"OLD-EXE")
            (inst_dir / "sabre-routes.json").write_text('[{"routeGroup":"USER"}]', encoding="utf-8")
            (inst_dir / "sabre-config.json").write_text('{"agentId":"ME"}', encoding="utf-8")
            (inst_dir / "sabre-schedules.json").write_text('{"schema":"sabre-schedules-v1","days":{"mon":{"enabled":true}}}', encoding="utf-8")

            exe = inst.install_payload(zpath, inst_dir)
            self.assertEqual(exe.read_bytes(), b"NEW-EXE")
            self.assertIn("USER", (inst_dir / "sabre-routes.json").read_text(encoding="utf-8"))
            self.assertIn("ME", (inst_dir / "sabre-config.json").read_text(encoding="utf-8"))
            self.assertIn('"enabled":true', (inst_dir / "sabre-schedules.json").read_text(encoding="utf-8"))
            self.assertTrue((inst_dir / "assets" / "sabre_icon.ico").exists())

            fresh_dir = root / "fresh"
            inst.install_payload(zpath, fresh_dir)
            self.assertIn("SEED", (fresh_dir / "sabre-routes.json").read_text(encoding="utf-8"))
            self.assertEqual(inst._parse_update_dir(["--update", str(inst_dir)]), inst_dir.resolve())

            # 빈 노선 DB 스키마 및 동봉 예시 CSV 검증
            empty_db = root / "empty-routes.json"
            empty_db.write_text('{"schema": "sabre-routes-v1", "routes": []}\n', encoding="utf-8")
            self.assertEqual(c.load_routes(empty_db), [])
            sample_csv = Path(__file__).resolve().parent / "sabre-routes.example.csv"
            self.assertTrue(sample_csv.exists())
            self.assertGreater(len(c.import_routes_csv(sample_csv)), 0)

        # 앱 아이콘 및 도움말 > 업데이트 확인 메뉴 확인
        import sabre_app as app_mod
        from PySide6.QtWidgets import QApplication
        qt_app = QApplication.instance() or QApplication([])
        gui = app_mod.App()
        try:
            self.assertIn("항공운임 조회 (SABRE VER.)", gui.windowTitle())
            self.assertIn(u.APP_VERSION, gui.windowTitle())
            self.assertFalse(gui.windowIcon().isNull())
            help_labels = [a.text() for a in gui.help_menu.actions()]
            self.assertIn("업데이트 확인", help_labels)
            self.assertIn("사용 안내", help_labels)

            # HTML 매뉴얼(index.html) 및 참조 이미지 무결성 + 폴백 확인
            import re
            root_dir = Path(__file__).resolve().parent
            idx_file = root_dir / "index.html"
            self.assertTrue(idx_file.exists())
            html_text = idx_file.read_text(encoding="utf-8")
            srcs = re.findall(r'src="([^"]+)"', html_text)
            self.assertGreaterEqual(len(srcs), 9)
            for s in srcs:
                if s and not s.startswith(("http://", "https://")):
                    self.assertTrue((root_dir / s).exists(), f"missing manual asset: {s}")
            resolved = app_mod.resolve_manual_target("http://127.0.0.1:1/unreachable", timeout=0.2)
            self.assertTrue(resolved.startswith("file:///"))
            self.assertTrue(resolved.endswith("index.html"))
        finally:
            gui.close()
            qt_app.processEvents()

    def test_output_root_default_first_run_prompt_and_validation(self):
        import time
        from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
        import sabre_app as app_mod

        # 1) 기본 저장 경로는 G: 하드코딩이 아닌 앱 설치 폴더 내 output
        self.assertEqual(c.OUTPUT_ROOT.name, "output")
        self.assertNotIn("내 드라이브", str(c.OUTPUT_ROOT))

        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path = tmp / "sabre-config.json"
            routes_path = tmp / "sabre-routes.json"
            seed = [c.normalize_route({"origin": "ICN", "destination": "BKK", "airline": "ZE",
                                       "depFlight": "ZE511", "retFlight": "ZE512", "days": "3", "endDate": "2027-10-31"})]
            c.save_routes(routes_path, seed)

            # 쓰기 가능 폴더는 통과, 없는 경로(파일 하위에 폴더 생성 시도)는 실패
            ok, err = app_mod.validate_output_dir(tmp / "ok_out")
            self.assertTrue(ok, err)
            blocker = tmp / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            bad_ok, bad_err = app_mod.validate_output_dir(blocker / "child")
            self.assertFalse(bad_ok)
            self.assertTrue(bad_err)

            orig_cfg, orig_rp, orig_dlg, orig_warn = app_mod.CONFIG_PATH, app_mod.ROUTES_PATH, app_mod.OutputPathDialog, QMessageBox.warning
            app_mod.CONFIG_PATH, app_mod.ROUTES_PATH = cfg_path, routes_path
            gui = app_mod.App()
            dialog_calls = []
            warns = []
            worker_runs = []
            next_pick = [None]

            class FakeOutDlg:
                def __init__(self, _parent, current, hint_text=None):
                    dialog_calls.append((str(current), hint_text))
                    self.result_path = next_pick[0]

                def exec(self):
                    return QDialog.DialogCode.Accepted if self.result_path else QDialog.DialogCode.Rejected

            try:
                app_mod.OutputPathDialog = FakeOutDlg
                QMessageBox.warning = staticmethod(lambda _p, title, msg: warns.append((title, msg)))
                gui.worker = lambda planned: worker_runs.append(planned)
                gui.job_entries[0][1].setChecked(True)
                gui.start_edit.setText("2026-12-01")
                gui.end_edit.setText("2026-12-05")

                # 2) 최초 미지정 + 취소 -> 조회 시작 안 함
                next_pick[0] = None
                gui.start_run()
                self.assertEqual(len(dialog_calls), 1)
                self.assertEqual(len(worker_runs), 0)

                # 3) 최초 미지정 + 확인 -> 경로 저장 후 조회 시작
                picked = tmp / "my_fares"
                next_pick[0] = str(picked)
                gui.start_run()
                for _ in range(30):
                    if worker_runs:
                        break
                    time.sleep(0.02)
                self.assertEqual(len(dialog_calls), 2)
                self.assertEqual(len(worker_runs), 1)
                self.assertTrue(app_mod.has_saved_output_root(path=cfg_path))
                self.assertEqual(app_mod.get_output_root(path=cfg_path), picked)
                gui.reset_buttons()

                # 4) 2회차 실행 -> 팝업 없이 즉시 실행
                gui.log_lines.append("이전 조회 로그\n")
                gui.start_run()
                for _ in range(30):
                    if len(worker_runs) >= 2:
                        break
                    time.sleep(0.02)
                self.assertEqual(len(dialog_calls), 2)
                self.assertEqual(len(worker_runs), 2)
                self.assertEqual(gui.log_lines, [])
                gui.reset_buttons()

                # 5) 저장된 경로가 접근 불가해진 경우 -> 조회 전 경고 후 재선택 팝업
                app_mod.save_output_root(blocker / "broken", cfg_path)
                next_pick[0] = None
                gui.start_run()
                self.assertEqual(len(warns), 1)
                self.assertEqual(len(dialog_calls), 3)
                self.assertEqual(len(worker_runs), 2)
            finally:
                app_mod.CONFIG_PATH, app_mod.ROUTES_PATH, app_mod.OutputPathDialog, QMessageBox.warning = orig_cfg, orig_rp, orig_dlg, orig_warn
                gui.close()
                qt_app.processEvents()

    def test_route_auto_backup_settings_prune_and_restore(self):
        import time
        from PySide6.QtWidgets import QApplication
        import sabre_app as app_mod

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rp = tmp / "sabre-routes.json"
            bdir = tmp / "backups"
            cfg_path = tmp / "sabre-config.json"

            # 기본 설정 확인 (자동 백업 ON, 주기 0분=변경 시 즉시, 보관 20개)
            cur = app_mod.get_backup_settings(path=cfg_path)
            self.assertEqual(cur, {"enabled": True, "intervalMinutes": 0, "keepCount": 20})

            r1 = [c.normalize_route({"origin": "ICN", "destination": "BKK", "airline": "LJ", "depFlight": "LJ001", "retFlight": "LJ002", "days": "3", "endDate": "2027-02-26"})]
            r2 = r1 + [c.normalize_route({"origin": "ICN", "destination": "DAD", "airline": "KE", "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2027-10-31"})]
            r3 = [r2[1]]

            # 최초 저장은 이전 파일이 없으므로 백업 없음
            c.save_routes(rp, r1, backup_dir=bdir, backup_cfg=cur)
            self.assertEqual(len(c.list_route_backups(bdir)), 0)

            # 동일 내용 저장 시 중복 백업 생성 안 함
            c.save_routes(rp, r1, backup_dir=bdir, backup_cfg=cur)
            self.assertEqual(len(c.list_route_backups(bdir)), 0)

            # 변경 저장 시 직전 원본(r1) 자동 백업
            c.save_routes(rp, r2, backup_dir=bdir, backup_cfg=cur)
            bks = c.list_route_backups(bdir)
            self.assertEqual(len(bks), 1)
            self.assertEqual(bks[0]["count"], 1)

            # 주기 제한(60분) 설정 시 바로 재저장해도 추가 백업 스킵
            throttled = app_mod.save_backup_settings({"enabled": True, "intervalMinutes": 60, "keepCount": 2}, path=cfg_path)
            c.save_routes(rp, r3, backup_dir=bdir, backup_cfg=throttled)
            self.assertEqual(len(c.list_route_backups(bdir)), 1)

            # 주기 0 + 보관 개수 2개 설정 -> 초과분 자동 정리
            time.sleep(0.02)
            imm2 = app_mod.save_backup_settings({"enabled": True, "intervalMinutes": 0, "keepCount": 2}, path=cfg_path)
            c.save_routes(rp, r2, backup_dir=bdir, backup_cfg=imm2)
            time.sleep(0.02)
            c.save_routes(rp, r1, backup_dir=bdir, backup_cfg=imm2)
            bks = c.list_route_backups(bdir)
            self.assertEqual(len(bks), 2)

            # 2개 노선이 들어 있던 백업으로 복원 -> 현재 상태 안전 백업 + 복원 확인
            target_bk = next(b for b in bks if b["count"] == 2)
            restored = c.restore_route_backup(target_bk["path"], rp, bdir, keep_count=5)
            self.assertEqual(len(restored), 2)
            self.assertEqual(len(c.load_routes(rp)), 2)

            # RouteBackupDialog UI 초기화 및 설정 바인딩 확인
            qt_app = QApplication.instance() or QApplication([])
            dlg = app_mod.RouteBackupDialog(None, rp, bdir, cfg_path)
            try:
                self.assertTrue(dlg.enabled_chk.isChecked())
                self.assertEqual((dlg.interval_spin.value(), dlg.keep_spin.value()), (0, 2))
                self.assertGreaterEqual(dlg.table.rowCount(), 2)
            finally:
                dlg.close()
                qt_app.processEvents()

    def test_startup_expired_routes_prompt_and_delete(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        import sabre_app as app_mod

        ref_today = date(2026, 11, 23)
        seed = [
            c.normalize_route({"routeGroup": "G-EXP", "origin": "ICN", "destination": "BKK", "airline": "LJ", "depFlight": "LJ001", "retFlight": "LJ002", "days": "3", "endDate": "2026-11-22"}),
            c.normalize_route({"routeGroup": "G-TODAY", "origin": "ICN", "destination": "DAD", "airline": "KE", "depFlight": "KE457", "retFlight": "KE458", "days": "3", "endDate": "2026-11-23"}),
            c.normalize_route({"routeGroup": "G-FUTURE", "origin": "ICN", "destination": "SGN", "airline": "KE", "depFlight": "KE471", "retFlight": "KE478", "days": "4", "endDate": "2027-03-24"}),
            c.normalize_route({"routeGroup": "G-BLANK", "origin": "ICN", "destination": "CXR", "airline": "TW", "depFlight": "TW033", "retFlight": "TW034", "days": "3", "endDate": ""}),
        ]
        self.assertEqual([i for i, _ in c.find_expired_routes(seed, today=ref_today)], [0])

        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rp, bdir, cfgp = tmp / "sabre-routes.json", tmp / "backups", tmp / "sabre-config.json"
            c.save_routes(rp, seed)
            orig = (app_mod.ROUTES_PATH, app_mod.BACKUP_DIR, app_mod.CONFIG_PATH, QMessageBox.question)
            app_mod.ROUTES_PATH, app_mod.BACKUP_DIR, app_mod.CONFIG_PATH = rp, bdir, cfgp
            gui = app_mod.App()
            prompts = []
            answer = [QMessageBox.StandardButton.No]
            try:
                def fake_q(_p, title, msg, *_a):
                    prompts.append((title, msg))
                    return answer[0]
                QMessageBox.question = staticmethod(fake_q)

                # 1) 아니오 선택 -> 삭제 안 됨
                self.assertEqual(gui.check_expired_routes(today=ref_today), 0)
                self.assertEqual(len(prompts), 1)
                self.assertIn("G-EXP", prompts[0][1])
                self.assertEqual(len(gui.routes), 4)

                # 2) 예 선택 -> 경과 행만 삭제 + 자동 백업 생성 + 카드 갱신
                answer[0] = QMessageBox.StandardButton.Yes
                self.assertEqual(gui.check_expired_routes(today=ref_today), 1)
                self.assertEqual(len(gui.routes), 3)
                self.assertNotIn("G-EXP", [c.route_group(r) for r in gui.routes])
                self.assertNotIn("G-EXP", gui.group_cards)
                self.assertEqual(len(c.list_route_backups(bdir)), 1)
                self.assertEqual(c.list_route_backups(bdir)[0]["count"], 4)
            finally:
                app_mod.ROUTES_PATH, app_mod.BACKUP_DIR, app_mod.CONFIG_PATH, QMessageBox.question = orig
                gui.close()
                qt_app.processEvents()

    def test_baggage_parsers_and_upgrade_with_cache_and_single_date(self):
        import sabre_terminal as t

        wp_bg_nil = (
            "PSGR TYPE  ADT - 01\n"
            "     CXR RES DATE  FARE BASIS      NVB   NVA    BG\n"
            " SEL\n"
            " PQC TW  D   02MAR DKVLB50         02MAR 02MAR NIL\n"
            " SEL TW  H   06MAR HKVLB50         06MAR 06MAR 15K\n"
            "FARE  KRW    223600\n"
            "TOTAL KRW    521600\n"
            "SEL TW PQC76.87TW SEL89.68NUC166.55END ROE1342.36847\n"
        )
        wp_bag_nil = (
            "WP*BAG\n"
            "ATTN*BAG ALLOWANCE     -ICNPQC-NIL/TW\n"
            "ATTN*BAG ALLOWANCE     -PQCICN-15KG/TW\n"
        )
        self.assertEqual(c.parse_baggage_status(wp_bg_nil), [False, True])
        self.assertEqual(c.parse_baggage_status(wp_bag_nil), [False, True])
        self.assertEqual(c.parse_booked_classes(wp_bg_nil, "TW"), ("D", "H"))

        tw_avail = "02MAR TUE ICN/Z¥9 PQC/-2\n 1TW  55 Y9 H9 D9 B9 AC IC ICNPQC 1900 2305"
        tw_row = c.find_row(c.parse_availability(tw_avail), "TW", 55)
        self.assertEqual(c.higher_economy_classes(tw_row["classes"], "B", pax=1), ["D", "H", "Y"])

        route = c.normalize_route({
            "routeGroup": "VN-ICN-PQC-LCC", "origin": "ICN", "destination": "PQC",
            "airline": "TW", "depFlight": "TW055", "retFlight": "TW056",
            "days": "4", "endDate": "2027-03-24", "pax": "1", "bookingClass": "Y", "fareOnly": True,
        })
        sent: list[str] = []
        seg_cls = ["Y", "Y"]

        class FakeTerm:
            long_sell = True
            _last_wpncb = ""
            _last_reason = ""

            def cmd(self, text, settle=0.25):
                sent.append(text)
                if text == "I":
                    seg_cls[:] = ["Y", "Y"]
                    return "IGD"
                if text.startswith("0TW55Y") or text.startswith("XI§0TW55Y"):
                    seg_cls[:] = ["Y", "Y"]
                    return " 1 TW 55Y 02MAR 2 ICNPQC SS1 1900 2305\n 2 TW 56Y 06MAR 6 PQCICN SS1 0005 0720"
                if text.startswith("1") and text.endswith("¥TW"):
                    return tw_avail
                if text == "WPNCB":
                    seg_cls[:] = ["B", "H"]
                    return (
                        "PSGR TYPE  ADT - 01\n"
                        "     CXR RES DATE  FARE BASIS      NVB   NVA    BG\n"
                        " SEL\n"
                        " PQC TW  B   02MAR BKVLB50         02MAR 02MAR NIL\n"
                        " SEL TW  H   06MAR HKVLB50         06MAR 06MAR 15K\n"
                        "FARE  KRW    206400\nTOTAL KRW    504400\n"
                        "SEL TW PQC64.06TW SEL89.68NUC153.74END\n"
                    )
                if text.startswith("WC1"):
                    seg_cls[0] = text[3:]
                    return f"OK - CLASS OF SERVICE CHANGED\n1 TW 55{seg_cls[0]} 02MAR 2 ICNPQC SS1 1900 2305"
                if text == "WP":
                    if seg_cls[0] == "D":
                        return wp_bg_nil
                    return (
                        "PSGR TYPE  ADT - 01\n"
                        "     CXR RES DATE  FARE BASIS      NVB   NVA    BG\n"
                        " SEL\n"
                        " PQC TW  H   02MAR HKVLB50         02MAR 02MAR 15K\n"
                        " SEL TW  H   06MAR HKVLB50         06MAR 06MAR 15K\n"
                        "FARE  KRW    240800\nTOTAL KRW    538800\n"
                        "SEL TW PQC89.68TW SEL89.68NUC179.36END\n"
                    )
                if text == "*I":
                    return (
                        f" 1 TW 55{seg_cls[0]} 02MAR 2 ICNPQC SS1 1900 2305 /DCTW /E\n"
                        f" 2 TW 56{seg_cls[1]} 06MAR 6 PQCICN SS1 0005 0720 /DCTW /E"
                    )
                return ""

        term = FakeTerm()
        # 1) 1일차: B(NIL) -> 가용조회 -> WC1D(NIL) -> WC1H(15K) = 240800, WP*BAG 호출 없음
        self.assertEqual(t.query_once(term, route, 4, date(2027, 3, 2), 0.0, include_baggage=True), 240800)
        self.assertIn("WC1D", sent)
        self.assertIn("WC1H", sent)
        self.assertNotIn("WP*BAG", sent)

        # 2) 2일차: 캐시 학습 후 B(NIL)에서 가용조회·D 재시도 없이 바로 WC1H 점프
        sent.clear()
        self.assertEqual(t.query_once(term, route, 4, date(2027, 3, 3), 0.0, include_baggage=True), 240800)
        self.assertNotIn("I", sent)
        self.assertTrue(sent[0].startswith("XI§0TW55Y"))
        self.assertEqual([x for x in sent if x.startswith("1") or x.startswith("WC")], ["WC1H"])

        # 3) 단건 일정 조회도 동일 로직으로 수하물 포함 운임(기본 240800 / 총액 538800)과 H 클래스 세그를 반환(단건은 총액 기준)
        sent.clear()
        fare, detail = t.query_by_korea_dates(term, route, date(2027, 3, 2), date(2027, 3, 6), include_baggage=True)
        self.assertEqual(fare, 538800)
        self.assertIsNotNone(detail)
        self.assertEqual((detail["base"], detail["total"]), (240800, 538800))
        self.assertIn("55H", detail["segments"][0])

    def test_baggage_edge_cases_ui_fallback_combinability_and_sold_out(self):
        import sabre_terminal as t

        route = c.normalize_route({
            "routeGroup": "VN-ICN-DAD-LCC", "origin": "ICN", "destination": "DAD",
            "airline": "RS", "depFlight": "RS095", "retFlight": "RS096",
            "days": "4", "endDate": "2027-03-24", "pax": "1", "bookingClass": "Y", "fareOnly": True,
        })
        av_out = "02MAR TUE ICN/Z¥9 DAD/-2\n 1RS  95 Y4 T4 R4 U4 I4 XC ICNDAD 2055 2340"
        av_ret = "06MAR SAT DAD/Z¥7 ICN/+2\n 1RS  96 Y4 M4 T4 I4 XC DADICN 0040 0715"

        # 1) 호스트 BG 열이 이미 양구간 15K이면 WP*BAG/WC 호출 없이 즉시 반환
        sent_ok: list[str] = []
        class OkTerm:
            long_sell = True
            _last_wpncb = ""
            _last_reason = ""
            def cmd(self, text, settle=0.25):
                sent_ok.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("0RS95Y"):
                    return " 1 RS 95Y 02MAR 2 ICNDAD SS1 2055 2340"
                if text == "WPNCB":
                    return (
                        " DAD RS  T   02MAR TOW 02MAR 02MAR 15K\n"
                        " SEL RS  T   06MAR TOW 06MAR 06MAR 15K\n"
                        "FARE  KRW    220000\nTOTAL KRW    504100\nSEL RS DAD81.94RS SEL81.94NUC163.88END\n"
                    )
                return ""
        self.assertEqual(t.query_once(OkTerm(), route, 4, date(2027, 3, 2), 0.0, include_baggage=True), 220000)
        self.assertEqual(sent_ok, ["I", "0RS95Y02MARICNDADNN1§0RS96Y06MARDADICNNN1", "WPNCB"])

        # 2) UI 카드(BG 열 숨김) + WP*BAG 폴백 + 왕복 조합 불가(NO COMBINABLE FARES) 시 반대 구간 상향 폴백
        seg = ["Y", "Y"]
        sent_comb: list[str] = []
        class CombTerm:
            long_sell = True
            _last_wpncb = ""
            _last_reason = ""
            def cmd(self, text, settle=0.25):
                sent_comb.append(text)
                if text == "I":
                    seg[:] = ["Y", "Y"]
                    return "IGD"
                if text.startswith("0RS95Y"):
                    return " 1 RS 95Y 02MAR 2 ICNDAD SS1 2055 2340"
                if text == "102MARICNDAD¥RS":
                    return av_out
                if text == "106MARDADICN¥RS":
                    return av_ret
                if text == "WPNCB":
                    seg[:] = ["I", "T"]
                    return (
                        "WPNCB\n1- KRW170000 KRW284100 XT KRW454100 ADT\n"
                        "SEL RS DAD44.69RS SEL81.94NUC126.63END\n"
                        "1 RS 95I 02MAR 2 ICNDAD SS1 2055 2340 /DCRS /E\n"
                        "2 RS 96T 06MAR 6 DADICN SS1 0040 0715 /DCRS /E\n"
                    )
                if text == "WP*BAG":
                    b1 = "15KG" if seg[0] in ("T", "Y") else "NIL"
                    b2 = "15KG" if seg[1] in ("T", "M", "Y") else "NIL"
                    return f"ATTN*BAG ALLOWANCE -ICNDAD-{b1}/RS\nATTN*BAG ALLOWANCE -DADICN-{b2}/RS"
                if text.startswith("WC1"):
                    seg[0] = text[3:]
                    return "OK - CLASS OF SERVICE CHANGED"
                if text.startswith("WC2"):
                    seg[1] = text[3:]
                    return "OK - CLASS OF SERVICE CHANGED"
                if text == "WP":
                    # T/T는 조합 불가 -> 반대편을 M으로 올려 T/M에서 성공하는 시나리오
                    if seg == ["T", "T"]:
                        return "NO COMBINABLE FARES FOR CLASS USED"
                    fare_val = 235000 if seg == ["T", "M"] else 190000
                    return f"1- KRW{fare_val} KRW284100 XT KRW{fare_val + 284100} ADT\nSEL RS DAD81.94RS SEL81.94NUC163.88END"
                return ""
        self.assertEqual(t.query_once(CombTerm(), route, 4, date(2027, 3, 2), 0.0, include_baggage=True), 235000)
        self.assertIn("WP*BAG", sent_comb)
        self.assertIn("WC1T", sent_comb)
        self.assertIn("WC2M", sent_comb)

        # 3) 양구간 모두 NIL이고 상위 이코노미 좌석이 모두 마감이면 예약마감(SOLD) 반환
        sent_sold: list[str] = []
        class SoldTerm:
            long_sell = True
            _last_wpncb = ""
            _last_reason = ""
            def cmd(self, text, settle=0.25):
                sent_sold.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("0RS95Y"):
                    return " 1 RS 95Y 02MAR 2 ICNDAD SS1 2055 2340"
                if text == "102MARICNDAD¥RS":
                    return "02MAR TUE ICN/Z¥9 DAD/-2\n 1RS  95 Y0 T0 R0 U0 I4 XC ICNDAD 2055 2340"
                if text == "WPNCB":
                    return (
                        " DAD RS  I   02MAR IOW 02MAR 02MAR NIL\n"
                        " SEL RS  I   06MAR IOW 06MAR 06MAR NIL\n"
                        "FARE  KRW    150000\nTOTAL KRW    434100\nSEL RS DAD44.69RS SEL44.69NUC89.38END\n"
                    )
                return ""
        st = SoldTerm()
        self.assertEqual(t.query_once(st, route, 4, date(2027, 3, 2), 0.0, include_baggage=True), c.SOLD)
        self.assertEqual(st._last_reason, "위탁수하물 포함 좌석 마감")
        self.assertEqual(sent_sold.count("I"), 1)  # Long Sell 마감 판정 후 불필요한 가용 폴백 재시도 없음

    def test_stage1_speed_xi_chaining_wpnc_non_op_and_sold_cooldown(self):
        import sabre_terminal as t

        route = c.normalize_route({
            "routeGroup": "VN-ICN-DAD-KE", "origin": "ICN", "destination": "DAD",
            "airline": "KE", "depFlight": "KE457", "retFlight": "KE458",
            "days": "3", "endDate": "2027-03-24", "pax": "1", "bookingClass": "Y", "fareOnly": True,
        })

        # 1) 1일차 I + 0§0 + WPNC -> 2일차 XI§0§0 + WPNC(I 생략) -> NO ITIN 자가 복구
        sent: list[str] = []
        force_no_itin = [False]
        class FastWpncTerm:
            long_sell = True
            _price_cmd = "WPNC"
            _has_itin = False
            def cmd(self, text, settle=0.25):
                sent.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("XI§") and force_no_itin[0]:
                    force_no_itin[0] = False
                    return "NO ITIN"
                if "§" in text:
                    return " 1545 2205 5 D SEG 2 SS Y /DCKE /E"
                if text == "WPNC":
                    return (
                        " DAD KE  K   02MAR KLUV 02MAR 02MAR 1PC\n"
                        " SEL KE  L   05MAR LLUV 05MAR 05MAR 1PC\n"
                        "FARE  KRW    445000\nTOTAL KRW    764500\n"
                        "SEL KE DAD175.06KE SEL156.43NUC331.49END\n"
                        "CHANGE BOOKING CLASS - 1K 2L\n"
                    )
                return ""

        term = FastWpncTerm()
        self.assertEqual(t.query_once(term, route, 3, date(2027, 3, 2), 0.0, include_baggage=True), 445000)
        self.assertEqual(sent, ["I", "0KE457Y02MARICNDADNN1§0KE458Y05MARDADICNNN1", "WPNC"])
        self.assertTrue(term._has_itin)

        sent.clear()
        self.assertEqual(t.query_once(term, route, 3, date(2027, 3, 3), 0.0, include_baggage=True), 445000)
        self.assertEqual(sent, ["XI§0KE457Y03MARICNDADNN1§0KE458Y06MARDADICNNN1", "WPNC"])

        # NO ITIN 발생 시 I 재호출 없이 즉시 0§0로 복구
        sent.clear()
        force_no_itin[0] = True
        self.assertEqual(t.query_once(term, route, 3, date(2027, 3, 4), 0.0), 445000)
        self.assertEqual(sent, [
            "XI§0KE457Y04MARICNDADNN1§0KE458Y07MARDADICNNN1",
            "0KE457Y04MARICNDADNN1§0KE458Y07MARDADICNNN1",
            "WPNC",
        ])

        # 2) WPNC + 수화물포함조회 시 NIL 감지되면 WPNCB로 1회 리북 후 NIL 구간만 상향
        tw_route = c.normalize_route({
            "routeGroup": "VN-ICN-PQC-LCC", "origin": "ICN", "destination": "PQC",
            "airline": "TW", "depFlight": "TW055", "retFlight": "TW056",
            "days": "4", "endDate": "2027-03-24", "pax": "1", "bookingClass": "Y", "fareOnly": True,
        })
        sent_tw: list[str] = []
        seg = ["Y", "Y"]
        class WpncBagTerm:
            long_sell = True
            _price_cmd = "WPNC"
            _has_itin = False
            def cmd(self, text, settle=0.25):
                sent_tw.append(text)
                if text == "I":
                    seg[:] = ["Y", "Y"]
                    return "IGD"
                if "§" in text:
                    return " 0005 0720 6 SEG 2 SS Y /DCTW /E"
                if text == "102MARICNPQC¥TW":
                    return "02MAR TUE ICN/Z¥9 PQC/-2\n 1TW  55 Y9 H9 B9 AC ICNPQC 1900 2305"
                if text == "WPNC":
                    return (
                        " PQC TW  B   02MAR BKV 02MAR 02MAR NIL\n"
                        " SEL TW  H   06MAR HKV 06MAR 06MAR 15K\n"
                        "FARE  KRW    206400\nTOTAL KRW    504400\nSEL TW PQC64.06TW SEL89.68NUC153.74END\n"
                    )
                if text == "WPNCB":
                    seg[:] = ["B", "H"]
                    return (
                        " PQC TW  B   02MAR BKV 02MAR 02MAR NIL\n"
                        " SEL TW  H   06MAR HKV 06MAR 06MAR 15K\n"
                        "FARE  KRW    206400\nTOTAL KRW    504400\nSEL TW PQC64.06TW SEL89.68NUC153.74END\n"
                    )
                if text == "WC1H":
                    seg[0] = "H"
                    return "OK - CLASS OF SERVICE CHANGED"
                if text == "WP":
                    return (
                        " PQC TW  H   02MAR HKV 02MAR 02MAR 15K\n"
                        " SEL TW  H   06MAR HKV 06MAR 06MAR 15K\n"
                        "FARE  KRW    240800\nTOTAL KRW    538800\nSEL TW PQC89.68TW SEL89.68NUC179.36END\n"
                    )
                return ""
        self.assertEqual(t.query_once(WpncBagTerm(), tw_route, 4, date(2027, 3, 2), 0.0, include_baggage=True), 240800)
        self.assertIn("WPNC", sent_tw)
        self.assertIn("WPNCB", sent_tw)
        self.assertIn("WC1H", sent_tw)

        # 3) 미운항 요일(CN + 정상 가용 화면에 편명 없음)은 즉시 예약마감(SOLD)으로 종료(재시도 없음), 빈 가용 오류는 ERR 유지
        we_route = c.normalize_route({
            "routeGroup": "VN-ICN-CXR-LCC", "origin": "ICN", "destination": "CXR",
            "airline": "WE", "depFlight": "WE205", "retFlight": "WE206",
            "days": "4", "endDate": "2027-03-24", "pax": "1", "bookingClass": "Y", "fareOnly": True,
        })
        sent_we: list[str] = []
        broken_avail = [False]
        class NonOpTerm:
            long_sell = True
            _has_itin = False
            def cmd(self, text, settle=0.25):
                sent_we.append(text)
                if text == "I":
                    return "IGD"
                if "§" in text:
                    return "CN"
                if text.startswith("1"):
                    if broken_avail[0]:
                        return ""
                    return "01MAR MON ICN/Z¥9 CXR/-2\n 1WE 271 Y9 B9 ICNHAN 1915 2220"
                return ""
        nt = NonOpTerm()
        self.assertEqual(t.query_date(nt, we_route, 4, date(2027, 3, 1)), c.SOLD)
        self.assertEqual(sent_we.count("101MARICNCXR¥WE"), 1)  # settle=0.8 재시도 없음
        self.assertIn("미운항", nt._last_reason)

        broken_avail[0] = True
        sent_we.clear()
        self.assertEqual(t.query_date(nt, we_route, 4, date(2027, 3, 1)), c.ERR)
        self.assertEqual(sent_we.count("101MARICNCXR¥WE"), 2)  # 진짜 통신/빈 응답은 재시도 유지

        # 4) 연속 3일 마감/미운항이면 Long Sell 쿨다운(4일차부터 Long Sell 생략), 좌석 열리면 즉시 재개
        sent_cd: list[str] = []
        open_now = [False]
        class CooldownTerm:
            long_sell = True
            _price_cmd = "WPNC"
            _has_itin = False
            def cmd(self, text, settle=0.25):
                sent_cd.append(text)
                if text == "I":
                    return "IGD"
                if "§" in text:
                    return " 1545 2205 5 SEG 2 SS Y /DCKE /E" if open_now[0] else "UC1"
                if text.startswith("1"):
                    day_s = text[1:6]
                    if open_now[0]:
                        return f"{day_s} TUE ICN/Z¥9 DAD/-2\n 1KE 457 Y9 K9 ICNDAD 1110 1415\n 2KE 458 Y9 K9 DADICN 1545 2205"
                    return f"{day_s} TUE ICN/Z¥9 DAD/-2\n 1KE 457 Y0 K0 ICNDAD 1110 1415"
                if text.startswith("01Y"):
                    return " 1 KE 457Y 05MAR 5 ICNDAD SS1" if sent_cd[-2].startswith("105MAR") else " 2 KE 458Y 08MAR 1 DADICN SS1"
                if text == "WPNC":
                    return "FARE KRW 400000\nTOTAL KRW 700000\nSEL KE DAD150.00KE SEL150.00NUC300.00END"
                return ""
        cdt = CooldownTerm()
        for day_num in (1, 2, 3):
            self.assertEqual(t.query_once(cdt, route, 3, date(2027, 3, day_num), 0.0), c.SOLD)
        self.assertGreater(cdt._ls_skip_left, 0)
        sent_cd.clear()
        self.assertEqual(t.query_once(cdt, route, 3, date(2027, 3, 4), 0.0), c.SOLD)
        self.assertFalse(any("§" in cmd for cmd in sent_cd))  # 쿨다운 중 Long Sell 생략
        # 좌석이 다시 열리면 가용조회 성공 후 즉시 쿨다운 해제 -> 다음 날 Long Sell 재개
        open_now[0] = True
        self.assertEqual(t.query_once(cdt, route, 3, date(2027, 3, 5), 0.0), 400000)
        self.assertEqual(cdt._ls_skip_left, 0)
        sent_cd.clear()
        self.assertEqual(t.query_once(cdt, route, 3, date(2027, 3, 6), 0.0), 400000)
        self.assertTrue(any("§" in cmd for cmd in sent_cd))

    def test_baggage_checkbox_and_login_button_layout(self):
        from PySide6.QtWidgets import QApplication
        import sabre_app as app_mod
        import sabre_terminal as t

        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rp, cfgp = tmp / "sabre-routes.json", tmp / "sabre-config.json"
            c.save_routes(rp, [c.normalize_route({
                "routeGroup": "ICN-PQC", "origin": "ICN", "destination": "PQC",
                "airline": "TW", "depFlight": "TW055", "retFlight": "TW056",
                "days": "4", "endDate": "2027-03-24",
            })])
            orig = (app_mod.ROUTES_PATH, app_mod.CONFIG_PATH, t.run_job, t.run_single_date)
            app_mod.ROUTES_PATH, app_mod.CONFIG_PATH = rp, cfgp
            gui = app_mod.App()
            try:
                # 1) 브라우저 실행/로그인 버튼이 폴더열기 바로 왼쪽에 위치
                head_lay = gui.folder_btn.parentWidget().layout()
                head_widgets = [head_lay.itemAt(i).widget() for i in range(head_lay.count()) if head_lay.itemAt(i).widget() is not None]
                self.assertEqual(head_widgets.index(gui.login_btn) + 1, head_widgets.index(gui.folder_btn))

                # 2) 수화물포함조회 체크박스가 단건 일정 조회와 조회 시작 버튼 사이에 위치
                self.assertEqual(gui.baggage_chk.text(), "수화물포함조회")
                tb_lay = gui.run_btn.parentWidget().layout()
                tb_widgets = [tb_lay.itemAt(i).widget() for i in range(tb_lay.count()) if tb_lay.itemAt(i).widget() is not None]
                self.assertEqual(tb_widgets.index(gui.single_date_chk) + 1, tb_widgets.index(gui.baggage_chk))
                self.assertEqual(tb_widgets.index(gui.baggage_chk) + 1, tb_widgets.index(gui.run_btn))

                # 3) 실행 중 비활성화 연동 및 기간/단건 조회 양쪽에 include_baggage 전달 확인
                gui._running = True
                gui._refresh_run_button()
                self.assertFalse(gui.baggage_chk.isEnabled())
                gui._running = False
                gui._refresh_run_button()
                self.assertTrue(gui.baggage_chk.isEnabled())

                seen = []
                t.run_job = lambda *a, **kw: (seen.append(("job", kw.get("include_baggage"))), tmp / "out.xlsx")[1]
                t.run_single_date = lambda *a, **kw: (seen.append(("single", kw.get("include_baggage"))), [])[1]
                gui.worker([(gui.routes[0], 4, date(2027, 3, 2), date(2027, 3, 2))], include_baggage=True)
                gui.single_date_worker([(gui.routes[0], 4, date(2027, 3, 2), date(2027, 3, 6))], date(2027, 3, 2), date(2027, 3, 6), 1, include_baggage=True)
                self.assertEqual(seen, [("job", True), ("single", True)])
            finally:
                app_mod.ROUTES_PATH, app_mod.CONFIG_PATH, t.run_job, t.run_single_date = orig
                gui.close()
                qt_app.processEvents()

    def test_launch_and_login_pcc_only_screen(self):
        import threading
        import sabre_terminal as t

        evals = []

        class FakePage:
            def __init__(self, target):
                self.target = target
                self.closed = False

            def eval(self, expr):
                evals.append(expr)
                if "document.body?document.body.innerText" in expr:
                    return "Enter PCC"
                if "!!document.querySelector('input[name=\"userId\"]')" in expr:
                    return False
                if "!!document.querySelector('input[name=\"group\"]')" in expr:
                    return True
                if 'input[name="cmdln"]' in expr:
                    return True
                return None

            def send(self, *_a, **_kw):
                return {}

            def close(self):
                self.closed = True

        state = {"step": 0}
        def fake_find_target(host):
            if host == "accounts.havail.sabre.com":
                state["step"] += 1
                return {"url": "https://accounts.havail.sabre.com/login"} if state["step"] <= 2 else None
            if host == "srw.sabre.com":
                return {"url": "https://srw.sabre.com/"} if state["step"] >= 2 else None
            return None

        orig_find, orig_page, orig_conn, orig_sleep = t.find_target, t.Page, t.Terminal.connect, t.time.sleep
        t.find_target = fake_find_target
        t.Page = FakePage
        t.Terminal.connect = classmethod(lambda cls, prefer_api=False: FakePage({}))
        t.time.sleep = lambda *_a: None
        logs = []
        try:
            ok = t.launch_and_login(
                {"pcc": "4028"}, lambda m, _p=None: logs.append(m), threading.Event(),
                push_resend_interval=0.1, max_push_resends=0,
            )
            self.assertTrue(ok)
            self.assertTrue(any("PCC 정보를 입력했습니다." in m for m in logs))
            self.assertTrue(any('"4028"' in e and 'input[name="group"]' in e for e in evals))
        finally:
            t.find_target, t.Page, t.Terminal.connect, t.time.sleep = orig_find, orig_page, orig_conn, orig_sleep

    def test_launch_and_login_force_relogin_resets_login_tab_and_avoids_okta_false_auth_fail(self):
        import threading
        import sabre_terminal as t

        # 1) force_relogin=True & existing accounts.havail.sabre.com tab only -> _navigate_to_login 호출 확인
        nav_calls = []
        logs = []
        push_state = {"calls": 0}

        class FakePushThenFailPage:
            def __init__(self, _target):
                pass

            def eval(self, expr):
                if "document.body?document.body.innerText" in expr:
                    push_state["calls"] += 1
                    return "Authentication failed" if push_state["calls"] >= 2 else ""
                if 'input[name="userId"]' in expr or 'input[name="group"]' in expr:
                    return False
                if expr == t.PUSH_JS:
                    return True
                return ""

            def send(self, *_a, **_kw):
                return {}

            def close(self):
                pass

        orig_find, orig_page, orig_nav, orig_sleep = (
            t.find_target, t.Page, t._navigate_to_login, t.time.sleep
        )
        t.find_target = lambda host: {"url": t.LOGIN_URL} if host == "accounts.havail.sabre.com" else None
        t.Page = FakePushThenFailPage
        t._navigate_to_login = lambda target: nav_calls.append(target["url"])
        t.time.sleep = lambda *_a: None
        try:
            ok = t.launch_and_login(
                {"agentId": "u1", "password": "pw", "pcc": "R4D8"},
                lambda m, _p=None: logs.append(m),
                threading.Event(),
                force_relogin=True,
                push_resend_interval=90.0,
                max_push_resends=0,
            )
            self.assertFalse(ok)
            self.assertEqual(nav_calls, [t.LOGIN_URL])
            # Send Push 이후 Authentication failed는 아이디/비밀번호 오류로 오탐하지 않아야 함
            self.assertFalse(any("아이디/비밀번호 오류" in m for m in logs))
            self.assertTrue(any("Okta 인증이 실패했거나 만료" in m for m in logs))
        finally:
            t.find_target, t.Page, t._navigate_to_login, t.time.sleep = (
                orig_find, orig_page, orig_nav, orig_sleep
            )

        # 2) 실제 ID/PW 제출 직후(Send Push 이전) Authentication failed는 기존처럼 즉시 오류 중단
        logs2 = []
        cred_state = {"submitted": False}

        class FakeBadCredPage:
            def __init__(self, _target):
                pass

            def eval(self, expr):
                if "document.body?document.body.innerText" in expr:
                    return "Authentication failed" if cred_state["submitted"] else ""
                if "!!document.querySelector('input[name=\"userId\"]')" in expr:
                    return True
                if "['userId','password','group']" in expr:
                    cred_state["submitted"] = True
                    return None
                return ""

            def send(self, *_a, **_kw):
                return {}

            def close(self):
                pass

        t.find_target = lambda host: {"url": t.LOGIN_URL} if host == "accounts.havail.sabre.com" else None
        t.Page = FakeBadCredPage
        t.time.sleep = lambda *_a: None
        try:
            ok2 = t.launch_and_login(
                {"agentId": "u1", "password": "wrong", "pcc": "R4D8"},
                lambda m, _p=None: logs2.append(m),
                threading.Event(),
                force_relogin=False,
                push_resend_interval=90.0,
                max_push_resends=0,
            )
            self.assertFalse(ok2)
            self.assertTrue(any("아이디/비밀번호 오류" in m for m in logs2))
        finally:
            t.find_target, t.Page, t.time.sleep = orig_find, orig_page, orig_sleep

        # 3) 제출 전 화면에 이전 만료 "Authentication failed"가 남아 있는 경우 -> 1회 LOGIN_URL 재진입 후 정상 진행
        logs3, force_navs = [], []
        stale_state = {"step": 0}

        class FakeStaleAuthPage:
            def __init__(self, _target):
                pass

            def eval(self, expr):
                if "document.body?document.body.innerText" in expr:
                    return "Authentication failed" if stale_state["step"] == 0 else ""
                if "!!document.querySelector('input[name=\"userId\"]')" in expr:
                    return True
                if "['userId','password','group']" in expr:
                    stale_state["step"] = 2
                    return None
                if expr == t.PUSH_JS:
                    return True
                return ""

            def send(self, *_a, **_kw):
                return {}

            def close(self):
                pass

        def fake_force_nav(_page, url=t.LOGIN_URL):
            force_navs.append(url)
            stale_state["step"] = 1

        orig_force = t._force_navigate_page
        t.find_target = lambda host: {"url": t.LOGIN_URL} if host == "accounts.havail.sabre.com" else None
        t.Page = FakeStaleAuthPage
        t._force_navigate_page = fake_force_nav
        t.time.sleep = lambda *_a: None
        stop3 = threading.Event()

        def stop_after_push(m, _p=None):
            logs3.append(m)
            if "Okta 푸시를 보냈습니다" in m:
                stop3.set()

        try:
            t.launch_and_login(
                {"agentId": "u1", "password": "pw", "pcc": "R4D8"},
                stop_after_push,
                stop3,
                force_relogin=False,
                push_resend_interval=90.0,
                max_push_resends=0,
            )
            self.assertEqual(force_navs, [t.LOGIN_URL])
            self.assertFalse(any("아이디/비밀번호 오류" in m for m in logs3))
            self.assertTrue(any("로그인 정보를 입력했습니다." in m for m in logs3))
        finally:
            t.find_target, t.Page, t._force_navigate_page, t.time.sleep = (
                orig_find, orig_page, orig_force, orig_sleep
            )

    def test_lowest_booking_plan_and_name_entry_validation(self):
        self.assertEqual(
            c.normalize_name_entries("-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS"),
            "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS",
        )
        self.assertEqual(
            c.normalize_name_entries("-LEE/JAEYOUNG MR\n-JEONG/CHANYAE MS"),
            "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS",
        )
        self.assertEqual(
            c.normalize_name_entries("-LEE/MINJUN MSTR*C08§-I/LEE/BABY INF*I08§-2LEE/JAEYOUNG MR/CHANYAE MS"),
            "-LEE/MINJUN MSTR*C08§-I/LEE/BABY INF*I08§-2LEE/JAEYOUNG MR/CHANYAE MS",
        )
        self.assertEqual(c.normalize_name_entries("   "), "")
        for bad in (
            "ER", "E", "6AGENT§ER", "-LEE/JAEYOUNG MR§ER", "-LEE/JAEYOUNG MR§6A",
            "-LEE/A MR‡ER", "-LEE/A MR¥ER", "-LEE/A MR\x1b[A", "-/AB", "-LEE/",
        ):
            with self.assertRaises(ValueError):
                c.normalize_name_entries(bad)

        # 멀티 세그 응답(출국 SS2 + 귀국 UC2)에서 귀국이 ok로 오탐되지 않는지 검증
        mixed_sell = (
            "1 KE 843K 01DEC 2 ICNTAO SS2  0910 0950\n"
            "2 KE 844K 04DEC 5 TAOICN UC2  1100 1330"
        )
        self.assertEqual(c.sell_state(mixed_sell, "KE", 843, "01DEC", pax=2, cls="K"), "ok")
        self.assertEqual(c.sell_state(mixed_sell, "KE", 844, "04DEC", pax=2, cls="K"), "sold")
        self.assertEqual(c.sell_state(mixed_sell, "KE", 843, "01DEC", pax=2, cls="L"), "error")

        r_high = {
            "routeGroup": "ICN-TAO", "origin": "ICN", "destination": "TAO",
            "airline": "KE", "depFlight": "KE843", "retFlight": "KE844", "pax": 2,
        }
        r_low = {
            "routeGroup": "ICN-CKG", "origin": "ICN", "destination": "CKG",
            "airline": "CA", "depFlight": "CA440", "retFlight": "CA439", "pax": 2,
        }
        records = [
            {
                "route": r_high, "days": 3, "dep": date(2026, 12, 1), "arr": date(2026, 12, 4),
                "fare": 310000,
                "detail": {
                    "base": 250000, "tax": 60000, "total": 310000,
                    "segments": [
                        " 1 KE 843K 01DEC 2 ICNTAO SS2  0910 0950",
                        " 2 KE 844L 04DEC 5 TAOICN SS2  1100 1330",
                    ],
                },
            },
            {
                "route": r_low, "days": 3, "dep": date(2026, 12, 1), "arr": date(2026, 12, 4),
                "fare": 240000,
                "detail": {
                    "base": 180000, "tax": 60000, "total": 240000,
                    "depDate": "2026-12-01", "retDate": "2026-12-03",
                    "segments": [
                        " 1 CA 440V 01DEC 2 ICNCKG SS2  2010 2330",
                        " 2 CA 439W 03DEC 4 CKGICN SS2  2355 0410 04DEC 5",
                    ],
                },
            },
        ]
        plan = c.build_lowest_booking_plan(records, date(2026, 12, 1), date(2026, 12, 4))
        self.assertIsNotNone(plan)
        self.assertEqual(plan["routeGroup"], "ICN-CKG")
        self.assertEqual(plan["depClass"], "V")
        self.assertEqual(plan["retClass"], "W")
        self.assertEqual(plan["depDate"], date(2026, 12, 1))
        self.assertEqual(plan["retDate"], date(2026, 12, 3))
        self.assertEqual(plan["pax"], 2)
        self.assertEqual(plan["fare"], 240000)

        by_grp = c.build_lowest_booking_plans_by_group(records, date(2026, 12, 1), date(2026, 12, 4))
        self.assertEqual([p["routeGroup"] for p in by_grp], ["ICN-CKG", "ICN-TAO"])
        self.assertEqual([p["fare"] for p in by_grp], [240000, 310000])

        # 단건 조회 최저가는 기본운임(fareOnly)이 더 싸더라도 항상 총액(TOTAL KRW) 기준으로 선별·정렬해야 한다.
        r_low_base_high_total = {
            "routeGroup": "ICN-DAD", "origin": "ICN", "destination": "DAD",
            "airline": "KE", "depFlight": "KE461", "retFlight": "KE462", "pax": 1, "fareOnly": True,
        }
        r_high_base_low_total = {
            "routeGroup": "ICN-DAD", "origin": "ICN", "destination": "DAD",
            "airline": "TW", "depFlight": "TW011", "retFlight": "TW012", "pax": 1, "fareOnly": True,
        }
        r_other_group = {
            "routeGroup": "ICN-CXR", "origin": "ICN", "destination": "CXR",
            "airline": "ZE", "depFlight": "ZE561", "retFlight": "ZE562", "pax": 1, "fareOnly": True,
        }
        mixed_records = [
            {
                "route": r_low_base_high_total, "days": 3, "dep": date(2026, 12, 1), "arr": date(2026, 12, 4),
                "fare": 300000,  # 기본운임이 record['fare']에 들어와도 detail['total']로 비교해야 함
                "detail": {
                    "base": 300000, "tax": 220000, "total": 520000,
                    "segments": [
                        " 1 KE 461K 01DEC 2 ICNDAD SS1  1830 2125",
                        " 2 KE 462L 04DEC 5 DADICN SS1  2245 0510 05DEC 6",
                    ],
                },
            },
            {
                "route": r_high_base_low_total, "days": 3, "dep": date(2026, 12, 1), "arr": date(2026, 12, 4),
                "fare": 340000,
                "detail": {
                    "base": 340000, "tax": 90000, "total": 430000,
                    "segments": [
                        " 1 TW 011M 01DEC 2 ICNDAD SS1  1900 2155",
                        " 2 TW 012N 04DEC 5 DADICN SS1  2310 0535 05DEC 6",
                    ],
                },
            },
            {
                "route": r_other_group, "days": 3, "dep": date(2026, 12, 1), "arr": date(2026, 12, 4),
                "fare": 290000,
                "detail": {
                    "base": 290000, "tax": 170000, "total": 460000,
                    "segments": [
                        " 1 ZE 561Y 01DEC 2 ICNCXR SS1  2000 2320",
                        " 2 ZE 562Y 04DEC 5 CXRICN SS1  0020 0710",
                    ],
                },
            },
        ]
        popup_txt = c.build_single_date_popup_text(mixed_records, date(2026, 12, 1), date(2026, 12, 4))
        self.assertIn("KRW 430000\tADT\n", popup_txt)
        self.assertIn("1. KE461/462 | 기본 KRW 300,000 | 택스 KRW 220,000 | 총액 KRW 520,000", popup_txt)
        best_rec = c.extract_lowest_single_record(mixed_records)
        self.assertEqual(best_rec["route"]["depFlight"], "TW011")
        best_plan = c.build_lowest_booking_plan(mixed_records, date(2026, 12, 1), date(2026, 12, 4))
        self.assertEqual(best_plan["depFlight"], "TW011")
        self.assertEqual(best_plan["fare"], 430000)
        by_grp_mixed = c.build_lowest_booking_plans_by_group(mixed_records, date(2026, 12, 1), date(2026, 12, 4))
        self.assertEqual([p["routeGroup"] for p in by_grp_mixed], ["ICN-DAD", "ICN-CXR"])
        self.assertEqual([p["fare"] for p in by_grp_mixed], [430000, 460000])

    def test_book_segments_and_names_long_sell_no_names_and_short_sell_fallback(self):
        import threading
        import sabre_terminal as t

        plan = {
            "routeGroup": "ICN-TAO", "flightPair": "KE843/844",
            "airline": "KE", "origin": "ICN", "destination": "TAO",
            "depFlight": "KE843", "retFlight": "KE844",
            "depDate": date(2026, 12, 1), "retDate": date(2026, 12, 3),
            "depClass": "K", "retClass": "L", "pax": 2, "fare": 210000,
        }

        class FakeTerm:
            def __init__(self, fail_long_sell=False):
                self.mode = "API"
                self.cmds = []
                self.ui_cmds = []
                self.restored = False
                self.closed = False
                self.fail_long_sell = fail_long_sell

            def cmd(self, text, **_kw):
                self.cmds.append(text)
                if text == "I":
                    return "IGD"
                if text.startswith("0KE843K01DECICNTAONN2§0KE844L03DECTAOICNNN2"):
                    if self.fail_long_sell:
                        return "UNABLE TO SELL"
                    return (
                        "1 KE 843K 01DEC 2 ICNTAO SS2  0910 0950\n"
                        "2 KE 844L 03DEC 4 TAOICN SS2  1100 1330"
                    )
                if text == "101DECICNTAO¥KE":
                    return "01DEC TUE ICN/Z¥9 TAO/-1\n1KE 843 J4 Y9 K4 L0 ICNTAO 0910 0950"
                if text == "103DECTAOICN¥KE":
                    return "03DEC THU TAO/Z¥8 ICN/¥1\n1KE 844 J4 Y9 K4 L3 TAOICN 1100 1330"
                if text == "02K1":
                    return "1 KE 843K 01DEC 2 ICNTAO SS2  0910 0950"
                if text == "02L1":
                    return "2 KE 844L 03DEC 4 TAOICN SS2  1100 1330"
                if text.startswith("-"):
                    return "1.1LEE/JAEYOUNG MR  2.1JEONG/CHANYAE MS"
                if text == "*A":
                    return "1.1LEE/JAEYOUNG MR\n1 KE 843K 01DEC ICNTAO SS2"
                return ""

            def ui_cmd(self, text, **_kw):
                self.ui_cmds.append(text)
                return "1.1LEE/JAEYOUNG MR\n1 KE 843K 01DEC ICNTAO SS2"

            def restore(self):
                self.restored = True

            def minimize(self):
                pass

            def close(self):
                self.closed = True

        orig_conn = t._connect_or_relogin
        try:
            # 1) Long Sell + 명단 포함 (항상 포그라운드 UI 모드로 전환 후 입력)
            ft1 = FakeTerm(fail_long_sell=False)
            t._connect_or_relogin = lambda *_a, **_kw: ft1
            res1 = t.book_segments_and_names(
                plan, "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS", stop=threading.Event(), background=False
            )
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["namesEntered"])
            self.assertEqual(ft1.mode, "CDP")
            self.assertTrue(ft1.restored)
            self.assertEqual(
                ft1.cmds,
                [
                    "I",
                    "0KE843K01DECICNTAONN2§0KE844L03DECTAOICNNN2",
                    "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS",
                    "*A",
                ],
            )
            self.assertNotIn("ER", ft1.cmds)
            self.assertNotIn("E", ft1.cmds)
            self.assertTrue(ft1.closed)

            # 2) Long Sell + 명단없음
            ft2 = FakeTerm(fail_long_sell=False)
            t._connect_or_relogin = lambda *_a, **_kw: ft2
            res2 = t.book_segments_and_names(plan, "", stop=threading.Event(), background=False)
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["namesEntered"])
            self.assertEqual(ft2.mode, "CDP")
            self.assertTrue(ft2.restored)
            self.assertEqual(ft2.cmds, ["I", "0KE843K01DECICNTAONN2§0KE844L03DECTAOICNNN2", "*A"])

            # 3) Long Sell 거절 시 가용조회 Short Sell 폴백 (background=True 전달해도 포그라운드 UI 강제)
            ft3 = FakeTerm(fail_long_sell=True)
            t._connect_or_relogin = lambda *_a, **_kw: ft3
            res3 = t.book_segments_and_names(plan, "-LEE/JAEYOUNG MR", stop=threading.Event(), background=True)
            self.assertTrue(res3["ok"])
            self.assertEqual(ft3.mode, "CDP")
            self.assertTrue(ft3.restored)
            self.assertIn("02K1", ft3.cmds)
            self.assertIn("02L1", ft3.cmds)
            self.assertIn("-LEE/JAEYOUNG MR", ft3.cmds)
            self.assertEqual(ft3.cmds[-1], "*A")  # 마지막 I 없음

            # 4) Long Sell UI 축약 응답('SEG 2 SS T') -> I로 지우지 않고 *I 검증으로 즉시 성공
            class FakeAbbrTerm(FakeTerm):
                def cmd(self, text, **_kw):
                    self.cmds.append(text)
                    if text == "I":
                        return "IGD"
                    if text.startswith("0CA440S18DECICNCKGNN2§0CA439T21DECCKGICNNN2"):
                        return "SEG 2 SS T"
                    if text == "*I":
                        return (
                            "1 CA 440S 18DEC 5 ICNCKG SS2  1400 1655 /DCCA /E\n"
                            "2 CA 439T 21DEC 1 CKGICN SS2  0830 1300 /DCCA /E"
                        )
                    if text.startswith("-"):
                        return "1.1LEE/JAEYOUNG MR  2.1JEONG/CHANYEA MS"
                    if text == "*A":
                        return "1.1LEE/JAEYOUNG MR\n1 CA 440S 18DEC 5 ICNCKG SS2\n2 CA 439T 21DEC 1 CKGICN SS2"
                    return ""

            ca_plan = {
                "routeGroup": "CN-ICN-CKG", "flightPair": "CA440/439",
                "airline": "CA", "origin": "ICN", "destination": "CKG",
                "depFlight": "CA440", "retFlight": "CA439",
                "depDate": date(2026, 12, 18), "retDate": date(2026, 12, 21),
                "depClass": "S", "retClass": "T", "pax": 2, "fare": 340000,
            }
            ft4 = FakeAbbrTerm()
            t._connect_or_relogin = lambda *_a, **_kw: ft4
            res4 = t.book_segments_and_names(
                ca_plan, "-LEE/JAEYOUNG MR§-JEONG/CHANYEA MS", stop=threading.Event(), background=False
            )
            self.assertTrue(res4["ok"])
            self.assertEqual(
                ft4.cmds,
                [
                    "I",
                    "0CA440S18DECICNCKGNN2§0CA439T21DECCKGICNNN2",
                    "*I",
                    "-LEE/JAEYOUNG MR§-JEONG/CHANYEA MS",
                    "*A",
                ],
            )
            self.assertEqual(ft4.cmds.count("I"), 1)  # 불필요한 재초기화·Short Sell 폴백 없음

            # 5) ui_cmd()가 ¥->‡ 에코 줄만 먼저 떴을 때 조기 리턴하지 않고 실제 가용 화면을 기다리는지 검증
            polls = iter([
                "121DECCKGICN‡CA«",
                "121DECCKGICN‡CA«",
                "121DECCKGICN‡CA«\n21DEC MON CKG/Z¥8 ICN/¥1\n1CA 439 J4 Y9 S9 T9 CKGICN 0830 1300",
                "121DECCKGICN‡CA«\n21DEC MON CKG/Z¥8 ICN/¥1\n1CA 439 J4 Y9 S9 T9 CKGICN 0830 1300",
            ])

            class FakeUiTerm(t.Terminal):
                def __init__(self):
                    self.mode = "CDP"

                def eval(self, expr):
                    if expr == t.SESSION_EXPIRED_JS:
                        return False
                    if expr == t.MARK_JS or expr == t.FOCUS_JS:
                        return True
                    if expr == t.NEW_TEXT_JS:
                        return next(polls)
                    return None

                def send(self, *_a, **_kw):
                    return {}

            orig_sleep = t.time.sleep
            t.time.sleep = lambda *_a: None
            try:
                ui_term = FakeUiTerm()
                row = t.find_flight(ui_term, "121DECCKGICN¥CA", "CA", 439, "21DEC", 0.01)
                self.assertIsNotNone(row)
                self.assertEqual(row["classes"].get("T"), 9)
            finally:
                t.time.sleep = orig_sleep
        finally:
            t._connect_or_relogin = orig_conn

    def test_single_date_result_and_reserve_lowest_dialog_gui(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        from sabre_ui import ReserveLowestDialog, SingleDateResultDialog

        qt_app = QApplication.instance() or QApplication([])
        plan = {
            "routeGroup": "ICN-TAO", "flightPair": "KE843/844",
            "airline": "KE", "origin": "ICN", "destination": "TAO",
            "depFlight": "KE843", "retFlight": "KE844",
            "depDate": date(2026, 12, 1), "retDate": date(2026, 12, 3),
            "depClass": "K", "retClass": "L", "pax": 2, "fare": 210000,
        }
        dlg_disabled = SingleDateResultDialog(None, "테스트", "결과 없음", lowest_plan=None, on_reserve=None)
        self.assertEqual(dlg_disabled.reserve_btn.text(), "최저가 조회 노선으로 예약 하기")
        self.assertFalse(dlg_disabled.reserve_btn.isEnabled())
        dlg_disabled.close()

        called = []
        dlg_enabled = SingleDateResultDialog(
            None, "테스트", "최저가 결과", lowest_plan=plan, on_reserve=lambda p, n: called.append((p, n))
        )
        self.assertTrue(dlg_enabled.reserve_btn.isEnabled())
        from PySide6.QtWidgets import QPushButton
        res_btn_texts = [b.text() for b in dlg_enabled.findChildren(QPushButton)]
        self.assertEqual(res_btn_texts, ["최저가 조회 노선으로 예약 하기", "전체 복사"])
        # 전체 복사 클릭 시 클립보드 복사 + 버튼/안내 라벨 피드백 확인 및 복구 검증
        dlg_enabled.copy_all_btn.click()
        self.assertEqual(QApplication.clipboard().text(), "최저가 결과")
        self.assertEqual(dlg_enabled.copy_all_btn.text(), "✓ 복사됨")
        self.assertTrue(bool(dlg_enabled.copy_all_btn.property("copied")))
        self.assertFalse(dlg_enabled.copy_feedback_lbl.isHidden())
        self.assertEqual(dlg_enabled.copy_feedback_lbl.text(), "클립보드에 복사되었습니다")
        dlg_enabled._reset_copy_feedback()
        self.assertEqual(dlg_enabled.copy_all_btn.text(), "전체 복사")
        self.assertFalse(bool(dlg_enabled.copy_all_btn.property("copied")))
        self.assertTrue(dlg_enabled.copy_feedback_lbl.isHidden())
        dlg_enabled.close()

        # 명단 포함 입력 검증 및 버튼 구성 검증 (단일 노선그룹: 드롭다운 없음, 요약 라벨 유지)
        rdlg1 = ReserveLowestDialog(None, plan)
        self.assertIsNone(rdlg1.group_combo)
        self.assertIsNotNone(rdlg1.summary_lbl)
        rdlg_btn_texts = [b.text() for b in rdlg1.findChildren(QPushButton)]
        self.assertEqual(rdlg_btn_texts, ["명단 입력", "명단없음"])
        rdlg1.name_edit.setPlainText("-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS")
        rdlg1._accept_with_names()
        self.assertEqual(rdlg1.result(), rdlg1.DialogCode.Accepted)
        self.assertEqual(rdlg1.name_entry, "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS")
        rdlg1.close()

        # 명단없음 버튼 동작 검증
        rdlg2 = ReserveLowestDialog(None, plan)
        rdlg2.name_edit.setPlainText("-IGNORED/TEST MR")
        rdlg2._accept_without_names()
        self.assertEqual(rdlg2.result(), rdlg2.DialogCode.Accepted)
        self.assertEqual(rdlg2.name_entry, "")
        rdlg2.close()

        # 다중 노선그룹 선택 드롭다운 검증 (중복 볼드 요약 라벨 제거 및 팝업 폭 확장)
        plan2 = {
            **plan,
            "routeGroup": "ICN-CKG", "flightPair": "CA440/439", "airline": "CA",
            "destination": "CKG", "depFlight": "CA440", "retFlight": "CA439",
            "depClass": "V", "retClass": "W", "fare": 250000,
        }
        rdlg_multi = ReserveLowestDialog(None, [plan, plan2])
        self.assertIsNotNone(rdlg_multi.group_combo)
        self.assertIsNone(rdlg_multi.summary_lbl)
        self.assertGreaterEqual(rdlg_multi.width(), 660)
        self.assertEqual(rdlg_multi.group_combo.count(), 2)
        self.assertEqual(rdlg_multi.selected_plan["routeGroup"], "ICN-TAO")
        rdlg_multi.group_combo.setCurrentIndex(1)
        self.assertEqual(rdlg_multi.selected_plan["routeGroup"], "ICN-CKG")
        self.assertEqual(rdlg_multi.selected_plan["depClass"], "V")
        rdlg_multi.close()

        # 위험 명령(ER) 차단 검증
        warnings = []
        orig_warn = QMessageBox.warning
        QMessageBox.warning = lambda _p, title, msg: warnings.append((title, msg))
        try:
            rdlg3 = ReserveLowestDialog(None, plan)
            rdlg3.name_edit.setPlainText("-LEE/JAEYOUNG MR§ER")
            rdlg3._accept_with_names()
            self.assertNotEqual(rdlg3.result(), rdlg3.DialogCode.Accepted)
            self.assertTrue(warnings and warnings[0][0] == "명단 형식 오류")
            rdlg3.close()
        finally:
            QMessageBox.warning = orig_warn
        qt_app.processEvents()

    def test_app_start_reserve_lowest_and_startup_failure_cleanup(self):
        import time
        from PySide6.QtWidgets import QApplication, QMessageBox
        import sabre_app as app_mod
        import sabre_terminal as t

        qt_app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            routes_p = td_p / "sabre-routes.json"
            cfg_p = td_p / "sabre-config.json"
            c.save_routes(routes_p, [
                {"routeGroup": "ICN-TAO", "origin": "ICN", "destination": "TAO", "region": "칭다오",
                 "airline": "KE", "depFlight": "KE843", "retFlight": "KE844", "days": [2], "endDate": "2026-12-31"},
            ])
            cfg_p.write_text('{"outputRoot": "' + str(td_p).replace("\\", "\\\\") + '"}', encoding="utf-8")
            orig = (app_mod.ROUTES_PATH, app_mod.CONFIG_PATH, t.book_segments_and_names, QMessageBox.information, QMessageBox.warning)
            app_mod.ROUTES_PATH = routes_p
            app_mod.CONFIG_PATH = cfg_p
            info_msgs, warn_msgs, booked = [], [], []
            QMessageBox.information = lambda _p, title, msg: info_msgs.append((title, msg))
            QMessageBox.warning = lambda _p, title, msg: warn_msgs.append((title, msg))
            plan = {
                "routeGroup": "ICN-TAO", "flightPair": "KE843/844",
                "airline": "KE", "origin": "ICN", "destination": "TAO",
                "depFlight": "KE843", "retFlight": "KE844",
                "depDate": date(2026, 12, 1), "retDate": date(2026, 12, 3),
                "depClass": "K", "retClass": "K", "pax": 2, "fare": 320000,
            }
            gui = app_mod.App()
            try:
                gui._show_single_date_result("최저가 확인", "테스트", plan)

                # 1) 정상 실행: self._logs_dir() 잠금 획득 후 예약 입력 완료 및 잠금 해제
                def fake_book(p, names="", **_kw):
                    booked.append((p, names))
                    return {
                        "ok": True, "routeGroup": p["routeGroup"], "flightPair": p["flightPair"],
                        "depDate": "2026-12-01", "retDate": "2026-12-03",
                        "depClass": "K", "retClass": "K", "pax": 2, "namesEntered": bool(names),
                    }

                t.book_segments_and_names = fake_book
                gui.start_reserve_lowest(plan, "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS")
                deadline = time.monotonic() + 3.0
                while gui._reserving and time.monotonic() < deadline:
                    qt_app.processEvents()
                    time.sleep(0.02)
                self.assertFalse(gui._reserving)
                self.assertEqual(len(booked), 1)
                self.assertTrue(info_msgs and info_msgs[0][0] == "최저가 예약 입력 완료")
                self.assertTrue(gui.single_result_win.reserve_btn.isEnabled())
                self.assertEqual(gui.single_result_win.reserve_btn.text(), "최저가 조회 노선으로 예약 하기")
                # 잠금 해제 확인
                probe = c.try_acquire_execution_lock(gui._logs_dir(), source="probe")
                self.assertIsNotNone(probe)
                probe.release()

                # 2) 시작 단계(load_cfg) 예외 발생 시에도 잠금 해제·상태·버튼 복구 보장
                orig_load_cfg = gui.load_cfg
                gui.load_cfg = lambda: (_ for _ in ()).throw(RuntimeError("cfg boom"))
                try:
                    gui.start_reserve_lowest(plan, "")
                finally:
                    gui.load_cfg = orig_load_cfg
                self.assertFalse(gui._reserving)
                self.assertTrue(gui.single_result_win.reserve_btn.isEnabled())
                self.assertEqual(gui.single_result_win.reserve_btn.text(), "최저가 조회 노선으로 예약 하기")
                self.assertTrue(any("cfg boom" in m for _, m in warn_msgs))
                probe2 = c.try_acquire_execution_lock(gui._logs_dir(), source="probe2")
                self.assertIsNotNone(probe2)
                probe2.release()
            finally:
                app_mod.ROUTES_PATH, app_mod.CONFIG_PATH, t.book_segments_and_names, QMessageBox.information, QMessageBox.warning = orig
                gui.close()
                qt_app.processEvents()

    def test_cli_single_date_and_reserve_lowest(self):
        import io
        import json
        from contextlib import redirect_stdout
        import sabre_cli as cli
        import sabre_terminal as t

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            routes_p = td_p / "sabre-routes.json"
            c.save_routes(routes_p, [
                {"routeGroup": "ICN-TAO", "origin": "ICN", "destination": "TAO", "region": "칭다오",
                 "airline": "KE", "depFlight": "KE843", "retFlight": "KE844", "days": [2], "endDate": "2026-12-31"},
                {"routeGroup": "ICN-CKG", "origin": "ICN", "destination": "CKG", "region": "중경",
                 "airline": "CA", "depFlight": "CA440", "retFlight": "CA439", "days": [2], "endDate": "2026-12-31"},
            ])
            orig = (cli.LOGS_DIR, t.run_single_date, t.book_segments_and_names)
            cli.LOGS_DIR = td_p / "logs"
            booked = []

            def fake_single(planned, *_a, **_kw):
                out = []
                for r, days, dep, arr in planned:
                    if r["airline"] == "CA":
                        out.append({
                            "route": r, "days": days, "dep": dep, "arr": arr, "fare": 190000,
                            "detail": {
                                "base": 150000, "tax": 40000, "total": 190000,
                                "depDate": dep.isoformat(), "retDate": arr.isoformat(),
                                "depClass": "V", "retClass": "W",
                                "segments": [
                                    " 1 CA 440V 01DEC 2 ICNCKG SS2  0910 1200",
                                    " 2 CA 439W 03DEC 4 CKGICN SS2  1300 1730",
                                ],
                            },
                        })
                    else:
                        out.append({
                            "route": r, "days": days, "dep": dep, "arr": arr, "fare": 260000,
                            "detail": {
                                "base": 210000, "tax": 50000, "total": 260000,
                                "depDate": dep.isoformat(), "retDate": arr.isoformat(),
                                "depClass": "K", "retClass": "L",
                                "segments": [
                                    " 1 KE 843K 01DEC 2 ICNTAO SS2  0910 0950",
                                    " 2 KE 844L 03DEC 4 TAOICN SS2  1100 1330",
                                ],
                            },
                        })
                return out

            def fake_book(plan, name_entry="", **_kw):
                booked.append((plan, name_entry))
                return {
                    "ok": True, "routeGroup": plan["routeGroup"], "flightPair": plan["flightPair"],
                    "depDate": plan["depDate"].isoformat(), "retDate": plan["retDate"].isoformat(),
                    "depClass": plan["depClass"], "retClass": plan["retClass"],
                    "pax": plan["pax"], "namesEntered": bool(name_entry), "nameEntry": name_entry,
                }

            t.run_single_date = fake_single
            t.book_segments_and_names = fake_book
            try:
                # 1) 다중 노선그룹 조회 시 --reserve-group 미지정이면 선택 요청 반환(임의 예약 차단)
                buf0 = io.StringIO()
                with redirect_stdout(buf0):
                    rc0 = cli.main([
                        "--routes", str(routes_p), "--all", "--single-date", "--reserve-lowest",
                        "--start", "2026-12-01", "--end", "2026-12-03", "--pax", "2",
                        "--names", "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS",
                    ])
                self.assertEqual(rc0, 1)
                data0 = json.loads(buf0.getvalue())
                self.assertFalse(data0["ok"])
                self.assertTrue(data0["needsGroupSelection"])
                self.assertEqual(data0["availableGroups"], ["ICN-CKG", "ICN-TAO"])
                self.assertEqual(len(booked), 0)

                # 2) 다중 노선그룹 조회 시 --reserve-group 으로 지정한 그룹 최저가로 예약 입력
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main([
                        "--routes", str(routes_p), "--all", "--single-date", "--reserve-lowest",
                        "--reserve-group", "ICN-TAO",
                        "--start", "2026-12-01", "--end", "2026-12-03", "--pax", "2",
                        "--names", "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS",
                    ])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertTrue(data["ok"])
                self.assertEqual(data["lowest"]["routeGroup"], "ICN-CKG")
                self.assertEqual(len(data["lowestByGroup"]), 2)
                self.assertEqual(len(booked), 1)
                self.assertEqual(booked[0][0]["routeGroup"], "ICN-TAO")
                self.assertEqual(booked[0][0]["depClass"], "K")
                self.assertEqual(booked[0][1], "-LEE/JAEYOUNG MR§-JEONG/CHANYAE MS")

                # 3) 단일 노선그룹 조회 + 명단없음(--names 생략)
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main([
                        "--routes", str(routes_p), "--group", "ICN-CKG", "--reserve-lowest",
                        "--start", "2026-12-01", "--end", "2026-12-03", "--pax", "2",
                    ])
                self.assertEqual(rc2, 0)
                self.assertEqual(booked[1][0]["routeGroup"], "ICN-CKG")
                self.assertEqual(booked[1][1], "")

                # 4) 위험 명령(--names ER) 차단
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli.main([
                        "--routes", str(routes_p), "--group", "ICN-CKG", "--reserve-lowest",
                        "--start", "2026-12-01", "--end", "2026-12-03", "--names", "ER",
                    ])
                self.assertEqual(rc3, 1)
                self.assertEqual(len(booked), 2)
            finally:
                cli.LOGS_DIR, t.run_single_date, t.book_segments_and_names = orig

    def test_ui_theme_toast_and_search_empty_state(self):
        import sabre_app as app_mod
        import sabre_ui as ui_mod
        from PySide6.QtWidgets import QApplication

        qapp = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "sabre-config.json"
            self.assertEqual(ui_mod.get_ui_theme(path=cfg_p), "light")
            self.assertEqual(ui_mod.save_ui_theme("dark", path=cfg_p), "dark")
            self.assertEqual(ui_mod.get_ui_theme(path=cfg_p), "dark")
            self.assertEqual(ui_mod.apply_theme(qapp, "dark"), "dark")
            self.assertEqual(ui_mod.apply_theme(qapp, "light"), "light")

            routes_p = Path(td) / "sabre-routes.json"
            c.save_routes(routes_p, [
                {
                    "routeGroup": "ICN-TAO",
                    "origin": "ICN",
                    "destination": "TAO",
                    "airline": "KE",
                    "depFlight": "KE843",
                    "retFlight": "KE844",
                    "days": [2],
                    "endDate": "2026-12-31",
                    "enabled": True,
                }
            ])
            orig_routes = app_mod.ROUTES_PATH
            try:
                app_mod.ROUTES_PATH = routes_p
                win = app_mod.App()
                try:
                    win.set_ui_theme("dark", persist=False, notify=True)
                    self.assertEqual(win._ui_theme, "dark")
                    self.assertTrue(win.dark_mode_action.isChecked())
                    self.assertIn("라이트", win.theme_btn.text())
                    self.assertFalse(win._toast.isHidden())
                    self.assertIn("다크 모드", win._toast._label.text())

                    win.toggle_ui_theme()
                    self.assertEqual(win._ui_theme, "light")
                    self.assertFalse(win.dark_mode_action.isChecked())

                    win.main_search_edit.setText("존재하지않는노선XYZ")
                    self.assertFalse(win.search_empty_card.isHidden())
                    win.main_search_edit.clear()
                    self.assertTrue(win.search_empty_card.isHidden())
                finally:
                    win.close()
                    win.deleteLater()
            finally:
                app_mod.ROUTES_PATH = orig_routes
                ui_mod.apply_theme(qapp, "light")


if __name__ == "__main__":
    unittest.main()
