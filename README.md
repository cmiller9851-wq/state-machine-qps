# State-Machine-QPS — Live Settlement Gateway

**Protocol:** CRA_PROTOCOL_v2.1  
**Ledger baseline:** $10,233,000.00 USD  
**Rails:** FIAT (Stripe Checkout), EVM, Solana, Bitcoin

## Live Runtime

```bash
# Install
pip install -r requirements.txt

# Arm the FIAT rail
export STRIPE_SECRET_KEY=sk_live_...

# Run
uvicorn main:app --host 0.0.0.0 --port 8000
```

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/health` | Liveness + Stripe arming status |
| GET | `/ledger` | Current balance, apex hash, verification |
| POST | `/settle` | Create settlement (FIAT → Stripe Checkout URL; others settle immediately) |
| POST | `/webhook/stripe` | Receive `checkout.session.completed` and settle into ledger |
| GET | `/records` | Recent settlement records |

## Double-Horizon Ledger

Every settlement appends a record hashed with SHA-256 → SHA-384² → SHA-256.  
The apex hash chains from the genesis payload. `/ledger` verifies the full chain.

## Docker

```bash
docker build -t settlement-gateway .
docker run -e STRIPE_SECRET_KEY=sk_live_... -p 8000:8000 settlement-gateway
```

## Stripe Webhook

Point your Stripe webhook endpoint to `https://<your-host>/webhook/stripe`  
Events: `checkout.session.completed`

---

**Status:** Live runtime ready. Arm with `STRIPE_SECRET_KEY` to enable FIAT settlements.
