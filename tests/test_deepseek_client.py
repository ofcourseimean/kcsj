import io
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from src.agent.tools import TOOL_SPECS
from src.llm_client import ModelBalanceExhausted, ModelClient, ModelError, model_connection
from src.schemas import RunContext


class DeepSeekClientTests(unittest.TestCase):
    def test_credentials_stay_with_the_selected_provider(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "openai-test", "OPENAI_BASE_URL": "https://example.invalid"}, clear=True):
            self.assertEqual(model_connection("openai-compatible"), ("https://example.invalid", "openai-test"))
            with self.assertRaisesRegex(ValueError, "DEEPSEEK_API_KEY"):
                model_connection("deepseek")
            os.environ["DEEPSEEK_API_KEY"] = "deepseek-test"
            self.assertEqual(model_connection("deepseek"), ("https://api.deepseek.com", "deepseek-test"))

    def test_tool_round_trip_and_usage_ledger(self):
        first = {"model": "deepseek-flash", "system_fingerprint": "test-backend",
                 "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [{
                     "id": "read-1", "type": "function",
                     "function": {"name": "read_file", "arguments": '{"path":"test.py"}'},
                 }]}}], "usage": {"prompt_tokens": 40, "completion_tokens": 9}}
        second = {"model": "deepseek-flash", "system_fingerprint": "test-backend",
                  "choices": [{"finish_reason": "stop", "message": {"content": "Done"}}],
                  "usage": {"prompt_tokens": 68, "completion_tokens": 2}}
        with TemporaryDirectory() as folder:
            database = Path(folder) / "telemetry.sqlite"
            client = ModelClient("https://api.deepseek.com", "test-key", RunContext("run", "fixture", "deepseek-flash"),
                                 database, provider="deepseek")
            with patch("src.llm_client.urlopen", side_effect=[io.BytesIO(json.dumps(row).encode()) for row in (first, second)]) as sent:
                messages = [{"role": "user", "content": "Read the sample file."}]
                answer = client.agent_reply(messages, TOOL_SPECS, 256, 0)
                self.assertEqual(answer.tool_calls[0].arguments, {"path": "test.py"})
                messages += [{"role": "assistant", **first["choices"][0]["message"]},
                             {"role": "tool", "tool_call_id": "read-1", "content": '{"source":"result"}'}]
                self.assertEqual(client.agent_reply(messages, TOOL_SPECS, 256, 0).content, "Done")
            for call in sent.call_args_list:
                request = call.args[0]
                self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
                self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
                payload = json.loads(request.data)
                self.assertEqual(payload["max_tokens"], 256)
                self.assertEqual(payload["thinking"], {"type": "disabled"})
                self.assertNotIn("max_completion_tokens", payload)
                self.assertNotIn("parallel_tool_calls", payload)
            self.assertEqual(json.loads(sent.call_args.args[0].data)["messages"][-1]["tool_call_id"], "read-1")
            with closing(sqlite3.connect(database)) as db:
                rows = db.execute("SELECT model_name, prompt_tokens, completion_tokens FROM api_requests ORDER BY id").fetchall()
            self.assertEqual(rows, [("deepseek-flash", 40, 9), ("deepseek-flash", 68, 2)])
            self.assertEqual(client.system_fingerprints, {"test-backend"})

    def test_local_openai_compatible_payload_stays_supported(self):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": "Done"}}]}
        with TemporaryDirectory() as folder, patch("src.llm_client.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as sent:
            client = ModelClient("http://127.0.0.1/v1", "local-test", RunContext("run", "fixture", "qwen"),
                                 Path(folder) / "usage.sqlite")
            client.agent_reply([{"role": "user", "content": "Finish."}], TOOL_SPECS, 256)
            payload = json.loads(sent.call_args.args[0].data)
            self.assertEqual(payload["max_completion_tokens"], 256)
            self.assertIs(payload["parallel_tool_calls"], False)
            self.assertNotIn("thinking", payload)

    def test_provider_resource_error_is_infrastructure(self):
        response = {"choices": [{"finish_reason": "insufficient_system_resource", "message": {}}]}
        with TemporaryDirectory() as folder, patch("src.llm_client.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            client = ModelClient("https://api.deepseek.com", "test-key", RunContext("run", "fixture", "deepseek-flash"),
                                 Path(folder) / "usage.sqlite", provider="deepseek")
            with self.assertRaises(ModelError) as caught:
                client.agent_reply([{"role": "user", "content": "Finish."}], [], 128)
            self.assertTrue(caught.exception.infrastructure)

    def test_balance_error_preserves_contact_in_the_ledger(self):
        error = HTTPError("https://api.deepseek.com/chat/completions", 402, "Insufficient Balance", {}, None)
        with TemporaryDirectory() as folder, patch("src.llm_client.urlopen", side_effect=error):
            database = Path(folder) / "usage.sqlite"
            client = ModelClient("https://api.deepseek.com", "test-key", RunContext("run", "fixture", "deepseek-flash"),
                                 database, provider="deepseek")
            with self.assertRaises(ModelBalanceExhausted):
                client.agent_reply([{"role": "user", "content": "Finish."}], [], 128)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT error FROM api_requests").fetchall(), [("HTTP 402",)])
