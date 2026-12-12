#!/usr/bin/env python3
"""End-to-end test for ak_agent_server.py against a fake model provider.

Run it on the machine where you will run the server:

    python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
    ./.venv/bin/python test_e2e.py

It starts mock_upstream.py on port 9099 and the server on port 8099, then checks
auth, the model list, the server tool loop, the pass-through mode, streaming,
and the path-escape guard. Exit code 0 means everything passed.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
WORKDIR = Path("/tmp/ak-agent-e2e-workspace")
TOKEN = "e2e-token-0123456789abcdef"
UPSTREAM_PORT = 9099
SERVER_PORT = 8099
BASE = f"http://127.0.0.1:{SERVER_PORT}"

results = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def wait_port(port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def main() -> int:
    if WORKDIR.exists():
        shutil.rmtree(WORKDIR)
    WORKDIR.mkdir(parents=True)

    env = dict(os.environ)
    env.update(
        {
            "AK_UPSTREAM_BASE_URL": f"http://127.0.0.1:{UPSTREAM_PORT}/v1",
            "AK_UPSTREAM_API_KEY": "upstream-key",
            "AK_AGENT_TOKEN": TOKEN,
            "AK_AGENT_MODEL": "mock-model",
            "AK_AGENT_WORKDIR": str(WORKDIR),
            "AK_AGENT_HOST": "127.0.0.1",
            "AK_AGENT_PORT": str(SERVER_PORT),
            "AK_AGENT_LOG_LEVEL": "warning",
        }
    )

    # A server with no token must refuse to start.
    bad_env = dict(env)
    bad_env.pop("AK_AGENT_TOKEN")
    bad = subprocess.run([sys.executable, str(HERE / "ak_agent_server.py")], env=bad_env, capture_output=True, text=True, timeout=60)
    check("refuses to start without AK_AGENT_TOKEN", bad.returncode == 2 and "AK_AGENT_TOKEN" in bad.stderr, bad.stderr[:200])

    upstream = subprocess.Popen([sys.executable, str(HERE / "mock_upstream.py"), str(UPSTREAM_PORT)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    server = subprocess.Popen([sys.executable, str(HERE / "ak_agent_server.py")], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        if not wait_port(UPSTREAM_PORT) or not wait_port(SERVER_PORT):
            out = server.stdout.read().decode()[-2000:] if server.stdout else ""
            print("server did not come up:\n" + out)
            return 1

        client = httpx.Client(timeout=60.0)
        auth = {"Authorization": f"Bearer {TOKEN}"}

        health = client.get(f"{BASE}/healthz")
        check("healthz answers", health.status_code == 200 and health.json()["ok"] is True)

        unauth = client.get(f"{BASE}/v1/models")
        check("models rejects a missing token", unauth.status_code == 401, str(unauth.status_code))

        wrong = client.get(f"{BASE}/v1/models", headers={"Authorization": "Bearer nope"})
        check("models rejects a wrong token", wrong.status_code == 401, str(wrong.status_code))

        models = client.get(f"{BASE}/v1/models", headers=auth)
        ids = [m["id"] for m in models.json().get("data", [])] if models.status_code == 200 else []
        check("models lists the upstream model", "mock-model" in ids, str(models.status_code) + str(ids))

        # 1. server tool loop, non-streaming
        body = {"model": "mock-model", "stream": False, "messages": [{"role": "user", "content": "build a site"}]}
        resp = client.post(f"{BASE}/v1/chat/completions", headers=auth, json=body)
        payload = resp.json()
        content = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
        trace = payload.get("ak_agent", {}).get("tools", [])
        check("agent loop returns the final text", resp.status_code == 200 and content == "Built and published the site.", json.dumps(payload)[:300])
        check("agent loop ran both tools", [t["tool"] for t in trace] == ["write_file", "publish_site"] and all(t["ok"] for t in trace), json.dumps(trace))
        check("write_file landed on disk", (WORKDIR / "site" / "index.html").read_text().strip() == "<h1>Hello from the VPS</h1>")

        published = client.get(f"{BASE}/preview/demo/")
        check("published site is served", published.status_code == 200 and "Hello from the VPS" in published.text, str(published.status_code))
        check("preview registry was written", (WORKDIR / ".sites.json").is_file())

        # 2. streaming, server tool loop
        stream_body = {"model": "mock-model", "stream": True, "messages": [{"role": "user", "content": "build a site again"}]}
        with client.stream("POST", f"{BASE}/v1/chat/completions", headers=auth, json=stream_body) as streamed:
            raw = "".join(streamed.iter_text())
        text = "".join(
            json.loads(line[5:])["choices"][0]["delta"].get("content", "")
            for line in raw.splitlines()
            if line.startswith("data: ") and line[6:].strip() != "[DONE]"
        )
        check("streaming returns the final text", text == "Built and published the site.", raw[:200])
        check("streaming ends with [DONE]", raw.strip().endswith("data: [DONE]"))
        check("streaming carries tool notes as SSE comments", ": tool write_file site/index.html -> ok" in raw)

        # 3. client tools are passed straight through
        client_tools = [{"type": "function", "function": {"name": "create_pdf", "description": "x", "parameters": {"type": "object", "properties": {}}}}]
        passthrough = {
            "model": "mock-model",
            "stream": False,
            "tools": client_tools,
            "messages": [{"role": "user", "content": "make a pdf"}],
        }
        resp = client.post(f"{BASE}/v1/chat/completions", headers=auth, json=passthrough)
        payload = resp.json()
        calls = payload.get("choices", [{}])[0].get("message", {}).get("tool_calls") or []
        check("client tools are passed through untouched", resp.status_code == 200 and calls and calls[0]["function"]["name"] == "create_pdf", json.dumps(payload)[:300])
        check("pass-through adds no server trace", "ak_agent" not in payload)

        with client.stream("POST", f"{BASE}/v1/chat/completions", headers=auth, json={**passthrough, "stream": True}) as streamed:
            raw = "".join(streamed.iter_text())
        check("pass-through streams upstream chunks", "mock " in raw and raw.strip().endswith("data: [DONE]"), raw[:200])

        # 4. shell tool, and the path-escape guard
        shell_body = {"model": "mock-model", "stream": False, "messages": [{"role": "user", "content": "SHELL please"}]}
        resp = client.post(f"{BASE}/v1/chat/completions", headers=auth, json=shell_body)
        payload = resp.json()
        trace = payload.get("ak_agent", {}).get("tools", [])
        check("run_shell executed on the server", (WORKDIR / "note.txt").is_file() and "hello" in (WORKDIR / "note.txt").read_text())
        escaped = [t for t in trace if t["tool"] == "write_file"][0]
        check("path escape is refused", escaped["ok"] is False and not (WORKDIR.parent / "escape.txt").exists(), json.dumps(escaped))
        check("shell tool is reported in the trace", [t["tool"] for t in trace] == ["run_shell", "write_file"], json.dumps(trace))

        # 5. error shape the app expects
        bad_body = {"model": "mock-model", "messages": []}
        resp = client.post(f"{BASE}/v1/chat/completions", headers=auth, json=bad_body)
        check("bad request returns an OpenAI-style error", resp.status_code == 400 and "error" in resp.json(), resp.text[:200])

        home = client.get(f"{BASE}/")
        check("home page renders", home.status_code == 200 and "AK Agent Server" in home.text)

        client.close()
    finally:
        for proc in (server, upstream):
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("failed: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
