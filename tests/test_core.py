"""v2 핵심: 설정 자동 배정, 영상 목록, 정리 안전장치, 감시 판정, 용량, 마스킹."""

import logging
import os
import time
from datetime import datetime, timezone

import pytest

from livemax import capacity, catalog, cleanup, concat, config, db, secrets
from livemax.config import ConfigError, LiveStore
from conftest import make_live


# ---------------------------------------------------------------- 설정
def test_store_auto_assigns_id_port_slot(paths, settings):
    st = LiveStore(paths, settings)
    a = st.new("A"); a.video_folders, a.audio_folders = ["v"], ["a"]; st.save(a)
    b = st.new("B"); b.video_folders, b.audio_folders = ["v"], ["a"]; st.save(b)
    assert (a.id, b.id) == ("live1", "live2")
    assert a.harbor_port != b.harbor_port and a.restart_slot != b.restart_slot
    st.delete("live1")
    c = st.new("C")
    # 1.0.4: 번호는 다시 쓰지 않는다 (옛 기록·음악 묶음 흔적이 섞이지 않게). 포트·재시작 칸은 빈 것을 다시 씀
    assert c.id == "live3" and c.harbor_port == a.harbor_port and c.restart_slot == a.restart_slot


def test_restart_times_are_staggered(settings):
    times = {make_live(id=f"live{i}", restart_slot=i).restart_time_utc(settings) for i in range(15)}
    assert len(times) == 15  # 같은 시각 재시작 없음 (DESIGN 11-6)
    assert make_live(restart_slot=1).restart_time_utc(settings) == "19:02"  # 기본 19:00 UTC = 한국 04:00 (v2.26)


def test_restart_schedule_per_channel_two_minutes_apart(settings):
    """v2.26 채널별 일일 재시작: 채널 시각(한국)부터 이름순 2분 간격, 다른 채널과 겹치면 뒤로 — 서버 전체에서 같은 2분 없음."""
    from types import SimpleNamespace as NS

    from livemax import config

    a = [make_live(id=f"live{i}", name=f"LIVE {n}", channel_id="ch1") for i, n in ((1, 6), (2, 7), (16, 1), (17, 2), (18, 10))]
    b = [make_live(id=f"live{20 + i}", name=f"B {i}", channel_id="ch2") for i in range(1, 4)]
    c = [make_live(id="live30", name="C 1", channel_id="ch3")]
    lone = [make_live(id="live40", name="혼자")]
    chs = {"ch1": NS(restart_kst="04:00"), "ch2": NS(restart_kst="04:04"), "ch3": NS(restart_kst="23:59")}
    s = config.restart_schedule(a + b + c + lone, chs, settings)
    kst = {k: config.utc_min_to_kst(v) for k, v in s.items()}
    # ch1: 이름순 LIVE 1, 2, 6, 7, 10 → 04:00 ~ 04:08
    assert [kst[x] for x in ("live16", "live17", "live1", "live2", "live18")] == ["04:00", "04:02", "04:04", "04:06", "04:08"]
    assert kst["live40"] == "04:10"     # 채널 없음 → 기본 04:00 (ch1 과 같은 시각이라 ch1 뒤로)
    # ch2 는 04:04 를 원했지만 앞 시각(04:00) 줄이 04:10 까지 차서 04:12 부터
    assert [kst[f"live{20 + i}"] for i in range(1, 4)] == ["04:12", "04:14", "04:16"]
    assert kst["live30"] == "23:58"     # 2분 칸에 맞춤 (23:59 → 23:58 칸)
    assert len(set(s.values())) == len(s)  # 같은 칸 없음
    # 하루 끝을 넘어도 다음 날 0시대로 이어짐
    d = [make_live(id=f"live{50 + i}", name=f"D {i}", channel_id="ch4") for i in range(1, 4)]
    s2 = config.restart_schedule(d, {"ch4": NS(restart_kst="23:58")}, settings)
    assert [config.utc_min_to_kst(s2[f"live{50 + i}"]) for i in range(1, 4)] == ["23:58", "00:00", "00:02"]


@pytest.mark.parametrize("field,value", [("video_folders", []), ("audio_folders", []), ("name", " "),
                                         ("audio_mode", "x"), ("crossfade", 11), ("timer_mode", "x"),
                                         ("timer_gap_minutes", 0)])
def test_validation_rejects(field, value):
    lv = make_live(**{field: value})
    with pytest.raises(ConfigError):
        lv.validate()


def test_timer_end_at():
    assert make_live().timer_end_at(1000.0) is None
    assert make_live(timer_mode="duration", timer_minutes=710).timer_end_at(1000.0) == 1000.0 + 710 * 60
    assert make_live(timer_mode="until", timer_until=5000.0).timer_end_at(1000.0) == 5000.0
    with pytest.raises(ConfigError):
        make_live(timer_mode="until", timer_until=0).validate()
    with pytest.raises(ConfigError):
        make_live(timer_mode="duration", timer_minutes=5).validate()


def test_old_yaml_with_bitrate_still_loads():
    lv = config.live_from_dict({"id": "live1", "name": "x", "bitrate": "5500k", "video_folders": ["a"],
                                "audio_folders": ["b"], "harbor_port": 8101})
    assert lv.timer_mode == "off" and "bitrate" not in lv.to_dict()


@pytest.mark.parametrize("name,ok", [("morning", True), ("저녁 재즈", True), ("_incoming", False), ("a/b", False), ("x#{y}", False)])
def test_folder_names(name, ok):
    assert config.valid_folder_name(name) is ok


# ---------------------------------------------------------------- 영상 목록
def _clips(paths, folders, n=3, dur=60.0):
    conn = db.connect(paths.db)
    for f in folders:
        (paths.video / f).mkdir(parents=True, exist_ok=True)
        for i in range(n):
            p = paths.video / f / f"{f}{i}.mp4"
            p.write_bytes(b"x")
            catalog.upsert(conn, "video", f, p, dur, 5500)
    return conn


def test_concat_covers_24h_without_back_to_back_repeats(paths, settings):
    conn = _clips(paths, ["morning", "night"], n=3, dur=59.9)
    lv = make_live(video_folders=["morning", "night"])
    entries = concat.build(lv, paths, conn, 24, 45, seed=1)
    assert entries[-1].offset + entries[-1].duration >= 24 * 3600 + 45 * 60
    assert all(a.path != b.path for a, b in zip(entries, entries[1:]))
    assert {e.path.parent.name for e in entries} == {"morning", "night"}


def test_concat_empty_folder_errors(paths, settings):
    conn = db.connect(paths.db)
    with pytest.raises(concat.ConcatError):
        concat.build(make_live(video_folders=["none"]), paths, conn)


def test_concat_current_clip(paths, settings):
    conn = _clips(paths, ["morning"], n=2)
    lv = make_live()
    entries = concat.build(lv, paths, conn, 1, 0)
    p = concat.write(lv, paths, entries, datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert concat.current_clip(p.with_suffix(".json"), 125)["path"] == str(entries[2].path)


# ---------------------------------------------------------------- 정리 안전장치
def test_cleanup_never_deletes_media_originals(paths):
    (paths.video / "m").mkdir()
    f = paths.video / "m" / "clip.mp4"
    f.write_bytes(b"x")
    with pytest.raises(cleanup.ProtectedPathError):
        cleanup.safe_unlink(paths, f, cleanup.Report(), "t")
    assert f.exists()


def test_cleanup_run_removes_old_rejected_keeps_originals(paths, settings):
    (paths.rejected / "video").mkdir(parents=True)
    old = paths.rejected / "video" / "old.mp4"; old.write_bytes(b"x")
    t = time.time() - 8 * 86400; os.utime(old, (t, t))
    (paths.video / "m").mkdir(); orig = paths.video / "m" / "keep.mp4"; orig.write_bytes(b"x"); os.utime(orig, (t, t))
    cleanup.run(paths, settings)
    assert not old.exists() and orig.exists()


# ---------------------------------------------------------------- 감시 판정
class _FakeSup:
    def __init__(self, paths, settings):
        self.paths, self.settings = paths, settings


def _proc(paths, settings, **st):
    from livemax.supervisor import LiveProc
    p = LiveProc(_FakeSup(paths, settings), "live1")
    p.desired = True
    now = 1_000_000.0
    p.st.update({"state": "running", "ffmpeg_started_at": now - 600, "progress_at": now - 1, "speed": 1.0, **st})
    return p, now


def test_watch_healthy(paths, settings):
    p, now = _proc(paths, settings)
    assert p.watch(now) is None


def test_watch_stall(paths, settings):
    p, now = _proc(paths, settings, progress_at=1_000_000.0 - 40)
    assert "정지" in p.watch(now)


def test_watch_low_speed_needs_grace(paths, settings):
    p, now = _proc(paths, settings, speed=0.8)
    assert p.watch(now) is None
    p.st["progress_at"] = now + 59
    assert "speed" in p.watch(now + 61)


def test_watch_startup_grace(paths, settings):
    p, now = _proc(paths, settings, ffmpeg_started_at=1_000_000.0 - 5, progress_at=1_000_000.0 - 100)
    assert p.watch(now) is None


# ---------------------------------------------------------------- 용량 / 비밀
def test_capacity_traffic_bound_when_limit_set(settings):
    """한도가 있는 업체(예: Contabo 32TB): 월 트래픽이 먼저 막힌다 — 목표 = 한도의 87.5% (28TB)."""
    cfg = {**settings["capacity"], "monthly_traffic_tb": 32, "port_mbit": 200}
    cap = capacity.compute(cfg, [5500] * 10, None, 58, 10, 3000, 8000, now=datetime(2026, 11, 15, tzinfo=timezone.utc),
                           live_cpu=[3.0] * 10, running=10, cores=4)
    assert 17 < cap.projected_tb < 20 and cap.limiting == "traffic" and not cap.traffic_unlimited
    assert cap.target_tb == 28 and cap.limit_tb == 32
    assert cap.can_add == int((28 - cap.projected_tb) // cap.per_live_tb)


def test_capacity_unlimited_traffic_is_memory_bound(settings):
    """OVH VPS-2 실측(라이브 5개: 메모리 1286/7751MB, CPU 2.5%, 송신 26Mbps): 트래픽 무제한이면 메모리가 먼저 막힌다."""
    cap = capacity.compute(settings["capacity"], [5000] * 5, 2.4e9, 26, 2.5, 1286, 7751,
                           now=datetime(2026, 11, 15, tzinfo=timezone.utc), live_cpu=[2.0] * 5, running=5, cores=4)
    assert cap.traffic_unlimited and "traffic" not in cap.options
    assert cap.limiting == "ram"
    assert 140 < cap.mem_per_live_mb < 160  # (1286 - 550) / 5 ≈ 147
    assert cap.can_add == int((7751 - 700 - 1286) // cap.mem_per_live_mb)  # 약 39개 더
    assert cap.options["cpu"] == 95 and cap.options["bandwidth"] > 80  # CPU (50%−2.5%)÷0.5% · 회선 50%=500Mbps — 한참 남음
    assert abs(cap.cpu_per_live_pct - 0.5) < 1e-9  # 코어 1개 대비 2% ÷ 4코어


def test_capacity_counts_lives_not_yet_on_air(settings):
    """켜 두었지만 아직 안 올라온 라이브(부팅 중)의 몫은 미리 빼고 계산한다."""
    base = dict(now=datetime(2026, 11, 15, tzinfo=timezone.utc), live_cpu=[2.0] * 5, cores=4)
    on = capacity.compute(settings["capacity"], [5000] * 5, None, 26, 2.5, 1286, 7751, running=5, **base)
    more = capacity.compute(settings["capacity"], [5000] * 7, None, 26, 2.5, 1286, 7751, running=5, **base)
    assert more.can_add == on.can_add - 2


def test_capacity_defaults_with_no_lives(settings):
    cap = capacity.compute(settings["capacity"], [], None, 0.1, 1.2, 540, 7751,
                           now=datetime(2026, 11, 15, tzinfo=timezone.utc), running=0, cores=4)
    assert cap.mem_per_live_mb == 80 and cap.limiting == "ram"
    assert cap.can_add == int((7751 - 700 - 540) // 80)  # v2.17: 묶음 기본 80MB


def test_mask_and_redact(caplog):
    key = "abcd-efgh-ijkl-1a2b"
    assert secrets.mask(key) == "****1a2b"
    secrets.register_secret(key)
    lg = logging.getLogger("t"); lg.addFilter(secrets.Redactor())
    with caplog.at_level(logging.INFO):
        lg.info("rtmps://a.rtmps.youtube.com/live2/%s", key)
    assert key not in caplog.text


def test_m3u_mixes_all_songs_of_all_folders(paths):
    """여러 폴더를 골라도 곡 단위로 섞이도록 한 목록 (폴더별 50% 비중 버그 방지)."""
    from livemax import liquidsoap

    for folder, n in (("big", 5), ("small", 2)):
        (paths.audio / folder).mkdir(parents=True)
        for i in range(n):
            (paths.audio / folder / f"{folder}{i}.m4a").write_bytes(b"x")
    lv = make_live(audio_folders=["big", "small"])
    assert liquidsoap.write_m3u(lv, paths) is True
    m3u = liquidsoap.m3u_path(lv, paths)
    lines = m3u.read_text().splitlines()
    assert len(lines) == 7 and all(line.startswith("/") for line in lines)
    ino = m3u.stat().st_ino
    assert liquidsoap.write_m3u(lv, paths) is False  # 안 바뀌면 건드리지 않음
    (paths.audio / "small" / "small1.m4a").unlink()
    assert liquidsoap.write_m3u(lv, paths) is True
    assert m3u.stat().st_ino == ino and len(m3u.read_text().splitlines()) == 6  # 같은 파일에 덮어씀 (감시 유지)
    liq = liquidsoap.render(lv, paths, settings={"spec": {"audio": {"bitrate": "128k", "sample_rate": 44100, "channels": 2}}})
    assert liq.count("playlist(") == 1 and "random([" not in liq and "track_sensitive=false" in liq
