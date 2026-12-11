#!/bin/bash
# Start a fresh `connect` session and open the Connect UI link in the user's own Firefox.
cd "$(dirname "$0")/../youtube-uploader" || exit 1
pkill -f "[c]li.ts connect" 2>/dev/null
sleep 1
nohup npm run yt -- connect > /tmp/yt-connect.log 2>&1 &
for _ in $(seq 1 30); do
  TOKEN=$(grep -o "session_token=[a-z_0-9]*" /tmp/yt-connect.log 2>/dev/null | head -1 | cut -d= -f2)
  [ -n "$TOKEN" ] && break
  sleep 1
done
[ -z "$TOKEN" ] && { echo "no session token in log:"; cat /tmp/yt-connect.log; exit 1; }
URL="http://localhost:3009/?session_token=${TOKEN}&apiURL=http%3A%2F%2Flocalhost%3A3003"
echo "$URL" > /tmp/connect-url.txt
DISPLAY=:0 firefox "$URL" >/dev/null 2>&1 &
echo "opened in your Firefox:"
cat /tmp/connect-url.txt
