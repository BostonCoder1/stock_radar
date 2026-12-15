"""Read-only verification bridge; never part of frontend runtime or deployment."""
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(root / "src"), str(root / "tests/agents")]
from fastapi.testclient import TestClient
from stock_radar.api.main import app

with TestClient(app) as client:
    for line in sys.stdin:
        message = json.loads(line)
        try:
            response = client.request(message["method"], message["path"], json=message.get("json"))
            result = {"id": message["id"], "status": response.status_code, "body": response.json()}
        except Exception as error:
            result = {"id": message["id"], "status": 500, "body": {"detail": str(error)}}
        print(json.dumps(result), flush=True)
