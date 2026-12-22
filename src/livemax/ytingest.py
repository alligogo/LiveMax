"""유튜브 수신 서버(IP) 모음 (ytingest — 업로드 처리 ingest.py 와 별개) + 가장 적게 붙은 IP 로 붙기 (v2.19, DESIGN 11-G).

왜: 중계기가 켤 때 DNS 맨 앞 IP 하나를 쓰면 비슷한 시각에 켜진 라이브들이 한 IP 에 몰리고(실측 13개), 그 유튜브 수신 서버가
몇십 초 멈칫하면 몰린 라이브가 한꺼번에 밀린다 (11-12 00:30 KST 7개). v2.18 은 'DNS 가 지금 준 IP' 에 고르게 나눴지만
DNS 가 IP 를 2개만 주는 때가 있어 25/25 로 몰렸다. 그래서:

  - 1시간마다 DNS 가 준 IPv4 를 **모아 두고**(48시간 넘게 다시 안 보이면 버림), IP 마다 TLS 인사만 해 보고 닫아 살아 있는지 확인
    (스트림 키는 보내지 않음 — 유튜브 입장에선 브라우저가 한 번 접속했다 나간 정도).
  - 라이브가 붙을 때(처음·다시 접속 모두) **지금 연결이 가장 적은 IP** 로. 접속 때 TLS 인증서를 호스트 이름으로 확인하므로
    유튜브가 아닌 IP 에는 붙지 않는다. 라이브 1개 = 연결 1개는 그대로 — 어느 IP 에 붙느냐만 바뀐다.
  - 중계기(별도 프로세스)는 다시 접속할 때 run/ingest_load.json 을 읽어 가장 적게 붙은 IP 를 고른다.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import threading
import time
from pathlib import Path

from .paths import Paths

log = logging.getLogger("livemax.ytingest")

POOL_TTL_S = 48 * 3600   # DNS 에서 이만큼 다시 안 보이면 모음에서 뺀다
REFRESH_S = 3600         # DNS 다시 묻기·살아 있는지 확인 간격
RESERVE_S = 120          # 고른 뒤 중계기가 '붙었다' 고 알려 오기 전까지 그 IP 몫으로 셈 (부팅 때 줄줄이 켜도 몰리지 않게)
LOAD_WRITE_S = 10        # 중계기용 현재 분포 파일 갱신 간격
NEAR_MS = 15             # 가까운 IP: 가장 빠른 곳의 2배 이내 또는 이 값 이하 (v2.22 — 먼 IP 65ms 에서 시청자 영향 사건 두 번)
NEAR_X = 2.0
SITE_GAP_X, SITE_GAP_MS = 1.5, 1.0  # v2.23 지역 묶기: 왕복 시간을 정렬해 앞 IP 의 1.5배 + 1ms 를 넘으면 다른 지역
                                     # (11-14 02:23: 9ms 대 3곳이 같은 순간 18~27ms 로 — 같은 지역, 2.4ms 1곳은 멀쩡)
HEALTHY_X, HEALTHY_MS = 1.6, 5.0     # 지금 왕복이 기준의 1.6배·+5ms 를 넘으면 그 지역은 '막힘' (옮길 곳으로 안 고름)
TRACE_X, TRACE_MS = 2.0, 8.0         # E: 지금 왕복이 기준의 2배이면서 +8ms 넘게 15초 두 번 → 길 추적 저장
TRACE_COOLDOWN_S = 1800
PRIMARY_SHARE = 0.5      # 가장 빠른 지역 몫. v2.28 0.8 (11-14·11-17 막힘이 전부 다른 지역이라) → 1.0 0.5 (사용자 결정 12-17):
                         #   그 뒤 3주 동안 A 가 OVH 길 바뀜 3번 (11-30·12-11·12-17) — 12-11 은 A 한 IP 에 40개가 몰려 18개가 한꺼번에 밀림.
                         #   2ms 와 9ms 는 시청자에게 차이 없음 (12-17 65ms 로 3시간 보낸 라이브도 밀림 0) → 반반으로 한 번에 맞는 수를 줄임
RTT_HIST_S = 24 * 3600   # v2.28 '평소 왕복' = 이 기간에 잰 값 중 가장 작은 값 (막힌 순간에 잰 값이 평소가 되지 않게 — 11-17 9ms → 65ms 로 오염)
REBAL_OK_S = 1800        # v2.28 대피했던 지역이 이만큼 계속 정상이면 1분에 하나씩 되돌림
SICK_S = 1200            # v2.31 한 지역이 → 1.0 한 IP 가 이만큼 계속 크게 느리면 잠시 뺀다 (11-30 17:04 OVH 가 A 로 가는 길을 미국 쪽으로 —
                         #   65ms 로 하루 넘게, 그동안 △ 9건. 평소 왕복은 24시간 최솟값이라 하루가 지나서야 빠져나왔다)
AWAY_MIN_S = 600         # v2.32 먼 IP 로 대피한 라이브는 최소 이만큼 뒤에 되돌림 (중계기 자동 대피 쉬는 시간 10분 — 그 안에 돌아오면
                         #   다시 막혀도 못 피함. 12-06·07 은 36·50초 만에 돌아옴)
FAR_KEEP = 6             # v2.31 중계기 파일에 넣는 먼 IP 수 (가까운 지역이 하나뿐일 때 막히면 임시 대피처)
PROBE_S = 30             # v2.28 라이브가 없는 지역 → 1.0 라이브가 없는 가까운 IP 모두를 이 간격으로 접속 시간을 재서 상태를 안다
PROBE_WORKERS = 8        # 1.0 IP 여러 곳을 동시에 잼 (하나가 응답 없어도 3초 안에 끝나게)
MIN_IPS = 4              # 모음이 이보다 적으면 켜기 전에 넉넉히 모은다 (v2.20 — 업데이트 순간 DNS 가 1개만 줘서 50개가 한 IP 로 간 일)
BOOT_COOLDOWN_S = 600    # 넉넉히 모으기는 이 간격 안에 다시 안 함
DOH = ("https://dns.google/resolve?name={host}&type=A",            # 구글 공개 DNS (우리 서버 위치 기준으로 답함)
       "https://cloudflare-dns.com/dns-query?name={host}&type=A")  # 클라우드플레어


def ip_key(a: str) -> tuple:
    try:
        return tuple(int(x) for x in a.split("."))
    except ValueError:
        return (999,)


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos}, key=ip_key)


def _doh(host: str, timeout: float = 3.0) -> list[str]:
    """공개 DNS(HTTPS)에도 물어 IP 를 더 모은다 — 시스템 DNS 가 1~2개만 줄 때. 받은 IP 는 접속 때 인증서로 진짜 유튜브인지 확인된다."""
    import urllib.request

    out: set[str] = set()
    for url in DOH:
        try:
            req = urllib.request.Request(url.format(host=host), headers={"accept": "application/dns-json", "user-agent": "livemax"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
            out.update(a["data"] for a in d.get("Answer", []) if a.get("type") == 1 and a.get("data"))
        except Exception:  # noqa: BLE001 — 공개 DNS 가 안 되면 시스템 DNS 만으로
            continue
    return sorted(out, key=ip_key)


def rtmp_hello(sock, timeout: float = 4.0) -> bool:
    """RTMP 첫 인사 (C0+C1 → S0+S1): 방송을 받는 서버면 바로 S0(버전 3)+S1(1536바이트)을 돌려준다 (v2.28).
    TLS 인사만으로는 구글의 다른 서버(같은 인증서)와 구별이 안 돼서."""
    sock.settimeout(timeout)
    sock.sendall(b"\x03" + bytes(8) + os.urandom(1528))
    got = b""
    end = time.monotonic() + timeout
    while len(got) < 1537 and time.monotonic() < end:
        d = sock.recv(4096)
        if not d:
            break
        got += d
    return len(got) >= 1537 and got[0] == 3


def _tls_ok(ip: str, host: str, port: int, cafile: str | None = None, timeout: float = 5.0):
    """TLS 인사 (인증서는 호스트 이름으로 확인) + RTMP 첫 인사까지 해 보고 닫는다 → (TLS 성공, 왕복 ms, RTMP 성공).
    왕복 시간: TCP 접속에 걸린 시간 3번의 가운데 값 (ms) — 가깝고 빠른 IP 를 고르는 데 쓴다 (v2.22)."""
    try:
        ctx = ssl.create_default_context(cafile=cafile if cafile and os.path.exists(cafile) else None)
        rtts, rtmp = [], None
        for i in range(3):
            t0 = time.monotonic()
            with socket.create_connection((ip, port), timeout=timeout) as s:
                rtts.append((time.monotonic() - t0) * 1000)
                if i == 0:
                    with ctx.wrap_socket(s, server_hostname=host) as t:
                        try:
                            rtmp = rtmp_hello(t)
                        except (OSError, ssl.SSLError):
                            rtmp = False
        return True, round(sorted(rtts)[1], 1), rtmp
    except (OSError, ssl.SSLError):
        return False, None, None


def _tcp_rtt(ip: str, port: int, timeout: float = 3.0) -> float | None:
    """접속 시간 3번의 가운데 값 (ms) — 라이브가 없는 지역의 지금 상태 (v2.28)."""
    try:
        rtts = []
        for _ in range(3):
            t0 = time.monotonic()
            with socket.create_connection((ip, port), timeout=timeout):
                rtts.append((time.monotonic() - t0) * 1000)
        return round(sorted(rtts)[1], 1)
    except OSError:
        return None


def _norm(res) -> tuple[bool, float | None, bool | None]:
    """tls_ok 결과: (TLS 성공, 왕복 ms, RTMP 성공 또는 모름) — 예전 꼴(성공만 · 둘)도 받는다."""
    if isinstance(res, tuple):
        rtt = float(res[1]) if len(res) > 1 and res[1] is not None else None
        return bool(res[0]), rtt, (res[2] if len(res) > 2 else None)
    return bool(res), None, None



def _round_keep_total(d: dict[str, float]) -> dict[str, int]:
    """소수 몫을 정수로: 합계(반올림)는 지키고, 남는 1개씩은 소수점이 큰 쪽부터 (같으면 앞 지역 — 빠른 지역이 앞)."""
    base = {k: int(v) for k, v in d.items()}
    left = int(round(sum(d.values()))) - sum(base.values())
    for k in sorted(d, key=lambda k: -(d[k] - int(d[k])))[:max(0, left)]:
        base[k] += 1
    return base

class IngestPool:
    def __init__(self, paths: Paths, peers_fn=None, resolve=None, tls_ok=None, cafile: str | None = None, doh=None,
                 sleep=time.sleep, tracer=None, tcp_rtt=None, share: float = PRIMARY_SHARE):
        self.file = paths.state / "ingest_pool.json"        # 모음 (재시작해도 남김)
        self.load_file = paths.run_dir / "ingest_load.json"  # 중계기용 지금 분포
        self.peers_fn = peers_fn or (lambda: {})            # () -> {라이브 ID: 지금 붙은 IP}
        self._resolve = resolve or _resolve
        self._tls_ok = tls_ok or (lambda ip, host, port: _tls_ok(ip, host, port, cafile))
        self.lock = threading.Lock()
        self.hosts: dict[str, dict[str, dict]] = {}  # "host:port" → {IP: {"seen", "ok", "checked"}}
        self.reserved: dict[str, tuple[str, float]] = {}  # 라이브 ID → (고른 IP, 시각)
        self._doh = doh if doh is not None else _doh
        self._sleep = sleep
        self._boot_lock = threading.Lock()
        self._boot_at: dict[str, float] = {}
        self.rtt_now_fn = lambda: {}  # () -> {IP: 최근 15초 평균 왕복 ms} — 수집기가 끼워 넣는다 (중계기 실측)
        self.paths = paths
        self._tracer = tracer or _trace
        self._spike: dict[str, int] = {}
        self._traced_at: dict[str, float] = {}
        self.share = float(share)                       # 가장 빠른 지역 몫 (v2.28)
        self._tcp_rtt = tcp_rtt or _tcp_rtt
        self.probe: dict[str, tuple[float, float]] = {}  # IP → (잰 시각, 접속 ms) — 라이브 없는 지역 상태
        self._ok_since: dict[tuple[str, str], float] = {}  # (host:port, 지역 대표 IP) → 계속 정상이 된 시각
        self._sick: set[tuple[str, str]] = set()              # 1.0: (host:port, IP) — 20분 넘게 크게 느려 잠시 뺀 IP (v2.31 은 지역 단위)
        self._ip_ok_since: dict[tuple[str, str], float] = {}  # 1.0 (host:port, IP) → 계속 정상이 된 시각
        self._ip_bad_since: dict[tuple[str, str], float] = {}  # 1.0 (host:port, IP) → 계속 느려진 시각
        self._track_at = 0.0  # 1.0 마지막으로 IP 상태를 잰 시각 (잰 값이 최근 것인지 가르는 기준)
        self.rebal_reason = ""
        self._away_since: dict[str, float] = {}  # v2.32 라이브 → 먼 IP 에 있는 걸 처음 본 시각
        self._load()

    # ---------------------------------------------------------------- 확인 결과 적용 (v2.28)
    def _apply(self, key: str, res: dict, now: float) -> None:
        """TLS·RTMP 확인 결과를 모음에 넣는다 (잠금 안에서 부를 것).
        - 평소 왕복 = 최근 24시간 잰 값 중 가장 작은 값 (막힌 순간 값이 평소가 되지 않게)
        - RTMP 첫 인사에 답이 없으면 방송을 안 받는 서버 → 안 씀. 단 이번에 TLS 는 됐는데 RTMP 가 하나도 안 되면
          확인 방법이 잘못된 것으로 보고 RTMP 결과는 무시 (모두 빠져 한 IP 로 몰리는 일이 없게)"""
        pool = self.hosts.get(key, {})
        tls_ok = [ip for ip, r in res.items() if r[0]]
        rtmp_seen = [res[ip][2] for ip in tls_ok if res[ip][2] is not None]
        rtmp_ignored = len(rtmp_seen) >= 2 and not any(rtmp_seen)
        if rtmp_ignored:
            log.warning("유튜브 수신 서버 %d곳 모두 RTMP 첫 인사에 답이 없음 — 확인 방법 문제로 보고 TLS 결과만 씀", len(tls_ok))
        for ip, (ok, rtt, rtmp) in res.items():
            e = pool.get(ip)
            if e is None:
                continue
            good = ok and (rtmp is not False or rtmp_ignored)
            if ok and rtmp is False and not rtmp_ignored and e.get("rtmp", True):
                log.info("유튜브 수신 후보 %s — TLS 는 되지만 방송(RTMP) 인사에 답이 없음 → 안 씀", ip)
            if e.get("ok", True) != good and not (ok and rtmp is False):
                log.info("유튜브 수신 서버 %s %s", ip, "다시 정상" if good else "응답 없음 — 당분간 안 씀")
            e["ok"], e["checked"] = good, now
            if rtmp is not None and not rtmp_ignored:
                e["rtmp"] = bool(rtmp)
            if rtt is not None:
                hist = [h for h in (e.get("rtts") or []) if now - float(h[0]) < RTT_HIST_S] + [[now, rtt]]
                e["rtts"] = hist[-48:]
                e["rtt"] = min(float(h[1]) for h in e["rtts"])

    # ---------------------------------------------------------------- 저장
    def _load(self) -> None:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                self.hosts = {k: dict(v) for k, v in d.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.hosts), encoding="utf-8")
            tmp.replace(self.file)
        except OSError:
            log.debug("수신 IP 모음 저장 실패", exc_info=True)

    # ---------------------------------------------------------------- 모으기·확인
    def refresh(self, host: str, port: int, check: bool = True, now: float | None = None) -> None:
        now = time.time() if now is None else now
        key = f"{host}:{port}"
        try:
            fresh = self._resolve(host, port)
        except OSError:
            fresh = []
        try:
            used = self.load()
        except Exception:  # noqa: BLE001
            used = {}
        with self.lock:
            pool = self.hosts.setdefault(key, {})
            for ip in fresh:
                e = pool.setdefault(ip, {"seen": now, "ok": True, "checked": None})  # None = 아직 확인 안 함
                e["seen"] = now
            # v2.25: 라이브가 붙어 잘 가고 있는 IP 는 '본 것' 으로 친다 — DNS 가 48시간 안 알려 줬다고 빼지 않는다
            # (11-15: 8.7ms 로 16개를 보내던 IP 2곳이 모음에서 빠져 가까운 IP 가 4곳 → 2곳)
            for ip, n in used.items():
                e = pool.get(ip)
                if n and e is not None and e.get("ok", True):
                    e["seen"] = now
            for ip in [ip for ip, e in pool.items() if now - float(e.get("seen", 0)) > POOL_TTL_S]:
                del pool[ip]
            todo = [ip for ip, e in pool.items()
                    if check and (e.get("checked") is None or now - float(e["checked"]) >= REFRESH_S - 60)]
        res = {ip: _norm(self._tls_ok(ip, host, port)) for ip in todo}
        with self.lock:
            self._apply(key, res, now)
        with self.lock:
            self._save()

    def ensure(self, host: str, port: int) -> None:
        """모음이 MIN_IPS 보다 적으면 넉넉히 모은다: 시스템 DNS 를 몇 번 더 묻고 공개 DNS 에도 묻고, 새 IP 는 TLS 인사로 바로 확인.
        업데이트 직후 처음 고를 때 한 번 (몇 초) — 그 사이 다른 라이브는 기다렸다가 같은 결과를 쓴다."""
        key = f"{host}:{port}"
        if self._enough(host, port):
            return
        with self._boot_lock:
            if self._enough(host, port) or time.time() - self._boot_at.get(key, 0) < BOOT_COOLDOWN_S:
                return
            self._boot_at[key] = time.time()
            found: set[str] = set()
            for i in range(3):
                try:
                    found.update(self._resolve(host, port))
                except OSError:
                    pass
                if i < 2:
                    self._sleep(0.5)
            try:
                found.update(self._doh(host) or [])
            except Exception:  # noqa: BLE001
                pass
            now = time.time()
            with self.lock:
                pool = self.hosts.setdefault(key, {})
                new = [ip for ip in found if ip not in pool]
                for ip in found:
                    pool.setdefault(ip, {"seen": now, "ok": True, "checked": None})["seen"] = now
            if new:  # 새로 찾은 IP 는 바로 TLS 인사 (동시에, 몇 초 안에)
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=8) as ex:
                    res = dict(zip(new, ex.map(lambda ip: _norm(self._tls_ok(ip, host, port)), new)))
                with self.lock:
                    self._apply(key, res, now)
            with self.lock:
                self._save()
            log.info("유튜브 수신 IP 넉넉히 모음: %d곳 (새로 %d곳)", len(self.healthy(host, port)), len(new))

    def _enough(self, host: str, port: int) -> bool:
        """v2.25: '가깝고 빠른' IP 가 MIN_IPS 이상인가 (먼 IP 가 숫자만 채우고 있으면 부족한 것 — 그래야 다시 모은다)."""
        return len(self.healthy(host, port)) >= MIN_IPS and len(self.near(host, port)) >= MIN_IPS

    def rtt_of(self, host: str, port: int) -> dict[str, float]:
        with self.lock:
            pool = self.hosts.get(f"{host}:{port}", {})
            return {ip: float(e["rtt"]) for ip, e in pool.items() if e.get("ok", True) and e.get("rtt") is not None}

    def near(self, host: str, port: int) -> list[str]:
        """가깝고 빠른 IP 중 지금 쓰는 곳 — 1.0: 20분 넘게 크게 느려 잠시 뺀 IP 는 빼고 (모두 빠지면 그대로 다).
        12-17: '지역 A' 로 묶인 IP 6곳 중 5곳만 OVH 미국 우회 길(65ms), 74.125.197.134 는 2ms 그대로였는데 지역째 빼서 멀쩡한 IP 도 안 썼다."""
        raw = self.near_all(host, port)
        key = f"{host}:{port}"
        keep = [ip for ip in raw if (key, ip) not in self._sick]
        return keep or raw

    def near_all(self, host: str, port: int) -> list[str]:
        """가깝고 빠른 IP (v2.22): 가장 빠른 곳의 2배 이내 또는 15ms 이하. 왕복 시간을 아직 모르면 살아 있는 IP 전부.
        가까운 곳이 1곳뿐이어도 먼 곳으로 나누지 않는다 — 분산보다 가깝고 빠른 게 중요 (사용자 결정)."""
        ips = self.healthy(host, port)
        rtt = {ip: v for ip, v in self.rtt_of(host, port).items() if ip in ips}
        if not rtt:
            return ips
        best = min(rtt.values())
        lim = max(NEAR_MS, best * NEAR_X)
        return sorted((ip for ip, v in rtt.items() if v <= lim), key=lambda ip: (rtt[ip], ip_key(ip)))

    def sites(self, host: str, port: int) -> dict[str, int]:
        """IP → 지역 번호 (0 = 가장 빠른 지역). 왕복 시간을 정렬해 크게 벌어지는 곳에서 끊는다 (v2.23)."""
        rtt = self.rtt_of(host, port)
        out: dict[str, int] = {}
        sid, prev = -1, None
        for ip in sorted(rtt, key=lambda x: (rtt[x], ip_key(x))):
            if prev is None or rtt[ip] > prev * SITE_GAP_X + SITE_GAP_MS:
                sid += 1
            out[ip] = sid
            prev = rtt[ip]
        return out

    def site_label(self, host: str, port: int) -> dict[str, str]:
        """IP → '지역 A (2ms대)' 처럼 사람이 읽는 이름."""
        rtt, st = self.rtt_of(host, port), self.sites(host, port)
        first: dict[int, float] = {}
        for ip, sid in st.items():
            first[sid] = min(first.get(sid, 1e9), rtt[ip])
        return {ip: f"지역 {chr(65 + sid)} ({int(first[sid])}ms대)" for ip, sid in st.items()}

    def _measure_missing(self, host: str, port: int) -> None:
        """왕복 시간을 모르는 살아 있는 IP 를 바로 잰다 (처음 고를 때 — 동시에, 1초 안팎)."""
        key = f"{host}:{port}"
        with self.lock:
            miss = [ip for ip, e in self.hosts.get(key, {}).items() if e.get("ok", True) and e.get("rtt") is None]
        if not miss:
            return
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=8) as ex:
            res = dict(zip(miss, ex.map(lambda ip: _norm(self._tls_ok(ip, host, port)), miss)))
        now = time.time()
        with self.lock:
            self._apply(key, res, now)
            self._save()

    def weights(self, sids, sick=None) -> dict[int, float]:
        """지역 → 몫 (v2.28): 가장 빠른 지역(번호가 가장 작은 곳) share, 나머지 지역이 남은 몫을 똑같이. 지역 1곳이면 전부.
        sick (v2.31): 20분 넘게 크게 느린 지역 — 다른 지역이 하나라도 있으면 몫 0 (그 라이브들은 1분에 하나씩 옮겨 감)."""
        sids = sorted(set(sids))
        bad = sorted(set(sids) & set(sick or ()))
        good = [s for s in sids if s not in bad]
        if bad and good:
            w = self.weights(good)
            return {**w, **{s: 0.0 for s in bad}}
        if len(sids) <= 1:
            return {s: 1.0 for s in sids}
        return {s: round(self.share if i == 0 else (1 - self.share) / (len(sids) - 1), 6) for i, s in enumerate(sids)}

    def _reps(self, host: str, port: int) -> dict[int, str]:
        """지역 번호 → 그 지역 대표 IP (평소 왕복이 가장 짧은 곳). 지역 번호는 모음이 바뀌면 달라질 수 있어 상태는 대표 IP 로 기억."""
        st, base = self.sites(host, port), self.rtt_of(host, port)
        out: dict[int, str] = {}
        for ip, sid in st.items():
            if sid not in out or base.get(ip, 1e9) < base.get(out[sid], 1e9):
                out[sid] = ip
        return out

    def sick_ips(self, host: str, port: int) -> list[str]:
        """1.0: 20분 넘게 크게 느려 잠시 뺀 가까운 IP."""
        key = f"{host}:{port}"
        return [ip for ip in self.near_all(host, port) if (key, ip) in self._sick]

    def sick_sids(self, host: str, port: int) -> set[int]:
        """IP 가 모두 잠시 빠진 지역 (화면 표시용 — 몫 계산은 빠진 IP 를 빼고 남은 IP 로 하므로 따로 0 을 줄 필요 없음)."""
        key = f"{host}:{port}"
        st = self.sites(host, port)
        by: dict[int, list[str]] = {}
        for ip in self.near_all(host, port):
            by.setdefault(st.get(ip, 0), []).append(ip)
        if len(by) < 2:
            return set()
        return {sid for sid, ips in by.items() if all((key, ip) in self._sick for ip in ips)}

    def far(self, host: str, port: int) -> list[str]:
        """가까운 IP 가 아닌 살아 있는 IP (평소 왕복 순) — 가까운 지역이 하나뿐일 때 막히면 임시 대피처 (v2.31).
        1.0: 잠시 뺀 가까운 IP 는 대피처가 아님 (지금 느려서 뺀 곳)."""
        near, rtt = set(self.near_all(host, port)), self.rtt_of(host, port)
        return sorted((ip for ip in self.healthy(host, port) if ip not in near and ip in rtt), key=lambda ip: rtt[ip])[:FAR_KEEP]

    def now_rtt(self, now: float | None = None) -> dict[str, float]:
        """1.0: IP → 지금 왕복 ms — 라이브가 붙은 IP 는 중계기 실측(15초), 나머지는 직접 잰 접속 시간 (마지막 재기 기준 75초 안)."""
        now = (self._track_at or time.time()) if now is None else now
        try:
            cur = dict(self.rtt_now_fn() or {})
        except Exception:  # noqa: BLE001
            cur = {}
        for ip, (t, v) in list(self.probe.items()):
            if ip not in cur and v is not None and now - t < 2 * PROBE_S + 15:
                cur[ip] = v
        return cur

    def slow_now(self, host: str, port: int, now: float | None = None) -> set[str]:
        """1.0: 지금 잰 왕복이 평소의 1.6배·+5ms 를 넘는 IP (옮길 곳으로 안 고름). 모르면 느리다고 보지 않음."""
        cur, base = self.now_rtt(now), self.rtt_of(host, port)
        return {ip for ip, v in cur.items() if ip in base and v > max(base[ip] * HEALTHY_X, base[ip] + HEALTHY_MS)}

    def targets(self, host: str, port: int, cnt: dict | None = None) -> tuple[dict, dict, dict]:
        """(지역별 붙은 수, 지역별 목표 수, IP→지역) — 가까운 IP 기준."""
        cnt = self.load() if cnt is None else cnt
        near, st = self.near(host, port), self.sites(host, port)
        sload: dict[int, int] = {}
        for x in near:
            sload[st.get(x, 0)] = sload.get(st.get(x, 0), 0) + cnt.get(x, 0)
        total = sum(sload.values())
        w = self.weights(sload, self.sick_sids(host, port))
        return sload, {s: w[s] * total for s in sload}, st

    def should_move(self, ip: str | None) -> bool:
        """자정 재시작 때 이 IP 의 라이브를 덜 붐비는 IP 로 옮길까 (v2.20 — 업데이트 없이도 매일 밤 고르게).
        옮기면 이 IP 는 1 줄고 다른 곳은 1 늘므로, 차이가 2 이상일 때만."""
        if not ip:
            return False
        with self.lock:
            keys = [k for k, pool in self.hosts.items() if ip in pool]
        cnt = self.load()
        for key in keys:
            host, _, port = key.rpartition(":")
            near = self.near(host, int(port or 0))
            if near and ip not in near:  # 먼 IP · 잠시 뺀 느린 IP 에 붙어 있음 → 가까운 곳으로 (v2.22 · 1.0)
                return True
            slow = self.slow_now(host, int(port or 0))
            ok_near = [x for x in near if x not in slow]  # 1.0: 옮겨 갈 곳은 지금 왕복이 정상인 IP 만 (12-17 자정: 65ms IP 로 9개를 옮김)
            if ip in slow and any(x != ip for x in ok_near):  # 1.0: 지금 느린 IP → 정상 IP 로
                return True
            sload, tgt, st = self.targets(host, int(port or 0), cnt)
            mine = st.get(ip, 0)
            # v2.28 지역 몫: 내 지역이 목표보다 1 넘게 많고, 목표보다 1 넘게 모자란 지역(지금 정상인 IP 가 있는 곳)이 있으면
            if sload.get(mine, 0) - tgt.get(mine, 0) >= 1 and any(
                    tgt[s] - sload[s] >= 1 and any(st.get(x, 0) == s for x in ok_near) for s in sload if s != mine):
                return True
            same = [x for x in ok_near if x != ip and st.get(x, 0) == mine]
            if same and cnt.get(ip, 0) - min(cnt.get(x, 0) for x in same) >= 2:
                return True
        return False

    def healthy(self, host: str, port: int) -> list[str]:
        with self.lock:
            pool = self.hosts.get(f"{host}:{port}", {})
            return sorted((ip for ip, e in pool.items() if e.get("ok", True)), key=ip_key)

    # ---------------------------------------------------------------- 분포·고르기
    def load(self, now: float | None = None) -> dict[str, int]:
        """IP → 지금 붙어 있는(또는 막 고른) 라이브 수."""
        now = time.time() if now is None else now
        peers = dict(self.peers_fn() or {})
        cnt: dict[str, int] = {}
        with self.lock:
            for lid, (ip, t) in list(self.reserved.items()):
                if now - t > RESERVE_S:
                    del self.reserved[lid]
                elif lid not in peers:
                    peers[lid] = ip
        for ip in peers.values():
            if ip:
                cnt[ip] = cnt.get(ip, 0) + 1
        return cnt

    def pick(self, live_id: str, host: str, port: int, exclude: str | None = None) -> str | None:
        """가장 적게 붙은 살아 있는 IP. 같으면 라이브 번호로 돌려 가며 (늘 같은 IP 부터 차지 않게). 모음이 비면 None."""
        from .tls_relay import spread_index

        if not self.healthy(host, port):
            self.refresh(host, port, check=False)  # 처음: DNS 만 묻고 바로 (TLS 확인은 1시간 주기에서)
        self.ensure(host, port)  # 모음이 적으면 넉넉히 (v2.20)
        self._measure_missing(host, port)  # 왕복 시간 모르는 IP 를 바로 재고 (v2.22)
        near = self.near(host, port)
        ips = [ip for ip in near if ip != exclude] or near
        if not ips:
            return None
        slow = self.slow_now(host, port)  # 1.0: 지금 왕복이 크게 느린 IP 는 고르지 않음 (모두 느리면 그대로)
        ips = [ip for ip in ips if ip not in slow] or ips
        rtt = self.rtt_of(host, port)
        cnt = self.load()
        cnt.pop(None, None)
        if live_id in self.peers_fn():  # 다시 고르는 라이브 자신의 몫은 빼고 센다
            cur = self.peers_fn()[live_id]
            if cur in cnt:
                cnt[cur] -= 1
        st = self.sites(host, port)
        if len({st.get(ip, 0) for ip in ips}) > 1:  # 지역 먼저: 목표 몫(v2.28 가장 빠른 지역 80%)보다 가장 모자란 지역
            sload: dict[int, int] = {}
            for x in ips:
                sload[st.get(x, 0)] = sload.get(st.get(x, 0), 0) + cnt.get(x, 0)
            w = self.weights(sload, self.sick_sids(host, port))
            n = sum(sload.values()) + 1
            best = max(sload, key=lambda s: (round(w[s] * n - sload[s], 6), -s))
            ips = [ip for ip in ips if st.get(ip, 0) == best]
        low = min(cnt.get(ip, 0) for ip in ips)
        ties = [ip for ip in ips if cnt.get(ip, 0) == low]
        if rtt:  # 같으면 더 빠른 곳 (왕복 시간 차이 1ms 안은 같은 걸로 보고 라이브 번호로 돌림)
            fastest = min(rtt.get(ip, 1e9) for ip in ties)
            ties = [ip for ip in ties if rtt.get(ip, 1e9) <= fastest + 1.0]
        ip = ties[spread_index(live_id) % len(ties)]
        with self.lock:
            self.reserved[live_id] = (ip, time.time())
        self.write_load()
        return ip

    def write_load(self, now: float | None = None) -> None:
        """중계기(별도 프로세스)가 다시 접속할 때 읽는 지금 분포."""
        cnt = self.load()
        try:
            now_rtt = dict(self.rtt_now_fn() or {})
        except Exception:  # noqa: BLE001
            now_rtt = {}
        with self.lock:
            keys = list(self.hosts)
        now = time.time() if now is None else now
        for ip, (t, v) in list(self.probe.items()):  # 라이브가 없는 IP 는 직접 잰 접속 시간으로 (v2.28)
            if ip not in now_rtt and now - t < 2 * PROBE_S + 15:
                now_rtt[ip] = v
        d = {"ts": now, "hosts": {}}
        for key in keys:
            host, _, port = key.rpartition(":")
            ips = self.near(host, int(port or 0))
            far = self.far(host, int(port or 0))
            st = self.sites(host, int(port or 0))
            base = self.rtt_of(host, int(port or 0))
            sick = self.sick_sids(host, int(port or 0))
            d["hosts"][key] = {"ips": ips, "far": far, "load": {ip: cnt.get(ip, 0) for ip in ips + far},
                               "site": {ip: st.get(ip, 0) for ip in ips + far},
                               "weight": {str(s): w for s, w in self.weights({st.get(ip, 0) for ip in ips}, sick).items()},
                               "rtt_base": {ip: base[ip] for ip in ips + far if ip in base},
                               "rtt_now": {ip: now_rtt[ip] for ip in ips + far if ip in now_rtt}}
        try:
            self.load_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.load_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(d), encoding="utf-8")
            tmp.replace(self.load_file)
        except OSError:
            pass

    def summary(self) -> dict:
        """서버 박스용: 쓸 수 있는 IP 수 · IP 별 붙은 수 · 한 곳 최대."""
        cnt = self.load()
        with self.lock:
            keys = list(self.hosts)
        ips: set[str] = set()
        near: set[str] = set()
        sick_ips: set[str] = set()
        rtt: dict[str, float] = {}
        for key in keys:
            host, _, port = key.rpartition(":")
            ips.update(self.healthy(host, int(port or 0)))
            near.update(self.near_all(host, int(port or 0)))
            sick_ips.update(self.sick_ips(host, int(port or 0)))
            rtt.update(self.rtt_of(host, int(port or 0)))
        used = {ip: n for ip, n in cnt.items() if ip}
        total, mx = sum(used.values()), max(used.values()) if used else 0
        # 심하게 몰림 (v2.21): 유튜브가 준 IP 로 고르게 나눈 수보다 눈에 띄게 많을 때만. IP 가 적은 건 유튜브가 정하는 일이라 경고 안 함
        site_of: dict[str, str] = {}
        sload: dict[str, int] = {}
        starget_f: dict[str, float] = {}
        sick: set[str] = set()
        for key in keys:
            host, _, port = key.rpartition(":")
            lab = self.site_label(host, int(port or 0))
            site_of.update(lab)
            sl, tg, st = self.targets(host, int(port or 0), cnt)
            names = {st.get(ip, 0): lab.get(ip) or f"지역 {chr(65 + st.get(ip, 0))}" for ip in self.near(host, int(port or 0))}
            for sid, n in sl.items():
                nm = names.get(sid, f"지역 {chr(65 + sid)}")
                sload[nm] = sload.get(nm, 0) + n
                starget_f[nm] = starget_f.get(nm, 0.0) + float(tg[sid])
            # 1.0: IP 가 모두 잠시 빠진 지역 — 남은 라이브 수(1분에 하나씩 비우는 중) · 목표 0 으로 보여 줌
            for sid in self.sick_sids(host, int(port or 0)):
                ips_s = [ip for ip in self.near_all(host, int(port or 0)) if st.get(ip, 0) == sid]
                nm = lab.get(ips_s[0]) if ips_s else f"지역 {chr(65 + sid)}"
                sick.add(nm)
                sload[nm] = sload.get(nm, 0) + sum(cnt.get(ip, 0) for ip in ips_s)
                starget_f.setdefault(nm, 0.0)
        # 1.0.4: 목표는 합이 실제 라이브 수가 되게 반올림 (라이브 1개 = 0.5 · 0.5 를 각각 반올림하면 '목표 0 · 0' 이었음)
        starget = _round_keep_total(starget_f)
        # 몰림 판정은 지역 단위 · 목표 몫 기준 (v2.28 — 가장 빠른 지역 80% 는 몰림이 아님): 지역이 1곳이면 판정 안 함
        over = {k: n - starget.get(k, 0) for k, n in sload.items()}
        worst = max(over, key=over.get) if over else None
        fair = starget.get(worst, 0) if worst else 0
        smax = sload.get(worst, 0) if worst else 0
        # v2.31: 느려서 잠시 뺀 지역은 1분에 하나씩 비우는 중 — 몰림 경고 안 함
        crowded = bool(total) and len(sload) >= 2 and worst is not None and worst not in sick and over[worst] > max(3, -(-fair // 4))
        return {"ips": len(ips), "near": len(near), "used": len(used), "load": dict(sorted(used.items(), key=lambda x: -x[1])),
                "max": mx, "total": total, "fair": fair, "crowded": crowded,
                "far_used": sum(n for ip, n in used.items() if near and ip in ips and ip not in near), "rtt": rtt,
                "site_of": site_of, "site_load": sload, "site_max": smax, "site_target": starget,
                "crowded_site": worst if crowded else None, "share": self.share, "site_sick": sorted(sick),
                "ip_sick": sorted(sick_ips, key=ip_key), "sick_used": sum(n for ip, n in used.items() if ip in sick_ips)}

    def check_spikes(self, now: float | None = None) -> list[str]:
        """E (v2.23): 어떤 IP 의 지금 왕복이 기준의 2배이면서 +8ms 넘게 두 번 이어지면 그 길을 추적해 저장 (30분에 한 번).
        비교용으로 멀쩡한 다른 지역 IP 도 같이 — 막힌 곳이 OVH 안·중간 통신사·구글 입구 중 어디인지 가린다. 추적은 따로 돌아 송출과 무관."""
        now = time.time() if now is None else now
        try:
            cur = dict(self.rtt_now_fn() or {})
        except Exception:  # noqa: BLE001
            return []
        started = []
        with self.lock:
            keys = list(self.hosts)
        for key in keys:
            host, _, port = key.rpartition(":")
            base = self.rtt_of(host, int(port or 0))
            st = self.sites(host, int(port or 0))
            for ip, b in base.items():
                v = cur.get(ip)
                bad = v is not None and v >= max(b * TRACE_X, b + TRACE_MS)
                self._spike[ip] = self._spike.get(ip, 0) + 1 if bad else 0
                if self._spike[ip] >= 2 and now - self._traced_at.get(ip, 0) >= TRACE_COOLDOWN_S:
                    self._traced_at[ip] = now
                    ok = [x for x in base if st.get(x) != st.get(ip) and not (cur.get(x) and cur[x] >= max(base[x] * TRACE_X, base[x] + TRACE_MS))]
                    ref = min(ok, key=lambda x: base[x]) if ok else None
                    threading.Thread(target=self._trace_job, args=(ip, b, v, ref, base.get(ref) if ref else None),
                                     name=f"trace-{ip}", daemon=True).start()
                    started.append(ip)
        return started

    def _trace_job(self, ip: str, base: float, now_ms: float, ref: str | None, ref_base: float | None) -> None:
        from . import db

        t = time.time()
        texts = [f"# 막힌 곳 후보 {ip}: 평소 {base}ms → 지금 {now_ms}ms\n{self._tracer(ip)}"]
        if ref:
            texts.append(f"# 비교 (멀쩡한 다른 지역) {ref}: 평소 {ref_base}ms\n{self._tracer(ref)}")
        try:
            with db.session(self.paths.db) as c:
                c.execute("INSERT INTO traces(ts, ip, rtt_base, rtt_now, text) VALUES (?,?,?,?,?)",
                          (t, ip, base, now_ms, "\n\n".join(texts)[:20000]))
                c.execute("DELETE FROM traces WHERE ts < ?", (t - 11 * 86400,))
            log.warning("유튜브 수신 %s 왕복 %sms → %sms — 길 추적 저장", ip, base, now_ms)
        except Exception:  # noqa: BLE001
            log.exception("길 추적 저장 실패")

    # ---------------------------------------------------------------- 지역 상태 · 되돌리기 (v2.28)
    def _probe_many(self, ips: list[str], port: int, now: float) -> None:
        """1.0: 접속 시간을 여러 IP 에 동시에 잰다 (응답 없는 IP 가 있어도 몇 초 안에 끝나게)."""
        if not ips:
            return
        if len(ips) == 1:
            self.probe[ips[0]] = (now, self._tcp_rtt(ips[0], port))
            return
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(ips))) as ex:
            for ip, v in zip(ips, ex.map(lambda x: self._tcp_rtt(x, port), ips)):
                self.probe[ip] = (now, v)

    def track_sites(self, now: float | None = None) -> None:
        """IP 마다 지금 정상인지 (1.0 — v2.31 은 지역 단위): 라이브가 붙은 IP 는 중계기 실측(15초), 라이브가 없는 가까운 IP 는
        모두 PROBE_S 마다 접속 시간을 직접 잰다. 20분 넘게 계속 크게 느린 IP 는 잠시 빼고(그 IP 의 라이브는 1분에 하나씩 옮김),
        30분 넘게 정상이면 다시 쓴다. 지역은 '30분 넘게 정상' 만 기억 (되돌리기 조건).
        먼 IP 중 가장 빠른 곳도 재 둔다 — 가까운 지역이 하나뿐일 때 막히면 임시 대피처로 (v2.31)."""
        now = time.time() if now is None else now
        self._track_at = now
        try:
            cur = dict(self.rtt_now_fn() or {})
        except Exception:  # noqa: BLE001
            cur = {}
        with self.lock:
            keys = list(self.hosts)
        for key in keys:
            host, _, port = key.rpartition(":")
            port_i = int(port or 0)
            raw, base = self.near_all(host, port_i), self.rtt_of(host, port_i)
            fars = self.far(host, port_i)
            due = [ip for ip in raw + fars[:1] if ip not in cur and now - self.probe.get(ip, (0.0, None))[0] >= PROBE_S]
            self._probe_many(due, port_i, now)
            vals: dict[str, float] = {}
            for ip in raw:
                v = cur.get(ip)
                if v is None:
                    t, pv = self.probe.get(ip, (0.0, None))
                    v = pv if pv is not None and now - t < 2 * PROBE_S + 15 else None
                if v is not None:
                    vals[ip] = v

            def good(ip: str) -> bool:
                b = base.get(ip, vals[ip])
                return vals[ip] <= max(b * HEALTHY_X, b + HEALTHY_MS)

            labels = None
            for ip in vals:
                k = (key, ip)
                if good(ip):
                    self._ip_ok_since.setdefault(k, now)
                    self._ip_bad_since.pop(k, None)
                    if k in self._sick and now - self._ip_ok_since[k] >= REBAL_OK_S:
                        self._sick.discard(k)
                        labels = labels or self.site_label(host, port_i)
                        log.warning("유튜브 수신 IP %s (%s) 다시 정상 30분 — 다시 씀", ip, labels.get(ip, ""))
                else:
                    self._ip_ok_since.pop(k, None)
                    self._ip_bad_since.setdefault(k, now)
                    if k not in self._sick and now - self._ip_bad_since[k] >= SICK_S:
                        self._sick.add(k)
                        labels = labels or self.site_label(host, port_i)
                        log.warning("유튜브 수신 IP %s (%s) 가 %d분 넘게 크게 느림 (지금 %sms · 평소 %sms) — 잠시 빼고 그 IP 의 라이브는 "
                                    "1분에 하나씩 옮김", ip, labels.get(ip, ""), SICK_S // 60, round(vals[ip], 1), base.get(ip))
            # 지역 '30분 넘게 정상' (되돌리기 조건): 지금 쓰는 IP 중 잰 곳이 모두 정상. IP 가 모두 빠진 지역은 그 IP 들로 —
            # 그래야 IP 들이 30분 정상으로 돌아오는 순간 지역도 30분 정상 (다시 30분 기다리지 않음)
            near, st, reps = set(self.near(host, port_i)), self.sites(host, port_i), self._reps(host, port_i)
            for sid in sorted({st.get(ip, 0) for ip in raw}):
                ips = [ip for ip in raw if st.get(ip, 0) == sid and ip in near] or [ip for ip in raw if st.get(ip, 0) == sid]
                seen = [ip for ip in ips if ip in vals]
                k = (key, reps.get(sid, ips[0]))
                if seen and all(good(ip) for ip in seen):
                    self._ok_since.setdefault(k, now)
                elif seen:
                    self._ok_since.pop(k, None)

    def rebalance_pick(self, now: float | None = None) -> str | None:
        """대피 뒤 되돌리기 (v2.28): 목표보다 2개 넘게 많은 지역의 라이브 하나 — 모자란 지역이 30분 넘게 정상일 때만.
        관리 프로그램이 1분에 한 번 불러 그 라이브를 '계획된 옮김' 으로 보낸다 (공백 0.3초 안팎)."""
        now = time.time() if now is None else now
        peers = dict(self.peers_fn() or {})
        with self.lock:
            keys = list(self.hosts)
        for key in keys:
            host, _, port = key.rpartition(":")
            sload, tgt, st = self.targets(host, int(port or 0))
            reps = self._reps(host, int(port or 0))
            okd = {s: now - self._ok_since.get((key, reps.get(s, "")), now) for s in sload}
            near = set(self.near(host, int(port or 0)))
            with self.lock:
                pool = set(self.hosts.get(key, {}))
            # 1.0: 20분 넘게 크게 느려 잠시 뺀 IP 의 라이브 — 정상 지역(30분 넘게)이 있으면 1분에 하나씩, 가장 붐비는 IP 부터
            sick = {ip for k, ip in self._sick if k == key} - near
            on_sick = [lid for lid, ip in peers.items() if ip in sick]
            if on_sick and any(okd[s] >= REBAL_OK_S for s in sload):
                cnt = self.load()
                self.rebal_reason = "20분 넘게 크게 느린 IP 에서 정상인 IP 로"
                return max(sorted(on_sick), key=lambda lid: cnt.get(peers[lid], 0))
            # v2.31: 막혀서 먼 IP 로 임시 대피한 라이브 — 가까운 지역이 30분 넘게 정상이면 먼저 되돌린다
            # v2.32: 단, 먼 IP 에 간 지 10분(AWAY_MIN_S)이 지난 라이브만 (언제 갔는지는 1분마다 보며 기억)
            away_now = {lid for lid, ip in peers.items() if ip and ip in pool and ip not in near and ip not in sick}
            for lid in list(self._away_since):
                if lid not in away_now and (lid not in peers or peers.get(lid) in pool):
                    self._away_since.pop(lid, None)
            for lid in away_now:
                self._away_since.setdefault(lid, now)
            if any(okd[s] >= REBAL_OK_S and tgt.get(s, 0) > 0 for s in sload):
                away = sorted(lid for lid in away_now if now - self._away_since[lid] >= AWAY_MIN_S)
                if away:
                    self.rebal_reason = "먼 지역으로 임시 대피했던 라이브를 가까운 지역으로 (가까운 지역이 30분 넘게 정상)"
                    return away[0]
            under = [s for s in sload if tgt[s] - sload[s] >= 1 and okd[s] >= REBAL_OK_S]
            over = [s for s in sload if sload[s] - tgt[s] >= (1 if tgt[s] <= 0 else 2)]  # 잠시 뺀 지역은 하나까지 다
            if not under or not over:
                continue
            src = max(over, key=lambda s: sload[s] - tgt[s])
            cnt = self.load()
            cands = [lid for lid, ip in peers.items() if ip and st.get(ip) == src and ip in near]
            if cands:  # 가장 붐비는 IP 의 라이브부터
                self.rebal_reason = ("20분 넘게 크게 느린 지역에서 정상인 지역으로" if tgt[src] <= 0
                                     else "목표 몫이 모자란 지역으로 (대피했던 지역이 30분 넘게 정상)")
                return max(sorted(cands), key=lambda lid: cnt.get(peers[lid], 0))
        return None

    def run(self, stop: threading.Event) -> None:
        last = 0.0
        while not stop.wait(LOAD_WRITE_S):
            try:
                now = time.time()
                if now - last >= REFRESH_S:
                    last = now
                    with self.lock:
                        keys = list(self.hosts)
                    for key in keys:
                        host, _, port = key.rpartition(":")
                        self.refresh(host, int(port or 0))
                        self.ensure(host, int(port or 0))
                self.track_sites()
                self.write_load()
                self.check_spikes()
            except Exception:  # noqa: BLE001 — 모음 갱신 실패가 송출을 막지 않게
                log.exception("수신 IP 모음 갱신 실패")


def _healthy_ip(e: dict, ip: str) -> bool:
    b, v = (e.get("rtt_base") or {}).get(ip), (e.get("rtt_now") or {}).get(ip)
    return b is None or v is None or v <= max(b * HEALTHY_X, b + HEALTHY_MS)


def pick_from_file(load_file: str | Path, host: str, port: int, current: str | None,
                   avoid_site: bool = False, healthy_only: bool = False, far: bool = False,
                   same_site: bool = False) -> str | None:
    """중계기(별도 프로세스) 쪽: 다시 접속·옮길 때 분포 파일에서 고른다 (지금 IP 제외).
    avoid_site: 지금 IP 와 다른 지역만 (v2.23 — 막힌 지역을 건너뜀). healthy_only: 지금 왕복이 정상인 지역만 (다 느리면 None).
    덜 붐비는 지역 → 그 안에서 가장 적게 붙은 IP → 더 빠른 IP."""
    try:
        d = json.loads(Path(load_file).read_text(encoding="utf-8"))
        e = d["hosts"][f"{host}:{port}"]
        ips, load = list(e.get("ips") or []), dict(e.get("load") or {})
    except (OSError, ValueError, KeyError, TypeError):
        return None
    site = dict(e.get("site") or {})
    if current in load:
        load[current] = max(0, int(load[current]) - 1)
    if far:  # v2.31 가까운 다른 지역이 없을 때: 먼 IP 중 지금 정상인 곳 (임시 대피 — 회복되면 1분에 하나씩 되돌림)
        cand = [ip for ip in (e.get("far") or []) if ip != current]
        if healthy_only:
            cand = [ip for ip in cand if (e.get("rtt_now") or {}).get(ip) is not None and _healthy_ip(e, ip)]
        base = dict(e.get("rtt_base") or {})
        return min(cand, key=lambda ip: (int(load.get(ip, 0)), base.get(ip, 1e9), ip_key(ip))) if cand else None
    if same_site:  # v2.32 혼자 밀릴 때: 같은 지역의 다른 IP 중 지금 왕복을 잰 값이 정상인 곳 (그 지역 자체는 멀쩡 = 연결 하나 문제)
        cand = [ip for ip in ips if ip != current and current in site and site.get(ip) == site[current]
                and (e.get("rtt_now") or {}).get(ip) is not None and _healthy_ip(e, ip)]
        base = dict(e.get("rtt_base") or {})
        return min(cand, key=lambda ip: (int(load.get(ip, 0)), base.get(ip, 1e9), ip_key(ip))) if cand else None
    cand = [ip for ip in ips if ip != current]
    if avoid_site and current in site:
        cand = [ip for ip in cand if site.get(ip) != site[current]]
    if healthy_only:
        cand = [ip for ip in cand if _healthy_ip(e, ip)]
    else:  # 1.0: 계획된 옮김·다시 접속도 지금 왕복이 정상인 IP 를 먼저 (모두 느리면 그대로 — 12-17 자정 65ms IP 로 옮김)
        cand = [ip for ip in cand if _healthy_ip(e, ip)] or cand
    if not cand:
        return None
    sload: dict = {}
    for ip in ips:
        sload[site.get(ip, 0)] = sload.get(site.get(ip, 0), 0) + int(load.get(ip, 0))
    base = dict(e.get("rtt_base") or {})
    wt = {int(k): float(v) for k, v in (e.get("weight") or {}).items()}  # v2.28 지역 몫 (없으면 똑같이)
    n = sum(sload.values()) + 1

    def short(ip) -> float:  # 목표보다 모자란 정도 (클수록 먼저)
        s = site.get(ip, 0)
        return wt.get(s, 1.0 / max(1, len(sload))) * n - sload.get(s, 0)
    return min(cand, key=lambda ip: (-round(short(ip), 6), int(load.get(ip, 0)), base.get(ip, 1e9), ip_key(ip)))


def _trace(ip: str) -> str:
    """mtr(TCP 443) 보고서 — 홉마다 손실·왕복. 없으면 tracepath. 실패하면 이유만."""
    import shutil
    import subprocess

    for cmd in (["mtr", "-n", "-r", "-c", "10", "-T", "-P", "443", "-Z", "1", ip], ["tracepath", "-n", "-m", "20", ip]):
        if shutil.which(cmd[0]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                return (r.stdout or r.stderr).strip()[:8000]
            except Exception as e:  # noqa: BLE001
                return f"{cmd[0]} 실패: {e}"
    return "길 추적 도구 없음 (mtr·tracepath)"
