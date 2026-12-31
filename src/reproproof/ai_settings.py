"""The one place for the address, model and free limits of each provider.

The limits are not a promise by the provider. Update them, with the date, when the user
reads other numbers on the account pages. Waiting and switching are in ai_failover.py.
"""

from dataclasses import dataclass, replace
from datetime import date

from reproproof.ai_provider import ModelId


@dataclass(frozen=True)
class FreeLimits:
    requests_per_minute: int
    requests_per_day: int
    # None if the provider names no such limit.
    tokens_per_minute: int | None
    tokens_per_day: int | None
    checked: date
    source: str


@dataclass(frozen=True)
class ProviderSettings:
    model: ModelId
    host: str
    # The name of the key in the key file.
    key_name: str
    limits: FreeLimits


GEMINI = ProviderSettings(
    model=ModelId("gemini", "gemini-3.5-flash-lite"),
    host="generativelanguage.googleapis.com",
    key_name="GOOGLE_API_KEY",
    limits=FreeLimits(
        requests_per_minute=15,
        requests_per_day=500,
        tokens_per_minute=250_000,
        tokens_per_day=None,
        checked=date(2026, 12, 26),
        source="the project's rate limit page in Google AI Studio",
    ),
)
GROQ = ProviderSettings(
    model=ModelId("groq", "openai/gpt-oss-120b"),
    host="api.groq.com",
    key_name="GROQ_API_KEY",
    limits=FreeLimits(
        requests_per_minute=10,
        requests_per_day=100,
        tokens_per_minute=8_000,
        tokens_per_day=200_000,
        checked=date(2026, 12, 26),
        source="console.groq.com/docs/rate-limits, base limits",
    ),
)
# One fixed model. `openrouter/free` picks a random one, and every reply must come from the
# model that was asked for. A free model can be withdrawn at any time.
OPENROUTER = ProviderSettings(
    model=ModelId("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
    host="openrouter.ai",
    key_name="OPENROUTER_API_KEY",
    limits=FreeLimits(
        requests_per_minute=20,
        requests_per_day=50,
        tokens_per_minute=None,
        tokens_per_day=None,
        checked=date(2026, 12, 26),
        source="openrouter.ai/docs/api/reference/limits, without bought credits",
    ),
)
# Only for the research comparison, if the model above fails its test. Normal use never
# asks it, because PROVIDERS does not name it. Google may end it from 7 May 2027 on.
GEMINI_31 = replace(
    GEMINI,
    model=ModelId("gemini", "gemini-3.1-flash-lite"),
    limits=replace(GEMINI.limits, checked=date(2026, 12, 11)),
)
PROVIDERS = {
    settings.model.provider: settings for settings in (GEMINI, GROQ, OPENROUTER)
}
