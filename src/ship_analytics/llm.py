"""Pluggable LLM provider for the RAG query agent.

Supports:
    * ollama            - local Ollama server (default; recommended free option)
    * openai-compatible - any OpenAI-compatible HTTP endpoint
"""

from __future__ import annotations

import logging

import httpx

from ship_analytics.config import get_settings

logger = logging.getLogger("ship_analytics.llm")


class LLMProvider:
    """Thin wrapper around a chat completion backend."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self.provider = self.settings.llm_provider
        self.model = self.settings.llm_model
        self.base_url = self.settings.llm_base_url.rstrip("/")
        self.api_key = self.settings.llm_api_key

    def chat(self, system: str, user: str, temperature: float = 0.2, json_mode: bool = False) -> str:
        if self.provider == "ollama":
            return self._ollama(system, user, temperature, json_mode)
        if self.provider == "openai-compatible":
            return self._openai(system, user, temperature, json_mode)
        raise ValueError(f"unknown llm provider {self.provider}")

    def _ollama(self, system: str, user: str, temperature: float, json_mode: bool = False) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            # num_predict caps the reply: in JSON mode a small model can otherwise emit whitespace until timeout.
            "options": {"temperature": temperature, "num_ctx": 8192, "num_predict": 600},
        }
        if json_mode:
            payload["format"] = "json"
        with httpx.Client(timeout=75) as client:
            resp = client.post(f"{self.base_url}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        return data.get("message", {}).get("content", "")

    def _openai(self, system: str, user: str, temperature: float, json_mode: bool = False) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        with httpx.Client(timeout=120) as client:
            resp = client.post(f"{self.base_url}/v1/chat/completions", json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        return data["choices"][0]["message"]["content"]

    def is_available(self) -> bool:
        if self.provider == "ollama":
            try:
                with httpx.Client(timeout=5) as client:
                    r = client.get(f"{self.base_url}/api/tags")
                    return r.status_code == 200
            except Exception:
                return False
        return True