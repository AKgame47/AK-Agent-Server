#!/usr/bin/env python3
"""A fake OpenAI-compatible provider, used only by test_e2e.py.

It plays two roles so both server modes can be tested without a real model:
  * no client tools  -> asks for server tools (write_file + publish_site, or
    run_shell + an escaping write when the user message says SHELL)
  * client tools     -> asks for the client's own tool (create_pdf)
"""

import json
import sys
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()


def _call(call_id: str, name: str, args: dict) -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _tool_names(body: dict) -> list:
    return [t.get("function", {}).get("name") for t in (body.get("tools") or [])]


def _last_role(body: dict) -> str:
    messages = body.get("messages") or []
    return messages[-1].get("role") if messages else ""


def _last_user(body: dict) -> str:
    for message in reversed(body.get("messages") or []):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, list):
                return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            return content or ""
    return ""


def _reply(body: dict) -> dict:
    names = _tool_names(body)
    role = _last_role(body)
    user = _last_user(body)
    # the server sends its own set (write_file ...); a client sends create_pdf
    client_tools = "create_pdf" in names and "write_file" not in names

    if client_tools:
        return {"role": "assistant", "content": "", "tool_calls": [_call("call_client_1", "create_pdf", {"name": "report"})]}

    if role == "tool":
        return {"role": "assistant", "content": "Built and published the site."}

    if "SHELL" in user:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _call("call_shell", "run_shell", {"command": "echo hello > note.txt && echo made"}),
                _call("call_escape", "write_file", {"path": "../escape.txt", "content": "nope"}),
            ],
        }

    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            _call("call_write", "write_file", {"path": "site/index.html", "content": "<h1>Hello from the VPS</h1>"}),
            _call("call_publish", "publish_site", {"directory": "site", "name": "demo"}),
        ],
    }


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "mock-model", "object": "model", "owned_by": "mock"}]}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    message = _reply(body)
    if not body.get("stream"):
        return JSONResponse(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model", "mock-model"),
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            }
        )

    async def stream():
        base = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": int(time.time()), "model": body.get("model", "mock-model")}
        for piece in ("Hello ", "from ", "the ", "mock ", "provider."):
            yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {'content': piece}, 'finish_reason': None}]})}\n\n".encode()
        yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 9099, log_level="warning")
