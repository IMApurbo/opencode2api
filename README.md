# opencode2api

Use [OpenCode](https://opencode.ai) through the **Anthropic Messages API**.

`opencode2api.py` starts `opencode serve` for you, fills in its password automatically, and exposes an Anthropic-compatible HTTP endpoint on your machine. Any tool or SDK that can talk to `api.anthropic.com` can point at it instead, and the requests are answered by the models you have configured in OpenCode (including its free models).

```
your app / Anthropic SDK  ──►  opencode2api (127.0.0.1:8080)  ──►  opencode serve (127.0.0.1:4096)
      POST /v1/messages              translates + adds auth             OpenCode 2.x API
```

## Features

- **Anthropic-format API:** `POST /v1/messages` (JSON and SSE streaming) and `GET /v1/models`.
- **No API key needed:** clients can send any placeholder key.
- **Zero manual auth:** the script launches `opencode serve`, captures or generates its password, and uses it on every request.
- **Model list at startup:** every available model is printed as `providerID/modelID`.
- **Persistent session:** one OpenCode session is reused across requests, so OpenCode keeps the conversation. Press **Ctrl+N** to start a new one.
- **Stateless mode:** optionally use a fresh session per request.
- **OpenCode 2.x** (`/api/*`) with a fallback for 1.x.

## Requirements

- Python 3.8+
- [OpenCode](https://opencode.ai) installed and on your `PATH` (`opencode --version`)
- At least one provider available in OpenCode (the free `opencode/*` models work out of the box; add others with `opencode auth login`)
- Linux or macOS terminal for the Ctrl+N shortcut (the proxy itself runs anywhere Python does)

## Install

```bash
git clone https://github.com/IMApurbo/opencode2api.git
cd opencode2api
pip install flask requests
```

## Usage

```bash
python opencode2api.py
```

You will see the model list followed by the endpoints:

```
Models (use as the `model` value):
  - anthropic/claude-sonnet-5-5
  - opencode/seaglass-alpha-free
  - ...

Anthropic-compatible proxy ready (no API key needed)
  Base URL : http://127.0.0.1:8080
  POST http://127.0.0.1:8080/v1/messages
  GET  http://127.0.0.1:8080/v1/models
  Sessions : one persistent session  (Ctrl+N = new session)
```

Press `Ctrl+C` to stop. The `opencode serve` process started by the script is shut down with it.

### curl

```bash
# list models
curl -s http://127.0.0.1:8080/v1/models | jq -r '.data[].id'

# chat
curl -s http://127.0.0.1:8080/v1/messages \
  -H "content-type: application/json" \
  -d '{
        "model": "opencode/seaglass-alpha-free",
        "max_tokens": 256,
        "messages": [{"role": "user", "content": "say hi"}]
      }'
```

### Python (Anthropic SDK)

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8080", api_key="anything")

msg = client.messages.create(
    model="opencode/seaglass-alpha-free",   # "providerID/modelID"
    max_tokens=1024,
    system="You are terse.",
    messages=[{"role": "user", "content": "Hello"}],
)
print(msg.content[0].text)
```

### Environment variables for other tools

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_API_KEY=anything
```

## Models

Use the `providerID/modelID` names printed at startup (or returned by `/v1/models`) as the `model` value, for example `anthropic/claude-sonnet-5-5` or `opencode/seaglass-alpha-free`. Models are whatever your OpenCode installation has available.

## Sessions

| Mode | Behaviour |
|------|-----------|
| **Persistent** (default) | One OpenCode session is kept. Only the **latest user message** is sent; OpenCode holds the earlier turns. Press **Ctrl+N** in the terminal to start a new session. Switching `model` also starts a new session. |
| **Stateless** (`PROXY_STATELESS=1`) | Every request gets a throwaway session built from the full message history, then deletes it. Ctrl+N is disabled. |

In persistent mode, unrelated clients share one conversation, and history your client resends after Ctrl+N is not replayed into the new session. Use stateless mode if you need strict per-request isolation.

## Configuration

All optional, set as environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `PROXY_PORT` | `8080` | Port the proxy listens on (bound to `127.0.0.1`) |
| `OPENCODE_BIN` | `opencode` | Path to the opencode binary |
| `OPENCODE_SERVER_USERNAME` | `opencode` | Basic-auth username for the opencode server |
| `PROXY_STATELESS` | unset | Set to `1` for a new session per request |

## Limitations

- **Text only.** Anthropic `tools` / tool use are not translated (OpenCode runs its own tools internally), and images are dropped.
- **Streaming is simulated.** OpenCode's reply is collected first and then sent as SSE events, so you will not see token-by-token output.
- **`max_tokens`, `temperature` and similar sampling options are ignored.**
- **Token usage** is taken from OpenCode's session totals and may be 0 if it does not report them.
- **Requests are handled one at a time** so they cannot interleave inside the shared session.
- Developed against OpenCode **2.4.2**. The 2.x API is a preview and may change; if a request fails, the error returned to the client includes OpenCode's response.
- The proxy listens on localhost only and does not authenticate clients. Do not expose it to a network.

## How it works

1. Starts `opencode serve` with a generated `OPENCODE_SERVER_PASSWORD` (or uses the one it prints).
2. Detects the API version via `/api/info`.
3. For each `/v1/messages` call: creates (or reuses) an OpenCode session, sends the prompt, polls the session messages until OpenCode marks the turn as idle, then returns the assistant text in Anthropic's response format.

## License

MIT License. Copyright (c) 2026 IMApurbo. See [LICENSE](LICENSE).
