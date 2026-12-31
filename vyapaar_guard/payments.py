"""Payment adapters. Mock is the default; Cashfree is pinned to sandbox."""
from dataclasses import dataclass
import hashlib
import base64
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

LOGGER = logging.getLogger(__name__)


def _safe_log_value(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lower = key.lower()
            if any(part in lower for part in ("secret", "token", "account_number", "phone", "email", "authorization", "client_id", "vpa")):
                result[key] = "[REDACTED]"
            else:
                result[key] = _safe_log_value(item)
        return result
    if isinstance(value, list):
        return [_safe_log_value(item) for item in value]
    return value


@dataclass(frozen=True)
class PaymentResult:
    payment_id: str
    mode: str = "MOCK"
    status: str = "SUCCESS"
    reason: str | None = None
    cf_transfer_id: str | None = None


class PaymentAdapter:
    def pay(self, invoice_id: str, amount_paise: int, idempotency_key: str, supplier_id: str | None = None, run_id: str | None = None) -> PaymentResult:
        raise NotImplementedError


class MockPaymentAdapter(PaymentAdapter):
    def __init__(self, reason: str | None = None):
        self.reason = reason

    def pay(self, invoice_id: str, amount_paise: int, idempotency_key: str, supplier_id: str | None = None, run_id: str | None = None) -> PaymentResult:
        token = hashlib.sha256(idempotency_key.encode()).hexdigest()[:16]
        return PaymentResult(f"mock_{token}", "MOCK", "SUCCESS", self.reason)


class CashfreeSandboxAdapter(PaymentAdapter):
    BASE_URL = "https://sandbox.cashfree.com/payout"
    API_VERSION = "2024-01-01"
    # Cashfree-documented sandbox-only bank/IFSC pairs. These are never supplier master data.
    TEST_BANKS = {
        "S01": ("026291800001191", "YESB0000262"),
        "S02": ("00011020001772", "HDFC0000001"),
        "S03": ("000890289871772", "SCBL0036078"),
        "S04": ("000100289877623", "SBIN0008752"),
        "S05": ("00224412311300", "YESB0000001"),
    }

    def __init__(self, client_id: str, client_secret: str):
        if not client_id or not client_secret:
            raise ValueError("CASHFREE_CLIENT_ID and CASHFREE_CLIENT_SECRET are missing")
        self.client_id, self.client_secret = client_id, client_secret

    @classmethod
    def from_env(cls):
        return cls(os.getenv("CASHFREE_CLIENT_ID", ""), os.getenv("CASHFREE_CLIENT_SECRET", ""))

    def _request(self, method: str, path: str, payload: dict | None = None, query: dict | None = None):
        url = self.BASE_URL + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {
            "x-client-id": self.client_id, "x-client-secret": self.client_secret,
            "x-api-version": self.API_VERSION, "Content-Type": "application/json",
        }
        public_key_path = os.getenv("CASHFREE_PUBLIC_KEY_PATH")
        if public_key_path:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
            with open(public_key_path, "rb") as key_file:
                public_key = serialization.load_pem_public_key(key_file.read())
            timestamp = str(int(time.time()))
            encrypted = public_key.encrypt(
                f"{self.client_id}.{timestamp}".encode(),
                padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
            )
            headers["x-cf-signature"] = base64.b64encode(encrypted).decode("ascii")
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                body = json.loads(response.read() or b"{}")
                LOGGER.info("cashfree_call %s", json.dumps({"endpoint": url, "method": method,
                            "http_status": response.status, "response_body": _safe_log_value(body)}, ensure_ascii=False))
                return response.status, body
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read() or b"{}")
            except (ValueError, OSError):
                detail = {"message": str(exc)}
            LOGGER.info("cashfree_call %s", json.dumps({"endpoint": url, "method": method,
                        "http_status": exc.code, "response_body": _safe_log_value(detail)}, ensure_ascii=False))
            return exc.code, detail
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            LOGGER.warning("cashfree_call %s", json.dumps({"endpoint": url, "method": method,
                           "http_status": None, "response_body": {"error": str(exc)}}, ensure_ascii=False))
            raise

    def _status(self, transfer_id: str) -> dict:
        code, body = self._request("GET", "/transfers", query={"transfer_id": transfer_id})
        if code >= 400:
            raise RuntimeError(f"Cashfree status check failed ({code}): {body.get('message', 'unknown error')}")
        return body

    def check_transfer_status(self, transfer_id: str) -> tuple[str, str | None, str | None]:
        """Fetch a previously submitted transfer; this never creates or resends one."""
        body = self._status(transfer_id)
        status = str(body.get("status") or body.get("status_code") or "PENDING").upper()
        reason = body.get("status_description") or body.get("status_code")
        if status in {"RECEIVED", "APPROVAL_PENDING", "PROCESSING"}:
            status = "PENDING"
        elif status in {"COMPLETED", "SUCCESSFUL"}:
            status = "SUCCESS"
        return status, body.get("cf_transfer_id"), reason

    def pay(self, invoice_id: str, amount_paise: int, idempotency_key: str, supplier_id: str | None = None, run_id: str | None = None) -> PaymentResult:
        bank = self.TEST_BANKS.get(supplier_id or "")
        if not bank:
            return MockPaymentAdapter(f"No Cashfree sandbox test bank mapping for supplier {supplier_id}; used mock.").pay(invoice_id, amount_paise, idempotency_key)
        token = hashlib.sha256(idempotency_key.encode()).hexdigest()[:12].upper()
        transfer_id = f"VG_{token}_{uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key).hex[:12].upper()}"
        beneficiary_id = f"VG_{supplier_id}"
        try:
            code, body = self._request("POST", "/beneficiary", {
                "beneficiary_id": beneficiary_id,
                "beneficiary_name": f"Test {supplier_id}",
                "beneficiary_instrument_details": {"bank_account_number": bank[0], "bank_ifsc": bank[1]},
                "beneficiary_contact_details": {"beneficiary_email": f"{supplier_id.lower()}@example.com",
                                                "beneficiary_phone": "9999999999",
                                                "beneficiary_country_code": "+91"},
            })
            if code == 409:
                # Bank details may already belong to another Cashfree beneficiary.
                # Resolve and use that real sandbox beneficiary ID before transfer.
                lookup_code, lookup = self._request("GET", "/beneficiary", query={
                    "bank_account_number": bank[0], "bank_ifsc": bank[1],
                })
                if lookup_code >= 400:
                    detail = lookup.get("message") or lookup.get("code") or "existing beneficiary lookup failed"
                    return MockPaymentAdapter(f"Cashfree sandbox beneficiary lookup failed ({lookup_code}: {detail}); used mock.").pay(invoice_id, amount_paise, idempotency_key)
                beneficiary_id = lookup.get("beneficiary_id") or lookup.get("beneficiary_details", {}).get("beneficiary_id")
                if not beneficiary_id:
                    return MockPaymentAdapter("Cashfree sandbox could not resolve the existing beneficiary ID; used mock.").pay(invoice_id, amount_paise, idempotency_key)
            elif code >= 400:
                if code == 403:
                    return MockPaymentAdapter("Cashfree test setup was denied (403); using mock payment.").pay(invoice_id, amount_paise, idempotency_key)
                detail = body.get("message") or body.get("code") or "no response detail"
                return MockPaymentAdapter(f"Cashfree sandbox beneficiary setup failed ({code}: {detail}); used mock.").pay(invoice_id, amount_paise, idempotency_key)
            code, body = self._request("POST", "/transfers", {
                "transfer_id": transfer_id,
                "transfer_amount": round(amount_paise / 100, 2),
                "transfer_mode": "banktransfer",
                "beneficiary_details": {"beneficiary_id": beneficiary_id},
            })
            if code >= 500:
                # Cashfree documents that 5xx must be status checked, never re-submitted.
                body = self._status(transfer_id)
            elif code == 409:
                body = self._status(transfer_id)
            elif code >= 400:
                return MockPaymentAdapter(f"Cashfree sandbox request rejected ({code}): {body.get('message', 'request error')}; used mock.").pay(invoice_id, amount_paise, idempotency_key)
            cf_transfer_id = body.get("cf_transfer_id")
            status = str(body.get("status", "")).upper()
            if status in {"PENDING", "RECEIVED", "APPROVAL_PENDING"}:
                body = self._status(transfer_id)
                cf_transfer_id = body.get("cf_transfer_id") or cf_transfer_id
            status = str(body.get("status", "PENDING")).upper()
            if status in {"SUCCESS", "SUCCESSFUL", "COMPLETED"}:
                return PaymentResult(transfer_id, "CASHFREE TEST", "SUCCESS", cf_transfer_id=cf_transfer_id)
            if status in {"FAILED", "REJECTED", "CANCELLED"}:
                detail = body.get("status_description") or body.get("status_code") or status
                return MockPaymentAdapter(f"Cashfree sandbox transfer ended {status} ({detail}); used mock.").pay(invoice_id, amount_paise, idempotency_key)
            return PaymentResult(transfer_id, "CASHFREE TEST", "PENDING", "Cashfree transfer is pending; it was status-checked and will not be sent again.", cf_transfer_id)
        except (TimeoutError, urllib.error.URLError, OSError, ValueError) as exc:
            # Network errors are ambiguous. Status check first and persist unresolved transfers.
            try:
                body = self._status(transfer_id)
                status = str(body.get("status", "PENDING")).upper()
                if status in {"SUCCESS", "SUCCESSFUL", "COMPLETED"}:
                    return PaymentResult(transfer_id, "CASHFREE TEST", "SUCCESS", cf_transfer_id=body.get("cf_transfer_id"))
                if status in {"FAILED", "REJECTED", "CANCELLED"}:
                    return MockPaymentAdapter(f"Cashfree sandbox status is {status}; mock recorded the demo payment.").pay(invoice_id, amount_paise, idempotency_key)
                return PaymentResult(transfer_id, "CASHFREE TEST", "PENDING", "Cashfree request timed out; status check is pending and no mock payment was made.", body.get("cf_transfer_id"))
            except Exception as status_exc:
                return PaymentResult(transfer_id, "CASHFREE TEST", "PENDING", f"Cashfree request failed ({exc}); status check also failed ({status_exc}). No mock payment was made.")


def build_payment_adapter():
    mode = os.getenv("PAYMENT_ADAPTER", "mock").strip().lower()
    if mode == "cashfree_test":
        try:
            return CashfreeSandboxAdapter.from_env()
        except ValueError as exc:
            return MockPaymentAdapter(f"{exc}; used mock.")
    return MockPaymentAdapter()
