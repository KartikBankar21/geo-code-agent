import os
from packages.agent.llm.base import LLMProvider
from packages.agent.llm.groq_provider import GroqProvider


def get_llm_provider() -> LLMProvider:
    provider = os.getenv("LLM_PROVIDER", "groq").strip().lower()

    if provider == "groq":
        return GroqProvider()

    raise RuntimeError(f"Unsupported LLM_PROVIDER: {provider}")
