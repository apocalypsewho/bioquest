#!/bin/bash
# Starts the API (internal) and the web app (public port) in one container.
# If either process dies (e.g. the API is killed for using too much memory), the container exits so the host
# restarts it, instead of serving a web app whose API is gone.
set -e
cd /app/backend
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
API_PID=$!
# wait for the API so the first page load doesn't hit a 502
for i in $(seq 1 60); do
  python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/sources')" 2>/dev/null && break
  kill -0 $API_PID 2>/dev/null || { echo "API failed to start"; exit 1; }
  sleep 1
done
cd /app/frontend
node node_modules/next/dist/bin/next start -H 0.0.0.0 -p "${PORT:-10000}" &
WEB_PID=$!
trap 'kill $API_PID $WEB_PID 2>/dev/null' TERM INT
set +e
wait -n $API_PID $WEB_PID
code=$?
echo "A BIOQUEST process exited (code $code); stopping the container so it is restarted."
kill $API_PID $WEB_PID 2>/dev/null
exit 1
