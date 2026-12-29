# VyapaarGuard

VyapaarGuard is a local invoice review and supplier payment prototype for small shops. It extracts supplier invoices, matches them to a supplier master and purchase order, applies deterministic payment rules, and records results for the owner.

## Features

- Separate Overview, Invoices / Upload, Approvals, Payment Log, Agent Activity and Reports tabs; the assistant stays as a floating button over any tab. Mobile uses a menu drawer, stacked cards and payment/invoice table cards.
- Image, scan and PDF extraction can call Gemini when configured and falls back to Tesseract. Typed text is also supported. Hindi and Marathi photo translation is weak and can be inaccurate; review all fields and translations.
- Approval cards show every stored hold reason in English, Hindi or Marathi, including invoice/PO amount and saved/new UPI comparisons. Correcting an invoice reruns screening.
- Invoice lists, payment log, agent activity, CSV and assistant answers include stored duplicate/block reasons, naming the earlier invoice and the matched field. Over-budget blocks also retain their reason.
- Cash warning is forecast only. It does not change invoice rules. The demo balance/reserve allow normal payments at reset and show one warning when a payment crosses the reserve; the alert names that invoice and amount.
- Owner payment log, event-based translated messages, status badges and UTF-8 CSV export. Toast alerts expire after 3 seconds; payment outcomes and failures remain in the log.
- Read-only assistant sample questions for pending approvals, budget remaining, payments today and held reasons in the selected language. MediaRecorder voice transcribes English, Hindi or Marathi. Voice cannot approve payments.

## Agent and rules

The Gemini function-calling agent works one pending invoice at a time with up to 12 tool steps and a short history; one model turn can return several tool calls. Tool results are cached within a turn and no call is made after a terminal result. Short rate limits wait as directed. A daily-quota 429 is not retried: started Cashfree transfers are status-checked first, then pending invoices and invoices marked Needs review by an agent failure are processed by the deterministic **Standard pipeline**. Other Needs review invoices are left alone. `request_approval` and `pay_invoice` rerun deterministic screening; the model cannot hold a clean invoice, turn a block into a hold, approve, or edit supplier bank details.

Deterministic screening decides clean = pay, unusual = hold, duplicate or over-budget = block. Rules check required fields, supplier/PO match, confidence, duplicate identity, amount mismatch and supplier payee. A cash warning is not a payment rule. Payment-time duplicate and weekly-budget checks remain active. Payment attempts are idempotent. Mock is default; configured Cashfree calls use sandbox and test supplier mappings, labelled **CASHFREE TEST**. Missing keys or failed sandbox calls are reported and use **MOCK** only when no transfer was submitted; a beneficiary/setup 403 gets a short friendly MOCK reason. Pending transfers are status-checked and never resent via mock. Values in `.env` override matching process environment variables and stay server-side.

## Architecture

```mermaid
flowchart LR
  Owner[Shop owner] --> UI[React tabs]
  UI --> API[FastAPI]
  File[Invoice text / PDF / scan / photo] --> Extract[Gemini with Tesseract fallback]
  Extract --> API
  API --> DB[(SQLite: suppliers, POs, invoices, payments, audit)]
  API --> Rules[Deterministic screening and payment guard]
  Agent[Gemini invoice agent] -->|function calls| API
  Rules --> Adapter[Mock default / Cashfree sandbox]
  Adapter --> DB
  API --> UI
```

## Stack

Python, FastAPI, SQLite, Pydantic, pytest; React, TypeScript, Vite and plain CSS; Gemini API; Tesseract (`eng`, `hin`, `mar`) and OpenCV/Pillow preprocessing.

## Windows setup

1. Install Python 3.11+, Node.js 20+, and Tesseract with `eng`, `hin` and `mar` trained data.
2. From PowerShell in this directory:

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

3. For Gemini, set `GEMINI_API_KEY` and `GEMINI_MODEL` in `.env`. Keep `PAYMENT_ADAPTER=mock` for local demo payments. Cashfree test mode requires sandbox `CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET` and `PAYMENT_ADAPTER=cashfree_test`.
4. Start the backend: `python -m uvicorn vyapaar_guard.api:app --reload`.
5. In another terminal: `cd frontend`, `npm install`, `npm run dev`; visit `http://localhost:5173`.

## Demo and checks

Click **Reset demo**, then **Run demo week**. It processes the 15 synthetic invoices in date order and shows clean payouts, duplicate and budget blocks, amount/payee holds, cash warning, owner log and metrics. The current `data/expected.json` outcomes are 11 auto-pay, 2 block and 2 hold. The full demo test resets and runs twice with fresh run IDs using the mock adapter. **Run agent** uses Gemini if configured; an unavailable agent is labelled and the standard pipeline remains available.

Verification: `python3 -m pytest -q` passed **31 tests**, including a mocked daily-quota 429 fallback test; `npm run build` passed. I also reset and ran the full week twice against the configured real Cashfree sandbox API: both runs matched `data/expected.json`, each had 11 successful Cashfree test payments, 2 holds and 2 blocks, and each showed one cash warning. A daily-quota 429 is not retried: started Cashfree payments are checked, then pending invoices use the Standard pipeline. The responsive layout uses separate tabs, a mobile drawer and card-form tables; the assistant floats over every tab. Run `python scripts/evaluate.py` for extraction, PO matching and rules metrics split by language, input type and engine. The manual duplicate/fraud baseline is empty, so that comparison says **not measured**.

See [DATA.md](DATA.md) for synthetic data provenance and limitations. `.env.example` documents configuration; `.env`, databases, caches and uploads are ignored by Git.

Payments run in Cashfree's sandbox locally (shown in the demo video). The live
demo uses a labelled mock adapter because Cashfree requires IP whitelisting and
the free host has no dedicated IP. No real money is moved.