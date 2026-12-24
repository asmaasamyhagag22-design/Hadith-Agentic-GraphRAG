"""Optional OpenAI Responses transport for the existing text and two-tool workflows."""
from contextvars import ContextVar
import json
import os
from types import SimpleNamespace

import httpx

DEFAULT_MODEL = "gpt-4.1-mini"
usage_log = ContextVar("openai_usage", default=None)


def request(items, instruction, *, tools=()):
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ValueError("OPENAI_API_KEY required for OpenAI generation")
    body = {"input": items, "model": DEFAULT_MODEL, "temperature": 0, "store": False,
            "max_output_tokens": 1500}
    if instruction:
        body["instructions"] = instruction
    if tools:
        body.update(tools=tools, parallel_tool_calls=False)
    response = httpx.post("https://api.openai.com/v1/responses", json=body,
                          headers={"Authorization": "Bearer " + key}, timeout=90)
    if not response.is_success:
        try:
            code = response.json()["error"]["code"]
        except (KeyError, TypeError, ValueError):
            code = "request_error"
        raise RuntimeError(f"OpenAI HTTP {response.status_code} ({code})")
    data = response.json()
    log = usage_log.get()
    if log is not None:
        log.append(data.get("usage") or {})
    if data.get("status") != "completed":
        raise RuntimeError("Incomplete OpenAI response")
    return data["output"]


def _text(output):
    return "".join(p["text"] for item in output if item["type"] == "message"
                   for p in item["content"] if p["type"] == "output_text").strip()


def generate(prompt, instruction, history):
    messages = [{"role": "assistant" if role == "model" else role, "content": text}
                for role, text in history]
    messages.append({"role": "user", "content": prompt})
    return _text(request(messages, instruction))


def agent_turn(contents, instruction, declarations, allow_tools):
    """Translate the agent's in-memory tool history, preserving the call/output IDs."""
    from google.genai import types

    items, pending = [], []
    for turn in contents:
        for part in turn.parts:
            if part.function_call:
                call = part.function_call
                pending.append(call.id)
                items.append({"type": "function_call", "call_id": call.id, "name": call.name,
                              "arguments": json.dumps(call.args, ensure_ascii=False)})
            elif part.function_response:
                items.append({"type": "function_call_output", "call_id": pending.pop(0),
                              "output": json.dumps(part.function_response.response, ensure_ascii=False)})
            elif part.text:
                items.append({"role": "assistant" if turn.role == "model" else "user",
                              "content": part.text})
    tools = [{"type": "function", "name": d.name, "description": d.description,
              "parameters": d.parameters_json_schema, "strict": False} for d in declarations]
    output = request(items, instruction, tools=tools if allow_tools else [])
    calls = [types.FunctionCall(id=item["call_id"], name=item["name"],
                                args=json.loads(item["arguments"]))
             for item in output if item["type"] == "function_call"]
    text = _text(output)
    parts = [types.Part(function_call=c) for c in calls] or [types.Part.from_text(text=text)]
    content = types.Content(role="model", parts=parts)
    return SimpleNamespace(function_calls=calls, text=text, candidates=[SimpleNamespace(content=content)])
