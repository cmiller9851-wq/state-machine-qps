"""
Live Settlement Gateway — State-Machine-QPS
Optimized runtime for multi-rail settlements with cryptographic ledger and Stripe FIAT rail.
"""

from __future__ import annotations

import os
import json
import hashlib
import time
import logging
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, asdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_API = "https://api.stripe.com/v1"
BASE_LEDGER_CENTS = 10_233_000_00  # $10,233,000.00
SUPPORTED_RAILS = ("FIAT", "EVM", "SOLANA", "BITCOIN")
PROTOCOL_VERSION = "CRA_PROTOCOL_v2.1"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("settlement-gateway")

# ---------------------------------------------------------------------------
# Cryptographic primitives (double-horizon proof)
# ---------------------------------------------------------------------------
def double_horizon_proof(payload: bytes) -> str:
    h1 = hashlib.sha256(payload).digest()
    h2 = hashlib.sha384(h1).digest()
    h3 = hashlib.sha384(h2).digest()
    return hashlib.sha256(h3).hexdigest()

# ---------------------------------------------------------------------------
# Ledger state
# ---------------------------------------------------------------------------
@dataclass
class SettlementRecord:
    invoice_id: str
    rail: str
    amount_cents: int
    status: str
    timestamp: float
    prev_hash: str
    state_hash: str
    stripe_id: Optional[str] = None

class Ledger:
    def __init__(self):
        self.balance_cents = BASE_LEDGER_CENTS
        self.records: List[SettlementRecord] = []
        self.apex_hash = self._genesis()

    def _genesis(self) -> str:
        payload = f"GENESIS:{BASE_LEDGER_CENTS}:{PROTOCOL_VERSION}".encode()
        return double_horizon_proof(payload)

    def settle(self, invoice_id: str, rail: str, amount_cents: int, stripe_id: Optional[str] = None) -> SettlementRecord:
        rail = rail.upper()
        if rail not in SUPPORTED_RAILS:
            raise ValueError(f"Unsupported rail: {rail}")

        self.balance_cents += amount_cents
        ts = time.time()
        canonical = f"{invoice_id}:{rail}:{amount_cents}:{self.balance_cents}:{ts}:{self.apex_hash}"
        state_hash = double_horizon_proof(canonical.encode())

        rec = SettlementRecord(
            invoice_id=invoice_id,
            rail=rail,
            amount_cents=amount_cents,
            status="SETTLED",
            timestamp=ts,
            prev_hash=self.apex_hash,
            state_hash=state_hash,
            stripe_id=stripe_id,
        )
        self.records.append(rec)
        self.apex_hash = state_hash
        logger.info("Settled %s %s cents on %s → apex %s", invoice_id, amount_cents, rail, state_hash[:16])
        return rec

    def verify(self) -> tuple[bool, str, int]:
        bal = BASE_LEDGER_CENTS
        running = self._genesis()
        for r in self.records:
            bal += r.amount_cents
            canon = f"{r.invoice_id}:{r.rail}:{r.amount_cents}:{bal}:{r.timestamp}:{running}"
            running = double_horizon_proof(canon.encode())
        valid = running == self.apex_hash and bal == self.balance_cents
        return valid, running, bal

ledger = Ledger()

# ---------------------------------------------------------------------------
# Stripe client (live FIAT rail)
# ---------------------------------------------------------------------------
class StripeRail:
    def __init__(self, secret: str):
        self.secret = secret
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {secret}"},
            timeout=30.0,
        )

    async def close(self):
        await self.client.aclose()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=8))
    async def create_checkout_session(
        self,
        amount_cents: int,
        invoice_id: str,
        success_url: str,
        cancel_url: str,
        customer_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        data = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][product_data][name]": f"Settlement {invoice_id}",
            "line_items[0][price_data][unit_amount]": str(amount_cents),
            "line_items[0][quantity]": "1",
            "metadata[invoice_id]": invoice_id,
            "metadata[protocol]": PROTOCOL_VERSION,
        }
        if customer_email:
            data["customer_email"] = customer_email

        resp = await self.client.post(f"{STRIPE_API}/checkout/sessions", data=data)
        resp.raise_for_status()
        return resp.json()

    async def retrieve_session(self, session_id: str) -> Dict[str, Any]:
        resp = await self.client.get(f"{STRIPE_API}/checkout/sessions/{session_id}")
        resp.raise_for_status()
        return resp.json()

stripe_rail: Optional[StripeRail] = None

# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global stripe_rail
    if STRIPE_SECRET_KEY:
        stripe_rail = StripeRail(STRIPE_SECRET_KEY)
        logger.info("Stripe FIAT rail armed")
    else:
        logger.warning("STRIPE_SECRET_KEY not set — FIAT rail disabled")
    yield
    if stripe_rail:
        await stripe_rail.close()

app = FastAPI(
    title="State-Machine-QPS Settlement Gateway",
    version="2.1.0",
    description="Live multi-rail settlement engine with double-horizon ledger and Stripe FIAT rail",
    lifespan=lifespan,
)

class SettleRequest(BaseModel):
    invoice_id: str = Field(..., min_length=1, max_length=128)
    rail: str = Field(default="FIAT")
    amount_cents: int = Field(..., gt=0)
    customer_email: Optional[str] = None
    success_url: str = "https://example.com/success"
    cancel_url: str = "https://example.com/cancel"

class LedgerStatus(BaseModel):
    balance_usd: float
    apex_hash: str
    record_count: int
    verified: bool
    protocol: str

@app.get("/health")
async def health():
    return {"status": "healthy", "protocol": PROTOCOL_VERSION, "stripe_armed": bool(stripe_rail)}

@app.get("/ledger", response_model=LedgerStatus)
async def get_ledger():
    valid, _, _ = ledger.verify()
    return LedgerStatus(
        balance_usd=ledger.balance_cents / 100.0,
        apex_hash=ledger.apex_hash,
        record_count=len(ledger.records),
        verified=valid,
        protocol=PROTOCOL_VERSION,
    )

@app.post("/settle")
async def settle(req: SettleRequest):
    """
    Primary settlement endpoint.
    - FIAT rail creates a Stripe Checkout Session and returns the URL.
    - Other rails record the settlement immediately (for EVM/Solana/Bitcoin orchestration).
    """
    if req.rail.upper() == "FIAT":
        if not stripe_rail:
            raise HTTPException(503, "FIAT rail not armed — set STRIPE_SECRET_KEY")
        session = await stripe_rail.create_checkout_session(
            amount_cents=req.amount_cents,
            invoice_id=req.invoice_id,
            success_url=req.success_url,
            cancel_url=req.cancel_url,
            customer_email=req.customer_email,
        )
        return {
            "status": "checkout_created",
            "invoice_id": req.invoice_id,
            "checkout_url": session.get("url"),
            "session_id": session.get("id"),
            "amount_usd": req.amount_cents / 100.0,
        }

    # Non-FIAT rails settle immediately into the ledger
    rec = ledger.settle(req.invoice_id, req.rail, req.amount_cents)
    return {
        "status": "settled",
        "record": asdict(rec),
        "new_balance_usd": ledger.balance_cents / 100.0,
        "apex_hash": ledger.apex_hash,
    }

@app.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """
    Stripe webhook receiver. On checkout.session.completed, settle into the ledger.
    In production, verify the Stripe signature (STRIPE_WEBHOOK_SECRET).
    """
    body = await request.body()
    try:
        event = json.loads(body)
    except Exception:
        raise HTTPException(400, "Invalid JSON")

    if event.get("type") == "checkout.session.completed":
        obj = event["data"]["object"]
        invoice_id = obj.get("metadata", {}).get("invoice_id", obj.get("id"))
        amount = obj.get("amount_total") or 0
        session_id = obj.get("id")
        rec = ledger.settle(invoice_id, "FIAT", amount, stripe_id=session_id)
        logger.info("Webhook settled %s for %s cents", invoice_id, amount)
        return {"received": True, "settled": asdict(rec)}

    return {"received": True}

@app.get("/records")
async def list_records(limit: int = 50):
    return [asdict(r) for r in ledger.records[-limit:]]

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
