"""Unit tests for web.model_discovery (URL+port normalization & OpenAI/Ollama model fetching)."""
from __future__ import annotations

import types
import unittest
from unittest import mock

from web import model_discovery as MD


class ModelDiscoveryTests(unittest.TestCase):
    def test_normalize_base_url_and_port(self):
        self.assertEqual(MD.normalize_base_url("https://api.kleapi.com/v1/chat/completions"), "https://api.kleapi.com/v1")
        self.assertEqual(MD.normalize_base_url("127.0.0.1/v1", "11434"), "http://127.0.0.1:11434/v1")
        self.assertEqual(MD.normalize_base_url("https://example.com/v1", 8443), "https://example.com:8443/v1")
        with self.assertRaises(ValueError):
            MD.normalize_base_url("https://example.com/v1", "99999")

    def test_fetch_openai_and_ollama_formats(self):
        class _Resp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.text = ""
            def json(self):
                return self._payload

        class _FakeClient:
            def __init__(self, payload, status=200):
                self.payload = payload
                self.status = status
                self.urls = []
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def get(self, url, headers=None):
                self.urls.append((url, headers))
                return _Resp(self.status, self.payload)

        c1 = _FakeClient({"data": [{"id": "gpt-4o"}, {"id": "deepseek-chat"}, {"id": "gpt-4o"}]})
        with mock.patch("httpx.Client", return_value=c1):
            r = MD.fetch_models("https://api.kleapi.com/v1", "", "sk-test-123")
        self.assertTrue(r["ok"])
        self.assertEqual(r["models"], ["deepseek-chat", "gpt-4o"])
        self.assertEqual(c1.urls[0][0], "https://api.kleapi.com/v1/models")
        self.assertEqual(c1.urls[0][1]["Authorization"], "Bearer sk-test-123")

        c2 = _FakeClient({"models": [{"name": "qwen2.5:14b"}, {"name": "llama3.1:8b"}]})
        with mock.patch("httpx.Client", return_value=c2):
            r2 = MD.fetch_models("127.0.0.1", "11434", "")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["models"], ["llama3.1:8b", "qwen2.5:14b"])
        self.assertEqual(r2["normalized_base"], "http://127.0.0.1:11434")

        c3 = _FakeClient({}, status=401)
        with mock.patch("httpx.Client", return_value=c3):
            r3 = MD.fetch_models("https://api.kleapi.com/v1", "", "bad-key")
        self.assertFalse(r3["ok"])
        self.assertIn("401", r3["error"])


if __name__ == "__main__":
    unittest.main()
