"""Small SQLite data layer. All monetary values are integer paise."""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Supplier:
    id: str
    name: str
    phone: str
    bank_or_upi: str


@dataclass(frozen=True)
class PurchaseOrder:
    id: str
    supplier_id: str
    amount_paise: int
    due_date: str


@dataclass(frozen=True)
class Invoice:
    id: str
    supplier_id: str
    invoice_no: str
    invoice_date: str
    amount_paise: int
    po_id: str | None
    bank_or_upi: str | None
    file_hash: str
    confidence: float
    status: str = "pending"


SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers(id TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL, bank_or_upi TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS supplier_aliases(supplier_id TEXT NOT NULL REFERENCES suppliers(id), alias TEXT NOT NULL, PRIMARY KEY(supplier_id,alias));
CREATE TABLE IF NOT EXISTS purchase_orders(id TEXT PRIMARY KEY, supplier_id TEXT NOT NULL REFERENCES suppliers(id), amount_paise INTEGER NOT NULL, due_date TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invoices(id TEXT PRIMARY KEY, supplier_id TEXT NOT NULL, invoice_no TEXT NOT NULL, invoice_date TEXT NOT NULL, amount_paise INTEGER NOT NULL, po_id TEXT, bank_or_upi TEXT, file_hash TEXT NOT NULL, confidence REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending', reason TEXT, payment_id TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, invoice_id TEXT UNIQUE NOT NULL, amount_paise INTEGER NOT NULL, idempotency_key TEXT UNIQUE NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'SUCCESS', reason TEXT, cf_transfer_id TEXT, event_code TEXT NOT NULL DEFAULT 'payment_dispatched', source TEXT NOT NULL DEFAULT 'STANDARD PIPELINE', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, entity_id TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extraction_cache(file_hash TEXT PRIMARY KEY, engine TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""


def row_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}
