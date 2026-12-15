#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python_cmd=${PYTHON:-python3.12}
command -v "$python_cmd" >/dev/null || { echo 'Install Python 3.12 first (or set PYTHON to its executable).' >&2; exit 2; }
command -v node >/dev/null || { echo 'Install Node.js 20+ first.' >&2; exit 2; }
command -v npm >/dev/null || { echo 'Install npm first.' >&2; exit 2; }
"$python_cmd" -c 'import sys,sqlite3,venv; assert sys.version_info[:2]==(3,12), "Python 3.12 required"'
node -e 'if(Number(process.versions.node.split(".")[0])<20)throw Error("Node.js 20+ required")'
npm --version >/dev/null
command -v make >/dev/null || { echo 'Install make first.' >&2; exit 2; }
venv_dir=${VENV:-.venv}
[ -x "$venv_dir/bin/python" ] || "$python_cmd" -m venv "$venv_dir"
"$venv_dir/bin/python" -c 'import sys; assert sys.version_info[:2]==(3,12), "Existing virtual environment must use Python 3.12"'
printf '\n[1/3] Installing backend, LangGraph, OpenAI SDK and test dependencies...\n'
"$venv_dir/bin/python" -m pip install -r requirements.txt
"$venv_dir/bin/python" -m pip check
printf '\n[2/3] Installing frontend dependencies from package-lock.json...\n'
(cd frontend/stock-market-simulation && npm ci && node -e "for (const name of ['next/package.json','react','typescript']) require.resolve(name); console.log('Frontend dependencies resolved')")
[ -f frontend/stock-market-simulation/.env.local ] || cp frontend/stock-market-simulation/.env.example frontend/stock-market-simulation/.env.local
mkdir -p data .local-only/experiments
printf '\n[3/3] Checking backend and offline execution imports...\n'
PYTHONPATH=src:tests/agents "$venv_dir/bin/python" -c 'import stock_radar.api.main,langgraph,openai,stock_radar_scenario; print("Backend and offline scenario imports passed")'
cat <<'NEXT'

Setup complete: backend .venv and frontend node_modules are prepared.
No environment activation is required; make uses the project environment.

Run:
  make demo         Offline E3 example; no key or private database required
  make dev          Start backend and frontend together (Ctrl+C stops both)
  make backend      Backend only, for a separate terminal
  make frontend     Frontend only, for a separate terminal
  make help         Complete command list
  make results      Included measured research findings

After make dev:
  Frontend: http://localhost:3000
  API docs: http://127.0.0.1:8000/docs

Read:
  README.md
  docs/final_project/evidence/README.md
  docs/final_project/openai/README.md
  docs/final_project/report/Suman_Gautam_Stock_Radar.pdf

Setup did not ingest financial data or execute model inference.
NEXT
