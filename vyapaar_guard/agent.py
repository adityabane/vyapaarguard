"""Bounded Gemini function-calling loop for one safe invoice decision."""
from __future__ import annotations

import json
import logging
import os
import re
import time

LOGGER = logging.getLogger(__name__)


class DailyQuotaExceeded(RuntimeError):
    """Gemini daily quota is exhausted; callers must stop model requests."""
TOOL_NAMES = (
    "list_pending", "read_invoice", "match_po", "check_duplicate", "verify_payee",
    "check_budget", "forecast_cash", "request_approval", "pay_invoice",
)


def _is_rate_limit(exc: Exception) -> bool:
    for value in (getattr(exc, "status_code", None), getattr(exc, "code", None),
                  getattr(getattr(exc, "response", None), "status_code", None)):
        if str(value) == "429":
            return True
    return bool(re.search(r"\b429\b|RESOURCE_EXHAUSTED", str(exc), re.I))


def _is_daily_quota(exc: Exception) -> bool:
    message = str(exc).casefold()
    return bool(re.search(r"\bdaily\b|per[\s_-]*day|day\s+quota|quota.{0,100}(?:daily|per[\s_-]*day)|(?:requests|tokens).{0,40}per[\s_-]*day", message))


def _retry_seconds(exc: Exception) -> float:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    text = str(exc)
    for pattern in (r'"retryDelay"\s*:\s*"([\d.]+)s"', r"retry\s+in\s+([\d.]+)\s*s", r"retry-after[:= ]+([\d.]+)"):
        match = re.search(pattern, text, re.I)
        if match:
            return max(0.0, float(match.group(1)))
    return 30.0


def run_function_agent(question: str, handlers: dict, emit, max_steps: int = 12) -> dict:
    api_key, model = os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_MODEL")
    if not api_key or not model:
        raise RuntimeError("Gemini key or model is missing")
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    declarations = []
    descriptions = {
        "list_pending": "List the current invoice's pending state. Takes no arguments.",
        "read_invoice": "Read stored invoice and supplier data without changing it.",
        "match_po": "Check invoice PO existence, supplier match, and amount against the stored purchase order.",
        "check_duplicate": "Check duplicate invoice rules using stored invoice/payment data.",
        "verify_payee": "Compare invoice payee details with supplier master. Never change either value.",
        "check_budget": "Check current weekly budget availability for this invoice.",
        "forecast_cash": "Calculate projected cash after this invoice and dues in the next seven days.",
        "request_approval": "End this invoice in owner review. This does not approve or pay.",
        "pay_invoice": "Attempt payment only after server-side current rules pass; never approve or change supplier details.",
    }
    for name in TOOL_NAMES:
        declarations.append(types.FunctionDeclaration(
            name=name, description=descriptions[name],
            parameters_json_schema={
                "type": "object",
                "properties": {"invoice_id": {"type": "string", "description": "Stored invoice ID"}},
                "required": [] if name == "list_pending" else ["invoice_id"],
            },
        ))
    tool = types.Tool(function_declarations=declarations)
    contents = [types.Content(role="user", parts=[types.Part.from_text(text=(
        "Process exactly one pending invoice safely. Inspect only the supplied invoice ID. "
        "Call read_invoice, match_po, check_duplicate, verify_payee, check_budget and forecast_cash "
        "in one tool-call turn when possible. Call request_approval for anything held or uncertain. Never claim owner "
        "approval. Only call pay_invoice for a clean invoice after those checks. No tool can approve "
        "or edit supplier details. " + question
    ))])]
    steps = 0
    tool_cache = {}
    terminal_state = None
    try:
        while steps < max_steps:
            rate_limit_retries = 0
            while True:
                try:
                    response = client.models.generate_content(
                        model=model, contents=contents,
                        config=types.GenerateContentConfig(tools=[tool], temperature=0.1, max_output_tokens=768),
                    )
                    break
                except Exception as exc:
                    if _is_rate_limit(exc) and _is_daily_quota(exc):
                        raise DailyQuotaExceeded("Gemini daily quota reached") from exc
                    if not _is_rate_limit(exc) or rate_limit_retries >= 3:
                        raise
                    delay = _retry_seconds(exc)
                    rate_limit_retries += 1
                    LOGGER.warning("Gemini rate limit; waiting %.1f seconds before retry %d", delay, rate_limit_retries)
                    emit({"type": "waiting", "seconds": delay, "message": "Waiting for API limit"})
                    time.sleep(delay)
            calls = list(response.function_calls or [])
            if not calls:
                return {"answer": (response.text or "Invoice review finished.").strip(), "steps": steps, "terminal_state": terminal_state}
            # Preserve the SDK response object itself (including thought signatures).
            contents.append(response.candidates[0].content)
            results = []
            tool_failure = None
            for call in calls:
                name, args = call.name, dict(call.args or {})
                cache_key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str))
                if cache_key in tool_cache:
                    result = tool_cache[cache_key]
                    emit({"type": "tool_reuse", "tool": name, "arguments": args,
                          "result": result, "reason": "Reused saved result; the tool was not run again."})
                elif terminal_state:
                    result = {"ok": False, "terminal": True, "reason": f"Invoice already ended as {terminal_state}; no action was run."}
                    emit({"type": "tool_reuse", "tool": name, "arguments": args, "result": result, "reason": result["reason"]})
                elif tool_failure:
                    result = {"ok": False, "reason": "Stopped after an earlier tool failed."}
                    emit({"type": "tool_reuse", "tool": name, "arguments": args, "result": result, "reason": result["reason"]})
                elif steps >= max_steps:
                    result = {"ok": False, "reason": "Invoice step limit reached; marked for review."}
                    emit({"type": "tool_start", "tool": name, "arguments": args})
                    emit({"type": "tool_result", "tool": name, "arguments": args, "result": result, "reason": result["reason"]})
                else:
                    steps += 1
                    emit({"type": "tool_start", "tool": name, "arguments": args})
                    try:
                        if name not in handlers:
                            result = {"ok": False, "reason": "Unknown tool refused by server."}
                        else:
                            result = handlers[name](**args)
                    except Exception as exc:
                        LOGGER.exception("Agent tool %s failed", name)
                        result = {"ok": False, "failure": True, "reason": "Tool failed; invoice needs review."}
                        tool_failure = str(exc)
                    tool_cache[cache_key] = result
                    if isinstance(result, dict) and result.get("terminal"):
                        terminal_state = result.get("terminal_state", "completed")
                    emit({"type": "tool_result", "tool": name, "arguments": args, "result": result,
                          "reason": result.get("reason", "Completed") if isinstance(result, dict) else "Completed"})
                # The current SDK model includes call ids on FunctionCall and FunctionResponse.
                function_response = types.FunctionResponse(id=call.id, name=name, response={"result": result})
                results.append(types.Part(function_response=function_response))
            # A single user-role message answers all function calls from this turn.
            contents.append(types.Content(role="user", parts=results))
            if tool_failure:
                raise RuntimeError("Agent tool failed")
            if terminal_state:
                return {"answer": f"Invoice ended as {terminal_state}.", "steps": steps, "terminal_state": terminal_state}
            if steps >= max_steps:
                raise RuntimeError("Agent invoice step limit reached")
        raise RuntimeError("Agent invoice step limit reached")
    finally:
        client.close()
