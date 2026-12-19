"""관제 보고 (1.0.2) — 이 서버의 간단한 상태를 바깥 관제 사이트로 보낸다 (push). 기본은 꺼짐.

원칙 (사용자 결정 2026-12-19):
- **꺼 두면 아무 일도 안 한다** — 네트워크·DB·로그 모두 0. 스레드는 설정만 들여다보며 잔다.
- 보내는 것은 최소: 서버 간단 상태 · 라이브 수 · 채널(이름·라이브 수) · 라이브(이름·채널·상태). 자세한 건 그 서버에 직접 들어가서 본다.
- **보내지 않는 것**: 스트림 키 · 비밀번호 · 썸네일 · 파일 목록 · 자세한 기록.
- 송출에 영향 없게: 따로 도는 스레드, 짧은 제한 시간, 실패하면 조용히 다음 차례에 다시.
- 형식은 고정(schema 1) — 나중에 만드는 관제 사이트가 이 형식에 맞춘다 (서버를 다시 고치지 않게). docs/control-report.md

보내는 방식 (HTTP POST):
  본문      JSON (UTF-8). 설정에서 압축을 켜면 gzip (Content-Encoding: gzip) — 받는 쪽은 첫 두 바이트가 1f 8b 이면 풀면 된다
  서명      X-LiveMax-Time: 유닉스 초 · X-LiveMax-Signature: sha256=<hex>
            = HMAC-SHA256(비밀키, "<시각>." + **압축 전 JSON 바이트**) — 호스팅이 압축을 대신 풀어 줘도 검증이 맞게
            비밀키가 없으면 서명 머리글을 안 붙인다 (시험용)
  그 밖에   X-LiveMax-Schema: 1 · User-Agent: LiveMax/<버전>
  주소 이동 301/302/303/307/308 이면 새 주소로 같은 내용을 다시 POST (최대 3번)
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, config, secrets
from .paths import Paths

log = logging.getLogger("livemax.report")
SCHEMA = 1
DEFAULTS = {"enabled": False, "urls": [], "interval_min": 1, "gzip": True, "dashboard_url": ""}
MAX_URLS = 5
TIMEOUT_S = 10
MAX_REDIRECTS = 3
CHECK_S = 5          # 꺼져 있을 때 설정을 들여다보는 간격 (그 밖엔 아무것도 안 함)
PROBLEM_WINDOW_S = 3600  # '이상' 으로 보낼 알림: 최근 1시간 것만
IDLE = ("stopped", "waiting")


def cfg(settings: dict) -> dict:
    c = {**DEFAULTS, **(settings.get("report") or {})}
    c["urls"] = [u for u in (c.get("urls") or []) if isinstance(u, str) and u.strip()][:MAX_URLS]
    try:
        c["interval_min"] = min(5, max(1, int(c.get("interval_min") or 1)))
    except (TypeError, ValueError):
        c["interval_min"] = 1
    return c


def key_file(paths: Paths):
    return paths.secrets / "report.key"


def read_key(paths: Paths) -> str:
    f = key_file(paths)
    return secrets.read_secret(f) if f.exists() else ""


def server_id(paths: Paths) -> str:
    """이 서버의 바뀌지 않는 번호 (처음 한 번 만들어 state/server.id 에) — 관제가 서버를 이름이 아니라 이것으로 구분.
    서버명이 비었거나 바뀌어도, 두 서버 이름이 같아도 섞이지 않게."""
    f = paths.state / "server.id"
    try:
        v = f.read_text().strip()
        if v:
            return v
    except OSError:
        pass
    import secrets as _pysecrets

    v = _pysecrets.token_hex(8)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(v)
    except OSError:
        pass
    return v


def check_url(u: str) -> str | None:
    """설정 화면 입력 검사 — 문제가 있으면 이유, 없으면 None."""
    p = urllib.parse.urlsplit(u.strip())
    if p.scheme not in ("http", "https") or not p.hostname:
        return f"주소는 https:// 로 시작해야 합니다: {u[:60]}"
    if len(u) > 300 or any(ch.isspace() for ch in u.strip()):
        return f"주소 형식이 올바르지 않습니다: {u[:60]}"
    return None


# ---------------------------------------------------------------- 보고 내용
def build(ov: dict, settings: dict, now: float | None = None, sid: str = "") -> dict:
    """화면 overview 데이터 → 관제 보고 (schema 1). 화면과 같은 상태값을 그대로 쓴다 (어긋나지 않게)."""
    now = time.time() if now is None else now
    c = cfg(settings)
    lives_all = ov.get("lives") or []
    chans = ov.get("channels") or []
    cnt = {"total": len(lives_all), "ok": 0, "warn": 0, "down": 0, "restarting": 0, "idle": 0}
    lives = []
    for lv in lives_all:
        st = lv.get("status") or "down"
        cnt["idle" if st in IDLE else st if st in cnt else "down"] += 1
        item = {"id": lv.get("id"), "name": lv.get("name"), "channel_id": lv.get("channel_id") or None, "status": st}
        if st in ("warn", "down") and lv.get("message"):
            item["note"] = str(lv["message"])[:80]
        lives.append(item)
    per_ch: dict = {}
    for lv in lives:
        per_ch[lv["channel_id"]] = per_ch.get(lv["channel_id"], 0) + 1
    channels = [{"id": ch.get("id"), "name": ch.get("name"), "lives": per_ch.get(ch.get("id"), 0)} for ch in chans]
    problems = []
    for a in ov.get("alerts") or []:
        if now - float(a.get("ts") or 0) <= PROBLEM_WINDOW_S and a.get("message"):
            m = str(a["message"])[:120]
            if m not in problems:
                problems.append(m)
    problems = problems[:5]
    status = "bad" if cnt["down"] else "warn" if (cnt["warn"] or cnt["restarting"] or problems) else "ok"
    sysd = ov.get("system") or {}
    mem = (round(100.0 * float(sysd["mem_used_mb"]) / float(sysd["mem_total_mb"]), 1)
           if sysd.get("mem_total_mb") and sysd.get("mem_used_mb") is not None else None)

    def num(v):
        return round(float(v), 1) if isinstance(v, (int, float)) else None

    return {
        "schema": SCHEMA, "sent_at": int(now),
        "server": {"id": sid, "name": config.server_name(settings) or "", "release": __version__, "build": str(ov.get("version") or "")[:12],
                   "uptime_since": int(ov.get("uptime_since") or 0) or None, "dashboard_url": c["dashboard_url"] or None,
                   "status": status, "reason": problems[0] if problems else "",
                   "cpu_pct": num(sysd.get("cpu_pct")), "mem_pct": mem, "disk_pct": num(sysd.get("disk_pct")),
                   "net_mbps": num(sysd.get("net_tx_mbps"))},
        "counts": cnt, "channels": channels, "lives": lives, "problems": problems,
    }


def encode(payload: dict, secret: str, use_gzip: bool, now: float | None = None) -> tuple[bytes, dict]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time() if now is None else now))
    h = {"Content-Type": "application/json; charset=utf-8", "X-LiveMax-Schema": str(SCHEMA), "X-LiveMax-Time": ts,
         "User-Agent": f"LiveMax/{__version__}"}
    if secret:
        h["X-LiveMax-Signature"] = "sha256=" + hmac.new(secret.encode("utf-8"), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    body = raw
    if use_gzip:
        body = gzip.compress(raw, 6)
        h["Content-Encoding"] = "gzip"
    return body, h


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 — 직접 따라간다 (POST 유지)
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def post(url: str, body: bytes, headers: dict, timeout: float = TIMEOUT_S) -> dict:
    """한 곳에 보내기 → {ok, code, msg, url}. 예외는 밖으로 안 낸다."""
    cur = url
    for _ in range(MAX_REDIRECTS + 1):
        req = urllib.request.Request(cur, data=body, headers=headers, method="POST")
        try:
            with _opener.open(req, timeout=timeout) as r:
                txt = r.read(300).decode("utf-8", "replace").strip()
                return {"ok": 200 <= r.status < 300, "code": r.status, "msg": txt[:120] or "OK", "url": cur}
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.headers else None
            if e.code in (301, 302, 303, 307, 308) and loc:
                cur = urllib.parse.urljoin(cur, loc)
                continue
            try:
                txt = e.read(300).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                txt = ""
            return {"ok": False, "code": e.code, "msg": (txt or str(e.reason))[:120], "url": cur}
        except Exception as e:  # noqa: BLE001 — 연결 실패·시간 초과·인증서 문제 등
            reason = getattr(e, "reason", None) or e
            return {"ok": False, "code": None, "msg": f"{type(e).__name__}: {reason}"[:120], "url": cur}
    return {"ok": False, "code": None, "msg": f"주소 이동이 {MAX_REDIRECTS}번 넘게 이어짐", "url": cur}


def short_url(u: str) -> str:
    """로그용 — 주소 뒤 ?열쇠=… 같은 부분은 빼고."""
    p = urllib.parse.urlsplit(u)
    return f"{p.scheme}://{p.netloc}{p.path}"


# ---------------------------------------------------------------- 보내는 스레드
class Reporter:
    def __init__(self, paths: Paths, settings: dict, source=None):
        self.paths, self.settings = paths, settings
        self.source = source  # () -> overview dict (웹 앱이 끼워 넣음 — 화면과 같은 계산)
        self.last: dict = {}  # 주소 → 마지막 결과
        self.last_at = 0.0
        self._lock = threading.Lock()

    def send_now(self) -> list[dict]:
        """지금 한 번 보내기 (설정 화면 '테스트 보내기' · 정해진 차례). 결과 목록."""
        c = cfg(self.settings)
        if not c["urls"]:
            return []
        if self.source is None:
            return [{"ok": False, "code": None, "msg": "아직 준비 중 (잠시 뒤 다시)", "url": u} for u in c["urls"]]
        with self._lock:
            body, h = encode(build(self.source(), self.settings, sid=server_id(self.paths)), read_key(self.paths), bool(c["gzip"]))
            out = []
            for u in c["urls"]:
                r = post(u, body, h)
                r.update(ts=time.time(), bytes=len(body))
                self.last[u] = r
                out.append(r)
            self.last_at = time.time()
            for u in list(self.last):  # 지운 주소의 옛 결과는 정리
                if u not in c["urls"]:
                    self.last.pop(u, None)
        return out

    def status(self) -> list[dict]:
        c = cfg(self.settings)
        return [self.last.get(u) or {"url": u, "ok": None} for u in c["urls"]]

    def run(self, stop: threading.Event) -> None:
        fails: dict[str, int] = {}
        while not stop.wait(CHECK_S):
            c = cfg(self.settings)
            if not c["enabled"] or not c["urls"]:
                continue  # 꺼짐 — 아무것도 안 함
            if time.time() - self.last_at < c["interval_min"] * 60:
                continue
            try:
                for r in self.send_now():
                    n = 0 if r["ok"] else fails.get(r["url"], 0) + 1
                    fails[r["url"]] = n
                    if n in (1, 10) or (n and n % 60 == 0):  # 로그는 처음·10번째·그 뒤 60번마다만 (로그가 넘치지 않게)
                        log.warning("관제 보고 실패 (%s번째): %s — %s", n, short_url(r["url"]), r["msg"])
            except Exception:  # noqa: BLE001 — 보고 실패가 송출에 영향 없게
                self.last_at = time.time()
                log.exception("관제 보고 실패")
