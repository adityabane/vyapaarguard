# VyapaarGuard: hackathon prototype
AI-assisted supplier payment agent for small Indian shops.

## Stack
React + TypeScript (Vite, plain CSS), Python FastAPI, SQLite + SQLAlchemy,
Tesseract OCR (eng+hin+mar). Images and scans may use the Gemini API free tier;
Tesseract remains the fallback. Runs locally.

## Flow
Upload (text/PDF/scan/photo) -> extract (supplier, invoice no, date, amount,
PO ref, bank/UPI) -> match supplier master and PO -> rules -> owner approval
if unusual -> test payment -> log.
OCR only extracts. Deterministic backend rules decide.

## Rules
1. Duplicate (same file hash, or supplier + normalized invoice no, or
   supplier + amount + PO already paid): BLOCK.
2. Amount differs from PO by more than Rs 1: HOLD and flag.
3. Bank/UPI differs from supplier master: HOLD. Owner must confirm they
   verified it by calling the supplier on the saved number. Never update
   the master automatically.
4. Unknown supplier, missing PO, low OCR confidence or missing field: HOLD.
5. Payment would exceed weekly budget: BLOCK; approval cannot override it.
6. Clean invoice within budget: auto-pay. Held invoices need owner approval.
Re-check rules 1 and 5 at the moment of payment. Use an idempotency key so
double clicks never pay twice. Store money as integer paise.

## Payments
Adapter interface. Mock by default. Optional Cashfree Payouts v2 sandbox via
.env; pin the adapter to the sandbox URL and documented test beneficiary data.
Never use supplier bank data for sandbox calls. Label results CASHFREE TEST or
MOCK. Status-check timeouts and pending transfers; never retry as mock.

## Features
- Dashboard, upload, approval queue with plain-language reasons
- Owner payment log (English/Hindi/Marathi templates), CSV export
- Cash-flow warning: cash balance minus payment minus dues in the next 7 days
  falls below the minimum reserve
- Chat box plus MediaRecorder and server-side Gemini transcription
  (English, Hindi, Marathi) for: pending
  approvals, budget left, today's payments. Voice never approves a payment.

## Working rules for Codex
Keep code small. No auth, Docker or cloud. Read only files needed for the
task. Test only the rules and payment path. Do not print whole files.
Reply with under 8 lines: what works, what does not, how to run.
Never hardcode results by filename or read expected answers in app code.
