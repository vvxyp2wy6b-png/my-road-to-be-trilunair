"""وكلاء بميزانية مزوّد صفر: Cloudflare وOllama، ومنع التحويل التلقائي إلى مزوّد مدفوع."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.llm_adapters import invoke_configured_llm_adapter, reset_llm_adapter_state


class _Resp:
    def __init__(self, status: int, payload: dict) -> None:
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://example.test")
            response = httpx.Response(self.status_code, request=request, text=self.text)
            raise httpx.HTTPStatusError("err", request=request, response=response)

    def json(self) -> dict:
        return self._payload


class TestZeroCostLlm(unittest.TestCase):
    def tearDown(self) -> None:
        for key in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "OLLAMA_BASE_URL", "OLLAMA_MODEL"):
            os.environ.pop(key, None)

    def test_paid_provider_is_not_called(self) -> None:
        called = {"n": 0}

        def _boom(*_a, **_k):
            called["n"] += 1
            raise AssertionError("لا يجب الاتصال بأي مزوّد")

        os.environ.pop("TRILUNAIR_ALLOW_PAID_LLM", None)
        reset_llm_adapter_state()
        with patch("app.llm_adapters.create_outbound_http_client", _boom):
            result = invoke_configured_llm_adapter("openai", "gpt-4o-mini", "المحلل", "SOL")
        self.assertFalse(result["success"])
        self.assertEqual(result["costUsd"], 0.0)
        self.assertEqual(result["errorReason"], "PAID_PROVIDER_DISABLED_ZERO_BUDGET")
        self.assertEqual(called["n"], 0)

    def test_cloudflare_arabic_then_ollama_on_quota(self) -> None:
        os.environ["CLOUDFLARE_ACCOUNT_ID"] = "acct"
        os.environ["CLOUDFLARE_API_TOKEN"] = "token"
        os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"
        os.environ["OLLAMA_MODEL"] = "qwen3:4b"
        calls: list[str] = []

        class _Client:
            def __init__(self, url: str, timeout_sec: float = 8.0) -> None:
                self.url = url

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def post(self, url: str, headers=None, json=None):
                calls.append(url)
                if "api.cloudflare.com" in url:
                    return _Resp(429, {"errors": [{"message": "quota"}]})
                payload = {
                    "stance": "HOLD",
                    "confidence": 61,
                    "uncertaintyPct": 39,
                    "summaryAr": "السيولة لا تكفي لتوصية شراء اليوم.",
                    "summaryEn": "Liquidity does not support a buy.",
                }
                return _Resp(
                    200,
                    {
                        "message": {
                            "content": __import__("json").dumps(
                                {
                                    "stance": "HOLD",
                                    "confidence": 61,
                                    "uncertaintyPct": 39,
                                    "summaryAr": "السيولة لا تكفي لتوصية شراء اليوم.",
                                    "summaryEn": "Liquidity does not support a buy.",
                                },
                                ensure_ascii=False,
                            )
                        }
                    },
                )

        reset_llm_adapter_state()
        with patch("app.llm_adapters.create_outbound_http_client", lambda url, timeout_sec=8.0: _Client(url, timeout_sec)):
            result = invoke_configured_llm_adapter(
                "cloudflare-workers-ai",
                "@cf/meta/llama-3.2-3b-instruct",
                "المحلل",
                "SOL 100",
            )
        self.assertTrue(result["success"])
        self.assertEqual(result["costUsd"], 0.0)
        self.assertEqual(result["providerUsed"], "ollama")
        self.assertEqual(result["modelUsed"], "qwen3:4b")
        self.assertIn("شراء", result["data"]["summaryAr"])
        self.assertTrue(any("cloudflare.com" in url for url in calls))
        self.assertTrue(any(url.endswith("/api/chat") for url in calls))
        self.assertFalse(any("openai.com" in url or "anthropic.com" in url for url in calls))


if __name__ == "__main__":
    unittest.main()
