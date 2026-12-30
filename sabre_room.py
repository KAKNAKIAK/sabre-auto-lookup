"""세이버자동조회 Firebase 기반 부서별 방 공유 · 3-Way 병합 · 변경 이력(Audit Log) 모듈."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import sabre_core as c

SCHEMA_VERSION = "sabre-room-state-v1"
PIN_RE = re.compile(r"^\d{4,6}$")
PBKDF2_ITERATIONS = 200_000

# 세이버자동조회 전용 Firebase 프로젝트 공개 클라이언트 설정 (비밀 키 아님)
DEFAULT_FIREBASE_CONFIG: dict[str, str] = {
    "projectId": "sabre-lookup-nt2026",
    "apiKey": "AIzaSyD7okjlAMglCFhuHIHZ9O04Sj4Uxc7rUeU",
    "appId": "1:1024802997730:web:1fa140b9d202b69c72a5bb"
}

ADMIN_REQUIRED_ACTIONS = frozenset({
    "csv_import",
    "snapshot_restore",
    "history_restore",
    "change_pin",
    "delete_room",
})

FIELD_LABELS_KO: tuple[tuple[str, str], ...] = (
    ("routeGroup", "노선그룹"),
    ("origin", "출발지"),
    ("destination", "도착지"),
    ("returnOrigin", "귀국 출발지"),
    ("airline", "항공사"),
    ("depFlight", "출국편"),
    ("retFlight", "귀국편"),
    ("days", "항공일수(+N)"),
    ("startDate", "조회시작일"),
    ("endDate", "조회종료일"),
    ("pax", "조회인원"),
    ("bookingClass", "조회클래스"),
    ("fareOnly", "운임기준"),
    ("enabled", "사용"),
)


class RoomError(Exception):
    """공유방 동기화·인증·권한 일반 오류."""


class RoomNotConfiguredError(RoomError):
    """Firebase 프로젝트/API 키가 아직 설정되지 않음."""


class RoomAuthError(RoomError):
    """Firebase 익명 인증 또는 토큰 갱신 실패."""


class RoomPinError(RoomError):
    """방장 PIN 형식 오류 또는 불일치."""


class RoomAccessRevoked(RoomError):
    """입장 코드 재발급 또는 방 삭제로 접근 권한이 만료됨."""


class RoomNotFoundError(RoomError):
    """요청한 방 또는 입장 코드를 찾을 수 없음."""


class RoomConcurrencyError(RoomError):
    """원격 문서 동시 수정으로 낙관적 잠금 충돌 발생."""


class RoomNetworkError(RoomError):
    """네트워크 오류 또는 시간 초과."""


class RoomMergeConflict(RoomError):
    """동일 노선을 여러 PC에서 동시에 서로 다르게 수정해 수동 선택이 필요함."""

    def __init__(
        self,
        message: str,
        *,
        conflicts: list[dict[str, Any]],
        local_routes: list[dict],
        remote_routes: list[dict],
        remote_rev: int = 0,
    ):
        super().__init__(message)
        self.conflicts = conflicts
        self.local_routes = local_routes
        self.remote_routes = remote_routes
        self.remote_rev = remote_rev


def resolve_firebase_config(cfg: dict | None = None) -> dict[str, str]:
    """환경변수 -> 설정 파일 -> 기본 내장값 순으로 Firebase 공개 설정을 반환한다."""
    out = dict(DEFAULT_FIREBASE_CONFIG)
    if isinstance(cfg, dict):
        fb = cfg.get("firebase")
        if isinstance(fb, dict):
            for k in ("projectId", "apiKey", "appId"):
                val = str(fb.get(k) or "").strip()
                if val:
                    out[k] = val
    for env_k, key in (
        ("SABRE_FIREBASE_PROJECT_ID", "projectId"),
        ("SABRE_FIREBASE_API_KEY", "apiKey"),
        ("SABRE_FIREBASE_APP_ID", "appId"),
    ):
        val = os.environ.get(env_k, "").strip()
        if val:
            out[key] = val
    return out


def is_firebase_configured(cfg: dict | None = None) -> bool:
    fb = resolve_firebase_config(cfg)
    return bool(fb.get("projectId") and fb.get("apiKey"))


def normalize_room_key(room_name: str | None) -> str:
    return re.sub(r"\s+", "", str(room_name or "").strip()).lower()


def validate_pin(pin: str | None) -> str:
    text = str(pin or "").strip()
    if not PIN_RE.fullmatch(text):
        raise RoomPinError("방장 PIN은 숫자 4~6자리로 입력하세요.")
    return text


def validate_member_name(name: str | None) -> str:
    text = re.sub(r"\s+", " ", str(name or "").strip())
    if not text:
        raise RoomError("작성자 이름(표시 이름)을 입력하세요.")
    if len(text) > 30:
        raise RoomError("작성자 이름은 30자 이내로 입력하세요.")
    return text


def validate_room_name(name: str | None) -> str:
    text = re.sub(r"\s+", " ", str(name or "").strip())
    if not text:
        raise RoomError("부서/방 이름을 입력하세요.")
    if len(text) > 40:
        raise RoomError("부서/방 이름은 40자 이내로 입력하세요.")
    return text


def compute_lookup_hash(room_name: str) -> str:
    norm = normalize_room_key(room_name)
    return hashlib.sha256(f"sabre-room-lookup-v1:{norm}".encode("utf-8")).hexdigest()


def compute_code_verifier(room_id: str, epoch: int, room_name: str) -> str:
    norm = normalize_room_key(room_name)
    return hashlib.sha256(f"sabre-code-v1:{room_id}:{int(epoch)}:{norm}".encode("utf-8")).hexdigest()


def compute_pin_verifier(room_id: str, pin: str) -> str:
    clean_pin = validate_pin(pin)
    salt = f"sabre-pin-v1:{room_id}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", clean_pin.encode("utf-8"), salt, PBKDF2_ITERATIONS).hex()


def make_actor_tag(uid: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9]", "", str(uid or "").upper())
    return f"#{clean[-4:]}" if len(clean) >= 4 else "#LOCAL"


def _canon_route(route: dict) -> dict:
    """비교·직렬화용 노선 딕셔너리 정규화(기존 키 구조 보존)."""
    src = dict(route)
    inbound = str(src.get("returnOrigin") or "").strip().upper()
    if inbound:
        if not re.fullmatch(r"[A-Z]{3}", inbound) or inbound == src.get("origin"):
            raise ValueError("귀국 출발지는 최초 출발지와 다른 공항 코드 3자로 입력하세요.")
        if inbound != str(src.get("destination") or "").strip().upper():
            src["returnOrigin"] = inbound
        else:
            src.pop("returnOrigin", None)
    else:
        src.pop("returnOrigin", None)
    if "days" in src and isinstance(src["days"], list):
        src["days"] = sorted({int(x) for x in src["days"]})
    return src


def _route_json_key(route: dict) -> str:
    return json.dumps(_canon_route(route), ensure_ascii=False, sort_keys=True)


def _route_base_pair_key(route: dict) -> tuple[str, str, str, str, str, str]:
    return (
        c.route_group(route),
        str(route.get("origin") or "").strip().upper(),
        str(route.get("destination") or "").strip().upper(),
        str(route.get("airline") or "").strip().upper(),
        str(route.get("depFlight") or "").strip().upper(),
        str(route.get("retFlight") or "").strip().upper(),
    )


def _route_display_title(route: dict) -> str:
    grp = c.route_group(route) or "-"
    pair = c.flight_pair_label(route) or "-"
    days = ",".join(f"+{d}" for d in (route.get("days") or []))
    return f"[{grp}] {pair}" + (f" ({days})" if days else "")


def _format_field_value(key: str, route: dict) -> str:
    if key == "routeGroup":
        return c.route_group(route) or "-"
    if key == "days":
        vals = route.get("days") or []
        return ",".join(map(str, vals)) if vals else "-"
    if key == "pax":
        return str(c.route_pax(route))
    if key == "bookingClass":
        return c.route_class(route) or "최저가"
    if key == "fareOnly":
        return "FARE KRW" if c.route_fare_only(route) else "TOTAL KRW"
    if key == "enabled":
        return "사용" if route.get("enabled", True) else "중지"
    val = str(route.get(key) or "").strip()
    return val or "-"


def compute_routes_diff(before_routes: list[dict], after_routes: list[dict]) -> dict[str, Any]:
    """변경 전·후 노선 목록을 비교해 추가·수정·삭제 내역과 필드별 diff를 생성한다."""
    b_list = [_canon_route(r) for r in before_routes]
    a_list = [_canon_route(r) for r in after_routes]

    # 1) 완전 동일 노선 1:1 소거
    after_buckets: dict[str, list[int]] = {}
    for j, r in enumerate(a_list):
        after_buckets.setdefault(_route_json_key(r), []).append(j)
    matched_b: set[int] = set()
    matched_a: set[int] = set()
    for i, r in enumerate(b_list):
        q = after_buckets.get(_route_json_key(r))
        if q:
            j = q.pop(0)
            matched_b.add(i)
            matched_a.add(j)

    rem_b = [(i, b_list[i]) for i in range(len(b_list)) if i not in matched_b]
    rem_a = [(j, a_list[j]) for j in range(len(a_list)) if j not in matched_a]

    modified: list[dict[str, Any]] = []
    used_b: set[int] = set()
    used_a: set[int] = set()

    # 2) 동일 편명 쌍(그룹+출도착+항공사+출귀국편) 매칭
    a_pair_map: dict[tuple, list[tuple[int, dict]]] = {}
    for j, r in rem_a:
        a_pair_map.setdefault(_route_base_pair_key(r), []).append((j, r))
    for i, br in rem_b:
        pk = _route_base_pair_key(br)
        cands = a_pair_map.get(pk)
        if cands:
            j, ar = cands.pop(0)
            used_b.add(i)
            used_a.add(j)
            modified.append((i, br, ar))

    rem_b2 = [(i, r) for i, r in rem_b if i not in used_b]
    rem_a2 = [(j, r) for j, r in rem_a if j not in used_a]

    # 3) 같은 위치 인라인 수정(예: 편명/노선그룹 변경 포함) 보완 매칭
    if len(rem_b2) == 1 and len(rem_a2) == 1:
        i, br = rem_b2[0]
        j, ar = rem_a2[0]
        used_b.add(i)
        used_a.add(j)
        modified.append((i, br, ar))
    else:
        a_by_idx = {j: r for j, r in rem_a2}
        for i, br in rem_b2:
            if i in a_by_idx and i not in used_a:
                ar = a_by_idx[i]
                if (
                    str(br.get("origin") or "").upper() == str(ar.get("origin") or "").upper()
                    and str(br.get("destination") or "").upper() == str(ar.get("destination") or "").upper()
                ):
                    used_b.add(i)
                    used_a.add(i)
                    modified.append((i, br, ar))

    added = [r for j, r in rem_a if j not in used_a]
    deleted = [r for i, r in rem_b if i not in used_b]

    mod_items: list[dict[str, Any]] = []
    for _i, br, ar in modified:
        changes = []
        for key, label in FIELD_LABELS_KO:
            old_v = _format_field_value(key, br)
            new_v = _format_field_value(key, ar)
            if old_v != new_v:
                changes.append({"field": key, "label": label, "before": old_v, "after": new_v})
        if changes:
            mod_items.append({
                "title": _route_display_title(ar),
                "beforeTitle": _route_display_title(br),
                "changes": changes,
            })

    return {
        "changed": bool(added or deleted or mod_items),
        "added": added,
        "deleted": deleted,
        "modified": mod_items,
        "addedCount": len(added),
        "deletedCount": len(deleted),
        "modifiedCount": len(mod_items),
    }


def build_audit_entry(
    *,
    room_id: str,
    rev: int,
    actor_name: str,
    actor_uid: str,
    action: str,
    action_label: str,
    before_routes: list[dict],
    after_routes: list[dict],
    extra_note: str = "",
    created_at: str | None = None,
) -> dict[str, Any]:
    """변경 이력 테이블·상세 뷰어·복원용 감사 로그 문서를 생성한다."""
    now_dt = datetime.now()
    display_time = created_at or now_dt.strftime("%Y-%m-%d %H:%M:%S")
    actor_tag = make_actor_tag(actor_uid)
    diff = compute_routes_diff(before_routes, after_routes)

    parts: list[str] = []
    if diff["addedCount"]:
        parts.append(f"추가 {diff['addedCount']}건")
    if diff["modifiedCount"]:
        parts.append(f"수정 {diff['modifiedCount']}건")
    if diff["deletedCount"]:
        parts.append(f"삭제 {diff['deletedCount']}건")

    if diff["modifiedCount"] == 1 and not diff["addedCount"] and not diff["deletedCount"]:
        m0 = diff["modified"][0]
        ch_str = ", ".join(f"{ch['label']}({ch['before']}→{ch['after']})" for ch in m0["changes"][:3])
        if len(m0["changes"]) > 3:
            ch_str += f" 외 {len(m0['changes']) - 3}건"
        summary = f"{m0['title']}: {ch_str}"
    elif diff["addedCount"] == 1 and not diff["modifiedCount"] and not diff["deletedCount"]:
        summary = f"추가: {_route_display_title(diff['added'][0])}"
    elif diff["deletedCount"] == 1 and not diff["modifiedCount"] and not diff["addedCount"]:
        summary = f"삭제: {_route_display_title(diff['deleted'][0])}"
    elif parts:
        summary = f"{action_label} (" + ", ".join(parts) + ")"
    elif extra_note:
        summary = extra_note
    else:
        summary = f"{action_label} (총 {len(after_routes)}개 노선)"

    detail_lines = [
        f"일시: {display_time}",
        f"버전: v{rev}",
        f"작성자: {actor_name} ({actor_tag})",
        f"작업: {action_label}",
        f"요약: {summary}",
        f"노선 수: {len(before_routes)}개 → {len(after_routes)}개",
    ]
    if extra_note:
        detail_lines.append(f"비고: {extra_note}")
    detail_lines.append("")

    if diff["added"]:
        detail_lines.append(f"[추가 {len(diff['added'])}건]")
        for idx, r in enumerate(diff["added"], 1):
            detail_lines.append(
                f"  {idx}. {_route_display_title(r)} | 시작일={_format_field_value('startDate', r)} | "
                f"종료일={_format_field_value('endDate', r)} | 인원={_format_field_value('pax', r)} | "
                f"클래스={_format_field_value('bookingClass', r)} | {_format_field_value('fareOnly', r)} | "
                f"{_format_field_value('enabled', r)}"
            )
        detail_lines.append("")

    if diff["modified"]:
        detail_lines.append(f"[수정 {len(diff['modified'])}건]")
        for idx, m in enumerate(diff["modified"], 1):
            detail_lines.append(f"  {idx}. {m['title']}")
            for ch in m["changes"]:
                detail_lines.append(f"     - {ch['label']}: {ch['before']} → {ch['after']}")
        detail_lines.append("")

    if diff["deleted"]:
        detail_lines.append(f"[삭제 {len(diff['deleted'])}건]")
        for idx, r in enumerate(diff["deleted"], 1):
            detail_lines.append(
                f"  {idx}. {_route_display_title(r)} | 종료일={_format_field_value('endDate', r)}"
            )
        detail_lines.append("")

    if not diff["changed"] and not extra_note:
        detail_lines.append("노선 내용 변경 없음")

    log_id = f"{now_dt:%Y%m%d_%H%M%S}_{rev:06d}_{secrets.token_hex(3)}"
    return {
        "logId": log_id,
        "roomId": room_id,
        "rev": int(rev),
        "actorName": actor_name,
        "actorTag": actor_tag,
        "action": action,
        "actionLabel": action_label,
        "summary": summary,
        "detailText": "\n".join(detail_lines).rstrip(),
        "routeCount": len(after_routes),
        "addedCount": diff["addedCount"],
        "modifiedCount": diff["modifiedCount"],
        "deletedCount": diff["deletedCount"],
        "displayTime": display_time,
        "createdAt": display_time,
        "snapshotJson": json.dumps([_canon_route(r) for r in after_routes], ensure_ascii=False),
    }


def _indexed_route_map(routes: list[dict]) -> tuple[list[tuple[tuple, dict]], dict[tuple, dict]]:
    counts: dict[tuple, int] = {}
    ordered: list[tuple[tuple, dict]] = []
    mapping: dict[tuple, dict] = {}
    for r in routes:
        canon = _canon_route(r)
        base_k = _route_base_pair_key(canon)
        occ = counts.get(base_k, 0)
        counts[base_k] = occ + 1
        full_k = (base_k, occ)
        ordered.append((full_k, canon))
        mapping[full_k] = canon
    return ordered, mapping


def three_way_merge_routes(
    base_routes: list[dict],
    local_routes: list[dict],
    remote_routes: list[dict],
) -> list[dict]:
    """서로 다른 노선의 동시 추가·수정·삭제는 자동 병합하고, 동일 노선 동시 수정만 충돌 예외를 발생시킨다."""
    _b_ord, b_map = _indexed_route_map(base_routes)
    l_ord, l_map = _indexed_route_map(local_routes)
    r_ord, r_map = _indexed_route_map(remote_routes)

    merged_keys: list[tuple] = []
    seen_keys: set[tuple] = set()
    for k, _ in r_ord:
        if k not in seen_keys:
            seen_keys.add(k)
            merged_keys.append(k)
    for k, _ in l_ord:
        if k not in seen_keys:
            seen_keys.add(k)
            merged_keys.append(k)

    merged: list[dict] = []
    conflicts: list[dict[str, Any]] = []

    for k in merged_keys:
        b = b_map.get(k)
        l = l_map.get(k)
        r = r_map.get(k)
        b_j = _route_json_key(b) if b is not None else None
        l_j = _route_json_key(l) if l is not None else None
        r_j = _route_json_key(r) if r is not None else None

        if l_j == r_j:
            if l is not None:
                merged.append(deepcopy(l))
        elif b_j == l_j:
            if r is not None:
                merged.append(deepcopy(r))
        elif b_j == r_j:
            if l is not None:
                merged.append(deepcopy(l))
        else:
            ref = l or r or b
            conflicts.append({
                "title": _route_display_title(ref) if ref else str(k),
                "local": l,
                "remote": r,
                "base": b,
            })

    if conflicts:
        names = ", ".join(item["title"] for item in conflicts[:3])
        if len(conflicts) > 3:
            names += f" 외 {len(conflicts) - 3}건"
        raise RoomMergeConflict(
            f"다른 사용자가 같은 노선({names})을 동시에 수정했습니다.",
            conflicts=conflicts,
            local_routes=[_canon_route(x) for x in local_routes],
            remote_routes=[_canon_route(x) for x in remote_routes],
        )
    return merged


# ---------------------------------------------------------------------------
# Firestore REST 직렬화 & 백엔드 추상화
# ---------------------------------------------------------------------------

def _to_fs_value(val: Any) -> dict[str, Any]:
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, list):
        return {"arrayValue": {"values": [_to_fs_value(x) for x in val]}}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {str(k): _to_fs_value(v) for k, v in val.items()}}}
    return {"stringValue": str(val)}


def _from_fs_value(obj: dict[str, Any]) -> Any:
    if not isinstance(obj, dict):
        return obj
    if "nullValue" in obj:
        return None
    if "booleanValue" in obj:
        return bool(obj["booleanValue"])
    if "integerValue" in obj:
        return int(obj["integerValue"])
    if "doubleValue" in obj:
        return float(obj["doubleValue"])
    if "stringValue" in obj:
        return str(obj["stringValue"])
    if "timestampValue" in obj:
        return str(obj["timestampValue"])
    if "arrayValue" in obj:
        vals = obj["arrayValue"].get("values") or []
        return [_from_fs_value(v) for v in vals]
    if "mapValue" in obj:
        fields = obj["mapValue"].get("fields") or {}
        return {k: _from_fs_value(v) for k, v in fields.items()}
    return None


def _to_fs_fields(data: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _to_fs_value(v) for k, v in data.items()}


def _from_fs_doc(doc: dict[str, Any]) -> dict[str, Any]:
    fields = doc.get("fields") or {}
    parsed = {k: _from_fs_value(v) for k, v in fields.items()}
    if doc.get("updateTime"):
        parsed["_updateTime"] = str(doc["updateTime"])
    if doc.get("name"):
        parsed["_name"] = str(doc["name"])
    return parsed


class RoomBackend:
    """Firestore REST 및 메모리 테스트 백엔드 공통 인터페이스."""

    def ensure_auth(self, auth_state: dict | None, timeout: float = 10.0) -> dict[str, Any]:
        raise NotImplementedError

    def get_join_lookup(self, auth: dict, lookup_hash: str, timeout: float = 10.0) -> dict | None:
        raise NotImplementedError

    def get_room(self, auth: dict, room_id: str, timeout: float = 10.0) -> dict:
        raise NotImplementedError

    def create_session(self, auth: dict, room_id: str, session_data: dict, timeout: float = 10.0) -> None:
        raise NotImplementedError

    def grant_admin(self, auth: dict, room_id: str, pin_verifier: str, timeout: float = 10.0) -> None:
        raise NotImplementedError

    def list_logs(self, auth: dict, room_id: str, limit: int = 100, timeout: float = 10.0) -> list[dict]:
        raise NotImplementedError

    def list_sessions(self, auth: dict, room_id: str, timeout: float = 10.0) -> list[str]:
        raise NotImplementedError

    def commit(self, auth: dict, writes: list[dict[str, Any]], timeout: float = 10.0) -> None:
        raise NotImplementedError


class FirestoreRestBackend(RoomBackend):
    """표준 urllib 기반 Firebase Anonymous Auth + Firestore REST 백엔드."""

    def __init__(self, cfg: dict | None = None):
        fb = resolve_firebase_config(cfg)
        self.project_id = fb.get("projectId", "")
        self.api_key = fb.get("apiKey", "")
        self.app_id = fb.get("appId", "")

    def _require_configured(self) -> None:
        if not self.project_id or not self.api_key:
            raise RoomNotConfiguredError("Firebase 프로젝트 설정(projectId / apiKey)이 비어 있습니다.")

    def _doc_name(self, rel_path: str) -> str:
        rel = rel_path.lstrip("/")
        return f"projects/{self.project_id}/databases/(default)/documents/{rel}"

    def _fs_base(self) -> str:
        return f"https://firestore.googleapis.com/v1/projects/{self.project_id}/databases/(default)/documents"

    def _http_json(
        self,
        method: str,
        url: str,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, Any]:
        req_headers = {"Accept": "application/json", **(headers or {})}
        data: bytes | None = None
        if body is not None:
            if isinstance(body, bytes):
                data = body
            else:
                req_headers.setdefault("Content-Type", "application/json")
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return int(getattr(resp, "status", 200)), (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="ignore")
            try:
                parsed = json.loads(raw) if raw.strip() else {"error": {"message": raw}}
            except json.JSONDecodeError:
                parsed = {"error": {"message": raw or str(exc)}}
            return int(exc.code), parsed
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RoomNetworkError(f"Firebase 서버 연결에 실패했습니다: {exc}") from exc

    def ensure_auth(self, auth_state: dict | None, timeout: float = 10.0) -> dict[str, Any]:
        self._require_configured()
        cur = dict(auth_state) if isinstance(auth_state, dict) else {}
        now = time.time()
        if cur.get("uid") and cur.get("idToken") and float(cur.get("expiresAt") or 0) > now + 90:
            return cur

        refresh_tok = str(cur.get("refreshToken") or "").strip()
        if refresh_tok:
            form = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
            }).encode("utf-8")
            status, res = self._http_json(
                "POST",
                f"https://securetoken.googleapis.com/v1/token?key={urllib.parse.quote(self.api_key)}",
                body=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=timeout,
            )
            if status == 200 and res.get("id_token") and res.get("user_id"):
                expires_in = int(res.get("expires_in") or 3600)
                return {
                    "uid": str(res["user_id"]),
                    "idToken": str(res["id_token"]),
                    "refreshToken": str(res.get("refresh_token") or refresh_tok),
                    "expiresAt": now + expires_in,
                }

        status, res = self._http_json(
            "POST",
            f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={urllib.parse.quote(self.api_key)}",
            body={"returnSecureToken": True},
            timeout=timeout,
        )
        if status != 200 or not res.get("idToken") or not res.get("localId"):
            msg = ((res.get("error") or {}).get("message") if isinstance(res, dict) else str(res)) or f"HTTP {status}"
            raise RoomAuthError(f"Firebase 익명 인증에 실패했습니다: {msg}")
        expires_in = int(res.get("expiresIn") or 3600)
        return {
            "uid": str(res["localId"]),
            "idToken": str(res["idToken"]),
            "refreshToken": str(res.get("refreshToken") or ""),
            "expiresAt": now + expires_in,
        }

    def _auth_headers(self, auth: dict) -> dict[str, str]:
        return {"Authorization": f"Bearer {auth['idToken']}"}

    def get_join_lookup(self, auth: dict, lookup_hash: str, timeout: float = 10.0) -> dict | None:
        self._require_configured()
        url = f"{self._fs_base()}/join_lookup/{urllib.parse.quote(lookup_hash)}"
        status, res = self._http_json("GET", url, headers=self._auth_headers(auth), timeout=timeout)
        if status == 404:
            return None
        if status == 403:
            raise RoomAuthError("방 조회 권한이 없습니다.")
        if status != 200:
            raise RoomError(f"입장 코드 확인 실패 (HTTP {status})")
        return _from_fs_doc(res)

    def get_room(self, auth: dict, room_id: str, timeout: float = 10.0) -> dict:
        self._require_configured()
        url = f"{self._fs_base()}/rooms/{urllib.parse.quote(room_id)}"
        status, res = self._http_json("GET", url, headers=self._auth_headers(auth), timeout=timeout)
        if status == 404:
            raise RoomNotFoundError("존재하지 않거나 삭제된 방입니다.")
        if status == 403:
            raise RoomAccessRevoked("입장 코드가 변경되었거나 방 접근 권한이 없습니다.")
        if status != 200:
            raise RoomError(f"방 정보 조회 실패 (HTTP {status})")
        return _from_fs_doc(res)

    def create_session(self, auth: dict, room_id: str, session_data: dict, timeout: float = 10.0) -> None:
        self._require_configured()
        uid = auth["uid"]
        url = f"{self._fs_base()}/rooms/{urllib.parse.quote(room_id)}/sessions/{urllib.parse.quote(uid)}"
        status, res = self._http_json(
            "PATCH",
            url,
            body={"fields": _to_fs_fields(session_data)},
            headers=self._auth_headers(auth),
            timeout=timeout,
        )
        if status == 403:
            raise RoomAccessRevoked("입장 코드가 일치하지 않거나 만료되었습니다.")
        if status != 200:
            msg = ((res.get("error") or {}).get("message") if isinstance(res, dict) else "") or f"HTTP {status}"
            raise RoomError(f"방 세션 등록 실패: {msg}")

    def grant_admin(self, auth: dict, room_id: str, pin_verifier: str, timeout: float = 10.0) -> None:
        self._require_configured()
        uid = auth["uid"]
        url = f"{self._fs_base()}/rooms/{urllib.parse.quote(room_id)}/admin_grants/{urllib.parse.quote(uid)}"
        status, _res = self._http_json(
            "PATCH",
            url,
            body={"fields": _to_fs_fields({"pinVerifier": pin_verifier, "createdAt": datetime.now().isoformat()})},
            headers=self._auth_headers(auth),
            timeout=timeout,
        )
        if status == 403:
            raise RoomPinError("방장 PIN 번호가 일치하지 않습니다.")
        if status != 200:
            raise RoomError(f"방장 PIN 검증 실패 (HTTP {status})")

    def list_logs(self, auth: dict, room_id: str, limit: int = 100, timeout: float = 10.0) -> list[dict]:
        self._require_configured()
        url = f"{self._fs_base()}/rooms/{urllib.parse.quote(room_id)}:runQuery"
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "logs"}],
                "orderBy": [{"field": {"fieldPath": "rev"}, "direction": "DESCENDING"}],
                "limit": max(1, min(500, int(limit))),
            }
        }
        status, res = self._http_json("POST", url, body=query, headers=self._auth_headers(auth), timeout=timeout)
        if status == 403:
            raise RoomAccessRevoked("방 변경 이력을 읽을 권한이 없습니다. 입장 코드를 확인하세요.")
        if status != 200:
            raise RoomError(f"방 변경 이력 조회 실패 (HTTP {status})")
        items: list[dict] = []
        if isinstance(res, list):
            for row in res:
                doc = row.get("document") if isinstance(row, dict) else None
                if isinstance(doc, dict):
                    items.append(_from_fs_doc(doc))
        return items

    def list_sessions(self, auth: dict, room_id: str, timeout: float = 10.0) -> list[str]:
        self._require_configured()
        url = f"{self._fs_base()}/rooms/{urllib.parse.quote(room_id)}/sessions?pageSize=200"
        status, res = self._http_json("GET", url, headers=self._auth_headers(auth), timeout=timeout)
        if status != 200 or not isinstance(res, dict):
            return []
        ids: list[str] = []
        for doc in res.get("documents") or []:
            name = str(doc.get("name") or "")
            if "/" in name:
                ids.append(name.rsplit("/", 1)[-1])
        return ids

    def commit(self, auth: dict, writes: list[dict[str, Any]], timeout: float = 10.0) -> None:
        self._require_configured()
        fs_writes: list[dict[str, Any]] = []
        for w in writes:
            op = w["op"]
            doc_name = self._doc_name(w["path"])
            item: dict[str, Any] = {}
            if op == "set":
                item["update"] = {"name": doc_name, "fields": _to_fs_fields(w["data"])}
            elif op == "delete":
                item["delete"] = doc_name
            else:
                raise ValueError(f"Unknown commit op: {op}")
            cond: dict[str, Any] = {}
            if w.get("mustNotExist"):
                cond["exists"] = False
            elif w.get("updateTime"):
                cond["updateTime"] = w["updateTime"]
            if cond:
                item["currentDocument"] = cond
            fs_writes.append(item)

        url = f"{self._fs_base()}:commit"
        status, res = self._http_json(
            "POST",
            url,
            body={"writes": fs_writes},
            headers=self._auth_headers(auth),
            timeout=timeout,
        )
        if status == 200:
            return
        err_obj = (res.get("error") or {}) if isinstance(res, dict) else {}
        err_status = str(err_obj.get("status") or "")
        err_msg = str(err_obj.get("message") or f"HTTP {status}")
        if status in (400, 409) and (
            err_status in ("FAILED_PRECONDITION", "ABORTED", "ALREADY_EXISTS")
            or "does not match" in err_msg.lower()
            or "already exists" in err_msg.lower()
        ):
            raise RoomConcurrencyError(err_msg)
        if status == 403:
            raise RoomAccessRevoked("방 접근 권한이 없거나 입장 코드가 변경되었습니다.")
        if status == 404:
            raise RoomNotFoundError("존재하지 않거나 삭제된 방입니다.")
        raise RoomError(f"방 데이터 저장 실패 (HTTP {status}): {err_msg}")


class MemoryRoomBackend(RoomBackend):
    """단위 테스트용 인메모리 Firestore 규칙 시뮬레이션 백엔드."""

    def __init__(self):
        self._lock = threading.RLock()
        self._seq = 0
        self.join_lookup: dict[str, dict] = {}
        self.rooms: dict[str, dict] = {}
        self.code_secrets: dict[str, set[str]] = {}
        self.pin_secrets: dict[str, set[str]] = {}
        self.admin_grants: dict[str, set[str]] = {}
        self.sessions: dict[str, dict[str, dict]] = {}
        self.logs: dict[str, dict[str, dict]] = {}

    def _next_stamp(self) -> str:
        self._seq += 1
        return f"mem-t-{self._seq:06d}"

    def ensure_auth(self, auth_state: dict | None, timeout: float = 10.0) -> dict[str, Any]:
        with self._lock:
            cur = dict(auth_state) if isinstance(auth_state, dict) else {}
            if cur.get("uid") and cur.get("idToken"):
                return cur
            self._seq += 1
            uid = f"memuid_{self._seq:04d}_{secrets.token_hex(2)}"
            return {
                "uid": uid,
                "idToken": f"tok_{uid}",
                "refreshToken": f"ref_{uid}",
                "expiresAt": time.time() + 3600,
            }

    def _is_member(self, uid: str, room_id: str) -> bool:
        rm = self.rooms.get(room_id)
        sess = self.sessions.get(room_id, {}).get(uid)
        return bool(rm and sess and int(sess.get("epoch", -1)) == int(rm.get("epoch", -2)))

    def _has_admin(self, uid: str, room_id: str) -> bool:
        return uid in self.admin_grants.get(room_id, set())

    def get_join_lookup(self, auth: dict, lookup_hash: str, timeout: float = 10.0) -> dict | None:
        with self._lock:
            doc = self.join_lookup.get(lookup_hash)
            return deepcopy(doc) if doc is not None else None

    def get_room(self, auth: dict, room_id: str, timeout: float = 10.0) -> dict:
        with self._lock:
            rm = self.rooms.get(room_id)
            if rm is None:
                raise RoomNotFoundError("존재하지 않거나 삭제된 방입니다.")
            if not self._is_member(auth["uid"], room_id):
                raise RoomAccessRevoked("입장 코드가 변경되었거나 방 접근 권한이 없습니다.")
            return deepcopy(rm)

    def create_session(self, auth: dict, room_id: str, session_data: dict, timeout: float = 10.0) -> None:
        with self._lock:
            rm = self.rooms.get(room_id)
            if rm is None:
                raise RoomNotFoundError("존재하지 않거나 삭제된 방입니다.")
            cv = str(session_data.get("codeVerifier") or "")
            if cv not in self.code_secrets.get(room_id, set()):
                raise RoomAccessRevoked("입장 코드가 일치하지 않거나 만료되었습니다.")
            if int(session_data.get("epoch", -1)) != int(rm.get("epoch", -2)):
                raise RoomAccessRevoked("입장 코드가 변경되었습니다.")
            self.sessions.setdefault(room_id, {})[auth["uid"]] = deepcopy(session_data)

    def grant_admin(self, auth: dict, room_id: str, pin_verifier: str, timeout: float = 10.0) -> None:
        with self._lock:
            if pin_verifier not in self.pin_secrets.get(room_id, set()):
                raise RoomPinError("방장 PIN 번호가 일치하지 않습니다.")
            self.admin_grants.setdefault(room_id, set()).add(auth["uid"])

    def list_logs(self, auth: dict, room_id: str, limit: int = 100, timeout: float = 10.0) -> list[dict]:
        with self._lock:
            if not self._is_member(auth["uid"], room_id):
                raise RoomAccessRevoked("방 변경 이력을 읽을 권한이 없습니다. 입장 코드를 확인하세요.")
            items = sorted(self.logs.get(room_id, {}).values(), key=lambda x: int(x.get("rev", 0)), reverse=True)
            return deepcopy(items[:limit])

    def list_sessions(self, auth: dict, room_id: str, timeout: float = 10.0) -> list[str]:
        with self._lock:
            if not self._has_admin(auth["uid"], room_id):
                return []
            return list(self.sessions.get(room_id, {}).keys())

    def commit(self, auth: dict, writes: list[dict[str, Any]], timeout: float = 10.0) -> None:
        uid = auth["uid"]
        with self._lock:
            # 선행 조건(updateTime / mustNotExist) 및 권한 사전 검증
            for w in writes:
                parts = w["path"].strip("/").split("/")
                if parts[0] == "rooms" and len(parts) == 2:
                    rid = parts[1]
                    cur = self.rooms.get(rid)
                    if w.get("mustNotExist") and cur is not None:
                        raise RoomConcurrencyError("Document already exists")
                    if w.get("updateTime"):
                        if cur is None or cur.get("_updateTime") != w["updateTime"]:
                            raise RoomConcurrencyError("updateTime does not match")
                    if w["op"] == "set" and cur is not None:
                        new_epoch = int(w["data"].get("epoch", 0))
                        old_epoch = int(cur.get("epoch", 0))
                        if new_epoch != old_epoch:
                            if not self._has_admin(uid, rid):
                                raise RoomAccessRevoked("방장 권한이 필요합니다.")
                        elif not self._is_member(uid, rid):
                            raise RoomAccessRevoked("방 접근 권한이 없습니다.")
                        if int(w["data"].get("rev", 0)) != int(cur.get("rev", 0)) + 1:
                            raise RoomConcurrencyError("rev mismatch")
                    if w["op"] == "delete" and cur is not None and not self._has_admin(uid, rid):
                        raise RoomAccessRevoked("방장 권한이 필요합니다.")
                elif parts[0] == "join_lookup" and len(parts) == 2:
                    lh = parts[1]
                    cur_lu = self.join_lookup.get(lh)
                    if w["op"] == "set" and cur_lu is not None:
                        if not self._has_admin(uid, str(cur_lu.get("roomId") or "")):
                            raise RoomAccessRevoked("권한이 없습니다.")
                    if w["op"] == "delete" and cur_lu is not None:
                        if not self._has_admin(uid, str(cur_lu.get("roomId") or "")):
                            raise RoomAccessRevoked("권한이 없습니다.")
                elif parts[0] == "rooms" and len(parts) == 4 and parts[2] == "logs":
                    rid = parts[1]
                    if w["op"] == "set" and rid in self.rooms and not self._is_member(uid, rid):
                        raise RoomAccessRevoked("방 접근 권한이 없습니다.")
                    if w["op"] == "delete" and not self._has_admin(uid, rid):
                        raise RoomAccessRevoked("방장 권한이 필요합니다.")

            # 실제 적용
            for w in writes:
                parts = w["path"].strip("/").split("/")
                op = w["op"]
                if parts[0] == "join_lookup" and len(parts) == 2:
                    if op == "set":
                        self.join_lookup[parts[1]] = {**deepcopy(w["data"]), "_updateTime": self._next_stamp()}
                    else:
                        self.join_lookup.pop(parts[1], None)
                elif parts[0] == "rooms" and len(parts) == 2:
                    rid = parts[1]
                    if op == "set":
                        self.rooms[rid] = {**deepcopy(w["data"]), "_updateTime": self._next_stamp()}
                    else:
                        self.rooms.pop(rid, None)
                elif parts[0] == "rooms" and len(parts) == 4:
                    rid, sub, doc_id = parts[1], parts[2], parts[3]
                    if sub == "code_secrets":
                        if op == "set":
                            self.code_secrets.setdefault(rid, set()).add(doc_id)
                        else:
                            self.code_secrets.get(rid, set()).discard(doc_id)
                    elif sub == "pin_secrets":
                        if op == "set":
                            self.pin_secrets.setdefault(rid, set()).add(doc_id)
                        else:
                            self.pin_secrets.get(rid, set()).discard(doc_id)
                    elif sub == "admin_grants":
                        if op == "set":
                            self.admin_grants.setdefault(rid, set()).add(doc_id)
                        else:
                            self.admin_grants.get(rid, set()).discard(doc_id)
                    elif sub == "sessions":
                        if op == "set":
                            self.sessions.setdefault(rid, {})[doc_id] = deepcopy(w["data"])
                        else:
                            self.sessions.get(rid, {}).pop(doc_id, None)
                    elif sub == "logs":
                        if op == "set":
                            self.logs.setdefault(rid, {})[doc_id] = deepcopy(w["data"])
                        else:
                            self.logs.get(rid, {}).pop(doc_id, None)


# ---------------------------------------------------------------------------
# 로컬 상태 / 캐시 / 고수준 방 관리자
# ---------------------------------------------------------------------------

class RoomManager:
    """로컬 sabre-routes.json과 Firebase 부서 방 사이의 동기화·백업·감사로그를 총괄한다."""

    def __init__(
        self,
        routes_path: Path,
        *,
        config_path: Path | None = None,
        backend: RoomBackend | None = None,
        firebase_cfg: dict | None = None,
    ):
        self.routes_path = Path(routes_path)
        self.base_dir = self.routes_path.parent
        self.config_path = Path(config_path) if config_path is not None else (self.base_dir / "sabre-config.json")
        self.state_path = self.base_dir / "sabre-room-state.json"
        self.local_backup_path = self.base_dir / "sabre-routes.local.json"
        self.cache_dir = self.base_dir / "rooms_cache"
        self._firebase_cfg = firebase_cfg
        self._backend = backend
        self._io_lock = threading.RLock()

    def _get_backend(self) -> RoomBackend:
        if self._backend is not None:
            return self._backend
        cfg = dict(self._firebase_cfg or {})
        if not cfg and self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, json.JSONDecodeError):
                cfg = {}
        return FirestoreRestBackend(cfg)

    def _default_state(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "mode": "local",
            "activeRoomId": "",
            "savedRooms": [],
            "auth": {},
        }

    def load_state(self) -> dict[str, Any]:
        with self._io_lock:
            if not self.state_path.exists():
                return self._default_state()
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return self._default_state()
            except (OSError, json.JSONDecodeError):
                return self._default_state()
            st = self._default_state()
            st["mode"] = "room" if raw.get("mode") == "room" and raw.get("activeRoomId") else "local"
            st["activeRoomId"] = str(raw.get("activeRoomId") or "") if st["mode"] == "room" else ""
            rooms = raw.get("savedRooms")
            st["savedRooms"] = [dict(r) for r in rooms if isinstance(r, dict) and r.get("roomId")] if isinstance(rooms, list) else []
            auth = raw.get("auth")
            st["auth"] = dict(auth) if isinstance(auth, dict) else {}
            return st

    def save_state(self, state: dict[str, Any]) -> None:
        with self._io_lock:
            payload = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
            c._atomic_write_bytes(self.state_path, payload)

    def _cache_path(self, room_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", room_id)
        return self.cache_dir / f"{safe}.json"

    def _read_room_cache(self, room_id: str) -> tuple[list[dict], int]:
        p = self._cache_path(room_id)
        if not p.exists():
            return [], 0
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                routes = data.get("routes") if isinstance(data.get("routes"), list) else []
                return routes, int(data.get("rev") or 0)
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        return [], 0

    def _write_room_cache(self, room_id: str, routes: list[dict], rev: int) -> None:
        payload = json.dumps(
            {"schema": "sabre-routes-v1", "roomId": room_id, "rev": int(rev), "routes": routes},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        c._atomic_write_bytes(self._cache_path(room_id), payload)
        c._atomic_write_bytes(
            self.routes_path,
            json.dumps({"schema": "sabre-routes-v1", "routes": routes}, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    def _backup_local_routes_if_entering(self, state: dict[str, Any]) -> None:
        """로컬 단독 모드에서 방 모드로 처음 전환할 때만 단독 sabre-routes.json을 보존한다."""
        if state.get("mode") == "local":
            local_routes = c.load_routes(self.routes_path)
            payload = json.dumps({"schema": "sabre-routes-v1", "routes": local_routes}, ensure_ascii=False, indent=2).encode("utf-8")
            c._atomic_write_bytes(self.local_backup_path, payload)

    def _ensure_auth(self, state: dict[str, Any], backend: RoomBackend, timeout: float = 10.0) -> dict[str, Any]:
        prev = state.get("auth") or {}
        fresh = backend.ensure_auth(prev, timeout=timeout)
        if fresh != prev:
            state["auth"] = fresh
            self.save_state(state)
        return fresh

    def _find_saved(self, state: dict[str, Any], room_id: str) -> dict[str, Any] | None:
        for item in state.get("savedRooms", []):
            if item.get("roomId") == room_id:
                return item
        return None

    def _upsert_saved(self, state: dict[str, Any], entry: dict[str, Any]) -> None:
        rooms = [r for r in state.get("savedRooms", []) if r.get("roomId") != entry["roomId"]]
        rooms.insert(0, entry)
        state["savedRooms"] = rooms

    def is_room_mode(self) -> bool:
        return self.load_state().get("mode") == "room"

    def get_status(self) -> dict[str, Any]:
        st = self.load_state()
        active_id = st.get("activeRoomId") or ""
        active = self._find_saved(st, active_id) if active_id else None
        if st.get("mode") == "room" and active is None:
            st["mode"] = "local"
            st["activeRoomId"] = ""
            self.save_state(st)
        return {
            "mode": st["mode"],
            "activeRoomId": st["activeRoomId"],
            "activeRoom": dict(active) if active else None,
            "savedRooms": [dict(r) for r in st["savedRooms"]],
            "uid": str((st.get("auth") or {}).get("uid") or ""),
            "actorTag": make_actor_tag(str((st.get("auth") or {}).get("uid") or "")),
            "routesPath": str(self.routes_path),
            "statePath": str(self.state_path),
        }

    def create_room(
        self,
        room_name: str,
        member_name: str,
        pin: str,
        *,
        seed_from_local: bool = True,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        clean_room = validate_room_name(room_name)
        clean_member = validate_member_name(member_name)
        clean_pin = validate_pin(pin)

        backend = self._get_backend()
        state = self.load_state()
        auth = self._ensure_auth(state, backend, timeout=timeout)
        self._backup_local_routes_if_entering(state)

        seed_routes = c.load_routes(self.routes_path) if seed_from_local else []

        room_id = f"rm_{secrets.token_hex(8)}"
        epoch = 1
        rev = 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lookup_hash = compute_lookup_hash(clean_room)
        code_verifier = compute_code_verifier(room_id, epoch, clean_room)
        pin_verifier = compute_pin_verifier(room_id, clean_pin)
        actor_tag = make_actor_tag(auth["uid"])

        audit = build_audit_entry(
            room_id=room_id,
            rev=rev,
            actor_name=clean_member,
            actor_uid=auth["uid"],
            action="create_room",
            action_label="방 생성",
            before_routes=[],
            after_routes=seed_routes,
            extra_note=f"'{clean_room}' 공유방 생성 (초기 노선 {len(seed_routes)}개)",
            created_at=now_str,
        )

        writes = [
            {
                "op": "set",
                "path": f"rooms/{room_id}/code_secrets/{code_verifier}",
                "data": {"createdAt": now_str, "epoch": epoch},
            },
            {
                "op": "set",
                "path": f"rooms/{room_id}/pin_secrets/{pin_verifier}",
                "data": {"createdAt": now_str},
            },
            {
                "op": "set",
                "path": f"rooms/{room_id}/sessions/{auth['uid']}",
                "data": {
                    "epoch": epoch,
                    "codeVerifier": code_verifier,
                    "memberName": clean_member,
                    "joinedAt": now_str,
                },
            },
            {
                "op": "set",
                "path": f"join_lookup/{lookup_hash}",
                "data": {
                    "roomId": room_id,
                    "roomName": clean_room,
                    "epoch": epoch,
                    "updatedAt": now_str,
                },
                "mustNotExist": True,
            },
            {
                "op": "set",
                "path": f"rooms/{room_id}",
                "data": {
                    "roomId": room_id,
                    "roomName": clean_room,
                    "epoch": epoch,
                    "rev": rev,
                    "routesJson": json.dumps(seed_routes, ensure_ascii=False),
                    "routeCount": len(seed_routes),
                    "updatedAt": now_str,
                    "updatedBy": f"{clean_member} ({actor_tag})",
                    "lastSummary": audit["summary"],
                    "createdAt": now_str,
                    "createdBy": f"{clean_member} ({actor_tag})",
                },
                "mustNotExist": True,
            },
            {
                "op": "set",
                "path": f"rooms/{room_id}/logs/{audit['logId']}",
                "data": audit,
            },
        ]
        try:
            backend.commit(auth, writes, timeout=timeout)
        except RoomConcurrencyError as exc:
            raise RoomError(f"이미 같은 이름의 방('{clean_room}')이 있습니다. [방 들어가기]를 이용해 주세요.") from exc

        saved_entry = {
            "roomId": room_id,
            "roomName": clean_room,
            "memberName": clean_member,
            "epoch": epoch,
            "rev": rev,
            "routeCount": len(seed_routes),
            "lastSyncedAt": now_str,
        }
        state["mode"] = "room"
        state["activeRoomId"] = room_id
        self._upsert_saved(state, saved_entry)
        self.save_state(state)
        self._write_room_cache(room_id, seed_routes, rev)
        return {
            "ok": True,
            "room": saved_entry,
            "routes": seed_routes,
            "log": audit,
        }

    def join_room(
        self,
        room_name: str,
        member_name: str,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        clean_room = validate_room_name(room_name)
        clean_member = validate_member_name(member_name)

        backend = self._get_backend()
        state = self.load_state()
        auth = self._ensure_auth(state, backend, timeout=timeout)

        lookup_hash = compute_lookup_hash(clean_room)
        lookup = backend.get_join_lookup(auth, lookup_hash, timeout=timeout)
        if not lookup or not lookup.get("roomId"):
            raise RoomNotFoundError(f"'{clean_room}' 방을 찾을 수 없습니다. 방 이름을 확인하거나 [새 방 만들기]를 이용하세요.")

        room_id = str(lookup["roomId"])
        epoch = int(lookup.get("epoch") or 1)
        canonical_name = str(lookup.get("roomName") or clean_room)
        code_verifier = compute_code_verifier(room_id, epoch, canonical_name)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        backend.create_session(
            auth,
            room_id,
            {
                "epoch": epoch,
                "codeVerifier": code_verifier,
                "memberName": clean_member,
                "joinedAt": now_str,
            },
            timeout=timeout,
        )
        room_doc = backend.get_room(auth, room_id, timeout=timeout)
        remote_routes = self._parse_room_routes(room_doc)
        rev = int(room_doc.get("rev") or 1)
        resolved_name = str(room_doc.get("roomName") or canonical_name)
        room_epoch = int(room_doc.get("epoch") or epoch)

        self._backup_local_routes_if_entering(state)
        saved_entry = {
            "roomId": room_id,
            "roomName": resolved_name,
            "memberName": clean_member,
            "epoch": room_epoch,
            "rev": rev,
            "routeCount": len(remote_routes),
            "lastSyncedAt": now_str,
        }
        state["mode"] = "room"
        state["activeRoomId"] = room_id
        self._upsert_saved(state, saved_entry)
        self.save_state(state)
        self._write_room_cache(room_id, remote_routes, rev)
        return {
            "ok": True,
            "room": saved_entry,
            "routes": remote_routes,
        }

    def switch_room(self, target: str, *, timeout: float = 10.0) -> dict[str, Any]:
        key = str(target or "").strip()
        if not key:
            raise RoomError("전환할 방 ID 또는 이름을 입력하세요.")
        state = self.load_state()
        match = None
        for item in state.get("savedRooms", []):
            if item.get("roomId") == key or normalize_room_key(item.get("roomName")) == normalize_room_key(key):
                match = item
                break
        if match is None:
            raise RoomNotFoundError(f"저장된 공유방을 찾을 수 없습니다: {key}")

        return self.join_room(match["roomName"], match["memberName"], timeout=timeout)

    def remove_saved_room(self, room_id: str) -> dict[str, Any]:
        state = self.load_state()
        if state.get("activeRoomId") == room_id and state.get("mode") == "room":
            raise RoomError("현재 연결된 방은 먼저 [방 나가기] 후 목록에서 제거하세요.")
        before = len(state["savedRooms"])
        state["savedRooms"] = [r for r in state["savedRooms"] if r.get("roomId") != room_id]
        self.save_state(state)
        self._cache_path(room_id).unlink(missing_ok=True)
        return {"ok": True, "removed": before - len(state["savedRooms"])}

    def update_member_name(self, new_name: str, *, timeout: float = 10.0) -> dict[str, Any]:
        clean = validate_member_name(new_name)
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            raise RoomError("현재 연결된 공유방이 없습니다.")
        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")
        entry["memberName"] = clean
        self._upsert_saved(state, entry)
        self.save_state(state)

        try:
            backend = self._get_backend()
            auth = self._ensure_auth(state, backend, timeout=timeout)
            code_verifier = compute_code_verifier(room_id, int(entry.get("epoch") or 1), entry["roomName"])
            backend.create_session(
                auth,
                room_id,
                {
                    "epoch": int(entry.get("epoch") or 1),
                    "codeVerifier": code_verifier,
                    "memberName": clean,
                    "joinedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                timeout=timeout,
            )
        except Exception:
            pass
        return {"ok": True, "room": entry}

    def leave_room(self) -> dict[str, Any]:
        state = self.load_state()
        was_room = state.get("mode") == "room"
        state["mode"] = "local"
        state["activeRoomId"] = ""
        self.save_state(state)

        restored_routes: list[dict]
        if self.local_backup_path.exists():
            restored_routes = c.load_routes(self.local_backup_path)
            payload = json.dumps({"schema": "sabre-routes-v1", "routes": restored_routes}, ensure_ascii=False, indent=2).encode("utf-8")
            c._atomic_write_bytes(self.routes_path, payload)
        else:
            restored_routes = c.load_routes(self.routes_path)
        return {"ok": True, "wasRoom": was_room, "routes": restored_routes}

    @staticmethod
    def _parse_room_routes(room_doc: dict) -> list[dict]:
        raw = room_doc.get("routesJson")
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str) and raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        return []

    def _fetch_room_with_auto_session(
        self,
        backend: RoomBackend,
        auth: dict[str, Any],
        entry: dict[str, Any],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        room_id = entry["roomId"]
        try:
            return backend.get_room(auth, room_id, timeout=timeout)
        except RoomAccessRevoked:
            room_name = str(entry.get("roomName") or "")
            if not room_name:
                raise
            lookup = backend.get_join_lookup(auth, compute_lookup_hash(room_name), timeout=timeout)
            if not lookup or str(lookup.get("roomId") or "") != room_id:
                raise RoomAccessRevoked("공유방이 삭제되었거나 접근할 수 없습니다.")
            epoch = int(lookup.get("epoch") or 1)
            cv = compute_code_verifier(room_id, epoch, str(lookup.get("roomName") or room_name))
            backend.create_session(
                auth,
                room_id,
                {
                    "epoch": epoch,
                    "codeVerifier": cv,
                    "memberName": entry.get("memberName") or "사용자",
                    "joinedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                timeout=timeout,
            )
            return backend.get_room(auth, room_id, timeout=timeout)

    def sync_pull(self, *, timeout: float = 8.0) -> dict[str, Any]:
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            return {"ok": True, "mode": "local", "changed": False, "routes": c.load_routes(self.routes_path)}
        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")

        backend = self._get_backend()
        auth = self._ensure_auth(state, backend, timeout=timeout)
        room_doc = self._fetch_room_with_auto_session(backend, auth, entry, timeout=timeout)
        remote_routes = self._parse_room_routes(room_doc)
        remote_rev = int(room_doc.get("rev") or 1)
        prev_rev = int(entry.get("rev") or 0)
        local_routes = c.load_routes(self.routes_path)
        changed = (remote_rev != prev_rev) or (local_routes != remote_routes)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry["roomName"] = str(room_doc.get("roomName") or entry.get("roomName") or room_id)
        entry["epoch"] = int(room_doc.get("epoch") or entry.get("epoch") or 1)
        entry["rev"] = remote_rev
        entry["routeCount"] = len(remote_routes)
        entry["lastSyncedAt"] = now_str
        entry["lastUpdatedBy"] = str(room_doc.get("updatedBy") or "")
        entry["lastSummary"] = str(room_doc.get("lastSummary") or "")
        self._upsert_saved(state, entry)
        self.save_state(state)
        self._write_room_cache(room_id, remote_routes, remote_rev)

        return {
            "ok": True,
            "mode": "room",
            "room": dict(entry),
            "rev": remote_rev,
            "changed": changed,
            "routes": remote_routes,
            "updatedBy": str(room_doc.get("updatedBy") or ""),
            "lastSummary": str(room_doc.get("lastSummary") or ""),
        }

    def push_change(
        self,
        before_routes: list[dict],
        after_routes: list[dict],
        *,
        action: str = "edit",
        action_label: str = "노선 수정",
        pin: str | None = None,
        force_replace: bool = False,
        extra_note: str = "",
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            return {"ok": True, "mode": "local", "routes": after_routes}

        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")

        backend = self._get_backend()
        auth = self._ensure_auth(state, backend, timeout=timeout)

        need_admin = action in ADMIN_REQUIRED_ACTIONS
        if need_admin:
            pin_verifier = compute_pin_verifier(room_id, str(pin or ""))
            backend.grant_admin(auth, room_id, pin_verifier, timeout=timeout)

        base_routes, base_rev = self._read_room_cache(room_id)
        if not base_rev:
            base_routes = deepcopy(before_routes)
            base_rev = int(entry.get("rev") or 0)

        last_err: Exception | None = None
        for _attempt in range(3):
            room_doc = self._fetch_room_with_auto_session(backend, auth, entry, timeout=timeout)
            remote_routes = self._parse_room_routes(room_doc)
            remote_rev = int(room_doc.get("rev") or 1)
            remote_epoch = int(room_doc.get("epoch") or 1)
            update_time = str(room_doc.get("_updateTime") or "")

            if force_replace or remote_rev == base_rev:
                target_routes = [_canon_route(r) for r in after_routes]
                merged_flag = False
            else:
                try:
                    target_routes = three_way_merge_routes(base_routes, after_routes, remote_routes)
                    merged_flag = True
                except RoomMergeConflict as conflict_exc:
                    conflict_exc.remote_rev = remote_rev
                    raise

            new_rev = remote_rev + 1
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            member_name = str(entry.get("memberName") or "사용자")
            actor_tag = make_actor_tag(auth["uid"])
            audit = build_audit_entry(
                room_id=room_id,
                rev=new_rev,
                actor_name=member_name,
                actor_uid=auth["uid"],
                action=action,
                action_label=action_label,
                before_routes=remote_routes,
                after_routes=target_routes,
                extra_note=extra_note,
                created_at=now_str,
            )

            room_payload = {
                "roomId": room_id,
                "roomName": str(room_doc.get("roomName") or entry.get("roomName") or room_id),
                "epoch": remote_epoch,
                "rev": new_rev,
                "routesJson": json.dumps(target_routes, ensure_ascii=False),
                "routeCount": len(target_routes),
                "updatedAt": now_str,
                "updatedBy": f"{member_name} ({actor_tag})",
                "lastSummary": audit["summary"],
                "createdAt": str(room_doc.get("createdAt") or now_str),
                "createdBy": str(room_doc.get("createdBy") or ""),
            }
            writes: list[dict[str, Any]] = [
                {
                    "op": "set",
                    "path": f"rooms/{room_id}",
                    "data": room_payload,
                    "updateTime": update_time,
                },
                {
                    "op": "set",
                    "path": f"rooms/{room_id}/logs/{audit['logId']}",
                    "data": audit,
                },
            ]
            if need_admin:
                writes.append({"op": "delete", "path": f"rooms/{room_id}/admin_grants/{auth['uid']}"})

            try:
                backend.commit(auth, writes, timeout=timeout)
            except RoomConcurrencyError as exc:
                last_err = exc
                continue

            entry["roomName"] = room_payload["roomName"]
            entry["epoch"] = remote_epoch
            entry["rev"] = new_rev
            entry["routeCount"] = len(target_routes)
            entry["lastSyncedAt"] = now_str
            entry["lastUpdatedBy"] = room_payload["updatedBy"]
            entry["lastSummary"] = audit["summary"]
            self._upsert_saved(state, entry)
            self.save_state(state)
            self._write_room_cache(room_id, target_routes, new_rev)
            return {
                "ok": True,
                "mode": "room",
                "room": dict(entry),
                "rev": new_rev,
                "merged": merged_flag,
                "routes": target_routes,
                "log": audit,
            }

        raise RoomConcurrencyError(f"동시 저장 충돌이 반복되어 반영하지 못했습니다: {last_err}")

    def list_logs(
        self,
        *,
        limit: int = 100,
        query: str = "",
        actor: str = "",
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            raise RoomError("현재 연결된 공유방이 없습니다.")
        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")

        backend = self._get_backend()
        auth = self._ensure_auth(state, backend, timeout=timeout)
        try:
            items = backend.list_logs(auth, room_id, limit=limit, timeout=timeout)
        except RoomAccessRevoked:
            self._fetch_room_with_auto_session(backend, auth, entry, timeout=timeout)
            items = backend.list_logs(auth, room_id, limit=limit, timeout=timeout)

        q_tokens = str(query or "").strip().lower().split()
        actor_f = str(actor or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        for it in items:
            if actor_f and actor_f not in str(it.get("actorName") or "").lower():
                continue
            if q_tokens:
                hay = " ".join(
                    str(it.get(k) or "")
                    for k in ("actorName", "actorTag", "actionLabel", "summary", "detailText", "displayTime")
                ).lower()
                if not all(tok in hay for tok in q_tokens):
                    continue
            filtered.append(it)
        return filtered

    def restore_log(self, log_id: str, pin: str, *, timeout: float = 10.0) -> dict[str, Any]:
        logs = self.list_logs(limit=250, timeout=timeout)
        target = next((it for it in logs if str(it.get("logId") or "") == str(log_id).strip()), None)
        if target is None:
            raise RoomNotFoundError(f"변경 이력({log_id})을 찾을 수 없습니다.")
        raw_snap = target.get("snapshotJson")
        if not raw_snap:
            raise RoomError("이 이력에는 복원 가능한 노선 스냅샷이 포함되어 있지 않습니다.")
        restored = json.loads(raw_snap) if isinstance(raw_snap, str) else raw_snap
        if not isinstance(restored, list):
            raise RoomError("스냅샷 형식이 올바르지 않습니다.")
        cur_routes = c.load_routes(self.routes_path)
        return self.push_change(
            cur_routes,
            restored,
            action="history_restore",
            action_label="이력 시점 복원",
            pin=pin,
            force_replace=True,
            extra_note=f"v{target.get('rev')} ({target.get('displayTime')} · {target.get('actorName')}) 시점으로 복원",
            timeout=timeout,
        )

    def change_pin(self, old_pin: str, new_pin: str, *, timeout: float = 10.0) -> dict[str, Any]:
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            raise RoomError("현재 연결된 공유방이 없습니다.")
        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")

        old_ver = compute_pin_verifier(room_id, old_pin)
        new_ver = compute_pin_verifier(room_id, new_pin)
        if old_ver == new_ver:
            raise RoomPinError("새 방장 PIN이 기존 PIN과 동일합니다.")

        backend = self._get_backend()
        auth = self._ensure_auth(state, backend, timeout=timeout)
        backend.grant_admin(auth, room_id, old_ver, timeout=timeout)

        room_doc = self._fetch_room_with_auto_session(backend, auth, entry, timeout=timeout)
        routes = self._parse_room_routes(room_doc)
        new_rev = int(room_doc.get("rev") or 1) + 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        member_name = str(entry.get("memberName") or "사용자")
        actor_tag = make_actor_tag(auth["uid"])
        audit = build_audit_entry(
            room_id=room_id,
            rev=new_rev,
            actor_name=member_name,
            actor_uid=auth["uid"],
            action="change_pin",
            action_label="방장 PIN 변경",
            before_routes=routes,
            after_routes=routes,
            extra_note="방장 PIN 번호 변경 완료",
            created_at=now_str,
        )
        room_payload = {
            "roomId": room_id,
            "roomName": str(room_doc.get("roomName") or entry.get("roomName") or room_id),
            "epoch": int(room_doc.get("epoch") or 1),
            "rev": new_rev,
            "routesJson": json.dumps(routes, ensure_ascii=False),
            "routeCount": len(routes),
            "updatedAt": now_str,
            "updatedBy": f"{member_name} ({actor_tag})",
            "lastSummary": audit["summary"],
            "createdAt": str(room_doc.get("createdAt") or now_str),
            "createdBy": str(room_doc.get("createdBy") or ""),
        }
        writes = [
            {"op": "set", "path": f"rooms/{room_id}/pin_secrets/{new_ver}", "data": {"createdAt": now_str}},
            {"op": "delete", "path": f"rooms/{room_id}/pin_secrets/{old_ver}"},
            {"op": "set", "path": f"rooms/{room_id}", "data": room_payload, "updateTime": str(room_doc.get("_updateTime") or "")},
            {"op": "set", "path": f"rooms/{room_id}/logs/{audit['logId']}", "data": audit},
            {"op": "delete", "path": f"rooms/{room_id}/admin_grants/{auth['uid']}"},
        ]
        backend.commit(auth, writes, timeout=timeout)
        entry["rev"] = new_rev
        entry["lastSyncedAt"] = now_str
        self._upsert_saved(state, entry)
        self.save_state(state)
        return {"ok": True, "rev": new_rev, "log": audit}

    def delete_room(self, pin: str, *, timeout: float = 15.0) -> dict[str, Any]:
        state = self.load_state()
        if state.get("mode") != "room" or not state.get("activeRoomId"):
            raise RoomError("현재 연결된 공유방이 없습니다.")
        room_id = state["activeRoomId"]
        entry = self._find_saved(state, room_id)
        if entry is None:
            raise RoomNotFoundError("활성 공유방 정보를 찾을 수 없습니다.")

        backend = self._get_backend()
        auth = self._ensure_auth(state, backend, timeout=timeout)
        pin_ver = compute_pin_verifier(room_id, pin)
        backend.grant_admin(auth, room_id, pin_ver, timeout=timeout)

        room_doc = self._fetch_room_with_auto_session(backend, auth, entry, timeout=timeout)
        epoch = int(room_doc.get("epoch") or entry.get("epoch") or 1)
        logs = backend.list_logs(auth, room_id, limit=500, timeout=timeout)

        log_deletes = [{"op": "delete", "path": f"rooms/{room_id}/logs/{it['logId']}"} for it in logs if it.get("logId")]
        for i in range(0, len(log_deletes), 300):
            chunk = log_deletes[i:i + 300]
            if chunk:
                backend.commit(auth, chunk, timeout=timeout)

        final_writes: list[dict[str, Any]] = []
        room_name = str(room_doc.get("roomName") or entry.get("roomName") or "")
        if room_name:
            final_writes.append({"op": "delete", "path": f"join_lookup/{compute_lookup_hash(room_name)}"})
            final_writes.append({"op": "delete", "path": f"rooms/{room_id}/code_secrets/{compute_code_verifier(room_id, epoch, room_name)}"})
        final_writes.append({"op": "delete", "path": f"rooms/{room_id}/pin_secrets/{pin_ver}"})
        final_writes.append({"op": "delete", "path": f"rooms/{room_id}/sessions/{auth['uid']}"})
        final_writes.append({"op": "delete", "path": f"rooms/{room_id}"})
        final_writes.append({"op": "delete", "path": f"rooms/{room_id}/admin_grants/{auth['uid']}"})
        backend.commit(auth, final_writes, timeout=timeout)

        state["savedRooms"] = [r for r in state["savedRooms"] if r.get("roomId") != room_id]
        state["mode"] = "local"
        state["activeRoomId"] = ""
        self.save_state(state)
        self._cache_path(room_id).unlink(missing_ok=True)
        restored = self.leave_room()["routes"]
        return {"ok": True, "deletedRoomId": room_id, "routes": restored}
