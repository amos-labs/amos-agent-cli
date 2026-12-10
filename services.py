"""Network clients for model inference and external context."""
import itertools
import json
import os
from pathlib import Path
import random
import re
import sys
import subprocess
from time import sleep
import urllib.error
import urllib.parse
import urllib.request

LIMIT = 4 * 1024 * 1024
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
ANTHROPIC_VERSION = "2023-06-01"


EFFORT_LEVELS = ("off", "low", "medium", "high")


def thinking_settings(profile, model):
    if profile.get("local_thinking"):
        return profile
    return next((choice for choice in profile.get("models", [])
                 if choice["id"] == model and choice.get("supports_thinking_toggle")), {})


def thinking_profile(profile, model, effort):
    settings = thinking_settings(profile, model)
    if not settings:
        return profile
    effort = effort or settings.get("default_effort", "medium")
    options = dict(profile.get("options", {}))
    options["chat_template_kwargs"] = {**options.get("chat_template_kwargs", {}), "enable_thinking": effort != "off"}
    if native := settings.get("native_reasoning_efforts"):
        if effort == "off":
            options.pop("reasoning_effort", None)
            options["chat_template_kwargs"].pop("reasoning_effort", None)
        else:
            options["reasoning_effort"] = native[effort]
            options["chat_template_kwargs"]["reasoning_effort"] = native[effort]
    elif budgets := settings.get("thinking_budgets"):
        budget = 0 if effort == "off" else budgets[effort]
        options["reasoning_budget_tokens"] = budget
        options["max_tokens"] = options.get("max_tokens", 4096) + budget
    configured = {**profile, "options": options}
    if "history_chars" in settings:
        configured["history_chars"] = settings["history_chars"]
    if effort != "off" and settings.get("thinking_timeout_seconds"):
        configured.setdefault("timeout_seconds", settings["thinking_timeout_seconds"])
    return configured


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HTTPStatusError(ValueError):
    def __init__(self, host, status, *, retry_after=None, reason=""):
        super().__init__(f"{host} returned HTTP {status}" + (f" ({reason})" if reason else ""))
        self.reason = reason
        self.host = host
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self):
        return self.status in RETRYABLE_STATUSES


def provider_error_reason(body):
    """Extract diagnostic categories without logging provider echoes of user input."""
    try:
        error = json.loads(body)["error"]
    except (ValueError, KeyError, TypeError, UnicodeError):
        return ""
    if not isinstance(error, dict):
        return ""
    message = str(error.get("message", "")).lower()
    if error.get("code") in ("spend_cap_exceeded", "spending_limit_exceeded") or any(
        word in message for word in ("spend cap", "spending cap", "spending limit", "spend limit")
    ):
        return "spend cap"
    if error.get("type") == "exceed_context_size_error" or (
        "context" in message and any(word in message for word in ("exceed", "too long", "too large", "context length limit"))
    ):
        return "context length exceeded"
    if any(word in message for word in ("overloaded", "high demand", "capacity")):
        return "provider capacity"
    for field in ("status", "code", "type"):
        value = error.get(field)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z_]{2,64}", value):
            return value
    return ""


def _parse_retry_after(headers):
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
        return value if value >= 0 else None
    except ValueError:
        return None


def _retry_delay(attempt, retry_after=None, *, backoff_base=0.5, max_backoff=8.0):
    if retry_after is not None:
        return min(max(retry_after, 0.0), max_backoff)
    base = min(backoff_base * (2 ** attempt), max_backoff)
    return base * (0.75 + 0.5 * random.random())


def request(url, payload=None, headers=None, *, events=None, timeout=90, method=None,
            retries=0, backoff_base=0.5, max_backoff=8.0, retry_timeouts=False, defer_http_timeouts=False,
            on_http_retry=None):
    endpoint = urllib.parse.urlsplit(url)
    if endpoint.username or endpoint.password or (
        endpoint.scheme != "https" and
        not (endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1", "localhost"})
    ):
        raise ValueError("Use HTTPS or a loopback HTTP endpoint.")
    headers = dict(headers or {})
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode() if payload is not None else None
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
    opener = urllib.request.build_opener(NoRedirect())
    attempts = max(int(retries or 0), 0) + 1
    for attempt in range(attempts):
        emitted_events = False

        def tracked_events(item):
            nonlocal emitted_events
            emitted_events = True
            events(item)

        try:
            with opener.open(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=timeout) as response:
                if response.status == 202:
                    return None, response.headers
                if response.headers.get_content_type() == "text/event-stream":
                    if events is not None:
                        total = 0
                        while line := response.readline(LIMIT + 1):
                            total += len(line)
                            if total > LIMIT:
                                raise ValueError("Model stream exceeded the response limit.")
                            if line.startswith(b"data:"):
                                data = line[5:].strip()
                                if data == b"[DONE]":
                                    break
                                if data:
                                    tracked_events(json.loads(data))
                        return None, response.headers
                    while line := response.readline(LIMIT + 1):
                        if len(line) > LIMIT:
                            raise ValueError("Oversize MCP event.")
                        if line.startswith(b"data:"):
                            event = json.loads(line[5:])
                            if payload and event.get("id") == payload.get("id") and "id" in event:
                                return event, response.headers
                    raise ValueError("MCP stream ended before the response arrived.")
                data = response.read(LIMIT + 1)
                if len(data) > LIMIT:
                    raise ValueError("Service returned an oversize response.")
                return json.loads(data) if data else None, response.headers
        except urllib.error.HTTPError as error:
            retry_after = _parse_retry_after(getattr(error, "headers", None))
            try:
                reason = provider_error_reason(error.read(8192))
            except OSError:
                reason = ""
            finally:
                error.close()
            exc = HTTPStatusError(endpoint.hostname, error.code, retry_after=retry_after, reason=reason)
            if defer_http_timeouts and exc.status in {408, 504}:
                raise exc from None
            if (attempt + 1 < attempts and exc.retryable and reason != "spend cap" and not emitted_events
                    and (retry_after is None or retry_after <= max_backoff)):
                delay = _retry_delay(attempt, retry_after, backoff_base=backoff_base, max_backoff=max_backoff)
                if on_http_retry:
                    on_http_retry(exc, attempt + 1, attempts - 1, delay)
                sleep(delay)
                continue
            raise exc from None
        except (TimeoutError, ConnectionResetError, urllib.error.URLError) as error:
            is_timeout = isinstance(error, TimeoutError) or (
                isinstance(error, urllib.error.URLError) and isinstance(error.reason, TimeoutError)
            )
            if is_timeout and not retry_timeouts:
                raise
            if attempt + 1 < attempts and not emitted_events:
                sleep(_retry_delay(attempt, backoff_base=backoff_base, max_backoff=max_backoff))
                continue
            if isinstance(error, ConnectionResetError) and not emitted_events:
                raise urllib.error.URLError(error) from error
            raise


def access_token(env):
    token = os.environ.get(env, "").strip()
    if not token and sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
        from keyring.errors import KeyringError
        try:
            token = Keyring().get_password("coding-harness", env) or ""
        except KeyringError as exc:
            raise ValueError("Could not read the macOS login keychain. Unlock it or set " + env) from exc
        if not token and env == "AMOS_LOCAL_AI_API_KEY":
            saved = Path.home() / ".config/amos-local-ai/api-key"
            if saved.is_file():
                token = saved.read_text(encoding="utf-8").strip()
    elif not token:
        try:
            result = subprocess.run(
                ["secret-tool", "lookup", "application", "coding-harness", "environment", env],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            )
            token = result.stdout.strip() if result.returncode == 0 else ""
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
    if not token:
        raise ValueError(f"Use /key PROFILE or set {env} before using this connection.")
    return token


def save_access_token(env, token):
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
        from keyring.errors import KeyringError
        try:
            Keyring().set_password("coding-harness", env, token)
        except KeyringError as exc:
            raise ValueError("Could not save the key in the macOS login keychain.") from exc
        return
    try:
        result = subprocess.run(
            ["secret-tool", "store", "--label=Coding harness " + env,
             "application", "coding-harness", "environment", env],
            input=token, text=True, capture_output=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        raise ValueError(f"Desktop keyring unavailable. Set {env} in your shell instead.") from None
    if result.returncode:
        raise ValueError(f"Could not save to the desktop keyring. Set {env} in your shell instead.")


def _is_anthropic_profile(profile):
    if profile.get("api_style") == "anthropic":
        return True
    host = urllib.parse.urlsplit(profile.get("url", "")).hostname or ""
    return host == "api.anthropic.com"


def _anthropic_content_blocks(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and item.get("text"):
            blocks.append({"type": "text", "text": item["text"]})
        elif kind == "image_url":
            url = (item.get("image_url") or {}).get("url", "")
            if url.startswith("data:") and ";base64," in url:
                header, encoded = url.split(";base64,", 1)
                media_type = header[5:] or "image/png"
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": encoded},
                })
    return blocks


def _to_anthropic_messages(messages):
    system_parts = []
    converted = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            text = msg.get("content") or ""
            if isinstance(text, list):
                text = "\n".join(part.get("text", "") for part in text if isinstance(part, dict))
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id") or "tool_call",
                "content": msg.get("content") if isinstance(msg.get("content"), str) else json.dumps(msg.get("content", "")),
            }
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            blocks = _anthropic_content_blocks(msg.get("content"))
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    parsed_args = {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {"value": parsed_args}
                blocks.append({
                    "type": "tool_use",
                    "id": call.get("id") or f"call_{len(blocks)}",
                    "name": fn.get("name", ""),
                    "input": parsed_args,
                })
            if not blocks:
                continue
            if converted and converted[-1]["role"] == "assistant":
                converted[-1]["content"].extend(blocks)
            else:
                converted.append({"role": "assistant", "content": blocks})
            continue
        blocks = _anthropic_content_blocks(msg.get("content"))
        if not blocks:
            blocks = [{"type": "text", "text": " "}]
        if converted and converted[-1]["role"] == "user":
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": "user", "content": blocks})
    return "\n\n".join(system_parts), converted


def _to_anthropic_tools(tools):
    converted = []
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not fn:
            continue
        converted.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return converted


def _anthropic_stop_reason(reason):
    mapping = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
        "refusal": "content_filter",
    }
    return mapping.get(reason, reason or "stop")


def _chat_anthropic(profile, model, messages, tools, on_delta=None):
    headers = {
        "anthropic-version": profile.get("anthropic_version", ANTHROPIC_VERSION),
    }
    if profile.get("key_env"):
        headers["x-api-key"] = access_token(profile["key_env"])
    system_prompt, anthropic_messages = _to_anthropic_messages(messages)
    options_map = dict(profile.get("options", {}))
    max_tokens = options_map.pop("max_tokens", 4096)
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": anthropic_messages,
    }
    if system_prompt:
        payload["system"] = system_prompt
    for key in ("temperature", "top_p", "top_k", "stop_sequences", "thinking"):
        if key in options_map:
            payload[key] = options_map[key]
    if tools:
        payload["tools"] = _to_anthropic_tools(tools)

    url = profile["url"].rstrip("/") + "/messages"
    req_options = {"retries": profile.get("retries", 2)}
    if profile.get("on_http_retry"):
        req_options["on_http_retry"] = profile["on_http_retry"]
    if profile.get("defer_http_timeouts"):
        req_options["defer_http_timeouts"] = True
    if profile.get("timeout_seconds"):
        req_options["timeout"] = profile["timeout_seconds"]

    def from_json(result):
        text_parts = []
        tool_calls = []
        for block in result.get("content", []):
            kind = block.get("type")
            if kind == "text":
                text_parts.append(block.get("text", ""))
            elif kind == "tool_use":
                tool_calls.append({
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                })
        finish = _anthropic_stop_reason(result.get("stop_reason"))
        reply = {"content": "".join(text_parts), "finish_reason": finish}
        if tool_calls and finish not in {"length", "content_filter"}:
            reply["tool_calls"] = tool_calls
        return reply

    if on_delta is None:
        result, _ = request(url, payload, headers, **req_options)
        return from_json(result)

    payload["stream"] = True
    text_parts = []
    calls = {}
    finish = None

    def event(data):
        nonlocal finish
        kind = data.get("type")
        if kind == "error":
            raise ValueError("Model provider reported a streaming error.")
        if kind == "content_block_start":
            index = data.get("index", 0)
            block = data.get("content_block") or {}
            if block.get("type") == "tool_use":
                initial = block.get("input")
                args_str = json.dumps(initial, ensure_ascii=False) if initial else ""
                calls[index] = {
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {"name": block.get("name", ""), "arguments": args_str},
                }
        elif kind == "content_block_delta":
            index = data.get("index", 0)
            delta = data.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "thinking_delta" and delta.get("thinking"):
                on_delta("thinking", delta["thinking"])
            elif delta_type == "text_delta" and delta.get("text"):
                text_parts.append(delta["text"])
                on_delta("text", delta["text"])
            elif delta_type == "input_json_delta" and index in calls:
                calls[index]["function"]["arguments"] += delta.get("partial_json", "")
        elif kind == "message_delta":
            stop_reason = (data.get("delta") or {}).get("stop_reason")
            if stop_reason:
                finish = _anthropic_stop_reason(stop_reason)

    result, _ = request(url, payload, headers, events=event, **req_options)
    if result is not None:
        return from_json(result)
    if finish is None:
        raise ValueError("Model stream ended before the final chunk. The next tool calls were not run.")
    reply = {"content": "".join(text_parts), "finish_reason": finish}
    if calls and finish not in {"length", "content_filter"}:
        for call in calls.values():
            if not call["function"]["arguments"]:
                call["function"]["arguments"] = "{}"
        reply["tool_calls"] = [calls[index] for index in sorted(calls)]
    return reply


def chat(profile, model, messages, tools, on_delta=None):
    if _is_anthropic_profile(profile):
        return _chat_anthropic(profile, model, messages, tools, on_delta=on_delta)
    headers = {}
    if oauth := profile.get("oauth"):
        from oauth import AMOS_PLATFORM_ORIGINS, load_token
        name, identity = oauth
        inference = urllib.parse.urlsplit(profile["url"])
        issuer = urllib.parse.urlsplit(identity["url"])
        same_origin = (inference.scheme, inference.netloc) == (issuer.scheme, issuer.netloc)
        both_amos_platform = (
            f"{inference.scheme}://{inference.netloc}" in AMOS_PLATFORM_ORIGINS
            and f"{issuer.scheme}://{issuer.netloc}" in AMOS_PLATFORM_ORIGINS
        )
        if not (same_origin or both_amos_platform):
            raise ValueError("The hosted API and OAuth connection must have the same origin.")
        headers["Authorization"] = "Bearer " + load_token(name, identity)
    elif profile.get("key_env"):
        headers["Authorization"] = "Bearer " + access_token(profile["key_env"])
    payload = {
        **profile.get("options", {}),
        "model": model,
        "messages": messages,
    }
    if tools:
        payload["tools"] = tools
    url = profile["url"].rstrip("/") + "/chat/completions"
    options = {"retries": profile.get("retries", 2)}
    if profile.get("on_http_retry"):
        options["on_http_retry"] = profile["on_http_retry"]
    if profile.get("defer_http_timeouts"):
        options["defer_http_timeouts"] = True
    if profile.get("timeout_seconds"):
        options["timeout"] = profile["timeout_seconds"]
    expected = profile.get("expected_served_model")
    if isinstance(expected, (list, tuple, set)):
        expected_allowed = tuple(str(item) for item in expected if item)
    elif expected:
        expected_allowed = (str(expected),)
    else:
        expected_allowed = ()

    def checked(message, served):
        if expected_allowed and served not in expected_allowed:
            label = expected if isinstance(expected, str) else " or ".join(expected_allowed)
            raise ValueError(f"AMOS served {served or 'an unidentified model'} instead of {label}.")
        return {**message, "served_model": served} if served else message

    def from_json(result):
        choice = result["choices"][0]
        message = dict(choice["message"], finish_reason=choice.get("finish_reason"))
        if message["finish_reason"] in {"length", "content_filter"}:
            message.pop("tool_calls", None)
        return checked(message, result.get("amos", {}).get("served_model"))

    if on_delta is None:
        result, _ = request(url, payload, headers, **options)
        return from_json(result)

    payload["stream"] = True
    content = []
    calls = {}
    finish = None
    served = None

    def event(data):
        nonlocal finish, served
        served = data.get("amos", {}).get("served_model") or served
        if "error" in data:
            raise ValueError("Model provider reported a streaming error.")
        for choice in data.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta", {})
            if thought := delta.get("reasoning_content") or delta.get("reasoning"):
                on_delta("thinking", thought)
            if text := delta.get("content"):
                content.append(text)
                on_delta("text", text)
            for part in delta.get("tool_calls") or []:
                index = part.get("index")
                if index is None:
                    # Some Gemini chunks return a complete signed call with only its ID.
                    call_id = part.get("id")
                    if not call_id:
                        raise ValueError("A streamed tool call is missing its index and ID.")
                    index = next((i for i, c in calls.items() if c.get("id") == call_id), max(calls, default=-1) + 1)
                call = calls.setdefault(index, {"type": "function", "function": {}})
                for key, value in part.items():
                    if key == "function":
                        for field, fragment in value.items():
                            call["function"][field] = call["function"].get(field, "") + fragment
                    elif key != "index" and value is not None:
                        call[key] = value

    result, _ = request(url, payload, headers, events=event, **options)
    if result is not None:
        return from_json(result)
    if finish is None:
        raise ValueError("Model stream ended before the final chunk. The next tool calls were not run.")
    reply = {"content": "".join(content), "finish_reason": finish}
    if calls and finish not in {"length", "content_filter"}:
        reply["tool_calls"] = [calls[index] for index in sorted(calls)]
    return checked(reply, served)


class MCP:
    def __init__(self, profile, token):
        self.url = profile["url"]
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }
        self.ids = itertools.count(1)
        reply, headers = self.send("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "coding-harness", "version": "0.1.0"},
        })
        self.headers["MCP-Protocol-Version"] = reply["protocolVersion"]
        if session := headers.get("Mcp-Session-Id"):
            self.headers["Mcp-Session-Id"] = session
        self.send("notifications/initialized", notification=True)

    def send(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method}
        if not notification:
            message["id"] = next(self.ids)
        if params is not None:
            message["params"] = params
        answer, headers = request(self.url, message, self.headers)
        if notification:
            return None, headers
        if not answer or answer.get("id") != message["id"]:
            raise ValueError("MCP returned a mismatched response.")
        if "error" in answer:
            raise ValueError(f"MCP error {answer['error'].get('code')}: {answer['error'].get('message')}")
        return answer["result"], headers

    def tools(self):
        params = {}
        for _ in range(20):
            result, _ = self.send("tools/list", params)
            yield from result.get("tools", [])
            if not result.get("nextCursor"):
                return
            params = {"cursor": result["nextCursor"]}
        raise ValueError("MCP tool discovery exceeded 20 pages.")

    def call(self, name, arguments):
        result, _ = self.send("tools/call", {"name": name, "arguments": arguments})
        return json.dumps(result, ensure_ascii=False)


class Brave:
    def __init__(self, config):
        self.config = config
        self.key = None

    def search(self, query):
        if not self.key:
            self.key = os.environ.get("BRAVE_SEARCH_API_KEY")
        if not self.key and self.config.get("aws_secret"):
            args = ["aws", "secretsmanager", "get-secret-value", "--secret-id",
                    self.config["aws_secret"], "--query", "SecretString", "--output", "text", "--no-cli-pager"]
            if region := self.config.get("region"):
                args.extend(["--region", region])
            try:
                result = subprocess.run(args, capture_output=True, text=True, timeout=30)
            except FileNotFoundError:
                raise ValueError("Install the AWS CLI or supply BRAVE_SEARCH_API_KEY.") from None
            if result.returncode or not result.stdout.strip() or result.stdout.strip() == "None":
                raise ValueError("Unable to read Brave key with the current AWS credentials.")
            self.key = result.stdout.strip()
        if not self.key:
            raise ValueError("Brave search requires BRAVE_SEARCH_API_KEY or an AWS secret.")
        query_string = urllib.parse.urlencode({"q": query, "count": 5})
        result, _ = request("https://api.search.brave.com/res/v1/web/search?" + query_string,
                            headers={"X-Subscription-Token": self.key})
        return json.dumps([
            {key: item.get(key) for key in ("title", "url", "description")}
            for item in result.get("web", {}).get("results", [])
        ], ensure_ascii=False)
