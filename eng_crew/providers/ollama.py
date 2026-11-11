import requests
from .base import LLMResult, Provider

OLLAMA_URL = "http://localhost:11434"


def is_available(timeout: float = 0.5) -> bool:
    """Is a local Ollama daemon reachable?

    The dashboard's stack picker calls this to decide whether to offer the
    local-model stacks. The timeout is deliberately short: when Ollama is not
    running — the common case — the page must not stall waiting for it.
    """
    try:
        requests.get(f"{OLLAMA_URL}/api/tags", timeout=timeout)
        return True
    except Exception:
        return False


class OllamaProvider(Provider):
    def has_credentials(self): return True
    def get_client(self): return requests
    def count_tokens(self, text): return len(text) // 4
    def call(self, model, prompt, **kwargs):
        """One chat completion from the local daemon.

        ``timeout`` is honoured because a caller may be holding something up
        while it waits — the failure triage of a ticket runs inside a status
        change — and a cold local model can take a long time to answer. A reply
        that is not a completion raises rather than coming back as an empty
        LLMResult, so the caller can tell "it said nothing" from "it broke".
        """
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "stream": False}
        # ``think`` switches a reasoning model's thinking phase on or off, and
        # ``format`` (a JSON schema) constrains the reply to that shape. Both are
        # only sent when asked for, so every other caller's request is unchanged.
        for key in ("think", "format"):
            if kwargs.get(key) is not None:
                body[key] = kwargs[key]
        resp = requests.post(
            f"{OLLAMA_URL}/api/chat",
            json=body,
            timeout=kwargs.get("timeout"),
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or "message" not in data:
            raise RuntimeError(f"ollama returned no completion: {str(data)[:200]}")
        text = (data.get("message") or {}).get("content") or ""
        return LLMResult(text=text, provider="ollama", model=model)
