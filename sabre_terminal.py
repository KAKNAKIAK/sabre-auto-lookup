"""Sabre Red Web 탭을 Chrome 디버그 포트로 제어하고 날짜별 운임을 조회한다."""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import websocket

import sabre_core as c

PORT = 9223  # 항공자동조회(TOPAS)의 9222와 분리
LOGIN_URL = ("https://accounts.havail.sabre.com/login/agent?goto=https%3A%2F%2Fsrw.sabre.com%2Flogin%2F"
             "login.html%3Fts%3Dd14ac49-srse&force=true&useKopis=true")
PUSH_RESEND_INTERVAL = 300.0  # Okta 푸시 실패/만료 시 5분 간격 재전송
MAX_PUSH_RESENDS = 5
SESSION_EXPIRY_RE = re.compile(r"SESSION\s+EXPIRED|TIMED\s+OUT|SIGN\s+IN\s+AGAIN|NOT\s+SIGNED\s+IN|RE-?AUTH|INVALID_CREDENTIALS|세션.*만료", re.I)
FARE_PRESENT_RE = re.compile(r"(?:\b\d+-|(?:^|\n)\s*(?:FARE|TOTAL))\s*KRW\s*[\d,]+", re.I)
LONG_SELL_FAIL_RE = re.compile(r"\b(?:UC|UN|LL|HL|NO|CN)\d*\b|UNABLE|RESTRICTED|DOES NOT OPERATE|CHECK|FORMAT|NO\s+ITIN", re.I)
WC_FAIL_RE = re.compile(r"\b(?:UC|UN|LL|HL|NO)\d*\b|UNABLE|NOT\s+ALLOWED|RESTRICTED|INVALID|FORMAT|CHECK\s+LINE", re.I)
AVAIL_EMPTY_RE = re.compile(r"NO\s+(?:FLIGHT|SCHED|SERVICE|AVAIL)", re.I)
CHROME_PATHS = (Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"))

# 명령 직전 [role="main"] 텍스트를 기억해 두고, 그 뒤에 새로 붙은 응답만 읽는다(스크롤백 삭제도 대응).
MARK_JS = "(()=>{const m=document.querySelector('[role=\"main\"],main');window.__sfPrev=m?m.innerText:'';return !!m})()"
NEW_TEXT_JS = """(()=>{const m=document.querySelector('[role="main"],main');if(!m)return '';const cur=m.innerText||'';
const prev=window.__sfPrev||'';if(!prev)return cur;if(cur.startsWith(prev))return cur.slice(prev.length);
const tail=prev.slice(-120);const idx=tail?cur.lastIndexOf(tail):-1;return idx>=0?cur.slice(idx+tail.length):cur})()"""
FOCUS_JS = ("(()=>{const i=document.querySelector('input[name=\"cmdln\"]');if(!i)return false;i.focus();"
            "i.value='';i.dispatchEvent(new Event('input',{bubbles:true}));return true})()")
PUSH_JS = ("(()=>{const b=[...document.querySelectorAll('button,a,input[type=submit],input[type=button]')]"
           ".find(e=>/Send Push/i.test((e.innerText||e.value||'').trim()));if(b){b.click();return true}return false})()")
ARM_API_JS = """(()=>{
if(window.__sfApiArmed)return !!window.__sfTpl;
window.__sfApiArmed=true;window.__sfTpl=null;
const oOpen=XMLHttpRequest.prototype.open,oSend=XMLHttpRequest.prototype.send,oSetH=XMLHttpRequest.prototype.setRequestHeader;
XMLHttpRequest.prototype.open=function(m,u){try{this.__m=m;this.__u=String(u);this.__h={}}catch{}return oOpen.apply(this,arguments)};
XMLHttpRequest.prototype.setRequestHeader=function(k,v){try{if(this.__h)this.__h[k]=v}catch{}return oSetH.apply(this,arguments)};
XMLHttpRequest.prototype.send=function(b){
  try{
    if(this.__u&&this.__u.includes('ExecuteCommandFlow')&&typeof b==='string'&&b.includes('d.SessionContext')&&
       (b.includes('NGV://POS/SEND')||this.__u.includes('_cmd=I')||!window.__sfTpl)){
      window.__sfTpl={url:this.__u,headers:Object.assign({},this.__h),body:b};
    }
  }catch{}
  return oSend.apply(this,arguments);
};
return false})()"""
S02_MODAL_JS = """(()=>{
const d=document.querySelector('.s02-modal')||[...document.querySelectorAll('[role=dialog],[role=alertdialog],.spark-modal')]
.find(el=>/S02\\s+Error|line\\s+address/i.test(el.innerText||''));
if(!d)return '';
const btn=[...d.querySelectorAll('button')].find(b=>!b.disabled&&/^(Next|Finish|Continue|Confirm|OK)$/i.test((b.innerText||'').trim()));
if(btn){btn.click();return (btn.innerText||'').trim()}
return 'WAIT'})()"""
POPUP_JS = """(()=>{let n=0;document.querySelectorAll('[role=dialog],[role=alertdialog],.spark-modal')
.forEach(d=>{if(d.classList.contains('s02-modal')||/S02\s+Error|line\s+address|session\s+expired|timed\s+out|sign\s+in|re-?auth|세션.*만료/i.test(d.innerText||''))return;
d.querySelectorAll('button').forEach(b=>{const l=((b.getAttribute('aria-label')||'')+' '+(b.innerText||'')).trim();
if(/^(x|×|close|닫기)$/i.test(l)||/close|닫기/i.test(b.getAttribute('aria-label')||'')||(/팝업이\s*차단/i.test(d.innerText||'')&&/^확인$/.test((b.innerText||'').trim()))){b.click();n++}})});return n})()"""
SESSION_EXPIRED_JS = """(()=>/session\s+expired|timed\s+out|sign\s+in\s+again|re-?auth|세션.*만료/i.test(
(document.querySelector('[role=main],main')?.innerText||'')+' '+
[...document.querySelectorAll('[role=dialog],[role=alertdialog],.spark-modal')].map(d=>d.innerText||'').join(' ')))()"""
# shortcut: 팝업은 X/Close/닫기 버튼만 인식, 다른 형태의 팝업이 나오면 선택자 추가


def _strip_cmd_echo(txt: str, cmd: str) -> str:
    """Sabre UI 출력에서 명령 에코 줄(¥/‡/§/«/» 변형 포함)을 제거하고 실제 응답 본문만 반환한다."""
    raw = (txt or "").replace("«", "").replace("»", "")
    if not raw.strip():
        return ""
    norm_cmd = re.sub(r"[¥‡§\s]+", "", (cmd or "").upper())
    lines = raw.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and norm_cmd:
        first_norm = re.sub(r"[¥‡§\s]+", "", lines[0].upper())
        if first_norm == norm_cmd:
            lines.pop(0)
        elif first_norm.startswith(norm_cmd) and len(first_norm) - len(norm_cmd) <= 2:
            lines.pop(0)
    return "\n".join(lines).strip()


def _diag_snippet(txt: str, limit: int = 120) -> str:
    """진단 로그용 안전한 한 줄 요약(제어문자 제거, 길이 제한)."""
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", txt or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:limit] if clean else "(빈 응답)"


class SessionExpired(RuntimeError):
    pass


def targets() -> list[dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=2) as r:
        return json.loads(r.read().decode())


def find_target(host: str) -> dict | None:
    return next(
        (t for t in targets() if t.get("type") == "page" and urllib.parse.urlparse(t.get("url", "")).hostname == host),
        None,
    )


class Page:
    def __init__(self, target: dict):
        self.ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=20, suppress_origin=True)
        self.seq = 0
        self.send("Emulation.setFocusEmulationEnabled", {"enabled": True})  # 창을 앞으로 띄우지 않고 입력

    def send(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.seq:
                return msg

    def eval(self, expr: str):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        return r.get("result", {}).get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


class Terminal(Page):
    @classmethod
    def connect(cls, prefer_api: bool = True) -> "Terminal":
        try:
            target = find_target("srw.sabre.com")
        except OSError:
            target = None
        if not target:
            raise SessionExpired("Sabre 작업창이 없거나 로그아웃 상태입니다.")
        term = cls(target)
        term.mode = "CDP"
        term.long_sell = True
        term._ls_fallbacks = 0
        term._ls_sold_streak = 0
        term._ls_skip_left = 0
        term._has_itin = False
        term._price_cmd = "WPNCB"
        # S02 Error(line address) 모달은 X로 닫으면 호스트 세션이 비활성화되므로 Next -> Finish로 해제한다.
        for _ in range(6):
            if not term.eval(S02_MODAL_JS):
                break
            time.sleep(2.0)
        if term.eval(SESSION_EXPIRED_JS):
            term.close()
            raise SessionExpired("Sabre 세션 만료 모달이 표시되어 재로그인이 필요합니다.")
        term.eval(POPUP_JS)
        if not term.eval(FOCUS_JS):
            term.close()
            raise SessionExpired("Sabre 명령 입력창이 없어 재로그인이 필요합니다.")
        has_tpl = bool(term.eval(ARM_API_JS)) if prefer_api else False
        # 이미 API 템플릿이 캡처된 최소화 창에서는 UI 포커스 없이 api_cmd("I")로 즉시 생존을 확인한다.
        out = ""
        if prefer_api and has_tpl:
            try:
                out = term.api_cmd("I")
                if "IGD" in out.upper():
                    term.mode = "API"
                    return term
            except SessionExpired:
                term.close()
                raise
            except Exception:
                term.eval("window.__sfTpl=null")
                has_tpl = False
        # 기존 탭 재사용 시 실제 터미널 생존(I -> IGD)과 API 템플릿 캡처를 동시에 검증한다.
        try:
            out = term.ui_cmd("I", timeout=15.0)
        except (SessionExpired, TimeoutError, RuntimeError) as exc:
            term.close()
            raise SessionExpired(f"Sabre 세션 응답 없음({exc})") from exc
        if "IGD" not in out.upper():
            term.close()
            raise SessionExpired("Sabre 세션이 만료되어 I -> IGD 응답이 없습니다.")
        if prefer_api and (has_tpl or bool(term.eval("!!window.__sfTpl"))):
            term.mode = "API"
        return term

    def minimize(self) -> None:
        try:
            win_id = self.send("Browser.getWindowForTarget").get("result", {}).get("windowId")
            if win_id is not None:
                self.send("Browser.setWindowBounds", {"windowId": win_id, "bounds": {"windowState": "minimized"}})
        except Exception:
            pass

    def restore(self) -> None:
        try:
            win_id = self.send("Browser.getWindowForTarget").get("result", {}).get("windowId")
            if win_id is not None:
                self.send("Browser.setWindowBounds", {"windowId": win_id, "bounds": {"windowState": "normal"}})
        except Exception:
            pass
        try:
            self.send("Page.bringToFront")
        except Exception:
            pass

    def api_cmd(self, text: str) -> str:
        """페이지 내부 메모리 토큰을 재사용해 NGV://POS/SEND로 직접 호스트 명령을 실행한다."""
        js = f"""(async () => {{
          const tpl = window.__sfTpl;
          if (!tpl) return {{ok:false, reason:'no_tpl'}};
          const orig = (JSON.parse(tpl.body)['d.CommandFlow']) || {{}};
          const id = '_0_' + String(Math.floor(Math.random()*1e16));
          const url = tpl.url.replace(/_cmd=[^&]+/, '_cmd=NGPOSED');
          const body = {{
            'd.CommandFlow': {{
              'd.Command': 'NGV://POS/SEND',
              'd.Data': [],
              'd.ConversationId': id,
              'd.MsgId': id,
              'd.ConvId': '_0_' + String(Math.floor(Math.random()*1e16)),
              'd.Preference': [
                {{'@secureInd':'true','d.Name':'structureOnly','d.Value':'true'}},
                {{'@secureInd':'true','d.Name':'skipPromoSpotsProcessing','d.Value':'true'}},
                {{'@secureInd':'true','d.Name':'remoteCommandBarInput','d.Value':'true'}},
                {{'@secureInd':'true','d.Name':'cf-pretty-line','d.Value':{json.dumps(text)}}},
                {{'@secureInd':'true','d.Name':'executionSource','d.Value':'UNKNOWN'}}
              ],
              'o.ExtensionPoint_Summary': {{'pos.CommandMessageRq': {{'rq': {json.dumps(text)}}}}},
              'd.RequestContext': {{'d.Module': 'sabre-ngv-commsg'}},
              'd.FlowResults': {{'d.Error': [], 'o.ExtensionPoint_Summary': {{}}}},
              'd.SessionContext': orig['d.SessionContext'] || {{'d.CurrentArea': 'a'}}
            }}
          }};
          const ac = new AbortController();
          const timer = setTimeout(() => ac.abort(), 25000);
          let r;
          try {{
            r = await fetch(url, {{
              method: 'POST', headers: tpl.headers, body: JSON.stringify(body), credentials: 'include', signal: ac.signal
            }});
          }} catch (e) {{
            return {{ok:false, reason: e && e.name === 'AbortError' ? 'timeout' : 'network'}};
          }} finally {{
            clearTimeout(timer);
          }}
          if (!r.ok) {{
            let body = '';
            try {{ body = (await r.text()).slice(0, 300); }} catch {{}}
            return {{ok:false, status:r.status, reason:'http', body}};
          }}
          const j = await r.json();
          const rcf = j['d.CommandFlow'] || {{}};
          const atk = rcf['d.SessionContext'] && rcf['d.SessionContext']['d.atk'];
          if (atk) {{
            const parsed = JSON.parse(tpl.body);
            if (parsed['d.CommandFlow'] && parsed['d.CommandFlow']['d.SessionContext']) {{
              parsed['d.CommandFlow']['d.SessionContext']['d.atk'] = atk;
              tpl.body = JSON.stringify(parsed);
            }}
          }}
          const data = rcf['d.Data'] || [];
          const texts = data.filter(x => x['d.Screen'] && x['d.Screen']['d.Text']).map(x => x['d.Screen']['d.Text']);
          const errs = (rcf['d.FlowResults'] && rcf['d.FlowResults']['d.Error']) || [];
          return {{ok:true, text:texts.join('\\n'), err:errs.length ? JSON.stringify(errs).slice(0,200) : ''}};
        }})()"""
        res = self.eval(js)
        if not isinstance(res, dict) or not res.get("ok"):
            status = res.get("status") if isinstance(res, dict) else None
            body = (res.get("body") or "") if isinstance(res, dict) else ""
            if status == 401 and SESSION_EXPIRY_RE.search(body):
                raise SessionExpired(f"Sabre API 401 인증 만료({body[:120]})")
            raise RuntimeError(f"api_failed:{status or (res.get('reason') if isinstance(res, dict) else 'none')}")
        out = res.get("text") or ""
        err = res.get("err") or ""
        if SESSION_EXPIRY_RE.search(out) or SESSION_EXPIRY_RE.search(err):
            raise SessionExpired("Sabre 세션이 만료되었습니다. 다시 로그인하세요.")
        if not out.strip() and err:
            raise RuntimeError(f"api_err:{err}")
        return out

    def ui_cmd(self, text: str, timeout: float = 30.0, settle: float = 0.25, ready_check=None) -> str:
        """명령을 보내고 에코를 제외한 실제 새 응답이 다 그려질 때까지 기다린다."""
        if self.eval(SESSION_EXPIRED_JS):
            raise SessionExpired("Sabre 세션 만료 모달이 표시되었습니다.")
        self.eval(MARK_JS)
        if not self.eval(FOCUS_JS):
            raise SessionExpired("명령 입력창이 사라졌습니다(세션 만료 또는 페이지 이동).")
        self.send("Input.insertText", {"text": text})
        for kind in ("keyDown", "keyUp"):
            self.send("Input.dispatchKeyEvent", {"type": kind, "key": "Enter", "code": "Enter",
                                                 "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                                                 **({"text": "\r"} if kind == "keyDown" else {})})
        deadline, prev, stable = time.monotonic() + timeout, None, 0
        while time.monotonic() < deadline:
            time.sleep(settle)
            if self.eval(SESSION_EXPIRED_JS):
                raise SessionExpired("Sabre 세션 만료 모달이 표시되었습니다.")
            txt = self.eval(NEW_TEXT_JS) or ""
            if SESSION_EXPIRY_RE.search(txt):
                raise SessionExpired("Sabre 세션이 만료되었습니다. 다시 로그인하세요.")
            body = _strip_cmd_echo(txt, text)
            if not body:
                prev = txt
                stable = 0
                continue
            if txt == prev:
                stable += 1
                if ready_check is None or ready_check(body):
                    return txt
                # ready_check가 아직 미충족이어도 충분히 오래 동일 텍스트가 유지되면(오류/예외 응답) 반환한다.
                if stable >= 4:
                    return txt
            else:
                prev = txt
                stable = 0
        raise TimeoutError(f"응답 없음: {text}")

    def cmd(self, text: str, timeout: float = 30.0, settle: float = 0.25, ready_check=None) -> str:
        if self.mode == "API":
            try:
                return self.api_cmd(text)
            except SessionExpired:
                raise
            except Exception:
                # 토큰 갱신 또는 구조 변경 시 UI로 1회 재캡처 후, 여전히 안 되면 CDP UI 모드로 폴백
                self.eval("window.__sfTpl=null")
                out = self.ui_cmd(text, timeout=timeout, settle=settle, ready_check=ready_check)
                if not self.eval("!!window.__sfTpl"):
                    self.mode = "CDP"
                return out
        return self.ui_cmd(text, timeout=timeout, settle=settle, ready_check=ready_check)


def _avail_ready(body: str) -> bool:
    """가용조회 UI 응답 본문이 실제로 로드되었는지 판정한다."""
    if c.parse_availability(body):
        return True
    up = body.upper()
    return bool(AVAIL_EMPTY_RE.search(up) or re.search(r"NO\s+MORE|END\s+OF|INVALID|CHECK|ERROR|RESTRICTED", up))


def find_flight(term: Terminal, command: str, airline: str, number: int, day: str, settle: float) -> dict | None:
    term._avail_valid = False
    term._last_avail_text = ""
    if getattr(term, "mode", "API") == "CDP":
        try:
            text = term.cmd(command, settle=settle, ready_check=_avail_ready)
        except TypeError:
            text = term.cmd(command, settle=settle)
    else:
        text = term.cmd(command, settle=settle)
    term._last_avail_text = text
    if day not in text:
        return None
    seen_lines: set[int] = set()
    had_rows = False
    for page_idx in range(4):
        rows = c.parse_availability(text)
        if rows:
            had_rows = True
        row = c.find_row(rows, airline, number)
        if row:
            term._avail_valid = True
            return row
        page_lines = {r["line"] for r in rows}
        if not page_lines or (page_idx > 0 and page_lines.issubset(seen_lines)):
            term._avail_valid = had_rows or bool(AVAIL_EMPTY_RE.search(text))
            return None
        seen_lines.update(page_lines)
        if page_idx == 3:
            term._avail_valid = had_rows
            return None
        if getattr(term, "mode", "API") == "CDP":
            try:
                text = term.cmd("1*", settle=settle, ready_check=_avail_ready)
            except TypeError:
                text = term.cmd("1*", settle=settle)
        else:
            text = term.cmd("1*", settle=settle)  # 지정편이 첫 화면에 없으면 다음 페이지
        term._last_avail_text = text
        if "NO MORE" in text.upper() or "END OF" in text.upper():
            term._avail_valid = had_rows
            return None
    term._avail_valid = had_rows
    return None


def _check_baggage(term: Terminal, text: str, settle: float) -> list[bool] | None:
    bag = c.parse_baggage_status(text)
    if bag is not None:
        return bag
    return c.parse_baggage_status(term.cmd("WP*BAG", settle=settle))


def _can_jump_to_ok(order: list[str], cur_cls: str, ok_cls: str, nil_set: set[str]) -> bool:
    if not ok_cls or cur_cls not in order or ok_cls not in order:
        return False
    i_ok, i_cur = order.index(ok_cls), order.index(cur_cls)
    return i_ok < i_cur and all(k in nil_set for k in order[i_ok + 1 : i_cur])


def _upgrade_for_baggage(
    term: Terminal,
    route: dict,
    dep: date,
    ret: date,
    wp_text: str,
    fare: int,
    settle: float,
    avail_rows: list[dict | None] | None = None,
    prechecked_bag: list[bool] | None = None,
) -> int | str:
    """WPNCB 결과 중 위탁수하물 미포함(NIL) 구간만 상위 이코노미 클래스로 올려 첫 수하물 포함 운임을 찾는다."""
    bag = prechecked_bag if prechecked_bag is not None else _check_baggage(term, wp_text, settle)
    if bag is None or all(bag):
        return fare
    airline, org, dst = route["airline"], route["origin"], route["destination"]
    inbound = c.return_origin(route)
    out_no, ret_no = c.flight_no(route["depFlight"], airline), c.flight_no(route["retFlight"], airline)
    pax, fare_only = c.route_pax(route), c.route_fare_only(route)
    d1, d2 = c.ddmmm(dep), c.ddmmm(ret)
    c1, c2 = c.parse_booked_classes(wp_text, airline)
    if not c1 or not c2:
        c1, c2 = c.parse_booked_classes(term.cmd("*I", settle=settle), airline)
    if not c1 or not c2:
        return fare
    cur = [c1, c2]
    bag_cache = getattr(term, "_bag_cache", None)
    if bag_cache is None:
        bag_cache = {}
        term._bag_cache = bag_cache
    price_kwargs = {"return_origin": inbound} if inbound != dst else {}
    cache = bag_cache.setdefault((airline, org, dst, inbound), {"nil": set(), "ok": "", "order": []})
    for i in (0, 1):
        if not bag[i]:
            cache["nil"].add(cur[i])

    rows: list[dict | None] = list(avail_rows) if avail_rows else [None, None]
    cands: list[list[str] | None] = [None, None]

    def get_cands(idx: int) -> list[str]:
        if cands[idx] is not None:
            return cands[idx]
        if rows[idx] is None:
            d_leg, frm, to, no = (dep, org, dst, out_no) if idx == 0 else (ret, inbound, org, ret_no)
            rows[idx] = find_flight(term, f"1{c.ddmmm(d_leg)}{frm}{to}¥{airline}", airline, no, c.ddmmm(d_leg), settle)
        if rows[idx] is None:
            cands[idx] = []
            return cands[idx]
        cls_map = rows[idx]["classes"]
        keys = list(cls_map.keys())
        econ = keys[keys.index("Y"):] if "Y" in cls_map else [k for k in keys if k not in c.PREMIUM]
        if econ and len(econ) >= len(cache["order"]):
            cache["order"] = econ
        cands[idx] = [k for k in c.higher_economy_classes(cls_map, cur[idx], pax=pax) if k not in cache["nil"]]
        return cands[idx]

    def try_wc(idx: int, target_cls: str) -> bool:
        out = term.cmd(f"WC{idx + 1}{target_cls}", settle=settle)
        if not out.strip() or WC_FAIL_RE.search(out):
            return False
        cur[idx] = target_cls
        return True

    def price_current() -> tuple[int | str, str]:
        txt = term.cmd("WP", settle=settle)
        val = c.parse_wpncb(txt, airline, org, dst, out_no, ret_no, d1, d2, pax=pax, fare_only=fare_only, **price_kwargs)
        return val, txt

    # 이전 날짜에서 확인한 첫 수하물 포함 클래스 사이에 미검증 클래스가 없으면 가용조회 없이 바로 점프한다.
    nil_legs = [i for i in (0, 1) if not bag[i]]
    if cache["ok"] and all(
        rows[i] is None and _can_jump_to_ok(cache["order"], cur[i], cache["ok"], cache["nil"])
        for i in nil_legs
    ):
        if [i for i in nil_legs if try_wc(i, cache["ok"])]:
            val, wp_txt = price_current()
            if isinstance(val, int):
                b2 = _check_baggage(term, wp_txt, settle)
                if b2 is None or all(b2):
                    term._last_wpncb = wp_txt
                    term._last_reason = ""
                    return val
                bag = b2
                for i in (0, 1):
                    if not bag[i]:
                        cache["nil"].add(cur[i])

    # shortcut: 가용 화면의 이코노미 클래스 순서가 운임 오름차순과 일치한다고 가정하고 단계별 상향 탐색한다.
    for _ in range(24):
        nil_legs = [i for i in (0, 1) if not bag[i]]
        if not nil_legs:
            break
        for idx in nil_legs:
            leg_cands = get_cands(idx)
            moved = False
            while leg_cands:
                nxt = leg_cands.pop(0)
                if nxt in cache["nil"] or nxt == cur[idx]:
                    continue
                if try_wc(idx, nxt):
                    moved = True
                    break
            if not moved:
                term._last_reason = "위탁수하물 포함 좌석 마감"
                return c.SOLD
        val, wp_txt = price_current()
        if not isinstance(val, int) and len(nil_legs) == 1:
            other = 1 - nil_legs[0]
            other_cands = get_cands(other)
            while other_cands and not isinstance(val, int):
                nxt_other = other_cands.pop(0)
                if nxt_other != cur[other] and try_wc(other, nxt_other):
                    val, wp_txt = price_current()
        if not isinstance(val, int):
            if val == c.SOLD:
                continue
            term._last_reason = "위탁수하물 포함 운임 계산 실패"
            return c.ERR
        b2 = _check_baggage(term, wp_txt, settle)
        if b2 is None:
            term._last_wpncb = wp_txt
            term._last_reason = ""
            return val
        bag = b2
        for i in (0, 1):
            if not bag[i]:
                cache["nil"].add(cur[i])
        if all(bag):
            for i in nil_legs:
                cand_ok = cur[i]
                if not cache["ok"] or (
                    cand_ok in cache["order"]
                    and cache["ok"] in cache["order"]
                    and cache["order"].index(cand_ok) > cache["order"].index(cache["ok"])
                ):
                    cache["ok"] = cand_ok
            term._last_wpncb = wp_txt
            term._last_reason = ""
            return val
    term._last_reason = "위탁수하물 포함 좌석 마감"
    return c.SOLD


def _price_itinerary(
    term: Terminal,
    airline: str,
    org: str,
    dst: str,
    out_no: int,
    ret_no: int,
    d1: str,
    d2: str,
    pax: int,
    fare_only: bool,
    settle: float,
    *,
    include_baggage: bool = False,
    route: dict | None = None,
    dep: date | None = None,
    ret: date | None = None,
    avail_rows: list[dict | None] | None = None,
) -> int | str:
    inbound = c.return_origin(route) if route is not None else dst
    price_kwargs = {"return_origin": inbound} if inbound != dst else {}
    price_cmd = getattr(term, "_price_cmd", "WPNCB")
    text = term.cmd(price_cmd, settle=settle)
    if "NO LOWER FARE" in text.upper() and not FARE_PRESENT_RE.search(text):
        text = term.cmd("WP", settle=settle)
    term._last_wpncb = text
    res = c.parse_wpncb(text, airline, org, dst, out_no, ret_no, d1, d2, pax=pax, fare_only=fare_only, **price_kwargs)
    if isinstance(res, int):
        term._last_reason = ""
        if include_baggage and route is not None and dep is not None and ret is not None:
            if price_cmd == "WPNC":
                bag = _check_baggage(term, text, settle)
                if bag is None or all(bag):
                    return res
                # WPNC는 세그 클래스를 바꾸지 않으므로 NIL 구간 보정 전에 WPNCB로 양구간 최저 클래스를 맞춘다.
                rebook_txt = term.cmd("WPNCB", settle=settle)
                if "NO LOWER FARE" in rebook_txt.upper() and not FARE_PRESENT_RE.search(rebook_txt):
                    rebook_txt = term.cmd("WP", settle=settle)
                term._last_wpncb = rebook_txt
                res2 = c.parse_wpncb(rebook_txt, airline, org, dst, out_no, ret_no, d1, d2, pax=pax, fare_only=fare_only, **price_kwargs)
                return _upgrade_for_baggage(
                    term, route, dep, ret, rebook_txt, res2 if isinstance(res2, int) else res, settle,
                    avail_rows=avail_rows, prechecked_bag=bag,
                )
            return _upgrade_for_baggage(term, route, dep, ret, text, res, settle, avail_rows=avail_rows)
    else:
        head = next((ln.strip() for ln in text.splitlines() if ln.strip()), "응답 없음")[:80]
        term._last_reason = f"운임계산 불가: {head}" if res == c.ERR else f"운임 마감: {head}"
    return res


def _query_long_sell(
    term: Terminal, route: dict, days: int, dep: date, settle: float, *, include_baggage: bool = False
) -> int | str:
    """가용조회 2회를 생략하고 (첫날 I -> 0§0 / 2일차+ XI§0§0) -> WPNC(B) 2~3단계로 고속 조회한다."""
    airline, org, dst = route["airline"], route["origin"], route["destination"]
    inbound = c.return_origin(route)
    out_no, ret_no = c.flight_no(route["depFlight"], airline), c.flight_no(route["retFlight"], airline)
    pax, req_cls, fare_only = c.route_pax(route), c.route_class(route), c.route_fare_only(route)
    cls = req_cls or "Y"
    ret = dep + timedelta(days)
    d1, d2 = c.ddmmm(dep), c.ddmmm(ret)
    sell_pair = f"0{airline}{out_no}{cls}{d1}{org}{dst}NN{pax}§0{airline}{ret_no}{cls}{d2}{inbound}{org}NN{pax}"
    if getattr(term, "_has_itin", False):
        ch = term.cmd(f"XI§{sell_pair}", settle=settle)
        if "NO ITIN" in ch.upper():
            term._has_itin = False
            ch = term.cmd(sell_pair, settle=settle)
    else:
        if "IGD" not in term.cmd("I", settle=settle):
            return c.ERR
        term._has_itin = False
        ch = term.cmd(sell_pair, settle=settle)
    if not ch.strip() or LONG_SELL_FAIL_RE.search(ch):
        return c.ERR
    term._has_itin = True
    res = _price_itinerary(
        term, airline, org, dst, out_no, ret_no, d1, d2, pax, fare_only, settle,
        include_baggage=include_baggage, route=route, dep=dep, ret=ret,
    )
    if include_baggage and res == c.SOLD and getattr(term, "_last_reason", "") == "위탁수하물 포함 좌석 마감":
        return c.SOLD
    # 정상 운임(int)일 때만 확정하고 마감/오류는 가용조회 폴백으로 정확히 재확인한다.
    return res if isinstance(res, int) else c.ERR


def _query_via_avail(
    term: Terminal, route: dict, days: int, dep: date, settle: float, *, include_baggage: bool = False
) -> int | str:
    airline, org, dst = route["airline"], route["origin"], route["destination"]
    inbound = c.return_origin(route)
    out_no, ret_no = c.flight_no(route["depFlight"], airline), c.flight_no(route["retFlight"], airline)
    pax, req_cls, fare_only = c.route_pax(route), c.route_class(route), c.route_fare_only(route)
    ret = dep + timedelta(days)
    if "IGD" not in term.cmd("I", settle=settle):
        term._last_reason = "여정 초기화(I) 응답 없음"
        return c.ERR
    term._has_itin = False
    avail_rows: list[dict | None] = []
    for leg, d, frm, to, no in (("출국편", dep, org, dst, out_no), ("귀국편", ret, inbound, org, ret_no)):
        row = find_flight(term, f"1{c.ddmmm(d)}{frm}{to}¥{airline}", airline, no, c.ddmmm(d), settle)
        if row is None:
            if getattr(term, "_avail_valid", False):
                term._last_reason = f"{leg} 미운항: {c.ddmmm(d)} {airline}{no}"
                return c.SOLD
            term._last_reason = f"{leg} 가용응답 오류: {c.ddmmm(d)} {airline}{no}"
            return c.ERR
        avail_rows.append(row)
        cls = (req_cls if row["classes"].get(req_cls, 0) >= pax else None) if req_cls else c.open_class(row["classes"], pax=pax)
        if cls is None:  # 요청 클래스(또는 이코노미) 잔여석 부족이면 세그를 잡지 않고 바로 마감
            if req_cls:
                rem = row["classes"].get(req_cls)
                rem_txt = f"잔여 {rem}석" if rem is not None else "클래스 없음"
                term._last_reason = f"{leg} {req_cls}클래스 {pax}석 마감 ({c.ddmmm(d)} {airline}{no}, {rem_txt})"
            else:
                term._last_reason = f"{leg} 이코노미 {pax}석 마감 ({c.ddmmm(d)} {airline}{no})"
            return c.SOLD
        sell_out = term.cmd(f"0{pax}{cls}{row['line']}", settle=settle)
        state = c.sell_state(sell_out, airline, no, c.ddmmm(d), pax=pax)
        if state != "ok":
            head = next((ln.strip() for ln in sell_out.splitlines() if ln.strip()), "응답 없음")[:70]
            term._last_reason = f"{leg} 임시판매 거절 ({c.ddmmm(d)} {airline}{no} {cls} {pax}석: {head})"
            return c.SOLD if state == "sold" else c.ERR
        term._has_itin = True
    return _price_itinerary(
        term, airline, org, dst, out_no, ret_no, c.ddmmm(dep), c.ddmmm(ret), pax, fare_only, settle,
        include_baggage=include_baggage, route=route, dep=dep, ret=ret, avail_rows=avail_rows,
    )


def query_once(term: Terminal, route: dict, days: int, dep: date, settle: float,
               use_long_sell: bool | None = None, *, include_baggage: bool = False) -> int | str:
    try_ls = getattr(term, "long_sell", True) if use_long_sell is None else use_long_sell
    skip_left = getattr(term, "_ls_skip_left", 0)
    did_ls = False
    if try_ls and skip_left <= 0:
        did_ls = True
        fast = _query_long_sell(term, route, days, dep, settle, include_baggage=include_baggage)
        if isinstance(fast, int):
            term._ls_fallbacks = 0
            term._ls_sold_streak = 0
            term._ls_skip_left = 0
            return fast
        if include_baggage and fast == c.SOLD:
            return c.SOLD
    elif try_ls and skip_left > 0:
        term._ls_skip_left = skip_left - 1
    res = _query_via_avail(term, route, days, dep, settle, include_baggage=include_baggage)
    if isinstance(res, int):
        term._ls_sold_streak = 0
        term._ls_skip_left = 0
        if did_ls:
            # Long Sell은 거절됐는데 가용조회 Short Sell은 성공한 경우가 연속 2회면 해당 작업 동안 Long Sell을 끈다.
            fallbacks = getattr(term, "_ls_fallbacks", 0) + 1
            term._ls_fallbacks = fallbacks
            if fallbacks >= 2:
                term.long_sell = False
    elif res == c.SOLD and did_ls:
        # 연속 3일 마감/미운항이면 다음 10일은 Long Sell을 생략하고 바로 가용조회로 확인한다(좌석 열리면 즉시 재개).
        streak = getattr(term, "_ls_sold_streak", 0) + 1
        if streak >= 3:
            term._ls_skip_left = 10
            term._ls_sold_streak = 0
        else:
            term._ls_sold_streak = streak
    return res


def query_date(term: Terminal, route: dict, days: int, dep: date, *, include_baggage: bool = False) -> int | str:
    for settle in (0.25, 0.8):  # 실패하면 더 천천히 한 번 더
        try:
            result = query_once(term, route, days, dep, settle, include_baggage=include_baggage)
        except SessionExpired:
            raise
        except TimeoutError:
            # 응답 지연 시 세션이 살아있는지 즉시 확인해 만료면 재로그인으로 넘긴다.
            try:
                if "IGD" not in term.ui_cmd("I", timeout=15.0).upper():
                    raise SessionExpired("Sabre 무응답 후 세션 확인(I -> IGD) 실패")
                term._has_itin = False
            except SessionExpired:
                raise
            except Exception as exc:
                raise SessionExpired(f"Sabre 무응답 후 세션 단절({exc})") from exc
            result = c.ERR
        if result != c.ERR:
            return result
    return c.ERR


def _connect_or_relogin(cfg: dict | None, log, stop: threading.Event, background: bool,
                        force_relogin: bool = False) -> Terminal:
    if not force_relogin:
        try:
            term = Terminal.connect()
            log(f"연결 모드: {'내부 API 고속' if term.mode == 'API' else 'CDP 백그라운드'}")
            if background:
                term.minimize()
            return term
        except SessionExpired as exc:
            if not cfg:
                raise
            log(f"세션 만료/미연결 감지({exc}) -> 자동 재로그인을 시작합니다.")
    elif not cfg:
        raise SessionExpired("자동 재로그인 설정(cfg)이 없어 중단합니다.")
    if not launch_and_login(cfg, log, stop, force_relogin=True):
        raise SessionExpired("자동 재로그인에 실패했습니다.")
    term = Terminal.connect()
    log(f"재연결 완료 ({'내부 API 고속' if term.mode == 'API' else 'CDP 백그라운드'})")
    if background:
        term.minimize()
    return term


def wait_for_resume(stop: threading.Event, pause: threading.Event | None = None) -> bool:
    """현재 조회가 끝난 경계에서 대기하며, 정지 요청은 일시정지보다 우선한다."""
    while pause is not None and pause.is_set() and not stop.is_set():
        stop.wait(0.1)
    return stop.is_set()


def run_job(route: dict, days: int, start: date, end: date, today: date, log, stop: threading.Event,
            background: bool = True, cfg: dict | None = None, out_path: Path | None = None,
            include_baggage: bool = False, pause: threading.Event | None = None) -> Path | None:
    path = out_path if out_path is not None else c.output_path(route, days, today, root=(cfg or {}).get("outputRoot"))
    basis = c.basis_text(route, days)
    term = _connect_or_relogin(cfg, log, stop, background, force_relogin=False)
    term._price_cmd = "WPNCB" if c.return_origin(route) != route["destination"] else "WPNC"
    term._has_itin = False
    results: dict = {}
    dates = [start + timedelta(n) for n in range((end - start).days + 1)]

    def query_with_relogin(dep: date) -> int | str:
        nonlocal term
        for attempt in range(2):
            try:
                if include_baggage:
                    return query_date(term, route, days, dep, include_baggage=True)
                return query_date(term, route, days, dep)
            except SessionExpired as exc:
                c.save_workbook(path, basis, results)
                if not cfg or stop.is_set() or attempt >= 1:
                    raise
                log(f"{dep} 조회 중 세션 만료({exc}) -> 현재까지 {len(results)}일 저장 후 자동 재로그인")
                term.close()
                term = _connect_or_relogin(cfg, log, stop, background, force_relogin=True)
                term._price_cmd = "WPNCB" if c.return_origin(route) != route["destination"] else "WPNC"
                term._has_itin = False
        return c.ERR

    try:
        for idx, dep in enumerate(dates, 1):
            if wait_for_resume(stop, pause):
                break
            results[dep] = query_with_relogin(dep)
            log(f"[{idx}/{len(dates)}] {dep} {results[dep]}", (idx, len(dates)))
            if idx % 15 == 0:
                c.save_workbook(path, basis, results)
        c.save_workbook(path, basis, results)
        if stop.is_set():
            log(f"정지: {len(results)}일 저장 {path}")
            return None
        errors = [d for d, v in results.items() if v == c.ERR]  # 마감·운임은 재조회하지 않음
        if errors:
            log(f"조회불가 {len(errors)}일 1회 재조회")
            for dep in errors:
                if wait_for_resume(stop, pause):
                    break
                results[dep] = query_with_relogin(dep)
            c.save_workbook(path, basis, results)
        if stop.is_set():
            return None
        c.verify_workbook(path, basis, start, end)
        return path
    except SessionExpired:
        c.save_workbook(path, basis, results)
        raise
    finally:
        try:
            term.cmd("I")
        except Exception:
            pass
        term.close()


def _query_roundtrip_detail(
    term: Terminal, route: dict, dep: date, ret_dep: date, *, include_baggage: bool = False
) -> tuple[int | str, dict | None]:
    days = (ret_dep - dep).days
    term._last_wpncb = ""
    fare = query_date(term, route, days, dep, include_baggage=True) if include_baggage else query_date(term, route, days, dep)
    if not isinstance(fare, int):
        return fare, None
    raw_wp = getattr(term, "_last_wpncb", "")
    detail = c.parse_quote_detail(raw_wp)
    if detail is not None and len(detail.get("segments") or []) < 2:
        try:
            detail = c.parse_quote_detail(raw_wp, seg_text=term.cmd("*I"))
        except Exception:
            pass
    if detail is not None:
        detail["depDate"] = dep.isoformat()
        detail["retDate"] = ret_dep.isoformat()
        seg_text = "\n".join(detail.get("segments") or [])
        c1, c2 = c.parse_booked_classes(seg_text or raw_wp, route.get("airline", ""))
        if c1:
            detail["depClass"] = c1
        if c2:
            detail["retClass"] = c2
        # 단건 일정 조회는 노선별 운임기준(fareOnly)과 무관하게 항상 총액(TOTAL KRW) 기준으로 반환한다.
        if isinstance(detail.get("total"), int):
            fare = detail["total"]
    return fare, detail


def query_by_korea_dates(
    term: Terminal, route: dict, dep: date, arr: date, *, include_baggage: bool = False
) -> tuple[int | str, dict | None]:
    """한국출발일(dep)·한국도착일(arr) 기준으로 조회하며, 야간 귀국편(+1 익일 도착)은 자동으로 arr-1 출발로 보정한다."""
    fare, detail = _query_roundtrip_detail(term, route, dep, arr, include_baggage=include_baggage)
    if isinstance(fare, int) and detail and len(detail.get("segments") or []) >= 2:
        if c.seg_arrival_offset(detail["segments"][1]) == 1 and arr > dep:
            return _query_roundtrip_detail(term, route, dep, arr - timedelta(1), include_baggage=include_baggage)
        return fare, detail
    # arr 당일 귀국편이 비운항/마감인 경우, arr-1 출발 야간편(+1일 도착=arr)이 있는지 확인 후 재조회한다.
    first_reason = getattr(term, "_last_reason", "")
    if arr > dep:
        prev_ret = arr - timedelta(1)
        airline, org, dst = route["airline"], route["origin"], route["destination"]
        inbound = c.return_origin(route)
        ret_no = c.flight_no(route["retFlight"], airline)
        row = find_flight(term, f"1{c.ddmmm(prev_ret)}{inbound}{org}¥{airline}", airline, ret_no, c.ddmmm(prev_ret), 0.25)
        if row and row.get("nextDay"):
            return _query_roundtrip_detail(term, route, dep, prev_ret, include_baggage=include_baggage)
    term._last_reason = first_reason
    return fare, detail


def run_single_date(planned: list[tuple[dict, int, date, date]], log, stop: threading.Event,
                    background: bool = True, cfg: dict | None = None,
                    include_baggage: bool = False, pause: threading.Event | None = None) -> list[dict]:
    """선택된 노선들의 한국출발일~한국도착일 왕복 운임과 세그·택스 상세를 수집한다(엑셀 저장 없음)."""
    term = _connect_or_relogin(cfg, log, stop, background, force_relogin=False)
    records: list[dict] = []
    total = max(1, len(planned))
    try:
        for idx, (route, days, dep, arr) in enumerate(planned, 1):
            if wait_for_resume(stop, pause):
                break
            fare: int | str = c.ERR
            detail: dict | None = None
            for attempt in range(2):
                try:
                    fare, detail = query_by_korea_dates(term, route, dep, arr, include_baggage=include_baggage)
                    break
                except SessionExpired as exc:
                    if not cfg or stop.is_set() or attempt >= 1:
                        raise
                    log(f"{route['depFlight']} 조회 중 세션 만료({exc}) -> 자동 재로그인")
                    term.close()
                    term = _connect_or_relogin(cfg, log, stop, background, force_relogin=True)
            reason = "" if isinstance(fare, int) else getattr(term, "_last_reason", "")
            records.append({"route": route, "days": days, "dep": dep, "arr": arr, "fare": fare, "detail": detail, "reason": reason})
            log(f"[{idx}/{total}] {route['depFlight']} {dep}~{arr} {fare}" + (f" ({reason})" if reason else ""), (idx, total))
        return records
    finally:
        try:
            term.cmd("I")
        except Exception:
            pass
        term.close()


NAME_ENTRY_FAIL_RE = re.compile(
    r"\b(INVALID|FORMAT|RESTRICTED|CHECK\s+NAME|UNABLE|TOO\s+MANY\s+NAMES|NOT\s+ALLOWED)\b",
    re.I,
)


def _sell_exact_segments(term: Terminal, plan: dict, settle: float = 0.25, log=None) -> str:
    """최저가 조회된 출발·귀국 클래스와 인원으로 두 세그를 잡는다(저장·발권 명령 없음)."""
    log_fn = log or (lambda *_a, **_kw: None)
    airline = str(plan["airline"]).strip().upper()
    org = str(plan["origin"]).strip().upper()
    dst = str(plan["destination"]).strip().upper()
    inbound = c.return_origin(plan)
    out_no = c.flight_no(plan["depFlight"], airline)
    ret_no = c.flight_no(plan["retFlight"], airline)
    dep_cls = str(plan["depClass"]).strip().upper()
    ret_cls = str(plan["retClass"]).strip().upper()
    pax = max(1, int(plan.get("pax") or 1))
    dep_d = plan["depDate"] if isinstance(plan["depDate"], date) else date.fromisoformat(str(plan["depDate"]))
    ret_d = plan["retDate"] if isinstance(plan["retDate"], date) else date.fromisoformat(str(plan["retDate"]))
    d1, d2 = c.ddmmm(dep_d), c.ddmmm(ret_d)

    if "IGD" not in term.cmd("I", settle=settle).upper():
        raise RuntimeError("여정 초기화(I) 응답이 없습니다.")

    sell_pair = f"0{airline}{out_no}{dep_cls}{d1}{org}{dst}NN{pax}§0{airline}{ret_no}{ret_cls}{d2}{inbound}{org}NN{pax}"
    out_check = {"airport_pair": org + dst} if inbound != dst else {}
    ret_check = {"airport_pair": inbound + org} if inbound != dst else {}
    ch = term.cmd(sell_pair, settle=settle)
    if ch.strip() and not LONG_SELL_FAIL_RE.search(ch):
        if (
            c.sell_state(ch, airline, out_no, d1, pax=pax, cls=dep_cls, **out_check) == "ok"
            and c.sell_state(ch, airline, ret_no, d2, pax=pax, cls=ret_cls, **ret_check) == "ok"
        ):
            return ch
        # UI 축약 확인 응답(예: 'SEG 2 SS T')인 경우 I로 지우지 않고 *I로 실제 여정 2줄을 검증한다.
        itin = term.cmd("*I", settle=settle)
        if (
            c.sell_state(itin, airline, out_no, d1, pax=pax, cls=dep_cls, **out_check) == "ok"
            and c.sell_state(itin, airline, ret_no, d2, pax=pax, cls=ret_cls, **ret_check) == "ok"
        ):
            log_fn("Long Sell 축약 응답 확인(*I 여정 2세그 검증 완료)")
            return itin
        log_fn(f"Long Sell *I 검증 미충족 -> 가용조회 Short Sell 폴백 ({_diag_snippet(itin)})")
    else:
        log_fn(f"Long Sell 응답 실패 -> 가용조회 Short Sell 폴백 ({_diag_snippet(ch)})")

    # Long Sell이 거절되었거나 *I 검증에 실패하면 가용조회 Short Sell로 정확히 재시도한다.
    if "IGD" not in term.cmd("I", settle=settle).upper():
        raise RuntimeError("여정 초기화(I) 재시도 응답이 없습니다.")

    outputs: list[str] = []
    for leg, d, d_str, frm, to, no, cls in (
        ("출국편", dep_d, d1, org, dst, out_no, dep_cls),
        ("귀국편", ret_d, d2, inbound, org, ret_no, ret_cls),
    ):
        row = find_flight(term, f"1{d_str}{frm}{to}¥{airline}", airline, no, d_str, settle)
        if row is None:
            avail_diag = _diag_snippet(getattr(term, "_last_avail_text", ""))
            log_fn(f"{leg} 가용조회 미탐지 진단: {avail_diag}")
            raise RuntimeError(f"{leg} 편명을 가용 화면에서 찾지 못했습니다 ({d_str} {airline}{no}).")
        rem = row["classes"].get(cls, 0)
        if rem < pax:
            raise RuntimeError(f"{leg} 최저가 클래스({cls}) 잔여석이 부족합니다 (필요 {pax}석 / 잔여 {rem}석).")
        sell_out = term.cmd(f"0{pax}{cls}{row['line']}", settle=settle)
        leg_check = {"airport_pair": frm + to} if inbound != dst else {}
        if c.sell_state(sell_out, airline, no, d_str, pax=pax, cls=cls, **leg_check) != "ok":
            # Short Sell에서도 축약 응답이 올 수 있으므로 *I로 한 번 더 확인한다.
            itin_chk = term.cmd("*I", settle=settle)
            if c.sell_state(itin_chk, airline, no, d_str, pax=pax, cls=cls, **leg_check) != "ok":
                head = _diag_snippet(sell_out, 80)
                raise RuntimeError(f"{leg} 세그 잡기 실패 ({d_str} {airline}{no} {cls} {pax}석: {head})")
            sell_out = itin_chk
        outputs.append(sell_out)
    return "\n".join(outputs)


def book_segments_and_names(
    plan: dict,
    name_entry: str = "",
    log=None,
    stop: threading.Event | None = None,
    background: bool = False,
    cfg: dict | None = None,
) -> dict:
    """최저가 노선의 출발편 세그 + 귀국편 세그(+ 선택적 명단)까지만 Sabre에 입력한다.

    예약 저장·발권 명령(E/ER/ET/RF)은 절대 전송하지 않으며, 완료 후 담당자가 이어서 작업할 수 있게
    마지막 여정 정리(I)도 호출하지 않고 세션을 유지한 채 연결만 닫는다.
    """
    log_fn = log or (lambda *_a, **_kw: None)
    stop_ev = stop or threading.Event()
    normalized_names = c.normalize_name_entries(name_entry)

    dep_d = plan["depDate"] if isinstance(plan["depDate"], date) else date.fromisoformat(str(plan["depDate"]))
    ret_d = plan["retDate"] if isinstance(plan["retDate"], date) else date.fromisoformat(str(plan["retDate"]))
    dep_cls = str(plan["depClass"]).strip().upper()
    ret_cls = str(plan["retClass"]).strip().upper()
    pax = max(1, int(plan.get("pax") or 1))
    label = f"{plan.get('routeGroup', '')} {plan.get('flightPair', '')} ({dep_d.isoformat()} {dep_cls} / {ret_d.isoformat()} {ret_cls}, {pax}명)"
    log_fn(f"최저가 예약 입력 시작 (포그라운드 화면): {label}" + (" · 명단 포함" if normalized_names else " · 명단없음"))

    # 예약 입력은 백그라운드 API로 숨겨서 실행하지 않고 항상 Sabre 화면을 전면 복원해 UI 입력으로 진행한다.
    term = _connect_or_relogin(cfg, log_fn, stop_ev, background=False, force_relogin=False)
    try:
        display_out = ""
        for attempt in range(2):
            try:
                term.mode = "CDP"
                term.restore()
                _sell_exact_segments(term, plan, settle=0.25, log=log_fn)
                log_fn(f"출발·귀국 세그 입력 완료: {dep_cls}/{ret_cls} ({pax}명)")
                if normalized_names:
                    name_out = term.cmd(normalized_names, settle=0.25)
                    if NAME_ENTRY_FAIL_RE.search(name_out):
                        head = next((ln.strip() for ln in name_out.splitlines() if ln.strip()), "응답 오류")[:80]
                        raise RuntimeError(f"명단 엔트리 입력 오류: {head}")
                    log_fn("명단 엔트리 입력 완료")
                display_out = term.cmd("*A", settle=0.25)
                break
            except SessionExpired as exc:
                if not cfg or stop_ev.is_set() or attempt >= 1:
                    raise
                log_fn(f"예약 입력 중 세션 만료({exc}) -> 자동 재로그인")
                term.close()
                term = _connect_or_relogin(cfg, log_fn, stop_ev, background=False, force_relogin=True)
        return {
            "ok": True,
            "routeGroup": plan.get("routeGroup", ""),
            "flightPair": plan.get("flightPair", ""),
            "depDate": dep_d.isoformat(),
            "retDate": ret_d.isoformat(),
            "depClass": dep_cls,
            "retClass": ret_cls,
            "pax": pax,
            "fare": plan.get("fare"),
            "namesEntered": bool(normalized_names),
            "nameEntry": normalized_names,
            "summary": display_out,
        }
    finally:
        # 담당자가 Sabre 화면에서 이어서 예약 저장할 수 있도록 I(Ignore)를 보내지 않는다.
        term.close()


def discover_last_end_dates(
    targets: list[tuple[int, dict]],
    all_routes: list[dict],
    today: date,
    log,
    stop: threading.Event,
    background: bool = True,
    cfg: dict | None = None,
    horizon_days: int = 360,
) -> list[dict]:
    """가용 조회 이진 탐색으로 노선별 실제 왕복 가능 최종 조회종료일을 찾아 반환한다."""
    max_horizon = today + timedelta(horizon_days)
    term = _connect_or_relogin(cfg, log, stop, background, force_relogin=False)
    avail_cache: dict[tuple[date, str, str, str], tuple[str, list[dict]]] = {}
    flight_last_cache: dict[tuple[str, str, str, int], date | None] = {}

    # 같은 편명이 시즌별로 2행 이상 분할돼 있으면 가장 마지막 행만 기본 업데이트 대상으로 본다.
    latest_end_by_key: dict[tuple[str, str, str, str, str, str], str] = {}
    for r in all_routes:
        if not r.get("enabled", True):
            continue
        k = (r.get("origin", ""), r.get("destination", ""), c.return_origin(r), r.get("airline", ""), r.get("depFlight", ""), r.get("retFlight", ""))
        ed = c.route_end_date(r)
        if ed and ed > latest_end_by_key.get(k, ""):
            latest_end_by_key[k] = ed

    def has_flight(d: date, frm: str, to: str, airline: str, flt_no: int) -> tuple[bool, set[int] | None]:
        nonlocal term
        if d < today or d > max_horizon or stop.is_set():
            return False, None
        key = (d, frm, to, airline)
        if key not in avail_cache:
            for attempt in range(2):
                try:
                    txt = term.cmd(f"1{c.ddmmm(d)}{frm}{to}¥{airline}", settle=0.25)
                    rows = c.parse_availability(txt) if c.ddmmm(d) in txt else []
                    avail_cache[key] = (txt, rows)
                    break
                except SessionExpired as exc:
                    if not cfg or stop.is_set() or attempt >= 1:
                        raise
                    log(f"최종일 탐색 중 세션 만료({exc}) -> 자동 재로그인")
                    term.close()
                    term = _connect_or_relogin(cfg, log, stop, background, force_relogin=True)
        txt, rows = avail_cache.get(key, ("", []))
        row = c.find_row(rows, airline, flt_no)
        return (row is not None), (c.parse_operating_weekdays(txt, airline, flt_no) if row else None)

    def probe_week(anchor: date, frm: str, to: str, airline: str, flt_no: int, known_dow: set[int]) -> date | None:
        cands = [anchor + timedelta(i) for i in range(7) if anchor + timedelta(i) <= max_horizon]
        if not cands or stop.is_set():
            return None
        pref = [d for d in cands if d.weekday() in known_dow] or cands
        picks = [pref[0]]
        if len(cands) >= 4:
            alt = cands[min(3, len(cands) - 1)]
            if alt != picks[0]:
                picks.append(alt)
        for d in picks:
            ok, dow = has_flight(d, frm, to, airline, flt_no)
            if ok:
                if dow:
                    known_dow.clear()
                    known_dow.update(dow)
                return d
        return None

    def find_last_date(frm: str, to: str, airline: str, flt_no: int, hint: date | None) -> date | None:
        ckey = (frm, to, airline, flt_no)
        if ckey in flight_last_cache:
            return flight_last_cache[ckey]
        known_dow = set(range(7))
        lo_ok: date | None = None
        hi_fail = max_horizon + timedelta(1)
        if hint and today < hint <= max_horizon:
            ok, dow = has_flight(hint, frm, to, airline, flt_no)
            if ok:
                if dow:
                    known_dow = dow
                lo_ok = hint
                nxt = probe_week(hint + timedelta(1), frm, to, airline, flt_no, known_dow)
                if nxt is None:
                    hi_fail = min(hi_fail, hint + timedelta(7))
                else:
                    lo_ok = nxt
            else:
                hi_fail = hint
        if lo_ok is None:
            for offset in (7, 14, 28, 60):
                if stop.is_set():
                    return None
                hit = probe_week(today + timedelta(offset), frm, to, airline, flt_no, known_dow)
                if hit is not None:
                    lo_ok = hit
                    break
            if lo_ok is None:
                flight_last_cache[ckey] = None
                return None
        while (hi_fail - lo_ok).days > 7 and not stop.is_set():
            mid = lo_ok + timedelta((hi_fail - lo_ok).days // 2)
            hit = probe_week(mid, frm, to, airline, flt_no, known_dow)
            if hit is not None:
                lo_ok = hit
            else:
                hi_fail = mid
        lo_d, hi_d = lo_ok, min(hi_fail - timedelta(1), max_horizon)
        while lo_d < hi_d and not stop.is_set():
            mid = lo_d + timedelta((hi_d - lo_d).days // 2 + 1)
            ok, _ = has_flight(mid, frm, to, airline, flt_no)
            if ok:
                lo_d = mid
            else:
                found_higher = None
                for delta in range((hi_d - mid).days, 0, -1):
                    cand = mid + timedelta(delta)
                    ok2, _ = has_flight(cand, frm, to, airline, flt_no)
                    if ok2:
                        found_higher = cand
                        break
                if found_higher is not None:
                    flight_last_cache[ckey] = found_higher
                    return found_higher
                hi_d = mid - timedelta(1)
        flight_last_cache[ckey] = lo_d
        return lo_d

    results: list[dict] = []
    total = max(1, len(targets))
    try:
        for step, (idx, route) in enumerate(targets, 1):
            if stop.is_set():
                break
            al, org, dst = route["airline"], route["origin"], route["destination"]
            inbound = c.return_origin(route)
            f_out, f_ret = c.flight_no(route["depFlight"], al), c.flight_no(route["retFlight"], al)
            max_d = max(route["days"])
            old_end = c.route_end_date(route)
            ex = date.fromisoformat(old_end) if old_end else None
            log(f"[{step}/{total}] {c.flight_pair_label(route)} 최종 조회일 탐색 중...")
            last_ret = find_last_date(inbound, org, al, f_ret, (ex + timedelta(max_d)) if ex else None)
            final_end: date | None = None
            if last_ret is not None and not stop.is_set():
                cand_out = last_ret - timedelta(max_d)
                ok_out, _ = has_flight(cand_out, org, dst, al, f_out)
                if ok_out:
                    final_end = cand_out
                else:
                    last_out = find_last_date(org, dst, al, f_out, min(cand_out, ex) if ex else cand_out)
                    if last_out is not None:
                        final_end = min(last_out, cand_out)
            new_end = final_end.isoformat() if final_end else ""
            rkey = (org, dst, inbound, al, route["depFlight"], route["retFlight"])
            is_earlier_split = bool(old_end and latest_end_by_key.get(rkey, "") > old_end)
            results.append({
                "index": idx,
                "route": route,
                "oldEnd": old_end,
                "newEnd": new_end,
                "lastRet": last_ret.isoformat() if last_ret else "",
                "changed": bool(new_end) and new_end != old_end,
                "isEarlierSeasonSplit": is_earlier_split,
            })
        try:
            term.cmd("I")
        except Exception:
            pass
        return results
    finally:
        term.close()


def _force_navigate_page(page: Page, url: str = LOGIN_URL) -> None:
    """세션이 실제로 끊긴 탭에서만 beforeunload("사이트에서 나가시겠습니까?")를 해제하고 로그인 URL로 이동한다."""
    try:
        page.send("Page.enable")
    except Exception:
        pass
    orig_send = page.send

    def send_accepting_beforeunload(method: str, params: dict | None = None) -> dict:
        page.seq += 1
        req_id = page.seq
        page.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(page.ws.recv())
            if msg.get("method") == "Page.javascriptDialogOpening":
                page.seq += 1
                page.ws.send(json.dumps({
                    "id": page.seq,
                    "method": "Page.handleJavaScriptDialog",
                    "params": {"accept": True},
                }))
                continue
            if msg.get("id") == req_id:
                return msg

    try:
        if hasattr(page, "ws"):
            send_accepting_beforeunload("Page.navigate", {"url": url})
            time.sleep(0.3)
            try:
                send_accepting_beforeunload("Page.handleJavaScriptDialog", {"accept": True})
            except Exception:
                pass
        else:
            orig_send("Page.navigate", {"url": url})
    except Exception:
        orig_send("Page.navigate", {"url": url})


def _navigate_to_login(target: dict) -> None:
    page = Page(target)
    try:
        _force_navigate_page(page, LOGIN_URL)
    finally:
        page.close()


def launch_and_login(cfg: dict, log, stop: threading.Event, force_relogin: bool = False,
                     push_resend_interval: float = PUSH_RESEND_INTERVAL,
                     max_push_resends: int = MAX_PUSH_RESENDS) -> bool:
    """디버그 크롬을 띄워 Sabre에 로그인하고 Okta 푸시 승인을 기다린다(실패/만료 시 5분 간격 최대 5회 자동 재전송)."""
    try:
        existing_srw = find_target("srw.sabre.com")
        existing_login = find_target("accounts.havail.sabre.com")
        if existing_srw and not force_relogin:
            try:
                term = Terminal.connect(prefer_api=True)
                term.close()
                log("이미 로그인된 Sabre 작업창이 정상 응답합니다(I -> IGD).")
                return True
            except SessionExpired as exc:
                # 로딩 중이거나 S02 대기 중인 정상 탭을 이탈시켜 beforeunload("사이트에서 나가시겠습니까?")를 유발하지 않도록
                # 실제 세션 만료 배너/모달이 확인된 경우에만 로그인 URL로 이동한다.
                is_expired = False
                try:
                    chk_page = Page(existing_srw)
                    try:
                        is_expired = bool(chk_page.eval(SESSION_EXPIRED_JS))
                    finally:
                        chk_page.close()
                except Exception:
                    is_expired = False
                if is_expired:
                    log(f"기존 Sabre 탭 세션 만료 감지({exc}) -> 자동 재로그인을 진행합니다.")
                    _navigate_to_login(existing_srw)
                    time.sleep(2.0)
                else:
                    log(f"기존 Sabre 작업창 준비 대기 중({exc})...")
        elif existing_srw and force_relogin:
            _navigate_to_login(existing_srw)
            time.sleep(2.0)
        elif existing_login and force_relogin:
            # 2단계 재시도/강제 재로그인 시 만료된 기존 Okta 로그인 탭을 재사용하지 않도록 새 로그인 페이지로 이동한다.
            _navigate_to_login(existing_login)
            time.sleep(2.0)
        elif not existing_login:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{PORT}/json/new?{LOGIN_URL}", method="PUT"),
                timeout=3,
            )
    except OSError:
        chrome = next((p for p in CHROME_PATHS if p.exists()), None)
        if not chrome:
            log("Chrome을 찾지 못했습니다.")
            return False
        profile = Path(cfg["_profile_dir"])
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                str(chrome),
                f"--remote-debugging-port={PORT}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                LOGIN_URL,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    filled = ever_connected = False
    push_sent_once = False
    stale_auth_retried = False
    push_resends = 0
    last_push_at: float | None = None
    srw_wait_logged = False
    srw_wait_started: float | None = None
    misses = 0
    # 최초 대기 + (최대 재전송 횟수 * 재전송 간격) + 로그인 페이지 로딩 여유 120초
    overall_deadline = time.monotonic() + push_resend_interval * (max_push_resends + 1) + 120
    while time.monotonic() < overall_deadline and not stop.is_set():
        time.sleep(1.5)
        try:
            srw, login = find_target("srw.sabre.com"), find_target("accounts.havail.sabre.com")
            ever_connected, misses = True, 0
        except OSError:
            if ever_connected:
                misses += 1
                if misses >= 3:
                    log("브라우저가 닫혀 로그인을 중단했습니다.")
                    return False
            continue
        page = Page(srw or login) if (srw or login) else None
        if not page:
            continue
        try:
            if srw:
                if page.eval(SESSION_EXPIRED_JS):
                    _force_navigate_page(page, LOGIN_URL)
                    filled = False
                    srw_wait_logged = False
                    srw_wait_started = None
                    continue
                if page.eval(S02_MODAL_JS):
                    continue
                if page.eval(FOCUS_JS):
                    time.sleep(2)
                    page.eval(POPUP_JS)
                    # 재로그인 직후 구탭 오인식을 막기 위해 I -> IGD 생존 확인까지 완료한다.
                    # 단, 방금 로그인된 작업창이 아직 호스트 연결 중일 수 있으므로 최대 45초까지 대기한다.
                    try:
                        check = Terminal.connect(prefer_api=False)
                        check.close()
                    except SessionExpired:
                        now = time.monotonic()
                        if srw_wait_started is None:
                            srw_wait_started = now
                        if page.eval(SESSION_EXPIRED_JS) or (now - srw_wait_started) >= 45.0:
                            log("Sabre 작업창 호스트 무응답 -> 로그인 페이지로 이동합니다.")
                            _force_navigate_page(page, LOGIN_URL)
                            filled = False
                            srw_wait_logged = False
                            srw_wait_started = None
                        elif not srw_wait_logged:
                            srw_wait_logged = True
                            log("Sabre 작업창 호스트 연결을 기다리는 중입니다...")
                        continue
                    log("Sabre 로그인 완료.")
                    return True
                continue
            body = page.eval("document.body?document.body.innerText:''") or ""
            if "Authentication failed" in body:
                if push_sent_once:
                    # ID/PW 제출을 통과해 Okta 푸시 단계에 진입한 뒤의 실패는 만료된 인증 세션이므로 저장 비밀번호를 지우지 않는다.
                    log("Okta 인증이 실패했거나 만료되었습니다(Authentication failed). 저장된 로그인 정보는 유지합니다.")
                    return False
                if not filled and not stale_auth_retried:
                    stale_auth_retried = True
                    log("이전 인증 실패/만료 화면 감지 -> 로그인 페이지로 새로 이동합니다.")
                    _force_navigate_page(page, LOGIN_URL)
                    continue
                log("아이디/비밀번호 오류. 계정 잠금을 막기 위해 다시 시도하지 않습니다.")
                return False
            if not filled and page.eval("!!document.querySelector('input[name=\"userId\"]')"):
                if all(cfg.get(k) for k in ("agentId", "password", "pcc")):
                    values = json.dumps([cfg["agentId"], cfg["password"], cfg["pcc"]])
                    page.eval("(()=>{const v=" + values + ";['userId','password','group'].forEach((n,i)=>{"
                              "const e=document.querySelector('input[name=\"'+n+'\"]');if(!e)return;e.value=v[i];"
                              "e.dispatchEvent(new Event('input',{bubbles:true}))});"
                              "const btn=document.querySelector('button[name=\"login\"],button[type=\"submit\"],input[type=\"submit\"]');"
                              "if(btn)btn.click()})()")
                    filled = True
                    log("로그인 정보를 입력했습니다.")
                else:
                    filled = True
                    log("설정 파일에 로그인 정보가 없어 브라우저에서 직접 로그인해 주세요.")
            elif not filled and page.eval("!!document.querySelector('input[name=\"group\"]')"):
                pcc_val = str(cfg.get("pcc") or "").strip()
                if pcc_val:
                    page.eval("(()=>{const p=" + json.dumps(pcc_val) + ";"
                              "const e=document.querySelector('input[name=\"group\"]');if(!e)return;"
                              "e.value=p;e.dispatchEvent(new Event('input',{bubbles:true}));"
                              "const btn=document.querySelector('button[name=\"login\"],button[type=\"submit\"],input[type=\"submit\"]');"
                              "if(btn)btn.click()})()")
                    filled = True
                    log("PCC 정보를 입력했습니다.")
                else:
                    filled = True
                    log("설정 파일에 PCC 정보가 없어 브라우저에서 직접 입력해 주세요.")
            elif last_push_at is None and page.eval(PUSH_JS):
                last_push_at = time.monotonic()
                push_sent_once = True
                log("Okta 푸시를 보냈습니다. 휴대폰에서 승인하세요.")
            elif last_push_at is not None and (time.monotonic() - last_push_at) >= push_resend_interval:
                if push_resends >= max_push_resends:
                    log(f"Okta 푸시 자동 재전송 {max_push_resends}회 모두 미승인되어 로그인을 중단했습니다.")
                    return False
                push_resends += 1
                if page.eval(PUSH_JS):
                    last_push_at = time.monotonic()
                    push_sent_once = True
                    log(f"Okta 푸시 미승인/만료로 자동 재전송 ({push_resends}/{max_push_resends}). 휴대폰에서 승인하세요.")
                else:
                    # Okta 화면 자체가 만료되어 버튼이 사라진 경우 로그인 URL로 재진입해 1회 재제출 후 푸시 재전송
                    log(f"Okta 화면 만료 감지 -> 로그인 페이지 재진입 후 푸시 재전송 ({push_resends}/{max_push_resends})")
                    page.send("Page.navigate", {"url": LOGIN_URL})
                    filled = False
                    last_push_at = None
                    push_sent_once = False
        except Exception as exc:
            log(f"로그인 진행 중 재확인: {exc}")
        finally:
            page.close()
    log("로그인 대기 시간이 지났거나 사용자가 중단했습니다.")
    return False


def login_with_otp_retry(
    cfg: dict,
    log,
    stop: threading.Event,
    stage1_interval: float = 300.0,
    stage1_resends: int = 5,
    stage2_interval: float = 600.0,
    stage2_attempts: int = 3,
    sleep_fn=time.sleep,
) -> tuple[bool, int, str]:
    """1단계(5분×5회 재전송) 실패 시 2단계(10분 간격 3회)로 모바일 OTP 승인을 재시도한다."""
    auth_failed = False

    def wrapped_log(msg: str, prog=None) -> None:
        nonlocal auth_failed
        if "아이디/비밀번호 오류" in str(msg):
            auth_failed = True
        log(msg, prog)

    attempts = 1
    log("[로그인 1단계] 5분 간격 최대 5회 Okta 푸시 대기 시작")
    if launch_and_login(cfg, wrapped_log, stop, push_resend_interval=stage1_interval, max_push_resends=stage1_resends):
        return True, attempts, ""
    if auth_failed:
        return False, attempts, "아이디/비밀번호 오류로 로그인 중단"
    for idx in range(1, stage2_attempts + 1):
        if stop.is_set():
            return False, attempts, "중단됨"
        log(f"[로그인 2단계 {idx}/{stage2_attempts}] {int(stage2_interval // 60)}분 대기 후 재시도")
        sleep_fn(stage2_interval)
        if stop.is_set():
            return False, attempts, "중단됨"
        attempts += 1
        if launch_and_login(cfg, wrapped_log, stop, force_relogin=True, push_resend_interval=90.0, max_push_resends=0):
            return True, attempts, ""
        if auth_failed:
            return False, attempts, "아이디/비밀번호 오류로 로그인 중단"
    return False, attempts, "모바일 OTP 미승인으로 로그인 실패"
