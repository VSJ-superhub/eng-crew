from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Tuple, Union

from .. import models
class QuotaExceeded(Exception): pass
class ProviderUnavailable(Exception): pass
#: (input, output) USD per million tokens, derived from the one price table in
#: eng_crew.models so this cannot drift from eng_crew.usage's view of the same
#: models. Read it for display; use calculate_cost to charge a call, because an
#: unpriced model is not in here and must not be billed as free.
COST_RATES = {
    name: (price["input"], price["output"])
    for name, price in models.PRICES.items()
}
@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    provider: str = ""
    model: str = ""
    session_id: str = ""   # CLI session, for --resume continuity
    num_turns: int = 0     # agent turns the CLI session took; 0 when not reported
class Provider(ABC):
    @abstractmethod
    def has_credentials(self): pass
    @abstractmethod
    def get_client(self): pass
    @abstractmethod
    def count_tokens(self, text): pass
    @abstractmethod
    def call(self, model, prompt, **kwargs): pass
def calculate_cost(model: str, in_t: int, out_t: int) -> float:
    """What a call cost, in USD. Never $0 for a model eng-crew cannot price.

    An unknown model used to fall to (0.0, 0.0) rates, so its spend never
    reached a ticket's budget and the budget stopped working silently.
    eng_crew.models.price_for warns and charges the highest known rate instead.
    """
    price = models.price_for(model)
    return (in_t * price["input"] + out_t * price["output"]) / 1_000_000
