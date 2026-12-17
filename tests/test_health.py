"""v2.19 건강검진: 시청자 경험 기준 판정 · 원인 · 우리가 한 일 제외 · 10일 보관."""

import time

from livemax import db, health


def _ins(c, ts, lid, kind, **kw):
    c.execute("INSERT INTO incidents(ts, live_id, kind, sec, max_delay, peer, where_, note) VALUES (?,?,?,?,?,?,?,?)",
              (ts, lid, kind, kw.get("sec"), kw.get("max_delay"), kw.get("peer"), kw.get("where"), None))


def _metrics(c, t0, t1, lives=50, cpu=33.0):
    t = t0
    while t < t1:
        c.execute("INSERT INTO metrics_system(ts, cpu_pct, steal_pct, iowait_pct, mem_used_mb, mem_total_mb, disk_used_gb,"
                  " disk_total_gb, net_tx_mbps, net_rx_mbps, month_tx_gb, lives_running) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (t, cpu, 0.4, 0, 3100, 7800, 10.3, 77, 260, 5, 0, lives))
        t += 900


def test_verdict_causes_and_ours(paths, settings):
    end = time.time()
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 6 * 3600
        # 같은 IP 에 붙은 3개가 같은 순간 길게 밀림 → ✗, 원인 '유튜브 IP'
        for lid in ("live32", "live35", "live36"):
            _ins(c, t, lid, "slow", sec=20, max_delay=15, peer="142.250.69.140", where="network")
        # 두 곳(지역)에서 각각 3개씩 같은 순간 → '회선' (v2.24: 한 곳에 1개씩 섞인 건 회선 아님)
        t2 = end - 3 * 3600
        for lid, ip in (("live1", "1.1.1.1"), ("live2", "1.1.1.1"), ("live3", "1.1.1.1"),
                        ("live11", "2.2.2.2"), ("live12", "2.2.2.2"), ("live13", "2.2.2.2")):
            _ins(c, t2, lid, "slow", sec=8, max_delay=6, peer=ip, where="network")
        _ins(c, end - 2 * 3600, "live9", "slow", sec=5, max_delay=3, peer="x")  # 짧음 → ✓ 내부 처리
        _ins(c, end - 3600, "live7", "no_audio", sec=8)  # 우리 프로그램 → ✗
        # 업데이트 직후 5분 안의 밀림 → 우리가 한 일 (판정에서 뺌)
        _ins(c, end - 1800, None, "boot")
        _ins(c, end - 1700, "live4", "slow", sec=30, max_delay=20, peer="y")
        rep = health.compute(c, settings, end, "v-test", names={"live32": "LIVE 32 (MilSim)"})
    assert rep["verdict"] == "bad" and rep["counts"]["bad"] == 4 and rep["counts"]["warn"] == 6
    assert rep["counts"]["minor"] == 1 and rep["counts"]["ours"] == 1 and rep["counts"]["ours_program"] == 1
    assert rep["causes"]["유튜브 IP 142.250.69.140 경로 혼잡"] == 3 and rep["causes"]["회선 (여러 지역 동시)"] == 6
    assert any(e["name"] == "LIVE 32 (MilSim)" for e in rep["events"])
    assert 0.999 < rep["avail"] < 1 and rep["server"]["cpu_avg"] == 33.0
    title, body = health.message(rep)
    assert "✗" in title and "정상 46/50" in title and "가장 길게" in body and "소리 없음" in body
    assert (rep["lives_total"], rep["lives_ok"], rep["lives_bad"]) == (50, 46, 4) and rep["longest_s"] == 15.0


def test_daily_restart_window_and_thresholds(paths, settings):
    end = time.time()
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        _ins(c, end - 5000, "live1", "planned_restart")
        _ins(c, end - 4950, "live1", "reconnect", sec=4)  # 재시작 50초 뒤 → 우리가 한 일
        _ins(c, end - 3000, "live2", "slow", sec=10, max_delay=6)  # 5~8초 → △
        rep = health.compute(c, settings, end)
    # 1.0: △ 만 있으면 그날은 ✓ (△ 는 counts.warn 에 기록) — 아침 알림도 ✗ 있을 때만
    assert rep["verdict"] == "ok" and rep["counts"]["warn"] == 1 and rep["counts"]["ours"] == 1
    assert health.message(rep)[0].startswith("검진 ✓ 정상") and "기록 1건" in health.message(rep)[1]
    settings["health"] = dict(settings.get("health") or {}, warn_s=7)
    with db.session(paths.db) as c:
        rep2 = health.compute(c, settings, end)
    assert rep2["verdict"] == "ok"  # 기준을 7초로 바꾸면 6초 밀림은 ✓


def test_store_keeps_ten_days(paths, settings):
    with db.session(paths.db) as c:
        for d in range(1, 14):
            rep = health.compute(c, settings, time.time())
            rep["day"] = f"2026-11-{d:02d}"
            health.store(c, rep)
        ds = health.days(c)
    assert len(ds) == 10 and ds[0]["day"] == "2026-11-04" and ds[-1]["day"] == "2026-11-13"


def test_health_api_and_settings(client):
    from test_api import NEW, ORIGIN, login

    login(client, client.initial_pw)
    client.post("/api/password", json={"current": client.initial_pw, "new": NEW}, headers=ORIGIN)
    d = client.get("/api/health").json()
    assert d["days"] == [] and d["now"]["day"] == "지금" and d["settings"]["time_kst"] == "07:00"
    r = client.put("/api/system/settings", headers=ORIGIN, json={"health_warn_s": 9, "health_crit_s": 8})
    assert r.status_code == 400  # 영향 가능 기준은 시청자 영향 기준보다 작아야
    r = client.put("/api/system/settings", headers=ORIGIN,
                   json={"health_time_kst": "06:30", "health_notify_mode": "problem", "health_warn_s": 4, "health_crit_s": 9})
    assert r.status_code == 200
    s = client.get("/api/health").json()["settings"]
    assert (s["time_kst"], s["notify_mode"], s["warn_s"], s["crit_s"]) == ("06:30", "problem", 4, 9)
    n = client.get("/api/system").json()["notify"]
    assert n["health"]["time_kst"] == "06:30" and any(c["key"] == "health" for c in n["catalog"])



def test_same_site_is_path_congestion_not_line(paths, settings):
    """v2.23 D: 11-14 02:23 — IP 3곳(9ms 대 같은 지역)의 22개가 같이 밀림. '여러 IP 동시 = 회선' 이 아니라 '지역 B 경로 혼잡'.
    정상 N/50 · 가장 길게 · 사건 횟수."""
    end = time.time()
    site_of = {"64.233.178.134": "지역 B (8ms대)", "192.178.192.134": "지역 B (8ms대)", "142.250.139.134": "지역 B (8ms대)",
               "74.125.197.134": "지역 A (2ms대)"}
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 5 * 3600
        ips = ["64.233.178.134", "192.178.192.134", "142.250.139.134"]
        for i in range(22):
            _ins(c, t + i, f"live{i}", "slow", sec=20, max_delay=10 + i, peer=ips[i % 3], where="network")
        _ins(c, t + 30, "live40", "auto_move", sec=0.4, peer="74.125.197.134")
        _ins(c, t + 10, "live41", "slow", sec=6, max_delay=3, peer="74.125.197.134")  # 지역 A 작은 밀림 1개 섞임 → 그래도 지역 B 문제
        rep = health.compute(c, settings, end, ingest={"site_of": site_of})
    assert rep["causes"] == {"유튜브 지역 B (8ms대) 경로 혼잡": 22}
    assert (rep["lives_ok"], rep["lives_total"], rep["longest_s"]) == (28, 50, 31.0)
    assert len(rep["episodes"]) == 1 and rep["episodes"][0]["n"] == 22 and rep["server"]["auto_moves"] == 1
    title, body = health.message(rep)
    assert title.endswith("정상 28/50") and "사건 1번" in body and "지역 B" in body


def test_handoff_gap_is_recorded_not_judged_and_no_video_is_ours(paths, settings):
    """v2.25: 재시작 공백(유튜브 연결은 유지, 약 1.4초)은 '서버 상태' 숫자로만 — 판정·사건 목록엔 안 넣는다.
    재생목록이 끝나 소리만 나간 '영상 없음' 은 우리 프로그램 문제 ✗."""
    end = time.time()
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        for i, g in enumerate((1.2, 1.4, 1.6)):
            _ins(c, end - 7200 + i * 120, f"live{i}", "handoff", sec=g)
        rep = health.compute(c, settings, end)
        assert rep["verdict"] == "ok" and rep["events"] == []
        s = rep["server"]
        assert (s["handoff_n"], s["handoff_avg"], s["handoff_max"]) == (3, 1.4, 1.6)
        _ins(c, end - 3600, "live9", "no_video", sec=8)
        rep = health.compute(c, settings, end)
    assert rep["verdict"] == "bad" and rep["causes"] == {"우리 프로그램": 1}


def test_rescued_slow_is_marked_auto_evacuated(paths, settings):
    """v2.28: 밀림이 '막히기 전에 옮김'(6초)으로 끝났으면 '자동 대피' 표시 — 장치가 막아 낸 것과 진짜 문제를 구분."""
    end = time.time()
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 3600
        _ins(c, t, "live1", "slow", sec=6, max_delay=6.4, peer="64.233.178.134", where="network")
        _ins(c, t + 6, "live1", "auto_move", sec=0.2, peer="64.233.178.134")
        _ins(c, t + 100, "live2", "slow", sec=7, max_delay=5.5, peer="64.233.178.134", where="network")  # 스스로 풀림
        rep = health.compute(c, settings, end)
    ev = {e["live"]: e for e in rep["events"]}
    assert ev["live1"]["rescued"] is True and ev["live2"]["rescued"] is False
    assert rep["counts"]["warn"] == 2 and rep["counts"]["rescued"] == 1
    assert "(자동 대피 1)" in health.message(rep)[1]


def test_v229_short_reconnects_counted_apart_and_summary_line(paths, settings):
    """v2.29 (11-18 06:23): 유튜브 A 서버가 연결을 하나씩 닫음 — 0.2초 재연결이 '짧은 밀림' 으로 셌던 것을 나눠 셈.
    밀림 없이 여러 개가 다시 붙기만 했으면 원인은 '서버가 연결을 끊음'(길 혼잡 아님). 맨 위 한 줄 요약."""
    end = time.time()
    site_of = {"74.125.197.134": "지역 A (2ms대)"}
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 6 * 3600
        for i in range(30):
            _ins(c, t + i * 20, f"live{i}", "reconnect", sec=0.25, peer="74.125.197.134")
        _ins(c, t + 5, "live40", "reconnect", sec=1.7, peer="74.125.197.134")
        _ins(c, t + 330, "live41", "reconnect", sec=2.4, peer="74.125.197.134")
        _ins(c, t + 7200, "live42", "slow", sec=3, max_delay=2.5, peer="64.233.178.134")
        rep = health.compute(c, settings, end, ingest={"site_of": site_of})
    s = rep["server"]
    assert (s["minor_reconnect"], s["minor_slow"]) == (30, 1)
    assert rep["causes"] == {"유튜브 지역 A (2ms대) 서버가 연결을 끊음": 2}
    # v2.30: 한 IP 에 몰린 짧은 재연결 30번(라이브 30개)은 '서버 정리 1번' 으로 묶여 보인다
    hm = health.datetime.fromtimestamp(t, health.KST).strftime("%H:%M")
    assert rep["summary"] == ("시청자 영향 없음 · 기록 2건(최대 2.4초) · 원인: 유튜브 지역 A (2ms대) 서버가 연결을 끊음"
                              f" · 유튜브 지역 A (2ms대) 서버 정리 1번({hm} · 라이브 30개 · 모두 0.5초 미만)")
    assert health.message(rep)[1].startswith(rep["summary"])
    with db.session(paths.db) as c:
        old = dict(rep)
        old.pop("summary")
        old["day"] = "2026-11-01"
        health.store(c, old)
        assert health.days(c)[0]["summary"] == rep["summary"]  # 예전에 저장된 날도 한 줄 요약


def test_v230_server_drain_grouped_and_proc_stats(paths, settings):
    """v2.30: 한 수신 IP 에서 몰린 짧은 재연결(11-19 15:50 86번)은 '유튜브 서버 정리 1번' 으로 — 나머지만 '짧은 재연결 N번'.
    음악 묶음·중계기 1개 평균 CPU·메모리·켜진 시간 (5분 기록)."""
    end = time.time()
    site_of = {"74.125.197.134": "지역 A (2ms대)"}
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 8 * 3600
        for i in range(60):  # 30분 동안 라이브 40개, 30초 간격
            _ins(c, t + i * 30, f"live{i % 40}", "reconnect", sec=0.2 + (i % 3) * 0.1, peer="74.125.197.134")
        for i in range(3):  # 따로 떨어진 평소 재연결 3번
            _ins(c, t + 7200 + i * 3600, f"live{i}", "reconnect", sec=0.25, peer="142.250.139.134")
        for i in range(12):
            c.execute("INSERT INTO metrics_proc(ts, kind, n, cpu, rss, age_h) VALUES (?,?,?,?,?,?)",
                      (end - 3600 + i * 300, "music", 5, 5.0 + i * 0.1, 130.0, 2.0 + i / 12))
            c.execute("INSERT INTO metrics_proc(ts, kind, n, cpu, rss, age_h) VALUES (?,?,?,?,?,?)",
                      (end - 3600 + i * 300, "relay", 50, 0.9, 19.5, 240.0))
        rep = health.compute(c, settings, end, ingest={"site_of": site_of})
    s = rep["server"]
    assert len(s["drains"]) == 1 and s["drains"][0]["lives"] == 40 and s["drains"][0]["n"] == 60 and s["drains"][0]["max_s"] == 0.4
    assert rep["summary"].endswith("유튜브 지역 A (2ms대) 서버 정리 1번(" + health.datetime.fromtimestamp(t, health.KST).strftime("%H:%M")
                                   + " · 라이브 40개 · 모두 0.5초 미만) · 짧은 재연결 3번(1초 미만)")
    assert s["procs"]["music"]["n"] == 5 and abs(s["procs"]["music"]["cpu"] - 5.55) < 0.01 and s["procs"]["music"]["age_h"] == 2.9
    assert s["procs"]["relay"]["rss"] == 20 and s["procs"]["relay"]["age_h"] == 240.0


def test_v231_two_sites_spike_together_is_ovh_common_path(paths, settings):
    """v2.31: 11-30 17:04 — 밀린 라이브는 지역 A 쪽뿐이지만 같은 순간 A·B 왕복이 같이 65ms → 'OVH 쪽 공통 구간 (두 지역 동시)'.
    한 지역만 튀었으면 예전처럼 그 지역 경로 혼잡."""
    import json as _json
    end = time.time()
    site_of = {"74.125.197.134": "지역 A (2ms대)", "142.251.211.172": "지역 B (8ms대)", "142.250.117.134": "지역 B (8ms대)"}
    rtt = {"74.125.197.134": 2.4, "142.251.211.172": 8.8, "142.250.117.134": 8.9}
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 5 * 3600
        for i in range(5):
            _ins(c, t + i, f"live{i}", "slow", sec=12, max_delay=6, peer="74.125.197.134", where="network")
        _ins(c, t + 6, "live45", "slow", sec=9, max_delay=5.2, peer="142.251.211.172", where="network")  # v2.32: B 도 1개 밀림 (11-30 실제)
        c.execute("INSERT INTO net_metrics(ts, retrans_pct, rtt_avg, rtt_max, per_ip) VALUES (?,?,?,?,?)",
                  (t + 20, 0.1, 40, 68, _json.dumps({"74.125.197.134": [40, 65.0], "142.251.211.172": [10, 67.5]})))
        t2 = end - 2 * 3600  # 한 지역만 튐
        for i in range(10, 13):
            _ins(c, t2 + i, f"live{i}", "slow", sec=12, max_delay=6, peer="74.125.197.134", where="network")
        c.execute("INSERT INTO net_metrics(ts, retrans_pct, rtt_avg, rtt_max, per_ip) VALUES (?,?,?,?,?)",
                  (t2 + 15, 0.1, 20, 65, _json.dumps({"74.125.197.134": [40, 65.0], "142.250.117.134": [10, 9.1]})))
        rep = health.compute(c, settings, end, ingest={"site_of": site_of, "rtt": rtt})
    assert rep["causes"] == {"OVH 쪽 공통 구간 (두 지역 동시)": 6, "유튜브 지역 A (2ms대) 경로 혼잡": 3}


def test_v232_two_sites_needs_slow_on_both_and_drain_by_site(paths, settings):
    """v2.32: 12-11 18:14 — A 만 막혀 18개 밀림, B 로 대피한 연결이 그 IP 왕복을 잠깐 부풀림 → B 에서 밀린 라이브가 없으면 '두 지역 동시' 아님.
    서버 정리는 지역 단위로: 12-09 03:33 — 같은 지역 IP 4곳에 나뉜 11번도 '서버 정리 1번'."""
    import json as _json
    end = time.time()
    b_ips = ["142.250.139.134", "192.178.192.134", "142.250.190.236", "142.250.188.12"]
    site_of = {"74.125.197.134": "지역 A (2ms대)", **{ip: "지역 B (8ms대)" for ip in b_ips}}
    rtt = {"74.125.197.134": 2.1, **{ip: 8.5 for ip in b_ips}}
    with db.session(paths.db) as c:
        _metrics(c, end - 86400, end)
        t = end - 5 * 3600
        for i in range(6):
            _ins(c, t + i, f"live{i}", "slow", sec=8, max_delay=6, peer="74.125.197.134", where="network")
        c.execute("INSERT INTO net_metrics(ts, retrans_pct, rtt_avg, rtt_max, per_ip) VALUES (?,?,?,?,?)",
                  (t + 20, 3.1, 40, 94, _json.dumps({"74.125.197.134": [40, 94.4], "142.250.139.134": [8, 21.0]})))
        t2 = end - 3 * 3600
        for i in range(11):  # 같은 지역 IP 4곳에 나뉜 짧은 재연결 11번 (라이브 11개)
            _ins(c, t2 + i * 3, f"live{10 + i}", "reconnect", sec=0.3, peer=b_ips[i % 4])
        rep = health.compute(c, settings, end, ingest={"site_of": site_of, "rtt": rtt})
    assert rep["causes"] == {"유튜브 지역 A (2ms대) 경로 혼잡": 6}
    d = rep["server"]["drains"]
    assert len(d) == 1 and d[0]["lives"] == 11 and d[0]["ips"] == 4 and d[0]["site"] == "지역 B (8ms대)"
    assert "서버 정리 1번" in rep["summary"] and "짧은 재연결" not in rep["summary"]


def test_v1_morning_notify_only_on_viewer_impact(settings):
    """1.0: 기본은 '시청자 끊김(✗) 있을 때만' — △ 기록만 있는 날(verdict ok)은 알림 없음, 매일로 바꾸면 매일."""
    hc = health.cfg(settings)
    assert hc["notify_mode"] == "problem"
    assert not health.wants_notify(hc, {"verdict": "ok"}) and not health.wants_notify(hc, {"verdict": "warn"})
    assert health.wants_notify(hc, {"verdict": "bad"})
    assert health.wants_notify({**hc, "notify_mode": "daily"}, {"verdict": "ok"})
    assert health.MARK["warn"] == "✓ 정상"  # 1.0 전에 저장된 △ 날도 ✓ 로
