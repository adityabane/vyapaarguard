"""Deterministic invoice screening and payment-time guards."""
import re
import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    status: str  # auto_pay, hold, block
    reasons: tuple[str, ...]


def normalize_invoice(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def duplicate_invoice_reason(db: sqlite3.Connection, invoice: dict) -> str | None:
    earlier = db.execute("""SELECT id,invoice_no,file_hash FROM invoices
        WHERE rowid < (SELECT rowid FROM invoices WHERE id=?)
          AND (file_hash=? OR (supplier_id=? AND upper(replace(replace(replace(invoice_no,'-',''),' ',''),'/',''))=?))
        ORDER BY rowid LIMIT 1""",
        (invoice["id"], invoice["file_hash"], invoice["supplier_id"], normalize_invoice(invoice["invoice_no"]))).fetchone()
    if not earlier:
        return None
    matches = []
    if earlier["file_hash"] == invoice["file_hash"]:
        matches.append("file hash")
    if normalize_invoice(earlier["invoice_no"]) == normalize_invoice(invoice["invoice_no"]):
        matches.append(f"supplier invoice number {normalize_invoice(invoice['invoice_no'])}")
    return f"Duplicate of invoice {earlier['id']}: {' and '.join(matches)} matched."


def screen_invoice(db: sqlite3.Connection, invoice: dict, weekly_budget_paise: int) -> Decision:
    reasons: list[str] = []
    supplier = db.execute("SELECT * FROM suppliers WHERE id=?", (invoice["supplier_id"],)).fetchone()
    po = db.execute("SELECT * FROM purchase_orders WHERE id=? AND supplier_id=?", (invoice.get("po_id"), invoice["supplier_id"])).fetchone()
    if not supplier:
        return Decision("hold", ("Unknown supplier",))
    if not invoice.get("po_id") or not po:
        return Decision("hold", ("Missing or unmatched purchase order",))
    if not invoice.get("invoice_no") or not invoice.get("bank_or_upi") or not invoice.get("amount_paise"):
        return Decision("hold", ("Required invoice field is missing",))
    if float(invoice.get("confidence", 0)) < 0.8:
        return Decision("hold", ("OCR confidence is below 0.80",))

    duplicate_reason = duplicate_invoice_reason(db, invoice)
    if duplicate_reason:
        return Decision("block", (duplicate_reason,))
    paid_match = db.execute("SELECT i.id FROM invoices i JOIN payments p ON p.invoice_id=i.id WHERE i.id<>? AND i.supplier_id=? AND i.amount_paise=? AND i.po_id=? ORDER BY i.rowid LIMIT 1",
                            (invoice["id"], invoice["supplier_id"], invoice["amount_paise"], invoice["po_id"])).fetchone()
    if paid_match:
        return Decision("block", (f"Duplicate of invoice {paid_match['id']}: supplier, amount and PO {invoice['po_id']} already paid.",))
    if abs(int(invoice["amount_paise"]) - int(po["amount_paise"])) > 100:
        reasons.append("Invoice amount differs from PO by more than ₹1")
    if invoice["bank_or_upi"].strip().casefold() != supplier["bank_or_upi"].strip().casefold():
        reasons.append("Bank or UPI differs from supplier master; owner must verify by calling saved number")
    paid = db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE created_at >= date('now','weekday 1','-7 days')").fetchone()[0]
    reserved = db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM invoices WHERE status='approved' AND id<>?", (invoice["id"],)).fetchone()[0]
    if int(paid) + int(reserved) + int(invoice["amount_paise"]) > weekly_budget_paise:
        return Decision("block", ("Weekly payment budget would be exceeded",))
    return Decision("hold", tuple(reasons)) if reasons else Decision("auto_pay", ())


def payment_guard(db: sqlite3.Connection, invoice: dict, weekly_budget_paise: int) -> Decision:
    """Recheck duplicate and budget immediately before dispatch."""
    duplicate_reason = duplicate_invoice_reason(db, invoice)
    if duplicate_reason:
        return Decision("block", (duplicate_reason,))
    paid = db.execute("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE created_at >= date('now','weekday 1','-7 days')").fetchone()[0]
    if int(paid) + int(invoice["amount_paise"]) > weekly_budget_paise:
        return Decision("block", ("Weekly payment budget exceeded at payment time",))
    return Decision("pay", ())
