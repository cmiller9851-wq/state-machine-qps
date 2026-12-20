"""Fail-closed HTTP entrypoint. Health only unless a token is configured."""
import os, secrets
from fastapi import FastAPI, Header, HTTPException, Request
from state_machine_qps import StateMachineQPS, FRAME_DELIMITER
import json
app = FastAPI(title="state-machine-qps")
_gateway = StateMachineQPS()
@app.get("/healthz")
def healthz(): return {"status": "ok"}
@app.post("/process")
async def process(request: Request, x_api_token: str = Header(default="")):
    expected = os.environ.get("STATE_MACHINE_API_TOKEN", "")
    if not expected or not secrets.compare_digest(x_api_token, expected):
        raise HTTPException(status_code=503, detail="not configured or unauthorized")
    body = await request.json()
    return _gateway.process_framed_payload(json.dumps(body).encode())
