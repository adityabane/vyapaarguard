from datetime import date
from pathlib import Path

from vyapaar_guard import extraction
from vyapaar_guard.store import connect, seed


def test_dotenv_gemini_key_overrides_older_environment_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "older-process-key")
    monkeypatch.setenv("GEMINI_MODEL", "older-process-model")
    (tmp_path / ".env").write_text("GEMINI_API_KEY=project-env-key\nGEMINI_MODEL=project-env-model\n", encoding="utf-8")
    extraction.load_project_environment(tmp_path / ".env")
    assert __import__("os").environ["GEMINI_API_KEY"] == "project-env-key"
    assert __import__("os").environ["GEMINI_MODEL"] == "project-env-model"


def test_mock_gemini_validation_and_hash_cache(tmp_path, monkeypatch):
    db = connect(tmp_path / "gemini.sqlite3")
    seed(db)
    image = Path("data/samples/photo_en.jpg")
    calls = []

    def fake_gemini(content, mime_type, model, api_key):
        calls.append((mime_type, model, api_key))
        return {"supplier":"Asha Foods", "invoice_number":"AF-TEST-1", "invoice_date":date.today().isoformat(),
                "amount":"4250.00", "po_reference":"PO101", "upi_or_bank":"ashafoods@okaxis"}

    monkeypatch.setenv("GEMINI_API_KEY", "fake-server-key")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(extraction, "_call_gemini", fake_gemini)
    first = extraction.extract_file(image, db)
    second = extraction.extract_file(image, db)
    assert first["engine"] == "gemini"
    assert first["review_required"] is False
    assert first["fields"]["amount_paise"] == 425000
    assert second["cached"] is True
    assert len(calls) == 1


def test_gemini_failure_falls_back_to_tesseract_and_does_not_fix_payee(tmp_path, monkeypatch):
    db = connect(tmp_path / "fallback.sqlite3")
    seed(db)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-server-key")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(extraction, "_call_gemini", lambda *args: (_ for _ in ()).throw(RuntimeError("429 rate limit")))
    monkeypatch.setattr(extraction, "_ocr_images", lambda *args: {"fields": {
        "supplier_id":"S01", "supplier_name":"Asha Foods", "supplier_detected":"Asha Foods",
        "invoice_no":"AF-TEST-2", "invoice_date":date.today().isoformat(), "amount_paise":425000,
        "po_id":"PO101", "bank_or_upi":"new@okaxis", "upi_detected":"new@okaxis", "upi_needs_confirmation":False,
    }, "raw_text":"mock OCR"})
    result = extraction.extract_file(Path("data/samples/photo_en.jpg"), db)
    assert result["engine"] == "tesseract"
    assert result["review_required"] is True
    assert result["fields"]["bank_or_upi"] == "new@okaxis"
    assert result["validation_checks"]["upi_or_bank_matches_master"] is False


def test_hindi_gemini_keeps_original_and_english_supplier_and_item_text(tmp_path, monkeypatch):
    db = connect(tmp_path / "hindi.sqlite3")
    seed(db)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-server-key")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(extraction, "_call_gemini", lambda *args: {
        "supplier": "आशा फूड्स", "supplier_english": "Asha Foods", "invoice_number": "AF-TEST-3",
        "invoice_date": date.today().isoformat(), "amount": "4250", "po_reference": "PO101",
        "upi_or_bank": "ashafoods@okaxis", "item_descriptions": "चावल", "item_descriptions_english": "rice",
    })
    result = extraction.extract_file(Path("data/samples/photo_en.jpg"), db)
    assert result["fields"]["supplier_id"] == "S01"
    assert result["fields"]["supplier_original"] == "आशा फूड्स"
    assert result["fields"]["supplier_english"] == "Asha Foods"
    assert result["fields"]["item_descriptions_original"] == "चावल"
    assert result["fields"]["item_descriptions_english"] == "rice"
    assert result["fields"]["invoice_no"] == "AF-TEST-3"
    assert result["fields"]["po_id"] == "PO101"
