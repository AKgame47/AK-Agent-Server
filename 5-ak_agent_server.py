#!/usr/bin/env python3
"""
AK Agent Server 1.0.0
=====================
An OpenAI-compatible endpoint that gives a chat app server-side hands.

Point any OpenAI-compatible client (including the AK Agent Android app) at
    http://<vps>:8080/v1
and use the token from /etc/ak-agent/agent.env as the API key.

Two modes, chosen per request:

  * The client sends its own "tools"  -> the server is a plain pass-through to
    the upstream model. The client keeps running its own tool loop, exactly as
    it does against OpenAI.
  * The client sends no "tools"       -> the server adds its own tool set
    (write_file, read_file, list_files, delete_file, create_zip, run_shell,
    publish_site), runs the tool loop itself, and answers with the final text.

The model (the brain) comes from any OpenAI-compatible provider. This server is
the hands: it writes files, runs commands and serves the result.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

VERSION = "1.0.0"
NOCACHE = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self) -> None:
        self.upstream_base = os.environ.get("AK_UPSTREAM_BASE_URL", "").strip().rstrip("/")
        self.upstream_key = os.environ.get("AK_UPSTREAM_API_KEY", "").strip()
        self.token = os.environ.get("AK_AGENT_TOKEN", "").strip()
        self.model = os.environ.get("AK_AGENT_MODEL", "").strip()
        self.workdir = Path(os.environ.get("AK_AGENT_WORKDIR", "/opt/ak-agent/workspace")).expanduser()
        self.host = os.environ.get("AK_AGENT_HOST", "127.0.0.1").strip()
        self.port = int(os.environ.get("AK_AGENT_PORT", "8080"))
        self.allow_shell = _env_bool("AK_AGENT_ALLOW_SHELL", True)
        self.shell_timeout = int(os.environ.get("AK_AGENT_SHELL_TIMEOUT", "120"))
        self.max_steps = int(os.environ.get("AK_AGENT_MAX_STEPS", "12"))
        self.public_url = os.environ.get("AK_AGENT_PUBLIC_URL", "").strip().rstrip("/")
        self.max_tool_output = int(os.environ.get("AK_AGENT_MAX_TOOL_OUTPUT", "8000"))
        self.upstream_timeout = float(os.environ.get("AK_AGENT_UPSTREAM_TIMEOUT", "300"))

    def problems(self) -> List[str]:
        out: List[str] = []
        if not self.token:
            out.append("AK_AGENT_TOKEN is not set: refusing to run an open proxy. Generate one with: python3 -c \"import secrets;print(secrets.token_hex(24))\"")
        elif len(self.token) < 16:
            out.append("AK_AGENT_TOKEN is shorter than 16 characters: use a long random token")
        if not self.upstream_base:
            out.append("AK_UPSTREAM_BASE_URL is not set: it is the model provider base URL, e.g. https://api.openai.com/v1")
        elif not self.upstream_base.startswith(("http://", "https://")):
            out.append("AK_UPSTREAM_BASE_URL must start with http:// or https://")
        if self.max_steps < 1:
            out.append("AK_AGENT_MAX_STEPS must be at least 1")
        return out


CFG = Config()


# --------------------------------------------------------------------------- #
# Workspace and tools
# --------------------------------------------------------------------------- #

class ToolError(Exception):
    pass


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"


class Workspace:
    """Every tool path is relative to the workspace root and cannot escape it."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.sites_file = self.root / ".sites.json"

    def resolve(self, rel: str, must_exist: bool = False) -> Path:
        raw = (rel or "").strip()
        if raw in ("", ".", "/"):
            return self.root
        if raw.startswith("/"):
            raw = raw.lstrip("/")
        candidate = (self.root / raw).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolError(f"path escapes the workspace: {rel}")
        if must_exist and not candidate.exists():
            raise ToolError(f"no such file or directory: {rel}")
        return candidate

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root)) or "."
        except ValueError:
            return str(path)

    # ---- site registry ---------------------------------------------------
    def load_sites(self) -> Dict[str, str]:
        try:
            return json.loads(self.sites_file.read_text("utf-8"))
        except Exception:
            return {}

    def save_sites(self, sites: Dict[str, str]) -> None:
        self.sites_file.write_text(json.dumps(sites, indent=2, sort_keys=True), "utf-8")

    def publish(self, directory: str, name: str = "") -> Tuple[str, str]:
        target = self.resolve(directory, must_exist=True)
        if not target.is_dir():
            raise ToolError(f"not a directory: {directory}")
        slug_source = (name or target.name or "site").strip().lower()
        slug = re.sub(r"[^a-z0-9._-]+", "-", slug_source).strip("-._") or "site"
        sites = self.load_sites()
        if slug in sites and self.resolve(sites[slug]).resolve() != target:
            slug = f"{slug}-{secrets.token_hex(2)}"
        sites[slug] = self.rel(target)
        self.save_sites(sites)
        return slug, self.rel(target)


SERVER_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a text file in the server workspace. Use it for every file of a website or app: index.html, style.css, app.js, package.json and so on. Parent folders are created automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to the workspace, e.g. site/index.html"},
                    "content": {"type": "string", "description": "Full file content"},
                    "append": {"type": "boolean", "description": "Append instead of overwriting (default false)"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file from the server workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "File path relative to the workspace"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and folders in the workspace, recursively, up to a depth.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Folder relative to the workspace, default the workspace root"},
                    "depth": {"type": "integer", "description": "How many levels to list (default 2)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete a file or an empty folder in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path relative to the workspace"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_zip",
            "description": "Zip files or folders from the workspace into one .zip file, ready to download or share.",
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "items": {"type": "string"}, "description": "Files or folders to include"},
                    "output": {"type": "string", "description": "Path of the zip to create, e.g. build/site.zip"},
                },
                "required": ["paths", "output"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a shell command on the server, inside the workspace folder. Use it to install packages, scaffold projects, build, or run tests. Returns exit code, stdout and stderr.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command line to run"},
                    "timeout_s": {"type": "integer", "description": "Seconds before the command is killed (default 120, max 600)"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "publish_site",
            "description": "Serve a folder from the workspace as a live website over HTTP and return its public URL. The folder needs an index.html to open as a page.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Folder to serve, e.g. site"},
                    "name": {"type": "string", "description": "Short URL name for the site, e.g. portfolio"},
                },
                "required": ["directory"],
            },
        },
    },
]


class ToolRunner:
    def __init__(self, ws: Workspace, public_base: str) -> None:
        self.ws = ws
        self.public_base = public_base.rstrip("/")

    def run(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"unknown tool: {name}"}
        try:
            return handler(args)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - surfaced to the model
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ---- individual tools ------------------------------------------------
    def _tool_write_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        path = self.ws.resolve(str(args.get("path", "")))
        content = args.get("content")
        if content is None:
            raise ToolError("content is required")
        if not isinstance(content, str):
            content = json.dumps(content, indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if args.get("append") else "w"
        with open(path, mode, encoding="utf-8") as fh:
            fh.write(content)
        return {"ok": True, "path": self.ws.rel(path), "bytes": len(content.encode("utf-8"))}

    def _tool_read_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        path = self.ws.resolve(str(args.get("path", "")), must_exist=True)
        if not path.is_file():
            raise ToolError(f"not a file: {args.get('path')}")
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            return {"ok": True, "path": self.ws.rel(path), "binary": True, "bytes": len(data)}
        text = data.decode("utf-8", "replace")
        return {"ok": True, "path": self.ws.rel(path), "content": _truncate(text, CFG.max_tool_output)}

    def _tool_list_files(self, args: Dict[str, Any]) -> Dict[str, Any]:
        root = self.ws.resolve(str(args.get("path", "")))
        depth = max(0, min(int(args.get("depth", 2) or 2), 6))
        if not root.is_dir():
            raise ToolError(f"not a directory: {args.get('path')}")
        lines: List[str] = []
        base_depth = len(root.parts)
        for item in sorted(root.rglob("*")):
            if ".sites.json" in item.name:
                continue
            if len(item.parts) - base_depth > depth:
                continue
            suffix = "/" if item.is_dir() else f"  ({item.stat().st_size} B)"
            lines.append(f"{self.ws.rel(item)}{suffix}")
            if len(lines) >= 400:
                lines.append("... [more files not listed]")
                break
        return {"ok": True, "path": self.ws.rel(root), "entries": lines}

    def _tool_delete_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        path = self.ws.resolve(str(args.get("path", "")), must_exist=True)
        if path == self.ws.root:
            raise ToolError("refusing to delete the workspace root")
        if path.is_dir():
            if any(path.iterdir()):
                raise ToolError("folder is not empty; delete the files inside it first")
            path.rmdir()
        else:
            path.unlink()
        return {"ok": True, "deleted": self.ws.rel(path)}

    def _tool_create_zip(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_paths = args.get("paths") or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        if not raw_paths:
            raise ToolError("paths is required")
        output = self.ws.resolve(str(args.get("output", "archive.zip")))
        output.parent.mkdir(parents=True, exist_ok=True)
        added = 0
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
            for entry in raw_paths:
                target = self.ws.resolve(str(entry), must_exist=True)
                if target.is_dir():
                    for item in sorted(target.rglob("*")):
                        if item.is_file():
                            zf.write(item, item.relative_to(self.ws.root))
                            added += 1
                else:
                    zf.write(target, target.relative_to(self.ws.root))
                    added += 1
        return {"ok": True, "path": self.ws.rel(output), "files": added, "bytes": output.stat().st_size}

    def _tool_run_shell(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not CFG.allow_shell:
            raise ToolError("shell is disabled on this server (AK_AGENT_ALLOW_SHELL=false)")
        command = str(args.get("command", "")).strip()
        if not command:
            raise ToolError("command is required")
        timeout = int(args.get("timeout_s") or CFG.shell_timeout)
        timeout = max(1, min(timeout, 600))
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(self.ws.root),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"command timed out after {timeout}s: {command}")
        out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": _truncate(out.strip(), CFG.max_tool_output),
        }

    def _tool_publish_site(self, args: Dict[str, Any]) -> Dict[str, Any]:
        slug, rel_dir = self.ws.publish(str(args.get("directory", ".")), str(args.get("name", "")))
        index = self.ws.resolve(rel_dir) / "index.html"
        return {
            "ok": True,
            "url": f"{self.public_base}/preview/{slug}/",
            "serving": rel_dir,
            "has_index_html": index.is_file(),
        }


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

app = FastAPI(title="AK Agent Server", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(HTTPException)
async def _http_error(_request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": str(exc.detail), "type": "invalid_request_error", "code": exc.status_code}},
        status_code=exc.status_code,
        headers=exc.headers,
    )


def _bearer(authorization: Optional[str], x_api_key: Optional[str]) -> str:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif authorization:
        token = authorization.strip()
    if not token and x_api_key:
        token = x_api_key.strip()
    return token


async def require_auth(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    token = _bearer(authorization, x_api_key)
    if not token or not hmac.compare_digest(token, CFG.token):
        raise HTTPException(401, "invalid or missing token: send it as 'Authorization: Bearer <token>'", headers={"WWW-Authenticate": "Bearer"})


def _public_base(request: Request) -> str:
    if CFG.public_url:
        return CFG.public_url
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or f"{CFG.host}:{CFG.port}"
    return f"{proto}://{host}"


def _workspace() -> Workspace:
    return Workspace(CFG.workdir)


def _upstream_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if CFG.upstream_key:
        headers["Authorization"] = f"Bearer {CFG.upstream_key}"
    return headers


def _endpoint(base: str, path: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/chat/completions") and path == "/chat/completions":
        return base
    return base + path


class UpstreamError(Exception):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(CFG.upstream_timeout, connect=20.0))


async def upstream_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    url = _endpoint(CFG.upstream_base, "/chat/completions")
    async with _http_client() as client:
        try:
            resp = await client.post(url, headers=_upstream_headers(), json=payload)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"cannot reach the model provider at {url}: {exc}") from exc
    if resp.status_code >= 400:
        raise UpstreamError(_upstream_message(resp), status=resp.status_code)
    try:
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError(f"model provider returned non-JSON: {resp.text[:300]}") from exc


def _upstream_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return f"model provider error {resp.status_code}: {err['message']}"
        if isinstance(err, str):
            return f"model provider error {resp.status_code}: {err}"
    except Exception:  # noqa: BLE001
        pass
    return f"model provider error {resp.status_code}: {resp.text[:300]}"


async def upstream_stream(payload: Dict[str, Any]) -> AsyncIterator[bytes]:
    url = _endpoint(CFG.upstream_base, "/chat/completions")
    async with _http_client() as client:
        try:
            async with client.stream("POST", url, headers=_upstream_headers(), json=payload) as resp:
                if resp.status_code >= 400:
                    raw = await resp.aread()
                    try:
                        message = _upstream_message(httpx.Response(resp.status_code, content=raw))
                    except Exception:  # noqa: BLE001
                        message = f"model provider error {resp.status_code}"
                    yield f"data: {json.dumps({'error': {'message': message}})}\n\n".encode()
                    yield b"data: [DONE]\n\n"
                    return
                async for chunk in resp.aiter_bytes():
                    yield chunk
        except httpx.HTTPError as exc:
            yield f"data: {json.dumps({'error': {'message': f'cannot reach the model provider: {exc}'}})}\n\n".encode()
            yield b"data: [DONE]\n\n"


# ---- the agent loop ------------------------------------------------------- #

def _summarise_args(name: str, args: Dict[str, Any]) -> str:
    if name == "write_file":
        return str(args.get("path", ""))
    if name == "run_shell":
        return str(args.get("command", ""))[:160]
    if name == "publish_site":
        return str(args.get("directory", ""))
    if name == "create_zip":
        return str(args.get("output", ""))
    return str(args.get("path", ""))[:160]


async def run_agent(payload: Dict[str, Any], public_base: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Run the model + server-tool loop and return the final text plus a trace."""
    messages: List[Dict[str, Any]] = list(payload.get("messages") or [])
    runner = ToolRunner(_workspace(), public_base)
    trace: List[Dict[str, Any]] = []

    passthrough = {k: v for k, v in payload.items() if k not in ("messages", "stream", "tools", "tool_choice", "stream_options")}

    last_text = ""
    for _step in range(CFG.max_steps):
        body = dict(passthrough)
        body["messages"] = messages
        body["tools"] = SERVER_TOOLS
        body["tool_choice"] = "auto"
        body["stream"] = False
        data = await upstream_json(body)
        choices = data.get("choices") or []
        if not choices:
            raise UpstreamError("model provider returned no choices")
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):  # some providers return content parts
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        if content:
            last_text = content
        calls = message.get("tool_calls") or []
        if not calls:
            return last_text, trace

        messages.append({"role": "assistant", "content": content, "tool_calls": calls})
        for call in calls:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:  # noqa: BLE001
                args = {}
                result = {"ok": False, "error": f"arguments were not valid JSON: {raw_args[:200]}"}
            else:
                result = await asyncio.to_thread(runner.run, name, args)
            trace.append(
                {
                    "tool": name,
                    "target": _summarise_args(name, args),
                    "ok": bool(result.get("ok")),
                    "error": result.get("error"),
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": (call or {}).get("id") or f"call_{len(trace)}",
                    "name": name,
                    "content": _truncate(json.dumps(result, ensure_ascii=False), CFG.max_tool_output),
                }
            )

    note = (
        f"\n\n[stopped after {CFG.max_steps} tool steps. Ask again to continue, "
        f"or raise AK_AGENT_MAX_STEPS on the server.]"
    )
    return (last_text or "I stopped before finishing.") + note, trace


def _completion_object(content: str, model: str, trace: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "id": f"chatcmpl-{secrets.token_hex(12)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "ak_agent": {"version": VERSION, "tools": trace},
    }


def _sse(obj: Dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


async def synth_stream(content: str, model: str, trace: List[Dict[str, Any]]) -> AsyncIterator[bytes]:
    chunk_id = f"chatcmpl-{secrets.token_hex(12)}"
    created = int(time.time())

    def frame(delta: Dict[str, Any], finish: Optional[str] = None) -> bytes:
        return _sse(
            {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    for item in trace:
        status = "ok" if item["ok"] else "failed"
        yield f": tool {item['tool']} {item['target']} -> {status}\n\n".encode("utf-8")
    yield frame({"role": "assistant", "content": ""})
    step = 24
    for i in range(0, len(content), step):
        yield frame({"content": content[i : i + step]})
        await asyncio.sleep(0)
    yield frame({}, finish="stop")
    yield b"data: [DONE]\n\n"


# ---- routes --------------------------------------------------------------- #

@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "ak-agent-server",
        "version": VERSION,
        "shell": CFG.allow_shell,
        "model": CFG.model or None,
        "upstream": CFG.upstream_base or None,
    }


@app.get("/v1/models")
async def list_models(_auth: None = Depends(require_auth)) -> JSONResponse:
    items: List[Dict[str, Any]] = []
    if CFG.upstream_base:
        try:
            async with _http_client() as client:
                resp = await client.get(_endpoint(CFG.upstream_base, "/models"), headers=_upstream_headers())
            if resp.status_code < 400:
                for entry in (resp.json().get("data") or []):
                    model_id = entry.get("id") if isinstance(entry, dict) else None
                    if model_id:
                        items.append({"id": model_id, "object": "model", "owned_by": entry.get("owned_by", "upstream")})
        except Exception:  # noqa: BLE001 - fall back to the configured model
            pass
    if CFG.model and all(item["id"] != CFG.model for item in items):
        items.insert(0, {"id": CFG.model, "object": "model", "owned_by": "ak-agent"})
    if not items:
        return JSONResponse(
            {"error": {"message": "the model provider returned no models; set AK_AGENT_MODEL on the server", "type": "upstream_error"}},
            status_code=502,
        )
    return JSONResponse({"object": "list", "data": items})


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, _auth: None = Depends(require_auth)):
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "body must be JSON")
    if not isinstance(payload, dict) or not payload.get("messages"):
        raise HTTPException(400, "messages is required")
    if not isinstance(payload["messages"], list):
        raise HTTPException(400, "messages must be a list")

    model = str(payload.get("model") or CFG.model or "").strip()
    if not model:
        raise HTTPException(400, "model is required (set AK_AGENT_MODEL on the server, or pick a model in the app)")
    payload["model"] = model
    wants_stream = bool(payload.get("stream"))
    client_tools = payload.get("tools") or []

    if client_tools:
        # The client runs its own tools: stay out of the way and pass through.
        if wants_stream:
            return StreamingResponse(upstream_stream(payload), media_type="text/event-stream", headers=NOCACHE)
        try:
            return JSONResponse(await upstream_json(payload))
        except UpstreamError as exc:
            return JSONResponse({"error": {"message": exc.message, "type": "upstream_error"}}, status_code=exc.status)

    try:
        content, trace = await run_agent(payload, _public_base(request))
    except UpstreamError as exc:
        return JSONResponse({"error": {"message": exc.message, "type": "upstream_error"}}, status_code=exc.status)

    if wants_stream:
        return StreamingResponse(synth_stream(content, model, trace), media_type="text/event-stream", headers=NOCACHE)
    return JSONResponse(_completion_object(content, model, trace))


@app.get("/preview/{slug}/{path:path}")
async def preview(slug: str, path: str = "") -> Response:
    ws = _workspace()
    sites = ws.load_sites()
    rel_dir = sites.get(slug)
    if not rel_dir:
        raise HTTPException(404, "no site published under that name")
    base = ws.resolve(rel_dir)
    if not base.is_dir():
        raise HTTPException(404, "the site folder is gone")
    target = ws.resolve(f"{rel_dir}/{path}") if path else base
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        if not path and (base / "index.html").is_file():
            target = base / "index.html"
        else:
            raise HTTPException(404, f"not found: {path}")
    media, _enc = mimetypes.guess_type(target.name)
    data = target.read_bytes()
    return Response(content=data, media_type=media or "application/octet-stream", headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(HOME_PAGE)


HOME_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AK Agent Server</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; font: 16px/1.5 system-ui, sans-serif; background: #0e1116; color: #e6edf3; }
  header { padding: 14px 16px; border-bottom: 1px solid #222a35; display: flex; gap: 10px; align-items: baseline; }
  header h1 { font-size: 17px; margin: 0; }
  header span { color: #8b949e; font-size: 12px; }
  main { padding: 16px; max-width: 780px; margin: 0 auto; }
  label { display: block; font-size: 13px; color: #8b949e; margin: 12px 0 4px; }
  input, textarea, button { width: 100%; box-sizing: border-box; font: inherit; border-radius: 8px; }
  input, textarea { background: #161b22; border: 1px solid #30363d; color: #e6edf3; padding: 10px; }
  textarea { min-height: 96px; resize: vertical; }
  button { margin-top: 12px; padding: 12px; background: #2f81f7; border: 0; color: #fff; font-weight: 600; }
  button:disabled { background: #21262d; color: #8b949e; }
  #out { white-space: pre-wrap; background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 12px; margin-top: 14px; min-height: 60px; }
  #tools { font: 12px/1.5 ui-monospace, monospace; color: #8b949e; margin-top: 8px; white-space: pre-wrap; }
  .row { display: flex; gap: 10px; }
  .row > div { flex: 1; }
</style>
</head>
<body>
<header><h1>AK Agent Server</h1><span>chat + server tools</span></header>
<main>
  <div class="row">
    <div><label for="token">Token</label><input id="token" type="password" placeholder="paste your AK_AGENT_TOKEN"></div>
    <div><label for="model">Model</label><input id="model" placeholder="gpt-4o-mini"></div>
  </div>
  <label for="msg">Message</label>
  <textarea id="msg" placeholder="Build me a one page website about my channel and publish it."></textarea>
  <button id="send">Send</button>
  <div id="out">Ready.</div>
  <div id="tools"></div>
</main>
<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  $("token").value = localStorage.getItem("ak_token") || "";
  $("model").value = localStorage.getItem("ak_model") || "";
  function save() {
    localStorage.setItem("ak_token", $("token").value.trim());
    localStorage.setItem("ak_model", $("model").value.trim());
  }
  $("send").onclick = function () {
    var token = $("token").value.trim();
    var model = $("model").value.trim();
    var text = $("msg").value.trim();
    if (!token) { $("out").textContent = "Paste the token first."; return; }
    if (!text) { $("out").textContent = "Type a message first."; return; }
    save();
    $("send").disabled = true;
    $("out").textContent = "Working...";
    $("tools").textContent = "";
    fetch("/v1/chat/completions", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + token },
      body: JSON.stringify({ model: model, stream: false, messages: [{ role: "user", content: text }] })
    }).then(function (r) {
      return r.json().then(function (body) { return { ok: r.ok, body: body }; });
    }).then(function (res) {
      if (!res.ok) {
        $("out").textContent = (res.body && res.body.error && res.body.error.message) || "Request failed.";
      } else {
        var choice = res.body.choices && res.body.choices[0];
        $("out").textContent = (choice && choice.message && choice.message.content) || "(empty reply)";
        var trace = (res.body.ak_agent && res.body.ak_agent.tools) || [];
        $("tools").textContent = trace.map(function (t) {
          return (t.ok ? "ok  " : "err ") + t.tool + "  " + t.target + (t.error ? "  (" + t.error + ")" : "");
        }).join("\\n");
      }
    }).catch(function (err) {
      $("out").textContent = "Network error: " + err;
    }).then(function () {
      $("send").disabled = false;
    });
  };
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #

def main(argv: Optional[List[str]] = None) -> int:
    import uvicorn

    problems = CFG.problems()
    if problems:
        print("AK Agent Server cannot start:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print("\nConfig lives in /etc/ak-agent/agent.env when installed with install.sh.", file=sys.stderr)
        return 2

    CFG.workdir.expanduser().resolve().mkdir(parents=True, exist_ok=True)
    print(f"AK Agent Server {VERSION}")
    if CFG.host not in ("127.0.0.1", "localhost", "::1"):
        print("")
        print(f"  WARNING: listening on {CFG.host}, so anything that can reach this")
        print("  port can try to use the token. Put HTTPS in front (README, step 2)")
        print("  and keep the token secret.")
        print("")
    print(f"  listening on  http://{CFG.host}:{CFG.port}")
    print(f"  model        {CFG.model or '(client picks)'} via {CFG.upstream_base}")
    print(f"  workspace    {CFG.workdir}")
    print(f"  shell tools  {'on' if CFG.allow_shell else 'off'}")
    print(f"  token        {'set' if CFG.token else 'MISSING'}")
    uvicorn.run(app, host=CFG.host, port=CFG.port, log_level=os.environ.get("AK_AGENT_LOG_LEVEL", "info"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
