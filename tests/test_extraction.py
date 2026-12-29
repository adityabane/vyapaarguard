import os
import shutil
from pathlib import Path

import pytest

from vyapaar_guard.extraction import extract_fields, extract_file
from vyapaar_guard.store import connect


def extraction_db(path):
    db = connect(path)
    db.execute("INSERT INTO suppliers VALUES(?,?,?,?)", ("SA", "Aditya Foods", "+91-9000000010", "adityafoods@okaxis"))
    db.execute("INSERT INTO suppliers VALUES(?,?,?,?)", ("SB", "Asha Foods", "+91-9000000011", "ashafoods@okaxis"))
    db.execute("INSERT INTO purchase_orders VALUES(?,?,?,?)", ("PO102", "SA", 500000, "2026-12-27"))
    db.execute("INSERT INTO purchase_orders VALUES(?,?,?,?)", ("PO101", "SB", 425000, "2026-12-27"))
    db.commit()
    return db


def test_windows_image_ocr_uses_unquoted_project_tessdata(tmp_path):
    binary = shutil.which("tesseract") or Path("C:/Program Files/Tesseract-OCR/tesseract.exe")
    if not Path(binary).is_file():
        pytest.skip("Tesseract executable is not installed")
    image = Path("data/samples/WhatsApp Image 2026-12-27 at 5.49.28 PM.jpeg")
    assert image.is_file(), "real WhatsApp sample image is required"
    db = extraction_db(tmp_path / "image.sqlite3")
    result = extract_file(image, db)
    expected_data = Path("data/tessdata").resolve()
    assert result["source"] == "image_ocr"
    assert Path(os.environ["TESSDATA_PREFIX"]).resolve() == expected_data
    assert '"' not in os.environ["TESSDATA_PREFIX"]
    fields = result["fields"]
    assert result["valid_field_count"] > 0
    assert fields["amount_paise"] is None or fields["amount_paise"] > 0
    assert fields["invoice_date"] is None or len(fields["invoice_date"]) == 10
    assert fields["po_id"] is None or any(char.isdigit() for char in fields["po_id"])
    assert fields["bank_or_upi"] is None or not any(char.isspace() for char in fields["bank_or_upi"])
    if fields["upi_detected"] and " " in fields["upi_detected"]:
        assert fields["upi_needs_confirmation"] and fields["bank_or_upi"] is None


def test_pasted_invoice_matches_supplier_and_po_labels_without_guessing(tmp_path):
    db = extraction_db(tmp_path / "text.sqlite3")
    # Plain-text transcription of the supplied photo, with common no-colon labels.
    sample = """TAX INVOICE
From    Aditya Foods
Invoice No AF-045
Date 2026-12-27
Amount 5000.00
PO No    PO102
UPI adityafoods@okaxis"""
    result = extract_fields(sample, db)
    assert result["fields"]["supplier_id"] == "SA"
    assert result["fields"]["supplier_name"] == "Aditya Foods"
    assert result["fields"]["po_id"] == "PO102"

    for supplier_label in ("Supplier", "Vendor", "From", "आपूर्तिकर्ता", "पुरवठादार"):
        for po_label in ("PO", "PO No", "Purchase Order", "खरीद आदेश", "खरेदी आदेश"):
            localized = extract_fields(f"{supplier_label}  Aditya Foods\n{po_label}  PO102", db)
            assert localized["fields"]["supplier_id"] == "SA"
            assert localized["fields"]["po_id"] == "PO102"

    ambiguous = extract_fields("Aditya Foods and Asha Foods\nPO102 PO101", db)
    assert ambiguous["fields"]["supplier_id"] is None
    assert ambiguous["fields"]["po_id"] is None
    assert set(ambiguous["ambiguities"]) == {"supplier_id", "po_id"}
