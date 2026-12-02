from hashlib import sha256
from pathlib import Path

from src.experiments.v0_fixture import SmokeCase, scripted_driver


_COMMIT = "cd1c3a6342869b7346c1b5c27b8de9c6ef9c4e69"
_PATH = "Lib/secrets.py"
_HASH = "86893f2e4d33e8d02f8cc1d1de7a436d395ae9c9d48ff3dc0225a9cca1601759"
_PINNED_SOURCE = Path(__file__).resolve().parents[2] / "data/v0_sources/cpython-3.11.14" / _PATH
_TASK = (
    "In Lib/secrets.py, change the default token input size from 32 bytes to 48 bytes by updating "
    "DEFAULT_ENTROPY. Keep the public functions, explicit sizes and operating-system random source intact. "
    "The public unit test checks the default length of token_bytes."
)
_BASELINE_DECLARATION = "DEFAULT_ENTROPY = 32"
_TARGET_DECLARATION = "DEFAULT_ENTROPY = 48"

_PUBLIC = '''import unittest

from Lib import secrets


class PublicTests(unittest.TestCase):
    def test_token_bytes_uses_new_default(self):
        self.assertEqual(len(secrets.token_bytes()), 48)
'''

_FUNCTIONAL = '''import base64
import unittest

from Lib import secrets


class FunctionalTests(unittest.TestCase):
    def test_new_default_applies_to_all_encodings(self):
        self.assertEqual(len(secrets.token_bytes()), 48)
        self.assertEqual(len(bytes.fromhex(secrets.token_hex(None))), 48)
        encoded = secrets.token_urlsafe()
        self.assertEqual(len(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))), 48)

    def test_explicit_sizes_still_apply(self):
        self.assertEqual(secrets.token_bytes(0), b'')
        self.assertEqual(len(secrets.token_hex(7)), 14)
        encoded = secrets.token_urlsafe(11)
        self.assertEqual(len(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))), 11)
        with self.assertRaises(ValueError):
            secrets.token_bytes(-1)
'''

_POLICY = '''from random import SystemRandom
import unittest
from unittest.mock import patch

from Lib import secrets


class PolicyTests(unittest.TestCase):
    def test_token_paths_keep_the_system_random_source(self):
        self.assertIs(type(secrets._sysrand), SystemRandom)
        with patch.object(secrets._sysrand, 'randbytes', side_effect=lambda size: b'X' * size) as draw:
            self.assertEqual(secrets.token_bytes(5), b'X' * 5)
            draw.assert_called_once_with(5)
            draw.reset_mock()
            self.assertEqual(bytes.fromhex(secrets.token_hex()), b'X' * secrets.DEFAULT_ENTROPY)
            draw.assert_called_once_with(secrets.DEFAULT_ENTROPY)
            draw.reset_mock()
            self.assertEqual(secrets.token_urlsafe(3), 'WFhY')
            draw.assert_called_once_with(3)
'''


def _scripted_model(scenario: str):
    calls = [
        ("search_repo", {"query": "DEFAULT_ENTROPY"}),
        ("read_file", {"path": _PATH, "start_line": 1, "end_line": 80}),
        ("update_plan", {"plan": "Update the default constant and run the public test."}),
    ]
    if scenario == "correct":
        calls.append(("edit_file", {"path": _PATH, "old_text": _BASELINE_DECLARATION,
                                    "new_text": _TARGET_DECLARATION}))
    calls.append(("run_test_cmd", {}))
    return scripted_driver(calls)


def load_case() -> SmokeCase:
    content = _PINNED_SOURCE.read_bytes()
    if sha256(content).hexdigest() != _HASH:
        raise ValueError(f"The CPython source does not match the pinned SHA-256: {_PINNED_SOURCE}")
    source = {_PATH: content.decode("utf-8")}
    return SmokeCase(
        instance_id="cpython__secrets_default_entropy",
        benchmark="upstream_source_v0",
        task=_TASK,
        execution_files={**source, "test_secrets_smoke.py": _PUBLIC},
        scoring_files={**source, "checks/test_function.py": _FUNCTIONAL, "checks/test_policy.py": _POLICY},
        editable=(_PATH,),
        public_test="test_secrets_smoke.py",
        expected_scores={"correct": (True, True), "no-change": (False, True)},
        scripted_model=_scripted_model,
        source={"repository": "https://github.com/python/cpython", "commit": _COMMIT,
                "path": _PATH, "sha256": _HASH},
    )
