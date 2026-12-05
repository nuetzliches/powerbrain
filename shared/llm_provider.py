"""
OpenAI-compatible LLM Provider abstraction.

Supports any backend that implements the OpenAI chat API:
Ollama (>=0.1.24), vLLM, OpenAI, etc. Embeddings: shared/multivector.py.
"""

from __future__ import annotations

import httpx


class _BaseProvider:
    """Base class for OpenAI-compatible providers."""

    def __init__(self, base_url: str, api_key: str = ""):
        self.base_url = base_url.rstrip("/")
        self.headers: dict[str, str] = (
            {"Authorization": f"Bearer {api_key}"} if api_key else {}
        )

    async def health_check(self, http: httpx.AsyncClient) -> bool:
        """Check provider health via GET /v1/models."""
        try:
            resp = await http.get(
                f"{self.base_url}/v1/models", headers=self.headers
            )
            return resp.status_code == 200
        except Exception:
            return False


class CompletionProvider(_BaseProvider):
    """Generates text via POST /v1/chat/completions (OpenAI-compatible)."""

    async def generate(
        self,
        http: httpx.AsyncClient,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        timeout: float | None = None,
    ) -> str | None:
        """Generate a completion.

        ``timeout`` overrides the client's default timeout for this call
        only. Useful when the caller (e.g. search-pipeline summarization)
        sits behind a stricter upstream deadline than the shared httpx
        client default.
        """
        post_kwargs: dict = {
            "headers": self.headers,
            "json": {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": False,
            },
        }
        if timeout is not None:
            post_kwargs["timeout"] = timeout
        resp = await http.post(
            f"{self.base_url}/v1/chat/completions",
            **post_kwargs,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return content.strip() or None
