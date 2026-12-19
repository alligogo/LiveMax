<?php
// LiveMax 관제 보고 받는 쪽 — 예제 (schema 1). 관제 사이트를 만들 때 출발점.
// 하는 일: 서명 확인 → (압축이면) 풀기 → 서버마다 '최신 1개' 만 덮어쓰기. 기록은 쌓지 않는다 (호스팅 용량 아낌).
// 설정: 아래 SECRET 을 LiveMax 설정 > 관제 보고 의 비밀키와 같게. DATA_DIR 은 웹에서 못 여는 곳이 좋다.
const SECRET = 'LiveMax-설정의-비밀키-여기에';
const DATA_DIR = __DIR__ . '/data';
const MAX_SKEW = 300;            // 보낸 시각과 5분 넘게 차이 나면 거절 (옛 보고 재전송 막기)
const MAX_BODY = 1048576;        // 1MB 넘으면 거절

header('Content-Type: text/plain; charset=utf-8');
if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') { http_response_code(405); exit('POST only'); }
$raw = file_get_contents('php://input', false, null, 0, MAX_BODY + 1);
if ($raw === false || strlen($raw) > MAX_BODY) { http_response_code(413); exit('too large'); }
// 압축: 첫 두 바이트가 1f 8b 이면 gzip (호스팅이 이미 풀어 줬으면 그냥 JSON)
if (strncmp($raw, "\x1f\x8b", 2) === 0) {
    $raw = gzdecode($raw);
    if ($raw === false) { http_response_code(400); exit('bad gzip'); }
}
$ts = $_SERVER['HTTP_X_LIVEMAX_TIME'] ?? '';
$sig = $_SERVER['HTTP_X_LIVEMAX_SIGNATURE'] ?? '';
if (SECRET !== '') {
    if (!ctype_digit($ts) || abs(time() - (int)$ts) > MAX_SKEW) { http_response_code(401); exit('bad time'); }
    // 서명 = HMAC-SHA256(비밀키, "<시각>." + 압축 전 JSON)
    $want = 'sha256=' . hash_hmac('sha256', $ts . '.' . $raw, SECRET);
    if (!hash_equals($want, $sig)) { http_response_code(401); exit('bad signature'); }
}
$r = json_decode($raw, true);
if (!is_array($r) || ($r['schema'] ?? 0) < 1 || !isset($r['server'])) { http_response_code(400); exit('bad body'); }
// 서버 구분: server.id (서버마다 처음 한 번 만들어지는 바뀌지 않는 번호 — 이름이 같거나 바뀌어도 안 섞임)
$id = preg_replace('/[^A-Za-z0-9_-]/', '_', (string)($r['server']['id'] ?? ''));
if ($id === '') { http_response_code(400); exit('no server id'); }
if (!is_dir(DATA_DIR)) { mkdir(DATA_DIR, 0700, true); }
$r['received_at'] = time();
$tmp = DATA_DIR . "/.$id.tmp";
file_put_contents($tmp, json_encode($r, JSON_UNESCAPED_UNICODE), LOCK_EX);
rename($tmp, DATA_DIR . "/$id.json");   // 최신 1개만 (덮어쓰기)
echo 'OK';
