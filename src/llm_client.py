import json
import os
import sqlite3
from contextlib import closing
from math import isfinite
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from src.schemas import AgentReply, RunContext, ToolCall


DEFAULT_PROVIDER = "openai-compatible"
MODEL_PROVIDERS = (DEFAULT_PROVIDER, "deepseek")


def model_connection(provider: str) -> tuple[str, str]:
    if provider == "deepseek":
        base_url, key_name = "https://api.deepseek.com", "DEEPSEEK_API_KEY"
    elif provider == DEFAULT_PROVIDER:
        base_url, key_name = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"), "OPENAI_API_KEY"
    else:
        raise ValueError(f"Unknown model provider: {provider}")
    api_key = os.environ.get(key_name, "").strip()
    if not api_key:
        raise ValueError(f"Set {key_name} for {provider} model calls")
    return base_url, api_key


class ModelError(RuntimeError):
    def __init__(self, message: str, *, infrastructure: bool = False):
        super().__init__(message)
        self.infrastructure = infrastructure


class ModelBalanceExhausted(ModelError):
    pass


class ModelClient:
    def __init__(self, base_url: str, api_key: str, context: RunContext, telemetry_path: Path,
                 *, provider: str = DEFAULT_PROVIDER):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.context = context
        self.telemetry_path = telemetry_path
        self.provider = provider
        self.request_count = 0
        self.response_models: set[str] = set()
        self.system_fingerprints: set[str] = set()
        with closing(sqlite3.connect(self.telemetry_path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS api_requests (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, instance_id TEXT NOT NULL,
                group_name TEXT NOT NULL, module_name TEXT NOT NULL, model_name TEXT NOT NULL,
                prompt_tokens INTEGER, completion_tokens INTEGER, latency_ms REAL NOT NULL,
                error TEXT
            )""")

    def _request(self, endpoint: str, module_name: str, payload: dict) -> dict:
        request = Request(
            f"{self.base_url}/{endpoint}", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        if self.provider == "deepseek":
            request.add_unredirected_header("Authorization", f"Bearer {self.api_key}")
        else:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        started = monotonic()
        self.request_count += 1
        result = {}
        error = None
        try:
            with urlopen(request, timeout=60) as response:
                result = json.load(response)
            if not isinstance(result, dict):
                result = {}
                raise ValueError("Expected a JSON object")
            for name, seen in (("model", self.response_models), ("system_fingerprint", self.system_fingerprints)):
                value = result.get(name)
                if isinstance(value, str) and value:
                    seen.add(value)
            return result
        except HTTPError as exc:
            error = f"HTTP {exc.code}"
            exc.close()
            if self.provider == "deepseek" and exc.code == 402:
                raise ModelBalanceExhausted("DeepSeek HTTP 402: insufficient balance", infrastructure=True) from exc
            raise ModelError(error, infrastructure=True) from exc
        except (URLError, OSError, ValueError) as exc:
            error = type(exc).__name__
            raise ModelError(f"Model request failed: {error}", infrastructure=True) from exc
        finally:
            usage = result.get("usage") or {}
            if not isinstance(usage, dict):
                usage = {}
            with closing(sqlite3.connect(self.telemetry_path)) as db, db:
                db.execute("""INSERT INTO api_requests (
                    run_id, instance_id, group_name, module_name, model_name,
                    prompt_tokens, completion_tokens, latency_ms, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                    self.context.run_id, self.context.instance_id, self.context.group_name,
                    module_name, result.get("model", payload["model"]), usage.get("prompt_tokens"),
                    usage.get("completion_tokens"), (monotonic() - started) * 1_000, error,
                ))

    def agent_reply(
        self, messages: list[dict], tools: list[dict], max_completion_tokens: int,
        temperature: float | None = None,
    ) -> AgentReply:
        payload = {"model": self.context.model_name, "messages": messages}
        if self.provider == "deepseek":
            payload.update(max_tokens=max_completion_tokens, thinking={"type": "disabled"})
        else:
            payload["max_completion_tokens"] = max_completion_tokens
        if tools:
            payload["tools"] = tools
            if self.provider != "deepseek":
                payload["parallel_tool_calls"] = False
        if temperature is not None:
            payload["temperature"] = temperature
        result = self._request("chat/completions", "agent", payload)
        try:
            choice = result["choices"][0]
            if self.provider == "deepseek" and choice["finish_reason"] in {"insufficient_system_resource", "aborted"}:
                raise ModelError(f"DeepSeek stopped: {choice['finish_reason']}", infrastructure=True)
            if choice["finish_reason"] not in ("stop", "tool_calls"):
                raise ValueError(f"Unexpected finish reason: {choice['finish_reason']}")
            message = choice["message"]
            calls = []
            for raw in message.get("tool_calls") or []:
                function = raw["function"]
                arguments = json.loads(function["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                calls.append(ToolCall(raw["id"], function["name"], arguments))
            return AgentReply(message.get("content") or "", tuple(calls))
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ModelError(f"Invalid model reply: {exc}") from exc

    def structured(
        self, messages: list[dict], module_name: str, schema_name: str, schema: dict,
        max_completion_tokens: int,
    ) -> dict:
        result = self._request("chat/completions", module_name, {
            "model": self.context.model_name, "messages": messages,
            "max_completion_tokens": max_completion_tokens,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": schema_name, "schema": schema, "strict": True,
            }},
        })
        try:
            choice = result["choices"][0]
            message = choice["message"]
            if choice["finish_reason"] != "stop" or message.get("refusal"):
                raise ValueError("The model did not produce a complete structured message")
            document = json.loads(message["content"])
            if not isinstance(document, dict):
                raise ValueError("Expected a JSON object")
            return document
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ModelError(f"Invalid structured reply: {exc}") from exc

    def embed(self, texts: list[str], model_name: str, module_name: str) -> list[list[float]]:
        if not texts or any(not text.strip() for text in texts):
            raise ValueError("Expected at least one non-empty embedding input")
        result = self._request("embeddings", module_name, {
            "model": model_name, "input": texts, "encoding_format": "float",
        })
        try:
            items = sorted(result["data"], key=lambda item: item["index"])
            if [item["index"] for item in items] != list(range(len(texts))):
                raise ValueError("Embedding indexes do not match the inputs")
            vectors = [item["embedding"] for item in items]
            width = len(vectors[0])
            if width == 0 or any(
                not isinstance(vector, list) or len(vector) != width
                or any(type(value) not in (int, float) or not isfinite(value) for value in vector)
                for vector in vectors
            ):
                raise ValueError("Embeddings must be finite vectors of equal length")
            return vectors
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ModelError(f"Invalid embedding reply: {exc}") from exc
