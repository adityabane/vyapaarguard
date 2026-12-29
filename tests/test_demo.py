from contextlib import contextmanager
import json
from pathlib import Path

from vyapaar_guard import api
from vyapaar_guard.payments import MockPaymentAdapter
from vyapaar_guard.store import connect, seed


def test_reset_demo_week_twice_shows_expected_outcomes(tmp_path, monkeypatch):
    db = connect(tmp_path / "demo.sqlite3")
    seed(db)

    @contextmanager
    def opened():
        yield db

    monkeypatch.setattr(api, "database", opened)
    monkeypatch.setattr(api, "adapter", MockPaymentAdapter())

    run_ids = []
    for _ in range(2):
        reset = api.reset_demo()
        assert reset["invoices"] == 15
        assert api.cashflow("I001")["warning"] is False
        result = api.run_demo_week()
        run_ids.append(result["run_id"])
        by_id = {item["invoice_id"]: item for item in result["outcomes"]}
        expected = json.loads((Path(__file__).resolve().parents[1] / "data" / "expected.json").read_text(encoding="utf-8"))["expected"]
        expected_decisions = {**{item:"auto_pay" for item in expected["auto_pay"]},
                              **{item:"block" for item in expected["block"]},
                              **{item:"hold" for item in expected["hold"]}}
        assert {item: outcome["decision"] for item, outcome in by_id.items()} == expected_decisions
        assert by_id["I001"]["decision"] == "auto_pay"
        assert by_id["I001"]["payment"]["status"] == "SUCCESS"
        assert by_id["I006"]["decision"] == "block"
        assert "Duplicate" in " ".join(by_id["I006"]["reasons"])
        assert by_id["I013"]["decision"] == "hold"
        assert by_id["I014"]["decision"] == "hold"
        assert by_id["I015"]["decision"] == "block"
        assert "budget" in " ".join(by_id["I015"]["reasons"]).lower()
        assert result["metrics"]["matching_accuracy"]["percent"] == 100
        assert result["metrics"]["rule_compliance"]["percent"] == 100
        assert result["metrics"]["duplicate_fraud_catches"]["caught"] >= 1
        assert result["metrics"]["duplicate_fraud_catches"]["manual_baseline"]["status"] == "not measured"
        warning_id = result["cashflow_warning"]["invoice_id"]
        assert by_id[warning_id]["decision"] == "auto_pay"
        assert result["cashflow_warning"]["amount_paise"] == by_id[warning_id]["payment"]["amount_paise"]
        assert api.payment_log("en")["payments"]
    assert run_ids[0] != run_ids[1]
    db.close()
