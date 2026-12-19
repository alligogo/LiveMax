"""관제 보고 (1.0.2) — 형식·서명·압축·주소 이동·꺼짐일 때 아무것도 안 함·설정 화면 API·실제 PHP 예제 수신."""

import gzip
import hashlib
import hmac
import json
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from livemax import report

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"Origin": "https://testserver"}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(k, "127.0.0.1,localhost")


class _Sink:
    """작은 받는 서버: 받은 요청을 모아 둔다. path 별 동작: /ok 200 · /fail 500 · /r307,/r302 → /ok 로 이동."""

    def __init__(self):
        self.got = []
        sink = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                sink.got.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                if self.path in ("/r307", "/r302"):
                    self.send_response(int(self.path[2:]))
                    self.send_header("Location", "/ok")
                    self.end_headers()
                    return
                code = 500 if self.path == "/fail" else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"OK" if code == 200 else "서버 오류".encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def sink():
    s = _Sink()
    yield s
    s.close()


OV = {
    "version": "2e04433da7b24a8246915d024ceb7268ac927b0f", "uptime_since": 1000.0,
    "system": {"cpu_pct": 33.456, "mem_used_mb": 3000, "mem_total_mb": 7600, "disk_pct": 15.3, "net_tx_mbps": 257.0},
    "channels": [{"id": "ch1", "name": "재즈", "description": "x", "url": "https://youtube.com/@x", "logo": "/l"},
                 {"id": "ch2", "name": "빈 채널"}],
    "lives": [
        {"id": "live1", "name": "LIVE 1", "channel_id": "ch1", "status": "ok", "key_masked": "****9z9z", "message": ""},
        {"id": "live2", "name": "LIVE 2", "channel_id": "ch1", "status": "down", "key_masked": "****aaaa", "message": "송출 끊김"},
        {"id": "live3", "name": "LIVE 3", "channel_id": None, "status": "stopped", "message": ""},
        {"id": "live4", "name": "LIVE 4", "channel_id": "ch1", "status": "waiting", "message": ""},
    ],
    "alerts": [{"level": "error", "ts": None, "message": "LIVE 2: 시청자 끊김"},
               {"level": "warn", "ts": 1.0, "message": "아주 옛날 알림"}],
}


def _ov(now):
    o = json.loads(json.dumps(OV))
    o["alerts"][0]["ts"] = now - 60
    return o


def test_build_minimal_and_no_secrets(settings):
    now = 2_000_000.0
    settings["server_name"] = "LIVE 1"
    settings["report"]["dashboard_url"] = "https://live1.example.com"
    r = report.build(_ov(now), settings, now=now, sid="abc123")
    assert r["schema"] == 1 and r["sent_at"] == int(now)
    s = r["server"]
    assert (s["id"], s["name"], s["dashboard_url"], s["status"], s["reason"]) == ("abc123", "LIVE 1", "https://live1.example.com", "bad", "LIVE 2: 시청자 끊김")
    assert s["build"] == "2e04433da7b2" and s["mem_pct"] == 39.5 and s["cpu_pct"] == 33.5
    assert r["counts"] == {"total": 4, "ok": 1, "warn": 0, "down": 1, "restarting": 0, "idle": 2}
    assert r["channels"] == [{"id": "ch1", "name": "재즈", "lives": 3}, {"id": "ch2", "name": "빈 채널", "lives": 0}]
    assert r["lives"][1] == {"id": "live2", "name": "LIVE 2", "channel_id": "ch1", "status": "down", "note": "송출 끊김"}
    assert set(r["lives"][0]) == {"id", "name", "channel_id", "status"}
    assert r["problems"] == ["LIVE 2: 시청자 끊김"]  # 1시간 넘은 알림은 안 보냄
    txt = json.dumps(r, ensure_ascii=False)
    for secret_ish in ("9z9z", "aaaa", "key", "youtube.com", "description", "logo"):
        assert secret_ish not in txt
    ok = report.build({**_ov(now), "lives": [OV["lives"][0]], "alerts": []}, settings, now=now)
    assert ok["server"]["status"] == "ok" and ok["server"]["reason"] == ""


def test_encode_signature_and_gzip():
    p = {"schema": 1, "server": {"name": "한글"}}
    body, h = report.encode(p, "s3cret-key-16chars", True, now=1234)
    raw = gzip.decompress(body)
    assert json.loads(raw) == p and h["Content-Encoding"] == "gzip" and h["X-LiveMax-Time"] == "1234"
    want = "sha256=" + hmac.new(b"s3cret-key-16chars", b"1234." + raw, hashlib.sha256).hexdigest()
    assert h["X-LiveMax-Signature"] == want and h["X-LiveMax-Schema"] == "1"
    body2, h2 = report.encode(p, "", False)
    assert json.loads(body2) == p and "X-LiveMax-Signature" not in h2 and "Content-Encoding" not in h2


def test_post_ok_fail_redirect_and_refused(sink):
    body, h = report.encode({"a": 1}, "", False)
    assert report.post(sink.base + "/ok", body, h)["ok"]
    r = report.post(sink.base + "/fail", body, h)
    assert not r["ok"] and r["code"] == 500 and "서버 오류" in r["msg"]
    for p in ("/r307", "/r302"):  # 이동해도 같은 내용을 다시 POST
        n = len(sink.got)
        r = report.post(sink.base + p, body, h)
        assert r["ok"] and r["url"].endswith("/ok") and sink.got[-1]["body"] == body and len(sink.got) == n + 2
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    r = report.post(f"http://127.0.0.1:{port}/x", body, h, timeout=2)
    assert not r["ok"] and r["code"] is None and r["msg"]


def test_disabled_does_nothing(paths, settings, monkeypatch, sink):
    """꺼져 있으면 화면 데이터도 안 만들고(source 안 부름) 아무 데도 안 보낸다 — 주소가 있어도."""
    monkeypatch.setattr(report, "CHECK_S", 0.02)
    calls = []
    settings["report"].update(enabled=False, urls=[sink.base + "/ok"])
    rep = report.Reporter(paths, settings, source=lambda: calls.append(1) or OV)
    stop = threading.Event()
    t = threading.Thread(target=rep.run, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.3)
    assert calls == [] and sink.got == [] and not (paths.state / "server.id").exists()
    settings["report"]["enabled"] = True  # 켜면 (재시작 없이) 바로 보냄
    deadline = time.time() + 3
    while not sink.got and time.time() < deadline:
        time.sleep(0.05)
    stop.set()
    assert len(sink.got) == 1 and calls == [1]  # 1분 간격 — 한 번만
    got = json.loads(gzip.decompress(sink.got[0]["body"]))
    assert got["server"]["id"] == (paths.state / "server.id").read_text() and rep.status()[0]["ok"]


def test_server_id_is_stable(paths):
    a = report.server_id(paths)
    assert len(a) == 16 and report.server_id(paths) == a


def test_api_settings_test_and_view(client, sink):
    from test_api import _ready
    _ready(client)
    put = lambda b: client.put("/api/system/report", json=b, headers=ORIGIN)  # noqa: E731
    v = client.get("/api/system").json()["report"]
    assert v["enabled"] is False and v["urls"] == [] and v["has_key"] is False and v["schema"] == 1
    assert put({"enabled": True}).status_code == 400  # 주소 없이 켤 수 없음
    assert put({"urls": "ftp://x"}).status_code == 400 and put({"interval_min": 9}).status_code == 400
    assert put({"urls": "\n".join(f"https://a{i}.com" for i in range(6))}).status_code == 400
    assert put({"key": "short"}).status_code == 400
    r = put({"urls": sink.base + "/ok\n\n", "interval_min": 3, "gzip": False, "gen_key": True}).json()
    key = r["new_key"]
    assert len(key) >= 40 and r["report"]["has_key"] and r["report"]["urls"] == [sink.base + "/ok"]
    kf = client.core.paths.secrets / "report.key"
    assert kf.read_text().strip() == key and (kf.stat().st_mode & 0o777) == 0o600
    assert "new_key" not in client.get("/api/system").text and key not in client.get("/api/system").text
    t = client.post("/api/system/report/test", headers=ORIGIN).json()  # 꺼져 있어도 테스트는 보냄
    assert t["results"][0]["ok"] and t["report"]["last"][0]["ok"]
    g = sink.got[-1]
    raw = g["body"]  # gzip 끔
    ts = g["headers"]["x-livemax-time"]
    assert g["headers"]["x-livemax-signature"] == "sha256=" + hmac.new(key.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    body = json.loads(raw)
    assert body["counts"]["total"] == 0 and body["server"]["release"]
    s = client.core.settings["report"]
    assert (s["enabled"], s["interval_min"], s["gzip"]) == (False, 3, False)
    assert put({"enabled": True}).json()["report"]["enabled"] is True
    assert put({"clear_key": True}).json()["report"]["has_key"] is False


@pytest.mark.skipif(shutil.which("php") is None, reason="php 없음")
def test_php_reference_receiver(tmp_path, paths, settings):
    """docs/control-receiver/receive.php 를 실제 PHP 로 — 서명·gzip·최신 1개 저장·잘못된 서명 거절."""
    www = tmp_path / "www"
    www.mkdir()
    src = (ROOT / "docs" / "control-receiver" / "receive.php").read_text(encoding="utf-8")
    key = "test-secret-key-0123456789"
    (www / "receive.php").write_text(src.replace("LiveMax-설정의-비밀키-여기에", key), encoding="utf-8")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen(["php", "-S", f"127.0.0.1:{port}", "-t", str(www)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        url = f"http://127.0.0.1:{port}/receive.php"
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        from livemax import secrets as lsec
        lsec.write_secret(report.key_file(paths), key)
        settings["report"].update(urls=[url], gzip=True)
        rep = report.Reporter(paths, settings, source=lambda: _ov(time.time()))
        res = rep.send_now()
        assert res[0]["ok"] and res[0]["msg"] == "OK", res
        sid = report.server_id(paths)
        saved = json.loads((www / "data" / f"{sid}.json").read_text(encoding="utf-8"))
        assert saved["counts"]["down"] == 1 and saved["server"]["id"] == sid and saved["received_at"] > 0
        settings["report"]["gzip"] = False
        assert rep.send_now()[0]["ok"] and len(list((www / "data").glob("*.json"))) == 1  # 최신 1개만
        lsec.write_secret(report.key_file(paths), "wrong-secret-key-0000000")
        bad = rep.send_now()[0]
        assert not bad["ok"] and bad["code"] == 401 and "bad signature" in bad["msg"]
    finally:
        proc.terminate()
        proc.wait(5)
