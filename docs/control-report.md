# LiveMax 관제 보고 형식 (schema 1) — 1.0.2부터

관제 사이트를 만들 때 이 문서대로 받으면 된다. **송출 서버는 이 형식을 바꾸지 않는다.**
관제 사이트가 이 형식에 맞춘다 (운영 중 송출 서버 업데이트를 줄이기 위한 결정, 2026-12-19).

## 켜는 법 (각 송출 서버)

설정 → **관제 보고 (선택)** 칸에서 다음을 넣는다.

- 보낼 주소 (최대 5곳)
- 보고 간격 (1~5분)
- 압축 여부
- 이 서버 관리 화면 주소
- 비밀키

입력 후 '저장' → '테스트 보내기' → '관제 보고 켜기' 순서로 진행한다.

- 기본은 **꺼짐**이다. 꺼져 있으면 네트워크·DB·로그 모두 아무것도 하지 않는다.
- '테스트 보내기'는 꺼져 있어도 지금 한 번 보낸다. 결과는 '마지막 결과'에 남는다 (성공/실패 · 응답 코드 · 이유).
- 웹호스팅 없이 연결만 확인하려면 webhook.site 같은 요청 확인 사이트 주소를 넣고 테스트한다. 확인한 뒤에는 그 주소를 지운다.

## 요청

| 항목 | 값 |
|---|---|
| 방법 | `POST` (주소 이동 301/302/303/307/308 이면 새 주소로 같은 내용을 다시 POST, 최대 3번) |
| 본문 | JSON (UTF-8). 압축을 켜면 gzip 이고 `Content-Encoding: gzip`. **받는 쪽은 첫 두 바이트가 `1f 8b` 이면 풀면 된다** (호스팅이 대신 풀어 준 경우도 처리됨) |
| `X-LiveMax-Schema` | `1` |
| `X-LiveMax-Time` | 보낸 시각 (유닉스 초) |
| `X-LiveMax-Signature` | `sha256=` + HMAC-SHA256(비밀키, `"<X-LiveMax-Time>." + 압축 전 JSON 바이트`) 의 16진수. 비밀키가 없으면 이 머리글이 없다 |
| `User-Agent` | `LiveMax/<버전>` |
| 제한 시간 | 10초. 실패하면 다음 차례에 다시 보낸다 (쌓아 두었다가 몰아 보내지 않음) |

받는 쪽의 할 일:

- 서명을 확인한다 (`hash_equals`).
- 시각 차이가 5분을 넘으면 거절한다 (옛 보고를 다시 보내는 것 막기).
- 성공하면 2xx 로 답한다. 2xx 가 아니면 송출 서버 설정 화면에 '실패 · 응답 코드 · 답한 글 앞 120자'로 보인다.

## 본문 (schema 1)

```json
{
  "schema": 1,
  "sent_at": 1766140800,
  "server": {
    "id": "3f9c1a7b2e4d5c60",
    "name": "LIVE 1",
    "release": "1.0.2",
    "build": "2e04433da7b2",
    "uptime_since": 1765960000,
    "dashboard_url": "https://live1.example.com",
    "status": "ok",
    "reason": "",
    "cpu_pct": 33.5, "mem_pct": 40.1, "disk_pct": 15.3, "net_mbps": 257.0
  },
  "counts": {"total": 50, "ok": 50, "warn": 0, "down": 0, "restarting": 0, "idle": 0},
  "channels": [{"id": "ch1", "name": "재즈 채널", "lives": 10}],
  "lives": [
    {"id": "live1", "name": "LIVE 1", "channel_id": "ch1", "status": "ok"},
    {"id": "live7", "name": "LIVE 7", "channel_id": "ch1", "status": "down", "note": "송출 끊김 — 다시 연결"}
  ],
  "problems": ["LIVE 7: 시청자 끊김"]
}
```

### server

| 필드 | 뜻 |
|---|---|
| `id` | **서버 구분 키.** 서버마다 처음 한 번 만들어지는 바뀌지 않는 번호(`state/server.id`). 서버명이 같거나 바뀌어도 안 섞인다 |
| `name` | 설정의 서버명 (화면 표시용, 빈 값일 수 있음) |
| `release` / `build` | LiveMax 공식 버전 / 빌드 커밋 앞 12자 |
| `uptime_since` | LiveMax 가 켜진 시각 (유닉스 초) |
| `dashboard_url` | 이 서버 관리 화면 주소 (설정에서 넣은 값, 없으면 `null`). 관제에서 누르면 이리로 |
| `status` | `ok` 정상 · `warn` 주의 (경고·재시작 중 라이브가 있거나 최근 1시간 알림) · `bad` 중단된 라이브 있음 |
| `reason` | 주의·중단 이유 한 줄 (`problems` 첫 줄, 없으면 빈 글자) |
| `cpu_pct` `mem_pct` `disk_pct` `net_mbps` | 지금 값 (없으면 `null`) |

### counts

`total` = 전체 라이브 수. `ok` `warn` `down` `restarting` `idle` 의 합이다.

- `idle` = 대기중이거나 다음 방송을 기다리는 라이브 (문제 아님).

### channels / lives

- 채널: `id`, `name`, `lives`(그 채널 라이브 수)
- 라이브: `id`, `name`, `channel_id`(채널 없으면 `null`), `status`
- `status` 값은 송출 서버 화면과 같은 것을 쓴다: `ok` · `warn` · `down` · `restarting` · `stopped`(대기중) · `waiting`(다음 방송 대기)
- `note`: `warn`·`down` 일 때만, 이유 80자 이내

### problems

최근 1시간 안의 알림 (송출 서버 '알림' 칸과 같은 것) — 최대 5줄, 줄마다 120자 이내.

## 보내지 않는 것

스트림 키 · 비밀번호 · 썸네일 · 영상·음악 파일 목록 · 자세한 숫자·기록.
자세한 건 `dashboard_url` 로 그 서버에 직접 들어가서 본다.

## 관제 사이트 쪽 권장 (사용자 결정)

- 서버마다 **최신 1개만 덮어쓰기**. 기록은 상태가 바뀔 때만 한 줄.
- **소식 없음 알림**: 관제 사이트가 5분마다 `received_at` 을 확인한다. 10분 넘게 보고가 없으면 텔레그램으로 알린다 ("서버 2 — 10분째 소식 없음"). 다시 오면 "다시 연결됨".
  - 호스팅이 예약 작업(cron)을 지원하지 않으면 cron-job.org 같은 외부 서비스가 확인 페이지를 5분마다 부르게 한다.
- 표시는 색만으로 구분하지 않는다 (✓ / △ / ✗ 모양 + 글자). 사용자가 적록 색약이다.
- 보기 전용. 조작은 각 서버 관리 화면에서 한다.

## 예제

`docs/control-receiver/receive.php` — 서명 확인 · 압축 풀기 · 서버마다 최신 1개 저장.
LiveMax 테스트(`tests/test_report.py`)가 실제 PHP 로 이 예제를 돌려 확인한다 (PHP 가 있을 때).
