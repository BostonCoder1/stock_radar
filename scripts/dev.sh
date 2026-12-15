#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python_bin="${VENV:-$root/.venv}/bin/python"
if [ ! -x "$python_bin" ]; then
    echo "Run make setup first (or set VENV to an installed environment)." >&2
    exit 2
fi
printf 'Frontend: http://localhost:3000\nBackend: http://127.0.0.1:8000\n'

PYTHONPATH="$root/src:$root/tests/agents" "$python_bin" -m uvicorn \
    stock_radar.api.main:app --app-dir "$root/src" --host 127.0.0.1 --port 8000 &
backend_pid=$!
(cd "$root/frontend/stock-market-simulation" && exec node node_modules/next/dist/bin/next dev --hostname 127.0.0.1 --port 3000) &
frontend_pid=$!
stop_servers() {
    kill "$backend_pid" "$frontend_pid" 2>/dev/null || true
    wait "$backend_pid" "$frontend_pid" 2>/dev/null || true
}
trap stop_servers INT TERM EXIT
while kill -0 "$backend_pid" 2>/dev/null && kill -0 "$frontend_pid" 2>/dev/null; do
    sleep 1
done
echo "A development server stopped; shutting down this launch." >&2
exit 1
