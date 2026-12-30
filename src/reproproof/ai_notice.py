"""The privacy notice of the AI search. The user must accept it before every run."""

from collections.abc import Collection

from reproproof.ai_failover import ORDER
from reproproof.ai_provider import MAX_REQUESTS

# Read on 26 and 29 December 2026. Sources: docs/ai-provider-contract.md.
RECEIVERS = {
    "gemini": (
        "Google (Gemini): may use it to improve its products, and people may read it. Its "
        "terms do not allow this free use for users in the EEA, Switzerland or the UK."
    ),
    "groq": (
        "Groq: normally does not store requests, but may keep them for up to 30 days to "
        "investigate errors or abuse. The page we read does not say whether it trains on "
        "them."
    ),
    "openrouter": (
        "OpenRouter, with NVIDIA: OpenRouter says that it does not train on API text, and "
        "names no fixed storage time. NVIDIA logs the use, uses it to improve its "
        "products, and asks for no confidential or personal data."
    ),
}


def privacy_notice(providers: Collection[str], *, hybrid: bool = False) -> str:
    """Name only the providers whose key is loaded, because only they can get data."""
    named = [RECEIVERS[name] for name in ORDER if name in providers]
    if not named or len(named) != len(set(providers)):
        raise ValueError("Expected known AI providers with a loaded key")
    return "\n".join(
        (
            (
                "The rules search first. If they need help, this sends data to free online "
                "AI services. Each of these may receive it:"
                if hybrid
                else "This sends data to free online AI services. Each of these may "
                "receive it:"
            ),
            *(f"- {text}" for text in named),
            (
                "Sent: names and pinned versions of the project's packages, which other "
                "versions of them can be installed on the target, how many versions were left "
                "out, the target system, the type of failure, and which attempts failed."
            ),
            "Not sent: log text, source files or your API keys.",
            f"One run sends at most {MAX_REQUESTS} requests.",
        )
    )
