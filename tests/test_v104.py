"""1.0.4 — 지운 라이브의 흔적이 같은 번호 새 라이브를 어지럽히지 않게 + 표시 2가지.

12-21 실측: 송출 중 live2 를 지우고 같은 채널에 새 라이브를 만들자 번호가 다시 live2 → 음악 묶음에 남은 옛 항목(live2_2)이
10초마다 무음을 '지금 곡' 파일에 덮어써 카드에 'assets | silence_10s', 음악 로그엔 옛 live2 기록이 섞임. 송출·소리는 정상이었다.
"""

import json
import time

import pytest

from conftest import make_live
from livemax import capacity, config, db, ytingest
from test_audio_groups import HAS, _songs, _stop, _sup, _wait


def test_live_numbers_are_never_reused(paths, settings):
    store = config.LiveStore(paths, settings)

    def mk(name):
        lv = store.new(name)
        lv.video_folders, lv.audio_folders = ["v"], ["a"]
        store.save(lv)
        return lv

    a, b = mk("A"), mk("B")
    assert (a.id, b.id) == ("live1", "live2")
    store.delete("live2")
    c = mk("C")
    assert c.id == "live3"  # 지운 live2 를 다시 쓰지 않는다
    store.delete("live3")
    assert store.new("D").id == "live4"


def test_live_number_seed_from_old_records(paths, settings):
    """1.0.4 전 서버(번호 기록 파일 없음): DB 에 남은 지운 라이브 기록보다 큰 번호부터."""
    with db.session(paths.db) as c:
        c.execute("INSERT INTO incidents(ts, live_id, kind, sec) VALUES (?,?,?,?)", (time.time(), "live50", "slow", 1.0))
        c.execute("INSERT INTO restarts(ts, live_id, reason, source) VALUES (?,?,?,?)", (time.time(), "live7", "x", "y"))
    store = config.LiveStore(paths, settings)
    store.save(make_live(id="live2"))
    assert store.new("새 라이브").id == "live51"
    assert store.new("그다음").id == "live52"  # 기록 파일이 생겼으니 DB 를 다시 안 봐도 이어짐


@pytest.mark.skipif(not HAS, reason="liquidsoap/ffmpeg 미설치")
def test_removed_member_stops_writing_nowplaying(paths, settings):
    """묶음에서 빠진 항목은 '지금 곡'·로그를 더 쓰지 않는다 (옛 버전: 음악 시계가 계속 돌아 10초마다 무음을 덮어씀)."""
    _songs(paths)
    sup, store = _sup(paths, settings, 2)
    try:
        for i in ("live1", "live2"):
            sup.proc(i).desired = True
        sup.groups_tick()
        assert _wait(lambda: sup.audio_url("live1")) and _wait(lambda: sup.audio_url("live2"))
        np2 = paths.run_dir / "live2.nowplaying.json"
        np1 = paths.run_dir / "live1.nowplaying.json"
        assert _wait(np2.exists) and _wait(np1.exists)
        pr = sup.groups["ch-ch1"]["proc"]
        sup.remove("live2")  # 실제 삭제 경로 (m3u·nowplaying 정리)
        sup.groups_tick()
        t_rm = time.time()
        time.sleep(13)  # 옛 버전이면 이 사이에 무음(10초) 기록이 다시 생김
        assert not np2.exists(), np2.read_text()
        log = (paths.logs / "audio-g-ch-ch1.log").read_text(encoding="utf-8")
        late = [ln for ln in log.splitlines() if "live2_" in ln and "_track" in ln
                and time.mktime(time.strptime(ln[:19], "%Y/%m/%d %H:%M:%S")) > t_rm + 2]
        assert not late, late
        assert pr.poll() is None and json.loads(np1.read_text())["live"] == "live1"  # 남은 라이브는 그대로
    finally:
        _stop(sup)


def test_group_log_hides_lines_before_live_created(client, paths, settings):
    """같은 번호의 옛 라이브 기록은 음악 로그에서 빼고 이 라이브를 만든 뒤 줄만 (공통 줄은 그대로)."""
    from test_api import NEW, ORIGIN, login

    login(client, client.initial_pw)
    client.post("/api/password", json={"current": client.initial_pw, "new": NEW}, headers=ORIGIN)
    sup = client.core.supervisor
    sup.shared_audio = True
    born = time.mktime(time.strptime("2026/12/21 23:41:00", "%Y/%m/%d %H:%M:%S"))
    sup.store.save(make_live(id="live2", name="2", channel_id="ch1", key_id="k2", audio_folders=["a"], created_at=born))
    paths.logs.mkdir(parents=True, exist_ok=True)
    (paths.logs / "audio-g-ch-ch1.log").write_text(
        "2026/12/21 10:00:00 [main:3] Liquidsoap 2.2\n"
        "2026/12/21 23:40:57 [live2_2_track:2] ▶ silence_10s.m4a\n"
        "2026/12/21 23:41:16 [live2_3_track:2] ▶ JsmS S356.m4a\n", encoding="utf-8")
    t = client.get("/api/logs", params={"name": "audio-live2"}).json()["text"]
    assert "JsmS S356" in t and "silence_10s" not in t and "Liquidsoap 2.2" in t


def test_capacity_counts_music_bundle_separately(settings):
    """라이브 1개일 때 묶음(182MB)을 그 1개가 떠안지 않게 — 12-21 화면 라이브당 257MB · '24개'."""
    cfg = settings["capacity"]
    old = capacity.compute(cfg, [6000], None, 6.0, 1.0, 807, 7600, running=1)
    new = capacity.compute(cfg, [6000], None, 6.0, 1.0, 807, 7600, running=1, music_mb=182, music_n=1, group_max=10)
    assert round(old.mem_per_live_mb) == 257 and old.options["ram"] < 25
    assert 80 < new.mem_per_live_mb < 100 and new.options["ram"] > 60
    # 50개(묶음 5개): 실측 라이브당 61MB 와 비슷한 범위 — 더 낙관적으로 튀지 않음 (하한 60MB)
    many = capacity.compute(cfg, [6000] * 50, None, 300.0, 30.0, 3300, 7600, running=50, music_mb=910, music_n=5, group_max=10)
    assert 60 <= many.mem_per_live_mb < 70


def test_region_target_sums_to_lives():
    r = ytingest._round_keep_total
    assert r({"지역 A": 0.5, "지역 B": 0.5}) == {"지역 A": 1, "지역 B": 0}  # 옛 화면: 목표 0 · 0
    assert r({"지역 A": 25.0, "지역 B": 25.0}) == {"지역 A": 25, "지역 B": 25}
    assert r({"지역 A": 12.5, "지역 B": 12.5}) == {"지역 A": 13, "지역 B": 12}
    assert r({"지역 A": 0.0, "지역 B": 0.0}) == {"지역 A": 0, "지역 B": 0}
