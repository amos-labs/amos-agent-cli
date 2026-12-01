"""Loopback provider for a single benchmark arm. All workers share one allowance."""
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
from threading import Lock, Thread

from services import request


READS = {"project_map", "search", "list_files", "read_file", "diff", "review_diff"}
TOOLS = READS | {"apply_edit"}


class Budget:
    def __init__(self, calls, output_tokens, input_bytes):
        self.limits = dict(calls=calls, output_tokens=output_tokens, input_bytes=input_bytes)
        self.lock = Lock()
        self.used = Counter()
        self.reserved = 0
        self.tool_ids = set()
        self.reads = set()
        self.questions = []
        self.errors = []

    def reserve(self, payload, per_reply):
        size = len(json.dumps([payload["messages"], payload.get("tools", [])],
                              ensure_ascii=False).encode())
        with self.lock:
            if self.questions:
                raise ValueError("operator decision required")
            remaining = self.limits["output_tokens"] - self.used["output_tokens"] - self.reserved
            if (self.used["calls"] >= self.limits["calls"] or remaining <= 0 or
                    self.used["input_bytes"] + size > self.limits["input_bytes"]):
                raise ValueError("shared model budget exhausted")
            self.used.update(calls=1, input_bytes=size)
            grant = min(remaining, per_reply)
            self.reserved += grant
            return grant

    def settle(self, grant, usage):
        with self.lock:
            self.reserved -= grant
            # A failed call may have generated its full allowance.
            self.used["output_tokens"] += usage["completion_tokens"] if usage else grant
            if usage:
                self.used["prompt_tokens"] += usage["prompt_tokens"]
                self.used["completion_tokens"] += usage["completion_tokens"]

    def observations(self, messages):
        with self.lock:
            calls = {}
            for message in messages:
                for call in message.get("tool_calls") or []:
                    calls[call["id"]] = call["function"]
                key = message.get("tool_call_id")
                if key in calls and key not in self.tool_ids and calls[key]["name"] in READS:
                    self.tool_ids.add(key)
                    observation = json.dumps([calls[key]["name"], message["content"]], sort_keys=True)
                    digest = sha256(observation.encode()).digest()
                    self.used["repeat_read_results"] += int(digest in self.reads)
                    self.reads.add(digest)


@contextmanager
def metered_provider(profile, headers, model, budget, per_reply):
    secret = secrets.token_urlsafe(32)
    path = "/" + secret + "/v1/chat/completions"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != path:
                self.send_error(404)
                return
            grant = 0
            usage = None
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 4_000_000:
                    raise ValueError("invalid request size")
                incoming = json.loads(self.rfile.read(size))
                if incoming["model"] != model:
                    raise ValueError("unexpected model")
                payload = dict(profile.get("options", {}), model=model, messages=incoming["messages"],
                               stream=False, temperature=0, n=1)
                payload.pop("max_completion_tokens", None)
                if model == "qwen3.8-27b":
                    payload["chat_template_kwargs"] = {"enable_thinking": False}
                tools = [t for t in incoming.get("tools", []) if t["function"]["name"] in TOOLS]
                if tools:
                    tools.append({"type": "function", "function": {"name": "ask_operator",
                                  "description": "Pause if a human decision is required.",
                                  "parameters": {"type": "object", "properties": {"question": {"type": "string"}},
                                                 "required": ["question"]}}})
                    payload["tools"] = tools
                if "response_format" in incoming:
                    payload["response_format"] = incoming["response_format"]
                budget.observations(payload["messages"])
                grant = budget.reserve(payload, per_reply)
                payload["max_tokens"] = grant
                result, _ = request(profile["url"].rstrip("/") + "/chat/completions", payload, headers)
                counts = result["usage"]
                if not all(type(counts.get(k)) is int and counts[k] >= 0 for k in ("completion_tokens", "prompt_tokens")):
                    raise ValueError("provider did not report valid usage")
                usage = counts
                budget.settle(grant, usage)
                allotted = grant
                grant = 0
                if counts["completion_tokens"] > allotted:
                    raise ValueError("provider exceeded granted output tokens")
                choice = result["choices"][0]
                for call in choice["message"].get("tool_calls") or []:
                    if choice.get("finish_reason") == "length":
                        break
                    if call["function"]["name"] == "ask_operator":
                        with budget.lock:
                            budget.questions.append(call["function"]["arguments"])
                        raise ValueError("operator decision required")
                    if call["function"]["name"] not in {t["function"]["name"] for t in tools}:
                        raise ValueError("unavailable benchmark tool")
                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                with budget.lock:
                    budget.errors.append(str(exc)[:200])
                self.send_error(503)
            finally:
                if grant:
                    budget.settle(grant, usage)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(server.server_port) + "/" + secret + "/v1"
        finally:
            server.shutdown()
            thread.join()
