#!/usr/bin/env bash
# B1-9 冒烟：起入口 + stub 子进程，curl 各条线，逐项打勾，最后全停掉。
# 只跑本机 loopback，不碰 Box、不碰他笔记本、不花钱。
set -u
cd "$(dirname "$0")"

PORT=18795
CHILD_PORT=18080
BASE="http://127.0.0.1:$PORT"
PASS=0; FAIL=0

ok()   { echo "PASS: $1"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $1"; FAIL=$((FAIL+1)); }

# 干净的冒烟环境（token 现场生成，只存本机文件）
rm -rf run-smoke
mkdir -p run-smoke/roots/demo
printf 'hello smoke\n' > run-smoke/roots/demo/hello.txt
cat > run-smoke/config.json <<EOF
{"profile":"development","port":$PORT,"child_port":$CHILD_PORT,
 "token_file":"run-smoke/token","log_file":"run-smoke/audit.log",
 "allowlist":["127.0.0.1/32"],
 "roots":{"demo":{"path":"run-smoke/roots/demo","read":true,"write":true}}}
EOF

PYTHONPATH=. python3 -m notebook_agent.main --config run-smoke/config.json \
  --base-dir run-smoke > run-smoke/server.log 2>&1 &
SERVER_PID=$!
trap 'kill $SERVER_PID 2>/dev/null; wait $SERVER_PID 2>/dev/null; true' EXIT

TOKEN=""
for i in $(seq 1 50); do
  [ -f run-smoke/token ] && TOKEN=$(cat run-smoke/token) && break
  sleep 0.1
done
[ -n "$TOKEN" ] && ok "token generated (43 chars: ${#TOKEN})" || bad "token not generated"

# 等入口起来
for i in $(seq 1 50); do
  curl -s -o /dev/null "$BASE/api/health" && break
  sleep 0.1
done

# 1. health 免鉴权、只返回状态
BODY=$(curl -s "$BASE/api/health")
[ "$BODY" = '{"status": "ok"}' ] && ok "health no-auth -> $BODY" || bad "health: $BODY"

# 2. 文件线无令牌 401
CODE=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/agent/v1/roots")
[ "$CODE" = "401" ] && ok "roots without token -> 401" || bad "roots without token -> $CODE"

# 3. roots / list / read（有令牌）
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BASE/agent/v1/roots")
[ "$CODE" = "200" ] && ok "roots with token -> 200" || bad "roots with token -> $CODE"
BODY=$(curl -s -H "Authorization: Bearer $TOKEN" "$BASE/agent/v1/list?root=demo&path=")
echo "$BODY" | grep -q hello.txt && ok "list demo -> hello.txt" || bad "list: $BODY"
BODY=$(curl -s -H "Authorization: Bearer $TOKEN" "$BASE/agent/v1/read?root=demo&path=hello.txt&raw=1")
[ "$BODY" = "hello smoke" ] && ok "read hello.txt -> content" || bad "read: $BODY"

# 4. write + 读回
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"root":"demo","path":"w.txt","content":"smoke-write"}' "$BASE/agent/v1/write")
[ "$CODE" = "200" ] && [ "$(cat run-smoke/roots/demo/w.txt)" = "smoke-write" ] \
  && ok "write w.txt -> disk" || bad "write -> $CODE"

# 5. 根外写 403
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"root":"demo","path":"../escape.txt","content":"x"}' "$BASE/agent/v1/write")
[ "$CODE" = "403" ] && ok "write ../escape.txt -> 403" || bad "escape write -> $CODE"

# 6. 桌面线 tools/list（代理，21 个工具）
BODY=$(curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "$BASE/desktop/mcp")
N=$(echo "$BODY" | python3 -c "import json,sys; print(len(json.load(sys.stdin)['result']['tools']))")
[ "$N" = "21" ] && ok "desktop tools/list -> 21 tools" || bad "tools/list count: $N"
echo "$BODY" | grep -q Snapshot && ok "tools/list contains Snapshot" || bad "no Snapshot in tools/list"

# 7. 桌面线无令牌 401
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "$BASE/desktop/mcp")
[ "$CODE" = "401" ] && ok "desktop without token -> 401" || bad "desktop without token -> $CODE"

# 8. 杀子进程 → 监管器重启（日志里有 restarted）
CHILD_PID=$(pgrep -f "stub_child.*--port $CHILD_PORT" | head -1)
if [ -n "$CHILD_PID" ]; then
  kill -9 "$CHILD_PID"
  sleep 4
  grep -q "restarted" run-smoke/audit.log && ok "child killed -> supervisor restarted" \
    || bad "no restart in audit log"
  # 重启后桌面线仍通
  CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "$BASE/desktop/mcp")
  [ "$CODE" = "200" ] && ok "desktop line works after restart" || bad "desktop after restart -> $CODE"
else
  bad "stub child pid not found"
fi

# 9. 日志里无令牌原文
grep -q "$TOKEN" run-smoke/audit.log && bad "token leaked into audit log" \
  || ok "token not in audit log"

echo "---"
echo "smoke: $PASS passed, $FAIL failed"
[ "$FAIL" = "0" ]
