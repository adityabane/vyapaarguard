import json
import os
import sqlite3
from pathlib import Path

from .models import SCHEMA

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.environ.get("VYAPAARGUARD_DB", ROOT / "data" / "vyapaar_guard.sqlite3"))


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(path or DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    payment_columns = {row[1] for row in db.execute("PRAGMA table_info(payments)")}
    if "status" not in payment_columns:
        db.execute("ALTER TABLE payments ADD COLUMN status TEXT NOT NULL DEFAULT 'SUCCESS'")
    if "reason" not in payment_columns:
        db.execute("ALTER TABLE payments ADD COLUMN reason TEXT")
    if "cf_transfer_id" not in payment_columns:
        db.execute("ALTER TABLE payments ADD COLUMN cf_transfer_id TEXT")
    if "event_code" not in payment_columns:
        db.execute("ALTER TABLE payments ADD COLUMN event_code TEXT NOT NULL DEFAULT 'payment_dispatched'")
    if "source" not in payment_columns:
        db.execute("ALTER TABLE payments ADD COLUMN source TEXT NOT NULL DEFAULT 'STANDARD PIPELINE'")
    return db


def audit(db: sqlite3.Connection, event: str, entity_id: str, detail: dict) -> None:
    db.execute("INSERT INTO audit_log(event,entity_id,detail) VALUES(?,?,?)", (event, entity_id, json.dumps(detail, ensure_ascii=False, sort_keys=True)))


def seed(db: sqlite3.Connection) -> None:
    fixture = json.loads((ROOT / "data" / "seed.json").read_text(encoding="utf-8"))
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('weekly_budget_paise',?)", (str(fixture["weekly_budget_paise"]),))
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('cash_balance_paise',?)", (str(fixture.get("cash_balance_paise", 25000000)),))
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('minimum_reserve_paise',?)", (str(fixture.get("minimum_reserve_paise", 5000000)),))
    if db.execute("SELECT 1 FROM invoices LIMIT 1").fetchone():
        for s in fixture["suppliers"]:
            for alias in s.get("aliases", []):
                db.execute("INSERT OR IGNORE INTO supplier_aliases VALUES(?,?)", (s["id"], alias))
        db.commit()
        return
    for s in fixture["suppliers"]:
        db.execute("INSERT INTO suppliers VALUES(?,?,?,?)", (s["id"], s["name"], s["phone"], s["bank_or_upi"]))
        for alias in s.get("aliases", []):
            db.execute("INSERT OR IGNORE INTO supplier_aliases VALUES(?,?)", (s["id"], alias))
    for p in fixture["purchase_orders"]:
        db.execute("INSERT INTO purchase_orders VALUES(?,?,?,?)", (p["id"], p["supplier_id"], p["amount_paise"], p["due_date"]))
    for inv in fixture["invoices"]:
        db.execute("INSERT INTO invoices(id,supplier_id,invoice_no,invoice_date,amount_paise,po_id,bank_or_upi,file_hash,confidence,status,reason) VALUES(?,?,?,?,?,?,?,?,?,'pending','')",
                   (inv["id"], inv["supplier_id"], inv["invoice_no"], inv["invoice_date"], inv["amount_paise"], inv.get("po_id"), inv.get("bank_or_upi"), inv["file_hash"], inv["confidence"]))
    db.commit()
