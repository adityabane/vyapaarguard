import json
import asyncio
import sys
import types
import asyncio
from contextlib import contextmanager

from vyapaar_guard import api
from vyapaar_guard.agent import DailyQuotaExceeded, run_function_agent
from vyapaar_guard.payments import MockPaymentAdapter
from vyapaar_guard.store import connect, seed


def db_context(tmp_path, monkeypatch, name):
    db = connect(tmp_path / name)
    seed(db)

    @contextmanager
    def opened():
        yield db

    monkeypatch.setattr(api, "database", opened)
    return db


def test_agent_model_selects_tool_and_emits_call_and_result(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    received = {"calls": 0, "closed": False}
    returned_content = {"preserve": "model-returned-content"}

    class Response:
        def __init__(self, calls=(), text="Done"):
            self.function_calls = list(calls)
            self.text = text
            self.candidates = [types.SimpleNamespace(content=returned_content)]

    class Client:
        def __init__(self, api_key):
            assert api_key == "test-key"
            self.models = types.SimpleNamespace(generate_content=self.generate)

        def generate(self, **kwargs):
            received["calls"] += 1
            if received["calls"] == 1:
                calls = [types.SimpleNamespace(name="list_pending", args={}, id="call-1"),
                         types.SimpleNamespace(name="read_invoice", args={"invoice_id":"I001"}, id="call-2")]
                return Response(calls, "")
            received["contents"] = kwargs["contents"]
            return Response([], "Finished safely")

        def close(self):
            received["closed"] = True

    class Types:
        class FunctionDeclaration:
            def __init__(self, **kwargs): self.kwargs = kwargs
        class Tool:
            def __init__(self, **kwargs): self.kwargs = kwargs
        class Content:
            def __init__(self, **kwargs): self.kwargs = kwargs
        class Part:
            def __init__(self, **kwargs): self.kwargs = kwargs
            @staticmethod
            def from_text(**kwargs): return kwargs
        class FunctionResponse:
            def __init__(self, **kwargs): self.kwargs = kwargs
        class GenerateContentConfig:
            def __init__(self, **kwargs): self.kwargs = kwargs

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    fake_genai.types = Types
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    events = []
    result = run_function_agent("run", {"list_pending": lambda: {"count": 1, "reason": "One invoice."},
                                         "read_invoice": lambda invoice_id: {"id": invoice_id}}, events.append)
    assert result["answer"] == "Finished safely"
    assert [event["type"] for event in events] == ["tool_start", "tool_result", "tool_start", "tool_result"]
    assert events[1]["result"]["count"] == 1
    assert received["contents"][-2] is returned_content
    assert received["contents"][-1].kwargs["role"] == "user"
    response_parts = [part.kwargs["function_response"].kwargs for part in received["contents"][-1].kwargs["parts"]]
    assert [(item["id"], item["name"]) for item in response_parts] == [("call-1", "list_pending"), ("call-2", "read_invoice")]
    assert received["closed"]


def test_agent_request_approval_cannot_override_rule_decisions(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "agent-rule-authority.sqlite3")
    monkeypatch.setattr(api, "adapter", MockPaymentAdapter())
    handlers = api._agent_handlers(db)

    clean_request = handlers["request_approval"]("I001")
    assert clean_request["rule_decision"] == "auto_pay"
    assert clean_request["terminal"] is False
    assert db.execute("SELECT status FROM invoices WHERE id='I001'").fetchone()[0] == "pending"
    paid = handlers["pay_invoice"]("I001")
    assert paid["terminal_state"] == "paid"

    expected = {"I013": ("hold", "Invoice amount"),
                "I014": ("hold", "Bank or UPI"),
                "I006": ("blocked", "Duplicate"),
                "I015": ("blocked", "Weekly payment budget")}
    for invoice_id, (state, reason) in expected.items():
        if invoice_id == "I015":
            db.execute("UPDATE settings SET value='1000000' WHERE key='weekly_budget_paise'")
            db.commit()
        result = handlers["request_approval"](invoice_id)
        assert result["terminal_state"] == ("held" if state == "hold" else "blocked")
        assert reason in result["reason"]
        assert db.execute("SELECT status FROM invoices WHERE id=?", (invoice_id,)).fetchone()[0] == state
    db.close()


def test_assistant_explains_stored_hold_reason_in_selected_language(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "assistant-held-reason.sqlite3")
    db.execute("UPDATE invoices SET status='hold',reason='Invoice amount differs from PO by more than ₹1' WHERE id='I013'")
    db.commit()
    english = api.assistant_summary("Why was an invoice held?", "en")
    hindi = api.assistant_summary("इनवॉइस क्यों रोका गया?", "hi")
    marathi = api.assistant_summary("इनव्हॉइस का थांबवले?", "mr")
    assert english["intent"] == "held" and "I013" in english["answer"]
    assert hindi["intent"] == "held" and "इनवॉइस I013" in hindi["answer"]
    assert marathi["intent"] == "held" and "इनव्हॉइस I013" in marathi["answer"]
    db.close()


def test_duplicate_reason_reaches_invoice_payment_log_csv_and_assistant(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "duplicate-reason-surfaces.sqlite3")
    db.execute("UPDATE invoices SET status='blocked',reason='Duplicate file or supplier invoice number' WHERE id='I006'")
    db.commit()
    listed = next(item for item in api.invoices() if item["id"] == "I006")
    assert "I001" in listed["reason"] and "supplier invoice number AF2601" in listed["reason"]
    english = next(item for item in api.payment_log("en")["payments"] if item["invoice_id"] == "I006")
    hindi = next(item for item in api.payment_log("hi")["payments"] if item["invoice_id"] == "I006")
    marathi = next(item for item in api.payment_log("mr")["payments"] if item["invoice_id"] == "I006")
    assert "I001" in english["message"] and "invoice number AF2601" in english["message"]
    assert "I001" in hindi["message"] and "इनवॉइस नंबर AF2601" in hindi["message"]
    assert "I001" in marathi["message"] and "इनव्हॉइस क्रमांक AF2601" in marathi["message"]
    assert "I001" in api.assistant_summary("Why was an invoice blocked?", "en")["answer"]
    assert "I001" in api.payment_log_csv("mr").body.decode("utf-8-sig")
    db.close()


def test_agent_reuses_duplicate_tool_result_without_reexecution(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    count = {"generated": 0, "tool": 0}

    class Response:
        text = "Finished"
        candidates = [types.SimpleNamespace(content={"model": "content"})]
        def __init__(self, calls=()): self.function_calls = list(calls)

    class Client:
        def __init__(self, api_key): self.models = types.SimpleNamespace(generate_content=self.generate)
        def generate(self, **kwargs):
            count["generated"] += 1
            if count["generated"] == 1:
                return Response([types.SimpleNamespace(name="list_pending", args={}, id="a"),
                                 types.SimpleNamespace(name="list_pending", args={}, id="b")])
            return Response()
        def close(self): pass

    class Types:
        class FunctionDeclaration:
            def __init__(self, **kwargs): pass
        class Tool:
            def __init__(self, **kwargs): pass
        class Content:
            def __init__(self, **kwargs): self.kwargs = kwargs
        class Part:
            def __init__(self, **kwargs): pass
            @staticmethod
            def from_text(**kwargs): return kwargs
        class FunctionResponse:
            def __init__(self, **kwargs): pass
        class GenerateContentConfig:
            def __init__(self, **kwargs): pass

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_genai.types = Types
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    events = []

    def list_pending():
        count["tool"] += 1
        return {"count": 1}

    run_function_agent("run", {"list_pending": list_pending}, events.append)
    assert count["tool"] == 1
    assert sum(event["type"] == "tool_reuse" for event in events) == 1


def test_agent_429_waits_for_suggested_delay_then_retries(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    waits = []

    class RateLimit(Exception):
        status_code = 429

    class Client:
        def __init__(self, api_key):
            self.models = types.SimpleNamespace(generate_content=self.generate)
        def generate(self, **kwargs):
            if not waits:
                raise RateLimit('RESOURCE_EXHAUSTED; retry in 2.5s')
            return types.SimpleNamespace(function_calls=[], text="Done")
        def close(self): pass

    class Types:
        class FunctionDeclaration:
            def __init__(self, **kwargs): pass
        class Tool:
            def __init__(self, **kwargs): pass
        class Content:
            def __init__(self, **kwargs): pass
        class Part:
            @staticmethod
            def from_text(**kwargs): return kwargs
        class GenerateContentConfig:
            def __init__(self, **kwargs): pass

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_genai.types = Types
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setattr("vyapaar_guard.agent.time.sleep", waits.append)
    events = []
    result = run_function_agent("run", {}, events.append)
    assert result["answer"] == "Done"
    assert waits == [2.5]
    assert events[0]["message"] == "Waiting for API limit"


def test_daily_quota_429_stops_agent_and_uses_standard_pipeline(tmp_path, monkeypatch):
    db_path = tmp_path / "quota-fallback.sqlite3"

    @contextmanager
    def database_context():
        db = connect(db_path)
        seed(db)
        try:
            yield db
        finally:
            db.close()

    class TestCashfree(api.CashfreeSandboxAdapter):
        def pay(self, invoice_id, amount_paise, idempotency_key, supplier_id=None, run_id=None):
            return MockPaymentAdapter().pay(invoice_id, amount_paise, idempotency_key, supplier_id, run_id)

    monkeypatch.setattr(api, "database", database_context)
    monkeypatch.setattr(api, "adapter", TestCashfree("test-id", "test-secret"))
    with database_context() as db:
        db.execute("UPDATE invoices SET status='needs_review' WHERE id='I001'")
        api.audit(db, "agent_needs_review", "I001", {"reason":"prior agent failure"})
        db.execute("UPDATE invoices SET status='needs_review' WHERE id='I015'")
        db.execute("UPDATE invoices SET status='pending',payment_id='started-I014' WHERE id='I014'")
        db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status) VALUES(?,?,?,?,?,?)",
                   ("started-I014", "I014", 450000, "started-I014", "CASHFREE TEST", "PENDING"))
        db.commit()

    status_checks=[]
    def finish_started_payment(payment_id):
        status_checks.append(payment_id)
        with database_context() as db:
            db.execute("UPDATE payments SET status='SUCCESS' WHERE id=?", (payment_id,))
            db.execute("UPDATE invoices SET status='paid' WHERE payment_id=?", (payment_id,))
            db.commit()
    monkeypatch.setattr(api, "check_payment_status", finish_started_payment)
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
    monkeypatch.setenv("GEMINI_MODEL", "mock-model")
    generated={"calls":0}

    class Quota429(Exception):
        status_code=429

    class Client:
        def __init__(self, api_key): self.models=types.SimpleNamespace(generate_content=self.generate)
        def generate(self, **kwargs):
            generated["calls"]+=1
            raise Quota429("429 RESOURCE_EXHAUSTED: daily request quota exceeded per day")
        def close(self): pass

    class Types:
        class FunctionDeclaration:
            def __init__(self, **kwargs): pass
        class Tool:
            def __init__(self, **kwargs): pass
        class Content:
            def __init__(self, **kwargs): pass
        class Part:
            @staticmethod
            def from_text(**kwargs): return kwargs
        class GenerateContentConfig:
            def __init__(self, **kwargs): pass

    fake_genai=types.ModuleType("google.genai")
    fake_genai.Client=Client
    fake_genai.types=Types
    fake_google=types.ModuleType("google")
    fake_google.genai=fake_genai
    monkeypatch.setitem(sys.modules,"google",fake_google)
    monkeypatch.setitem(sys.modules,"google.genai",fake_genai)
    response=api.run_safe_agent()

    async def collect():
        parts=[part.decode() if isinstance(part,bytes) else part async for part in response.body_iterator]
        return "".join(parts)

    output=asyncio.run(collect())
    with database_context() as db:
        rows={item["id"]:dict(item) for item in db.execute("SELECT id,status,payment_id FROM invoices")}
        payments=[dict(item) for item in db.execute("SELECT * FROM payments")]
    assert generated["calls"]==1
    assert status_checks==["started-I014"]
    assert rows["I001"]["status"]=="paid"  # agent-failure review was rerun
    assert rows["I015"]["status"]=="needs_review"  # unrelated review was left alone
    assert rows["I006"]["status"]=="blocked" and rows["I013"]["status"]=="blocked"
    assert sum(payment["source"]=="STANDARD PIPELINE" and payment["invoice_id"]!="I014" for payment in payments)==11
    assert sum(payment["invoice_id"]=="I014" for payment in payments)==1
    assert '"mode": "standard_pipeline"' in output and "Daily API quota reached" in output


def test_agent_payment_tool_refuses_invoice_when_screening_fails(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "agent-rule-gate.sqlite3")
    calls = []

    class CountingMock(MockPaymentAdapter):
        def pay(self, invoice_id, *args, **kwargs):
            calls.append(invoice_id)
            return super().pay(invoice_id, *args, **kwargs)

    monkeypatch.setattr(api, "adapter", CountingMock())
    db.execute("UPDATE invoices SET amount_paise=amount_paise+5000 WHERE id='I001'")
    db.commit()
    result = api._agent_handlers(db)["pay_invoice"]("I001")
    assert result["paid"] is False
    assert "differs from PO" in result["reason"]
    assert calls == []
    db.close()


def test_agent_retry_after_success_does_not_dispatch_invoice_twice(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "agent-retry.sqlite3")
    calls = []

    class CountingMock(MockPaymentAdapter):
        def pay(self, invoice_id, *args, **kwargs):
            calls.append(invoice_id)
            return super().pay(invoice_id, *args, **kwargs)

    monkeypatch.setattr(api, "adapter", CountingMock())
    pay = api._agent_handlers(db)["pay_invoice"]
    first = pay("I001")
    retry = pay("I001")
    assert first["paid"] is True
    assert retry["paid"] is False
    assert db.execute("SELECT source FROM payments WHERE invoice_id='I001'").fetchone()[0] == "AGENT"
    assert calls == ["I001"]
    assert db.execute("SELECT COUNT(*) FROM payments WHERE invoice_id='I001'").fetchone()[0] == 1
    db.close()


def test_pipeline_fallback_retry_with_new_run_id_reuses_existing_payment(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "agent-fallback-idempotency.sqlite3")
    calls = []

    class CountingMock(MockPaymentAdapter):
        def pay(self, invoice_id, *args, **kwargs):
            calls.append(invoice_id)
            return super().pay(invoice_id, *args, **kwargs)

    monkeypatch.setattr(api, "adapter", CountingMock())
    invoice = dict(db.execute("SELECT * FROM invoices WHERE id='I001'").fetchone())
    first = api.make_payment(db, invoice)
    retry = api.make_payment(db, invoice, "another-run")
    assert first["id"] == retry["id"]
    assert retry["source"] == "STANDARD PIPELINE"
    assert calls == ["I001"]
    assert db.execute("SELECT COUNT(*) FROM payments WHERE invoice_id='I001'").fetchone()[0] == 1
    db.close()


def test_payment_log_translates_stored_event_and_exports_bom_csv(tmp_path, monkeypatch):
    db = db_context(tmp_path, monkeypatch, "localized-log.sqlite3")
    db.execute("INSERT INTO payments(id,invoice_id,amount_paise,idempotency_key,mode,status,event_code) VALUES(?,?,?,?,?,?,?)",
               ("p1", "I001", 425000, "invoice:I001", "MOCK", "SUCCESS", "payment_success"))
    db.commit()
    hindi = api.payment_log("hi")["payments"][0]
    marathi = api.payment_log("mr")["payments"][0]
    assert "भुगतान हुआ" in hindi["message"] and hindi["status_label"] == "सफल"
    assert "दिल" in marathi["message"] and marathi["status_label"] == "यशस्वी"
    response = api.payment_log_csv("mr")
    assert response.body.startswith("\ufeff".encode("utf-8"))
    assert "पेमेंट आयडी".encode() in response.body
    db.close()


def test_chat_replies_in_detected_question_language(tmp_path, monkeypatch):
    db_context(tmp_path, monkeypatch, "chat-language.sqlite3")
    assert api.assistant_summary("What is the budget left?")["language"] == "en"
    assert api.assistant_summary("बजट कितना बाकी है?")["language"] == "hi"
    assert api.assistant_summary("बजेट किती शिल्लक आहे?")["language"] == "mr"


def test_agent_processes_week_one_invoice_at_a_time_after_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "agent-week.sqlite3"

    @contextmanager
    def database_context():
        db = connect(db_path)
        seed(db)
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(api, "database", database_context)
    monkeypatch.setattr(api, "adapter", MockPaymentAdapter())
    handled = []

    def fake_agent(question, handlers, emit, max_steps=12):
        pending = handlers["list_pending"]()
        assert pending["count"] == 1
        invoice_id = pending["invoices"][0]["id"]
        handled.append((invoice_id, max_steps))
        if invoice_id == "I001":
            raise RuntimeError("simulated provider failure")
        result = handlers["request_approval"](invoice_id)
        return handlers["pay_invoice"](invoice_id) if not result.get("terminal") else result

    monkeypatch.setattr(api, "run_function_agent", fake_agent)
    response = api.run_safe_agent()

    async def collect():
        parts = [part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator]
        return "".join(parts)

    output = asyncio.run(collect())
    with database_context() as db:
        statuses = dict(db.execute("SELECT status,COUNT(*) FROM invoices GROUP BY status").fetchall())
        payment_count = db.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
    assert len(handled) == 15 and all(limit == 12 for _, limit in handled)
    assert statuses == {"blocked": 1, "hold": 2, "needs_review": 1, "paid": 11}
    assert payment_count == 11
    assert '"status": "needs_review"' in output and '"processed": 15' in output
