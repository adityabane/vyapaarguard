"""Local FastAPI endpoints for invoice review and mock payment."""
import json
import hashlib
import sqlite3
import tempfile
import csv
import io
import uuid
import queue
import threading
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .payments import CashfreeSandboxAdapter, MockPaymentAdapter, build_payment_adapter
from .agent import DailyQuotaExceeded, run_function_agent
from .extraction import extract_fields, extract_file, extract_text_cached, transcribe_audio
from .rules import duplicate_invoice_reason, payment_guard, screen_invoice
from .store import DB_PATH, audit, connect, seed

app = FastAPI(title="VyapaarGuard", version="0.1.0")
LOGGER = logging.getLogger(__name__)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])
adapter = build_payment_adapter()


def payment_mode() -> str:
    return "MOCK" if isinstance(adapter, MockPaymentAdapter) else "CASHFREE TEST"


class InvoiceIn(BaseModel):
    id: str
    supplier_id: str
    invoice_no: str
    invoice_date: str
    amount_paise: int = Field(gt=0)
    po_id: str | None = None
    bank_or_upi: str | None = None
    file_hash: str
    confidence: float = Field(ge=0, le=1)


class ApprovalIn(BaseModel):
    verified_by_phone: bool = False


class TextIn(BaseModel):
    text: str


class CorrectionIn(BaseModel):
    supplier_id: str | None = None
    invoice_no: str | None = None
    invoice_date: str | None = None
    amount_paise: int | None = Field(default=None, gt=0)
    po_id: str | None = None
    bank_or_upi: str | None = None


class BudgetIn(BaseModel):
    weekly_budget_paise: int = Field(ge=0)


def database() -> sqlite3.Connection:
    db = connect(DB_PATH)
    seed(db)
    return db


def row(db: sqlite3.Connection, invoice_id: str) -> dict[str, Any]:
    found = db.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not found:
        raise HTTPException(404, "Invoice not found")
    return dict(found)


def make_payment(db: sqlite3.Connection, invoice: dict, run_id: str | None = None, source: str = "STANDARD PIPELINE") -> dict:
    # Key is tied to invoice, with UNIQUE constraints as a final idempotency fence.
    key = f"invoice:{invoice['id']}" + (f":run:{run_id}" if run_id else "")
    # A prior attempt for this invoice wins even if a fallback or retry generated
    # a different run id. Return its status without dispatching another transfer.
    invoice_attempt = db.execute("SELECT * FROM payments WHERE invoice_id=?", (invoice["id"],)).fetchone()
    if invoice_attempt:
        return dict(invoice_attempt)
    prior = db.execute("SELECT * FROM payments WHERE idempotency_key=?", (key,)).fetchone()
    if prior:
        return dict(prior)
    budget = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
    decision = payment_guard(db, invoice, budget)
    if decision.status == "block":
        db.execute("UPDATE invoices SET status='blocked',reason=? WHERE id=?", ("; ".join(decision.reasons), invoice["id"]))
        audit(db, "payment_blocked", invoice["id"], {"reasons": decision.reasons})
        db.commit()
        raise HTTPException(409, "; ".join(decision.reasons))
    result = adapter.pay(invoice["id"], invoice["amount_paise"], key, invoice.get("supplier_id"), run_id)
    invoice_status = "paid" if result.status == "SUCCESS" else "pending"
    event_code = "payment_success" if result.status == "SUCCESS" else "payment_pending" if result.status == "PENDING" else "payment_failed"
    db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status,reason,cf_transfer_id,event_code,source) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (result.payment_id, invoice["id"], invoice["amount_paise"], key, result.mode, result.status, result.reason, result.cf_transfer_id, event_code, source))
    db.execute("UPDATE invoices SET status=?,payment_id=?,reason=? WHERE id=?",
               (invoice_status, result.payment_id, result.reason or "", invoice["id"]))
    audit(db, "payment_dispatched", invoice["id"], {"payment_id": result.payment_id, "amount_paise": invoice["amount_paise"], "mode": result.mode, "status": result.status, "reason": result.reason})
    db.commit()
    return dict(db.execute("SELECT * FROM payments WHERE id=?", (result.payment_id,)).fetchone())


@app.get("/health")
def health() -> dict:
    return {"ok": True, "payment_mode": payment_mode(), "payment_reason": getattr(adapter, "reason", None)}


@app.post("/extract/text")
def extract_typed(payload: TextIn) -> dict:
    with database() as db:
        return extract_text_cached(payload.text, db)


@app.post("/extract/file")
async def extract_uploaded(file: UploadFile = File(...)) -> dict:
    filename = file.filename or "upload"
    suffix = __import__("pathlib").Path(filename).suffix.lower()
    content = await file.read(15 * 1024 * 1024 + 1)
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "File exceeds 15 MB")
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir) / f"upload{suffix}"
        temp_path.write_bytes(content)
        try:
            with database() as db:
                result = extract_file(temp_path, db)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
    result["file_hash"] = hashlib.sha256(content).hexdigest()
    result["filename"] = filename
    return result


@app.post("/assistant/transcribe")
async def assistant_transcribe(file: UploadFile = File(...)) -> dict:
    audio = await file.read(12 * 1024 * 1024 + 1)
    if not audio:
        raise HTTPException(400, "No audio was recorded. Try recording again.")
    if len(audio) > 12 * 1024 * 1024:
        raise HTTPException(413, "Voice recording exceeds 12 MB")
    try:
        return {"transcript": transcribe_audio(audio, file.content_type or "audio/webm")}
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"Voice transcription API failed: {exc}") from exc


@app.get("/suppliers")
def suppliers() -> list[dict]:
    with database() as db:
        return [dict(x) for x in db.execute("SELECT * FROM suppliers ORDER BY id")]


@app.get("/invoices")
def invoices() -> list[dict]:
    with database() as db:
        _refresh_legacy_duplicate_reasons(db)
        return [dict(x) for x in db.execute("""SELECT i.*,po.amount_paise AS po_amount_paise,
            s.bank_or_upi AS supplier_bank_or_upi FROM invoices i
            LEFT JOIN purchase_orders po ON po.id=i.po_id
            LEFT JOIN suppliers s ON s.id=i.supplier_id ORDER BY i.invoice_date,i.id""")]


def _refresh_legacy_duplicate_reasons(db: sqlite3.Connection) -> None:
    legacy = {"Duplicate file or supplier invoice number", "Duplicate found at payment time",
              "Supplier, amount and PO already paid"}
    rows = db.execute("SELECT * FROM invoices WHERE status='blocked'").fetchall()
    for found in rows:
        invoice = dict(found)
        if invoice.get("reason") not in legacy:
            continue
        reason = duplicate_invoice_reason(db, invoice)
        if not reason:
            weekly = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
            decision = screen_invoice(db, invoice, weekly)
            reason = "; ".join(decision.reasons) if decision.status == "block" else invoice["reason"]
        db.execute("UPDATE invoices SET reason=? WHERE id=?", (reason, invoice["id"]))
    db.commit()


@app.post("/invoices", status_code=201)
def create_invoice(payload: InvoiceIn) -> dict:
    data = payload.model_dump()
    with database() as db:
        try:
            db.execute("INSERT INTO invoices(id,supplier_id,invoice_no,invoice_date,amount_paise,po_id,bank_or_upi,file_hash,confidence) VALUES(?,?,?,?,?,?,?,?,?)",
                       tuple(data[k] for k in ("id","supplier_id","invoice_no","invoice_date","amount_paise","po_id","bank_or_upi","file_hash","confidence")))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Invoice id already exists or supplier is invalid") from exc
        audit(db, "invoice_created", data["id"], data)
        db.commit()
        return row(db, data["id"])


@app.post("/invoices/{invoice_id}/evaluate")
def evaluate(invoice_id: str) -> dict:
    with database() as db:
        invoice = row(db, invoice_id)
        budget = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        decision = screen_invoice(db, invoice, budget)
        status = {"auto_pay":"approved", "hold":"hold", "block":"blocked"}[decision.status]
        db.execute("UPDATE invoices SET status=?,reason=? WHERE id=?", (status, "; ".join(decision.reasons), invoice_id))
        audit(db, "invoice_evaluated", invoice_id, {"decision": decision.status, "reasons": decision.reasons})
        db.commit()
        payment = make_payment(db, row(db, invoice_id)) if decision.status == "auto_pay" else None
        return {"invoice_id": invoice_id, "decision": decision.status, "reasons": list(decision.reasons), "payment": payment}


@app.post("/invoices/{invoice_id}/approve")
def approve(invoice_id: str, approval: ApprovalIn) -> dict:
    with database() as db:
        invoice = row(db, invoice_id)
        budget = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        decision = screen_invoice(db, invoice, budget)
        if decision.status == "block":
            raise HTTPException(409, "; ".join(decision.reasons))
        if any("Bank or UPI differs" in reason for reason in decision.reasons) and not approval.verified_by_phone:
            raise HTTPException(400, "Confirm supplier bank or UPI by calling the saved supplier number")
        if any("Bank or UPI differs" in reason for reason in decision.reasons) and approval.verified_by_phone:
            audit(db, "bank_details_phone_verified", invoice_id, {"supplier_id": invoice["supplier_id"], "master_unchanged": True})
        # The owner may approve held amount mismatches after review. Bank changes
        # additionally require the explicit saved-number phone check above.
        db.execute("UPDATE invoices SET status='approved',reason='' WHERE id=?", (invoice_id,))
        audit(db, "invoice_approved", invoice_id, {"verified_by_phone": approval.verified_by_phone})
        db.commit()
        return {"invoice_id": invoice_id, "payment": make_payment(db, row(db, invoice_id))}


@app.post("/invoices/{invoice_id}/reject")
def reject_invoice(invoice_id: str) -> dict:
    with database() as db:
        invoice = row(db, invoice_id)
        if invoice["status"] not in ("hold", "pending", "approved"):
            raise HTTPException(409, "Only invoices awaiting review can be rejected")
        db.execute("UPDATE invoices SET status='rejected',reason='Rejected by owner' WHERE id=?", (invoice_id,))
        audit(db, "invoice_rejected", invoice_id, {"reason": "Rejected by owner"})
        db.commit()
        return {"invoice_id": invoice_id, "status": "rejected"}


@app.patch("/invoices/{invoice_id}/correct")
def correct_invoice(invoice_id: str, correction: CorrectionIn) -> dict:
    updates = correction.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "Provide at least one corrected field")
    with database() as db:
        current = row(db, invoice_id)
        for key, value in updates.items():
            if value is not None:
                db.execute(f"UPDATE invoices SET {key}=? WHERE id=?", (value, invoice_id))
        # A human correction raises extraction confidence. It never edits supplier master data.
        db.execute("UPDATE invoices SET confidence=0.99 WHERE id=?", (invoice_id,))
        audit(db, "invoice_corrected", invoice_id, {"fields": list(updates), "supplier_master_unchanged": True})
        db.commit()
        current = row(db, invoice_id)
        budget = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        decision = screen_invoice(db, current, budget)
        status = {"auto_pay":"approved", "hold":"hold", "block":"blocked"}[decision.status]
        db.execute("UPDATE invoices SET status=?,reason=? WHERE id=?", (status, "; ".join(decision.reasons), invoice_id))
        audit(db, "rules_rerun_after_correction", invoice_id, {"decision": decision.status, "reasons": decision.reasons})
        db.commit()
        payment = make_payment(db, row(db, invoice_id)) if decision.status == "auto_pay" else None
        return {"invoice_id": invoice_id, "decision": decision.status, "reasons": list(decision.reasons), "payment": payment}


@app.get("/payments")
def payments() -> list[dict]:
    with database() as db:
        return [dict(x) for x in db.execute("SELECT * FROM payments ORDER BY created_at,id")]


@app.get("/audit")
def audit_log() -> list[dict]:
    with database() as db:
        return [dict(x) for x in db.execute("SELECT * FROM audit_log ORDER BY id")]


@app.get("/budget")
def budget() -> dict:
    with database() as db:
        total = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        paid = int(db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments").fetchone()[0])
        return {"weekly_budget_paise": total, "paid_paise": paid, "remaining_paise": max(0, total-paid)}


def _rupees(amount_paise: int) -> str:
    return f"₹{amount_paise / 100:,.2f}"


PAYMENT_LOG_TEXT = {
    "en": {
        "headers": ("Payment ID", "Cashfree transfer ID", "Status", "Invoice ID", "Invoice number", "Supplier", "Amount (paise)", "Adapter", "Processed by", "Created at", "Message"),
        "statuses": {"SUCCESS":"Success", "PENDING":"Pending", "FAILED":"Failed", "REJECTED":"Rejected", "CANCELLED":"Cancelled", "REVERSED":"Reversed", "BLOCKED":"Blocked", "HELD":"Held"},
        "payment_success": "Paid {amount} to {supplier} for invoice {invoice}. Mode: {mode}.",
        "payment_pending": "Cashfree transfer for invoice {invoice} is still pending.",
        "payment_failed": "Cashfree transfer for invoice {invoice} ended with status {status}.",
        "invoice_blocked": "Invoice {invoice} was blocked: {reason}",
        "invoice_held": "Invoice {invoice} was held: {reason}",
    },
    "hi": {
        "headers": ("भुगतान आईडी", "Cashfree ट्रांसफर आईडी", "स्थिति", "इनवॉइस आईडी", "इनवॉइस नंबर", "आपूर्तिकर्ता", "राशि (पैसे)", "माध्यम", "किसने चलाया", "समय", "विवरण"),
        "statuses": {"SUCCESS":"सफल", "PENDING":"लंबित", "FAILED":"विफल", "REJECTED":"अस्वीकृत", "CANCELLED":"रद्द", "REVERSED":"वापस", "BLOCKED":"अवरुद्ध", "HELD":"रोका गया"},
        "payment_success": "इनवॉइस {invoice} के लिए {supplier} को {amount} का भुगतान हुआ। माध्यम: {mode}।",
        "payment_pending": "इनवॉइस {invoice} का Cashfree ट्रांसफर अभी लंबित है।",
        "payment_failed": "इनवॉइस {invoice} का Cashfree ट्रांसफर {status} स्थिति में समाप्त हुआ।",
        "invoice_blocked": "इनवॉइस {invoice} ब्लॉक किया गया: {reason}",
        "invoice_held": "इनवॉइस {invoice} रोका गया: {reason}",
    },
    "mr": {
        "headers": ("पेमेंट आयडी", "Cashfree ट्रान्सफर आयडी", "स्थिती", "इनव्हॉइस आयडी", "इनव्हॉइस क्रमांक", "पुरवठादार", "रक्कम (पैसे)", "माध्यम", "कोणत्या प्रक्रियेतून", "वेळ", "तपशील"),
        "statuses": {"SUCCESS":"यशस्वी", "PENDING":"प्रलंबित", "FAILED":"अयशस्वी", "REJECTED":"नाकारले", "CANCELLED":"रद्द", "REVERSED":"परत केले", "BLOCKED":"अडवले", "HELD":"थांबवले"},
        "payment_success": "इनव्हॉइस {invoice} साठी {supplier} यांना {amount} दिले. माध्यम: {mode}.",
        "payment_pending": "इनव्हॉइस {invoice} चे Cashfree ट्रान्सफर अजून प्रलंबित आहे.",
        "payment_failed": "इनव्हॉइस {invoice} चे Cashfree ट्रान्सफर {status} स्थितीत संपले.",
        "invoice_blocked": "इनव्हॉइस {invoice} नियमांमुळे अडवले: {reason}",
        "invoice_held": "इनव्हॉइस {invoice} तपासणीसाठी थांबवले: {reason}",
    },
}


def _payment_event_code(payment: dict) -> str:
    code = payment.get("event_code")
    if code in {"payment_success", "payment_pending", "payment_failed", "invoice_blocked", "invoice_held"}:
        return code
    if payment.get("status") == "BLOCKED":
        return "invoice_blocked"
    if payment.get("status") == "HELD":
        return "invoice_held"
    if payment.get("status") == "PENDING":
        return "payment_pending"
    if payment.get("status") in {"FAILED", "REJECTED", "CANCELLED", "REVERSED"}:
        return "payment_failed"
    return "payment_success"


def _payment_message(payment: dict, language: str) -> str:
    text = PAYMENT_LOG_TEXT[language]
    code = _payment_event_code(payment)
    if code in {"invoice_blocked", "invoice_held"}:
        return text[code].format(invoice=payment.get("invoice_no") or payment["invoice_id"],
                                 reason=_localized_rule_reason(payment.get("reason") or "Rule review required.", language))
    message = text[code].format(
        amount=_rupees(payment["amount_paise"]), supplier=payment.get("supplier_name") or "supplier",
        invoice=payment.get("invoice_no") or payment["invoice_id"], mode=payment["mode"],
        status=text["statuses"].get(payment["status"], payment["status"]),
    )
    if payment.get("reason") and (code != "payment_success" or payment.get("mode") == "MOCK"):
        message += " " + _localized_rule_reason(payment["reason"], language)
    return message


def _payment_log_rows(language: str) -> list[dict]:
    with database() as db:
        _refresh_legacy_duplicate_reasons(db)
        rows = [dict(row) for row in db.execute("SELECT p.*,i.invoice_no,s.name AS supplier_name FROM payments p JOIN invoices i ON i.id=p.invoice_id LEFT JOIN suppliers s ON s.id=i.supplier_id ORDER BY p.created_at DESC,p.id")]
        decisions = [dict(row) for row in db.execute("""SELECT i.id AS invoice_id,i.invoice_no,i.amount_paise,i.status,i.reason,
            s.name AS supplier_name,COALESCE((SELECT a.created_at FROM audit_log a WHERE a.entity_id=i.id
              AND a.event IN ('invoice_evaluated','demo_invoice_evaluated','agent_invoice_decided','standard_pipeline_decision','payment_blocked')
              ORDER BY a.id DESC LIMIT 1),i.invoice_date) AS created_at
            FROM invoices i LEFT JOIN suppliers s ON s.id=i.supplier_id
            WHERE i.status IN ('blocked','hold') AND i.payment_id IS NULL ORDER BY created_at DESC,i.id""")]
    for row in rows:
        row["event_code"] = _payment_event_code(row)
        row["message"] = _payment_message(row, language)
        row["status_label"] = PAYMENT_LOG_TEXT[language]["statuses"].get(row["status"], row["status"])
        row["source_label"] = "Agent" if row.get("source") == "AGENT" else "Standard pipeline"
    for row in decisions:
        row.update({"id":f"rule:{row['invoice_id']}","mode":"RULES","status":"BLOCKED" if row["status"]=="blocked" else "HELD",
                    "event_code":"invoice_blocked" if row["status"]=="blocked" else "invoice_held","source_label":"Rule engine",
                    "cf_transfer_id":None,"created_at":row["created_at"]})
        row["message"]=_payment_message(row,language)
        row["status_label"]=PAYMENT_LOG_TEXT[language]["statuses"][row["status"]]
    return sorted(rows+decisions,key=lambda row:row.get("created_at") or "",reverse=True)


@app.get("/payment-log")
def payment_log(language: str = Query("en", pattern="^(en|hi|mr)$")) -> dict:
    return {"language": language, "payments": _payment_log_rows(language)}


@app.get("/payment-log.csv")
def payment_log_csv(language: str = Query("en", pattern="^(en|hi|mr)$")) -> Response:
    rows = _payment_log_rows(language)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(PAYMENT_LOG_TEXT[language]["headers"])
    for row in rows:
        writer.writerow((row["id"], row.get("cf_transfer_id"), row.get("status_label") or PAYMENT_LOG_TEXT[language]["statuses"].get(row["status"], row["status"]),
                         row["invoice_id"], row.get("invoice_no"), row.get("supplier_name"), row["amount_paise"],
                         row["mode"], "Agent" if row.get("source") == "AGENT" else "Standard pipeline",
                         row["created_at"], _payment_message(row, language)))
    return Response("\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition":"attachment; filename=vyapaar-payments.csv"})


@app.post("/payments/{payment_id}/check-status")
def check_payment_status(payment_id: str) -> dict:
    if not isinstance(adapter, CashfreeSandboxAdapter):
        raise HTTPException(409, "Cashfree status checks are unavailable while the mock adapter is active.")
    with database() as db:
        payment = db.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
        if not payment:
            raise HTTPException(404, "Payment not found")
        payment = dict(payment)
        if payment["mode"] != "CASHFREE TEST":
            raise HTTPException(409, "This payment was not sent through Cashfree sandbox.")
        if payment["status"] != "PENDING":
            return payment
        try:
            status, cf_transfer_id, detail = adapter.check_transfer_status(payment["id"])
        except Exception as exc:
            raise HTTPException(502, f"Cashfree status check failed: {exc}") from exc
        if status not in {"SUCCESS", "FAILED", "REJECTED", "CANCELLED", "REVERSED", "PENDING"}:
            status = "PENDING"
        reason = None if status == "SUCCESS" else detail or f"Cashfree status: {status}"
        event_code = "payment_success" if status == "SUCCESS" else "payment_pending" if status == "PENDING" else "payment_failed"
        db.execute("UPDATE payments SET status=?,reason=?,cf_transfer_id=COALESCE(?,cf_transfer_id),event_code=? WHERE id=?",
                   (status, reason, cf_transfer_id, event_code, payment_id))
        invoice_status = "paid" if status == "SUCCESS" else "payment_failed" if status in {"FAILED", "REJECTED", "CANCELLED", "REVERSED"} else "pending"
        db.execute("UPDATE invoices SET status=?,reason=? WHERE payment_id=?", (invoice_status, reason or "", payment_id))
        audit(db, "cashfree_status_checked", payment["invoice_id"], {"payment_id": payment_id, "status": status, "cf_transfer_id": cf_transfer_id, "reason": reason})
        db.commit()
        return dict(db.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone())


@app.post("/payments/check-pending-status")
def check_all_pending_payment_statuses() -> dict:
    if not isinstance(adapter, CashfreeSandboxAdapter):
        raise HTTPException(409, "Cashfree status checks are unavailable while the mock adapter is active.")
    with database() as db:
        payment_ids = [row[0] for row in db.execute(
            "SELECT id FROM payments WHERE mode='CASHFREE TEST' AND status='PENDING' ORDER BY created_at,id")]
    results = []
    for payment_id in payment_ids:
        try:
            results.append(check_payment_status(payment_id))
        except HTTPException as exc:
            results.append({"id": payment_id, "status": "ERROR", "reason": str(exc.detail)})
    return {"checked": len(results), "payments": results}


@app.get("/cashflow")
def cashflow(invoice_id: str | None = None) -> dict:
    with database() as db:
        cash, reserve, committed, dues = _cashflow_components(db, invoice_id)
        payment = 0
        if invoice_id:
            invoice = db.execute("SELECT amount_paise,payment_id FROM invoices WHERE id=?", (invoice_id,)).fetchone()
            if invoice is None:
                raise HTTPException(404, "Invoice not found")
            if not invoice["payment_id"]:
                payment = int(invoice["amount_paise"])
    projected = cash - committed - payment - dues
    return {"cash_balance_paise":cash, "paid_or_pending_paise":committed, "payment_paise":payment, "dues_next_7_days_paise":max(0, dues),
            "minimum_reserve_paise":reserve, "projected_balance_paise":projected,
            "warning":projected < reserve, "invoice_id":invoice_id if payment else None,
            "invoice_amount_paise":payment}


def _cashflow_components(db: sqlite3.Connection, exclude_invoice_id: str | None = None) -> tuple[int, int, int, int]:
    cash = int(db.execute("SELECT value FROM settings WHERE key='cash_balance_paise'").fetchone()[0])
    reserve = int(db.execute("SELECT value FROM settings WHERE key='minimum_reserve_paise'").fetchone()[0])
    committed = int(db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status IN ('SUCCESS','PENDING')").fetchone()[0])
    start, end = date.today().isoformat(), (date.today() + timedelta(days=7)).isoformat()
    dues = int(db.execute("""SELECT COALESCE(SUM(po.amount_paise),0) FROM purchase_orders po
        WHERE po.due_date BETWEEN ? AND ? AND NOT EXISTS (
          SELECT 1 FROM invoices i JOIN payments p ON p.invoice_id=i.id WHERE i.po_id=po.id)
          AND (? IS NULL OR po.id<>(SELECT po_id FROM invoices WHERE id=?))""",
          (start, end, exclude_invoice_id, exclude_invoice_id)).fetchone()[0])
    return cash, reserve, committed, dues


@app.get("/assistant/summary")
def assistant_summary(question: str, language: str = Query("en", pattern="^(en|hi|mr)$")) -> dict:
    q = question.casefold()
    devanagari = any("\u0900" <= char <= "\u097f" for char in question)
    marathi_markers = ("आहे", "आणि", "तुम्ही", "तुमच्या", "माझ्या", "शिल्लक", "सांगा", "मंजुरी", "उरले")
    hindi_markers = ("है", "हैं", "मुझे", "कितना", "कितनी", "बताओ", "बताइए", "अनुमोदन", "बाकी", "कृपया")
    if not devanagari:
        language = "en"
    elif any(word in q for word in marathi_markers):
        language = "mr"
    elif any(word in q for word in hindi_markers):
        language = "hi"
    intents = {
        "pending": ("pending", "approval", "approvals", "लंबित", "अनुमोदन", "प्रलंबित", "मंजुरी", "मंज़ूरी"),
        "budget": ("budget", "left", "remaining", "बजट", "बजेट", "शेष", "उरले", "बाकी", "शिल्लक"),
        "today": ("today", "payment", "paid", "आज", "भुगतान", "पेमेंट", "भरले"),
        "held": ("why", "held", "hold", "blocked", "block", "duplicate", "reason", "क्यों", "रुका", "रोका", "ब्लॉक", "डुप्लिकेट", "कारण", "का", "थांबले", "रोकले", "अडवले", "डुप्लिकेट"),
    }
    intent = next((key for key, words in intents.items() if any(word in q for word in words)), None)
    with database() as db:
        if intent == "pending":
            count = int(db.execute("SELECT COUNT(*) FROM invoices WHERE status IN ('pending','hold')").fetchone()[0])
            messages = {"en":f"{count} invoices are waiting for your review.", "hi":f"{count} इनवॉइस आपकी समीक्षा की प्रतीक्षा में हैं।", "mr":f"{count} इनव्हॉइस तुमच्या तपासणीसाठी प्रलंबित आहेत।"}
        elif intent == "budget":
            total = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
            paid = int(db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments").fetchone()[0])
            remaining = max(0, total-paid)
            messages = {"en":f"{_rupees(remaining)} remains in this week's budget.", "hi":f"इस सप्ताह के बजट में {_rupees(remaining)} बाकी हैं।", "mr":f"या आठवड्याच्या बजेटमध्ये {_rupees(remaining)} शिल्लक आहेत।"}
        elif intent == "today":
            row = db.execute("SELECT COUNT(*) AS count,COALESCE(SUM(amount_paise),0) AS amount FROM payments WHERE date(created_at)=date('now')").fetchone()
            count, amount = row["count"], row["amount"]
            messages = {"en":f"Today's payment log has {count} payments totaling {_rupees(amount)}.", "hi":f"आज {count} भुगतान हुए, कुल {_rupees(amount)}।", "mr":f"आज {count} पेमेंट झाले, एकूण {_rupees(amount)}।"}
        elif intent == "held":
            blocked_query=any(word in q for word in ("blocked", "block", "duplicate", "ब्लॉक", "डुप्लिकेट", "अडवले"))
            wanted="blocked" if blocked_query else "hold"
            item = db.execute("SELECT id,status,reason FROM invoices WHERE status=? ORDER BY invoice_date,id LIMIT 1", (wanted,)).fetchone()
            if not item:
                messages = {"en":f"No invoice is currently {wanted}.", "hi":f"अभी कोई इनवॉइस {'ब्लॉक' if wanted=='blocked' else 'रोका'} नहीं गया है।", "mr":f"सध्या कोणतेही इनव्हॉइस {'अडवले' if wanted=='blocked' else 'थांबवले'} नाही."}
            else:
                reason = _localized_rule_reason(item["reason"] or "Owner review required.", language)
                messages = {"en":f"Invoice {item['id']} is {wanted}: {reason}", "hi":f"इनवॉइस {item['id']} {'ब्लॉक' if wanted=='blocked' else 'रोका'} गया है: {reason}", "mr":f"इनव्हॉइस {item['id']} {'अडवले' if wanted=='blocked' else 'थांबवले'} आहे: {reason}"}
        else:
            messages = {"en":"Ask about pending approvals, budget left, or today's payments.", "hi":"लंबित अनुमोदन, बाकी बजट, या आज के भुगतान के बारे में पूछें।", "mr":"प्रलंबित मंजुरी, उरलेले बजेट किंवा आजच्या पेमेंटबद्दल विचारा।"}
    return {"language": language, "intent": intent, "answer": messages[language], "can_approve": False}


def _localized_rule_reason(reason: str, language: str) -> str:
    duplicate = re.match(r"Duplicate of invoice ([^:]+): (.+?)(?: matched\.)?$", reason)
    if duplicate and language in {"hi", "mr"}:
        prior_id, detail = duplicate.groups()
        if detail.startswith("file hash and supplier invoice number "):
            number = detail.removeprefix("file hash and supplier invoice number ")
            match = f"फ़ाइल हैश और सप्लायर इनवॉइस नंबर {number}" if language == "hi" else f"फाइल हॅश आणि पुरवठादार इनव्हॉइस क्रमांक {number}"
        elif detail.startswith("file hash"):
            match = "फ़ाइल हैश" if language == "hi" else "फाइल हॅश"
        elif detail.startswith("supplier invoice number "):
            number = detail.removeprefix("supplier invoice number ")
            match = f"सप्लायर इनवॉइस नंबर {number}" if language == "hi" else f"पुरवठादार इनव्हॉइस क्रमांक {number}"
        elif detail.startswith("supplier, amount and PO "):
            po = detail.removeprefix("supplier, amount and PO ").removesuffix(" already paid.")
            match = f"सप्लायर, राशि और PO {po} पहले भुगतान किए गए" if language == "hi" else f"पुरवठादार, रक्कम आणि PO {po} आधीच भरले"
        else:
            match = detail
        return (f"इनवॉइस {prior_id} से डुप्लिकेट: {match} मेल खाता है" if language == "hi"
                else f"इनव्हॉइस {prior_id} ची डुप्लिकेट: {match} जुळते")
    translations = {
        "Invoice amount differs from PO by more than ₹1": {"hi":"इनवॉइस की राशि PO से ₹1 से अधिक अलग है", "mr":"इनव्हॉइसची रक्कम PO पेक्षा ₹1 पेक्षा जास्त वेगळी आहे"},
        "Bank or UPI differs from supplier master; owner must verify by calling saved number": {"hi":"बैंक या UPI सप्लायर रिकॉर्ड से अलग है; सहेजे गए नंबर पर कॉल करके पुष्टि करें", "mr":"बँक किंवा UPI पुरवठादाराच्या नोंदीपेक्षा वेगळे आहे; जतन केलेल्या क्रमांकावर कॉल करून तपासा"},
        "Required invoice field is missing": {"hi":"इनवॉइस का ज़रूरी फ़ील्ड खाली है", "mr":"इनव्हॉइसमधील आवश्यक तपशील रिकामा आहे"},
        "OCR confidence is below 0.80": {"hi":"OCR का भरोसा 0.80 से कम है", "mr":"OCR विश्वास 0.80 पेक्षा कमी आहे"},
        "Missing or unmatched purchase order": {"hi":"खरीद ऑर्डर नहीं मिली या मेल नहीं खाती", "mr":"खरेदी ऑर्डर सापडली नाही किंवा जुळत नाही"},
        "Weekly payment budget would be exceeded": {"hi":"इस भुगतान से साप्ताहिक बजट पार होगा", "mr":"या पेमेंटमुळे साप्ताहिक बजेट ओलांडेल"},
        "Weekly payment budget exceeded at payment time": {"hi":"भुगतान के समय साप्ताहिक बजट पार हो गया", "mr":"पेमेंटच्या वेळी साप्ताहिक बजेट ओलांडले"},
    }
    parts = []
    for part in reason.split("; "):
        localized = translations.get(part, {}).get(language)
        if localized:
            parts.append(localized)
        elif "Invoice amount differs" in part and language in {"hi", "mr"}:
            parts.append(translations["Invoice amount differs from PO by more than ₹1"][language])
        else:
            parts.append(part)
    return "; ".join(parts)


def _reason_translations(reason: str) -> dict[str, str]:
    return {language:_localized_rule_reason(reason, language) for language in ("en", "hi", "mr")}


@app.post("/budget")
def set_budget(payload: BudgetIn) -> dict:
    with database() as db:
        db.execute("UPDATE settings SET value=? WHERE key='weekly_budget_paise'", (str(payload.weekly_budget_paise),))
        audit(db, "weekly_budget_updated", "weekly", payload.model_dump())
        db.commit()
        return budget()


@app.post("/demo/run")
def run_demo_week() -> dict:
    run_id = uuid.uuid4().hex[:8]
    outcomes = []
    cashflow_warning = None
    with database() as db:
        all_invoices = [dict(x) for x in db.execute("SELECT * FROM invoices ORDER BY invoice_date,id")]
        weekly_budget = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        for invoice in all_invoices:
            # A saved payment_id means this invoice already has a payment attempt,
            # including a Cashfree transfer that may still be pending. Never dispatch it again.
            if invoice.get("payment_id"):
                existing_payment = db.execute("SELECT * FROM payments WHERE id=?", (invoice["payment_id"],)).fetchone()
                outcomes.append({"invoice_id": invoice["id"], "decision": invoice["status"],
                                 "payment": dict(existing_payment) if existing_payment else None,
                                 "already_attempted": True})
                continue
            if invoice["status"] in ("paid", "blocked"):
                # The demo is repeatable and does not dispatch the same payout twice.
                outcomes.append({"invoice_id": invoice["id"], "decision": invoice["status"]})
                continue
            decision = screen_invoice(db, invoice, weekly_budget)
            status = {"auto_pay":"approved", "hold":"hold", "block":"blocked"}[decision.status]
            db.execute("UPDATE invoices SET status=?,reason=? WHERE id=?", (status, "; ".join(decision.reasons), invoice["id"]))
            audit(db, "demo_invoice_evaluated", invoice["id"], {"decision": decision.status, "reasons": decision.reasons})
            db.commit()
            if decision.status == "auto_pay":
                cash, reserve, paid_or_pending, dues = _cashflow_components(db)
                before_projected = cash - paid_or_pending - dues
                payment = make_payment(db, row(db, invoice["id"]), run_id)
                cash, reserve, paid_or_pending, dues = _cashflow_components(db)
                after_projected = cash - paid_or_pending - dues
                if cashflow_warning is None and before_projected >= reserve and after_projected < reserve:
                    cashflow_warning = {"invoice_id": invoice["id"], "amount_paise": int(invoice["amount_paise"]),
                                        "projected_balance_paise": after_projected, "minimum_reserve_paise": reserve}
            else:
                payment = None
            outcomes.append({"invoice_id": invoice["id"], "decision": decision.status, "reasons": list(decision.reasons), "payment": payment})
        audit(db, "demo_week_completed", "week", {"processed": len(outcomes)})
        db.commit()
        metrics = _demo_metrics(db)
    return {"run_id": run_id, "processed": len(outcomes), "outcomes": outcomes, "payment_mode": payment_mode(),
            "metrics": metrics, "cashflow_warning": cashflow_warning}


def _demo_metrics(db: sqlite3.Connection) -> dict:
    total = int(db.execute("SELECT COUNT(*) FROM invoices").fetchone()[0])
    matches = int(db.execute("SELECT COUNT(*) FROM invoices i JOIN purchase_orders po ON po.id=i.po_id AND po.supplier_id=i.supplier_id").fetchone()[0])
    decision_ids: set[str] = set()
    caught_ids: set[str] = set()
    for event in db.execute("SELECT entity_id,detail FROM audit_log WHERE event='demo_invoice_evaluated'"):
        detail = json.loads(event["detail"])
        decision_ids.add(event["entity_id"])
        if detail.get("decision") == "block" and any("duplicate" in reason.casefold() or "fraud" in reason.casefold() for reason in detail.get("reasons", [])):
            caught_ids.add(event["entity_id"])
    baseline_path = Path(__file__).resolve().parents[1] / "data" / "manual_baseline.csv"
    with baseline_path.open(encoding="utf-8-sig", newline="") as stream:
        baseline = list(csv.DictReader(stream))
    baseline_result = {"status": "not measured", "rows": 0}
    if baseline:
        checked = [item for item in baseline if item.get("invoice_id")]
        compared = sum((item["invoice_id"] in caught_ids) == (item.get("expected_catch", "").lower() == "true") for item in checked)
        baseline_result = {"status": "measured", "rows": len(checked), "matching": compared,
                           "accuracy_percent": round(100 * compared / len(checked), 1) if checked else None}
    return {
        "matching_accuracy": {"matches": matches, "total": total, "percent": round(100 * matches / total, 1) if total else 0},
        "rule_compliance": {"decisions_recorded": len(decision_ids), "total": total,
                            "percent": round(100 * len(decision_ids) / total, 1) if total else 0},
        "duplicate_fraud_catches": {"caught": len(caught_ids), "invoice_ids": sorted(caught_ids), "manual_baseline": baseline_result},
    }


def _agent_handlers(db: sqlite3.Connection, target_invoice_id: str | None = None) -> dict:
    def get_invoice(invoice_id: str) -> dict:
        if target_invoice_id and invoice_id != target_invoice_id:
            raise RuntimeError("This agent run is limited to one invoice")
        invoice = row(db, invoice_id)
        invoice["supplier"] = dict(db.execute("SELECT id,name,bank_or_upi FROM suppliers WHERE id=?", (invoice["supplier_id"],)).fetchone() or {})
        return invoice

    def list_pending() -> dict:
        if target_invoice_id:
            rows = [dict(item) for item in db.execute(
                "SELECT id,supplier_id,invoice_no,invoice_date,amount_paise,status,reason FROM invoices "
                "WHERE id=? AND status='pending' AND payment_id IS NULL", (target_invoice_id,))]
        else:
            rows = [dict(item) for item in db.execute(
                "SELECT id,supplier_id,invoice_no,invoice_date,amount_paise,status,reason FROM invoices "
                "WHERE status='pending' AND payment_id IS NULL ORDER BY invoice_date,id LIMIT 1")]
        return {"invoices": rows, "count": len(rows), "reason": "Pending invoices from the local database."}

    def read_invoice(invoice_id: str) -> dict:
        return {"invoice": get_invoice(invoice_id), "reason": "Read stored invoice and supplier fields."}

    def match_po(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        po = db.execute("SELECT * FROM purchase_orders WHERE id=? AND supplier_id=?", (inv.get("po_id"), inv["supplier_id"])).fetchone()
        if not po:
            return {"matched": False, "reason": "PO is missing or does not belong to this supplier."}
        delta = int(inv["amount_paise"]) - int(po["amount_paise"])
        return {"matched": True, "po_id": po["id"], "po_amount_paise": po["amount_paise"],
                "invoice_amount_paise": inv["amount_paise"], "difference_paise": delta,
                "reason": "PO and supplier match." if abs(delta) <= 100 else "Invoice amount differs from PO by more than ₹1."}

    def check_duplicate(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        decision = screen_invoice(db, inv, int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0]))
        reasons = [reason for reason in decision.reasons if "Duplicate" in reason or "already paid" in reason]
        return {"duplicate": bool(reasons), "reasons": reasons, "reason": "; ".join(reasons) or "No duplicate found."}

    def verify_payee(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        expected = inv["supplier"].get("bank_or_upi")
        matches = bool(expected and inv.get("bank_or_upi") and expected.strip().casefold() == inv["bank_or_upi"].strip().casefold())
        return {"matches_supplier_master": matches, "reason": "Payee matches supplier master." if matches else "Payee needs owner review; supplier master was not changed."}

    def check_budget(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        weekly = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        paid = int(db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE created_at >= date('now','weekday 1','-7 days')").fetchone()[0])
        reserved = int(db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM invoices WHERE status='approved' AND id<>?", (invoice_id,)).fetchone()[0])
        left = weekly - paid - reserved
        fits = left >= int(inv["amount_paise"])
        return {"fits": fits, "budget_left_paise": max(0, left), "reason": "Within weekly budget." if fits else "Would exceed the weekly payment budget."}

    def forecast_cash(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        cash = int(db.execute("SELECT value FROM settings WHERE key='cash_balance_paise'").fetchone()[0])
        reserve = int(db.execute("SELECT value FROM settings WHERE key='minimum_reserve_paise'").fetchone()[0])
        start, end = date.today().isoformat(), (date.today() + timedelta(days=7)).isoformat()
        dues = int(db.execute("""SELECT COALESCE(SUM(po.amount_paise),0) FROM purchase_orders po
            WHERE po.due_date BETWEEN ? AND ? AND NOT EXISTS (
              SELECT 1 FROM invoices i JOIN payments p ON p.invoice_id=i.id WHERE i.po_id=po.id)""", (start, end)).fetchone()[0])
        projected = cash - int(inv["amount_paise"]) - dues
        return {"projected_balance_paise": projected, "minimum_reserve_paise": reserve,
                "warning": projected < reserve, "reason": "Below reserve." if projected < reserve else "Above reserve."}

    def request_approval(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        weekly = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        decision = screen_invoice(db, inv, weekly)
        if decision.status == "auto_pay":
            # The model cannot convert a clean rule result into an owner hold.
            return {"requested": False, "approved": False, "terminal": False,
                    "rule_decision": "auto_pay", "reason": "Server rules found no hold reason. Continue to pay_invoice."}
        status = "blocked" if decision.status == "block" else "hold"
        reason = "; ".join(decision.reasons)
        db.execute("UPDATE invoices SET status=?,reason=? WHERE id=? AND payment_id IS NULL", (status, reason, invoice_id))
        audit(db, "agent_invoice_decided", invoice_id, {"status": status, "reasons": decision.reasons})
        db.commit()
        return {"requested": status == "hold", "approved": False, "terminal": True,
                "terminal_state": "blocked" if status == "blocked" else "held",
                "rule_decision": decision.status, "reason": reason or "Server rules require owner review."}

    def pay_invoice(invoice_id: str) -> dict:
        inv = get_invoice(invoice_id)
        prior_payment = db.execute("SELECT * FROM payments WHERE invoice_id=?", (invoice_id,)).fetchone()
        if prior_payment:
            return {"paid": False, "terminal": True, "terminal_state": "payment pending" if prior_payment["status"] == "PENDING" else "already attempted",
                    "payment": dict(prior_payment), "reason": "This invoice already has a payment attempt; no second transfer was sent."}
        weekly = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
        screening = screen_invoice(db, inv, weekly)
        if screening.status != "auto_pay":
            status = "blocked" if screening.status == "block" else "hold"
            reason = "; ".join(screening.reasons) or "Full screening did not allow automatic payment."
            db.execute("UPDATE invoices SET status=?,reason=? WHERE id=? AND payment_id IS NULL", (status, reason, invoice_id))
            audit(db, "agent_invoice_decided", invoice_id, {"status": status, "reasons": screening.reasons})
            db.commit()
            return {"paid": False, "terminal": True, "terminal_state": "blocked" if status == "blocked" else "held", "reason": reason}
        payment_check = payment_guard(db, inv, weekly)
        if payment_check.status != "pay":
            reason = "; ".join(payment_check.reasons)
            db.execute("UPDATE invoices SET status='blocked',reason=? WHERE id=? AND payment_id IS NULL", (reason, invoice_id))
            audit(db, "agent_invoice_decided", invoice_id, {"status": "blocked", "reasons": payment_check.reasons})
            db.commit()
            return {"paid": False, "terminal": True, "terminal_state": "blocked", "reason": reason}
        payment = make_payment(db, inv, source="AGENT")
        return {"paid": payment["status"] == "SUCCESS", "terminal": True,
                "terminal_state": "paid" if payment["status"] == "SUCCESS" else "payment pending", "payment": payment,
                "reason": payment.get("reason") or f"Server-side rules passed; payment status is {payment['status']}."}

    return {"list_pending": list_pending, "read_invoice": read_invoice, "match_po": match_po,
            "check_duplicate": check_duplicate, "verify_payee": verify_payee, "check_budget": check_budget,
            "forecast_cash": forecast_cash, "request_approval": request_approval, "pay_invoice": pay_invoice}


def _standard_pipeline_after_quota(emit) -> dict:
    # Resolve already-submitted Cashfree transfers first. Their invoice payment_id
    # prevents the deterministic pipeline from ever dispatching them again.
    if isinstance(adapter, CashfreeSandboxAdapter):
        with database() as db:
            pending_payments = [item[0] for item in db.execute(
                "SELECT id FROM payments WHERE mode='CASHFREE TEST' AND status='PENDING' ORDER BY created_at,id")]
        for payment_id in pending_payments:
            try:
                check_payment_status(payment_id)
            except Exception:
                LOGGER.exception("Cashfree status check failed before quota fallback for payment %s", payment_id)

    run_id = uuid.uuid4().hex[:8]
    with database() as db:
        failed_ids = [item[0] for item in db.execute(
            "SELECT DISTINCT i.id FROM invoices i JOIN audit_log a ON a.entity_id=i.id "
            "WHERE i.status='needs_review' AND a.event='agent_needs_review'")]
        for invoice_id in failed_ids:
            db.execute("UPDATE invoices SET status='pending',reason='' WHERE id=? AND status='needs_review' AND payment_id IS NULL", (invoice_id,))
            audit(db, "agent_retry_rules_after_quota", invoice_id, {"reason": "Agent failure was rechecked by deterministic pipeline."})
        pending_ids = [item[0] for item in db.execute(
            "SELECT id FROM invoices WHERE status='pending' AND payment_id IS NULL ORDER BY invoice_date,id")]
        db.commit()

    outcomes = {"paid": 0, "held": 0, "blocked": 0, "payment_pending": 0}
    emit({"type": "mode", "mode": "standard_pipeline"})
    emit({"type": "fallback", "message": "Daily API quota reached. Finishing pending invoices with the Standard pipeline."})
    for invoice_id in pending_ids:
        emit({"type": "invoice_start", "invoice_id": invoice_id, "message": f"Standard pipeline checking {invoice_id}"})
        with database() as db:
            invoice = row(db, invoice_id)
            weekly = int(db.execute("SELECT value FROM settings WHERE key='weekly_budget_paise'").fetchone()[0])
            decision = screen_invoice(db, invoice, weekly)
            if decision.status == "auto_pay":
                payment = make_payment(db, invoice, run_id=run_id, source="STANDARD PIPELINE")
                state = "paid" if payment["status"] == "SUCCESS" else "payment_pending"
                reason = payment.get("reason") or ""
            else:
                state = "blocked" if decision.status == "block" else "held"
                payment = None
                status = "blocked" if decision.status == "block" else "hold"
                reason = "; ".join(decision.reasons)
                db.execute("UPDATE invoices SET status=?,reason=? WHERE id=?", (status, reason, invoice_id))
                audit(db, "standard_pipeline_decision", invoice_id,
                      {"decision": decision.status, "reasons": decision.reasons, "agent_quota_fallback": True})
                db.commit()
            outcomes[state] += 1
        emit({"type": "invoice_result", "invoice_id": invoice_id, "status": state,
              "reason": reason, "reason_translations": _reason_translations(reason) if reason else {},
              "message": {"paid":"Standard pipeline paid safely.", "held":"Standard pipeline held this invoice for review.",
                          "blocked":"Standard pipeline blocked this invoice by rule.",
                          "payment_pending":"Standard pipeline payment is pending; it will not be resent."}[state]})
    return outcomes


@app.post("/agent/run")
def run_safe_agent(language: str = "en") -> StreamingResponse:
    def stream():
        events: queue.Queue = queue.Queue()

        def send(event: dict):
            return "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"

        yield send({"type": "mode", "mode": "agent"})

        def work():
            try:
                outcomes = {"paid": 0, "held": 0, "blocked": 0, "needs_review": 0, "payment_pending": 0}
                processed = 0
                daily_quota = False
                while True:
                    with database() as db:
                        next_invoice = db.execute("SELECT id FROM invoices WHERE status='pending' AND payment_id IS NULL ORDER BY invoice_date,id LIMIT 1").fetchone()
                    if not next_invoice:
                        break
                    invoice_id = next_invoice["id"]
                    processed += 1
                    events.put({"type": "invoice_start", "invoice_id": invoice_id, "message": f"Checking invoice {invoice_id}"})
                    try:
                        with database() as db:
                            result = run_function_agent(
                                f"Process only invoice {invoice_id}.", _agent_handlers(db, invoice_id), events.put, max_steps=12)
                            current = row(db, invoice_id)
                            if current["status"] == "pending" and not current.get("payment_id"):
                                raise RuntimeError("Agent finished without a paid, held, or blocked decision")
                            state = "payment_pending" if current.get("payment_id") and current["status"] == "pending" else current["status"]
                            reason = current.get("reason") or result.get("answer", "")
                    except DailyQuotaExceeded:
                        LOGGER.warning("Gemini daily quota reached; stopping agent calls and switching to Standard pipeline")
                        daily_quota = True
                        break
                    except Exception:
                        LOGGER.exception("Agent failed for invoice %s", invoice_id)
                        with database() as db:
                            db.execute("UPDATE invoices SET status='needs_review',reason='Agent could not finish safe checks. Owner review required.' WHERE id=?", (invoice_id,))
                            audit(db, "agent_needs_review", invoice_id, {"reason": "Agent could not finish safe checks."})
                            db.commit()
                        state, reason = "needs_review", "Could not finish the checks. Owner review is needed."
                    outcomes[state] = outcomes.get(state, 0) + 1
                    events.put({"type": "invoice_result", "invoice_id": invoice_id, "status": state,
                                "reason": reason,
                                "reason_translations": _reason_translations(reason) if state in {"hold", "blocked"} and reason else {},
                                "message": {"paid":"Paid safely.", "hold":"Sent for owner approval.", "blocked":"Blocked by payment rules.",
                                            "needs_review":"Needs review. No automatic payment was attempted after the failure.",
                                            "payment_pending":"Payment submitted and status is pending."}.get(state, reason)})
                if daily_quota:
                    fallback_outcomes = _standard_pipeline_after_quota(events.put)
                    previously_completed = sum(outcomes.get(key, 0) for key in ("paid", "hold", "held", "blocked", "payment_pending"))
                    events.put({"type": "done", "processed": previously_completed + sum(fallback_outcomes.values()),
                                "outcomes": fallback_outcomes,
                                "answer": "Daily API quota reached. Pending invoices were finished with the Standard pipeline."})
                    return
                events.put({"type": "done", "processed": processed, "outcomes": outcomes,
                            "answer": f"Checked {processed} pending invoices."})
            except Exception:
                LOGGER.exception("Agent run failed before invoice processing")
                events.put({"type": "error", "message": "The agent could not start. Please review pending invoices."})
            finally:
                events.put(None)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        while True:
            event = events.get()
            if event is None:
                break
            yield send(event)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/demo/reset")
def reset_demo() -> dict:
    with database() as db:
        db.execute("DELETE FROM payments")
        db.execute("DELETE FROM audit_log")
        db.execute("DELETE FROM invoices")
        db.execute("DELETE FROM purchase_orders")
        db.execute("DELETE FROM supplier_aliases")
        db.execute("DELETE FROM suppliers")
        db.execute("DELETE FROM settings")
        db.commit()
        seed(db)
    return {"reset": True, "invoices": 15, "payment_mode": payment_mode()}


@app.on_event("startup")
def initialize_database() -> None:
    with connect(DB_PATH) as db:
        seed(db)


frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
if frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
