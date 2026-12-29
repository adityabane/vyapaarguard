import json

from vyapaar_guard.payments import MockPaymentAdapter
from vyapaar_guard.rules import payment_guard, screen_invoice
from vyapaar_guard.store import connect


def fixture_db(tmp_path):
    db = connect(tmp_path / "rules.sqlite3")
    source = json.loads(__import__("pathlib").Path("data/seed.json").read_text(encoding="utf-8"))
    for s in source["suppliers"]:
        db.execute("INSERT INTO suppliers VALUES(?,?,?,?)", (s["id"],s["name"],s["phone"],s["bank_or_upi"]))
    for p in source["purchase_orders"]:
        db.execute("INSERT INTO purchase_orders VALUES(?,?,?,?)", (p["id"],p["supplier_id"],p["amount_paise"],p["due_date"]))
    for inv in source["invoices"]:
        db.execute("INSERT INTO invoices(id,supplier_id,invoice_no,invoice_date,amount_paise,po_id,bank_or_upi,file_hash,confidence) VALUES(?,?,?,?,?,?,?,?,?)",
                   (inv["id"],inv["supplier_id"],inv["invoice_no"],inv["invoice_date"],inv["amount_paise"],inv["po_id"],inv["bank_or_upi"],inv["file_hash"],inv["confidence"]))
    db.commit()
    return db, source


def test_seed_outcomes_cover_required_cases(tmp_path):
    db, source = fixture_db(tmp_path)
    expected = json.loads(__import__("pathlib").Path("data/expected.json").read_text(encoding="utf-8"))["expected"]
    for invoice_id in expected["auto_pay"]:
        inv = dict(db.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone())
        decision = screen_invoice(db, inv, source["weekly_budget_paise"])
        assert decision.status == "auto_pay", (invoice_id, decision)
    for invoice_id in expected["block"]:
        inv = dict(db.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone())
        if invoice_id == "I015":
            # The fixture models prior clean payments before the final invoice arrives.
            for clean_id in expected["auto_pay"]:
                clean = db.execute("SELECT amount_paise FROM invoices WHERE id=?", (clean_id,)).fetchone()
                db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode) VALUES(?,?,?,?,?)",
                           ("p_" + clean_id, clean_id, clean[0], "invoice:" + clean_id, "MOCK"))
        db.commit()
        decision = screen_invoice(db, inv, source["weekly_budget_paise"])
        assert decision.status == "block"
        assert expected["block"][invoice_id].split()[0].lower() in " ".join(decision.reasons).lower()
    for invoice_id in expected["hold"]:
        inv = dict(db.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone())
        assert screen_invoice(db, inv, source["weekly_budget_paise"]).status == "hold"


def test_duplicate_detection_ignores_punctuation(tmp_path):
    db, source = fixture_db(tmp_path)
    inv = dict(db.execute("SELECT * FROM invoices WHERE id='I006'").fetchone())
    inv["invoice_no"] = "AF / 2601"
    assert screen_invoice(db, inv, source["weekly_budget_paise"]).status == "block"


def test_duplicate_reason_names_earlier_invoice_and_matches(tmp_path):
    db, source = fixture_db(tmp_path)
    inv = dict(db.execute("SELECT * FROM invoices WHERE id='I006'").fetchone())
    decision = screen_invoice(db, inv, source["weekly_budget_paise"])
    assert decision.status == "block"
    assert decision.reasons == ("Duplicate of invoice I001: supplier invoice number AF2601 matched.",)


def test_missing_po_or_low_confidence_is_held(tmp_path):
    db, source = fixture_db(tmp_path)
    inv = dict(db.execute("SELECT * FROM invoices WHERE id='I001'").fetchone())
    inv["po_id"] = None
    assert screen_invoice(db, inv, source["weekly_budget_paise"]).status == "hold"


def test_payment_guard_and_mock_idempotency(tmp_path):
    db, source = fixture_db(tmp_path)
    inv = dict(db.execute("SELECT * FROM invoices WHERE id='I001'").fetchone())
    assert payment_guard(db, inv, source["weekly_budget_paise"]).status == "pay"
    mock = MockPaymentAdapter()
    first = mock.pay(inv["id"], inv["amount_paise"], "invoice:I001")
    retry = mock.pay(inv["id"], inv["amount_paise"], "invoice:I001")
    assert first == retry
    db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode) VALUES(?,?,?,?,?)",
               (first.payment_id, inv["id"], inv["amount_paise"], "invoice:I001", first.mode))
    db.commit()
    assert db.execute("SELECT COUNT(*) FROM payments WHERE invoice_id='I001'").fetchone()[0] == 1
    inv["po_id"] = "PO101"
    inv["confidence"] = 0.4
    assert screen_invoice(db, inv, source["weekly_budget_paise"]).status == "hold"
