"""Evaluate extraction, PO matching and payment-rule compliance on fixtures."""
import csv
import json
from collections import defaultdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
sys.path.insert(0, str(ROOT))

from vyapaar_guard.extraction import extract_file
from vyapaar_guard.rules import screen_invoice
from vyapaar_guard.store import connect, seed

FIELDS = ("supplier_id", "invoice_number", "invoice_date", "amount_paise", "po_reference", "upi_or_bank")


def normalized(result):
    fields = result.get("fields", {})
    return {"supplier_id": fields.get("supplier_id"), "invoice_number": fields.get("invoice_no"),
            "invoice_date": fields.get("invoice_date"), "amount_paise": fields.get("amount_paise"),
            "po_reference": fields.get("po_id"), "upi_or_bank": fields.get("bank_or_upi")}


def main():
    expected = json.loads((DATA / "expected.json").read_text(encoding="utf-8"))
    db = connect(":memory:")
    seed(db)
    grouped = defaultdict(lambda: {"correct": 0, "total": 0, "po_correct": 0, "samples": 0})
    extraction_rows = []
    for sample in expected.get("extraction", []):
        result = extract_file(DATA / "samples" / sample["file"], db)
        predicted, wanted = normalized(result), sample["expected"]
        group_key = (sample["language"], sample["input_type"], result.get("engine", "unknown"))
        group = grouped[group_key]
        group["samples"] += 1
        group["correct"] += sum(predicted[field] == wanted[field] for field in FIELDS)
        group["total"] += len(FIELDS)
        po = db.execute("SELECT supplier_id FROM purchase_orders WHERE id=?", (predicted["po_reference"],)).fetchone() if predicted["po_reference"] else None
        po_correct = predicted["po_reference"] == wanted["po_reference"] and predicted["supplier_id"] == wanted["supplier_id"] and po is not None and po["supplier_id"] == predicted["supplier_id"]
        group["po_correct"] += int(po_correct)
        extraction_rows.append({"file":sample["file"], "language":sample["language"], "input_type":sample["input_type"],
                                "engine":result.get("engine", "unknown"), "fields_correct":sum(predicted[f] == wanted[f] for f in FIELDS),
                                "fields_total":len(FIELDS), "po_match":bool(po_correct)})

    extraction_report = {}
    for (language, input_type, engine), values in sorted(grouped.items()):
        key = f"{language}/{input_type}/{engine}"
        extraction_report[key] = {"field_accuracy":round(values["correct"] / values["total"], 4) if values["total"] else 0,
                                  "invoice_po_match_accuracy":round(values["po_correct"] / values["samples"], 4) if values["samples"] else 0,
                                  "samples":values["samples"]}

    rule_db = connect(":memory:")
    seed(rule_db)
    rules_expected = expected["expected"]
    expected_status = {**{invoice:"auto_pay" for invoice in rules_expected["auto_pay"]},
                       **{invoice:"block" for invoice in rules_expected["block"]},
                       **{invoice:"hold" for invoice in rules_expected["hold"]}}
    rules_correct = 0
    rules_actual = {}
    for invoice in rule_db.execute("SELECT * FROM invoices ORDER BY invoice_date,id").fetchall():
        decision = screen_invoice(rule_db, dict(invoice), expected["weekly_budget_paise"])
        expected_value = expected_status[invoice["id"]]
        rules_actual[invoice["id"]] = decision.status
        rules_correct += int(decision.status == expected_value)
        if decision.status == "auto_pay":
            rule_db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode) VALUES(?,?,?,?,?)",
                            (f"eval_{invoice['id']}", invoice["id"], invoice["amount_paise"], f"eval:{invoice['id']}", "MOCK"))
    rule_db.commit()

    baseline_path = DATA / "manual_baseline.csv"
    with baseline_path.open(encoding="utf-8-sig", newline="") as stream:
        baseline = list(csv.DictReader(stream))
    if baseline:
        checked = [row for row in baseline if row.get("invoice_id") in rules_actual]
        baseline_report = {"status":"measured", "rows":len(checked),
                           "catch_accuracy":sum((rules_actual[row["invoice_id"]] == "block") == (row.get("expected_catch", "").lower() == "true") for row in checked) / len(checked) if checked else 0}
    else:
        baseline_report = {"status":"not measured", "rows":0}

    report = {"field_extraction_and_po_matching_by_language_type_engine":extraction_report,
              "approval_rule_compliance":{"language":"all", "input_type":"seed_week", "engine":"deterministic_rules",
                                          "accuracy":round(rules_correct / len(expected_status), 4), "correct":rules_correct, "total":len(expected_status)},
              "duplicate_fraud_catches_vs_manual_baseline":baseline_report,
              "sample_results":extraction_rows}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
