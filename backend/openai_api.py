"""PV-SQL compatibility wrapper around the shared LLM client."""

from typing import Dict, List, Optional

from shared_llm import chat, reset_usage, usage

MODEL = "gpt-5.4-mini"


def _reset_token_tracker():
    reset_usage()


def _get_token_usage():
    current = usage()
    return {
        "prompt_tokens": current["prompt_tokens"],
        "completion_tokens": current["completion_tokens"],
        "total_tokens": current["total_tokens"],
    }


def set_backend(backend_type: str, config: Optional[Dict] = None):
    if backend_type != "azure_openai":
        raise ValueError("PV-SQL now uses the shared Azure GPT-5.4-mini backend")


def chat_completion(
    messages: List[Dict[str, str]],
    temperature: float = 0,
    model: str = MODEL,
) -> str:
    return chat(
        messages,
        model=MODEL,
        temperature=temperature,
        effort="none",
    )


def get_response(messages, temperature=0):
    return chat_completion(messages, temperature=temperature)


def get_openai_response(prompt, mustBest=False):
    return chat(prompt, model=MODEL, temperature=0, effort="none")
