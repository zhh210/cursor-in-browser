import os
import json
import time
from typing import Optional
from urllib.parse import urlencode
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse, Response as RawResponse
import httpx

app = FastAPI()

COPILOT_URL = "https://api.githubcopilot.com"
COPILOT_HEADERS_BASE = {
    "Copilot-Integration-Id": "copilot-developer-cli",
    "Openai-Intent": "conversation-edits",
}

# Models that ONLY support /responses (not /chat/completions)
RESPONSES_ONLY_MODELS = {
    "gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex",
    "gpt-5.1-codex", "gpt-5.1-codex-mini", "gpt-5.1-codex-max",
}

# Claude models — these support /v1/messages natively on Copilot
CLAUDE_MODELS = {
    "claude-opus-4.6", "claude-sonnet-4.6", "claude-sonnet-4.5",
    "claude-sonnet-4", "claude-opus-4.5", "claude-haiku-4.5",
}

# Top-level params to strip for OpenAI format
UNSUPPORTED_PARAMS = {"thinking", "metadata", "system"}


def resolve_api_key(request: Request, data: Optional[dict] = None) -> str:
    """Resolve API key from body/header/query/env and strip body key if present."""
    body_key = None
    if isinstance(data, dict):
        body_key = data.pop("api_key", None)

    header_key = request.headers.get("x-api-key")
    auth_header = request.headers.get("authorization", "")
    bearer_key = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
    query_key = request.query_params.get("api_key")
    env_key = os.getenv("COPILOT_API_KEY")

    api_key = body_key or header_key or bearer_key or query_key or env_key
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing api_key")
    return api_key


def build_copilot_headers(request: Request, data: Optional[dict] = None) -> dict:
    """Build Copilot headers with a dynamically resolved bearer token."""
    api_key = resolve_api_key(request, data)
    return {
        **COPILOT_HEADERS_BASE,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def clean_request(data: dict) -> dict:
    """Strip thinking blocks and unsupported params before forwarding to OpenAI."""
    for param in UNSUPPORTED_PARAMS:
        data.pop(param, None)

    messages = data.get("messages", [])
    cleaned_messages = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            cleaned_content = []
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type", "")
                    if block_type in ("thinking", "redacted_thinking"):
                        continue
                cleaned_content.append(block)
            if not cleaned_content:
                cleaned_content = [{"type": "text", "text": "(thinking)"}]
            msg = {**msg, "content": cleaned_content}
        cleaned_messages.append(msg)

    data["messages"] = cleaned_messages
    return data


def clean_anthropic_request(data: dict) -> dict:
    """Strip thinking blocks from Anthropic /v1/messages request before forwarding."""
    messages = data.get("messages", [])
    cleaned_messages = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            cleaned_content = []
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type", "")
                    if btype in ("thinking", "redacted_thinking"):
                        continue
                cleaned_content.append(block)
            if not cleaned_content:
                cleaned_content = [{"type": "text", "text": "(thinking)"}]
            msg = {**msg, "content": cleaned_content}
        cleaned_messages.append(msg)
    data["messages"] = cleaned_messages

    return data


# ── Anthropic messages → OpenAI chat completions conversion ──


def anthropic_to_openai_request(data: dict) -> dict:
    """Convert Anthropic /v1/messages request to OpenAI /chat/completions request."""
    messages = []

    # Convert system to a system message
    system = data.get("system")
    if system:
        if isinstance(system, list):
            text = "\n".join(
                b.get("text", "") for b in system if b.get("type") == "text"
            )
        else:
            text = system
        if text:
            messages.append({"role": "system", "content": text})

    # Convert messages
    for msg in data.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content")

        # Filter out thinking blocks and flatten content
        if isinstance(content, list):
            cleaned = []
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type", "")
                    if btype in ("thinking", "redacted_thinking"):
                        continue
                    if btype == "text":
                        cleaned.append({"type": "text", "text": block.get("text", "")})
                    elif btype == "tool_use":
                        # Will handle tool calls separately
                        cleaned.append(block)
                    elif btype == "tool_result":
                        cleaned.append(block)
                    else:
                        cleaned.append(block)
                else:
                    cleaned.append(block)

            # Check if this is a tool-use assistant message
            tool_calls = [b for b in cleaned if isinstance(b, dict) and b.get("type") == "tool_use"]
            text_parts = [b for b in cleaned if isinstance(b, dict) and b.get("type") == "text"]

            if tool_calls and role == "assistant":
                oai_msg = {"role": "assistant", "content": None}
                if text_parts:
                    oai_msg["content"] = "\n".join(b.get("text", "") for b in text_parts)
                oai_msg["tool_calls"] = [
                    {
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": json.dumps(tc.get("input", {})),
                        },
                    }
                    for tc in tool_calls
                ]
                messages.append(oai_msg)
                continue

            # Check if this is a tool_result user message
            tool_results = [b for b in cleaned if isinstance(b, dict) and b.get("type") == "tool_result"]
            if tool_results:
                for tr in tool_results:
                    tr_content = tr.get("content", "")
                    if isinstance(tr_content, list):
                        tr_content = "\n".join(
                            b.get("text", "") for b in tr_content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tr.get("tool_use_id", ""),
                        "content": tr_content,
                    })
                continue

            # Regular content: flatten to text
            if cleaned:
                text = "\n".join(
                    b.get("text", "") if isinstance(b, dict) else str(b)
                    for b in cleaned
                )
                messages.append({"role": role, "content": text})
            else:
                messages.append({"role": role, "content": "(thinking)"})
        else:
            messages.append({"role": role, "content": content or ""})

    oai_data = {
        "model": data.get("model"),
        "messages": messages,
    }

    if data.get("stream"):
        oai_data["stream"] = True
    if data.get("max_tokens"):
        oai_data["max_tokens"] = data["max_tokens"]
    if data.get("temperature") is not None:
        oai_data["temperature"] = data["temperature"]
    if data.get("top_p") is not None:
        oai_data["top_p"] = data["top_p"]

    # Convert Anthropic tools to OpenAI format
    tools = data.get("tools")
    if tools:
        oai_tools = []
        for tool in tools:
            oai_tools.append({
                "type": "function",
                "function": {
                    "name": tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {}),
                },
            })
        oai_data["tools"] = oai_tools

    return oai_data


def openai_to_anthropic_response(oai: dict, model: str) -> dict:
    """Convert OpenAI chat completions response to Anthropic messages response."""
    choice = oai.get("choices", [{}])[0]
    message = choice.get("message", {})
    content_text = message.get("content", "") or ""
    stop_reason = "end_turn"

    finish = choice.get("finish_reason", "stop")
    if finish == "tool_calls":
        stop_reason = "tool_use"
    elif finish == "length":
        stop_reason = "max_tokens"

    content = []
    if content_text:
        content.append({"type": "text", "text": content_text})

    # Convert tool calls back to Anthropic format
    for tc in message.get("tool_calls", []):
        func = tc.get("function", {})
        try:
            args = json.loads(func.get("arguments", "{}"))
        except Exception:
            args = {}
        content.append({
            "type": "tool_use",
            "id": tc.get("id", ""),
            "name": func.get("name", ""),
            "input": args,
        })
        stop_reason = "tool_use"

    if not content:
        content.append({"type": "text", "text": ""})

    usage = oai.get("usage", {})
    return {
        "id": oai.get("id", "msg_proxy"),
        "type": "message",
        "role": "assistant",
        "content": content,
        "model": model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


def openai_stream_to_anthropic_stream(model: str):
    """Return a transformer that converts OpenAI SSE chunks to Anthropic SSE format."""

    async def transform(resp):
        # Send message_start
        msg_start = {
            "type": "message_start",
            "message": {
                "id": "msg_proxy",
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        }
        yield f"event: message_start\ndata: {json.dumps(msg_start)}\n\n"

        # Send content_block_start
        yield f"event: content_block_start\ndata: {json.dumps({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})}\n\n"

        input_tokens = 0
        output_tokens = 0

        async for chunk in resp.aiter_lines():
            line = chunk.strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                break
            try:
                oai_chunk = json.loads(data_str)
            except Exception:
                continue

            # Extract usage if present
            if "usage" in oai_chunk:
                input_tokens = oai_chunk["usage"].get("prompt_tokens", input_tokens)
                output_tokens = oai_chunk["usage"].get("completion_tokens", output_tokens)

            choices = oai_chunk.get("choices", [])
            if not choices:
                continue
            delta = choices[0].get("delta", {})
            text = delta.get("content")
            if text:
                event = {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                }
                yield f"event: content_block_delta\ndata: {json.dumps(event)}\n\n"

        # Send content_block_stop
        yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': 0})}\n\n"

        # Send message_delta
        msg_delta = {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        }
        yield f"event: message_delta\ndata: {json.dumps(msg_delta)}\n\n"

        # Send message_stop
        yield f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'})}\n\n"

    return transform


# ── Chat completions → Responses API conversion (for responses-only models) ──


def chat_to_responses(data: dict) -> dict:
    """Convert a chat completions request to a responses API request."""
    messages = data.get("messages", [])
    input_items = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, list):
            text_parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
                elif isinstance(block, str):
                    text_parts.append(block)
            content = "\n".join(text_parts)
        if role == "system":
            input_items.append({"role": "developer", "content": content})
        else:
            input_items.append({"role": role, "content": content})

    resp_data = {"model": data.get("model"), "input": input_items}
    if data.get("stream"):
        resp_data["stream"] = True
    if data.get("max_tokens"):
        resp_data["max_output_tokens"] = data["max_tokens"]
    if data.get("temperature") is not None:
        resp_data["temperature"] = data["temperature"]
    if data.get("top_p") is not None:
        resp_data["top_p"] = data["top_p"]
    return resp_data


def responses_to_chat(resp_data: dict) -> dict:
    """Convert a responses API response to a chat completions response."""
    text = ""
    for item in resp_data.get("output", []):
        if item.get("type") == "message":
            for block in item.get("content", []):
                if block.get("type") == "output_text":
                    text += block.get("text", "")

    usage = resp_data.get("usage", {})
    return {
        "id": resp_data.get("id", ""),
        "object": "chat.completion",
        "created": resp_data.get("created_at", 0),
        "model": resp_data.get("model", ""),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
    }


# ── Shared forwarding logic ──


async def forward_stream(method: str, url: str, headers: dict, body: bytes):
    """Forward a streaming request and return the raw httpx response + client."""
    client = httpx.AsyncClient(timeout=300)
    req = client.build_request(method=method, url=url, headers=headers, content=body)
    resp = await client.send(req, stream=True)
    return resp, client


async def forward_json(method: str, url: str, headers: dict, body: bytes):
    """Forward a non-streaming request and return (json, status_code)."""
    async with httpx.AsyncClient(timeout=300) as client:
        resp = await client.request(method=method, url=url, headers=headers, content=body)
        try:
            return resp.json(), resp.status_code
        except Exception:
            return None, resp.status_code


# ── Anthropic /v1/messages endpoint ──


@app.api_route("/v1/messages", methods=["POST"])
async def anthropic_messages(request: Request):
    body = await request.body()

    data = {}
    if body:
        try:
            data = json.loads(body)
        except Exception:
            pass

    headers = build_copilot_headers(request, data)

    # Forward beta headers from Claude Code
    for hdr in ["anthropic-beta", "anthropic-version"]:
        val = request.headers.get(hdr)
        if val:
            headers[hdr] = val

    # Forward query params (e.g. ?beta=true), but never forward api_key upstream.
    safe_query_params = [
        (k, v) for k, v in request.query_params.multi_items()
        if k.lower() != "api_key"
    ]
    query_string = urlencode(safe_query_params)
    qs_suffix = f"?{query_string}" if query_string else ""

    model = data.get("model", "")
    is_stream = data.get("stream", False)

    # Claude models: clean thinking blocks, then forward to Copilot's /v1/messages
    if model in CLAUDE_MODELS:
        data = clean_anthropic_request(data)
        body = json.dumps(data).encode()
        import sys
        #print(f"[DEBUG] /v1/messages{qs_suffix} for {model}, headers: {list(headers.keys())}", file=sys.stderr, flush=True)
        if is_stream:
            resp, client = await forward_stream("POST", f"{COPILOT_URL}/v1/messages{qs_suffix}", headers, body)

            async def passthrough():
                try:
                    async for chunk in resp.aiter_bytes():
                        yield chunk
                finally:
                    await resp.aclose()
                    await client.aclose()

            return StreamingResponse(
                passthrough(),
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "text/event-stream"),
            )
        else:
            result, status = await forward_json("POST", f"{COPILOT_URL}/v1/messages{qs_suffix}", headers, body)
            if result is not None:
                if status >= 400:
                    import sys
                    print(f"[DEBUG] Copilot error {status}: {json.dumps(result)[:1000]}", file=sys.stderr, flush=True)
                return JSONResponse(content=result, status_code=status)
            return RawResponse(content=b"", status_code=status)

    # Non-Claude models: convert Anthropic → OpenAI and forward
    oai_data = anthropic_to_openai_request(data)
    target_model = oai_data.get("model", "")

    # Responses-only models
    if target_model in RESPONSES_ONLY_MODELS:
        resp_data = chat_to_responses(clean_request(oai_data))
        resp_body = json.dumps(resp_data).encode()
        # Non-streaming only for responses API conversion
        result, status = await forward_json("POST", f"{COPILOT_URL}/responses", headers, resp_body)
        if result and status == 200:
            chat_result = responses_to_chat(result)
            return JSONResponse(
                content=openai_to_anthropic_response(chat_result, model),
                status_code=200,
            )
        return JSONResponse(content=result or {"error": "upstream error"}, status_code=status)

    # Regular OpenAI models (GPT-5.1, 5.2, Gemini, etc.)
    oai_body = json.dumps(oai_data).encode()

    if is_stream:
        resp, client = await forward_stream("POST", f"{COPILOT_URL}/chat/completions", headers, oai_body)
        transformer = openai_stream_to_anthropic_stream(model)

        async def stream_and_close():
            try:
                async for chunk in transformer(resp):
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            stream_and_close(),
            status_code=resp.status_code,
            media_type="text/event-stream",
        )
    else:
        result, status = await forward_json("POST", f"{COPILOT_URL}/chat/completions", headers, oai_body)
        if result and status == 200:
            return JSONResponse(
                content=openai_to_anthropic_response(result, model),
                status_code=200,
            )
        return JSONResponse(content=result or {"error": "upstream error"}, status_code=status)


# ── OpenAI /v1/* passthrough (for direct OpenAI-format clients) ──


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "DELETE"])
async def proxy(path: str, request: Request):
    body = await request.body()

    is_stream = False
    data = None
    if body:
        try:
            data = json.loads(body)
        except Exception:
            pass

    headers = build_copilot_headers(request, data)

    model = data.get("model", "") if data else ""

    # Chat completions for responses-only models: convert
    if path == "chat/completions" and model in RESPONSES_ONLY_MODELS and data:
        data = clean_request(data)
        resp_data = chat_to_responses(data)
        is_stream = resp_data.get("stream", False)
        resp_body = json.dumps(resp_data).encode()

        if is_stream:
            resp, client = await forward_stream(request.method, f"{COPILOT_URL}/responses", headers, resp_body)

            async def passthrough():
                try:
                    async for chunk in resp.aiter_bytes():
                        yield chunk
                finally:
                    await resp.aclose()
                    await client.aclose()

            return StreamingResponse(passthrough(), status_code=resp.status_code, media_type="text/event-stream")
        else:
            result, status = await forward_json(request.method, f"{COPILOT_URL}/responses", headers, resp_body)
            if result and status == 200:
                return JSONResponse(content=responses_to_chat(result), status_code=200)
            return JSONResponse(content=result or {"error": "upstream error"}, status_code=status)

    # Normal path: clean and forward
    if data:
        if path == "chat/completions":
            data = clean_request(data)
        is_stream = data.get("stream", False)
        body = json.dumps(data).encode()

    if is_stream:
        resp, client = await forward_stream(request.method, f"{COPILOT_URL}/{path}", headers, body)

        async def passthrough():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(passthrough(), status_code=resp.status_code, media_type="text/event-stream")
    else:
        result, status = await forward_json(request.method, f"{COPILOT_URL}/{path}", headers, body)
        if result is not None:
            return JSONResponse(content=result, status_code=status)
        return RawResponse(content=b"", status_code=status)
