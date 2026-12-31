from vyapaar_guard.payments import CashfreeSandboxAdapter, MockPaymentAdapter, build_payment_adapter
from contextlib import contextmanager
import base64
import time
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def test_cashfree_request_has_fresh_public_key_signature(monkeypatch, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "cashfree.pem"
    pem.write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv("CASHFREE_PUBLIC_KEY_PATH", str(pem))
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    signatures = []

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b"{}"

    def open_request(req, timeout):
        signatures.append(req.get_header("X-cf-signature"))
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", open_request)
    adapter._request("GET", "/transfers")
    signature = base64.b64decode(signatures[0])
    decrypted = key.decrypt(signature, padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None))
    client_id, timestamp = decrypted.decode().split(".")
    assert client_id == "test-id" and abs(int(timestamp) - int(time.time())) <= 2


def test_cashfree_uses_sandbox_only_and_test_supplier_data(monkeypatch):
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    calls = []

    def request(method, path, payload=None, query=None):
        calls.append((method, path, payload, query))
        if method == "POST" and path == "/beneficiary":
            return 201, {"beneficiary_id": "VG_S01"}
        if method == "POST" and path == "/transfers":
            return 200, {"transfer_id": payload["transfer_id"], "cf_transfer_id": "cf-123", "status": "SUCCESS"}
        raise AssertionError((method, path))

    monkeypatch.setattr(adapter, "_request", request)
    result = adapter.pay("I001", 425000, "invoice:I001", "S01", "A1B2C3D4")
    assert result.mode == "CASHFREE TEST" and result.status == "SUCCESS"
    assert result.cf_transfer_id == "cf-123"
    assert "A1B2C3D4" in calls[1][2]["transfer_id"]
    assert calls[1][2]["transfer_mode"] == "banktransfer"
    assert adapter.BASE_URL == "https://sandbox.cashfree.com/payout"
    assert calls[0][2]["beneficiary_instrument_details"] == {
        "bank_account_number": "026291800001191", "bank_ifsc": "YESB0000262"}


def test_cashfree_pending_is_checked_and_never_mocked(monkeypatch):
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    calls = []

    def request(method, path, payload=None, query=None):
        calls.append((method, path))
        if method == "POST" and path == "/beneficiary":
            return 201, {"beneficiary_id": "VG_S01"}
        if method == "POST" and path == "/transfers":
            return 200, {"status": "RECEIVED"}
        if method == "GET" and path == "/transfers":
            return 200, {"status": "PENDING"}
        raise AssertionError((method, path))

    monkeypatch.setattr(adapter, "_request", request)
    result = adapter.pay("I001", 425000, "invoice:I001", "S01")
    assert result.mode == "CASHFREE TEST" and result.status == "PENDING"
    assert calls == [("POST", "/beneficiary"), ("POST", "/transfers"), ("GET", "/transfers")]


def test_cashfree_transfer_conflict_checks_existing_id_without_mock(monkeypatch):
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    calls = []
    def request(method, path, payload=None, query=None):
        calls.append((method, path, payload, query))
        if path == "/beneficiary": return 201, {"beneficiary_id": "VG_S01"}
        if method == "POST": return 409, {"message": "Transfer Id already exists"}
        assert query["transfer_id"] == calls[1][2]["transfer_id"]
        return 200, {"status": "SUCCESS", "cf_transfer_id": "cf-existing"}
    monkeypatch.setattr(adapter, "_request", request)
    result = adapter.pay("I001", 425000, "invoice:I001", "S01")
    assert result.mode == "CASHFREE TEST" and result.status == "SUCCESS"
    assert calls[2][0:2] == ("GET", "/transfers")
    assert len(calls[1][2]["transfer_id"]) <= 40


def test_existing_bank_beneficiary_uses_resolved_id(monkeypatch):
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    calls = []

    def request(method, path, payload=None, query=None):
        calls.append((method, path, payload, query))
        if method == "POST" and path == "/beneficiary":
            return 409, {"code": "beneficiary_already_exists"}
        if method == "GET" and path == "/beneficiary":
            assert query == {"bank_account_number": "026291800001191", "bank_ifsc": "YESB0000262"}
            return 200, {"beneficiary_id": "existing-sandbox-id"}
        if method == "POST" and path == "/transfers":
            return 200, {"cf_transfer_id": "cf-existing", "status": "SUCCESS"}
        raise AssertionError((method, path))

    monkeypatch.setattr(adapter, "_request", request)
    result = adapter.pay("I001", 425000, "invoice:I001", "S01", "A1B2C3D4")
    assert result.mode == "CASHFREE TEST" and result.status == "SUCCESS"
    transfer = next(call[2] for call in calls if call[1] == "/transfers")
    assert transfer["beneficiary_details"]["beneficiary_id"] == "existing-sandbox-id"


def test_missing_cashfree_keys_falls_back_to_mock_with_reason(monkeypatch):
    monkeypatch.setenv("PAYMENT_ADAPTER", "cashfree_test")
    monkeypatch.delenv("CASHFREE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CASHFREE_CLIENT_SECRET", raising=False)
    adapter = build_payment_adapter()
    result = adapter.pay("I001", 425000, "invoice:I001")
    assert isinstance(adapter, MockPaymentAdapter)
    assert "missing" in result.reason


def test_cashfree_beneficiary_403_uses_friendly_mock_label(monkeypatch):
    adapter = CashfreeSandboxAdapter("test-id", "test-secret")
    calls=[]
    def request(method, path, payload=None, query=None):
        calls.append((method,path))
        return 403, {"message":"long provider-specific denial detail"}
    monkeypatch.setattr(adapter,"_request",request)
    result=adapter.pay("I001",425000,"invoice:I001","S01")
    assert result.mode=="MOCK"
    assert "denied (403)" in result.reason
    assert "long provider-specific" not in result.reason
    assert calls==[("POST","/beneficiary")]


def test_demo_does_not_redispatch_invoice_with_pending_payment(monkeypatch, tmp_path):
    from vyapaar_guard import api
    from vyapaar_guard.store import connect, seed

    db = connect(tmp_path / "pending-demo.sqlite3")
    seed(db)
    db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status,reason,cf_transfer_id) VALUES(?,?,?,?,?,?,?,?)",
               ("cashfree-existing", "I001", 425000, "invoice:I001:run:OLD", "CASHFREE TEST", "PENDING", "Pending check", "cf-old"))
    db.execute("UPDATE invoices SET status='pending',payment_id='cashfree-existing' WHERE id='I001'")
    db.commit()

    @contextmanager
    def database_context():
        yield db

    class CountingMock(MockPaymentAdapter):
        def __init__(self):
            super().__init__()
            self.invoice_calls = []

        def pay(self, invoice_id, *args, **kwargs):
            self.invoice_calls.append(invoice_id)
            return super().pay(invoice_id, *args, **kwargs)

    payment_adapter = CountingMock()
    monkeypatch.setattr(api, "database", database_context)
    monkeypatch.setattr(api, "adapter", payment_adapter)
    result = api.run_demo_week()
    existing = next(item for item in result["outcomes"] if item["invoice_id"] == "I001")
    assert existing["already_attempted"] is True
    assert existing["payment"]["cf_transfer_id"] == "cf-old"
    assert "I001" not in payment_adapter.invoice_calls
    db.close()


def test_check_status_updates_saved_pending_payment(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from vyapaar_guard import api
    from vyapaar_guard.store import connect, seed

    db = connect(tmp_path / "status-check.sqlite3")
    seed(db)
    db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status,cf_transfer_id) VALUES(?,?,?,?,?,?,?)",
               ("VG_RUN_TOKEN", "I001", 425000, "invoice:I001:run:RUN", "CASHFREE TEST", "PENDING", "cf-old"))
    db.execute("UPDATE invoices SET status='pending',payment_id='VG_RUN_TOKEN' WHERE id='I001'")
    db.commit()

    @contextmanager
    def database_context():
        yield db

    cashfree = CashfreeSandboxAdapter("test-id", "test-secret")
    calls = []

    def request(method, path, payload=None, query=None):
        calls.append((method, path, query))
        return 200, {"transfer_id": "VG_RUN_TOKEN", "cf_transfer_id": "cf-old", "status": "SUCCESS"}

    monkeypatch.setattr(cashfree, "_request", request)
    monkeypatch.setattr(api, "database", database_context)
    monkeypatch.setattr(api, "adapter", cashfree)
    result = api.check_payment_status("VG_RUN_TOKEN")
    assert result["status"] == "SUCCESS"
    assert calls == [("GET", "/transfers", {"transfer_id": "VG_RUN_TOKEN"})]
    assert db.execute("SELECT status FROM invoices WHERE id='I001'").fetchone()[0] == "paid"
    db.close()


def test_refresh_all_checks_every_pending_cashfree_transfer(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from vyapaar_guard import api
    from vyapaar_guard.store import connect, seed

    db = connect(tmp_path / "all-status-checks.sqlite3")
    seed(db)
    for inv_id, transfer_id in (("I001", "VG_FIRST"), ("I002", "VG_SECOND")):
        amount = db.execute("SELECT amount_paise FROM invoices WHERE id=?", (inv_id,)).fetchone()[0]
        db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status) VALUES(?,?,?,?,?,?)",
                   (transfer_id, inv_id, amount, f"invoice:{inv_id}:run:R", "CASHFREE TEST", "PENDING"))
        db.execute("UPDATE invoices SET payment_id=?,status='pending' WHERE id=?", (transfer_id, inv_id))
    db.commit()

    @contextmanager
    def database_context():
        yield db

    cashfree = CashfreeSandboxAdapter("test-id", "test-secret")
    checked = []

    def request(method, path, payload=None, query=None):
        checked.append(query["transfer_id"])
        return 200, {"status": "SUCCESS", "cf_transfer_id": f"cf-{query['transfer_id']}"}

    monkeypatch.setattr(cashfree, "_request", request)
    monkeypatch.setattr(api, "database", database_context)
    monkeypatch.setattr(api, "adapter", cashfree)
    result = api.check_all_pending_payment_statuses()
    assert result["checked"] == 2
    assert checked == ["VG_FIRST", "VG_SECOND"]
    assert {row["status"] for row in result["payments"]} == {"SUCCESS"}
    db.close()
