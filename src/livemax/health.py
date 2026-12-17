"""건강검진 (v2.19, DESIGN 11-G) — 매일 아침 지난 24시간을 '시청자 경험' 기준으로 판정해 10일 보관.

판정 기준은 우리 서버 숫자가 아니라 **시청자가 끊김·무음을 겪었을 가능성**:
  ✗ 시청자 영향  — 밀림 crit_s(기본 8초) 이상 · 유튜브 재접속 공백 3초 이상 · 소리 없음 · 입력 없음 10초 이상 · 송출 중단
  △ 기록        — 밀림 warn_s(기본 5초) 이상 · 재접속 공백 1~3초 · 중계기 멈춤 3초 이상
                   (1.0 부터 그날 판정은 ✓ — 시청자가 못 느낄 만한 것이라 알림 없이 기록만, 고칠 참고용)
  ✓ 내부 처리    — 그보다 짧은 것 (기록만, 최적화 참고)
  · 우리가 한 일 — 업데이트·재부팅 직후 5분, 일일 재시작 직후 90초 (판정에서 뺌)
기준 초는 유튜브 '나쁨' 기록과 맞춰 가며 조정 (11-11 19:27 LIVE 5: 9.4초 밀림 → 유튜브 '나쁨').

원인 칸 — 고칠 수 있는 것과 없는 것을 가른다:
  우리 프로그램 (소리 없음·입력 없음·중계기 멈춤·서버 처리 지연) → 몇 초든 고칠 대상
  회선 (여러 유튜브 IP 의 라이브가 같은 순간) · 유튜브 IP (같은 IP 의 라이브만) → 기록, IP 분산으로 피해 줄이기
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import __version__, db

log = logging.getLogger("livemax.health")
KST = timezone(timedelta(hours=9))
KEEP_DAYS = 10
DEFAULTS = {"time_kst": "07:00", "notify_mode": "problem", "warn_s": 5, "crit_s": 8}  # 1.0: 아침 알림은 ✗ 있을 때만 (설정에서 매일로)
OURS_BOOT_S, OURS_RESTART_S, CLUSTER_S = 300, 90, 90
SPIKE_X, SPIKE_MS = 2.0, 8.0  # v2.31 '왕복이 튐' = 평소의 2배 이상이면서 +8ms 이상 (길 추적 기준과 같음)
DRAIN_GAP_S, DRAIN_MIN_N, DRAIN_MIN_LIVES = 180, 10, 5  # v2.30 서버 정리: 같은 IP 짧은 재연결이 3분 안 간격으로 10번·라이브 5개 이상


def cfg(settings: dict) -> dict:
    return {**DEFAULTS, **(settings.get("health") or {})}


def _sev(r, warn_s: float, crit_s: float) -> str:
    k, sec, mx = r["kind"], float(r["sec"] or 0), float(r["max_delay"] or 0)
    if k == "slow":
        return "bad" if mx >= crit_s else "warn" if mx >= warn_s else "minor"
    if k == "reconnect":
        return "bad" if sec >= 3 else "warn" if sec >= 1 else "minor"
    if k in ("no_audio", "no_video", "down"):
        return "bad"
    if k == "ffmpeg_exit":  # 예상 밖 종료 = 우리 프로그램 문제 — 짧아도 고칠 대상이라 최소 △ (v2.22)
        return "bad" if sec >= crit_s else "warn"
    if k == "no_input":
        return "bad" if sec >= 10 else "warn"
    if k == "stall":
        return "bad" if sec >= crit_s else "warn" if sec >= 3 else "minor"
    return "minor"


def compute(conn, settings: dict, end: float, version: str = "", names: dict | None = None,
            ingest: dict | None = None, span: float = 86400.0) -> dict:
    hc = cfg(settings)
    warn_s, crit_s = float(hc["warn_s"]), float(hc["crit_s"])
    start = end - span
    names = names or {}
    site_of = dict((ingest or {}).get("site_of") or {})
    rows = [dict(r) for r in conn.execute(
        "SELECT ts, live_id, kind, sec, max_delay, peer, where_, note FROM incidents WHERE ts >= ? AND ts < ? ORDER BY ts",
        (start - OURS_BOOT_S, end)).fetchall()]
    boots = [r["ts"] for r in rows if r["kind"] == "boot"]
    planned: dict[str, list[float]] = {}
    for r in rows:
        if r["kind"] == "planned_restart" and r["live_id"]:
            planned.setdefault(r["live_id"], []).append(r["ts"])
    handoffs = [float(r["sec"] or 0) for r in rows if r["ts"] >= start and r["kind"] == "handoff"]
    evs = [r for r in rows if r["ts"] >= start and r["kind"] not in ("boot", "planned_restart", "handoff")]

    def ours(r) -> bool:
        return (any(0 <= r["ts"] - b <= OURS_BOOT_S for b in boots)
                or any(0 <= r["ts"] - t <= OURS_RESTART_S for t in planned.get(r["live_id"] or "", [])))

    for r in evs:
        r["sev"] = "ours" if (r["kind"] == "ip_move" or ours(r)) else _sev(r, warn_s, crit_s)
    net = [r for r in evs if r["kind"] in ("slow", "reconnect") and r["sev"] != "ours"]
    # v2.31: 같은 순간 '두 지역 이상' 의 왕복이 같이 튀었나 (수집기 per_ip) — 그러면 갈라지기 전 OVH 쪽 공통 구간
    # (11-30 17:04: A·B 가 같은 순간 65~68ms — OVH 경로 변경. 밀린 라이브는 A 쪽만이라 '지역 A 경로 혼잡' 으로 적혔다)
    nm = [dict(r) for r in conn.execute("SELECT ts, retrans_pct, rtt_avg, per_ip FROM net_metrics WHERE ts >= ? AND ts < ? ORDER BY ts",
                                        (start - CLUSTER_S, end + CLUSTER_S)).fetchall()]
    ip_samples: list[tuple[float, dict]] = []
    for x in nm:
        try:
            ip_samples.append((float(x["ts"]), {ip: float(a) for ip, (_n, a) in json.loads(x["per_ip"] or "{}").items()}))
        except (ValueError, TypeError):
            pass
    base_rtt = {ip: float(v) for ip, v in ((ingest or {}).get("rtt") or {}).items() if v}
    for _t, d in ip_samples:  # 모르는 IP 는 이 기간 가장 짧은 값을 평소로
        for ip, a in d.items():
            if ip not in (ingest or {}).get("rtt", {}):
                base_rtt[ip] = min(base_rtt.get(ip, a), a)

    def both_sites(ts: float) -> set:
        """같은 수집 순간에 왕복이 튄 지역들 (두 곳 이상인 순간이 있으면 그 지역들, 없으면 빈 집합)."""
        out: set = set()
        for t, d in ip_samples:
            if abs(t - ts) > CLUSTER_S:
                continue
            hit = {site_of.get(ip, ip) for ip, a in d.items()
                   if ip in base_rtt and a >= max(base_rtt[ip] * SPIKE_X, base_rtt[ip] + SPIKE_MS)}
            if len(hit) >= 2:
                out |= hit
        return out
    for r in evs:
        k = r["kind"]
        if k in ("no_audio", "no_video", "no_input", "stall", "ffmpeg_exit") or (k == "slow" and r.get("where_") == "server"):
            r["cause"] = "우리 프로그램"
        elif k == "down":
            r["cause"] = "송출 중단"
        elif k in ("slow", "reconnect"):
            near = [x for x in net if abs(x["ts"] - r["ts"]) <= CLUSTER_S]
            lives = {x["live_id"] for x in near}
            # v2.23: 지역 단위 (11-14 02:23: IP 3곳이었지만 같은 9ms 지역 — '여러 IP 동시 = 회선' 은 틀린 분류였다)
            per_site: dict = {}
            for x in near:
                if x["peer"]:
                    per_site.setdefault(site_of.get(x["peer"], x["peer"]), set()).add(x["live_id"])
            here = site_of.get(r["peer"], f"IP {r['peer']}") if r["peer"] else "유튜브·경로"
            # v2.24: '회선' 은 두 지역 이상이 각각 3개 넘게 같이 막혔을 때만 (한쪽에 작은 밀림 하나 섞인 건 그 지역 문제)
            # v2.32: 두 번째 지역에서도 라이브가 실제로 밀렸을 때만 — 12-11 18:14 는 A 만 막혔는데, A 에서 밀린 영상을 들고 B 로 대피한
            # 연결이 처음 몇 초 몰아 보내며 그 IP 왕복을 부풀려 'B 도 튐' 으로 셌다 (11-30 은 B 도 1개 밀림 → 그대로)
            slow_sites = {site_of.get(x["peer"], x["peer"]) for x in near if x["kind"] == "slow" and x["peer"]}
            if k == "slow" and len(both_sites(r["ts"]) & slow_sites) >= 2:
                r["cause"] = "OVH 쪽 공통 구간 (두 지역 동시)"
            elif len(lives) >= 3 and sum(1 for v in per_site.values() if len(v) >= 3) >= 2:
                r["cause"] = "회선 (여러 지역 동시)"
            elif len(lives) >= 3 and k == "reconnect" and not any(x["kind"] == "slow" for x in near):
                r["cause"] = f"유튜브 {here} 서버가 연결을 끊음"  # v2.29: 밀림 없이 다시 붙기만 — 유튜브 쪽 연결 정리 (11-18 06:23)
            elif len(lives) >= 3:
                r["cause"] = f"유튜브 {here} 경로 혼잡"
            else:
                r["cause"] = f"유튜브 {here}"
            r["together"] = len(lives)
        else:
            r["cause"] = ""

    # v2.28 '자동 대피': 밀림이 '막히기 전에 옮김'(6초)으로 끝난 사건 — 장치가 막아 낸 것 (진짜 문제와 구분해 보여 줌)
    moves: dict[str, list[float]] = {}
    for r in rows:
        if r["kind"] == "auto_move" and r["live_id"]:
            moves.setdefault(r["live_id"], []).append(r["ts"])
    for r in evs:
        if r["kind"] == "slow":
            t0, t1 = r["ts"] - 5, r["ts"] + float(r["sec"] or 0) + 30
            r["rescued"] = any(t0 <= t <= t1 for t in moves.get(r["live_id"] or "", []))
    counted = [r for r in evs if r["sev"] in ("bad", "warn")]
    bad = [r for r in counted if r["sev"] == "bad"]
    impact = sum(float(r["sec"] or 0) or 8.0 for r in bad)
    # 시청자 기준 가동률: 송출 중이던 라이브·시간 중 시청자 영향 시간을 뺀 비율
    m = [dict(r) for r in conn.execute(
        "SELECT ts, cpu_pct, steal_pct, mem_used_mb, mem_total_mb, disk_used_gb, disk_total_gb, lives_running "
        "FROM metrics_system WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()]
    lives_avg = sum(float(x["lives_running"] or 0) for x in m) / len(m) if m else 0.0
    live_s = lives_avg * span
    avail = max(0.0, 1 - impact / live_s) if live_s > 0 else None

    # 서버 상태 (최적화 참고 — 판정과 따로)
    cpus = [float(x["cpu_pct"] or 0) for x in m]
    cpu5 = [sum(cpus[i:i + 20]) / len(cpus[i:i + 20]) for i in range(0, max(1, len(cpus) - 19))] if cpus else []
    steals = [float(x["steal_pct"] or 0) for x in m]
    # v2.30 오래 켜 두는 프로그램(음악 묶음·중계기) 1개 평균 — 늙는지 (매일 갈아타기 효과 확인)
    procs: dict[str, dict] = {}
    try:
        for kind, n, cpu, rss, age in conn.execute(
                "SELECT kind, AVG(n), AVG(cpu), AVG(rss), MAX(age_h) FROM metrics_proc WHERE ts >= ? AND ts < ? GROUP BY kind", (start, end)):
            procs[kind] = {"n": round(n or 0), "cpu": round(cpu or 0, 2), "rss": round(rss or 0), "age_h": round(age or 0, 1)}
    except Exception:  # noqa: BLE001 — 예전 DB
        procs = {}
    # v2.30 유튜브 '서버 정리': 한 수신 IP 에서 짧은 재연결이 몰려 일어남 (11-18 06:23 · 11-19 15:50 — 몇 초~몇십 초 간격으로
    # 라이브를 하나씩 끊었다 받음, 모두 0.5초 미만). 숫자 대신 사건 하나로 보여 준다 (짧은 재연결 104번 → 서버 정리 1번)
    drains: list[dict] = []
    # v2.32: IP 가 아니라 '지역' 단위로 묶는다 — 라이브가 한 지역의 IP 8곳에 6~7개씩 흩어지면 지역 전체 정리(12-09 02:10 10번 ·
    # 03:33 11번)가 IP 하나에 10번이 안 차 '짧은 재연결 70번' 으로만 보였다. 지역을 모르면 예전처럼 IP 단위.
    grp = lambda r: site_of.get(r["peer"], r["peer"])  # noqa: E731
    quick = sorted((r for r in evs if r["kind"] == "reconnect" and r["sev"] == "minor" and r["peer"]), key=lambda r: (grp(r), r["ts"]))
    run: list = []
    for r in quick + [None]:
        if run and (r is None or grp(r) != grp(run[-1]) or r["ts"] - run[-1]["ts"] > DRAIN_GAP_S):
            lives_ = {x["live_id"] for x in run}
            if len(run) >= DRAIN_MIN_N and len(lives_) >= DRAIN_MIN_LIVES:
                p0 = run[0]["peer"]
                drains.append({"ts": run[0]["ts"], "peer": p0, "site": site_of.get(p0, f"IP {p0}"), "n": len(run), "lives": len(lives_),
                               "ips": len({x["peer"] for x in run}),
                               "max_s": round(max(float(x["sec"] or 0) for x in run), 2), "dur_s": round(run[-1]["ts"] - run[0]["ts"])})
            run = []
        if r is not None:
            run.append(r)
    drains.sort(key=lambda x: x["ts"])
    nm = [x for x in nm if start <= float(x["ts"]) < end]
    rts = [float(x["retrans_pct"]) for x in nm if x["retrans_pct"] is not None]
    rtt = [float(x["rtt_avg"]) for x in nm if x["rtt_avg"] is not None]
    ip_rtt: dict[str, list[float]] = {}
    for x in nm:
        try:
            for ip, (_n, a) in json.loads(x["per_ip"] or "{}").items():
                ip_rtt.setdefault(ip, []).append(float(a))
        except (ValueError, TypeError):
            pass
    last = m[-1] if m else {}
    disk = (100.0 * float(last["disk_used_gb"]) / float(last["disk_total_gb"])) if last.get("disk_total_gb") else None
    server = {
        "cpu_avg": round(sum(cpus) / len(cpus), 1) if cpus else None, "cpu_max": round(max(cpus), 1) if cpus else None,
        "cpu5_max": round(max(cpu5), 1) if cpu5 else None,
        "steal_avg": round(sum(steals) / len(steals), 2) if steals else None, "steal_max": round(max(steals), 1) if steals else None,
        "mem_max_mb": round(max(float(x["mem_used_mb"] or 0) for x in m)) if m else None,
        "mem_total_mb": round(float(last.get("mem_total_mb") or 0)) or None,
        "disk_pct": round(disk, 1) if disk is not None else None,
        "retrans_avg": round(sum(rts) / len(rts), 3) if rts else None, "retrans_max": round(max(rts), 2) if rts else None,
        "rtt_avg": round(sum(rtt) / len(rtt), 1) if rtt else None,
        "ip_rtt": {ip: round(sum(v) / len(v), 1) for ip, v in sorted(ip_rtt.items())},
        "lives_avg": round(lives_avg, 1), "lives_max": int(round(max((float(x["lives_running"] or 0) for x in m), default=0))),
        "minor": sum(1 for r in evs if r["sev"] == "minor"),
        # v2.29: '짧은 밀림' 에 1초 미만 다시 붙음이 섞여 셌다 (11-18 93건 = 거의 전부 0.2초 재연결) — 나눠 셈
        "minor_reconnect": sum(1 for r in evs if r["sev"] == "minor" and r["kind"] == "reconnect"),
        "minor_slow": sum(1 for r in evs if r["sev"] == "minor" and r["kind"] == "slow"),
        "auto_moves": sum(1 for r in evs if r["kind"] == "auto_move"),
        "procs": procs, "drains": drains, "drain_reconnects": sum(d_["n"] for d_ in drains),
        "handoff_n": len(handoffs), "handoff_avg": round(sum(handoffs) / len(handoffs), 1) if handoffs else None,
        "handoff_max": round(max(handoffs), 1) if handoffs else None,
        "ours": sum(1 for r in evs if r["sev"] == "ours"), "ingest": ingest or {},
    }
    warn_server = []
    if server["cpu5_max"] is not None and server["cpu5_max"] >= 70:
        warn_server.append(f"CPU 5분 평균 최고 {server['cpu5_max']}%")
    if server["steal_avg"] is not None and server["steal_avg"] >= 5:
        warn_server.append(f"steal 평균 {server['steal_avg']}%")
    if server["disk_pct"] is not None and server["disk_pct"] >= 85:
        warn_server.append(f"디스크 {server['disk_pct']}%")
    if server["retrans_avg"] is not None and server["retrans_avg"] >= 1:
        warn_server.append(f"재전송률 평균 {server['retrans_avg']}%")
    ing = ingest or {}
    if ing.get("crowded"):  # 목표 몫보다 눈에 띄게 몰렸을 때만 (v2.28 — 가장 빠른 지역 80% 는 정상)
        warn_server.append(f"유튜브 {ing.get('crowded_site') or '한 지역'}에 {ing.get('site_max')}개 (목표 {ing.get('fair')}개)")

    # 정상 라이브 N/전체: 그날 ✗ 가 한 번도 없었던 라이브 수 (△ 는 빼지 않음 — 시청자가 못 느꼈을 수 있음)
    total = int(round(max((float(x["lives_running"] or 0) for x in m), default=0))) or len({r["live_id"] for r in evs if r["live_id"]})
    bad_lives = sorted({r["live_id"] for r in bad if r["live_id"]})
    lives_ok = max(0, total - len(bad_lives))
    longest = max((float(r["max_delay"] or 0) if r["kind"] == "slow" else float(r["sec"] or 0) for r in bad), default=0.0)
    episodes: list[dict] = []  # ✗ 사건 묶음 (2분 안 = 한 번)
    for r in sorted(bad, key=lambda x: x["ts"]):
        if episodes and r["ts"] - episodes[-1]["last"] <= 120:
            episodes[-1]["lives"].add(r["live_id"])
            episodes[-1]["last"] = r["ts"]
        else:
            episodes.append({"ts": r["ts"], "last": r["ts"], "lives": {r["live_id"]}})
    episodes_out = [{"ts": e["ts"], "n": len(e["lives"])} for e in episodes]

    hourly = {h: [0, 0, 0.0] for h in range(24)}  # KST 시 → [✗, △, 그 시간 평균 라이브 수]
    for r in counted:
        h = datetime.fromtimestamp(r["ts"], KST).hour
        hourly[h][0 if r["sev"] == "bad" else 1] += 1
    hl: dict[int, list[float]] = {}
    for x in m:
        hl.setdefault(datetime.fromtimestamp(x["ts"], KST).hour, []).append(float(x["lives_running"] or 0))
    for h, v in hl.items():
        hourly[h][2] = round(sum(v) / len(v), 1)
    causes: dict[str, int] = {}
    for r in counted:
        causes[r["cause"]] = causes.get(r["cause"], 0) + 1

    def item(r):
        return {"ts": r["ts"], "live": r["live_id"], "name": names.get(r["live_id"] or "", r["live_id"] or ""),
                "kind": r["kind"], "sev": r["sev"], "sec": r["sec"], "max_delay": r["max_delay"], "peer": r["peer"],
                "cause": r.get("cause", ""), "together": r.get("together"), "rescued": bool(r.get("rescued"))}

    rep = {
        "day": datetime.fromtimestamp(end - 1, KST).strftime("%Y-%m-%d"), "from": start, "to": end, "version": version,
        "release": __version__,  # 1.0: 공식 버전 이름 (검진 날짜 칸 '업데이트 v1.0')
        "verdict": "bad" if bad else "ok",  # 1.0: ✗ 가 없으면 ✓ (△ 는 counts.warn 에 기록으로만)
        "avail": avail, "impact_s": round(impact, 1),
        "lives_total": total, "lives_ok": lives_ok, "lives_bad": len(bad_lives), "longest_s": round(longest, 1),
        "episodes": episodes_out,
        "counts": {"bad": len(bad), "warn": len(counted) - len(bad), "minor": server["minor"], "ours": server["ours"],
                   "no_audio": sum(1 for r in counted if r["kind"] == "no_audio"),
                   "reconnect": sum(1 for r in counted if r["kind"] == "reconnect"),
                   "slow": sum(1 for r in counted if r["kind"] == "slow"),
                   "ours_program": sum(1 for r in counted if r.get("cause") == "우리 프로그램"),
                   "rescued": sum(1 for r in counted if r.get("rescued"))},
        "causes": causes, "events": [item(r) for r in counted][:200], "server": server, "warn_server": warn_server,
        "hourly": hourly, "thresholds": {"warn_s": warn_s, "crit_s": crit_s},
    }
    rep["summary"] = summary_line(rep)
    return rep


def store(conn, rep: dict) -> None:
    conn.execute("INSERT OR REPLACE INTO health_days(day, ts, data) VALUES (?,?,?)",
                 (rep["day"], rep["to"], json.dumps(rep, ensure_ascii=False)))
    keep = [r[0] for r in conn.execute("SELECT day FROM health_days ORDER BY day DESC LIMIT ?", (KEEP_DAYS,)).fetchall()]
    if keep:
        conn.execute(f"DELETE FROM health_days WHERE day NOT IN ({','.join('?' * len(keep))})", keep)
    cut = time.time() - (KEEP_DAYS + 1) * 86400  # 원본 사건·경로 측정도 11일만
    conn.execute("DELETE FROM incidents WHERE ts < ?", (cut,))
    conn.execute("DELETE FROM net_metrics WHERE ts < ?", (cut,))
    try:
        conn.execute("DELETE FROM metrics_proc WHERE ts < ?", (cut,))
    except Exception:  # noqa: BLE001
        pass


def days(conn) -> list[dict]:
    out = []
    for r in conn.execute("SELECT data FROM health_days ORDER BY day DESC LIMIT ?", (KEEP_DAYS,)).fetchall():
        try:
            rep = json.loads(r[0])
            rep.setdefault("summary", summary_line(rep))  # v2.29 전에 저장된 날도 한 줄 요약
            out.append(rep)
        except (ValueError, TypeError, KeyError):
            pass
    return list(reversed(out))


MARK = {"ok": "✓ 정상", "warn": "✓ 정상", "bad": "✗ 시청자 영향"}  # "warn" = 1.0 전에 저장된 날 (지금은 ✓ 로 보임)


def avail_text(rep: dict) -> str:
    """영향이 없으면 100%, 있으면 99.9986% 처럼 필요한 자리까지만 (v2.20)."""
    a = rep.get("avail")
    if a is None:
        return "-"
    if not rep.get("impact_s") or a >= 0.99999995:
        return "100%"
    return f"{a * 100:.4f}".rstrip("0").rstrip(".") + "%"


def summary_line(rep: dict) -> str:
    """v2.29 맨 위 한 줄 요약 (아침 알림·검진 화면): 그날 상태를 이 한 줄로 — 예 '시청자 영향 없음 · 작은 끊김 2건(최대 2.4초) · 원인: …'."""
    c = rep.get("counts") or {}
    s = rep.get("server") or {}
    ev = rep.get("events") or []
    causes = sorted((rep.get("causes") or {}).items(), key=lambda x: -x[1])
    top = f" · 원인: {causes[0][0]}" if causes else ""
    if rep.get("lives_bad"):
        line = f"시청자 영향 {rep['lives_bad']}개 라이브 · 가장 길게 {rep.get('longest_s')}초" + top
    elif c.get("warn"):
        mx = max((float(e.get("max_delay") or 0) if e.get("kind") == "slow" else float(e.get("sec") or 0)
                  for e in ev if e.get("sev") == "warn"), default=0.0)
        line = f"시청자 영향 없음 · 기록 {c['warn']}건(최대 {round(mx, 1)}초)" + (
            f" · 그중 자동 대피 {c['rescued']}" if c.get("rescued") else "") + top
    else:
        line = "시청자 영향 없음 · 끊김 없음"
    for d_ in s.get("drains") or []:  # v2.30 몰린 짧은 재연결은 사건 하나로
        t = datetime.fromtimestamp(d_["ts"], KST).strftime("%H:%M")
        line += f" · 유튜브 {d_['site']} 서버 정리 1번({t} · 라이브 {d_['lives']}개 · 모두 {max(0.5, -(-d_['max_s'] * 10 // 1) / 10)}초 미만)"
    rest = int(s.get("minor_reconnect") or 0) - int(s.get("drain_reconnects") or 0)
    if rest > 0:
        line += f" · 짧은 재연결 {rest}번(1초 미만)"
    if c.get("ours_program"):
        line += f" · 우리 프로그램 원인 {c['ours_program']}건 (확인 필요)"
    return line


def message(rep: dict) -> tuple[str, str]:
    c = rep["counts"]
    s = rep["server"]
    tot = rep.get("lives_total") or 0
    title = f"검진 {MARK[rep['verdict']]} · 정상 {rep.get('lives_ok', tot)}/{tot}"
    if rep.get("lives_bad"):
        eps = rep.get("episodes") or []
        when = ", ".join(datetime.fromtimestamp(e["ts"], KST).strftime("%H:%M") for e in eps[:3])
        head = (f"{rep['day'][5:]} · ✗ 영향 {rep['lives_bad']}개 · 가장 길게 {rep.get('longest_s')}초"
                f" · 사건 {len(eps)}번 ({when}) · 기록 {c['warn']}건")
    else:
        head = f"{rep['day'][5:]} · 시청자 영향 없음 · 기록 {c['warn']}건" + (f" (자동 대피 {c['rescued']})" if c.get("rescued") else "")
    lines = [summary_line(rep), head,
             f"서버 {'⚠ ' + ', '.join(rep['warn_server']) if rep['warn_server'] else '✓'} · CPU 평균 {s.get('cpu_avg')}% (최고 {s.get('cpu_max')}%)"]
    if rep["causes"]:
        lines.append("원인: " + ", ".join(f"{k} {v}" for k, v in sorted(rep["causes"].items(), key=lambda x: -x[1])[:3]))
    # ✗ 사건: 같은 분·같은 원인은 한 줄로 묶고(동시 밀림), 우리가 고칠 수 있는 것(우리 프로그램·송출 중단)을 먼저
    groups: dict[tuple, list] = {}
    for e in [e for e in rep["events"] if e["sev"] == "bad"]:
        groups.setdefault((datetime.fromtimestamp(e["ts"], KST).strftime("%H:%M"), e["kind"], e.get("cause", "")), []).append(e)
    order = sorted(groups.items(), key=lambda kv: (kv[0][2] not in ("우리 프로그램", "송출 중단"), kv[0][0]))
    for (t, kind, cause), es in order[:4]:
        e = max(es, key=lambda x: float(x["max_delay"] or x["sec"] or 0))
        what = {"slow": f"밀림 최대 {e['max_delay']}초", "reconnect": f"유튜브 재접속 {e['sec']}초", "no_audio": "소리 없음", "no_video": "영상 없음",
                "no_input": f"입력 없음 {e['sec']}초", "stall": f"중계기 멈춤 {e['sec']}초", "down": "송출 중단",
                "ffmpeg_exit": f"송출 프로그램 종료 {e['sec']}초"}.get(kind, kind)
        who = e["name"] + (f" 외 {len(es) - 1}개" if len(es) > 1 else "")
        lines.append(f"· {t} {who} {what}" + (f" — {cause}" if cause else ""))
    if len(order) > 4:
        lines.append(f"· 그 밖에 {len(order) - 4}건 (검진 화면)")
    return title, "\n".join(lines)


def wants_notify(hc: dict, rep: dict) -> bool:
    """아침 알림을 보낼까 — 1.0: '문제 있을 때만'(기본) = 그날 ✗(시청자 영향)가 있을 때만. △ 기록만 있는 날은 조용히."""
    return hc.get("notify_mode") == "daily" or rep.get("verdict") == "bad"


def run(app, stop: threading.Event) -> None:
    """매일 설정 시각(한국)에 지난 24시간 검진 → 저장 → (설정에 따라) 휴대폰 알림. 서버가 그 시각에 꺼져 있었으면 켜진 뒤 바로."""
    while not stop.wait(30):
        try:
            hc = cfg(app.settings)
            now = datetime.now(KST)
            hh, mm = (int(x) for x in str(hc["time_kst"]).split(":"))
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now < due:
                continue
            day = now.strftime("%Y-%m-%d")
            with db.session(app.paths.db) as c:
                if c.execute("SELECT 1 FROM health_days WHERE day = ?", (day,)).fetchone():
                    continue
                rep = compute(c, app.settings, time.time(), app.version, names=app.supervisor.short_names(),
                              ingest=app.supervisor.yt_pool.summary())
                rep["day"] = day
                store(c, rep)
            log.info("건강검진 %s: %s", day, MARK[rep["verdict"]])
            if wants_notify(hc, rep):
                title, body = message(rep)
                app.notifier.send("health", title, body, dedupe_s=0)
        except Exception:  # noqa: BLE001 — 검진 실패가 송출에 영향 없게
            log.exception("건강검진 실패")
