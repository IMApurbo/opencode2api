#!/usr/bin/env python3
"""
Anthropic-compatible proxy for `opencode serve` (OpenCode 2.x, with 1.x fallback).

Starts `opencode serve` itself, fills in its password, and exposes:
    POST /v1/messages   Anthropic Messages API (JSON or SSE)
    GET  /v1/models     model list ("providerID/modelID")

No API key is needed by clients. Press Ctrl+N in this terminal to start a new
opencode session.

    pip install flask requests
    python opencode_anthropic_proxy.py

Environment (all optional):
    OPENCODE_BIN               path to the opencode binary (default: opencode)
    PROXY_PORT                 proxy port (default: 8080)
    PROXY_STATELESS=1          new opencode session per request (send full history)
"""
import atexit
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid

import flask.cli
import requests
from flask import Flask, Response, jsonify, request

OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "opencode")
OPENCODE_USER = os.environ.get("OPENCODE_SERVER_USERNAME", "opencode")
PORT = int(os.environ.get("PROXY_PORT", "8080"))
STATELESS = os.environ.get("PROXY_STATELESS") == "1"
REPLY_TIMEOUT = 600

STATE = {"url": "http://127.0.0.1:4096", "password": "", "v2": False,
         "session": None, "session_model": None, "tokens": (0, 0)}
LOCK = threading.Lock()
app = Flask(__name__)


# --------------------------------------------------------------- opencode ---

class OpencodeError(requests.RequestException):
    pass


def start_opencode(timeout=60):
    """Launch `opencode serve`; read its URL (and password, if printed) from stdout."""
    STATE["password"] = secrets.token_urlsafe(32)
    env = dict(os.environ, OPENCODE_SERVER_PASSWORD=STATE["password"])
    proc = subprocess.Popen([OPENCODE_BIN, "serve"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    atexit.register(lambda: proc.poll() is None and proc.terminate())
    ready, log = threading.Event(), []

    def reader():
        for line in proc.stdout:
            log.append(line.rstrip())
            if m := re.search(r"https?://[\w.\-]+:\d+", line):
                STATE["url"] = m.group(0)
                ready.set()
            if m := re.search(r"server password\s*:?\s*(\S+)", line, re.I):
                STATE["password"] = m.group(1)

    threading.Thread(target=reader, daemon=True).start()
    if not ready.wait(timeout):
        proc.terminate()
        sys.exit("opencode serve did not start:\n" + "\n".join(log))
    time.sleep(0.3)  # let a trailing password line be read
    try:
        STATE["v2"] = "version" in (oc("GET", "/api/info") or {})
    except requests.RequestException:
        STATE["v2"] = False


def oc(method, path, **kw):
    auth = (OPENCODE_USER, STATE["password"]) if STATE["password"] else None
    r = requests.request(method, STATE["url"] + path, auth=auth, timeout=REPLY_TIMEOUT, **kw)
    if r.status_code >= 400:
        raise OpencodeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:200]!r}")
    if not r.content:
        return None
    if "json" not in r.headers.get("content-type", "").lower():
        raise OpencodeError(f"{method} {path} returned non-JSON ({r.headers.get('content-type')})")
    return r.json()


def oc_first(method, paths, **kw):
    errs = []
    for path in paths:
        try:
            return oc(method, path, **kw)
        except requests.RequestException as e:
            errs.append(str(e))
    raise OpencodeError(" | ".join(errs))


def unwrap(x):
    return x.get("data", x) if isinstance(x, dict) else x


# ----------------------------------------------------------------- models ---

def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def list_models():
    """Sorted 'providerID/modelID' list."""
    ids = []
    if STATE["v2"]:
        for d in _walk(oc("GET", "/api/model")):
            prov = d.get("providerID")
            mid = d.get("modelID") or (d.get("id") if prov else None)
            if prov and isinstance(mid, str):
                ids.append(f"{prov}/{mid}")
    else:
        data = oc_first("GET", ["/config/providers", "/provider"])
        for p in data.get("providers") or data.get("all") or []:
            models = p.get("models", {})
            ids += [f"{p['id']}/{m}" for m in (models.keys() if isinstance(models, dict) else models)]
    return sorted(set(ids))


def parse_model(name):
    if name and "/" in name:
        provider, model = name.split("/", 1)
        return {"providerID": provider, "modelID": model}
    return None


# ----------------------------------------------------- Anthropic -> prompt ---

def blocks_to_text(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content:
        t = b.get("type")
        if t == "text":
            out.append(b["text"])
        elif t == "tool_use":
            out.append(f"[tool_use {b.get('name')}: {json.dumps(b.get('input'))}]")
        elif t == "tool_result":
            out.append(f"[tool_result: {blocks_to_text(b.get('content', ''))}]")
        elif t == "image":
            out.append("[image omitted]")
    return "\n".join(out)


def system_text(system):
    if not system:
        return None
    return system if isinstance(system, str) else blocks_to_text(system)


def history_prompt(messages):
    if len(messages) == 1 and messages[0]["role"] == "user":
        return blocks_to_text(messages[0]["content"])
    lines = [f"{'Human' if m['role'] == 'user' else 'Assistant'}: {blocks_to_text(m['content'])}"
             for m in messages]
    return "\n\n".join(lines + ["Assistant:"])


# --------------------------------------------------------------- sessions ---

def new_session():
    """Forget the current opencode session; the next request starts a fresh one."""
    STATE["session"] = None
    print("\n[new session] the next request starts a fresh conversation\n", flush=True)


def create_session(model):
    if STATE["v2"]:
        payload = {"model": {"id": model["modelID"], "providerID": model["providerID"]}} if model else {}
        return unwrap(oc("POST", "/api/session", json=payload))["id"]
    return oc("POST", "/session", json={"title": "anthropic-proxy"})["id"]


def delete_session(sid):
    try:
        oc("DELETE", f"/api/session/{sid}" if STATE["v2"] else f"/session/{sid}")
    except Exception:
        pass


def _role(m):
    return m.get("type") or m.get("role") or (m.get("info") or {}).get("role")


def _created(m):
    t = m.get("time")
    return t.get("created", 0) if isinstance(t, dict) else 0


def _texts(node, out):
    """Visible text from an assistant message (skips reasoning and tool blocks)."""
    if isinstance(node, dict):
        if node.get("type") in ("reasoning", "thinking", "tool", "tool_use", "tool_result"):
            return
        if isinstance(node.get("text"), str):
            out.append(node["text"])
        for k, v in node.items():
            if k != "text":
                _texts(v, out)
    elif isinstance(node, list):
        for v in node:
            _texts(v, out)


def ask_v2(sid, text):
    oc("POST", f"/api/session/{sid}/prompt", json={"prompt": {"text": text}, "text": text, "resume": True})
    deadline, reply, idle_polls = time.time() + REPLY_TIMEOUT, "", 0
    while time.time() < deadline:
        time.sleep(0.8)
        items = unwrap(oc_first("GET", [f"/api/session/{sid}/message", f"/api/session/{sid}/messages"]))
        items = sorted((x for x in (items if isinstance(items, list) else [items]) if isinstance(x, dict)),
                       key=_created)  # the API returns newest first
        last_user = max((i for i, x in enumerate(items) if _role(x) == "user"), default=-1)
        tail = items[last_user + 1:]
        parts = []
        for x in tail:
            if _role(x) in ("assistant", "agent"):
                _texts(x, parts)
        reply = "".join(parts).strip()
        if any(_role(x) == "idle" for x in tail):  # opencode marks the end of a turn
            idle_polls += 1
            if reply or idle_polls >= 3:
                break
    if not reply:
        raise OpencodeError(f"no assistant reply: {json.dumps(items)[:800]}")
    # token counts are cumulative per session -> report the difference
    usage = {"input_tokens": 0, "output_tokens": 0}
    try:
        tk = unwrap(oc("GET", f"/api/session/{sid}")).get("tokens") or {}
        total = (tk.get("input", 0), tk.get("output", 0))
        prev = STATE["tokens"] if not STATELESS else (0, 0)
        usage = {"input_tokens": max(total[0] - prev[0], 0), "output_tokens": max(total[1] - prev[1], 0)}
        STATE["tokens"] = total
    except Exception:
        pass
    return reply, usage


def ask_v1(sid, text, system, model):
    payload = {"parts": [{"type": "text", "text": text}]}
    if system:
        payload["system"] = system
    if model:
        payload["model"] = model
    res = oc("POST", f"/session/{sid}/message", json=payload)
    reply = "".join(p.get("text", "") for p in res.get("parts", []) if p.get("type") == "text")
    tk = (res.get("info") or {}).get("tokens") or {}
    return reply, {"input_tokens": tk.get("input", 0), "output_tokens": tk.get("output", 0)}


def run_opencode(body):
    model_name, system = body.get("model"), system_text(body.get("system"))
    model = parse_model(model_name)
    messages = body["messages"]
    with LOCK:
        fresh = STATELESS or STATE["session"] is None or STATE["session_model"] != model_name
        if fresh:
            STATE["session"], STATE["session_model"], STATE["tokens"] = create_session(model), model_name, (0, 0)
        sid = STATE["session"]
        try:
            if STATELESS:
                text = history_prompt(messages)           # full history, throwaway session
            else:
                text = blocks_to_text(messages[-1]["content"])  # session keeps the history
            if STATE["v2"]:
                if system and fresh:
                    text = f"{system}\n\n{text}"
                return ask_v2(sid, text)
            return ask_v1(sid, text, system, model)
        except Exception:
            STATE["session"] = None  # do not reuse a session that may be broken
            raise
        finally:
            if STATELESS:
                STATE["session"] = None
                delete_session(sid)


# ----------------------------------------------------------------- routes ---

def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def api_error(message, status=502):
    return jsonify({"type": "error", "error": {"type": "api_error", "message": message}}), status


@app.post("/v1/messages")
def messages():
    body = request.get_json(force=True, silent=True) or {}
    if not body.get("messages"):
        return api_error("messages is required", 400)
    model, msg_id = body.get("model", "opencode"), "msg_" + uuid.uuid4().hex[:24]
    try:
        text, usage = run_opencode(body)
    except Exception as e:
        return api_error(f"opencode error: {e}")

    if not body.get("stream"):
        return jsonify({"id": msg_id, "type": "message", "role": "assistant", "model": model,
                        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                        "stop_sequence": None, "usage": usage})

    def gen():  # the reply is already complete, so replay it as SSE events
        yield sse("message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0}}})
        yield sse("content_block_start", {"type": "content_block_start", "index": 0,
                                          "content_block": {"type": "text", "text": ""}})
        yield sse("ping", {"type": "ping"})
        for i in range(0, len(text), 200):
            yield sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                              "delta": {"type": "text_delta", "text": text[i:i + 200]}})
        yield sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield sse("message_delta", {"type": "message_delta",
                                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": usage["output_tokens"]}})
        yield sse("message_stop", {"type": "message_stop"})

    return Response(gen(), mimetype="text/event-stream")


@app.get("/v1/models")
def models_endpoint():
    try:
        ids = list_models()
    except Exception as e:
        return api_error(str(e))
    data = [{"type": "model", "id": i, "display_name": i, "created_at": "2024-01-01T00:00:00Z"} for i in ids]
    return jsonify({"data": data, "has_more": False,
                    "first_id": data[0]["id"] if data else None,
                    "last_id": data[-1]["id"] if data else None})


# -------------------------------------------------------------------- CLI ---

def listen_for_ctrl_n():
    """Ctrl+N in the terminal starts a new opencode session."""
    if STATELESS or not sys.stdin.isatty():
        return
    try:
        import termios
        import tty
    except ImportError:  # not a Unix terminal
        return
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    atexit.register(lambda: termios.tcsetattr(fd, termios.TCSADRAIN, old))
    tty.setcbreak(fd)  # keys arrive immediately; Ctrl+C still works

    def loop():
        while (ch := os.read(fd, 1)):
            if ch == b"\x0e":
                new_session()

    threading.Thread(target=loop, daemon=True).start()


def print_banner():
    base = f"http://127.0.0.1:{PORT}"
    print("\nModels (use as the `model` value):")
    ids = []
    for _ in range(6):  # 2.x loads its models lazily, so the first call can be empty
        try:
            ids = list_models()
        except requests.RequestException:
            ids = []
        if ids:
            break
        time.sleep(1.5)
    for i in ids or ["(none found - run `opencode auth login` to add a provider)"]:
        print(f"  - {i}")
    print(f"\nAnthropic-compatible proxy ready (no API key needed)\n"
          f"  Base URL : {base}\n  POST {base}/v1/messages\n  GET  {base}/v1/models")
    print("  Sessions : new session per request" if STATELESS
          else "  Sessions : one persistent session  (Ctrl+N = new session)")
    print()


if __name__ == "__main__":
    start_opencode()
    print_banner()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    flask.cli.show_server_banner = lambda *a, **k: None
    listen_for_ctrl_n()
    app.run(host="127.0.0.1", port=PORT, use_reloader=False)
