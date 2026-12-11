import os
from typing import Any

from .. import models
from .base import LLMResult, Provider, calculate_cost

#: Room for a real answer. The reply is text, not a build, so this is not the
#: 128k these models can write.
MAX_TOKENS = 8192


def _answer(content: Any) -> str:
    """The model's text, from a response that may not start with text.

    These models think by default, so ``content[0]`` is often a ``thinking``
    block and reading ``.text`` off it raises. Every text block is taken, in
    order, and anything else is skipped.
    """
    parts = [
        block.text for block in (content or [])
        if getattr(block, "type", None) == "text" and getattr(block, "text", "")
    ]
    return "".join(parts)


class AnthropicProvider(Provider):
    def has_credentials(self): return bool(os.environ.get("ANTHROPIC_API_KEY"))

    def get_client(self):
        import anthropic
        return anthropic.Anthropic()

    def count_tokens(self, text): return len(text) // 4

    def call(self, model, prompt, **kwargs):
        client = self.get_client()
        # How hard to think, said explicitly — the API's own default differs
        # between models, so leaving it out makes a call's depth depend on
        # which model the stack happened to resolve to. Same levels and same
        # meaning as the CLI's --effort. See eng_crew.models.
        effort = kwargs.get("effort") or models.DEFAULT_EFFORT
        if effort not in models.EFFORTS:
            raise ValueError(
                f"unknown effort level {effort!r} — expected one of "
                f"{', '.join(models.EFFORTS)}"
            )
        resp = client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            output_config={"effort": effort},
            messages=[{"role": "user", "content": prompt}],
        )
        usage = resp.usage
        return LLMResult(
            text=_answer(resp.content),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=calculate_cost(model, usage.input_tokens, usage.output_tokens),
            provider="anthropic",
            model=model,
        )
