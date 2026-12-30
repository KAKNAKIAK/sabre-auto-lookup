"""세이버자동조회 공통 로직: 날짜, 화면 파싱, 판정, 엑셀 저장."""
from __future__ import annotations

import csv
import ctypes
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

_APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
OUTPUT_ROOT = _APP_DIR / "output"
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
PREMIUM = set("FAJCDIZR")
SOLD = "예약마감"
ERR = "조회불가"
WPNCB_SOLD = ("UC SEG STATUS NOT ALLOWED", "NCB RESTRICTED ON WAILISTED", "NCB RESTRICTED ON WAITLISTED",
              "NO FARE FOR CLASS USED", "NO FARE", "UNABLE TO REBOOK", "NO COMBINABLE FARES")
CITY = {
    "ICN": "SEL", "GMP": "SEL",
    "CXR": "NHA", "DMK": "BKK", "TSA": "TPE", "TFU": "CTU",
    "NRT": "TYO", "HND": "TYO", "KIX": "OSA", "ITM": "OSA", "UKB": "OSA", "CTS": "SPK",
    "PVG": "SHA", "PEK": "BJS", "PKX": "BJS",
    "LHR": "LON", "LGW": "LON", "CDG": "PAR", "ORY": "PAR", "FCO": "ROM", "MXP": "MIL", "JFK": "NYC", "EWR": "NYC",
}
ORIGIN_LABEL = {"ICN": "인천", "PUS": "부산", "GMP": "김포"}
DEST_REGION = {"CKG": "중경", "HKT": "푸켓", "CNX": "치앙마이", "GUM": "괌", "TAO": "칭다오",
               "DAD": "다낭", "CXR": "나트랑", "PQC": "푸꾸옥", "HAN": "하노이", "SGN": "호치민"}


def return_origin(route: dict) -> str:
    value = str(route.get("returnOrigin") or "").strip().upper()
    return value or str(route.get("destination") or "").strip().upper()


def _return_suffix(route: dict) -> str:
    airport = return_origin(route)
    return f"@{airport}" if airport and airport != str(route.get("destination") or "").strip().upper() else ""


def route_group(route: dict) -> str:
    rg = str(route.get("routeGroup") or "").strip().upper()
    org = str(route.get("origin") or "").strip().upper()
    dst = str(route.get("destination") or "").strip().upper()
    base = rg or (f"{org}-{dst}" if org and dst else "")
    suffix = _return_suffix(route)
    return base + suffix if base and not base.endswith(suffix) else base


def route_region(route: dict) -> str:
    region = str(route.get("region") or "").strip()
    if region:
        return region
    dest = str(route.get("destination") or "").strip().upper()
    return DEST_REGION.get(dest, dest)


def route_pax(route: dict) -> int:
    return int(route.get("pax") or 1)


def route_class(route: dict) -> str:
    return str(route.get("bookingClass") or "").strip().upper()


def route_fare_only(route: dict) -> bool:
    return bool(route.get("fareOnly", True))


def route_start_date(route: dict) -> str:
    return str(route.get("startDate") or "").strip()


def route_end_date(route: dict) -> str:
    return str(route.get("endDate") or "").strip()


def find_expired_routes(routes: list[dict], today: date | None = None) -> list[tuple[int, dict]]:
    """조회종료일이 오늘 이전인 노선 (인덱스, 노선) 목록을 반환한다."""
    ref = today or date.today()
    expired: list[tuple[int, dict]] = []
    for idx, r in enumerate(routes):
        ed = normalize_date_text(route_end_date(r))
        if not ed:
            continue
        try:
            if date.fromisoformat(ed) < ref:
                expired.append((idx, r))
        except ValueError:
            continue
    return expired


def effective_start(route: dict, default_start: date) -> date:
    """노선별 조회시작일이 기준 시작일보다 늦으면 그 날짜부터 조회한다."""
    raw = route_start_date(route)
    if not raw:
        return default_start
    return max(default_start, date.fromisoformat(raw))


def effective_end(route: dict, main_end: date | None) -> date | None:
    """메인 종료일과 노선 조회종료일 중 더 빠른 날짜(교집합)를 반환한다."""
    raw = route_end_date(route)
    route_end = date.fromisoformat(raw) if raw else None
    if main_end and route_end:
        return min(main_end, route_end)
    return main_end or route_end


def plan_jobs(jobs: list[tuple[dict, int]], main_start: date,
              main_end: date | None) -> tuple[list[tuple[dict, int, date, date]], list[str]]:
    """선택된 노선별 실제 조회 구간(교집합)을 계산하고, 종료일 공란·기간 미중첩 사유를 분리해 반환한다."""
    valid: list[tuple[dict, int, date, date]] = []
    issues: list[str] = []
    for route, days in jobs:
        label = f"{route_group(route)} {route['depFlight']} +{days}"
        job_start = effective_start(route, main_start)
        job_end = effective_end(route, main_end)
        if job_end is None:
            issues.append(f"{label}: 종료일이 설정되지 않았습니다 (메인 종료일 또는 노선 조회종료일 필요)")
        elif job_start > job_end:
            issues.append(f"{label}: 실제 시작일({job_start})이 종료일({job_end})보다 늦습니다")
        else:
            valid.append((route, days, job_start, job_end))
    return valid, issues


def ddmmm(d: date) -> str:
    return f"{d.day:02d}{MONTHS[d.month - 1]}"


def flight_no(value: str, airline: str) -> int:
    text = re.sub(r"\s+", "", str(value).upper())
    if text.startswith(airline.upper()):
        text = text[len(airline):]
    return int(re.sub(r"\D", "", text) or 0)


def flight_pair_label(route: dict) -> str:
    al = str(route.get("airline") or "")
    ret = str(route.get("retFlight") or "")
    if al and ret.startswith(al):
        ret = ret[len(al):]
    dep = str(route.get("depFlight") or "")
    return f"{dep}/{ret}" if ret else dep


def parse_availability(text: str) -> list[dict]:
    """가용 화면 글자(API 원본 호스트 텍스트 및 UI innerText 모두)를 [{line, carrier, number, classes}]로 바꾼다."""
    # 1) API 원본 호스트 형식: " 1CA     440 J6 C6 D6 ... ICNCKG ...\n             R3 Y9 B9 ..."
    host_head = re.compile(r"^\s*(\d{1,2})((?=[A-Z0-9]*[A-Z])[A-Z0-9]{2}(?:/[A-Z0-9]{2})?)\s+(\d{1,4})\s+(.*)$")
    pair_re = re.compile(r"^[A-Z][0-9LCXRS*./-]$")
    host_rows: list[dict] = []
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        m = host_head.match(lines[idx])
        if m:
            classes: dict[str, int] = {}
            for tok in m.group(4).split():
                if pair_re.match(tok):
                    classes[tok[0]] = int(tok[1]) if tok[1].isdigit() else 0
                elif classes:
                    break
            j = idx + 1
            while j < len(lines) and lines[j].startswith("      ") and not host_head.match(lines[j]):
                # Sabre 호스트 가용 화면 마지막 줄은 끝에 마침표(.)가 붙는다(예: "K9.", "GC.").
                cont = [tok.rstrip(".") for tok in lines[j].split()]
                if cont and all(pair_re.match(tok) for tok in cont):
                    for tok in cont:
                        classes[tok[0]] = int(tok[1]) if tok[1].isdigit() else 0
                    j += 1
                else:
                    break
            if classes:
                next_day = bool(re.search(r'\b\d{4}[¥+#]1\b', m.group(4)))
                host_rows.append({"line": int(m.group(1)), "carrier": m.group(2), "number": int(m.group(3)), "classes": classes, "nextDay": next_day})
                idx = j
                continue
        idx += 1
    if host_rows:
        return host_rows

    # 2) UI innerText 형식: 클래스가 공백 없이(예: J6C6Y9B9) 또는 공백으로 나뉘어 출력됨
    toks = text.split()
    carrier = re.compile(r"^(?=.*[A-Z])[A-Z0-9]{2}(/[A-Z0-9]{2})?$")
    seat_block = re.compile(r"^(?:[A-Z][0-9LCXRS*./-])+$")
    rows, i = [], 0
    while i < len(toks) - 2:
        a, b, c = toks[i], toks[i + 1], toks[i + 2]
        if a.isdigit() and 1 <= int(a) <= 99 and carrier.match(b) and c.isdigit():
            j, classes = i + 3, {}
            while j < len(toks) and seat_block.match(toks[j]):
                blk = toks[j]
                for p in range(0, len(blk), 2):
                    classes[blk[p]] = int(blk[p + 1]) if blk[p + 1].isdigit() else 0
                j += 1
            if classes:
                rows.append({"line": int(a), "carrier": b, "number": int(c), "classes": classes})
                i = j
                continue
        i += 1
    return rows


def find_row(rows: list[dict], airline: str, number: int) -> dict | None:
    return next((r for r in rows if r["carrier"] == airline and r["number"] == number), None)


def parse_operating_weekdays(avail_text: str, carrier: str, number: int) -> set[int]:
    """Sabre 가용 화면에서 편명의 운항 요일(Python weekday 0=월..6=일)을 추출한다. 표기 없으면 매일."""
    pat = re.compile(rf"^\s*\d{{1,2}}{re.escape(carrier.upper())}\s*0*{number}\b(.*)$")
    for ln in avail_text.upper().splitlines():
        m = pat.match(ln)
        if not m:
            continue
        rest = m.group(1)
        mx = re.search(r"\bX([1-7]{1,6})\s+DC", rest)
        if mx:
            return set(range(7)) - {int(ch) - 1 for ch in mx.group(1)}
        mo = re.search(r"\b([1-7]{1,6})\s+DC", rest)
        if mo:
            return {int(ch) - 1 for ch in mo.group(1)}
        return set(range(7))
    return set(range(7))


def open_class(classes: dict, pax: int = 1) -> str | None:
    """좌석이 pax석 이상 남은 이코노미 클래스. Y 우선, 없으면 None(전석 마감)."""
    keys = list(classes.keys())
    if "Y" in classes:
        # Sabre는 객실 등급 순으로 나열하므로 Y부터 끝까지가 이코노미 객실이다.
        economy = {k: classes[k] for k in keys[keys.index("Y"):]}
    else:
        economy = {k: v for k, v in classes.items() if k not in PREMIUM}
    if economy.get("Y", 0) >= pax:
        return "Y"
    return next((k for k, v in economy.items() if v >= pax), None)


def _bag_included(token: str) -> bool:
    tok = str(token or "").strip().upper()
    if not tok or tok == "NIL":
        return False
    m = re.fullmatch(r"(\d+)(?:KG|K|PC|P)", tok)
    return bool(m and int(m.group(1)) > 0)


def parse_baggage_status(text: str) -> list[bool] | None:
    """WP*BAG 또는 호스트 WP/WPNCB의 BG 열에서 출·귀국 2구간 위탁수하물 포함 여부를 반환한다."""
    up = text.upper()
    bag_lines = re.findall(r"BAG\s+ALLOWANCE\s*-[A-Z]{6}-(NIL|\d{1,2}(?:KG|K|PC|P))/", up)
    if len(bag_lines) >= 2:
        return [_bag_included(tok) for tok in bag_lines[:2]]
    bg_rows = re.findall(
        r"^\s*[A-Z]{3}\s+[A-Z0-9]{2}\s+[A-Z]\s+\d{2}[A-Z]{3}\s+\S+.*?\b(NIL|\d{1,2}(?:KG|K|PC|P))\s*$",
        up,
        re.M,
    )
    if len(bg_rows) >= 2:
        return [_bag_included(tok) for tok in bg_rows[:2]]
    return None


def parse_booked_classes(text: str, airline: str = "") -> tuple[str | None, str | None]:
    """WPNCB/WP/*I 출력에서 출국(1번)·귀국(2번) 세그의 현재 부킹 클래스를 추출한다."""
    up = text.upper()
    al_pat = re.escape(airline.upper()) if airline else r"[A-Z0-9]{2}"
    segs: dict[int, str] = {}
    for m in re.finditer(rf"^\s*([12])\s+{al_pat}\s*\d+([A-Z])\s+\d{{2}}[A-Z]{{3}}\b", up, re.M):
        segs[int(m.group(1))] = m.group(2)
    if 1 in segs and 2 in segs:
        return segs[1], segs[2]
    bg_cls = re.findall(
        rf"^\s*[A-Z]{{3}}\s+{al_pat}\s+([A-Z])\s+\d{{2}}[A-Z]{{3}}\s+\S+.*?\b(?:NIL|\d{{1,2}}(?:KG|K|PC|P))\s*$",
        up,
        re.M,
    )
    if len(bg_cls) >= 2:
        return bg_cls[0], bg_cls[1]
    return segs.get(1), segs.get(2)


def higher_economy_classes(classes: dict[str, int], current_cls: str, pax: int = 1) -> list[str]:
    """가용 화면의 이코노미 클래스 순서에서 current_cls보다 상위(왼쪽)이면서 pax석 이상 남은 클래스를 낮은 순으로 반환한다."""
    keys = list(classes.keys())
    econ_keys = keys[keys.index("Y"):] if "Y" in classes else [k for k in keys if k not in PREMIUM]
    cur = str(current_cls or "").strip().upper()
    if cur in econ_keys:
        above = econ_keys[:econ_keys.index(cur)]
        # Sabre 가용은 높은 클래스(Y) -> 낮은 클래스 순이므로, 뒤집으면 바로 한 단계 위 클래스부터 탐색한다.
        return [k for k in reversed(above) if classes.get(k, 0) >= pax]
    return [k for k in reversed(econ_keys) if classes.get(k, 0) >= pax]


def sell_state(
    text: str, airline: str = "", number: int = 0, day: str = "", pax: int = 1, cls: str = "",
    airport_pair: str = ""
) -> str:
    cls_u = cls.strip().upper()
    al_u = airline.strip().upper()
    day_u = day.strip().upper()
    if al_u and number:
        base_flt_re = re.compile(rf"\b{re.escape(al_u)}\s*0*{number}[A-Z]?\b")
        cls_flt_re = re.compile(rf"\b{re.escape(al_u)}\s*0*{number}(?:\s*{re.escape(cls_u)})\b") if cls_u else base_flt_re
        # 멀티 세그 응답(예: 출국 SS2 + 귀국 UC2) 오탐을 막기 위해 같은 세그 줄에서 편명·날짜·클래스·상태를 함께 검증한다.
        seg_lines = [
            re.sub(r"\s+", " ", ln.upper()).strip()
            for ln in text.splitlines()
            if base_flt_re.search(re.sub(r"\s+", " ", ln.upper()))
            and (not day_u or day_u in ln.upper())
        ]
        if seg_lines:
            matched_lines = [ln_u for ln_u in seg_lines if cls_flt_re.search(ln_u)
                             and (not airport_pair or re.search(rf"\b{re.escape(airport_pair)}\b", ln_u))]
            if not matched_lines:
                return "error"
            for ln_u in matched_lines:
                if re.search(rf"\b(SS|HK|GK){pax}\b", ln_u):
                    return "ok"
            for ln_u in matched_lines:
                if re.search(r"\b(UC|UN|LL|HL|NO)\d+\b|UNABLE", ln_u):
                    return "sold"
            return "error"
    up = re.sub(r"\s+", " ", text.upper())
    if airport_pair and not re.search(rf"\b{re.escape(airport_pair)}\b", up):
        return "error"
    if re.search(r"\b(UC|UN|LL|HL|NO)\d+\b|UNABLE", up):
        return "sold"
    if re.search(rf"\b(SS|HK|GK){pax}\b", up):
        if al_u:
            cls_pat = rf"(?:\s*{re.escape(cls_u)})" if cls_u else r"[A-Z]?"
            if not re.search(rf"\b{re.escape(al_u)}\s*0*{number}{cls_pat}\b", up):
                return "error"
        if day_u and day_u not in up:
            return "error"
        return "ok"
    return "error"


def parse_wpncb(text: str, airline: str, origin: str, dest: str, out_no: int = 0, ret_no: int = 0,
                out_d: str = "", ret_d: str = "", *, pax: int = 1, fare_only: bool = True,
                return_origin: str = "") -> int | str:
    inbound = return_origin or dest
    up = re.sub(r"[ \t]+", " ", text.upper())
    if fare_only:
        # UI 표("1- KRW340000")와 API 원본("FARE KRW 364000") 모두 지원하며 TOTAL/TAX는 제외한다.
        fare = re.search(r"(?:\b\d+-|(?:^|\n)\s*FARE)\s*KRW\s*([\d,]+)", up)
    else:
        # 텍스 포함 전체금액: API 원본("TOTAL KRW 303200") 또는 UI 표("1- KRW... KRW... [XT] KRW596300")
        fare = (re.search(r"(?:^|\n)\s*TOTAL\s*KRW\s*([\d,]+)", up)
                or re.search(r"\b\d+-\s*KRW\s*[\d,]+\s+KRW\s*[\d,]+(?:\s+[A-Z0-9]{2})?\s+KRW\s*([\d,]+)", up))
    city = CITY.get(origin, origin)
    dest_city = CITY.get(dest, dest)
    out_leg = f"{city} {airline} {dest}" in up or f"{city} {airline} {dest_city}" in up
    ret_leg = f"{airline} {city}" in up or f"{airline} {origin}" in up
    # Sabre Red Web WPNCB 카드의 innerText는 여정 줄이 접혀 생략될 수 있어, 있을 때만 추가 대조한다.
    has_seg_lines = bool(re.search(rf"\b1 {airline}\s*\d+[A-Z]? \d{{2}}[A-Z]{{3}}\b", up))
    segs_ok = True
    if has_seg_lines and out_no and ret_no:
        seg1 = re.search(rf"\b1 {airline}\s*0*{out_no} ?[A-Z]? {out_d}\b[^\n]*\b{origin}{dest}\b[^\n]*\b(SS|HK|GK){pax}\b", up)
        seg2 = re.search(rf"\b2 {airline}\s*0*{ret_no} ?[A-Z]? {ret_d}\b[^\n]*\b{inbound}{origin}\b[^\n]*\b(SS|HK|GK){pax}\b", up)
        segs_ok = bool(seg1 and seg2)
    adt_m = re.search(r"(?:^|\n)\s*ADT-(\d+)\b", up)
    pax_ok = True if not adt_m else (int(adt_m.group(1)) == pax)
    wpnc_tbl_ok = False
    if not has_seg_lines and out_d and ret_d and airline:
        al = re.escape(airline)
        m_tbl = re.search(
            rf"(?:^|\n)\s*([A-Z]{{3}})\s*\n"
            rf"\s*([A-Z]{{3}})\s+{al}\s+[A-Z]\s+{re.escape(out_d)}\b[^\n]*\n"
            rf"\s*\1\s+{al}\s+[A-Z]\s+{re.escape(ret_d)}\b",
            up,
        )
        if m_tbl:
            c_org, c_dst = m_tbl.group(1), m_tbl.group(2)
            org_match = (c_org == CITY[origin]) if origin in CITY else True
            dst_match = (c_dst == CITY[dest]) if dest in CITY else True
            calc_match = f"{c_org} {airline} {c_dst}" in up and f"{airline} {c_org}" in up
            wpnc_tbl_ok = c_org != c_dst and org_match and dst_match and calc_match
    # 세그 2줄이 있으면 편명·날짜·공항·인원으로 검증하고, 세그 없는 WPNC 응답은 CITY 매핑 또는 출·귀국일+왕복 운임표 구조로 검증한다.
    route_ok = segs_ok if (has_seg_lines and out_no and ret_no) else ((out_leg and ret_leg) or wpnc_tbl_ok)
    if inbound != dest:
        # 접힌 운임 카드도 지상 구간 양끝과 귀국 출발 도시를 모두 확인한다.
        if has_seg_lines:
            route_ok = bool(out_no and ret_no and segs_ok and pax_ok)
        else:
            inbound_city = CITY.get(inbound, inbound)
            calc = " ".join(up.split())
            route_ok = bool(re.search(
                rf"\b{city} {airline} (?:{dest}|{dest_city})[^/]*?//\s*"
                rf"(?:{inbound}|{inbound_city}) {airline} (?:{city}|{origin})", calc))
            route_ok = route_ok and bool(out_d and ret_d and pax_ok and re.search(
                rf"\b{airline} [A-Z] {re.escape(out_d)}\b", up) and re.search(
                rf"\b{airline} [A-Z] {re.escape(ret_d)}\b", up))
    if fare and route_ok and (has_seg_lines or pax_ok):
        return int(fare.group(1).replace(",", ""))
    if any(p in up for p in WPNCB_SOLD):
        return SOLD
    return ERR


SEG_LINE_RE = re.compile(r'^\s*[12]\s+[A-Z0-9]{2}\s*\d+[A-Z]\s+\d{2}[A-Z]{3}\b')


def seg_arrival_offset(seg_line: str) -> int:
    """Sabre 세그 줄에서 익일(+1) 도착 여부를 판별한다(예: '10DEC ... 2255 0615 11DEC 5' 또는 '0615¥1')."""
    up = seg_line.upper()
    if re.search(r'\b\d{4}[¥+#]1\b', up):
        return 1
    dates = re.findall(r'\b\d{2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\b', up)
    if len(dates) >= 2 and dates[1] != dates[0]:
        return 1
    return 0


def parse_quote_detail(text: str, *, seg_text: str = '') -> dict | None:
    """WPNCB/WP 응답에서 세그 줄과 기본운임/택스/총액(1인 KRW)을 추출한다."""
    up = re.sub(r'[ \t]+', ' ', text.upper())
    base = tax = total = None
    m_ui = re.search(r'\b\d+-\s*KRW\s*([\d,]+)\s+KRW\s*([\d,]+)(?:\s+[A-Z0-9]{2})?\s+KRW\s*([\d,]+)', up)
    if m_ui:
        base, tax, total = (int(m_ui.group(i).replace(',', '')) for i in (1, 2, 3))
    else:
        m_base = re.search(r'(?:^|\n)\s*FARE\s*KRW\s*([\d,]+)', up)
        m_tot = re.search(r'(?:^|\n)\s*TOTAL\s*KRW\s*([\d,]+)', up)
        if m_base and m_tot:
            base = int(m_base.group(1).replace(',', ''))
            total = int(m_tot.group(1).replace(',', ''))
            tax = max(0, total - base)
    if base is None or total is None or tax is None:
        return None
    segments = [ln.rstrip() for ln in text.splitlines() if SEG_LINE_RE.match(ln.upper())]
    if len(segments) < 2 and seg_text:
        segments = [ln.rstrip() for ln in seg_text.splitlines() if SEG_LINE_RE.match(ln.upper())]
    return {'base': base, 'tax': tax, 'total': total, 'segments': segments[:2]}


def format_single_date_quote(detail: dict) -> str:
    bar = '-' * 62
    segs = '\n'.join(detail.get('segments') or [])
    return (
        f'{bar}★ 최저가\n'
        f'{segs}\n\n'
        f'KRW {detail["base"]}\t\t\t\t\n'
        f'KRW {detail["tax"]}\tXT\t\n'
        f'KRW {detail["total"]}\tADT\n'
        f'{bar}'
    )


def _single_record_total(rec: dict) -> int | None:
    """단건 일정 조회 결과에서 최저가 비교 기준인 총액(TOTAL KRW)을 반환한다."""
    det = rec.get('detail')
    if isinstance(det, dict) and isinstance(det.get('total'), int):
        return det['total']
    fare = rec.get('fare')
    return fare if isinstance(fare, int) else None


def build_single_date_popup_text(records: list[dict], dep_date: date, arr_date: date | None = None) -> str:
    """노선그룹별 최저가 노선을 총액(TOTAL KRW) 기준으로 선별해 지정 양식으로 포맷해 반환한다."""
    span = f'{dep_date.isoformat()}~{arr_date.isoformat()}' if arr_date and arr_date != dep_date else dep_date.isoformat()
    grouped: dict[str, list[dict]] = {}
    for rec in records:
        grouped.setdefault(route_group(rec['route']), []).append(rec)
    blocks: list[str] = []
    multi_group = len(grouped) > 1
    for grp, items in grouped.items():
        valid = [r for r in items if isinstance(r.get('fare'), int) and r.get('detail') and _single_record_total(r) is not None]
        best = min(valid, key=lambda r: _single_record_total(r)) if valid else None
        if best is not None:
            body = format_single_date_quote(best['detail'])
        else:
            statuses = ', '.join(f"{r['route']['depFlight']}: {r.get('fare')}" for r in items)
            body = f'[{grp}] {span} 조회 가능한 최저가 노선이 없습니다 ({statuses})'
        if len(items) >= 2:
            others = [r for r in items if r is not best]
            ordered = sorted(
                others,
                key=lambda r: (0, _single_record_total(r))
                if isinstance(r.get('fare'), int) and r.get('detail') and _single_record_total(r) is not None
                else (1, 0),
            )
            rows = ['[그 외 조회 결과]' if best is not None else '[노선별 조회 결과]']
            for rank, r in enumerate(ordered, 1):
                rt = r['route']
                flt = flight_pair_label(rt)
                det = r.get('detail')
                if isinstance(r.get('fare'), int) and det:
                    entry = f"{rank}. {flt} | 기본 KRW {det['base']:,} | 택스 KRW {det['tax']:,} | 총액 KRW {det['total']:,}"
                    segs = '\n'.join(det.get('segments') or [])
                    rows.append(f'{entry}\n{segs}' if segs else entry)
                else:
                    reason = str(r.get('reason') or '').strip()
                    suffix = f' ({reason})' if reason else ''
                    rows.append(f"{rank}. {flt} | {r.get('fare')}{suffix}")
            body = body + '\n\n' + rows[0] + '\n' + '\n\n'.join(rows[1:])
        blocks.append(f'[{grp}]\n{body}' if multi_group and best is not None else body)
    return '\n\n'.join(blocks)


_NAME_CTRL_OR_CHAIN_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‡¥¤;]")
_NAME_PART_RE = re.compile(
    r"^-(?:I/[A-Z][A-Z \-]*?/[A-Z][A-Z0-9 /\-*.]*|[0-9]*[A-Z][A-Z \-]*?/[A-Z][A-Z0-9 /\-*.]*)$"
)


def normalize_name_entries(raw: str) -> str:
    """Sabre 명단 엔트리('-성/이름 호칭', 여러 명은 § 또는 줄바꿈 구분)를 정규화·검증한다.

    예약 저장(E/ER/ET/RF) 등 비명단 명령 혼입, 제어문자(ESC 등), Cross of Lorraine(‡/¥) 체이닝을
    차단하기 위해 허용 문자와 Sabre 명단 문법(-성/이름, -I/성/이름)을 엄격하게 검사한다.
    빈 입력은 ''(명단 없음)으로 반환한다.
    """
    raw_str = raw or ""
    if _NAME_CTRL_OR_CHAIN_RE.search(raw_str):
        raise ValueError(
            "명단 엔트리에 허용되지 않는 제어문자 또는 명령 구분자(‡, ¥, ;)가 포함되어 있습니다. "
            "여러 명은 § 또는 줄바꿈으로만 구분하세요."
        )
    text = raw_str.strip()
    if not text:
        return ""
    raw_parts = re.split(r"[§\r\n]+", text)
    parts = [p.strip() for p in raw_parts if p.strip()]
    if not parts:
        return ""
    for part in parts:
        up = part.upper()
        if not _NAME_PART_RE.match(up):
            raise ValueError(
                "명단 엔트리는 '-성/이름 호칭' 형식만 입력할 수 있습니다 "
                "(예: -LEE/JAEYOUNG MR§-JEONG/CHANYAE MS). 예약 저장·발권 명령은 지원하지 않습니다."
            )
    return "§".join(parts)


def extract_lowest_single_record(records: list[dict]) -> dict | None:
    """여러 노선그룹을 포함한 전체 단건 조회 결과 중 총액(TOTAL KRW) 기준 최저가 1건을 반환한다."""
    valid = [r for r in records if isinstance(r.get("fare"), int) and r.get("detail") and _single_record_total(r) is not None]
    if not valid:
        return None
    return min(valid, key=_single_record_total)


def build_lowest_booking_plan(
    records: list[dict],
    dep_date: date | None = None,
    arr_date: date | None = None,
) -> dict | None:
    """단건 일정 조회 결과 중 전체 최저가 노선의 출발·귀국 세그 예약 계획을 구성한다."""
    best = extract_lowest_single_record(records)
    if best is None:
        return None
    route = dict(best["route"])
    detail = dict(best["detail"])
    airline = str(route.get("airline") or "").strip().upper()
    dep_cls = str(detail.get("depClass") or "").strip().upper()
    ret_cls = str(detail.get("retClass") or "").strip().upper()
    if not dep_cls or not ret_cls:
        seg_text = "\n".join(detail.get("segments") or [])
        parsed_dep, parsed_ret = parse_booked_classes(seg_text, airline)
        dep_cls = dep_cls or (parsed_dep or "")
        ret_cls = ret_cls or (parsed_ret or "")
    if not dep_cls or not ret_cls:
        return None
    dep_d = date.fromisoformat(detail["depDate"]) if detail.get("depDate") else (best.get("dep") or dep_date)
    ret_d = date.fromisoformat(detail["retDate"]) if detail.get("retDate") else (best.get("arr") or arr_date)
    if not isinstance(dep_d, date) or not isinstance(ret_d, date):
        return None
    arr_d = best.get("arr") or arr_date or ret_d
    return {
        "route": route,
        "routeGroup": route_group(route),
        "flightPair": flight_pair_label(route),
        "airline": airline,
        "origin": str(route.get("origin") or "").strip().upper(),
        "destination": str(route.get("destination") or "").strip().upper(),
        "returnOrigin": return_origin(route),
        "depFlight": str(route.get("depFlight") or "").strip().upper(),
        "retFlight": str(route.get("retFlight") or "").strip().upper(),
        "depDate": dep_d,
        "retDate": ret_d,
        "arrDate": arr_d,
        "depClass": dep_cls,
        "retClass": ret_cls,
        "pax": route_pax(route),
        "fare": int(_single_record_total(best)),
        "detail": detail,
    }


def build_lowest_booking_plans_by_group(
    records: list[dict],
    dep_date: date | None = None,
    arr_date: date | None = None,
) -> list[dict]:
    """노선그룹별 최저가 예약 계획 목록을 총액(TOTAL KRW) 오름차순으로 반환한다."""
    grouped: dict[str, list[dict]] = {}
    for rec in records:
        grouped.setdefault(route_group(rec["route"]), []).append(rec)
    plans: list[dict] = []
    for items in grouped.values():
        plan = build_lowest_booking_plan(items, dep_date, arr_date)
        if plan is not None:
            plans.append(plan)
    plans.sort(key=lambda p: (int(p.get("fare") or 0), str(p.get("routeGroup") or "")))
    return plans


def output_path(route: dict, days: int, today: date, root: Path | str | None = None) -> Path:
    name = f"{today:%Y%m%d} 조회_{route['origin']}{route['destination']}{_return_suffix(route)}_{route['airline']}_플러스{days}.xlsx"
    base = Path(str(root).strip()) if str(root or "").strip() else OUTPUT_ROOT
    return base / route_region(route) / name


def group_summary_path(group: str, region: str, today: date, root: Path | str | None = None) -> Path:
    safe_group = re.sub(r'[\\/:*?"<>|]+', '-', group.strip()) or 'GROUP'
    base = Path(str(root).strip()) if str(root or '').strip() else OUTPUT_ROOT
    return base / region / f'{today:%Y%m%d} 조회_{safe_group}_최저가통합.xlsx'


def temp_job_path(route: dict, days: int, job_start: date, today: date, seq: int = 0,
                  root: Path | str | None = None) -> Path:
    """다중 편명 노선그룹 조회 시 편명/시즌별 덮어쓰기를 막는 고유 임시 엑셀 경로."""
    base = Path(str(root).strip()) if str(root or "").strip() else OUTPUT_ROOT
    pair = re.sub(r"[^A-Za-z0-9]+", "-", flight_pair_label(route)).strip("-") or route.get("airline", "FLT")
    return base / ".tmp_work" / f"{today:%Y%m%d}_{seq:03d}_{pair}_+{days}_{job_start:%m%d}.xlsx"


def _summary_col_labels(entries: list[tuple[dict, int, Path]]) -> list[str]:
    dep_groups: dict[str, list[tuple[dict, int]]] = {}
    for route, days, _p in entries:
        dep_groups.setdefault(route["depFlight"], []).append((route, days))
    raw_labels: list[str] = []
    for route, days, _p in entries:
        dep = route["depFlight"]
        same_dep = dep_groups[dep]
        if len(same_dep) == 1:
            raw_labels.append(dep)
            continue
        rets = {r.get("retFlight", "") for r, _d in same_dep}
        day_vals = {d for _r, d in same_dep}
        base = flight_pair_label(route) if len(rets) > 1 else dep
        same_pair_days = {d for r, d in same_dep if r.get("retFlight", "") == route.get("retFlight", "")}
        if len(same_pair_days) > 1 or (len(rets) == 1 and len(day_vals) > 1):
            raw_labels.append(f"{base}(+{days})")
        else:
            raw_labels.append(base)
    # 동일 편명·일수의 시즌 분할 행이 겹치면 시작월일(또는 순번)로 구분한다.
    counts: dict[str, int] = {}
    for lbl in raw_labels:
        counts[lbl] = counts.get(lbl, 0) + 1
    seen: dict[str, int] = {}
    final_labels: list[str] = []
    for (route, _days, _p), lbl in zip(entries, raw_labels):
        if counts[lbl] == 1:
            final_labels.append(lbl)
            continue
        sd = route_start_date(route)
        suffix = f"({sd[5:].replace('-', '/')})" if len(sd) >= 10 else ""
        cand = f"{lbl}{suffix}" if suffix else lbl
        if cand in seen or not suffix:
            idx = seen.get(cand, 0) + 1
            seen[cand] = idx
            final_labels.append(f"{cand}#{idx}" if (idx > 1 or not suffix) else cand)
        else:
            seen[cand] = 1
            final_labels.append(cand)
    return final_labels


def save_group_summary_workbook(path: Path, group: str, entries: list[tuple[dict, int, Path]]) -> Path:
    """한 노선그룹의 편명별 조회 엑셀을 모아 날짜별 최저가·최저가 항공 수식 시트로 저장한다."""
    if not entries:
        raise ValueError('통합할 조회 결과가 없습니다.')
    col_labels = _summary_col_labels(entries)
    col_maps: list[dict[date, int | str]] = []
    all_dates: set[date] = set()
    for route, days, xlsx_path in entries:
        per_date: dict[date, int | str] = {}
        wb_in = load_workbook(xlsx_path, read_only=True)
        try:
            ws_in = wb_in.active
            for row in ws_in.iter_rows(min_row=2, values_only=True):
                if not row or row[0] is None:
                    continue
                d_val = row[0].date() if hasattr(row[0], 'date') else date.fromisoformat(str(row[0]).strip())
                per_date[d_val] = SOLD if row[1] == ERR else row[1]
                all_dates.add(d_val)
        finally:
            wb_in.close()
        col_maps.append(per_date)

    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r'[:\\/?*\[\]]', '-', group.strip())[:31] or 'Sheet1'

    font_reg = Font(name='맑은 고딕', size=11)
    font_bold = Font(name='맑은 고딕', size=11, bold=True)
    align_c = Alignment(horizontal='center', vertical='center')
    fill_hdr = PatternFill(fill_type='solid', start_color='FFC9DAF8', end_color='FFC9DAF8')
    fill_sold = PatternFill(fill_type='solid', start_color='FFFCE4D6', end_color='FFFCE4D6')

    n_cols = len(col_labels)
    last_flight_col = 1 + n_cols
    last_letter = get_column_letter(last_flight_col)
    date_col = last_flight_col + 2
    min_col = last_flight_col + 3
    air_col = last_flight_col + 4
    min_letter = get_column_letter(min_col)

    for idx, label in enumerate(col_labels, start=2):
        cell = ws.cell(2, idx, label)
        cell.font, cell.alignment = font_bold, align_c
    for col_idx, label in ((date_col, '날짜'), (min_col, '최저가'), (air_col, '최저가 항공')):
        cell = ws.cell(2, col_idx, label)
        cell.font, cell.alignment, cell.fill = font_bold, align_c, fill_hdr

    for r_idx, d in enumerate(sorted(all_dates), start=3):
        c_date = ws.cell(r_idx, 1, d)
        c_date.font, c_date.alignment, c_date.number_format = font_reg, align_c, 'yyyy-mm-dd'
        for offset, per_date in enumerate(col_maps):
            val = per_date.get(d)
            cell = ws.cell(r_idx, 2 + offset, val)
            cell.font, cell.alignment = font_reg, align_c
            if isinstance(val, int):
                cell.number_format = '#,##0'
            elif val == SOLD:
                cell.fill = fill_sold
        sc_date = ws.cell(r_idx, date_col, f'=A{r_idx}')
        sc_date.font, sc_date.alignment, sc_date.number_format = font_reg, align_c, 'yyyy-mm-dd'
        sc_min = ws.cell(r_idx, min_col, f'=IF(COUNT(B{r_idx}:{last_letter}{r_idx})=0,"{SOLD}",MIN(B{r_idx}:{last_letter}{r_idx}))')
        sc_min.font, sc_min.alignment, sc_min.number_format = font_reg, align_c, '#,##0'
        sc_air = ws.cell(
            r_idx,
            air_col,
            f'=IF(ISNUMBER({min_letter}{r_idx}),IFERROR(INDEX($B$2:${last_letter}$2,1,MATCH({min_letter}{r_idx},B{r_idx}:{last_letter}{r_idx},0)),""),"")',
        )
        sc_air.font, sc_air.alignment = font_reg, align_c

    ws.column_dimensions['A'].width = 13
    for idx in range(2, last_flight_col + 1):
        ws.column_dimensions[get_column_letter(idx)].width = 12
    ws.column_dimensions[get_column_letter(last_flight_col + 1)].width = 4
    ws.column_dimensions[get_column_letter(date_col)].width = 13
    ws.column_dimensions[get_column_letter(min_col)].width = 12
    ws.column_dimensions[get_column_letter(air_col)].width = 14
    wb.save(path)
    return path


def save_group_summaries(grouped_done: dict[str, list[tuple[dict, int, Path]]], today: date,
                         root: Path | str | None = None, remove_sources: bool = True) -> list[Path]:
    """같은 노선그룹에서 2건 이상 완료된 항목들의 최저가 통합 엑셀을 생성하고(기본: 개별 파일 정리) 반환한다."""
    paths: list[Path] = []
    for grp, entries in grouped_done.items():
        if len(entries) >= 2:
            sum_path = group_summary_path(grp, route_region(entries[0][0]), today, root=root)
            save_group_summary_workbook(sum_path, grp, entries)
            if remove_sources:
                for _r, _d, src_path in entries:
                    if src_path != sum_path:
                        src_path.unlink(missing_ok=True)
            paths.append(sum_path)
    return paths


def basis_text(route: dict, days: int) -> str:
    region = route_region(route)
    dest = "충칭" if region == "중경" else region
    if _return_suffix(route):
        dest += f" ({route['destination']} IN, {return_origin(route)} OUT)"
    return f"{ORIGIN_LABEL.get(route['origin'], route['origin'])}/{dest} {route['airline']} *+ {days} 조회기준"


def save_workbook(path: Path, basis: str, results: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.append(["날짜", "운임", basis])
    for d in sorted(results):
        ws.append([d.isoformat(), SOLD if results[d] == ERR else results[d]])
    wb.save(path)


def verify_workbook(path: Path, basis: str, start: date, end: date) -> None:
    wb = load_workbook(path, read_only=True)
    try:
        ws = wb.active
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        c1 = ws["C1"].value
    finally:
        wb.close()
    expected = [(start + timedelta(n)).isoformat() for n in range((end - start).days + 1)]
    if c1 != basis:
        raise ValueError("C1 조회기준 불일치")
    if [r[0] for r in rows] != expected:
        raise ValueError("날짜 누락 또는 중복")
    if not all(isinstance(r[1], int) or r[1] == SOLD for r in rows):
        raise ValueError("운임 칸 형식 오류")


def load_routes(path: Path) -> list[dict]:
    routes = json.loads(path.read_text(encoding="utf-8")).get("routes", []) if path.exists() else []
    for route in routes:
        inbound = str(route.get("returnOrigin") or "").strip().upper()
        if inbound and (not re.fullmatch(r"[A-Z]{3}", inbound) or inbound == route.get("origin")):
            raise ValueError("귀국 출발지는 최초 출발지와 다른 공항 코드 3자로 입력하세요.")
    return routes


DEFAULT_BACKUP_CFG = {"enabled": True, "intervalMinutes": 0, "keepCount": 20}


def normalize_backup_cfg(cfg: dict | None = None) -> dict:
    src = cfg if isinstance(cfg, dict) else {}
    enabled = bool(src.get("enabled", DEFAULT_BACKUP_CFG["enabled"]))
    try:
        interval = max(0, min(1440, int(src.get("intervalMinutes", DEFAULT_BACKUP_CFG["intervalMinutes"]))))
    except (TypeError, ValueError):
        interval = DEFAULT_BACKUP_CFG["intervalMinutes"]
    try:
        keep = max(1, min(200, int(src.get("keepCount", DEFAULT_BACKUP_CFG["keepCount"]))))
    except (TypeError, ValueError):
        keep = DEFAULT_BACKUP_CFG["keepCount"]
    return {"enabled": enabled, "intervalMinutes": interval, "keepCount": keep}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _backup_files(backup_dir: Path) -> list[Path]:
    if not backup_dir.exists():
        return []
    return sorted(backup_dir.glob("sabre-routes_*.json"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def _prune_backups(backup_dir: Path, keep_count: int) -> None:
    for old in _backup_files(backup_dir)[max(1, keep_count):]:
        old.unlink(missing_ok=True)


def create_route_backup(routes_path: Path, backup_dir: Path, keep_count: int = 20, force: bool = True) -> Path | None:
    """현재 sabre-routes.json을 backups 폴더에 타임스탬프 파일로 백업한다."""
    if not routes_path.exists():
        return None
    raw = routes_path.read_bytes()
    existing = _backup_files(backup_dir)
    if not force and existing:
        try:
            if existing[0].read_bytes() == raw:
                return None
        except OSError:
            pass
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    target = backup_dir / f"sabre-routes_{stamp}.json"
    while target.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        target = backup_dir / f"sabre-routes_{stamp}.json"
    _atomic_write_bytes(target, raw)
    _prune_backups(backup_dir, keep_count)
    return target


def list_route_backups(backup_dir: Path) -> list[dict]:
    items = []
    for p in _backup_files(backup_dir):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            cnt = len(data.get("routes", [])) if isinstance(data, dict) else 0
            ts = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            items.append({"path": p, "name": p.name, "savedAt": ts, "count": cnt})
        except Exception:
            continue
    return items


def restore_route_backup(backup_path: Path, routes_path: Path, backup_dir: Path, keep_count: int = 20) -> list[dict]:
    data = json.loads(backup_path.read_text(encoding="utf-8"))
    routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(routes, list):
        raise ValueError("올바른 노선 백업 파일 형식이 아닙니다.")
    if routes_path.exists():
        create_route_backup(routes_path, backup_dir, keep_count=keep_count, force=False)
    payload = json.dumps({"schema": "sabre-routes-v1", "routes": routes}, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(routes_path, payload)
    return routes


def undo_latest_route_backup(routes_path: Path, backup_dir: Path) -> dict:
    """가장 최근 직전 백업으로 노선 목록을 1단계 되돌리고 사용한 스냅샷을 정리한다."""
    cur_routes = load_routes(routes_path)
    chosen: Path | None = None
    chosen_routes: list[dict] | None = None
    for bp in _backup_files(backup_dir):
        try:
            data = json.loads(bp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        routes = data.get("routes") if isinstance(data, dict) else None
        if not isinstance(routes, list):
            continue
        if routes == cur_routes:
            bp.unlink(missing_ok=True)
            continue
        chosen = bp
        chosen_routes = routes
        break
    if chosen is None or chosen_routes is None:
        raise ValueError("되돌릴 이전 노선 백업이 없습니다.")
    payload = json.dumps({"schema": "sabre-routes-v1", "routes": chosen_routes}, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(routes_path, payload)
    chosen.unlink(missing_ok=True)
    return {"restoredFrom": chosen.name, "routes": chosen_routes}


def save_routes(
    path: Path,
    routes: list[dict],
    backup_dir: Path | None = None,
    backup_cfg: dict | None = None,
) -> None:
    payload = json.dumps({"schema": "sabre-routes-v1", "routes": routes}, ensure_ascii=False, indent=2).encode("utf-8")
    if backup_dir is not None and path.exists():
        cfg = normalize_backup_cfg(backup_cfg)
        if cfg["enabled"]:
            try:
                prev = path.read_bytes()
            except OSError:
                prev = b""
            if prev and prev != payload:
                existing = _backup_files(backup_dir)
                should_backup = True
                if existing:
                    if cfg["intervalMinutes"] > 0:
                        age_sec = datetime.now().timestamp() - existing[0].stat().st_mtime
                        if age_sec < cfg["intervalMinutes"] * 60:
                            should_backup = False
                    if should_backup:
                        try:
                            if existing[0].read_bytes() == prev:
                                should_backup = False
                        except OSError:
                            pass
                if should_backup:
                    create_route_backup(path, backup_dir, keep_count=cfg["keepCount"], force=True)
    _atomic_write_bytes(path, payload)


CSV_COLUMNS = (
    ("노선그룹", "routeGroup"),
    ("출발지", "origin"),
    ("도착지", "destination"),
    ("항공사", "airline"),
    ("출국편", "depFlight"),
    ("귀국편", "retFlight"),
    ("항공일수", "days"),
    ("조회시작일", "startDate"),
    ("조회종료일", "endDate"),
    ("조회인원", "pax"),
    ("조회클래스", "bookingClass"),
    ("운임기준", "fareOnly"),
    ("사용", "enabled"),
    ("귀국 출발지", "returnOrigin"),
)
_CSV_ALIASES = {
    **{ko: key for ko, key in CSV_COLUMNS},
    **{key: key for _, key in CSV_COLUMNS},
    "항공일수(+N)": "days",
    "귀국출발지": "returnOrigin",
    "운임만": "fareOnly",
    "지역명": "region",
    "region": "region",
}


def _parse_csv_bool(value: str | None, *, default: bool, false_tokens: tuple[str, ...]) -> bool:
    text = str(value or "").strip().upper()
    if not text:
        return default
    return text not in false_tokens


def normalize_date_text(value: str | None) -> str:
    """YYYYMMDD 또는 YYYY[./-]M[./-]D 입력을 유효한 날짜일 때 YYYY-MM-DD로 정규화한다."""
    text = str(value or "").strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text) or re.fullmatch(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", text)
    if not m:
        return text
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return text


_normalize_csv_date = normalize_date_text


def export_routes_csv(path: Path, routes: list[dict]) -> None:
    """엑셀에서 한글이 깨지지 않도록 UTF-8 BOM CSV로 노선 목록을 내보낸다."""
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([ko for ko, _ in CSV_COLUMNS])
        for r in routes:
            w.writerow([
                r.get("routeGroup") or route_group(r),
                r["origin"],
                r["destination"],
                r["airline"],
                r["depFlight"],
                r["retFlight"],
                ",".join(map(str, r["days"])),
                route_start_date(r),
                r["endDate"],
                route_pax(r),
                route_class(r),
                "FARE KRW" if route_fare_only(r) else "TOTAL KRW",
                "사용" if r.get("enabled", True) else "중지",
                r.get("returnOrigin", ""),
            ])


def import_routes_csv(path: Path) -> list[dict]:
    """UTF-8(BOM)/UTF-16/CP949 및 쉼표·탭 구분 CSV를 읽어 검증된 노선 목록으로 변환한다."""
    raw_bytes = path.read_bytes()
    text = None
    encs = ("utf-16", "utf-8-sig", "cp949") if raw_bytes[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp949", "utf-16")
    for enc in encs:
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 인코딩을 읽지 못했습니다. UTF-8 또는 CP949로 저장해 주세요.")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("CSV 파일이 비어 있습니다.")
    first = lines[0]
    delim = "\t" if "\t" in first else (";" if ";" in first and "," not in first else ",")
    rows = list(csv.reader(lines, delimiter=delim))
    headers = [_CSV_ALIASES.get(h.strip(), "") for h in rows[0]]
    if not any(headers):
        raise ValueError("CSV 첫 줄 헤더를 인식할 수 없습니다. 먼저 [CSV 내보내기] 양식을 확인하세요.")
    routes: list[dict] = []
    for line_no, cols in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in cols):
            continue
        raw = {headers[i]: cols[i].strip() for i in range(min(len(headers), len(cols))) if headers[i]}
        raw["startDate"] = _normalize_csv_date(raw.get("startDate"))
        raw["endDate"] = _normalize_csv_date(raw.get("endDate"))
        raw["fareOnly"] = _parse_csv_bool(
            raw.get("fareOnly"),
            default=True,
            false_tokens=("TOTAL KRW", "TOTAL", "총액", "총액(텍스포함)", "FALSE", "0", "N", "NO", "해제"),
        )
        raw["enabled"] = _parse_csv_bool(
            raw.get("enabled"),
            default=True,
            false_tokens=("중지", "미사용", "FALSE", "0", "N", "NO"),
        )
        try:
            routes.append(normalize_route(raw))
        except ValueError as exc:
            raise ValueError(f"{line_no}행 오류: {exc}") from exc
    if not routes:
        raise ValueError("불러올 노선 데이터가 없습니다.")
    return routes


def is_complete_route(route: dict) -> bool:
    if _return_suffix(route) and (not re.fullmatch(r"[A-Z]{3}", return_origin(route))
                                  or return_origin(route) == route.get("origin")):
        return False
    keys = ("origin", "destination", "airline", "depFlight", "retFlight")
    if not all(str(route.get(k) or "").strip() for k in keys):
        return False
    if not route.get("days"):
        return False
    for k in ("startDate", "endDate"):
        val = str(route.get(k) or "").strip()
        if val:
            try:
                date.fromisoformat(val)
            except ValueError:
                return False
    return True


def normalize_route(form: dict, *, allow_partial: bool = False) -> dict:
    days = sorted({int(x) for x in re.findall(r"\d+", str(form.get("days", "")))})
    req_keys = ("origin", "destination", "airline", "depFlight", "retFlight")
    route = {k: str(form.get(k, "")).strip() for k in req_keys}
    for k in ("origin", "destination", "airline", "depFlight", "retFlight"):
        route[k] = route[k].upper()
    if not allow_partial and (not all(route.values()) or not days):
        raise ValueError("모든 칸을 입력하세요. 항공일수는 2,3 처럼 쉼표로 여러 개 입력합니다.")
    start_date = normalize_date_text(form.get("startDate"))
    if start_date:
        date.fromisoformat(start_date)
    end_date = normalize_date_text(form.get("endDate"))
    if end_date:
        date.fromisoformat(end_date)
    pax_raw = str(form.get("pax", "1")).strip() or "1"
    if not pax_raw.isdigit() or not (1 <= int(pax_raw) <= 9):
        raise ValueError("조회인원은 1~9 사이의 숫자로 입력하세요.")
    pax = int(pax_raw)
    raw_cls = str(form.get("bookingClass") or "").strip()
    booking_class = "" if raw_cls in ("최저가", "자동") else raw_cls.upper()
    if booking_class and not re.fullmatch(r"[A-Z]", booking_class):
        raise ValueError("조회클래스는 영문 1글자(예: Y, M, Q) 또는 빈칸으로 입력하세요.")
    group = route_group({**route, "routeGroup": form.get("routeGroup", "")})
    inbound = str(form.get("returnOrigin") or "").strip().upper()
    if inbound and inbound != route["destination"]:
        if not re.fullmatch(r"[A-Z]{3}", inbound) or inbound == route["origin"]:
            raise ValueError("귀국 출발지는 최초 출발지와 다른 공항 코드 3자(예: HKG)로 입력하세요.")
        route["returnOrigin"] = inbound
        group = group.removesuffix(f"@{inbound}")
    region = str(form.get("region") or "").strip() or DEST_REGION.get(route["destination"], route["destination"])
    return {
        "routeGroup": group,
        "region": region,
        **route,
        "startDate": start_date,
        "endDate": end_date,
        "days": days,
        "pax": pax,
        "bookingClass": booking_class,
        "fareOnly": bool(form.get("fareOnly", True)),
        "enabled": bool(form.get("enabled", True)),
    }


def group_routes(routes: list[dict]) -> dict[str, list[dict]]:
    """사용 중이면서 모든 필수 항목이 채워진 노선만 노선그룹 단위로 묶어 반환한다."""
    grouped: dict[str, list[dict]] = {}
    for r in routes:
        if not r.get("enabled", True) or not is_complete_route(r):
            continue
        grouped.setdefault(route_group(r), []).append(r)
    return grouped


class ExecutionLock:
    """GUI·CLI·예약 실행이 공유하는 OS 커널 배타 잠금(강제 종료 시 OS가 자동 해제)."""

    def __init__(self, lock_path: Path, owner_path: Path, fp, pid: int, source: str):
        self.lock_path = lock_path
        self.owner_path = owner_path
        self._fp = fp
        self.pid = pid
        self.source = source
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            if self.owner_path.exists():
                try:
                    data = json.loads(self.owner_path.read_text(encoding="utf-8"))
                    if int(data.get("pid") or 0) == self.pid:
                        self.owner_path.unlink(missing_ok=True)
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
        finally:
            try:
                if self._fp is not None:
                    self._fp.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                if self._fp is not None:
                    self._fp.close()
            except OSError:
                pass
            self._fp = None

    def __enter__(self) -> "ExecutionLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def read_execution_owner(logs_dir: Path) -> dict | None:
    """현재 커널 잠금 소유자 메타데이터(PID·실행 주체·시작 시각)를 읽어 반환한다."""
    owner_path = logs_dir / "execution_owner.json"
    if not owner_path.exists():
        return None
    try:
        data = json.loads(owner_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def try_acquire_execution_lock(logs_dir: Path, source: str, pid: int | None = None) -> ExecutionLock | None:
    """OS 커널 배타 파일 잠금을 논블로킹으로 획득한다. 다른 프로세스가 점유 중이면 None을 반환한다."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = logs_dir / "execution.oslock"
    owner_path = logs_dir / "execution_owner.json"
    cur_pid = int(pid or os.getpid())
    fp = lock_path.open("a+b")
    try:
        fp.seek(0, os.SEEK_END)
        if fp.tell() == 0:
            fp.write(b"\0")
            fp.flush()
        fp.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fp.close()
        except OSError:
            pass
        return None

    owner_payload = json.dumps(
        {
            "pid": cur_pid,
            "source": str(source or "unknown"),
            "startedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    try:
        _atomic_write_bytes(owner_path, owner_payload)
    except OSError:
        pass
    return ExecutionLock(lock_path, owner_path, fp, cur_pid, str(source or "unknown"))


def pid_alive(pid: int) -> bool:
    """주어진 PID 프로세스가 현재 살아 있는지 확인한다."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def summarize_workbook(path: Path) -> dict:
    """결과 엑셀 파일의 조회 일수·운임·마감·오류 건수를 요약 반환한다."""
    wb = load_workbook(path, read_only=True)
    try:
        vals = [row[1] for row in wb.active.iter_rows(min_row=2, values_only=True)]
    finally:
        wb.close()
    return {
        "file": str(path),
        "totalDays": len(vals),
        "fares": sum(isinstance(v, int) for v in vals),
        "soldOut": sum(v == SOLD for v in vals),
        "errors": sum(v == ERR for v in vals),
    }

